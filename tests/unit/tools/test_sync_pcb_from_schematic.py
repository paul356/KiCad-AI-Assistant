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
