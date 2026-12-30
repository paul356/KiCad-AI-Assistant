"""Unit tests for kcaa.router.world_model."""

from __future__ import annotations

from typing import Any

import pytest
import sexpdata
from shapely.geometry import Point

from kcaa.router.world_model import (
    WorldModel,
    _get_net,
    _pad_copper_layers,
    build_world_model,
)


def _sym(name: str) -> Any:
    return sexpdata.Symbol(name)


def _make_footprint(
    ref: str, x: float, y: float, rot: float = 0.0, courtyard: list | None = None
) -> list:
    """Build a minimal footprint node with optional inline courtyard."""
    fp = [
        _sym("footprint"),
        "Test:Part",
        [_sym("layer"), "F.Cu"],
        [_sym("at"), x, y, rot],
        [_sym("property"), "Reference", ref],
    ]
    if courtyard:
        fp.extend(courtyard)
    # Pad 1
    fp.append(
        [
            _sym("pad"),
            "1",
            _sym("smd"),
            _sym("rect"),
            [_sym("at"), -0.5, 0.0],
            [_sym("size"), 0.5, 0.5],
            [_sym("layers"), "F.Cu", "F.Paste", "F.Mask"],
            [_sym("net"), "VCC"],
        ]
    )
    fp.append(
        [
            _sym("pad"),
            "2",
            _sym("smd"),
            _sym("rect"),
            [_sym("at"), 0.5, 0.0],
            [_sym("size"), 0.5, 0.5],
            [_sym("layers"), "F.Cu", "F.Paste", "F.Mask"],
            [_sym("net"), "GND"],
        ]
    )
    return fp


def _make_pcb(
    footprints: list[list] | None = None,
    segments: list[list] | None = None,
    vias: list[list] | None = None,
    zones: list[list] | None = None,
    arcs: list[list] | None = None,
) -> list:
    pcb = [
        _sym("kicad_pcb"),
        [_sym("version"), 20260206],
        [_sym("generator"), "test"],
    ]
    pcb.extend(footprints or [])
    pcb.extend(segments or [])
    pcb.extend(arcs or [])
    pcb.extend(vias or [])
    pcb.extend(zones or [])
    return pcb


def _write_pcb(tmp_path, pcb_data) -> str:
    path = tmp_path / "test.kicad_pcb"
    path.write_text(sexpdata.dumps(pcb_data))
    return str(path)


# ---------------------------------------------------------------------------
# build_world_model — empty PCB
# ---------------------------------------------------------------------------


class TestEmptyPcb:
    def test_empty_pcb_returns_empty_model(self, tmp_path):
        path = _write_pcb(tmp_path, _make_pcb())
        m = build_world_model(path)
        assert m.obstacles == []
        assert m.board_bbox is None
        assert m.board_outline is None
        assert m.nets() == set()

    def test_model_dataclass_defaults(self):
        m = WorldModel()
        assert m.obstacles == []
        assert m.board_bbox is None
        assert m.board_outline is None


# ---------------------------------------------------------------------------
# Footprint obstacles
# ---------------------------------------------------------------------------


class TestFootprintObstacle:
    def test_footprint_with_inline_courtyard(self, tmp_path):
        # 2x2 courtyard around footprint centre
        courtyard = [
            [
                _sym("fp_line"),
                [_sym("start"), -1.0, -1.0],
                [_sym("end"), 1.0, -1.0],
                [_sym("layer"), "F.CrtYd"],
                [_sym("width"), 0.05],
            ],
            [
                _sym("fp_line"),
                [_sym("start"), 1.0, 1.0],
                [_sym("end"), -1.0, 1.0],
                [_sym("layer"), "F.CrtYd"],
                [_sym("width"), 0.05],
            ],
        ]
        fp = _make_footprint("R1", 10.0, 20.0, courtyard=courtyard)
        path = _write_pcb(tmp_path, _make_pcb([fp]))
        m = build_world_model(path)
        # 2 pad obstacles (courtyard not treated as obstacle)
        assert len(m.obstacles) == 2

    def test_footprint_without_courtyard_is_skipped(self, tmp_path):
        fp = _make_footprint("R1", 10.0, 20.0)  # no courtyard
        path = _write_pcb(tmp_path, _make_pcb([fp]))
        m = build_world_model(path)
        # 2 pad obstacles (no courtyard → no courtyard obstacle)
        assert len(m.obstacles) == 2
        assert all(o.kind == "pad" for o in m.obstacles)


