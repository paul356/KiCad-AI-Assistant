"""Unit tests for kcaa.router.route_engine (PNS engine pipeline)."""

from __future__ import annotations

import math

import pytest
import shapely.affinity
from shapely.geometry import LineString, Polygon, box

from kcaa.router.pns.shove import ShoveFailure, TrackObstacle
from kcaa.router.route_engine import (
    PnsFailure,
    _absorb_terminal_stubs,
    _audit_final_copper,
    _coalesce_stub_pairs,
    _family_hull,
    _merge_family_chain,
    _path_len,
    _rect_medians,
    _shoulder_family_corners,
    _snap45_line,
    _track_centerline,
    _visibility_detour,
    _walkaround_solids,
    merge_parallel_diagonals,
    moved_pairs_for_layer,
    route_engine,
)
from kcaa.router.world_model import Obstacle

W = 0.2  # track width
CLR = 0.1


def _pad(x: float, y: float, half: float = 1.0) -> Obstacle:
    return Obstacle(
        shape=Polygon(
            [(x - half, y - half), (x + half, y - half), (x + half, y + half), (x - half, y + half)]
        ),
        layers=frozenset({"F.Cu"}),
        net=None,
        kind="pad",
    )


def _track_obs(x: float, y0: float, y1: float, net: str) -> Obstacle:
    return Obstacle(
        shape=Polygon([(x - W / 2, y0), (x + W / 2, y0), (x + W / 2, y1), (x - W / 2, y1)]),
        layers=frozenset({"F.Cu"}),
        net=net,
        kind="track",
    )


def _expected_round_stadium(x1: float, y1: float, x2: float, y2: float, width: float) -> Polygon:
    """Independent high-resolution KiCad track capsule for assertions."""
    return LineString([(x1, y1), (x2, y2)]).buffer(width / 2.0, cap_style="round", quad_segs=512)


class TestRoundCappedTrackEndpointClearance:
    """Issue #568: track obstacles are round-capped stadiums."""

    @staticmethod
    def _round_track() -> Obstacle:
        from kcaa.router.world_model import _segment_copper_shape

        return Obstacle(
            shape=_segment_copper_shape(0.0, 0.43, 1.0, 1.43, 0.25),
            layers=frozenset({"F.Cu"}),
            net="N2",
            kind="track",
            track_centerline=((0.0, 0.43), (1.0, 1.43)),
            track_width=0.25,
        )

    @staticmethod
    def _expected_round_track() -> Polygon:
        return _expected_round_stadium(0.0, 0.43, 1.0, 1.43, 0.25)

    def test_engine_routes_clear_of_round_cap_endpoint(self):
        track = self._round_track()
        res = route_engine(
            (-5.0, 0.0),
            (5.0, 0.0),
            [track],
            track_width=0.25,
            clearance=0.2,
            max_shove_depth=0,
            net="N1",
        )
        route_copper = LineString(res.path).buffer(0.125, cap_style="round", quad_segs=512)
        assert route_copper.distance(self._expected_round_track()) >= 0.2 - 1e-6

    def test_shoved_track_clears_round_capped_fixed_track(self):
        from kcaa.router.world_model import _segment_copper_shape

        # Short segment (length < width) is a fixed solid, parked near the
        # route endpoint so its round cap constrains the route/pushed copper.
        fixed_x1, fixed_y1, fixed_x2, fixed_y2 = 8.13, 0.28, 8.27, 0.42
        fixed = Obstacle(
            shape=_segment_copper_shape(fixed_x1, fixed_y1, fixed_x2, fixed_y2, 0.25),
            layers=frozenset({"F.Cu"}),
            net="N9",
            kind="track",
        )
        expected_fixed = _expected_round_stadium(fixed_x1, fixed_y1, fixed_x2, fixed_y2, 0.25)
        movable = _track_obs(0, -4, 4, "N2")
        res = route_engine((-8, 0), (8, 0), [fixed, movable], W, CLR)
        assert len(res.shoved_tracks) == 1
        pushed = res.shoved_tracks[0]
        pushed_copper = LineString(pushed.points).buffer(
            pushed.width / 2.0, cap_style="round", quad_segs=512
        )
        assert pushed_copper.distance(expected_fixed) >= CLR - 1e-6
        route_copper = LineString(res.path).buffer(W / 2.0, cap_style="round", quad_segs=512)
        assert route_copper.distance(expected_fixed) >= CLR - 1e-6

    def test_final_copper_audit_rejects_round_cap_violation(self):
        track = self._round_track()
        route_copper = LineString([(-5.0, 0.0), (5.0, 0.0)]).buffer(
            0.125, cap_style="round", quad_segs=512
        )
        assert route_copper.distance(self._expected_round_track()) < 0.2
        with pytest.raises(PnsFailure, match="final DRC audit"):
            _audit_final_copper(
                [(-5.0, 0.0), (5.0, 0.0)],
                0.25,
                "N1",
                [track],
                [],
                [],
                set(),
                0.2,
            )
        _audit_final_copper(
            [(-5.0, 0.0), (5.0, 0.0)],
            0.25,
            "N1",
            [track],
            [],
            [],
            set(),
            0.15,
        )


class TestRectExtraction:
    def test_horizontal_rect_centerline(self):
        poly = Polygon([(0, -0.1), (20, -0.1), (20, 0.1), (0, 0.1)])
        pts = _track_centerline(poly)
        assert pts == [(20.0, 0.0), (0.0, 0.0)]

    def test_vertical_rect_centerline(self):
        poly = Polygon([(5.0, 0.0), (5.0, 10.0), (4.8, 10.0), (4.8, 0.0)])
        pts = _track_centerline(poly)
        assert pts == [(4.9, 10.0), (4.9, 0.0)]

    def test_width_from_short_axis(self):
        poly = Polygon([(0, -0.15), (20, -0.15), (20, 0.15), (0, 0.15)])
        _med = _rect_medians(poly)
        assert _med is not None
        _a, _b, long_len, short_len = _med
        assert long_len == pytest.approx(20.0)
        assert short_len == pytest.approx(0.3)

    def test_oriented_rect_medians(self):
        # 45-degree track from (0,0) to (10,10), width 1: axis-aligned
        # bbox is a square so the original long axis must be recovered
        # from the oriented rect's vertex order.
        half = 0.5
        px, py = -half / math.sqrt(2.0), half / math.sqrt(2.0)
        poly = Polygon(
            [
                (px, py),
                (10.0 + px, 10.0 + py),
                (10.0 - px, 10.0 - py),
                (-px, -py),
            ]
        )
        med = _rect_medians(poly)
        assert med is not None
        a_long, b_long, long_len, short_len = med
        assert long_len == pytest.approx(math.hypot(10, 10), abs=1e-6)
        assert short_len == pytest.approx(1.0, abs=1e-6)
        # Long axis endpoints are the centers of the width edges — the
        # original segment endpoints (any order).
        endpoints = {a_long, b_long}
        assert endpoints == {(0.0, 0.0), (10.0, 10.0)}

    def test_non_rect_shape_rejected(self):
        # Square: equal medians, direction ambiguous for a track — rejected.
        square = Polygon([(0, 0), (4, 0), (4, 4), (0, 4)])
        assert _track_centerline(square) is None
        # Non-4-vertex (arc buffer) shape rejected.
        arc = LineString([(0, 0), (1, 1), (2, 0)]).buffer(0.2, cap_style="round")
        assert len(arc.exterior.coords) != 5
        assert _track_centerline(arc) is None


