"""Differential tests against a real ``kicad-cli`` installation.

These run only where KiCad is installed; CI has no KiCad and skips them.
They compare the tool's nets with a raw export produced independently by
the CLI in this test, not through the production parser.
"""

from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import sexpdata

from kcaa.utils.kicad_cli import find_kicad_cli
from kcaa.utils.netlist_parser import clear_netlist_cache, extract_netlist

CLI = find_kicad_cli()
pytestmark = [
    pytest.mark.requires_kicad,
    pytest.mark.skipif(CLI is None, reason="kicad-cli not installed"),
]

FIXTURES = Path(__file__).parent / "fixtures"
RECORDED = FIXTURES / "recorded"


def _normalize_export(text: str) -> str:
    """Apply the same sanitisation used when recording the fixtures."""
    text = text.replace("\r\n", "\n")
    text = re.sub(
        r'\(source "[^"]*/([^"/]+\.kicad_sch)"\)',
        r'(source "tests/unit/utils/fixtures/\1")',
        text,
    )
    text = re.sub(
        r'\(value "[^"]*/([^"/]+\.kicad_sch)"\)',
        r'(value "tests/unit/utils/fixtures/\1")',
        text,
    )
    return re.sub(r'\(date "[^"]*"\)', '(date "recorded")', text)


def _child(node, name):
    if isinstance(node, list):
        for item in node:
            if isinstance(item, list) and item and str(item[0]) == name:
                return item
    return None


def _children(node, name):
    if not isinstance(node, list):
        return []
    return [item for item in node if isinstance(item, list) and item and str(item[0]) == name]


def _atom(node):
    if isinstance(node, list):
        return str(node[1]) if len(node) > 1 else ""
    return "" if node is None else str(node)


