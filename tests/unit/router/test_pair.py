"""
Unit tests for kcaa/router/pair.py — corridor, offsets, paired vias,
uncoupled accounting.

Boards are minimal hand-written pad skeletons persisted through the
product's own ``save_pcb``; netclass values are written with
:func:`kcaa.utils.net_settings.set_net_class_in_pro`, never hand-typed.
"""

import json
import math
import os

import pytest
from shapely.geometry import LineString, Point, Polygon

from kcaa.router.length import measure_net, net_polylines
from kcaa.router.pair import (
    PairRouteFailure,
    PairRouteRequest,
    couple_metrics,
    route_diff_pair,
)
from kcaa.router.pns.direction45 import ArcSeg
from kcaa.router.world_model import build_world_model, pair_corridor_obstacle
from kcaa.utils.cancellation import CancelToken, RouteCancelled
from kcaa.utils.net_settings import set_net_class_in_pro
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb


def _pad_pair_sexp(ref, x, *, tht=False, offset=1.6):
    pad_kind = "thru_hole circle" if tht else "smd rect"
    layers = '"*.Cu" "*.Mask"' if tht else '"F.Cu"'
    drill = " (drill 0.4)" if tht else ""
    size = "0.8 0.8" if tht else "0.5 0.5"
    return f"""\t(footprint "Test:PAIR"
\t\t(layer "F.Cu")
\t\t(at {x} 0)
\t\t(property "Reference" "{ref}")
\t\t(pad "1" {pad_kind} (at 0 -{offset}) (size {size}){drill} (layers {layers}) (net "USB_P"))
\t\t(pad "2" {pad_kind} (at 0 {offset}) (size {size}){drill} (layers {layers}) (net "USB_N"))
\t)
"""


def _blocker_sexp(x=10.0, y=0.0, size=1.0):
    return f"""\t(footprint "Test:BLOCK"
\t\t(layer "F.Cu")
\t\t(at {x} {y})
\t\t(property "Reference" "D1")
\t\t(pad "1" smd rect (at 0 0) (size {size} {size}) (layers "F.Cu") (net "GND"))
\t)
"""


