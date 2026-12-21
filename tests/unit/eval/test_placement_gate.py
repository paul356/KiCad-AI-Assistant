"""Unit tests for the B3 agent review gate (placement_gate.py)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from pathlib import Path

import pytest

from kcaa.eval import placement_gate, placement_truth
from kcaa.eval.placement_gate import (
    CHECKLIST_IDS,
    CHECKLIST_SPECS,
    DETERMINISTIC_PRECHECK_NAMES,
    GATE_VERSION,
    RULE_SET_VERSION,
    VERDICT_SCHEMA_VERSION,
    ChecklistError,
    aggregate_verdict,
    build_deterministic_prechecks,
    build_threshold_checks,
    build_verdict_record,
    derive_applicability,
    persist_verdict,
    run_gate,
    validate_checklist,
)
from kcaa.eval.placement_thresholds import PRODUCT_CLASSES
from kcaa.utils.version_manager import list_project_versions, restore_project_version

FIXTURE = (
    Path(__file__).resolve().parents[1] / "placement" / "fixtures" / "board_mozc_dial.kicad_pcb"
)


def _threshold_set(
    overrides: dict[str, dict[str, dict]] | None = None,
    *,
    project_version_id: str | None = None,
) -> dict:
    default_metrics = {
        "peak_density": {
            "direction": "lower_is_better",
            "threshold": 0.5,
            "status": "derived",
        },
        "decap_proximity_mm": {
            "direction": "lower_is_better",
            "threshold": 5.0,
            "status": "derived",
        },
        "hpwl_weighted_mm": {
            "direction": "lower_is_better",
            "threshold": 500.0,
            "status": "derived",
        },
        "fully_routed": {
            "direction": "binary",
            "threshold": True,
            "status": "derived",
        },
    }
    classes = {}
    for cls in PRODUCT_CLASSES:
        metrics = copy.deepcopy(default_metrics)
        if overrides and cls in overrides:
            metrics.update(copy.deepcopy(overrides[cls]))
        classes[cls] = {"metrics": metrics}
    return {
        "schema_version": "b2-threshold-record-v1",
        "project_version_id": project_version_id,
        "classes": classes,
    }


def _drc_record(error_count: int = 0, warning_count: int = 0) -> dict:
    return {
        "callable": "run_drc_check",
        "success": True,
        "violation_count": error_count + warning_count,
        "error_count": error_count,
        "warning_count": warning_count,
        "exclusion_count": 0,
        "violations": [],
        "refill_applied": True,
        "board_written": False,
        "kicad_version": "10.0.6",
    }


def _panel_score(
    *,
    peak_density: float | None = 0.2,
    decap_proximity_mm: float | None = 1.0,
    hpwl_weighted_mm: float | None = 100.0,
    objective: float | None = 2.0,
) -> dict:
    return {
        "hpwl_mm": hpwl_weighted_mm,
        "hpwl_weighted_mm": hpwl_weighted_mm,
        "netclass_hpwl": {},
        "congestion": {
            "peak_density": peak_density,
            "mean_density": 0.05,
            "peak_component_count": 1,
            "hotspot_x": 10.0,
            "hotspot_y": 20.0,
            "grid_size_mm": 5.0,
        },
        "decap_proximity_mm": decap_proximity_mm,
        "worst_contributors": [],
        "objective": objective,
        "objective_terms": {"hpwl": None, "density": None, "decap": None},
        "objective_basis": {"baseline_supplied": False},
        "legality": {"gate_passed": True, "violation_count": 0, "violations": []},
    }


def _record(
    class_label: str = "A",
    *,
    board_file: str = "boards-current/a.kicad_pcb",
    family: str = "family-a",
    tier: str = "routed-reference",
    board_state: str = "auto-placed",
    stopped_reason: str | None = "converged",
    legacy_zone_fill_warning: bool = False,
    panel_score: dict | None = None,
) -> dict:
    return {
        "schema_version": "b2-ground-truth-v1",
        "corpus_identity": {
            "board_file": board_file,
            "class": class_label,
            "family": family,
            "tier": tier,
            "sha256": "b" * 64,
            "source_sha256": "c" * 64,
            "repository": "owner/repo",
            "commit": "a" * 40,
            "licence": "MIT",
            "conversion_status": "upgraded",
            "legacy_zone_fill_warning": legacy_zone_fill_warning,
        },
        "run_identity": {
            "kcaa_commit": "d" * 40,
            "python": "3.12.0",
            "kicad_cli": "10.0.6",
            "pipeline_version": "b2-placement-truth-v1",
            "board_state": board_state,
        },
        "panel": {
            "callable": "score_placement",
            "applicability": board_state,
            "arguments": {
                "baseline": None,
                "weights": None,
                "edge_clearance_mm": None,
                "include_indicators": True,
            },
            "baseline": None,
            "score_placement": panel_score if panel_score is not None else _panel_score(),
        },
        "legality": {
            "callable": "measure_violations+hard_gate",
            "gate_passed": True,
            "violation_count": 0,
            "violations": [],
            "edge_clearance_mm": 0.5,
            "outline_mode": "polygon",
        },
        "drc": {"pre_route": _drc_record(), "post_route": _drc_record()},
        "routing": {
            "callable": "pcb_route_global",
            "applicability": "auto-placed",
            "state": "done",
            "ratsnest": {
                "callable": "get_ratsnest",
                "unconnected_count": 0,
                "fully_routed": True,
            },
        },
        "copper": {
            "totals": {
                "length_mm": 100.0,
                "copper_length_mm": 110.0,
                "delay_ps": 15.0,
                "routed_nets": 2,
                "unrouted_nets": 0,
            },
            "per_net": [
                {
                    "name": "N1",
                    "unrouted": False,
                    "unrouted_reason": None,
                    "length_unavailable_reason": None,
                    "length_mm": 100.0,
                    "copper_length_mm": 110.0,
                    "via_count": 1,
                }
            ],
            "via_count": 1,
            "pairs": {
                "applicability": "measured",
                "skew_mm": 0.1,
                "uncoupled_mm": 0.1,
                "coupled_ratio": 0.9,
                "pair_count": 1,
                "measured_pair_count": 1,
            },
            "zones": {"count": 1, "copper_pour_count": 1, "keepout_count": 0},
            "board_info": {"segment_count": 1, "via_count": 1},
            "copper_area_mm2": None,
        },
        "preparation": {"author_copper_removed": True},
        "gaps": [],
        "stopped_reason": stopped_reason,
        "reproducible": True,
    }


def _items_pass() -> list[dict]:
    return [
        {
            "id": item_id,
            "verdict": "pass",
            "evidence": [
                {
                    "tool": CHECKLIST_SPECS[item_id]["evidence_tools"][0],
                    "field": "summary",
                    "value": "ok",
                }
            ],
            "notes": "checked",
        }
        for item_id in CHECKLIST_IDS
    ]


def _prechecks_pass() -> dict:
    return build_deterministic_prechecks(
        _record(), corpus_class="A", threshold_set=_threshold_set()
    )


# ---------------------------------------------------------------------------
# Constants and boundary
# ---------------------------------------------------------------------------


def test_checklist_constants_identity_and_precheck_partition():
    assert CHECKLIST_IDS == (
        "R-ROUTE",
        "R-ESCAPE",
        "R-PDN",
        "R-HS",
        "R-THERMAL",
        "R-ASSEMBLY",
    )
    expected_tools = {
        "R-ROUTE": [
            "score_placement",
            "get_ratsnest",
            "pcb_get_length_report",
            "list_tracks",
            "list_vias",
            "list_zones",
            "get_board_info",
        ],
        "R-ESCAPE": [
            "list_footprints",
            "get_footprint",
            "get_footprint_bbox",
            "get_board_bounding_box",
            "get_board_outline",
            "list_tracks",
            "list_vias",
            "score_placement",
        ],
        "R-PDN": [
            "score_placement",
            "get_ratsnest",
            "list_nets",
            "get_footprint",
            "list_zones",
            "pcb_get_length_report",
        ],
        "R-HS": [
            "list_nets",
            "pcb_get_length_report",
            "score_placement",
            "get_ratsnest",
            "pcb_get_impedance",
        ],
        "R-THERMAL": [
            "list_footprints",
            "get_footprint",
            "get_footprint_bbox",
            "score_placement",
            "get_board_bounding_box",
            "list_zones",
            "list_tracks",
        ],
        "R-ASSEMBLY": [
            "list_footprints",
            "get_footprint_bbox",
            "get_board_outline",
            "get_board_bounding_box",
            "list_nets",
            "score_placement",
            "export_pcb_layer_image",
        ],
    }
    for item_id in CHECKLIST_IDS:
        spec = CHECKLIST_SPECS[item_id]
        assert list(spec["evidence_tools"]) == expected_tools[item_id]
        assert spec["question"]
        assert spec["criterion"]
    assert DETERMINISTIC_PRECHECK_NAMES == (
        "legality",
        "panel",
        "drc",
        "routing_completion",
        "copper_quantity",
        "threshold_checks",
    )
    assert set(CHECKLIST_IDS) & set(DETERMINISTIC_PRECHECK_NAMES) == set()
    for item_id in CHECKLIST_IDS:
        lowered = item_id.lower()
        for forbidden in ("legality", "drc", "panel", "completion", "threshold"):
            assert forbidden not in lowered
    prechecks = _prechecks_pass()
    assert set(prechecks) == set(DETERMINISTIC_PRECHECK_NAMES)
    verdict = build_verdict_record(
        _record(), _items_pass(), corpus_class="A", threshold_set=_threshold_set()
    )
    assert set(verdict["deterministic_prechecks"]) == set(DETERMINISTIC_PRECHECK_NAMES)
    assert {item["id"] for item in verdict["items"]} == set(CHECKLIST_IDS)


# ---------------------------------------------------------------------------
# Aggregation, applicability, evidence
# ---------------------------------------------------------------------------


def test_aggregate_verdict_fail_and_insufficient_paths():
    prechecks = _prechecks_pass()
    items = _items_pass()
    assert aggregate_verdict(prechecks, items) == "pass"

    failed_pre = copy.deepcopy(prechecks)
    failed_pre["legality"]["pass"] = False
    assert aggregate_verdict(failed_pre, items) == "fail"

    failed_item = copy.deepcopy(items)
    failed_item[0]["verdict"] = "fail"
    assert aggregate_verdict(prechecks, failed_item) == "fail"

    undetermined_pre = copy.deepcopy(prechecks)
    undetermined_pre["drc"]["post_route"]["pass"] = None
    undetermined_pre["drc"]["pass"] = None
    assert aggregate_verdict(undetermined_pre, items) == "insufficient-evidence"

    undetermined_item = copy.deepcopy(items)
    undetermined_item[0]["verdict"] = "insufficient-evidence"
    undetermined_item[0]["evidence"] = []
    assert aggregate_verdict(prechecks, undetermined_item) == "insufficient-evidence"


def test_not_applicable_excluded_requires_notes_and_board_facts():
    prechecks = _prechecks_pass()
    items = _items_pass()
    items[0]["verdict"] = "not-applicable"
    items[0]["notes"] = "no routing channel issue on this board"
    items[0]["evidence"] = []
    normalized = validate_checklist(items)
    assert normalized[0]["applicable"] is True
    assert normalized[0]["verdict"] == "insufficient-evidence"
    assert "not-applicable not supported by board facts" in (normalized[0]["notes"] or "")
    assert aggregate_verdict(prechecks, items) == "insufficient-evidence"

    all_na_items = _items_pass()
    for item in all_na_items:
        item["verdict"] = "not-applicable"
        item["notes"] = "agent claims this item does not apply"
        item["evidence"] = []
    all_na_normalized = validate_checklist(all_na_items)
    assert all(item["applicable"] is True for item in all_na_normalized)
    assert all(item["verdict"] == "insufficient-evidence" for item in all_na_normalized)
    assert aggregate_verdict(prechecks, all_na_items) == "insufficient-evidence"

    bad_items = _items_pass()
    bad_items[0]["verdict"] = "not-applicable"
    bad_items[0]["notes"] = "   "
    bad_items[0]["evidence"] = []
    bad_norm = validate_checklist(bad_items)
    assert bad_norm[0]["applicable"] is True
    assert bad_norm[0]["verdict"] == "insufficient-evidence"
    assert aggregate_verdict(prechecks, bad_items) == "insufficient-evidence"

    record = _record()
    record["copper"]["pairs"] = {
        "applicability": "no_pairs",
        "skew_mm": None,
        "uncoupled_mm": None,
        "pair_count": 0,
        "measured_pair_count": 0,
    }
    record["board_facts"] = {
        "footprints": [
            {"reference": "R1", "pad_count": 2, "is_connector": False},
            {"reference": "C1", "pad_count": 2, "is_connector": False},
        ],
        "max_footprint_pad_count": 2,
        "has_connector": False,
    }
    applicability = derive_applicability(record)
    assert applicability["R-HS"]["applicable"] is False
    assert applicability["R-ESCAPE"]["applicable"] is False
    for item_id in CHECKLIST_IDS:
        if item_id not in ("R-HS", "R-ESCAPE"):
            assert applicability[item_id]["applicable"] is True
    normalized = validate_checklist(_items_pass(), applicability=applicability)
    by_id = {item["id"]: item for item in normalized}
    assert by_id["R-HS"]["applicable"] is False
    assert by_id["R-HS"]["verdict"] == "not-applicable"
    assert by_id["R-ESCAPE"]["applicable"] is False
    assert by_id["R-ESCAPE"]["verdict"] == "not-applicable"
    assert aggregate_verdict(prechecks, _items_pass(), applicability=applicability) == "pass"

    default_applicability = derive_applicability(_record())
    assert all(entry["applicable"] is True for entry in default_applicability.values())


def test_deterministic_prechecks_reject_agent_ids_and_ignore_item_verdicts():
    with pytest.raises(ChecklistError):
        validate_checklist([{"id": "legality", "verdict": "pass", "evidence": [], "notes": "x"}])
    with pytest.raises(ChecklistError):
        validate_checklist([{"id": "drc", "verdict": "pass", "evidence": []}])
    duplicate = _items_pass()
    duplicate.append(copy.deepcopy(duplicate[0]))
    with pytest.raises(ChecklistError):
        validate_checklist(duplicate)
    with pytest.raises(ChecklistError):
        validate_checklist([{"id": "R-UNKNOWN", "verdict": "pass", "evidence": []}])
    with pytest.raises(ChecklistError):
        validate_checklist([{"id": "R-ROUTE", "verdict": "maybe", "evidence": []}])

    record = _record()
    record["legality"]["violations"] = [
        {
            "reference": "U1",
            "rule": "courtyard_overlap",
            "value": 1.5,
            "limit": 0.0,
            "location": {"x": 1.0, "y": 2.0},
        }
    ]
    record["legality"]["gate_passed"] = False
    record["legality"]["violation_count"] = 1
    prechecks = build_deterministic_prechecks(
        record, corpus_class="A", threshold_set=_threshold_set()
    )
    assert prechecks["legality"]["pass"] is False
    assert prechecks["legality"]["blocking_count"] == 1
    assert prechecks["legality"]["blocking_violations"][0]["rule"] == "courtyard_overlap"
    assert aggregate_verdict(prechecks, _items_pass()) == "fail"

    items_all_fail = [dict(item, verdict="fail") for item in _items_pass()]
    assert aggregate_verdict(prechecks, items_all_fail) == "fail"

    diagnostic_record = _record()
    diagnostic_record["legality"]["violations"] = [
        {
            "reference": "U1",
            "rule": "edge_clearance",
            "value": 0.1,
            "limit": 0.5,
            "location": {"x": 0.0, "y": 0.0},
        }
    ]
    diagnostic_record["legality"]["violation_count"] = 1
    diagnostic_precheck = build_deterministic_prechecks(
        diagnostic_record, corpus_class="A", threshold_set=_threshold_set()
    )
    assert diagnostic_precheck["legality"]["pass"] is True
    assert diagnostic_precheck["legality"]["blocking_count"] == 0
    assert diagnostic_precheck["legality"]["diagnostic_count"] == 1


def test_evidence_required_and_tool_allowlist():
    prechecks = _prechecks_pass()

    no_evidence = _items_pass()
    no_evidence[0]["evidence"] = []
    normalized = validate_checklist(no_evidence)
    assert normalized[0]["applicable"] is True
    assert normalized[0]["verdict"] == "insufficient-evidence"
    assert "evidence" in (normalized[0]["notes"] or "")
    assert aggregate_verdict(prechecks, no_evidence) == "insufficient-evidence"

    disallowed = _items_pass()
    disallowed[0]["evidence"] = [{"tool": "list_nets", "field": "nets", "value": ["N1"]}]
    normalized = validate_checklist(disallowed)
    assert normalized[0]["verdict"] == "insufficient-evidence"
    assert "not allowed" in (normalized[0]["notes"] or "")
    assert aggregate_verdict(prechecks, disallowed) == "insufficient-evidence"

    empty_field = _items_pass()
    empty_field[0]["evidence"] = [{"tool": "score_placement", "field": "  ", "value": 1.0}]
    normalized = validate_checklist(empty_field)
    assert normalized[0]["verdict"] == "insufficient-evidence"

    fail_no_evidence = _items_pass()
    fail_no_evidence[0]["verdict"] = "fail"
    fail_no_evidence[0]["evidence"] = []
    normalized = validate_checklist(fail_no_evidence)
    assert normalized[0]["verdict"] == "insufficient-evidence"


def test_missing_checklist_item_is_insufficient_evidence_not_pass():
    prechecks = _prechecks_pass()
    items = _items_pass()[1:]
    normalized = validate_checklist(items)
    assert normalized[0]["id"] == "R-ROUTE"
    assert normalized[0]["applicable"] is True
    assert normalized[0]["verdict"] == "insufficient-evidence"
    assert normalized[0]["evidence"] == []
    assert aggregate_verdict(prechecks, items) == "insufficient-evidence"
    assert aggregate_verdict(prechecks, []) == "insufficient-evidence"


# ---------------------------------------------------------------------------
# Deterministic precheck details
# ---------------------------------------------------------------------------


def test_threshold_checks_five_behaviors():
    lower_pass = _record(panel_score=_panel_score(peak_density=0.4))
    ts_lower = _threshold_set(
        {
            "A": {
                "peak_density": {
                    "direction": "lower_is_better",
                    "threshold": 0.5,
                    "status": "derived",
                }
            }
        }
    )
    checks = {check["metric"]: check for check in build_threshold_checks(lower_pass, "A", ts_lower)}
    assert checks["peak_density"]["pass"] is True
    assert checks["peak_density"]["direction"] == "lower_is_better"

    lower_fail = _record(panel_score=_panel_score(peak_density=0.6))
    checks = {check["metric"]: check for check in build_threshold_checks(lower_fail, "A", ts_lower)}
    assert checks["peak_density"]["pass"] is False

    ts_binary = _threshold_set(
        {
            "A": {
                "fully_routed": {
                    "direction": "binary",
                    "threshold": True,
                    "status": "derived",
                }
            }
        }
    )
    binary_pass = _record()
    checks = {
        check["metric"]: check for check in build_threshold_checks(binary_pass, "A", ts_binary)
    }
    assert checks["fully_routed"]["pass"] is True
    binary_fail = _record()
    binary_fail["routing"]["ratsnest"]["fully_routed"] = False
    checks = {
        check["metric"]: check for check in build_threshold_checks(binary_fail, "A", ts_binary)
    }
    assert checks["fully_routed"]["pass"] is False

    ts_higher = _threshold_set(
        {
            "A": {
                "decap_proximity_mm": {
                    "direction": "higher_is_better",
                    "threshold": 1.0,
                    "status": "derived",
                }
            }
        }
    )
    higher_pass = _record(panel_score=_panel_score(decap_proximity_mm=1.0))
    checks = {
        check["metric"]: check for check in build_threshold_checks(higher_pass, "A", ts_higher)
    }
    assert checks["decap_proximity_mm"]["pass"] is True
    higher_fail = _record(panel_score=_panel_score(decap_proximity_mm=0.5))
    checks = {
        check["metric"]: check for check in build_threshold_checks(higher_fail, "A", ts_higher)
    }
    assert checks["decap_proximity_mm"]["pass"] is False

    ts_not_thresholded = _threshold_set(
        {
            "A": {
                "peak_density": {
                    "direction": "lower_is_better",
                    "threshold": None,
                    "status": "non_discriminative",
                    "reason": "no_measured_values",
                },
                "decap_proximity_mm": {
                    "direction": "lower_is_better",
                    "threshold": None,
                    "status": "unavailable",
                    "reason": "no_measured_values",
                },
            }
        }
    )
    checks = {
        check["metric"]: check
        for check in build_threshold_checks(_record(), "A", ts_not_thresholded)
    }
    assert checks["peak_density"]["pass"] is None
    assert checks["peak_density"]["applicability"] == "not_thresholded"
    assert checks["decap_proximity_mm"]["pass"] is None
    assert checks["decap_proximity_mm"]["applicability"] == "not_thresholded"
    only_not_thresholded = build_deterministic_prechecks(
        _record(), corpus_class="A", threshold_set=ts_not_thresholded
    )
    assert aggregate_verdict(only_not_thresholded, _items_pass()) != "fail"

    missing_value = _record(panel_score=_panel_score(peak_density=None))
    ts_missing = _threshold_set(
        {
            "A": {
                "peak_density": {
                    "direction": "lower_is_better",
                    "threshold": 0.5,
                    "status": "derived",
                }
            }
        }
    )
    checks = {
        check["metric"]: check for check in build_threshold_checks(missing_value, "A", ts_missing)
    }
    assert checks["peak_density"]["pass"] is None
    assert checks["peak_density"]["applicability"] == "unavailable"
    assert checks["peak_density"]["reason"] == "missing_value"
    prechecks = build_deterministic_prechecks(
        missing_value, corpus_class="A", threshold_set=ts_missing
    )
    assert aggregate_verdict(prechecks, _items_pass()) == "insufficient-evidence"


def test_threshold_checks_missing_class_or_threshold_set_is_not_silent_pass():
    record_without_class = _record()
    record_without_class["corpus_identity"]["class"] = None
    checks = build_threshold_checks(record_without_class, None, _threshold_set())
    assert checks[0]["pass"] is None
    assert checks[0]["reason"] == "missing_corpus_class"
    prechecks = build_deterministic_prechecks(record_without_class, threshold_set=_threshold_set())
    assert aggregate_verdict(prechecks, _items_pass()) == "insufficient-evidence"

    checks = build_threshold_checks(_record(), "A", None)
    assert checks[0]["pass"] is None
    assert checks[0]["reason"] == "missing_threshold_set"
    prechecks = build_deterministic_prechecks(_record(), corpus_class="A", threshold_set=None)
    assert aggregate_verdict(prechecks, _items_pass()) == "insufficient-evidence"


def test_drc_routing_copper_unavailable_and_failures():
    record = _record()
    record["drc"]["post_route"] = None
    prechecks = build_deterministic_prechecks(
        record, corpus_class="A", threshold_set=_threshold_set()
    )
    assert prechecks["drc"]["pass"] is None
    assert prechecks["drc"]["applicability"] == "unavailable"
    assert prechecks["drc"]["post_route"]["error_count"] is None
    assert aggregate_verdict(prechecks, _items_pass()) == "insufficient-evidence"

    record = _record()
    record["drc"]["post_route"]["error_count"] = 2
    prechecks = build_deterministic_prechecks(
        record, corpus_class="A", threshold_set=_threshold_set()
    )
    assert prechecks["drc"]["pass"] is False
    assert prechecks["drc"]["post_route"]["error_count"] == 2
    assert aggregate_verdict(prechecks, _items_pass()) == "fail"

    record = _record()
    record["routing"]["ratsnest"]["fully_routed"] = False
    prechecks = build_deterministic_prechecks(
        record, corpus_class="A", threshold_set=_threshold_set()
    )
    assert prechecks["routing_completion"]["pass"] is False
    assert aggregate_verdict(prechecks, _items_pass()) == "fail"

    record = _record()
    record["copper"]["totals"]["length_mm"] = None
    prechecks = build_deterministic_prechecks(
        record, corpus_class="A", threshold_set=_threshold_set()
    )
    assert prechecks["copper_quantity"]["pass"] is None
    assert prechecks["copper_quantity"]["applicability"] == "unavailable"
    assert aggregate_verdict(prechecks, _items_pass()) == "insufficient-evidence"

    record = _record()
    record["copper"]["totals"]["unrouted_nets"] = 1
    record["copper"]["per_net"][0]["unrouted_reason"] = "no_copper"
    prechecks = build_deterministic_prechecks(
        record, corpus_class="A", threshold_set=_threshold_set()
    )
    assert prechecks["copper_quantity"]["pass"] is False
    assert prechecks["copper_quantity"]["unavailable_reasons"]

    record = _record()
    record["copper"]["per_net"][0]["unrouted"] = True
    record["copper"]["per_net"][0]["unrouted_reason"] = "no_copper"
    assert record["copper"]["totals"]["unrouted_nets"] == 0
    prechecks = build_deterministic_prechecks(
        record, corpus_class="A", threshold_set=_threshold_set()
    )
    assert prechecks["copper_quantity"]["pass"] is False
    assert "unrouted_net_with_reason" in (prechecks["copper_quantity"]["reason"] or "")
    assert aggregate_verdict(prechecks, _items_pass()) == "fail"

    record = _record()
    record["copper"]["error"] = "length report failed"
    prechecks = build_deterministic_prechecks(
        record, corpus_class="A", threshold_set=_threshold_set()
    )
    assert prechecks["copper_quantity"]["pass"] is False
    assert aggregate_verdict(prechecks, _items_pass()) == "fail"


# ---------------------------------------------------------------------------
# Record and persistence
# ---------------------------------------------------------------------------


def test_build_verdict_record_shape_and_identity():
    record = _record()
    verdict = build_verdict_record(
        record,
        _items_pass(),
        corpus_class="A",
        threshold_set=_threshold_set(project_version_id="ts-version-1"),
        project_version_id="pv-1",
    )
    assert verdict["schema_version"] == VERDICT_SCHEMA_VERSION
    assert verdict["overall_verdict"] == "pass"
    identity = verdict["identity"]
    assert identity["board_file"] == "boards-current/a.kicad_pcb"
    assert identity["corpus_class"] == "A"
    assert identity["corpus_family"] == "family-a"
    assert identity["corpus_tier"] == "routed-reference"
    assert identity["board_sha256"] == "b" * 64
    assert identity["repository"] == "owner/repo"
    assert identity["commit"] == "a" * 40
    assert identity["licence"] == "MIT"
    assert identity["kcaa_commit"] == "d" * 40
    assert identity["kicad_cli"] == "10.0.6"
    assert identity["python"] == "3.12.0"
    assert identity["project_version_id"] == "pv-1"
    gate = verdict["gate"]
    assert gate["gate_version"] == GATE_VERSION
    assert gate["rule_set_version"] == RULE_SET_VERSION
    assert gate["threshold_set_version"] == "ts-version-1"
    assert gate["corpus_version"] == {
        "board_sha256": "b" * 64,
        "commit": "a" * 40,
    }
    assert len(verdict["items"]) == 6
    for item in verdict["items"]:
        assert set(item) >= {"id", "applicable", "verdict", "evidence", "criterion", "notes"}


def test_persist_verdict_round_trip(tmp_path):
    project = tmp_path / "board.kicad_pro"
    project.write_text(json.dumps({"meta": {"filename": "board.kicad_pro"}}), encoding="utf-8")
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb (version 20260206))\n", encoding="utf-8")

    verdict = build_verdict_record(
        _record(), _items_pass(), corpus_class="A", threshold_set=_threshold_set()
    )
    persisted = persist_verdict(str(project), verdict)
    version_id = persisted["project_version_id"]
    assert version_id
    assert persisted["files"] == ["placement-gate-verdict.json"]
    assert persisted["verdict"]["identity"]["project_version_id"] == version_id

    versions = list_project_versions(str(project))
    assert version_id in {entry["id"] for entry in versions}

    record_path = tmp_path / "placement-gate-verdict.json"
    saved = json.loads(record_path.read_text(encoding="utf-8"))
    assert saved == persisted["verdict"]

    record_path.write_text("{}", encoding="utf-8")
    restored = restore_project_version(str(project), version_id)
    assert restored["restored_from"] == version_id
    restored_verdict = json.loads(record_path.read_text(encoding="utf-8"))
    assert restored_verdict == persisted["verdict"]
    assert restored_verdict["identity"]["project_version_id"] == version_id


# ---------------------------------------------------------------------------
# Async entry point
# ---------------------------------------------------------------------------


def _patch_gate_measurements(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_panel(_path: str, *, baseline):
        del baseline
        return _panel_score()

    async def fake_drc(_path: str):
        return {
            "callable": "run_drc_check",
            "success": True,
            "violation_count": 0,
            "error_count": 0,
            "warning_count": 0,
            "exclusion_count": 0,
            "violations": [],
        }

    def fake_ratsnest(_path: str):
        return {"callable": "get_ratsnest", "unconnected_count": 0, "fully_routed": True}

    def fake_length(_path: str, data=None):
        del data
        return {
            "success": True,
            "totals": {
                "length_mm": 100.0,
                "copper_length_mm": 110.0,
                "delay_ps": 10.0,
                "routed_nets": 1,
                "unrouted_nets": 0,
            },
            "nets": [
                {
                    "name": "N1",
                    "unrouted": False,
                    "unrouted_reason": None,
                    "length_unavailable_reason": None,
                    "length_mm": 100.0,
                    "copper_length_mm": 110.0,
                    "track_length_mm": 90.0,
                    "arc_length_mm": 0.0,
                    "via_length_mm": 10.0,
                    "via_count": 1,
                }
            ],
        }

    def fake_pairs(_path: str, data=None):
        del data
        return {
            "applicability": "measured",
            "skew_mm": 0.1,
            "uncoupled_mm": 0.1,
            "coupled_ratio": 0.9,
            "pair_count": 1,
            "measured_pair_count": 1,
        }

    async def fake_zones(_path: str):
        return {
            "callable": "list_zones",
            "count": 1,
            "copper_pour_count": 1,
            "keepout_count": 0,
            "per_zone": [],
        }

    async def fake_info(_path: str):
        return {
            "callable": "get_board_info",
            "segment_count": 1,
            "via_count": 1,
            "footprint_count": 1,
            "net_count": 1,
            "copper_layer_count": 2,
            "generator_version": "10.0",
        }

    def fake_legality(_data, *, positions, rotations, edge_clearance_mm, movable):
        del positions, rotations, edge_clearance_mm, movable
        return {
            "callable": "measure_violations+hard_gate",
            "gate_passed": True,
            "violation_count": 0,
            "violations": [],
            "edge_clearance_mm": 0.5,
            "outline_mode": "polygon",
        }

    monkeypatch.setattr(placement_truth, "_score_panel", fake_panel)
    monkeypatch.setattr(placement_truth, "_drc_check", fake_drc)
    monkeypatch.setattr(placement_truth, "_measure_ratsnest", fake_ratsnest)
    monkeypatch.setattr(placement_truth, "_measure_board_length", fake_length)
    monkeypatch.setattr(placement_truth, "_measure_pairs", fake_pairs)
    monkeypatch.setattr(placement_truth, "_list_zones", fake_zones)
    monkeypatch.setattr(placement_truth, "_board_info", fake_info)
    monkeypatch.setattr(placement_truth, "_legality_record", fake_legality)
    monkeypatch.setattr(placement_gate, "_kicad_cli_version", lambda: "10.0.6")
    monkeypatch.setattr(placement_gate, "_project_commit", lambda: "e" * 40)
    monkeypatch.setattr(
        placement_gate,
        "_board_facts_from_data",
        lambda _data: {
            "footprints": [{"reference": "U1", "pad_count": 64, "is_connector": False}],
            "max_footprint_pad_count": 64,
            "has_connector": True,
        },
    )


def test_run_gate_does_not_mutate_board_and_requires_project_for_persist(tmp_path, monkeypatch):
    board = tmp_path / "board.kicad_pcb"
    board.write_bytes(FIXTURE.read_bytes())
    before = hashlib.sha256(board.read_bytes()).hexdigest()
    _patch_gate_measurements(monkeypatch)

    with pytest.raises(ValueError):
        asyncio.run(
            run_gate(
                str(board),
                items=_items_pass(),
                corpus_class="A",
                threshold_set=_threshold_set(),
                persist=True,
            )
        )

    verdict = asyncio.run(
        run_gate(
            str(board),
            items=_items_pass(),
            corpus_class="A",
            threshold_set=_threshold_set(),
            persist=False,
        )
    )
    after = hashlib.sha256(board.read_bytes()).hexdigest()
    assert before == after
    assert verdict["identity"]["board_sha256"] == before
    assert verdict["identity"]["project_version_id"] is None
    assert verdict["overall_verdict"] == "pass"
    serialized = json.dumps(verdict)
    assert str(tmp_path) not in serialized
    assert str(board) not in serialized


def test_run_gate_persist_with_project_round_trip(tmp_path, monkeypatch):
    board = tmp_path / "board.kicad_pcb"
    board.write_bytes(FIXTURE.read_bytes())
    project = tmp_path / "board.kicad_pro"
    project.write_text(json.dumps({"meta": {"filename": "board.kicad_pro"}}), encoding="utf-8")
    before = hashlib.sha256(board.read_bytes()).hexdigest()
    _patch_gate_measurements(monkeypatch)

    verdict = asyncio.run(
        run_gate(
            str(board),
            items=_items_pass(),
            corpus_class="A",
            threshold_set=_threshold_set(),
            persist=True,
        )
    )
    version_id = verdict["identity"]["project_version_id"]
    assert version_id
    assert hashlib.sha256(board.read_bytes()).hexdigest() == before
    versions = list_project_versions(str(project))
    assert version_id in {entry["id"] for entry in versions}
    saved = json.loads((tmp_path / "placement-gate-verdict.json").read_text(encoding="utf-8"))
    assert saved == verdict
