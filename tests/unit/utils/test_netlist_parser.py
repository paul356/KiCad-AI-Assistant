"""
Tests for SchematicParser / netlist_parser pin-angle extraction.
"""

import os
import re
from types import SimpleNamespace

import pytest

from kcaa.utils import netlist_parser
from kcaa.utils.netlist_parser import (
    SchematicParser,
    analyze_netlist,
    clear_netlist_cache,
    extract_netlist,
    iter_component_pins,
)

# Every extraction below installs its own fake CLI + recorded payload.
pytestmark = pytest.mark.real_netlist_export

# Fixture shared with the tools tests - contains R1…R7 and C1.
FIXTURE = os.path.join(
    os.path.dirname(__file__),
    "..",
    "tools",
    "fixtures",
    "tools_test.kicad_sch",
)


def _all_pins(parsed: dict) -> list:
    """Return a flat list of every pin dict across all components."""
    pins = []
    for comp in parsed["components"].values():
        for unit in (comp.get("units") or {}).values():
            pins.extend(unit.get("pins", []))
    return pins


def _pins_of(comp: dict) -> list:
    """Pins of a component's unit 1 (fixture components are single-unit)."""
    return comp["units"]["1"].get("pins", [])


FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
RECORDED_DIR = os.path.join(FIXTURES_DIR, "recorded")

PIN_TOUCH_FIXTURE = os.path.join(FIXTURES_DIR, "pin_touch.kicad_sch")
POWER_TOUCH_FIXTURE = os.path.join(FIXTURES_DIR, "power_touch.kicad_sch")
MID_WIRE_FIXTURE = os.path.join(FIXTURES_DIR, "mid_wire.kicad_sch")
MULTI_UNIT_FIXTURE = os.path.join(FIXTURES_DIR, "multi_unit.kicad_sch")
WIRE_THREE_ENDS_FIXTURE = os.path.join(FIXTURES_DIR, "wire_three_ends.kicad_sch")
WIRE_FOUR_ENDS_FIXTURE = os.path.join(FIXTURES_DIR, "wire_four_ends.kicad_sch")
SINGLE_PIN_FIXTURE = os.path.join(FIXTURES_DIR, "single_pin_symbol.kicad_sch")
JUNCTION_T_FIXTURE = os.path.join(FIXTURES_DIR, "junction_t.kicad_sch")
JUNCTION_CROSS_FIXTURE = os.path.join(FIXTURES_DIR, "junction_cross.kicad_sch")
JUNCTION_SINGLE_WIRE_FIXTURE = os.path.join(FIXTURES_DIR, "junction_single_wire.kicad_sch")
JUNCTION_FOUR_WAY_FIXTURE = os.path.join(FIXTURES_DIR, "junction_four_way.kicad_sch")
JUNCTION_THREE_MID_FIXTURE = os.path.join(FIXTURES_DIR, "junction_three_mid.kicad_sch")
JUNCTION_ON_BUS_FIXTURE = os.path.join(FIXTURES_DIR, "junction_on_bus.kicad_sch")
JUNCTION_COLLINEAR_FIXTURE = os.path.join(FIXTURES_DIR, "junction_collinear.kicad_sch")


def _extract_with_recording(fixture: str, recording: str, monkeypatch) -> dict:
    """Run ``extract_netlist`` with a recorded ``kicad-cli`` payload.

    The fake CLI writes the recorded ``kicadsexpr`` export to whichever
    ``-o`` path the production code chose, so argv construction is exercised
    too (the recorded payload is the only thing stubbed).
    """
    with open(os.path.join(RECORDED_DIR, recording), encoding="utf-8") as handle:
        payload = handle.read()

    def fake_run(cmd, **kwargs):
        output_index = cmd.index("-o") + 1
        with open(cmd[output_index], "w", encoding="utf-8") as output:
            output.write(payload)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(netlist_parser, "find_kicad_cli", lambda: "/fake/bin/kicad-cli")
    monkeypatch.setattr(netlist_parser.subprocess, "run", fake_run)
    clear_netlist_cache()
    return extract_netlist(fixture)


