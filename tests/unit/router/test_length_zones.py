"""Zone-aware connectivity over real extracted board geometry (#412).

A filled zone is copper for connectivity and for nothing else: pads joined
only by a pour are routed, but they have no measured length.  The fixtures
under ``fixtures/`` are small extracts of real KiCad 10 boards — every
coordinate, pad, track and ``filled_polygon`` vertex is copied from the
source board (provenance: ``fixtures/README.md``).

Expected values are the real numbers those records produce, not round
numbers: the pour-only nets have no length by contract, so their numeric
fields are pinned as ``None``/``0.0``.  The parser-guard classes at the end
use the constructed fixtures, which exist only to make one rule observable.
"""

from pathlib import Path

import pytest

from kcaa.router.length import measure_board, measure_net

FIXTURES = Path(__file__).parent / "fixtures"

POUR_ONLY = FIXTURES / "zone_pour_only.kicad_pcb"
UNFILLED = FIXTURES / "zone_unfilled.kicad_pcb"
TRACK_INTO_POUR = FIXTURES / "zone_track_into_pour.kicad_pcb"
THERMAL_RELIEF = FIXTURES / "zone_thermal_relief.kicad_pcb"
MULTI_LAYER = FIXTURES / "zone_multi_layer.kicad_pcb"
TRACK_AND_POUR = FIXTURES / "zone_track_and_pour.kicad_pcb"

# Constructed parser guards (see fixtures/README.md); not board output.
PAD_SHAPE_GAP = FIXTURES / "pad_shape_gap.kicad_pcb"
BOUNDARY_ENDPOINT = FIXTURES / "zone_boundary_endpoint.kicad_pcb"
INVALID_RING = FIXTURES / "zone_invalid_ring.kicad_pcb"
KEEPOUT_WITH_FILL = FIXTURES / "zone_keepout_with_fill.kicad_pcb"
NAME_ONLY_NET = FIXTURES / "zone_name_only_net.kicad_pcb"
LAYER_MISMATCH = FIXTURES / "zone_layer_mismatch.kicad_pcb"
TRAPEZOID_OVERHANG = FIXTURES / "pad_trapezoid_overhang.kicad_pcb"
CUSTOM_ANCHOR = FIXTURES / "pad_custom_anchor.kicad_pcb"
ROUNDRECT_DEFAULT = FIXTURES / "pad_roundrect_default.kicad_pcb"
CHAMFER_GAP = FIXTURES / "pad_chamfer_gap.kicad_pcb"
EDGE_OVERLAP = FIXTURES / "pad_edge_overlap.kicad_pcb"
CHAMFER_SHAPES = FIXTURES / "pad_chamfer_shapes.kicad_pcb"


def _pad_and_copper(fixture, net, ref):
    """The named pad and its copper polygon, straight from *fixture*."""
    from kcaa.router.length import _build_geometry, _pad_copper
    from kcaa.utils.pcb_sexp_utils import load_pcb

    geom = _build_geometry(str(fixture), load_pcb(str(fixture)))
    pad = next(candidate for candidate in geom.pads[net] if candidate.ref == ref)
    return pad, _pad_copper(pad)


def _pad_copper_and_fill(fixture, net, ref):
    """The named pad, its copper polygon and the net's fill, from *fixture*."""
    from shapely.geometry import Polygon

    from kcaa.router.length import _build_geometry
    from kcaa.utils.pcb_sexp_utils import load_pcb

    pad, copper = _pad_and_copper(fixture, net, ref)
    geom = _build_geometry(str(fixture), load_pcb(str(fixture)))
    return pad, copper, Polygon(geom.pours[net][0].points)


