"""B3 automatic agent review gate for placement evaluation (plan §4).

The gate has two layers:

* deterministic pre-checks computed from a B2-shaped measurement record
  (hard legality, placement panel, DRC, routing completion, copper quantity
  and the per-class threshold checks derived in B2);
* a bounded agent checklist of six judgement items (``R-ROUTE``, ``R-ESCAPE``,
  ``R-PDN``, ``R-HS``, ``R-THERMAL``, ``R-ASSEMBLY``) whose verdicts must cite
  board-query evidence.

The deterministic pre-checks are never re-judged by the agent.  A
``pass``/``fail`` checklist verdict without valid evidence is downgraded to
``insufficient-evidence``.  ``not-applicable`` is only accepted when board
facts derived by the gate make that item truly inapplicable; otherwise it is
downgraded to ``insufficient-evidence``.  ``insufficient-evidence`` is never
a pass and there is no human review or escalation channel.

Verdict records are persisted through the existing project-version archive
mechanism in :mod:`kcaa.utils.version_manager` (same mechanism as decision 2).
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta
import hashlib
import json
import math
import os
import platform
import subprocess  # nosec B404 -- fixed literal git rev-parse HEAD, no user input
from typing import Any

from kcaa.eval import placement_truth
from kcaa.eval.placement_thresholds import THRESHOLD_SCHEMA_VERSION, extract_metric_value
from kcaa.placement.legality import BLOCKING_RULES, resolve_edge_clearance_mm
from kcaa.utils import version_manager
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.project_resolution import find_project_file
from kcaa.utils.sexp_utils import sym_str as _sym

VERDICT_SCHEMA_VERSION = "b3-verdict-v1"
GATE_VERSION = "b3-agent-gate-v1"
RULE_SET_VERSION = "b3-rule-set-v1"

CHECKLIST_IDS = ("R-ROUTE", "R-ESCAPE", "R-PDN", "R-HS", "R-THERMAL", "R-ASSEMBLY")

CHECKLIST_SPECS: dict[str, dict[str, Any]] = {
    "R-ROUTE": {
        "question": (
            "Are crowded regions still routable beyond the deterministic density/completion checks?"
        ),
        "evidence_tools": [
            "score_placement",
            "get_ratsnest",
            "pcb_get_length_report",
            "list_tracks",
            "list_vias",
            "list_zones",
            "get_board_info",
        ],
        "criterion": (
            "The numeric peak_density threshold and routing completion are decided "
            "deterministically; pass when cited obstacle/net/fanout geometry leaves "
            "routing channels for all nets and shows no unavoidable blockage; fail "
            "when a hotspot combines with obstacles/fanout shortage that prevents "
            "completion."
        ),
    },
    "R-ESCAPE": {
        "question": (
            "Do BGA and connector footprints have space and copper access for escape "
            "routing / fanout beyond deterministic legality?"
        ),
        "evidence_tools": [
            "list_footprints",
            "get_footprint",
            "get_footprint_bbox",
            "get_board_bounding_box",
            "get_board_outline",
            "list_tracks",
            "list_vias",
            "score_placement",
        ],
        "criterion": (
            "Deterministic legality findings are excluded; pass when evidence shows "
            "adjacent free space or demonstrated fanout on the relevant layers for "
            "every BGA/connector; fail when evidence shows insufficient escape "
            "channel/fanout access beyond any deterministic rule finding."
        ),
    },
    "R-PDN": {
        "question": (
            "Is the power/return-path topology plausible beyond the deterministic "
            "decap-distance threshold?"
        ),
        "evidence_tools": [
            "score_placement",
            "get_ratsnest",
            "list_nets",
            "get_footprint",
            "list_zones",
            "pcb_get_length_report",
        ],
        "criterion": (
            "The numeric decap_proximity_mm condition is decided by the deterministic "
            "threshold check and is not re-judged here; pass when cited evidence "
            "shows a plausible return path and supply-pad topology with no obvious "
            "long detour or isolated power pin; fail when cited evidence shows a "
            "broken or implausible return path."
        ),
    },
    "R-HS": {
        "question": (
            "Are high-speed and differential nets placed compactly and symmetrically "
            "beyond the deterministic length/skew thresholds?"
        ),
        "evidence_tools": [
            "list_nets",
            "pcb_get_length_report",
            "score_placement",
            "get_ratsnest",
            "pcb_get_impedance",
        ],
        "criterion": (
            "The numeric skew_mm/uncoupled_mm conditions are decided by the "
            "deterministic thresholds/length report and are not re-judged here; pass "
            "when cited evidence shows compact, symmetric placement/pair orientation "
            "with no crossing-forced detour or symmetry break; fail when placement "
            "symmetry or compactness is clearly broken."
        ),
    },
    "R-THERMAL": {
        "question": (
            "Are heat-dissipating components spread with enough clearance and copper "
            "access to avoid concentrating heat?"
        ),
        "evidence_tools": [
            "list_footprints",
            "get_footprint",
            "get_footprint_bbox",
            "score_placement",
            "get_board_bounding_box",
            "list_zones",
            "list_tracks",
        ],
        "criterion": (
            "Pass when high-dissipation parts are not clustered without spread or "
            "copper access; fail when multiple heat sources share a crowded hotspot "
            "with no thermal spreading evidence. No thermal solver exists in-repo; "
            "agent judgement."
        ),
    },
    "R-ASSEMBLY": {
        "question": (
            "Are footprints, connectors and test points accessible for assembly, rework and test?"
        ),
        "evidence_tools": [
            "list_footprints",
            "get_footprint_bbox",
            "get_board_outline",
            "get_board_bounding_box",
            "list_nets",
            "score_placement",
            "export_pcb_layer_image",
        ],
        "criterion": (
            "Pass when connectors/test points are accessible at the board edge, "
            "mating faces are unobstructed and no footprint blocks assembly/rework "
            "access; fail when cited geometry shows inaccessible parts or blocked "
            "mating/test points."
        ),
    },
}

DETERMINISTIC_PRECHECK_NAMES = (
    "legality",
    "panel",
    "drc",
    "routing_completion",
    "copper_quantity",
    "threshold_checks",
)

_ALLOWED_VERDICTS = ("pass", "fail", "insufficient-evidence", "not-applicable")
_ALLOWED_VERDICT_SET = frozenset(_ALLOWED_VERDICTS)


class ChecklistError(ValueError):
    """Raised when a checklist payload violates the six-item contract."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _project_commit() -> str | None:
    try:
        result = subprocess.run(  # nosec B603 B607 -- fixed literal git command
            ["git", "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value or None


def _kicad_cli_version() -> str | None:
    try:
        from kcaa.utils.kicad_cli import get_kicad_version

        return get_kicad_version()
    except Exception:  # noqa: BLE001 - record null rather than failing the gate
        return None


def _threshold_spec(threshold_set: Any) -> dict[str, Any] | None:
    if not isinstance(threshold_set, dict):
        return None
    nested = threshold_set.get("threshold_record")
    if isinstance(nested, dict):
        return nested
    return threshold_set


def threshold_set_version(threshold_set: Any) -> str | None:
    """Return the threshold record's project version id or schema version."""
    spec = _threshold_spec(threshold_set)
    if not isinstance(spec, dict):
        return None
    version_id = spec.get("project_version_id")
    if isinstance(version_id, str) and version_id:
        return version_id
    schema = spec.get("schema_version")
    if isinstance(schema, str) and schema:
        return schema
    return None


# ---------------------------------------------------------------------------
# Deterministic pre-checks
# ---------------------------------------------------------------------------


def _legality_precheck(record: dict[str, Any]) -> dict[str, Any]:
    legality = record.get("legality")
    if not isinstance(legality, dict):
        return {
            "pass": None,  # nosec B105 - schema field, not a secret
            "applicability": "unavailable",
            "reason": "legality_measurement_unavailable",
            "blocking_rules": sorted(BLOCKING_RULES),
            "blocking_violations": [],
            "blocking_count": 0,
            "diagnostic_violations": [],
            "diagnostic_count": 0,
            "violations": [],
            "gate_passed": None,
            "edge_clearance_mm": None,
            "outline_mode": None,
        }
    violations = legality.get("violations")
    gate_passed = legality.get("gate_passed")
    if isinstance(violations, list):
        blocking: list[dict[str, Any]] = []
        diagnostic: list[dict[str, Any]] = []
        for entry in violations:
            if not isinstance(entry, dict):
                continue
            if entry.get("rule") in BLOCKING_RULES:
                blocking.append(copy.deepcopy(entry))
            else:
                diagnostic.append(copy.deepcopy(entry))
        passed = bool(not blocking and gate_passed is not False)
        applicability = "measured"
        reason = None
    elif isinstance(gate_passed, bool):
        blocking = []
        diagnostic = []
        passed = bool(gate_passed)
        applicability = "partial"
        reason = "violations_unavailable"
    else:
        return {
            "pass": None,  # nosec B105 - schema field, not a secret
            "applicability": "unavailable",
            "reason": "legality_measurement_unavailable",
            "blocking_rules": sorted(BLOCKING_RULES),
            "blocking_violations": [],
            "blocking_count": 0,
            "diagnostic_violations": [],
            "diagnostic_count": 0,
            "violations": [],
            "gate_passed": None,
            "edge_clearance_mm": legality.get("edge_clearance_mm"),
            "outline_mode": legality.get("outline_mode"),
        }
    return {
        "pass": passed,
        "applicability": applicability,
        "reason": reason,
        "blocking_rules": sorted(BLOCKING_RULES),
        "blocking_violations": blocking,
        "blocking_count": len(blocking),
        "diagnostic_violations": diagnostic,
        "diagnostic_count": len(diagnostic),
        "violations": copy.deepcopy(violations) if isinstance(violations, list) else [],
        "gate_passed": gate_passed,
        "edge_clearance_mm": legality.get("edge_clearance_mm"),
        "outline_mode": legality.get("outline_mode"),
    }


def _panel_payload(record: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    panel = record.get("panel")
    if not isinstance(panel, dict):
        return None, {}
    score = panel.get("score_placement")
    if isinstance(score, dict):
        return score, panel
    # Already a raw score_placement payload.
    if any(
        key in panel
        for key in ("congestion", "hpwl_weighted_mm", "decap_proximity_mm", "objective")
    ):
        return panel, panel
    return None, panel


def _panel_precheck(record: dict[str, Any]) -> dict[str, Any]:
    score, panel_meta = _panel_payload(record)
    if not isinstance(score, dict) or not score:
        return {
            "pass": None,  # nosec B105 - schema field, not a secret
            "applicability": "unavailable",
            "reason": "panel_not_measured",
            "callable": panel_meta.get("callable"),
            "metrics": {},
            "worst_contributors": [],
            "indicators_present": False,
        }
    if panel_meta.get("applicability") in ("not_run", "unavailable"):
        return {
            "pass": None,  # nosec B105 - schema field, not a secret
            "applicability": "unavailable",
            "reason": f"panel_{panel_meta.get('applicability')}",
            "callable": panel_meta.get("callable"),
            "metrics": {},
            "worst_contributors": [],
            "indicators_present": False,
        }
    congestion = score.get("congestion")
    congestion = congestion if isinstance(congestion, dict) else {}
    metrics = {
        "peak_density": congestion.get("peak_density"),
        "mean_density": congestion.get("mean_density"),
        "hotspot_x": congestion.get("hotspot_x"),
        "hotspot_y": congestion.get("hotspot_y"),
        "peak_component_count": congestion.get("peak_component_count"),
        "decap_proximity_mm": score.get("decap_proximity_mm"),
        "hpwl_mm": score.get("hpwl_mm"),
        "hpwl_weighted_mm": score.get("hpwl_weighted_mm"),
        "J": score.get("objective"),
    }
    return {
        "pass": True,  # nosec B105 - schema field, not a secret
        "applicability": "measured",
        "reason": None,
        "callable": panel_meta.get("callable") or "score_placement",
        "metrics": metrics,
        "objective_terms": copy.deepcopy(score.get("objective_terms"))
        if isinstance(score.get("objective_terms"), dict)
        else None,
        "worst_contributors": copy.deepcopy(score.get("worst_contributors"))
        if isinstance(score.get("worst_contributors"), list)
        else [],
        "indicators_present": isinstance(score.get("indicators"), dict),
    }


def _drc_entry(drc_record: Any, phase: str) -> dict[str, Any]:
    if not isinstance(drc_record, dict) or not drc_record:
        return {
            "pass": None,  # nosec B105 - schema field, not a secret
            "applicability": "unavailable",
            "reason": f"no_{phase}_drc",
            "callable": None,
            "success": None,
            "error_count": None,
            "warning_count": None,
            "violation_count": None,
            "exclusion_count": None,
        }
    success = drc_record.get("success")
    error_count = drc_record.get("error_count")
    warning_count = drc_record.get("warning_count")
    violation_count = drc_record.get("violation_count")
    exclusion_count = drc_record.get("exclusion_count")
    valid_error = _is_int(error_count) and error_count >= 0
    if success is False or not valid_error:
        reason = drc_record.get("error") if isinstance(drc_record.get("error"), str) else None
        if not reason:
            reason = "drc_failed" if success is False else f"{phase}_drc_error_count_unavailable"
        return {
            "pass": None,  # nosec B105 - schema field, not a secret
            "applicability": "unavailable",
            "reason": reason,
            "callable": drc_record.get("callable"),
            "success": success,
            "error_count": error_count if valid_error else None,
            "warning_count": warning_count if _is_int(warning_count) else None,
            "violation_count": violation_count if _is_int(violation_count) else None,
            "exclusion_count": exclusion_count if _is_int(exclusion_count) else None,
        }
    return {
        "pass": error_count == 0,
        "applicability": "measured",
        "reason": None,
        "callable": drc_record.get("callable"),
        "success": success if isinstance(success, bool) else None,
        "error_count": error_count,
        "warning_count": warning_count if _is_int(warning_count) else None,
        "violation_count": violation_count if _is_int(violation_count) else None,
        "exclusion_count": exclusion_count if _is_int(exclusion_count) else None,
    }


def _drc_precheck(record: dict[str, Any]) -> dict[str, Any]:
    drc = record.get("drc")
    drc = drc if isinstance(drc, dict) else {}
    pre = _drc_entry(drc.get("pre_route"), "pre_route")
    post = _drc_entry(drc.get("post_route"), "post_route")
    return {
        "pre_route": pre,
        "post_route": post,
        "pass": post["pass"],
        "applicability": post["applicability"],
        "reason": post.get("reason") if post["pass"] is None else None,
    }


def _routing_completion_precheck(record: dict[str, Any]) -> dict[str, Any]:
    routing = record.get("routing")
    routing = routing if isinstance(routing, dict) else {}
    ratsnest = routing.get("ratsnest")
    base = {
        "callable": "get_ratsnest",
        "fully_routed": None,
        "unconnected_count": None,
        "routing_state": routing.get("state"),
        "routing_applicability": routing.get("applicability"),
    }
    if not isinstance(ratsnest, dict):
        return {
            **base,
            "pass": None,  # nosec B105 - schema field, not a secret
            "applicability": "unavailable",
            "reason": "missing_ratsnest",
        }
    fully_routed = ratsnest.get("fully_routed")
    unconnected = ratsnest.get("unconnected_count")
    base["fully_routed"] = fully_routed if isinstance(fully_routed, bool) else None
    base["unconnected_count"] = unconnected if _is_int(unconnected) else None
    fully_bool = isinstance(fully_routed, bool)
    unconnected_int = _is_int(unconnected) and unconnected >= 0
    if fully_bool and fully_routed is False or (unconnected_int and unconnected != 0):
        return {
            **base,
            "pass": False,  # nosec B105 - schema field, not a secret
            "applicability": "measured" if fully_bool and unconnected_int else "partial",
            "reason": None,
        }
    if fully_bool and fully_routed is True and unconnected_int and unconnected == 0:
        return {
            **base,
            "pass": True,  # nosec B105 - schema field, not a secret
            "applicability": "measured",
            "reason": None,
        }
    reasons = []
    if not fully_bool:
        reasons.append("fully_routed_unavailable")
    if not unconnected_int:
        reasons.append("unconnected_count_unavailable")
    return {
        **base,
        "pass": None,  # nosec B105 - schema field, not a secret
        "applicability": "unavailable",
        "reason": ",".join(reasons) or "routing_completion_unavailable",
    }


def _copper_unavailability_reasons(copper: dict[str, Any]) -> list[dict[str, Any]]:
    reasons: list[dict[str, Any]] = []
    per_net = copper.get("per_net")
    if not isinstance(per_net, list):
        return reasons
    for net in per_net:
        if not isinstance(net, dict):
            continue
        unrouted_reason = net.get("unrouted_reason")
        length_reason = net.get("length_unavailable_reason")
        if unrouted_reason is None and length_reason is None:
            continue
        reasons.append(
            {
                "net": net.get("name"),
                "unrouted": net.get("unrouted"),
                "unrouted_reason": unrouted_reason,
                "length_unavailable_reason": length_reason,
            }
        )
    return reasons


def _copper_quantity_precheck(record: dict[str, Any]) -> dict[str, Any]:
    copper = record.get("copper")
    copper = copper if isinstance(copper, dict) else {}
    totals = copper.get("totals")
    unavailable_reasons = _copper_unavailability_reasons(copper)
    per_net = copper.get("per_net")
    unrouted_with_reason: list[dict[str, Any]] = []
    if isinstance(per_net, list):
        for net in per_net:
            if not isinstance(net, dict):
                continue
            reason = net.get("unrouted_reason")
            if net.get("unrouted") is True and isinstance(reason, str) and reason.strip():
                unrouted_with_reason.append({"net": net.get("name"), "unrouted_reason": reason})
    copper_error = copper.get("error")
    copper_errors = copper.get("errors")
    has_copper_error = bool(copper_error) or bool(copper_errors)
    base: dict[str, Any] = {
        "length_mm": None,
        "copper_length_mm": None,
        "delay_ps": None,
        "routed_nets": None,
        "unrouted_nets": None,
        "via_count": copper.get("via_count"),
        "unavailable_reasons": unavailable_reasons,
        "unrouted_with_reason": unrouted_with_reason,
        "notes": (
            f"{len(unavailable_reasons)} net reason field(s) recorded"
            if unavailable_reasons
            else None
        ),
    }
    if has_copper_error:
        reason = copper_error if isinstance(copper_error, str) and copper_error else copper_errors
        return {
            **base,
            "pass": False,  # nosec B105 - schema field, not a secret
            "applicability": "measured",
            "reason": f"copper_error:{reason}",
        }
    if unrouted_with_reason:
        names = ", ".join(str(entry["net"]) for entry in unrouted_with_reason)
        return {
            **base,
            "pass": False,  # nosec B105 - schema field, not a secret
            "applicability": "measured",
            "reason": f"unrouted_net_with_reason:{names}",
        }
    if not isinstance(totals, dict):
        return {
            **base,
            "pass": None,  # nosec B105 - schema field, not a secret
            "applicability": "unavailable",
            "reason": "missing_copper_totals",
        }
    length = totals.get("length_mm")
    copper_length = totals.get("copper_length_mm")
    unrouted = totals.get("unrouted_nets")
    base.update(
        {
            "length_mm": length if _finite_number(length) is not None else None,
            "copper_length_mm": (
                copper_length if _finite_number(copper_length) is not None else None
            ),
            "delay_ps": totals.get("delay_ps"),
            "routed_nets": totals.get("routed_nets")
            if _is_int(totals.get("routed_nets"))
            else None,
            "unrouted_nets": unrouted if _is_int(unrouted) else None,
        }
    )
    if length is None or copper_length is None or not _is_int(unrouted):
        missing = []
        if length is None:
            missing.append("length_mm")
        if copper_length is None:
            missing.append("copper_length_mm")
        if not _is_int(unrouted):
            missing.append("unrouted_nets")
        return {
            **base,
            "pass": None,  # nosec B105 - schema field, not a secret
            "applicability": "unavailable",
            "reason": "missing_copper_totals:" + ",".join(missing),
        }
    length_value = _finite_number(length)
    copper_value = _finite_number(copper_length)
    if length_value is None or copper_value is None:
        return {
            **base,
            "pass": False,  # nosec B105 - schema field, not a secret
            "applicability": "measured",
            "reason": "non_finite_copper_length",
        }
    return {
        **base,
        "pass": unrouted == 0,
        "applicability": "measured",
        "reason": None if unrouted == 0 else f"unrouted_nets:{unrouted}",
    }


def build_threshold_checks(
    record: dict[str, Any],
    corpus_class: str | None = None,
    threshold_set: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate the B2 per-class metric thresholds for *record*.

    ``threshold is None`` or ``status`` in ``{"unavailable", "non_discriminative"}``
    yields ``pass=None, applicability="not_thresholded"`` (not a failure).
    A thresholded metric without a measured value yields ``pass=None`` with
    ``applicability="unavailable"`` (not a pass).
    """

    def _unavailable(reason: str, metric: str | None = None) -> dict[str, Any]:
        return {
            "metric": metric,
            "value": None,
            "threshold": None,
            "direction": None,
            "pass": None,  # nosec B105 - schema field, not a secret
            "applicability": "unavailable",
            "reason": reason,
        }

    record = record if isinstance(record, dict) else {}
    identity = record.get("corpus_identity")
    identity = identity if isinstance(identity, dict) else {}
    if corpus_class is None:
        corpus_class = identity.get("class") or identity.get("corpus_class")
    spec_record = _threshold_spec(threshold_set)
    if not isinstance(corpus_class, str) or not corpus_class:
        return [_unavailable("missing_corpus_class")]
    if not isinstance(spec_record, dict):
        return [_unavailable("missing_threshold_set")]
    classes = spec_record.get("classes")
    if not isinstance(classes, dict):
        return [_unavailable("missing_threshold_set_classes")]
    class_entry = classes.get(corpus_class)
    if not isinstance(class_entry, dict):
        return [_unavailable(f"missing_class_entry:{corpus_class}")]
    metrics = class_entry.get("metrics")
    if not isinstance(metrics, dict) or not metrics:
        return [_unavailable(f"missing_class_metrics:{corpus_class}")]

    checks: list[dict[str, Any]] = []
    for metric_name in sorted(metrics):
        metric_spec = metrics[metric_name]
        if not isinstance(metric_spec, dict):
            checks.append(_unavailable("invalid_metric_threshold", metric_name))
            continue
        direction = metric_spec.get("direction")
        threshold = metric_spec.get("threshold")
        status = metric_spec.get("status")
        try:
            value = extract_metric_value(record, metric_name)
        except KeyError:
            value = None
            unknown_metric = True
        else:
            unknown_metric = False
        if threshold is None or status in ("unavailable", "non_discriminative"):
            reason = metric_spec.get("reason") or (
                "threshold_not_derived" if threshold is None else f"status_{status}"
            )
            checks.append(
                {
                    "metric": metric_name,
                    "value": None if unknown_metric else value,
                    "threshold": threshold,
                    "direction": direction,
                    "pass": None,  # nosec B105 - schema field, not a secret
                    "applicability": "not_thresholded",
                    "status": status,
                    "reason": reason,
                }
            )
            continue
        if unknown_metric:
            checks.append(
                {
                    **_unavailable("unknown_metric", metric_name),
                    "threshold": threshold,
                    "direction": direction,
                    "status": status,
                }
            )
            continue
        if value is None:
            checks.append(
                {
                    "metric": metric_name,
                    "value": None,
                    "threshold": threshold,
                    "direction": direction,
                    "pass": None,  # nosec B105 - schema field, not a secret
                    "applicability": "unavailable",
                    "status": status,
                    "reason": "missing_value",
                }
            )
            continue
        passed: bool | None
        reason: str | None = None
        if direction == "lower_is_better":
            value_number = _finite_number(value)
            threshold_number = _finite_number(threshold)
            if value_number is None or threshold_number is None:
                passed = None
                reason = "non_numeric_value_or_threshold"
            else:
                passed = value_number <= threshold_number
        elif direction == "higher_is_better":
            value_number = _finite_number(value)
            threshold_number = _finite_number(threshold)
            if value_number is None or threshold_number is None:
                passed = None
                reason = "non_numeric_value_or_threshold"
            else:
                passed = value_number >= threshold_number
        elif direction == "binary":
            if not isinstance(value, bool) or not isinstance(threshold, bool):
                passed = None
                reason = "non_binary_value_or_threshold"
            else:
                passed = value == threshold
        else:
            passed = None
            reason = f"unknown_direction:{direction}"
        checks.append(
            {
                "metric": metric_name,
                "value": value,
                "threshold": threshold,
                "direction": direction,
                "pass": passed,
                "applicability": "measured" if passed is not None else "unavailable",
                "status": status,
                "reason": reason,
            }
        )
    return checks


def build_deterministic_prechecks(
    record: dict[str, Any],
    corpus_class: str | None = None,
    threshold_set: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the six deterministic pre-checks from a B2-shaped record."""
    record = record if isinstance(record, dict) else {}
    return {
        "legality": _legality_precheck(record),
        "panel": _panel_precheck(record),
        "drc": _drc_precheck(record),
        "routing_completion": _routing_completion_precheck(record),
        "copper_quantity": _copper_quantity_precheck(record),
        "threshold_checks": build_threshold_checks(
            record, corpus_class=corpus_class, threshold_set=threshold_set
        ),
    }


def _threshold_checks_status(checks: Any) -> tuple[bool | None, bool]:
    """Return ``(pass, applicable)`` for the threshold_checks list."""
    if not isinstance(checks, list) or not checks:
        return None, True
    applicable = [entry for entry in checks if isinstance(entry, dict)]
    applicable = [entry for entry in applicable if entry.get("applicability") != "not_thresholded"]
    if not applicable:
        return None, False
    values = [entry.get("pass") for entry in applicable]
    if any(value is False for value in values):
        return False, True
    if any(value is not True for value in values):
        return None, True
    return True, True


def _precheck_pass(name: str, payload: Any) -> tuple[bool | None, bool]:
    """Return ``(pass_value, applicable)`` for one deterministic pre-check."""
    if name == "threshold_checks":
        return _threshold_checks_status(payload)
    if not isinstance(payload, dict):
        return None, True
    passed = payload.get("pass")
    if passed not in (True, False):
        passed = None
    applicable = payload.get("applicability") != "not_applicable"
    return passed, applicable


# ---------------------------------------------------------------------------
# Checklist validation, applicability and aggregation
# ---------------------------------------------------------------------------


def derive_applicability(record: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return documented board-fact applicability predicates for the checklist.

    Two predicates are defined; everything else defaults to applicable and a
    predicate with unavailable board facts also defaults to applicable:

    * ``R-HS`` is not applicable when the record reports no differential pairs
      (``copper.pairs.applicability == "no_pairs"`` or ``pair_count == 0``).
    * ``R-ESCAPE`` is not applicable when the record's optional
      ``board_facts`` block shows no footprint with at least 32 pads and no
      connector footprint.  Without ``board_facts`` data the item stays
      applicable.
    """
    record = record if isinstance(record, dict) else {}
    out = {item_id: {"applicable": True, "reason": None} for item_id in CHECKLIST_IDS}

    copper = record.get("copper")
    pairs = copper.get("pairs") if isinstance(copper, dict) else None
    if isinstance(pairs, dict):
        pair_count = pairs.get("pair_count")
        if pairs.get("applicability") == "no_pairs" or (_is_int(pair_count) and pair_count == 0):
            out["R-HS"] = {
                "applicable": False,
                "reason": "no_differential_pairs_on_board",
            }

    facts = record.get("board_facts")
    if isinstance(facts, dict):
        max_pads: int | None = None
        any_connector: bool | None = None
        raw_max = facts.get("max_footprint_pad_count")
        if _is_int(raw_max) and raw_max >= 0:
            max_pads = raw_max
        if isinstance(facts.get("has_connector"), bool):
            any_connector = bool(facts["has_connector"])
        footprints = facts.get("footprints")
        if isinstance(footprints, list):
            pad_counts: list[int] = []
            connector_seen = False
            for footprint in footprints:
                if not isinstance(footprint, dict):
                    continue
                pad_count = footprint.get("pad_count")
                if _is_int(pad_count) and pad_count >= 0:
                    pad_counts.append(pad_count)
                if footprint.get("is_connector") is True or footprint.get("connector") is True:
                    connector_seen = True
            if pad_counts:
                computed_max = max(pad_counts)
                max_pads = computed_max if max_pads is None else max(max_pads, computed_max)
            if any_connector is None:
                any_connector = connector_seen
        if max_pads is not None and max_pads < 32 and not any_connector:
            out["R-ESCAPE"] = {
                "applicable": False,
                "reason": "no_bga_or_connector_footprint",
            }
    return out


def _normalize_applicability_entry(value: Any) -> tuple[bool | None, str | None]:
    if isinstance(value, bool):
        return value, None
    if isinstance(value, str):
        return bool(value), None if value else "not_applicable"
    if isinstance(value, dict):
        applicable = value.get("applicable")
        reason = value.get("reason")
        if isinstance(applicable, bool):
            return applicable, reason if isinstance(reason, str) else None
        if isinstance(reason, str) and reason:
            return False, reason
    return None, None


def _clean_evidence(raw: Any) -> tuple[list[dict[str, Any]], list[str]]:
    if raw is None:
        return [], ["evidence_missing"]
    if not isinstance(raw, list):
        return [], ["evidence_must_be_a_list"]
    cleaned: list[dict[str, Any]] = []
    problems: list[str] = []
    for entry in raw:
        if not isinstance(entry, dict):
            problems.append("evidence_entry_not_object")
            continue
        tool = entry.get("tool")
        field = entry.get("field")
        cleaned.append({"tool": tool, "field": field, "value": entry.get("value")})
        if not isinstance(tool, str) or not tool.strip():
            problems.append("evidence_tool_missing")
        if not isinstance(field, str) or not field.strip():
            problems.append("evidence_field_missing")
    return cleaned, problems


def validate_checklist(
    items: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    *,
    applicability: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Validate and normalize the six-item checklist.

    Unknown or duplicate ids (including deterministic pre-check names) raise
    :class:`ChecklistError`.  Missing items become ``insufficient-evidence``.
    Evidence-free ``pass``/``fail`` assertions and evidence citing a tool not
    allowed for that item are downgraded to ``insufficient-evidence``.
    ``not-applicable`` is only honoured when board facts make the item truly
    inapplicable (``derive_applicability``); otherwise it is downgraded to
    ``insufficient-evidence`` with a clear note and never removes the item
    from the aggregate verdict.
    """
    if items is None:
        items = []
    if not isinstance(items, (list, tuple)):
        raise ChecklistError("checklist items must be a list of item objects")
    applicability = applicability or {}
    seen: dict[str, dict[str, Any]] = {}
    for index, raw_item in enumerate(items):
        if not isinstance(raw_item, dict):
            raise ChecklistError(f"checklist item {index} must be an object")
        item_id = raw_item.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise ChecklistError(f"checklist item {index} has no id")
        if item_id in DETERMINISTIC_PRECHECK_NAMES:
            raise ChecklistError(
                f"{item_id} is a deterministic pre-check and is not a checklist item"
            )
        if item_id not in CHECKLIST_SPECS:
            raise ChecklistError(f"unknown checklist item id: {item_id}")
        if item_id in seen:
            raise ChecklistError(f"duplicate checklist item id: {item_id}")
        verdict = raw_item.get("verdict")
        if verdict not in _ALLOWED_VERDICT_SET:
            raise ChecklistError(f"invalid verdict for {item_id}: {verdict!r}")
        seen[item_id] = raw_item

    normalized: list[dict[str, Any]] = []
    for item_id in CHECKLIST_IDS:
        spec = CHECKLIST_SPECS[item_id]
        raw_item = seen.get(item_id)
        derived_applicable, derived_reason = _normalize_applicability_entry(
            applicability.get(item_id)
        )
        if raw_item is None:
            if derived_applicable is False:
                normalized.append(
                    {
                        "id": item_id,
                        "applicable": False,
                        "verdict": "not-applicable",
                        "evidence": [],
                        "criterion": spec["criterion"],
                        "notes": derived_reason or "not applicable by board fact",
                    }
                )
            else:
                normalized.append(
                    {
                        "id": item_id,
                        "applicable": True,
                        "verdict": "insufficient-evidence",
                        "evidence": [],
                        "criterion": spec["criterion"],
                        "notes": "missing checklist item",
                    }
                )
            continue

        verdict = raw_item["verdict"]
        raw_evidence = raw_item.get("evidence", [])
        cleaned_evidence, evidence_problems = _clean_evidence(raw_evidence)
        notes = raw_item.get("notes")
        notes_text = notes.strip() if isinstance(notes, str) else ""
        allowed_tools = set(spec["evidence_tools"])

        if derived_applicable is False:
            normalized.append(
                {
                    "id": item_id,
                    "applicable": False,
                    "verdict": "not-applicable",
                    "evidence": cleaned_evidence,
                    "criterion": spec["criterion"],
                    "notes": notes_text or derived_reason or "not applicable by board fact",
                }
            )
            continue

        applicable = True
        final_verdict = verdict
        reasons: list[str] = []

        if verdict == "not-applicable":
            final_verdict = "insufficient-evidence"
            reasons.append("not-applicable not supported by board facts")
            if not notes_text:
                reasons.append("not-applicable requires non-empty notes")
        elif verdict in ("pass", "fail"):
            if not cleaned_evidence or "evidence_missing" in evidence_problems:
                final_verdict = "insufficient-evidence"
                reasons.append("pass/fail require at least one evidence entry")
            elif evidence_problems:
                final_verdict = "insufficient-evidence"
                reasons.append("invalid evidence: " + ",".join(sorted(set(evidence_problems))))
            else:
                bad_tools = sorted(
                    {
                        str(entry.get("tool"))
                        for entry in cleaned_evidence
                        if entry.get("tool") not in allowed_tools
                    }
                )
                if bad_tools:
                    final_verdict = "insufficient-evidence"
                    reasons.append(
                        f"evidence tool not allowed for {item_id}: {', '.join(bad_tools)}"
                    )
        elif verdict == "insufficient-evidence":
            if not cleaned_evidence and evidence_problems:
                # Evidence is optional for insufficient-evidence; keep notes only.
                cleaned_evidence = []

        if reasons:
            combined = "; ".join(part for part in (notes_text, "; ".join(reasons)) if part)
            notes_text = combined

        normalized.append(
            {
                "id": item_id,
                "applicable": applicable,
                "verdict": final_verdict,
                "evidence": cleaned_evidence,
                "criterion": spec["criterion"],
                "notes": notes_text or None,
            }
        )
    return normalized


def _aggregate_normalized(
    prechecks: dict[str, Any] | None,
    normalized_items: list[dict[str, Any]],
) -> str:
    prechecks = prechecks if isinstance(prechecks, dict) else {}
    statuses = {
        name: _precheck_pass(name, prechecks.get(name)) for name in DETERMINISTIC_PRECHECK_NAMES
    }
    if any(passed is False and applicable for passed, applicable in statuses.values()):
        return "fail"
    if any(item["applicable"] and item["verdict"] == "fail" for item in normalized_items):
        return "fail"
    if any(passed is None and applicable for passed, applicable in statuses.values()):
        return "insufficient-evidence"
    if any(item["applicable"] and item["verdict"] != "pass" for item in normalized_items):
        return "insufficient-evidence"
    return "pass"


def aggregate_verdict(
    prechecks: dict[str, Any] | None,
    items: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    *,
    applicability: dict[str, Any] | None = None,
) -> str:
    """Aggregate deterministic pre-checks and checklist items into the verdict.

    Any deterministic failure or applicable item failure yields ``fail``.
    Otherwise any applicable pre-check with ``pass is None`` or applicable
    item with ``insufficient-evidence`` yields ``insufficient-evidence``.
    ``not-applicable`` items are excluded and never counted as a pass.
    """
    normalized = validate_checklist(items, applicability=applicability)
    return _aggregate_normalized(prechecks, normalized)


# ---------------------------------------------------------------------------
# Verdict record and persistence
# ---------------------------------------------------------------------------


def _identity_from_record(
    record: dict[str, Any],
    *,
    corpus_class: str | None,
    board_sha256: str | None,
    board_file: str | None,
    project_version_id: str | None,
) -> dict[str, Any]:
    identity = record.get("corpus_identity")
    identity = identity if isinstance(identity, dict) else {}
    run = record.get("run_identity")
    run = run if isinstance(run, dict) else {}
    clazz = corpus_class or identity.get("class") or identity.get("corpus_class")
    sha = board_sha256 or identity.get("sha256") or record.get("board_sha256")
    kcaa_commit = run.get("kcaa_commit")
    if not isinstance(kcaa_commit, str) or not kcaa_commit:
        kcaa_commit = _project_commit()
    kicad_cli = run.get("kicad_cli")
    if not isinstance(kicad_cli, str) or not kicad_cli:
        kicad_cli = _kicad_cli_version()
    python_version = run.get("python")
    if not isinstance(python_version, str) or not python_version:
        python_version = platform.python_version()
    if project_version_id is None:
        project_version_id = record.get("project_version_id")
    return {
        "board_file": board_file if board_file is not None else identity.get("board_file"),
        "corpus_class": clazz,
        "corpus_family": identity.get("family") or identity.get("corpus_family"),
        "corpus_tier": identity.get("tier") or identity.get("corpus_tier"),
        "board_sha256": sha,
        "repository": identity.get("repository"),
        "commit": identity.get("commit"),
        "licence": identity.get("licence") or identity.get("license"),
        "kcaa_commit": kcaa_commit,
        "kicad_cli": kicad_cli,
        "python": python_version,
        "project_version_id": project_version_id,
    }


def build_verdict_record(
    record: dict[str, Any],
    items: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    *,
    corpus_class: str | None = None,
    threshold_set: dict[str, Any] | None = None,
    prechecks: dict[str, Any] | None = None,
    project_version_id: str | None = None,
    board_sha256: str | None = None,
    board_file: str | None = None,
    applicability: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the §4.7 structured verdict record."""
    record = record if isinstance(record, dict) else {}
    identity = record.get("corpus_identity")
    identity = identity if isinstance(identity, dict) else {}
    clazz = corpus_class or identity.get("class") or identity.get("corpus_class")
    if prechecks is None:
        prechecks = build_deterministic_prechecks(
            record, corpus_class=clazz, threshold_set=threshold_set
        )
    derived_applicability = (
        applicability if applicability is not None else derive_applicability(record)
    )
    normalized_items = validate_checklist(items, applicability=derived_applicability)
    overall = _aggregate_normalized(prechecks, normalized_items)
    verdict_identity = _identity_from_record(
        record,
        corpus_class=clazz,
        board_sha256=board_sha256,
        board_file=board_file,
        project_version_id=project_version_id,
    )
    corpus_version = record.get("corpus_version")
    if not isinstance(corpus_version, dict):
        corpus_version = {
            "board_sha256": verdict_identity["board_sha256"],
            "commit": verdict_identity["commit"],
        }
    spec = _threshold_spec(threshold_set)
    if spec is not None:
        threshold_schema = spec.get("schema_version")
    else:
        threshold_schema = THRESHOLD_SCHEMA_VERSION if threshold_set else None
    return {
        "schema_version": VERDICT_SCHEMA_VERSION,
        "identity": verdict_identity,
        "gate": {
            "gate_version": GATE_VERSION,
            "rule_set_version": RULE_SET_VERSION,
            "threshold_set_version": threshold_set_version(threshold_set),
            "threshold_set_schema": threshold_schema,
            "corpus_version": copy.deepcopy(corpus_version),
        },
        "deterministic_prechecks": copy.deepcopy(prechecks),
        "items": normalized_items,
        "overall_verdict": overall,
    }


def _next_version_id(project_file: str) -> str:
    existing = {entry["id"] for entry in version_manager.list_project_versions(project_file)}
    moment = datetime.now()
    for _ in range(10000):
        candidate = moment.strftime("%Y%m%d_%H%M%S_%f")
        if candidate not in existing:
            return candidate
        moment += timedelta(microseconds=1)
    raise RuntimeError("could not allocate a unique project version id")


def persist_verdict(
    project_file: str,
    verdict: dict[str, Any],
    *,
    keep: int | None = None,
    record_name: str = "placement-gate-verdict.json",
) -> dict[str, Any]:
    """Persist *verdict* through the existing project-version archive.

    The verdict JSON is written inside the project directory, embedded in the
    project archive with the allocated ``project_version_id`` and linked from
    ``identity.project_version_id``.  No second versioning scheme is used.
    """
    project_file = os.path.abspath(project_file)
    project_dir = os.path.dirname(project_file)
    if not os.path.isfile(project_file):
        raise FileNotFoundError(f"File not found: {project_file}")
    if os.path.basename(record_name) != record_name:
        raise ValueError("record_name must be a plain filename inside the project directory")
    version_id = _next_version_id(project_file)
    record_copy = copy.deepcopy(verdict)
    identity = record_copy.get("identity")
    if not isinstance(identity, dict):
        identity = {}
        record_copy["identity"] = identity
    identity["project_version_id"] = version_id
    record_path = os.path.join(project_dir, record_name)
    with open(record_path, "w", encoding="utf-8") as fh:
        json.dump(record_copy, fh, indent=2, sort_keys=True)
        fh.write("\n")
    archive_path = version_manager.save_project_version(
        project_file,
        keep=keep,
        include_files=[record_path],
        version_id=version_id,
    )
    saved_id = version_manager.project_version_id(archive_path, project_file)
    return {
        "project_version_id": saved_id,
        "archive_name": os.path.basename(archive_path),
        "files": [record_name],
        "verdict": record_copy,
    }


# ---------------------------------------------------------------------------
# Live-board async entry point
# ---------------------------------------------------------------------------


def _resolve_project_file(pcb_path: str, project_file: str | None) -> str | None:
    if project_file is not None:
        candidate = os.path.abspath(project_file)
        return candidate if os.path.isfile(candidate) else None
    try:
        found = find_project_file(pcb_path)
    except Exception:  # noqa: BLE001 - missing project is recorded, never fatal
        found = None
    return found if found and os.path.isfile(found) else None


def _sexp_text(node: Any) -> str | None:
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        for child in node:
            text = _sexp_text(child)
            if text is not None:
                return text
        return None
    return str(node) if node is not None else None


def _board_facts_from_data(data: list[Any]) -> dict[str, Any]:
    footprints: list[dict[str, Any]] = []
    for node in data:
        if not isinstance(node, list) or not node or _sym(node[0]) != "footprint":
            continue
        pad_count = 0
        reference: str | None = None
        footprint_name: str | None = None
        if len(node) > 1:
            footprint_name = _sexp_text(node[1])
        for child in node:
            if not isinstance(child, list) or not child:
                continue
            tag = _sym(child[0])
            if tag == "pad":
                pad_count += 1
            elif tag == "property" and len(child) >= 3 and _sexp_text(child[1]) == "Reference":
                reference = _sexp_text(child[2])
            elif tag == "fp_text" and len(child) >= 3 and _sym(child[1]) == "reference":
                reference = _sexp_text(child[2])
        ref_upper = (reference or "").upper()
        name_lower = (footprint_name or "").lower()
        is_connector = (
            ref_upper.startswith(("J", "CN", "CON")) or "conn" in name_lower or "bga" in name_lower
        )
        footprints.append(
            {
                "reference": reference,
                "pad_count": pad_count,
                "is_connector": bool(is_connector),
            }
        )
    max_pads = max((fp["pad_count"] for fp in footprints), default=0)
    return {
        "footprints": footprints,
        "max_footprint_pad_count": max_pads,
        "has_connector": any(fp["is_connector"] for fp in footprints),
    }


async def _measure_current_board(
    pcb_path: str,
    *,
    project_source: str | None,
    work_root: str | None,
    board_file: str | None,
    corpus_identity: dict[str, Any] | None,
    corpus_class: str | None,
    source_sha: str,
) -> dict[str, Any]:
    identity = copy.deepcopy(corpus_identity) if isinstance(corpus_identity, dict) else {}
    if board_file is not None:
        identity["board_file"] = board_file
    elif not identity.get("board_file"):
        identity["board_file"] = os.path.basename(pcb_path)
    if corpus_class is not None:
        identity["class"] = corpus_class
    identity["sha256"] = source_sha

    with placement_truth._working_directory(work_root) as work_dir:
        working_path, preparation = placement_truth.prepare_working_copy(
            pcb_path,
            work_dir,
            remove_author_copper=False,
            project_source=project_source,
        )
        data = load_pcb(working_path)
        clearance = resolve_edge_clearance_mm(working_path, None)
        legality = placement_truth._legality_record(
            data,
            positions=None,
            rotations=None,
            edge_clearance_mm=clearance,
            movable=None,
        )
        panel = await placement_truth._score_panel(working_path, baseline=None)
        post_drc = await placement_truth._drc_check(working_path)
        ratsnest = placement_truth._measure_ratsnest(working_path)
        length_report = placement_truth._measure_board_length(working_path, data)
        zones = await placement_truth._list_zones(working_path)
        info = await placement_truth._board_info(working_path)
        pairs = placement_truth._measure_pairs(working_path, data)
        copper = placement_truth._copper_record(length_report, zones, info, pairs)
        record: dict[str, Any] = {
            "schema_version": placement_truth.SCHEMA_VERSION,
            "corpus_identity": identity,
            "run_identity": {
                "kcaa_commit": _project_commit(),
                "python": platform.python_version(),
                "kicad_cli": _kicad_cli_version(),
                "pipeline_version": placement_truth.PIPELINE_VERSION,
                "board_state": "current_board",
            },
            "placement": {
                "callable": "run_gate",
                "applicability": "not_run",
                "stopped_reason": "board_measured_as_is",
            },
            "panel": {
                "callable": "score_placement",
                "applicability": "current_board",
                "arguments": {
                    "baseline": None,
                    "weights": None,
                    "edge_clearance_mm": None,
                    "include_indicators": True,
                },
                "baseline": None,
                "score_placement": panel,
            },
            "legality": legality,
            "drc": {"pre_route": None, "post_route": post_drc},
            "routing": {
                "callable": "get_ratsnest",
                "applicability": "current_board",
                "state": None,
                "ratsnest": ratsnest,
            },
            "copper": copper,
            "preparation": preparation,
            "gaps": [],
            "board_facts": _board_facts_from_data(data),
        }
        record = placement_truth._sanitize_paths(record, [(work_dir, "<work>")])
    return record


async def run_gate(
    pcb_path: str,
    *,
    items: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    project_file: str | None = None,
    corpus_class: str | None = None,
    threshold_set: dict[str, Any] | None = None,
    board_file: str | None = None,
    corpus_identity: dict[str, Any] | None = None,
    persist: bool = True,
    work_root: str | None = None,
    keep: int | None = None,
    record_name: str = "placement-gate-verdict.json",
) -> dict[str, Any]:
    """Run the B3 gate on the current state of *pcb_path*.

    Measurements happen on a temporary working copy; the input board is
    never modified and its SHA-256 is re-checked afterwards.  With
    ``persist=True`` a sibling ``.kicad_pro`` project file is required and
    the verdict is persisted through the project-version archive; with
    ``persist=False`` the verdict is returned with
    ``identity.project_version_id`` set to ``None``.
    """
    if not os.path.isfile(pcb_path):
        raise FileNotFoundError(f"File not found: {pcb_path}")
    source_sha = _sha256_file(pcb_path)
    resolved_project = _resolve_project_file(pcb_path, project_file)
    if persist and resolved_project is None:
        raise ValueError("run_gate with persist=True requires a .kicad_pro file for the board")

    record = await _measure_current_board(
        pcb_path,
        project_source=resolved_project,
        work_root=work_root,
        board_file=board_file,
        corpus_identity=corpus_identity,
        corpus_class=corpus_class,
        source_sha=source_sha,
    )
    after_sha = _sha256_file(pcb_path)
    if after_sha != source_sha:
        raise RuntimeError("input board was modified during run_gate")
    verdict = build_verdict_record(
        record,
        items,
        corpus_class=corpus_class,
        threshold_set=threshold_set,
        board_sha256=source_sha,
        board_file=board_file,
    )
    if not persist:
        verdict["identity"]["project_version_id"] = None
        return verdict

    if resolved_project is None:
        raise ValueError("run_gate with persist=True requires a .kicad_pro file for the board")
    persisted = persist_verdict(resolved_project, verdict, keep=keep, record_name=record_name)
    return persisted["verdict"]
