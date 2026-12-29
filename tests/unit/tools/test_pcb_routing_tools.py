"""
Unit tests for kcaa/tools/pcb_routing_tools.py (pcb_delete_tracks / pcb_delete_vias)
"""

import asyncio
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile

import pytest

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "../..", "unit", "tools", "fixtures")
FIXTURE_DIR = os.path.normpath(FIXTURE_DIR)
BOARD_FIXTURE = os.path.join(FIXTURE_DIR, "test_board.kicad_pcb")

# ── Segments/vias snippet ───────────────────────────────────────────────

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
\t(segment
\t\t(start 50.0 50.0)
\t\t(end 60.0 50.0)
\t\t(width 0.25)
\t\t(layer "B.Cu")
\t\t(net "NET_A")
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
\t(arc
\t\t(start 70.0 10.0)
\t\t(mid 70.4 10.3)
\t\t(end 71.0 10.6)
\t\t(width 0.25)
\t\t(layer "F.Cu")
\t\t(net "NET_A")
\t)
"""


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


class TestSegmentFields:
    """P2-3: ``_segment_fields`` must tolerate malformed numeric fields on a
    hand-edited board — a bad coordinate returns None (node skipped) instead
    of raising through the delete/route write paths."""

    def _node(self, *children):
        import sexpdata

        return [sexpdata.Symbol("segment"), *children]

    def _seg(self, start=(0.0, 0.0), end=(1.0, 1.0), width=0.2, layer="F.Cu", net=None):
        import sexpdata

        parts = [
            [sexpdata.Symbol("start"), start[0], start[1]],
            [sexpdata.Symbol("end"), end[0], end[1]],
            [sexpdata.Symbol("width"), width],
            [sexpdata.Symbol("layer"), layer],
        ]
        if net is not None:
            parts.append([sexpdata.Symbol("net"), net[0]])
        return self._node(*parts)

    def test_well_formed(self):
        from kcaa.tools.pcb_routing_tools import _segment_fields

        fields = _segment_fields(self._seg(net=("GND",)))
        assert fields == {
            "start": (0.0, 0.0),
            "end": (1.0, 1.0),
            "width": 0.2,
            "layer": "F.Cu",
            "net": "GND",
        }

    def test_kicad10_numberless_net(self):
        from kcaa.tools.pcb_routing_tools import _segment_fields

        fields = _segment_fields(self._seg(net=("GND",)))
        assert fields["net"] == "GND"

    def test_malformed_start_coordinate_returns_none(self):
        from kcaa.tools.pcb_routing_tools import _segment_fields

        node = self._seg()
        node[1][1] = "not-a-number"
        assert _segment_fields(node) is None

    def test_malformed_end_coordinate_returns_none(self):
        from kcaa.tools.pcb_routing_tools import _segment_fields

        node = self._seg()
        node[2][2] = None
        assert _segment_fields(node) is None

    def test_malformed_width_returns_none(self):
        from kcaa.tools.pcb_routing_tools import _segment_fields

        node = self._seg()
        node[3][1] = "wide"
        assert _segment_fields(node) is None

    def test_missing_required_fields_returns_none(self):
        from kcaa.tools.pcb_routing_tools import _segment_fields

        assert _segment_fields(self._seg(width=None)) is None

    def test_non_segment_node_returns_none(self):
        import sexpdata

        from kcaa.tools.pcb_routing_tools import _segment_fields

        assert _segment_fields([sexpdata.Symbol("via")]) is None
        assert _segment_fields("not-a-list") is None

    def test_field_order_not_assumed(self):
        import sexpdata

        from kcaa.tools.pcb_routing_tools import _segment_fields

        node = [
            sexpdata.Symbol("segment"),
            [sexpdata.Symbol("net"), "GND"],
            [sexpdata.Symbol("layer"), "F.Cu"],
            [sexpdata.Symbol("width"), 0.5],
            [sexpdata.Symbol("end"), 3.0, 4.0],
            [sexpdata.Symbol("start"), 1.0, 2.0],
        ]
        assert _segment_fields(node) == {
            "start": (1.0, 2.0),
            "end": (3.0, 4.0),
            "width": 0.5,
            "layer": "F.Cu",
            "net": "GND",
        }


class TestBareSymbolAtoms:
    def test_bare_net_reference_name_is_plain_str(self):
        """Reproduces #295: a bare (net GND) atom must not leak a Symbol."""
        import sexpdata

        from kcaa.tools.pcb_routing_tools import _get_net_name

        name = _get_net_name([sexpdata.Symbol("net"), sexpdata.Symbol("GND")])
        assert name == "GND"
        assert type(name) is str


def _get_tools() -> dict:
    from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools

    mock = _MockMCP()
    register_pcb_routing_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


@pytest.fixture
def board_with_tracks(tmp_path):
    """Copy base board and append segment/via entries."""
    dest = tmp_path / "board_with_tracks.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, dest)
    text = dest.read_text(encoding="utf-8")
    idx = text.rstrip().rfind(")")
    text = text[:idx] + _SEGMENTS_SNIPPET + text[idx:]
    dest.write_text(text, encoding="utf-8")
    return str(dest)


_CLEAR_BOARD = """(kicad_pcb
\t(version 20260206)
\t(generator "test")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(31 "B.Cu" signal)
\t\t(44 "Edge.Cuts" user)
\t)
\t(net "VCC")
\t(footprint "R"
\t\t(layer "F.Cu")
\t\t(at 30.0 30.0 0.0)
\t\t(property "Reference" "R1")
\t\t(pad "1" smd rect
\t\t\t(at -0.5 0.0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu" "F.Mask")
\t\t\t(net "VCC")
\t\t)
\t)
\t(footprint "C"
\t\t(layer "F.Cu")
\t\t(at 60.0 40.0 0.0)
\t\t(property "Reference" "C1")
\t\t(pad "1" smd rect
\t\t\t(at 0.0 -0.5)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu" "F.Mask")
\t\t\t(net "VCC")
\t\t)
\t)
\t(gr_rect
\t\t(start 20.0 20.0)
\t\t(end 70.0 60.0)
\t\t(stroke (width 0.1) (type solid))
\t\t(fill none)
\t\t(layer "Edge.Cuts")
\t)
)
"""

_CLEAR_PRO = """{
  "board": {
    "design_settings": {
      "rules": {
        "min_clearance": 0.2,
        "min_track_width": 0.2
      }
    }
  },
  "net_settings": {
    "classes": [
      {
        "name": "Default",
        "clearance": 0.2,
        "track_width": 0.25,
        "via_diameter": 0.6,
        "via_drill": 0.3
      }
    ]
  }
}
"""


def _route_pro_payload(clearance: float) -> dict:
    return {
        "board": {
            "design_settings": {
                "rules": {
                    "min_clearance": clearance,
                    "min_track_width": 0.2,
                }
            }
        },
        "net_settings": {
            "classes": [
                {
                    "name": "Default",
                    "clearance": clearance,
                    "track_width": 0.25,
                    "via_diameter": 0.6,
                    "via_drill": 0.3,
                }
            ]
        },
    }


def _no_pro_board(tmp_path, name: str = "no_pro") -> Path:
    board = tmp_path / f"{name}.kicad_pcb"
    board.write_text(_CLEAR_BOARD, encoding="utf-8")
    return board


def _clearance_blocked_board(tmp_path, name: str, project_clearance: float) -> str:
    board = tmp_path / f"{name}.kicad_pcb"
    text = _CLEAR_BOARD.replace('\t(net "VCC")\n', '\t(net "VCC")\n\t(net "OTHER")\n')
    block = (
        '\t(footprint "BLOCK"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 46.0 32.0 0.0)\n"
        '\t\t(property "Reference" "U1")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 4.0 4.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "OTHER")\n'
        "\t\t)\n"
        "\t)\n"
    )
    text = text.replace("\t(gr_rect", block + "\t(gr_rect")
    board.write_text(text, encoding="utf-8")
    board.with_suffix(".kicad_pro").write_text(
        json.dumps(_route_pro_payload(project_clearance)), encoding="utf-8"
    )
    return str(board)


def _min_edge_clearance_to_blocker(result: dict) -> float:
    from shapely.geometry import LineString, Point, box

    blocker = box(44.0, 30.0, 48.0, 34.0)
    distances = [
        LineString([(seg["x1"], seg["y1"]), (seg["x2"], seg["y2"])]).distance(blocker)
        - seg["width"] / 2.0
        for seg in result["segments"]
    ]
    distances.extend(
        Point(via["x"], via["y"]).distance(blocker) - via["diameter"] / 2.0
        for via in result.get("vias", [])
    )
    assert distances
    return min(distances)


_ROUND_CAP_TRACK_START = (40.0, 30.42338834764832)
_ROUND_CAP_TRACK_END = (41.0, 31.42338834764832)


def _round_cap_clearance_board(tmp_path, name: str = "round_cap", *, wall: bool = False) -> Path:
    """No-pro board whose direct route passes 0.1734 mm (true round-cap
    edge distance) from a 45-degree foreign track endpoint; the old
    flat-ended obstacle model saw 0.21 mm and routed straight through it.

    The tiny anchor pad pins the foreign track endpoint so the PNS cannot
    simply shove the track away; with ``wall=True`` a foreign-net pad spans
    the board vertically so no compliant route exists.
    """
    if wall:
        extra = (
            '\t(footprint "WALL"\n'
            '\t\t(layer "F.Cu")\n'
            "\t\t(at 40.0 30.0 0.0)\n"
            '\t\t(property "Reference" "U1")\n'
            '\t\t(pad "1" smd rect\n'
            "\t\t\t(at 0.0 0.0)\n"
            "\t\t\t(size 2.0 30.0)\n"
            '\t\t\t(layers "F.Cu" "F.Mask")\n'
            '\t\t\t(net "OBS")\n'
            "\t\t)\n"
            "\t)\n"
        )
    else:
        extra = (
            '\t(footprint "ANCHOR"\n'
            '\t\t(layer "F.Cu")\n'
            "\t\t(at 40.0 30.42338834764832 0.0)\n"
            '\t\t(property "Reference" "U1")\n'
            '\t\t(pad "1" smd rect\n'
            "\t\t\t(at 0.0 0.0)\n"
            "\t\t\t(size 0.02 0.02)\n"
            '\t\t\t(layers "F.Cu" "F.Mask")\n'
            '\t\t\t(net "OBS")\n'
            "\t\t)\n"
            "\t)\n"
            "\t(segment (start 40.0 30.42338834764832) "
            "(end 41.0 31.42338834764832) "
            '(width 0.25) (layer "F.Cu") (net "OBS"))\n'
        )
    board = tmp_path / f"{name}.kicad_pcb"
    board.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "test")\n'
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(31 "B.Cu" signal)\n'
        '\t\t(44 "Edge.Cuts" user)\n'
        "\t)\n"
        '\t(footprint "R"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 30.0 30.0 0.0)\n"
        '\t\t(property "Reference" "R1")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 0.5 0.5)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "SIG")\n'
        "\t\t)\n"
        "\t)\n"
        '\t(footprint "C"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 50.0 30.0 0.0)\n"
        '\t\t(property "Reference" "C1")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 0.5 0.5)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "SIG")\n'
        "\t\t)\n"
        "\t)\n"
        f"{extra}"
        "\t(gr_rect\n"
        "\t\t(start 20.0 20.0)\n"
        "\t\t(end 60.0 40.0)\n"
        "\t\t(stroke (width 0.1) (type solid))\n"
        "\t\t(fill none)\n"
        '\t\t(layer "Edge.Cuts")\n'
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )
    return board


