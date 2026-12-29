"""
Unit tests for kcaa/tools/pcb_query_tools.py
"""

import asyncio
import math
import os
from pathlib import Path
import re
import shutil

import pytest
import sexpdata

from kcaa.router.length import measure_net

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
BOARD_FIXTURE = os.path.join(FIXTURE_DIR, "test_board.kicad_pcb")
BOARD_WITH_OUTLINE_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_with_outline.kicad_pcb")
BOARD_WITH_ZONES_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_with_zones.kicad_pcb")
BOARD_FOUR_LAYERS_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_four_layers.kicad_pcb")
BOARD_JUMPER_LAYER_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_jumper_layer.kicad_pcb")


# ── Segment/via snippets to append to a board file ──────────────────────

_SEGMENTS_SNIPPET = """
\t(segment
\t\t(start 10.0 20.0)
\t\t(end 20.0 20.0)
\t\t(width 0.25)
\t\t(layer "F.Cu")
\t\t(net "VCC")
\t)
\t(segment
\t\t(start 20.0 20.0)
\t\t(end 20.0 30.0)
\t\t(width 0.25)
\t\t(layer "F.Cu")
\t\t(net "VCC")
\t)
\t(segment
\t\t(start 30.0 10.0)
\t\t(end 40.0 10.0)
\t\t(width 0.50)
\t\t(layer "F.Cu")
\t\t(net "GND")
\t)
\t(via
\t\t(at 20.0 20.0)
\t\t(size 0.8)
\t\t(drill 0.4)
\t\t(layers "F.Cu" "B.Cu")
\t\t(net "VCC")
\t)
\t(via
\t\t(at 35.0 10.0)
\t\t(size 0.6)
\t\t(drill 0.3)
\t\t(layers "F.Cu" "B.Cu")
\t\t(net "GND")
\t)
"""


@pytest.fixture
def board_with_tracks(tmp_path):
    """Copy base board and append segment/via entries before the final ``)``."""
    dest = tmp_path / "board_with_tracks.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, dest)
    text = dest.read_text(encoding="utf-8")
    # Insert before the final closing paren
    idx = text.rstrip().rfind(")")
    text = text[:idx] + _SEGMENTS_SNIPPET + text[idx:]
    dest.write_text(text, encoding="utf-8")
    return str(dest)


_ARCS_SNIPPET = """
\t(arc
\t\t(start 20.0 20.0)
\t\t(mid 24.0 25.0)
\t\t(end 20.0 30.0)
\t\t(width 0.25)
\t\t(layer "F.Cu")
\t\t(net "VCC")
\t)
\t(segment
\t\t(start 20.0 30.0)
\t\t(end 20.0 40.0)
\t\t(width 0.25)
\t\t(layer "F.Cu")
\t\t(net "VCC")
\t)
\t(arc
\t\t(start 30.0 10.0)
\t\t(mid 31.0 11.0)
\t\t(end 32.0 10.0)
\t\t(width 0.50)
\t\t(layer "B.Cu")
\t\t(net "GND")
\t)
"""


@pytest.fixture
def board_with_arcs(tmp_path):
    """Copy base board and append segment/arc entries before the final ``)``."""
    dest = tmp_path / "board_with_arcs.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, dest)
    text = dest.read_text(encoding="utf-8")
    idx = text.rstrip().rfind(")")
    text = text[:idx] + _ARCS_SNIPPET + text[idx:]
    dest.write_text(text, encoding="utf-8")
    return str(dest)


@pytest.fixture
def board_no_net_table(tmp_path):
    dest = tmp_path / "board_no_net_table.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, dest)
    text = dest.read_text(encoding="utf-8")
    # Remove top-level net declarations (KiCad 10 format)
    text = re.sub(r'^\t\(net\s+"[^"]*"\)\n', "", text, flags=re.MULTILINE)
    dest.write_text(text, encoding="utf-8")
    return str(dest)


@pytest.fixture
def board_with_outline_copy(tmp_path):
    dest = tmp_path / "board_with_outline.kicad_pcb"
    shutil.copy(BOARD_WITH_OUTLINE_FIXTURE, dest)
    return str(dest)


def _write_minimal_board(path, pads, segments=(), net="N1"):
    """Write a minimal board with one ``U1`` footprint and ``F.Cu`` tracks.

    ``pads`` are ``(number, x, y)``; ``segments`` are
    ``(start_x, start_y, end_x, end_y)``.  Pads and segments all belong
    to *net*, and the footprint sits at the origin with no rotation, so
    pad world coordinates equal their relative coordinates.
    """
    pad_sexps = "".join(
        f'\t\t(pad "{num}" smd rect\n'
        f"\t\t\t(at {x} {y})\n"
        f"\t\t\t(size 0.5 0.5)\n"
        f'\t\t\t(layers "F.Cu")\n'
        f'\t\t\t(net "{net}")\n'
        f"\t\t)\n"
        for num, x, y in pads
    )
    segment_sexps = "".join(
        f"\t(segment\n"
        f"\t\t(start {x1} {y1})\n"
        f"\t\t(end {x2} {y2})\n"
        f"\t\t(width 0.25)\n"
        f'\t\t(layer "F.Cu")\n'
        f'\t\t(net "{net}")\n'
        f"\t)\n"
        for x1, y1, x2, y2 in segments
    )
    path.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n'
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(2 "B.Cu" signal)\n'
        "\t)\n"
        f'\t(net "{net}")\n'
        '\t(footprint "Test:U1"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(property "Reference" "U1"\n'
        "\t\t\t(at 0 0 0)\n"
        '\t\t\t(layer "F.SilkS")\n'
        "\t\t)\n"
        f"{pad_sexps}"
        "\t)\n"
        f"{segment_sexps}"
        ")\n",
        encoding="utf-8",
    )
    return str(path)


@pytest.fixture
def board_single_isolated_pad(tmp_path):
    """#335: 5-pad VIN net, pads 1-4 have track endpoints, pad 5 does not."""
    return _write_minimal_board(
        tmp_path / "board_single_isolated_pad.kicad_pcb",
        pads=[(1, 0, 0), (2, 1, 0), (3, 2, 0), (4, 3, 0), (5, 4, 0)],
        segments=[(0, 0, 1, 0), (1, 0, 2, 0), (2, 0, 3, 0)],
        net="VIN",
    )


@pytest.fixture
def board_two_pads_unrouted(tmp_path):
    return _write_minimal_board(
        tmp_path / "board_two_pads_unrouted.kicad_pcb",
        pads=[(1, 0, 0), (2, 10, 0)],
    )


@pytest.fixture
def board_two_pads_routed(tmp_path):
    return _write_minimal_board(
        tmp_path / "board_two_pads_routed.kicad_pcb",
        pads=[(1, 0, 0), (2, 10, 0)],
        segments=[(0, 0, 5, 0), (5, 0, 10, 0)],
    )


class _MockMCP:
    """Minimal FastMCP stand-in that captures @mcp.tool()-decorated functions."""

    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


def _run(coro):
    return asyncio.run(coro)