# ``(junction (at x y) …)`` elements are single-line in these fixtures.
_JUNCTION_ELEMENT = re.compile(r"\(junction\b[^()]*(?:\([^()]*\)[^()]*)*\)")


def _write_without_junctions(fixture: str, tmp_path) -> str:
    """Write a copy of *fixture* with every junction element removed."""
    with open(fixture, encoding="utf-8") as handle:
        text = handle.read()
    stripped = _JUNCTION_ELEMENT.sub("", text)
    assert stripped != text, f"{fixture} has no junction element to remove"
    path = tmp_path / (os.path.splitext(os.path.basename(fixture))[0] + "_nodot.kicad_sch")
    path.write_text(stripped, encoding="utf-8")
    return str(path)


def _geometry_point_to_net(fixture: str) -> dict:
    """Run the geometry pass with one synthetic KiCad net per pin.

    This isolates ``_build_point_to_net`` (the union-find behind
    ``include_wire_topology``) from KiCad's membership: every pin gets its
    own net, so a coordinate group's name identifies the first pin that
    landed in it.
    """
    parser = SchematicParser(fixture)
    parser.parse()
    nets: dict[str, list[dict[str, str]]] = {}
    for ref, comp in parser.component_info.items():
        if ref.startswith("#"):
            continue
        for _unit, pin in iter_component_pins(comp):
            number = str(pin.get("num", pin.get("number", "")))
            if number:
                nets.setdefault(f"net-{ref}-{number}", []).append({"component": ref, "pin": number})
    parser.apply_nets(nets)
    return parser.to_dict()


def _point_name(parsed: dict, x: float, y: float) -> str:
    return parsed["point_to_net"][(round(x, 4), round(y, 4))]


def _net_of(parsed: dict) -> dict[tuple[str, str], str]:
    """Map ``(component, pin)`` to the net name carrying it."""
    return {
        (p["component"], str(p["pin"])): net for net, pins in parsed["nets"].items() for p in pins
    }


def _pins_in(parsed: dict, net: str) -> set[tuple[str, str]]:
    """Return the ``(component, pin)`` members of *net*."""
    return {(p["component"], str(p["pin"])) for p in parsed["nets"][net]}


@pytest.fixture(scope="module")
def parsed():
    """Parse the fixture schematic once for the whole module."""
    return SchematicParser(FIXTURE).parse()


class TestPinTouchConnectivity:
    """Pin tips touching directly (no wire) form a connection.

    KiCad's connection model places a connection point at every pin tip;
    two pins whose world positions coincide share that point and are on the
    same net without any wire. The fixture places R1 pin 2 at (100, 102.54)
    exactly on top of R2 pin 1, with no wire between them.
    """

    def test_touching_pins_share_a_world_position(self):
        """Fixture sanity: the two pins really do occupy the same coordinate,
        otherwise the connectivity assertion below would be vacuous."""
        parsed = SchematicParser(PIN_TOUCH_FIXTURE).parse()
        by_ref = {}
        for ref in ("R1", "R2"):
            for unit in parsed["components"][ref]["units"].values():
                for pin in unit["pins"]:
                    by_ref[(ref, str(pin["num"]))] = (float(pin["x"]), float(pin["y"]))
        assert by_ref[("R1", "2")] == by_ref[("R2", "1")] == (100.0, 102.54)

    def test_touching_pins_land_in_the_same_kicad_net(self, monkeypatch):
        parsed = _extract_with_recording(PIN_TOUCH_FIXTURE, "pin_touch.net", monkeypatch)
        net_of = _net_of(parsed)
        assert net_of[("R1", "2")] == net_of[("R2", "1")] == "Net-(R1-Pad2)"
        assert _pins_in(parsed, "Net-(R1-Pad2)") == {("R1", "2"), ("R2", "1")}

    def test_non_touching_pins_stay_separate(self, monkeypatch):
        parsed = _extract_with_recording(PIN_TOUCH_FIXTURE, "pin_touch.net", monkeypatch)
        net_of = _net_of(parsed)
        assert net_of[("R1", "1")] == "unconnected-(R1-Pad1)"
        assert net_of[("R2", "2")] == "unconnected-(R2-Pad2)"
        assert _pins_in(parsed, "unconnected-(R1-Pad1)") == {("R1", "1")}
        assert _pins_in(parsed, "unconnected-(R2-Pad2)") == {("R2", "2")}


