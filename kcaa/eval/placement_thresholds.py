"""Per-class placement threshold derivation and adoption hook (plan §3).

Numeric thresholds are derived only from the supplied reference records;
no draft value from the plan is hard-coded.  The rule is plan §3.4:

* lower-is-better: ``max_ref + max(margin_floor, margin_fraction * max_ref)``
  for positive ``max_ref``, ``margin_floor`` when ``max_ref == 0``;
* higher-is-better: ``min_ref - max(margin_floor, margin_fraction * min_ref)``
  only when ``min_ref > 0``, otherwise non-discriminative (``threshold=None``);
* null measurements are recorded and never coerced to zero.

A threshold set is ``adopted`` only when all three calibration verdicts
(downstream-truth agreement, author-layouts-pass, mutation/negative-control)
are present and passed, no determinism failure is recorded, and the adoption
was not refused.  The three calibration experiments themselves belong to B3.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import math
import os
from typing import Any

from kcaa.eval.placement_truth import (
    build_corpus_version,
    corpus_version_from_records,
    is_reproducible,
)
from kcaa.utils import version_manager

THRESHOLD_SCHEMA_VERSION = "b2-threshold-record-v1"
REPORT_SCHEMA_VERSION = "b2-derivation-report-v1"

PROVISIONAL_REFERENCE_FAMILY_MIN = 6
PRODUCT_CLASSES = ("A", "B", "C", "D", "E")

FORBIDDEN_FIXTURE_PATH = "tests/unit/placement/fixtures/board_mozc_dial.kicad_pcb"

VERDICT_KEYS = (
    "downstream_truth_agreement",
    "author_layouts_pass",
    "mutation_negative_control",
)

_VERDICT_ALIASES: dict[str, tuple[str, ...]] = {
    "downstream_truth_agreement": (
        "downstream_truth_agreement",
        "downstream_truth",
        "downstream_truth_agreement_passed",
    ),
    "author_layouts_pass": (
        "author_layouts_pass",
        "author_layouts",
        "author_layouts_passed",
    ),
    "mutation_negative_control": (
        "mutation_negative_control",
        "mutation_tests",
        "mutation_and_negative_control",
        "mutation_negative_control_passed",
    ),
}

LEGACY_FILL_SENSITIVE_METRICS = frozenset(
    {
        "post_route_drc_error_count",
        "post_route_drc_warning_count",
        "unrouted_nets",
        "unconnected_count",
        "fully_routed",
        "via_count",
        "length_mm",
        "copper_length_mm",
        "skew_mm",
        "uncoupled_mm",
    }
)

DIAGNOSTIC_ONLY_METRICS = (
    "mean_density",
    "peak_component_count",
    "worst_contributors",
    "hpwl_mm",
    "J",
    "objective_terms",
)

DEFERRED_METRICS = (
    "zone_filled_copper_area_mm2",
    "si_beyond_length_skew_delay_impedance",
    "emc_emissions",
    "quantitative_ir_drop",
    "pdn_loop_inductance",
    "thermal",
    "assembly_test_accessibility",
)


class ForbiddenCalibrationReferenceError(ValueError):
    """Raised when a record refers to the forbidden ``board_mozc_dial`` fixture."""


class NonReproducibleRecordError(ValueError):
    """Raised when strict derivation receives a ``stopped_reason=time_limit`` record."""


class ThresholdAdoptionError(RuntimeError):
    """Structured refusal to mark a threshold set adopted."""

    def __init__(self, message: str, *, adoption: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.adoption = adoption or {}


@dataclass(frozen=True)
class MetricSpec:
    name: str
    direction: str
    kind: str = "numeric"


DEFAULT_METRIC_SPECS: tuple[MetricSpec, ...] = (
    MetricSpec("peak_density", "lower_is_better"),
    MetricSpec("decap_proximity_mm", "lower_is_better"),
    MetricSpec("hpwl_weighted_mm", "lower_is_better"),
    MetricSpec("post_route_drc_error_count", "lower_is_better"),
    MetricSpec("post_route_drc_warning_count", "lower_is_better"),
    MetricSpec("unrouted_nets", "lower_is_better"),
    MetricSpec("unconnected_count", "lower_is_better"),
    MetricSpec("fully_routed", "binary", kind="binary"),
    MetricSpec("via_count", "lower_is_better"),
    MetricSpec("length_mm", "lower_is_better"),
    MetricSpec("copper_length_mm", "lower_is_better"),
    MetricSpec("skew_mm", "lower_is_better"),
    MetricSpec("uncoupled_mm", "lower_is_better"),
)


def _validate_margin(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return number


def _verdict_passed(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("pass", "passed", "true", "ok")
    if isinstance(value, dict):
        for key in ("passed", "pass", "success", "ok"):
            if key in value:
                return _verdict_passed(value[key])
        for key in ("verdict", "status", "result"):
            if key in value:
                return _verdict_passed(value[key])
        return False
    return False


def evaluate_adoption(
    verdicts: dict[str, Any] | None,
    *,
    determinism: dict[str, Any] | None = None,
    mixed_project_commits: bool = False,
) -> dict[str, Any]:
    """Apply the §3.5 adoption hook.

    ``verdicts`` must contain all three calibration verdicts and each must
    have passed.  A determinism comparison with ``identical`` false also
    blocks adoption.  Any missing/failed condition yields ``status="draft"``.
    """
    supplied = verdicts or {}
    normalized: dict[str, Any] = {}
    missing: list[str] = []
    failed: list[str] = []
    for canonical in VERDICT_KEYS:
        alias = next((name for name in _VERDICT_ALIASES[canonical] if name in supplied), None)
        if alias is None:
            missing.append(canonical)
            normalized[canonical] = None
            continue
        value = supplied[alias]
        normalized[canonical] = value
        if not _verdict_passed(value):
            failed.append(canonical)
    determinism_ok = True
    determinism_identical = None
    if determinism is not None:
        determinism_identical = bool(determinism.get("identical"))
        determinism_ok = determinism_identical
        if not determinism_ok:
            failed.append("determinism")
    if mixed_project_commits:
        failed.append("mixed_project_commit")
    status = "adopted" if not missing and not failed and determinism_ok else "draft"
    if missing:
        reason = "missing_calibration_verdicts"
    elif mixed_project_commits:
        reason = "mixed_project_commit"
    elif failed:
        reason = (
            "failed_calibration_verdicts" if failed != ["determinism"] else "determinism_failure"
        )
    else:
        reason = "all_three_calibration_verdicts_passed"
    return {
        "status": status,
        "reason": reason,
        "required_methods": list(VERDICT_KEYS),
        "verdicts": normalized,
        "missing": missing,
        "failed": failed,
        "determinism_identical": determinism_identical,
        "mixed_project_commits": bool(mixed_project_commits),
    }


def require_adopted(payload: dict[str, Any]) -> None:
    """Raise :class:`ThresholdAdoptionError` unless *payload* is adopted."""
    adoption = payload.get("adoption") if "adoption" in payload else payload
    if isinstance(adoption, dict) and adoption.get("status") == "adopted":
        return
    if not isinstance(adoption, dict):
        adoption = {"status": "draft", "missing": list(VERDICT_KEYS)}
    raise ThresholdAdoptionError(
        "threshold set is not adopted: all three calibration verdicts must be present "
        "and passed (and determinism must be clean)",
        adoption=adoption,
    )


def derive_metric_threshold(
    values: list[Any],
    *,
    direction: str,
    margin_fraction: float,
    margin_floor: float,
) -> dict[str, Any]:
    """Apply the §3.4 derivation rule to one metric's reference values."""
    fraction = _validate_margin("margin_fraction", margin_fraction)
    floor = _validate_margin("margin_floor", margin_floor)
    if direction not in ("lower_is_better", "higher_is_better", "binary"):
        raise ValueError(f"unknown threshold direction: {direction!r}")
    n_total = len(values)
    if direction == "binary":
        valid_bool = [bool(value) for value in values if isinstance(value, bool)]
        n_null = n_total - len(valid_bool)
        if not valid_bool:
            return {
                "direction": direction,
                "statistic": "all_true",
                "statistic_value": None,
                "threshold": None,
                "status": "unavailable",
                "reason": "no_measured_values",
                "applicability": "unavailable",
                "n_measured": 0,
                "n_null": n_null,
                "margin_applied": None,
            }
        threshold = all(valid_bool)
        if threshold:
            status = "derived"
            reason = "binary_reference_all_true"
        else:
            status = "non_discriminative"
            reason = "reference_contains_false"
            threshold = None
        return {
            "direction": direction,
            "statistic": "all_true",
            "statistic_value": all(valid_bool),
            "threshold": threshold,
            "status": status,
            "reason": reason,
            "applicability": "measured" if n_null == 0 else "partial",
            "n_measured": len(valid_bool),
            "n_null": n_null,
            "margin_applied": None,
        }

    numeric = [
        float(value)
        for value in values
        if isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    ]
    n_null = n_total - len(numeric)
    if not numeric:
        return {
            "direction": direction,
            "statistic": "max" if direction == "lower_is_better" else "min",
            "statistic_value": None,
            "threshold": None,
            "status": "unavailable",
            "reason": "no_measured_values",
            "applicability": "unavailable",
            "n_measured": 0,
            "n_null": n_null,
            "margin_applied": None,
        }
    if direction == "lower_is_better":
        statistic = max(numeric)
        if statistic > 0.0:
            margin = max(floor, fraction * statistic)
            threshold = statistic + margin
            status = "derived"
            reason = None
            margin_applied = margin
        elif statistic == 0.0:
            margin_applied = floor
            threshold = floor
            status = "derived"
            reason = "max_ref_zero_uses_margin_floor"
        else:
            margin_applied = None
            threshold = None
            status = "non_discriminative"
            reason = "non_positive_reference_max"
        return {
            "direction": direction,
            "statistic": "max",
            "statistic_value": statistic,
            "threshold": threshold,
            "status": status,
            "reason": reason,
            "applicability": "measured" if n_null == 0 else "partial",
            "n_measured": len(numeric),
            "n_null": n_null,
            "margin_applied": margin_applied,
        }

    statistic = min(numeric)
    if statistic > 0.0:
        margin = max(floor, fraction * statistic)
        threshold = statistic - margin
        return {
            "direction": direction,
            "statistic": "min",
            "statistic_value": statistic,
            "threshold": threshold,
            "status": "derived",
            "reason": None,
            "applicability": "measured" if n_null == 0 else "partial",
            "n_measured": len(numeric),
            "n_null": n_null,
            "margin_applied": margin,
        }
    return {
        "direction": direction,
        "statistic": "min",
        "statistic_value": statistic,
        "threshold": None,
        "status": "non_discriminative",
        "reason": "min_ref_not_positive",
        "applicability": "measured" if n_null == 0 else "partial",
        "n_measured": len(numeric),
        "n_null": n_null,
        "margin_applied": None,
    }