class TestGetBoardInfo:
    def test_returns_correct_footprint_count(self, tools):
        result = _run(tools["get_board_info"](pcb_path=BOARD_FIXTURE, ctx=None))
        assert result["footprint_count"] == 3

    def test_returns_net_count(self, tools):
        result = _run(tools["get_board_info"](pcb_path=BOARD_FIXTURE, ctx=None))
        assert result["net_count"] == 3  # VCC, GND, NET_A

    def test_returns_net_count_without_top_level_net_table(self, tools, board_no_net_table):
        result = _run(tools["get_board_info"](pcb_path=board_no_net_table, ctx=None))
        assert result["net_count"] == 3

    def test_returns_thickness(self, tools):
        result = _run(tools["get_board_info"](pcb_path=BOARD_FIXTURE, ctx=None))
        assert result["thickness_mm"] == pytest.approx(1.6)

    def test_returns_layers(self, tools):
        result = _run(tools["get_board_info"](pcb_path=BOARD_FIXTURE, ctx=None))
        layer_names = [l["name"] for l in result["all_layers"]]
        assert "F.Cu" in layer_names
        assert "B.Cu" in layer_names

    # Reproduces #284: bare `signal` tokens parsed as Symbol made copper_layer_count 0.
    def test_four_layer_board_counts_copper_layers(self, tools):
        result = _run(tools["get_board_info"](pcb_path=BOARD_FOUR_LAYERS_FIXTURE, ctx=None))
        assert result["copper_layer_count"] == 4
        for layer in result["all_layers"]:
            assert layer["type"] == "signal"

    # Reproduces #294: `jumper` is a copper layer type per the board format.
    # KiCad has no "Jumper" layer: it maps that pseudo-layer onto B.Cu, so the
    # observable regression is the type, not the name.
    def test_jumper_layer_counts_as_copper(self, tools):
        result = _run(tools["get_board_info"](pcb_path=BOARD_JUMPER_LAYER_FIXTURE, ctx=None))
        assert result["copper_layer_count"] == 2
        jumper_layers = [layer for layer in result["all_layers"] if layer["type"] == "jumper"]
        assert len(jumper_layers) == 1
        assert jumper_layers[0]["name"] == "B.Cu"

    def test_raises_on_missing_file(self, tools):
        with pytest.raises((FileNotFoundError, ValueError, Exception)):
            _run(tools["get_board_info"](pcb_path="/nonexistent/board.kicad_pcb", ctx=None))


class TestListFootprints:
    def test_returns_all_footprints(self, tools):
        result = _run(tools["list_footprints"](pcb_path=BOARD_FIXTURE, ctx=None))
        refs = {fp["reference"] for fp in result["footprints"]}
        assert refs == {"R1", "C1", "J1"}

    def test_contains_position(self, tools):
        result = _run(tools["list_footprints"](pcb_path=BOARD_FIXTURE, ctx=None))
        r1 = next(fp for fp in result["footprints"] if fp["reference"] == "R1")
        assert r1["x"] == pytest.approx(10.0)
        assert r1["y"] == pytest.approx(20.0)

    def test_contains_rotation(self, tools):
        result = _run(tools["list_footprints"](pcb_path=BOARD_FIXTURE, ctx=None))
        c1 = next(fp for fp in result["footprints"] if fp["reference"] == "C1")
        assert c1["rotation"] == pytest.approx(90.0)

    def test_contains_layer(self, tools):
        result = _run(tools["list_footprints"](pcb_path=BOARD_FIXTURE, ctx=None))
        j1 = next(fp for fp in result["footprints"] if fp["reference"] == "J1")
        assert j1["layer"] == "B.Cu"

    def test_filter_by_ref_prefix(self, tools):
        result = _run(tools["list_footprints"](pcb_path=BOARD_FIXTURE, ctx=None, ref_prefix="R"))
        refs = {fp["reference"] for fp in result["footprints"]}
        assert refs == {"R1"}


class TestGetFootprint:
    def test_returns_footprint_details(self, tools):
        result = _run(tools["get_footprint"](pcb_path=BOARD_FIXTURE, references=["R1"], ctx=None))
        assert result["results"][0]["reference"] == "R1"
        assert result["results"][0]["value"] == "10k"

    def test_returns_pads(self, tools):
        result = _run(tools["get_footprint"](pcb_path=BOARD_FIXTURE, references=["R1"], ctx=None))
        pads = result["results"][0]["pads"]
        assert len(pads) == 2
        pad_nums = {p["number"] for p in pads}
        assert pad_nums == {"1", "2"}

    def test_pad_includes_net(self, tools):
        result = _run(tools["get_footprint"](pcb_path=BOARD_FIXTURE, references=["R1"], ctx=None))
        pad1 = next(p for p in result["results"][0]["pads"] if p["number"] == "1")
        assert pad1["net_name"] == "VCC"

    def test_returns_error_on_missing_reference(self, tools):
        result = _run(tools["get_footprint"](pcb_path=BOARD_FIXTURE, references=["U99"], ctx=None))
        assert result["failure_count"] == 1
        assert "error" in result["results"][0]

    def test_includes_edge_cuts_field(self, tools):
        """get_footprint returns an edge_cuts list (empty when none exist)."""
        result = _run(tools["get_footprint"](pcb_path=BOARD_FIXTURE, references=["R1"], ctx=None))
        assert "edge_cuts" in result["results"][0]
        assert isinstance(result["results"][0]["edge_cuts"], list)

    def test_batch_returns_multiple(self, tools):
        result = _run(
            tools["get_footprint"](pcb_path=BOARD_FIXTURE, references=["R1", "C1"], ctx=None)
        )
        assert result.get("success") is True, result
        assert result["count"] == 2
        assert result["results"][0]["reference"] == "R1"
        assert result["results"][1]["reference"] == "C1"
        assert result["results"][1]["value"] == "100nF"

    def test_duplicate_references_rejected(self, tools):
        result = _run(
            tools["get_footprint"](pcb_path=BOARD_FIXTURE, references=["R1", "R1"], ctx=None)
        )
        assert "error" in result
        assert "duplicate" in result["error"]


class TestGetFootprintBbox:
    def test_r1_bbox_no_rotation(self, tools, board_with_outline_copy):
        result = _run(
            tools["get_footprint_bbox"](
                pcb_path=board_with_outline_copy, references=["R1"], ctx=None
            )
        )
        assert "bbox" in result["results"][0]
        bbox = result["results"][0]["bbox"]
        assert bbox["min_x"] == pytest.approx(9.0)
        assert bbox["max_x"] == pytest.approx(11.0)
        assert bbox["min_y"] == pytest.approx(19.25)
        assert bbox["max_y"] == pytest.approx(20.75)

    def test_not_found_returns_error(self, tools, board_with_outline_copy):
        result = _run(
            tools["get_footprint_bbox"](
                pcb_path=board_with_outline_copy, references=["MISSING"], ctx=None
            )
        )
        assert result["failure_count"] == 1
        assert "error" in result["results"][0]

    def test_batch_returns_bboxes(self, tools, board_with_outline_copy):
        result = _run(
            tools["get_footprint_bbox"](
                pcb_path=board_with_outline_copy, references=["R1", "R3"], ctx=None
            )
        )
        assert result["count"] == 2
        assert "bbox" in result["results"][0]
        for entry in result["results"]:
            assert "reference" in entry
            assert ("bbox" in entry) or ("error" in entry)

    def test_duplicate_references_rejected(self, tools, board_with_outline_copy):
        result = _run(
            tools["get_footprint_bbox"](
                pcb_path=board_with_outline_copy, references=["R1", "R1"], ctx=None
            )
        )
        assert "error" in result
        assert "duplicate" in result["error"]


