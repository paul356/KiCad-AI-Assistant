"""
Unit tests for kcaa/router/length.py — copper measurement over written geometry.

Boards are assembled with the product's own node emitters
(:func:`kcaa.router.path_postprocess.emit_arc_nodes`,
``emit_segment_nodes``, ``emit_via_nodes``) and persisted through
:func:`kcaa.utils.pcb_sexp_utils.save_pcb`, so the copper under test is
exactly what the router writes.  Only the bare footprint/pad skeleton is
hand-written, kept minimal.
"""

import math

import pytest
import sexpdata

from kcaa.router.length import (
    DEFAULT_BOARD_THICKNESS_MM,
    DEFAULT_EPS_R,
    PS_PER_MM,
    board_nets,
    copper_component_count,
    measure_board,
    measure_net,
    pads_connected,
    parse_stackup,
    points_connected,
    read_stackup,
)
from kcaa.router.path_postprocess import (
    OutputArc,
    OutputSegment,
    OutputVia,
    emit_arc_nodes,
    emit_segment_nodes,
    emit_via_nodes,
)
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

_BOARD_HEADER = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general
\t\t(thickness {thickness})
\t)
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(31 "B.Cu" signal)
\t)
{setup}{nets}"""

_STACKUP = (
    '\t\t\t(layer "F.SilkS" (type "Top Silk Screen"))\n'
    '\t\t\t(layer "F.Paste" (type "Top Solder Paste"))\n'
    '\t\t\t(layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))\n'
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) '
    '(material "FR4") (epsilon_r 4.2) (loss_tangent 0.02))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))\n'
)


def _pad(ref, number, x, y, net, layers="F.Cu", size=0.5):
    return f"""\t(footprint "Test:PAD"
\t\t(layer "F.Cu")
\t\t(at 0 0)
\t\t(property "Reference" "{ref}")
\t\t(pad "{number}" smd rect
\t\t\t(at {x} {y})
\t\t\t(size {size} {size})
\t\t\t(layers "{layers}")
\t\t\t(net "{net}")
\t\t)
\t)
"""


def _write_board(tmp_path, pads, *, name="board", net_names=(), stackup=None, thickness="1.6"):
    """Write a minimal board with the given pads.

    *pads* are ``(ref, number, x, y, net, layers)`` tuples.  Returns the path.
    """
    nets = sorted({pad[4] for pad in pads} | set(net_names))
    net_sexps = "".join(f'\t(net "{net}")\n' for net in nets)
    setup = f"\t(setup\n\t\t(stackup\n{stackup}\t\t)\n\t)\n" if stackup else ""
    text = _BOARD_HEADER.format(thickness=thickness, setup=setup, nets=net_sexps)
    text += "".join(_pad(*pad) for pad in pads)
    text += ")\n"
    path = tmp_path / f"{name}.kicad_pcb"
    path.write_text(text, encoding="utf-8")
    return str(path)


def _append(path, nodes):
    data = load_pcb(path)
    data.extend(nodes)
    save_pcb(path, data)
    return path


def _segment(x1, y1, x2, y2, layer="F.Cu", net="N1"):
    return OutputSegment(x1=x1, y1=y1, x2=x2, y2=y2, width=0.25, layer=layer, net=net)


def _via(x, y, net="N1"):
    return OutputVia(x=x, y=y, diameter=0.6, drill=0.3, layers=("F.Cu", "B.Cu"), net=net)


def _two_pad_board(tmp_path, **kwargs):
    pads = [("A", "1", 0.0, 0.0, "N1", "F.Cu"), ("B", "1", 10.0, 0.0, "N1", "F.Cu")]
    return _write_board(tmp_path, pads, **kwargs)


class TestArcs:
    def test_quarter_circle_is_measured_as_arc_not_chord(self, tmp_path):
        """Radius 1 mm quarter circle = 1.5708 mm, not the chord 1.4142 mm."""
        pads = [("A", "1", 1.0, 0.0, "ARC", "F.Cu"), ("B", "1", 0.0, 1.0, "ARC", "F.Cu")]
        path = _write_board(tmp_path, pads, name="arc", net_names=["ARC"])
        diagonal = 1.0 / math.sqrt(2.0)
        _append(
            path,
            emit_arc_nodes(
                [
                    OutputArc(
                        start=(1.0, 0.0),
                        mid=(diagonal, diagonal),
                        end=(0.0, 1.0),
                        width=0.25,
                        layer="F.Cu",
                        net="ARC",
                    )
                ]
            ),
        )

        result = measure_net(path, "ARC")

        assert result["unrouted"] is False
        assert result["length_mm"] == pytest.approx(math.pi / 2.0, abs=1e-4)
        assert result["arc_length_mm"] == pytest.approx(math.pi / 2.0, abs=1e-4)
        # The chord would be 1.4142 mm — a chord-measuring bug must fail here.
        assert abs(result["length_mm"] - math.sqrt(2.0)) > 0.1

    def test_segment_plus_via_connects_layers(self, tmp_path):
        """F.Cu leg + via + B.Cu leg measures 5 + thickness + 5."""
        pads = [("A", "1", 0.0, 0.0, "N1", "F.Cu"), ("B", "1", 10.0, 0.0, "N1", "B.Cu")]
        path = _write_board(tmp_path, pads)
        _append(
            path,
            emit_segment_nodes([_segment(0.0, 0.0, 5.0, 0.0, "F.Cu")])
            + emit_via_nodes([_via(5.0, 0.0)])
            + emit_segment_nodes([_segment(5.0, 0.0, 10.0, 0.0, "B.Cu")]),
        )

        result = measure_net(path, "N1")

        assert result["unrouted"] is False
        assert result["length_mm"] == pytest.approx(11.6, abs=1e-6)
        assert result["via_length_mm"] == pytest.approx(1.6, abs=1e-9)


class TestVias:
    def test_four_vias_add_four_board_thicknesses(self, tmp_path):
        """Four vias through a 1.6 mm board add 6.4 mm."""
        path = _two_pad_board(tmp_path)
        _append(
            path,
            emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0)])
            + emit_via_nodes([_via(2.0 + index, 0.0) for index in range(4)]),
        )

        result = measure_net(path, "N1", pad_to_pad=False)

        assert result["copper_items"] == 5
        assert result["via_count"] == 4
        assert result["via_length_mm"] == pytest.approx(6.4, abs=1e-4)
        assert result["copper_length_mm"] == pytest.approx(16.4, abs=1e-4)
        assert result["length_mm"] == pytest.approx(16.4, abs=1e-4)

    def test_thickness_default_when_nothing_declared(self, tmp_path):
        """No stackup and no (general (thickness)): documented 1.6 mm default."""
        padded = _two_pad_board(tmp_path, name="no_thickness")
        text = (
            open(padded, encoding="utf-8")
            .read()
            .replace("\t(general\n\t\t(thickness 1.6)\n\t)\n", "")
        )
        open(padded, "w", encoding="utf-8").write(text)
        _append(padded, emit_via_nodes([_via(5.0, 0.0)]))

        stackup = read_stackup(padded)
        result = measure_net(padded, "N1", pad_to_pad=False)

        assert stackup["thickness_mm"] == DEFAULT_BOARD_THICKNESS_MM
        assert stackup["thickness_source"] == "default"
        assert stackup["eps_source"] == "default"
        assert result["via_length_mm"] == pytest.approx(DEFAULT_BOARD_THICKNESS_MM, abs=1e-9)


class TestStackup:
    def test_stackup_thickness_and_layer_eps(self, tmp_path):
        """Thickness sums the stackup; each copper layer takes the core eps."""
        path = _two_pad_board(tmp_path, stackup=_STACKUP)
        _append(path, emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0)]))

        stackup = read_stackup(path)
        result = measure_net(path, "N1")

        assert stackup["thickness_source"] == "stackup"
        assert stackup["thickness_mm"] == pytest.approx(1.6, abs=1e-9)
        assert stackup["layer_eps_r"]["F.Cu"] == pytest.approx(4.2)
        assert stackup["layer_eps_r"]["B.Cu"] == pytest.approx(4.2)
        assert stackup["eps_source"] == "stackup"
        expected_delay = PS_PER_MM * 10.0 * math.sqrt(4.2)
        assert result["delay_ps"] == pytest.approx(expected_delay, abs=1e-3)

    def test_default_eps_marked_as_assumption(self, tmp_path):
        path = _two_pad_board(tmp_path)
        _append(path, emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0)]))

        result = measure_net(path, "N1", per_layer=True)

        assert result["delay_ps"] == pytest.approx(
            PS_PER_MM * 10.0 * math.sqrt(DEFAULT_EPS_R), abs=1e-3
        )
        (layer,) = result["per_layer"]
        assert layer["layer"] == "F.Cu"
        assert layer["eps_r"] == DEFAULT_EPS_R
        assert layer["eps_source"] == "default"

    def test_parse_stackup_matches_read_stackup(self, tmp_path):
        path = _two_pad_board(tmp_path, stackup=_STACKUP)
        data = load_pcb(path)

        stackup = parse_stackup(path)
        reported = read_stackup(path, data=data)

        assert stackup == parse_stackup(path, data=data)
        assert stackup.thickness_mm == pytest.approx(reported["thickness_mm"], abs=1e-9)
        assert stackup.thickness_source == reported["thickness_source"]
        assert stackup.layer_eps_r == {"F.Cu": 4.2, "B.Cu": 4.2}
        assert stackup.eps_source == reported["eps_source"]
        assert stackup.via_eps_r == pytest.approx(reported["via_eps_r"], abs=1e-9)
        assert stackup.eps_for("F.Cu") == pytest.approx(4.2)
        assert stackup.eps_source_for("B.Cu") == "stackup"

    def test_parse_stackup_with_data_never_reads_the_path(self, tmp_path):
        path = _two_pad_board(tmp_path, stackup=_STACKUP)
        data = load_pcb(path)
        stackup = parse_stackup("/nonexistent/board.kicad_pcb", data=data)
        assert stackup.eps_for("F.Cu") == pytest.approx(4.2)


class TestPadToPad:
    def test_dangling_stub_is_excluded_from_pad_to_pad(self, tmp_path):
        pads = [("A", "1", 0.0, 0.0, "N1", "F.Cu"), ("B", "1", 10.0, 0.0, "N1", "F.Cu")]
        path = _write_board(tmp_path, pads)
        _append(
            path,
            emit_segment_nodes(
                [
                    _segment(0.0, 0.0, 10.0, 0.0),
                    _segment(5.0, 0.0, 5.0, 4.0),  # dangling stub
                ]
            ),
        )

        pad_to_pad = measure_net(path, "N1")
        whole_copper = measure_net(path, "N1", pad_to_pad=False)

        assert pad_to_pad["length_mm"] == pytest.approx(10.0, abs=1e-6)
        assert whole_copper["length_mm"] == pytest.approx(14.0, abs=1e-6)
        assert whole_copper["copper_length_mm"] == pytest.approx(14.0, abs=1e-6)

    def test_track_stopping_inside_a_pad_still_connects_it(self, tmp_path):
        """Pad copper joins the track endpoint; the measured run is the track."""
        pads = [("A", "1", 0.0, 0.0, "N1", "F.Cu"), ("B", "1", 10.0, 0.0, "N1", "F.Cu")]
        path = _write_board(tmp_path, pads, name="wide_pads")
        # 0.4 mm inside each pad, leaving 9.2 mm of track between them.
        _append(path, emit_segment_nodes([_segment(0.2, 0.0, 9.8, 0.0)]))

        result = measure_net(path, "N1")

        assert result["unrouted"] is False
        assert result["length_mm"] == pytest.approx(9.6, abs=1e-6)


class TestRoutingState:
    def test_unrouted_net_with_no_copper_is_flagged_not_short(self, tmp_path):
        path = _two_pad_board(tmp_path)

        result = measure_net(path, "N1")

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "no_copper"
        assert result["length_mm"] is None
        assert result["copper_length_mm"] == 0.0
        assert [pad["ref"] for pad in result["unconnected_pads"]] == ["B"]

    def test_copper_present_but_not_connecting_every_pad(self, tmp_path):
        path = _two_pad_board(tmp_path)
        _append(path, emit_segment_nodes([_segment(0.0, 0.0, 4.0, 0.0)]))

        result = measure_net(path, "N1")

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "incomplete_connection"
        assert result["length_mm"] is None
        assert result["copper_length_mm"] == pytest.approx(4.0, abs=1e-9)
        assert [pad["ref"] for pad in result["unconnected_pads"]] == ["B"]

    def test_single_pad_net_has_nothing_to_route(self, tmp_path):
        path = _write_board(tmp_path, [("A", "1", 0.0, 0.0, "N1", "F.Cu")])
        _append(path, emit_segment_nodes([_segment(0.0, 0.0, 4.0, 0.0)]))

        result = measure_net(path, "N1")

        assert result["unrouted"] is False
        assert result["length_mm"] == 0.0
        assert result["copper_length_mm"] == pytest.approx(4.0, abs=1e-9)

    def test_net_without_pads_is_reported_as_no_pads(self, tmp_path):
        path = _write_board(tmp_path, [], name="copper_only")
        _append(path, emit_segment_nodes([_segment(0.0, 0.0, 4.0, 0.0)]))

        result = measure_net(path, "N1")

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "no_pads"


class TestPerLayer:
    def test_breakdown_splits_copper_by_layer(self, tmp_path):
        path = _two_pad_board(tmp_path)
        _append(
            path,
            emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0, "F.Cu")])
            + emit_segment_nodes([_segment(0.0, 2.0, 6.0, 2.0, "B.Cu")]),
        )

        result = measure_net(path, "N1", pad_to_pad=False, per_layer=True)

        assert result["unrouted"] is False
        by_layer = {entry["layer"]: entry for entry in result["per_layer"]}
        assert by_layer["F.Cu"]["length_mm"] == pytest.approx(10.0, abs=1e-9)
        assert by_layer["B.Cu"]["length_mm"] == pytest.approx(6.0, abs=1e-9)
        # In whole-copper mode the measured portion is the layer's copper.
        assert by_layer["F.Cu"]["measured_mm"] == pytest.approx(10.0, abs=1e-9)
        assert by_layer["B.Cu"]["measured_mm"] == pytest.approx(6.0, abs=1e-9)
        assert result["copper_length_mm"] == pytest.approx(16.0, abs=1e-6)


class TestBoardMeasurement:
    def test_board_lists_every_net_and_sums_routed_nets(self, tmp_path):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "F.Cu"),
            ("C", "1", 0.0, 5.0, "N2", "F.Cu"),
            ("D", "1", 3.0, 5.0, "N2", "F.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="two_nets")
        _append(path, emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0, "F.Cu", "N1")]))

        bundle = measure_board(path)

        assert bundle["count"] == 2
        assert sorted(board_nets(path)) == ["N1", "N2"]
        assert bundle["totals"]["routed_nets"] == 1
        assert bundle["totals"]["unrouted_nets"] == 1
        assert bundle["totals"]["length_mm"] == pytest.approx(10.0, abs=1e-6)
        assert bundle["totals"]["copper_length_mm"] == pytest.approx(10.0, abs=1e-6)
        n2 = next(net for net in bundle["nets"] if net["name"] == "N2")
        assert n2["unrouted"] is True
        assert n2["length_mm"] is None


class TestCopperComponents:
    """Same-net copper that touches is one component; a cut branch is two."""

    def test_a_connected_net_is_one_component(self, tmp_path):
        path = _two_pad_board(tmp_path)
        _append(path, emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0)]))

        assert copper_component_count(path, "N1") == 1

    def test_a_branch_within_the_half_widths_is_connected(self, tmp_path):
        path = _two_pad_board(tmp_path)
        _append(
            path,
            emit_segment_nodes(
                [
                    _segment(0.0, 0.0, 10.0, 0.0),
                    _segment(5.0, 0.15, 5.0, 5.0),
                ]
            ),
        )

        # 0.15 mm is inside the two half-widths (0.125 + 0.125).
        assert copper_component_count(path, "N1") == 1

    def test_a_pad_less_branch_away_from_the_track_is_a_second_island(self, tmp_path):
        path = _two_pad_board(tmp_path)
        _append(
            path,
            emit_segment_nodes(
                [
                    _segment(0.0, 0.0, 10.0, 0.0),
                    _segment(5.0, 0.5, 5.0, 5.0),
                ]
            ),
        )

        assert copper_component_count(path, "N1") == 2


class TestTouchingCopper:
    """A record endpoint touching another record's body is one island."""

    def test_t_junction_is_routed(self, tmp_path):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "F.Cu"),
            ("C", "1", 5.0, 5.0, "N1", "F.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="tee")
        _append(
            path,
            emit_segment_nodes(
                [
                    _segment(0.0, 0.0, 10.0, 0.0),
                    _segment(5.0, 0.0, 5.0, 5.0),
                ]
            ),
        )

        result = measure_net(path, "N1")

        assert result["unrouted"] is False
        assert result["unrouted_reason"] is None
        assert result["unconnected_pads"] == []
        assert result["length_mm"] == pytest.approx(15.0, abs=1e-6)
        assert result["track_length_mm"] == pytest.approx(15.0, abs=1e-6)

    def test_segment_endpoint_touching_an_arc_interior(self, tmp_path):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "F.Cu"),
            ("C", "1", 5.0, 10.0, "N1", "F.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="arc_touch")
        _append(
            path,
            emit_arc_nodes(
                [
                    OutputArc(
                        start=(0.0, 0.0),
                        mid=(5.0, 5.0),
                        end=(10.0, 0.0),
                        width=0.25,
                        layer="F.Cu",
                        net="N1",
                    )
                ]
            )
            + emit_segment_nodes([_segment(5.0, 5.0, 5.0, 10.0)]),
        )

        result = measure_net(path, "N1")

        assert result["unrouted"] is False
        assert result["unconnected_pads"] == []
        assert result["arc_length_mm"] == pytest.approx(5.0 * math.pi, abs=1e-6)
        assert result["track_length_mm"] == pytest.approx(5.0, abs=1e-6)
        assert result["length_mm"] == pytest.approx(5.0 * math.pi + 5.0, abs=1e-6)

    def test_crossing_copper_on_another_layer_stays_disconnected(self, tmp_path):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "F.Cu"),
            ("C", "1", 5.0, -5.0, "N1", "B.Cu"),
            ("D", "1", 5.0, 5.0, "N1", "B.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="cross_layers")
        _append(
            path,
            emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0, "F.Cu")])
            + emit_segment_nodes([_segment(5.0, -5.0, 5.0, 5.0, "B.Cu")]),
        )

        result = measure_net(path, "N1")

        assert result["unrouted"] is True
        assert result["unrouted_reason"] == "incomplete_connection"
        assert result["length_mm"] is None
        refs = sorted(pad["ref"] for pad in result["unconnected_pads"])
        assert refs == ["C", "D"]


