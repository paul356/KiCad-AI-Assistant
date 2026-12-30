"""Unit tests for the B3 gate calibration harness (gate_calibration.py)."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import tempfile

import pytest

from kcaa.eval import gate_calibration
from kcaa.eval.gate_calibration import (
    CALIBRATION_SCHEMA_VERSION,
    GateAdoptionError,
    calibrate_author_layouts,
    calibrate_downstream_truth,
    calibrate_mutations,
    independent_downstream_truth,
    mutate_record,
    record_sha256,
    require_calibration_passed,
    run_calibration,
)
from kcaa.eval.placement_gate import CHECKLIST_IDS, CHECKLIST_SPECS
from kcaa.eval.placement_thresholds import PRODUCT_CLASSES, VERDICT_KEYS


def _panel_score(*, peak_density: float | None = 0.2, decap: float | None = 1.0) -> dict:
    return {
        "hpwl_mm": 100.0,
        "hpwl_weighted_mm": 100.0,
        "netclass_hpwl": {},
        "congestion": {
            "peak_density": peak_density,
            "mean_density": 0.05,
            "peak_component_count": 1,
            "hotspot_x": 10.0,
            "hotspot_y": 20.0,
            "grid_size_mm": 5.0,
        },
        "decap_proximity_mm": decap,
        "worst_contributors": [],
        "objective": 2.0,
        "objective_terms": {},
        "objective_basis": {},
        "legality": {"gate_passed": True, "violation_count": 0, "violations": []},
    }


def _drc(error_count: int = 0, warning_count: int = 0) -> dict:
    return {
        "callable": "run_drc_check",
        "success": True,
        "violation_count": error_count + warning_count,
        "error_count": error_count,
        "warning_count": warning_count,
        "exclusion_count": 0,
        "violations": [],
    }


def _record(
    class_label: str = "A",
    *,
    board_file: str | None = None,
    board_state: str = "auto-placed",
    stopped_reason: str | None = "converged",
    tier: str = "routed-reference",
    peak_density: float | None = 0.2,
    drc_error: int = 0,
    fully_routed: bool = True,
    unconnected_count: int = 0,
    unrouted_nets: int = 0,
    legacy: bool = False,
) -> dict:
    if board_file is None:
        board_file = f"boards-current/{class_label.lower()}.kicad_pcb"
    return {
        "schema_version": "b2-ground-truth-v1",
        "corpus_identity": {
            "board_file": board_file,
            "class": class_label,
            "family": f"family-{class_label}",
            "tier": tier,
            "sha256": "b" * 64,
            "repository": "owner/repo",
            "commit": "a" * 40,
            "licence": "MIT",
            "legacy_zone_fill_warning": legacy,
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
            "score_placement": _panel_score(peak_density=peak_density),
        },
        "legality": {
            "gate_passed": True,
            "violation_count": 0,
            "violations": [],
            "edge_clearance_mm": 0.5,
            "outline_mode": "polygon",
        },
        "drc": {"pre_route": _drc(), "post_route": _drc(drc_error)},
        "routing": {
            "callable": "pcb_route_global",
            "state": "done",
            "ratsnest": {
                "callable": "get_ratsnest",
                "unconnected_count": unconnected_count,
                "fully_routed": fully_routed,
            },
        },
        "copper": {
            "totals": {
                "length_mm": 100.0,
                "copper_length_mm": 110.0,
                "delay_ps": 10.0,
                "routed_nets": 2,
                "unrouted_nets": unrouted_nets,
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
        },
        "gaps": [],
        "stopped_reason": stopped_reason,
        "reproducible": True,
    }


def _threshold_set() -> dict:
    metrics = {
        "peak_density": {
            "direction": "lower_is_better",
            "threshold": 0.5,
            "status": "derived",
        }
    }
    return {
        "schema_version": "b2-threshold-record-v1",
        "project_version_id": "threshold-v1",
        "classes": {cls: {"metrics": copy.deepcopy(metrics)} for cls in PRODUCT_CLASSES},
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
            "notes": "ok",
        }
        for item_id in CHECKLIST_IDS
    ]


def _items_fail(item_id: str) -> list[dict]:
    items = _items_pass()
    for item in items:
        if item["id"] == item_id:
            item["verdict"] = "fail"
            item["notes"] = "degraded item"
    return items


def _items_no_evidence() -> list[dict]:
    return [
        {
            "id": item_id,
            "verdict": "pass",
            "evidence": [],
            "notes": "assertion without evidence",
        }
        for item_id in CHECKLIST_IDS
    ]


def _all_pass_reviewer(record: dict) -> list[dict]:
    del record
    return _items_pass()


def _no_evidence_reviewer(record: dict) -> list[dict]:
    del record
    return _items_no_evidence()


def _with_board_file(record: dict, board_file: str) -> dict:
    updated = copy.deepcopy(record)
    updated["corpus_identity"]["board_file"] = board_file
    return updated


def _board_sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _mutation_entries(
    *,
    classes: tuple[str, ...] = PRODUCT_CLASSES,
    metric_names: tuple[str, ...] = ("peak_density",),
) -> list[dict]:
    entries: list[dict] = []
    for cls in classes:
        base_template = _record(cls)
        for metric in metric_names:
            # Degraded record: raise the thresholded metric above its threshold.
            degraded_board = f"boards-current/{cls.lower()}-metric-{metric}-degraded.kicad_pcb"
            source = _with_board_file(base_template, degraded_board)
            degraded_record = mutate_record(source, "raise_peak_density", {"delta": 1.0})
            entries.append(
                {
                    "class": cls,
                    "kind": "degraded",
                    "target": f"metric:{metric}",
                    "operation": "raise_peak_density",
                    "params": {"delta": 1.0},
                    "source_sha256": record_sha256(source),
                    "result_sha256": record_sha256(degraded_record),
                    "source_board_sha256": _board_sha(degraded_board + ":source"),
                    "result_board_sha256": _board_sha(degraded_board + ":result"),
                    "level": "board",
                    "source_record": source,
                    "record": degraded_record,
                }
            )
            control_board = f"boards-current/{cls.lower()}-metric-{metric}-control.kicad_pcb"
            control_source = _with_board_file(base_template, control_board)
            control_record = mutate_record(control_source, "raise_peak_density", {"delta": -0.01})
            entries.append(
                {
                    "class": cls,
                    "kind": "control",
                    "target": f"metric:{metric}",
                    "operation": "raise_peak_density",
                    "params": {"delta": -0.01},
                    "source_sha256": record_sha256(control_source),
                    "result_sha256": record_sha256(control_record),
                    "source_board_sha256": _board_sha(control_board + ":source"),
                    "result_board_sha256": _board_sha(control_board + ":result"),
                    "level": "board",
                    "source_record": control_source,
                    "record": control_record,
                }
            )
        for item_id in CHECKLIST_IDS:
            degraded_board = f"boards-current/{cls.lower()}-item-{item_id}-degraded.kicad_pcb"
            source = _with_board_file(base_template, degraded_board)
            degraded_record = mutate_record(source, "add_edge_clearance_diagnostic")
            entries.append(
                {
                    "class": cls,
                    "kind": "degraded",
                    "target": f"item:{item_id}",
                    "operation": "add_edge_clearance_diagnostic",
                    "source_sha256": record_sha256(source),
                    "result_sha256": record_sha256(degraded_record),
                    "source_board_sha256": _board_sha(degraded_board + ":source"),
                    "result_board_sha256": _board_sha(degraded_board + ":result"),
                    "level": "board",
                    "source_record": source,
                    "record": degraded_record,
                }
            )
            control_board = f"boards-current/{cls.lower()}-item-{item_id}-control.kicad_pcb"
            control_source = _with_board_file(base_template, control_board)
            control_record = mutate_record(control_source, "raise_peak_density", {"delta": -0.01})
            entries.append(
                {
                    "class": cls,
                    "kind": "control",
                    "target": f"item:{item_id}",
                    "operation": "raise_peak_density",
                    "params": {"delta": -0.01},
                    "source_sha256": record_sha256(control_source),
                    "result_sha256": record_sha256(control_record),
                    "source_board_sha256": _board_sha(control_board + ":source"),
                    "result_board_sha256": _board_sha(control_board + ":result"),
                    "level": "board",
                    "source_record": control_source,
                    "record": control_record,
                }
            )
    return entries


def _matrix_reviewer(
    *,
    degrade_pass_files: set[str] | None = None,
    control_fail_files: set[str] | None = None,
):
    degrade_pass_files = degrade_pass_files or set()
    control_fail_files = control_fail_files or set()

    def reviewer(record: dict) -> list[dict]:
        board_file = record["corpus_identity"]["board_file"]
        if board_file in degrade_pass_files:
            return _items_pass()
        if board_file in control_fail_files:
            return _items_fail(CHECKLIST_IDS[0])
        match = re.search(r"-item-(R-[A-Z]+)-(degraded|control)\.kicad_pcb$", board_file)
        if match and match.group(2) == "degraded":
            return _items_fail(match.group(1))
        return _items_pass()

    return reviewer


# ---------------------------------------------------------------------------
# Method (a)
# ---------------------------------------------------------------------------


def test_downstream_truth_explicit_false_pass_is_recorded_and_fails():
    record = _record("A", board_file="boards-current/a-false-pass.kicad_pcb")
    record["copper"]["per_net"][0]["unrouted"] = True
    record["copper"]["per_net"][0]["unrouted_reason"] = "   "
    assert record["copper"]["totals"]["unrouted_nets"] == 0
    result = calibrate_downstream_truth(
        [record],
        threshold_set=_threshold_set(),
        reviewer=_all_pass_reviewer,
    )
    assert result["confusion_overall"] == {"tp": 0, "fp": 1, "fn": 0, "tn": 0}
    assert result["false_passes"] == 1
    assert result["passed"] is False
    board_entry = result["boards"][0]
    assert board_entry["confusion_cell"] == "fp"
    assert board_entry["gate_pass"] is True
    assert board_entry["downstream_pass"] is False
    false_pass = next(entry for entry in result["disagreements"] if entry["kind"] == "false_pass")
    assert false_pass["board_file"] == "boards-current/a-false-pass.kicad_pcb"
    assert "failed_prechecks" in false_pass["evidence"]


def test_downstream_truth_confusion_matrix_and_false_fail():
    fp_record = _record("A", board_file="boards-current/a-fp.kicad_pcb")
    fp_record["copper"]["per_net"][0]["unrouted"] = True
    fp_record["copper"]["per_net"][0]["unrouted_reason"] = "no_copper"
    records = [
        _record("A", board_file="boards-current/a-tp.kicad_pcb"),
        fp_record,
        _record("B", board_file="boards-current/b-fn.kicad_pcb", peak_density=0.9),
        _record("B", board_file="boards-current/b-tn.kicad_pcb", drc_error=2),
    ]
    result = calibrate_downstream_truth(
        records,
        threshold_set=_threshold_set(),
        reviewer=_all_pass_reviewer,
    )
    assert result["confusion_overall"] == {"tp": 1, "fp": 0, "fn": 1, "tn": 2}
    assert result["classes"]["A"]["confusion"] == {"tp": 1, "fp": 0, "fn": 0, "tn": 1}
    assert result["classes"]["B"]["confusion"] == {"tp": 0, "fp": 0, "fn": 1, "tn": 1}
    assert result["false_passes"] == 0
    assert result["false_fails"] == 1
    assert result["unexplained_false_fails"] == 1
    assert result["passed"] is False

    fp_entry = next(
        board
        for board in result["boards"]
        if board["board_file"] == "boards-current/a-fp.kicad_pcb"
    )
    assert fp_entry["confusion_cell"] == "tn"
    assert fp_entry["downstream_truth"]["criteria"]["copper_quantity"]["pass"] is False
    assert (
        fp_entry["downstream_truth"]["criteria"]["copper_quantity"]["unrouted_with_reason"][0][
            "net"
        ]
        == "N1"
    )

    kinds = {entry["kind"] for entry in result["disagreements"]}
    assert kinds == {"false_fail"}
    false_fail = next(entry for entry in result["disagreements"] if entry["kind"] == "false_fail")
    assert false_fail["board_file"] == "boards-current/b-fn.kicad_pcb"
    assert false_fail["explained"] is False
    assert "threshold_checks" in false_fail["evidence"]["failed_prechecks"]

    consistency = result["deterministic_precheck_consistency"]
    assert consistency["compared"] == 4
    assert "not independent" in consistency["note"].lower()


def test_downstream_truth_explained_false_fail_allows_pass():
    record = _record("A", board_file="boards-current/a-insufficient.kicad_pcb")
    result = calibrate_downstream_truth(
        [record],
        threshold_set=_threshold_set(),
        reviewer=_no_evidence_reviewer,
    )
    assert result["confusion_overall"] == {"tp": 0, "fp": 0, "fn": 1, "tn": 0}
    assert result["unexplained_false_fails"] == 0
    disagreement = result["disagreements"][0]
    assert disagreement["kind"] == "false_fail"
    assert disagreement["explained"] is True
    assert "insufficient" in disagreement["explanation"]
    assert result["passed"] is True


def test_downstream_truth_gaps_for_conversion_gap_and_legacy_fill():
    gap_record = _record(
        "C",
        board_file="boards/gap.kicad_pcb",
        board_state="conversion_gap",
        stopped_reason="conversion_gap",
    )
    legacy_record = _record("A", board_file="boards-current/legacy.kicad_pcb", legacy=True)
    result = calibrate_downstream_truth(
        [legacy_record, gap_record],
        threshold_set=_threshold_set(),
        reviewer=_all_pass_reviewer,
    )
    codes = {gap["code"] for gap in result["gaps"]}
    assert "conversion_gap_no_auto_placed_state" in codes
    assert "legacy_zone_fill_reverification" in codes
    legacy_entry = next(
        board
        for board in result["boards"]
        if board["board_file"] == "boards-current/legacy.kicad_pcb"
    )
    assert legacy_entry["legacy_zone_fill_reverification"] is True
    assert all(board["board_file"] != "boards/gap.kicad_pcb" for board in result["boards"])


def test_downstream_truth_missing_measurements_are_not_zero():
    record = _record("A")
    record["drc"]["post_route"] = None
    record["copper"]["totals"]["length_mm"] = None
    downstream = independent_downstream_truth(record)
    assert downstream["pass"] is None
    assert downstream["criteria"]["post_route_drc"]["pass"] is None
    assert downstream["criteria"]["copper_quantity"]["pass"] is None
    assert downstream["criteria"]["post_route_drc"]["error_count"] is None


def test_downstream_truth_unavailable_measurements_cannot_pass_calibration():
    record = _record("A", board_file="boards-current/a-unavailable.kicad_pcb")
    record["drc"]["post_route"] = None
    record["copper"]["totals"]["length_mm"] = None
    result = calibrate_downstream_truth(
        [record],
        threshold_set=_threshold_set(),
        reviewer=_all_pass_reviewer,
    )
    assert result["passed"] is False
    assert result["compared"] == 0
    assert result["downstream_unavailable"] == 1
    assert result["reason"] == "downstream_truth_unavailable"
    gap_codes = {gap["code"] for gap in result["gaps"]}
    assert "downstream_truth_unavailable" in gap_codes


def test_full_calibration_rejected_when_auto_board_downstream_truth_unavailable():
    records, entries = _end_to_end_inputs()
    auto = next(
        record
        for record in records
        if record["run_identity"]["board_state"] == "auto-placed"
        and record["corpus_identity"]["class"] == "A"
    )
    auto["drc"]["post_route"] = None
    auto["copper"]["totals"]["length_mm"] = None
    report = run_calibration(
        records,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        mutations=entries,
    )
    assert report["verdicts"]["downstream_truth_agreement"] is False
    assert report["status"] == "rejected"
    assert report["adopted_version"] is None
    with pytest.raises(GateAdoptionError):
        require_calibration_passed(report)


# ---------------------------------------------------------------------------
# Method (b)
# ---------------------------------------------------------------------------


def test_author_layouts_require_all_pass_and_insufficient_is_not_pass():
    good = _record(
        "A",
        board_file="boards-current/author-a.kicad_pcb",
        board_state="author",
        stopped_reason="author_as_is",
    )
    other = _record(
        "B",
        board_file="boards-current/author-b.kicad_pcb",
        board_state="author",
        stopped_reason="author_as_is",
    )
    good_result = calibrate_author_layouts(
        [good, other],
        threshold_set=_threshold_set(),
        reviewer=_all_pass_reviewer,
    )
    assert good_result["passed"] is True
    assert good_result["counts"]["boards"] == 2
    assert good_result["counts"]["passed"] == 2

    failing_reviewer = _no_evidence_reviewer
    bad_result = calibrate_author_layouts(
        [good, other],
        threshold_set=_threshold_set(),
        reviewer=failing_reviewer,
    )
    assert bad_result["passed"] is False
    assert bad_result["counts"]["passed"] == 0
    assert bad_result["counts"]["insufficient_evidence"] == 2
    assert bad_result["failures"]
    board = bad_result["boards"][0]
    assert board["overall_verdict"] == "insufficient-evidence"
    assert board["pass"] is False
    assert board["insufficient_items"]
    assert all(item["verdict"] != "pass" for item in board["insufficient_items"])


# ---------------------------------------------------------------------------
# Method (c)
# ---------------------------------------------------------------------------


def test_mutations_degraded_fail_controls_pass_and_record_hashes():
    entries = _mutation_entries()
    result = calibrate_mutations(
        entries,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
    )
    assert result["passed"] is True
    assert result["sample_sufficiency"]["sufficient"] is True
    assert result["sample_sufficiency"]["gaps"] == []
    assert result["counts"]["degraded"] == 35
    assert result["counts"]["control"] == 35
    assert result["degraded_pass"] == 0
    assert result["control_fail"] == 0
    for entry_result in result["results"]:
        assert entry_result["ok"] is True
        assert entry_result["operation"]
        assert entry_result["source_sha256"]
        assert entry_result["result_sha256"]

    metric_degraded = next(
        entry
        for entry in result["results"]
        if entry["target"] == "metric:peak_density" and entry["kind"] == "degraded"
    )
    assert "threshold_checks" in metric_degraded["failed_prechecks"]
    item_degraded = next(
        entry
        for entry in result["results"]
        if entry["target"] == "item:R-ROUTE" and entry["kind"] == "degraded"
    )
    assert "R-ROUTE" in item_degraded["failed_items"]


def test_mutations_degraded_pass_or_control_fail_fails_calibration():
    entries = _mutation_entries(classes=("A",), metric_names=("peak_density",))
    degrade_pass_file = "boards-current/a-item-R-ROUTE-degraded.kicad_pcb"
    result = calibrate_mutations(
        entries,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(degrade_pass_files={degrade_pass_file}),
        classes=("A",),
    )
    # Sample coverage is intentionally incomplete across A-E here, so check the
    # explicit degraded_pass detector independently of the overall flag.
    assert result["degraded_pass"] == 1
    assert result["passed"] is False

    control_fail_file = "boards-current/a-item-R-ROUTE-control.kicad_pcb"
    result = calibrate_mutations(
        entries,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(control_fail_files={control_fail_file}),
        classes=("A",),
    )
    assert result["control_fail"] == 1
    assert result["passed"] is False


def test_mutations_missing_sample_lists_gap_and_validation_errors():
    entries = _mutation_entries()
    removed = entries.pop(
        next(
            index
            for index, entry in enumerate(entries)
            if entry["class"] == "E"
            and entry["target"] == "item:R-ASSEMBLY"
            and entry["kind"] == "control"
        )
    )
    assert removed["kind"] == "control"
    result = calibrate_mutations(
        entries,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
    )
    assert result["passed"] is False
    gap = next(
        gap
        for gap in result["gaps"]
        if gap.get("code") == "missing_mutation_sample"
        and gap.get("class") == "E"
        and gap.get("target") == "item:R-ASSEMBLY"
        and gap.get("kind") == "control"
    )
    assert gap["method"] == "mutations"

    broken = copy.deepcopy(entries[0])
    broken["operation"] = ""
    broken["result_sha256"] = ""
    validated = calibrate_mutations(
        [broken],
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
    )
    assert validated["passed"] is False
    assert validated["validation_errors"]
    error_text = " ".join(
        error for entry in validated["validation_errors"] for error in entry["errors"]
    )
    assert "operation" in error_text
    assert "result_sha256" in error_text


def test_mutations_reject_forged_hash_target_mismatch_noop_and_record_only():
    entries = _mutation_entries(classes=("A",), metric_names=("peak_density",))
    baseline = calibrate_mutations(
        entries,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        classes=("A",),
    )
    assert baseline["passed"] is True

    forged = copy.deepcopy(entries)
    forged_entry = next(
        entry
        for entry in forged
        if entry["kind"] == "degraded" and entry["target"] == "metric:peak_density"
    )
    forged_entry["result_sha256"] = "0" * 64
    forged_result = calibrate_mutations(
        forged,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        classes=("A",),
    )
    assert forged_result["passed"] is False
    bad_forged = next(
        result for result in forged_result["results"] if result["result_sha256"] == "0" * 64
    )
    assert bad_forged["ok"] is False
    assert any("result_sha256" in error for error in bad_forged["errors"])

    mismatch = copy.deepcopy(entries)
    mismatch_entry = next(
        entry
        for entry in mismatch
        if entry["kind"] == "degraded" and entry["target"] == "metric:peak_density"
    )
    mismatch_entry["target"] = "item:R-ROUTE"
    mismatch_result = calibrate_mutations(
        mismatch,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        classes=("A",),
    )
    assert mismatch_result["passed"] is False
    bad_mismatch = next(
        result
        for result in mismatch_result["results"]
        if result["target"] == "item:R-ROUTE" and result["kind"] == "degraded"
    )
    assert bad_mismatch["ok"] is False
    assert any("target item" in error for error in bad_mismatch["errors"])

    noop = copy.deepcopy(entries)
    noop_entry = next(
        entry
        for entry in noop
        if entry["kind"] == "control" and entry["target"] == "metric:peak_density"
    )
    noop_entry["operation"] = "noop_control"
    noop_result = calibrate_mutations(
        noop,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        classes=("A",),
    )
    assert noop_result["passed"] is False
    bad_noop = next(
        result for result in noop_result["results"] if result["operation"] == "noop_control"
    )
    assert bad_noop["ok"] is False
    assert any("operation" in error for error in bad_noop["errors"])

    unchanged = copy.deepcopy(entries)
    unchanged_entry = next(
        entry
        for entry in unchanged
        if entry["kind"] == "control" and entry["target"] == "metric:peak_density"
    )
    unchanged_entry["record"] = copy.deepcopy(unchanged_entry["source_record"])
    unchanged_entry["result_sha256"] = record_sha256(unchanged_entry["record"])
    unchanged_result = calibrate_mutations(
        unchanged,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        classes=("A",),
    )
    assert unchanged_result["passed"] is False
    bad_unchanged = next(result for result in unchanged_result["results"] if result["ok"] is False)
    assert any("must differ" in error for error in bad_unchanged["errors"])

    record_only = []
    for entry in entries:
        stripped = copy.deepcopy(entry)
        stripped.pop("level", None)
        stripped.pop("source_board_sha256", None)
        stripped.pop("result_board_sha256", None)
        record_only.append(stripped)
    record_only_result = calibrate_mutations(
        record_only,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        classes=("A",),
    )
    assert record_only_result["passed"] is False
    gap_codes = {gap["code"] for gap in record_only_result["gaps"]}
    assert "record_level_mutations_only" in gap_codes


def test_full_calibration_rejected_when_mutation_provenance_record_only():
    records, entries = _end_to_end_inputs()
    record_only = []
    for entry in entries:
        stripped = copy.deepcopy(entry)
        stripped.pop("level", None)
        stripped.pop("source_board_sha256", None)
        stripped.pop("result_board_sha256", None)
        record_only.append(stripped)
    report = run_calibration(
        records,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        mutations=record_only,
    )
    assert report["verdicts"]["mutation_negative_control"] is False
    assert report["status"] == "rejected"
    assert report["adopted_version"] is None
    with pytest.raises(GateAdoptionError):
        require_calibration_passed(report)


def test_calibration_board_subset_filters_mutations():
    entries = _mutation_entries(classes=("A", "B"), metric_names=("peak_density",))
    record = _record("A", board_file="boards-current/a-auto.kicad_pcb")
    report = run_calibration(
        [record],
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        mutations=entries,
        boards=("a-metric-peak_density",),
    )
    results = report["mutations"]["results"]
    assert len(results) == 2
    assert all(result["class"] == "A" for result in results)
    assert all(result["target"] == "metric:peak_density" for result in results)
    assert report["classes"]["A"]["counts"]["mutations"] == 2
    assert report["classes"]["B"]["counts"]["mutations"] == 0


def test_mutations_filter_rejects_unhashable_class_without_crashing():
    entries = _mutation_entries(classes=("A",), metric_names=("peak_density",))
    bad_entry = copy.deepcopy(entries[0])
    bad_entry["class"] = ["A"]
    result = calibrate_mutations(
        [bad_entry],
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        classes=("A",),
    )
    assert result["passed"] is False
    assert result["validation_errors"]
    error_text = " ".join(
        error for entry in result["validation_errors"] for error in entry["errors"]
    )
    assert "class must be one of A-E" in error_text

    report = run_calibration(
        [],
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        mutations=[bad_entry],
        classes=("A",),
    )
    assert report["status"] == "rejected"
    assert report["mutations"]["validation_errors"]


def test_mutations_require_operation_to_match_record_transformation():
    entries = _mutation_entries(classes=("A",), metric_names=("peak_density",))
    mismatched = copy.deepcopy(entries)
    entry = next(
        item
        for item in mismatched
        if item["kind"] == "degraded" and item["target"] == "metric:peak_density"
    )
    entry["operation"] = "bump_drc_errors"
    result = calibrate_mutations(
        mismatched,
        threshold_set=_threshold_set(),
        reviewer=_matrix_reviewer(),
        classes=("A",),
    )
    assert result["passed"] is False
    assert result["validation_errors"]
    bad_entry = next(item for item in result["results"] if item["operation"] == "bump_drc_errors")
    assert bad_entry["ok"] is False
    assert any("replayed mutation" in error for error in bad_entry["errors"])


def test_mutate_record_helpers_are_deterministic():
    record = _record("A")
    source_hash = record_sha256(record)
    for operation, params in (
        ("bump_drc_errors", {}),
        ("mark_unrouted", {}),
        ("zero_fully_routed", {}),
        ("raise_peak_density", {"delta": 0.5}),
        ("worsen_decap_proximity", {}),
        ("degrade_copper_length", {}),
        ("create_courtyard_overlap", {}),
        ("create_outline_violation", {}),
        ("create_keepout_violation", {}),
        ("create_opening_violation", {}),
        ("add_edge_clearance_diagnostic", {}),
        ("noop_control", {}),
    ):
        mutated = mutate_record(record, operation, params)
        assert record_sha256(record) == source_hash
        if operation != "noop_control":
            assert record_sha256(mutated) != source_hash
        assert mutate_record(record, operation, params) == mutated
    with pytest.raises(ValueError):
        mutate_record(record, "not_an_operation")


# ---------------------------------------------------------------------------
# Adoption refusal and unified end-to-end entry
# ---------------------------------------------------------------------------


def _end_to_end_inputs():
    conversion_gap = _record(
        "C",
        board_file="boards/gap-conversion.kicad_pcb",
        board_state="conversion_gap",
        stopped_reason="conversion_gap",
    )
    auto_records = [
        _record("A", board_file="boards-current/a-auto.kicad_pcb"),
        _record("B", board_file="boards-current/b-auto.kicad_pcb", legacy=True),
    ]
    author_records = [
        _record(
            "A",
            board_file="boards-current/a-author.kicad_pcb",
            board_state="author",
            stopped_reason="author_as_is",
        ),
        _record(
            "B",
            board_file="boards-current/b-author.kicad_pcb",
            board_state="author",
            stopped_reason="author_as_is",
        ),
    ]
    entries = _mutation_entries()
    return auto_records + author_records + [conversion_gap], entries


def test_unified_calibration_end_to_end_report():
    records, entries = _end_to_end_inputs()
    reviewer = _matrix_reviewer()
    report = run_calibration(
        records,
        threshold_set=_threshold_set(),
        reviewer=reviewer,
        mutations=entries,
    )
    assert report["schema_version"] == CALIBRATION_SCHEMA_VERSION
    assert report["status"] == "adopted"
    assert report["adopted_version"] is not None
    assert set(report["verdicts"]) == set(VERDICT_KEYS)
    assert all(value is True for value in report["verdicts"].values())
    assert report["confusion_overall"] == {"tp": 2, "fp": 0, "fn": 0, "tn": 0}
    assert "deterministic_precheck_consistency" in report
    assert report["author_layouts"]["counts"]["passed"] == 2
    assert report["mutations"]["passed"] is True
    assert report["disagreements"] == []
    for cls in PRODUCT_CLASSES:
        assert cls in report["classes"]
        assert "counts" in report["classes"][cls]
        assert "confusion" in report["classes"][cls]
    assert report["classes"]["A"]["counts"]["boards"] == 1
    assert report["classes"]["A"]["counts"]["author_layouts"] == 1
    assert report["classes"]["A"]["counts"]["mutations"] == 14
    gap_codes = {gap["code"] for gap in report["gaps"]}
    assert "conversion_gap_no_auto_placed_state" in gap_codes
    assert "legacy_zone_fill_reverification" in gap_codes
    methods = {entry["method"] for entry in report["boards"]}
    assert methods == {"downstream_truth", "author_layouts"}
    assert all(entry["overall_verdict"] == "pass" for entry in report["boards"])
    require_calibration_passed(report)

    serialized = json.dumps(report)
    assert tempfile.gettempdir() not in serialized


def test_rejected_calibration_has_no_adopted_version_and_raises():
    records, entries = _end_to_end_inputs()
    reviewer = _matrix_reviewer(
        degrade_pass_files={"boards-current/a-item-R-ROUTE-degraded.kicad_pcb"}
    )
    report = run_calibration(
        records,
        threshold_set=_threshold_set(),
        reviewer=reviewer,
        mutations=entries,
    )
    assert report["verdicts"]["mutation_negative_control"] is False
    assert report["status"] == "rejected"
    assert report["adopted_version"] is None
    with pytest.raises(GateAdoptionError) as excinfo:
        require_calibration_passed(report)
    assert excinfo.value.result is report

    empty_report = run_calibration(
        records,
        threshold_set=_threshold_set(),
        reviewer=reviewer,
        mutations=[],
    )
    assert empty_report["status"] == "rejected"
    assert empty_report["adopted_version"] is None
    with pytest.raises(GateAdoptionError):
        require_calibration_passed(empty_report)


def _load_calibration_script():
    path = Path(__file__).resolve().parents[3] / "scripts" / "run_gate_calibration.py"
    spec = importlib.util.spec_from_file_location("run_gate_calibration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_script_require_adopted_returns_non_zero_for_rejected(tmp_path):
    script = _load_calibration_script()
    records_path = tmp_path / "records.json"
    records_path.write_text(
        json.dumps([_record("A", board_file="boards-current/a-auto.kicad_pcb")]),
        encoding="utf-8",
    )
    thresholds_path = tmp_path / "thresholds.json"
    thresholds_path.write_text(json.dumps(_threshold_set()), encoding="utf-8")
    output_path = tmp_path / "report.json"
    argv = [
        "--records",
        str(records_path),
        "--threshold-set",
        str(thresholds_path),
        "--output",
        str(output_path),
    ]
    assert script.main(argv) == 0
    report = json.loads(output_path.read_text(encoding="utf-8"))
    assert report["status"] == "rejected"
    assert script.main(argv + ["--require-adopted"]) == 1


def test_gate_calibration_module_constants_exported():
    assert gate_calibration.CALIBRATION_SCHEMA_VERSION == "b3-calibration-report-v1"
    assert callable(gate_calibration.run_calibration)