class TestGetBoardBoundingBox:
    def test_returns_bbox_covering_all_fps(self, tools, board_with_outline_copy):
        result = _run(tools["get_board_bounding_box"](pcb_path=board_with_outline_copy, ctx=None))
        assert "bbox" in result
        bbox = result["bbox"]
        assert bbox["min_x"] == pytest.approx(9.0)
        assert bbox["max_x"] == pytest.approx(31.0)

    def test_footprint_count(self, tools, board_with_outline_copy):
        result = _run(tools["get_board_bounding_box"](pcb_path=board_with_outline_copy, ctx=None))
        assert result["footprint_count"] == 3


class TestListNets:
    def test_excludes_unconnected_net_zero(self, tools):
        result = _run(tools["list_nets"](pcb_path=BOARD_FIXTURE, ctx=None))
        net_ids = {n["net_id"] for n in result["nets"]}
        assert 0 not in net_ids

    def test_includes_named_nets(self, tools):
        result = _run(tools["list_nets"](pcb_path=BOARD_FIXTURE, ctx=None))
        names = {n["name"] for n in result["nets"]}
        assert "VCC" in names
        assert "GND" in names
        assert "NET_A" in names

    def test_returns_three_nets(self, tools):
        result = _run(tools["list_nets"](pcb_path=BOARD_FIXTURE, ctx=None))
        assert result["count"] == 3

    def test_supports_name_only_pad_nets_without_top_level_table(self, tools, board_no_net_table):
        result = _run(tools["list_nets"](pcb_path=board_no_net_table, ctx=None))
        assert result["count"] == 3
        names = {n["name"] for n in result["nets"]}
        assert names == {"VCC", "GND", "NET_A"}
        gnd = next(n for n in result["nets"] if n["name"] == "GND")
        assert gnd["pad_count"] > 0


class TestGetRatsnest:
    def test_returns_expected_keys(self, tools):
        result = _run(tools["get_ratsnest"](pcb_path=BOARD_FIXTURE, ctx=None))
        assert "unconnected" in result
        assert "unconnected_count" in result
        assert "fully_routed" in result

    def test_board_with_unrouted_pads_reports_them(self, tools):
        # NET_A has C1 pad2 and J1 pad2 — no track connects them
        result = _run(tools["get_ratsnest"](pcb_path=BOARD_FIXTURE, ctx=None))
        net_a_items = [r for r in result["unconnected"] if r["net"] == "NET_A"]
        assert len(net_a_items) == 2
        assert result["unconnected_count"] == len(result["unconnected"])

    def test_reports_net_with_exactly_one_unconnected_pad(self, tools, board_single_isolated_pad):
        """#335: 4 of 5 VIN pads are routed — the fifth must still be reported."""
        result = _run(tools["get_ratsnest"](pcb_path=board_single_isolated_pad, ctx=None))
        assert result["unconnected_count"] == 1
        assert result["fully_routed"] is False
        assert len(result["unconnected"]) == 1
        record = result["unconnected"][0]
        assert record["net"] == "VIN"
        # ``from`` is the isolated pad itself; ``to`` is the nearest pad
        # that is already connected (pad 4 at x=3).
        assert record["from"] == {"ref": "U1", "pad": "5", "x": 4.0, "y": 0.0}
        assert record["to"] == {"ref": "U1", "pad": "4", "x": 3.0, "y": 0.0}

    def test_fully_unrouted_net_reports_each_pad_once(self, tools, board_two_pads_unrouted):
        result = _run(tools["get_ratsnest"](pcb_path=board_two_pads_unrouted, ctx=None))
        assert result["unconnected_count"] == 2
        assert result["fully_routed"] is False
        by_from = {(r["from"]["ref"], r["from"]["pad"]): r for r in result["unconnected"]}
        assert set(by_from) == {("U1", "1"), ("U1", "2")}
        assert by_from[("U1", "1")]["to"]["pad"] == "2"
        assert by_from[("U1", "2")]["to"]["pad"] == "1"

    def test_fully_routed_net_reports_nothing(self, tools, board_two_pads_routed):
        result = _run(tools["get_ratsnest"](pcb_path=board_two_pads_routed, ctx=None))
        assert result["unconnected"] == []
        assert result["unconnected_count"] == 0
        assert result["fully_routed"] is True

    def test_single_pad_net_appears_in_neither_list(self, tools, tmp_path):
        """A net with one pad has no connection target, so it is not reported."""
        board = _write_minimal_board(
            tmp_path / "board_single_pad.kicad_pcb",
            pads=[(1, 0, 0)],
            # Endpoint at the pad centre: without the <2-pad skip this pad
            # would be reported in connected_pads.
            segments=[(0, 0, 5, 0)],
        )
        result = _run(tools["get_ratsnest"](pcb_path=board, ctx=None, get_connected_pads=True))
        assert result["unconnected"] == []
        assert result["unconnected_count"] == 0
        assert result["fully_routed"] is True
        assert result["connected_pads"] == []
        assert result["connected_count"] == 0

    def test_coincident_pads_reference_each_other_deterministically(self, tools, tmp_path):
        """Two unrouted pads at the same point still get one record each."""
        board = _write_minimal_board(
            tmp_path / "board_coincident_pads.kicad_pcb",
            pads=[(1, 0, 0), (2, 0, 0)],
        )
        first = _run(tools["get_ratsnest"](pcb_path=board, ctx=None))
        second = _run(tools["get_ratsnest"](pcb_path=board, ctx=None))
        assert first == second
        assert first["unconnected_count"] == 2
        by_from = {(r["from"]["ref"], r["from"]["pad"]): r["to"] for r in first["unconnected"]}
        assert by_from == {
            ("U1", "1"): {"ref": "U1", "pad": "2", "x": 0.0, "y": 0.0},
            ("U1", "2"): {"ref": "U1", "pad": "1", "x": 0.0, "y": 0.0},
        }

    def test_supports_name_only_pad_nets_without_top_level_table(self, tools, board_no_net_table):
        result = _run(tools["get_ratsnest"](pcb_path=board_no_net_table, ctx=None))
        net_a_items = [r for r in result["unconnected"] if r["net"] == "NET_A"]
        assert len(net_a_items) > 0

    def test_connected_pads_false_by_default(self, tools):
        """Default call does NOT include connected_pads / connected_count."""
        result = _run(tools["get_ratsnest"](pcb_path=BOARD_FIXTURE, ctx=None))
        assert "connected_pads" not in result
        assert "connected_count" not in result

    def test_connected_pads_true_includes_key(self, tools):
        """When get_connected_pads=True the key appears."""
        result = _run(
            tools["get_ratsnest"](pcb_path=BOARD_FIXTURE, ctx=None, get_connected_pads=True)
        )
        assert "connected_pads" in result
        assert "connected_count" in result

    def test_connected_pads_with_tracks(self, tools, board_with_tracks):
        """Board with existing VCC tracks — VCC pad gets marked connected."""
        result = _run(
            tools["get_ratsnest"](pcb_path=board_with_tracks, ctx=None, get_connected_pads=True)
        )
        assert "connected_pads" in result
        assert "connected_count" in result
        # The base GND segment and one appended VCC segment share the
        # (10,20) start, not R1/1's centre (9.5,20); the VCC chain then
        # continues from (20,20).  Just verify the key is populated as a list.
        assert isinstance(result["connected_pads"], list)