def is_forbidden_calibration_reference(record: dict[str, Any]) -> bool:
    """Return True only for the ``board_mozc_dial`` unit-test fixture identity.

    The real corpus board ``google__mozc-devices__mozc-dial__board__main__main.kicad_pcb``
    (class A, family ``mozc-dial``, routed-reference) is a legitimate class-A
    reference; only the fixture path/basename is forbidden (plan §3.1).
    """
    identity = record.get("corpus_identity") or {}
    board_file = str(identity.get("board_file") or "").replace("\\", "/").lower()
    if FORBIDDEN_FIXTURE_PATH in board_file:
        return True
    basename = board_file.rsplit("/", 1)[-1]
    return basename == "board_mozc_dial.kicad_pcb" or "board_mozc_dial" in board_file


def _panel_payload(record: dict[str, Any]) -> dict[str, Any]:
    panel = record.get("panel") or {}
    if isinstance(panel, dict) and isinstance(panel.get("score_placement"), dict):
        return panel["score_placement"]
    return panel if isinstance(panel, dict) else {}


def _panel_indicators(record: dict[str, Any]) -> dict[str, Any]:
    indicators = _panel_payload(record).get("indicators")
    return indicators if isinstance(indicators, dict) else {}


def extract_metric_value(record: dict[str, Any], metric_name: str) -> Any:
    """Extract one §3.3 metric from a collection record (``None`` if unavailable)."""
    panel = _panel_payload(record)
    indicators = _panel_indicators(record)
    drc = record.get("drc") or {}
    post_route = drc.get("post_route") if isinstance(drc, dict) else None
    post_route = post_route if isinstance(post_route, dict) else {}
    routing = record.get("routing") or {}
    ratsnest = routing.get("ratsnest") if isinstance(routing, dict) else None
    ratsnest = ratsnest if isinstance(ratsnest, dict) else {}
    copper = record.get("copper") or {}
    totals = copper.get("totals") if isinstance(copper, dict) else None
    totals = totals if isinstance(totals, dict) else {}
    pairs = copper.get("pairs") if isinstance(copper, dict) else None
    pairs = pairs if isinstance(pairs, dict) else {}

    if metric_name == "peak_density":
        congestion = panel.get("congestion")
        return congestion.get("peak_density") if isinstance(congestion, dict) else None
    if metric_name == "decap_proximity_mm":
        return panel.get("decap_proximity_mm")
    if metric_name == "hpwl_weighted_mm":
        return panel.get("hpwl_weighted_mm")
    if metric_name == "post_route_drc_error_count":
        return post_route.get("error_count")
    if metric_name == "post_route_drc_warning_count":
        return post_route.get("warning_count")
    if metric_name == "unrouted_nets":
        value = totals.get("unrouted_nets")
        if value is None:
            value = (indicators.get("copper_quantity") or {}).get("unrouted_nets")
        return value
    if metric_name == "unconnected_count":
        value = ratsnest.get("unconnected_count")
        if value is None:
            value = (indicators.get("routing_completion") or {}).get("unconnected_count")
        return value
    if metric_name == "fully_routed":
        value = ratsnest.get("fully_routed")
        if value is None:
            value = (indicators.get("routing_completion") or {}).get("fully_routed")
        return value
    if metric_name == "via_count":
        value = copper.get("via_count")
        if value is None:
            value = (indicators.get("copper_quantity") or {}).get("via_count")
        return value
    if metric_name in ("length_mm", "copper_length_mm"):
        value = totals.get(metric_name)
        if value is None:
            value = (indicators.get("copper_quantity") or {}).get(metric_name)
        return value
    if metric_name == "skew_mm":
        value = pairs.get("skew_mm")
        if value is None:
            value = (indicators.get("pairs") or {}).get("skew_mm")
        return value
    if metric_name == "uncoupled_mm":
        value = pairs.get("uncoupled_mm")
        if value is None:
            value = (indicators.get("pairs") or {}).get("uncoupled_mm")
        return value
    raise KeyError(f"unknown metric: {metric_name}")