# ---------------------------------------------------------------------------
# Track obstacles
# ---------------------------------------------------------------------------


class TestTrackObstacle:
    def test_horizontal_segment(self, tmp_path):
        seg = [
            _sym("segment"),
            [_sym("start"), 10.0, 20.0],
            [_sym("end"), 20.0, 20.0],
            [_sym("width"), 0.5],
            [_sym("layer"), "F.Cu"],
            [_sym("net"), "VCC"],
        ]
        path = _write_pcb(tmp_path, _make_pcb(segments=[seg]))
        m = build_world_model(path)
        assert len(m.obstacles) == 1
        o = m.obstacles[0]
        assert o.kind == "track"
        assert o.layers == frozenset({"F.Cu"})
        assert o.net == "VCC"
        minx, miny, maxx, maxy = o.shape.bounds
        # KiCad track copper has round caps: the 0.5 mm wide track extends
        # 0.25 mm beyond each centreline endpoint.
        assert minx == pytest.approx(9.75, abs=1e-6)
        assert maxx == pytest.approx(20.25, abs=1e-6)
        assert miny == pytest.approx(19.75, abs=1e-6)
        assert maxy == pytest.approx(20.25, abs=1e-6)

    def test_vertical_segment(self, tmp_path):
        seg = [
            _sym("segment"),
            [_sym("start"), 10.0, 20.0],
            [_sym("end"), 10.0, 30.0],
            [_sym("width"), 0.2],
            [_sym("layer"), "F.Cu"],
            [_sym("net"), "VCC"],
        ]
        path = _write_pcb(tmp_path, _make_pcb(segments=[seg]))
        m = build_world_model(path)
        o = m.obstacles[0]
        assert o.kind == "track"
        minx, miny, maxx, maxy = o.shape.bounds
        assert minx == pytest.approx(9.9, abs=1e-6)
        assert maxx == pytest.approx(10.1, abs=1e-6)
        assert miny == pytest.approx(19.9, abs=1e-6)
        assert maxy == pytest.approx(30.1, abs=1e-6)

    def test_diagonal_segment_builds_round_capped_shape(self, tmp_path):
        seg = [
            _sym("segment"),
            [_sym("start"), 0.0, 0.0],
            [_sym("end"), 10.0, 10.0],
            [_sym("width"), 1.0],
            [_sym("layer"), "F.Cu"],
            [_sym("net"), "VCC"],
        ]
        path = _write_pcb(tmp_path, _make_pcb(segments=[seg]))
        m = build_world_model(path)
        assert len(m.obstacles) == 1
        o = m.obstacles[0]
        # Round-capped stadium: valid polygon with non-zero area and the
        # cap radius extending past both endpoints on every side.
        assert o.shape.area > 0
        minx, miny, maxx, maxy = o.shape.bounds
        assert (maxx - minx) == pytest.approx(11.0, abs=1e-2)
        assert (maxy - miny) == pytest.approx(11.0, abs=1e-2)
        # A flat-ended rectangle would miss the semicircular cap at the
        # endpoint; the real copper includes it.
        assert o.shape.contains(Point(-0.4, 0.0))
        assert o.shape.contains(Point(10.28, 10.28))

    def test_net_filter_excludes_same_net_tracks(self, tmp_path):
        seg = [
            _sym("segment"),
            [_sym("start"), 10.0, 20.0],
            [_sym("end"), 20.0, 20.0],
            [_sym("width"), 0.25],
            [_sym("layer"), "F.Cu"],
            [_sym("net"), "VCC"],
        ]
        path = _write_pcb(tmp_path, _make_pcb(segments=[seg]))
        m = build_world_model(path, net_filter="VCC")
        assert m.obstacles == []
        m2 = build_world_model(path, net_filter="GND")
        assert len(m2.obstacles) == 1


# ---------------------------------------------------------------------------
# Arc obstacles
# ---------------------------------------------------------------------------