def _min_clearance_to_round_track(
    result: dict,
    start: tuple[float, float],
    end: tuple[float, float],
    width: float,
) -> float:
    """Edge-to-edge distance from result copper to a round-capped track."""
    from shapely.geometry import LineString

    obstacle = LineString([start, end]).buffer(width / 2.0, cap_style="round", quad_segs=512)
    distances = [
        LineString([(seg["x1"], seg["y1"]), (seg["x2"], seg["y2"])])
        .buffer(seg["width"] / 2.0, cap_style="round", quad_segs=512)
        .distance(obstacle)
        for seg in result["segments"]
    ]
    assert distances
    return min(distances)


def _mcp_result_payload(result) -> dict:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        return data
    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"unexpected MCP call result: {result!r}")


@pytest.fixture
def routable_board(tmp_path):
    """Minimal 2-pad single-layer board with no obstacles between them,
    plus a matching .kicad_pro (clearance resolution needs the project
    file's design rules)."""
    dest = tmp_path / "routing.kicad_pcb"
    dest.write_text(_CLEAR_BOARD, encoding="utf-8")
    pro = tmp_path / "routing.kicad_pro"
    pro.write_text(_CLEAR_PRO, encoding="utf-8")
    return str(dest)


@pytest.fixture
def crossing_board(tmp_path):
    """routable_board plus one foreign-net GND track crossing the direct
    pad-to-pad line — the shove-persistence fixture (the route between
    R1.1 and C1.1 crosses it at (43.75, 30)).

    The track is a 45-degree-family segment: P1-1 forbids writing
    arbitrary-angle copper, and a shove of an off-family track could
    never snap back onto the family — it would be promoted instead of
    shoved.  A family-angle track is the fixture that actually exercises
    the shove write path."""
    dest = tmp_path / "crossing.kicad_pcb"
    text = _CLEAR_BOARD.replace('\t(net "VCC")\n', '\t(net "VCC")\n\t(net "GND")\n')
    seg = '\t(segment (start 40.0 25.0) (end 55.0 40.0) (width 0.25) (layer "F.Cu") (net "GND"))\n'
    text = text.rstrip()[:-1] + seg + ")"
    dest.write_text(text, encoding="utf-8")
    pro = tmp_path / "crossing.kicad_pro"
    pro.write_text(_CLEAR_PRO, encoding="utf-8")
    return str(dest)


@pytest.fixture
def parallel_board(tmp_path):
    """routable_board with the pads level plus one foreign-net GND track
    running parallel just below the direct pad-to-pad line.

    A track that *crosses* the route can only be shoved by walking round
    a route endpoint — through that endpoint's pad — so the engine
    correctly detours it instead.  A parallel intruder is pushed straight
    sideways and exercises the shove write path without touching pad
    copper.
    """
    dest = tmp_path / "parallel.kicad_pcb"
    text = _CLEAR_BOARD.replace("(at 60.0 40.0 0.0)", "(at 60.0 30.5 0.0)")
    text = text.replace('\t(net "VCC")\n', '\t(net "VCC")\n\t(net "GND")\n')
    seg = '\t(segment (start 35.0 30.2) (end 55.0 30.2) (width 0.25) (layer "F.Cu") (net "GND"))\n'
    text = text.rstrip()[:-1] + seg + ")"
    dest.write_text(text, encoding="utf-8")
    pro = tmp_path / "parallel.kicad_pro"
    pro.write_text(_CLEAR_PRO, encoding="utf-8")
    return str(dest)


@pytest.fixture
def two_layer_same_net_board(tmp_path):
    """Two-layer route A1(F.Cu) -> via(40,30) -> C1(B.Cu).  On B.Cu a
    foreign GND track runs just below the route and a route-net VCC track
    sits on the far side of it.

    A shove that only clears the route lands the GND track between the two
    route-net copper pieces; without the route-net view it silently
    violates (or overlaps) the VCC track.  The starting board itself is
    legal (GND/VCC gap 0.3 mm, route/GND touch in the routing envelope).
    """
    dest = tmp_path / "two_layer_same_net.kicad_pcb"
    dest.write_text(
        """(kicad_pcb
	(version 20260206)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(31 "B.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "VCC")
	(net "GND")
	(footprint "R"
		(layer "F.Cu")
		(at 30.0 30.0 0.0)
		(property "Reference" "A1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "C"
		(layer "B.Cu")
		(at 60.0 30.5 0.0)
		(property "Reference" "C1")
		(pad "1" smd rect
			(at 0.0 -0.5)
			(size 0.5 0.5)
			(layers "B.Cu" "B.Mask")
			(net "VCC")
		)
	)
	(segment (start 45.0 30.7) (end 55.0 30.7) (width 0.2) (layer "B.Cu") (net "VCC"))
	(segment (start 45.0 30.2) (end 55.0 30.2) (width 0.2) (layer "B.Cu") (net "GND"))
	(gr_rect
		(start 20.0 20.0)
		(end 70.0 60.0)
		(stroke (width 0.1) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
""",
        encoding="utf-8",
    )
    pro = tmp_path / "two_layer_same_net.kicad_pro"
    pro.write_text(
        json.dumps(
            {
                "board": {
                    "design_settings": {
                        "rules": {
                            "min_clearance": 0.2,
                            "min_track_width": 0.2,
                            "min_via_size": 0.5,
                            "min_through_drill": 0.25,
                        }
                    }
                },
                "net_settings": {
                    "classes": [
                        {
                            "name": "Default",
                            "clearance": 0.2,
                            "track_width": 0.25,
                            "via_diameter": 0.6,
                            "via_drill": 0.3,
                        }
                    ],
                    "netclass_patterns": [],
                },
            }
        ),
        encoding="utf-8",
    )
    return str(dest)


def _run(coro):
    """Run a tool call and normalize the MCP content return to a dict.

    ``pcb_route_pad_to_pad`` returns ``(json_text, Image)`` content
    blocks (image dropped here — asserted separately via ``_run_raw``)
    or bare JSON text; other tools return plain dicts."""
    result = asyncio.run(coro)
    if isinstance(result, tuple):
        result = result[0]
    if isinstance(result, str):
        result = json.loads(result)
    return result


def _run_raw(coro):
    """Run a tool call and return the raw MCP content untouched."""
    return asyncio.run(coro)


def _png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "expected a PNG payload"
    return struct.unpack(">II", data[16:24])


class TestPcbDeleteTracks:
    def test_empty_list_is_noop(self, tools, board_with_tracks):
        result = _run(tools["pcb_delete_tracks"](pcb_path=board_with_tracks, segments=[], ctx=None))
        assert result["deleted_count"] == 0
        assert result["backup_path"] is None

    def test_delete_single_segment(self, tools, board_with_tracks):
        result = _run(
            tools["pcb_delete_tracks"](
                pcb_path=board_with_tracks,
                segments=[{"x1": 30.0, "y1": 10.0, "x2": 40.0, "y2": 10.0}],
                ctx=None,
            )
        )
        assert result["deleted_count"] == 1
        assert result["backup_path"] is not None

    def test_delete_two_segments(self, tools, board_with_tracks):
        result = _run(
            tools["pcb_delete_tracks"](
                pcb_path=board_with_tracks,
                segments=[
                    {"x1": 10.0, "y1": 20.0, "x2": 20.0, "y2": 20.0},
                    {"x1": 30.0, "y1": 10.0, "x2": 40.0, "y2": 10.0},
                ],
                ctx=None,
            )
        )
        assert result["deleted_count"] == 2

    def test_not_found_reported(self, tools, board_with_tracks):
        result = _run(
            tools["pcb_delete_tracks"](
                pcb_path=board_with_tracks,
                segments=[{"x1": 99.0, "y1": 99.0, "x2": 100.0, "y2": 100.0}],
                ctx=None,
            )
        )
        assert result["deleted_count"] == 0
        assert len(result.get("not_found", [])) >= 1

    def test_layer_filter_does_not_match_other_layer(self, tools, board_with_tracks):
        """Segment on F.Cu should not be deleted when filtering for B.Cu."""
        result = _run(
            tools["pcb_delete_tracks"](
                pcb_path=board_with_tracks,
                segments=[{"x1": 10.0, "y1": 20.0, "x2": 20.0, "y2": 20.0, "layer": "B.Cu"}],
                ctx=None,
            )
        )
        # VCC segment (10,20)→(20,20) is on F.Cu, not B.Cu → not found
        assert result["deleted_count"] == 0
        assert len(result.get("not_found", [])) >= 1

    def test_layer_filter_matches_correct_layer(self, tools, board_with_tracks):
        """Segment on B.Cu should be deleted when filtering for B.Cu."""
        result = _run(
            tools["pcb_delete_tracks"](
                pcb_path=board_with_tracks,
                segments=[{"x1": 50.0, "y1": 50.0, "x2": 60.0, "y2": 50.0, "layer": "B.Cu"}],
                ctx=None,
            )
        )
        assert result["deleted_count"] == 1
        assert result["backup_path"] is not None

    def test_delete_arc_node_by_endpoints(self, tools, board_with_tracks):
        """Arc track nodes delete by their start/end endpoints: the router
        reported rounded corners as x1/y1..x2/y2, so callers pass exactly
        the arc's two ends (regression: the old collector only scanned
        ``(segment ...)`` nodes and reported arcs not_found)."""
        result = _run(
            tools["pcb_delete_tracks"](
                pcb_path=board_with_tracks,
                segments=[{"x1": 70.0, "y1": 10.0, "x2": 71.0, "y2": 10.6}],
                ctx=None,
            )
        )
        assert result["deleted_count"] == 1
        assert result["matched_count"] == 1
        assert result["backup_path"] is not None
        # The arc is gone from the file; the straight segments survive.
        text = open(board_with_tracks, encoding="utf-8").read()
        assert "(start 70.0 10.0)" not in text
        assert "(start 10.0 20.0)" in text

    def test_arc_endpoints_reversed_still_match(self, tools, board_with_tracks):
        """Endpoint order is irrelevant for arcs, same as segments."""
        result = _run(
            tools["pcb_delete_tracks"](
                pcb_path=board_with_tracks,
                segments=[{"x1": 71.0, "y1": 10.6, "x2": 70.0, "y2": 10.0}],
                ctx=None,
            )
        )
        assert result["deleted_count"] == 1
        assert len(result.get("not_found", [])) == 0