class TestViaDepthAssumption:
    def _board(self, tmp_path, name, via_layers):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("B", "1", 20.0, 0.0, "N1", via_layers[1]),
        ]
        path = _write_board(tmp_path, pads, name=name)
        data = load_pcb(path)
        # Replace the board's truncated layer table with a four-copper table.
        for index, item in enumerate(data):
            if isinstance(item, list) and item and str(item[0]) == "layers":
                data[index] = [
                    sexpdata.Symbol("layers"),
                    [0, "F.Cu", "signal"],
                    [4, "In1.Cu", "signal"],
                    [6, "In2.Cu", "signal"],
                    [2, "B.Cu", "signal"],
                ]
                break
        data.extend(
            emit_segment_nodes(
                [
                    OutputSegment(
                        x1=0.0,
                        y1=0.0,
                        x2=10.0,
                        y2=0.0,
                        width=0.2,
                        layer="F.Cu",
                        net="N1",
                    )
                ]
            )
        )
        data.extend(
            emit_segment_nodes(
                [
                    OutputSegment(
                        x1=10.0,
                        y1=0.0,
                        x2=20.0,
                        y2=0.0,
                        width=0.2,
                        layer=via_layers[1],
                        net="N1",
                    )
                ]
            )
        )
        data.extend(
            emit_via_nodes(
                [
                    OutputVia(
                        x=10.0,
                        y=0.0,
                        diameter=0.6,
                        drill=0.3,
                        layers=(via_layers[0], via_layers[1]),
                        net="N1",
                    )
                ]
            )
        )
        save_pcb(path, data)
        return path

    def test_blind_via_is_flagged_as_assumed_through(self, tmp_path):
        path = self._board(tmp_path, "blind_via", ("F.Cu", "In1.Cu"))
        result = measure_net(path, "N1")

        assert result["via_count"] == 1
        assert result["vias_assumed_through"] is True
        assert result["via_length_mm"] == pytest.approx(1.6, abs=1e-9)
        assert result["length_mm"] == pytest.approx(21.6, abs=1e-6)

    def test_through_via_is_not_flagged(self, tmp_path):
        path = self._board(tmp_path, "through_via", ("F.Cu", "B.Cu"))
        result = measure_net(path, "N1")

        assert result["via_count"] == 1
        assert result["vias_assumed_through"] is False
        assert result["via_length_mm"] == pytest.approx(1.6, abs=1e-9)


