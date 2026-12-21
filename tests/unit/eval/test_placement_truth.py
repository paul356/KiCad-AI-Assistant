"""Unit tests for the B2 placement ground-truth collection pipeline."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from kcaa.eval import placement_truth
from kcaa.eval.placement_truth import (
    BASE_GAPS,
    collect_board_record,
    compare_records,
    is_legacy_zone_fill_warning,
    is_reproducible,
    prepare_working_copy,
    require_reproducible,
)
from kcaa.utils.pcb_sexp_utils import load_pcb

FIXTURE = (
    Path(__file__).resolve().parents[1] / "placement" / "fixtures" / "board_mozc_dial.kicad_pcb"
)
BOARD_FILE = "test__owner__board.kicad_pcb"


def _make_corpus(
    tmp_path: Path,
    *,
    board_current: bool = True,
    legacy_warning: bool = False,
    tier: str = "routed-reference",
    class_label: str = "A",
    board_bytes: bytes | None = None,
) -> tuple[Path, str]:
    root = tmp_path / "corpus"
    (root / "boards-current").mkdir(parents=True)
    (root / "boards").mkdir(parents=True)
    payload = board_bytes if board_bytes is not None else FIXTURE.read_bytes()
    if board_current:
        (root / "boards-current" / BOARD_FILE).write_bytes(payload)
    else:
        (root / "boards" / BOARD_FILE).write_bytes(payload)
    manifest = [
        {
            "repo": "test/owner",
            "status": "ok",
            "license": "MIT",
            "commit": "a" * 40,
            "boards": [
                {
                    "path": "dir/board.kicad_pcb",
                    "stored_as": f"injected/path/{BOARD_FILE}",
                }
            ],
        }
    ]
    testset = {
        "accepted": [
            {
                "file": BOARD_FILE,
                "tier": tier,
                "sha256": "b" * 64,
            }
        ],
        "rejected": [],
        "duplicates_removed": [],
    }
    labels = [
        {
            "file": BOARD_FILE,
            "class": class_label,
            "family": "test-family",
            "rationale": "unit test fixture",
        }
    ]
    warnings = ["05:00:00 PM: Warning: Legacy zone fill strategy is not supported anymore."]
    conversion = [
        {
            "file": BOARD_FILE,
            "status": "ok" if board_current else "upgrade-failed",
            "warnings": warnings if legacy_warning else [],
        }
    ]
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "testset.json").write_text(json.dumps(testset), encoding="utf-8")
    (root / "class-labels.json").write_text(json.dumps(labels), encoding="utf-8")
    (root / "conversion.json").write_text(json.dumps(conversion), encoding="utf-8")
    return root, BOARD_FILE


def _fake_panel() -> dict:
    return {
        "hpwl_mm": 123.4,
        "hpwl_weighted_mm": 123.4,
        "netclass_hpwl": {"active": False},
        "congestion": {
            "peak_density": 0.42,
            "mean_density": 0.1,
            "peak_component_count": 3,
            "hotspot_x": 10.0,
            "hotspot_y": 20.0,
            "grid_size_mm": 5.0,
        },
        "decap_proximity_mm": 2.5,
        "worst_contributors": [],
        "objective": None,
        "objective_terms": {"hpwl": None, "density": None, "decap": None},
        "objective_basis": {"baseline_supplied": False},
        "legality": {"gate_passed": True, "violation_count": 0, "violations": []},
        "indicators": {
            "drc": {"success": True, "error_count": 0, "warning_count": 1},
            "routing_completion": {"unconnected_count": 0, "fully_routed": True},
            "copper_quantity": {
                "via_count": 4,
                "length_mm": 10.0,
                "copper_length_mm": 11.0,
                "unrouted_nets": 0,
            },
            "pairs": {
                "applicability": "no_pairs",
                "skew_mm": None,
                "uncoupled_mm": None,
            },
        },
    }


def _patch_heavy_stages(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_panel(_path: str, *, baseline):
        del baseline
        return _fake_panel()

    async def fake_drc(_path: str):
        return {
            "callable": "run_drc_check_impl",
            "arguments": dict(placement_truth.DRC_ARGUMENTS),
            "success": True,
            "violation_count": 1,
            "error_count": 0,
            "warning_count": 1,
            "exclusion_count": 0,
            "violations": [],
            "refill_applied": True,
            "board_written": False,
            "kicad_version": "10.0.6",
        }

    def fake_ratsnest(_path: str):
        return {
            "callable": "compute_ratsnest",
            "unconnected_count": 0,
            "fully_routed": True,
        }

    def fake_length(_path: str, data=None):
        del data
        return {
            "success": True,
            "totals": {
                "length_mm": 10.5,
                "copper_length_mm": 12.0,
                "delay_ps": 15.0,
                "routed_nets": 2,
                "unrouted_nets": 0,
            },
            "nets": [
                {
                    "name": "N1",
                    "length_mm": 10.5,
                    "copper_length_mm": 12.0,
                    "track_length_mm": 8.0,
                    "arc_length_mm": 1.0,
                    "via_length_mm": 3.0,
                    "via_count": 2,
                }
            ],
        }

    def fake_pairs(_path: str, data=None):
        del data
        return {
            "applicability": "no_pairs",
            "skew_mm": None,
            "uncoupled_mm": None,
            "coupled_ratio": None,
            "pair_count": 0,
            "measured_pair_count": 0,
        }

    async def fake_zones(_path: str):
        return {
            "count": 1,
            "copper_pour_count": 1,
            "keepout_count": 0,
            "per_zone": [
                {
                    "zone_type": "copper_pour",
                    "net_name": "GND",
                    "layer": "F.Cu",
                    "fill": True,
                }
            ],
        }

    async def fake_info(_path: str):
        return {
            "callable": "get_board_info",
            "segment_count": 5,
            "via_count": 2,
            "footprint_count": 1,
            "net_count": 2,
            "copper_layer_count": 2,
            "generator_version": "10.0",
        }

    monkeypatch.setattr(placement_truth, "_score_panel", fake_panel)
    monkeypatch.setattr(placement_truth, "_drc_check", fake_drc)
    monkeypatch.setattr(placement_truth, "_measure_ratsnest", fake_ratsnest)
    monkeypatch.setattr(placement_truth, "_measure_board_length", fake_length)
    monkeypatch.setattr(placement_truth, "_measure_pairs", fake_pairs)
    monkeypatch.setattr(placement_truth, "_list_zones", fake_zones)
    monkeypatch.setattr(placement_truth, "_board_info", fake_info)


@pytest.mark.asyncio
async def test_author_record_schema_shape_and_no_absolute_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(placement_truth, "_kicad_cli_version", lambda: "10.0.6")
    _patch_heavy_stages(monkeypatch)
    root, board_file = _make_corpus(tmp_path)
    record = await collect_board_record(
        str(root),
        board_file,
        state="author",
        project_commit="c" * 40,
        kicad_cli_version="10.0.6",
        work_root=str(tmp_path / "work"),
    )
    assert record["schema_version"] == placement_truth.SCHEMA_VERSION
    for key in (
        "corpus_identity",
        "run_identity",
        "placement",
        "panel",
        "legality",
        "drc",
        "routing",
        "copper",
        "preparation",
        "gaps",
        "stopped_reason",
        "reproducible",
    ):
        assert key in record

    ci = record["corpus_identity"]
    assert ci["board_file"] == f"boards-current/{board_file}"
    assert ci["class"] == "A"
    assert ci["family"] == "test-family"
    assert ci["tier"] == "routed-reference"
    assert ci["repository"] == "test/owner"
    assert ci["commit"] == "a" * 40
    assert ci["licence"] == "MIT"
    assert ci["conversion_status"] == "upgraded"
    assert ci["legacy_zone_fill_warning"] is False
    assert len(ci["sha256"]) == 64
    assert ci["source_sha256"] == "b" * 64

    run = record["run_identity"]
    assert run["kcaa_commit"] == "c" * 40
    assert run["kicad_cli"] == "10.0.6"
    assert run["pipeline_version"] == placement_truth.PIPELINE_VERSION
    assert run["board_state"] == "author"

    assert record["placement"]["callable"].startswith("plan_placement")
    assert record["panel"]["score_placement"]["congestion"]["peak_density"] == 0.42
    assert record["legality"]["gate_passed"] is not None
    assert record["drc"]["pre_route"] is None
    assert record["drc"]["post_route"]["arguments"] == placement_truth.DRC_ARGUMENTS
    assert record["drc"]["post_route"]["board_written"] is False
    assert record["drc"]["post_route"]["refill_applied"] is True
    assert record["routing"]["ratsnest"] == {"unconnected_count": 0, "fully_routed": True}
    assert record["copper"]["totals"]["unrouted_nets"] == 0
    assert record["copper"]["zones"]["per_zone"][0]["fill"] is True
    assert record["copper"]["board_info"]["segment_count"] == 5
    assert record["copper"]["copper_area_mm2"] is None

    gap_codes = {gap["code"] for gap in record["gaps"]}
    for expected in (
        "filled_copper_area",
        "si_beyond_length_skew_delay_impedance",
        "emc",
        "quantitative_ir_drop_and_loop_inductance",
        "thermal",
        "assembly_test_accessibility",
        "missing_kicad_pro",
        "inert_netclass_weighting",
    ):
        assert expected in gap_codes

    serialized = json.dumps(record)
    assert str(tmp_path) not in serialized
    assert str(root) not in serialized


@pytest.mark.asyncio
async def test_conversion_gap_record_is_recorded_not_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(placement_truth, "_kicad_cli_version", lambda: "10.0.6")
    root, board_file = _make_corpus(tmp_path, board_current=False, tier="unrouted")
    record = await collect_board_record(
        str(root),
        board_file,
        state="auto-placed",
        project_commit="c" * 40,
        kicad_cli_version="10.0.6",
    )
    assert record["stopped_reason"] == "conversion_gap"
    assert record["corpus_identity"]["conversion_status"] == "not_available_in_boards_current"
    assert record["corpus_identity"]["board_file"] == f"boards/{board_file}"
    assert record["panel"]["score_placement"] is None
    assert record["drc"]["pre_route"] is None
    assert record["drc"]["post_route"] is None
    assert record["routing"]["ratsnest"] == {
        "unconnected_count": None,
        "fully_routed": None,
    }
    assert record["copper"]["totals"]["length_mm"] is None
    gap_codes = {gap["code"] for gap in record["gaps"]}
    assert "missing_boards_current" in gap_codes


def test_legacy_zone_fill_marking_for_the_eight_boards():
    eight = [
        "c4puter__motherboard__motherboard-stable.kicad_pcb",
        "c4puter__motherboard__motherboard.kicad_pcb",
        "freeDSP__freeDSP-aurora__freeDSP-aurora.kicad_pcb",
        "freeDSP__freeDSP-aurora__AddOnB.kicad_pcb",
        "reform__reform__reform2-keyboard-pcb__reform2-keyboard.kicad_pcb",
        "reform__reform__reform2-trackball-pcb__reform2-trackball.kicad_pcb",
        "JohnnyGOX17__4ch-RF-FE__4ch_RF_FE_KiCad__4ch_RF_FE_KiCad.kicad_pcb",
        "AnaviTechnology__anavi-flex__RaspberyPI_Hat.kicad_pcb",
    ]
    warning = "05:06:47 PM: Warning: Legacy zone fill strategy is not supported anymore."
    for name in eight:
        assert is_legacy_zone_fill_warning({"file": name, "warnings": [warning]}) is True
    assert is_legacy_zone_fill_warning({"file": "other.kicad_pcb", "warnings": []}) is False


@pytest.mark.asyncio
async def test_legacy_fill_warning_marks_record_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(placement_truth, "_kicad_cli_version", lambda: "10.0.6")
    _patch_heavy_stages(monkeypatch)
    root, board_file = _make_corpus(tmp_path, legacy_warning=True)
    record = await collect_board_record(
        str(root),
        board_file,
        state="author",
        project_commit="c" * 40,
        kicad_cli_version="10.0.6",
        work_root=str(tmp_path / "work"),
    )
    assert record["corpus_identity"]["legacy_zone_fill_warning"] is True
    assert "legacy_zone_fill_reverification" in {gap["code"] for gap in record["gaps"]}


def test_compare_records_identical_and_differing_fields():
    left = {
        "schema_version": "v1",
        "panel": {"congestion": {"peak_density": 0.5}},
        "elapsed_s": 1.0,
        "working_path": "work/a",
        "nested": {"pcb_file": "x.kicad_pcb", "value": 2},
    }
    right = {
        "schema_version": "v1",
        "panel": {"congestion": {"peak_density": 0.5}},
        "elapsed_s": 9.0,
        "working_path": "work/b",
        "nested": {"pcb_file": "y.kicad_pcb", "value": 2},
    }
    same = compare_records(left, right)
    assert same["identical"] is True
    assert same["differing_fields"] == []

    right["panel"]["congestion"]["peak_density"] = 0.7
    different = compare_records(left, right)
    assert different["identical"] is False
    assert "panel.congestion.peak_density" in different["differing_fields"]
    assert different["differences"][0]["a"] == 0.5
    assert different["differences"][0]["b"] == 0.7


def test_time_limit_is_non_reproducible():
    record = {"stopped_reason": "time_limit", "placement": {"stopped_reason": "time_limit"}}
    assert is_reproducible(record) is False
    with pytest.raises(ValueError):
        require_reproducible(record)

    placement_only = {
        "stopped_reason": "converged",
        "placement": {"stopped_reason": "time_limit"},
    }
    assert is_reproducible(placement_only) is False
    assert is_reproducible(
        {"stopped_reason": "converged", "placement": {"stopped_reason": "max_passes"}}
    )


def test_prepare_working_copy_strips_author_copper(tmp_path):
    board = tmp_path / "source.kicad_pcb"
    board.write_text(
        "(kicad_pcb\n"
        "  (version 20260206)\n"
        '  (generator "pcbnew")\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
        '  (segment (start 0 0) (end 1 0) (width 0.2) (layer "F.Cu") (net 0))\n'
        '  (arc (start 0 0) (mid 1 1) (end 2 0) (width 0.2) (layer "F.Cu") (net 0))\n'
        '  (via (at 1 1) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 0))\n'
        '  (zone (net 0) (net_name "") (layer "F.Cu") '
        "(polygon (pts (xy 0 0) (xy 1 0) (xy 1 1) (xy 0 1))))\n"
        ")\n",
        encoding="utf-8",
    )
    original = board.read_bytes()
    work_dir = tmp_path / "work"
    target, preparation = prepare_working_copy(str(board), str(work_dir), remove_author_copper=True)
    assert board.read_bytes() == original
    assert preparation["author_copper_removed"] is True
    assert preparation["removed"] == {"segments": 1, "arcs": 1, "vias": 1, "zones": 1}
    tags = {str(node[0]) for node in load_pcb(target) if isinstance(node, list) and node}
    assert not tags & {"segment", "arc", "via", "zone"}

    work_dir_author = tmp_path / "work-author"
    target_author, preparation_author = prepare_working_copy(
        str(board), str(work_dir_author), remove_author_copper=False
    )
    assert preparation_author["author_copper_removed"] is False
    assert preparation_author["removed"] == {"segments": 0, "arcs": 0, "vias": 0, "zones": 0}
    tags_author = {
        str(node[0]) for node in load_pcb(target_author) if isinstance(node, list) and node
    }
    assert {"segment", "arc", "via", "zone"} <= tags_author


@pytest.mark.asyncio
async def test_auto_placed_record_strips_copper_and_runs_all_stages(tmp_path, monkeypatch):
    board_text = """(kicad_pcb
        (version 20260206)
        (generator \"pcbnew\")
        (generator_version \"10.0\")
        (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal))
        (gr_rect (start 0 0) (end 40 40)
            (stroke (width 0.05) (type default)) (layer \"Edge.Cuts\"))
        (segment (start 2 2) (end 3 2) (width 0.2) (layer \"F.Cu\") (net \"N1\"))
        (via (at 4 4) (size 0.6) (drill 0.3) (layers \"F.Cu\" \"B.Cu\") (net \"N1\"))
        (zone (net \"N1\") (net_name \"N1\") (layer \"F.Cu\")
            (polygon (pts (xy 5 5) (xy 9 5) (xy 9 9) (xy 5 9))))
        (footprint \"Test:U1\"
            (layer \"F.Cu\")
            (at 10 20)
            (property \"Reference\" \"U1\" (at 0 0 0) (layer \"F.SilkS\"))
            (fp_rect (start -1 -1) (end 1 1)
                (stroke (width 0.05) (type solid)) (fill none) (layer \"F.CrtYd\"))
            (pad \"1\" smd rect (at 0 0) (size 0.5 0.5) (layers \"F.Cu\") (net \"N1\"))
            (pad \"2\" smd rect (at 1 0) (size 0.5 0.5) (layers \"F.Cu\") (net \"N2\"))
        )
        (footprint \"Test:R1\"
            (layer \"F.Cu\")
            (at 30 20)
            (property \"Reference\" \"R1\" (at 0 0 0) (layer \"F.SilkS\"))
            (fp_rect (start -1 -1) (end 1 1)
                (stroke (width 0.05) (type solid)) (fill none) (layer \"F.CrtYd\"))
            (pad \"1\" smd rect (at 0 0) (size 0.5 0.5) (layers \"F.Cu\") (net \"N1\"))
            (pad \"2\" smd rect (at 1 0) (size 0.5 0.5) (layers \"F.Cu\") (net \"N2\"))
        )
    )\n"""
    monkeypatch.setattr(placement_truth, "_kicad_cli_version", lambda: "10.0.6")
    _patch_heavy_stages(monkeypatch)

    async def fake_route(path: str, options: dict):
        del path, options
        return {
            "state": "done",
            "total_overflow": 0.0,
            "subnets_total": 1,
            "subnets_done": 1,
            "per_subnet": [{"net": "N1", "status": "refined", "from": [], "to": []}],
            "result": {"converged": True},
        }

    monkeypatch.setattr(placement_truth, "_run_global_route", fake_route)
    root, board_file = _make_corpus(tmp_path, board_bytes=board_text.encode("utf-8"))
    record = await collect_board_record(
        str(root),
        board_file,
        state="auto-placed",
        project_commit="c" * 40,
        kicad_cli_version="10.0.6",
        work_root=str(tmp_path / "work"),
    )
    assert record["run_identity"]["board_state"] == "auto-placed"
    assert record["preparation"]["author_copper_removed"] is True
    assert record["preparation"]["removed"]["segments"] == 1
    assert record["preparation"]["removed"]["vias"] == 1
    assert record["preparation"]["removed"]["zones"] == 1
    assert record["placement"]["stopped_reason"] in {
        "converged",
        "max_passes",
        "max_actions",
    }
    assert record["placement"]["positions_hash"]
    assert record["placement"]["rotations_hash"]
    assert record["stopped_reason"] == record["placement"]["stopped_reason"]
    assert record["panel"]["baseline"]["hpwl_mm"] is not None
    assert record["drc"]["pre_route"] is not None
    assert record["drc"]["post_route"] is not None
    assert record["routing"]["state"] == "done"
    assert record["routing"]["options"] == {
        "track_width_mm": placement_truth.DEFAULT_TRACK_WIDTH_MM,
        "clearance_mm": placement_truth.DEFAULT_CLEARANCE_MM,
    }
    assert record["routing"]["options_source"]["track_width_mm"]["source"] == (
        "fallback_no_project_rules"
    )
    assert record["routing"]["ratsnest"] == {"unconnected_count": 0, "fully_routed": True}
    assert record["copper"]["totals"]["length_mm"] == 10.5
    assert record["reproducible"] is True
    serialized = json.dumps(record)
    assert str(tmp_path) not in serialized


def test_base_gaps_cover_section_2_5_instrumentation_boundary():
    codes = {entry["code"] for entry in BASE_GAPS}
    assert codes == {
        "filled_copper_area",
        "si_beyond_length_skew_delay_impedance",
        "emc",
        "quantitative_ir_drop_and_loop_inductance",
        "thermal",
        "assembly_test_accessibility",
    }
    assert all(entry["detail"] for entry in copy.deepcopy(list(BASE_GAPS)))