class TestPcbDeleteVias:
    def test_empty_list_is_noop(self, tools, board_with_tracks):
        result = _run(tools["pcb_delete_vias"](pcb_path=board_with_tracks, vias=[], ctx=None))
        assert result["deleted_count"] == 0
        assert result["backup_path"] is None

    def test_delete_single_via(self, tools, board_with_tracks):
        result = _run(
            tools["pcb_delete_vias"](
                pcb_path=board_with_tracks,
                vias=[{"x": 20.0, "y": 20.0}],
                ctx=None,
            )
        )
        assert result["deleted_count"] == 1
        assert result["backup_path"] is not None

    def test_delete_multiple_vias(self, tools, board_with_tracks):
        result = _run(
            tools["pcb_delete_vias"](
                pcb_path=board_with_tracks,
                vias=[{"x": 20.0, "y": 20.0}, {"x": 35.0, "y": 10.0}],
                ctx=None,
            )
        )
        assert result["deleted_count"] == 2

    def test_not_found_reported(self, tools, board_with_tracks):
        result = _run(
            tools["pcb_delete_vias"](
                pcb_path=board_with_tracks,
                vias=[{"x": 99.0, "y": 99.0}],
                ctx=None,
            )
        )
        assert result["deleted_count"] == 0
        assert len(result["not_found"]) >= 1


class TestModelVisionGate:
    """KICAD_MCP_SUPPORTS_VISION parsing (image blocks at the source)."""

    def _vision(self):
        from kcaa.utils.config import model_supports_vision

        return model_supports_vision()

    def test_defaults_to_vision_when_unset(self, monkeypatch):
        monkeypatch.delenv("KICAD_MCP_SUPPORTS_VISION", raising=False)
        assert self._vision() is True

    def test_explicit_disabled_values(self, monkeypatch):
        for value in ("0", "false", "no", "off"):
            monkeypatch.setenv("KICAD_MCP_SUPPORTS_VISION", value)
            assert self._vision() is False, value

    def test_enabled_values(self, monkeypatch):
        for value in ("1", "true", "yes"):
            monkeypatch.setenv("KICAD_MCP_SUPPORTS_VISION", value)
            assert self._vision() is True, value


class TestPcbRouteOptions:
    """pcb_route_pad_to_pad: options dict + mitered45 default."""

    def _route(self, tools, board, options=None, **kwargs):
        return _run(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
                options=options,
                **kwargs,
            )
        )

    def test_manual_pad_to_pad_clearance_default_and_explicit_propagation(
        self, tools, routable_board, monkeypatch
    ):
        """Manual pad-to-pad keeps ``RouteRequest.clearance=None`` by
        default (design-rule lookup) and forwards an explicit clearance."""
        from kcaa.router.router import RouteRequest
        from kcaa.tools import pcb_routing_tools as routing_tools

        calls: list[RouteRequest] = []
        real = routing_tools.auto_route_pair

        def spy(req, *args, **kwargs):
            calls.append(req)
            return real(req, *args, **kwargs)

        monkeypatch.setattr(routing_tools, "auto_route_pair", spy)
        default = self._route(tools, routable_board, dry_run=True)
        assert "error" not in default, default
        assert len(calls) == 1
        assert calls[0].clearance is None

        explicit = self._route(tools, routable_board, dry_run=True, clearance=0.3)
        assert "error" not in explicit, explicit
        assert len(calls) == 2
        assert calls[1].clearance == pytest.approx(0.3)

    def test_options_none_defaults_to_mitered45(self, tools, routable_board):
        """Omitting ``options`` routes with the fixed mitered45 corner
        shape: the unobstructed single-layer PNS skeleton emits plain
        0/45/90 segments, no arcs."""
        result = self._route(tools, routable_board)
        assert "error" not in result
        assert result["corner_mode"] == "mitered45"
        assert result["algorithm"] == "pns"
        assert result["segment_count"] > 0
        assert result["arc_count"] == 0
        assert result["arcs"] == []

    def test_options_layer_hint_accepted_via_options(self, tools, routable_board):
        """v3: ``layer_hint`` moved into ``options``.  On an SMD-pad
        fixture the hint is accepted without error and the route lands on
        the fixed copper layer ("F.Cu") — no top-level layer_hint exists
        anymore."""
        result = self._route(tools, routable_board, options={"layer_hint": "F.Cu"})
        assert "error" not in result
        assert result["layers_used"] == ["F.Cu"]
        assert "layer_hint" not in result

    def test_options_corner_mode_ignored_fixed_mitered45(self, tools, routable_board):
        """Corner mode is NOT an options knob: passing it is harmless
        and the route still emits straight segments only (the fixed
        mitered45 corner shape)."""
        result = self._route(tools, routable_board, options={"corner_mode": "mitered45"})
        assert "error" not in result
        assert result["corner_mode"] == "mitered45"
        assert result["segment_count"] > 0
        assert result["arc_count"] == 0
        assert result["arcs"] == []

    def test_dry_run_skips_write_and_echoes(self, tools, routable_board):
        """dry_run=True routes and returns the full result but leaves the
        PCB byte-identical (no reload, no .bak); a follow-up dry_run=False
        on the same board writes (file changes)."""
        before = open(routable_board, "rb").read()
        dry = self._route(tools, routable_board, dry_run=True)
        assert "error" not in dry
        assert dry["dry_run"] is True
        assert dry["segment_count"] > 0
        assert dry["backup_path"] is None
        assert "waypoint_violated" in dry
        assert "violated_waypoints" in dry
        assert "via_sites" in dry
        assert open(routable_board, "rb").read() == before

        wet = self._route(tools, routable_board, dry_run=False)
        assert "error" not in wet
        assert wet["dry_run"] is False
        assert wet["segment_count"] > 0
        assert wet["backup_path"] is not None
        assert open(routable_board, "rb").read() != before


class TestManualExplicitClearance:
    """Issue #561: manual pad-to-pad explicit clearance floor/fallback."""

    _BASE_ARGS = {
        "ref_a": "R1",
        "pad_a": "1",
        "ref_b": "C1",
        "pad_b": "1",
        "net": "VCC",
        "ctx": None,
    }

    def _call(self, tools, board, **kwargs):
        params = dict(self._BASE_ARGS, pcb_path=board)
        params.update(kwargs)
        return _run(tools["pcb_route_pad_to_pad"](**params))

    @pytest.mark.parametrize("algorithm", ["pns", "astar"])
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_no_pro_board_routes_with_width_and_clearance(
        self, tools, tmp_path, isolated_project_search, algorithm, dry_run
    ):
        from kcaa.router.length import pads_connected

        board = _no_pro_board(tmp_path, name=f"no_pro_{algorithm}_{dry_run}")
        assert not board.with_suffix(".kicad_pro").exists()
        before = board.read_bytes()
        result = self._call(
            tools,
            str(board),
            width=0.25,
            algorithm=algorithm,
            dry_run=dry_run,
            clearance=0.2,
        )
        assert "error" not in result, result
        assert result["algorithm"] == algorithm
        assert result["segment_count"] > 0
        assert result["dry_run"] is dry_run
        if dry_run:
            assert result["backup_path"] is None
            assert board.read_bytes() == before
            assert not os.path.exists(str(board) + ".bak")
        else:
            assert result["backup_path"] is not None
            assert Path(result["backup_path"]).read_bytes() == before
            assert board.read_bytes() != before
            assert pads_connected(str(board), "VCC", ("R1", "1"), ("C1", "1")) is True

    def test_no_pro_board_explicit_clearance_governs_route_geometry(
        self, tools, tmp_path, isolated_project_search
    ):
        board = _clearance_blocked_board(tmp_path, name="no_pro_blocked", project_clearance=0.2)
        Path(board).with_suffix(".kicad_pro").unlink()
        result = self._call(
            tools,
            board,
            width=0.2,
            algorithm="pns",
            clearance=0.3,
        )
        assert "error" not in result, result
        assert _min_edge_clearance_to_blocker(result) >= 0.28

    def test_no_pro_board_without_clearance_stays_actionable(
        self, tools, tmp_path, isolated_project_search
    ):
        board = _no_pro_board(tmp_path, name="no_pro_missing")
        before = board.read_bytes()
        result = self._call(tools, str(board), width=0.25, algorithm="pns")
        assert "error" in result, result
        msg = result["error"]
        assert "Cannot determine clearance" in msg
        assert "clearance=" in msg
        assert "pcb_route_pad_to_pad" in msg
        assert "pcb_route_points" in msg
        assert "options.clearance_mm" in msg
        assert "pcb_route_plan" in msg
        assert "pcb_route_replan" in msg
        assert board.read_bytes() == before
        assert not os.path.exists(str(board) + ".bak")

    @pytest.mark.parametrize(
        ("project_clearance", "explicit_clearance"),
        [(0.2, 0.3), (0.2, 0.1)],
    )
    def test_project_rules_and_explicit_clearance_use_max(
        self, tools, tmp_path, project_clearance, explicit_clearance
    ):
        board = _clearance_blocked_board(
            tmp_path, name=f"precedence_{explicit_clearance}", project_clearance=project_clearance
        )
        result = self._call(
            tools,
            board,
            width=0.2,
            algorithm="pns",
            clearance=explicit_clearance,
        )
        assert "error" not in result, result
        expected = max(project_clearance, explicit_clearance)
        assert _min_edge_clearance_to_blocker(result) >= expected - 0.02

    @pytest.mark.parametrize(
        "pro_text",
        [
            "{not valid json",
            json.dumps({"board": {"design_settings": {"rules": {"min_clearance": "oops"}}}}),
        ],
    )
    def test_malformed_project_with_explicit_clearance_fails_loudly(
        self, tools, tmp_path, pro_text
    ):
        board = _no_pro_board(tmp_path, name="malformed")
        board.with_suffix(".kicad_pro").write_text(pro_text, encoding="utf-8")
        before = board.read_bytes()
        result = self._call(
            tools,
            str(board),
            width=0.25,
            algorithm="pns",
            clearance=0.2,
        )
        assert "error" in result, result
        assert "project file is malformed" in result["error"]
        assert board.read_bytes() == before
        assert not os.path.exists(str(board) + ".bak")

    def test_missing_design_rules_section_uses_explicit_clearance(
        self, tools, tmp_path, isolated_project_search
    ):
        from kcaa.router.length import pads_connected

        board = _no_pro_board(tmp_path, name="missing_rules")
        board.with_suffix(".kicad_pro").write_text(
            json.dumps({"net_settings": {}}), encoding="utf-8"
        )
        before = board.read_bytes()
        result = self._call(
            tools,
            str(board),
            width=0.25,
            algorithm="pns",
            clearance=0.2,
        )
        assert "error" not in result, result
        assert result["segment_count"] > 0
        assert board.read_bytes() != before
        assert pads_connected(str(board), "VCC", ("R1", "1"), ("C1", "1")) is True

    @pytest.mark.parametrize("bad", [0, -0.1, float("nan"), float("inf"), True, False, "0.2"])
    def test_invalid_clearance_rejected_before_lock_or_write(
        self, tools, routable_board, monkeypatch, bad
    ):
        from kcaa.tools import pcb_routing_tools as routing_tools

        def _fail_lock(*args, **kwargs):
            raise AssertionError("invalid clearance must be rejected before board lock")

        monkeypatch.setattr(routing_tools, "route_lock_for", _fail_lock)
        before = Path(routable_board).read_bytes()
        result = self._call(
            tools,
            routable_board,
            width=0.2,
            algorithm="pns",
            clearance=bad,
        )
        assert "error" in result, result
        assert "clearance must be a positive finite number" in result["error"]
        assert Path(routable_board).read_bytes() == before
        assert not os.path.exists(routable_board + ".bak")