class TestPerLayerDelayConsistency:
    def test_per_layer_delays_sum_to_the_net_delay_with_a_stub(self, tmp_path):
        path = _two_pad_board(tmp_path)
        _append(
            path,
            emit_segment_nodes(
                [
                    _segment(0.0, 0.0, 10.0, 0.0),
                    _segment(5.0, 0.0, 5.0, 4.0),
                ]
            ),
        )

        result = measure_net(path, "N1", per_layer=True)

        layers = [row for row in result["per_layer"] if row["layer"] != "vias"]
        assert math.fsum(row["delay_ps"] for row in layers) == pytest.approx(
            result["delay_ps"], abs=1e-6
        )
        assert math.fsum(row["copper_delay_ps"] for row in result["per_layer"]) == (
            pytest.approx(
                PS_PER_MM * result["copper_length_mm"] * math.sqrt(DEFAULT_EPS_R),
                abs=1e-6,
            )
        )
        (layer,) = layers
        assert layer["length_mm"] == pytest.approx(10.0, abs=1e-6)
        assert layer["track_mm"] == pytest.approx(14.0, abs=1e-6)

    def test_via_delay_is_a_per_layer_row(self, tmp_path):
        path = TestViaDepthAssumption()._board(tmp_path, "via_layers", ("F.Cu", "In1.Cu"))
        result = measure_net(path, "N1", per_layer=True)

        vias = [row for row in result["per_layer"] if row["layer"] == "vias"]
        assert len(vias) == 1
        assert vias[0]["length_mm"] == pytest.approx(1.6, abs=1e-9)
        assert math.fsum(row["delay_ps"] for row in result["per_layer"]) == (
            pytest.approx(result["delay_ps"], abs=1e-6)
        )