class TestPowerSymbolConnectivity:
    """Power-symbol geometry is still reported; net names come from KiCad.

    The fixture adds two ``power:PGND`` symbols at the touch point and at
    R1 pin 1.  KiCad's export is the authority on what those symbols join;
    the recorded payload shows only the coincident pin pair as a net.
    """

    def test_power_symbols_are_collected(self):
        parsed = SchematicParser(POWER_TOUCH_FIXTURE).parse()
        ps = parsed["power_symbols"]
        assert [p["type"] for p in ps] == ["PGND", "PGND"]
        positions = {(p["position"]["x"], p["position"]["y"]) for p in ps}
        assert positions == {(100.0, 102.54), (100.0, 97.46)}

    def test_valid_power_symbol_names_the_net_for_every_touching_pin(self, monkeypatch):
        """A resolvable power symbol puts its value on the pins it joins.

        Both PGND placements resolve (``lib_symbols`` and ``lib_id`` agree),
        so KiCad names the whole coincident group ``PGND``.
        """
        parsed = _extract_with_recording(POWER_TOUCH_FIXTURE, "power_touch.net", monkeypatch)
        net_of = _net_of(parsed)
        assert net_of[("R1", "1")] == net_of[("R1", "2")] == net_of[("R2", "1")] == "PGND"
        assert _pins_in(parsed, "PGND") == {("R1", "1"), ("R1", "2"), ("R2", "1")}

    def test_power_net_count_comes_from_kicad(self, monkeypatch):
        parsed = _extract_with_recording(POWER_TOUCH_FIXTURE, "power_touch.net", monkeypatch)
        assert parsed["net_count"] == 2
        assert set(parsed["nets"]) == {"PGND", "unconnected-(R2-Pad2)"}

    def test_unconnected_pin_keeps_kicads_name(self, monkeypatch):
        parsed = _extract_with_recording(POWER_TOUCH_FIXTURE, "power_touch.net", monkeypatch)
        assert parsed["nets"]["unconnected-(R2-Pad2)"] == [{"component": "R2", "pin": "2"}]


class TestMidWireAnchorConnectivity:
    """Mid-wire anchors and pins are reported exactly as KiCad groups them.

    Fixture geometry:

    - wire (100, 102.54) -> (100, 112.46) joining R1 pin 2 and R2 pin 1,
      with local label "MID" anchored at (100, 107.5) — its middle;
    - wire (150, 97.46) -> (150, 105.0) with R3 pin 2 at (150, 102.54)
      and R4 pin 1 at (150, 101.0) on the wire body, but no junction dot.

    KiCad requires a junction dot for a pin tip landing mid-segment, so the
    second group stays unconnected in the export.  The in-house geometric
    model used to merge it; membership is now KiCad's.
    """

    def test_fixture_label_is_mid_wire(self):
        parsed = SchematicParser(MID_WIRE_FIXTURE).parse()
        label = next(label for label in parsed["labels"] if label["text"] == "MID")
        y = label["position"]["y"]
        assert 102.54 < y < 112.46

    def test_mid_wire_label_names_the_whole_wire_net(self, monkeypatch):
        parsed = _extract_with_recording(MID_WIRE_FIXTURE, "mid_wire.net", monkeypatch)
        net_of = _net_of(parsed)
        assert net_of[("R1", "2")] == net_of[("R2", "1")] == "/MID"
        assert _pins_in(parsed, "/MID") == {("R1", "2"), ("R2", "1")}

    def test_label_anchor_resolves_in_point_to_net(self, monkeypatch):
        parsed = _extract_with_recording(MID_WIRE_FIXTURE, "mid_wire.net", monkeypatch)
        assert parsed["point_to_net"][(100.0, 107.5)] == "/MID"
        assert parsed["point_to_net"][(100.0, 102.54)] == "/MID"

    def test_pin_tips_mid_wire_without_junction_are_unconnected(self, monkeypatch):
        """No junction dot at the pin tips: KiCad leaves them unconnected."""
        parsed = _extract_with_recording(MID_WIRE_FIXTURE, "mid_wire.net", monkeypatch)
        net_of = _net_of(parsed)
        assert net_of[("R3", "1")] == "unconnected-(R3-Pad1)"
        assert net_of[("R3", "2")] == "unconnected-(R3-Pad2)"
        assert net_of[("R4", "1")] == "unconnected-(R4-Pad1)"

    def test_pin_off_wire_stays_unconnected(self, monkeypatch):
        parsed = _extract_with_recording(MID_WIRE_FIXTURE, "mid_wire.net", monkeypatch)
        assert parsed["nets"]["unconnected-(R4-Pad2)"] == [{"component": "R4", "pin": "2"}]