def _raw_export_nets(schematic: Path, output_dir: Path) -> dict:
    """Run the CLI directly and return ``{frozenset(pins): name}``."""
    output = output_dir / "raw.net"
    subprocess.run(  # nosec B603 -- fixed argv built in the test
        [
            CLI,
            "sch",
            "export",
            "netlist",
            "--format",
            "kicadsexpr",
            "-o",
            str(output),
            str(schematic),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    tree = sexpdata.loads(output.read_text(encoding="utf-8"))
    nets_block = _child(tree, "nets")
    assert nets_block is not None
    result = {}
    for net in _children(nets_block, "net"):
        name = _atom(_child(net, "name"))
        members = frozenset(
            (_atom(_child(node, "ref")), _atom(_child(node, "pin")))
            for node in _children(net, "node")
        )
        result[members] = name
    return result


def _tool_nets(schematic: Path) -> dict:
    netlist = extract_netlist(str(schematic))
    assert "error" not in netlist, netlist
    return {
        frozenset((p["component"], str(p["pin"])) for p in pins): name
        for name, pins in netlist["nets"].items()
    }


@pytest.mark.parametrize("fixture_name", ["multi_unit", "mid_wire"])
def test_membership_matches_raw_cli_export(fixture_name, tmp_path):
    schematic = FIXTURES / f"{fixture_name}.kicad_sch"
    clear_netlist_cache()

    tool_nets = _tool_nets(schematic)
    raw_nets = _raw_export_nets(schematic, tmp_path)

    assert tool_nets == raw_nets


def test_multi_unit_join_uses_ref_and_pin(tmp_path):
    schematic = FIXTURES / "multi_unit.kicad_sch"
    clear_netlist_cache()

    tool_nets = _tool_nets(schematic)

    assert tool_nets[frozenset({("R3", "1"), ("U1", "3")})] == "Net-(R3-Pad1)"
    assert tool_nets[frozenset({("R3", "2"), ("U1", "4")})] == "Net-(R3-Pad2)"


@pytest.mark.parametrize("name", sorted(path.stem for path in RECORDED.glob("*.net")))
def test_recorded_payload_matches_fresh_export(name, tmp_path):
    """A fixture edit must come with a re-recorded payload."""
    schematic = FIXTURES / f"{name}.kicad_sch"
    output = tmp_path / "fresh.net"
    subprocess.run(  # nosec B603 -- fixed argv built in the test
        [
            CLI,
            "sch",
            "export",
            "netlist",
            "--format",
            "kicadsexpr",
            "-o",
            str(output),
            str(schematic),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )

    fresh = _normalize_export(output.read_text(encoding="utf-8"))
    recorded = _normalize_export((RECORDED / f"{name}.net").read_text(encoding="utf-8"))
    assert fresh == recorded


@pytest.mark.parametrize("property_name", ["Sheetfile", "Sheet file"])
def test_hierarchical_subsheet_edit_invalidates_cache(tmp_path, property_name):
    """Editing a sub-sheet must not keep serving the root's cached netlist.

    Both the plugin's ``Sheetfile`` spelling and the legacy ``Sheet file``
    spelling must be part of the cache fingerprint.
    """
    project = tmp_path / "hier"
    shutil.copytree(FIXTURES / "hierarchical", project)
    root = project / "root.kicad_sch"
    sub = project / "sub.kicad_sch"
    if property_name != "Sheetfile":
        root_text = root.read_text(encoding="utf-8")
        assert '"Sheetfile"' in root_text
        root.write_text(root_text.replace('"Sheetfile"', f'"{property_name}"', 1), encoding="utf-8")
    original_sub = sub.read_text(encoding="utf-8")
    clear_netlist_cache()

    first = extract_netlist(str(root))
    assert "error" not in first, first
    assert first["nets"]["/Sub/A"] == [{"component": "R1", "pin": "1"}]
    assert first["nets"]["/Sub/B"] == [{"component": "R2", "pin": "2"}]

    # Join the two hierarchical labels inside the sub-sheet; the root file is
    # byte-identical and only the sub-sheet's mtime/size/inode change.
    wire = (
        "(wire (pts (xy 50 50) (xy 50 60)) (stroke (width 0) (type default)) "
        '(uuid "ee000001-1111-1111-1111-111111111111"))\n  '
    )
    sub.write_text(original_sub.replace("(sheet_instances", wire + "(sheet_instances", 1))

    second = extract_netlist(str(root))
    assert "error" not in second, second
    assert "/Sub/B" not in second["nets"]
    assert {(p["component"], p["pin"]) for p in second["nets"]["/Sub/A"]} == {
        ("R1", "1"),
        ("R2", "2"),
    }

    # Restoring the sub-sheet must bring the split nets back without clearing
    # the cache manually.
    sub.write_text(original_sub, encoding="utf-8")
    third = extract_netlist(str(root))
    assert "error" not in third, third
    assert third["nets"]["/Sub/A"] == [{"component": "R1", "pin": "1"}]
    assert third["nets"]["/Sub/B"] == [{"component": "R2", "pin": "2"}]


def test_hierarchical_backslash_subsheet_edit_invalidates_cache(tmp_path):
    """KiCad resolves ``a\\b.kicad_sch`` as ``a/b.kicad_sch``; cache it too."""
    project = tmp_path / "hier"
    shutil.copytree(FIXTURES / "hierarchical", project)
    root = project / "root.kicad_sch"
    sub = project / "a" / "b.kicad_sch"
    sub.parent.mkdir()
    (project / "sub.kicad_sch").rename(sub)

    root_text = root.read_text(encoding="utf-8")
    assert '"sub.kicad_sch"' in root_text
    root.write_text(root_text.replace('"sub.kicad_sch"', '"a\\\\b.kicad_sch"', 1), encoding="utf-8")
    original_sub = sub.read_text(encoding="utf-8")
    clear_netlist_cache()

    first = extract_netlist(str(root))
    assert "error" not in first, first
    assert first["nets"]["/Sub/A"] == [{"component": "R1", "pin": "1"}]
    assert first["nets"]["/Sub/B"] == [{"component": "R2", "pin": "2"}]

    wire = (
        "(wire (pts (xy 50 50) (xy 50 60)) (stroke (width 0) (type default)) "
        '(uuid "ee000001-1111-1111-1111-111111111111"))\n  '
    )
    sub.write_text(original_sub.replace("(sheet_instances", wire + "(sheet_instances", 1))

    second = extract_netlist(str(root))
    assert "error" not in second, second
    assert "/Sub/B" not in second["nets"]
    assert {(p["component"], p["pin"]) for p in second["nets"]["/Sub/A"]} == {
        ("R1", "1"),
        ("R2", "2"),
    }

    sub.write_text(original_sub, encoding="utf-8")
    third = extract_netlist(str(root))
    assert "error" not in third, third
    assert third["nets"]["/Sub/A"] == [{"component": "R1", "pin": "1"}]
    assert third["nets"]["/Sub/B"] == [{"component": "R2", "pin": "2"}]


@pytest.mark.parametrize(
    ("sub_relative", "encoded"),
    [
        ("new\nline.kicad_sch", "new\\nline.kicad_sch"),
        ("car\rreturn.kicad_sch", "car\\rreturn.kicad_sch"),
    ],
    ids=["newline", "carriage_return"],
)
@pytest.mark.skipif(sys.platform == "win32", reason="LF/CR in filenames are illegal on Windows")
def test_hierarchical_escaped_newline_subsheet_edit_invalidates_cache(
    tmp_path, sub_relative, encoded
):
    """KiCad loads sub-sheet names containing LF/CR; cache them too."""
    project = tmp_path / "hier"
    shutil.copytree(FIXTURES / "hierarchical", project)
    root = project / "root.kicad_sch"
    sub = project / sub_relative
    (project / "sub.kicad_sch").rename(sub)

    root_text = root.read_text(encoding="utf-8")
    assert '"sub.kicad_sch"' in root_text
    root.write_text(root_text.replace('"sub.kicad_sch"', f'"{encoded}"', 1), encoding="utf-8")
    original_sub = sub.read_text(encoding="utf-8")
    clear_netlist_cache()

    first = extract_netlist(str(root))
    assert "error" not in first, first
    assert first["nets"]["/Sub/A"] == [{"component": "R1", "pin": "1"}]
    assert first["nets"]["/Sub/B"] == [{"component": "R2", "pin": "2"}]

    wire = (
        "(wire (pts (xy 50 50) (xy 50 60)) (stroke (width 0) (type default)) "
        '(uuid "ee000001-1111-1111-1111-111111111111"))\n  '
    )
    sub.write_text(original_sub.replace("(sheet_instances", wire + "(sheet_instances", 1))

    second = extract_netlist(str(root))
    assert "error" not in second, second
    assert "/Sub/B" not in second["nets"]
    assert {(p["component"], p["pin"]) for p in second["nets"]["/Sub/A"]} == {
        ("R1", "1"),
        ("R2", "2"),
    }

    sub.write_text(original_sub, encoding="utf-8")
    third = extract_netlist(str(root))
    assert "error" not in third, third
    assert third["nets"]["/Sub/A"] == [{"component": "R1", "pin": "1"}]
    assert third["nets"]["/Sub/B"] == [{"component": "R2", "pin": "2"}]