class TestPourOnlyConnection:
    """c4puter motherboard, zone /12VIN_LIM: two pads, a pour, no track."""

    @pytest.mark.parametrize("pad_to_pad", [True, False])
    def test_pour_connects_the_pads_and_reports_no_length(self, pad_to_pad):
        result = measure_net(str(POUR_ONLY), "/12VIN_LIM", pad_to_pad=pad_to_pad, per_layer=True)

        assert result["unrouted"] is False
        assert result["unrouted_reason"] is None
        assert result["unconnected_pads"] == []
        assert result["pad_count"] == 2
        # The pour joins the pads; it contributes no copper and no length.
        assert result["copper_items"] == 0
        assert result["copper_length_mm"] == 0.0
        assert result["track_length_mm"] == 0.0
        assert result["arc_length_mm"] == 0.0
        assert result["via_length_mm"] == 0.0
        assert result["length_mm"] is None
        assert result["delay_ps"] is None
        assert result["length_unavailable_reason"] == "pour_only_connection"
        assert result["per_layer"] == []

    def test_board_totals_count_it_routed_but_add_no_length(self):
        board = measure_board(str(POUR_ONLY))

        assert board["totals"]["routed_nets"] == 1
        assert board["totals"]["unrouted_nets"] == 0
        assert board["totals"]["length_mm"] == 0.0
        assert board["totals"]["delay_ps"] == 0.0
        assert board["totals"]["copper_length_mm"] == 0.0


class TestUnfilledZone:
    """Same extract with the zone's filled_polygon records removed."""

    @pytest.mark.parametrize("pad_to_pad", [True, False])
    def test_outline_without_fill_geometry_stays_unrouted(self, pad_to_pad):
        result = measure_net(str(UNFILLED), "/12VIN_LIM", pad_to_pad=pad_to_pad)

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "no_copper"
        assert result["length_mm"] is None
        assert result["delay_ps"] is None
        assert result["length_unavailable_reason"] is None
        assert result["copper_items"] == 0
        assert result["copper_length_mm"] == 0.0
        assert result["unconnected_pads"] == [{"ref": "F101", "pad": "1", "x": 21.0, "y": 103.5}]


class TestTrackEndpointInsideFill:
    """nzevh barebones, zone VCC_2V0_PLDO_S3.

    U12.41 sits outside the fill and the real track chain from it ends at
    (180.2, 317.3) *inside* the fill, with no pad there; C187.1 and C188.1
    sit inside the fill.  The net is routed only because that endpoint
    joins the pour.
    """

    def test_track_landing_in_the_fill_joins_the_pour(self):
        result = measure_net(str(TRACK_INTO_POUR), "VCC_2V0_PLDO_S3", per_layer=True)

        assert result["unrouted"] is False
        assert result["unrouted_reason"] is None
        assert result["unconnected_pads"] == []
        assert result["pad_count"] == 3
        assert result["copper_items"] == 3
        assert result["copper_length_mm"] == 6.381371
        assert result["track_length_mm"] == 6.381371
        # No track path joins all three pads, so no length is reported.
        assert result["length_mm"] is None
        assert result["delay_ps"] is None
        assert result["length_unavailable_reason"] == "pour_only_connection"
        assert result["per_layer"] == [
            {
                "layer": "F.Cu",
                "length_mm": None,
                "track_mm": 6.381371,
                "arc_mm": 0.0,
                "measured_mm": None,
                "delay_ps": None,
                "copper_delay_ps": 45.15379,
                "eps_r": 4.5,
                "eps_source": "default",
            }
        ]


class TestThermalReliefPad:
    """glasgow revD1, zone GND: the fill between two 0402 caps.

    Both pad centres sit exactly on the fill's boundary; their copper
    overlaps it.  Treating a pour as solid copper must still connect them.
    """

    def test_pad_copper_overlapping_the_fill_is_connected(self):
        result = measure_net(str(THERMAL_RELIEF), "GND")

        assert result["unrouted"] is False
        assert result["unrouted_reason"] is None
        assert result["unconnected_pads"] == []
        assert result["pad_count"] == 2
        assert result["copper_items"] == 0
        assert result["copper_length_mm"] == 0.0
        assert result["length_mm"] is None
        assert result["delay_ps"] is None
        assert result["length_unavailable_reason"] == "pour_only_connection"


class TestMultiLayerZone:
    """nzevh barebones, zone VCC_3V3_S3 declared as ``(layers "F.Cu" "B.Cu")``.

    The fill on each layer is its own copper: the F.Cu fill holds C503.2 and
    C504.2, the B.Cu fill holds J12.4, and the zone's real through-via joins
    the two fills.  The zone's ``layers`` list is not a single layer, so the
    fills only connect when each is attached on its own layer and every
    ``filled_polygon`` child is used.
    """

    def test_every_fill_is_attached_on_its_own_layer(self):
        result = measure_net(str(MULTI_LAYER), "VCC_3V3_S3")

        assert result["unrouted"] is False
        assert result["unrouted_reason"] is None
        assert result["unconnected_pads"] == []
        assert result["pad_count"] == 3
        # The via is written copper (one board thickness), the pours are not.
        assert result["copper_items"] == 1
        assert result["via_count"] == 1
        assert result["via_length_mm"] == 1.613
        assert result["copper_length_mm"] == 1.613
        assert result["track_length_mm"] == 0.0
        assert result["length_mm"] is None
        assert result["delay_ps"] is None
        assert result["length_unavailable_reason"] == "pour_only_connection"