class TestManualExplicitClearanceRoundCap:
    """Issue #568: explicit clearance must cover round track end caps."""

    _BASE_ARGS = {
        "ref_a": "R1",
        "pad_a": "1",
        "ref_b": "C1",
        "pad_b": "1",
        "net": "SIG",
        "ctx": None,
    }

    def _call(self, tools, board, **kwargs):
        params = dict(self._BASE_ARGS, pcb_path=str(board))
        params.update(kwargs)
        return _run(tools["pcb_route_pad_to_pad"](**params))

    def test_no_pro_explicit_clearance_enforced_against_track_round_cap(
        self, tools, tmp_path, isolated_project_search
    ):
        board = _round_cap_clearance_board(tmp_path)
        assert not board.with_suffix(".kicad_pro").exists()
        before = board.read_bytes()
        result = self._call(tools, board, width=0.25, algorithm="pns", clearance=0.2)
        assert "error" not in result, result
        assert result.get("shoved") == []
        clearance = _min_clearance_to_round_track(
            result, _ROUND_CAP_TRACK_START, _ROUND_CAP_TRACK_END, 0.25
        )
        assert clearance >= 0.2 - 1e-6, result
        assert board.read_bytes() != before
        assert result["backup_path"] is not None

    def test_impossible_route_fails_structured_and_writes_nothing(
        self, tools, tmp_path, isolated_project_search
    ):
        board = _round_cap_clearance_board(tmp_path, name="round_cap_wall", wall=True)
        before = board.read_bytes()
        result = self._call(tools, board, width=0.25, algorithm="pns", clearance=0.2)
        assert "error" in result, result
        assert "No obstacle-avoiding path" in result["error"]
        assert board.read_bytes() == before
        assert not os.path.exists(str(board) + ".bak")


class TestManualClearanceMcpBoundary:
    """The real server schema advertises optional clearance and calls it."""

    def test_schema_and_mcp_call_admit_optional_clearance(
        self, tmp_path, isolated_project_search, monkeypatch
    ):
        from fastmcp import Client

        from kcaa.server import create_server

        monkeypatch.delenv("KICAD_MCP_PROFILE", raising=False)
        board = _no_pro_board(tmp_path, name="mcp_clearance")
        before = board.read_bytes()

        async def scenario():
            server = create_server(profile="plugin")
            listed = {tool.name: tool for tool in await server.list_tools()}
            for name in ("pcb_route_pad_to_pad", "pcb_route_points"):
                schema = listed[name].to_mcp_tool().inputSchema
                assert "clearance" not in schema.get("required", [])
                prop = schema["properties"]["clearance"]
                branches = prop.get("anyOf") or prop.get("oneOf") or [prop]
                types = {branch.get("type") for branch in branches}
                assert {"number", "null"} <= types, (name, prop)
                assert prop.get("default", "missing") is None, (name, prop)

            async with Client(server) as client:
                pad_result = await client.call_tool(
                    "pcb_route_pad_to_pad",
                    {
                        "pcb_path": str(board),
                        "ref_a": "R1",
                        "pad_a": "1",
                        "ref_b": "C1",
                        "pad_b": "1",
                        "net": "VCC",
                        "width": 0.25,
                        "algorithm": "pns",
                        "clearance": 0.2,
                        "dry_run": True,
                    },
                )
                pad_payload = _mcp_result_payload(pad_result)
                assert "error" not in pad_payload, pad_payload
                assert pad_payload["segment_count"] > 0
                assert pad_payload["dry_run"] is True

                points_result = await client.call_tool(
                    "pcb_route_points",
                    {
                        "pcb_path": str(board),
                        "net": "VCC",
                        "start": {"x": 29.5, "y": 30.0, "layer": "F.Cu"},
                        "end": {"x": 60.0, "y": 39.5, "layer": "F.Cu"},
                        "width": 0.25,
                        "algorithm": "pns",
                        "clearance": 0.2,
                        "dry_run": True,
                    },
                )
                points_payload = _mcp_result_payload(points_result)
                assert "error" not in points_payload, points_payload
                assert points_payload["segment_count"] > 0

        asyncio.run(scenario())
        assert board.read_bytes() == before
        assert not os.path.exists(str(board) + ".bak")

    def test_mcp_boundary_rejects_bool_and_string_zero_structured(
        self, tmp_path, routable_board, isolated_project_search, monkeypatch
    ):
        from fastmcp import Client
        from fastmcp.exceptions import ToolError

        from kcaa.server import create_server

        monkeypatch.delenv("KICAD_MCP_PROFILE", raising=False)
        board = _no_pro_board(tmp_path, name="mcp_boundary")
        before = board.read_bytes()
        project_before = Path(routable_board).read_bytes()

        calls = {
            "pcb_route_pad_to_pad": {
                "pcb_path": str(board),
                "ref_a": "R1",
                "pad_a": "1",
                "ref_b": "C1",
                "pad_b": "1",
                "net": "VCC",
                "width": 0.25,
                "algorithm": "pns",
                "dry_run": True,
            },
            "pcb_route_points": {
                "pcb_path": str(board),
                "net": "VCC",
                "start": {"x": 29.5, "y": 30.0, "layer": "F.Cu"},
                "end": {"x": 60.0, "y": 39.5, "layer": "F.Cu"},
                "width": 0.25,
                "algorithm": "pns",
                "dry_run": True,
            },
        }

        async def scenario():
            server = create_server(profile="plugin")
            async with Client(server) as client:
                for name, base in calls.items():
                    for invalid in (True, False, "0.2"):
                        with pytest.raises(ToolError) as excinfo:
                            await client.call_tool(name, {**base, "clearance": invalid})
                        msg = str(excinfo.value)
                        assert "clearance" in msg, (name, invalid, msg)
                        assert (
                            "validation error" in msg.lower()
                            or "Input should be a valid number" in msg
                        ), (name, invalid, msg)

                    zero_result = await client.call_tool(name, {**base, "clearance": 0})
                    zero_payload = _mcp_result_payload(zero_result)
                    assert "clearance must be a positive finite number" in zero_payload.get(
                        "error", ""
                    ), (name, zero_payload)

                for name, base in calls.items():
                    project_call = dict(base, pcb_path=routable_board)
                    for clearance_arg in ({}, {"clearance": None}):
                        result = await client.call_tool(name, {**project_call, **clearance_arg})
                        payload = _mcp_result_payload(result)
                        assert "error" not in payload, (
                            name,
                            clearance_arg,
                            payload,
                        )
                        assert payload["segment_count"] > 0
                        assert payload["dry_run"] is True

        asyncio.run(scenario())
        assert board.read_bytes() == before
        assert Path(routable_board).read_bytes() == project_before
        assert not os.path.exists(str(board) + ".bak")
        assert not os.path.exists(routable_board + ".bak")


class TestPcbRouteStrategy:
    """pcb_route_pad_to_pad: strategy is fixed (shove) and echoed as a
    constant; render/PNG behaviour is covered under vision default."""

    def _route(self, tools, board, options=None, algorithm="pns", **kwargs):
        return _run(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm=algorithm,
                options=options,
                **kwargs,
            )
        )

    def test_v3_top_level_defaults_match_old_behavior(self, tools, routable_board):
        """v3: with no top-level knobs and ``options=None`` the call
        behaves exactly like the old default: strategy shove (the fixed
        choice — the ``auto`` default was identical), no dry_run, no
        waypoints (empty via_sites), mitered45 corners, algorithm pns."""
        result = self._route(tools, routable_board)
        assert "error" not in result
        assert result["strategy"] == "shove"
        assert result["dry_run"] is False
        assert result["via_sites"] == []
        assert result["corner_mode"] == "mitered45"
        assert result["algorithm"] == "pns"

    def test_strategy_default_echoes_shove_with_route_png(self, tools, routable_board):
        """No options: strategy echoes "shove", and the JSON envelope
        never carries a ``route_png`` key — the render rides the image
        content block (bytes smoke-checked below), never a temp path."""
        result = self._route(tools, routable_board)
        assert "error" not in result
        assert result["strategy"] == "shove"
        assert "route_png" not in result