class TestInvariantGuards:
    def test_missing_tree_raises_measurement_error(self, tmp_path, monkeypatch):
        import kcaa.router.length as length_module

        path = _two_pad_board(tmp_path, name="guard_tree")
        _append(path, emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0)]))
        monkeypatch.setattr(length_module, "_connect_terminals", lambda *a, **k: None)

        with pytest.raises(length_module.MeasurementError):
            measure_net(path, "N1", pad_to_pad=True)

    def test_require_unit_rejects_none(self):
        from kcaa.router.meander import MeanderError, _require_unit

        with pytest.raises(MeanderError):
            _require_unit(None, 0.5, "trombone")


class TestSharedArcLength:
    def test_non_trivial_angle_270_degrees(self):
        from kcaa.router.length import arc_length_mm

        start = (2.0, 0.0)
        mid = (-math.sqrt(2.0), math.sqrt(2.0))
        end = (0.0, -2.0)
        assert arc_length_mm(start, mid, end) == pytest.approx(3.0 * math.pi, abs=1e-9)

    def test_degenerate_collinear_points_fall_back_to_the_chord(self):
        from kcaa.router.length import arc_length_mm

        assert arc_length_mm((0.0, 0.0), (1.0, 0.0), (2.0, 0.0)) == pytest.approx(2.0)

    def test_measure_net_uses_the_same_270_degree_arc_length(self, tmp_path):
        pads = [("A", "1", 2.0, 0.0, "N1", "F.Cu"), ("B", "1", 0.0, -2.0, "N1", "F.Cu")]
        path = _write_board(tmp_path, pads, name="arc270")
        _append(
            path,
            emit_arc_nodes(
                [
                    OutputArc(
                        start=(2.0, 0.0),
                        mid=(-math.sqrt(2.0), math.sqrt(2.0)),
                        end=(0.0, -2.0),
                        width=0.25,
                        layer="F.Cu",
                        net="N1",
                    )
                ]
            ),
        )
        result = measure_net(path, "N1")
        assert result["arc_length_mm"] == pytest.approx(3.0 * math.pi, abs=1e-6)
        assert result["length_mm"] == pytest.approx(3.0 * math.pi, abs=1e-6)


