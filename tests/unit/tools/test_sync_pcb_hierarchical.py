"""Tests for hierarchical multi-sheet ``sync_pcb_from_schematic`` support."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import sexpdata

from kcaa.utils import netlist_parser
from kcaa.utils.kicad_cli import find_kicad_cli
from kcaa.utils.netlist_parser import (
    clear_netlist_cache,
    extract_hierarchy_netlist,
    parse_kicadsexpr_netlist,
)
from kcaa.utils.pcb_footprint_utils import (
    get_fp_property,
    get_fp_reference,
    iter_footprint_nodes,
)
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str as _sym
from tests.unit.repeated_sheet_fixture import (
    build_repeated_sheet_fixture,
    fake_repeated_export_payload,
)
from tests.unit.sync_hierarchy_fixture import (
    FP_TABLE,
    R_0402_MOD,
    build_subdir_sync_hierarchy_fixture,
    build_sync_hierarchy_fixture,
    fake_export_payload,
)

pytestmark = pytest.mark.real_netlist_export

CLI = find_kicad_cli()
FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "integration", "fixtures")
BOARD_FIXTURE = os.path.join(FIXTURE_DIR, "test_routing_board.kicad_pcb")

EXPECTED_ADDED = [
    "R10",
    "R11",
    "R12",
    "R13",
    "R14",
    "R16",
    "R2",
    "R20",
    "R21",
    "R25",
    "R30",
    "R31",
    "U10",
]
EXPECTED_SYNCED = sorted(["C1", "R1", *EXPECTED_ADDED])


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _tools() -> dict:
    from kcaa.tools.sync_tools import register_sync_tools

    mock = _MockMCP()
    register_sync_tools(mock)
    return mock.tools


TOOLS = _tools()


def _sync(schematic: str, board: str, **kwargs) -> dict:
    return asyncio.run(
        TOOLS["sync_pcb_from_schematic"](schematic_path=schematic, pcb_path=board, **kwargs)
    )


def _board_bytes(path: str) -> bytes:
    return Path(path).read_bytes()


def _refs(board: str) -> dict[str, list]:
    data = load_pcb(board)
    return {get_fp_reference(node): node for node in iter_footprint_nodes(data)}


def _pad_nets(node: list) -> dict[str, str]:
    result: dict[str, str] = {}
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


def _fp_at(node: list) -> tuple[float, float, float]:
    for sub in node:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "at":
            rot = float(sub[3]) if len(sub) > 3 else 0.0
            return float(sub[1]), float(sub[2]), rot
    raise KeyError("footprint has no (at ...)")


def _fp_name(node: list) -> str:
    return _sym(node[1])


def _fake_export(monkeypatch, fx: dict) -> dict:
    payload = fake_export_payload(fx)
    monkeypatch.setattr(
        netlist_parser,
        "export_kicad_netlist",
        lambda _path: payload,
    )
    clear_netlist_cache()
    return payload


def _payload_pin_nets(payload: dict) -> dict[tuple[str, str], str]:
    return {
        (node["ref"], node["pin"]): net["name"] for net in payload["nets"] for node in net["nodes"]
    }


def _expected_pad_map(pin_nets: dict[tuple[str, str], str], ref: str) -> dict[str, str]:
    return {pin: name for (node_ref, pin), name in pin_nets.items() if node_ref == ref}


def _assert_no_host_paths(payload: object, forbidden: list[str]) -> None:
    serialized = json.dumps(payload, default=str)
    for value in forbidden:
        if value:
            assert value not in serialized, f"leaked path {value!r} in result"


class TestFakeSyncDryRun:
    def test_dry_run_plans_all_pages_without_writing(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path)
        _fake_export(monkeypatch, fx)
        board = fx["board_path"]
        before = _board_bytes(board)
        before_mtime = os.stat(board).st_mtime_ns

        result = _sync(fx["root_path"], board)

        assert result["success"] is True
        assert result["dry_run"] is True
        assert result["errors"] == []
        assert _board_bytes(board) == before
        assert os.stat(board).st_mtime_ns == before_mtime
        assert not Path(board + ".bak").exists()

        assert [item["ref"] for item in result["added"]] == EXPECTED_ADDED
        assert [tuple(item["position"]) for item in result["added"]] == [
            (0.0, 10.0 * index) for index in range(len(EXPECTED_ADDED))
        ]
        assert [item["ref"] for item in result["updated"]] == ["R1"]
        assert result["updated"][0]["pads"] == {
            "1": "/SIG",
            "2": "unconnected-(R1-~-Pad2)",
        }
        assert result["unchanged"] == ["C1"]
        assert [item["ref"] for item in result["unmatched"]] == ["R17", "R3"]
        unmatched = {item["ref"]: item for item in result["unmatched"]}
        assert "NoLib" in unmatched["R17"]["reason"]
        assert (
            unmatched["R3"]["reason"]
            == "Footprint property is missing or empty on the schematic symbol"
        )
        for ref in ("R17", "R3"):
            assert unmatched[ref]["sheet_file"] == fx["expected_sheet_links"][ref]["Sheetfile"]
            assert unmatched[ref]["sheet_name"] == fx["expected_sheet_links"][ref]["Sheetname"]
            assert unmatched[ref]["sheet_path"] == fx["expected_sheet_links"][ref]["path"]
        assert result["missing_nets"] == []

        assert list(result["sheet_links"]) == EXPECTED_SYNCED
        for ref in EXPECTED_SYNCED:
            assert result["sheet_links"][ref] == fx["expected_sheet_links"][ref]
        assert "R17" not in result["sheet_links"]
        assert "R3" not in result["sheet_links"]
        for item in result["added"]:
            expected = fx["expected_sheet_links"][item["ref"]]
            assert item["sheet_file"] == expected["Sheetfile"]
            assert item["sheet_name"] == expected["Sheetname"]
            assert item["sheet_path"] == expected["path"]
        updated = result["updated"][0]
        assert updated["sheet_file"] == "root.kicad_sch"
        assert updated["sheet_name"] == "Root"
        assert updated["sheet_path"] == "/"

        reported = {
            item["ref"]
            for bucket in ("added", "updated", "unmatched", "missing_nets")
            for item in result[bucket]
        } | set(result["unchanged"])
        for ref in ("#PWR1C", "#PWR10", "#PWR11", "#PWR12", "Power", "Amp", "Nested"):
            assert ref not in reported
            assert not any(ref.startswith("#") for ref in reported)
        _assert_no_host_paths(
            result,
            [str(tmp_path), os.path.expanduser("~")],
        )

    def test_split_unit_ref_planned_once_at_global_position(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path, split_u10=True)
        payload = _fake_export(monkeypatch, fx)
        board = fx["board_path"]
        before = _board_bytes(board)

        result = _sync(fx["root_path"], board)

        assert result["success"] is True
        assert result["errors"] == []
        assert _board_bytes(board) == before
        added = [item["ref"] for item in result["added"]]
        assert added == EXPECTED_ADDED
        assert added.count("U10") == 1
        assert [tuple(item["position"]) for item in result["added"]] == [
            (0.0, 10.0 * index) for index in range(len(EXPECTED_ADDED))
        ]
        u10 = next(item for item in result["added"] if item["ref"] == "U10")
        assert u10["position"] == [0.0, 10.0 * EXPECTED_ADDED.index("U10")]
        assert u10["footprint"] == "TestLib:DualR_Unit"
        assert u10["pads"] == _expected_pad_map(_payload_pin_nets(payload), "U10")
        assert set(u10["pads"]) == {"1", "2", "3", "4"}
        assert u10["pads"]["4"] == "/Amp/U10_B"
        assert u10["sheet_file"] == "root.kicad_sch"
        assert u10["sheet_name"] == "Root"
        assert u10["sheet_path"] == "/"
        assert result["sheet_links"]["U10"] == fx["expected_sheet_links"]["U10"]
        assert result["sheet_links"]["U10"] == {
            "Sheetfile": "root.kicad_sch",
            "Sheetname": "Root",
            "path": "/",
        }

    def test_fake_payload_shape_matches_fixture(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path)
        payload = _fake_export(monkeypatch, fx)
        pin_nets = _payload_pin_nets(payload)
        assert pin_nets[("R14", "1")] == "/Power/LOCAL"
        assert pin_nets[("R20", "1")] == "/Amp/LOCAL"
        assert pin_nets[("R1", "1")] == "/SIG"
        assert pin_nets[("R16", "1")] == "/SIG"


class TestFakeSyncApply:
    def test_apply_adds_updates_links_and_is_idempotent(self, tmp_path, monkeypatch):
        import kcaa.tools.sync_tools as sync_tools

        fx = build_sync_hierarchy_fixture(tmp_path)
        payload = _fake_export(monkeypatch, fx)
        board = fx["board_path"]
        before_refs = _refs(board)
        before_geometry = {ref: (_fp_at(node), _fp_name(node)) for ref, node in before_refs.items()}

        real_save = sync_tools.save_pcb
        pre_write: list[bytes] = []

        def recording_save(path, data):
            pre_write.append(_board_bytes(path))
            return real_save(path, data)

        monkeypatch.setattr(sync_tools, "save_pcb", recording_save)

        result = _sync(fx["root_path"], board, dry_run=False)

        assert result["success"] is True, result
        assert result["errors"] == []
        assert pre_write, "apply should have written the board"
        assert Path(board + ".bak").exists()
        assert _board_bytes(board + ".bak") == pre_write[-1]

        refs = _refs(board)
        for ref in EXPECTED_ADDED:
            assert ref in refs
        after_refs_list = [get_fp_reference(node) for node in iter_footprint_nodes(load_pcb(board))]
        for ref in EXPECTED_ADDED:
            assert after_refs_list.count(ref) == 1
        for ref, (at, name) in before_geometry.items():
            assert _fp_at(refs[ref]) == at
            assert _fp_name(refs[ref]) == name
        for ref in EXPECTED_ADDED:
            assert _fp_name(refs[ref]) == fx["footprints"][ref]

        pin_nets = _payload_pin_nets(payload)
        for ref in EXPECTED_SYNCED:
            assert _pad_nets(refs[ref]) == _expected_pad_map(pin_nets, ref)
        assert _pad_nets(refs["R14"])["1"] == "/Power/LOCAL"
        assert _pad_nets(refs["R20"])["1"] == "/Amp/LOCAL"
        assert _pad_nets(refs["R14"])["1"] != _pad_nets(refs["R20"])["1"]
        assert _pad_nets(refs["R1"])["1"] == "/SIG"
        assert _pad_nets(refs["R16"])["1"] == "/SIG"
        assert _pad_nets(refs["R2"])["1"] == "GX"
        assert _pad_nets(refs["R13"])["1"] == "GX"
        assert _pad_nets(refs["U10"])["1"] == "GX"
        assert _pad_nets(refs["C1"])["1"] == "VCC"
        assert _pad_nets(refs["R12"])["1"] == "VCC"
        assert set(_pad_nets(refs["U10"])) == {"1", "2", "3", "4"}

        for ref in EXPECTED_SYNCED:
            link = fx["expected_sheet_links"][ref]
            node = refs[ref]
            assert get_fp_property(node, "Sheetfile") == link["Sheetfile"]
            assert get_fp_property(node, "Sheetname") == link["Sheetname"]
            assert get_fp_property(node, "path") == link["path"]
        for ref in ("D1", "U1"):
            assert ref in refs
            assert get_fp_property(refs[ref], "Sheetfile") is None
        board_text = Path(board).read_text(encoding="utf-8")
        assert str(tmp_path) not in board_text
        assert os.path.expanduser("~") not in board_text
        _assert_no_host_paths(result, [str(tmp_path), os.path.expanduser("~")])

        # Second sync: byte-identical no-op, no save call.
        after_first = _board_bytes(board)
        saves: list[str] = []

        def recording_save_second(path, data):
            saves.append(path)
            return real_save(path, data)

        monkeypatch.setattr(sync_tools, "save_pcb", recording_save_second)
        second = _sync(fx["root_path"], board, dry_run=False)

        assert second["success"] is True
        assert second["added"] == []
        assert second["updated"] == []
        assert second["unchanged"] == EXPECTED_SYNCED
        assert [item["ref"] for item in second["unmatched"]] == ["R17", "R3"]
        assert second["sheet_links"] == result["sheet_links"]
        assert saves == []
        assert _board_bytes(board) == after_first

    def test_split_unit_ref_added_once_linked_once_and_idempotent(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path, split_u10=True)
        payload = _fake_export(monkeypatch, fx)
        board = fx["board_path"]

        result = _sync(fx["root_path"], board, dry_run=False)

        assert result["success"] is True, result
        assert result["errors"] == []
        assert [item["ref"] for item in result["added"]] == EXPECTED_ADDED
        refs = _refs(board)
        after_list = [get_fp_reference(node) for node in iter_footprint_nodes(load_pcb(board))]
        assert after_list.count("U10") == 1
        assert _pad_nets(refs["U10"]) == _expected_pad_map(_payload_pin_nets(payload), "U10")
        assert set(_pad_nets(refs["U10"])) == {"1", "2", "3", "4"}
        assert get_fp_property(refs["U10"], "Sheetfile") == "root.kicad_sch"
        assert get_fp_property(refs["U10"], "Sheetname") == "Root"
        assert get_fp_property(refs["U10"], "path") == "/"
        assert result["sheet_links"]["U10"] == {
            "Sheetfile": "root.kicad_sch",
            "Sheetname": "Root",
            "path": "/",
        }

        after_first = _board_bytes(board)
        second = _sync(fx["root_path"], board, dry_run=False)

        assert second["success"] is True
        assert second["added"] == []
        assert second["updated"] == []
        assert "U10" in second["unchanged"]
        assert second["sheet_links"]["U10"] == result["sheet_links"]["U10"]
        assert _board_bytes(board) == after_first

    def test_place_missing_false_leaves_missing_refs_unplaced(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path)
        _fake_export(monkeypatch, fx)
        board = fx["board_path"]
        before_refs = set(_refs(board))

        result = _sync(fx["root_path"], board, dry_run=False, place_missing=False)

        assert result["success"] is True
        assert result["added"] == []
        assert [item["ref"] for item in result["updated"]] == ["R1"]
        assert result["unchanged"] == ["C1"]
        assert list(result["sheet_links"]) == ["C1", "R1"]
        expected_unmatched = sorted([*EXPECTED_ADDED, "R17", "R3"])
        assert sorted(item["ref"] for item in result["unmatched"]) == expected_unmatched
        for item in result["unmatched"]:
            assert item["reason"].startswith("place_missing=False: reference missing from board")
            assert item["sheet_file"] == fx["expected_sheet_links"][item["ref"]]["Sheetfile"]
        after_refs = set(_refs(board))
        assert after_refs <= before_refs
        assert "R10" not in after_refs

    def test_update_nets_false_keeps_existing_pad_nets(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path)
        payload = _fake_export(monkeypatch, fx)
        board = fx["board_path"]

        result = _sync(fx["root_path"], board, dry_run=False, update_nets=False)

        assert result["success"] is True
        assert result["updated"] == []
        assert result["unchanged"] == ["C1", "R1"]
        assert [item["ref"] for item in result["added"]] == EXPECTED_ADDED
        refs = _refs(board)
        assert _pad_nets(refs["R1"]) == {"1": "VCC", "2": "GND"}
        assert _pad_nets(refs["R10"]) == _expected_pad_map(_payload_pin_nets(payload), "R10")
        assert get_fp_property(refs["R1"], "Sheetfile") == "root.kicad_sch"

    def test_write_sheet_link_false_writes_no_properties(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path)
        _fake_export(monkeypatch, fx)
        board = fx["board_path"]

        result = _sync(fx["root_path"], board, dry_run=False, write_sheet_link=False)

        assert result["success"] is True
        assert [item["ref"] for item in result["added"]] == EXPECTED_ADDED
        refs = _refs(board)
        for node in refs.values():
            assert get_fp_property(node, "Sheetfile") is None
            assert get_fp_property(node, "Sheetname") is None
            assert get_fp_property(node, "path") is None
        assert result["sheet_links"]["R10"] == fx["expected_sheet_links"]["R10"]


class TestRepeatedSheetInstancesSync:
    def test_dry_run_plans_distinct_instance_refs_and_sheet_links(self, tmp_path, monkeypatch):
        fixture_dir = Path(__file__).parent.parent / "utils" / "fixtures" / "hierarchical"
        lib_dir = tmp_path / "TestLib.pretty"
        lib_dir.mkdir()
        (lib_dir / "R_0402_1005Metric.kicad_mod").write_text(R_0402_MOD, encoding="utf-8")
        (tmp_path / "fp-lib-table").write_text(FP_TABLE, encoding="utf-8")
        board = tmp_path / "board.kicad_pcb"
        shutil.copy2(BOARD_FIXTURE, board)

        branch_a = "30000000-0000-4000-8000-000000000001"
        branch_b = "30000000-0000-4000-8000-000000000002"
        nested = "50000000-0000-4000-8000-000000000001"
        links = {
            "R1": ("Root", "repeated_root.kicad_sch", "/"),
            "R101": ("BranchA", "repeated_sub.kicad_sch", f"/{branch_a}/"),
            "R201": ("BranchB", "repeated_sub.kicad_sch", f"/{branch_b}/"),
            "R301": ("Leaf", "repeated_leaf.kicad_sch", f"/{branch_a}/{nested}/"),
            "R401": ("Leaf", "repeated_leaf.kicad_sch", f"/{branch_b}/{nested}/"),
        }
        payload = {
            "components": list(links),
            "nets": [
                {"name": "/ROOT", "nodes": [{"ref": "R1", "pin": "1"}]},
                {
                    "name": "/BranchA/LOCAL",
                    "nodes": [{"ref": "R101", "pin": "1"}],
                },
                {
                    "name": "/BranchB/LOCAL",
                    "nodes": [{"ref": "R201", "pin": "1"}],
                },
                {
                    "name": "/BranchA/Leaf",
                    "nodes": [{"ref": "R301", "pin": "1"}],
                },
                {
                    "name": "/BranchB/Leaf",
                    "nodes": [{"ref": "R401", "pin": "1"}],
                },
                {
                    "name": "GND",
                    "nodes": [
                        {"ref": ref, "pin": "2"} for ref in ("R1", "R101", "R201", "R301", "R401")
                    ],
                },
            ],
            "component_info": {
                ref: {
                    "value": "10k",
                    "footprint": "TestLib:R_0402_1005Metric",
                    "sheet_name": name,
                    "sheet_file": sheet_file,
                    "sheet_path": path,
                    "sheet_name_path": "/",
                }
                for ref, (name, sheet_file, path) in links.items()
            },
            "sheets": [],
        }
        monkeypatch.setattr(netlist_parser, "export_kicad_netlist", lambda _path: payload)
        clear_netlist_cache()

        result = _sync(str(fixture_dir / "repeated_root.kicad_sch"), str(board))

        assert result["success"] is True, result
        assert result["errors"] == []
        assert [item["ref"] for item in result["added"]] == ["R101", "R201", "R301", "R401"]
        for ref in ("R101", "R201", "R301", "R401"):
            name, sheet_file, path = links[ref]
            assert result["sheet_links"][ref] == {
                "Sheetfile": sheet_file,
                "Sheetname": name,
                "path": path,
            }
            item = next(item for item in result["added"] if item["ref"] == ref)
            assert item["sheet_path"] == path
            assert item["sheet_file"] == sheet_file
            assert item["sheet_name"] == name
        assert result["sheet_links"]["R1"] == {
            "Sheetfile": "repeated_root.kicad_sch",
            "Sheetname": "Root",
            "path": "/",
        }


class TestFakeSyncErrorsAndPaths:
    def test_hierarchy_errors_abort_without_writing(self, tmp_path, monkeypatch):
        cases = ("missing", "cycle", "duplicate")
        for case in cases:
            fx = build_sync_hierarchy_fixture(tmp_path / case)
            _fake_export(monkeypatch, fx)
            if case == "missing":
                Path(fx["child1_path"]).unlink()
            elif case == "cycle":
                root_path = Path(fx["root_path"])
                text = root_path.read_text(encoding="utf-8")
                root_path.write_text(
                    text.replace('"power.kicad_sch"', '"root.kicad_sch"', 1),
                    encoding="utf-8",
                )
            else:
                amp = Path(fx["child2_path"])
                text = amp.read_text(encoding="utf-8")
                amp.write_text(text.replace('"R20"', '"R10"'), encoding="utf-8")
            board = fx["board_path"]
            before = _board_bytes(board)

            result = _sync(fx["root_path"], board, dry_run=False)

            assert result["success"] is False
            assert result["errors"]
            assert result["added"] == []
            assert result["updated"] == []
            assert _board_bytes(board) == before
            assert not Path(board + ".bak").exists()
            _assert_no_host_paths(result["errors"], [str(tmp_path)])

    def test_overlapping_split_unit_duplicate_aborts_without_writing(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path, split_u10=True)
        _fake_export(monkeypatch, fx)
        amp = Path(fx["child2_path"])
        text = amp.read_text(encoding="utf-8")
        assert "(unit 2)" in text
        amp.write_text(text.replace("(unit 2)", "(unit 1)"), encoding="utf-8")
        board = fx["board_path"]
        before = _board_bytes(board)

        result = _sync(fx["root_path"], board, dry_run=False)

        assert result["success"] is False
        assert any("duplicate component reference: U10" in error for error in result["errors"])
        assert result["added"] == []
        assert result["updated"] == []
        assert _board_bytes(board) == before
        assert not Path(board + ".bak").exists()

    def test_custom_fp_lib_table_uri_redacted_from_unmatched_reason(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path)
        _fake_export(monkeypatch, fx)
        custom_uri = "/custom/secretlib"
        table_path = Path(fx["fp_lib_table"])
        table = table_path.read_text(encoding="utf-8").rstrip()
        assert table.endswith(")")
        table_path.write_text(
            table[:-1]
            + '\t(lib (name "CustomLib") (type "KiCad") '
            + f'(uri "{custom_uri}") (options "") (descr ""))\n)\n',
            encoding="utf-8",
        )
        board = fx["board_path"]
        before = _board_bytes(board)

        result = _sync(fx["root_path"], board)

        assert result["success"] is True
        assert result["errors"] == []
        assert _board_bytes(board) == before
        unmatched = {item["ref"]: item for item in result["unmatched"]}
        assert "R17" in unmatched
        assert custom_uri not in unmatched["R17"]["reason"]
        assert "<path>" in unmatched["R17"]["reason"]
        _assert_no_host_paths(
            result,
            [str(tmp_path), os.path.expanduser("~"), custom_uri],
        )

    def test_spaced_cli_path_redacted_from_errors(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path)
        cli = "/Applications/KiCad Nightly (7.0)/KiCad.app/Contents/MacOS/kicad-cli"
        monkeypatch.setattr(
            netlist_parser,
            "find_kicad_cli",
            lambda *_args, **_kwargs: cli,
        )

        def fail_export(_path):
            raise netlist_parser.NetlistExportError(
                f"cannot start CLI at {cli} for {fx['nested_path']}: boom"
            )

        monkeypatch.setattr(netlist_parser, "export_kicad_netlist", fail_export)
        clear_netlist_cache()
        board = fx["board_path"]
        before = _board_bytes(board)

        result = _sync(fx["root_path"], board, dry_run=False)

        assert result["success"] is False
        assert _board_bytes(board) == before
        joined = "\n".join(result["errors"])
        assert "<path>" in joined
        for fragment in (
            "/Applications",
            "KiCad Nightly",
            "KiCad.app",
            "Contents",
            "MacOS",
            "Nightly",
            "(7.0)",
            str(tmp_path),
            fx["nested_path"],
        ):
            assert fragment not in joined, f"leaked {fragment!r} in {joined!r}"
        _assert_no_host_paths(result["errors"], [str(tmp_path), cli, "/Applications"])

    def test_raised_hierarchy_error_paths_redacted(self, tmp_path, monkeypatch):
        import kcaa.tools.sync_tools as sync_tools

        fx = build_sync_hierarchy_fixture(tmp_path)
        cli = "/Applications/KiCad Nightly (7.0)/KiCad.app/Contents/MacOS/kicad-cli"

        def raise_hierarchy(_path):
            raise RuntimeError(f"failed page {fx['nested_path']} via {cli}")

        monkeypatch.setattr(sync_tools, "extract_hierarchy_netlist", raise_hierarchy)
        monkeypatch.setattr(
            netlist_parser,
            "find_kicad_cli",
            lambda *_args, **_kwargs: cli,
        )
        clear_netlist_cache()
        board = fx["board_path"]
        before = _board_bytes(board)

        result = _sync(fx["root_path"], board, dry_run=False)

        assert result["success"] is False
        assert _board_bytes(board) == before
        joined = "\n".join(result["errors"])
        assert "<path>" in joined
        for fragment in (
            str(tmp_path),
            fx["nested_path"],
            "/Applications",
            "KiCad Nightly",
            "KiCad.app",
            "Contents",
            "MacOS",
            "Nightly",
            "(7.0)",
        ):
            assert fragment not in joined, f"leaked {fragment!r} in {joined!r}"
        _assert_no_host_paths(result["errors"], [str(tmp_path), cli, "/Applications"])

    def test_spaced_project_and_custom_library_path_redacted(self, tmp_path, monkeypatch):
        project_dir = tmp_path / "proj with space"
        fx = build_sync_hierarchy_fixture(project_dir)
        _fake_export(monkeypatch, fx)
        custom_uri = str(tmp_path / "Custom Libs" / "My Secret.pretty")
        table_path = Path(fx["fp_lib_table"])
        table = table_path.read_text(encoding="utf-8").rstrip()
        assert table.endswith(")")
        table_path.write_text(
            table[:-1]
            + '\t(lib (name "CustomLib") (type "KiCad") '
            + f'(uri "{custom_uri}") (options "") (descr ""))\n)\n',
            encoding="utf-8",
        )
        board = fx["board_path"]
        before = _board_bytes(board)

        result = _sync(fx["root_path"], board)

        assert result["success"] is True
        assert result["errors"] == []
        assert _board_bytes(board) == before
        unmatched = {item["ref"]: item for item in result["unmatched"]}
        reason = unmatched["R17"]["reason"]
        assert "<path>" in reason
        serialized = json.dumps(result, default=str)
        for fragment in (
            str(project_dir),
            str(tmp_path),
            "proj with space",
            "Custom Libs",
            "My Secret",
            "My Secret.pretty",
        ):
            assert fragment not in serialized, f"leaked {fragment!r} in {serialized!r}"
        _assert_no_host_paths(
            result,
            [str(project_dir), str(tmp_path), custom_uri, "proj with space", "Custom Libs"],
        )

    def test_invalid_absolute_sheetfile_marks_only_that_ref_unmatched(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path)
        payload = fake_export_payload(fx)
        outside = os.path.abspath(str(tmp_path / ".." / "outside.kicad_sch"))
        inside_abs = str(Path(fx["root_path"]).parent / "power.kicad_sch")
        payload["component_info"]["R10"]["sheet_file"] = outside
        payload["component_info"]["R11"]["sheet_file"] = inside_abs
        monkeypatch.setattr(
            netlist_parser,
            "export_kicad_netlist",
            lambda _path: payload,
        )
        clear_netlist_cache()
        board = fx["board_path"]
        before = _board_bytes(board)

        result = _sync(fx["root_path"], board)

        assert result["success"] is True
        assert result["errors"] == []
        assert _board_bytes(board) == before
        unmatched = {item["ref"]: item for item in result["unmatched"]}
        assert "R10" in unmatched
        assert unmatched["R10"]["sheet_file"] == ""
        assert "Sheetfile is not a relative path" in unmatched["R10"]["reason"]
        assert "R10" not in result["sheet_links"]
        assert [item["ref"] for item in result["added"]] == [
            ref for ref in EXPECTED_ADDED if ref != "R10"
        ]
        assert result["sheet_links"]["R11"]["Sheetfile"] == "power.kicad_sch"
        assert [item["ref"] for item in result["added"] if item["ref"] == "R11"][0]
        _assert_no_host_paths(result, [outside, str(tmp_path)])


class TestRedactLocalPaths:
    def test_domain_names_kept_and_host_paths_redacted(self, tmp_path):
        from kcaa.tools.sync_tools import _redact_local_paths

        schematic = str(tmp_path / "root.kicad_sch")
        board = str(tmp_path / "board.kicad_pcb")
        for domain_name in ("/Power/LOCAL", "/Amp/LOCAL", "/CROSS/"):
            message = f"net {domain_name} problem"
            assert _redact_local_paths(message, schematic, board) == message

        assert (
            _redact_local_paths(
                "net /Power/LOCAL problem at /home/alice/proj/x.kicad_sch",
                schematic,
                board,
            )
            == "net /Power/LOCAL problem at <path>"
        )
        assert _redact_local_paths("bad /tmp/foo", schematic, board) == "bad <path>"
        assert _redact_local_paths(r"bad C:\Users\alice\proj\x", schematic, board) == "bad <path>"
        system_paths = (
            "/Applications/KiCad/KiCad.app/x",
            "/snap/kicad/current/lib/x",
            "/nix/store/abc/x",
            "/custom/lib/My.pretty",
            "/Library/Application Support/KiCad/x",
            "/Users/x/Library/Application Support/KiCad/x",
            "/Library/Application Support",
            "/Volumes/disk/x",
            "/run/user/1000/x",
            "/media/usb/x",
            "/srv/kicad/x",
            "/opt/custom/bin",
        )
        for host_path in system_paths:
            assert _redact_local_paths(f"bad {host_path} end", schematic, board) == "bad <path> end"
        assert (
            _redact_local_paths(
                "bad /Users/x/Library/Application Support/My.pretty end",
                schematic,
                board,
            )
            == "bad <path> end"
        )
        assert (
            _redact_local_paths(
                "bad /custom/repo/bin end",
                schematic,
                board,
                extra_roots=("/custom/repo/bin",),
            )
            == "bad <path> end"
        )
        assert (
            _redact_local_paths(r"bad C:\Program Files\KiCad\x end", schematic, board)
            == "bad <path> end"
        )
        assert (
            _redact_local_paths(r"bad C:\Program Files (x86)\KiCad\x end", schematic, board)
            == "bad <path> end"
        )
        assert (
            _redact_local_paths("bad \\\\server\\share\\x end", schematic, board)
            == "bad <path> end"
        )
        # Slashes/space boundaries: trailing prose is preserved, not eaten.
        assert (
            _redact_local_paths("bad /tmp/x Some Text", schematic, board) == "bad <path> Some Text"
        )
        assert (
            _redact_local_paths("cannot read /tmp/foo The schematic is broken", schematic, board)
            == "cannot read <path> The schematic is broken"
        )
        assert _redact_local_paths("bad /tmp/x NOTE", schematic, board) == "bad <path> NOTE"
        # Short roots look like hierarchical nets with one segment; two
        # segments are still real system paths.
        for net_name in (
            "/Power/LOCAL",
            "/Amp/LOCAL",
            "/CROSS/",
            "/SIG",
            "/U10_A",
            "/Library/CLK",
            "/lib/SIG",
            "/Power/LOCAL.md",
            "/Power/LOCAL.txt",
        ):
            assert _redact_local_paths(f"net {net_name} problem", schematic, board) == (
                f"net {net_name} problem"
            )
        for host_path in (
            "/Library/CLK/x",
            "/lib/SIG/x",
            "/System/Library/CoreServices/x",
            "/opt/custom/bin",
            "/srv/kicad/x",
            "/data/foo/bar",
            "/root/foo/bar",
        ):
            assert _redact_local_paths(f"bad {host_path} end", schematic, board) == "bad <path> end"
        # P2-8: arbitrary space-joined intermediate directory segments (only
        # when another separator follows), .app/ continuation, sentence
        # punctuation boundaries, and Windows spaced/bare Program Files.
        for host_path in (
            "/custom/MyApp.app/Contents/MacOS/x",
            "/Applications/Google Chrome.app/Contents/MacOS/x",
            "/Applications/KiCad Nightly/KiCad.app/Contents/MacOS/kicad-cli",
            "/custom/Google Chrome.app/Contents/MacOS/x",
            "/Library/Application Support/My Vendor/x",
            "/Users/John Doe/proj/root.kicad_sch",
            "/custom/My Libs/My.pretty",
            "/custom/My Libs/My pretty.pretty",
            r"C:\Users\John Doe\proj\x",
            r"C:\Program Files",
            r"C:\Program Files (x86)",
            r"C:\Program Files\KiCad\x",
            r"C:\Program Files (x86)\KiCad\x",
        ):
            assert _redact_local_paths(f"bad {host_path} end", schematic, board) == (
                "bad <path> end"
            )
        assert (
            _redact_local_paths(r"bad C:\foo Some Text end", schematic, board)
            == r"bad <path> Some Text end"
        )
        for sentence in (
            ("bad /Library/Application Support.", "bad <path>."),
            ("bad /Library/Application Support!", "bad <path>!"),
            ("bad /Library/Application Support?", "bad <path>?"),
            ("bad /custom/lib/My.pretty.", "bad <path>."),
            ("bad /tmp/x.", "bad <path>."),
        ):
            source, expected = sentence
            assert _redact_local_paths(source, schematic, board) == expected
        # URLs are not rewritten; real UNC paths still are.
        for url in (
            "http://example.com/x",
            "https://example.com/file.json",
            "file:///tmp/foo",
            "file:///home/alice/x",
        ):
            assert _redact_local_paths(f"bad {url} end", schematic, board) == (f"bad {url} end")

        local_message = f"cannot read {tmp_path / 'root.kicad_sch'} for /SIG"
        redacted = _redact_local_paths(local_message, schematic, board)
        assert redacted == "cannot read ./root.kicad_sch for /SIG"
        assert str(tmp_path) not in redacted
        home = os.path.expanduser("~")
        assert home not in _redact_local_paths(f"bad {home}/proj", schematic, board)


class TestFakeSyncRepeatedSheet:
    def test_dry_run_reports_both_instances_with_distinct_sheet_links(self, tmp_path, monkeypatch):
        fx = build_repeated_sheet_fixture(tmp_path)
        payload = fake_repeated_export_payload(fx)
        monkeypatch.setattr(netlist_parser, "export_kicad_netlist", lambda _path: payload)
        clear_netlist_cache()
        board = fx["board_path"]
        before = _board_bytes(board)

        result = _sync(fx["root_path"], board)

        assert result["success"] is True
        assert result["dry_run"] is True
        assert result["errors"] == []
        assert _board_bytes(board) == before
        assert [item["ref"] for item in result["added"]] == ["R101", "R201"]
        assert result["sheet_links"] == fx["expected_sheet_links"]
        for item in result["added"]:
            link = fx["expected_sheet_links"][item["ref"]]
            assert item["sheet_file"] == link["Sheetfile"] == "shared.kicad_sch"
            assert item["sheet_name"] == link["Sheetname"]
            assert item["sheet_path"] == link["path"]
        links = [item["sheet_path"] for item in result["added"]]
        assert links[0] != links[1]
        assert {item["sheet_name"] for item in result["added"]} == {"BankA", "BankB"}
        _assert_no_host_paths(result, [str(tmp_path), os.path.expanduser("~")])

    def test_repeated_sheet_ancestor_cycle_is_a_hard_error(self, tmp_path, monkeypatch):
        fx = build_repeated_sheet_fixture(tmp_path, cycle=True)
        payload = fake_repeated_export_payload(fx)
        monkeypatch.setattr(netlist_parser, "export_kicad_netlist", lambda _path: payload)
        clear_netlist_cache()
        board = fx["board_path"]
        before = _board_bytes(board)

        result = _sync(fx["root_path"], board)

        assert result["success"] is False
        assert any("cyclic or repeated sheet reference" in error for error in result["errors"])
        assert _board_bytes(board) == before


class TestSinglePageRegression:
    def test_single_page_output_has_no_hierarchy_keys(self, tmp_path, monkeypatch):
        import kcaa.tools.sync_tools as sync_tools

        board = tmp_path / "board.kicad_pcb"
        shutil.copy(BOARD_FIXTURE, board)
        schematic = tmp_path / "demo.kicad_sch"
        schematic.write_text("(kicad_sch (version 20231120))", encoding="utf-8")

        def single_netlist(_path):
            return {
                "components": {
                    "R1": {
                        "footprint": "TestLib:R_0402_1005Metric",
                        "value": "10k",
                        "lib_id": "Device:R",
                    }
                },
                "nets": {"NET_R1": [{"component": "R1", "pin": "1"}]},
            }

        monkeypatch.setattr(sync_tools, "extract_netlist", single_netlist)
        monkeypatch.setattr(
            sync_tools,
            "extract_hierarchy_netlist",
            lambda _path: (_ for _ in ()).throw(AssertionError("hierarchy path used")),
        )

        result = _sync(str(schematic), str(board))

        assert result["success"] is True
        assert set(result) == {
            "success",
            "dry_run",
            "added",
            "updated",
            "unchanged",
            "unmatched",
            "missing_nets",
            "errors",
        }
        assert [item["ref"] for item in result["updated"]] == ["R1"]
        assert set(result["updated"][0]) == {"ref", "pads", "previous"}
        assert "sheet_links" not in result


def _raw_cli_pin_nets(schematic: str, output_dir: Path) -> dict[tuple[str, str], str]:
    output = output_dir / "raw-sync.net"
    proc = subprocess.run(  # nosec B603 -- fixed argv built in the test
        [
            CLI,
            "sch",
            "export",
            "netlist",
            "--format",
            "kicadsexpr",
            "-o",
            str(output),
            schematic,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    tree = sexpdata.loads(output.read_text(encoding="utf-8"))
    nets_node = next(
        item for item in tree if isinstance(item, list) and item and str(item[0]) == "nets"
    )
    result: dict[tuple[str, str], str] = {}
    for net in nets_node[1:]:
        if not (isinstance(net, list) and len(net) > 1 and str(net[0]) == "net"):
            continue
        name = ""
        nodes = []
        for child in net[1:]:
            if not (isinstance(child, list) and len(child) > 1):
                continue
            head = str(child[0])
            if head == "name":
                name = str(child[1])
            elif head == "node":
                node_ref = ""
                node_pin = ""
                for sub in child[1:]:
                    if isinstance(sub, list) and len(sub) > 1 and str(sub[0]) == "ref":
                        node_ref = str(sub[1])
                    elif isinstance(sub, list) and len(sub) > 1 and str(sub[0]) == "pin":
                        node_pin = str(sub[1])
                if node_ref and node_pin:
                    nodes.append((node_ref, node_pin))
        for node_ref, node_pin in nodes:
            result[(node_ref, node_pin)] = name
    return result


@pytest.mark.requires_kicad
@pytest.mark.skipif(CLI is None, reason="kicad-cli not installed")
class TestRealCliHierarchicalSync:
    def test_split_unit_ref_sync_matches_raw_export(self, tmp_path):
        fx = build_sync_hierarchy_fixture(tmp_path, split_u10=True)
        clear_netlist_cache()
        board = fx["board_path"]
        before = _board_bytes(board)

        dry = _sync(fx["root_path"], board)

        assert dry["success"] is True, dry
        assert dry["errors"] == []
        assert dry["dry_run"] is True
        assert _board_bytes(board) == before
        assert not Path(board + ".bak").exists()
        added = [item["ref"] for item in dry["added"]]
        assert added == EXPECTED_ADDED
        assert added.count("U10") == 1
        assert dry["sheet_links"]["U10"] == {
            "Sheetfile": "root.kicad_sch",
            "Sheetname": "Root",
            "path": "/",
        }

        raw_path = tmp_path / "split-raw.net"
        proc = subprocess.run(  # nosec B603 -- fixed argv built in the test
            [
                CLI,
                "sch",
                "export",
                "netlist",
                "--format",
                "kicadsexpr",
                "-o",
                str(raw_path),
                fx["root_path"],
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        raw = parse_kicadsexpr_netlist(raw_path.read_text(encoding="utf-8"))
        assert raw["components"].count("U10") == 1
        raw_u10 = raw["component_info"]["U10"]
        raw_link = {
            "Sheetfile": raw_u10["sheet_file"],
            "Sheetname": raw_u10["sheet_name"],
            "path": raw_u10["sheet_path"],
        }
        assert raw_link == {
            "Sheetfile": "root.kicad_sch",
            "Sheetname": "Root",
            "path": "/",
        }
        assert dry["sheet_links"]["U10"] == raw_link
        raw_map = {
            (node["ref"], node["pin"]): net["name"] for net in raw["nets"] for node in net["nodes"]
        }
        expected_pads = {pin: name for (ref, pin), name in raw_map.items() if ref == "U10"}
        assert set(expected_pads) == {"1", "2", "3", "4"}
        assert expected_pads["1"] == "GX"
        assert expected_pads["2"] == "/U10_A"
        assert expected_pads["3"] == "CROSS"
        assert expected_pads["4"] == "/Amp/U10_B"
        u10_plan = next(item for item in dry["added"] if item["ref"] == "U10")
        assert u10_plan["pads"] == expected_pads
        assert u10_plan["position"] == [0.0, 10.0 * EXPECTED_ADDED.index("U10")]
        assert u10_plan["sheet_file"] == raw_u10["sheet_file"]
        assert u10_plan["sheet_name"] == raw_u10["sheet_name"]
        assert u10_plan["sheet_path"] == raw_u10["sheet_path"]

        clear_netlist_cache()
        applied = _sync(fx["root_path"], board, dry_run=False)

        assert applied["success"] is True, applied
        assert applied["errors"] == []
        refs = _refs(board)
        after_list = [get_fp_reference(node) for node in iter_footprint_nodes(load_pcb(board))]
        assert after_list.count("U10") == 1
        assert _pad_nets(refs["U10"]) == expected_pads
        assert get_fp_property(refs["U10"], "Sheetfile") == raw_u10["sheet_file"]
        assert get_fp_property(refs["U10"], "Sheetname") == raw_u10["sheet_name"]
        assert get_fp_property(refs["U10"], "path") == raw_u10["sheet_path"]

        after_first = _board_bytes(board)
        clear_netlist_cache()
        second = _sync(fx["root_path"], board, dry_run=False)

        assert second["success"] is True
        assert second["added"] == []
        assert second["updated"] == []
        assert "U10" in second["unchanged"]
        assert second["sheet_links"]["U10"] == raw_link
        assert _board_bytes(board) == after_first

    def test_subdir_nested_sheet_files_keep_export_value_for_sync(self, tmp_path):
        fx = build_subdir_sync_hierarchy_fixture(tmp_path)
        clear_netlist_cache()
        board = fx["board_path"]
        before = _board_bytes(board)
        raw_path = tmp_path / "subdir-raw.net"
        proc = subprocess.run(  # nosec B603 -- fixed argv built in the test
            [
                CLI,
                "sch",
                "export",
                "netlist",
                "--format",
                "kicadsexpr",
                "-o",
                str(raw_path),
                fx["root_path"],
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        raw = parse_kicadsexpr_netlist(raw_path.read_text(encoding="utf-8"))
        raw_r30 = raw["component_info"]["R30"]
        raw_r10 = raw["component_info"]["R10"]
        assert raw_r30["sheet_file"] == "nested.kicad_sch"
        assert raw_r10["sheet_file"] == "sub/power.kicad_sch"

        clear_netlist_cache()
        result = extract_hierarchy_netlist(fx["root_path"])
        assert "error" not in result, result
        r30 = result["components"]["R30"]
        r10 = result["components"]["R10"]
        assert r30["sheet_file"] == raw_r30["sheet_file"] == "nested.kicad_sch"
        assert r10["sheet_file"] == raw_r10["sheet_file"] == "sub/power.kicad_sch"
        assert r30["sheet_path"] == raw_r30["sheet_path"]
        assert r10["sheet_path"] == raw_r10["sheet_path"]
        assert all(unit["sheet_file"] == "sub/nested.kicad_sch" for unit in r30["units"].values())
        assert all(unit["sheet_file"] == "sub/power.kicad_sch" for unit in r10["units"].values())
        sheets_by_name = {sheet["sheet_name"]: sheet["sheet_file"] for sheet in result["sheets"]}
        assert sheets_by_name == {
            "Root": "root.kicad_sch",
            "Power": "sub/power.kicad_sch",
            "Nested": "sub/nested.kicad_sch",
            "Amp": "amp.kicad_sch",
        }

        dry = _sync(fx["root_path"], board)
        assert dry["success"] is True, dry
        assert dry["errors"] == []
        assert _board_bytes(board) == before
        assert dry["sheet_links"]["R30"]["Sheetfile"] == raw_r30["sheet_file"]
        assert dry["sheet_links"]["R10"]["Sheetfile"] == raw_r10["sheet_file"]

        clear_netlist_cache()
        applied = _sync(fx["root_path"], board, dry_run=False)
        assert applied["success"] is True, applied
        refs = _refs(board)
        assert get_fp_property(refs["R30"], "Sheetfile") == "nested.kicad_sch"
        assert get_fp_property(refs["R10"], "Sheetfile") == "sub/power.kicad_sch"
        board_text = Path(board).read_text(encoding="utf-8")
        assert str(tmp_path) not in board_text
        assert os.path.expanduser("~") not in board_text
        _assert_no_host_paths(result, [str(tmp_path), os.path.expanduser("~")])
        _assert_no_host_paths(dry, [str(tmp_path), os.path.expanduser("~")])

    def test_dry_run_apply_idempotent_and_matches_raw_export(self, tmp_path):
        fx = build_sync_hierarchy_fixture(tmp_path)
        clear_netlist_cache()
        board = fx["board_path"]
        before = _board_bytes(board)

        dry = _sync(fx["root_path"], board)

        assert dry["success"] is True, dry
        assert dry["dry_run"] is True
        assert dry["errors"] == []
        assert _board_bytes(board) == before
        assert not Path(board + ".bak").exists()
        assert [item["ref"] for item in dry["added"]] == EXPECTED_ADDED
        assert dry["sheet_links"] == {
            ref: fx["expected_sheet_links"][ref] for ref in EXPECTED_SYNCED
        }
        assert [item["ref"] for item in dry["unmatched"]] == ["R17", "R3"]
        assert dry["missing_nets"] == []

        before_refs = _refs(board)
        before_geometry = {ref: (_fp_at(node), _fp_name(node)) for ref, node in before_refs.items()}
        clear_netlist_cache()
        applied = _sync(fx["root_path"], board, dry_run=False)

        assert applied["success"] is True, applied
        assert applied["errors"] == []
        assert Path(board + ".bak").exists()
        raw_map = _raw_cli_pin_nets(fx["root_path"], tmp_path)
        refs = _refs(board)
        for ref in EXPECTED_ADDED:
            assert ref in refs
            assert _fp_name(refs[ref]) == fx["footprints"][ref]
        after_list = [get_fp_reference(node) for node in iter_footprint_nodes(load_pcb(board))]
        for ref in EXPECTED_ADDED:
            assert after_list.count(ref) == 1
        for ref, (at, name) in before_geometry.items():
            assert _fp_at(refs[ref]) == at
            assert _fp_name(refs[ref]) == name
        for ref in EXPECTED_SYNCED:
            assert _pad_nets(refs[ref]) == _expected_pad_map(raw_map, ref)
            link = fx["expected_sheet_links"][ref]
            assert get_fp_property(refs[ref], "Sheetfile") == link["Sheetfile"]
            assert get_fp_property(refs[ref], "Sheetname") == link["Sheetname"]
            assert get_fp_property(refs[ref], "path") == link["path"]
        assert _pad_nets(refs["R14"])["1"] == "/Power/LOCAL"
        assert _pad_nets(refs["R20"])["1"] == "/Amp/LOCAL"
        assert _pad_nets(refs["R20"])["1"] == _pad_nets(refs["R21"])["1"]
        assert _pad_nets(refs["R1"])["1"] == "/SIG"
        assert _pad_nets(refs["R16"])["1"] == "/SIG"
        assert _pad_nets(refs["R2"])["1"] == "GX"
        assert _pad_nets(refs["R13"])["1"] == "GX"
        assert _pad_nets(refs["U10"])["1"] == "GX"
        assert _pad_nets(refs["C1"])["1"] == "VCC"
        assert _pad_nets(refs["R10"])["1"] == "VCC"
        assert set(_pad_nets(refs["U10"])) == {"1", "2", "3", "4"}

        after_first = _board_bytes(board)
        clear_netlist_cache()
        second = _sync(fx["root_path"], board, dry_run=False)
        assert second["success"] is True
        assert second["added"] == []
        assert second["updated"] == []
        assert second["unchanged"] == EXPECTED_SYNCED
        assert _board_bytes(board) == after_first