class TestWireEndpointConnectivity:
    """Coincident wire endpoints connect with no junction dot."""

    def test_three_wire_ends_are_one_net(self, monkeypatch):
        parsed = _extract_with_recording(
            WIRE_THREE_ENDS_FIXTURE, "wire_three_ends.net", monkeypatch
        )
        assert parsed["junctions"] == []
        net_of = _net_of(parsed)
        net = net_of[("R1", "1")]
        assert net_of[("R2", "2")] == net == net_of[("R3", "1")]
        assert _pins_in(parsed, net) == {("R1", "1"), ("R2", "2"), ("R3", "1")}

    def test_four_wire_ends_are_one_net(self, monkeypatch):
        parsed = _extract_with_recording(WIRE_FOUR_ENDS_FIXTURE, "wire_four_ends.net", monkeypatch)
        assert parsed["junctions"] == []
        net_of = _net_of(parsed)
        net = net_of[("R1", "1")]
        assert net_of[("R2", "2")] == net == net_of[("R3", "1")] == net_of[("R4", "1")]
        assert _pins_in(parsed, net) == {
            ("R1", "1"),
            ("R2", "2"),
            ("R3", "1"),
            ("R4", "1"),
        }


class TestSinglePinSymbolConnectivity:
    """Regression for #251: a single-pin symbol keeps its pin and KiCad net.

    ``MGT1`` (``Mechanical:MountingHole_Pad``) has one pin at (100, 100)
    wired to a ``POWER`` label.  skip's single-pin degradation used to drop
    the pin entirely, leaving the component with zero connections.
    """

    def test_component_lists_its_single_pin(self, monkeypatch):
        netlist = _extract_with_recording(SINGLE_PIN_FIXTURE, "single_pin_symbol.net", monkeypatch)
        pins = netlist["components"]["MGT1"]["units"]["1"]["pins"]
        assert [(p["num"], float(p["x"]), float(p["y"])) for p in pins] == [("1", 100.0, 100.0)]
        assert pins[0]["name"] == "~"  # unnamed-pin marker, per the tool contract
        assert pins[0]["direction"] == "left"

    def test_pin_lands_on_the_labelled_net(self, monkeypatch):
        netlist = _extract_with_recording(SINGLE_PIN_FIXTURE, "single_pin_symbol.net", monkeypatch)
        assert netlist["nets"]["/POWER"] == [{"component": "MGT1", "pin": "1"}]


