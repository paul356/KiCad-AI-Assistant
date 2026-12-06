"""Differential tests against a real ``kicad-cli`` installation.

These run only where KiCad is installed; CI has no KiCad and skips them.
They compare the tool's nets with a raw export produced independently by
the CLI in this test, not through the production parser.
"""

from pathlib import Path
import subprocess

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
