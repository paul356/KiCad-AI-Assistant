"""Tests for issue #488 workflow tools: affected-net cleanup and checkpoints."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import time

import pytest

from kcaa.tools import pcb_workflow_tools
from kcaa.utils.pcb_footprint_utils import get_fp_property, iter_footprint_nodes
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

_CLEANUP_BOARD = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general (thickness 1.6))
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(31 "B.Cu" signal)
\t\t(44 "Edge.Cuts" user)
\t)
\t(net "N1")
\t(net "N2")
\t(net "N3")
\t(gr_rect (start 0 0) (end 50 50)
\t\t(stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
\t(footprint "Test:R1"
\t\t(layer "F.Cu")
\t\t(at 10 10)
\t\t(property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
\t\t(pad "2" smd rect (at 5 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
\t)
\t(footprint "Test:R2"
\t\t(layer "F.Cu")
\t\t(at 35 10)
\t\t(property "Reference" "R2" (at 0 0 0) (layer "F.SilkS"))
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
\t\t(pad "2" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
\t)
\t(footprint "Test:R3"
\t\t(layer "F.Cu")
\t\t(at 30 30)
\t\t(property "Reference" "R3" (at 0 0 0) (layer "F.SilkS"))
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N3"))
\t\t(pad "2" smd rect (at 5 0) (size 0.5 0.5) (layers "F.Cu") (net "N3"))
\t)
\t(segment (start 10 10) (end 35 10) (width 0.25) (layer "F.Cu") (net "N1") (uuid "seg-n1"))
\t(arc (start 15 10) (mid 25 13) (end 35 10) (width 0.25) (layer "F.Cu") (net "N2") (uuid "arc-n2"))
\t(via (at 10 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "N1") (uuid "via-n1"))
\t(segment (start 30 30) (end 35 30) (width 0.25) (layer "F.Cu") (net "N3") (uuid "seg-n3"))
\t(arc (start 35 30) (mid 36 31) (end 35 32) (width 0.25) (layer "B.Cu") (net "N3") (uuid "arc-n3"))
\t(via (at 35 30) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "N3") (uuid "via-n3"))
\t(zone (net "N1") (layer "F.Cu") (uuid "zone-n1")
\t\t(polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20)))
\t\t(filled_polygon (layer "F.Cu") (pts (xy 1 1) (xy 10 1) (xy 10 10) (xy 1 10)))
\t)
\t(zone (net "N3") (layer "F.Cu") (uuid "zone-n3")
\t\t(polygon (pts (xy 20 20) (xy 40 20) (xy 40 40) (xy 20 40)))
\t)
)
"""

_PLAN_BOARD_WITH_COPPER = """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
    (net "N1")
    (net "N2")
    (gr_rect (start 0 0) (end 40 40)
        (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))
    (footprint "Test:U1"
        (layer "F.Cu")
        (at 10 20)
        (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 11 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 10 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
    )
    (footprint "Test:R1"
        (layer "F.Cu")
        (at 25 10)
        (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 3 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
    )
    (footprint "Test:R2"
        (layer "F.Cu")
        (at 32 30)
        (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 3 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
    )
    (segment (start 10 20) (end 25 10) (width 0.25) (layer "F.Cu") (net "N1") (uuid "plan-seg-n1"))
    (arc (start 12 20) (mid 22 15) (end 27 10) (width 0.25) (layer "F.Cu") (net "N2") (uuid "plan-arc-n2"))
    (via (at 20 20) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "N1") (uuid "plan-via-n1"))
)
"""


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def workflow_tools() -> dict:
    mock = _MockMCP()
    pcb_workflow_tools.register_pcb_workflow_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def placement_tools() -> dict:
    from kcaa.tools.pcb_placement_tools import register_pcb_placement_tools

    mock = _MockMCP()
    register_pcb_placement_tools(mock)
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def board_path(tmp_path: Path) -> Path:
    path = tmp_path / "workflow.kicad_pcb"
    path.write_text(_CLEANUP_BOARD, encoding="utf-8")
    return path


