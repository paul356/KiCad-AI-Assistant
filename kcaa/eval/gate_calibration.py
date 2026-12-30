"""B3 agent-review-gate calibration experiments and report (plan §4.2–§4.4).

The three calibration methods are distinct and all required:

* (a) agreement with independent downstream physical truth;
* (b) routed-reference author layouts must pass;
* (c) degraded mutations must fail and matched controls must pass.

Any failing method yields ``status="rejected"`` and ``adopted_version=None``.
Thresholds are never loosened or tightened to make a calibration pass.
"""

from __future__ import annotations

from collections.abc import Callable
import copy
import hashlib
import json
import math
from typing import Any

from kcaa.eval.placement_gate import (
    CHECKLIST_IDS,
    DETERMINISTIC_PRECHECK_NAMES,
    GATE_VERSION,
    RULE_SET_VERSION,
    _precheck_pass,
    build_deterministic_prechecks,
    build_verdict_record,
    threshold_set_version,
)
from kcaa.eval.placement_thresholds import PRODUCT_CLASSES, VERDICT_KEYS

CALIBRATION_SCHEMA_VERSION = "b3-calibration-report-v1"

MUTATION_KINDS = ("degraded", "control")

MUTATION_OPERATIONS = (
    "bump_drc_errors",
    "mark_unrouted",
    "zero_fully_routed",
    "raise_peak_density",
    "worsen_decap_proximity",
    "degrade_copper_length",
    "create_courtyard_overlap",
    "create_outline_violation",
    "create_keepout_violation",
    "create_opening_violation",
    "add_blocking_violation",
    "add_edge_clearance_diagnostic",
)