class TestJunctionConnectivity:
    """Junction dots and wire crossings are KiCad's rules now.

    These tests assert the recorded export, not an in-house union-find.
    Fixtures whose CLI export fails to load are not covered here.
    """

    def test_t_junction_with_dot_joins_trunk_and_branch(self, monkeypatch):
        parsed = _extract_with_recording(JUNCTION_T_FIXTURE, "junction_t.net", monkeypatch)
        net_of = _net_of(parsed)
        assert net_of[("R1", "1")] == net_of[("R2", "2")] == net_of[("R3", "2")]
        assert _pins_in(parsed, net_of[("R1", "1")]) == {
            ("R1", "1"),
            ("R2", "2"),
            ("R3", "2"),
        }

    def test_crossing_wires_with_dot_are_one_net(self, monkeypatch):
        parsed = _extract_with_recording(JUNCTION_CROSS_FIXTURE, "junction_cross.net", monkeypatch)
        net_of = _net_of(parsed)
        net = net_of[("R1", "2")]
        assert net_of[("R2", "2")] == net == net_of[("R3", "2")] == net_of[("R4", "1")]
        assert _pins_in(parsed, net) == {("R1", "2"), ("R2", "2"), ("R3", "2"), ("R4", "1")}
        assert parsed["point_to_net"][(120.0, 100.0)] == net

    def test_dot_on_a_single_wire_changes_no_net(self, monkeypatch):
        parsed = _extract_with_recording(
            JUNCTION_SINGLE_WIRE_FIXTURE, "junction_single_wire.net", monkeypatch
        )
        net_of = _net_of(parsed)
        assert parsed["point_to_net"][(110.0, 100.0)] == net_of[("R1", "1")]
        assert _pins_in(parsed, net_of[("R1", "1")]) == {("R1", "1"), ("R2", "2")}

    def test_collinear_endpoint_wires_stay_connected(self, monkeypatch):
        parsed = _extract_with_recording(
            JUNCTION_COLLINEAR_FIXTURE, "junction_collinear.net", monkeypatch
        )
        net_of = _net_of(parsed)
        assert net_of[("R1", "1")] == net_of[("R2", "2")]
        assert _pins_in(parsed, net_of[("R1", "1")]) == {("R1", "1"), ("R2", "2")}

    def test_dot_on_a_bus_merges_nothing(self, monkeypatch):
        parsed = _extract_with_recording(
            JUNCTION_ON_BUS_FIXTURE, "junction_on_bus.net", monkeypatch
        )
        assert parsed["buses"] and parsed["wires"] == []
        assert (120.0, 100.0) not in parsed["point_to_net"]
        net_of = _net_of(parsed)
        # The two pins share the fixture's wire; the bus dot adds nothing.
        assert net_of[("R1", "1")] == net_of[("R2", "2")]
        assert _pins_in(parsed, net_of[("R1", "1")]) == {("R1", "1"), ("R2", "2")}

    def test_four_way_junction_unions_every_wire_at_the_point(self):
        """Two crossing wires plus two diagonal stubs all meet under one dot.

        Membership is synthetic (one net per pin) so this exercises
        ``_build_point_to_net``'s union-find, which still names wire
        coordinates for ``include_wire_topology``.
        """
        parsed = _geometry_point_to_net(JUNCTION_FOUR_WAY_FIXTURE)
        names = {
            _point_name(parsed, 100.0, 100.0),  # R1.1
            _point_name(parsed, 140.0, 100.0),  # R2.2
            _point_name(parsed, 120.0, 80.0),  # R3.2
            _point_name(parsed, 120.0, 120.0),  # R4.1
            _point_name(parsed, 130.0, 90.0),  # R5.1
            _point_name(parsed, 110.0, 110.0),  # R6.1
        }
        expected = _point_name(parsed, 100.0, 100.0)
        assert names == {expected}
        assert _point_name(parsed, 120.0, 100.0) == expected

    def test_four_way_without_dot_is_three_groups(self, tmp_path):
        """Without the dot the crossing pairs and the stub pair stay apart."""
        parsed = _geometry_point_to_net(
            _write_without_junctions(JUNCTION_FOUR_WAY_FIXTURE, tmp_path)
        )
        horizontal = _point_name(parsed, 100.0, 100.0)
        vertical = _point_name(parsed, 120.0, 80.0)
        stubs = _point_name(parsed, 130.0, 90.0)
        assert _point_name(parsed, 140.0, 100.0) == horizontal
        assert _point_name(parsed, 120.0, 120.0) == vertical
        assert _point_name(parsed, 110.0, 110.0) == stubs
        assert len({horizontal, vertical, stubs}) == 3

    def test_third_wire_through_the_point_is_unioned_too(self):
        """The diagonal wire crosses the dot only internally; all five pins
        must land in one coordinate group."""
        parsed = _geometry_point_to_net(JUNCTION_THREE_MID_FIXTURE)
        expected = _point_name(parsed, 100.0, 100.0)
        for x, y in (
            (140.0, 100.0),  # R2.2
            (120.0, 90.0),  # R3.2
            (120.0, 110.0),  # R4.1
            (110.0, 90.0),  # R5.1
        ):
            assert _point_name(parsed, x, y) == expected
        assert _point_name(parsed, 120.0, 100.0) == expected

    def test_off_grid_junction_coordinate_is_rounded(self, tmp_path):
        """A dot 0.00004 mm off the crossing is the same ROUND=4 point."""
        with open(JUNCTION_CROSS_FIXTURE, encoding="utf-8") as handle:
            text = handle.read()
        off_grid = text.replace("(junction (at 120.0 100.0)", "(junction (at 120.00004 100.0)")
        assert off_grid != text
        path = tmp_path / "junction_off_grid.kicad_sch"
        path.write_text(off_grid, encoding="utf-8")

        parsed = _geometry_point_to_net(str(path))
        expected = _point_name(parsed, 100.0, 100.0)
        for x, y in ((140.0, 100.0), (120.0, 90.0), (120.0, 110.0)):
            assert _point_name(parsed, x, y) == expected
        assert parsed["point_to_net"][(120.0, 100.0)] == expected

    def test_netlist_output_keeps_junctions_out_of_nets(self, monkeypatch):
        parsed = _extract_with_recording(JUNCTION_T_FIXTURE, "junction_t.net", monkeypatch)
        assert parsed["junctions"] == [{"x": 120.0, "y": 100.0}]
        for pins in parsed["nets"].values():
            assert all(set(pin) == {"component", "pin"} for pin in pins)


