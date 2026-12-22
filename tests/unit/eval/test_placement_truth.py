"""Unit tests for the B2 placement ground-truth collection pipeline."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from kcaa.eval import placement_truth
from kcaa.eval.placement_truth import (
    BASE_GAPS,
    LEGACY_FILL_BOARD_COUNT,
    collect_board_record,
    collect_corpus,
    compare_records,
    is_legacy_zone_fill_warning,
    is_reproducible,
    prepare_working_copy,
    require_reproducible,
    verify_collection,
)
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.project_resolution import find_project_file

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
    with_project: bool = False,
) -> tuple[Path, str]:
    root = tmp_path / "corpus"
    (root / "boards-current").mkdir(parents=True)
    (root / "boards").mkdir(parents=True)
    payload = board_bytes if board_bytes is not None else FIXTURE.read_bytes()
    if board_current:
        (root / "boards-current" / BOARD_FILE).write_bytes(payload)
        if with_project:
            (root / "boards-current" / (Path(BOARD_FILE).stem + ".kicad_pro")).write_text(
                json.dumps({"meta": {"filename": "board.kicad_pro"}}), encoding="utf-8"
            )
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


def _add_board(
    root: Path,
    file_name: str,
    *,
    class_label: str = "B",
    family: str = "other-family",
    tier: str = "unrouted",
    current: bool = True,
) -> None:
    payload = FIXTURE.read_bytes()
    if current:
        (root / "boards-current" / file_name).write_bytes(payload)
    else:
        (root / "boards" / file_name).write_bytes(payload)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    manifest[0]["boards"].append(
        {"path": f"other/{file_name}", "stored_as": f"injected/path/{file_name}"}
    )
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    testset = json.loads((root / "testset.json").read_text(encoding="utf-8"))
    testset["accepted"].append({"file": file_name, "tier": tier, "sha256": "e" * 64})
    (root / "testset.json").write_text(json.dumps(testset), encoding="utf-8")
    labels = json.loads((root / "class-labels.json").read_text(encoding="utf-8"))
    labels.append({"file": file_name, "class": class_label, "family": family, "rationale": "x"})
    (root / "class-labels.json").write_text(json.dumps(labels), encoding="utf-8")
    conversion = json.loads((root / "conversion.json").read_text(encoding="utf-8"))
    conversion.append(
        {"file": file_name, "status": "ok" if current else "upgrade-failed", "warnings": []}
    )
    (root / "conversion.json").write_text(json.dumps(conversion), encoding="utf-8")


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
            "callable": "run_drc_check",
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
            "callable": "get_ratsnest",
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
        "corpus_snapshot",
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
    assert record["panel"]["callable"] == "score_placement"
    assert record["panel"]["score_placement"]["congestion"]["peak_density"] == 0.42
    assert record["legality"]["gate_passed"] is not None
    assert record["drc"]["pre_route"] is None
    assert record["drc"]["post_route"]["callable"] == "run_drc_check"
    assert record["drc"]["post_route"]["arguments"] == placement_truth.DRC_ARGUMENTS
    assert record["drc"]["post_route"]["board_written"] is False
    assert record["drc"]["post_route"]["refill_applied"] is True
    assert record["routing"]["ratsnest"] == {
        "callable": "get_ratsnest",
        "unconnected_count": 0,
        "fully_routed": True,
    }
    assert record["corpus_snapshot"]["testset_sha256"]
    assert record["copper"]["totals"]["unrouted_nets"] == 0
    assert record["copper"]["zones"]["per_zone"][0]["fill"] is True
    assert record["copper"]["callables"]["length_report"] == "pcb_get_length_report"
    assert record["copper"]["arguments"]["length_report"] == {
        "scope": "board",
        "names": None,
        "options": {"pad_to_pad": True, "per_layer": True},
    }
    assert record["copper"]["arguments"]["pairs"] == {
        "scope": "pair",
        "options": {"pad_to_pad": True},
    }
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
    assert record["run_identity"]["board_state"] == "conversion_gap"
    assert record["corpus_snapshot"]["testset_sha256"]
    assert record["corpus_identity"]["conversion_status"] == "not_available_in_boards_current"
    assert record["corpus_identity"]["board_file"] == f"boards/{board_file}"
    assert record["panel"]["score_placement"] is None
    assert record["drc"]["pre_route"] is None
    assert record["drc"]["post_route"] is None
    assert record["routing"]["ratsnest"] == {
        "callable": "get_ratsnest",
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
    assert len(eight) == LEGACY_FILL_BOARD_COUNT
    warning = "05:06:47 PM: Warning: Legacy zone fill strategy is not supported anymore."
    for name in eight:
        assert is_legacy_zone_fill_warning({"file": name, "warnings": [warning]}) is True
    # Filename fallback also flags exactly the eight when warning text is absent.
    assert sum(is_legacy_zone_fill_warning({"file": name, "warnings": []}) for name in eight) == (
        LEGACY_FILL_BOARD_COUNT
    )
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
    with pytest.raises(ValueError, match="time_limit"):
        require_reproducible(placement_only)
    routing_timeout = {
        "stopped_reason": "routing_timeout",
        "placement": {"stopped_reason": "converged"},
    }
    assert is_reproducible(routing_timeout) is False
    with pytest.raises(ValueError, match="routing_timeout"):
        require_reproducible(routing_timeout)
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

    async def fake_route(path: str, options: dict, *, timeout_s=None):
        del path, options, timeout_s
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
    assert record["corpus_snapshot"]["testset_sha256"]
    assert record["placement"]["callable"] == "plan_placement"
    assert record["placement"]["apply_callable"] == "apply_positions"
    assert record["panel"]["callable"] == "score_placement"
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
    assert record["routing"]["ratsnest"] == {
        "callable": "get_ratsnest",
        "unconnected_count": 0,
        "fully_routed": True,
    }
    assert record["corpus_snapshot"]["testset_sha256"]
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


@pytest.mark.asyncio
async def test_prepare_working_copy_copies_kicad_pro_and_gaps_reflect_it(tmp_path, monkeypatch):
    source_pcb = tmp_path / "source.kicad_pcb"
    source_pcb.write_text("(kicad_pcb (version 20260206))\n", encoding="utf-8")
    (tmp_path / "source.kicad_pro").write_text("{}", encoding="utf-8")
    target, preparation = prepare_working_copy(
        str(source_pcb), str(tmp_path / "work"), remove_author_copper=False
    )
    assert preparation["project_file_copied"] is True
    assert find_project_file(target) == str(Path(target).parent / "source.kicad_pro")

    monkeypatch.setattr(placement_truth, "_kicad_cli_version", lambda: "10.0.6")
    _patch_heavy_stages(monkeypatch)
    root, board_file = _make_corpus(tmp_path, with_project=True)
    record = await collect_board_record(
        str(root),
        board_file,
        state="author",
        project_commit="c" * 40,
        kicad_cli_version="10.0.6",
        work_root=str(tmp_path / "work2"),
    )
    assert record["preparation"]["project_file_copied"] is True
    gap_codes = {gap["code"] for gap in record["gaps"]}
    assert "missing_kicad_pro" not in gap_codes
    assert "inert_netclass_weighting" not in gap_codes


@pytest.mark.asyncio
async def test_collect_corpus_version_identical_across_states_and_deduped(tmp_path, monkeypatch):
    root, board_file = _make_corpus(tmp_path)

    async def fake_collect(_root, file_name, *, state, **kwargs):
        del kwargs
        return {
            "corpus_identity": {"board_file": f"boards-current/{file_name}"},
            "run_identity": {"board_state": state},
        }

    monkeypatch.setattr(placement_truth, "collect_board_record", fake_collect)
    author = await collect_corpus(str(root), classes=["A"], states=("author",))
    auto = await collect_corpus(str(root), classes=["A"], states=("auto-placed",))
    both = await collect_corpus(str(root), classes=["A"], states=("author", "auto-placed"))
    assert author["corpus_version"] == auto["corpus_version"]
    assert author["corpus_version"] == both["corpus_version"]
    rows = both["corpus_version"]["boards"]
    assert len(rows) == 1
    assert rows[0]["board_file"] == f"boards-current/{board_file}"
    assert len({row["board_file"] for row in rows}) == len(rows)
    assert both["corpus_version"]["version_id"] == author["corpus_version"]["version_id"]


@pytest.mark.asyncio
async def test_collect_corpus_filters_class_board_and_state(tmp_path, monkeypatch):
    root, board_a = _make_corpus(tmp_path, class_label="A", tier="routed-reference")
    board_b = "other__owner__board.kicad_pcb"
    _add_board(root, board_b, class_label="B", family="other-family", tier="unrouted")

    async def fake_collect(_root, file_name, *, state, **kwargs):
        del kwargs
        return {
            "corpus_identity": {"board_file": f"boards-current/{file_name}"},
            "run_identity": {"board_state": state},
        }

    monkeypatch.setattr(placement_truth, "collect_board_record", fake_collect)
    only_a_author = await collect_corpus(str(root), classes=["A"], states=("author",))
    assert [
        (r["corpus_identity"]["board_file"], r["run_identity"]["board_state"])
        for r in only_a_author["records"]
    ] == [(f"boards-current/{board_a}", "author")]
    by_family = await collect_corpus(str(root), boards=["test-family"], states=("auto-placed",))
    assert [r["corpus_identity"]["board_file"] for r in by_family["records"]] == [
        f"boards-current/{board_a}"
    ]
    only_b_auto = await collect_corpus(str(root), classes=["B"], states=("auto-placed",))
    assert [r["corpus_identity"]["board_file"] for r in only_b_auto["records"]] == [
        f"boards-current/{board_b}"
    ]


@pytest.mark.asyncio
async def test_conversion_gap_author_state_is_not_labelled_author(tmp_path, monkeypatch):
    monkeypatch.setattr(placement_truth, "_kicad_cli_version", lambda: "10.0.6")
    root, board_file = _make_corpus(tmp_path, board_current=False, tier="unrouted", class_label="A")
    with pytest.raises(ValueError, match="routed-reference"):
        await collect_board_record(
            str(root),
            board_file,
            state="author",
            project_commit="c" * 40,
            kicad_cli_version="10.0.6",
        )
    author_only = await collect_corpus(
        str(root), states=("author",), project_commit="c" * 40, kicad_cli_version="10.0.6"
    )
    assert author_only["records"] == []
    auto = await collect_corpus(
        str(root), states=("auto-placed",), project_commit="c" * 40, kicad_cli_version="10.0.6"
    )
    assert len(auto["records"]) == 1
    assert auto["records"][0]["run_identity"]["board_state"] == "conversion_gap"
    assert auto["records"][0]["stopped_reason"] == "conversion_gap"


def test_verify_collection_identical_and_tampered():
    record = {
        "corpus_identity": {"board_file": "boards-current/a.kicad_pcb"},
        "run_identity": {"board_state": "author"},
        "panel": {"peak": 0.5},
    }
    fresh = {"records": [copy.deepcopy(record)]}
    existing = {"records": [copy.deepcopy(record)]}
    assert verify_collection(existing, fresh)["identical"] is True
    existing["records"][0]["panel"]["peak"] = 0.9
    result = verify_collection(existing, fresh)
    assert result["identical"] is False
    assert result["determinism_failures"][0]["differing_fields"] == ["panel.peak"]


def test_pinned_callable_kwargs_for_drc_length_ratsnest_and_panel(monkeypatch):
    import asyncio

    import kcaa.tools.drc_tools as drc_tools
    import kcaa.tools.pcb_length_tools as length_tools
    import kcaa.tools.pcb_query_tools as query_tools

    drc_calls = []
    length_calls = []
    ratsnest_calls = []

    async def fake_drc(**kwargs):
        drc_calls.append(kwargs)
        return {"success": True, "violations": [], "error_count": 0, "warning_count": 0}

    def fake_length(*args, **kwargs):
        length_calls.append((args, kwargs))
        return {"success": True, "totals": {}, "nets": []}

    def fake_ratsnest(*args, **kwargs):
        ratsnest_calls.append((args, kwargs))
        return {"unconnected_count": 0, "fully_routed": True}

    monkeypatch.setattr(drc_tools, "run_drc_check_impl", fake_drc)
    monkeypatch.setattr(length_tools, "compute_length_report", fake_length)
    monkeypatch.setattr(query_tools, "compute_ratsnest", fake_ratsnest)

    drc = asyncio.run(placement_truth._drc_check("board.kicad_pcb"))
    assert drc["callable"] == "run_drc_check"
    assert drc_calls == [
        {
            "project_path": "board.kicad_pcb",
            "severity": "all",
            "schematic_parity": False,
            "all_track_errors": True,
            "refill_zones": True,
            "persist_refill": False,
        }
    ]
    placement_truth._measure_board_length("board.kicad_pcb", None)
    args, kwargs = length_calls[0]
    assert args == ("board.kicad_pcb", "board")
    assert kwargs["names"] is None
    assert kwargs["options"] == {"pad_to_pad": True, "per_layer": True}
    assert kwargs["data"] is None
    ratsnest = placement_truth._measure_ratsnest("board.kicad_pcb")
    assert ratsnest["callable"] == "get_ratsnest"
    assert ratsnest_calls == [(("board.kicad_pcb",), {})]

    panel_calls = []

    async def fake_score(path, *, baseline=None, include_indicators=False):
        panel_calls.append((path, baseline, include_indicators))
        return {"ok": True}

    monkeypatch.setattr(placement_truth, "_get_tool", lambda name: fake_score)
    panel = asyncio.run(placement_truth._score_panel("board.kicad_pcb", baseline={"hpwl_mm": 1.0}))
    assert panel == {"ok": True}
    assert panel_calls == [("board.kicad_pcb", {"hpwl_mm": 1.0}, True)]


@pytest.mark.asyncio
async def test_plan_refinement_budget_and_rotations_forwarded(tmp_path, monkeypatch):
    from kcaa.placement.refinement import RefinementConfig, RefinementResult

    monkeypatch.setattr(placement_truth, "_kicad_cli_version", lambda: "10.0.6")
    _patch_heavy_stages(monkeypatch)

    def fake_legality(*args, **kwargs):
        del args, kwargs
        return {"gate_passed": True, "violation_count": 0, "violations": []}

    monkeypatch.setattr(placement_truth, "_legality_record", fake_legality)
    captured: dict = {}

    class FakePlan:
        positions = {"U1": (10.0, 20.0), "R1": (30.0, 20.0)}
        movable = frozenset({"U1", "R1"})
        refinement = RefinementResult(
            positions=positions,
            rotations={"U1": 90.0},
            objective_before=1.0,
            objective_after=0.9,
            actions_attempted=0,
            actions_accepted=0,
            actions_rejected=0,
            accepted_moves=0,
            accepted_swaps=0,
            accepted_rotations=0,
            passes_completed=1,
            stopped_reason="converged",
            legality_before={},
            legality_after={},
            config=RefinementConfig(time_limit_s=7.5),
        )

    def fake_plan_placement(data, **kwargs):
        del data
        captured["plan_kwargs"] = kwargs
        return FakePlan()

    def fake_apply(data, positions, *, rotations=None):
        del data, positions
        captured["rotations"] = rotations

    async def fake_route(path, options, *, timeout_s=None):
        del path, options, timeout_s
        return {
            "state": "done",
            "total_overflow": 0.0,
            "subnets_total": 1,
            "subnets_done": 1,
            "per_subnet": [],
            "result": {"converged": True},
        }

    monkeypatch.setattr(placement_truth, "plan_placement", fake_plan_placement)
    monkeypatch.setattr(placement_truth, "apply_positions", fake_apply)
    monkeypatch.setattr(placement_truth, "_run_global_route", fake_route)

    board_text = """(kicad_pcb
        (version 20260206)
        (generator \"pcbnew\")
        (generator_version \"10.0\")
        (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal))
        (gr_rect (start 0 0) (end 40 40)
            (stroke (width 0.05) (type default)) (layer \"Edge.Cuts\"))
        (footprint \"Test:U1\"
            (layer \"F.Cu\") (at 10 20)
            (property \"Reference\" \"U1\" (at 0 0 0) (layer \"F.SilkS\"))
            (fp_rect (start -1 -1) (end 1 1)
                (stroke (width 0.05) (type solid)) (fill none) (layer \"F.CrtYd\"))
            (pad \"1\" smd rect (at 0 0) (size 0.5 0.5) (layers \"F.Cu\") (net \"N1\"))
        )
        (footprint \"Test:R1\"
            (layer \"F.Cu\") (at 30 20)
            (property \"Reference\" \"R1\" (at 0 0 0) (layer \"F.SilkS\"))
            (fp_rect (start -1 -1) (end 1 1)
                (stroke (width 0.05) (type solid)) (fill none) (layer \"F.CrtYd\"))
            (pad \"1\" smd rect (at 0 0) (size 0.5 0.5) (layers \"F.Cu\") (net \"N1\"))
        )
    )\n"""
    root, board_file = _make_corpus(tmp_path, board_bytes=board_text.encode("utf-8"))
    record = await collect_board_record(
        str(root),
        board_file,
        state="auto-placed",
        project_commit="c" * 40,
        kicad_cli_version="10.0.6",
        work_root=str(tmp_path / "work"),
        refinement_time_limit_s=7.5,
    )
    assert captured["plan_kwargs"]["refine"] is True
    assert captured["plan_kwargs"]["refinement"].time_limit_s == 7.5
    assert captured["rotations"] == {"U1": 90.0}
    assert record["placement"]["config"]["time_limit_s"] == 7.5
    assert record["placement"]["stopped_reason"] == "converged"


@pytest.mark.asyncio
async def test_route_poll_timeout_cancels_and_records_timeout(monkeypatch):
    calls = []

    async def fake_batch(pcb_path, *, nets=None, dry_run=False, options=None, timeout_s=None):
        calls.append(
            {
                "pcb_path": pcb_path,
                "nets": nets,
                "dry_run": dry_run,
                "options": options,
                "timeout_s": timeout_s,
            }
        )
        return {
            "state": "timeout",
            "error": f"global routing timed out after {timeout_s:g}s",
            "total_overflow": 1.0,
            "subnets_total": 2,
            "subnets_done": 0,
            "per_subnet": [],
        }

    monkeypatch.setattr(placement_truth, "run_pcb_route_batch", fake_batch)
    status = await placement_truth._run_global_route(
        "board.kicad_pcb",
        {"track_width_mm": 0.2, "clearance_mm": 0.2},
        timeout_s=0.01,
    )
    assert status["state"] == "timeout"
    assert status["timeout_s"] == 0.01
    assert "timed out" in status["error"]
    assert calls == [
        {
            "pcb_path": "board.kicad_pcb",
            "nets": None,
            "dry_run": False,
            "options": {"track_width_mm": 0.2, "clearance_mm": 0.2},
            "timeout_s": 0.01,
        }
    ]
    routing = placement_truth._routing_record(
        status,
        {"track_width_mm": 0.2, "clearance_mm": 0.2},
        {},
        timeout_s=0.01,
    )
    assert routing["state"] == "timeout"
    assert routing["timeout_s"] == 0.01
    assert "timed out" in routing["error"]


@pytest.mark.asyncio
async def test_score_panel_reaches_registered_score_placement_with_indicators(
    tmp_path, monkeypatch
):
    import shutil

    from kcaa.tools import pcb_query_tools

    board = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, board)
    called = []

    async def fake_build_indicators(pcb_path, *, data=None):
        called.append((pcb_path, data is not None))
        return {
            "drc": {"success": True, "error_count": 0, "warning_count": 0},
            "routing_completion": {"unconnected_count": 0, "fully_routed": True},
            "copper_quantity": {"via_count": 0, "unrouted_nets": 0},
            "pairs": {"applicability": "no_pairs", "skew_mm": None, "uncoupled_mm": None},
        }

    monkeypatch.setattr(pcb_query_tools, "build_indicators", fake_build_indicators)
    monkeypatch.setattr(placement_truth, "_TOOLS", None)
    panel = await placement_truth._score_panel(str(board), baseline=None)
    assert called
    assert called[0][0] == str(board)
    assert panel["indicators"]["drc"]["success"] is True


@pytest.mark.asyncio
async def test_auto_placed_route_timeout_records_stopped_state(tmp_path, monkeypatch):
    monkeypatch.setattr(placement_truth, "_kicad_cli_version", lambda: "10.0.6")
    _patch_heavy_stages(monkeypatch)

    def fake_legality(*args, **kwargs):
        del args, kwargs
        return {"gate_passed": True, "violation_count": 0, "violations": []}

    async def fake_route(path, options, *, timeout_s=None):
        del path, options
        return {
            "state": "timeout",
            "error": f"global routing timed out after {timeout_s:g}s",
            "timeout_s": timeout_s,
            "total_overflow": 0.0,
            "subnets_total": 1,
            "subnets_done": 0,
            "per_subnet": [],
        }

    monkeypatch.setattr(placement_truth, "_legality_record", fake_legality)
    monkeypatch.setattr(placement_truth, "_run_global_route", fake_route)
    board_text = """(kicad_pcb
        (version 20260206)
        (generator \"pcbnew\")
        (generator_version \"10.0\")
        (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal))
        (gr_rect (start 0 0) (end 40 40)
            (stroke (width 0.05) (type default)) (layer \"Edge.Cuts\"))
        (footprint \"Test:U1\" (layer \"F.Cu\") (at 10 20)
            (property \"Reference\" \"U1\" (at 0 0 0) (layer \"F.SilkS\"))
            (fp_rect (start -1 -1) (end 1 1) (stroke (width 0.05) (type solid))
                (fill none) (layer \"F.CrtYd\"))
            (pad \"1\" smd rect (at 0 0) (size 0.5 0.5) (layers \"F.Cu\") (net \"N1\"))
        )
        (footprint \"Test:R1\" (layer \"F.Cu\") (at 30 20)
            (property \"Reference\" \"R1\" (at 0 0 0) (layer \"F.SilkS\"))
            (fp_rect (start -1 -1) (end 1 1) (stroke (width 0.05) (type solid))
                (fill none) (layer \"F.CrtYd\"))
            (pad \"1\" smd rect (at 0 0) (size 0.5 0.5) (layers \"F.Cu\") (net \"N1\"))
        )
    )\n"""
    root, board_file = _make_corpus(tmp_path, board_bytes=board_text.encode("utf-8"))
    record = await collect_board_record(
        str(root),
        board_file,
        state="auto-placed",
        project_commit="c" * 40,
        kicad_cli_version="10.0.6",
        work_root=str(tmp_path / "work"),
        route_timeout_s=0.5,
    )
    assert record["stopped_reason"] == "routing_timeout"
    assert record["routing"]["state"] == "timeout"
    assert record["routing"]["timeout_s"] == 0.5
    assert "timed out" in record["routing"]["error"]
    assert record["drc"]["post_route"] is None
    assert record["reproducible"] is False