class TestCopperWidthTouches:
    @pytest.mark.parametrize("offset,expected", [(0.05, 14.95), (0.15, 14.85)])
    def test_branch_endpoint_inside_the_main_track_copper(self, tmp_path, offset, expected):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "F.Cu"),
            ("C", "1", 5.0, 5.0, "N1", "F.Cu"),
        ]
        path = _write_board(tmp_path, pads, name=f"touch_{offset}")
        _append(
            path,
            emit_segment_nodes(
                [
                    _segment(0.0, 0.0, 10.0, 0.0),
                    _segment(5.0, offset, 5.0, 5.0),
                ]
            ),
        )

        result = measure_net(path, "N1")

        assert result["length_mm"] == pytest.approx(expected, abs=1e-6)
        assert result["unrouted"] is False
        assert result["unconnected_pads"] == []


class TestPadsConnected:
    """Public connectivity query used by the routing pre-checks."""

    def test_direct_track_connects_true_and_bare_pads_false(self, tmp_path):
        path = _two_pad_board(tmp_path)
        assert pads_connected(path, "N1", ("A", "1"), ("B", "1")) is False
        _append(path, emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0)]))
        assert pads_connected(path, "N1", ("A", "1"), ("B", "1")) is True
        assert pads_connected(path, "N1", ("A", "1"), ("A", "1")) is True

    def test_multi_hop_through_a_third_pad(self, tmp_path):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("M", "1", 5.0, 5.0, "N1", "F.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "F.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="multihop")
        _append(
            path,
            emit_segment_nodes(
                [
                    _segment(0.0, 0.0, 5.0, 5.0),
                    _segment(5.0, 5.0, 10.0, 0.0),
                ]
            ),
        )
        assert pads_connected(path, "N1", ("A", "1"), ("B", "1")) is True

    def test_pour_connects_pads_and_unfilled_zone_does_not(self):
        from pathlib import Path

        fixtures = Path(__file__).parent / "fixtures"
        assert (
            pads_connected(
                str(fixtures / "zone_pour_only.kicad_pcb"),
                "/12VIN_LIM",
                ("Q101", "3"),
                ("F101", "1"),
            )
            is True
        )
        assert (
            pads_connected(
                str(fixtures / "zone_unfilled.kicad_pcb"),
                "/12VIN_LIM",
                ("Q101", "3"),
                ("F101", "1"),
            )
            is False
        )

    def test_thru_hole_multilayer_pads_through_a_via(self, tmp_path):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "*.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "*.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="tht")
        via = OutputVia(x=5.0, y=0.0, diameter=0.6, drill=0.3, layers=("F.Cu", "B.Cu"), net="N1")
        _append(
            path,
            emit_segment_nodes([_segment(0.0, 0.0, 5.0, 0.0, layer="F.Cu")])
            + emit_via_nodes([via])
            + emit_segment_nodes([_segment(5.0, 0.0, 10.0, 0.0, layer="B.Cu")]),
        )
        assert pads_connected(path, "N1", ("A", "1"), ("B", "1")) is True

    def test_pad_not_on_the_net_is_false(self, tmp_path):
        path = _two_pad_board(tmp_path)
        assert pads_connected(path, "N1", ("A", "1"), ("B", "2")) is False
        assert pads_connected(path, "N2", ("A", "1"), ("B", "1")) is False