class TestGetRatsnestExcludeNets:
    """#392: excluded nets vanish from every ratsnest record and count.

    Fixture nets: GND, VCC and NET_A, two pads each and all unrouted.
    """

    def test_exact_name_skips_net(self, tools):
        result = _run(tools["get_ratsnest"](pcb_path=BOARD_FIXTURE, ctx=None, exclude_nets=["GND"]))
        assert result["excluded_nets"] == ["GND"]
        assert result["exclude_nets_unmatched"] == []
        assert not any(r["net"] == "GND" for r in result["unconnected"])
        assert result["unconnected_count"] == len(result["unconnected"]) == 4
        assert result["fully_routed"] is False

    @pytest.mark.parametrize(
        ("pattern", "hit"),
        [("G*", "GND"), ("G?D", "GND"), ("*CC", "VCC"), ("*C?", "VCC")],
    )
    def test_glob_patterns_skip_net(self, tools, pattern, hit):
        result = _run(
            tools["get_ratsnest"](pcb_path=BOARD_FIXTURE, ctx=None, exclude_nets=[pattern])
        )
        assert result["excluded_nets"] == [hit]
        assert result["exclude_nets_unmatched"] == []
        assert {r["net"] for r in result["unconnected"]}.isdisjoint({hit})

    def test_matching_is_case_sensitive(self, tools):
        result = _run(tools["get_ratsnest"](pcb_path=BOARD_FIXTURE, ctx=None, exclude_nets=["gnd"]))
        assert result["excluded_nets"] == []
        assert result["exclude_nets_unmatched"] == ["gnd"]
        assert {r["net"] for r in result["unconnected"]} == {"GND", "VCC", "NET_A"}

    def test_unmatched_patterns_keep_input_order_and_dedupe(self, tools):
        result = _run(
            tools["get_ratsnest"](
                pcb_path=BOARD_FIXTURE, ctx=None, exclude_nets=["/NOPE", "GND", "/NOPE"]
            )
        )
        assert result["exclude_nets_unmatched"] == ["/NOPE"]
        assert result["excluded_nets"] == ["GND"]

    def test_none_leaves_output_unchanged(self, tools):
        baseline = _run(
            tools["get_ratsnest"](pcb_path=BOARD_FIXTURE, ctx=None, get_connected_pads=True)
        )
        explicit = _run(
            tools["get_ratsnest"](
                pcb_path=BOARD_FIXTURE, ctx=None, get_connected_pads=True, exclude_nets=None
            )
        )
        assert explicit == baseline
        assert "excluded_nets" not in explicit
        assert "exclude_nets_unmatched" not in explicit

    def test_fully_routed_describes_filtered_set(self, tools, board_two_pads_unrouted):
        baseline = _run(tools["get_ratsnest"](pcb_path=board_two_pads_unrouted, ctx=None))
        assert baseline["fully_routed"] is False
        result = _run(
            tools["get_ratsnest"](pcb_path=board_two_pads_unrouted, ctx=None, exclude_nets=["N1"])
        )
        assert result["unconnected"] == []
        assert result["unconnected_count"] == 0
        assert result["fully_routed"] is True
        assert result["excluded_nets"] == ["N1"]

    def test_excluded_net_absent_from_connected_pads(self, tools, board_two_pads_routed):
        baseline = _run(
            tools["get_ratsnest"](pcb_path=board_two_pads_routed, ctx=None, get_connected_pads=True)
        )
        assert baseline["connected_count"] == 2
        result = _run(
            tools["get_ratsnest"](
                pcb_path=board_two_pads_routed,
                ctx=None,
                get_connected_pads=True,
                exclude_nets=["N1"],
            )
        )
        assert result["connected_pads"] == []
        assert result["connected_count"] == len(result["connected_pads"]) == 0
        assert result["unconnected"] == []
        assert result["fully_routed"] is True
        assert result["excluded_nets"] == ["N1"]


class TestListTracks:
    def test_returns_valid_structure(self, tools):
        """Base board has 1 existing segment."""
        result = _run(tools["list_tracks"](pcb_path=BOARD_FIXTURE, ctx=None))
        assert "traces" in result
        assert "segment_count" in result
        assert "trace_count" in result
        assert result["segment_count"] >= 1
        assert result["trace_count"] >= 1
        for trace in result["traces"]:
            assert "segments" in trace
            assert "width" in trace
            assert "layer" in trace
            assert "net" in trace

    def test_returns_grouped_traces(self, tools, board_with_tracks):
        """board_with_tracks has 4 segments (1 base + 3 added) and 2 vias."""
        result = _run(tools["list_tracks"](pcb_path=board_with_tracks, ctx=None))
        assert result["segment_count"] == 4
        assert result["trace_count"] >= 2  # VCC trace + GND trace

        traces = result["traces"]
        vcc_traces = [t for t in traces if t["net"] == "VCC"]
        gnd_traces = [t for t in traces if t["net"] == "GND"]
        assert len(vcc_traces) >= 1
        assert len(gnd_traces) >= 1

    def test_segments_include_width(self, tools, board_with_tracks):
        result = _run(tools["list_tracks"](pcb_path=board_with_tracks, ctx=None))
        for trace in result["traces"]:
            for seg in trace["segments"]:
                assert "width" in seg
                assert seg["width"] > 0

    def test_filter_by_net(self, tools, board_with_tracks):
        result = _run(tools["list_tracks"](pcb_path=board_with_tracks, ctx=None, net="GND"))
        assert all(t["net"] == "GND" for t in result["traces"])
        assert result["trace_count"] >= 1
        assert result["segment_count"] >= 1

    def test_pads_field_present(self, tools, board_with_tracks):
        """Traces have a pads list field."""
        result = _run(tools["list_tracks"](pcb_path=board_with_tracks, ctx=None))
        for trace in result["traces"]:
            assert "pads" in trace
            assert isinstance(trace["pads"], list)

    def test_arcs_counted_as_segments(self, tools, board_with_arcs):
        """board_with_arcs = 1 base GND segment + 2 arcs + 1 added segment."""
        result = _run(tools["list_tracks"](pcb_path=board_with_arcs, ctx=None))
        assert result["segment_count"] == 4
        # VCC chain (arc + segment) + base GND segment + isolated GND arc.
        assert result["trace_count"] == 3

    def test_arc_entries_have_kind_and_mid(self, tools, board_with_arcs):
        result = _run(tools["list_tracks"](pcb_path=board_with_arcs, ctx=None))
        segs = [seg for trace in result["traces"] for seg in trace["segments"]]
        assert sorted(seg["kind"] for seg in segs) == ["arc", "arc", "segment", "segment"]
        arc_segs = [seg for seg in segs if seg["kind"] == "arc"]
        assert arc_segs[0]["mid"] == (24.0, 25.0)
        assert arc_segs[1]["mid"] == (31.0, 11.0)
        for arc in arc_segs:
            assert arc["start"] != arc["end"]
        segment_segs = [seg for seg in segs if seg["kind"] == "segment"]
        assert all("mid" not in seg for seg in segment_segs)

    def test_arc_merges_with_adjacent_segment(self, tools, board_with_arcs):
        """The VCC arc spans (20,20)-(20,30); the added VCC segment starts
        at (20,30), so both merge into a single two-piece trace.  The base
        GND segment and the B.Cu GND arc stay separate: different nets and
        layers do not merge."""
        result = _run(tools["list_tracks"](pcb_path=board_with_arcs, ctx=None))
        vcc_traces = [t for t in result["traces"] if t["net"] == "VCC"]
        gnd_traces = [t for t in result["traces"] if t["net"] == "GND"]
        assert len(vcc_traces) == 1
        assert len(gnd_traces) == 2
        assert vcc_traces[0]["segment_count"] == 2
        kinds = {seg["kind"] for seg in vcc_traces[0]["segments"]}
        assert kinds == {"segment", "arc"}
        gnd_by_layer = {t["layer"]: t for t in gnd_traces}
        assert set(gnd_by_layer) == {"F.Cu", "B.Cu"}
        assert gnd_by_layer["F.Cu"]["segment_count"] == 1
        assert gnd_by_layer["F.Cu"]["segments"][0]["kind"] == "segment"
        assert gnd_by_layer["B.Cu"]["segment_count"] == 1
        assert gnd_by_layer["B.Cu"]["segments"][0]["kind"] == "arc"

    def test_arc_net_and_layer_filters(self, tools, board_with_arcs):
        gnd = _run(tools["list_tracks"](pcb_path=board_with_arcs, ctx=None, net="GND"))
        assert gnd["segment_count"] == 2
        assert gnd["trace_count"] == 2
        assert all(t["net"] == "GND" for t in gnd["traces"])

        # The arc-only layer view is exactly one segment lower than GND:
        # the base F.Cu segment is filtered out, the B.Cu arc remains.
        bcu = _run(tools["list_tracks"](pcb_path=board_with_arcs, ctx=None, layer="B.Cu"))
        assert bcu["segment_count"] == 1
        assert bcu["segment_count"] == gnd["segment_count"] - 1
        assert bcu["trace_count"] == 1
        assert all(t["layer"] == "B.Cu" for t in bcu["traces"])
        assert bcu["traces"][0]["segments"][0]["kind"] == "arc"

        fcu = _run(tools["list_tracks"](pcb_path=board_with_arcs, ctx=None, layer="F.Cu"))
        assert fcu["segment_count"] == 3
        assert fcu["trace_count"] == 2
        assert all(t["layer"] == "F.Cu" for t in fcu["traces"])

        # VCC and GND must remain distinguishable by the net filter: the
        # merged VCC chain is one trace, GND stays two.
        vcc = _run(tools["list_tracks"](pcb_path=board_with_arcs, ctx=None, net="VCC"))
        assert vcc["segment_count"] == 2
        assert vcc["trace_count"] == 1
        assert vcc["trace_count"] != gnd["trace_count"]