class TestTrackPathWithPour:
    """glasgow revD1, zone /Power/BOOST_OUT15V: pads joined by a track.

    The measured path must be the written 1.500001 mm segment, unchanged by
    the pour underneath it.
    """

    @pytest.mark.parametrize("pad_to_pad", [True, False])
    def test_measurement_is_unchanged_by_the_pour(self, pad_to_pad):
        result = measure_net(str(TRACK_AND_POUR), "/Power/BOOST_OUT15V", pad_to_pad=pad_to_pad)

        assert result["unrouted"] is False
        assert result["unrouted_reason"] is None
        assert result["unconnected_pads"] == []
        assert result["length_unavailable_reason"] is None
        assert result["length_mm"] == 1.500001
        assert result["copper_length_mm"] == 1.500001
        assert result["track_length_mm"] == 1.500001
        assert result["arc_length_mm"] == 0.0
        assert result["via_length_mm"] == 0.0
        assert result["copper_items"] == 1
        assert result["delay_ps"] == 10.613821

    def test_per_layer_rows_still_describe_the_track(self):
        result = measure_net(str(TRACK_AND_POUR), "/Power/BOOST_OUT15V", per_layer=True)

        assert result["per_layer"] == [
            {
                "layer": "B.Cu",
                "length_mm": 1.500001,
                "track_mm": 1.500001,
                "arc_mm": 0.0,
                "measured_mm": 1.500001,
                "delay_ps": 10.613821,
                "copper_delay_ps": 10.613821,
                "eps_r": 4.5,
                "eps_source": "default",
            }
        ]


class TestPadShapeApproximation:
    """A fill that clears the real pad copper must not attach (constructed).

    ``pad_shape_gap`` places each fill inside the pad's *bounding box* but
    outside its real outline: 0.129987 mm from the trapezoid copper and
    0.178823 mm from the roundrect copper.  A bounding-box attachment rule
    would report both nets routed.
    """

    @pytest.mark.parametrize("net,ref,y", [("TRAP", "PA", 10.0), ("RND", "PC", 30.0)])
    def test_fill_clear_of_the_real_pad_copper_does_not_attach(self, net, ref, y):
        result = measure_net(str(PAD_SHAPE_GAP), net)

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "no_copper"
        assert result["length_mm"] is None
        assert result["length_unavailable_reason"] is None
        assert result["copper_items"] == 0
        assert result["unconnected_pads"] == [{"ref": ref, "pad": "1", "x": 10.0, "y": y}]


class TestBoundaryAttachment:
    """A track ending exactly on the fill edge is connected (constructed)."""

    def test_endpoint_on_the_fill_boundary_attaches(self):
        result = measure_net(str(BOUNDARY_ENDPOINT), "EDGE", per_layer=True)

        assert result["unrouted"] is False
        assert result["unrouted_reason"] is None
        assert result["unconnected_pads"] == []
        assert result["length_unavailable_reason"] == "pour_only_connection"
        assert result["copper_length_mm"] == 1.0
        assert result["track_length_mm"] == 1.0
        assert result["length_mm"] is None


class TestInvalidFillRing:
    """A double-wound fill ring still covers the pads it encloses (constructed)."""

    def test_invalid_ring_enclosing_point_attaches(self):
        result = measure_net(str(INVALID_RING), "BADRING")

        assert result["unrouted"] is False
        assert result["unconnected_pads"] == []
        assert result["length_mm"] is None
        assert result["length_unavailable_reason"] == "pour_only_connection"


class TestKeepoutZone:
    """A keepout is not copper even when the record carries fill geometry."""

    def test_keepout_with_fill_contributes_nothing(self):
        result = measure_net(str(KEEPOUT_WITH_FILL), "KEEP")

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "no_copper"
        assert result["length_mm"] is None
        assert result["length_unavailable_reason"] is None
        assert result["unconnected_pads"] == [{"ref": "KB", "pad": "1", "x": 8.0, "y": 5.0}]