class TestArcObstacle:
    def test_arc_buffer_uses_track_quad_segs(self, tmp_path):
        from shapely.geometry import LineString

        from kcaa.router.pns.direction45 import ArcSeg

        arc = [
            _sym("arc"),
            [_sym("start"), 0.0, 0.0],
            [_sym("mid"), 1.0, 1.0],
            [_sym("end"), 2.0, 0.0],
            [_sym("width"), 0.3],
            [_sym("layer"), "F.Cu"],
            [_sym("net"), "VCC"],
        ]
        path = _write_pcb(tmp_path, _make_pcb(arcs=[arc]))
        o = build_world_model(path).obstacles[0]
        sample = ArcSeg(start=(0.0, 0.0), mid=(1.0, 1.0), end=(2.0, 0.0), radius=1.0).as_polyline(
            n=16
        )
        expected = LineString(sample).buffer(0.15, cap_style="round", quad_segs=32)
        assert o.shape.equals_exact(expected, 1e-9)

    def test_arc_becomes_track_obstacle(self, tmp_path):
        arc = [
            _sym("arc"),
            [_sym("start"), 0.0, 0.0],
            [_sym("mid"), 1.0, 1.0],
            [_sym("end"), 2.0, 0.0],
            [_sym("width"), 0.3],
            [_sym("layer"), "F.Cu"],
            [_sym("net"), "VCC"],
        ]
        path = _write_pcb(tmp_path, _make_pcb(arcs=[arc]))
        m = build_world_model(path)
        assert len(m.obstacles) == 1
        o = m.obstacles[0]
        assert o.kind == "track"
        assert o.layers == frozenset({"F.Cu"})
        assert o.net == "VCC"
        # The half-circle (0,0)->(2,0) r=1: buffered by width/2, must
        # cover the mid point and be a solid filled polygon.
        from shapely.geometry import Point

        assert o.shape.covers(Point(1.0, 1.0))
        assert o.shape.area > 0.0

    def test_arc_net_filter(self, tmp_path):
        arc = [
            _sym("arc"),
            [_sym("start"), 0.0, 0.0],
            [_sym("mid"), 1.0, 1.0],
            [_sym("end"), 2.0, 0.0],
            [_sym("width"), 0.3],
            [_sym("layer"), "F.Cu"],
            [_sym("net"), "VCC"],
        ]
        path = _write_pcb(tmp_path, _make_pcb(arcs=[arc]))
        assert build_world_model(path, net_filter="VCC").obstacles == []
        assert len(build_world_model(path, net_filter="GND").obstacles) == 1

    def test_degenerate_arc_skipped(self, tmp_path):
        # Collinear points: no circle, must not crash and yield no obstacle.
        arc = [
            _sym("arc"),
            [_sym("start"), 0.0, 0.0],
            [_sym("mid"), 1.0, 0.0],
            [_sym("end"), 2.0, 0.0],
            [_sym("width"), 0.3],
            [_sym("layer"), "F.Cu"],
            [_sym("net"), "VCC"],
        ]
        path = _write_pcb(tmp_path, _make_pcb(arcs=[arc]))
        m = build_world_model(path)
        assert m.obstacles == []

    def test_missing_width_arc_skipped(self, tmp_path):
        arc = [
            _sym("arc"),
            [_sym("start"), 0.0, 0.0],
            [_sym("mid"), 1.0, 1.0],
            [_sym("end"), 2.0, 0.0],
            [_sym("layer"), "F.Cu"],
            [_sym("net"), "VCC"],
        ]
        path = _write_pcb(tmp_path, _make_pcb(arcs=[arc]))
        assert build_world_model(path).obstacles == []


# ---------------------------------------------------------------------------
# Via obstacles
# ---------------------------------------------------------------------------


class TestViaObstacle:
    def test_via_obstacle(self, tmp_path):
        via = [
            _sym("via"),
            [_sym("at"), 15.0, 25.0],
            [_sym("size"), 0.6],
            [_sym("drill"), 0.3],
            [_sym("layers"), "F.Cu", "B.Cu"],
            [_sym("net"), "VCC"],
        ]
        path = _write_pcb(tmp_path, _make_pcb(vias=[via]))
        m = build_world_model(path)
        assert len(m.obstacles) == 1
        o = m.obstacles[0]
        assert o.kind == "via"
        assert o.layers == frozenset({"F.Cu", "B.Cu"})
        assert o.net == "VCC"
        assert o.shape.area == pytest.approx(3.14159 * 0.3 * 0.3, abs=1e-3)