class TestAlgorithmDefaultByVision:
    """pcb_route_pad_to_pad algorithm defaults track the calling model:
    vision-capable -> pns, text-only -> astar; an explicit value wins."""

    def _route(self, tools, board, **kwargs):
        return _run(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                **kwargs,
            )
        )

    def test_vision_model_defaults_to_pns(self, tools, routable_board, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_SUPPORTS_VISION", "1")
        result = self._route(tools, routable_board)
        assert "error" not in result
        assert result["algorithm"] == "pns"

    def test_text_model_defaults_to_astar(self, tools, routable_board, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_SUPPORTS_VISION", "0")
        result = self._route(tools, routable_board)
        assert "error" not in result
        assert result["algorithm"] == "astar"

    def test_explicit_algorithm_wins_over_vision(self, tools, routable_board, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_SUPPORTS_VISION", "1")
        result = self._route(tools, routable_board, algorithm="astar")
        assert "error" not in result
        assert result["algorithm"] == "astar"
        assert "candidates" not in result
        assert "candidates_png" not in result
        assert result["segment_count"] > 0
        assert result["via_count"] == 0

    def test_route_png_always_present_and_existing(self, tools, routable_board, monkeypatch):
        """With rendering enabled (KICAD_MCP_RENDER_ROUTE_PNG=1) the
        successful single route renders real PNG bytes delivered as the
        image content block (no temp file; nothing on disk), and the
        JSON envelope carries no ``route_png`` key."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        from fastmcp.utilities.types import Image

        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=routable_board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
            )
        )
        assert isinstance(raw, tuple) and len(raw) == 2
        payload = json.loads(raw[0])
        assert "error" not in payload
        assert "route_png" not in payload  # render rides the image block
        image = raw[1]
        assert isinstance(image, Image)
        assert image.data[:8] == b"\x89PNG\r\n\x1a\n"
        assert len(image.data) > 0

    def test_route_png_rendered_in_dry_run_too(self, tools, routable_board, monkeypatch):
        """dry_run skips only the PCB write; with rendering enabled the
        render still fires (in memory, nothing written to disk)."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        from fastmcp.utilities.types import Image

        before = open(routable_board, "rb").read()
        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=routable_board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
                dry_run=True,
            )
        )
        assert isinstance(raw, tuple) and len(raw) == 2
        payload = json.loads(raw[0])
        assert "error" not in payload
        assert payload["dry_run"] is True
        assert "route_png" not in payload
        assert isinstance(raw[1], Image)
        assert raw[1].data[:8] == b"\x89PNG\r\n\x1a\n"
        assert open(routable_board, "rb").read() == before

    def test_success_returns_image_content_block(self, tools, routable_board, monkeypatch):
        """The tool result carries (json_text, Image): the rendered route
        PNG as an image content block — the plugin splits it into the
        ``_image`` field the VLM actually sees (a path alone is never
        relayed as image data)."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        from fastmcp.utilities.types import Image

        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=routable_board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
            )
        )
        assert isinstance(raw, tuple) and len(raw) == 2
        payload = json.loads(raw[0])
        assert "error" not in payload
        assert payload["strategy"] == "shove"
        image = raw[1]
        assert isinstance(image, Image)
        assert image.data[:8] == b"\x89PNG\r\n\x1a\n"

    def test_success_omits_image_block_for_text_only_model(
        self, tools, routable_board, monkeypatch
    ):
        """A text-only model (plugin sets KICAD_MCP_SUPPORTS_VISION=0)
        must receive the bare JSON text — no image content block, no
        PNG payload — instead of a block the client has to strip."""
        monkeypatch.setenv("KICAD_MCP_SUPPORTS_VISION", "0")
        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=routable_board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
            )
        )
        assert isinstance(raw, str), f"expected a bare text block, got {type(raw).__name__}"
        payload = json.loads(raw)
        assert "error" not in payload
        assert payload["strategy"] == "shove"
        assert "route_png" not in payload

    def test_success_skips_render_by_default(self, tools, routable_board, monkeypatch):
        """Rendering is off by default (KICAD_MCP_RENDER_ROUTE_PNG
        unset): no render at all — bare JSON text, no image block —
        while the vision model still defaults to the pns algorithm."""
        import kcaa.tools.render_route_state as render_mod

        called = {"n": 0}

        def _counter(*_args, **_kwargs):
            called["n"] += 1
            return None

        monkeypatch.setattr(render_mod, "render_route_attempt", _counter)
        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=routable_board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
            )
        )
        assert isinstance(raw, str), f"expected bare text, got {type(raw).__name__}"
        payload = json.loads(raw)
        assert "error" not in payload
        assert payload["algorithm"] == "pns"  # vision default unaffected
        assert "route_png" not in payload
        assert called["n"] == 0  # render never invoked

    def test_success_skips_render_when_render_toggle_off(self, tools, routable_board, monkeypatch):
        """Explicit KICAD_MCP_RENDER_ROUTE_PNG=0 also skips the render
        (redundant with the default; kept as the explicit off form)."""
        import kcaa.tools.render_route_state as render_mod

        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "0")
        called = {"n": 0}

        def _counter(*_args, **_kwargs):
            called["n"] += 1
            return None

        monkeypatch.setattr(render_mod, "render_route_attempt", _counter)
        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=routable_board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
            )
        )
        assert isinstance(raw, str), f"expected bare text, got {type(raw).__name__}"
        payload = json.loads(raw)
        assert "error" not in payload
        assert payload["algorithm"] == "pns"  # vision default unaffected
        assert "route_png" not in payload
        assert called["n"] == 0  # render never invoked

    def test_success_render_resume_with_toggle_on(self, tools, routable_board, monkeypatch):
        """Explicit KICAD_MCP_RENDER_ROUTE_PNG=1 restores the image
        block (the opt-in path; the toggle round-trips)."""
        from fastmcp.utilities.types import Image

        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=routable_board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
            )
        )
        assert isinstance(raw, tuple) and len(raw) == 2
        assert isinstance(raw[1], Image)
        assert raw[1].data[:8] == b"\x89PNG\r\n\x1a\n"

    # -- Shove persistence -------------------------------------------------

    @staticmethod
    def _gnd_segments(pcb_path: str) -> list[dict]:
        """All GND (net 2) track segments currently in the file."""
        from kcaa.tools.pcb_routing_tools import _segment_fields
        from kcaa.utils.pcb_sexp_utils import load_pcb

        out = []
        for node in load_pcb(pcb_path):
            fields = _segment_fields(node)
            if fields is not None and fields["net"] == "GND":
                out.append(fields)
        return out

    @staticmethod
    def _gnd_nodes(pcb_path: str) -> list[dict]:
        """All GND (net 2) track nodes in the file — segments AND arcs.

        Arc nodes carry ``mid``; segment nodes do not.  ``start``,
        ``end``, ``width``, ``layer``, ``net`` are shared."""
        from kcaa.utils.pcb_sexp_utils import load_pcb

        out = []
        for node in load_pcb(pcb_path):
            if not isinstance(node, list) or not node:
                continue
            kind = node[0].value() if hasattr(node[0], "value") else node[0]
            if kind not in ("segment", "arc"):
                continue
            fields: dict = {}
            for sub in node[1:]:
                if not isinstance(sub, list) or len(sub) < 2:
                    continue
                key = sub[0].value() if hasattr(sub[0], "value") else sub[0]
                if key == "start" and len(sub) >= 3:
                    fields["start"] = (float(sub[1]), float(sub[2]))
                elif key == "end" and len(sub) >= 3:
                    fields["end"] = (float(sub[1]), float(sub[2]))
                elif key == "mid" and len(sub) >= 3:
                    fields["mid"] = (float(sub[1]), float(sub[2]))
                elif key == "width" and len(sub) >= 2:
                    fields["width"] = float(sub[1])
                elif key == "layer" and len(sub) >= 2:
                    fields["layer"] = str(sub[1])
                elif key == "net" and len(sub) >= 2:
                    fields["net"] = str(sub[-1])
            if {"start", "end", "width", "layer", "net"} <= set(fields):
                if fields["net"] == "GND":
                    out.append(fields)
        return out

    @staticmethod
    def _vcc_segments(pcb_path: str) -> list[dict]:
        """All VCC track segments currently in the file."""
        from kcaa.tools.pcb_routing_tools import _segment_fields
        from kcaa.utils.pcb_sexp_utils import load_pcb

        out = []
        for node in load_pcb(pcb_path):
            fields = _segment_fields(node)
            if fields is not None and fields["net"] == "VCC":
                out.append(fields)
        return out

    @staticmethod
    def _segments_intersect(a: tuple, b: tuple) -> bool:
        """True when line segments (p1,p2) and (q1,q2) cross properly."""
        (ax, ay), (bx, by) = a
        (qx, qy), (rx, ry) = b

        def ccw(p, q, r):
            return (q[1] - p[1]) * (r[0] - q[0]) - (q[0] - p[0]) * (r[1] - q[1])

        o1 = ccw((ax, ay), (bx, by), (qx, qy))
        o2 = ccw((ax, ay), (bx, by), (rx, ry))
        o3 = ccw((qx, qy), (rx, ry), (ax, ay))
        o4 = ccw((qx, qy), (rx, ry), (bx, by))
        return o1 * o2 < 0 and o3 * o4 < 0

    def _route_vcc(self, tools, board, options=None, **kwargs):
        return _run(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
                options=options,
                **kwargs,
            )
        )

    def test_shove_persists_displaced_gnd_track(self, tools, parallel_board):
        """Non-dry-run: the original GND segment is REMOVED
        from the file and the displaced polyline is written back, so the
        committed board carries the shoved geometry instead of the
        original track."""
        result = self._route_vcc(tools, parallel_board)
        assert "error" not in result
        assert result["shoved"], "fixture must actually shove the GND track"
        # 1) original gone
        gnd = self._gnd_segments(parallel_board)
        assert gnd, "displaced GND track must be present"
        assert not any(
            abs(s["start"][0] - 35.0) <= 1e-6
            and abs(s["start"][1] - 30.2) <= 1e-6
            and abs(s["end"][0] - 55.0) <= 1e-6
            and abs(s["end"][1] - 30.2) <= 1e-6
            for s in gnd
        ), "original GND segment (35,30.2)->(55,30.2) must be removed"
        # 2) width/layer/net preserved
        for s in gnd:
            assert s["width"] == pytest.approx(0.25)
            assert s["layer"] == "F.Cu"
            assert s["net"] == "GND"
        # 3) no carried GND segment crosses the routed VCC line(s)
        vcc = [(s["start"], s["end"]) for s in self._vcc_segments(parallel_board)]
        assert vcc
        for s in gnd:
            line = (s["start"], s["end"])
            for v in vcc:
                assert not self._segments_intersect(line, v), (
                    f"GND segment {line} still crosses routed VCC {v}"
                )

    def test_shove_written_segments_cover_displaced_polyline(
        self, tools, parallel_board, monkeypatch
    ):
        """The write path coalesces a MULTI-CORNER displaced hull polyline
        end-to-end: every intermediate vertex is absorbed into a collinear
        segment or a 45-degree-family corner chain, no vertex is dropped,
        and the chain is head-to-tail continuous.  The tool response MUST
        report this persisted chain (``shoved[].points``), not the
        un-collapsed walkaround polyline.

        Driving the serializer directly (a synthetic multi-corner
        ``moved_pairs``) keeps this regression meaningful: a two-point
        sideways shove cannot exercise corner coalescing at all.
        (Regression guard: a dense shove corner used to be written as one
        bitty segment per vertex pair.)"""
        from kcaa.router.path_postprocess import OutputSegment
        from kcaa.router.pns.shove import TrackObstacle
        from kcaa.router.router import RouteResult

        orig = TrackObstacle(
            points=((35.0, 30.2), (55.0, 30.2)), width=0.25, net="GND", layer="F.Cu"
        )
        src_pts = (
            (35.0, 30.437),
            (38.0, 30.437),  # collinear filler
            (40.0, 30.437),
            (41.0, 31.437),  # 45-degree corner up
            (49.0, 31.437),
            (50.0, 30.437),  # 45-degree corner back down
            (52.0, 30.437),  # collinear filler
            (55.0, 30.437),
        )
        disp = TrackObstacle(points=src_pts, width=0.25, net="GND", layer="F.Cu")
        fake = RouteResult(
            segments=[
                OutputSegment(
                    x1=29.5, y1=30.0, x2=60.0, y2=30.0, width=0.2, layer="F.Cu", net="VCC"
                )
            ],
            shoved_tracks=[disp],
            moved_pairs=[(orig, disp)],
            algorithm="pns",
            start=(29.5, 30.0),
            end=(60.0, 30.0),
            layers_used=["F.Cu"],
        )
        monkeypatch.setattr(
            "kcaa.tools.pcb_routing_tools.auto_route_pair",
            lambda _req, *, cancel=None: fake,
        )

        result = self._route_vcc(tools, parallel_board)
        assert "error" not in result
        assert result["shoved"]
        # points = chain PERSISTED to the file; source_points = the raw
        # walkaround polyline the shove returned.
        chain = [tuple(p) for p in result["shoved"][0]["points"]]
        src = [tuple(p) for p in result["shoved"][0]["source_points"]]
        # This test MUST exercise a multi-corner polyline: a two-point
        # displacement would make every coalescing assertion below vacuous.
        assert len(src) >= 3, f"fixture regressed to a {len(src)}-point displacement"
        assert len(set(src)) >= 3
        nodes = self._gnd_nodes(parallel_board)
        assert nodes, "displaced GND track must be present"
        # The reported chain must be exactly the file nodes' head-to-tail
        # vertex walk — the response reflects what is written, not the
        # un-collapsed polyline.
        file_chain = [nodes[0]["start"]] + [n["end"] for n in nodes]
        assert len(chain) >= 2 and chain == file_chain, (
            f"response chain ({len(chain)} pts) does not match written nodes ({len(file_chain)} pts)\n"
            f"response: {chain}\nfile: {file_chain}"
        )
        # Coalescing must actually happen, pinned to the exact result: the
        # bitty regression (one node per vertex pair) would write 7 nodes
        # here and still satisfy a loose ``len(nodes) < len(src)`` bound, so
        # assert the deterministic chain instead.
        expected_chain = [
            (35.0, 30.437),
            (40.0, 30.437),
            (41.0, 31.437),
            (49.0, 31.437),
            (50.0, 30.437),
            (55.0, 30.437),
        ]
        assert len(nodes) == 5, f"expected 5 coalesced nodes, got {len(nodes)}: {file_chain}"
        assert chain == expected_chain, f"unexpected persisted chain: {chain}"
        # The collinear filler vertices must be absorbed, not written.
        for filler in ((38.0, 30.437), (52.0, 30.437)):
            assert filler not in chain
            assert all(filler not in (n["start"], n["end"]) for n in nodes)
        # Chain must be head-to-tail continuous, matching the polyline.
        assert nodes[0]["start"] == src[0], "first node must start at polyline head"
        assert nodes[-1]["end"] == src[-1], "last node must end at polyline tail"
        for prev, nxt in zip(nodes, nodes[1:]):
            assert prev["end"] == nxt["start"], (
                f"gap between nodes {prev['end']} and {nxt['start']}"
            )
        # Every polyline vertex must be covered by the coalesced chain:
        # segments absorb collinear runs, and the circular corner is
        # re-emitted as a 45-degree-family chain that hugs the fitted
        # circle from OUTSIDE (the arc's center side is the obstacle, so
        # an inner chord would bite clearance).  A vertex therefore lies
        # within the fit tolerance of the chain, not necessarily on it.
        from shapely.geometry import LineString, Point

        coords = []
        for s in nodes:
            coords.append(s["start"])
        coords.append(nodes[-1]["end"])
        line = LineString(coords)
        for p in src:
            d = line.distance(Point(p[0], p[1]))
            assert d <= 0.1, (
                f"polyline vertex {p} not covered by written GND nodes (off by {d * 1000:.0f}um)"
            )
        # Node chain must reach the polyline endpoints (the coalesced
        # routing matches the shoved geometry start/end exactly).
        assert nodes[0]["start"] == src[0]
        assert nodes[-1]["end"] == src[-1]

    def test_shove_dry_run_persists_nothing_but_reports_pairs(self, tools, parallel_board):
        """dry_run=True: file byte-identical, shoved pairs still reported
        in the response (report-only, nothing written)."""
        before = open(parallel_board, "rb").read()
        result = self._route_vcc(tools, parallel_board, dry_run=True)
        assert "error" not in result
        assert result["dry_run"] is True
        assert result["shoved"], "dry_run must still report the pushed track"
        assert open(parallel_board, "rb").read() == before
        gnd = self._gnd_segments(parallel_board)
        assert len(gnd) == 1
        assert gnd[0]["start"] == (35.0, 30.2) and gnd[0]["end"] == (55.0, 30.2)

    def test_multi_leg_shove_clears_route_net_track_on_other_layer(
        self, tools, two_layer_same_net_board
    ):
        """#361: a displaced foreign track is foreign to the route's own
        net on EVERY leg, not only the current layer's pads.  The B.Cu leg
        must keep the shoved GND track clear of the route-net VCC track (or
        fail loudly); landing it between route and VCC copper is the
        silent-short path."""
        from shapely.geometry import LineString, box

        result = _run(
            tools["pcb_route_pad_to_pad"](
                pcb_path=two_layer_same_net_board,
                ref_a="A1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
                waypoints=[{"kind": "via", "pos": [40.0, 30.0], "to_layer": "B.Cu"}],
            )
        )
        if "error" in result:
            msg = result["error"].lower()
            assert "final drc" in msg or "shove" in msg, (
                f"unexpected failure reason: {result['error']}"
            )
            return
        assert result["via_count"] == 1, "fixture must land on B.Cu"

        # Read the committed B.Cu GND copper back from the FILE: the
        # invariant must hold whether the engine shoved the track or
        # detoured around it (the fixed implementation detours, so the
        # displacement payload is empty and must not make this vacuous).
        gnd_bcu = [n for n in self._gnd_nodes(two_layer_same_net_board) if n.get("layer") == "B.Cu"]
        assert gnd_bcu, "fixture must keep a B.Cu GND track in the file"
        if not result["shoved"]:
            # Positive guard: no displacement is only valid when the GND
            # track is still untouched in its original place.
            assert len(gnd_bcu) == 1, f"unexpected extra GND nodes: {gnd_bcu}"
            assert gnd_bcu[0]["start"] == (45.0, 30.2), gnd_bcu
            assert gnd_bcu[0]["end"] == (55.0, 30.2), gnd_bcu

        same_net_vcc = box(45.0, 30.6, 55.0, 30.8)  # B.Cu VCC track copper
        for node in gnd_bcu:
            pts = [node["start"]]
            if node.get("mid") is not None:
                pts.append(node["mid"])
            pts.append(node["end"])
            copper = LineString(pts).buffer(node["width"] / 2.0, cap_style="round", quad_segs=512)
            dist = copper.distance(same_net_vcc)
            assert dist >= 0.2 - 1e-6, (
                f"persisted GND track {pts} comes within {dist:.4f} mm of the "
                f"route-net VCC track on B.Cu"
            )

    def test_shove_failure_returns_error_with_evidence(self, tools, crossing_board, monkeypatch):
        """A shove-stage ShoveFailure must surface as
        {"error": ...} — no success wrapper, no ``route_png`` key (with
        rendering enabled the evidence still renders as the image
        block)."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        from fastmcp.utilities.types import Image

        from kcaa.router.pns.shove import ShoveFailure
        import kcaa.router.route_engine as re_mod

        def _boom(*_args, **_kwargs):
            raise ShoveFailure("cannot shove track (10, 20) -> (30, 40)")

        monkeypatch.setattr(re_mod, "shove_path", _boom)
        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=crossing_board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                width=0.2,
                ctx=None,
                dry_run=True,
            )
        )
        assert isinstance(raw, tuple) and len(raw) == 2
        payload = json.loads(raw[0])
        assert "error" in payload
        assert "success" not in payload
        assert "shove failed" in payload["error"]
        assert "cannot shove track" in payload["error"]
        assert "route_png" not in payload
        assert isinstance(raw[1], Image)
        assert raw[1].data[:8] == b"\x89PNG\r\n\x1a\n"