class TestPointsConnected:
    """``points_connected`` attaches arbitrary copper points to the net graph."""

    def test_direct_segment_between_interior_points(self, tmp_path):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "F.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="points_segment")
        _append(path, emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0)]))

        assert (
            points_connected(
                path,
                "N1",
                (2.0, 0.0),
                (8.0, 0.0),
                start_layer="F.Cu",
                end_layer="F.Cu",
            )
            is True
        )
        assert (
            points_connected(
                path,
                "N1",
                (2.0, 0.4),
                (8.0, 0.0),
                start_layer="F.Cu",
                end_layer="F.Cu",
            )
            is False
        )

    def test_arc_uses_true_curve_not_chord(self, tmp_path):
        path = _write_board(
            tmp_path,
            [("A", "1", 0.0, 0.0, "N1", "F.Cu")],
            name="points_arc",
        )
        _append(
            path,
            emit_arc_nodes(
                [
                    OutputArc(
                        start=(0.0, 0.0),
                        mid=(5.0, 5.0),
                        end=(10.0, 0.0),
                        width=0.2,
                        layer="F.Cu",
                        net="N1",
                    )
                ]
            ),
        )
        # Apex (on the circle) and arc start share the arc's node.
        assert (
            points_connected(
                path,
                "N1",
                (5.0, 5.0),
                (9.0, 3.0),
                start_layer="F.Cu",
                end_layer="F.Cu",
            )
            is True
        )
        # The chord midpoint is 5 mm from the arc copper, not on it.
        assert (
            points_connected(
                path,
                "N1",
                (5.0, 5.0),
                (5.0, 0.0),
                start_layer="F.Cu",
                end_layer="F.Cu",
            )
            is False
        )

    def test_pad_copper_points(self, tmp_path):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "F.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="points_pad")
        # Two points inside the same pad share its node.
        assert (
            points_connected(
                path,
                "N1",
                (0.1, 0.1),
                (-0.1, 0.0),
                start_layer="F.Cu",
                end_layer="F.Cu",
            )
            is True
        )
        # Different pads with no copper between them are disconnected.
        assert (
            points_connected(
                path,
                "N1",
                (0.0, 0.0),
                (10.0, 0.0),
                start_layer="F.Cu",
                end_layer="F.Cu",
            )
            is False
        )

    def test_via_and_multi_hop_through_pads(self, tmp_path):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("M", "1", 5.0, 5.0, "N1", "F.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "F.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="points_multihop")
        _append(
            path,
            emit_segment_nodes(
                [
                    _segment(0.0, 0.0, 5.0, 5.0),
                    _segment(5.0, 5.0, 10.0, 0.0),
                ]
            ),
        )
        assert (
            points_connected(
                path,
                "N1",
                (2.0, 2.0),
                (8.0, 2.0),
                start_layer="F.Cu",
                end_layer="F.Cu",
            )
            is True
        )

        via_path = _write_board(
            tmp_path,
            [("A", "1", 0.0, 0.0, "N1", "F.Cu")],
            name="points_via",
        )
        _append(via_path, emit_via_nodes([_via(5.0, 0.0)]))
        # The via disc connects its F.Cu side to its B.Cu side.
        assert (
            points_connected(
                via_path,
                "N1",
                (5.1, 0.0),
                (5.0, 0.0),
                start_layer="F.Cu",
                end_layer="B.Cu",
            )
            is True
        )
        # A point off copper contributes no node.
        assert (
            points_connected(
                via_path,
                "N1",
                (0.0, 0.0),
                (5.1, 0.0),
                start_layer="F.Cu",
                end_layer="B.Cu",
            )
            is False
        )

    def test_cross_layer_through_via_connects_points(self, tmp_path):
        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "B.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="points_cross_layer")
        _append(
            path,
            emit_segment_nodes([_segment(0.0, 0.0, 5.0, 0.0, layer="F.Cu")])
            + emit_via_nodes([_via(5.0, 0.0)])
            + emit_segment_nodes([_segment(5.0, 0.0, 10.0, 0.0, layer="B.Cu")]),
        )
        assert (
            points_connected(
                path,
                "N1",
                (1.0, 0.0),
                (9.0, 0.0),
                start_layer="F.Cu",
                end_layer="B.Cu",
            )
            is True
        )
        # Wrong layer for an endpoint contributes no copper.
        assert (
            points_connected(
                path,
                "N1",
                (1.0, 0.0),
                (9.0, 0.0),
                start_layer="B.Cu",
                end_layer="B.Cu",
            )
            is False
        )

    def test_filled_pour_connects_points_and_layer_matters(self):
        from pathlib import Path

        fixtures = Path(__file__).parent / "fixtures"
        path = str(fixtures / "zone_pour_only.kicad_pcb")
        assert (
            points_connected(
                path,
                "/12VIN_LIM",
                (18.0, 110.0),
                (20.0, 104.0),
                start_layer="F.Cu",
                end_layer="F.Cu",
            )
            is True
        )
        assert (
            points_connected(
                path,
                "/12VIN_LIM",
                (18.0, 110.0),
                (20.0, 104.0),
                start_layer="B.Cu",
                end_layer="F.Cu",
            )
            is False
        )

    def test_point_off_copper_is_false(self, tmp_path):
        pads = [("A", "1", 0.0, 0.0, "N1", "F.Cu")]
        path = _write_board(tmp_path, pads, name="points_off_copper")
        assert (
            points_connected(
                path,
                "N1",
                (0.0, 0.0),
                (40.0, 40.0),
                start_layer="F.Cu",
                end_layer="F.Cu",
            )
            is False
        )


