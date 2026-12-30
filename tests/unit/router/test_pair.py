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
    pair_skew_from_file,
    route_diff_pair,
)
from kcaa.router.pns.direction45 import ArcSeg
from kcaa.router.world_model import build_world_model, pair_corridor_obstacle
from kcaa.utils.cancellation import CancelToken, RouteCancelled
from kcaa.utils.net_settings import set_net_class_in_pro
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb


def _pad_pair_sexp(ref, x, *, tht=False, offset=1.6, p_negative=True):
    pad_kind = "thru_hole circle" if tht else "smd rect"
    layers = '"*.Cu" "*.Mask"' if tht else '"F.Cu"'
    drill = " (drill 0.4)" if tht else ""
    size = "0.8 0.8" if tht else "0.5 0.5"
    p_y = -offset if p_negative else offset
    n_y = offset if p_negative else -offset
    return f"""\t(footprint "Test:PAIR"
\t\t(layer "F.Cu")
\t\t(at {x} 0)
\t\t(property "Reference" "{ref}")
\t\t(pad "1" {pad_kind} (at 0 {p_y}) (size {size}){drill} (layers {layers}) (net "USB_P"))
\t\t(pad "2" {pad_kind} (at 0 {n_y}) (size {size}){drill} (layers {layers}) (net "USB_N"))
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


def write_pair_board(
    tmp_path,
    *,
    name="pair",
    tht=False,
    blocker=False,
    bind_gap=True,
    p_negative=True,
    hole_to_hole=None,
):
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
    text += _pad_pair_sexp("J1", 0, tht=tht, p_negative=p_negative)
    text += _pad_pair_sexp("J2", 20, tht=tht, p_negative=p_negative)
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
                            **(
                                {"min_hole_to_hole": hole_to_hole}
                                if hole_to_hole is not None
                                else {}
                            ),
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

    @pytest.mark.parametrize(
        ("requested", "achieved"),
        [(0.1, 0.2), (0.2, 0.2), (0.5, 0.5)],
    )
    def test_via_gap_is_a_lower_bound_and_reports_the_achieved_gap(
        self, tmp_path, requested, achieved
    ):
        """The request is echoed; the achieved edge gap is measured per site."""
        pcb = write_pair_board(tmp_path, name=f"via_gap_{requested}", tht=True)
        result = route_diff_pair(
            _request(
                pcb,
                waypoints=[{"kind": "via", "pos": [10.0, 0.0], "to_layer": "B.Cu"}],
                via_gap=requested,
            )
        )

        assert result.via_gap == pytest.approx(requested)
        (site,) = result.via_sites
        p_via = next(v for v in result.vias if v.net == "USB_P")
        n_via = next(v for v in result.vias if v.net == "USB_N")
        measured = (
            math.hypot(p_via.x - n_via.x, p_via.y - n_via.y)
            - (p_via.diameter + n_via.diameter) / 2.0
        )
        assert measured == pytest.approx(achieved, abs=1e-6)
        assert site["edge_gap_mm"] == pytest.approx(measured, abs=1e-6)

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


# ---------------------------------------------------------------------------
# Paired-via orientation and P/N cross-net audit (review P0)
# ---------------------------------------------------------------------------


def _written_net_layer_union(pcb_path, net, layer):
    """Buffered written copper for *net* on *layer* (segments/arcs/vias)."""
    from shapely.geometry import LineString, Point
    from shapely.ops import unary_union

    from kcaa.utils.sexp_utils import sym_str as _sym

    shapes = []
    for item in load_pcb(pcb_path):
        if not (isinstance(item, list) and item):
            continue
        tag = _sym(item[0])
        if tag not in ("segment", "arc", "via"):
            continue
        node_net = None
        node_layer = None
        for sub in item:
            if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "net":
                node_net = _sym(sub[1])
            if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "layer":
                node_layer = _sym(sub[1])
        if node_net != net:
            continue
        if tag == "segment":
            if node_layer != layer:
                continue
            pts = []
            for sub in item:
                if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) in ("start", "end"):
                    pts.append((float(sub[1]), float(sub[2])))
            shapes.append(LineString(pts).buffer(0.1, cap_style="round"))
        elif tag == "arc":
            if node_layer != layer:
                continue
            pts = []
            for tag_name in ("start", "mid", "end"):
                for sub in item:
                    if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == tag_name:
                        pts.append((float(sub[1]), float(sub[2])))
            raw = ArcSeg(start=pts[0], mid=pts[1], end=pts[2], radius=0.0)
            centre = raw.center()
            radius = math.hypot(pts[0][0] - centre[0], pts[0][1] - centre[1])
            sampled = ArcSeg(start=pts[0], mid=pts[1], end=pts[2], radius=radius).as_polyline(n=64)
            shapes.append(LineString(sampled).buffer(0.1, cap_style="round"))
        else:  # via
            layers_node = None
            at = None
            for sub in item:
                if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "layers":
                    layers_node = sub
                if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "at":
                    at = sub
            if at is None or layers_node is None:
                continue
            via_layers = {_sym(v) for v in layers_node[1:]}
            if layer not in via_layers:
                continue
            shapes.append(Point(float(at[1]), float(at[2])).buffer(0.3, resolution=64))
    return unary_union(shapes) if shapes else None


def _write_route(pcb, result):
    from kcaa.router.path_postprocess import emit_arc_nodes, emit_segment_nodes, emit_via_nodes

    data = load_pcb(pcb)
    data.extend(emit_segment_nodes(result.segments))
    data.extend(emit_arc_nodes(result.arcs))
    data.extend(emit_via_nodes(result.vias))
    save_pcb(pcb, data)
    return pcb


class TestPairedViaOrientation:
    @pytest.mark.parametrize("p_negative", [True, False])
    def test_vias_sit_on_their_trace_side_and_keep_clearance(self, tmp_path, p_negative):
        """Both pad orientations: written P/N clearance is exactly the gap."""
        pcb = write_pair_board(
            tmp_path,
            name=f"via_orient_{p_negative}",
            tht=True,
            p_negative=p_negative,
        )
        result = route_diff_pair(
            _request(
                pcb,
                waypoints=[{"kind": "via", "pos": [10.0, 0.0], "to_layer": "B.Cu"}],
            )
        )
        assert len(result.vias) == 2
        _write_route(pcb, result)

        for layer in ("F.Cu", "B.Cu"):
            p_copper = _written_net_layer_union(pcb, "USB_P", layer)
            n_copper = _written_net_layer_union(pcb, "USB_N", layer)
            assert p_copper is not None and n_copper is not None
            assert p_copper.distance(n_copper) == pytest.approx(0.2, abs=1e-6)

        p_via = next(via for via in result.vias if via.net == "USB_P")
        n_via = next(via for via in result.vias if via.net == "USB_N")
        expected = -0.4 if p_negative else 0.4
        assert p_via.y == pytest.approx(expected, abs=1e-6)
        assert n_via.y == pytest.approx(-expected, abs=1e-6)
        assert p_via.x == pytest.approx(10.0)
        assert n_via.x == pytest.approx(10.0)

    def test_forced_crossing_is_refused_with_reason(self, tmp_path):
        """A pair that would touch P/N copper fails loudly, never writes."""
        import kcaa.router.pair as pair_module

        pcb = write_pair_board(tmp_path, name="forced_cross")
        before = open(pcb, "rb").read()
        with pytest.raises(pair_module.PairRouteFailure) as excinfo:
            route_diff_pair(_request(pcb, gap=0.0))
        assert "P/N copper overlap" in str(excinfo.value)
        assert excinfo.value.detail["stage"] == "pair-cross-net-audit"
        assert open(pcb, "rb").read() == before


class TestCorridorRegistration:
    def test_later_legs_receive_the_whole_corridor(self, tmp_path, monkeypatch):
        """The second leg's engine call gets the first leg as ONE corridor."""
        import kcaa.router.pair as pair_module

        calls = []
        real_engine = pair_module.route_engine

        def recorder(*args, **kwargs):
            calls.append(list(kwargs.get("extra_fixed") or ()))
            return real_engine(*args, **kwargs)

        monkeypatch.setattr(pair_module, "route_engine", recorder)
        pcb = write_pair_board(tmp_path, name="corridor_reg")
        result = route_diff_pair(
            _request(pcb, waypoints=[{"kind": "waypoint", "pos": [10.0, 3.0], "tol_mm": 0.5}])
        )

        assert len(calls) >= 2
        assert calls[0] == []
        assert [obstacle.kind for obstacle in calls[1]] == ["corridor"]
        assert calls[1][0].layers == frozenset({"F.Cu"})
        assert result.layers_used == ["F.Cu"]