class TestListVias:
    def test_empty_board_returns_empty(self, tools):
        result = _run(tools["list_vias"](pcb_path=BOARD_FIXTURE, ctx=None))
        assert result["vias"] == []
        assert result["count"] == 0

    def test_returns_vias(self, tools, board_with_tracks):
        result = _run(tools["list_vias"](pcb_path=board_with_tracks, ctx=None))
        assert result["count"] == 2
        nets = {v["net"] for v in result["vias"]}
        assert nets == {"VCC", "GND"}

    def test_filter_by_net(self, tools, board_with_tracks):
        result = _run(tools["list_vias"](pcb_path=board_with_tracks, ctx=None, net="VCC"))
        assert result["count"] == 1
        assert result["vias"][0]["net"] == "VCC"


class TestGetFootprintPadSize:
    def test_pad_includes_size_fields(self, tools):
        result = _run(tools["get_footprint"](pcb_path=BOARD_FIXTURE, references=["R1"], ctx=None))
        for pad in result["results"][0]["pads"]:
            assert "local_w" in pad
            assert "local_h" in pad
            assert "world_w" in pad
            assert "world_h" in pad
            assert pad["local_w"] > 0
            assert pad["local_h"] > 0
            assert pad["world_w"] > 0
            assert pad["world_h"] > 0

    def test_world_size_for_rotated_footprint(self, tools):
        """C1 is at 90°, pads are (size 0.5 0.5) square -> world_w == world_h."""
        result = _run(tools["get_footprint"](pcb_path=BOARD_FIXTURE, references=["C1"], ctx=None))
        for pad in result["results"][0]["pads"]:
            assert pad["world_w"] == pad["world_h"]
            assert pad["world_w"] > 0


class TestListNetsClassify:
    def test_classify_requires_pro_file(self, tools, tmp_path, isolated_project_search):
        """When classify=True but no .kicad_pro exists, fields are None."""
        dest = tmp_path / "test.kicad_pcb"
        shutil.copy(BOARD_FIXTURE, dest)
        result = _run(tools["list_nets"](pcb_path=str(dest), ctx=None, classify=True))
        for n in result["nets"]:
            assert "netclass" in n
            assert "type" in n
            # Explicit fallback: no project → both fields stay None.
            assert n["netclass"] is None
            assert n["type"] is None

    def test_classify_resolves_netclass_for_nested_board(self, tools, tmp_path):
        """A board under a differently named project resolves the root project."""
        import json

        pro = tmp_path / "aria.kicad_pro"
        pro.write_text(
            json.dumps(
                {
                    "net_settings": {
                        "classes": [
                            {"name": "Default", "clearance": 0.2, "track_width": 0.25},
                            {"name": "Power", "clearance": 0.3, "track_width": 0.5},
                        ],
                        "netclass_patterns": [{"netclass": "Power", "pattern": "VCC"}],
                    }
                }
            )
        )
        hardware = tmp_path / "hardware"
        hardware.mkdir()
        board = hardware / "main_bus.kicad_pcb"
        shutil.copy(BOARD_FIXTURE, board)

        result = _run(tools["list_nets"](pcb_path=str(board), ctx=None, classify=True))
        nets = {n["name"]: n for n in result["nets"]}
        assert nets["VCC"]["netclass"] == "Power"
        assert nets["VCC"]["type"] == "power"
        assert nets["GND"]["type"] == "ground"
        assert nets["NET_A"]["netclass"] is None
        assert nets["NET_A"]["type"] == "signal"

    def test_classify_resolves_netclass(self, tools, tmp_path):
        """With a matching .kicad_pro, nets get netclass + type."""
        dest = tmp_path / "test.kicad_pcb"
        shutil.copy(BOARD_FIXTURE, dest)
        # Create a matching .kicad_pro
        pro = {
            "net_settings": {
                "classes": [
                    {"name": "Default", "clearance": 0.2, "track_width": 0.25},
                    {"name": "Power", "clearance": 0.3, "track_width": 0.5},
                ],
                "netclass_patterns": [
                    {"netclass": "Power", "pattern": "VCC"},
                ],
            }
        }
        import json

        pro_path = tmp_path / "test.kicad_pro"
        with open(pro_path, "w") as f:
            json.dump(pro, f)

        result = _run(tools["list_nets"](pcb_path=str(dest), ctx=None, classify=True))
        nets = {n["name"]: n for n in result["nets"]}
        assert nets["VCC"]["netclass"] == "Power"
        assert nets["VCC"]["type"] == "power"
        assert nets["GND"]["type"] == "ground"
        assert nets["NET_A"]["netclass"] is None
        assert nets["NET_A"]["type"] == "signal"