# ---------------------------------------------------------------------------
# Keepout obstacles
# ---------------------------------------------------------------------------


class TestKeepoutObstacle:
    def test_keepout_zone_becomes_obstacle(self, tmp_path):
        zone = [
            _sym("zone"),
            [_sym("net"), ""],
            [_sym("net_name"), ""],
            [_sym("layer"), "F.Cu"],
            [
                _sym("keepout"),
                [_sym("tracks"), _sym("not_allowed")],
            ],
            [
                _sym("polygon"),
                [
                    _sym("pts"),
                    [_sym("xy"), 10.0, 10.0],
                    [_sym("xy"), 20.0, 10.0],
                    [_sym("xy"), 20.0, 20.0],
                    [_sym("xy"), 10.0, 20.0],
                ],
            ],
        ]
        path = _write_pcb(tmp_path, _make_pcb(zones=[zone]))
        m = build_world_model(path)
        assert len(m.obstacles) == 1
        o = m.obstacles[0]
        assert o.kind == "keepout"
        assert o.layers == frozenset({"F.Cu"})
        assert o.shape.area == pytest.approx(100.0, abs=1e-6)

    def test_multi_layer_keepout_zone_becomes_obstacle(self, tmp_path):
        zone = [
            _sym("zone"),
            [_sym("net"), ""],
            [_sym("net_name"), ""],
            [_sym("layers"), "F.Cu", "B.Cu"],
            [
                _sym("keepout"),
                [_sym("tracks"), _sym("not_allowed")],
            ],
            [
                _sym("polygon"),
                [
                    _sym("pts"),
                    [_sym("xy"), 10.0, 10.0],
                    [_sym("xy"), 20.0, 10.0],
                    [_sym("xy"), 20.0, 20.0],
                    [_sym("xy"), 10.0, 20.0],
                ],
            ],
        ]
        path = _write_pcb(tmp_path, _make_pcb(zones=[zone]))
        m = build_world_model(path)
        keepouts = [o for o in m.obstacles if o.kind == "keepout"]
        assert len(keepouts) == 1
        o = keepouts[0]
        assert o.layers == frozenset({"F.Cu", "B.Cu"})
        assert o.shape.area == pytest.approx(100.0, abs=1e-6)
        assert o in m.on_layer("F.Cu")
        assert o in m.on_layer("B.Cu")
        assert m.on_layer("In1.Cu") == []

    def test_copper_pour_zone_is_not_obstacle(self, tmp_path):
        zone = [
            _sym("zone"),
            [_sym("net"), 1, "GND"],
            [_sym("net_name"), "GND"],
            [_sym("layer"), "F.Cu"],
            [
                _sym("polygon"),
                [
                    _sym("pts"),
                    [_sym("xy"), 0.0, 0.0],
                    [_sym("xy"), 50.0, 0.0],
                    [_sym("xy"), 50.0, 50.0],
                    [_sym("xy"), 0.0, 50.0],
                ],
            ],
        ]
        path = _write_pcb(tmp_path, _make_pcb(zones=[zone]))
        m = build_world_model(path)
        assert m.obstacles == []


# ---------------------------------------------------------------------------
# Edge.Cuts outer outline
# ---------------------------------------------------------------------------


def _gr_line(x1: float, y1: float, x2: float, y2: float) -> list:
    return [
        _sym("gr_line"),
        [_sym("start"), x1, y1],
        [_sym("end"), x2, y2],
        [_sym("layer"), "Edge.Cuts"],
    ]


def _make_outline_pcb(gr: list[list] | None = None) -> list:
    pcb = [
        _sym("kicad_pcb"),
        [_sym("version"), 20260206],
        [_sym("generator"), "test"],
    ]
    for g in gr or []:
        pcb.append(g)
    return pcb


