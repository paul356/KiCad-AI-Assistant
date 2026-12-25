"""Tests for the hierarchical netlist metadata and extraction entry."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from kcaa.utils import netlist_parser
from kcaa.utils.kicad_cli import find_kicad_cli
from kcaa.utils.netlist_parser import (
    _collect_hierarchy_pages,
    clear_netlist_cache,
    extract_hierarchy_netlist,
    extract_netlist,
    parse_kicadsexpr_netlist,
)
from tests.unit.repeated_sheet_fixture import (
    build_repeated_sheet_fixture,
    fake_repeated_export_payload,
)
from tests.unit.sync_hierarchy_fixture import (
    build_sync_hierarchy_fixture,
    fake_export_payload,
)

pytestmark = pytest.mark.real_netlist_export

CLI = find_kicad_cli()
FIXTURES = Path(__file__).parent / "fixtures" / "hierarchical"

REPEATED_BRANCH_A = "30000000-0000-4000-8000-000000000001"
REPEATED_BRANCH_B = "30000000-0000-4000-8000-000000000002"
REPEATED_NESTED = "50000000-0000-4000-8000-000000000001"
REPEATED_LINKS = {
    "R1": {"Sheetname": "Root", "Sheetfile": "repeated_root.kicad_sch", "path": "/"},
    "R101": {
        "Sheetname": "BranchA",
        "Sheetfile": "repeated_sub.kicad_sch",
        "path": f"/{REPEATED_BRANCH_A}/",
    },
    "R201": {
        "Sheetname": "BranchB",
        "Sheetfile": "repeated_sub.kicad_sch",
        "path": f"/{REPEATED_BRANCH_B}/",
    },
    "R301": {
        "Sheetname": "Leaf",
        "Sheetfile": "repeated_leaf.kicad_sch",
        "path": f"/{REPEATED_BRANCH_A}/{REPEATED_NESTED}/",
    },
    "R401": {
        "Sheetname": "Leaf",
        "Sheetfile": "repeated_leaf.kicad_sch",
        "path": f"/{REPEATED_BRANCH_B}/{REPEATED_NESTED}/",
    },
}


def _repeated_export_payload() -> dict:
    return {
        "components": list(REPEATED_LINKS),
        "nets": [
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
                    {"ref": "R1", "pin": "2"},
                    {"ref": "R101", "pin": "2"},
                    {"ref": "R201", "pin": "2"},
                    {"ref": "R301", "pin": "2"},
                    {"ref": "R401", "pin": "2"},
                ],
            },
        ],
        "component_info": {
            ref: {
                "value": "10k",
                "footprint": "",
                "sheet_name": link["Sheetname"],
                "sheet_file": link["Sheetfile"],
                "sheet_path": link["path"],
                "sheet_name_path": "/",
            }
            for ref, link in REPEATED_LINKS.items()
        },
        "sheets": [],
    }


METADATA_PAYLOAD = """
(export
  (version "E")
  (design
    (source "root.kicad_sch")
    (sheet
      (number "1")
      (name "/")
      (tstamps "/")
      (title_block (source "root.kicad_sch")))
    (sheet
      (number "2")
      (name "/Power/")
      (tstamps "/u1/")
      (title_block (source "power.kicad_sch")))
    (sheet
      (number "3")
      (name "/Power/Nested/")
      (tstamps "/u1/u2/")
      (title_block (source "nested.kicad_sch"))))
  (components
    (comp
      (ref "R1")
      (value "10k")
      (footprint "TestLib:R_0402_1005Metric")
      (property (name "Sheetname") (value "Root"))
      (property (name "Sheetfile") (value "root.kicad_sch"))
      (sheetpath (names "/") (tstamps "/")))
    (comp
      (ref "R30")
      (value "1k")
      (property (name "Sheetname") (value "Nested"))
      (property (name "Sheetfile") (value "nested.kicad_sch"))
      (sheetpath (names "/Power/Nested/") (tstamps "/u1/u2/"))))
  (nets
    (net (code "1") (name "/Power/LOCAL")
      (node (ref "R14") (pin "1")))
    (net (code "2") (name "VCC")
      (node (ref "R1") (pin "1"))
      (node (ref "R30") (pin "1")))))
"""


MINIMAL_PAYLOAD = """
(export
  (version "E")
  (components (comp (ref "R1")))
  (nets
    (net (code "1") (name "N")
      (node (ref "R1") (pin "1")))))