# ── Shove write path (defense in depth) ────────────────────────────────


def test_apply_shoved_tracks_collapses_repeated_original() -> None:
    """``_apply_shoved_tracks`` with the same original shoved twice (a
    multi-leg route re-shoves a track from the board snapshot) must write
    ONLY the last displacement — both polylines would fork/double the
    physical track.  The router collapses pairs first; this guards any
    other caller."""
    import sexpdata

    from kcaa.router.pns.shove import TrackObstacle
    from kcaa.tools.pcb_routing_tools import _apply_shoved_tracks, _segment_fields

    orig = TrackObstacle(points=((40.0, 25.0), (55.0, 45.0)), width=0.25, net="GND", layer="F.Cu")
    d1 = TrackObstacle(
        points=((40.0, 25.0), (42.0, 32.0), (55.0, 45.0)), width=0.25, net="GND", layer="F.Cu"
    )
    d2 = TrackObstacle(
        points=((40.0, 25.0), (44.0, 30.0), (55.0, 45.0)), width=0.25, net="GND", layer="F.Cu"
    )

    def seg(x1, y1, x2, y2, width, layer, net):
        return [
            sexpdata.Symbol("segment"),
            [sexpdata.Symbol("start"), x1, y1],
            [sexpdata.Symbol("end"), x2, y2],
            [sexpdata.Symbol("width"), width],
            [sexpdata.Symbol("layer"), layer],
            [sexpdata.Symbol("net"), net],
        ]

    data = [
        seg(1.0, 1.0, 2.0, 1.0, 0.2, "F.Cu", "VCC"),
        seg(40.0, 25.0, 55.0, 45.0, 0.25, "F.Cu", "GND"),
    ]
    _apply_shoved_tracks(data, [(orig, d1), (orig, d2)])
    fields = [f for f in (_segment_fields(n) for n in data) if f is not None]
    gnd = [f for f in fields if f["net"] == "GND"]
    # Original gone; only d2's two hops present (d1's fork never written).
    assert all(
        not (abs(f["start"][0] - 40.0) <= 1e-6 and abs(f["end"][0] - 55.0) <= 1e-6) for f in gnd
    )
    assert len(gnd) == 2
    hops = {
        (
            round(f["start"][0], 6),
            round(f["start"][1], 6),
            round(f["end"][0], 6),
            round(f["end"][1], 6),
        )
        for f in gnd
    }
    assert hops == {(40.0, 25.0, 44.0, 30.0), (44.0, 30.0, 55.0, 45.0)}
    # The unrelated VCC segment is untouched.
    vcc = [f for f in fields if f["net"] == "VCC"]
    assert len(vcc) == 1 and vcc[0]["start"] == (1.0, 1.0) and vcc[0]["end"] == (2.0, 1.0)