class TestBoardOutline:
    def test_rect_outline_is_polygonized(self, tmp_path):
        # Rectangular board 10x5 from (0,0) drawn as a closed gr_line loop.
        gr = [
            _gr_line(0.0, 0.0, 10.0, 0.0),
            _gr_line(10.0, 0.0, 10.0, 5.0),
            _gr_line(10.0, 5.0, 0.0, 5.0),
            _gr_line(0.0, 5.0, 0.0, 0.0),
        ]
        path = _write_pcb(tmp_path, _make_outline_pcb(gr))
        m = build_world_model(path)
        assert m.board_outline is not None
        assert m.board_outline.bounds == (0.0, 0.0, 10.0, 5.0)
        assert abs(m.board_outline.area - 50.0) < 1e-9

    def test_no_edge_cuts_returns_none(self, tmp_path):
        path = _write_pcb(tmp_path, _make_outline_pcb([]))
        m = build_world_model(path)
        assert m.board_outline is None

    def test_open_loop_returns_none(self, tmp_path):
        # Three sides only: not a closed face, polygonize yields nothing.
        gr = [
            _gr_line(0.0, 0.0, 10.0, 0.0),
            _gr_line(10.0, 0.0, 10.0, 5.0),
            _gr_line(10.0, 5.0, 0.0, 5.0),
        ]
        path = _write_pcb(tmp_path, _make_outline_pcb(gr))
        m = build_world_model(path)
        assert m.board_outline is None

    def test_arc_corner_rounds_rect(self, tmp_path):
        # Rect with a quarter-circle fillet on one corner: outline must
        # still be a single face and its bounds cover the full rect.
        import math

        gr = [
            _gr_line(0.0, 1.0, 0.0, 9.0),
            _gr_line(0.0, 9.0, 1.0, 10.0),
            _gr_line(1.0, 10.0, 9.0, 10.0),
            _gr_line(9.0, 10.0, 10.0, 9.0),
            _gr_line(10.0, 9.0, 10.0, 1.0),
            # quarter arc from (10,1) to (9,0) with mid on the circle
            [
                _sym("gr_arc"),
                [_sym("start"), 10.0, 1.0],
                [_sym("mid"), 10.0 + 1.0 - math.sqrt(2) / 2.0, math.sqrt(2) / 2.0],
                [_sym("end"), 9.0, 0.0],
                [_sym("layer"), "Edge.Cuts"],
            ],
            _gr_line(9.0, 0.0, 1.0, 0.0),
            _gr_line(1.0, 0.0, 0.0, 1.0),
            _gr_line(0.0, 1.0, 0.0, 1.0),  # closure tail
        ]
        path = _write_pcb(tmp_path, _make_outline_pcb(gr))
        m = build_world_model(path)
        assert m.board_outline is not None
        bx0, by0, bx1, by1 = m.board_outline.bounds
        assert bx0 <= 0.05 and by0 <= 0.05 and bx1 >= 9.95 and by1 >= 9.95

    def test_inner_cutout_not_the_outline(self, tmp_path):
        # 10x5 rect + 2x1 slot inside: outline is the big face, slot is
        # an opening (interior ring), never the outline itself.
        gr = [
            _gr_line(0.0, 0.0, 10.0, 0.0),
            _gr_line(10.0, 0.0, 10.0, 5.0),
            _gr_line(10.0, 5.0, 0.0, 5.0),
            _gr_line(0.0, 5.0, 0.0, 0.0),
            _gr_line(4.0, 2.0, 6.0, 2.0),
            _gr_line(6.0, 2.0, 6.0, 3.0),
            _gr_line(6.0, 3.0, 4.0, 3.0),
            _gr_line(4.0, 3.0, 4.0, 2.0),
        ]
        path = _write_pcb(tmp_path, _make_outline_pcb(gr))
        m = build_world_model(path)
        assert m.board_outline is not None
        # Polygon area excludes the interior ring: 50 - 2 slot = 48.
        assert abs(m.board_outline.area - 48.0) < 1e-9
        assert len(m.board_outline.interiors) == 1

    def test_panel_outline_is_the_max_area_face(self, tmp_path):
        # Two disjoint faces: 10x5 at x=0 and 10x3 at x=20.  The usable
        # outline is the larger face; the gap between the boards is outside
        # it, so the router's fence refuses copper there.
        gr = [
            _gr_line(0.0, 0.0, 10.0, 0.0),
            _gr_line(10.0, 0.0, 10.0, 5.0),
            _gr_line(10.0, 5.0, 0.0, 5.0),
            _gr_line(0.0, 5.0, 0.0, 0.0),
            _gr_line(20.0, 0.0, 30.0, 0.0),
            _gr_line(30.0, 0.0, 30.0, 3.0),
            _gr_line(30.0, 3.0, 20.0, 3.0),
            _gr_line(20.0, 3.0, 20.0, 0.0),
        ]
        path = _write_pcb(tmp_path, _make_outline_pcb(gr))
        m = build_world_model(path)
        assert m.board_outline is not None
        assert m.board_outline.bounds == (0.0, 0.0, 10.0, 5.0)
        assert abs(m.board_outline.area - 50.0) < 1e-9
        assert not m.board_outline.covers(Point(15.0, 1.0))
        assert not m.board_outline.covers(Point(25.0, 1.0))