class TestPadToPadPieces:
    def test_tree_piece_is_returned_not_the_whole_record(self, tmp_path):
        from kcaa.router.length import pad_to_pad_segments

        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("B", "1", 1.0, 0.0, "N1", "F.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="tree_piece")
        _append(path, emit_segment_nodes([_segment(0.0, 0.0, 100.0, 0.0)]))

        assert measure_net(path, "N1")["length_mm"] == pytest.approx(1.0, abs=1e-6)
        (piece,) = pad_to_pad_segments(path, "N1")
        assert piece.start == pytest.approx((0.0, 0.0))
        assert piece.end == pytest.approx((1.0, 0.0))
        assert piece.length_mm == pytest.approx(1.0, abs=1e-6)
        assert piece.source is not None
        assert piece.source.start == pytest.approx((0.0, 0.0))
        assert piece.source.end == pytest.approx((100.0, 0.0))

    def test_piece_window_stays_on_the_source_when_a_parallel_track_touches(self, tmp_path):
        """A width-touching parallel record must not lend its line to a piece."""
        from kcaa.router.length import pad_to_pad_segments

        pads = [
            ("A", "1", 0.0, 0.0, "N1", "F.Cu"),
            ("B", "1", 10.0, 0.0, "N1", "F.Cu"),
        ]
        path = _write_board(tmp_path, pads, name="parallel_touch")
        _append(
            path,
            emit_segment_nodes(
                [
                    _segment(0.0, 0.0, 10.0, 0.0),
                    _segment(2.0, 0.15, 8.0, 0.15),
                ]
            ),
        )

        pieces = pad_to_pad_segments(path, "N1")

        assert len(pieces) == 3
        assert {id(piece.source) for piece in pieces} == {id(pieces[0].source)}
        assert pieces[0].start == pytest.approx((0.0, 0.0))
        assert pieces[0].end == pytest.approx((2.0, 0.0))
        assert pieces[1].start == pytest.approx((2.0, 0.0))
        assert pieces[1].end == pytest.approx((8.0, 0.0))
        assert pieces[2].start == pytest.approx((8.0, 0.0))
        assert pieces[2].end == pytest.approx((10.0, 0.0))