class TestZoneNetForms:
    """A KiCad 10 name-only zone net resolves to the pads' net name."""

    def test_name_only_zone_net_matches_name_only_pads(self):
        result = measure_net(str(NAME_ONLY_NET), "GND")

        assert result["pad_count"] == 2
        assert result["unrouted"] is False
        assert result["unconnected_pads"] == []
        assert result["length_mm"] is None
        assert result["length_unavailable_reason"] == "pour_only_connection"

    def test_fill_on_another_layer_does_not_attach(self):
        result = measure_net(str(LAYER_MISMATCH), "LAYER")

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "no_copper"
        assert result["unconnected_pads"] == [{"ref": "LB", "pad": "1", "x": 8.0, "y": 5.0}]


class TestPadOutsideTheSizeBox:
    """A trapezoid's ``rect_delta`` can push copper outside its size box.

    ``pad_trapezoid_overhang`` is a 2x2 trapezoid with ``rect_delta 1.5 0``:
    the size box ends at y = +/-1, the copper at +/-1.75.  The fill touches
    only that protruding edge, so a pre-filter built from the size box
    rejects the pad before the polygon test can see the overlap.
    """

    def test_fill_on_the_protruding_edge_attaches(self):
        pad, copper, fill = _pad_copper_and_fill(TRAPEZOID_OVERHANG, "PROTRUDE", "TA")

        assert pad.height / 2.0 == 1.0  # the size box
        assert copper.bounds[3] == pytest.approx(31.75)  # the real copper
        assert fill.intersects(copper)

        result = measure_net(str(TRAPEZOID_OVERHANG), "PROTRUDE")

        assert result["unrouted"] is False
        assert result["unrouted_reason"] is None
        assert result["unconnected_pads"] == []
        assert result["length_mm"] is None
        assert result["length_unavailable_reason"] == "pour_only_connection"


class TestCustomAnchorDiameter:
    """KiCad sizes a custom pad's circle anchor by ``size.x``, not the smaller
    dimension: this pad is 2x1, so the anchor radius is 1 mm."""

    def test_anchor_circle_uses_the_pad_width(self):
        pad, copper, fill = _pad_copper_and_fill(CUSTOM_ANCHOR, "CUSTOMANCHOR", "CA")

        assert (pad.width, pad.height) == (2.0, 1.0)
        assert copper.bounds == pytest.approx((-1.0, 39.0, 1.0, 41.0))
        assert fill.intersects(copper)

        result = measure_net(str(CUSTOM_ANCHOR), "CUSTOMANCHOR")

        assert result["unrouted"] is False
        assert result["unconnected_pads"] == []
        assert result["length_mm"] is None
        assert result["length_unavailable_reason"] == "pour_only_connection"


class TestRoundrectDefaultRatio:
    """A ``roundrect`` without ``(roundrect_rratio ...)`` is KiCad's 0.25, and
    an explicitly written ``0`` is still a square corner."""

    def test_absent_ratio_uses_the_kicad_default(self):
        pad, copper, fill = _pad_copper_and_fill(ROUNDRECT_DEFAULT, "ROUNDDEFAULT", "DA")

        assert pad.roundrect_rratio == 0.25
        assert not fill.intersects(copper)  # the corner is cut away

        result = measure_net(str(ROUNDRECT_DEFAULT), "ROUNDDEFAULT")

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "no_copper"
        assert result["unconnected_pads"] == [{"ref": "DA", "pad": "1", "x": 0.0, "y": 50.0}]

    def test_explicit_zero_ratio_keeps_a_square_corner(self):
        pad, copper, fill = _pad_copper_and_fill(ROUNDRECT_DEFAULT, "SQUARE", "UA")

        assert pad.roundrect_rratio == 0.0
        assert fill.intersects(copper)

        result = measure_net(str(ROUNDRECT_DEFAULT), "SQUARE")

        assert result["unrouted"] is False
        assert result["unconnected_pads"] == []
        assert result["length_unavailable_reason"] == "pour_only_connection"