class TestKiCadNetNames:
    """Recorded exports are used verbatim: membership and names, no mapping."""

    def test_multi_unit_membership_and_names(self, monkeypatch):
        parsed = _extract_with_recording(MULTI_UNIT_FIXTURE, "multi_unit.net", monkeypatch)
        assert parsed["net_count"] == 18
        assert _pins_in(parsed, "Net-(R3-Pad1)") == {("R3", "1"), ("U1", "3")}
        assert _pins_in(parsed, "Net-(R3-Pad2)") == {("R3", "2"), ("U1", "4")}
        assert _pins_in(parsed, "unconnected-(U1-Pad1)") == {("U1", "1")}

    def test_mid_wire_local_label_keeps_leading_slash(self, monkeypatch):
        parsed = _extract_with_recording(MID_WIRE_FIXTURE, "mid_wire.net", monkeypatch)
        assert "/MID" in parsed["nets"]
        assert not any(name == "MID" for name in parsed["nets"])

    def test_no_synthetic_names_remain(self, monkeypatch):
        parsed = _extract_with_recording(MULTI_UNIT_FIXTURE, "multi_unit.net", monkeypatch)
        assert not any(name.startswith("Net-") and "-Pin" in name for name in parsed["nets"])


class TestNetlistPinDirection:
    """Tests that every pin dict produced by SchematicParser contains a valid 'direction' field."""

    def test_pin_direction_key_present(self, parsed):
        """Every pin dict must contain the 'direction' key."""
        pins = _all_pins(parsed)
        assert pins, "Fixture produced no pins – check fixture path"
        for pin in pins:
            assert "direction" in pin, f"Pin {pin} is missing the 'direction' key"

    def test_pin_direction_is_valid_string(self, parsed):
        """The 'direction' value must be one of 'right', 'down', 'left', 'up'."""
        valid = {"right", "down", "left", "up"}
        for pin in _all_pins(parsed):
            assert pin["direction"] in valid, (
                f"pin['direction']={pin['direction']!r} is not a valid direction string"
            )

    def test_r1_has_two_pins_with_direction(self, parsed):
        """R1 (R_Small) has exactly 2 pins; both must carry a 'direction' key."""
        r1 = parsed["components"].get("R1")
        assert r1 is not None, "R1 not found in parsed components"
        pins = _pins_of(r1)
        assert len(pins) == 2, f"Expected 2 pins for R1, got {len(pins)}"
        for pin in pins:
            assert "direction" in pin

    def test_c1_has_two_pins_with_direction(self, parsed):
        """C1 (capacitor) has exactly 2 pins; both must carry a 'direction' key."""
        c1 = parsed["components"].get("C1")
        assert c1 is not None, "C1 not found in parsed components"
        pins = _pins_of(c1)
        assert len(pins) == 2, f"Expected 2 pins for C1, got {len(pins)}"
        for pin in pins:
            assert "direction" in pin

    def test_r1_pin_directions_exact(self, parsed):
        """R1 (Device:R_Small, rotation=0) must have pin 1 pointing up and pin 2 pointing down.

        Stub angles (lib) 270°/90° → exit (stub+180): 90° → 'up', 270° → 'down'.
        """
        r1 = parsed["components"].get("R1")
        assert r1 is not None, "R1 not found in parsed components"
        by_num = {pin["num"]: pin for pin in _pins_of(r1)}
        assert by_num["1"]["direction"] == "up", (
            f"R1 pin 1 direction expected 'up', got {by_num['1']['direction']!r}"
        )
        assert by_num["2"]["direction"] == "down", (
            f"R1 pin 2 direction expected 'down', got {by_num['2']['direction']!r}"
        )

    def test_c1_pin_directions_exact(self, parsed):
        """C1 (Device:C, rotation=0) must have pin 1 pointing up and pin 2 pointing down.

        Stub angles (lib) 270°/90° → exit (stub+180): 90° → 'up', 270° → 'down'.
        """
        c1 = parsed["components"].get("C1")
        assert c1 is not None, "C1 not found in parsed components"
        by_num = {pin["num"]: pin for pin in _pins_of(c1)}
        assert by_num["1"]["direction"] == "up", (
            f"C1 pin 1 direction expected 'up', got {by_num['1']['direction']!r}"
        )
        assert by_num["2"]["direction"] == "down", (
            f"C1 pin 2 direction expected 'down', got {by_num['2']['direction']!r}"
        )

    def test_pins_have_diverse_directions(self, parsed):
        """The fixture must produce at least two distinct pin directions, none equal to 'right'.

        All components in the fixture are placed at rotation=0.  For R_Small and
        Device:C the physical pin directions are 'up' and 'down', so no pin should
        ever produce direction 'right'.
        """
        directions = {pin["direction"] for pin in _all_pins(parsed)}
        assert len(directions) >= 2, (
            f"Expected at least 2 distinct pin directions in fixture, got {directions!r}"
        )
        assert "right" not in directions, (
            f"No pin in the fixture should have direction 'right' (all components at rotation=0 "
            f"with up/down pin directions), but got directions {directions!r}"
        )


def test_analyze_netlist_recognises_sheet_path_power_names():
    """KiCad prefixes local labels with the sheet path; match the leaf."""
    data = {
        "nets": {
            "/GND": [{"component": "R1", "pin": "1"}],
            "/Sub/GND": [{"component": "R2", "pin": "1"}],
            "/MID": [{"component": "R3", "pin": "1"}],
        }
    }
    analysis = analyze_netlist(data)
    assert analysis["power_nets"] == ["/GND", "/Sub/GND"]