"""


class TestParseMetadata:
    def test_component_metadata_and_design_sheets(self):
        result = parse_kicadsexpr_netlist(METADATA_PAYLOAD)

        assert result["components"] == ["R1", "R30"]
        assert result["nets"] == [
            {"name": "/Power/LOCAL", "nodes": [{"ref": "R14", "pin": "1"}]},
            {
                "name": "VCC",
                "nodes": [
                    {"ref": "R1", "pin": "1"},
                    {"ref": "R30", "pin": "1"},
                ],
            },
        ]
        assert result["component_info"]["R1"] == {
            "value": "10k",
            "footprint": "TestLib:R_0402_1005Metric",
            "sheet_name": "Root",
            "sheet_file": "root.kicad_sch",
            "sheet_path": "/",
            "sheet_name_path": "/",
        }
        assert result["component_info"]["R30"] == {
            "value": "1k",
            "footprint": "",
            "sheet_name": "Nested",
            "sheet_file": "nested.kicad_sch",
            "sheet_path": "/u1/u2/",
            "sheet_name_path": "/Power/Nested/",
        }
        assert result["sheets"] == [
            {
                "number": "1",
                "sheet_path": "/",
                "sheet_name_path": "/",
                "sheet_file": "root.kicad_sch",
            },
            {
                "number": "2",
                "sheet_path": "/u1/",
                "sheet_name_path": "/Power/",
                "sheet_file": "power.kicad_sch",
            },
            {
                "number": "3",
                "sheet_path": "/u1/u2/",
                "sheet_name_path": "/Power/Nested/",
                "sheet_file": "nested.kicad_sch",
            },
        ]

    def test_minimal_payload_keeps_legacy_shape_and_empty_metadata(self):
        result = parse_kicadsexpr_netlist(MINIMAL_PAYLOAD)

        assert result["components"] == ["R1"]
        assert result["nets"] == [{"name": "N", "nodes": [{"ref": "R1", "pin": "1"}]}]
        assert result["component_info"] == {
            "R1": {
                "value": "",
                "footprint": "",
                "sheet_name": "",
                "sheet_file": "",
                "sheet_path": "",
                "sheet_name_path": "",
            }
        }
        assert result["sheets"] == []

    def test_missing_nets_section_still_raises(self):
        with pytest.raises(ValueError):
            parse_kicadsexpr_netlist('(export (version "E") (components (comp (ref "R1"))))')


def _net_map(result: dict) -> dict[tuple[str, str], str]:
    return {
        (member["component"], member["pin"]): name
        for name, members in result["nets"].items()
        for member in members
    }


def _fake_export(fx: dict, monkeypatch) -> dict:
    payload = fake_export_payload(fx)
    monkeypatch.setattr(
        netlist_parser,
        "export_kicad_netlist",
        lambda _path: payload,
    )
    clear_netlist_cache()
    return payload


class TestExtractHierarchyFakeExport:
    def test_all_pages_geometry_metadata_and_nets(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path)
        payload = _fake_export(fx, monkeypatch)

        result = extract_hierarchy_netlist(fx["root_path"])

        assert "error" not in result
        assert result["component_count"] == len(result["components"])
        assert result["net_count"] == len(result["nets"])
        for ref in fx["real_refs"]:
            assert ref in result["components"]
            comp = result["components"][ref]
            link = fx["expected_sheet_links"][ref]
            assert comp["sheet_file"] == link["Sheetfile"]
            assert comp["sheet_name"] == link["Sheetname"]
            assert comp["sheet_path"] == link["path"]
            for unit_data in comp["units"].values():
                assert unit_data["sheet_path"] == link["path"]
                assert unit_data["sheet_file"] == link["Sheetfile"]
                assert unit_data["sheet_name"] == link["Sheetname"]

        assert result["sheets"] == [
            {"sheet_path": "/", "sheet_file": "root.kicad_sch", "sheet_name": "Root"},
            {
                "sheet_path": f"/{fx['sheet1_uuid']}/",
                "sheet_file": "power.kicad_sch",
                "sheet_name": "Power",
            },
            {
                "sheet_path": f"/{fx['sheet1_uuid']}/{fx['nested_uuid']}/",
                "sheet_file": "nested.kicad_sch",
                "sheet_name": "Nested",
            },
            {
                "sheet_path": f"/{fx['sheet2_uuid']}/",
                "sheet_file": "amp.kicad_sch",
                "sheet_name": "Amp",
            },
        ]

        # Multi-unit symbol keeps one entry with both units and their pins.
        u10 = result["components"]["U10"]
        assert set(u10["units"]) == {"1", "2"}
        assert u10["units"]["1"]["position"]["x"] == 203.2
        assert u10["units"]["2"]["position"]["x"] == 223.52
        assert {pin["num"] for pin in u10["units"]["1"]["pins"]} == {"1", "2"}
        assert {pin["num"] for pin in u10["units"]["2"]["pins"]} == {"3", "4"}
        assert result["components"]["R20"]["units"]["1"]["position"]["x"] == 50.8

        assert _net_map(result) == _net_map(
            {
                "nets": {
                    net["name"]: [
                        {"component": node["ref"], "pin": node["pin"]} for node in net["nodes"]
                    ]
                    for net in payload["nets"]
                }
            }
        )
        assert _net_map(result)[("R14", "1")] == "/Power/LOCAL"
        assert _net_map(result)[("R20", "1")] == "/Amp/LOCAL"
        assert _net_map(result)[("R20", "1")] != _net_map(result)[("R14", "1")]
        assert _net_map(result)[("R1", "1")] == "/SIG"
        assert _net_map(result)[("R16", "1")] == "/SIG"
        assert _net_map(result)[("R2", "1")] == "GX"
        assert _net_map(result)[("R13", "1")] == "GX"
        assert _net_map(result)[("U10", "1")] == "GX"
        assert _net_map(result)[("C1", "1")] == "VCC"
        assert _net_map(result)[("R12", "1")] == "VCC"

    def test_split_units_across_pages_merge_into_one_component(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path, split_u10=True)
        payload = _fake_export(fx, monkeypatch)

        result = extract_hierarchy_netlist(fx["root_path"])

        assert "error" not in result
        assert list(result["components"]).count("U10") == 1
        assert result["component_count"] == len(result["components"])
        u10 = result["components"]["U10"]
        assert u10["reference"] == "U10"
        assert set(u10["units"]) == {"1", "2"}
        assert {pin["num"] for pin in u10["units"]["1"]["pins"]} == {"1", "2"}
        assert {pin["num"] for pin in u10["units"]["2"]["pins"]} == {"3", "4"}
        assert {pin["num"] for unit in u10["units"].values() for pin in unit.get("pins", [])} == {
            "1",
            "2",
            "3",
            "4",
        }
        assert u10["footprint"] == "TestLib:DualR_Unit"
        assert u10["lib_id"] == "Device:DualR"

        # Component-level sheet link uses KiCad's exported association (the
        # root page for this fixture); each unit keeps its own page fields.
        root_link = fx["expected_sheet_links"]["U10"]
        assert u10["sheet_file"] == root_link["Sheetfile"] == "root.kicad_sch"
        assert u10["sheet_name"] == root_link["Sheetname"] == "Root"
        assert u10["sheet_path"] == root_link["path"] == "/"
        assert u10["units"]["1"]["sheet_path"] == "/"
        assert u10["units"]["1"]["sheet_file"] == "root.kicad_sch"
        assert u10["units"]["1"]["sheet_name"] == "Root"
        assert u10["units"]["2"]["sheet_path"] == f"/{fx['sheet2_uuid']}/"
        assert u10["units"]["2"]["sheet_file"] == "amp.kicad_sch"
        assert u10["units"]["2"]["sheet_name"] == "Amp"

        net_map = _net_map(result)
        assert net_map[("U10", "1")] == "GX"
        assert net_map[("U10", "2")] == "/U10_A"
        assert net_map[("U10", "3")] == "CROSS"
        assert net_map[("U10", "4")] == "/Amp/U10_B"
        assert _net_map(result) == _net_map(
            {
                "nets": {
                    net["name"]: [
                        {"component": node["ref"], "pin": node["pin"]} for node in net["nodes"]
                    ]
                    for net in payload["nets"]
                }
            }
        )

    def test_split_units_missing_export_metadata_falls_back_to_first_page(
        self, tmp_path, monkeypatch
    ):
        fx = build_sync_hierarchy_fixture(tmp_path, split_u10=True)
        payload = _fake_export(fx, monkeypatch)
        del payload["component_info"]["U10"]

        result = extract_hierarchy_netlist(fx["root_path"])

        assert "error" not in result
        u10 = result["components"]["U10"]
        assert set(u10["units"]) == {"1", "2"}
        assert u10["sheet_file"] == "root.kicad_sch"
        assert u10["sheet_name"] == "Root"
        assert u10["sheet_path"] == "/"
        assert u10["units"]["2"]["sheet_file"] == "amp.kicad_sch"
        assert u10["units"]["2"]["sheet_path"] == f"/{fx['sheet2_uuid']}/"
        assert u10["units"]["2"]["sheet_name"] == "Amp"

    def test_split_units_overlapping_or_mismatched_identity_still_duplicate(
        self, tmp_path, monkeypatch
    ):
        cases = {
            "overlap": ("(unit 2)", "(unit 1)"),
            "footprint": ("TestLib:DualR_Unit", "OtherLib:Other"),
        }
        for case, (old, new) in cases.items():
            root = tmp_path / case
            fx = build_sync_hierarchy_fixture(root, split_u10=True)
            _fake_export(fx, monkeypatch)
            amp = Path(fx["child2_path"])
            text = amp.read_text(encoding="utf-8")
            assert old in text
            amp.write_text(text.replace(old, new), encoding="utf-8")

            result = extract_hierarchy_netlist(fx["root_path"])

            assert "duplicate component reference: U10" in result["error"], result
            assert result["components"] == {}
            assert result["nets"] == {}

    def test_root_local_extract_netlist_view_is_unchanged(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path)
        _fake_export(fx, monkeypatch)

        root_netlist = extract_netlist(fx["root_path"])

        assert "error" not in root_netlist
        root_refs = set(root_netlist["components"])
        assert {"R1", "R2", "R3", "C1", "U10"} <= root_refs
        for ref in ("R10", "R20", "R30"):
            assert ref not in root_refs
        root_map = _net_map(root_netlist)
        assert root_map[("R1", "1")] == "/SIG"
        assert ("R16", "1") not in root_map
        assert "/Power/LOCAL" not in root_netlist["nets"]
        assert "/Amp/LOCAL" not in root_netlist["nets"]

    def test_absolute_sheetfile_normalized_or_cleared(self, tmp_path, monkeypatch):
        fx = build_sync_hierarchy_fixture(tmp_path)
        payload = _fake_export(fx, monkeypatch)
        root_dir = Path(fx["root_path"]).parent
        payload["component_info"]["R10"]["sheet_file"] = str(root_dir / "power.kicad_sch")
        outside = os.path.abspath(str(root_dir / ".." / "outside.kicad_sch"))
        payload["component_info"]["R11"]["sheet_file"] = outside

        result = extract_hierarchy_netlist(fx["root_path"])

        assert "error" not in result
        assert result["components"]["R10"]["sheet_file"] == "power.kicad_sch"
        assert result["components"]["R11"]["sheet_file"] == ""
        serialized = json.dumps(result)
        assert outside not in serialized
        assert str(tmp_path) not in serialized

    def test_missing_cycle_and_duplicate_ref_errors(self, tmp_path, monkeypatch):
        cases = ("missing", "cycle", "duplicate")
        for case in cases:
            root = tmp_path / case
            fx = build_sync_hierarchy_fixture(root)
            _fake_export(fx, monkeypatch)
            if case == "missing":
                Path(fx["child1_path"]).unlink()
                expected = "sheet file not found: power.kicad_sch"
            elif case == "cycle":
                root_path = Path(fx["root_path"])
                text = root_path.read_text(encoding="utf-8")
                assert '"power.kicad_sch"' in text
                root_path.write_text(
                    text.replace('"power.kicad_sch"', '"root.kicad_sch"', 1),
                    encoding="utf-8",
                )
                expected = "cyclic or repeated sheet reference"
            else:
                amp = Path(fx["child2_path"])
                text = amp.read_text(encoding="utf-8")
                assert '"R20"' in text
                amp.write_text(text.replace('"R20"', '"R10"'), encoding="utf-8")
                expected = "duplicate component reference"

            result = extract_hierarchy_netlist(fx["root_path"])
            assert expected in result["error"], result
            assert result["components"] == {}
            assert result["nets"] == {}

    def test_repeated_sibling_sheet_instances_each_become_a_page(self, tmp_path, monkeypatch):
        fx = build_repeated_sheet_fixture(tmp_path)
        payload = fake_repeated_export_payload(fx)
        monkeypatch.setattr(netlist_parser, "export_kicad_netlist", lambda _path: payload)
        clear_netlist_cache()

        pages, errors = _collect_hierarchy_pages(fx["root_path"])

        assert errors == []
        assert [page["sheet_path"] for page in pages] == [
            "/",
            fx["expected_sheet_links"]["R101"]["path"],
            fx["expected_sheet_links"]["R201"]["path"],
        ]
        assert [page["sheet_name"] for page in pages] == ["Root", "BankA", "BankB"]
        assert pages[1]["file"] == pages[2]["file"] == fx["shared_path"]
        assert pages[1]["sheet_path"] != pages[2]["sheet_path"]

        result = extract_hierarchy_netlist(fx["root_path"])

        assert "error" not in result, result
        assert result["sheets"] == [
            {"sheet_path": "/", "sheet_file": "root.kicad_sch", "sheet_name": "Root"},
            {
                "sheet_path": fx["expected_sheet_links"]["R101"]["path"],
                "sheet_file": "shared.kicad_sch",
                "sheet_name": "BankA",
            },
            {
                "sheet_path": fx["expected_sheet_links"]["R201"]["path"],
                "sheet_file": "shared.kicad_sch",
                "sheet_name": "BankB",
            },
        ]
        for ref in ("R101", "R201"):
            comp = result["components"][ref]
            link = fx["expected_sheet_links"][ref]
            assert comp["sheet_path"] == link["path"]
            assert comp["sheet_name"] == link["Sheetname"]
            assert comp["sheet_file"] == link["Sheetfile"]
            assert comp["footprint"] == fx["footprints"][ref]
            assert comp["units"]["1"]["sheet_path"] == link["path"]
            assert comp["units"]["1"]["sheet_name"] == link["Sheetname"]
            assert comp["units"]["1"]["sheet_file"] == link["Sheetfile"]
        # Both instances come from the same child file, so their symbol geometry
        # matches while their references and sheet metadata are per instance.
        assert (
            result["components"]["R101"]["units"]["1"]["position"]
            == result["components"]["R201"]["units"]["1"]["position"]
        )
        net_map = _net_map(result)
        assert net_map[("R101", "1")] == "/BankA/LOCAL"
        assert net_map[("R201", "1")] == "/BankB/LOCAL"
        assert net_map[("R101", "2")] == net_map[("R201", "2")] == "GND"

    def test_ancestor_cycle_still_rejected(self, tmp_path, monkeypatch):
        fx = build_repeated_sheet_fixture(tmp_path, cycle=True)
        payload = fake_repeated_export_payload(fx)
        monkeypatch.setattr(netlist_parser, "export_kicad_netlist", lambda _path: payload)
        clear_netlist_cache()

        pages, errors = _collect_hierarchy_pages(fx["root_path"])

        assert any(
            "cyclic or repeated sheet reference: root.kicad_sch" in error for error in errors
        ), errors
        assert [page["sheet_name"] for page in pages] == ["Root", "BankA", "BankB"]

        result = extract_hierarchy_netlist(fx["root_path"])

        assert "cyclic or repeated sheet reference: root.kicad_sch" in result["error"]
        assert result["components"] == {}
        assert result["nets"] == {}


class TestRepeatedSheetInstances:
    def test_walker_collects_one_page_per_sheet_instance(self):
        pages, errors = _collect_hierarchy_pages(str(FIXTURES / "repeated_root.kicad_sch"))

        assert errors == []
        assert [(page["sheet_path"], page["sheet_name"], page["sheet_file"]) for page in pages] == [
            ("/", "Root", "repeated_root.kicad_sch"),
            (f"/{REPEATED_BRANCH_A}/", "BranchA", "repeated_sub.kicad_sch"),
            (
                f"/{REPEATED_BRANCH_A}/{REPEATED_NESTED}/",
                "Leaf",
                "repeated_leaf.kicad_sch",
            ),
            (f"/{REPEATED_BRANCH_B}/", "BranchB", "repeated_sub.kicad_sch"),
            (
                f"/{REPEATED_BRANCH_B}/{REPEATED_NESTED}/",
                "Leaf",
                "repeated_leaf.kicad_sch",
            ),
        ]
        sub_pages = [page for page in pages if page["sheet_file"] == "repeated_sub.kicad_sch"]
        assert len(sub_pages) == 2
        assert len({page["sheet_path"] for page in sub_pages}) == 2
        assert len({page["file"] for page in sub_pages}) == 1
        leaf_pages = [page for page in pages if page["sheet_file"] == "repeated_leaf.kicad_sch"]
        assert len(leaf_pages) == 2
        assert len({page["sheet_path"] for page in leaf_pages}) == 2

    def test_extract_resolves_per_instance_references_and_nets(self, monkeypatch):
        payload = _repeated_export_payload()
        monkeypatch.setattr(netlist_parser, "export_kicad_netlist", lambda _path: payload)

        result = extract_hierarchy_netlist(str(FIXTURES / "repeated_root.kicad_sch"))

        assert "error" not in result, result
        assert result["component_count"] == len(result["components"])
        assert result["net_count"] == len(result["nets"])
        for ref, link in REPEATED_LINKS.items():
            comp = result["components"][ref]
            assert comp["sheet_name"] == link["Sheetname"]
            assert comp["sheet_file"] == link["Sheetfile"]
            assert comp["sheet_path"] == link["path"]
            for unit in comp["units"].values():
                assert unit["sheet_path"] == link["path"]
                assert unit["sheet_file"] == link["Sheetfile"]
                assert unit["sheet_name"] == link["Sheetname"]
        real_refs = {
            ref for ref, comp in result["components"].items() if comp.get("type") != "sheet"
        }
        assert real_refs == set(REPEATED_LINKS)
        assert set(result["nets"]) == {
            "/BranchA/Leaf",
            "/BranchA/LOCAL",
            "/BranchB/Leaf",
            "/BranchB/LOCAL",
            "GND",
        }
        net_map = _net_map(result)
        assert net_map[("R101", "1")] == "/BranchA/LOCAL"
        assert net_map[("R201", "1")] == "/BranchB/LOCAL"
        assert net_map[("R301", "1")] == "/BranchA/Leaf"
        assert net_map[("R401", "1")] == "/BranchB/Leaf"
        assert len(result["nets"]["GND"]) == 5
        assert result["sheets"] == [
            {"sheet_path": "/", "sheet_file": "repeated_root.kicad_sch", "sheet_name": "Root"},
            {
                "sheet_path": f"/{REPEATED_BRANCH_A}/",
                "sheet_file": "repeated_sub.kicad_sch",
                "sheet_name": "BranchA",
            },
            {
                "sheet_path": f"/{REPEATED_BRANCH_A}/{REPEATED_NESTED}/",
                "sheet_file": "repeated_leaf.kicad_sch",
                "sheet_name": "Leaf",
            },
            {
                "sheet_path": f"/{REPEATED_BRANCH_B}/",
                "sheet_file": "repeated_sub.kicad_sch",
                "sheet_name": "BranchB",
            },
            {
                "sheet_path": f"/{REPEATED_BRANCH_B}/{REPEATED_NESTED}/",
                "sheet_file": "repeated_leaf.kicad_sch",
                "sheet_name": "Leaf",
            },
        ]

    def test_ancestor_cycle_is_still_rejected(self, tmp_path):
        for name in (
            "repeated_root.kicad_sch",
            "repeated_sub.kicad_sch",
            "repeated_leaf.kicad_sch",
        ):
            shutil.copy2(FIXTURES / name, tmp_path / name)
        sub = tmp_path / "repeated_sub.kicad_sch"
        text = sub.read_text(encoding="utf-8")
        assert '"repeated_leaf.kicad_sch"' in text
        sub.write_text(
            text.replace('"repeated_leaf.kicad_sch"', '"repeated_root.kicad_sch"', 1),
            encoding="utf-8",
        )
        root = tmp_path / "repeated_root.kicad_sch"

        pages, errors = _collect_hierarchy_pages(str(root))

        assert len(pages) == 3
        assert len(errors) == 2
        assert all("cyclic" in error for error in errors)
        assert all("repeated_root.kicad_sch" in error for error in errors)
        result = extract_hierarchy_netlist(str(root))
        assert "cyclic or repeated sheet reference: repeated_root.kicad_sch" in result["error"]
        assert result["components"] == {}
        assert result["nets"] == {}

    def test_sheet_symbol_without_uuid_is_still_rejected(self, tmp_path):
        for name in (
            "repeated_root.kicad_sch",
            "repeated_sub.kicad_sch",
            "repeated_leaf.kicad_sch",
        ):
            shutil.copy2(FIXTURES / name, tmp_path / name)
        root = tmp_path / "repeated_root.kicad_sch"
        text = root.read_text(encoding="utf-8")
        sheet_uuid = "30000000-0000-4000-8000-000000000001"
        assert f'(uuid "{sheet_uuid}")' in text
        root.write_text(
            text.replace(f'(uuid "{sheet_uuid}")', '(uuid "")', 1),
            encoding="utf-8",
        )

        result = extract_hierarchy_netlist(str(root))

        assert "has no uuid" in result["error"]
        assert result["components"] == {}


@pytest.mark.requires_kicad
@pytest.mark.skipif(CLI is None, reason="kicad-cli not installed")
class TestExtractHierarchyRealCli:
    def test_matches_raw_kicad_cli_export(self, tmp_path):
        fx = build_sync_hierarchy_fixture(tmp_path)
        clear_netlist_cache()

        result = extract_hierarchy_netlist(fx["root_path"])

        assert "error" not in result, result
        for ref in fx["real_refs"]:
            comp = result["components"][ref]
            assert comp["sheet_file"] == fx["expected_sheet_links"][ref]["Sheetfile"]
            assert comp["sheet_name"] == fx["expected_sheet_links"][ref]["Sheetname"]
            assert comp["sheet_path"] == fx["expected_sheet_links"][ref]["path"]
        assert result["component_count"] == len(result["components"])
        assert result["net_count"] == len(result["nets"])

        raw_path = tmp_path / "raw.net"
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
        raw_map = {
            (node["ref"], node["pin"]): net["name"] for net in raw["nets"] for node in net["nodes"]
        }
        assert _net_map(result) == raw_map
        for ref in fx["real_refs"]:
            raw_meta = raw["component_info"][ref]
            comp = result["components"][ref]
            assert comp["sheet_path"] == raw_meta["sheet_path"]
            assert comp["sheet_file"] == raw_meta["sheet_file"]
            assert comp["sheet_name"] == raw_meta["sheet_name"]
        assert _net_map(result)[("R14", "1")] == "/Power/LOCAL"
        assert _net_map(result)[("R20", "1")] == "/Amp/LOCAL"
        assert _net_map(result)[("R1", "1")] == "/SIG"
        assert _net_map(result)[("R16", "1")] == "/SIG"
        assert _net_map(result)[("R2", "1")] == "GX"
        assert _net_map(result)[("R13", "1")] == "GX"
        assert _net_map(result)[("U10", "1")] == "GX"
        assert _net_map(result)[("U10", "2")] == "/U10_A"
        assert _net_map(result)[("U10", "3")] == "CROSS"
        assert _net_map(result)[("U10", "4")] == "/U10_B"

    def test_repeated_sheet_instances_match_raw_cli_export(self, tmp_path):
        root_path = FIXTURES / "repeated_root.kicad_sch"
        clear_netlist_cache()

        result = extract_hierarchy_netlist(str(root_path))

        assert "error" not in result, result
        raw_path = tmp_path / "repeated_raw.net"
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
                str(root_path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        raw = parse_kicadsexpr_netlist(raw_path.read_text(encoding="utf-8"))
        assert set(raw["components"]) == set(REPEATED_LINKS)
        for ref in raw["components"]:
            comp = result["components"][ref]
            raw_meta = raw["component_info"][ref]
            assert comp["sheet_path"] == raw_meta["sheet_path"]
            assert comp["sheet_file"] == raw_meta["sheet_file"]
            assert comp["sheet_name"] == raw_meta["sheet_name"]
        raw_map = {
            (node["ref"], node["pin"]): net["name"] for net in raw["nets"] for node in net["nodes"]
        }
        assert _net_map(result) == raw_map
        assert sorted(sheet["sheet_path"] for sheet in result["sheets"]) == sorted(
            sheet["sheet_path"] for sheet in raw["sheets"]
        )
        assert result["components"]["R101"]["sheet_path"] == f"/{REPEATED_BRANCH_A}/"
        assert result["components"]["R201"]["sheet_path"] == f"/{REPEATED_BRANCH_B}/"
        assert result["components"]["R301"]["sheet_path"] == (
            f"/{REPEATED_BRANCH_A}/{REPEATED_NESTED}/"
        )
        assert result["components"]["R401"]["sheet_path"] == (
            f"/{REPEATED_BRANCH_B}/{REPEATED_NESTED}/"
        )