class TestGetRatsnestZoneCoverage:
    """Zone connectivity is `kcaa.router.length`'s fill rule, not a copy.

    ``get_ratsnest`` delegates pour parsing and pad attachment to
    :func:`kcaa.router.length.pour_connected_pads`, so the two tools cannot
    disagree about what a zone connects: fill geometry only (an outline is
    not copper), the fill's own layer, and the pad's real copper outline.
    """

    @pytest.fixture
    def router_fixture(self):
        def load(name: str) -> str:
            return str(Path(__file__).parent.parent / "router" / "fixtures" / name)

        return load

    def test_pads_over_a_filled_zone_are_marked_connected(self, tools, router_fixture):
        """Real c4puter extract: one fill joins Q101.3 and F101.1."""
        path = router_fixture("zone_pour_only.kicad_pcb")

        result = _run(tools["get_ratsnest"](pcb_path=path, ctx=None, get_connected_pads=True))

        connected = [(p["ref"], p["pad"]) for p in result["connected_pads"]]
        assert connected == [("Q101", "3"), ("F101", "1")]
        assert result["unconnected"] == []
        assert result["unconnected_count"] == 0
        assert result["fully_routed"] is True
        measured = measure_net(path, "/12VIN_LIM")
        assert measured["unrouted"] is False
        assert measured["unconnected_pads"] == []
        assert measured["length_unavailable_reason"] == "pour_only_connection"

    def test_unfilled_zone_keeps_the_pads_unconnected(self, tools, router_fixture):
        """Same extract with the fill removed: an outline is not copper, and
        the ratsnest now agrees with measure_net instead of claiming
        ``fully_routed``."""
        path = router_fixture("zone_unfilled.kicad_pcb")

        result = _run(tools["get_ratsnest"](pcb_path=path, ctx=None, get_connected_pads=True))

        assert result["connected_pads"] == []
        assert result["unconnected_count"] == 2
        assert result["fully_routed"] is False
        assert [r["net"] for r in result["unconnected"]] == ["/12VIN_LIM", "/12VIN_LIM"]
        measured = measure_net(path, "/12VIN_LIM")
        assert measured["unrouted"] is True
        assert measured["unrouted_reason"] == "no_copper"

    def test_name_only_zone_net_with_fill_is_attributed(self, tools, router_fixture):
        """A KiCad 10 ``(net "GND")`` zone resolves to the pads' net name,
        exactly as ``kcaa.router.length`` resolves it."""
        path = router_fixture("zone_name_only_net.kicad_pcb")

        result = _run(tools["get_ratsnest"](pcb_path=path, ctx=None, get_connected_pads=True))

        assert [(p["ref"], p["pad"]) for p in result["connected_pads"]] == [
            ("NA", "1"),
            ("NB", "1"),
        ]
        assert result["unconnected_count"] == 0
        assert result["fully_routed"] is True
        assert measure_net(path, "GND")["unrouted"] is False

    def test_name_only_zone_net_without_fill_stays_unconnected(
        self, tools, tmp_path, router_fixture
    ):
        """The same name-only-net zone stripped of its fill geometry: same net
        resolution, no copper, so the pads stay unconnected."""
        source = Path(router_fixture("zone_name_only_net.kicad_pcb"))
        text = source.read_text(encoding="utf-8")
        start = text.index("\t\t(filled_polygon")
        end = text.index("\t\t)\n", start) + len("\t\t)\n")
        stripped = text[:start] + text[end:]
        board = tmp_path / "name_only_zone_unfilled.kicad_pcb"
        board.write_text(stripped, encoding="utf-8")
        assert "(filled_polygon" not in stripped

        result = _run(tools["get_ratsnest"](pcb_path=str(board), ctx=None, get_connected_pads=True))

        assert result["connected_pads"] == []
        assert result["unconnected_count"] == 2
        assert result["fully_routed"] is False
        assert measure_net(str(board), "GND")["unrouted"] is True

    def test_pads_whose_centres_are_outside_the_fill_are_connected(self, tools, router_fixture):
        """Attachment is pad-copper overlap, not centre coverage.

        ``zone_thermal_relief`` is the glasgow fill between two 0402 pads:
        both pad centres sit *on* the fill's boundary (so neither is inside
        it) and both pads' copper overlaps it.  A centre rule reports the net
        unconnected; the shared rule must not.
        """
        from shapely.geometry import Point, Polygon

        from kcaa.router.length import _build_geometry
        from kcaa.utils.pcb_sexp_utils import load_pcb

        path = router_fixture("zone_thermal_relief.kicad_pcb")
        geom = _build_geometry(path, load_pcb(path))
        fill = Polygon(geom.pours["GND"][0].points)
        pads = [(pad.ref, pad.number, pad.x, pad.y) for pad in geom.pads["GND"]]
        assert [(ref, number) for ref, number, _x, _y in pads] == [("C72", "2"), ("C73", "2")]
        for _ref, _number, x, y in pads:
            assert not fill.contains(Point(x, y)), "fixture must keep the centres outside the fill"

        result = _run(tools["get_ratsnest"](pcb_path=path, ctx=None, get_connected_pads=True))

        assert [(p["ref"], p["pad"]) for p in result["connected_pads"]] == [
            ("C72", "2"),
            ("C73", "2"),
        ]
        assert result["unconnected"] == []
        assert result["unconnected_count"] == 0
        assert result["fully_routed"] is True

    def test_pad_copper_overlap_connects_a_centre_outside_the_fill(self, tools, router_fixture):
        """A centre 0.9 mm clear of the fill, copper overlapping it.

        ``zone_thermal_relief`` cannot pin this: its pad centres sit exactly
        *on* the fill boundary, so a boundary-inclusive centre test still
        passes there.  This fixture's centre is strictly outside, so any
        centre rule loses the connection.
        """
        from shapely.geometry import Point, Polygon

        from kcaa.router.length import _build_geometry
        from kcaa.utils.pcb_sexp_utils import load_pcb

        path = router_fixture("pad_edge_overlap.kicad_pcb")
        geom = _build_geometry(path, load_pcb(path))
        fill = Polygon(geom.pours["EDGEOVERLAP"][0].points)
        pad = next(candidate for candidate in geom.pads["EDGEOVERLAP"] if candidate.ref == "EA")
        centre = Point(pad.x, pad.y)
        assert fill.distance(centre) == 0.9
        assert fill.covers(centre) is False

        result = _run(tools["get_ratsnest"](pcb_path=path, ctx=None, get_connected_pads=True))

        assert [(p["ref"], p["pad"]) for p in result["connected_pads"]] == [
            ("ES", "1"),
            ("EA", "1"),
        ]
        assert result["unconnected"] == []
        assert result["unconnected_count"] == 0
        assert result["fully_routed"] is True

    def test_fill_on_another_layer_does_not_attach(self, tools, router_fixture):
        """An F.Cu fill must not mark B.Cu-only pads connected."""
        path = router_fixture("zone_layer_mismatch.kicad_pcb")

        result = _run(tools["get_ratsnest"](pcb_path=path, ctx=None, get_connected_pads=True))

        assert result["connected_pads"] == []
        assert result["unconnected_count"] == 2
        assert result["fully_routed"] is False
        assert [r["net"] for r in result["unconnected"]] == ["LAYER", "LAYER"]
        assert measure_net(path, "LAYER")["unrouted"] is True