def _project_commits_from_records(records: list[dict[str, Any]]) -> list[str]:
    commits = {
        (record.get("run_identity") or {}).get("kcaa_commit")
        for record in records
        if isinstance(record, dict)
    }
    commits.discard(None)
    return sorted(str(commit) for commit in commits)


def _metric_specs(
    metric_specs: list[MetricSpec] | tuple[MetricSpec, ...] | None,
) -> tuple[MetricSpec, ...]:
    return tuple(metric_specs) if metric_specs is not None else DEFAULT_METRIC_SPECS


def derive_thresholds(
    records: list[dict[str, Any]],
    *,
    margin_fraction: float,
    margin_floor: float,
    calibration_verdicts: dict[str, Any] | None = None,
    determinism: dict[str, Any] | None = None,
    corpus_version: dict[str, Any] | None = None,
    project_commit: str | None = None,
    adopt_requested: bool = False,
    strict_reproducibility: bool = False,
    metric_specs: list[MetricSpec] | tuple[MetricSpec, ...] | None = None,
) -> dict[str, Any]:
    """Derive per-class threshold record and derivation report.

    Only ``routed-reference`` author records enter the reference population;
    revision/variant boards collapse for the family count while each board
    still contributes one measured value.  ``board_mozc_dial`` is refused
    outright.  Non-reproducible records (``stopped_reason == "time_limit"``)
    are excluded and reported, or raise when *strict_reproducibility* is set.
    """
    fraction = _validate_margin("margin_fraction", margin_fraction)
    floor = _validate_margin("margin_floor", margin_floor)
    specs = _metric_specs(metric_specs)

    for record in records:
        if is_forbidden_calibration_reference(record):
            identity = record.get("corpus_identity") or {}
            raise ForbiddenCalibrationReferenceError(
                "board_mozc_dial fixture is never a calibration reference: "
                f"{identity.get('board_file')!r}"
            )

    eligible: list[dict[str, Any]] = []
    excluded_non_reproducible: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        identity = record.get("corpus_identity") or {}
        if record.get("stopped_reason") == "conversion_gap":
            continue
        cls = identity.get("class")
        tier = identity.get("tier")
        if cls not in PRODUCT_CLASSES or tier != "routed-reference":
            continue
        run_identity = record.get("run_identity") or {}
        state = run_identity.get("board_state")
        if state not in (None, "author"):
            # Auto-placed records are never mixed into the author reference population.
            continue
        if not is_reproducible(record):
            stopped_reason = record.get("stopped_reason") or (record.get("placement") or {}).get(
                "stopped_reason"
            )
            identity_block = {
                "board_file": identity.get("board_file"),
                "class": cls,
                "family": identity.get("family"),
                "stopped_reason": stopped_reason,
                "reason": f"non_reproducible_{stopped_reason}",
            }
            if strict_reproducibility:
                raise NonReproducibleRecordError(
                    f"non-reproducible reference record: {identity_block['board_file']}"
                )
            excluded_non_reproducible.append(identity_block)
            continue
        eligible.append(record)

    class_payloads: dict[str, Any] = {}
    for cls in PRODUCT_CLASSES:
        class_records = [
            record
            for record in eligible
            if (record.get("corpus_identity") or {}).get("class") == cls
        ]
        class_records.sort(
            key=lambda rec: (
                str((rec.get("corpus_identity") or {}).get("board_file") or ""),
                str((rec.get("corpus_identity") or {}).get("family") or ""),
            )
        )
        families = sorted(
            {
                str((record.get("corpus_identity") or {}).get("family") or "<unknown>")
                for record in class_records
            }
        )
        boards = [
            str((record.get("corpus_identity") or {}).get("board_file") or "<unknown>")
            for record in class_records
        ]
        legacy_boards = [
            str((record.get("corpus_identity") or {}).get("board_file") or "<unknown>")
            for record in class_records
            if (record.get("corpus_identity") or {}).get("legacy_zone_fill_warning")
        ]
        legacy_boards.sort()
        metrics: dict[str, Any] = {}
        for spec in specs:
            values = [extract_metric_value(record, spec.name) for record in class_records]
            result = derive_metric_threshold(
                values,
                direction=spec.direction,
                margin_fraction=fraction,
                margin_floor=floor,
            )
            result["metric"] = spec.name
            result["legacy_fill_reverification"] = bool(
                legacy_boards and spec.name in LEGACY_FILL_SENSITIVE_METRICS
            )
            metrics[spec.name] = result
        class_payloads[cls] = {
            "provisional": len(families) < PROVISIONAL_REFERENCE_FAMILY_MIN,
            "reference_n": {"families": len(families), "boards": len(class_records)},
            "reference_families": families,
            "reference_boards": boards,
            "legacy_zone_fill_boards": legacy_boards,
            "reason": None if class_records else "no_eligible_reference_records",
            "metrics": metrics,
        }

    project_commits = _project_commits_from_records(records)
    project_commit_mixed = len(project_commits) > 1
    adoption = evaluate_adoption(
        calibration_verdicts,
        determinism=determinism,
        mixed_project_commits=project_commit_mixed,
    )
    if corpus_version is None:
        corpus_version = corpus_version_from_records(records)
    else:
        if not isinstance(corpus_version, dict):
            raise ValueError("corpus_version must be an object carrying snapshot identifiers")
        snapshot = corpus_version.get("snapshot")
        if not isinstance(snapshot, dict) or not snapshot:
            raise ValueError(
                "corpus_version must carry non-empty snapshot identifiers (never snapshot=null)"
            )
        provided_boards = corpus_version.get("boards")
        if isinstance(provided_boards, list) and provided_boards:
            corpus_version = build_corpus_version(snapshot, provided_boards)
        else:
            corpus_version = corpus_version_from_records(records, snapshot=snapshot)
    commit = (
        project_commit
        if project_commit is not None
        else (project_commits[0] if len(project_commits) == 1 else None)
    )
    threshold_record: dict[str, Any] = {
        "schema_version": THRESHOLD_SCHEMA_VERSION,
        "status": adoption["status"],
        "adoption": adoption,
        "margin_fraction": fraction,
        "margin_floor": floor,
        "corpus_version": copy.deepcopy(corpus_version),
        "project_commit": commit,
        "project_commit_mixed": project_commit_mixed,
        "project_commits": project_commits,
        "project_version_id": None,
        "classes": copy.deepcopy(class_payloads),
    }
    derivation_report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "status": adoption["status"],
        "adoption": copy.deepcopy(adoption),
        "margin_fraction": fraction,
        "margin_floor": floor,
        "metrics": [spec.name for spec in specs],
        "metric_specs": {
            spec.name: {"direction": spec.direction, "kind": spec.kind} for spec in specs
        },
        "diagnostic_only_metrics": list(DIAGNOSTIC_ONLY_METRICS),
        "deferred_metrics": list(DEFERRED_METRICS),
        "corpus_version": copy.deepcopy(corpus_version),
        "project_commit": commit,
        "project_commit_mixed": project_commit_mixed,
        "project_commits": project_commits,
        "project_version_id": None,
        "classes": copy.deepcopy(class_payloads),
        "excluded_non_reproducible": excluded_non_reproducible,
    }
    payload = {
        "status": adoption["status"],
        "project_version_id": None,
        "threshold_record": threshold_record,
        "derivation_report": derivation_report,
    }
    if adopt_requested:
        require_adopted(adoption)
    return payload


