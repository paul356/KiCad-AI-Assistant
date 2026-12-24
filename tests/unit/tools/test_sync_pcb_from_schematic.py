"""Tests for the headless ``sync_pcb_from_schematic`` MCP tool.

Covers the dry-run default (byte-for-byte no write), the write path (placement
+ per-pad net update + sheet-association properties), the three narrowing
toggles, idempotency, the six error/skip branches (missing schematic, missing
board, netlist error, missing footprint property, unknown footprint, pad
without a net), name-only pad net references with no top-level net table, and
the registry/skill declarations.
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest
import sexpdata

from kcaa.utils.kicad_cli import find_kicad_cli
from kcaa.utils.netlist_parser import KICAD_CLI_NOT_FOUND, clear_netlist_cache
from kcaa.utils.pcb_footprint_utils import (
    get_fp_property,
    get_fp_reference,
    iter_footprint_nodes,
)
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

CLI = find_kicad_cli()

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "integration", "fixtures")
BOARD_FIXTURE = os.path.join(FIXTURE_DIR, "test_routing_board.kicad_pcb")

# Minimal but real KiCad 10 footprint: 2 SMD pads at (-0.5, 0) / (0.5, 0).
FOOTPRINT_MOD = """(footprint "R_0402_1005Metric"
\t(layer "F.Cu")
\t(attr smd)
\t(fp_text reference "R" (at 0 -1.5) (layer "F.SilkS") hide)
\t(fp_text value "R_0402_1005Metric" (at 0 1.5) (layer "F.Fab"))
\t(fp_line (start -1.05 -0.6) (end 1.05 -0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start 1.05 -0.6) (end 1.05 0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start 1.05 0.6) (end -1.05 0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start -1.05 0.6) (end -1.05 -0.6) (layer "F.CrtYd") (width 0.05))
\t(pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(model "${KICAD8_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0402_1005Metric.wrl")
)
"""

# Mounting hole with a single unnumbered non-plated through-hole pad.
MOUNTING_HOLE_MOD = """(footprint "MountingHole_3.1mm"
\t(layer "F.Cu")
\t(property "Reference" "REF**" (at 0 -4.2 0) (layer "F.SilkS"))
\t(property "Value" "MountingHole_3.1mm" (at 0 4.2 0) (layer "F.Fab"))
\t(attr exclude_from_pos_files exclude_from_bom)
\t(fp_circle (center 0 0) (end 3.1 0) (stroke (width 0.15) (type solid)) (fill no) (layer "Cmts.User"))
\t(pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))
)
"""

# Mixed footprint: one numbered through-hole pad plus an unnumbered hole.
MIXED_PAD_MOD = """(footprint "Mixed_1_Plus_Hole"
\t(layer "F.Cu")
\t(property "Reference" "REF**" (at 0 -4.2 0) (layer "F.SilkS"))
\t(property "Value" "Mixed_1_Plus_Hole" (at 0 4.2 0) (layer "F.Fab"))
\t(attr through_hole)
\t(pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))
\t(pad "1" thru_hole circle (at 2.54 0) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask"))
)
"""

FP_TABLE = """(fp_lib_table
\t(lib (name "TestLib") (type "KiCad") (uri "${KIPRJMOD}/TestLib.pretty") (options "") (descr ""))
)
"""

# Board fixture references and their existing pad nets.
#   R1: pads 1=VCC, 2=GND;  C1: 1=VCC, 2=NET_A;  U1: no pads;  D1: 1=GND, 2="".
# The synthetic netlist below leaves R1 as an "updated" ref (its nets change),
# C1 as an "unchanged" ref, and R2/R3 as "added" refs.


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.sync_tools import register_sync_tools

    mock = _MockMCP()
    register_sync_tools(mock)
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


def _components() -> dict:
    return {
        "R1": {
            "footprint": "TestLib:R_0402_1005Metric",
            "value": "10k",
            "lib_id": "Device:R",
        },
        "C1": {
            "footprint": "Capacitor_SMD:C_0402_1005Metric",
            "value": "100nF",
            "lib_id": "Device:C",
        },
        "R2": {
            "footprint": "TestLib:R_0402_1005Metric",
            "value": "1k",
            "lib_id": "Device:R",
        },
        "R3": {
            "footprint": "TestLib:R_0402_1005Metric",
            "value": "2k",
            "lib_id": "Device:R",
        },
    }


def _nets() -> dict:
    return {
        "NET_X": [{"component": "R1", "pin": "1"}],
        "NET_Y": [{"component": "R1", "pin": "2"}],
        "VCC": [
            {"component": "C1", "pin": "1"},
            {"component": "R2", "pin": "1"},
            {"component": "R3", "pin": "1"},
        ],
        "NET_A": [{"component": "C1", "pin": "2"}],
        "GND": [
            {"component": "R2", "pin": "2"},
            {"component": "R3", "pin": "2"},
        ],
    }


def _patch_netlist(monkeypatch, components=None, nets=None):
    monkeypatch.setattr(
        "kcaa.tools.sync_tools.extract_netlist",
        lambda _path: {
            "components": _components() if components is None else components,
            "nets": _nets() if nets is None else nets,
        },
    )


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


@pytest.fixture
def lib_dir(tmp_path):
    d = tmp_path / "TestLib.pretty"
    d.mkdir()
    (d / "R_0402_1005Metric.kicad_mod").write_text(FOOTPRINT_MOD)
    return d


@pytest.fixture
def board_with_table(tmp_path, lib_dir):
    dest = tmp_path / "board.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, dest)
    (tmp_path / "fp-lib-table").write_text(FP_TABLE)
    return str(dest)


@pytest.fixture
def schematic(tmp_path):
    p = tmp_path / "demo.kicad_sch"
    p.write_text("(kicad_sch\n\t(version 20231120)\n)\n")
    return str(p)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _board_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def _refs(board_path) -> dict[str, list]:
    data = load_pcb(board_path)
    return {get_fp_reference(n): n for n in iter_footprint_nodes(data)}


def _pad_nets(node) -> dict[str, str]:
    result = {}
    for child in node:
        if isinstance(child, list) and len(child) > 1 and _sym(child[0]) == "pad":
            net = ""
            for sub in child:
                if isinstance(sub, list) and len(sub) >= 1 and _sym(sub[0]) == "net":
                    for value in reversed(sub[1:]):
                        if isinstance(value, str):
                            net = value
                            break
            result[_sym(child[1])] = net
    return result


def _fp_at(node) -> tuple[float, float, float]:
    for sub in node:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "at":
            rot = float(sub[3]) if len(sub) > 3 else 0.0
            return float(sub[1]), float(sub[2]), rot
    raise KeyError("footprint has no (at ...)")


def _fp_name(node) -> str:
    return _sym(node[1])


def _property_node(node, name):
    for sub in node:
        if (
            isinstance(sub, list)
            and len(sub) >= 3
            and _sym(sub[0]) == "property"
            and _sym(sub[1]) == name
        ):
            return sub
    return None


def _assert_full_shape_property(node, name):
    """Assert *name* is a full KiCad-shaped, hidden footprint property."""
    prop = _property_node(node, name)
    assert prop is not None, f"property {name} missing"
    heads = {_sym(sub[0]) for sub in prop[3:] if isinstance(sub, list) and len(sub) >= 1}
    assert {"at", "layer", "uuid", "effects"} <= heads, (
        f"property {name} not full-shape: heads={sorted(heads)}"
    )
    assert any(
        isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "hide" and _sym(sub[1]) == "yes"
        for sub in prop
    ), f"property {name} not hidden"


def _net_names(board_path) -> list[str]:
    data = load_pcb(board_path)
    names = []
    for item in data:
        if isinstance(item, list) and len(item) >= 2 and _sym(item[0]) == "net":
            for value in reversed(item[1:]):
                if isinstance(value, str):
                    names.append(_sym(value))
                    break
    return names


def _assert_name_only_net_refs(board_path) -> None:
    text = open(board_path, encoding="utf-8").read()
    assert re.search(r"\(net \d", text) is None, "wrote a numeric net reference"


def _sync(tools, schematic_path, pcb_path, **kwargs):
    return _run(
        tools["sync_pcb_from_schematic"](schematic_path=schematic_path, pcb_path=pcb_path, **kwargs)
    )


def _legacy_local_mod(name: str, pad_count: int, value: str) -> str:
    """Return a KiCad ≤5 (module ...) .kicad_mod with old-style fp_arc syntax."""
    lines = [
        f'(module "{name}"',
        "  (layer F.Cu)",
        "  (tedit 5A0F0A2B)",
        "  (at 0 0)",
        '  (descr "legacy \\"quoted\\" \\\\ (mid 1 2) (net 3) (footprint \\"fake\\")")',
        '  (tags "local (gr_line (start 0 0) (end 1 1))")',
        "  (attr through_hole)",
        "  (fp_text reference REF** (at 0 -3) (layer F.SilkS) hide)",
        f"  (fp_text value {sexpdata.dumps(value)} (at 0 3) (layer F.Fab))",
        "  (fp_arc (start 0 0) (end 1 0) (angle 90) (layer F.SilkS) (width 0.12))",
        "  (fp_arc (start 5 5) (end 6 5) (angle -90) (layer F.Fab) (width 0.12))",
        "  (fp_line (start -1 -1) (end 1 -1) (layer F.SilkS) (width 0.12))",
    ]
    for index in range(pad_count):
        x = 2.54 * index
        lines.append(
            f"  (pad {index + 1} thru_hole circle (at {x:.2f} 0) "
            "(size 1.7 1.7) (drill 1.0) (layers *.Cu *.Mask))"
        )
    lines.append(")")
    return "\n".join(lines) + "\n"


def _modern_local_mod(name: str) -> str:
    """Return a compact KiCad 10 .kicad_mod with two SMD pads."""
    return (
        f'(footprint "{name}"\n'
        "  (version 20260206)\n"
        '  (generator "pcbnew")\n'
        '  (layer "F.Cu")\n'
        '  (property "Reference" "REF**" (at 0 -1.5 0) (layer "F.SilkS")\n'
        "    (effects (font (size 1 1) (thickness 0.15))))\n"
        f'  (property "Value" "{name}" (at 0 1.5 0) (layer "F.Fab"))\n'
        "  (attr smd)\n"
        "  (fp_line (start -1.05 -0.6) (end 1.05 -0.6) "
        '(stroke (width 0.05) (type solid)) (layer "F.CrtYd"))\n'
        "  (fp_line (start 1.05 -0.6) (end 1.05 0.6) "
        '(stroke (width 0.05) (type solid)) (layer "F.CrtYd"))\n'
        "  (fp_line (start 1.05 0.6) (end -1.05 0.6) "
        '(stroke (width 0.05) (type solid)) (layer "F.CrtYd"))\n'
        "  (fp_line (start -1.05 0.6) (end -1.05 -0.6) "
        '(stroke (width 0.05) (type solid)) (layer "F.CrtYd"))\n'
        '  (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) '
        '(layers "F.Cu" "F.Paste" "F.Mask"))\n'
        '  (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) '
        '(layers "F.Cu" "F.Paste" "F.Mask"))\n'
        ")\n"
    )


# ---------------------------------------------------------------------------
# Dry-run / default
# ---------------------------------------------------------------------------


class TestDryRun:
    def test_default_dry_run_returns_plan_without_writing(
        self, tools, board_with_table, schematic, monkeypatch
    ):
        _patch_netlist(monkeypatch)
        before = _board_bytes(board_with_table)
        result = _sync(tools, schematic, board_with_table)
        assert result["dry_run"] is True
        assert result["success"] is True
        assert _board_bytes(board_with_table) == before
        assert [a["ref"] for a in result["added"]] == ["R2", "R3"]
        assert [u["ref"] for u in result["updated"]] == ["R1"]
        assert result["unchanged"] == ["C1"]
        assert result["unmatched"] == []
        assert result["missing_nets"] == []
        assert result["errors"] == []


# ---------------------------------------------------------------------------
# Write path
# ---------------------------------------------------------------------------


class TestWrite:
    def test_write_places_adds_and_updates_nets(
        self, tools, board_with_table, schematic, monkeypatch
    ):
        _patch_netlist(monkeypatch)
        result = _sync(tools, schematic, board_with_table, dry_run=False)
        assert result["success"] is True
        refs = _refs(board_with_table)
        assert _pad_nets(refs["R2"]) == {"1": "VCC", "2": "GND"}
        assert _pad_nets(refs["R3"]) == {"1": "VCC", "2": "GND"}
        assert _pad_nets(refs["R1"]) == {"1": "NET_X", "2": "NET_Y"}
        assert _pad_nets(refs["C1"]) == {"1": "VCC", "2": "NET_A"}
        assert _net_names(board_with_table) == []
        _assert_name_only_net_refs(board_with_table)

    def test_existing_refs_are_not_moved_or_refootprinted(
        self, tools, board_with_table, schematic, monkeypatch
    ):
        _patch_netlist(monkeypatch)
        before = _refs(board_with_table)
        r1_before_at = _fp_at(before["R1"])
        r1_before_name = _fp_name(before["R1"])
        c1_before_at = _fp_at(before["C1"])
        c1_before_name = _fp_name(before["C1"])
        _sync(tools, schematic, board_with_table, dry_run=False)
        after = _refs(board_with_table)
        assert _fp_at(after["R1"]) == r1_before_at
        assert _fp_name(after["R1"]) == r1_before_name
        assert _fp_at(after["C1"]) == c1_before_at
        assert _fp_name(after["C1"]) == c1_before_name

    def test_sheet_link_properties_written(
        self, tools, board_with_table, schematic, monkeypatch, isolated_project_search
    ):
        _patch_netlist(monkeypatch)
        _sync(tools, schematic, board_with_table, dry_run=False)
        refs = _refs(board_with_table)
        for ref in ("R1", "C1", "R2", "R3"):
            node = refs[ref]
            assert get_fp_property(node, "Sheetfile") == "demo.kicad_sch"
            assert get_fp_property(node, "Sheetname") == "Root"
            assert get_fp_property(node, "path") == "/"
            # Full KiCad property shape, not the minimal marker form.
            for name in ("Sheetfile", "Sheetname", "path"):
                _assert_full_shape_property(node, name)
        # D1 is not in the netlist: it must not gain a sheet link.
        assert get_fp_property(refs["D1"], "Sheetfile") is None

    def test_second_run_is_noop_and_byte_identical(
        self, tools, board_with_table, schematic, monkeypatch
    ):
        import kcaa.tools.sync_tools as sync_tools

        _patch_netlist(monkeypatch)
        _sync(tools, schematic, board_with_table, dry_run=False)
        after_first = _board_bytes(board_with_table)

        # The second run must not call save_pcb at all: the matching-value
        # guard in _apply_sheet_link keeps `changed` False.
        real_save = sync_tools.save_pcb
        saves: list[str] = []

        def recording_save(pcb_path, data):
            saves.append(pcb_path)
            return real_save(pcb_path, data)

        monkeypatch.setattr(sync_tools, "save_pcb", recording_save)

        result = _sync(tools, schematic, board_with_table, dry_run=False)
        assert result["added"] == []
        assert result["updated"] == []
        assert result["unchanged"] == ["C1", "R1", "R2", "R3"]
        assert saves == []
        assert _board_bytes(board_with_table) == after_first


# ---------------------------------------------------------------------------
# Toggles
# ---------------------------------------------------------------------------


class TestToggles:
    def test_place_missing_false_leaves_missing_refs_unplaced(
        self, tools, board_with_table, schematic, monkeypatch
    ):
        _patch_netlist(monkeypatch)
        result = _sync(tools, schematic, board_with_table, dry_run=False, place_missing=False)
        assert result["success"] is True
        assert result["added"] == []
        assert result["unmatched"] == [
            {
                "ref": "R2",
                "footprint": "TestLib:R_0402_1005Metric",
                "reason": (
                    "place_missing=False: reference missing from board and placement disabled"
                ),
            },
            {
                "ref": "R3",
                "footprint": "TestLib:R_0402_1005Metric",
                "reason": (
                    "place_missing=False: reference missing from board and placement disabled"
                ),
            },
        ]
        refs = _refs(board_with_table)
        assert "R2" not in refs and "R3" not in refs
        # net update still runs for existing refs
        assert [u["ref"] for u in result["updated"]] == ["R1"]

    def test_update_nets_false_leaves_existing_nets_alone(
        self, tools, board_with_table, schematic, monkeypatch
    ):
        _patch_netlist(monkeypatch)
        result = _sync(tools, schematic, board_with_table, dry_run=False, update_nets=False)
        assert result["updated"] == []
        assert set(result["unchanged"]) == {"R1", "C1"}
        assert [a["ref"] for a in result["added"]] == ["R2", "R3"]
        assert _pad_nets(_refs(board_with_table)["R1"]) == {"1": "VCC", "2": "GND"}

    def test_write_sheet_link_false_writes_no_sheet_properties(
        self, tools, board_with_table, schematic, monkeypatch
    ):
        _patch_netlist(monkeypatch)
        _sync(tools, schematic, board_with_table, dry_run=False, write_sheet_link=False)
        for node in iter_footprint_nodes(load_pcb(board_with_table)):
            assert get_fp_property(node, "Sheetfile") is None


# ---------------------------------------------------------------------------
# Error / skip branches
# ---------------------------------------------------------------------------


class TestErrors:
    def test_missing_schematic(self, tools, board_with_table, tmp_path):
        missing = str(tmp_path / "nope.kicad_sch")
        result = _sync(tools, missing, board_with_table)
        assert result["success"] is False
        assert result["errors"][0].startswith("Schematic file not found")

    def test_missing_board(self, tools, schematic, tmp_path):
        missing = str(tmp_path / "nope.kicad_pcb")
        result = _sync(tools, schematic, missing)
        assert result["success"] is False
        assert result["errors"][0].startswith("Board file not found")

    def test_netlist_error_is_hard(self, tools, board_with_table, schematic, monkeypatch):
        monkeypatch.setattr(
            "kcaa.tools.sync_tools.extract_netlist",
            lambda _path: {"error": "no kicad-cli", "components": {}, "nets": {}},
        )
        result = _sync(tools, schematic, board_with_table)
        assert result["success"] is False
        assert result["errors"] == ["no kicad-cli"]

    def test_missing_footprint_property_is_unmatched(
        self, tools, board_with_table, schematic, monkeypatch
    ):
        _patch_netlist(
            monkeypatch,
            components={"R2": {"footprint": "", "value": "x", "lib_id": "Device:R"}},
            nets={"VCC": [{"component": "R2", "pin": "1"}]},
        )
        result = _sync(tools, schematic, board_with_table)
        assert result["success"] is True
        assert result["added"] == []
        assert result["unmatched"] == [
            {
                "ref": "R2",
                "footprint": "",
                "reason": "Footprint property is missing or empty on the schematic symbol",
            }
        ]

    def test_unknown_footprint_is_unmatched(self, tools, board_with_table, schematic, monkeypatch):
        _patch_netlist(
            monkeypatch,
            components={"R2": {"footprint": "NoLib:Nope", "value": "x", "lib_id": "Device:R"}},
            nets={"VCC": [{"component": "R2", "pin": "1"}]},
        )
        result = _sync(tools, schematic, board_with_table)
        assert result["success"] is True
        assert result["added"] == []
        assert [u["ref"] for u in result["unmatched"]] == ["R2"]

    def test_pad_without_net_is_missing_net(self, tools, board_with_table, schematic, monkeypatch):
        _patch_netlist(
            monkeypatch,
            components={
                "R2": {
                    "footprint": "TestLib:R_0402_1005Metric",
                    "value": "x",
                    "lib_id": "Device:R",
                }
            },
            nets={"VCC": [{"component": "R2", "pin": "1"}]},
        )
        result = _sync(tools, schematic, board_with_table)
        assert result["success"] is True
        assert result["added"] == []
        assert result["missing_nets"] == [
            {"ref": "R2", "footprint": "TestLib:R_0402_1005Metric", "pad": "2"}
        ]

    def test_mixed_pad_footprint_reports_only_missing_numbered_pad(
        self, tools, board_with_table, lib_dir, schematic, monkeypatch
    ):
        (lib_dir / "Mixed_1_Plus_Hole.kicad_mod").write_text(MIXED_PAD_MOD)
        _patch_netlist(
            monkeypatch,
            components={
                "H2": {
                    "footprint": "TestLib:Mixed_1_Plus_Hole",
                    "value": "Mixed",
                    "lib_id": "Mechanical:MountingHole_Pad",
                }
            },
            nets={},
        )
        result = _sync(tools, schematic, board_with_table)
        assert result["success"] is True
        assert result["added"] == []
        assert result["missing_nets"] == [
            {"ref": "H2", "footprint": "TestLib:Mixed_1_Plus_Hole", "pad": "1"}
        ]

    def test_mixed_pad_footprint_with_mapped_numbered_pad_is_added(
        self, tools, board_with_table, lib_dir, schematic, monkeypatch
    ):
        (lib_dir / "Mixed_1_Plus_Hole.kicad_mod").write_text(MIXED_PAD_MOD)
        _patch_netlist(
            monkeypatch,
            components={
                "H2": {
                    "footprint": "TestLib:Mixed_1_Plus_Hole",
                    "value": "Mixed",
                    "lib_id": "Mechanical:MountingHole_Pad",
                }
            },
            nets={"NET_A": [{"component": "H2", "pin": "1"}]},
        )
        plan = _sync(tools, schematic, board_with_table)
        assert plan["success"] is True
        assert [a["ref"] for a in plan["added"]] == ["H2"]
        assert plan["added"][0]["pads"] == {"1": "NET_A"}
        assert plan["missing_nets"] == []
        assert plan["unmatched"] == []

        write = _sync(tools, schematic, board_with_table, dry_run=False)
        assert write["success"] is True
        assert write["missing_nets"] == []
        assert _pad_nets(_refs(board_with_table)["H2"]) == {"": "", "1": "NET_A"}
        load_pcb(board_with_table)

    def test_mounting_hole_unnumbered_pad_is_added_unconnected(
        self, tools, board_with_table, lib_dir, schematic, monkeypatch
    ):
        from kcaa.tools.sync_tools import _footprint_pad_numbers

        hole_mod = lib_dir / "MountingHole_3.1mm.kicad_mod"
        hole_mod.write_text(MOUNTING_HOLE_MOD)
        assert _footprint_pad_numbers(str(hole_mod)) == []
        _patch_netlist(
            monkeypatch,
            components={
                "H1": {
                    "footprint": "TestLib:MountingHole_3.1mm",
                    "value": "MountingHole",
                    "lib_id": "Mechanical:MountingHole",
                }
            },
            nets={},
        )

        before = _board_bytes(board_with_table)
        plan = _sync(tools, schematic, board_with_table)
        assert plan["success"] is True
        assert plan["dry_run"] is True
        assert [a["ref"] for a in plan["added"]] == ["H1"]
        assert plan["added"][0]["position"] == [0.0, 0.0]
        assert plan["added"][0]["pads"] == {}
        assert plan["missing_nets"] == []
        assert plan["unmatched"] == []
        assert plan["errors"] == []
        assert _board_bytes(board_with_table) == before

        write = _sync(tools, schematic, board_with_table, dry_run=False)
        assert write["success"] is True
        assert write["missing_nets"] == []
        assert write["errors"] == []
        refs = _refs(board_with_table)
        assert _fp_name(refs["H1"]) == "TestLib:MountingHole_3.1mm"
        assert _fp_at(refs["H1"])[:2] == (0.0, 0.0)
        assert _pad_nets(refs["H1"]) == {"": ""}
        assert _net_names(board_with_table) == []
        _assert_name_only_net_refs(board_with_table)
        load_pcb(board_with_table)


# ---------------------------------------------------------------------------
# Registry / skill declarations
# ---------------------------------------------------------------------------


class TestDeclarations:
    def test_tool_registry_policy(self):
        from kicad_plugin.tool_registry import TOOL_POLICIES

        policy = TOOL_POLICIES["sync_pcb_from_schematic"]
        assert policy.kind == "file_mutation"
        assert policy.path_arg == "pcb_path"
        assert policy.auto_snapshot is True
        assert policy.mark_dirty is True
        assert policy.dry_run_arg == "dry_run"

    def test_skill_declares_tool(self):
        skill = os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "..",
            "kicad_plugin",
            "skills",
            "project_management.md",
        )
        text = open(skill, encoding="utf-8").read()
        assert "sync_pcb_from_schematic" in text


# ---------------------------------------------------------------------------
# Non-component skipping (power/flag symbols and sheet pseudo-components)
# ---------------------------------------------------------------------------


class TestSkipNonComponents:
    def test_sheet_and_power_components_are_skipped(
        self, tools, board_with_table, schematic, monkeypatch
    ):
        components = {
            "#PWR01": {"footprint": "", "value": "VCC", "lib_id": "power:VCC"},
            "Power Supply": {"type": "sheet", "value": "sub.kicad_sch"},
            "R2": {
                "footprint": "TestLib:R_0402_1005Metric",
                "value": "1k",
                "lib_id": "Device:R",
            },
        }
        nets = {
            "VCC": [{"component": "#PWR01", "pin": "1"}, {"component": "R2", "pin": "1"}],
            "GND": [{"component": "R2", "pin": "2"}],
        }
        _patch_netlist(monkeypatch, components=components, nets=nets)
        result = _sync(tools, schematic, board_with_table)
        assert result["success"] is True
        assert [a["ref"] for a in result["added"]] == ["R2"]
        assert result["unmatched"] == []
        assert result["missing_nets"] == []

    def test_fixture_sheet_and_power_shapes_are_skipped(
        self, tools, board_with_table, schematic, monkeypatch
    ):
        from kcaa.utils.netlist_parser import SchematicParser

        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
        components: dict = {}
        for rel in (
            "tests/integration/fixtures/multi_sheet_root.kicad_sch",
            "tests/unit/utils/fixtures/power_touch.kicad_sch",
        ):
            parser = SchematicParser(os.path.join(root, rel))
            parser._extract_geometry()
            components.update(parser.component_info)

        _patch_netlist(monkeypatch, components=components, nets={})
        result = _sync(tools, schematic, board_with_table)
        assert result["success"] is True
        assert result["added"] == []
        assert result["updated"] == []
        assert result["unchanged"] == ["R1"]
        assert result["unmatched"] == [
            {
                "ref": "R2",
                "footprint": "",
                "reason": "Footprint property is missing or empty on the schematic symbol",
            }
        ]
        reported = {
            e["ref"]
            for e in result["added"]
            + result["updated"]
            + result["unmatched"]
            + result["missing_nets"]
        }
        for ref in ("#PWR01", "#PWR02", "Power Supply", "Amplifier"):
            assert ref not in reported
            assert ref not in result["unchanged"]


# ---------------------------------------------------------------------------
# Sheet association mapping uses the legacy single-page sheet-link convention
# ---------------------------------------------------------------------------


class TestSheetLinkMapping:
    def test_list_sheet_symbols_flat_vs_hierarchical(self):
        from kcaa.tools.sheet_tools import _list_sheet_symbols_impl

        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")

        flat = _list_sheet_symbols_impl(
            os.path.join(root, "tests", "integration", "fixtures", "test_schematic.kicad_sch")
        )
        assert flat["sheet_count"] == 0
        assert flat["sheets"] == []

        hier = _list_sheet_symbols_impl(
            os.path.join(root, "tests", "integration", "fixtures", "multi_sheet_root.kicad_sch")
        )
        assert hier["sheet_count"] == 2
        by_name = {s["sheet_name"]: s for s in hier["sheets"]}
        assert set(by_name) == {"Power Supply", "Amplifier"}
        assert by_name["Power Supply"]["sheet_file"] == "multi_sheet_sub1.kicad_sch"
        assert by_name["Amplifier"]["sheet_file"] == "multi_sheet_sub2.kicad_sch"

    def test_sheet_link_values_project_present_vs_absent(self, tmp_path, isolated_project_search):
        from kcaa.tools.sync_tools import _sheet_link_values

        schematic = tmp_path / "demo.kicad_sch"
        schematic.write_text("(kicad_sch (version 20231120))", encoding="utf-8")

        # No project anywhere above: standalone export names the root "Root".
        assert _sheet_link_values(str(schematic)) == {
            "Sheetfile": "demo.kicad_sch",
            "Sheetname": "Root",
            "path": "/",
        }

        # An owning project switches to the project-stem name, and the
        # shared resolver also walks upward for a sheet in a subdirectory.
        (tmp_path / "demo.kicad_pro").write_text("{}\n", encoding="utf-8")
        assert _sheet_link_values(str(schematic)) == {
            "Sheetfile": "demo.kicad_sch",
            "Sheetname": "demo",
            "path": "/",
        }
        nested_dir = tmp_path / "hardware"
        nested_dir.mkdir()
        nested = nested_dir / "main_bus.kicad_sch"
        nested.write_text("(kicad_sch (version 20231120))", encoding="utf-8")
        assert _sheet_link_values(str(nested)) == {
            "Sheetfile": "main_bus.kicad_sch",
            "Sheetname": "demo",
            "path": "/",
        }

    def test_apply_sheet_link_is_noop_when_values_match(self):
        import copy

        import sexpdata

        from kcaa.tools.sync_tools import _apply_sheet_link

        node = [
            sexpdata.Symbol("footprint"),
            "TestLib:R_0402_1005Metric",
            [sexpdata.Symbol("property"), "Sheetfile", "demo.kicad_sch"],
            [sexpdata.Symbol("property"), "Sheetname", "Root"],
            [sexpdata.Symbol("property"), "path", "/"],
        ]
        values = {"Sheetfile": "demo.kicad_sch", "Sheetname": "Root", "path": "/"}
        before = copy.deepcopy(node)
        assert _apply_sheet_link(node, values) is False
        assert node == before

        # One differing value flips the return to True and updates only it.
        mutated = copy.deepcopy(node)
        changed_values = {"Sheetfile": "other.kicad_sch", "Sheetname": "Root", "path": "/"}
        assert _apply_sheet_link(mutated, changed_values) is True
        assert get_fp_property(mutated, "Sheetfile") == "other.kicad_sch"
        assert get_fp_property(mutated, "Sheetname") == "Root"
        assert get_fp_property(mutated, "path") == "/"


# ---------------------------------------------------------------------------
# run_drc_check(--schematic-parity) stays callable after a sync
# ---------------------------------------------------------------------------


class TestDrcParityAfterSync:
    def test_run_drc_check_schematic_parity_after_sync(
        self, tools, board_with_table, schematic, monkeypatch
    ):
        from kcaa.tools.drc_tools import register_drc_tools

        _patch_netlist(monkeypatch)
        _sync(tools, schematic, board_with_table, dry_run=False)

        captured: list[list[str]] = []

        async def fake_run(
            command_args, input_files=None, output_files=None, working_dir=None, timeout=None
        ):
            captured.append(list(command_args))
            report = {
                "kicad_version": "10.0.6",
                "source": "pcb drc",
                "coordinate_units": "mm",
                "violations": [
                    {
                        "type": "clearance",
                        "severity": "error",
                        "excluded": False,
                        "comment": "",
                        "description": "d",
                        "layer": "F.Cu",
                        "pos": {},
                        "items": [],
                    }
                ],
                "unconnected_items": [
                    {
                        "type": "unconnected",
                        "severity": "warning",
                        "excluded": False,
                        "comment": "",
                        "description": "d",
                        "layer": "",
                        "pos": {},
                        "items": [],
                    }
                ],
                "schematic_parity": [
                    {
                        "type": "net_conflict",
                        "severity": "warning",
                        "excluded": False,
                        "comment": "",
                        "description": "d",
                        "layer": "",
                        "pos": {},
                        "items": [],
                    }
                ],
            }
            with open(output_files[0], "w", encoding="utf-8") as fh:
                json.dump(report, fh)
            return SimpleNamespace(returncode=0, stderr="", stdout="")

        monkeypatch.setattr("kcaa.tools.drc_tools.run_kicad_command_async", fake_run)

        mock = _MockMCP()
        register_drc_tools(mock)
        drc = mock.tools["run_drc_check"]
        result = _run(drc(project_path=board_with_table, schematic_parity=True))

        assert result["success"] is True
        assert any("--schematic-parity" in cmd for cmd in captured)
        assert {v["category"] for v in result["violations"]} == {
            "violations",
            "unconnected_items",
            "schematic_parity",
        }


# ---------------------------------------------------------------------------
# kicad-cli missing (real extract_netlist error path, not a monkeypatched netlist)
# ---------------------------------------------------------------------------


class TestCliMissing:
    @pytest.mark.real_netlist_export
    def test_cli_missing_is_hard_error(self, tools, board_with_table, schematic, monkeypatch):
        import kcaa.utils.netlist_parser as netlist_parser

        clear_netlist_cache()
        monkeypatch.setattr(netlist_parser, "find_kicad_cli", lambda: None)
        before = _board_bytes(board_with_table)
        result = _sync(tools, schematic, board_with_table)
        assert result["success"] is False
        assert result["errors"] == [KICAD_CLI_NOT_FOUND]
        assert _board_bytes(board_with_table) == before


# ---------------------------------------------------------------------------
# Real kicad-cli end-to-end (skipped when the CLI is absent)
# ---------------------------------------------------------------------------


@pytest.mark.requires_kicad
@pytest.mark.skipif(CLI is None, reason="kicad-cli not installed")
class TestEndToEndRealCli:
    def _registered(self, registrar) -> dict:
        mock = _MockMCP()
        registrar(mock)
        return mock.tools

    def _trust(self, tmp_path, monkeypatch):
        import kcaa.utils.path_validator as path_validator_mod

        monkeypatch.delenv("KCAA_PROJECT_STATE_FILE", raising=False)
        validator = path_validator_mod.PathValidator(trusted_roots={str(tmp_path)})
        monkeypatch.setattr(path_validator_mod, "_default_validator", validator)

    def _index_manager(self):
        from unittest.mock import MagicMock

        mgr = MagicMock()
        lib_record = MagicMock()
        lib_record.file_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "fixtures", "test_symbols.kicad_sym"
        )
        lib_record.mtime = 0.0
        lib_record.file_size = 0
        sym_record = MagicMock()
        sym_record.file_index = 0
        mgr.get_library_by_name.return_value = lib_record
        mgr.get_symbol.return_value = sym_record
        return mgr

    def test_create_project_sync_then_drc(self, tmp_path, monkeypatch):
        from unittest.mock import patch

        from kcaa.tools.project_tools import register_project_tools
        from kcaa.tools.symbol_edit_tools import register_symbol_edit_tools
        from kcaa.utils.netlist_parser import extract_netlist

        self._trust(tmp_path, monkeypatch)

        project = self._registered(register_project_tools)
        symbols = self._registered(register_symbol_edit_tools)
        sync = _get_tools()

        proj = tmp_path / "demo"
        res = project["create_project"](project_dir=str(proj), name="demo")
        assert res["success"] is True, res
        schematic = res["files"]["schematic"]
        board = res["files"]["board"]

        # Footprint library the sync tool resolves against.
        lib_dir = proj / "TestLib.pretty"
        lib_dir.mkdir()
        (lib_dir / "R_0402_1005Metric.kicad_mod").write_text(FOOTPRINT_MOD)
        (proj / "fp-lib-table").write_text(FP_TABLE)

        # Two resistors, each assigned the test footprint.
        with patch(
            "kcaa.tools.symbol_edit_tools._get_index_manager",
            return_value=self._index_manager(),
        ):
            for ref, x in (("R1", 50.0), ("R2", 80.0)):
                added = _run(
                    symbols["add_symbol_to_schematic"](
                        schematic_path=schematic,
                        library_name="Device",
                        symbol_name="R_Small",
                        x=x,
                        y=50.0,
                    )
                )
                assert added["success"] is True, added

        setprop = _run(
            symbols["set_symbol_property"](
                schematic_path=schematic,
                items=[
                    {
                        "reference": "R1",
                        "property_name": "Footprint",
                        "property_value": "TestLib:R_0402_1005Metric",
                    },
                    {
                        "reference": "R2",
                        "property_name": "Footprint",
                        "property_value": "TestLib:R_0402_1005Metric",
                    },
                ],
            )
        )
        assert setprop["success"] is True, setprop

        # dry_run plans without writing.
        before = _board_bytes(board)
        plan = _sync(sync, schematic, board)
        assert plan["success"] is True
        assert [a["ref"] for a in plan["added"]] == ["R1", "R2"]
        assert _board_bytes(board) == before

        # Write run: both refs placed, every pad net equals the netlist.
        write = _sync(sync, schematic, board, dry_run=False)
        assert write["success"] is True, write
        refs = _refs(board)
        assert set(refs) == {"R1", "R2"}

        netlist = extract_netlist(schematic)
        nets = netlist.get("nets") or {}
        for ref in ("R1", "R2"):
            expected = {
                str(m["pin"]): name
                for name, members in nets.items()
                for m in members
                if m["component"] == ref
            }
            assert _pad_nets(refs[ref]) == expected

        # Sheet-link values: legacy single-page convention uses the project
        # stem "demo" from create_project's demo.kicad_pro.
        for ref in ("R1", "R2"):
            node = refs[ref]
            assert get_fp_property(node, "Sheetfile") == "demo.kicad_sch"
            assert get_fp_property(node, "Sheetname") == "demo"
            assert get_fp_property(node, "path") == "/"

        # Second run is a byte-identical no-op.
        after_first = _board_bytes(board)
        second = _sync(sync, schematic, board, dry_run=False)
        assert second["added"] == []
        assert second["updated"] == []
        assert _board_bytes(board) == after_first

        # Real DRC parity: 0 net_conflict / missing_footprint entries.
        drc_out = tmp_path / "drc.json"
        proc = subprocess.run(
            [
                CLI,
                "pcb",
                "drc",
                board,
                "--format",
                "json",
                "--output",
                str(drc_out),
                "--schematic-parity",
            ],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        report = json.loads(drc_out.read_text(encoding="utf-8"))
        parity = report.get("schematic_parity", [])
        assert not any(v.get("type") == "net_conflict" for v in parity), parity
        assert not any(v.get("type") == "missing_footprint" for v in parity), parity


def test_greenfield_sync_with_project_local_legacy_parts(tools, tmp_path, monkeypatch):
    """Regression #516: sync places project-local legacy footprints as KiCad 10
    ``(footprint ...)`` nodes, keeps their data, and produces a loadable board."""
    from kcaa.tools.pcb_placement_tools import register_pcb_placement_tools
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools
    from kcaa.tools.project_tools import _PCB_SKELETON
    from kcaa.tools.review_tools import register_review_tools

    proj = tmp_path / "love_project"
    pretty = proj / "parts.pretty"
    pretty.mkdir(parents=True)
    j2_value = 'Molex "shared" \\ (mid 1 2) (net 3) ü 中文\nline2'
    u1_value = 'love (footprint "fake") (net 3) \\ end'
    (pretty / "Molex_KK-254_1x06_P2.54mm_Horizontal.kicad_mod").write_text(
        _legacy_local_mod("Molex_KK-254_1x06_P2.54mm_Horizontal", 6, j2_value),
        encoding="utf-8",
    )
    (pretty / "love_small.kicad_mod").write_text(
        _legacy_local_mod("love_small", 2, u1_value), encoding="utf-8"
    )
    (pretty / "R_0402.kicad_mod").write_text(_modern_local_mod("R_0402"), encoding="utf-8")
    (proj / "fp-lib-table").write_text(
        "(fp_lib_table\n"
        "\t(version 7)\n"
        '\t(lib (name "parts") (type "KiCad") (uri "${KIPRJMOD}/parts.pretty") '
        '(options "") (descr ""))\n'
        ")\n",
        encoding="utf-8",
    )
    schematic = proj / "demo.kicad_sch"
    schematic.write_text("(kicad_sch\n\t(version 20231120)\n)\n", encoding="utf-8")
    board = proj / "demo.kicad_pcb"
    board.write_text(_PCB_SKELETON, encoding="utf-8")

    pad_assignment = {
        "J2": {str(i): f"/J2_{i}" for i in range(1, 7)},
        "J1": {"1": "/J1_1", "2": "/J1_2"},
        "U1": {"1": "VCC", "2": "GND"},
        "U2": {"1": "VCC", "2": "/J1_1"},
        "R1": {"1": "/J2_1", "2": "/J2_2"},
        "R2": {"1": "/J2_3", "2": "/J2_4"},
        "R3": {"1": "/J2_5", "2": "/J2_6"},
        "R4": {"1": "/J1_2", "2": "VCC"},
        "R5": {"1": "VCC", "2": "GND"},
        "R6": {"1": "VCC", "2": "GND"},
        "R7": {"1": "VCC", "2": "GND"},
        "R8": {"1": "VCC", "2": "GND"},
        "C1": {"1": "VCC", "2": "GND"},
        "C2": {"1": "VCC", "2": "GND"},
        "C3": {"1": "NET_A", "2": "GND"},
    }
    component_mods = {
        "J2": "parts:Molex_KK-254_1x06_P2.54mm_Horizontal",
        "U1": "parts:love_small",
    }
    components = {
        ref: {
            "footprint": component_mods.get(ref, "parts:R_0402"),
            "value": ref,
            "lib_id": "Device:Part",
        }
        for ref in pad_assignment
    }
    nets: dict[str, list[dict[str, str]]] = {}
    for ref, pads in pad_assignment.items():
        for pin, net_name in pads.items():
            nets.setdefault(net_name, []).append({"component": ref, "pin": pin})
    assert len(pad_assignment) == 15
    assert len(nets) == 11

    monkeypatch.setattr(
        "kcaa.tools.sync_tools.extract_netlist",
        lambda _path: {"components": components, "nets": nets},
    )

    before = _board_bytes(str(board))
    plan = _sync(tools, str(schematic), str(board))
    assert plan["success"] is True, plan
    assert len(plan["added"]) == 15
    assert _board_bytes(str(board)) == before
    assert not os.path.exists(str(board) + ".bak")

    write = _sync(tools, str(schematic), str(board), dry_run=False)
    assert write["success"] is True, write
    assert len(write["added"]) == 15
    assert write["unmatched"] == []
    assert write["missing_nets"] == []
    assert write["errors"] == []

    raw = board.read_text(encoding="utf-8")
    assert raw.count('\n(footprint "') == 15
    assert '(module "' not in raw
    assert "(fp_text " not in raw

    data = load_pcb(str(board))
    refs = {get_fp_property(node, "Reference"): node for node in iter_footprint_nodes(data)}
    assert set(refs) == set(pad_assignment)
    assert get_fp_property(refs["J2"], "Value") == j2_value
    assert get_fp_property(refs["U1"], "Value") == u1_value
    for ref, pads in pad_assignment.items():
        assert _pad_nets(refs[ref]) == pads

    query_mock = _MockMCP()
    register_pcb_query_tools(query_mock)
    query = query_mock.tools
    info = _run(query["get_board_info"](pcb_path=str(board), ctx=None))
    assert info["footprint_count"] == 15
    assert info["net_count"] == 11
    listed = _run(query["list_footprints"](pcb_path=str(board), ctx=None))
    assert listed["count"] == 15
    assert {"J1", "J2", "U1", "U2"} <= {
        footprint["reference"] for footprint in listed["footprints"]
    }
    listed_nets = _run(query["list_nets"](pcb_path=str(board), ctx=None))
    net_names = {net["name"] for net in listed_nets["nets"]}
    assert {f"/J2_{i}" for i in range(1, 7)} <= net_names
    ratsnest = _run(query["get_ratsnest"](pcb_path=str(board), ctx=None, get_connected_pads=True))
    assert ratsnest["unconnected_count"] > 0
    assert {"/J2_2", "/J2_3", "/J2_4"} <= {item["net"] for item in ratsnest["unconnected"]}

    async def _fake_indicators(*args, **kwargs):
        return {}

    monkeypatch.setattr("kcaa.tools.pcb_query_tools.build_indicators", _fake_indicators)
    review_mock = _MockMCP()
    register_review_tools(review_mock)
    report = _run(review_mock.tools["pcb_review_placement"](pcb_path=str(board), top_n=20))
    assert report["success"] is True, report
    contributor_refs = {item["reference"] for item in report["hotspots"]["hpwl_contributors"]}
    assert {"J2", "U1"} <= contributor_refs

    if CLI:
        proc = subprocess.run(
            [
                CLI,
                "pcb",
                "drc",
                "--output",
                str(tmp_path / "greenfield-drc.rpt"),
                str(board),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        combined = proc.stdout + proc.stderr
        assert "Failed to load board" not in combined, combined
        assert proc.returncode != 3, combined

    placement_mock = _MockMCP()
    register_pcb_placement_tools(placement_mock)
    moves = [
        {"reference": "J1", "x": 10.0, "y": 10.0, "rotation": 0.0},
        {"reference": "J2", "x": 30.0, "y": 10.0, "rotation": 0.0},
        {"reference": "U2", "x": 10.0, "y": 30.0, "rotation": 0.0},
        {"reference": "U1", "x": 30.0, "y": 30.0, "rotation": 0.0},
    ]
    moved = _run(
        placement_mock.tools["set_footprint_position"](pcb_path=str(board), items=moves, ctx=None)
    )
    assert moved["success"] is True, moved
    assert moved["applied_count"] == 4
    assert moved["failure_count"] == 0
    after = _refs(str(board))
    for item in moves:
        x, y, rotation = _fp_at(after[item["reference"]])
        assert (x, y, rotation) == pytest.approx((item["x"], item["y"], item["rotation"]))


def _minimal_mod(name: str) -> str:
    return (
        f'(footprint "{name}"\n'
        '\t(layer "F.Cu")\n'
        "\t(attr smd)\n"
        '\t(fp_text reference "REF**" (at 0 -1.5) (layer "F.SilkS") hide)\n'
        f'\t(fp_text value "{name}" (at 0 1.5) (layer "F.Fab"))\n'
        '\t(pad "1" smd rect (at -0.5 0) (size 0.5 0.5) '
        '(layers "F.Cu" "F.Paste" "F.Mask"))\n'
        '\t(pad "2" smd rect (at 0.5 0) (size 0.5 0.5) '
        '(layers "F.Cu" "F.Paste" "F.Mask"))\n'
        ")\n"
    )


def _isolate_fake_kicad_env(monkeypatch, app, xdg, path_dir=None):
    for key in list(os.environ):
        if key.startswith("KICAD"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("KICAD_VERSION", "10")
    monkeypatch.setenv("PATH", str(path_dir or app / "bin"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))


def test_fresh_project_resolves_global_libraries_end_to_end(tmp_path, monkeypatch):
    """Regression #519: a fresh project with only a local ``parts`` table
    resolves standard global libraries through the installed KiCad app tree
    for both ``list_footprint_libraries`` and ``sync_pcb_from_schematic``."""
    from kcaa.tools.pcb_library_tools import register_pcb_library_tools
    from kcaa.tools.project_tools import _PCB_SKELETON
    import kcaa.tools.sync_tools as sync_tools
    import kcaa.utils.footprint_index_manager as fim

    app = tmp_path / "AppDir"
    cli = app / "bin" / "kicad-cli"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\necho 10.0.6\n")
    cli.chmod(0o755)
    fp_root = app / "share" / "kicad" / "footprints"
    global_libs = {
        "Capacitor_SMD": ["C_0603_1608Metric"],
        "Resistor_SMD": ["R_0603_1608Metric"],
        "Diode_SMD": ["D_SOD-123F"],
        "Package_SO": ["SO-8_3.9x4.9mm_P1.27mm"],
        "Connector_PinHeader_2.54mm": ["PinHeader_1x02_P2.54mm_Vertical"],
    }
    for lib, names in global_libs.items():
        d = fp_root / f"{lib}.pretty"
        d.mkdir(parents=True)
        for name in names:
            (d / f"{name}.kicad_mod").write_text(_minimal_mod(name))

    xdg = tmp_path / "xdg"
    cfg_dir = xdg / "kicad" / "10.0"
    cfg_dir.mkdir(parents=True)
    table_entries = "\n".join(
        f'\t(lib (name "{lib}") (type "KiCad") '
        f'(uri "${{KICAD10_FOOTPRINT_DIR}}/{lib}.pretty") (options "") (descr ""))'
        for lib in global_libs
    )
    (cfg_dir / "fp-lib-table").write_text(f"(fp_lib_table\n\t(version 7)\n{table_entries}\n)\n")

    proj = tmp_path / "fresh"
    parts = proj / "parts.pretty"
    parts.mkdir(parents=True)
    (parts / "LocalPart.kicad_mod").write_text(_minimal_mod("LocalPart"))
    (proj / "fp-lib-table").write_text(
        "(fp_lib_table\n\t(version 7)\n"
        '\t(lib (name "parts") (type "KiCad") '
        '(uri "${KIPRJMOD}/parts.pretty") (options "") (descr ""))\n)\n'
    )
    schematic = proj / "fresh.kicad_sch"
    schematic.write_text("(kicad_sch\n\t(version 20231120)\n)\n")
    board = proj / "fresh.kicad_pcb"
    board.write_text(_PCB_SKELETON)

    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "kicad-cli").symlink_to(cli)
    stale_footprints = fake_home / ".local" / "share" / "kicad" / "footprints"
    _isolate_fake_kicad_env(monkeypatch, app, xdg, path_dir=local_bin)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("KICAD10_FOOTPRINT_DIR", str(stale_footprints))
    from kcaa.utils.config import ServerConfig

    cfg = ServerConfig()
    assert cfg.kicad_app_path == str(app)
    assert cfg.kicad_footprint_dir == str(fp_root)
    assert not stale_footprints.exists()
    monkeypatch.setattr(fim, "_DEFAULT_DB_PATH", tmp_path / "fp_index.db")
    monkeypatch.setattr(fim, "_singleton", None)

    mcp = _MockMCP()
    sync_tools.register_sync_tools(mcp)
    register_pcb_library_tools(mcp)

    listed = _run(mcp.tools["list_footprint_libraries"](project_path=str(proj), ctx=None))
    by_nick = {lib["nickname"]: lib for lib in listed["libraries"]}
    assert set(by_nick) == {"parts", *global_libs}
    for lib_name in global_libs:
        entry = by_nick[lib_name]
        assert entry["uri"] == str(fp_root / f"{lib_name}.pretty")
        assert entry["exists"] is True
        assert entry["footprint_count"] == 1

    components = {
        "J2": {"footprint": "parts:LocalPart", "value": "J2", "lib_id": "X"},
        "U1": {"footprint": "parts:LocalPart", "value": "U1", "lib_id": "X"},
        "C1": {"footprint": "Capacitor_SMD:C_0603_1608Metric", "value": "C1", "lib_id": "X"},
        "C2": {"footprint": "Capacitor_SMD:C_0603_1608Metric", "value": "C2", "lib_id": "X"},
        "D1": {"footprint": "Diode_SMD:D_SOD-123F", "value": "D1", "lib_id": "X"},
        "J1": {
            "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical",
            "value": "J1",
            "lib_id": "X",
        },
        "R1": {"footprint": "Resistor_SMD:R_0603_1608Metric", "value": "R1", "lib_id": "X"},
        "R2": {"footprint": "Resistor_SMD:R_0603_1608Metric", "value": "R2", "lib_id": "X"},
        "R3": {"footprint": "Resistor_SMD:R_0603_1608Metric", "value": "R3", "lib_id": "X"},
        "TH1": {"footprint": "Resistor_SMD:R_0603_1608Metric", "value": "TH1", "lib_id": "X"},
        "U2": {"footprint": "Package_SO:SO-8_3.9x4.9mm_P1.27mm", "value": "U2", "lib_id": "X"},
    }
    nets: dict[str, list[dict[str, str]]] = {}
    for ref in components:
        nets.setdefault(f"N_{ref}", []).append({"component": ref, "pin": "1"})
        nets.setdefault("GND", []).append({"component": ref, "pin": "2"})
    monkeypatch.setattr(
        sync_tools,
        "extract_netlist",
        lambda _path: {"components": components, "nets": nets},
    )

    before = _board_bytes(str(board))
    plan = _run(
        mcp.tools["sync_pcb_from_schematic"](
            schematic_path=str(schematic), pcb_path=str(board), dry_run=True, ctx=None
        )
    )
    assert plan["success"] is True, plan
    assert plan["unmatched"] == []
    assert len(plan["added"]) == 11
    assert {item["ref"] for item in plan["added"]} == set(components)
    assert _board_bytes(str(board)) == before
    assert not os.path.exists(str(board) + ".bak")

    written = _run(
        mcp.tools["sync_pcb_from_schematic"](
            schematic_path=str(schematic), pcb_path=str(board), dry_run=False, ctx=None
        )
    )
    assert written["success"] is True, written
    assert written["unmatched"] == []
    assert len(written["added"]) == 11
    data = load_pcb(str(board))
    refs = {get_fp_property(node, "Reference"): node for node in iter_footprint_nodes(data)}
    assert set(refs) == set(components)
