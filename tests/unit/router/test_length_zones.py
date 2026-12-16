"""Zone-aware connectivity over real extracted board geometry (#412).

A filled zone is copper for connectivity and for nothing else: pads joined
only by a pour are routed, but they have no measured length.  The fixtures
under ``fixtures/`` are small extracts of real KiCad 10 boards — every
coordinate, pad, track and ``filled_polygon`` vertex is copied from the
source board (provenance: ``fixtures/README.md``).

Expected values are the real numbers those records produce, not round
numbers: the pour-only nets have no length by contract, so their numeric
fields are pinned as ``None``/``0.0``.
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