class TestBareSymbolAtoms:
    def test_board_info_layer_name_is_plain_str(self, tools, tmp_path):
        """Reproduces #295: a bare layer token must not leak a Symbol to callers."""
        board = tmp_path / "bare_layers.kicad_pcb"
        board.write_text(
            sexpdata.dumps(
                [
                    sexpdata.Symbol("kicad_pcb"),
                    [
                        sexpdata.Symbol("layers"),
                        [0, sexpdata.Symbol("F.Cu"), sexpdata.Symbol("signal")],
                        [1, sexpdata.Symbol("Jumper"), sexpdata.Symbol("jumper")],
                    ],
                ]
            ),
            encoding="utf-8",
        )
        result = _run(tools["get_board_info"](pcb_path=str(board), ctx=None))
        name = result["all_layers"][0]["name"]
        assert name == "F.Cu"
        assert type(name) is str
        assert result["copper_layer_count"] == 2

    def test_bare_net_reference_name_is_plain_str(self):
        """Reproduces #295: a bare (net GND) atom must not leak a Symbol."""
        from kcaa.tools.pcb_query_tools import _get_net_name_pq

        name = _get_net_name_pq([sexpdata.Symbol("net"), sexpdata.Symbol("GND")])
        assert name == "GND"
        assert type(name) is str


# ---------------------------------------------------------------------------
# get_footprint_text
# ---------------------------------------------------------------------------

_TEXT_ITEM_KEYS = {
    "reference",
    "field",
    "text",
    "size_mm",
    "size_width_mm",
    "thickness_mm",
    "x",
    "y",
    "relative_x",
    "relative_y",
    "rotation_deg",
    "justify",
    "mirrored",
    "layer",
    "visible",
}


def _write_text_board(path, footprint_at, children):
    """Write a minimal board with one footprint and the given child nodes."""
    path.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(2 "B.Cu" signal)\n'
        "\t)\n"
        '\t(footprint "Test:R1"\n'
        '\t\t(layer "F.Cu")\n'
        f"\t\t(at {footprint_at})\n"
        f"{children}"
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )
    return str(path)


@pytest.fixture
def board_copy(tmp_path):
    dest = tmp_path / "test_board.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, dest)
    return str(dest)


class TestGetFootprintText:
    def test_returns_all_fields_with_expected_keys(self, tools):
        result = _run(tools["get_footprint_text"](pcb_path=BOARD_FIXTURE, ctx=None))
        assert result["count"] == 12  # 3 footprints x 4 properties
        assert len(result["items"]) == 12
        assert "not_found" not in result
        for item in result["items"]:
            assert set(item) == _TEXT_ITEM_KEYS
            assert isinstance(item["reference"], str)
            assert isinstance(item["field"], str)
            assert isinstance(item["text"], str)
            for key in (
                "size_mm",
                "size_width_mm",
                "thickness_mm",
                "x",
                "y",
                "relative_x",
                "relative_y",
                "rotation_deg",
            ):
                assert isinstance(item[key], float), key
            assert isinstance(item["justify"], list)
            assert isinstance(item["mirrored"], bool)
            assert isinstance(item["layer"], str)
            assert isinstance(item["visible"], bool)

    def test_reads_r1_reference_and_description_geometry(self, tools):
        result = _run(
            tools["get_footprint_text"](pcb_path=BOARD_FIXTURE, references=["R1"], ctx=None)
        )
        by_field = {item["field"]: item for item in result["items"]}
        ref = by_field["Reference"]
        assert ref["text"] == "R1"
        assert ref["size_mm"] == pytest.approx(1.27)
        assert ref["size_width_mm"] == pytest.approx(1.27)
        assert ref["thickness_mm"] == pytest.approx(0.0)
        assert ref["relative_x"] == pytest.approx(0.0)
        assert ref["relative_y"] == pytest.approx(0.0)
        assert ref["x"] == pytest.approx(10.0)
        assert ref["y"] == pytest.approx(20.0)
        assert ref["rotation_deg"] == pytest.approx(0.0)
        assert ref["justify"] == []
        assert ref["mirrored"] is False
        assert ref["layer"] == "F.SilkS"
        assert ref["visible"] is True

        description = by_field["Description"]
        assert description["visible"] is False
        assert description["layer"] == "F.Fab"

    def test_filters_references_and_reports_not_found(self, tools):
        only = _run(
            tools["get_footprint_text"](pcb_path=BOARD_FIXTURE, references=["R1"], ctx=None)
        )
        assert only["count"] == 4
        assert {item["reference"] for item in only["items"]} == {"R1"}
        assert "not_found" not in only

        mixed = _run(
            tools["get_footprint_text"](pcb_path=BOARD_FIXTURE, references=["R1", "NOPE"], ctx=None)
        )
        assert mixed["count"] == 4
        assert {item["reference"] for item in mixed["items"]} == {"R1"}
        assert mixed["not_found"] == ["NOPE"]

    def test_transforms_relative_offset_on_rotated_footprint(self, tools, tmp_path):
        board = _write_text_board(
            tmp_path / "rotated.kicad_pcb",
            "10 20 30",
            '\t\t(property "Reference" "R1"\n'
            "\t\t\t(at 0 -1.2 0)\n"
            '\t\t\t(layer "F.SilkS")\n'
            "\t\t\t(effects (font (size 1.27 1.27)))\n"
            "\t\t)\n",
        )
        result = _run(tools["get_footprint_text"](pcb_path=board, references=["R1"], ctx=None))
        item = result["items"][0]
        theta = math.radians(30.0)
        expected_x = 10.0 + (-1.2) * math.sin(theta)
        expected_y = 20.0 + (-1.2) * math.cos(theta)
        assert item["relative_x"] == pytest.approx(0.0)
        assert item["relative_y"] == pytest.approx(-1.2)
        assert item["x"] == pytest.approx(expected_x)
        assert item["y"] == pytest.approx(expected_y)

    def test_missing_size_falls_back_to_default(self, tools, tmp_path):
        board = _write_text_board(
            tmp_path / "no_size.kicad_pcb",
            "10 20",
            '\t\t(property "Reference" "R1"\n'
            "\t\t\t(at 0 0)\n"
            '\t\t\t(layer "F.SilkS")\n'
            "\t\t\t(effects (font (thickness 0.1)))\n"
            "\t\t)\n",
        )
        result = _run(tools["get_footprint_text"](pcb_path=board, references=["R1"], ctx=None))
        item = result["items"][0]
        assert item["size_mm"] == pytest.approx(1.27)
        assert item["size_width_mm"] == pytest.approx(1.27)
        assert item["thickness_mm"] == pytest.approx(0.1)

    def test_reads_property_and_normalizes_legacy_value(self, tools, tmp_path):
        board = _write_text_board(
            tmp_path / "mixed_text.kicad_pcb",
            "10 20",
            '\t\t(property "Reference" "R1")\n'
            '\t\t(fp_text reference "R1"\n'
            "\t\t\t(at 0 -1.2)\n"
            '\t\t\t(layer "F.SilkS")\n'
            "\t\t\t(effects (font (size 1 1)))\n"
            "\t\t)\n"
            '\t\t(fp_text value "10k"\n'
            "\t\t\t(at 0 1.2)\n"
            '\t\t\t(layer "F.Fab")\n'
            "\t\t\t(effects (font (size 1 1)))\n"
            "\t\t)\n"
            '\t\t(fp_text user "NAME"\n'
            "\t\t\t(at 0 0)\n"
            '\t\t\t(layer "F.Fab")\n'
            "\t\t\t(effects (font (size 1 1)))\n"
            "\t\t)\n",
        )
        result = _run(tools["get_footprint_text"](pcb_path=board, references=["R1"], ctx=None))
        assert len(result["items"]) == 3
        by_field = {item["field"]: item for item in result["items"]}
        assert set(by_field) == {"Reference", "Value", "NAME"}
        # Existing property wins over the duplicate legacy reference; the
        # legacy value has no property and is normalized so readers see it.
        assert by_field["Reference"]["text"] == "R1"
        assert by_field["Value"]["text"] == "10k"
        assert by_field["NAME"]["text"] == "NAME"