def _snapshot(path: Path) -> tuple[bytes, int]:
    return path.read_bytes(), path.stat().st_mtime_ns


def _backup(path: Path) -> Path:
    return Path(str(path) + ".bak")


def _top_level_nodes(data: list, tag: str, net: str) -> list:
    out = []
    for node in data:
        if not (isinstance(node, list) and node and _sym(node[0]) == tag):
            continue
        for sub in node:
            if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "net":
                if any(isinstance(v, str) and _sym(v) == net for v in sub[1:]):
                    out.append(node)
    return out


def _top_level_zones(data: list) -> list:
    return [node for node in data if isinstance(node, list) and node and _sym(node[0]) == "zone"]


class TestAffectedNetCleanup:
    def test_dry_run_reports_without_touching_board(self, workflow_tools, board_path):
        before_bytes, before_mtime = _snapshot(board_path)
        result = _run(
            workflow_tools["pcb_clear_affected_nets"](pcb_path=str(board_path), refs=["R1"])
        )

        assert result["success"] is True
        assert result["dry_run"] is True
        assert result["written"] is False
        assert result["backup_path"] is None
        assert result["footprints"]["R1"]["nets"] == ["N1", "N2"]
        assert result["footprints"]["R1"]["pads"] == [
            {"pad": "1", "net": "N1"},
            {"pad": "2", "net": "N2"},
        ]
        by_net = {entry["net"]: entry for entry in result["affected_nets"]}
        assert set(by_net) == {"N1", "N2"}
        assert by_net["N1"]["tracks"] == by_net["N1"]["segments"] == 1
        assert by_net["N1"]["arcs"] == 0
        assert by_net["N1"]["vias"] == 1
        assert by_net["N1"]["total_objects"] == 2
        assert by_net["N1"]["layers"] == ["B.Cu", "F.Cu"]
        assert by_net["N1"]["layer_counts"] == {"B.Cu": 1, "F.Cu": 2}
        assert by_net["N1"]["bounds"] == {
            "min_x": 10.0,
            "min_y": 10.0,
            "max_x": 35.0,
            "max_y": 10.0,
        }
        assert by_net["N1"]["pad_count"] >= 2
        assert by_net["N1"]["connected"] is True
        assert by_net["N1"]["unconnected_pads"] == []
        assert by_net["N1"]["connectivity_error"] is None
        assert by_net["N2"]["segments"] == 0
        assert by_net["N2"]["arcs"] == 1
        assert by_net["N2"]["vias"] == 0
        assert by_net["N2"]["layers"] == ["F.Cu"]
        assert by_net["N2"]["connected"] is True
        assert result["counts"] == {
            "tracks": 1,
            "segments": 1,
            "arcs": 1,
            "vias": 1,
            "total": 3,
        }
        assert len(result["would_delete"]["objects"]) == 3
        assert _snapshot(board_path) == (before_bytes, before_mtime)
        assert not _backup(board_path).exists()

    def test_connectivity_error_is_unknown_not_disconnected(
        self, workflow_tools, board_path, monkeypatch
    ):
        def _boom(*args, **kwargs):
            raise RuntimeError("connectivity graph unavailable")

        monkeypatch.setattr(pcb_workflow_tools, "pads_connected", _boom)
        before = _snapshot(board_path)
        result = _run(
            workflow_tools["pcb_clear_affected_nets"](pcb_path=str(board_path), refs=["R1"])
        )

        assert result["success"] is True
        by_net = {entry["net"]: entry for entry in result["affected_nets"]}
        for net in ("N1", "N2"):
            assert by_net[net]["connected"] is None
            assert by_net[net]["unconnected_pads"] == []
            assert "connectivity graph unavailable" in by_net[net]["connectivity_error"]
        assert _snapshot(board_path) == before
        assert not _backup(board_path).exists()

    def test_execute_removes_only_affected_nets_and_keeps_other_bytes(
        self, workflow_tools, board_path
    ):
        original = board_path.read_text(encoding="utf-8")
        to_remove = ("seg-n1", "arc-n2", "via-n1")
        expected = "".join(
            line
            for line in original.splitlines(keepends=True)
            if not any(uid in line for uid in to_remove)
        )
        original_data = load_pcb(str(board_path))
        result = _run(
            workflow_tools["pcb_clear_affected_nets"](
                pcb_path=str(board_path), refs=["R1"], dry_run=False
            )
        )

        assert result["success"] is True
        assert result["dry_run"] is False
        assert result["written"] is True
        assert result["backup_path"] == str(_backup(board_path))
        assert _backup(board_path).read_text(encoding="utf-8") == original
        assert result["deleted_counts"] == {
            "tracks": 1,
            "segments": 1,
            "arcs": 1,
            "vias": 1,
            "total": 3,
        }
        assert {obj["kind"] for obj in result["deleted_objects"]} == {
            "segment",
            "arc",
            "via",
        }
        assert board_path.read_text(encoding="utf-8") == expected

        after_data = load_pcb(str(board_path))
        assert _top_level_nodes(after_data, "segment", "N1") == []
        assert _top_level_nodes(after_data, "arc", "N2") == []
        assert _top_level_nodes(after_data, "via", "N1") == []
        assert _top_level_nodes(after_data, "segment", "N3") == _top_level_nodes(
            original_data, "segment", "N3"
        )
        assert _top_level_nodes(after_data, "arc", "N3") == _top_level_nodes(
            original_data, "arc", "N3"
        )
        assert _top_level_nodes(after_data, "via", "N3") == _top_level_nodes(
            original_data, "via", "N3"
        )
        assert _top_level_zones(after_data) == _top_level_zones(original_data)

    def test_malformed_nested_board_is_rejected(self, workflow_tools, tmp_path):
        path = tmp_path / "malformed.kicad_pcb"
        path.write_text(
            "(kicad_pcb\n"
            "\t(version 20260206)\n"
            '\t(layers (0 "F.Cu" signal))\n'
            '\t(footprint "Test:R1"\n'
            '\t\t(layer "F.Cu")\n'
            "\t\t(at 0 0)\n"
            '\t\t(property "Reference" "R1" (at 0 0) (layer "F.SilkS"))\n'
            '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))\n'
            '\t\t(footprint "Test:R2"\n'
            '\t\t\t(layer "F.Cu")\n'
            "\t\t\t(at 10 10)\n"
            '\t\t\t(property "Reference" "R2" (at 10 10) (layer "F.SilkS"))\n'
            '\t\t\t(pad "1" smd rect (at 10 10) (size 0.5 0.5) (layers "F.Cu") (net "N1"))\n'
            "\t\t)\n"
            "\t)\n"
            ")\n",
            encoding="utf-8",
        )
        before = _snapshot(path)
        for dry_run in (True, False):
            result = _run(
                workflow_tools["pcb_clear_affected_nets"](
                    pcb_path=str(path), refs=["R1"], dry_run=dry_run
                )
            )
            assert result["success"] is False
            assert result["reason"] == "invalid_board"
            assert "nested" in result["error"]
            assert result["written"] is False
            assert result["backup_path"] is None
            assert _snapshot(path) == before
            assert not _backup(path).exists()

    def test_legacy_module_footprint_is_upgraded_for_analysis(self, workflow_tools, tmp_path):
        path = tmp_path / "legacy_module.kicad_pcb"
        path.write_text(
            "(kicad_pcb\n"
            "\t(version 20221018)\n"
            "\t(generator pcbnew)\n"
            '\t(layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '\t(module "Test:R1"\n'
            "\t\t(layer F.Cu)\n"
            "\t\t(at 10 10)\n"
            '\t\t(fp_text reference "R1" (at 0 -1.5) (layer "F.SilkS")\n'
            "\t\t\t(effects (font (size 1 1))))\n"
            '\t\t(fp_text value "10k" (at 0 1.5) (layer "F.Fab")\n'
            "\t\t\t(effects (font (size 1 1))))\n"
            '\t\t(pad 1 smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))\n'
            "\t)\n"
            '\t(segment (start 10 10) (end 30 10) (width 0.25) (layer "F.Cu") (net "N1") '
            '(uuid "legacy-seg"))\n'
            ")\n",
            encoding="utf-8",
        )
        before = _snapshot(path)
        dry = _run(workflow_tools["pcb_clear_affected_nets"](pcb_path=str(path), refs=["R1"]))
        assert dry["success"] is True, dry
        assert dry["footprints"]["R1"]["nets"] == ["N1"]
        assert dry["affected_nets"][0]["net"] == "N1"
        assert dry["written"] is False
        assert _snapshot(path) == before

        result = _run(
            workflow_tools["pcb_clear_affected_nets"](
                pcb_path=str(path), refs=["R1"], dry_run=False
            )
        )
        assert result["success"] is True, result
        assert result["written"] is True
        assert result["deleted_counts"]["total"] == 1
        text = path.read_text(encoding="utf-8")
        assert "legacy-seg" not in text
        # The deletion is span-based: footprint/module bytes are untouched.
        assert text.count('(module "Test:R1"') == 1
        data = load_pcb(str(path))
        assert [get_fp_property(node, "Reference") for node in iter_footprint_nodes(data)] == ["R1"]

    def test_no_affected_nets_is_noop(self, workflow_tools, tmp_path):
        path = tmp_path / "empty.kicad_pcb"
        path.write_text(
            """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(layers (0 "F.Cu" signal))
\t(footprint "Test:R1"
\t\t(layer "F.Cu")
\t\t(at 1 1)
\t\t(property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu"))
\t)
)
""",
            encoding="utf-8",
        )
        before = _snapshot(path)
        result = _run(
            workflow_tools["pcb_clear_affected_nets"](
                pcb_path=str(path), refs=["R1"], dry_run=False
            )
        )
        assert result["success"] is True
        assert result["written"] is False
        assert result["backup_path"] is None
        assert result["noop"] is True
        assert result["reason"] == "no_affected_nets"
        assert _snapshot(path) == before
        assert not _backup(path).exists()

    def test_affected_net_without_copper_is_noop(self, workflow_tools, tmp_path):
        path = tmp_path / "no_copper.kicad_pcb"
        path.write_text(
            """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(layers (0 "F.Cu" signal))
\t(footprint "Test:R1"
\t\t(layer "F.Cu")
\t\t(at 1 1)
\t\t(property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
\t)
)
""",
            encoding="utf-8",
        )
        before = _snapshot(path)
        result = _run(
            workflow_tools["pcb_clear_affected_nets"](
                pcb_path=str(path), refs=["R1"], dry_run=False
            )
        )
        assert result["success"] is True
        assert result["written"] is False
        assert result["backup_path"] is None
        assert result["noop"] is True
        assert result["reason"] == "nothing_to_delete"
        assert _snapshot(path) == before
        assert not _backup(path).exists()

    def test_unknown_reference_and_invalid_args_write_nothing(self, workflow_tools, board_path):
        before = _snapshot(board_path)
        unknown = _run(
            workflow_tools["pcb_clear_affected_nets"](
                pcb_path=str(board_path), refs=["R1", "NOPE"], dry_run=False
            )
        )
        assert unknown["success"] is False
        assert unknown["reason"] == "unknown_reference"
        assert unknown["unknown_refs"] == ["NOPE"]
        assert unknown["written"] is False
        assert _snapshot(board_path) == before
        assert not _backup(board_path).exists()

        for bad_refs in ([], ["R1", "R1"], [""]):
            bad = _run(
                workflow_tools["pcb_clear_affected_nets"](
                    pcb_path=str(board_path), refs=bad_refs, dry_run=False
                )
            )
            assert bad["success"] is False
            assert bad["reason"] == "invalid_argument"
            assert _snapshot(board_path) == before
            assert not _backup(board_path).exists()

    def test_apply_placement_plan_then_cleanup_reports_multi_pad_net(
        self, placement_tools, workflow_tools, tmp_path
    ):
        board = tmp_path / "plan.kicad_pcb"
        board.write_text(_PLAN_BOARD_WITH_COPPER, encoding="utf-8")
        plan = _run(placement_tools["pcb_plan_placement"](str(board), iterations=5, refine=False))
        assert plan["success"] is True
        applied = _run(placement_tools["pcb_apply_placement_plan"](plan["plan_id"], str(board)))
        assert applied["success"] is True
        assert applied["applied_count"] >= 1

        result = _run(workflow_tools["pcb_clear_affected_nets"](pcb_path=str(board), refs=["R1"]))
        assert result["success"] is True
        by_net = {entry["net"]: entry for entry in result["affected_nets"]}
        assert set(by_net) == {"N1", "N2"}
        assert by_net["N1"]["pad_count"] >= 3


class TestBoardCheckpoints:
    def test_save_and_list_are_read_only_for_board(self, workflow_tools, board_path, tmp_path):
        storage = tmp_path / "checkpoints"
        before_bytes, before_mtime = _snapshot(board_path)
        saved = _run(
            workflow_tools["save_pcb_checkpoint"](
                pcb_path=str(board_path),
                label="round-1",
                note="plan plan-abc; review clean; keep placement",
                iteration=1,
                storage_dir=str(storage),
            )
        )

        assert saved["success"] is True
        assert saved["checkpoint_id"]
        assert saved["sha256"] == hashlib.sha256(before_bytes).hexdigest()
        assert saved["label"] == "round-1"
        assert saved["note"] == "plan plan-abc; review clean; keep placement"
        assert saved["iteration"] == 1
        assert saved["pcb_path"] == str(board_path)
        assert Path(saved["checkpoint_path"]).is_file()
        assert storage in Path(saved["checkpoint_path"]).parents
        assert _snapshot(board_path) == (before_bytes, before_mtime)
        assert not _backup(board_path).exists()

        listed = _run(
            workflow_tools["list_pcb_checkpoints"](
                pcb_path=str(board_path), storage_dir=str(storage)
            )
        )
        assert listed["success"] is True
        assert listed["count"] == 1
        entry = listed["checkpoints"][0]
        assert entry["checkpoint_id"] == saved["checkpoint_id"]
        assert entry["sha256"] == saved["sha256"]
        assert entry["label"] == "round-1"
        assert entry["note"] == "plan plan-abc; review clean; keep placement"
        assert entry["iteration"] == 1
        assert entry["created_at"] == saved["created_at"]
        assert _snapshot(board_path) == (before_bytes, before_mtime)
        assert not _backup(board_path).exists()

    def test_env_override_redirects_storage(
        self, workflow_tools, board_path, tmp_path, monkeypatch
    ):
        storage = tmp_path / "env-checkpoints"
        monkeypatch.setenv("KCAA_PCB_CHECKPOINT_DIR", str(storage))
        saved = _run(workflow_tools["save_pcb_checkpoint"](pcb_path=str(board_path), label="env"))
        assert saved["success"] is True
        assert storage in Path(saved["checkpoint_path"]).parents

    def test_restore_is_byte_exact_and_creates_bak(self, workflow_tools, board_path, tmp_path):
        storage = tmp_path / "checkpoints"
        original = board_path.read_bytes()
        saved = _run(
            workflow_tools["save_pcb_checkpoint"](
                pcb_path=str(board_path), label="good", storage_dir=str(storage)
            )
        )
        assert saved["success"] is True

        modified = original + b"; external edit\n"
        board_path.write_bytes(modified)
        restored = _run(
            workflow_tools["restore_pcb_checkpoint"](
                pcb_path=str(board_path),
                checkpoint_id=saved["checkpoint_id"],
                storage_dir=str(storage),
            )
        )

        assert restored["success"] is True
        assert restored["written"] is True
        assert restored["checkpoint_id"] == saved["checkpoint_id"]
        assert restored["sha256"] == saved["sha256"]
        assert restored["backup_path"] == str(_backup(board_path))
        assert board_path.read_bytes() == original
        assert _backup(board_path).read_bytes() == modified
        assert not list(tmp_path.glob("*.tmp"))

    def test_restore_unknown_id_writes_nothing(self, workflow_tools, board_path, tmp_path):
        storage = tmp_path / "checkpoints"
        _run(
            workflow_tools["save_pcb_checkpoint"](
                pcb_path=str(board_path), storage_dir=str(storage)
            )
        )
        before = _snapshot(board_path)
        result = _run(
            workflow_tools["restore_pcb_checkpoint"](
                pcb_path=str(board_path),
                checkpoint_id="missing-checkpoint",
                storage_dir=str(storage),
            )
        )
        assert result["success"] is False
        assert result["reason"] == "checkpoint_not_found"
        assert result["written"] is False
        assert _snapshot(board_path) == before
        assert not _backup(board_path).exists()

    def test_restore_rejects_unsafe_id_even_if_record_exists_outside(
        self, workflow_tools, board_path, tmp_path
    ):
        storage = tmp_path / "checkpoints"
        saved = _run(
            workflow_tools["save_pcb_checkpoint"](
                pcb_path=str(board_path), storage_dir=str(storage)
            )
        )
        assert saved["success"] is True
        record = json.loads(Path(saved["checkpoint_path"]).read_text(encoding="utf-8"))
        record["checkpoint_id"] = "../escape"
        (storage / "escape.json").write_text(json.dumps(record), encoding="utf-8")
        before = _snapshot(board_path)

        result = _run(
            workflow_tools["restore_pcb_checkpoint"](
                pcb_path=str(board_path),
                checkpoint_id="../escape",
                storage_dir=str(storage),
            )
        )
        assert result["success"] is False
        assert result["reason"] == "invalid_checkpoint_id"
        assert result["written"] is False
        assert _snapshot(board_path) == before
        assert not _backup(board_path).exists()

    def test_restore_rejects_record_id_mismatch(self, workflow_tools, board_path, tmp_path):
        storage = tmp_path / "checkpoints"
        saved = _run(
            workflow_tools["save_pcb_checkpoint"](
                pcb_path=str(board_path), storage_dir=str(storage)
            )
        )
        checkpoint_path = Path(saved["checkpoint_path"])
        record = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        record["checkpoint_id"] = "different-checkpoint-id"
        checkpoint_path.write_text(json.dumps(record), encoding="utf-8")
        before = _snapshot(board_path)

        result = _run(
            workflow_tools["restore_pcb_checkpoint"](
                pcb_path=str(board_path),
                checkpoint_id=saved["checkpoint_id"],
                storage_dir=str(storage),
            )
        )
        assert result["success"] is False
        assert result["reason"] == "checkpoint_id_mismatch"
        assert result["written"] is False
        assert _snapshot(board_path) == before
        assert not _backup(board_path).exists()

    def test_restore_corrupted_archive_writes_nothing(self, workflow_tools, board_path, tmp_path):
        storage = tmp_path / "checkpoints"
        saved = _run(
            workflow_tools["save_pcb_checkpoint"](
                pcb_path=str(board_path), storage_dir=str(storage)
            )
        )
        checkpoint_path = Path(saved["checkpoint_path"])
        checkpoint_path.write_text("{not valid json", encoding="utf-8")
        before = _snapshot(board_path)

        result = _run(
            workflow_tools["restore_pcb_checkpoint"](
                pcb_path=str(board_path),
                checkpoint_id=saved["checkpoint_id"],
                storage_dir=str(storage),
            )
        )
        assert result["success"] is False
        assert result["reason"] == "corrupted_checkpoint"
        assert result["written"] is False
        assert _snapshot(board_path) == before
        assert not _backup(board_path).exists()

    def test_restore_hash_mismatch_writes_nothing(self, workflow_tools, board_path, tmp_path):
        import base64

        storage = tmp_path / "checkpoints"
        saved = _run(
            workflow_tools["save_pcb_checkpoint"](
                pcb_path=str(board_path), storage_dir=str(storage)
            )
        )
        checkpoint_path = Path(saved["checkpoint_path"])
        record = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        original = board_path.read_bytes()
        tampered = bytes([original[0] ^ 0x01]) + original[1:]
        assert len(tampered) == len(original) and tampered != original
        record["content_b64"] = base64.b64encode(tampered).decode("ascii")
        checkpoint_path.write_text(json.dumps(record), encoding="utf-8")
        before = _snapshot(board_path)

        result = _run(
            workflow_tools["restore_pcb_checkpoint"](
                pcb_path=str(board_path),
                checkpoint_id=saved["checkpoint_id"],
                storage_dir=str(storage),
            )
        )
        assert result["success"] is False
        assert result["reason"] == "hash_mismatch"
        assert result["written"] is False
        assert _snapshot(board_path) == before
        assert not _backup(board_path).exists()

    def test_retention_keeps_newest(self, workflow_tools, board_path, tmp_path):
        storage = tmp_path / "checkpoints"
        ids = []
        for index in range(4):
            result = _run(
                workflow_tools["save_pcb_checkpoint"](
                    pcb_path=str(board_path),
                    label=f"round-{index}",
                    keep=2,
                    storage_dir=str(storage),
                )
            )
            assert result["success"] is True
            ids.append(result["checkpoint_id"])
            time.sleep(0.001)
        listed = _run(
            workflow_tools["list_pcb_checkpoints"](
                pcb_path=str(board_path), storage_dir=str(storage)
            )
        )
        assert listed["count"] == 2
        assert [entry["checkpoint_id"] for entry in listed["checkpoints"]] == [
            ids[3],
            ids[2],
        ]


class TestWorkflowWiring:
    def test_cleanup_policy_and_registration(self, workflow_tools):
        from kicad_plugin.tool_registry import TOOL_POLICIES

        assert set(workflow_tools) == {
            "pcb_clear_affected_nets",
            "save_pcb_checkpoint",
            "list_pcb_checkpoints",
            "restore_pcb_checkpoint",
        }
        policy = TOOL_POLICIES["pcb_clear_affected_nets"]
        assert policy.kind == "file_mutation"
        assert policy.path_arg == "pcb_path"
        assert policy.dry_run_arg == "dry_run"
        assert TOOL_POLICIES["pcb_clear_affected_nets"].auto_snapshot is True
        assert TOOL_POLICIES["pcb_clear_affected_nets"].mark_dirty is True
        for name in (
            "save_pcb_checkpoint",
            "list_pcb_checkpoints",
            "restore_pcb_checkpoint",
        ):
            assert name in TOOL_POLICIES

    def test_workflow_skill_and_docs_use_existing_tools_only(self):
        from kicad_plugin import llm_client

        root = Path(__file__).resolve().parents[3]
        skill = (root / "kicad_plugin" / "skills" / "pcb_workflow.md").read_text(encoding="utf-8")
        meta = llm_client._parse_skill_front_matter(skill)
        assert set(meta.get("tools") or []) == {
            "pcb_clear_affected_nets",
            "save_pcb_checkpoint",
            "list_pcb_checkpoints",
            "restore_pcb_checkpoint",
        }
        docs = (root / "docs" / "pcb-workflow.md").read_text(encoding="utf-8")
        required = [
            "pcb_plan_placement",
            "pcb_apply_placement_plan",
            "pcb_review_placement",
            "score_placement",
            "run_placement_gate",
            "pcb_route_plan",
            "pcb_route_execute",
            "pcb_review_routing",
            "pcb_delete_tracks",
            "pcb_route_points",
            "pcb_clear_affected_nets",
            "save_pcb_checkpoint",
            "list_pcb_checkpoints",
            "restore_pcb_checkpoint",
            "run_drc_check",
        ]
        for name in required:
            assert name in skill and name in docs
        for removed in (
            "pcb_route_drc_loop",
            "pcb_route_global",
            "get_global_route_status",
            "cancel_global_route",
        ):
            assert removed not in skill
            assert removed not in docs