def write_pair_board(tmp_path, *, name="pair", tht=False, blocker=False, bind_gap=True):
    """Write a two-station pair board and a netclass project; return pcb path."""
    pcb = tmp_path / f"{name}.kicad_pcb"
    text = (
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n'
        "\t(general\n\t\t(thickness 1.6)\n\t)\n"
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(31 "B.Cu" signal)\n'
        '\t\t(44 "Edge.Cuts" user)\n'
        "\t)\n"
        '\t(net "USB_P")\n'
        '\t(net "USB_N")\n'
        '\t(net "GND")\n'
    )
    text += _pad_pair_sexp("J1", 0, tht=tht)
    text += _pad_pair_sexp("J2", 20, tht=tht)
    if blocker:
        text += _blocker_sexp()
    text += (
        "\t(gr_rect (start -5 -5) (end 25 5) (stroke (width 0.1) (type solid)) "
        '(fill none) (layer "Edge.Cuts"))\n)\n'
    )
    pcb.write_text(text, encoding="utf-8")
    # Normalize the skeleton through the product writer.
    save_pcb(str(pcb), load_pcb(str(pcb)))
    if os.path.exists(str(pcb) + ".bak"):
        os.remove(str(pcb) + ".bak")

    pro = tmp_path / f"{name}.kicad_pro"
    pro.write_text(
        json.dumps(
            {
                "board": {
                    "design_settings": {
                        "rules": {
                            "min_clearance": 0.2,
                            "min_track_width": 0.15,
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
                            "track_width": 0.2,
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
    fields = {
        "diff_pair_width": 0.2,
        "diff_pair_via_gap": 0.2,
    }
    if bind_gap:
        fields["diff_pair_gap"] = 0.2
    set_net_class_in_pro(str(pro), "Default", fields)
    return str(pcb)


def _request(pcb, **kwargs):
    params = {
        "pcb_path": pcb,
        "ref_p": "J1",
        "pad_p": "1",
        "ref_n": "J2",
        "pad_n": "2",
        "net_p": "USB_P",
        "net_n": "USB_N",
    }
    params.update(kwargs)
    return PairRouteRequest(**params)


def _arc_centre(arc):
    seg = ArcSeg(start=arc.start, mid=arc.mid, end=arc.end, radius=0.0)
    centre = seg.center()
    radius = math.hypot(arc.start[0] - centre[0], arc.start[1] - centre[1])
    return centre, radius


class TestStraightPair:
    def test_gap_matches_netclass_within_5um(self, tmp_path):
        """Acceptance 1: the coupled-run gap equals diff_pair_gap ±5 µm."""
        pcb = write_pair_board(tmp_path)
        result = route_diff_pair(_request(pcb))

        assert result.gap == pytest.approx(0.2)
        assert result.width == pytest.approx(0.2)
        assert result.gap_source == "netclass:diff_pair_gap"
        assert result.width_source == "netclass:diff_pair_width"
        assert result.measured_gap_mm == pytest.approx(0.2, abs=5e-6)

        # Independent geometric check from the emitted centrelines.
        p_ys = {round(s.y1, 6) for s in result.segments if s.net == "USB_P" and s.y1 == s.y2}
        n_ys = {round(s.y1, 6) for s in result.segments if s.net == "USB_N" and s.y1 == s.y2}
        assert p_ys == {-0.2}
        assert n_ys == {0.2}

    def test_coupled_and_uncoupled_lengths(self, tmp_path):
        pcb = write_pair_board(tmp_path)
        result = route_diff_pair(_request(pcb))

        # Station midpoints at y=0; pads at y=±1.6 → 1.4 mm fanout each end.
        # Coupled run is the 20 mm corridor; P total = 1.4 + 20 + 1.4.
        assert result.coupled_mm == pytest.approx(20.0, abs=1e-6)
        assert result.uncoupled_mm == pytest.approx(2.8, abs=1e-6)
        assert result.coupled_ratio == pytest.approx(20.0 / 22.8, abs=1e-6)
        assert result.length_p_mm == pytest.approx(22.8, abs=1e-6)
        assert result.length_n_mm == pytest.approx(22.8, abs=1e-6)
        assert result.skew_mm == pytest.approx(0.0, abs=1e-6)

    def test_neck_down_reaches_both_pad_centres(self, tmp_path):
        pcb = write_pair_board(tmp_path)
        result = route_diff_pair(_request(pcb))

        assert result.p_points[0] == pytest.approx((0.0, -1.6))
        assert result.p_points[-1] == pytest.approx((20.0, -1.6))
        assert result.n_points[0] == pytest.approx((0.0, 1.6))
        assert result.n_points[-1] == pytest.approx((20.0, 1.6))

    def test_max_uncoupled_exceeded_fails(self, tmp_path):
        pcb = write_pair_board(tmp_path)
        with pytest.raises(PairRouteFailure) as excinfo:
            route_diff_pair(_request(pcb, max_uncoupled_mm=0.5))
        assert "uncoupled length" in str(excinfo.value)
        assert excinfo.value.detail["stage"] == "uncoupled-limit"

    def test_couple_metrics_is_symmetric_length_meter(self):
        """One-line check that the metric uses the P trace's length."""
        metrics = couple_metrics(
            [[(0.0, 0.0), (10.0, 0.0)]],
            [[(0.0, 0.4), (10.0, 0.4)]],
            width=0.2,
            gap=0.2,
        )
        assert metrics["coupled_mm"] == pytest.approx(10.0, abs=1e-6)
        assert metrics["uncoupled_mm"] == pytest.approx(0.0, abs=1e-6)
        assert metrics["measured_gap_mm"] == pytest.approx(0.2, abs=1e-6)


class TestDetourCorners:
    def test_detour_keeps_gap_and_emits_cocircular_arcs(self, tmp_path):
        """A blocked corridor bends; both traces turn about one centre."""
        pcb = write_pair_board(tmp_path, name="detour", blocker=True)
        result = route_diff_pair(_request(pcb, width=0.2, gap=0.2))

        assert result.arcs, "detour must emit corner arcs"
        assert result.measured_gap_mm == pytest.approx(0.2, abs=5e-6)

        p_arcs = [arc for arc in result.arcs if arc.net == "USB_P"]
        n_arcs = [arc for arc in result.arcs if arc.net == "USB_N"]
        assert p_arcs and n_arcs

        pairs = 0
        for p_arc in p_arcs:
            p_centre, p_radius = _arc_centre(p_arc)
            for n_arc in n_arcs:
                n_centre, n_radius = _arc_centre(n_arc)
                if (
                    math.hypot(p_centre[0] - n_centre[0], p_centre[1] - n_centre[1]) <= 1e-6
                    and abs(abs(p_radius - n_radius) - 0.4) <= 1e-6
                ):
                    pairs += 1
        assert pairs >= 1, "expected concentric (cocircular) P/N corner arcs"

    def test_detour_does_not_cross_the_blocker(self, tmp_path):
        """Independent clearance check against the blocker pad (engine audit
        already ran inside ``route_diff_pair``)."""
        pcb = write_pair_board(tmp_path, name="detour2", blocker=True)
        result = route_diff_pair(_request(pcb))

        blocker = Polygon([(9.5, -0.5), (10.5, -0.5), (10.5, 0.5), (9.5, 0.5)])
        for segment in result.segments:
            copper = LineString([(segment.x1, segment.y1), (segment.x2, segment.y2)]).buffer(
                segment.width / 2.0, cap_style="round"
            )
            assert copper.distance(blocker) >= 0.2 - 1e-6
        # The route actually left the straight line to clear the pad.
        assert any(abs(segment.y1) > 0.3 for segment in result.segments if segment.y1 == segment.y2)


class TestPairedVias:
    def test_both_vias_share_the_station_and_via_gap(self, tmp_path):
        pcb = write_pair_board(tmp_path, name="vias", tht=True)
        result = route_diff_pair(
            _request(
                pcb,
                waypoints=[{"kind": "via", "pos": [10.0, 0.0], "to_layer": "B.Cu"}],
            )
        )

        assert result.layers_used == ["F.Cu", "B.Cu"]
        assert len(result.vias) == 2
        p_via = next(v for v in result.vias if v.net == "USB_P")
        n_via = next(v for v in result.vias if v.net == "USB_N")
        assert p_via.x == pytest.approx(10.0)
        assert n_via.x == pytest.approx(10.0)
        centre_gap = math.hypot(p_via.x - n_via.x, p_via.y - n_via.y)
        edge_gap = centre_gap - (p_via.diameter / 2 + n_via.diameter / 2)
        assert edge_gap == pytest.approx(0.2, abs=1e-6)
        assert result.via_sites[0]["pos"] == pytest.approx([10.0, 0.0])

    def test_no_automatic_layer_change_without_via_anchor(self, tmp_path):
        """SMD end pads cannot terminate on a layer the corridor never reaches."""
        pcb = write_pair_board(tmp_path, name="smd_layers")
        with pytest.raises(PairRouteFailure) as excinfo:
            route_diff_pair(
                _request(
                    pcb,
                    waypoints=[{"kind": "via", "pos": [10.0, 0.0], "to_layer": "B.Cu"}],
                )
            )
        assert "do not carry" in str(excinfo.value)


class TestResolutionAndValidation:
    def test_explicit_width_and_gap_win(self, tmp_path):
        pcb = write_pair_board(tmp_path)
        result = route_diff_pair(_request(pcb, width=0.3, gap=0.25))

        assert result.width == pytest.approx(0.3)
        assert result.gap == pytest.approx(0.25)
        assert result.width_source == "explicit"
        assert result.gap_source == "explicit"
        assert result.measured_gap_mm == pytest.approx(0.25, abs=5e-6)

    def test_gap_falls_back_to_clearance_when_netclass_unbound(self, tmp_path):
        pcb = write_pair_board(tmp_path, name="unbound", bind_gap=False)

        result = route_diff_pair(_request(pcb))
        assert result.gap_source == "design_rules:clearance"
        assert result.gap == pytest.approx(0.2)

    @pytest.mark.parametrize("slot", ["width", "gap", "via_gap", "max_uncoupled_mm"])
    def test_booleans_are_not_numbers(self, tmp_path, slot):
        pcb = write_pair_board(tmp_path, name=f"bool_{slot}")
        with pytest.raises(PairRouteFailure) as excinfo:
            route_diff_pair(_request(pcb, **{slot: True}))
        assert "boolean" in str(excinfo.value)

    def test_equal_nets_are_rejected(self, tmp_path):
        pcb = write_pair_board(tmp_path)
        with pytest.raises(PairRouteFailure) as excinfo:
            route_diff_pair(_request(pcb, net_n="USB_P"))
        assert "must differ" in str(excinfo.value)

    def test_missing_pad_is_named(self, tmp_path):
        pcb = write_pair_board(tmp_path)
        with pytest.raises(PairRouteFailure) as excinfo:
            route_diff_pair(_request(pcb, pad_n="9"))
        assert "J2/9" in str(excinfo.value)

    def test_pad_ownership_is_checked(self, tmp_path):
        pcb = write_pair_board(tmp_path)
        with pytest.raises(PairRouteFailure) as excinfo:
            route_diff_pair(_request(pcb, net_p="GND"))
        assert "not net_p" in str(excinfo.value)

    def test_pre_cancelled_token_raises_route_cancelled(self, tmp_path):
        pcb = write_pair_board(tmp_path)
        token = CancelToken()
        token.cancel()
        with pytest.raises(RouteCancelled):
            route_diff_pair(_request(pcb), cancel=token)
        # Nothing written by the router itself.
        assert not os.path.exists(pcb + ".bak")


class TestCorridorWorldModel:
    def test_corridor_is_one_obstacle_covering_both_traces(self, tmp_path):
        pcb = write_pair_board(tmp_path)
        result = route_diff_pair(_request(pcb))

        corridor = pair_corridor_obstacle(
            result.centre_points, 2 * result.width + result.gap, {"F.Cu"}
        )
        assert corridor.kind == "corridor"
        # Offsets (not the neck-down fanouts) live inside the corridor.
        for point in result.p_points[1:-1] + result.n_points[1:-1]:
            assert corridor.shape.buffer(1e-6).contains(Point(point))

    def test_single_net_world_model_has_no_corridor_objects(self, tmp_path):
        pcb = write_pair_board(tmp_path)
        model = build_world_model(pcb)
        assert not [obs for obs in model.obstacles if obs.kind == "corridor"]


class TestLengthModuleReuse:
    def test_written_traces_are_measured_by_length_module(self, tmp_path):
        pcb = write_pair_board(tmp_path)
        result = route_diff_pair(_request(pcb))

        # Write the pair the way the tool does, then measure the file.
        data = load_pcb(pcb)
        from kcaa.router.path_postprocess import emit_arc_nodes, emit_segment_nodes

        data.extend(emit_segment_nodes(result.segments))
        data.extend(emit_arc_nodes(result.arcs))
        save_pcb(pcb, data)

        p = measure_net(pcb, "USB_P", pad_to_pad=True)
        n = measure_net(pcb, "USB_N", pad_to_pad=True)
        assert p["unrouted"] is False
        assert n["unrouted"] is False
        assert p["length_mm"] == pytest.approx(result.length_p_mm, abs=1e-6)
        assert n["length_mm"] == pytest.approx(result.length_n_mm, abs=1e-6)
        metrics = couple_metrics(
            net_polylines(pcb, "USB_P"),
            net_polylines(pcb, "USB_N"),
            result.width,
            result.gap,
        )
        assert metrics["measured_gap_mm"] == pytest.approx(0.2, abs=5e-6)


class TestSoftWaypoints:
    def test_soft_waypoint_splits_the_corridor_without_a_via(self, tmp_path):
        """A soft waypoint makes multiple legs joined on one layer (no via)."""
        pcb = write_pair_board(tmp_path, name="soft_wp", blocker=False)
        result = route_diff_pair(
            _request(pcb, waypoints=[{"kind": "waypoint", "pos": [10.0, 3.0], "tol_mm": 0.5}])
        )

        assert result.via_sites == []
        assert len(result.vias) == 0
        assert result.layers_used == ["F.Cu"]
        assert result.waypoint_violated is False
        assert result.segments
        # The joined traces are continuous: every side reaches both pads.
        assert result.p_points[0] == pytest.approx((0.0, -1.6))
        assert result.p_points[-1] == pytest.approx((20.0, -1.6))
        assert result.n_points[0] == pytest.approx((0.0, 1.6))
        assert result.n_points[-1] == pytest.approx((20.0, 1.6))
        # Some copper reaches the waypoint's neighbourhood.
        assert any(
            math.hypot(point[0] - 10.0, point[1] - 3.0) <= 1.0 for point in result.centre_points
        )

    def test_soft_waypoint_traces_measure_after_write(self, tmp_path):
        from kcaa.router.path_postprocess import emit_arc_nodes, emit_segment_nodes

        pcb = write_pair_board(tmp_path, name="soft_wp_write")
        result = route_diff_pair(
            _request(pcb, waypoints=[{"kind": "waypoint", "pos": [10.0, 3.0], "tol_mm": 0.5}])
        )
        data = load_pcb(pcb)
        data.extend(emit_segment_nodes(result.segments))
        data.extend(emit_arc_nodes(result.arcs))
        save_pcb(pcb, data)

        p = measure_net(pcb, "USB_P", pad_to_pad=True)
        n = measure_net(pcb, "USB_N", pad_to_pad=True)
        assert p["unrouted"] is False and n["unrouted"] is False
        assert p["length_mm"] == pytest.approx(result.length_p_mm, abs=1e-6)
        assert n["length_mm"] == pytest.approx(result.length_n_mm, abs=1e-6)