class TestBareSymbolAtoms:
    def test_get_net_bare_name_is_plain_str(self):
        """Reproduces #295: a bare net-name atom must not leak a Symbol."""
        name = _get_net([_sym("segment"), [_sym("net"), _sym("GND")]])
        assert name == "GND"
        assert type(name) is str

    @pytest.mark.parametrize("name", ["", " ", "\t\n"])
    def test_get_net_empty_or_whitespace_is_netless(self, name):
        """Reproduces #558: empty/blank ``(net "")`` is netless, not a net."""
        pad = [
            _sym("pad"),
            "",
            _sym("np_thru_hole"),
            [_sym("net"), name],
        ]
        assert _get_net(pad) is None

    def test_get_net_preserves_valid_non_empty_names(self):
        assert _get_net([_sym("pad"), [_sym("net"), "+3V3"]]) == "+3V3"
        assert _get_net([_sym("pad"), [_sym("net"), "/USB/D+"]]) == "/USB/D+"
        assert _get_net([_sym("pad"), [_sym("net"), "  GND"]]) == "  GND"

    def test_pad_copper_layers_bare_names_are_plain_str(self):
        """Reproduces #295: bare layer atoms must not leak Symbols."""
        layers = _pad_copper_layers([_sym("layers"), _sym("F.Cu"), _sym("B.Cu")])
        assert layers == {"F.Cu", "B.Cu"}
        assert all(type(name) is str for name in layers)


class TestRoutingFixture:
    FIXTURE = "tests/integration/fixtures/test_routing_board.kicad_pcb"

    def test_fixture_has_expected_obstacles(self):
        m = build_world_model(self.FIXTURE)
        kinds = sorted({o.kind for o in m.obstacles})
        assert "track" in kinds
        assert "keepout" in kinds
        assert "pad" in kinds

    def test_fixture_vcc_filter_excludes_track(self):
        m = build_world_model(self.FIXTURE, net_filter="VCC")
        tracks = [o for o in m.obstacles if o.kind == "track"]
        assert tracks == []


def test_pad_identity_name_matches_router_for_missing_and_present_numbers() -> None:
    """``world_model._pad_obstacle`` and the router's ``_get_pad_name``
    must agree on a pad's ``(ref, name)`` identity, including the absent
    number case: the audit compares terminal identities as tuples, so a
    ``None``/``""`` mismatch would make the route's own terminal pad look
    foreign."""
    from kcaa.router.router import _get_pad_name
    from kcaa.router.world_model import _footprint_ref, _pad_name, _pad_obstacle

    fp = sexpdata.loads(
        """
(footprint "Test:Part"
  (layer "F.Cu")
  (at 10 20 0)
  (property "Reference" "U1")
  (pad "20" smd rect
    (at 0 0)
    (size 0.5 0.5)
    (layers "F.Cu")
    (net "N")
  )
  (pad "" smd rect
    (at 1 0)
    (size 0.5 0.5)
    (layers "F.Cu")
    (net "M")
  )
)
"""
    )
    assert _footprint_ref(fp) == "U1"
    pads = [sub for sub in fp if isinstance(sub, list) and str(sub[0]) == "pad"]
    assert len(pads) == 2
    names: list[str] = []
    for pad in pads:
        world_name = _pad_name(pad)
        router_name = _get_pad_name(pad)
        assert world_name == router_name
        obs = _pad_obstacle(pad, 10.0, 20.0, 0.0, None, ref="U1", name=router_name)
        assert obs is not None
        assert (obs.ref, obs.name) == ("U1", router_name)
        names.append(router_name)
    assert names == ["20", ""]