class TestWalkaroundSolids:
    def test_clear_path_untouched(self):
        from kcaa.router.pns.node import ObstacleNode

        node = ObstacleNode([])
        path = [(-8, 0), (8, 0)]
        out = _walkaround_solids(path, node, W, CLR)
        assert out == path

    def test_walks_around_single_pad(self):
        from kcaa.router.pns.node import ObstacleNode

        node = ObstacleNode([_pad(0, 0)])
        out = _walkaround_solids([(-8, 0), (8, 0)], node, W, CLR)
        # Detours around the pad, endpoints kept, clearance honored.
        assert out[0] == (-8, 0) and out[-1] == (8, 0)
        d = LineString(out).distance(_pad(0, 0).shape)
        assert d >= CLR - 1e-6

    def test_two_pads_each_visited(self):
        from kcaa.router.pns.node import ObstacleNode

        node = ObstacleNode([_pad(-3, 0), _pad(3, 0)])
        out = _walkaround_solids([(-8, 0), (8, 0)], node, W, CLR)
        assert out[0] == (-8, 0) and out[-1] == (8, 0)
        for pad in (_pad(-3, 0), _pad(3, 0)):
            assert LineString(out).distance(pad.shape) >= CLR - 1e-6

    def test_bend_corner_within_copper_margin_triggers_detour(self):
        """A 45-degree bend whose CENTERLINE stays clear of the pad can
        still violate clearance: the round join sweeps the route copper
        width/2 past the corner point.  The trigger must measure the
        buffered copper (same geometry as the final DRC audit), not the
        raw centerline.

        Geometry: path (-10,0) -> (0,0) -> (0.5,-0.5) bends at the
        origin; a 0.4x0.4 pad sits with its top-left corner at (0.1,0.1),
        i.e. sqrt(0.02) ~ 0.1414 from the bend point.  That is inside
        (CLR, CLR + W/2) = (0.1, 0.2): a centerline-only probe at CLR
        would miss it, yet the copper edge (0.1414 - W/2 = 0.0414) is
        well under CLR.
        """
        from kcaa.router.pns.node import ObstacleNode

        pad = _pad(0.3, 0.3, half=0.2)
        node = ObstacleNode([pad])
        # Sanity: centerline distance from the bend to the pad lies in
        # the probe band (CLR, CLR + W/2) -- the regression window.
        centerline_d = LineString([(-10, 0), (0, 0), (0.5, -0.5)]).distance(pad.shape)
        assert CLR < centerline_d < CLR + W / 2
        copper_d = (
            LineString([(-10, 0), (0, 0), (0.5, -0.5)])
            .buffer(W / 2, cap_style="round")
            .distance(pad.shape)
        )
        assert copper_d < CLR  # the copper really violates clearance

        out = _walkaround_solids([(-10, 0), (0, 0), (0.5, -0.5)], node, W, CLR)
        assert out[0] == (-10, 0) and out[-1] == (0.5, -0.5)
        out_copper = LineString(out).buffer(W / 2, cap_style="round")
        assert out_copper.distance(pad.shape) >= CLR - 1e-9
        # The detour must be real -- the skeleton bend was inside the
        # violation band, so returning it unchanged would fail the audit.
        assert len(out) > 3 or out != [(-10, 0), (0, 0), (0.5, -0.5)]

    def test_unwalkable_raises(self):
        from kcaa.router.pns.node import ObstacleNode

        # Canyon: a central wall plus caps above and below trap the
        # direct path; every walkaround bounce (CW or CCW) leads into
        # another wall, so the engine must raise PnsFailure instead of
        # returning a crossing path.
        walls = [
            Obstacle(
                shape=Polygon([(-0.3, -5), (0.3, -5), (0.3, 5), (-0.3, 5)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, 3), (5, 3), (5, 3.3), (-5, 3.3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, -3.3), (5, -3.3), (5, -3), (-5, -3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
        ]
        node = ObstacleNode(walls)
        with pytest.raises(PnsFailure):
            _walkaround_solids([(-8, 0), (8, 0)], node, W, CLR)

    def test_oscillating_interlock_fails_fast(self, monkeypatch):
        """A 2-cycle interlock (detour around obstacle A re-hits B and
        vice versa) used to burn all ``MAX_WALKAROUND_ITER`` iterations
        before failing.  The oscillation guard must detect the repeated
        path signature and raise immediately instead."""
        from kcaa.router import route_engine as re_mod
        from kcaa.router.pns.node import ObstacleNode

        node = ObstacleNode([_pad(0, 0)])
        # Alternate between two distinct bent polylines -- the walkaround
        # would flip between them forever (the pad<->track ping-pong).
        calls = {"n": 0}

        def pingpong(pts, hull, *, cw, cancel=None):
            calls["n"] += 1
            if calls["n"] % 2:
                return [(-8, 0), (0, 0.5), (8, 0)]
            return [(-8, 0), (0, -0.5), (8, 0)]

        monkeypatch.setattr(re_mod, "walkaround_line", pingpong)
        frames: list[dict] = []
        with pytest.raises(PnsFailure, match="oscillating") as ei:
            _walkaround_solids([(-8, 0), (8, 0)], node, W, CLR, frames=frames)
        # Guard fires within a handful of iterations -- nowhere near the
        # 64-iteration budget the old loop could burn.
        assert calls["n"] < 12
        assert len(frames) >= 2
        # The failing polyline is a path we already emitted -- the guard
        # detected the repeat rather than a generic stuck failure.
        p = ei.value.last_path
        sig = tuple(
            (round((b[0] - a[0]) / 0.01), round((b[1] - a[1]) / 0.01)) for a, b in zip(p, p[1:])
        )
        earlier = [
            tuple(
                (round((b[0] - a[0]) / 0.01), round((b[1] - a[1]) / 0.01))
                for a, b in zip(f["path"], f["path"][1:])
            )
            for f in frames
        ]
        assert sig in earlier


class TestPathLen:
    def test_straight(self):
        assert _path_len([(0, 0), (3, 4)]) == pytest.approx(5.0)


class TestRouteEngine:
    def test_no_obstacles_straight_path(self):
        res = route_engine((-8, 0), (8, 0), [], W, CLR)
        assert res.path == [(-8, 0), (8, 0)]
        assert res.shoved_tracks == []

    def test_fixed_pad_detour(self):
        res = route_engine((-8, 0), (8, 0), [_pad(0, 0)], W, CLR)
        assert res.path[0] == (-8, 0) and res.path[-1] == (8, 0)
        assert LineString(res.path).distance(_pad(0, 0).shape) >= CLR - 1e-6
        assert res.shoved_tracks == []

    def test_bend_corner_clearance_audit_passes(self):
        """Engine-level regression: a route whose bend corner is clear of
        a pad by centerline yet within the copper violation band must
        detour and pass the final DRC audit instead of raising
        PnsFailure -- the walkaround trigger used to measure only the
        centerline at ``clearance``, letting the round join cut into the
        clearance envelope."""
        pad = _pad(0.3, 0.3, half=0.2)
        skeleton = [(-10, 0), (0, 0), (0.5, -0.5)]
        centerline_d = LineString(skeleton).distance(pad.shape)
        assert CLR < centerline_d < CLR + W / 2  # the regression window
        res = route_engine((-10, 0), (0.5, -0.5), [pad], W, CLR)
        assert res.path[0] == (-10, 0) and res.path[-1] == (0.5, -0.5)
        copper = LineString(res.path).buffer(W / 2, cap_style="round")
        assert copper.distance(pad.shape) >= CLR - 1e-9
        assert res.path != skeleton  # the skeleton bend was not clean

    def test_track_is_shoved_not_detoured(self):
        # Straight route, no detour: the movable track crosses the route
        # and is pushed around it; the displacement snaps onto the
        # 0/45/90 family (square-capped route hull walks straight legs,
        # no arc samples — the P1-1 gate must accept it).
        t = _track_obs(5, -3, 3, "N2")
        res = route_engine((-8, 0), (8, 0), [t], W, CLR)
        # Straight route: the track is shoved, no walkaround of it.
        assert res.path[0] == (-8, 0) and res.path[-1] == (8, 0)
        assert len(res.shoved_tracks) == 1
        pushed = res.shoved_tracks[0]
        assert pushed.net == "N2"
        assert pushed.start == (5, -3) and pushed.end == (5, 3)
        d = LineString(pushed.points).distance(LineString(res.path))
        assert d >= CLR + W / 2 - 1e-6
        from kcaa.router.route_engine import _line_is_family

        assert _line_is_family(list(pushed.points))  # P1-1 family contract

    def test_pad_on_route_promotes_crossing_track(self):
        """P1-1 interplay: when a pad sits on the direct line the route
        must detour, and the shoved track would have to ride the
        detour's round-join corners (arc samples 45-snapping cannot
        family), the engine must NOT emit that copper — it promotes the
        track to fixed and walks the route around it (KiCad's
        shove-failure semantics).  Regression: the old fallback kept
        the walked route while the movable track stayed in place, and
        the audit then exempted it (``orig_obstacle_ids`` left over) —
        a real DRC violation was written."""
        t = _track_obs(5, -3, 3, "N2")
        res = route_engine((-8, 0), (8, 0), [_pad(0, 0), t], W, CLR)
        assert res.path[0] == (-8, 0) and res.path[-1] == (8, 0)
        from kcaa.router.route_engine import _line_is_family

        assert _line_is_family(list(res.path))
        # Route clear of the pad.
        assert LineString(res.path).distance(_pad(0, 0).shape) >= CLR - 1e-6
        # Either the track was family-cleanly shoved, or it was kept
        # (promoted) and the route went around it — never both missing,
        # and never a shove that writes off-family copper.
        if res.shoved_tracks:
            assert _line_is_family(list(res.shoved_tracks[0].points))
        else:
            assert LineString(res.path).distance(t.shape) >= CLR - 1e-6

    def test_shove_failure_surfaces_as_pns_failure(self, monkeypatch):
        """A shove-stage ShoveFailure must come out as PnsFailure — the
        auto_route_pair contract knows PnsFailure, not the raw shove
        exception (which would bubble past router and tool into
        FastMCP's success:true + text-error wrapper)."""
        t = _track_obs(5, -3, 3, "N2")

        def _boom(*_args, **_kwargs):
            raise ShoveFailure("cannot shove track (1, 2) -> (3, 4)")

        monkeypatch.setattr("kcaa.router.route_engine.shove_path", _boom)
        with pytest.raises(PnsFailure, match="shove failed"):
            route_engine((-8, 0), (8, 0), [_pad(0, 0), t], W, CLR)

    def test_off_family_displaced_track_is_promoted_not_written(self, monkeypatch):
        """P1-1: a displaced track whose snapped polyline still carries an
        arbitrary-angle segment (snap45's fallback keeps an unsnappable
        chord verbatim) must NOT be written — the family gate catches it,
        promotes the track to fixed, and retries the pass around it.  The
        old behavior (HEAD) wrote the arbitrary-angle copper straight to
        the file; the failed fallback discarded the displacement but kept
        the walked route with the promotable track still in place."""
        from kcaa.router.route_engine import _snap45_line as real_snap45

        t = _track_obs(5, -3, 3, "N2")
        injections = {"n": 0}

        def _rotten_snap(pts, hulls):
            # First snap is the displaced track (route snap happens after
            # the moved-pairs processing).  Snap fine, then inject an
            # off-family hop (2:1 slope — 26.5 deg, no family slot) the
            # fallback could have kept between two vertices.
            injections["n"] += 1
            snapped = real_snap45(pts, hulls)
            if injections["n"] == 1 and len(snapped) >= 3:
                return [
                    snapped[0],
                    snapped[1],
                    (snapped[1][0] + 1.0, snapped[1][1] + 0.5),
                    snapped[-1],
                ]
            return snapped

        monkeypatch.setattr("kcaa.router.route_engine._snap45_line", _rotten_snap)
        res = route_engine((-8, 0), (8, 0), [_pad(0, 0), t], W, CLR)
        # The gate must have caught the injected hop: the route ends up
        # around the (promoted) track, never carrying off-family copper.
        from kcaa.router.route_engine import _line_is_family

        assert res.path[0] == (-8, 0) and res.path[-1] == (8, 0)
        assert _line_is_family(list(res.path))
        assert LineString(res.path).distance(t.shape) >= CLR - 1e-6
        for pushed in res.shoved_tracks:
            assert _line_is_family(list(pushed.points))

    def test_off_family_without_promotion_fails_loudly(self, monkeypatch):
        """P1-1: if the family gate fails and there is nothing left to
        promote (the offending track cannot be pinned), the engine must
        raise instead of writing arbitrary-angle copper.  ``_promote``
        failing stands in for an exhausted promote set."""
        from kcaa.router.route_engine import _snap45_line as real_snap45

        t = _track_obs(5, -3, 3, "N2")
        injections = {"n": 0}

        def _rotten_snap(pts, hulls):
            injections["n"] += 1
            snapped = real_snap45(pts, hulls)
            if injections["n"] == 1 and len(snapped) >= 3:
                return [
                    snapped[0],
                    snapped[1],
                    (snapped[1][0] + 1.0, snapped[1][1] + 0.5),
                    snapped[-1],
                ]
            return snapped

        def _no_promote(*_args, **_kwargs):
            return False

        monkeypatch.setattr("kcaa.router.route_engine._snap45_line", _rotten_snap)
        monkeypatch.setattr("kcaa.router.route_engine._promote_track_group", _no_promote)
        with pytest.raises(PnsFailure, match="0/45/90"):
            route_engine((-8, 0), (8, 0), [_pad(0, 0), t], W, CLR)

    def test_shoved_track_stays_off_pad(self):
        """P1-1/P1-2 interplay: a movable track crossing the route with a
        pad beside the corridor cannot be shoved onto the 0/45/90 family
        (the walkaround around the pad+route cluster arc-samples), so the
        engine promotes it and walks the route around the cluster — the
        DRC margin to the pad is kept by the final line either way.
        Regression: shoved tracks used to be placed on top of pads; and
        the failed fallback kept a walked route that crossed the
        unpromoted track."""
        pad = Obstacle(
            shape=Polygon([(-1.0, -1.6), (1.0, -1.6), (1.0, -0.2), (-1.0, -0.2)]),
            layers=frozenset({"F.Cu"}),
            net="N9",
            kind="pad",
        )
        t = _track_obs(0, -4, 4, "N2")
        res = route_engine((-8, 0), (8, 0), [pad, t], W, CLR)
        from kcaa.router.route_engine import _line_is_family

        assert _line_is_family(list(res.path))
        d = LineString(res.path).distance(pad.shape)
        assert d >= CLR - 1e-6, f"route violates pad clearance: {d:.4f}"
        d = LineString(res.path).distance(t.shape)
        assert d >= CLR - 1e-6, f"route violates track clearance: {d:.4f}"
        for pushed in res.shoved_tracks:
            d = LineString(pushed.points).distance(pad.shape)
            assert d >= CLR + W / 2 - 1e-6, f"pushed track violates pad clearance: {d:.4f}"

    def test_family_shove_keeps_offline_pad_clearance(self):
        """Positive P1-1 path: a shove that CAN be 45-snapped stays a
        shove (no promote), and the displaced track keeps DRC margin
        from a pad off the route corridor."""
        pad = Obstacle(
            shape=Polygon([(9.0, 1.2), (11.0, 1.2), (11.0, 2.2), (9.0, 2.2)]),
            layers=frozenset({"F.Cu"}),
            net="N9",
            kind="pad",
        )
        t = _track_obs(0, -4, 4, "N2")
        res = route_engine((-8, 0), (8, 0), [pad, t], W, CLR)
        assert len(res.shoved_tracks) == 1
        pushed = res.shoved_tracks[0]
        from kcaa.router.route_engine import _line_is_family

        assert _line_is_family(list(pushed.points))  # P1-1 family contract
        d = LineString(pushed.points).distance(pad.shape)
        assert d >= CLR + W / 2 - 1e-6, f"pushed track violates pad clearance: {d:.4f}"
        d = LineString(pushed.points).distance(LineString(res.path))
        assert d >= CLR + W / 2 - 1e-6

    def test_subwidth_short_track_is_fixed_not_shoved(self):
        # A track shorter than its width (0.2 mm tap-in inside a 0.5 mm
        # pad entry) has no well-defined shove direction.  The world
        # model records its exact centerline + width; the engine treats
        # it as a fixed solid and routes around it.
        t = Obstacle(
            shape=Polygon([(5 - W, -0.1), (5 + W, -0.1), (5 + W, 0.1), (5 - W, 0.1)]),
            layers=frozenset({"F.Cu"}),
            net="N2",
            kind="track",
            track_centerline=((5.0, -0.1), (5.0, 0.1)),  # 0.2 mm long, W wide
            track_width=W,
        )
        res = route_engine((-8, 0), (8, 0), [_pad(0, 0), t], W, CLR)
        assert res.shoved_tracks == []
        assert res.path[0] == (-8, 0) and res.path[-1] == (8, 0)
        assert LineString(res.path).distance(t.shape) >= CLR - 1e-6

    def test_arc_is_fixed_obstacle(self):
        # Arc-shaped track is not movable (no rect centerline): the
        # engine walks around it.
        arc = Obstacle(
            shape=LineString([(0, 0), (1, 0.5), (2, 0)]).buffer(W / 2, cap_style="round"),
            layers=frozenset({"F.Cu"}),
            net="ARCNET",
            kind="track",
        )
        res = route_engine((-6, 0), (6, 0), [arc], W, CLR)
        assert res.shoved_tracks == []
        assert res.path[0] == (-6, 0) and res.path[-1] == (6, 0)
        assert LineString(res.path).distance(arc.shape) >= CLR - 1e-6

    def test_board_outline_confines_detour_to_board(self):
        """Engine-level regression for the F.Cu board-outline fix: with a
        board polygon whose edge blocks the direct line (detour would
        leave the outline), the engine must NOT emit an out-of-board
        route — it must fail with PnsFailure instead of a path whose
        copper exits the Edge.Cuts boundary."""
        # Board 20x10 (0..20, 0..10); the direct line y=5 crosses a pad
        # wall; detouring over the top would leave y>10.
        board = Polygon([(0.0, 0.0), (20.0, 0.0), (20.0, 10.0), (0.0, 10.0)])
        wall = Obstacle(
            shape=Polygon([(9.0, 0.0), (11.0, 0.0), (11.0, 10.0), (9.0, 10.0)]),
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
        )
        with pytest.raises(PnsFailure, match="walkaround"):
            route_engine((2, 5), (18, 5), [wall], W, CLR, board_outline=board)

    def test_board_outline_allows_path_inside(self):
        """A clear lane below a wall stays inside the outline and the
        engine returns a path that never leaves the board."""
        board = Polygon([(0.0, 0.0), (20.0, 0.0), (20.0, 10.0), (0.0, 10.0)])
        wall = Obstacle(
            shape=Polygon([(9.0, 3.0), (11.0, 3.0), (11.0, 10.0), (9.0, 10.0)]),
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
        )
        res = route_engine((2, 5), (18, 5), [wall], W, CLR, board_outline=board)
        # Route stays entirely inside the board.
        shrink = board.buffer(-(W / 2.0 + 1e-9))
        assert shrink.covers(LineString(res.path))
        assert res.path[0] == (2, 5) and res.path[-1] == (18, 5)

    def test_lane_output_is_always_family(self):
        """Regression: the parallel-lane exploration used to emit stubs
        along the DIRECT line's normal — an arbitrary angle when the
        endpoints are off-axis (matrix board U11/p1 -> J1/2 on B.Cu:
        the lane emitted 7.56/97.54-degree segments).  The lane must
        decompose the end-to-end displacement onto the 0/45/90 family
        axes instead, so every non-skeleton route stays on the family.
        """
        import math

        # Off-axis direct line (21.8 deg against horizontal) with a pad
        # column off to the side: the lane is the chosen exploration.
        pad = Obstacle(
            shape=Polygon([(5.0, -2.0), (7.0, -2.0), (7.0, 4.0), (5.0, 4.0)]),
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
        )
        res = route_engine((-8, 0), (12, 8), [pad], W, CLR)
        assert res.path[0] == (-8, 0) and res.path[-1] == (12, 8)
        for (x1, y1), (x2, y2) in zip(res.path, res.path[1:]):
            ang = abs(math.degrees(math.atan2(y2 - y1, x2 - x1)))
            # distance to the nearest family direction (0/45/90/135 mod 180)
            rem = ang % 45.0
            d = min(rem, 45.0 - rem)
            assert d < 1e-6, f"segment ({x1},{y1})->({x2},{y2}) at {ang:.2f} deg"

    def test_corner_mode_affects_skeleton(self):
        from kcaa.router.pns.direction45 import CornerMode

        res45 = route_engine((-8, 0), (8, 8), [], W, CLR, corner_mode=CornerMode.MITERED_45)
        res90 = route_engine((-8, 0), (8, 8), [], W, CLR, corner_mode=CornerMode.MITERED_90)
        assert res45.path != res90.path

    def test_rounded45_keeps_skeleton_arc(self):
        # No obstacles: a rounded corner in the skeleton must surface as
        # an EngineResult arc with a consistent radius through mid.
        import math

        from kcaa.router.pns.direction45 import CornerMode

        res = route_engine((0, 0), (10, 5), [], W, CLR, corner_mode=CornerMode.ROUNDED_45)
        assert len(res.arcs) == 1
        a = res.arcs[0]
        assert a.start == (0, 0)
        # The arc spans the first skeleton leg; the remaining leg is a
        # straight segment to the destination.
        assert res.path[-1] == (10, 5)
        cx, cy = a.center()
        for pt in (a.start, a.mid, a.end):
            r = math.hypot(pt[0] - cx, pt[1] - cy)
            assert r == pytest.approx(a.radius)

    def test_rounded45_detour_linearizes_arc(self):
        # An obstacle on the way forces a walkaround; the arc is
        # linearized (KiCad does not keep an arc through a detour).
        from kcaa.router.pns.direction45 import CornerMode

        wall = Obstacle(
            shape=Polygon([(5, 0), (6, 0), (6, 6), (5, 6)]),
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
        )
        res = route_engine((0, 0), (10, 5), [wall], W, CLR, corner_mode=CornerMode.ROUNDED_45)
        assert res.arcs == []
        assert res.path[0] == (0, 0) and res.path[-1] == (10, 5)

    def test_mitered45_never_emits_arcs(self):
        from kcaa.router.pns.direction45 import CornerMode

        res = route_engine((0, 0), (10, 5), [], W, CLR, corner_mode=CornerMode.MITERED_45)
        assert res.arcs == []


def _segments_on_45(pts) -> bool:
    """True when every segment of ``pts`` lies on the 0/45/90 family."""
    for a, b in zip(pts, pts[1:]):
        dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
        if dx > 1e-6 and dy > 1e-6 and abs(dx - dy) > 1e-6:
            return False
    return True


def _turns_le_45(pts) -> bool:
    """True when every consecutive turn of ``pts`` is <= 45 degrees."""
    for a, b, c in zip(pts, pts[1:], pts[2:]):
        v1x, v1y = b[0] - a[0], b[1] - a[1]
        v2x, v2y = c[0] - b[0], c[1] - b[1]
        l1 = math.hypot(v1x, v1y)
        l2 = math.hypot(v2x, v2y)
        if l1 < 1e-12 or l2 < 1e-12:
            continue
        dot = v1x * v2x + v1y * v2y
        if dot < (math.sqrt(0.5) - 1e-6) * l1 * l2:
            return False
    return True


def _turns_in_family(pts) -> bool:
    """True when every consecutive turn of ``pts`` is exactly 45 or 90
    degrees (a legal PCB corner; no sub-degree kinks allowed)."""
    for a, b, c in zip(pts, pts[1:], pts[2:]):
        d1 = math.atan2(b[1] - a[1], b[0] - a[0])
        d2 = math.atan2(c[1] - b[1], c[0] - b[0])
        turn = abs(math.degrees((d2 - d1) % 180))
        turn = min(turn, 180 - turn)
        if turn < 1e-6:
            continue
        if not (abs(turn - 45) < 1e-4 or abs(turn - 90) < 1e-4):
            return False
    return True


class TestSnap45Line:
    """Disturbed polylines are re-snapped onto the 0/45/90 family."""

    def test_keeps_0_45_90_segments_untouched(self):
        pts = [(0, 0), (2, 0), (4, 2), (4, 6)]
        assert _snap45_line(pts, []) == pts

    def test_diagonal_replaced_with_short_leg_hook(self):
        # 14-degree segment: the 45-family short-leg hook (3 mm axis
        # leg + 1 mm 45-degree leg) replaces it; the turn is 45 degrees,
        # endpoints are pinned — a KiCad-style miter shoulder, no L.
        out = _snap45_line([(0, 0), (4, 1)], [])
        assert out == [(0, 0), (3, 0), (4, 1)]
        assert out[0] == (0, 0) and out[-1] == (4, 1)
        assert _segments_on_45(out)

    def test_falls_back_to_original_when_hook_blocked(self):
        from shapely.geometry import box

        hulls = [box(3.9, -0.2, 4.3, 0.4), box(3.8, 0.9, 4.4, 1.3)]
        out = _snap45_line([(0, 0), (4, 1)], hulls)
        # The hook (axis leg under, 45 leg over) is blocked like every
        # family alternative; snapping must keep the original segment
        # (the final audit is the gate, never the snap).
        assert out == [(0, 0), (4, 1)]

    def test_snapped_result_never_enters_a_hull(self):
        from shapely.geometry import box

        h = box(-0.2, 1.4, 0.2, 2.2)
        out = _snap45_line([(0, 0), (4, 1)], [h])
        line = LineString(out)
        interior = line.intersection(h).difference(h.boundary)
        assert interior.length < 1e-6
        assert _segments_on_45(out)

    def test_rejects_hook_that_turns_back_on_itself(self):
        # The following segment runs at -120 deg from (4, 1) — the hook
        # is geometrically clear (no hulls), but its 45-degree exit leg
        # turns 165 deg into it.  The hook must be refused even though
        # snapping would be legal clearance-wise; direction continuity
        # (no re-entry angle) wins, so the original segment survives.
        pts = [(0, 0), (4, 1), (3.5, 0.134)]
        out = _snap45_line(pts, [])
        assert out == pts

    def test_hook_accepted_when_exit_turn_is_shallow(self):
        # Follow-on segment continues at 0 deg: the hook's 45-degree
        # exit leg turns exactly 45 deg into it — on the constraint
        # boundary, so the hook is taken and the polyline stays on the
        # family.
        out = _snap45_line([(0, 0), (4, 1), (6, 1)], [])
        assert out == [(0, 0), (3, 0), (4, 1), (6, 1)]
        assert _segments_on_45(out)

    def test_family_gap_gets_automatic_miter_shoulder(self):
        # 0-degree run then a shallow kink then a 90-degree run: the
        # family slots force the intermediate 45-degree legs
        # (KiCad's miter shoulder) with zero explicit miter parameter.
        pts = [(0, 0), (20, 0), (20.4, 0.4), (20.4, 10)]
        out = _snap45_line(pts, [])
        assert out[0] == (0, 0) and out[-1] == (20.4, 10)
        # The kink (20,0)->(20.4,0.4) is not family: each turn is <= 45
        # degrees and every segment stays on the family — the axis legs
        # join through a 45-degree leg, never a direct 90.
        assert _segments_on_45(out)
        assert _turns_le_45(out)
        assert (20.0, 0.0) in out[:-1]


class TestCoalesceStubPairs:
    """Walkaround stub pairs (two ~0.04 mm zigzag segments) are absorbed
    into the long family legs flanking them."""

    def test_repro_stub_pair_absorbed(self):
        # Exact repro: the walked path passed the hull corner within a
        # hair, so two stub segments (135-deg sliver + 90-deg return)
        # appeared between the vertical and diagonal legs.
        pts = [
            (116.78, 80.49),  # long vertical leg
            (116.78, 79.8083),  # a — hull corner
            (116.8093, 79.7790),  # b — 135-deg sliver
            (116.8093, 79.7376),  # c — 90-deg return
            (117.3976, 79.1493),  # long diagonal leg
        ]
        out = _coalesce_stub_pairs(pts)
        assert len(out) == 3
        # No segment is shorter than the stub threshold (all absorbed).
        for i in range(len(out) - 1):
            d = math.hypot(out[i + 1][0] - out[i][0], out[i + 1][1] - out[i][1])
            assert d >= 0.12 - 1e-9
        assert _segments_on_45(out)

    def test_unflanked_stub_pair_kept(self):
        # No long leg before the pair: coalescing must leave the path
        # alone (a stub at the very start cannot be absorbed backwards).
        pts = [
            (0.0, 0.0),
            (0.0293, -0.0293),
            (0.0293, -0.0707),
            (1.0, 1.0),
        ]
        assert _coalesce_stub_pairs(pts) == pts

    def test_parallel_legs_pair_kept(self):
        # The two flanking legs are parallel (a real lateral step, not a
        # hull corner graze): no single intersection exists, keep pair.
        pts = [
            (0.0, 0.0),
            (0.0, 0.5),
            (0.0293, 0.5),
            (0.0293, 0.5414),
            (0.0293, 1.0),
        ]
        out = _coalesce_stub_pairs(pts)
        assert out == pts

    def test_degenerate_short_pair_kept(self):
        # Two stubs at the very end of the path with no follower.
        pts = [(0.0, 0.0), (10.0, 0.0), (10.03, 0.03), (10.03, 0.07)]
        assert _coalesce_stub_pairs(pts) == pts


class TestFinalAudit:
    """The engine's final DRC audit hard-gates the output."""

    def _pad(self, net: str | None = "N2") -> Obstacle:
        return Obstacle(
            shape=Polygon([(-0.4, -0.4), (0.4, -0.4), (0.4, 0.4), (-0.4, 0.4)]),
            layers=frozenset({"F.Cu"}),
            net=net,
            kind="pad",
        )

    def test_route_crossing_foreign_pad_raises(self):
        with pytest.raises(PnsFailure, match="final DRC audit"):
            _audit_final_copper([(-8, 0), (8, 0)], W, None, [self._pad("N2")], [], [], set(), CLR)

    def test_audit_message_names_pad_identity_and_distance(self):
        """The violation names the responsible pad as ``ref.number`` and
        the printed distance is the exact copper-to-copper gap the audit
        measured (recomputable from the geometry)."""
        pad = Obstacle(
            shape=box(4.0, 0.15, 6.0, 0.75),
            layers=frozenset({"F.Cu"}),
            net="N2",
            kind="pad",
            ref="U1",
            name="23",
        )
        route = [(0.0, 0.0), (10.0, 0.0)]
        with pytest.raises(PnsFailure) as excinfo:
            _audit_final_copper(route, 0.2, "N1", [pad], [], [], set(), 0.2)
        msg = str(excinfo.value)
        assert "pad U1.23 (net N2)" in msg
        assert "comes within" in msg
        assert "(needs 0.2 mm clearance)" in msg
        copper = LineString(route).buffer(0.1, cap_style="round", quad_segs=512)
        expected = float(copper.distance(pad.shape))
        assert expected == pytest.approx(0.05, abs=1e-9)
        assert expected > 0.0  # a real gap, not a coincident-overlap 0.0000
        assert f"{expected:.4f}" in msg

    def test_terminal_pad_without_net_not_reported(self):
        """A pad that geometrically covers the route's own endpoint is a
        terminal pad even when its net metadata is missing: it must never
        be reported as ``0.0000 mm`` foreign copper."""
        terminal = Obstacle(
            shape=box(-0.5, -0.5, 0.5, 0.5),
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
            ref="U1",
            name="20",
        )
        _audit_final_copper(
            [(0.0, 0.0), (10.0, 0.0)],
            0.2,
            "N1",
            [terminal],
            [],
            [],
            set(),
            0.2,
        )

    def test_terminal_pad_identity_exempts_rewritten_net(self):
        """Identity (ref, pad number) exempts the route's own terminal
        pad even when its net name was rewritten to a foreign net."""
        terminal = Obstacle(
            shape=box(-0.5, -0.5, 0.5, 0.5),
            layers=frozenset({"F.Cu"}),
            net="RENAMED",
            kind="pad",
            ref="U1",
            name="20",
        )
        _audit_final_copper(
            [(0.0, 0.0), (10.0, 0.0)],
            0.2,
            "N1",
            [terminal],
            [],
            [],
            set(),
            0.2,
            terminal_pads=(("U1", "20"), ("C12", "1")),
        )

    def test_foreign_pad_near_terminal_still_audited(self):
        """Identity exemption is only for the terminal pad instance; a
        foreign pad under the route is still a violation."""
        foreign = Obstacle(
            shape=box(2.0, -0.5, 3.0, 0.5),
            layers=frozenset({"F.Cu"}),
            net="N2",
            kind="pad",
            ref="U1",
            name="21",
        )
        with pytest.raises(PnsFailure, match="pad U1.21 \\(net N2\\)"):
            _audit_final_copper(
                [(0.0, 0.0), (10.0, 0.0)],
                0.2,
                "N1",
                [foreign],
                [],
                [],
                set(),
                0.2,
                terminal_pads=(("U1", "20"), ("C12", "1")),
            )

    def test_foreign_pad_grazing_terminal_is_audited(self):
        """A foreign pad whose edge is 0.5 um from the route start (but
        does not cover it) must not be exempted as a terminal pad.

        The old geometric fallback used ``distance <= 1e-6`` for the
        whole route line, so this pad silently escaped the audit.
        """
        foreign = Obstacle(
            shape=box(5e-7, -0.5, 5.0, 0.5),
            layers=frozenset({"F.Cu"}),
            net="N2",
            kind="pad",
            ref="X1",
            name="1",
        )
        with pytest.raises(PnsFailure, match="pad X1\\.1 \\(net N2\\)"):
            _audit_final_copper(
                [(0.0, 0.0), (10.0, 0.0)],
                0.2,
                "N1",
                [foreign],
                [],
                [],
                set(),
                0.2,
                terminal_pads=(("U1", "20"), ("C12", "1")),
            )

    def test_foreign_pad_covering_whole_route_is_audited(self):
        """Even a pad covering both route endpoints is foreign when the
        caller supplied terminal identities: no distance-based guessing."""
        foreign = Obstacle(
            shape=box(-0.5, -0.5, 10.5, 0.5),
            layers=frozenset({"F.Cu"}),
            net="N2",
            kind="pad",
            ref="X1",
            name="1",
        )
        with pytest.raises(PnsFailure, match="pad X1\\.1 \\(net N2\\)"):
            _audit_final_copper(
                [(0.0, 0.0), (10.0, 0.0)],
                0.2,
                "N1",
                [foreign],
                [],
                [],
                set(),
                0.2,
                terminal_pads=(("U1", "20"), ("C12", "1")),
            )

    def test_same_identity_far_from_endpoint_is_audited(self):
        """An edge-connector finger sharing ``(ref, pad)`` with the
        terminal pad but not touching an endpoint stays audited."""
        terminal = Obstacle(
            shape=box(-0.5, -0.5, 0.5, 0.5),
            layers=frozenset({"F.Cu"}),
            net="N2",
            kind="pad",
            ref="U1",
            name="20",
        )
        same_name_elsewhere = Obstacle(
            shape=box(5.0, -0.5, 6.0, 0.5),
            layers=frozenset({"F.Cu"}),
            net="N2",
            kind="pad",
            ref="U1",
            name="20",
        )
        with pytest.raises(PnsFailure, match="pad U1\\.20 \\(net N2\\)"):
            _audit_final_copper(
                [(0.0, 0.0), (10.0, 0.0)],
                0.2,
                "N1",
                [terminal, same_name_elsewhere],
                [],
                [],
                set(),
                0.2,
                terminal_pads=(("U1", "20"),),
            )

    def test_audit_failure_carries_last_path(self):
        """The engine's final audit attaches the audited polyline so the
        router/tool layers can return ``failed_path``."""
        pad = Obstacle(
            shape=box(4.0, 0.0, 6.0, 0.5),
            layers=frozenset({"F.Cu"}),
            net="N2",
            kind="pad",
            ref="U1",
            name="23",
        )
        route = [(0.0, 0.0), (10.0, 0.0)]
        with pytest.raises(PnsFailure) as excinfo:
            _audit_final_copper(route, 0.2, "N1", [pad], [], [], set(), 0.2)
        assert excinfo.value.last_path == route

    def test_same_net_route_and_pad_not_audited(self):
        # Equal non-None nets need no gap (the route legitimately touches
        # its own pads / earlier-leg copper).
        _audit_final_copper([(-8, 0), (8, 0)], W, "VCC", [self._pad("VCC")], [], [], set(), CLR)

    def test_none_nets_are_audited(self):
        # An unknown route net is not exempted from an unknown obstacle.
        with pytest.raises(PnsFailure, match="final DRC audit"):
            _audit_final_copper([(-8, 0), (8, 0)], W, None, [self._pad(None)], [], [], set(), CLR)

    def test_displaced_track_violation_raises(self):
        # A displacement left inside the route copper fails the audit.
        orig = TrackObstacle(points=((0, -4), (0, 4)), width=W, net="N2", layer="F.Cu")
        disp = TrackObstacle(points=((0.05, -4), (0.05, 4)), width=W, net="N2", layer="F.Cu")
        with pytest.raises(PnsFailure, match="final DRC audit"):
            _audit_final_copper([(-8, 0), (8, 0)], W, None, [], [], [(orig, disp)], set(), CLR)

    def test_displaced_original_position_not_audited(self):
        # The obstacle entry of a displaced track is gone from the file;
        # the route may pass over its ORIGINAL location.  Only the final
        # displacement (clear of the route here) is audited.
        obs = Obstacle(
            shape=Polygon([(-0.1, -4.1), (0.1, -4.1), (0.1, 4.1), (-0.1, 4.1)]),
            layers=frozenset({"F.Cu"}),
            net="N2",
            kind="track",
        )
        orig = TrackObstacle(points=((0, -4), (0, 4)), width=W, net="N2", layer="F.Cu")
        # Displaced clear of the route (horizontal at y=5).
        disp = TrackObstacle(points=((-4, 5), (4, 5)), width=W, net="N2", layer="F.Cu")
        _audit_final_copper(
            [(-8, 0), (8, 0)],
            W,
            None,
            [obs],
            [],
            [(orig, disp)],
            {id(obs)},
            CLR,
        )


class TestSnap45Engine:
    """Engine-level guarantee: snap + audit keep the output clean."""

    def test_same_net_extra_fixed_is_not_audited(self):
        # Early-leg copper is same-net to the route — touching it is
        # legal, and the audit must not flag it (nor the walkaround walk
        # around it).
        pad = Obstacle(
            shape=Polygon([(-0.4, -0.4), (0.4, -0.4), (0.4, 0.4), (-0.4, 0.4)]),
            layers=frozenset({"F.Cu"}),
            net="VCC",
            kind="pad",
        )
        res = route_engine((-8, 0), (8, 0), [], W, CLR, net="VCC", extra_fixed=[pad])
        assert res.path == [(-8, 0), (8, 0)]

    def test_foreign_extra_fixed_overlap_fails_audit(self):
        # Foreign copper under the route: the engine must refuse to hand
        # back a DRC-violating path (PnsFailure, surfaced as the tool's
        # error return).
        pad = Obstacle(
            shape=Polygon([(-0.4, -0.4), (0.4, -0.4), (0.4, 0.4), (-0.4, 0.4)]),
            layers=frozenset({"F.Cu"}),
            net="N2",
            kind="pad",
        )
        with pytest.raises(PnsFailure, match="final DRC audit"):
            route_engine((-8, 0), (8, 0), [], W, CLR, net="VCC", extra_fixed=[pad])

    def test_snapped_detour_and_push_stay_clear(self):
        """A detour + displacement that used to shave ~15 um off the true
        clearance envelope now passes the audit with the real margin.
        When the corridor pad makes the push un-45-snappable, the engine
        promotes and detours on the family with real clearance on both
        solids."""
        t = _track_obs(0.0, -4.0, 4.0, "N2")
        res = route_engine((-8, 0), (8, 0), [_pad(0, -1.5, half=0.4), t], W, CLR)
        from kcaa.router.route_engine import _line_is_family

        assert _line_is_family(list(res.path))
        d = LineString(res.path).distance(_pad(0, -1.5, half=0.4).shape)
        assert d >= CLR - 1e-6, f"route too close to pad: {d:.4f}"
        d = LineString(res.path).distance(t.shape)
        assert d >= CLR - 1e-6, f"route too close to track: {d:.4f}"
        for pushed in res.shoved_tracks:
            assert _line_is_family(list(pushed.points))
            d = LineString(pushed.points).distance(_pad(0, -1.5, half=0.4).shape)
            assert d >= CLR + W / 2 - 1e-6, f"pushed track too close to pad: {d:.4f}"

    def test_family_shove_with_corridor_pad_stays_clear(self):
        """Positive P1-1: corridor pad off the route line, shove is
        45-snappable — displaced track keeps the DRC margin to the pad."""
        t = _track_obs(0.0, -4.0, 4.0, "N2")
        pad = _pad(9, 1.7, half=0.4)
        res = route_engine((-8, 0), (8, 0), [pad, t], W, CLR)
        assert len(res.shoved_tracks) == 1
        pushed = res.shoved_tracks[0]
        from kcaa.router.route_engine import _line_is_family

        assert _line_is_family(list(pushed.points))
        d = LineString(pushed.points).distance(pad.shape)
        assert d >= CLR + W / 2 - 1e-6, f"pushed track too close to pad: {d:.4f}"


class TestMovableExtraction:
    def test_track_obstacle_becomes_track(self):
        t = _track_obs(5, -3, 3, "N2")
        med = _rect_medians(t.shape)
        assert med is not None
        assert med[2] == pytest.approx(6.0)  # long axis length
        assert med[3] == pytest.approx(W)


class TestFamilyHull:
    """Walkaround hulls ride the 0/45/90 family (outer octagon)."""

    def test_round_pad_hull_is_octagon_on_family(self):
        from shapely.geometry import Point

        pad = Obstacle(
            shape=Point(0, 0).buffer(1.0),
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
        )
        hull = _family_hull(pad.shape, 0.1)
        assert hull.area > pad.shape.area  # outer, not inner
        coords = list(hull.exterior.coords)[:-1]
        assert len(coords) == 8
        for a, b in zip(coords, coords[1:] + coords[:1]):
            dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
            if dx > 1e-6 and dy > 1e-6:
                assert abs(dx - dy) < 1e-6, "octagon edge not on 45-degree family"
        # Hull keeps DRC margin: far enough from the pad center at least.
        assert hull.distance(Point(0, 0)) == pytest.approx(0, abs=1e-6)

    def test_narrow_strip_keeps_original_hull(self):
        # A long thin obstacle at an off-family angle (a 30-degree track
        # being routed around) must not balloon into a wide octagon — the
        # area-ratio guard keeps the buffered rounded-rect hull.
        wall = Polygon([(-0.3, -5), (0.3, -5), (0.3, 5), (-0.3, 5)])
        wall = shapely.affinity.rotate(wall, 30, origin=(0, 0))
        hull = _family_hull(wall, 0.1)
        direct = wall.buffer(0.1, cap_style="round")
        # The octagon would widen the strip crosswise (~2x the buffered
        # width); the guard returns the original rounded hull instead.
        assert hull.area <= direct.area * 1.05


class TestDetourSegmentReduction:
    """Walkaround around a round obstacle must not splinter into tens of
    micro-segments — the family hull keeps the detour on 0/45/90 with
    few segments (the observed 26-segment bug)."""

    def _route_around_pad(self):
        from shapely.geometry import Point

        pad = Obstacle(
            shape=Point(0, 0).buffer(1.0),
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
        )
        return route_engine((-8, 0), (8, 0), [pad], W, CLR)

    def test_detour_all_segments_on_45_family(self):
        res = self._route_around_pad()
        out = res.path
        assert out[0] == (-8, 0) and out[-1] == (8, 0)
        # Engine-level: snap45 + family hull keep every segment on the
        # 0/45/90 family, and every turn is a legal 45 or 90 (a raw
        # round-hull detour used to carry sub-degree chords).
        assert _segments_on_45(out)
        assert _turns_in_family(out)

    def test_detour_has_few_segments(self):
        res = self._route_around_pad()
        out = res.path
        n = len(
            [1 for a, b in zip(out, out[1:]) if abs(a[0] - b[0]) > 1e-9 or abs(a[1] - b[1]) > 1e-9]
        )
        # Family octagon detour: 2 straight legs + 3 octagon edges + 2
        # exit legs max.  The pre-fix bug emitted 60+ micro-segments
        # (walkaround chord sampling + no family merge).
        assert n <= 8, f"detour splintered into {n} segments"

    def test_detour_has_no_ninety_degree_turns(self):
        # The lane detour used to enter and leave the parallel run with
        # two 90-degree corners; every segment was already on the family,
        # so the direction-only contract accepted them.  The shouldering
        # pass replaces each with a 45-degree bisector.
        res = self._route_around_pad()
        out = res.path
        assert _turns_le_45(out)
        for a, b in zip(out, out[1:]):
            assert math.hypot(b[0] - a[0], b[1] - a[1]) >= W - 1e-9


J3_CENTER = (119.84, 90.4)
J3_START = (118.98, 93.6275)
J3_END = (120.05, 87.20)


def _j3_walkaround_fixture():
    """The J3.5 walkaround fixture shared by #214 and #217.

    Builds the square pad footprint from the real J3.5 board, walks the
    initial trace around it, snaps the walkaround onto the family and
    coalesces the stub pairs, i.e. exactly the input both post-processors
    see from the engine.  Returns ``(walked, hull, pad)``.
    """
    from shapely.geometry import box

    from kcaa.router.pns.direction45 import CornerMode, build_initial_trace
    from kcaa.router.pns.node import ObstacleNode

    half = 0.85
    cx, cy = J3_CENTER
    shape = box(cx - half, cy - half, cx + half, cy + half)
    pad = Obstacle(shape=shape, layers=frozenset({"F.Cu"}), net="J3", kind="pad")
    skeleton = build_initial_trace(J3_START, J3_END, CornerMode.MITERED_45).as_polyline()
    walked = _walkaround_solids(list(skeleton), ObstacleNode([pad]), W, 0.2)
    hull = _family_hull(shape, 0.2 + 0.01 + W / 2.0)
    walked = _snap45_line(walked, [hull])
    walked = _coalesce_stub_pairs(walked)
    return _merge_family_chain(walked), hull, pad


class TestFamilyCornerShouldering:
    """#214: 45-family routes must not emit 90-degree interior turns.

    ``_line_is_family`` constrains segment directions only, so a family
    path can still meet at 90 degrees (walkaround through a hull's flat
    edge, or a parallel-lane stub).  The shouldering pass cuts such a
    corner with the 45-degree bisector, turning one 90-degree turn into
    two 45-degree turns without leaving the family."""

    # Exact issue geometry: J3 pad 5, U1.29 -> C3.2 on /RESET.
    J3_CENTER = (119.84, 90.4)
    J3_START = (118.98, 93.6275)
    J3_END = (120.05, 87.20)

    def _walked_j3_path(self):
        """The walkaround path that reproduces #214.

        The issue's board gives the engine a square pad footprint for
        J3.5; its family hull's flat north edge is what the vertical
        skeleton leg hits perpendicularly.  Driving the walkaround
        directly keeps the lane optimisation (which shifts the whole
        run sideways) out of the fixture.
        """
        walked, hull, _pad = _j3_walkaround_fixture()
        return walked, hull

    def test_walkaround_flat_edge_reproduces_the_90_degree_corner(self):
        """Characterisation fixture: the pre-fix walkaround output.

        It pins the exact shape the shouldering pass exists to repair.
        This is intentionally *not* a regression test — it asserts the
        90-degree turn that the fix removes, so it must never be updated
        to expect a clean path; the sibling test below covers the fix.
        """
        walked, _hull = self._walked_j3_path()
        assert _segments_on_45(walked)
        assert not _turns_le_45(walked)

    def test_shouldering_removes_walkaround_ninety_degree_corners(self):
        walked, hull = self._walked_j3_path()
        out = _shoulder_family_corners(walked, [hull], W)
        assert _turns_le_45(out)
        assert _segments_on_45(out)
        for a, b in zip(out, out[1:]):
            assert math.hypot(b[0] - a[0], b[1] - a[1]) >= W - 1e-9
        # The shoulder rides the hull's 45-degree chamfer: both cuts
        # collapse into one long diagonal instead of a sub-width stub.
        assert out[0] == self.J3_START and out[-1] == self.J3_END

    def test_route_over_j3_pad_has_no_ninety_degree_turns(self):
        # Acceptance fixture: exact J3 pad-5 geometry through the full
        # engine (circle shape here; the shouldering pass must also fix
        # the lane detour the engine prefers).
        from shapely.geometry import Point

        from kcaa.router.pns.direction45 import CornerMode

        pad = Obstacle(
            shape=Point(*self.J3_CENTER).buffer(0.85),
            layers=frozenset({"F.Cu"}),
            net="J3",
            kind="pad",
        )
        res = route_engine(
            self.J3_START,
            self.J3_END,
            [pad],
            W,
            0.2,
            corner_mode=CornerMode.MITERED_45,
        )
        out = res.path
        assert out[0] == self.J3_START and out[-1] == self.J3_END
        assert _turns_le_45(out)
        assert _segments_on_45(out)
        for a, b in zip(out, out[1:]):
            assert math.hypot(b[0] - a[0], b[1] - a[1]) >= W - 1e-9

    def test_mitered90_keeps_manhattan_corners(self):
        # 90-degree corners are the intended output in Manhattan modes;
        # the shouldering pass must not fire there.
        from shapely.geometry import Point

        from kcaa.router.pns.direction45 import CornerMode

        pad = Obstacle(
            shape=Point(0, 0).buffer(1.0),
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
        )
        res = route_engine((-8, 0), (8, 0), [pad], W, CLR, corner_mode=CornerMode.MITERED_90)
        assert not _turns_le_45(res.path)
        assert _turns_in_family(res.path)

    def test_rounded90_keeps_manhattan_corners(self):
        # rounded90 is a Manhattan corner mode too; adding it to the
        # shouldering gate would silently convert its 90s to 45s.
        from shapely.geometry import Point

        from kcaa.router.pns.direction45 import CornerMode

        pad = Obstacle(
            shape=Point(0, 0).buffer(1.0),
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
        )
        res = route_engine((-8, 0), (8, 0), [pad], W, CLR, corner_mode=CornerMode.ROUNDED_90)
        assert not _turns_le_45(res.path)

    def test_rounded45_route_is_shouldered(self):
        # rounded45 is a 45-family mode: a detoured route (skeleton arcs
        # do not survive a detour) must get the same shoulders.
        from shapely.geometry import Point

        from kcaa.router.pns.direction45 import CornerMode

        pad = Obstacle(
            shape=Point(0, 0).buffer(1.0),
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
        )
        res = route_engine((-8, 0), (8, 0), [pad], W, CLR, corner_mode=CornerMode.ROUNDED_45)
        assert _turns_le_45(res.path)

    def test_short_leg_is_consumed_instead_of_left_at_ninety(self):
        # P1-1: the width floor judges the emitted geometry, not ``t``.
        # Cutting the short leg fully (t = l1 = 0.3) leaves no sub-width
        # remainder; the old width/sqrt(2) cap rejected that offset and
        # kept the 90-degree corner.
        pts = [(0.0, 0.0), (0.0, 0.3), (2.0, 0.3)]
        out = _shoulder_family_corners(pts, [], W)
        assert out == [(0.0, 0.0), (0.3, 0.3), (2.0, 0.3)]
        assert _turns_le_45(out)
        for a, b in zip(out, out[1:]):
            assert math.hypot(b[0] - a[0], b[1] - a[1]) >= W - 1e-9

    def test_prefers_the_shortest_legal_shoulder(self):
        # Both offsets are legal for this corner: the minimal cut and the
        # cut that consumes both equal legs (a straight 45-degree
        # diagonal).  The shortest polyline must win, so a newly legal
        # small shoulder cannot lengthen a corner a larger cut fixed.
        pts = [(0.0, 0.0), (0.0, 2.0), (2.0, 2.0)]
        out = _shoulder_family_corners(pts, [], W)
        assert out == [(0.0, 0.0), (2.0, 2.0)]
        assert _turns_le_45(out)

    def test_fully_consumed_leg_guard_rejects_a_new_obtuse_turn(self):
        # The t = l1 candidate consumes the entry leg and re-anchors the
        # shoulder at A; the outer neighbour then meets the bisector at
        # 90 degrees, so that candidate must be rejected.  No other
        # offset is legal either: the corner is returned untouched.
        pts = [(1.5, 0.5), (1.0, 0.0), (0.7, 0.0), (0.7, 1.0)]
        assert _shoulder_family_corners(pts, [], W) == pts

    def test_shoulder_that_leaves_the_board_is_rejected(self):
        # The corner has a legal shoulder in free space, but the 45-degree
        # cut leaves this concave board outline: keep the original path.
        pts = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)]
        board = Polygon(
            [
                (-1.0, -0.01),
                (1.0, -0.01),
                (1.0, 1.0),
                (0.99, 1.0),
                (0.99, 0.01),
                (-1.0, 0.01),
            ]
        )
        assert _shoulder_family_corners(pts, [], W, board_limit=board) == pts
        # Sanity: the same corner shoulders when the board does not bite.
        assert _shoulder_family_corners(pts, [], W) != pts

    def test_no_shoulder_when_every_bisector_is_blocked(self):
        # Both candidate offsets are blocked: the near cut (t_cap) and
        # the fully-consumed-leg chord (t = l1).  The corner must be
        # returned untouched (no exception, no DRC-breaking shoulder).
        pts = [(-1.0, 0.0), (0.0, 0.0), (0.0, -1.0)]
        near = Polygon([(-0.12, -0.12), (-0.02, -0.12), (-0.02, -0.02), (-0.12, -0.02)])
        chord = Polygon([(-0.62, -0.62), (-0.42, -0.62), (-0.42, -0.42), (-0.62, -0.42)])
        assert _shoulder_family_corners(pts, [near, chord], W) == pts

    def test_bisector_grazing_a_hull_is_accepted(self):
        # A shoulder endpoint can land ~1e-16 inside the inflated hull
        # through float roundoff.  Boundary riding is legal (the
        # walkaround places segments on the margin), so ``_seg_clear``
        # must not turn that ulp into a rejected candidate.
        from shapely.geometry import box

        pts = [
            (-2.632, 1.55),
            (2.031, 1.55),
            (2.031, -0.611),
            (2.0, -0.642),
            (2.0, -0.807),
        ]
        hull = _family_hull(box(2.341, -0.679, 2.641, 4.715), 0.31)
        assert not _turns_le_45(pts)
        out = _shoulder_family_corners(pts, [hull], W)
        assert _turns_le_45(out)
        assert _segments_on_45(out)
        # The input already carries two sub-width pad stubs at the tail;
        # only the shoulder-introduced segments are held to the floor.
        for a, b in zip(out[:3], out[1:4]):
            assert math.hypot(b[0] - a[0], b[1] - a[1]) >= W - 1e-9

    def test_bisector_penetrating_a_hull_is_rejected(self):
        # A visible cut into the hull must still reject the shoulder:
        # both candidate diagonals cross it, so the corner is returned
        # untouched (no exception, no DRC-breaking shoulder).
        from shapely.geometry import box

        pts = [(0.0, 0.0), (0.0, 0.3), (2.0, 0.3)]
        cutting = box(0.10, 0.10, 0.30, 0.30)
        assert _shoulder_family_corners(pts, [cutting], W) == pts

    def test_boundary_riding_shoulder_is_not_penetration(self):
        # The pass promises boundary riding.  The near candidate diagonal
        # lies exactly on a hull edge and the wider candidate is blocked,
        # so accepting the riding shoulder is the only way to fix the
        # corner.  Measuring penetration against the *exact* hull counts
        # a shared boundary edge as inside and would reject it.
        from shapely.geometry import Polygon

        pts = [(0.0, 0.0), (0.0, 1.0), (1.0, 1.0)]
        t = W / math.sqrt(2.0)
        riding = Polygon([(0.0, 1.0 - t), (t, 1.0), (0.4, 1.4)])
        blocking = Polygon([(0.4, 0.4), (0.6, 0.4), (0.6, 0.6), (0.4, 0.6)])
        out = _shoulder_family_corners(pts, [riding, blocking], W)
        assert out != pts
        assert _turns_le_45(out)
        for a, b in zip(out, out[1:]):
            assert math.hypot(b[0] - a[0], b[1] - a[1]) >= W - 1e-9

    def test_endpoints_are_pinned_exactly(self):
        # A fully-consumed exit leg replaces the last vertex with the
        # recomputed cut point, which can differ from the input endpoint
        # by float noise.  Physical anchors must be returned exactly.
        s = 1.0 / math.sqrt(2.0)
        b = (5.890022579825517, 0.34525830151341586)
        c = (6.013252905139233, 0.22202797619969908)
        pts = [(b[0] - s, b[1] - s), b, c]
        out = _shoulder_family_corners(pts, [], W)
        assert out[0] == pts[0]
        assert out[-1] == pts[-1]
        assert _turns_le_45(out)


class TestWalkaroundEndsAtTarget:
    """The walkaround traversal must arrive at the path end point (a
    visited-loop break that returns a prefix was a silent bug)."""

    def test_loop_prefix_fails_loudly(self):
        from kcaa.router.pns.node import ObstacleNode

        # Canyon: central wall + caps above/below.  The family hull's
        # straight edges let the graph walk enter a visited loop instead
        # of raising on a stuck vertex; the engine must surface that as a
        # PnsFailure rather than hand back a truncated path.
        walls = [
            Obstacle(
                shape=Polygon([(-0.3, -5), (0.3, -5), (0.3, 5), (-0.3, 5)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, 3), (5, 3), (5, 3.3), (-5, 3.3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, -3.3), (5, -3.3), (5, -3), (-5, -3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
        ]
        node = ObstacleNode(walls)
        with pytest.raises(PnsFailure):
            _walkaround_solids([(-8, 0), (8, 0)], node, W, CLR)


class TestPnsFailureState:
    """PnsFailure carries the failure现场: last-path polyline, last-hit
    description, and the shove displacements completed before failure."""

    def test_walkaround_failure_carries_last_path(self):
        from kcaa.router.pns.node import ObstacleNode

        # Canyon: walkaround cannot converge; the failure must keep the
        # oscillation's last line (non-empty) for the viz dump.
        walls = [
            Obstacle(
                shape=Polygon([(-0.3, -5), (0.3, -5), (0.3, 5), (-0.3, 5)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, 3), (5, 3), (5, 3.3), (-5, 3.3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, -3.3), (5, -3.3), (5, -3), (-5, -3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
        ]
        node = ObstacleNode(walls)
        with pytest.raises(PnsFailure) as excinfo:
            _walkaround_solids([(-8, 0), (8, 0)], node, W, CLR)
        exc = excinfo.value
        assert exc.last_path is not None and len(exc.last_path) >= 2
        assert exc.last_path[0] == (-8, 0) and exc.last_path[-1] == (8, 0)
        assert exc.last_hit is not None  # obstacle that blocked the last step

    def test_walkaround_raises_without_state_ok(self):
        # Legacy raise sites (plain PnsFailure(msg)) must still work and
        # default the state fields to None / empty.
        with pytest.raises(PnsFailure) as excinfo:
            raise PnsFailure("legacy")
        exc = excinfo.value
        assert exc.last_path is None
        assert exc.last_hit is None
        assert exc.shoved_pairs == []


class TestShoveFailureState:
    """ShoveFailure carries moved-pairs / current-line / hit for the
    partial-shove dump."""

    def test_cannot_shove_carries_state(self, monkeypatch):
        t = _track_obs(5, -3, 3, "N2")

        def _boom(*_args, **_kwargs):
            raise ShoveFailure(
                "cannot shove track (1, 2) -> (3, 4)",
                moved_pairs=[(t, t)],
                cur_line=[(0, 0), (1, 0)],
                hit=t,
            )

        monkeypatch.setattr("kcaa.router.route_engine.shove_path", _boom)
        with pytest.raises(PnsFailure) as excinfo:
            route_engine((-8, 0), (8, 0), [_pad(0, 0), t], W, CLR)
        exc = excinfo.value
        assert exc.shoved_pairs == [(t, t)]  # partial displacements survive
        assert "shove failed" in str(exc)


class TestFallbackShoveFirst:
    """Optimization 1: walkaround failure falls back to shove-first —
    the straight line pushes movable tracks instead of dying, and the
    shove's partial state is surfaced on failure."""

    def test_fallback_runs_shove_on_walkaround_failure(self, monkeypatch):
        # Canyon walls block walkaround; a movable vertical track sits in
        # the straight line's path.  The engine must attempt shove of the
        # track (which itself fails cleanly because the track cannot
        # clear the canyon) and surface BOTH failure causes with the
        # shove state attached — never a bare "walkaround did not
        # converge".
        # The visibility detour (Optimization 0) resolves this canyon
        # outright, so it is isolated here: this test pins the shove-
        # first fallback contract alone.
        monkeypatch.setattr("kcaa.router.route_engine._visibility_detour", lambda *_a, **_k: None)
        t = _track_obs(0.0, -2.0, 2.0, "N2")
        walls = [
            Obstacle(
                shape=Polygon([(-0.3, -5), (0.3, -5), (0.3, 5), (-0.3, 5)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, 3), (5, 3), (5, 3.3), (-5, 3.3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, -3.3), (5, -3.3), (5, -3), (-5, -3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
        ]
        calls: list[list] = []

        # Capture the walkaround failure line first — the fallback must
        # seed shove with THAT line, not the plain skeleton (an
        # identical retry is the dead-code regression this pins).
        with pytest.raises(PnsFailure) as walk_probe:
            route_engine((-8, 0), (8, 0), walls, W, CLR)
        failed_line = list(walk_probe.value.last_path)
        assert failed_line != [(-8, 0), (8, 0)]  # genuinely a detour state

        def _recording_shove(path, movable, **_kw):
            calls.append(["shove", list(path)])
            raise ShoveFailure("cannot shove track X", moved_pairs=[(t, t)])

        monkeypatch.setattr("kcaa.router.route_engine.shove_path", _recording_shove)
        with pytest.raises(PnsFailure) as excinfo:
            route_engine((-8, 0), (8, 0), [*walls, t], W, CLR)
        exc = excinfo.value
        assert len(calls) == 1  # shove ran exactly once in the fallback
        assert calls[0][1] == failed_line  # seeded from failure state
        # Both cause messages are present.
        assert "walkaround failed" in str(exc)
        assert "shove-first also failed" in str(exc)
        assert exc.shoved_pairs == [(t, t)]

    def test_shove_succeeds_but_retry_walkaround_fails(self, monkeypatch):
        # Shove completes (displacing one track) yet the fixed canyon
        # still blocks the retry walkaround: the merged failure must
        # carry the displacements that DID happen — the dump shows
        # partial progress instead of an empty board.
        # The visibility detour would resolve the canyon first, so it is
        # isolated: this pins the shove-first retry contract.
        monkeypatch.setattr("kcaa.router.route_engine._visibility_detour", lambda *_a, **_k: None)
        from kcaa.router.pns.shove import ShoveResult

        t = _track_obs(0.0, -2.0, 2.0, "N2")
        walls = [
            Obstacle(
                shape=Polygon([(-0.3, -5), (0.3, -5), (0.3, 5), (-0.3, 5)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, 3), (5, 3), (5, 3.3), (-5, 3.3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, -3.3), (5, -3.3), (5, -3), (-5, -3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
        ]

        def _successful_shove(path, movable, **_kw):
            return ShoveResult(
                path=list(path),
                pushed=[t],
                moved_pairs=[(t, t)],
            )

        monkeypatch.setattr("kcaa.router.route_engine.shove_path", _successful_shove)
        with pytest.raises(PnsFailure) as excinfo:
            route_engine((-8, 0), (8, 0), [*walls, t], W, CLR)
        exc = excinfo.value
        assert "shove-first pushed" in str(exc)
        assert exc.shoved_pairs == [(t, t)]

    def test_no_fallback_without_movable_tracks(self, monkeypatch):
        # Pure fixed lockup, no movable: walkaround failure surfaces
        # directly, shove is never invoked.
        # The visibility detour would resolve the canyon first, so it is
        # isolated: this pins the no-movable failure contract.
        monkeypatch.setattr("kcaa.router.route_engine._visibility_detour", lambda *_a, **_k: None)
        walls = [
            Obstacle(
                shape=Polygon([(-0.3, -5), (0.3, -5), (0.3, 5), (-0.3, 5)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, 3), (5, 3), (5, 3.3), (-5, 3.3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, -3.3), (5, -3.3), (5, -3), (-5, -3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
        ]
        calls: list[list] = []

        def _recording_shove(*_args, **_kw):
            calls.append(["shove"])
            raise AssertionError("shove must not run without movable tracks")

        monkeypatch.setattr("kcaa.router.route_engine.shove_path", _recording_shove)
        with pytest.raises(PnsFailure) as excinfo:
            route_engine((-8, 0), (8, 0), walls, W, CLR)
        exc = excinfo.value
        assert calls == []
        assert "walkaround" in str(exc)


class TestVisibilityDetour:
    """Optimization 0: visibility-graph multi-bend detour — the engine's
    third exploration, used when both lane and single-obstacle
    walkaround cannot see the free corridor around a whole cluster.
    """

    def test_detour_around_pad_row(self):
        from kcaa.router.pns.node import ObstacleNode

        # A vertical wall of pads blocks the direct line; the detour
        # must bend around the whole row (any number of bends) and keep
        # clearance from every pad.
        pads = [_pad(0, y, half=0.3) for y in (-2, 0, 2)]
        node = ObstacleNode(pads)
        out = _visibility_detour((-8, 0), (8, 0), node, W, CLR)
        assert out is not None
        assert out[0] == (-8, 0) and out[-1] == (8, 0)
        assert len(out) > 2  # a real detour, not the straight line
        for pad in pads:
            assert LineString(out).distance(pad.shape) >= CLR - 1e-6

    def test_detour_none_for_clear_sightline(self):
        from kcaa.router.pns.node import ObstacleNode

        # The detour's None contract: when the graph yields only the
        # direct start→end edge (a clear sightline), the detour
        # function refuses it — a detour must actually detour, and the
        # engine keeps the plain skeleton for clear lines.
        empty_node = ObstacleNode([])
        assert _visibility_detour((-8, 0), (8, 0), empty_node, W, CLR) is None

    def test_engine_resolves_canyon_via_detour(self):
        # The canyon that used to be an unwalkable lockup (pinned by
        # TestWalkaroundSolids::test_unwalkable_raises at the single-
        # obstacle level) is now routed successfully by the engine,
        # because the visibility detour sees the way around the whole
        # wall cluster.  Endpoints kept, clearance kept.
        walls = [
            Obstacle(
                shape=Polygon([(-0.3, -5), (0.3, -5), (0.3, 5), (-0.3, 5)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, 3), (5, 3), (5, 3.3), (-5, 3.3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=Polygon([(-5, -3.3), (5, -3.3), (5, -3), (-5, -3)]),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
        ]
        # First pin the old failure: the canyon really does block the
        # walkaround on its own (isolated detour), so this geometry is
        # the regression window.
        from kcaa.router.pns.node import ObstacleNode

        with pytest.raises(PnsFailure):
            _walkaround_solids([(-8, 0), (8, 0)], ObstacleNode(walls), W, CLR)
        res = route_engine((-8, 0), (8, 0), walls, W, CLR)
        assert res.path[0] == (-8, 0) and res.path[-1] == (8, 0)
        for wall in walls:
            assert LineString(res.path).distance(wall.shape) >= CLR - 1e-6


class TestLineIsFamily:
    """P1-1 gate: every emitted copper segment must sit on a
    0/45/90/135 slot — the mitered45 output contract, checked on
    displaced tracks after snapping."""

    def test_family_lines_are_family(self):
        from kcaa.router.route_engine import _line_is_family

        assert _line_is_family([(0, 0), (10, 0)])  # H
        assert _line_is_family([(0, 0), (0, 10)])  # V
        assert _line_is_family([(0, 0), (10, 10)])  # D+
        assert _line_is_family([(0, 0), (10, -10)])  # D-
        assert _line_is_family([(0, 0), (3, 3), (3, 8), (9, 8)])  # D/V/H chain

    def test_arbitrary_angle_line_rejected(self):
        from kcaa.router.route_engine import _line_is_family

        # 26.565 deg (1:2 slope) — nowhere near a family slot.
        assert not _line_is_family([(0, 0), (4, 2)])
        # 68 deg-ish mixed chain with one off-family hop.
        assert not _line_is_family([(0, 0), (4, 0), (4.5, 2.1), (9, 2.1)])

    def test_empty_and_single_point_trivially_family(self):
        from kcaa.router.route_engine import _line_is_family

        # No segments to violate the family.
        assert _line_is_family([])
        assert _line_is_family([(1, 2)])


class TestRouteCenterlineObstacle:
    """P1-2: the route's own copper joins the fixed set shoved tracks
    are cleared against — a push that lands inside the route's DRC
    envelope must fail the shove, not the final audit."""

    def test_centerline_buffers_to_copper_obstacle(self):
        from shapely.geometry import Point

        from kcaa.router.route_engine import _route_centerline_obstacle

        obs = _route_centerline_obstacle([(0.0, 0.0), (10.0, 0.0)], width=0.2, net="VCC")
        assert obs.kind == "track"
        assert obs.net == "VCC"
        assert obs.shape.geom_type == "Polygon"
        # centerline buffered by half-width: copper covers the centerline.
        assert obs.shape.covers(Point(5.0, 0.0))
        assert obs.shape.distance(Point(5.0, 0.2)) <= 0.101  # half width + buffer

    def test_shove_clear_of_fixed_rejects_route_overlap(self):
        """A pushed track riding inside the route's DRC envelope must
        come back ``None`` — the final-audit-only gap is gone (P1-2)."""
        from kcaa.router.pns.shove import _shove_clear_of_fixed
        from kcaa.router.route_engine import _route_centerline_obstacle

        route = _route_centerline_obstacle([(-10.0, 0.0), (10.0, 0.0)], width=W, net="VCC")
        # Pushed track 0.05 mm off the route centerline: inside the
        # route copper half-width (0.1) — overlap, must fail.
        assert (
            _shove_clear_of_fixed(
                [(-10.0, 0.05), (10.0, 0.05)],
                [route],
                width=W,
                clearance=CLR,
                track_net="GND",
            )
            is None
        )
        # Pushed track 0.5 mm off: outside copper (0.1) + clearance
        # (0.1) — the DRC margin is satisfied, line unmodified (hull
        # envelope is 0.3; 0.5 clears it).
        clean = _shove_clear_of_fixed(
            [(-10.0, 0.5), (10.0, 0.5)],
            [route],
            width=W,
            clearance=CLR,
            track_net="GND",
        )
        assert clean == [(-10.0, 0.5), (10.0, 0.5)]


def _polyline_len(pts) -> float:
    """Total polyline length (``_path_len`` is a vector norm, not this)."""
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))


class TestMovedPairsForLayer:
    """A single-layer run only respects its own layer's foreign copper."""

    @staticmethod
    def _pair(layer, net, x=0.0):
        return (
            TrackObstacle(points=((x, 0.0), (x + 1.0, 0.0)), width=0.2, net=net, layer=layer),
            TrackObstacle(points=((x, 1.0), (x + 1.0, 1.0)), width=0.2, net=net, layer=layer),
        )

    def test_keeps_only_this_layer_foreign_net_pairs(self):
        same_layer_foreign = self._pair("F.Cu", "GND", 0.0)
        other_layer = self._pair("B.Cu", "GND", 2.0)
        same_net = self._pair("F.Cu", "VCC", 4.0)
        unknown_layer = self._pair(None, "GND", 6.0)
        unknown_net = self._pair("F.Cu", None, 8.0)
        kept = moved_pairs_for_layer(
            [same_layer_foreign, other_layer, same_net, unknown_layer, unknown_net],
            "F.Cu",
            "VCC",
        )
        assert kept == [same_layer_foreign, unknown_layer, unknown_net]

    def test_a_none_net_pair_is_not_dropped_by_a_none_request_net(self):
        """``_audit_final_copper`` exempts a net only when both nets are
        non-``None`` and equal, so an unknown net is still audited and
        must still veto here (dropping it would hide copper the audit
        will check)."""
        unknown_net = self._pair("F.Cu", None)
        assert moved_pairs_for_layer([unknown_net], "F.Cu", None) == [unknown_net]


class TestParallelDiagonalMerge:
    """#217: merge ``[diagonal, axis run, parallel diagonal]``.

    Both diagonals sit in the same direction slot but on different
    supporting lines, joined by an axis run.  Translating the run along
    its normal makes the lines coincide; consuming one diagonal then
    replaces three segments with two at *identical* length.  No
    vertex-local pass (shouldering, stub coalescing, collinear merge)
    can reach this: only a translation of a whole straight run can.
    """

    def test_j3_walkaround_merges_to_five_segments(self):
        """Acceptance fixture for #217 (walkaround-level shape)."""
        from shapely.geometry import LineString, Point

        walked, hull, pad = _j3_walkaround_fixture()
        shouldered = _shoulder_family_corners(walked, [hull], W)
        assert len(shouldered) == 7  # the #214 shape: 6 segments
        assert _turns_le_45(shouldered)

        out = merge_parallel_diagonals(shouldered, [hull], W)
        assert len(out) == 6  # 5 segments
        assert _segments_on_45(out)
        assert _turns_le_45(out)
        assert len(out) - 2 == 4  # turns: [45, 45, 45, 45]
        assert out[0] == J3_START
        assert out[-1] == J3_END

        # Length is invariant: the merge moves copper, it does not route.
        assert _polyline_len(out) == pytest.approx(7.119236649163832, abs=1e-9)
        assert _polyline_len(out) == pytest.approx(_polyline_len(shouldered), abs=1e-9)
        for a, b in zip(out, out[1:]):
            assert math.hypot(b[0] - a[0], b[1] - a[1]) >= W - 1e-9

        # The copper audit (same predicate the engine gates on) accepts.
        _audit_final_copper(
            out_path=out,
            width=W,
            net="J3",
            obstacles=[pad],
            extra_fixed=[],
            moved_pairs=[],
            orig_obstacle_ids=set(),
            clearance=0.2,
        )

        # The merged long diagonal is tangent to the pad's SW corner at
        # the 0.31 mm route margin (0.2 clearance + 0.1 half width + 0.01).
        diagonals = [
            seg
            for seg in zip(out, out[1:])
            if abs(abs(seg[1][0] - seg[0][0]) - abs(seg[1][1] - seg[0][1])) < 1e-9
        ]
        longest = max(
            diagonals,
            key=lambda seg: math.hypot(seg[1][0] - seg[0][0], seg[1][1] - seg[0][1]),
        )
        corner = (J3_CENTER[0] - 0.85, J3_CENTER[1] - 0.85)
        assert LineString(list(longest)).distance(Point(*corner)) == pytest.approx(0.31, abs=1e-3)

    def test_j3_merge_is_idempotent(self):
        walked, hull, _pad = _j3_walkaround_fixture()
        shouldered = _shoulder_family_corners(walked, [hull], W)
        once = merge_parallel_diagonals(shouldered, [hull], W)
        assert merge_parallel_diagonals(once, [hull], W) == once

    def test_engine_j3_fixture_keeps_its_lane_route(self):
        """The engine prefers the 3-segment lane candidate at J3; the
        merge pass must leave that shape alone (no matching triple).

        This is the engine-level half of the #214 fixture, asserted here
        so the new pass is proven not to regress it."""
        from shapely.geometry import Point

        from kcaa.router.pns.direction45 import CornerMode

        pad = Obstacle(
            shape=Point(*J3_CENTER).buffer(0.85),
            layers=frozenset({"F.Cu"}),
            net="J3",
            kind="pad",
        )
        res = route_engine(J3_START, J3_END, [pad], W, 0.2, corner_mode=CornerMode.MITERED_45)
        out = res.path
        assert len(out) - 1 == 3
        assert _turns_le_45(out)
        assert _polyline_len(out) == pytest.approx(7.20208, abs=1e-4)
        assert min(
            math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(out, out[1:])
        ) == pytest.approx(0.56569, abs=1e-4)
        assert out[0] == J3_START and out[-1] == J3_END
        assert merge_parallel_diagonals(out, [], W) == out

    def test_mirror_candidate_merges_when_forward_is_blocked(self):
        """Both orderings are legal: when the hull blocks the forward
        run (consuming the trailing diagonal), the mirror must consume
        the leading diagonal instead of giving up."""
        from shapely.geometry import box

        pts = [(0.0, 0.0), (1.0, 1.0), (1.0, 3.0), (3.0, 5.0)]
        blocked = box(2.9, 3.9, 3.1, 4.1)  # on the forward run x=3, y in 3..5
        out = merge_parallel_diagonals(pts, [blocked], W)
        assert out == [(0.0, 0.0), (0.0, 2.0), (3.0, 5.0)]
        assert _segments_on_45(out) and _turns_le_45(out)
        assert _polyline_len(out) == pytest.approx(_polyline_len(pts), abs=1e-9)
        # Control: in free space the forward candidate wins.
        assert merge_parallel_diagonals(pts, [], W) == [
            (0.0, 0.0),
            (3.0, 3.0),
            (3.0, 5.0),
        ]

    def test_opposite_diagonal_slots_are_not_merged(self):
        # D+ then D-: the lines are not parallel, so no single
        # translation makes them collinear.
        pts = [(0.0, 0.0), (0.5, 0.5), (2.0, 0.5), (2.5, 0.0)]
        assert merge_parallel_diagonals(pts, [], W) == pts

    def test_diagonal_run_is_not_merged(self):
        # The middle segment must be an axis run; a diagonal run is a
        # different shape (and merging it would change the turn angles).
        pts = [(0.0, 0.0), (1.0, 1.0), (2.0, 2.0), (3.0, 1.0)]
        assert merge_parallel_diagonals(pts, [], W) == pts

    def test_sub_width_run_is_rejected(self):
        # Track width gate: the translated run must stay a full-width
        # segment (the pass never emits a sub-width segment).
        pts = [(0.0, 0.0), (1.0, 1.0), (1.0, 1.1), (3.0, 3.1)]
        assert merge_parallel_diagonals(pts, [], W) == pts

    def test_extension_shorter_than_width_is_rejected(self):
        # Both diagonals are shorter than the track width, so the
        # extended diagonal (l1 + l3) is sub-width in either ordering.
        pts = [(0.0, 0.0), (0.05, 0.05), (0.05, 2.05), (0.1, 2.1)]
        assert merge_parallel_diagonals(pts, [], W) == pts

    def test_hull_penetrating_either_candidate_keeps_the_path(self):
        # One hull straddling both candidate diagonals (the forward's
        # leading line y=x and the mirror's trailing line y=x+2): the
        # pass has no legal translation left and keeps the input.
        from shapely.geometry import box

        pts = [(0.0, 0.0), (1.0, 1.0), (1.0, 3.0), (3.0, 5.0)]
        assert merge_parallel_diagonals(pts, [box(0.5, 1.5, 2.5, 3.5)], W) == pts

    def test_board_limits_reject_the_moved_run(self):
        # Board follows the input corridor but a hole covers the
        # forward run's new position: only the board gate can reject.
        from shapely.geometry import LineString, box

        pts = [(0.0, 0.0), (1.0, 1.0), (1.0, 3.0), (3.0, 5.0)]
        board = (
            LineString(pts)
            .buffer(2.0)
            .difference(box(2.8, 2.8, 3.2, 3.2))  # forward run vertex
            .difference(box(-0.2, 1.8, 0.2, 2.2))  # mirror run vertex
        )
        assert merge_parallel_diagonals(pts, [], W, board_limit=board) == pts
        # Control: without the hole the merge is accepted.
        assert merge_parallel_diagonals(pts, [], W, board_limit=LineString(pts).buffer(2.0)) != pts

    def test_preexisting_sub_width_segment_blocks_the_merge(self):
        # Unlike the shouldering pass, this one is strict: it must not
        # keep a sub-width segment anywhere in the emitted path.
        pts = [(0.0, 0.0), (1.0, 1.0), (1.0, 3.0), (3.0, 5.0), (3.0, 5.05)]
        assert merge_parallel_diagonals(pts, [], W) == pts

    def test_audit_callback_vetoes_the_merge(self):
        pts = [(0.0, 0.0), (1.0, 1.0), (1.0, 3.0), (3.0, 5.0)]
        assert merge_parallel_diagonals(pts, [], W, audit=lambda cand: False) == pts
        assert merge_parallel_diagonals(pts, [], W, audit=lambda cand: True) != pts

    def test_off_family_noise_is_not_amplified_by_the_translation(self):
        """Candidate family gate: a sub-micron off-family input diagonal
        (inside every tolerance) must not be *doubled* into real
        off-family copper by the merge.  ``q1 = d - run`` inherits the
        offset and re-emits it over the whole merged diagonal, so the
        candidate family check is what keeps the 0/45/90 contract."""
        pts = [(0.0, 0.0), (1.0, 1.0000009), (1.0, 2.0), (2.0, 3.0000009)]
        out = merge_parallel_diagonals(pts, [], W)
        assert out == pts
        worst = max(
            abs(abs(b[0] - a[0]) - abs(b[1] - a[1]))
            for a, b in zip(out, out[1:])
            if abs(b[0] - a[0]) > 1e-6 and abs(b[1] - a[1]) > 1e-6
        )
        assert worst <= 1e-6

    def test_forward_join_that_would_be_a_ninety_degree_turn_is_skipped(self):
        # Forward candidate: the run q1->d meets d->e at 90 degrees
        # (the diagonal it replaces met it at 45).  The mirror is legal,
        # so the merge still happens — with the mirror's shape.
        pts = [(0.0, 0.0), (1.0, 1.0), (1.0, 3.0), (3.0, 5.0), (4.0, 5.0)]
        out = merge_parallel_diagonals(pts, [], W)
        assert out == [(0.0, 0.0), (0.0, 2.0), (3.0, 5.0), (4.0, 5.0)]
        assert _turns_le_45(out)

    def test_mirror_join_that_would_be_a_ninety_degree_turn_is_rejected(self):
        # The entry runs horizontally into the leading diagonal; moving
        # the run to start at `a` would turn 90 degrees there, so the
        # mirror candidate must be refused (the forward is hull-blocked).
        from shapely.geometry import box

        pts = [(0.0, 0.0), (1.0, 0.0), (2.0, 1.0), (2.0, 3.0), (4.0, 5.0)]
        blocked = box(3.9, 3.3, 4.1, 3.7)  # on the forward run x=4, y in 3..5
        assert merge_parallel_diagonals(pts, [blocked], W) == pts

    def test_mirror_slide_cannot_retreat_the_leading_diagonal(self):
        """Family A sign gate.

        Reachable from the router's concatenated chain: the forward
        candidate re-anchors the trailing diagonal *behind* ``a``, which
        would fold the merged path back over itself (mutant:
        ``(-0.265686, -0.265686)`` in place of ``(0.3, 0.0)``).  The
        input already carries a 135-degree leg-boundary turn at its tail,
        which the pass must leave alone rather than widen.
        """
        pts = [
            (-0.2, 0.0),
            (0.0, 0.0),
            (0.3, 0.3),
            (0.6, 0.3),
            (0.034314, -0.265686),
        ]
        out = merge_parallel_diagonals(pts, [], W)
        assert out == [(-0.2, 0.0), (0.0, 0.0), (0.3, 0.0), (0.034314, -0.265686)]
        assert _turns_le_45(out[:3])
        # The pre-existing 135-degree boundary turn moves with the
        # re-anchored diagonal and stays 135 (it is not the pass's turn
        # to smooth); the pass only refuses to *add* one.
        assert out[-1] == pts[-1]

    def test_staircase_merge_terminates_and_is_length_preserving(self):
        """Bounded scan (cap reported) on a long staircase.

        ``4 * len(pts) + 16`` attempts is enough for one acceptance per
        removed vertex; the pass must reach a fixpoint, stay family-
        clean, drop segments and keep the total length exactly."""
        n = 40
        pts = [(0.0, 0.0)]
        x = y = 0.0
        for _ in range(n):
            x += 0.5
            y += 0.5
            pts.append((x, y))  # D+
            y += 0.5
            pts.append((x, y))  # V run
        out = merge_parallel_diagonals(pts, [], W)
        assert len(out) < len(pts)
        assert _segments_on_45(out)
        assert _turns_le_45(out)
        assert _polyline_len(out) == pytest.approx(_polyline_len(pts), abs=1e-6)
        for a, b in zip(out, out[1:]):
            assert math.hypot(b[0] - a[0], b[1] - a[1]) >= W - 1e-9
        assert out[0] == pts[0] and out[-1] == pts[-1]
        assert merge_parallel_diagonals(out, [], W) == out


class TestStairCollapse:
    """#217: collapse a staircase between two parallel axis runs.

    Unlike ``TestParallelDiagonalMerge`` (translate the run of a
    ``[D, run, D]`` triple), this shape has no diagonals at all: two
    parallel axis runs are joined by a stair.  Replacing the stair with
    the single 45-degree diagonal joining the runs keeps the family and
    length (the diagonal is exactly the stair's chord), and the slide of
    the run is bounded by the hulls on the smaller-slide side.  A
    vertex-local pass cannot see it, and a `t`-style corner cut cannot
    reach it: the move translates a whole run.
    """

    STAIR = [
        (0.0, 0.0),
        (0.0, 1.0),
        (1.0, 1.0),
        (1.0, 2.0),
        (2.0, 2.0),
        (2.0, 3.0),
    ]

    def test_stair_collapses_to_one_diagonal(self):
        out = merge_parallel_diagonals(self.STAIR, [], W)
        assert out == [(0.0, 0.0), (0.0, 1.0), (2.0, 3.0)]
        assert _segments_on_45(out)
        assert _turns_le_45(out)
        assert out[0] == self.STAIR[0] and out[-1] == self.STAIR[-1]
        assert _polyline_len(out) <= _polyline_len(self.STAIR)
        for a, b in zip(out, out[1:]):
            assert math.hypot(b[0] - a[0], b[1] - a[1]) >= W - 1e-9
        # Fixpoint: a second call is a no-op (the pass cannot drift).
        assert merge_parallel_diagonals(out, [], W) == out

    def test_long_stair_collapses_and_never_lengthens(self):
        # A four-step staircase must fold in one call (the outer
        # run/stair alternation reaches the fixpoint internally).
        pts = [(0.0, 0.0)]
        for k in range(1, 5):
            pts += [(float(k - 1), float(k)), (float(k), float(k))]
        pts.append((4.0, 5.0))
        out = merge_parallel_diagonals(pts, [], W)
        assert out == [(0.0, 0.0), (0.0, 1.0), (4.0, 5.0)]
        assert _polyline_len(out) <= _polyline_len(pts)
        assert merge_parallel_diagonals(out, [], W) == out

    def test_slide_stops_on_the_hull_tangent(self):
        """A hull covering the zero-slide diagonal forces the run to move;
        the nearest legal placement rides the hull's 45-degree face."""
        from shapely.geometry import LineString, box

        blocking = box(0.9, 1.9, 1.3, 2.3)
        blocked = _family_hull(blocking, 0.0)
        assert LineString([(0.0, 1.0), (2.0, 3.0)]).intersects(blocking)
        out = merge_parallel_diagonals(self.STAIR, [blocked], W)
        assert out == [
            (0.0, 0.0),
            (0.0, pytest.approx(0.6, abs=1e-9)),
            (2.0, pytest.approx(2.6, abs=1e-9)),
            (2.0, 3.0),
        ]
        assert _segments_on_45(out) and _turns_le_45(out)
        # The merged diagonal rides the hull boundary: boundary contact is
        # legal, penetration is not.
        merged = ((out[1][0], out[1][1]), (out[2][0], out[2][1]))
        assert LineString(list(merged)).distance(blocked) == pytest.approx(0.0, abs=1e-9)
        assert _polyline_len(out) <= _polyline_len(self.STAIR)

    def test_hull_blocking_every_slide_keeps_the_stair(self):
        from shapely.geometry import box

        # Covers the corridor on both sides of every candidate line.
        out = merge_parallel_diagonals(self.STAIR, [box(0.5, 0.5, 1.5, 2.5)], W)
        assert out == self.STAIR

    def test_board_limit_rejects_the_stair_slide(self):
        from shapely.geometry import LineString

        corridor = LineString(self.STAIR).buffer(0.05)
        assert merge_parallel_diagonals(self.STAIR, [], W, board_limit=corridor) == self.STAIR
        wide = LineString([(0.0, 0.0), (2.0, 3.0)]).buffer(2.0)
        assert merge_parallel_diagonals(self.STAIR, [], W, board_limit=wide) != self.STAIR

    def test_anchor_tolerance_gates_the_collapse(self):
        from shapely.geometry import LineString, Point

        # The collapsed diagonal passes 0.7071 mm from this anchor.
        anchor = ((0.5, 2.5), 0.0)
        out = merge_parallel_diagonals(self.STAIR, [], W, anchors=[anchor])
        assert out == self.STAIR
        assert LineString(out).distance(Point(0.5, 2.5)) == pytest.approx(0.7071, abs=1e-4)
        loose = merge_parallel_diagonals(self.STAIR, [], W, anchors=[((0.5, 2.5), 0.71)])
        assert len(loose) - 1 == 2

    def test_keep_anchor_vertices_splits_the_merged_diagonal(self):
        out = merge_parallel_diagonals(
            self.STAIR,
            [],
            W,
            anchors=[((0.5, 2.5), 0.8)],
            keep_anchor_vertices=True,
        )
        # (1.0, 2.0) is the anchor's projection onto the merged line.
        assert out == [(0.0, 0.0), (0.0, 1.0), (1.0, 2.0), (2.0, 3.0)]
        assert merge_parallel_diagonals(out, [], W) == out

    def test_reversed_travel_direction_is_not_collapsed(self):
        # Same stair walked the other way: the diagonal must keep the
        # travel direction, and the progression gates refuse the
        # backwards slide.
        pts = self.STAIR[::-1]
        out = merge_parallel_diagonals(pts, [], W)
        assert out == [(2.0, 3.0), (2.0, 2.0), (0.0, 0.0)]
        assert out[0] == pts[0] and out[-1] == pts[-1]

    def test_trailing_run_must_be_parallel_to_the_leading_run(self):
        """Trailing-run slot gate.

        Without it ``j`` may land on a *diagonal* that happens to accept
        the 45-degree displacement, and the stair plus both flanks
        collapse onto a shape that skips the walkaround's clearance
        vertices (mutant: 6 points / 8.6569 mm instead of 7 / 11.8284).
        """
        pts = [
            (0.0, 0.0),
            (0.0, 1.0),
            (1.0, 2.0),
            (1.0, 5.0),
            (-2.0, 5.0),
            (-4.0, 5.0),
            (-4.0, 4.0),
            (-5.0, 4.0),
        ]
        hull = box(0.5, -2.0, 1.5, -1.0)
        out = merge_parallel_diagonals(pts, [hull], W)
        assert out == [
            (0.0, 0.0),
            (0.0, 1.0),
            (1.0, 2.0),
            (1.0, 5.0),
            (-2.0, 5.0),
            (-3.0, 4.0),
            (-5.0, 4.0),
        ]

    def test_slide_cannot_retreat_behind_the_first_flank_tail(self):
        """Progression gate on the first flank.

        The flank vertices are the walkaround's clearance tangents in
        the *full* obstacle set; the pass may only see a subset of it
        (the router hands it same-net-filtered hulls), so it must never
        slide the run back past the flank's tail — the mutant folds the
        path onto ``(0, 0), (-1, 0), (-4, -3)``.
        """
        pts = [(0.0, 0.0), (1.0, 0.0), (1.0, -1.0), (-1.0, -3.0), (-4.0, -3.0)]
        hulls = [box(1.0, 1.0, 2.0, 2.0), box(-2.0, -2.0, -1.0, -1.0)]
        assert merge_parallel_diagonals(pts, hulls, W) == pts

    def test_slide_cannot_pass_the_next_run_head(self):
        """Progression gate on the second flank: ``B`` may not move past
        the next run's head (mutant: ``(0, 0), (3, -3), (4, -3)``)."""
        pts = [(0.0, 0.0), (2.0, 0.0), (4.0, 0.0), (5.0, 0.0), (5.0, -3.0), (4.0, -3.0)]
        hulls = [box(-1.0, 1.0, 0.0, 2.0), box(0.5, 3.0, 1.5, 4.0)]
        assert merge_parallel_diagonals(pts, hulls, W) == pts

    def test_collapse_never_emits_a_spike_at_the_rewired_joints(self):
        """Junction-turn gate.

        The displacement is 45 degrees to the run, so the two rewired
        joints can be 45 or 135 — a 135-degree joint is a copper spike
        (mutant: ``(0, 0), (-3, 0), (-8, 5), (1, 5)``, 19.0711 mm versus
        12.2426 mm).  Both joints must stay inside the family contract.
        """
        pts = [
            (0.0, 0.0),
            (-1.0, 1.0),
            (-4.0, 1.0),
            (-4.0, 3.0),
            (-2.0, 3.0),
            (0.0, 5.0),
            (1.0, 5.0),
        ]
        assert merge_parallel_diagonals(pts, [], W) == pts

    def test_slide_touching_the_next_run_head_still_checks_the_turn(self):
        """Joint gate must be measured on the *candidate* (trailing joint).

        The slide can land ``B`` exactly on the untouched next-run head;
        measuring ``_turn_deg(A, B, out[j+1])`` then sees a zero-length
        leg and returns 0 while the real turn at ``B`` is between
        ``A->B`` and ``B->out[j+2]``.  Pre-fix the pass returned
        ``[(0, 0), (0.3, 0), (5.1, 4.8), (4.6, 4.8)]``: a 135-degree
        spike.  The repro is turn-``<= 45`` family input, so only the
        joint check can refuse it.
        """
        pts = [
            (0.0, 0.0),
            (0.3, 0.0),
            (1.1, -0.8),
            (3.3, -0.8),
            (4.6, 0.5),
            (4.6, 2.5),
            (6.1, 4.0),
            (6.1, 4.3),
            (5.6, 4.8),
            (5.1, 4.8),
            (4.6, 4.8),
        ]
        assert _turns_le_45(pts)
        out = merge_parallel_diagonals(pts, [], W)
        assert _turns_le_45(out)
        assert _segments_on_45(out)
        # The pass must still merge (the invariant is paid for by a
        # refused slide, not by disabling the family on touch).
        assert len(out) < len(pts)
        assert merge_parallel_diagonals(out, [], W) == out

    def test_slide_touching_the_flank_head_still_checks_the_turn(self):
        """Same hole at the symmetric first joint (``A == out[i-1]``).

        The hull tangency places the slide exactly on the first flank's
        tail, so the dedupe drops ``A`` and the pre-merge wait sees a
        zero-length leg (turn 0) while the real turn there is between
        ``out[i-2]`` and ``B``: 90 degrees.  Pre-fix the pass emitted
        ``[(0, 0), (-0.25, 0.25), (2.5, 3.0)]``; every other gate
        (family, width, hull, board, audit) accepts that candidate, so
        only the joint check refuses it.
        """
        pts = [
            (0.0, 0.0),
            (-0.25, 0.25),
            (-0.25, 0.75),
            (0.0, 1.0),
            (1.0, 2.0),
            (1.5, 2.5),
            (1.7, 2.5),
            (2.0, 2.5),
            (2.25, 2.5),
            (2.5, 2.75),
            (2.5, 3.0),
        ]
        hulls = [_family_hull(box(2.18, 2.38, 2.48, 2.68), 0.0)]
        assert _turns_le_45(pts)
        out = merge_parallel_diagonals(pts, hulls, W)
        assert out == pts

    def test_anchor_split_refuses_a_sub_width_remainder(self):
        """``keep_anchor_vertices`` width gate.

        The anchor rests on the merged diagonal 0.0354 mm from its
        start: splitting there would emit a sub-width segment, so the
        node is dropped (mutant: ``(0.024999999999999956, 1.025)``
        inserted, min segment 0.035355 mm) and the diagonal's endpoints
        keep the pass's no-sub-width invariant.
        """
        out = merge_parallel_diagonals(
            self.STAIR,
            [],
            W,
            # Both ends of the merged diagonal, each 0.0354 mm inside:
            # one split is refused by the leading-half gate, the other
            # by the trailing-half gate.
            anchors=[((0.025, 1.025), 0.0), ((1.975, 2.975), 0.0)],
            keep_anchor_vertices=True,
        )
        assert out == [(0.0, 0.0), (0.0, 1.0), (2.0, 3.0)]
        assert min(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(out, out[1:])) >= W - 1e-9

    def test_staircase_benchmark_is_bounded(self):
        """Iteration cap: one accepting round per removed vertex, each
        round at most ``4*n+16`` run steps and ``2*n*n+64`` flank pairs.

        A two-hundred-step staircase must fold without super-linear
        blow-up and stay idempotent."""
        n = 200
        pts = [(0.0, 0.0)]
        for k in range(1, n + 1):
            pts += [(float(k - 1), float(k)), (float(k), float(k))]
        out = merge_parallel_diagonals(pts, [], W)
        # The whole staircase folds onto one diagonal; only the two runs
        # that already lie on the 45 lines survive.
        assert out == [
            (0.0, 0.0),
            (0.0, 1.0),
            (199.0, 200.0),
            (200.0, 200.0),
        ]
        assert merge_parallel_diagonals(out, [], W) == out


class TestTerminalStubAbsorption:
    """#216: absorb a sub-width first/last segment into its adjacent run.

    The walkaround / lane / pad-exit stages can leave a residual
    connector between a pinned pad-centre anchor and the nearest legal
    family run.  Sliding the run onto the anchor's line removes it; the
    pass never lengthens the route and never lowers the minimum segment
    length, so a stub it cannot remove without a longer path is left in
    place (documented exception).
    """

    # Sweep-derived fixture (same class as the issue's 0.009 mm
    # pad-exit stub): the engine leaves a 0.0875 mm V stub at the
    # destination before this pass, absorbed to a 0.689 mm leg.
    S = (-3.4201679360683457, 3.7212679553332517)
    E = (4.787175092253532, 3.233789531661362)
    PADS = [
        (2.568909405254894, 2.261991093591841, 0.5),
        (-3.777712725048371, 0.6231032772597018, 0.25),
        (-2.305097949850124, 3.8753303058456448, 0.15),
    ]
    STUB_PATH = [
        S,
        (-3.0201679360683458, 3.321267955333252),
        (4.787175092253532, 3.321267955333252),
        E,
    ]

    def _obstacles(self):
        from shapely.geometry import box

        return [
            Obstacle(
                shape=box(cx - h, cy - h, cx + h, cy + h),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            )
            for cx, cy, h in self.PADS
        ]

    def test_pad_exit_stub_is_absorbed(self):
        res = route_engine(
            self.S,
            self.E,
            self._obstacles(),
            W,
            W,
            corner_mode="mitered45",
        )
        out = res.path
        assert out[0] == self.S and out[-1] == self.E
        assert len(out) - 1 == 2
        assert min(
            math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(out, out[1:])
        ) == pytest.approx(0.6893985981210443, abs=1e-9)
        assert _polyline_len(out) == pytest.approx(8.409263202771033, abs=1e-9)
        _audit_final_copper(
            out_path=out,
            width=W,
            net=None,
            obstacles=self._obstacles(),
            extra_fixed=[],
            moved_pairs=[],
            orig_obstacle_ids=set(),
            clearance=W,
        )

    def test_stub_without_the_pass_is_characterised(self):
        """The pre-pass shape (0.0875 mm stub) is the one being fixed."""
        assert len(self.STUB_PATH) == 4
        stub = math.hypot(
            self.STUB_PATH[-1][0] - self.STUB_PATH[-2][0],
            self.STUB_PATH[-1][1] - self.STUB_PATH[-2][1],
        )
        assert stub == pytest.approx(0.08747842367188996, abs=1e-9)
        assert stub < W

    def test_absorption_removes_the_vertex_and_shortens(self):
        out = _absorb_terminal_stubs(self.STUB_PATH, [], W)
        assert out == [self.S, (-2.932689512396456, 3.233789531661362), self.E]
        assert _polyline_len(out) < _polyline_len(self.STUB_PATH)

    def test_absorption_never_trades_a_stub_for_a_shorter_one(self):
        """Min-length gate.

        The slide can land the run's far end close to its anchor, which
        replaces the 0.05 mm stub with a 0.035 mm one — the mutant
        accepts ``(0, 0), (0.025, -0.025), (0.1, 0.05)``.  Absorb, do
        not shuffle: the candidate's shortest segment must not fall
        below the path's current minimum."""
        pts = [(0.0, 0.0), (0.0, 0.05), (0.05, 0.0), (0.1, 0.05)]
        assert _absorb_terminal_stubs(pts, [], W) == pts

    def test_absorption_never_folds_the_path_backwards(self):
        """Direction and length gates on a fold.

        Sliding the run onto the anchor here would leave ``(0, 0),
        (0, 0.1), (0.1, 0)``: the run reverses over the path (0.2 mm
        against the original 0.1914 mm), so the candidate is refused
        even though it drops a vertex.  The progression check refuses
        the fold and the length gate refuses the growth — a route may
        shorten or stay equal, never fold or grow."""
        pts = [(0.0, 0.0), (0.0, 0.05), (0.05, 0.0), (0.1, 0.0)]
        assert _absorb_terminal_stubs(pts, [], W) == pts
        assert _polyline_len(pts) < 0.2

    def test_absorption_leaving_a_three_point_path_stops_safely(self):
        # After the slide the path is [anchor, run-end, next]: three
        # points, no second run to slide against, and the remaining
        # first segment is still sub-width.  The scan must stop instead
        # of indexing past the end of the path.
        pts = [(0.0, 0.0), (0.0, 0.1), (0.19, 0.1), (0.19, 1.0)]
        out = _absorb_terminal_stubs(pts, [], W)
        assert out == [(0.0, 0.0), (0.19, 0.0), (0.19, 1.0)]
        assert _absorb_terminal_stubs(out, [], W) == out

    def test_leading_stub_is_absorbed(self):
        start = [(0.0, 0.0), (0.0, 0.1), (2.0, 0.1), (2.0, 2.0)]
        out = _absorb_terminal_stubs(start, [], W)
        assert out == [(0.0, 0.0), (2.0, 0.0), (2.0, 2.0)]
        assert _polyline_len(out) == pytest.approx(4.0, abs=1e-12)

    def test_all_wide_path_is_untouched(self):
        pts = [(0.0, 0.0), (0.0, 1.0), (2.0, 1.0), (2.0, 2.0)]
        assert _absorb_terminal_stubs(pts, [], W) == pts
        # A long first segment would slide legally: only the sub-width
        # trigger keeps it in place.
        long_stub = [(0.0, 0.0), (0.0, 0.5), (2.0, 0.5), (2.0, 2.0)]
        assert _absorb_terminal_stubs(long_stub, [], W) == long_stub
        # Control: the same shape with a sub-width first segment slides.
        assert _absorb_terminal_stubs([(0.0, 0.0), (0.0, 0.1), (2.0, 0.1), (2.0, 2.0)], [], W) != (
            [(0.0, 0.0), (0.0, 0.1), (2.0, 0.1), (2.0, 2.0)]
        )

    def test_idempotent(self):
        once = _absorb_terminal_stubs(self.STUB_PATH, [], W)
        assert _absorb_terminal_stubs(once, [], W) == once

    def test_clearance_shadow_stub_is_structural(self):
        """The #216 0.038 mm fixture: the pad's top edge pins the run
        at y=3.353; sliding it onto the anchor line (y=3.315) would put
        the run copper 0.181 mm from the pad, inside the 0.2 mm
        clearance.  The stub is therefore structural: the sliding move
        is legal in free space but refused by the clearance envelope."""
        from shapely.geometry import box

        s = (-2.576, 2.553)
        e = (3.522, 3.315)
        pts = [s, (-1.776, 3.353), (3.522, 3.353), e]
        # Free space: the slide is shorter and accepted (control).
        squeezed = _absorb_terminal_stubs(pts, [], W)
        assert squeezed != pts
        assert squeezed[-1] == e
        # Real pad hull (margin clearance + w/2 + 0.01): refused.
        pad_shape = box(0.373, 2.834, 0.573, 3.034)
        hull = _family_hull(pad_shape, 0.2 + 0.01 + W / 2.0)
        assert _absorb_terminal_stubs(pts, [hull], W) == pts
        # Real copper audit on the free-space candidate: refused too.
        pad = Obstacle(
            shape=pad_shape,
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
        )

        def audit(cand):
            try:
                _audit_final_copper(
                    out_path=cand,
                    width=W,
                    net=None,
                    obstacles=[pad],
                    extra_fixed=[],
                    moved_pairs=[],
                    orig_obstacle_ids=set(),
                    clearance=0.2,
                )
            except PnsFailure:
                return False
            return True

        assert audit(squeezed) is False
        assert _absorb_terminal_stubs(pts, [], W, audit=audit) == pts

    def test_hull_blocking_the_slid_run_rejects(self):
        from shapely.geometry import box

        start = [(0.0, 0.0), (0.0, 0.1), (2.0, 0.1), (2.0, 2.0)]
        assert _absorb_terminal_stubs(start, [box(0.9, -0.05, 1.1, 0.05)], W) == start
        # Control: the same path without the hull is absorbed.
        assert _absorb_terminal_stubs(start, [], W) != start

    def test_board_outside_rejects_the_slid_run(self):
        from shapely.geometry import Polygon

        start = [(0.0, 0.0), (0.0, 0.1), (2.0, 0.1), (2.0, 2.0)]
        board = Polygon([(0.0, -0.01), (1.9, -0.01), (1.9, 2.1), (0.0, 2.1)])
        assert _absorb_terminal_stubs(start, [], W, board_limit=board) == start
        assert _absorb_terminal_stubs(start, [], W) != start

    def test_audit_callback_vetoes_absorption(self):
        start = [(0.0, 0.0), (0.0, 0.1), (2.0, 0.1), (2.0, 2.0)]
        assert _absorb_terminal_stubs(start, [], W, audit=lambda cand: False) == start
        assert _absorb_terminal_stubs(start, [], W, audit=lambda cand: True) != start

    def test_reversed_run_direction_is_rejected(self):
        # Sliding the leading run onto the anchor would put the run's
        # far end behind the anchor along the travel direction (the
        # following D- line crosses y=0 at x=0.05 while the run travels
        # -x).  The candidate must be refused.
        pts = [(0.0, 0.0), (0.0, 0.1), (-0.05, 0.1), (0.45, -0.4)]
        assert _absorb_terminal_stubs(pts, [], W) == pts

    def test_reversed_trailing_run_direction_is_rejected(self):
        # The trailing stub is D- and the run travels +y; sliding the
        # run onto the anchor line would place E behind p2, so the
        # direction check refuses the candidate (the minimum-length
        # floor would reject the same geometry independently).
        pts = [(0.0, 1.0), (1.0, 1.0), (1.0, 1.1), (1.14, 0.96)]
        assert _absorb_terminal_stubs(pts, [], W) == pts


class TestSubWidthRouteInvariant:
    """#216 target invariant at engine level.

    Every emitted segment is >= track width except a terminal segment
    structurally required to reach a pinned anchor (the nearest full-
    width family run from the anchor would leave the clearance envelope
    or lengthen the route).  This pins the known exception and proves
    the removable class is gone.
    """

    def test_single_pad_fixture_keeps_only_the_anchor_stub(self):
        from shapely.geometry import box

        pad = Obstacle(
            shape=box(0.373, 2.834, 0.573, 3.034),
            layers=frozenset({"F.Cu"}),
            net=None,
            kind="pad",
        )
        res = route_engine(
            (-2.576, 2.553),
            (3.522, 3.315),
            [pad],
            W,
            0.2,
            corner_mode="mitered45",
        )
        out = res.path
        assert out[0] == (-2.576, 2.553)
        assert out[-1] == (3.522, 3.315)
        assert len(out) - 1 == 3
        lens = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(out, out[1:])]
        assert lens[0] == pytest.approx(1.13137, abs=1e-4)
        assert lens[1] == pytest.approx(5.298, abs=1e-6)
        assert lens[2] == pytest.approx(0.038, abs=1e-9)  # the documented exception
        assert _turns_le_45(out) is False  # last turn is the pad-centre 90
        assert len(out) - 2 == 2  # turns: [45, 90]

    def test_two_pad_fixture_min_improves_and_rest_is_clearance_bound(self):
        """The #215-review two-pad fixture: the 0.0113 mm pad-exit stub
        is absorbed (min segment improves to 0.0829 mm), and the
        segment that remains sub-width is structural: sliding the next
        run would ride the start pad's hull (clearance envelope)."""
        from shapely.geometry import box

        pads = [
            Obstacle(
                shape=box(3.13004, 3.37452, 3.33004, 3.57452),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
            Obstacle(
                shape=box(-2.37872, 2.67873, -2.27872, 2.77873),
                layers=frozenset({"F.Cu"}),
                net=None,
                kind="pad",
            ),
        ]
        res = route_engine(
            (-2.7, 2.813),
            (3.522, 3.315),
            pads,
            W,
            W,
            corner_mode="mitered45",
        )
        out = res.path
        lens = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(out, out[1:])]
        assert len(lens) == 7  # the pass removed the 0.0113 mm stub
        assert lens[0] == pytest.approx(0.08286, abs=1e-4)
        assert min(lens) == pytest.approx(lens[0])
        assert min(lens) > 0.05  # improved from 0.0113
        hulls = [_family_hull(o.shape, 0.2 + 0.01 + W / 2.0) for o in pads]
        assert _absorb_terminal_stubs(out, hulls, W) == out

    def test_removable_class_has_no_sub_width_segment(self):
        # The sweep-derived pad-exit fixture: before the pass the last
        # segment is 0.0875 mm; afterwards every segment is full width.
        res = route_engine(
            TestTerminalStubAbsorption.S,
            TestTerminalStubAbsorption.E,
            TestTerminalStubAbsorption()._obstacles(),
            W,
            W,
            corner_mode="mitered45",
        )
        for a, b in zip(res.path, res.path[1:]):
            assert math.hypot(b[0] - a[0], b[1] - a[1]) >= W - 1e-9


class TestExactEnvelopeLongObstacle:
    """Known limitation of the #359 terminal-envelope fix.

    For a long thin obstacle rotated off the 0/45/90 family,
    ``_family_hull`` keeps the rounded buffer; with the placement epsilon
    dropped at a terminal on the exact envelope, walking sampled chords
    can shave a few micrometres and the final audit rejects the route.
    The contract is loud failure, never silent copper: an engine return
    must be DRC-clean, a failure must carry its path.
    """

    def test_rotated_long_obstacle_is_clean_or_loud(self):
        from shapely import affinity
        from shapely.geometry import LineString

        for ang in (0, 10, 22.5, 30, 45):
            rad = math.radians(ang)
            ux, uy = math.cos(rad), math.sin(rad)
            nx, ny = -uy, ux
            length = 5.0
            shape = affinity.rotate(box(0, -0.1, length, 0.1), ang)
            obs = Obstacle(
                shape=shape,
                layers=frozenset({"F.Cu"}),
                net="N2",
                kind="keepout",
            )
            mid = (length / 2.0 * ux, length / 2.0 * uy)
            # Anchors on the exact clearance envelope (0.1 half-width +
            # 0.2 clearance), on the obstacle's normal through its middle.
            a = (mid[0] - 0.4 * nx, mid[1] - 0.4 * ny)
            b = (mid[0] + 0.4 * nx, mid[1] + 0.4 * ny)
            for start, end in ((a, b), (b, a)):
                try:
                    res = route_engine(start, end, [obs], W, 0.2, net="N1")
                except PnsFailure as exc:
                    assert exc.last_path is not None  # loud, inspectable
                    continue
                copper = LineString(res.path).buffer(W / 2.0, cap_style="round", quad_segs=512)
                assert float(copper.distance(shape)) >= 0.2 - 1e-9