class TestChamferedPad:
    """KiCad writes a chamfered pad as ``roundrect`` + ``(chamfer_ratio ...)``
    and ``(chamfer <corners>)``; the cut corner is not copper."""

    def test_chamfered_corner_is_not_claimed(self):
        from shapely.geometry import Point

        result = measure_net(str(CHAMFER_GAP), "CHAMFER")

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "no_copper"
        assert result["unconnected_pads"] == [{"ref": "HA", "pad": "1", "x": 0.0, "y": 0.0}]

        pad, copper, fill = _pad_copper_and_fill(CHAMFER_GAP, "CHAMFER", "HA")
        assert pad.chamfer_ratio == 0.25
        assert pad.chamfer_corners == frozenset(
            {"top_left", "top_right", "bottom_left", "bottom_right"}
        )
        assert not copper.covers(Point(-4.0, -4.0))
        assert fill.intersects(copper) is False


class TestPadCentreOutsideTheFill:
    """A pad's centre can be clear of a fill while its copper overlaps it.

    ``pad_edge_overlap`` is a 2x2 roundrect whose straight right edge reaches
    0.1 mm into the fill; the centre is 0.9 mm away.  A centre rule (boundary
    inclusive or not) loses the connection, the copper rule keeps it.
    """

    def test_copper_overlap_connects_although_the_centre_is_clear(self):
        from shapely.geometry import Point

        pad, copper, fill = _pad_copper_and_fill(EDGE_OVERLAP, "EDGEOVERLAP", "EA")

        centre = Point(pad.x, pad.y)
        assert fill.distance(centre) == 0.9
        assert fill.covers(centre) is False
        assert fill.intersects(copper)

        result = measure_net(str(EDGE_OVERLAP), "EDGEOVERLAP")

        assert result["unrouted"] is False
        assert result["unrouted_reason"] is None
        assert result["unconnected_pads"] == []
        assert result["length_mm"] is None
        assert result["length_unavailable_reason"] == "pour_only_connection"


class TestChamferDefaultRatio:
    """``(chamfer <corners>)`` with no ``(chamfer_ratio ...)`` cuts
    ``0.2 * min(width, height)``: measured `GetChamferRectRatio() == 0.2` and
    a 0.8 mm cut on this 4 mm pad, with the other corners rounded at 0.25."""

    def test_absent_chamfer_ratio_uses_the_measured_default(self):
        from shapely.geometry import Point

        result = measure_net(str(CHAMFER_GAP), "CHAMFERDEFAULT")

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "no_copper"
        assert result["unconnected_pads"] == [{"ref": "CDA", "pad": "1", "x": 0.0, "y": 0.0}]

        pad, copper, fill = _pad_copper_and_fill(CHAMFER_GAP, "CHAMFERDEFAULT", "CDA")
        assert pad.chamfer_ratio == 0.2
        assert pad.chamfer_corners == frozenset({"top_left"})
        assert pad.roundrect_rratio == 0.25  # KiCad's default for the upgrade
        assert not fill.intersects(copper)
        assert not copper.covers(Point(-1.8, -1.8))
        # KiCad 10.0.6: 29-point polygon, area 15.020947 mm^2.
        assert len(copper.exterior.coords) - 1 == 29
        assert copper.area == pytest.approx(15.020947, abs=1e-3)