class TestRouteRenderContextAccounting:
    """Issue #170 direction 2: image token accounting + frame budget.

    The route-feedback image rides ``(json_text, Image)`` content with a
    ``render_image`` cost block in the text envelope; the budget env
    (KICAD_MCP_ROUTE_FRAME_BUDGET) gates attachment per call.
    """

    @pytest.fixture
    def png(self, routable_board) -> bytes:
        from kcaa.tools.render_route_state import render_route_attempt

        _lines, png, _report = render_route_attempt(routable_board, min_width_px=1024)
        return png

    def test_without_png_keeps_envelope_shape(self, monkeypatch, png):
        from kcaa.tools.pcb_routing_tools import _route_payload

        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        payload = {"strategy": "shove", "segments": [[0.0, 0.0, 1.0, 1.0]]}
        raw = _route_payload(payload, None)
        assert isinstance(raw, str)
        assert json.loads(raw) == payload  # no render_image, shape untouched

    def test_render_toggle_off_omits_image_and_field(self, monkeypatch, png):
        from kcaa.tools.pcb_routing_tools import _route_payload

        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "0")
        raw = _route_payload({"ok": True}, png)
        assert isinstance(raw, str)
        assert "render_image" not in raw

    def test_image_block_reports_cost_in_envelope(self, monkeypatch, png):
        from kcaa.tools.pcb_routing_tools import _route_payload

        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        payload = {"ok": True, "net": "VCC"}
        raw = _route_payload(payload, png)
        assert isinstance(raw, tuple) and len(raw) == 2
        envelope = json.loads(raw[0])
        from kcaa.tools.render_board_tools import estimate_image_token_cost

        expected = estimate_image_token_cost(png)
        expected["frame_budget"] = 1
        # Text envelope and attached bytes must agree on the estimate.
        assert envelope["render_image"] == expected
        # The numeric route data stays authoritative in the envelope.
        assert envelope["net"] == "VCC" and envelope["ok"] is True
        assert raw[1].data == png

    @pytest.mark.parametrize("budget_env, expect_image", [("0", False), ("1", True), ("2", True)])
    def test_frame_budget_gate(self, monkeypatch, png, budget_env, expect_image):
        from kcaa.tools.pcb_routing_tools import _route_payload

        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        monkeypatch.setenv("KICAD_MCP_ROUTE_FRAME_BUDGET", budget_env)
        raw = _route_payload({"ok": True}, png)
        if expect_image:
            assert isinstance(raw, tuple) and len(raw) == 2
            # One call yields at most one frame; a larger configured budget
            # reports the in-effect cap.
            assert json.loads(raw[0])["render_image"]["frame_budget"] == 1
        else:
            assert isinstance(raw, str)
            assert "render_image" not in raw

    def test_frame_budget_non_numeric_defaults_to_one(self, monkeypatch, png):
        from kcaa.tools.pcb_routing_tools import _route_payload

        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        monkeypatch.setenv("KICAD_MCP_ROUTE_FRAME_BUDGET", "lots")
        raw = _route_payload({"ok": True}, png)
        assert isinstance(raw, tuple) and len(raw) == 2
        assert json.loads(raw[0])["render_image"]["frame_budget"] == 1

    def test_tool_success_png_downscaled_and_cost_reported(
        self, tools, routable_board, monkeypatch
    ):
        """End-to-end: the routed route PNG downscales to ~1024 px and the
        envelope reports the exact cost of the attached image."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        from fastmcp.utilities.types import Image

        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=routable_board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
            )
        )
        assert isinstance(raw, tuple) and len(raw) == 2
        width, _ = _png_size(raw[1].data)
        assert 1023 <= width < 1600  # route default downscale, not the 1600 floor
        payload = json.loads(raw[0])
        from kcaa.tools.render_board_tools import estimate_image_token_cost

        expected = estimate_image_token_cost(raw[1].data)
        expected["frame_budget"] = 1
        assert payload["render_image"] == expected
        assert payload["strategy"] == "shove"  # numeric result still present
        assert isinstance(raw[1], Image)


# ── Route failure evidence render ──────────────────────────────────────


class TestPcbRouteFailureEvidence:
    def test_failure_returns_error_and_png(self, tools, board_with_tracks, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        from fastmcp.utilities.types import Image

        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board_with_tracks,
                ref_a="R1",
                pad_a="1",
                ref_b="C99",
                pad_b="1",
                net="VCC",
                width=0.25,
                ctx=None,
            )
        )
        assert isinstance(raw, tuple) and len(raw) == 2
        payload = json.loads(raw[0])
        assert "error" in payload
        assert "route_png" not in payload
        assert isinstance(raw[1], Image)
        assert raw[1].data[:8] == b"\x89PNG\r\n\x1a\n"

    def test_failure_evidence_png_downscaled_and_cost_reported(
        self, tools, board_with_tracks, monkeypatch
    ):
        """Failure-evidence frames use the same ~1024 px route downscale
        default and report their cost in the envelope."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")

        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board_with_tracks,
                ref_a="R1",
                pad_a="1",
                ref_b="C99",
                pad_b="1",
                net="VCC",
                width=0.25,
                ctx=None,
            )
        )
        assert isinstance(raw, tuple) and len(raw) == 2
        width, _ = _png_size(raw[1].data)
        assert 1023 <= width < 1600
        payload = json.loads(raw[0])
        assert "error" in payload
        assert payload["render_image"]["width"] == width
        assert payload["render_image"]["frame_budget"] == 1

    def test_failure_returns_image_content_block(self, tools, board_with_tracks, monkeypatch):
        """The failure envelope also carries the evidence PNG as an image
        content block (the VLM must SEE the failed endpoints — the
        payload carries no ``route_png`` key, no temp-file path)."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        from fastmcp.utilities.types import Image

        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board_with_tracks,
                ref_a="R1",
                pad_a="1",
                ref_b="C99",
                pad_b="1",
                net="VCC",
                width=0.25,
                ctx=None,
            )
        )
        assert isinstance(raw, tuple) and len(raw) == 2
        payload = json.loads(raw[0])
        assert "error" in payload
        assert "route_png" not in payload
        image = raw[1]
        assert isinstance(image, Image)
        assert image.data[:8] == b"\x89PNG\r\n\x1a\n"

    def test_failure_no_temp_file_left_behind(self, tools, board_with_tracks, monkeypatch):
        """Failed routes write no PNG to the shared temp dir — the render
        rides the image content block in memory.  A persistent server
        must not accumulate world-readable board-layout files."""
        import glob

        before = set(glob.glob(os.path.join(tempfile.gettempdir(), "kcaa_route_*")))
        result = _run(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board_with_tracks,
                ref_a="R1",
                pad_a="1",
                ref_b="C99",
                pad_b="1",
                net="VCC",
                width=0.25,
                ctx=None,
            )
        )
        assert "error" in result
        after = set(glob.glob(os.path.join(tempfile.gettempdir(), "kcaa_route_*")))
        assert after == before

    def test_failure_render_silent_when_render_unavailable(
        self, tools, board_with_tracks, monkeypatch
    ):
        """With rendering enabled, a render crash must not mask the
        failure: bare JSON error text, no image block, no exception
        escaping the tool."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        import kcaa.tools.pcb_routing_tools as prt

        def _boom(*_args, **_kwargs):
            raise RuntimeError("no display")

        monkeypatch.setattr(prt, "render_route_attempt", _boom)
        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board_with_tracks,
                ref_a="R1",
                pad_a="1",
                ref_b="C99",
                pad_b="1",
                net="VCC",
                width=0.25,
                ctx=None,
            )
        )
        assert isinstance(raw, str)
        payload = json.loads(raw)
        assert "error" in payload
        assert "route_png" not in payload

    def test_failure_render_skipped_for_text_only_model(
        self, tools, board_with_tracks, monkeypatch
    ):
        """Text-only models skip failure-evidence rendering entirely:
        no render cost, no image block."""
        monkeypatch.setenv("KICAD_MCP_SUPPORTS_VISION", "0")
        import kcaa.tools.pcb_routing_tools as prt

        called = {"n": 0}

        def _counter(*_args, **_kwargs):
            called["n"] += 1
            raise RuntimeError("no display")

        monkeypatch.setattr(prt, "render_route_attempt", _counter)
        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board_with_tracks,
                ref_a="R1",
                pad_a="1",
                ref_b="C99",
                pad_b="1",
                net="VCC",
                width=0.25,
                ctx=None,
            )
        )
        assert isinstance(raw, str)
        assert called["n"] == 0

    def test_failure_skips_render_by_default(self, tools, board_with_tracks, monkeypatch):
        """Rendering is off by default: the failure-evidence render is
        skipped too — bare JSON error text, no image block, no render
        call."""
        import kcaa.tools.pcb_routing_tools as prt

        called = {"n": 0}

        def _counter(*_args, **_kwargs):
            called["n"] += 1
            return None

        monkeypatch.setattr(prt, "render_route_attempt", _counter)
        raw = _run_raw(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board_with_tracks,
                ref_a="R1",
                pad_a="1",
                ref_b="C99",
                pad_b="1",
                net="VCC",
                width=0.25,
                ctx=None,
            )
        )
        assert isinstance(raw, str)
        payload = json.loads(raw)
        assert "error" in payload
        assert "route_png" not in payload
        assert called["n"] == 0