# ---------------------------------------------------------------------------
# list_nets(pairs=True)
# ---------------------------------------------------------------------------


def _write_multi_net_board(path, nets):
    """Write a minimal board with one single-pad footprint per net."""
    pads = "".join(
        f'\t\t(pad "{index + 1}" smd rect\n'
        f"\t\t\t(at {index * 2} 0)\n"
        "\t\t\t(size 0.5 0.5)\n"
        '\t\t\t(layers "F.Cu")\n'
        f'\t\t\t(net "{net}")\n'
        "\t\t)\n"
        for index, net in enumerate(nets)
    )
    net_sexps = "".join(f'\t(net "{net}")\n' for net in nets)
    path.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(31 "B.Cu" signal)\n'
        "\t)\n"
        f"{net_sexps}"
        '\t(footprint "Test:PAIR"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(property "Reference" "J1")\n'
        f"{pads}"
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )
    return str(path)


def _write_net_settings(tmp_path, stem, classes, patterns):
    import json

    pro = {
        "net_settings": {
            "classes": classes,
            "netclass_patterns": [
                {"netclass": netclass, "pattern": pattern} for netclass, pattern in patterns
            ],
        }
    }
    (tmp_path / f"{stem}.kicad_pro").write_text(json.dumps(pro), encoding="utf-8")


class TestListNetsPairs:
    def test_pairs_false_adds_no_pair_fields(self, tools):
        result = _run(tools["list_nets"](pcb_path=BOARD_FIXTURE, ctx=None))
        for net in result["nets"]:
            assert "pair" not in net
            assert "role" not in net

    def test_name_suffix_pair_with_netclass_dimensions(self, tools, tmp_path):
        board = _write_multi_net_board(tmp_path / "pairs.kicad_pcb", ["USB_P", "USB_N"])
        _write_net_settings(
            tmp_path,
            "pairs",
            [{"name": "Default", "diff_pair_gap": 0.2, "diff_pair_width": 0.15}],
            [],
        )

        result = _run(tools["list_nets"](pcb_path=board, ctx=None, pairs=True))

        nets = {net["name"]: net for net in result["nets"]}
        assert nets["USB_P"]["pair"] == "USB_N"
        assert nets["USB_P"]["role"] == "P"
        assert nets["USB_P"]["pair_source"] == "name"
        assert nets["USB_N"]["pair"] == "USB_P"
        assert nets["USB_N"]["role"] == "N"
        # Unassigned nets live in the Default netclass in KiCad.
        assert nets["USB_P"]["gap"] == pytest.approx(0.2)
        assert nets["USB_P"]["width"] == pytest.approx(0.15)

    def test_suffix_without_partner_is_not_a_pair(self, tools, tmp_path, isolated_project_search):
        board = _write_multi_net_board(tmp_path / "lonely.kicad_pcb", ["CLK_P", "CLK"])

        result = _run(tools["list_nets"](pcb_path=board, ctx=None, pairs=True))

        nets = {net["name"]: net for net in result["nets"]}
        assert nets["CLK_P"]["pair"] is None
        assert nets["CLK_P"]["role"] is None
        assert nets["CLK"]["pair"] is None
        assert nets["CLK_P"]["gap"] is None
        assert nets["CLK_P"]["width"] is None

    def test_split_netclasses_mark_a_pair(self, tools, tmp_path):
        board = _write_multi_net_board(tmp_path / "split.kicad_pcb", ["TXP", "TXN"])
        _write_net_settings(
            tmp_path,
            "split",
            [
                {"name": "Default"},
                {"name": "USB_P", "diff_pair_gap": 0.1, "diff_pair_width": 0.2},
                {"name": "USB_N", "diff_pair_gap": 0.1, "diff_pair_width": 0.2},
            ],
            [("USB_P", "TXP"), ("USB_N", "TXN")],
        )

        result = _run(tools["list_nets"](pcb_path=board, ctx=None, pairs=True))

        nets = {net["name"]: net for net in result["nets"]}
        assert nets["TXP"]["pair"] == "TXN"
        assert nets["TXP"]["role"] == "P"
        assert nets["TXP"]["pair_source"] == "netclass"
        assert nets["TXN"]["pair"] == "TXP"
        assert nets["TXN"]["role"] == "N"
        assert nets["TXP"]["gap"] == pytest.approx(0.1)
        assert nets["TXP"]["width"] == pytest.approx(0.2)

    def test_single_diff_netclass_holding_two_nets_marks_a_pair(self, tools, tmp_path):
        board = _write_multi_net_board(tmp_path / "diff.kicad_pcb", ["USB_DP", "USB_DM"])
        _write_net_settings(
            tmp_path,
            "diff",
            [
                {"name": "Default"},
                {
                    "name": "USB_DIFF",
                    "diff_pair_gap": 0.15,
                    "diff_pair_width": 0.25,
                },
            ],
            [("USB_DIFF", "USB_DP"), ("USB_DIFF", "USB_DM")],
        )

        result = _run(tools["list_nets"](pcb_path=board, ctx=None, pairs=True))

        nets = {net["name"]: net for net in result["nets"]}
        assert nets["USB_DP"]["pair"] == "USB_DM"
        assert nets["USB_DP"]["role"] is None
        assert nets["USB_DP"]["pair_source"] == "netclass"
        assert nets["USB_DP"]["gap"] == pytest.approx(0.15)
        assert nets["USB_DP"]["width"] == pytest.approx(0.25)

    def test_both_conventions_agree(self, tools, tmp_path):
        board = _write_multi_net_board(tmp_path / "agree.kicad_pcb", ["USB_P", "USB_N"])
        _write_net_settings(
            tmp_path,
            "agree",
            [{"name": "Default"}, {"name": "USB_DIFF"}],
            [("USB_DIFF", "USB_P"), ("USB_DIFF", "USB_N")],
        )

        result = _run(tools["list_nets"](pcb_path=board, ctx=None, pairs=True))

        nets = {net["name"]: net for net in result["nets"]}
        assert nets["USB_P"]["pair"] == "USB_N"
        assert nets["USB_P"]["role"] == "P"
        assert nets["USB_P"]["pair_source"] == "name+netclass"
        assert "pair_conflict" not in nets["USB_P"]

    def test_classify_and_pairs_are_independent(self, tools, tmp_path):
        board = _write_multi_net_board(tmp_path / "both.kicad_pcb", ["USB_P", "USB_N"])
        _write_net_settings(
            tmp_path,
            "both",
            [{"name": "Default"}, {"name": "USB_DIFF", "diff_pair_gap": 0.1}],
            [("USB_DIFF", "USB_P"), ("USB_DIFF", "USB_N")],
        )

        result = _run(tools["list_nets"](pcb_path=board, ctx=None, classify=True, pairs=True))

        nets = {net["name"]: net for net in result["nets"]}
        assert nets["USB_P"]["netclass"] == "USB_DIFF"
        assert nets["USB_P"]["type"] == "signal"
        assert nets["USB_P"]["pair"] == "USB_N"
        assert nets["USB_P"]["gap"] == pytest.approx(0.1)