class TestChamferOnOtherPadShapes:
    """KiCad upgrades *any* pad carrying ``(chamfer ...)`` to a chamfered
    rectangle: `rect`, `trapezoid`, `custom`, `oval` and `circle` all load as
    CHAMFERED_RECT with the default radius 0.25, and the declared
    ``rect_delta`` / capsule / anchor geometry is dropped (pcbnew 10.0.6)."""

    #: pcbnew 10.0.6 for each 2x2 pad below: a 23-point polygon of this area.
    #: Ours is a hair larger (0.003528 mm^2) because our arcs use 8 chords per
    #: quarter where KiCad's approximation uses ~6.
    KICAD_AREA = 3.707022

    @pytest.mark.parametrize(
        "net,ref,shape,x",
        [
            ("CHAMRECT", "SR", "rect", 0.0),
            ("CHAMTRAP", "ST", "trapezoid", 10.0),
            ("CHAMCUSTOM", "SU", "custom", 20.0),
        ],
    )
    def test_cut_corner_is_absent_and_the_fill_does_not_attach(self, net, ref, shape, x):
        result = measure_net(str(CHAMFER_SHAPES), net)

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "no_copper"
        assert result["unconnected_pads"] == [{"ref": ref, "pad": "1", "x": x, "y": 0.0}]

        pad, copper, fill = _pad_copper_and_fill(CHAMFER_SHAPES, net, ref)
        assert pad.shape == shape
        assert pad.chamfer_ratio == 0.25
        assert len(copper.exterior.coords) - 1 == 29  # 3 rounded corners + cut
        assert copper.area == pytest.approx(self.KICAD_AREA, abs=5e-3)
        assert not fill.intersects(copper)

    @pytest.mark.parametrize(
        "net,ref,sink,x",
        [("CHAMOVAL", "SO", "SOS", 30.0), ("CHAMCIRCLE", "SC", "SCS", 40.0)],
    )
    def test_sink_outside_the_box_connects_through_the_upgraded_corner(self, net, ref, sink, x):
        """The upgraded rectangle reaches copper the capsule/disc never had.

        The sink sits wholly outside the pad's size box, so no pad-to-pad
        join can explain the connection; the fill overlaps only the rounded
        corner the upgrade adds.
        """
        from shapely.geometry import Point

        pad, copper, fill = _pad_copper_and_fill(CHAMFER_SHAPES, net, ref)
        sink_pad, sink_copper = _pad_and_copper(CHAMFER_SHAPES, net, sink)

        assert pad.x == x
        assert sink_pad.x + sink_pad.width / 2.0 < pad.x - pad.width / 2.0 - 0.4
        assert not sink_copper.intersects(copper)
        # The fill meets the upgraded rectangle and misses the pre-fix disc.
        disc = Point(pad.x, pad.y).buffer(min(pad.width, pad.height) / 2.0, quad_segs=16)
        assert fill.intersects(copper)
        assert not fill.intersects(disc)

        result = measure_net(str(CHAMFER_SHAPES), net)

        assert result["unrouted"] is False
        assert result["unrouted_reason"] is None
        assert result["unconnected_pads"] == []
        assert result["length_mm"] is None
        assert result["length_unavailable_reason"] == "pour_only_connection"
        # No track copper exists: only the pour can join the two pads.
        assert result["copper_items"] == 0
        assert result["copper_length_mm"] == 0.0

    @pytest.mark.parametrize("net,ref,x", [("CHAMOVAL", "SO", 30.0), ("CHAMCIRCLE", "SC", 40.0)])
    def test_rounded_shapes_lose_their_capsule_geometry(self, net, ref, x):
        from shapely.geometry import Point

        pad, copper = _pad_and_copper(CHAMFER_SHAPES, net, ref)

        assert pad.chamfer_ratio == 0.25
        assert len(copper.exterior.coords) - 1 == 29
        assert copper.area == pytest.approx(self.KICAD_AREA, abs=5e-3)
        # The capsule/disc did not reach this rounded-corner point; the
        # upgraded pad does, and the cut corner stays empty.
        assert copper.covers(Point(x + 0.85, 0.85))
        assert not copper.covers(Point(x - 0.9, -0.9))


class TestChamferZeroRatioCorner:
    """``(chamfer_ratio 0)`` with a selected corner: KiCad keeps that corner
    sharp (a 28-point polygon for this 4 mm pad) and rounds the other three
    at the 0.25 default.  Rounding the selected corner would drop real
    copper, so the fill in the corner must attach."""

    def test_zero_ratio_corner_stays_sharp(self):
        from shapely.geometry import Point

        result = measure_net(str(CHAMFER_SHAPES), "CHAMZERO")

        assert result["unrouted"] is False
        assert result["unrouted_reason"] is None
        assert result["unconnected_pads"] == []
        assert result["length_mm"] is None
        assert result["length_unavailable_reason"] == "pour_only_connection"
        assert result["copper_items"] == 0

        pad, copper, fill = _pad_copper_and_fill(CHAMFER_SHAPES, "CHAMZERO", "SZ")
        assert pad.chamfer_ratio == 0.0
        assert pad.chamfer_corners == frozenset({"top_left"})
        assert pad.roundrect_rratio == 0.25
        # The sharp corner is copper: the fill there attaches.
        assert copper.covers(Point(pad.x - 1.95, pad.y - 1.95))
        assert fill.intersects(copper)
        # KiCad 10.0.6: 28-point polygon, area 15.340947 mm^2.
        assert len(copper.exterior.coords) - 1 == 28
        assert copper.area == pytest.approx(15.340947, abs=1e-3)