class TestPairCouplingTotals:
    def test_ceiling_sees_the_worse_side(self):
        from kcaa.router.pair import _pair_coupling_totals

        p_lines = [[(0.0, 0.0), (10.0, 0.0)]]
        n_lines = [[(0.0, 0.4), (10.0, 0.4)], [(20.0, 0.4), (24.0, 0.4)]]

        totals = _pair_coupling_totals(p_lines, n_lines, 0.2, 0.2)

        assert totals["uncoupled_side"] == "n"
        assert totals["uncoupled_mm"] == pytest.approx(4.0, abs=0.2)
        assert totals["coupled_mm"] == pytest.approx(10.0, abs=0.2)


class TestGapBelowClearance:
    def test_explicit_gap_below_board_clearance_routes(self, tmp_path):
        """The pair's own gap governs; board clearance is not an overlap."""
        pcb = write_pair_board(tmp_path, name="gap_below_clearance")
        result = route_diff_pair(_request(pcb, gap=0.1))
        _write_route(pcb, result)

        distance = _written_net_layer_union(pcb, "USB_P", "F.Cu").distance(
            _written_net_layer_union(pcb, "USB_N", "F.Cu")
        )
        assert distance == pytest.approx(0.1, abs=1e-5)


class TestViaAfterWaypoint:
    @pytest.mark.parametrize("p_negative", [True, False])
    def test_via_after_direction_change_keeps_clearance(self, tmp_path, p_negative):
        """A layer change after a bend clears both traces on both layers."""
        pcb = write_pair_board(
            tmp_path,
            name=f"via_after_waypoint_{p_negative}",
            tht=True,
            p_negative=p_negative,
        )
        result = route_diff_pair(
            _request(
                pcb,
                waypoints=[
                    {"kind": "waypoint", "pos": [10.0, 3.0], "tol_mm": 0.0},
                    {"kind": "via", "pos": [15.0, 0.0], "to_layer": "B.Cu"},
                ],
            )
        )
        _write_route(pcb, result)

        assert len(result.vias) == 2
        assert result.layers_used == ["F.Cu", "B.Cu"]
        for layer in ("F.Cu", "B.Cu"):
            p_copper = _written_net_layer_union(pcb, "USB_P", layer)
            n_copper = _written_net_layer_union(pcb, "USB_N", layer)
            assert p_copper is not None and n_copper is not None
            assert p_copper.distance(n_copper) == pytest.approx(0.2, abs=1e-4)

    def test_sharp_corner_widens_until_both_traces_clear(self, tmp_path):
        """The required-half formula widens the station at a sharp corner."""
        pcb = write_pair_board(tmp_path, name="sharp_corner", tht=True)
        result = route_diff_pair(
            _request(
                pcb,
                waypoints=[
                    {"kind": "waypoint", "pos": [17.5, -4.33], "tol_mm": 0.0},
                    {"kind": "via", "pos": [15.0, 0.0], "to_layer": "B.Cu"},
                ],
                via_gap=0.0,
            )
        )
        _write_route(pcb, result)

        (site,) = result.via_sites
        # The request was 0; the formula's half dominates and the accepted
        # layout is far wider than the requested value.
        assert site["edge_gap_mm"] == pytest.approx(1.490501, abs=1e-5)
        for layer in ("F.Cu", "B.Cu"):
            p_copper = _written_net_layer_union(pcb, "USB_P", layer)
            n_copper = _written_net_layer_union(pcb, "USB_N", layer)
            assert p_copper is not None and n_copper is not None
            assert p_copper.distance(n_copper) == pytest.approx(0.2, abs=1e-4)

    def test_a_failed_audit_at_one_scale_is_retried_wider(self, tmp_path, monkeypatch):
        """The scale retry is the fallback when the first layout is unclean."""
        import kcaa.router.pair as pair_module

        real_audit = pair_module._audit_cross_net
        calls = []

        def failing_once(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise pair_module.PairRouteFailure("simulated collision at this width")
            return real_audit(*args, **kwargs)

        monkeypatch.setattr(pair_module, "_audit_cross_net", failing_once)
        pcb = write_pair_board(tmp_path, name="retry_scale", tht=True)
        result = route_diff_pair(
            _request(
                pcb,
                waypoints=[
                    {"kind": "waypoint", "pos": [10.0, 3.0], "tol_mm": 0.0},
                    {"kind": "via", "pos": [15.0, 0.0], "to_layer": "B.Cu"},
                ],
                via_gap=0.0,
            )
        )
        _write_route(pcb, result)

        # The first scale (edge gap 0.265914) was rejected; the next one is
        # 5 % wider and its layout is what the caller gets.
        (site,) = result.via_sites
        assert site["edge_gap_mm"] == pytest.approx(0.309210, abs=1e-5)
        assert len(calls) >= 2
        for layer in ("F.Cu", "B.Cu"):
            p_copper = _written_net_layer_union(pcb, "USB_P", layer)
            n_copper = _written_net_layer_union(pcb, "USB_N", layer)
            assert p_copper is not None and n_copper is not None
            assert p_copper.distance(n_copper) == pytest.approx(0.2, abs=1e-4)

    def test_a_via_drc_failure_at_one_scale_is_retried_wider(self, tmp_path, monkeypatch):
        """P2-D: a third net that rejects the first via layout must not refuse.

        ``check_vias`` is the other rejection source inside the scale loop;
        the first call is the via-station selection, the rest are the layout
        attempts.
        """
        import kcaa.router.pair as pair_module
        from kcaa.router.via_check import Violation

        real_check = pair_module.check_vias
        calls = []

        def failing_after_station_selection(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                return [Violation(index=0, kind="track", message="simulated foreign track")]
            return real_check(*args, **kwargs)

        monkeypatch.setattr(pair_module, "check_vias", failing_after_station_selection)
        pcb = write_pair_board(tmp_path, name="retry_via_drc", tht=True)
        result = route_diff_pair(
            _request(
                pcb,
                waypoints=[
                    {"kind": "waypoint", "pos": [10.0, 3.0], "tol_mm": 0.0},
                    {"kind": "via", "pos": [15.0, 0.0], "to_layer": "B.Cu"},
                ],
                via_gap=0.0,
            )
        )
        _write_route(pcb, result)

        # The first layout (edge gap 0.265914) was rejected; the next scale is
        # 5 % wider and its layout is what the caller gets.
        (site,) = result.via_sites
        assert site["edge_gap_mm"] == pytest.approx(0.309210, abs=1e-5)
        assert len(calls) >= 3

    def test_via_drc_that_never_clears_refuses_the_pair(self, tmp_path, monkeypatch):
        """P2-D: the retry terminates with the DRC reason, not a bogus layout."""
        import kcaa.router.pair as pair_module
        from kcaa.router.via_check import Violation

        real_check = pair_module.check_vias
        calls = []

        def dirty_after_station_selection(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                return real_check(*args, **kwargs)
            return [Violation(index=0, kind="track", message="simulated foreign track")]

        monkeypatch.setattr(pair_module, "check_vias", dirty_after_station_selection)
        pcb = write_pair_board(tmp_path, name="via_drc_never", tht=True)
        with pytest.raises(PairRouteFailure) as excinfo:
            route_diff_pair(
                _request(
                    pcb,
                    waypoints=[
                        {"kind": "waypoint", "pos": [10.0, 3.0], "tol_mm": 0.0},
                        {"kind": "via", "pos": [15.0, 0.0], "to_layer": "B.Cu"},
                    ],
                    via_gap=0.0,
                )
            )

        assert "not DRC-clean" in str(excinfo.value)
        assert "simulated foreign track" in str(excinfo.value)
        assert len(calls) > 2

    def test_over_sharp_corner_names_the_real_cause(self, tmp_path):
        pcb = write_pair_board(tmp_path, name="over_sharp", tht=True)
        with pytest.raises(PairRouteFailure) as excinfo:
            route_diff_pair(
                _request(
                    pcb,
                    waypoints=[
                        {"kind": "waypoint", "pos": [18.0, -2.0], "tol_mm": 0.0},
                        {"kind": "via", "pos": [15.0, 0.0], "to_layer": "B.Cu"},
                    ],
                    via_gap=0.0,
                )
            )
        message = str(excinfo.value)
        assert "corner is too sharp" in message
        assert "nets touching" not in message


class TestPairSkewDelayReport:
    """``pair_skew_from_file(include_delay=...)`` is strictly additive."""

    _MM_KEYS = {
        "length_p_mm",
        "length_n_mm",
        "skew_mm",
        "width_mm",
        "gap_mm",
        "coupled_mm",
        "uncoupled_mm",
        "coupled_ratio",
        "measured_gap_mm",
    }
    _DELAY_KEYS = {"delay_p_ps", "delay_n_ps", "skew_ps"}

    @staticmethod
    def _routed_board(tmp_path, *, name):
        from kcaa.router.path_postprocess import OutputSegment, emit_segment_nodes

        pcb = write_pair_board(tmp_path, name=name)
        data = load_pcb(pcb)
        data.extend(
            emit_segment_nodes(
                [
                    OutputSegment(
                        x1=0.0, y1=-1.6, x2=20.0, y2=-1.6, width=0.2, layer="F.Cu", net="USB_P"
                    ),
                    OutputSegment(
                        x1=0.0, y1=1.6, x2=10.0, y2=5.0, width=0.2, layer="F.Cu", net="USB_N"
                    ),
                    OutputSegment(
                        x1=10.0, y1=5.0, x2=20.0, y2=1.6, width=0.2, layer="F.Cu", net="USB_N"
                    ),
                ]
            )
        )
        save_pcb(pcb, data)
        return pcb

    def test_default_key_set_is_unchanged(self, tmp_path):
        pcb = self._routed_board(tmp_path, name="delay_default")
        metrics = pair_skew_from_file(pcb, "USB_P", "USB_N")
        assert set(metrics) == self._MM_KEYS

    def test_include_delay_reuses_measure_net_delay(self, tmp_path):
        pcb = self._routed_board(tmp_path, name="delay_on")
        metrics = pair_skew_from_file(pcb, "USB_P", "USB_N", include_delay=True)
        delay_p = measure_net(pcb, "USB_P")["delay_ps"]
        delay_n = measure_net(pcb, "USB_N")["delay_ps"]

        assert set(metrics) == self._MM_KEYS | self._DELAY_KEYS
        assert metrics["delay_p_ps"] == pytest.approx(delay_p, abs=0.0)
        assert metrics["delay_n_ps"] == pytest.approx(delay_n, abs=0.0)
        assert metrics["skew_ps"] == pytest.approx(round(abs(delay_p - delay_n), 6), abs=0.0)
        assert metrics["skew_mm"] == pytest.approx(
            round(abs(metrics["length_p_mm"] - metrics["length_n_mm"]), 6), abs=0.0
        )
        assert metrics["skew_ps"] > 0

    def test_include_delay_reports_none_for_an_unrouted_pair(self, tmp_path):
        pcb = write_pair_board(tmp_path, name="delay_unrouted")
        metrics = pair_skew_from_file(pcb, "USB_P", "USB_N", include_delay=True)
        assert metrics["delay_p_ps"] is None
        assert metrics["delay_n_ps"] is None
        assert metrics["skew_ps"] is None