class TestDisplacedSegmentsArcCollapse:
    """Serialize a shoved hull polyline without flooding the board file.

    The walkaround emits a dense vertex chain: straight legs carry
    sub-millimeter samples and a corner is ~20-100 vertices of one
    circle.  ``_displaced_to_segments`` must coalesce collinear runs
    into one segment and circular runs into one 3-point arc node (the
    file then holds a handful of nodes instead of one per vertex pair).
    """

    @staticmethod
    def _track(*points):
        from kcaa.router.pns.shove import TrackObstacle

        return TrackObstacle(points=tuple(points), width=0.2, net="GND", layer="F.Cu")

    @staticmethod
    def _nodes_to_shapes(poly):
        """Collapse consecutive collinear coordinates so we can compare
        shapes by their breakpoints (start point of each node)."""
        out = []
        for p in poly:
            out.append((float(p[0]), float(p[1])))
        return out

    def test_circular_run_collapses_to_45_segments(self):
        """~90° arc sampled densely (with 45° polygonization zigzags, as
        the hull walkaround produces) must come out as a handful of
        45-degree-family segment nodes — NEVER an arc node (a written
        arc cannot be shoved by a later route)."""
        import math

        from kcaa.tools.pcb_routing_tools import _displaced_to_segments

        cx, cy, r = 100.0, 100.0, 2.0
        pts = []
        angles = []
        a = -45.0
        while a <= 45.0:
            angles.append(math.radians(a))
            a += 3.0
        # Zigzags: offset every other sample slightly so the chord is not
        # perfectly circular (hull polygonization), then keep all samples
        # within 15µm of the true circle.
        for n, ang in enumerate(angles):
            x = cx + r * math.cos(ang)
            y = cy + r * math.sin(ang)
            if n % 2:
                x += 0.008
                y -= 0.008
            pts.append((x, y))
        assert len(pts) >= 12
        orig = self._track((90.0, 97.5), (107.0, 103.0))  # straight-ish original
        disp = self._track(*pts)
        nodes = _displaced_to_segments(orig, disp)
        kinds = [n[0].value() for n in nodes]
        assert "arc" not in kinds, f"must never emit arc nodes, got {kinds}"
        assert all(k == "segment" for k in kinds), kinds
        assert len(nodes) < len(pts) // 2, (
            f"coalescing failed: {len(nodes)} nodes for {len(pts)} samples"
        )
        # Head-to-tail continuous, 45-degree family directions, and
        # consecutive legs differ by exactly 45 degrees.
        dirs = []
        for n in nodes:
            s, e = n[1], n[2]
            d = math.degrees(math.atan2(e[2] - s[2], e[1] - s[1])) % 180.0
            assert abs(d - round(d / 45.0) * 45.0) < 1e-6, f"dir {d} not in 45 family"
            dirs.append(d)
        for a_, b_ in zip(dirs, dirs[1:]):
            diff = min(abs(b_ - a_), 180.0 - abs(b_ - a_))
            assert abs(diff - 45.0) < 1e-6, f"adjacent dirs {a_},{b_} differ {diff}, not 45"
        # The chain must span the whole run (start at pts[0], end at pts[-1]).
        assert (nodes[0][1][1], nodes[0][1][2]) == tuple(pts[0])
        assert (nodes[-1][2][1], nodes[-1][2][2]) == tuple(pts[-1])
        # Chain must not bite clearance: the 45-family chain approximates
        # the circle from OUTSIDE, so every point of the chain stays at
        # least as far from the center as the innermost original sample
        # (the router's clearance was computed against those samples).
        # (A constant point-to-chain distance would scale with r — the
        # 45-deg chord sagitta grows with radius — so measure the
        # DRC-relevant invariant instead.)
        chain_pts = []
        for n in nodes:
            s, e = n[1], n[2]
            for k in range(21):
                chain_pts.append((s[1] + (e[1] - s[1]) * k / 20.0, s[2] + (e[2] - s[2]) * k / 20.0))
        cx_, cy_ = 100.0, 100.0
        r_chain = min(math.hypot(x - cx_, y - cy_) for x, y in chain_pts)
        r_samples = min(math.hypot(p[0] - cx_, p[1] - cy_) for p in pts)
        assert r_chain >= r_samples - 0.02, (
            f"chain intrudes toward center: chain {r_chain:.4f} vs samples {r_samples:.4f}"
        )

    def test_collinear_run_collapses_to_segment(self):
        """A straight leg with many interior samples must be one segment."""
        from kcaa.tools.pcb_routing_tools import _displaced_to_segments

        pts = [(10.0 + 0.5 * k, 20.0) for k in range(10)]
        orig = self._track((10.0, 20.0), (15.0, 20.0))
        disp = self._track(*pts)
        nodes = _displaced_to_segments(orig, disp)
        assert len(nodes) == 1
        assert nodes[0][0].value() == "segment"
        s = (nodes[0][1][1], nodes[0][1][2])
        e = (nodes[0][2][1], nodes[0][2][2])
        assert s == (10.0, 20.0)
        assert e == (14.5, 20.0)

    def test_coincident_vertices_skipped(self):
        """Zero-length hops (coincident chain vertices the shove can
        emit) must not become zero-length segments."""
        from kcaa.tools.pcb_routing_tools import _displaced_to_segments

        pts = [(10.0, 20.0), (10.0, 20.0), (12.0, 20.0), (12.0, 20.0), (14.0, 20.0)]
        orig = self._track((10.0, 20.0), (14.0, 20.0))
        disp = self._track(*pts)
        nodes = _displaced_to_segments(orig, disp)
        # All duplicate hops absorbed into the single collinear segment.
        assert len(nodes) == 1
        assert nodes[0][0].value() == "segment"
        s = (nodes[0][1][1], nodes[0][1][2])
        e = (nodes[0][2][1], nodes[0][2][2])
        assert s == (10.0, 20.0)
        assert e == (14.0, 20.0)

    def test_zigzag_does_not_become_arc(self):
        """A true 45° miter zigzag (alternating +45/-45 turns, net zero)
        is a straight-ish leg, not a circle: it must NOT be collapsed
        into a giant fake arc."""
        from kcaa.tools.pcb_routing_tools import _displaced_to_segments

        pts = []
        x, y = 0.0, 0.0
        for k in range(8):
            x += 0.5
            y += 0.25 if k % 2 == 0 else -0.25
            pts.append((x, y))
        orig = self._track((0.0, 0.0), (4.0, 0.0))
        disp = self._track(*pts)
        nodes = _displaced_to_segments(orig, disp)
        kinds = [n[0].value() for n in nodes]
        assert "arc" not in kinds, f"zigzag must not collapse into an arc, got {kinds}"


class TestRouteFailurePayload:
    """A failed route returns the failed polyline and writes nothing."""

    def test_failure_returns_failed_path_and_keeps_board_untouched(
        self, tools, routable_board, monkeypatch
    ):
        import os
        from pathlib import Path

        from kcaa.router.router import RouteFailure
        import kcaa.tools.pcb_routing_tools as routing_tools

        def _fail(req, *, cancel=None):
            raise RouteFailure(
                "Final DRC check failed: synthetic",
                last_path=[(1.0, 2.0), (3.0, 4.0)],
            )

        monkeypatch.setattr(routing_tools, "auto_route_pair", _fail)
        board = Path(routable_board)
        before = board.read_bytes()
        mtime = os.stat(board).st_mtime_ns

        result = _run(
            tools["pcb_route_pad_to_pad"](
                pcb_path=routable_board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
                dry_run=False,
            )
        )

        assert result["error"].startswith("Final DRC check failed")
        assert result["failed_path"] == [
            {"x": 1.0, "y": 2.0},
            {"x": 3.0, "y": 4.0},
        ]
        # Failure must never touch the board or create a backup.
        assert board.read_bytes() == before
        assert os.stat(board).st_mtime_ns == mtime
        assert not Path(str(board) + ".bak").exists()


# ---------------------------------------------------------------------------
# Single-net byte-for-byte golden
# ---------------------------------------------------------------------------

_GOLDEN_BOARD = os.path.join(FIXTURE_DIR, "single_net_route_golden.kicad_pcb")


def _golden_fixture(tmp_path):
    """The golden comparison board: a checked-in KiCad 10 fixture plus pro."""
    board = tmp_path / "golden.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, board)
    pro = tmp_path / "golden.kicad_pro"
    pro.write_text(_CLEAR_PRO, encoding="utf-8")
    return str(board)


class TestArcCopperResolution:
    def test_new_copper_shapes_arc_uses_track_quad_segs(self):
        from shapely.geometry import LineString

        from kcaa.router.path_postprocess import OutputArc
        from kcaa.router.pns.direction45 import ArcSeg
        from kcaa.tools.pcb_routing_tools import _new_copper_shapes

        arc = OutputArc(
            start=(0.0, 0.0),
            mid=(1.0, 1.0),
            end=(2.0, 0.0),
            width=0.3,
            layer="F.Cu",
            net="VCC",
        )
        shapes = _new_copper_shapes([], [arc], [], ["F.Cu"])
        assert len(shapes) == 1
        net, layer, kind, shape = shapes[0]
        assert (net, layer, kind) == ("VCC", "F.Cu", "track")
        sample = ArcSeg(start=(0.0, 0.0), mid=(1.0, 1.0), end=(2.0, 0.0), radius=1.0).as_polyline(
            n=16
        )
        expected = LineString(sample).buffer(0.15, cap_style="round", quad_segs=32)
        assert shape.equals_exact(expected, 1e-9)


class TestSingleNetGolden:
    """The pair work must not perturb single-net routing output at all.

    The golden board was produced by the same call with the same fixture
    on the commit this branch forked from; any byte difference is a
    regression in the single-net path.
    """

    def test_single_net_route_matches_base_golden(self, tools, tmp_path, monkeypatch):
        monkeypatch.delenv("KICAD_MCP_RENDER_ROUTE_PNG", raising=False)
        board = _golden_fixture(tmp_path)

        result = _run(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board,
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="pns",
            )
        )

        assert "error" not in result
        with open(board, "rb") as fh:
            written = fh.read()
        with open(_GOLDEN_BOARD, "rb") as fh:
            golden = fh.read()
        assert written == golden, "single-net routing output drifted from the base tree"