class GateAdoptionError(RuntimeError):
    """Structured refusal when a calibration report is not adopted."""

    def __init__(self, message: str, *, result: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.result = result or {}


def _threshold_record(threshold_set: Any) -> dict[str, Any] | None:
    if not isinstance(threshold_set, dict):
        return None
    nested = threshold_set.get("threshold_record")
    if isinstance(nested, dict):
        return nested
    return threshold_set


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def record_sha256(record: dict[str, Any]) -> str:
    """Canonical JSON SHA-256 of a record."""
    payload = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _identity(record: dict[str, Any]) -> dict[str, Any]:
    identity = record.get("corpus_identity")
    return identity if isinstance(identity, dict) else {}


def _run_identity(record: dict[str, Any]) -> dict[str, Any]:
    run = record.get("run_identity")
    return run if isinstance(run, dict) else {}


def _board_file(record: dict[str, Any]) -> str | None:
    identity = _identity(record)
    value = identity.get("board_file") or record.get("board_file")
    return value if isinstance(value, str) else None


def _record_class(record: dict[str, Any]) -> str | None:
    identity = _identity(record)
    value = identity.get("class") or identity.get("corpus_class")
    return value if isinstance(value, str) else None


def _is_conversion_gap(record: dict[str, Any]) -> bool:
    return (
        record.get("stopped_reason") == "conversion_gap"
        or _run_identity(record).get("board_state") == "conversion_gap"
    )


def _matches_filters(
    record: dict[str, Any],
    classes: list[str] | tuple[str, ...] | set[str] | None,
    boards: list[str] | tuple[str, ...] | set[str] | None,
) -> bool:
    clazz = _record_class(record)
    if classes is not None and clazz not in set(classes):
        return False
    if boards:
        board_file = _board_file(record) or ""
        family = str(_identity(record).get("family") or "")
        if not any(
            token == board_file or token in board_file or token in family for token in boards
        ):
            return False
    return True


def _items_for_record(
    record: dict[str, Any],
    *,
    reviewer: Callable[[dict[str, Any]], Any] | dict[str, Any] | list[Any] | None,
    checklist_items: dict[str, Any] | list[Any] | None,
) -> list[dict[str, Any]] | None:
    source: Any = checklist_items if checklist_items is not None else reviewer
    if source is None:
        return None
    board_file = _board_file(record)
    if isinstance(source, dict):
        if board_file in source:
            return source[board_file]
        return None
    if isinstance(source, list):
        return source
    if callable(source):
        result = source(record)
        if result is None:
            return None
        if isinstance(result, dict):
            if isinstance(result.get("items"), list):
                return result["items"]
            if board_file in result:
                return result[board_file]
            return None
        if isinstance(result, list):
            return result
        raise ValueError("reviewer returned an unsupported checklist payload")
    raise TypeError("reviewer/checklist_items must be a callable, mapping or list")


def evaluate_record_gate(
    record: dict[str, Any],
    *,
    threshold_set: dict[str, Any] | None = None,
    reviewer: Callable[[dict[str, Any]], Any] | dict[str, Any] | list[Any] | None = None,
    checklist_items: dict[str, Any] | list[Any] | None = None,
    corpus_class: str | None = None,
) -> dict[str, Any]:
    """Run the B3 gate on a collection record with injected checklist input."""
    clazz = corpus_class or _record_class(record)
    items = _items_for_record(record, reviewer=reviewer, checklist_items=checklist_items)
    prechecks = build_deterministic_prechecks(
        record, corpus_class=clazz, threshold_set=threshold_set
    )
    return build_verdict_record(
        record,
        items,
        corpus_class=clazz,
        threshold_set=threshold_set,
        prechecks=prechecks,
    )


# ---------------------------------------------------------------------------
# Independent downstream physical truth
# ---------------------------------------------------------------------------


def independent_downstream_truth(record: dict[str, Any]) -> dict[str, Any]:
    """Compute the independent downstream physical-truth verdict.

    Conditions:
      (i) post-route DRC ``error_count == 0`` (warnings/exclusions recorded);
      (ii) ``fully_routed is True`` and copper ``unrouted_nets == 0``;
      (iii) valid copper quantity: finite ``length_mm`` and
            ``copper_length_mm``, no net left unrouted with an
            ``unrouted_reason``; pour-only connections are accounted through
            ``length_unavailable_reason``.

    Missing measurements give ``pass=None``; null is never treated as zero.
    """
    drc = record.get("drc")
    drc = drc if isinstance(drc, dict) else {}
    post = drc.get("post_route")
    post = post if isinstance(post, dict) else None
    drc_pass: bool | None
    drc_reason: str | None = None
    if post is None:
        drc_pass = None
        drc_reason = "missing_post_route_drc"
        drc_counts = {
            "error_count": None,
            "warning_count": None,
            "exclusion_count": None,
            "violation_count": None,
        }
    else:
        error_count = post.get("error_count")
        drc_counts = {
            "error_count": error_count if _is_int(error_count) else None,
            "warning_count": post.get("warning_count")
            if _is_int(post.get("warning_count"))
            else None,
            "exclusion_count": post.get("exclusion_count")
            if _is_int(post.get("exclusion_count"))
            else None,
            "violation_count": post.get("violation_count")
            if _is_int(post.get("violation_count"))
            else None,
        }
        if post.get("success") is False:
            drc_pass = None
            drc_reason = post.get("error") or "post_route_drc_failed"
        elif not _is_int(error_count) or error_count < 0:
            drc_pass = None
            drc_reason = "post_route_error_count_unavailable"
        else:
            drc_pass = error_count == 0
    drc_criterion = {
        "pass": drc_pass,
        "reason": drc_reason,
        **drc_counts,
    }

    routing = record.get("routing")
    routing = routing if isinstance(routing, dict) else {}
    ratsnest = routing.get("ratsnest")
    ratsnest = ratsnest if isinstance(ratsnest, dict) else {}
    copper = record.get("copper")
    copper = copper if isinstance(copper, dict) else {}
    totals = copper.get("totals")
    totals = totals if isinstance(totals, dict) else {}
    fully_routed = ratsnest.get("fully_routed")
    unrouted_nets = totals.get("unrouted_nets")
    fully_ok: bool | None = (
        True if fully_routed is True else False if fully_routed is False else None
    )
    unrouted_ok: bool | None = None if not _is_int(unrouted_nets) else unrouted_nets == 0
    if fully_ok is False or unrouted_ok is False:
        completion_pass: bool | None = False
    elif fully_ok is True and unrouted_ok is True:
        completion_pass = True
    else:
        completion_pass = None
    completion_reason = None
    if completion_pass is None:
        missing = []
        if fully_ok is None:
            missing.append("fully_routed")
        if unrouted_ok is None:
            missing.append("unrouted_nets")
        completion_reason = "missing:" + ",".join(missing)
    completion_criterion = {
        "pass": completion_pass,
        "reason": completion_reason,
        "fully_routed": fully_routed if isinstance(fully_routed, bool) else None,
        "unconnected_count": ratsnest.get("unconnected_count")
        if _is_int(ratsnest.get("unconnected_count"))
        else None,
        "unrouted_nets": unrouted_nets if _is_int(unrouted_nets) else None,
    }

    length_mm = totals.get("length_mm")
    copper_length_mm = totals.get("copper_length_mm")
    length_valid = _finite(length_mm)
    copper_length_valid = _finite(copper_length_mm)
    per_net = copper.get("per_net")
    unrouted_with_reason: list[dict[str, Any]] = []
    pour_only_connections: list[Any] = []
    if isinstance(per_net, list):
        for net in per_net:
            if not isinstance(net, dict):
                continue
            if net.get("unrouted") is True and net.get("unrouted_reason"):
                unrouted_with_reason.append(
                    {
                        "net": net.get("name"),
                        "unrouted_reason": net.get("unrouted_reason"),
                    }
                )
            if net.get("length_unavailable_reason") == "pour_only_connection":
                pour_only_connections.append(net.get("name"))
    copper_pass: bool | None
    copper_reason: str | None = None
    copper_errors = copper.get("errors")
    if unrouted_with_reason or copper.get("error") or copper_errors:
        copper_pass = False
        if unrouted_with_reason:
            copper_reason = "unrouted_net_with_reason"
        elif copper.get("error"):
            copper_reason = str(copper.get("error"))
        else:
            copper_reason = str(copper_errors)
    elif length_mm is None or copper_length_mm is None:
        copper_pass = None
        copper_reason = "missing_copper_length_totals"
    elif length_valid is None or copper_length_valid is None:
        copper_pass = False
        copper_reason = "non_finite_copper_length"
    else:
        copper_pass = True
    copper_criterion = {
        "pass": copper_pass,
        "reason": copper_reason,
        "length_mm": length_mm if length_valid is not None else None,
        "copper_length_mm": copper_length_mm if copper_length_valid is not None else None,
        "unrouted_with_reason": unrouted_with_reason,
        "pour_only_connections": sorted(str(name) for name in pour_only_connections),
    }

    criteria = {
        "post_route_drc": drc_criterion,
        "routing_completion": completion_criterion,
        "copper_quantity": copper_criterion,
    }
    values = [criterion["pass"] for criterion in criteria.values()]
    if any(value is False for value in values):
        overall: bool | None = False
    elif all(value is True for value in values):
        overall = True
    else:
        overall = None
    reason = None
    if overall is None:
        reason = "; ".join(
            f"{name}:{criterion['reason']}"
            for name, criterion in criteria.items()
            if criterion["pass"] is None
        )
    elif overall is False:
        reason = "; ".join(
            f"{name}:{criterion['reason'] or 'failed'}"
            for name, criterion in criteria.items()
            if criterion["pass"] is False
        )
    return {"pass": overall, "reason": reason, "criteria": criteria}


# ---------------------------------------------------------------------------
# Shared verdict evidence helpers
# ---------------------------------------------------------------------------


def _summary_precheck_pass(prechecks: dict[str, Any]) -> bool | None:
    statuses = [_precheck_pass(name, prechecks.get(name)) for name in DETERMINISTIC_PRECHECK_NAMES]
    if any(passed is False and applicable for passed, applicable in statuses):
        return False
    if any(passed is None and applicable for passed, applicable in statuses):
        return None
    return True


def _verdict_evidence_summary(verdict: dict[str, Any]) -> dict[str, Any]:
    prechecks = verdict.get("deterministic_prechecks")
    prechecks = prechecks if isinstance(prechecks, dict) else {}
    failed_prechecks: list[str] = []
    undetermined_prechecks: list[str] = []
    for name in DETERMINISTIC_PRECHECK_NAMES:
        passed, applicable = _precheck_pass(name, prechecks.get(name))
        if not applicable:
            continue
        if passed is False:
            failed_prechecks.append(name)
        elif passed is None:
            undetermined_prechecks.append(name)
    items: list[dict[str, Any]] = []
    failed_items: list[dict[str, Any]] = []
    insufficient_items: list[dict[str, Any]] = []
    for item in verdict.get("items") or []:
        if not isinstance(item, dict):
            continue
        if not item.get("applicable"):
            continue
        entry = {
            "id": item.get("id"),
            "verdict": item.get("verdict"),
            "notes": item.get("notes"),
            "evidence": copy.deepcopy(item.get("evidence") or []),
        }
        items.append(entry)
        if item.get("verdict") == "fail":
            failed_items.append(entry)
        elif item.get("verdict") == "insufficient-evidence":
            insufficient_items.append(entry)
    return {
        "overall_verdict": verdict.get("overall_verdict"),
        "failed_prechecks": failed_prechecks,
        "undetermined_prechecks": undetermined_prechecks,
        "failed_items": failed_items,
        "insufficient_items": insufficient_items,
        "items": items,
    }


def _default_fn_explanation(verdict: dict[str, Any]) -> tuple[bool, str | None]:
    if verdict.get("overall_verdict") != "insufficient-evidence":
        return False, None
    summary = _verdict_evidence_summary(verdict)
    reasons: list[str] = []
    if summary["undetermined_prechecks"]:
        reasons.append("undetermined_prechecks:" + ",".join(summary["undetermined_prechecks"]))
    if summary["insufficient_items"]:
        reasons.append(
            "insufficient_items:"
            + ",".join(str(item["id"]) for item in summary["insufficient_items"])
        )
    if not reasons:
        reasons.append("insufficient_evidence")
    return True, "; ".join(reasons)


def _dedupe_gaps(gaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for gap in gaps:
        key = json.dumps(gap, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if key in seen:
            continue
        seen.add(key)
        out.append(gap)
    return out


def _empty_confusion() -> dict[str, int]:
    return {"tp": 0, "fp": 0, "fn": 0, "tn": 0}


def _new_class_report() -> dict[str, Any]:
    return {
        "counts": {
            "boards": 0,
            "gate_pass": 0,  # nosec B105 - schema field, not a secret
            "gate_not_pass": 0,  # nosec B105 - schema field, not a secret
            "downstream_pass": 0,  # nosec B105 - schema field, not a secret
            "downstream_fail": 0,
            "downstream_unavailable": 0,
            "false_passes": 0,
            "false_fails": 0,
            "author_layouts": 0,
            "author_layouts_passed": 0,
            "mutations": 0,
        },
        "confusion": _empty_confusion(),
    }


# ---------------------------------------------------------------------------
# Method (a): downstream physical truth consistency
# ---------------------------------------------------------------------------


def calibrate_downstream_truth(
    records: list[dict[str, Any]],
    *,
    threshold_set: dict[str, Any] | None = None,
    reviewer: Callable[[dict[str, Any]], Any] | dict[str, Any] | list[Any] | None = None,
    checklist_items: dict[str, Any] | list[Any] | None = None,
    classes: list[str] | tuple[str, ...] | set[str] | None = None,
    boards: list[str] | tuple[str, ...] | set[str] | None = None,
    fn_explanations: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Calibration method (a): agree with independent downstream truth."""
    fn_explanations = fn_explanations or {}
    gaps: list[dict[str, Any]] = []
    class_reports = {cls: _new_class_report() for cls in PRODUCT_CLASSES}
    confusion_overall = _empty_confusion()
    board_entries: list[dict[str, Any]] = []
    disagreements: list[dict[str, Any]] = []
    deterministic_boards: list[dict[str, Any]] = []
    deterministic_confusion = _empty_confusion()

    auto_records: list[dict[str, Any]] = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        if not _matches_filters(record, classes, boards):
            continue
        clazz = _record_class(record)
        board_file = _board_file(record)
        if _is_conversion_gap(record):
            gaps.append(
                {
                    "code": "conversion_gap_no_auto_placed_state",
                    "board_file": board_file,
                    "class": clazz,
                    "method": "downstream_truth",
                    "detail": (
                        "Conversion-gap board has no auto-placed state and is excluded "
                        "from method (a), never filled with synthetic data."
                    ),
                }
            )
            continue
        if clazz == "qa":
            gaps.append(
                {
                    "code": "excluded_qa_class",
                    "board_file": board_file,
                    "class": clazz,
                    "method": "downstream_truth",
                    "detail": "qa class is excluded from product calibration.",
                }
            )
            continue
        if clazz not in PRODUCT_CLASSES:
            gaps.append(
                {
                    "code": "invalid_or_missing_class",
                    "board_file": board_file,
                    "class": clazz,
                    "method": "downstream_truth",
                    "detail": "Record has no product class label.",
                }
            )
            continue
        run = _run_identity(record)
        state = run.get("board_state")
        if state == "author" or record.get("stopped_reason") == "author_as_is":
            continue
        if state not in (None, "auto-placed", "auto_placed"):
            continue
        auto_records.append(record)

    auto_records.sort(key=lambda rec: (_record_class(rec) or "", _board_file(rec) or ""))

    for record in auto_records:
        clazz = _record_class(record)
        if clazz is None:
            continue
        board_file = _board_file(record)
        identity = _identity(record)
        legacy = bool(identity.get("legacy_zone_fill_warning"))
        if legacy:
            gaps.append(
                {
                    "code": "legacy_zone_fill_reverification",
                    "board_file": board_file,
                    "class": clazz,
                    "method": "downstream_truth",
                    "detail": (
                        "Legacy zone fill warning: copper/DRC measurements require fill "
                        "re-verification before serving as calibration truth."
                    ),
                }
            )
        verdict = evaluate_record_gate(
            record,
            threshold_set=threshold_set,
            reviewer=reviewer,
            checklist_items=checklist_items,
            corpus_class=clazz,
        )
        downstream = independent_downstream_truth(record)
        gate_pass = verdict["overall_verdict"] == "pass"
        downstream_pass = downstream["pass"]
        gate_summary = _verdict_evidence_summary(verdict)
        precheck_pass = _summary_precheck_pass(verdict["deterministic_prechecks"])

        class_report = class_reports[clazz]
        class_report["counts"]["boards"] += 1
        class_report["counts"]["gate_pass"] += 1 if gate_pass else 0
        class_report["counts"]["gate_not_pass"] += 0 if gate_pass else 1
        if downstream_pass is True:
            class_report["counts"]["downstream_pass"] += 1
        elif downstream_pass is False:
            class_report["counts"]["downstream_fail"] += 1
        else:
            class_report["counts"]["downstream_unavailable"] += 1

        board_entry: dict[str, Any] = {
            "board_file": board_file,
            "class": clazz,
            "method": "downstream_truth",
            "overall_verdict": verdict["overall_verdict"],
            "gate_pass": gate_pass,
            "downstream_pass": downstream_pass,
            "downstream_truth": downstream,
            "deterministic_prechecks_pass": precheck_pass,
            "legacy_zone_fill_reverification": legacy,
            "verdict": verdict,
        }
        cell: str | None = None
        if downstream_pass is None:
            gaps.append(
                {
                    "code": "downstream_truth_unavailable",
                    "board_file": board_file,
                    "class": clazz,
                    "method": "downstream_truth",
                    "detail": downstream.get("reason"),
                }
            )
            board_entry["confusion_cell"] = "unavailable"
        else:
            if gate_pass and downstream_pass is True:
                cell = "tp"
            elif gate_pass and downstream_pass is False:
                cell = "fp"
            elif not gate_pass and downstream_pass is True:
                cell = "fn"
            else:
                cell = "tn"
            confusion_overall[cell] += 1
            class_report["confusion"][cell] += 1
            board_entry["confusion_cell"] = cell
            if cell == "fp":
                class_report["counts"]["false_passes"] += 1
                disagreements.append(
                    {
                        "kind": "false_pass",
                        "board_file": board_file,
                        "class": clazz,
                        "gate_overall_verdict": verdict["overall_verdict"],
                        "downstream_truth": downstream,
                        "evidence": gate_summary,
                    }
                )
            elif cell == "fn":
                class_report["counts"]["false_fails"] += 1
                provided = fn_explanations.get(board_file or "")
                if isinstance(provided, str) and provided.strip():
                    explained, explanation = True, provided.strip()
                else:
                    explained, explanation = _default_fn_explanation(verdict)
                board_entry["explained_fn"] = explained
                board_entry["fn_explanation"] = explanation
                disagreements.append(
                    {
                        "kind": "false_fail",
                        "board_file": board_file,
                        "class": clazz,
                        "gate_overall_verdict": verdict["overall_verdict"],
                        "downstream_truth": downstream,
                        "explained": explained,
                        "explanation": explanation,
                        "evidence": gate_summary,
                    }
                )

        if downstream_pass is not None and precheck_pass is not None:
            det_gate_pass = precheck_pass is True
            if det_gate_pass and downstream_pass is True:
                det_cell = "tp"
            elif det_gate_pass and downstream_pass is False:
                det_cell = "fp"
            elif not det_gate_pass and downstream_pass is True:
                det_cell = "fn"
            else:
                det_cell = "tn"
            deterministic_confusion[det_cell] += 1
            deterministic_boards.append(
                {
                    "board_file": board_file,
                    "class": clazz,
                    "deterministic_prechecks_pass": precheck_pass,
                    "downstream_pass": downstream_pass,
                    "cell": det_cell,
                }
            )
        board_entries.append(board_entry)

    false_passes = confusion_overall["fp"]
    false_fails = confusion_overall["fn"]
    compared = sum(confusion_overall.values())
    unavailable = sum(1 for entry in board_entries if entry.get("downstream_pass") is None)
    unexplained_fn = sum(
        1
        for entry in board_entries
        if entry.get("confusion_cell") == "fn" and not entry.get("explained_fn", False)
    )
    if not board_entries:
        gaps.append(
            {
                "code": "no_auto_placed_records",
                "method": "downstream_truth",
                "detail": "Method (a) requires at least one auto-placed product board.",
            }
        )
    passed = compared > 0 and unavailable == 0 and false_passes == 0 and unexplained_fn == 0
    if not passed and compared == 0 and board_entries and unavailable == len(board_entries):
        reason = "downstream_truth_unavailable"
    elif not passed and unavailable > 0:
        reason = "downstream_truth_unavailable"
    elif not passed and not board_entries:
        reason = "no_auto_placed_records"
    elif not passed:
        reason = "false_pass_or_unexplained_false_fail"
    else:
        reason = None
    deterministic_consistency = {
        "compared": len(deterministic_boards),
        "agree": deterministic_confusion["tp"] + deterministic_confusion["tn"],
        "disagree": deterministic_confusion["fp"] + deterministic_confusion["fn"],
        "confusion": deterministic_confusion,
        "boards": deterministic_boards,
        "note": (
            "Consistency check by construction against the same post-route DRC, "
            "completion and copper records; not independent agreement."
        ),
    }
    return {
        "passed": passed,
        "reason": reason,
        "confusion_overall": confusion_overall,
        "compared": compared,
        "downstream_unavailable": unavailable,
        "false_passes": false_passes,
        "false_fails": false_fails,
        "unexplained_false_fails": unexplained_fn,
        "classes": {cls: class_reports[cls] for cls in PRODUCT_CLASSES},
        "boards": board_entries,
        "disagreements": disagreements,
        "deterministic_precheck_consistency": deterministic_consistency,
        "gaps": _dedupe_gaps(gaps),
    }


# ---------------------------------------------------------------------------
# Method (b): authors' finished layouts must pass
# ---------------------------------------------------------------------------


def _is_author_record(record: dict[str, Any]) -> bool:
    identity = _identity(record)
    if identity.get("tier") != "routed-reference":
        return False
    if _is_conversion_gap(record):
        return False
    state = _run_identity(record).get("board_state")
    if state in ("auto-placed", "auto_placed", "conversion_gap"):
        return False
    if state in ("author", "author_as_is"):
        return True
    return record.get("stopped_reason") == "author_as_is" or state is None


def calibrate_author_layouts(
    records: list[dict[str, Any]],
    *,
    threshold_set: dict[str, Any] | None = None,
    reviewer: Callable[[dict[str, Any]], Any] | dict[str, Any] | list[Any] | None = None,
    checklist_items: dict[str, Any] | list[Any] | None = None,
    classes: list[str] | tuple[str, ...] | set[str] | None = None,
    boards: list[str] | tuple[str, ...] | set[str] | None = None,
) -> dict[str, Any]:
    """Calibration method (b): every routed-reference author layout passes."""
    gaps: list[dict[str, Any]] = []
    selected: list[dict[str, Any]] = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        if not _matches_filters(record, classes, boards):
            continue
        clazz = _record_class(record)
        if clazz == "qa":
            gaps.append(
                {
                    "code": "excluded_qa_class",
                    "board_file": _board_file(record),
                    "class": clazz,
                    "method": "author_layouts",
                    "detail": "qa class is excluded from product calibration.",
                }
            )
            continue
        if clazz not in PRODUCT_CLASSES:
            continue
        if not _is_author_record(record):
            continue
        selected.append(record)
    selected.sort(key=lambda rec: (_record_class(rec) or "", _board_file(rec) or ""))

    board_entries: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    class_reports: dict[str, dict[str, int]] = {
        cls: {"boards": 0, "passed": 0, "failed": 0, "insufficient_evidence": 0}
        for cls in PRODUCT_CLASSES
    }
    for record in selected:
        clazz = _record_class(record)
        if clazz is None:
            continue
        board_file = _board_file(record)
        legacy = bool(_identity(record).get("legacy_zone_fill_warning"))
        if legacy:
            gaps.append(
                {
                    "code": "legacy_zone_fill_reverification",
                    "board_file": board_file,
                    "class": clazz,
                    "method": "author_layouts",
                    "detail": (
                        "Legacy zone fill warning: copper/DRC measurements require fill "
                        "re-verification before serving as calibration truth."
                    ),
                }
            )
        verdict = evaluate_record_gate(
            record,
            threshold_set=threshold_set,
            reviewer=reviewer,
            checklist_items=checklist_items,
            corpus_class=clazz,
        )
        summary = _verdict_evidence_summary(verdict)
        passed = verdict["overall_verdict"] == "pass"
        board_entry = {
            "board_file": board_file,
            "class": clazz,
            "method": "author_layouts",
            "overall_verdict": verdict["overall_verdict"],
            "pass": passed,
            "legacy_zone_fill_reverification": legacy,
            "failed_prechecks": summary["failed_prechecks"],
            "undetermined_prechecks": summary["undetermined_prechecks"],
            "failed_items": summary["failed_items"],
            "insufficient_items": summary["insufficient_items"],
            "verdict": verdict,
        }
        board_entries.append(board_entry)
        counts = class_reports[clazz]
        counts["boards"] += 1
        if passed:
            counts["passed"] += 1
        else:
            if verdict["overall_verdict"] == "fail":
                counts["failed"] += 1
            else:
                counts["insufficient_evidence"] += 1
            failures.append(board_entry)

    if not board_entries:
        gaps.append(
            {
                "code": "no_author_layout_records",
                "method": "author_layouts",
                "detail": "Method (b) requires routed-reference author layouts.",
            }
        )
    passed_count = sum(1 for entry in board_entries if entry["pass"])
    failed_count = sum(1 for entry in board_entries if entry["overall_verdict"] == "fail")
    insufficient_count = sum(
        1 for entry in board_entries if entry["overall_verdict"] == "insufficient-evidence"
    )
    passed = bool(board_entries) and passed_count == len(board_entries)
    return {
        "passed": passed,
        "reason": None
        if passed
        else ("no_author_layout_records" if not board_entries else "author_layout_not_pass"),
        "counts": {
            "boards": len(board_entries),
            "passed": passed_count,
            "failed": failed_count,
            "insufficient_evidence": insufficient_count,
        },
        "classes": class_reports,
        "boards": board_entries,
        "failures": failures,
        "gaps": _dedupe_gaps(gaps),
    }


# ---------------------------------------------------------------------------
# Method (c): deterministic record-level mutations
# ---------------------------------------------------------------------------


def mutate_record(
    record: dict[str, Any],
    operation: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a deterministic mutated copy of a B2-shaped record.

    Supported operations:
      ``bump_drc_errors``, ``mark_unrouted``, ``zero_fully_routed``,
      ``raise_peak_density``, ``worsen_decap_proximity``,
      ``degrade_copper_length``, ``create_courtyard_overlap``,
      ``create_outline_violation``, ``create_keepout_violation``,
      ``create_opening_violation``, ``add_blocking_violation``,
      ``add_edge_clearance_diagnostic`` and ``noop_control``.
    """
    params = dict(params or {})
    mutated = copy.deepcopy(record)

    def _panel_score() -> dict[str, Any]:
        panel = mutated.setdefault("panel", {})
        if not isinstance(panel, dict):
            panel = {}
            mutated["panel"] = panel
        score = panel.get("score_placement")
        if not isinstance(score, dict):
            score = {}
            panel["score_placement"] = score
        return score

    def _legality() -> dict[str, Any]:
        legality = mutated.setdefault("legality", {})
        if not isinstance(legality, dict):
            legality = {}
            mutated["legality"] = legality
        return legality

    if operation == "noop_control":
        return mutated

    if operation == "bump_drc_errors":
        drc = mutated.setdefault("drc", {})
        if not isinstance(drc, dict):
            drc = {}
            mutated["drc"] = drc
        post = drc.get("post_route")
        if not isinstance(post, dict):
            post = {}
            drc["post_route"] = post
        delta = int(params.get("delta", params.get("amount", 1)))
        old = post.get("error_count")
        post["error_count"] = (old if _is_int(old) else 0) + delta
        post["success"] = True
        return mutated

    if operation == "mark_unrouted":
        routing = mutated.setdefault("routing", {})
        if not isinstance(routing, dict):
            routing = {}
            mutated["routing"] = routing
        ratsnest = routing.setdefault("ratsnest", {})
        if not isinstance(ratsnest, dict):
            ratsnest = {}
            routing["ratsnest"] = ratsnest
        delta = int(params.get("delta", params.get("amount", 1)))
        ratsnest["fully_routed"] = False
        old_unconnected = ratsnest.get("unconnected_count")
        ratsnest["unconnected_count"] = (old_unconnected if _is_int(old_unconnected) else 0) + delta
        copper = mutated.setdefault("copper", {})
        if not isinstance(copper, dict):
            copper = {}
            mutated["copper"] = copper
        totals = copper.setdefault("totals", {})
        if not isinstance(totals, dict):
            totals = {}
            copper["totals"] = totals
        old_unrouted = totals.get("unrouted_nets")
        totals["unrouted_nets"] = (old_unrouted if _is_int(old_unrouted) else 0) + delta
        per_net = copper.get("per_net")
        if isinstance(per_net, list) and per_net:
            first = per_net[0]
            if isinstance(first, dict):
                first["unrouted"] = True
                first["unrouted_reason"] = "mutation_mark_unrouted"
        return mutated

    if operation == "zero_fully_routed":
        routing = mutated.setdefault("routing", {})
        if not isinstance(routing, dict):
            routing = {}
            mutated["routing"] = routing
        ratsnest = routing.setdefault("ratsnest", {})
        if not isinstance(ratsnest, dict):
            ratsnest = {}
            routing["ratsnest"] = ratsnest
        ratsnest["fully_routed"] = False
        return mutated

    if operation == "raise_peak_density":
        score = _panel_score()
        congestion = score.setdefault("congestion", {})
        if not isinstance(congestion, dict):
            congestion = {}
            score["congestion"] = congestion
        if "value" in params:
            congestion["peak_density"] = float(params["value"])
        else:
            delta = float(params.get("delta", params.get("amount", 0.5)))
            old = _finite(congestion.get("peak_density"))
            congestion["peak_density"] = (old if old is not None else 0.0) + delta
        return mutated

    if operation == "worsen_decap_proximity":
        score = _panel_score()
        if "value" in params:
            score["decap_proximity_mm"] = float(params["value"])
        else:
            delta = float(params.get("delta", params.get("amount", 100.0)))
            old = _finite(score.get("decap_proximity_mm"))
            score["decap_proximity_mm"] = (old if old is not None else 0.0) + delta
        return mutated

    if operation == "degrade_copper_length":
        copper = mutated.setdefault("copper", {})
        if not isinstance(copper, dict):
            copper = {}
            mutated["copper"] = copper
        totals = copper.setdefault("totals", {})
        if not isinstance(totals, dict):
            totals = {}
            copper["totals"] = totals
        delta = float(params.get("delta", params.get("amount", 1000.0)))
        for key in ("length_mm", "copper_length_mm", "track_length_mm"):
            target = totals if key in totals or key != "track_length_mm" else copper
            old = _finite(target.get(key))
            target[key] = (old if old is not None else 0.0) + delta
        return mutated

    _blocking_operations = {
        "create_courtyard_overlap": "courtyard_overlap",
        "create_outline_violation": "outline_violation",
        "create_keepout_violation": "keepout_violation",
        "create_opening_violation": "opening_violation",
    }
    if operation in _blocking_operations or operation == "add_blocking_violation":
        rule = _blocking_operations.get(operation) or str(params.get("rule", "courtyard_overlap"))
        legality = _legality()
        violations = legality.get("violations")
        if not isinstance(violations, list):
            violations = []
            legality["violations"] = violations
        violations.append(
            {
                "reference": str(params.get("reference", "U1")),
                "rule": rule,
                "value": float(params.get("value", 1.0)),
                "limit": float(params.get("limit", 0.0)),
                "location": {
                    "x": float(params.get("x", 0.0)),
                    "y": float(params.get("y", 0.0)),
                },
            }
        )
        legality["violation_count"] = len(violations)
        legality["gate_passed"] = False
        return mutated

    if operation == "add_edge_clearance_diagnostic":
        legality = _legality()
        violations = legality.get("violations")
        if not isinstance(violations, list):
            violations = []
            legality["violations"] = violations
        violations.append(
            {
                "reference": str(params.get("reference", "U1")),
                "rule": "edge_clearance",
                "value": float(params.get("value", 0.1)),
                "limit": float(params.get("limit", 0.5)),
                "location": {
                    "x": float(params.get("x", 0.0)),
                    "y": float(params.get("y", 0.0)),
                },
            }
        )
        legality["violation_count"] = len(violations)
        return mutated

    raise ValueError(f"unknown mutation operation: {operation}")


def validate_mutation_entry(entry: Any) -> list[str]:
    """Return validation errors for one mutation entry (empty when valid)."""
    if not isinstance(entry, dict):
        return ["entry must be an object"]
    errors: list[str] = []
    if entry.get("class") not in PRODUCT_CLASSES:
        errors.append("class must be one of A-E")
    if entry.get("kind") not in MUTATION_KINDS:
        errors.append("kind must be 'degraded' or 'control'")
    target = entry.get("target")
    if not isinstance(target, str) or not target.strip():
        errors.append("target must be non-empty")
    else:
        if target.startswith("metric:"):
            if not target[len("metric:") :].strip():
                errors.append("target metric name must be non-empty")
        elif target.startswith("item:"):
            if target[len("item:") :] not in CHECKLIST_IDS:
                errors.append("target item id is not a checklist item")
        else:
            errors.append("target must be metric:<name> or item:<id>")
    operation = entry.get("operation")
    if not isinstance(operation, str) or operation not in MUTATION_OPERATIONS:
        errors.append("operation must be one of: " + ", ".join(sorted(MUTATION_OPERATIONS)))
    if "params" in entry and not isinstance(entry.get("params"), dict):
        errors.append("params must be an object when present")
    for key in ("source_sha256", "result_sha256"):
        value = entry.get(key)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{key} must be non-empty")
    if entry.get("level") != "board":
        errors.append("level must be 'board'")
    board_hashes: dict[str, str] = {}
    for key in ("source_board_sha256", "result_board_sha256"):
        value = entry.get(key)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{key} must be a non-empty string")
        else:
            board_hashes[key] = value
    if (
        len(board_hashes) == 2
        and board_hashes["source_board_sha256"] == board_hashes["result_board_sha256"]
    ):
        errors.append("result_board_sha256 must differ from source_board_sha256")
    if "source_record" in entry and not isinstance(entry.get("source_record"), dict):
        errors.append("source_record must be an object when present")
    if not isinstance(entry.get("record"), dict):
        errors.append("record must be an object")
    return errors


def _derived_metrics_by_class(
    threshold_set: dict[str, Any] | None,
) -> dict[str, set[str]] | None:
    record = _threshold_record(threshold_set)
    if not isinstance(record, dict):
        return None
    classes = record.get("classes")
    if not isinstance(classes, dict):
        return None
    result: dict[str, set[str]] = {}
    for cls in PRODUCT_CLASSES:
        cls_entry = classes.get(cls)
        metrics = cls_entry.get("metrics") if isinstance(cls_entry, dict) else None
        names: set[str] = set()
        if isinstance(metrics, dict):
            for name, spec in metrics.items():
                if not isinstance(spec, dict):
                    continue
                if spec.get("threshold") is None:
                    continue
                if spec.get("status") in ("unavailable", "non_discriminative"):
                    continue
                names.add(name)
        result[cls] = names
    return result


def _mutation_entry_matches_filters(
    entry: Any,
    classes: list[str] | tuple[str, ...] | set[str] | None,
    boards: list[str] | tuple[str, ...] | set[str] | None,
) -> bool:
    if not isinstance(entry, dict):
        return classes is None and not boards
    if classes is not None:
        clazz = entry.get("class")
        if isinstance(clazz, str) and clazz not in set(classes):
            return False
    if boards:
        record = entry.get("record")
        if not isinstance(record, dict):
            record = entry.get("source_record")
        if not isinstance(record, dict):
            return False
        if not _matches_filters(record, None, boards):
            return False
    return True


def calibrate_mutations(
    entries: list[dict[str, Any]],
    *,
    threshold_set: dict[str, Any] | None = None,
    reviewer: Callable[[dict[str, Any]], Any] | dict[str, Any] | list[Any] | None = None,
    checklist_items: dict[str, Any] | list[Any] | None = None,
    classes: list[str] | tuple[str, ...] | set[str] | None = None,
    boards: list[str] | tuple[str, ...] | set[str] | None = None,
    records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Calibration method (c): degraded mutations fail, controls pass.

    Each entry must bind its source and result records by SHA-256, carry
    board-level provenance (``level == "board"`` plus distinct non-empty
    ``source_board_sha256`` / ``result_board_sha256``), use a built-in
    mutation operation, and produce a real content change.  Target
    attribution is verified by running the gate evaluation: a degraded
    ``metric:<m>`` must fail that threshold check and overall fail, a control
    must pass both; a degraded ``item:<id>`` must fail that checklist item
    and overall fail, a control must pass both.
    """
    entries = [
        entry
        for entry in list(entries or [])
        if _mutation_entry_matches_filters(entry, classes, boards)
    ]
    source_by_sha: dict[str, dict[str, Any]] = {}
    for source_record in records or []:
        if isinstance(source_record, dict):
            source_by_sha[record_sha256(source_record)] = source_record
    derived = _derived_metrics_by_class(threshold_set)
    gaps: list[dict[str, Any]] = []
    validation_errors: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    counts = {
        "entries": len(entries),
        "degraded": 0,
        "control": 0,
        "degraded_pass": 0,  # nosec B105 - schema field, not a secret
        "degraded_not_fail": 0,
        "control_fail": 0,
        "control_not_pass": 0,  # nosec B105 - schema field, not a secret
        "invalid": 0,
    }

    present_pairs: set[tuple[str, str, str]] = set()
    board_level_provenance = 0
    for index, entry in enumerate(entries):
        errors = validate_mutation_entry(entry)
        if not isinstance(entry, dict):
            if errors:
                validation_errors.append({"index": index, "errors": errors})
                counts["invalid"] += 1
            results.append(
                {
                    "index": index,
                    "class": None,
                    "kind": None,
                    "target": None,
                    "operation": None,
                    "source_sha256": None,
                    "result_sha256": None,
                    "verdict": None,
                    "expected_verdict": None,
                    "ok": False,
                    "errors": errors,
                }
            )
            continue
        clazz = entry.get("class")
        kind = entry.get("kind")
        target = entry.get("target")
        record = entry.get("record")

        source = entry.get("source_record")
        if not isinstance(source, dict):
            source_sha = entry.get("source_sha256")
            source = source_by_sha.get(source_sha) if isinstance(source_sha, str) else None
        if source is None:
            errors.append(
                "source record cannot be resolved from source_record or records by source_sha256"
            )
        else:
            source_sha_value = entry.get("source_sha256")
            if not isinstance(source_sha_value, str) or source_sha_value != record_sha256(source):
                errors.append("source_sha256 does not match source record content")
        if isinstance(record, dict):
            result_sha_value = entry.get("result_sha256")
            if not isinstance(result_sha_value, str) or result_sha_value != record_sha256(record):
                errors.append("result_sha256 does not match record content")
            if isinstance(source, dict) and record == source:
                errors.append(
                    "record must differ from source record (mutation did not change content)"
                )
        if isinstance(source, dict) and isinstance(record, dict):
            operation = entry.get("operation")
            params = entry.get("params") if isinstance(entry.get("params"), dict) else None
            if isinstance(operation, str):
                try:
                    replayed = mutate_record(source, operation, params)
                except (TypeError, ValueError) as exc:
                    errors.append(f"operation replay failed: {exc}")
                else:
                    if record_sha256(replayed) != record_sha256(record):
                        errors.append(
                            "record does not match replayed mutation for declared operation/params"
                        )

        provenance_ok = (
            entry.get("level") == "board"
            and isinstance(entry.get("source_board_sha256"), str)
            and bool(entry["source_board_sha256"].strip())
            and isinstance(entry.get("result_board_sha256"), str)
            and bool(entry["result_board_sha256"].strip())
            and entry["source_board_sha256"] != entry["result_board_sha256"]
        )
        if provenance_ok:
            board_level_provenance += 1

        if kind == "degraded":
            counts["degraded"] += 1
        elif kind == "control":
            counts["control"] += 1
        observed: str | None = None
        verdict: dict[str, Any] | None = None
        if isinstance(record, dict):
            clazz_for_gate = clazz if clazz in PRODUCT_CLASSES else _record_class(record)
            verdict = evaluate_record_gate(
                record,
                threshold_set=threshold_set,
                reviewer=reviewer,
                checklist_items=checklist_items,
                corpus_class=clazz_for_gate,
            )
            observed = verdict["overall_verdict"]
        expected = "fail" if kind == "degraded" else "pass" if kind == "control" else None
        if verdict is not None and expected is not None and observed != expected:
            errors.append(
                f"overall verdict {observed!r} does not match expected {expected!r} for {kind}"
            )

        if isinstance(target, str) and target.startswith("metric:") and verdict is not None:
            metric = target[len("metric:") :]
            checks = verdict["deterministic_prechecks"].get("threshold_checks")
            matching = [
                check
                for check in (checks if isinstance(checks, list) else [])
                if isinstance(check, dict) and check.get("metric") == metric
            ]
            if not matching:
                errors.append(f"target metric {metric!r} not present in threshold checks")
            else:
                check_pass = matching[0].get("pass")
                if kind == "degraded" and check_pass is not False:
                    errors.append(
                        f"target metric {metric!r} degraded check pass is "
                        f"{check_pass!r}, expected False"
                    )
                elif kind == "control" and check_pass is not True:
                    errors.append(
                        f"target metric {metric!r} control check pass is "
                        f"{check_pass!r}, expected True"
                    )
        elif isinstance(target, str) and target.startswith("item:") and verdict is not None:
            item_id = target[len("item:") :]
            matching_items = [
                item
                for item in verdict.get("items") or []
                if isinstance(item, dict) and item.get("id") == item_id
            ]
            if not matching_items:
                errors.append(f"target item {item_id!r} not present in checklist verdict")
            elif kind in MUTATION_KINDS:
                expected_item_verdict = "fail" if kind == "degraded" else "pass"
                actual_item_verdict = matching_items[0].get("verdict")
                if actual_item_verdict != expected_item_verdict:
                    errors.append(
                        f"target item {item_id!r} {kind} verdict is "
                        f"{actual_item_verdict!r}, expected {expected_item_verdict!r}"
                    )

        if kind == "degraded":
            if observed == "pass":
                counts["degraded_pass"] += 1
            if observed != "fail":
                counts["degraded_not_fail"] += 1
        elif kind == "control":
            if observed == "fail":
                counts["control_fail"] += 1
            if observed != "pass":
                counts["control_not_pass"] += 1

        ok = not errors and expected is not None and observed == expected
        if errors:
            validation_errors.append({"index": index, "errors": errors})
            counts["invalid"] += 1
        if (
            ok
            and clazz in PRODUCT_CLASSES
            and kind in MUTATION_KINDS
            and isinstance(target, str)
            and target
        ):
            present_pairs.add((clazz, target, kind))
        result: dict[str, Any] = {
            "index": index,
            "class": clazz,
            "kind": kind,
            "target": target,
            "operation": entry.get("operation"),
            "source_sha256": entry.get("source_sha256"),
            "result_sha256": entry.get("result_sha256"),
            "level": entry.get("level"),
            "verdict": observed,
            "expected_verdict": expected,
            "ok": ok,
            "errors": errors,
        }
        for key in ("source_board_sha256", "result_board_sha256"):
            if key in entry:
                result[key] = entry.get(key)
        if verdict is not None:
            summary = _verdict_evidence_summary(verdict)
            result["failed_prechecks"] = summary["failed_prechecks"]
            result["failed_items"] = [item["id"] for item in summary["failed_items"]]
        results.append(result)

    sample_gaps: list[dict[str, Any]] = []
    sample_sufficient = True
    if derived is None:
        sample_sufficient = False
        sample_gaps.append(
            {
                "code": "missing_threshold_set",
                "method": "mutations",
                "detail": "Cannot verify per-class metric mutation coverage without thresholds.",
            }
        )
        derived = {cls: set() for cls in PRODUCT_CLASSES}

    class_filter = set(classes) if classes is not None else set(PRODUCT_CLASSES)
    for cls in PRODUCT_CLASSES:
        if cls not in class_filter:
            continue
        targets = [f"item:{item_id}" for item_id in CHECKLIST_IDS]
        targets.extend(f"metric:{name}" for name in sorted(derived.get(cls, set())))
        for target in targets:
            for kind in MUTATION_KINDS:
                if (cls, target, kind) not in present_pairs:
                    sample_gaps.append(
                        {
                            "code": "missing_mutation_sample",
                            "class": cls,
                            "target": target,
                            "kind": kind,
                            "method": "mutations",
                            "detail": (
                                f"Need at least one {kind} mutation for class {cls} "
                                f"target {target}."
                            ),
                        }
                    )
                    sample_sufficient = False

    gaps.extend(sample_gaps)
    if entries and board_level_provenance == 0:
        gaps.append(
            {
                "code": "record_level_mutations_only",
                "method": "mutations",
                "detail": (
                    "No mutation entry carries board-level source/result SHA-256 "
                    "provenance; record-level mutations alone cannot establish "
                    "calibration coverage."
                ),
            }
        )
    passed = (
        sample_sufficient
        and not validation_errors
        and board_level_provenance > 0
        and counts["degraded"] > 0
        and counts["control"] > 0
        and counts["degraded_not_fail"] == 0
        and counts["control_not_pass"] == 0
    )
    if passed:
        reason = None
    elif entries and board_level_provenance == 0:
        reason = "record_level_mutations_only"
    elif not sample_sufficient:
        reason = "missing_mutation_samples"
    elif validation_errors:
        reason = "invalid_mutation_entries"
    else:
        reason = "degraded_not_fail_or_control_not_pass"
    return {
        "passed": passed,
        "reason": reason,
        "counts": counts,
        "degraded_pass": counts["degraded_pass"],
        "control_fail": counts["control_fail"],
        "validation_errors": validation_errors,
        "sample_sufficiency": {
            "sufficient": sample_sufficient,
            "gaps": sample_gaps,
        },
        "results": results,
        "gaps": _dedupe_gaps(gaps),
    }


# ---------------------------------------------------------------------------
# Unified calibration entry and adoption refusal
# ---------------------------------------------------------------------------


def _split_records(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    auto: list[dict[str, Any]] = []
    author: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        clazz = _record_class(record)
        if _is_conversion_gap(record):
            gaps.append(
                {
                    "code": "conversion_gap_no_auto_placed_state",
                    "board_file": _board_file(record),
                    "class": clazz,
                    "detail": (
                        "Conversion-gap board has no auto-placed state; excluded from "
                        "method (a) and not eligible for mutation, never synthesized."
                    ),
                }
            )
            continue
        if clazz == "qa":
            gaps.append(
                {
                    "code": "excluded_qa_class",
                    "board_file": _board_file(record),
                    "class": clazz,
                    "detail": "qa class is excluded from product calibration.",
                }
            )
            continue
        run = _run_identity(record)
        state = run.get("board_state")
        stopped = record.get("stopped_reason")
        if state in ("author", "author_as_is") or stopped == "author_as_is":
            author.append(record)
        elif state in ("auto-placed", "auto_placed"):
            auto.append(record)
        elif state == "conversion_gap":
            gaps.append(
                {
                    "code": "conversion_gap_no_auto_placed_state",
                    "board_file": _board_file(record),
                    "class": clazz,
                    "detail": (
                        "Conversion-gap board has no auto-placed state; excluded from "
                        "method (a) and not eligible for mutation, never synthesized."
                    ),
                }
            )
        elif _identity(record).get("tier") == "routed-reference" and stopped is None:
            author.append(record)
        else:
            auto.append(record)
    return auto, author, gaps


def run_calibration(
    records: list[dict[str, Any]] | None = None,
    *,
    auto_placed_records: list[dict[str, Any]] | None = None,
    author_records: list[dict[str, Any]] | None = None,
    threshold_set: dict[str, Any] | None = None,
    reviewer: Callable[[dict[str, Any]], Any] | dict[str, Any] | list[Any] | None = None,
    checklist_items: dict[str, Any] | list[Any] | None = None,
    mutations: list[dict[str, Any]] | None = None,
    classes: list[str] | tuple[str, ...] | set[str] | None = None,
    boards: list[str] | tuple[str, ...] | set[str] | None = None,
    fn_explanations: dict[str, str] | None = None,
    gaps: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run all three calibration methods and build the B3 calibration report."""
    selected_records = list(records or [])
    if classes is not None or boards is not None:
        selected_records = [
            rec
            for rec in selected_records
            if isinstance(rec, dict) and _matches_filters(rec, classes, boards)
        ]
    split_auto, split_author, split_gaps = _split_records(selected_records)
    if auto_placed_records is not None:
        auto_records = list(auto_placed_records)
        if classes is not None or boards is not None:
            auto_records = [
                rec
                for rec in auto_records
                if isinstance(rec, dict) and _matches_filters(rec, classes, boards)
            ]
    else:
        auto_records = split_auto
    if author_records is not None:
        author_list = list(author_records)
        if classes is not None or boards is not None:
            author_list = [
                rec
                for rec in author_list
                if isinstance(rec, dict) and _matches_filters(rec, classes, boards)
            ]
    else:
        author_list = split_author

    method_a = calibrate_downstream_truth(
        auto_records,
        threshold_set=threshold_set,
        reviewer=reviewer,
        checklist_items=checklist_items,
        classes=classes,
        boards=boards,
        fn_explanations=fn_explanations,
    )
    method_b = calibrate_author_layouts(
        author_list,
        threshold_set=threshold_set,
        reviewer=reviewer,
        checklist_items=checklist_items,
        classes=classes,
        boards=boards,
    )
    mutation_entries = [
        entry
        for entry in list(mutations or [])
        if _mutation_entry_matches_filters(entry, classes, boards)
    ]
    mutation_source_records = [rec for rec in selected_records if isinstance(rec, dict)]
    mutation_source_records.extend(rec for rec in auto_records if isinstance(rec, dict))
    mutation_source_records.extend(rec for rec in author_list if isinstance(rec, dict))
    method_c = calibrate_mutations(
        mutation_entries,
        threshold_set=threshold_set,
        reviewer=reviewer,
        checklist_items=checklist_items,
        classes=classes,
        boards=boards,
        records=mutation_source_records,
    )

    verdicts = {
        "downstream_truth_agreement": bool(method_a["passed"]),
        "author_layouts_pass": bool(method_b["passed"]),
        "mutation_negative_control": bool(method_c["passed"]),
    }
    # Keep the canonical key ordering of VERDICT_KEYS.
    verdicts = {key: verdicts[key] for key in VERDICT_KEYS}
    all_passed = all(verdicts[key] is True for key in VERDICT_KEYS)
    status = "adopted" if all_passed else "rejected"
    adopted_version: dict[str, Any] | None
    if all_passed:
        adopted_version = {
            "calibration_schema_version": CALIBRATION_SCHEMA_VERSION,
            "gate_version": GATE_VERSION,
            "rule_set_version": RULE_SET_VERSION,
            "threshold_set_version": threshold_set_version(threshold_set),
            "verdicts": dict(verdicts),
        }
    else:
        adopted_version = None

    classes_report: dict[str, Any] = {}
    mutation_by_class: dict[str, dict[str, int]] = {
        cls: {
            "entries": 0,
            "degraded": 0,
            "control": 0,
            "degraded_pass": 0,  # nosec B105 - schema field, not a secret
            "control_fail": 0,
        }
        for cls in PRODUCT_CLASSES
    }
    for entry in mutation_entries:
        if not isinstance(entry, dict):
            continue
        cls = entry.get("class")
        if not isinstance(cls, str) or cls not in mutation_by_class:
            continue
        mutation_by_class[cls]["entries"] += 1
        if entry.get("kind") == "degraded":
            mutation_by_class[cls]["degraded"] += 1
        elif entry.get("kind") == "control":
            mutation_by_class[cls]["control"] += 1
    for result in method_c["results"]:
        if not isinstance(result, dict):
            continue
        cls = result.get("class")
        if not isinstance(cls, str) or cls not in mutation_by_class:
            continue
        if result.get("kind") == "degraded" and result.get("verdict") == "pass":
            mutation_by_class[cls]["degraded_pass"] += 1
        if result.get("kind") == "control" and result.get("verdict") == "fail":
            mutation_by_class[cls]["control_fail"] += 1

    for cls in PRODUCT_CLASSES:
        a_class = method_a["classes"][cls]
        b_class = method_b["classes"][cls]
        counts = dict(a_class["counts"])
        counts["author_layouts"] = b_class["boards"]
        counts["author_layouts_passed"] = b_class["passed"]
        counts["mutations"] = mutation_by_class[cls]["entries"]
        classes_report[cls] = {
            "counts": counts,
            "confusion": dict(a_class["confusion"]),
            "author_layouts": dict(b_class),
            "mutations": dict(mutation_by_class[cls]),
        }

    all_boards = list(method_a["boards"]) + list(method_b["boards"])
    all_boards.sort(
        key=lambda entry: (
            str(entry.get("method") or ""),
            str(entry.get("class") or ""),
            str(entry.get("board_file") or ""),
        )
    )
    all_gaps = list(gaps or [])
    all_gaps.extend(split_gaps)
    all_gaps.extend(method_a.get("gaps") or [])
    all_gaps.extend(method_b.get("gaps") or [])
    all_gaps.extend(method_c.get("gaps") or [])

    return {
        "schema_version": CALIBRATION_SCHEMA_VERSION,
        "status": status,
        "adopted_version": adopted_version,
        "verdicts": verdicts,
        "classes": classes_report,
        "confusion_overall": dict(method_a["confusion_overall"]),
        "deterministic_precheck_consistency": method_a["deterministic_precheck_consistency"],
        "downstream_truth_agreement": method_a,
        "author_layouts": method_b,
        "mutations": method_c,
        "disagreements": list(method_a["disagreements"]),
        "gaps": _dedupe_gaps(all_gaps),
        "boards": all_boards,
    }


def require_calibration_passed(result: dict[str, Any]) -> None:
    """Raise :class:`GateAdoptionError` unless all three methods passed."""
    if not isinstance(result, dict):
        raise GateAdoptionError("calibration result must be an object")
    verdicts = result.get("verdicts")
    if not isinstance(verdicts, dict):
        raise GateAdoptionError("calibration result is missing verdicts", result=result)
    missing = [key for key in VERDICT_KEYS if key not in verdicts]
    failed = [key for key in VERDICT_KEYS if verdicts.get(key) is not True]
    if (
        result.get("status") != "adopted"
        or result.get("adopted_version") is None
        or missing
        or failed
    ):
        raise GateAdoptionError(
            "gate calibration is rejected: all three methods must pass "
            "(downstream truth agreement, author layouts pass, mutation/negative control)",
            result=result,
        )


# Alias kept as the unified calibration entry point.
calibrate = run_calibration