def _next_version_id(project_file: str) -> str:
    existing = {entry["id"] for entry in version_manager.list_project_versions(project_file)}
    moment = datetime.now()
    for _ in range(10000):
        candidate = moment.strftime("%Y%m%d_%H%M%S_%f")
        if candidate not in existing:
            return candidate
        moment += timedelta(microseconds=1)
    raise RuntimeError("could not allocate a unique project version id")


def persist_threshold_set(
    project_file: str,
    threshold_record: dict[str, Any],
    derivation_report: dict[str, Any],
    *,
    keep: int | None = None,
    record_name: str = "placement-thresholds.json",
    report_name: str = "placement-derivation-report.json",
) -> dict[str, Any]:
    """Persist the threshold record and report through the project version archive.

    The two JSON documents are written inside the project directory, embedded
    with the project file set by :func:`kcaa.utils.version_manager.save_project_version`,
    and linked to the allocated ``project_version_id``.  No second versioning
    scheme is introduced.
    """
    project_file = os.path.abspath(project_file)
    project_dir = os.path.dirname(project_file)
    if not os.path.isfile(project_file):
        raise FileNotFoundError(f"File not found: {project_file}")
    if os.path.basename(record_name) != record_name or os.path.basename(report_name) != report_name:
        raise ValueError("artifact names must be plain filenames inside the project directory")
    if record_name == report_name:
        raise ValueError("record_name and report_name must differ")
    if (
        threshold_record.get("project_commit_mixed")
        or derivation_report.get("project_commit_mixed")
        or len(threshold_record.get("project_commits") or []) > 1
        or len(derivation_report.get("project_commits") or []) > 1
    ):
        raise ValueError("refusing to persist thresholds from a mixed-project-commit record set")

    version_id = _next_version_id(project_file)
    record_copy = copy.deepcopy(threshold_record)
    report_copy = copy.deepcopy(derivation_report)
    record_copy["project_version_id"] = version_id
    report_copy["project_version_id"] = version_id
    record_path = os.path.join(project_dir, record_name)
    report_path = os.path.join(project_dir, report_name)
    with open(record_path, "w", encoding="utf-8") as fh:
        json.dump(record_copy, fh, indent=2, sort_keys=True)
        fh.write("\n")
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump(report_copy, fh, indent=2, sort_keys=True)
        fh.write("\n")

    archive_path = version_manager.save_project_version(
        project_file,
        keep=keep,
        include_files=[record_path, report_path],
        version_id=version_id,
    )
    saved_id = version_manager.project_version_id(archive_path, project_file)
    return {
        "project_version_id": saved_id,
        "archive_name": os.path.basename(archive_path),
        "files": [record_name, report_name],
        "threshold_record": record_copy,
        "derivation_report": report_copy,
    }
