"""
PNS routing engine (replaces the grid A* path search).

Pipeline (plan §3.3): skeleton trace from ``build_initial_trace`` → walk
around fixed solids (per hull, CW/CCW, pick shorter, iterate until
collision-free) → shove movable tracks (chain propagation, depth cap) →
cleanup.  Pure Python + shapely.

``Obstacle.shape`` is already inflated by half the *obstacle's* own
width (``_segment_obstacle`` / ``_arc_obstacle``); the route's
half-width plus clearance is applied here when building walkaround hulls
(KiCad ``SEGMENT::Hull( clearance, trackWidth )`` semantics).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import math

from shapely.geometry import LineString, Point, Polygon
from shapely.strtree import STRtree

from kcaa.router.pns.direction45 import ArcSeg, CornerMode, Trace, build_initial_trace
from kcaa.router.pns.node import ObstacleNode
from kcaa.router.pns.shove import ShoveFailure, ShoveResult, TrackObstacle, shove_path
from kcaa.router.pns.walkaround import WalkFailure, walkaround_line
from kcaa.router.visibility_graph import build_visibility_graph
from kcaa.router.world_model import Obstacle
from kcaa.utils.cancellation import CancelToken, check_cancel

MAX_WALKAROUND_ITER = 64
MAX_SHOVE_DEPTH = 4

# Extra hull margin for the walkaround/shove placement stages.  A line
# that RIDES a round hull boundary cuts inside the true clearance
# envelope by the chord sagitta of the hull's arc sampling (default
# Shapely quad_segs=8 => up to ~6 um for the hull radii used here).
# The final DRC audit measures the true edge distance, so the placement
# stages work on ``clearance + CLEARANCE_EPS`` and the audit on
# ``clearance`` itself — the epsilon absorbs the sagitta instead of
# fine-sampling every hull (which starves the walking state machine).
CLEARANCE_EPS = 1e-2  # 10 um, > worst-case chord sagitta (~6 um)

# Walkaround trigger distance.  The audit measures the route COPPER
# (centerline buffered by half the track width) against obstacle edges,
# so the walkaround must start detouring when the copper -- not the raw
# centerline -- comes within ``clearance``.  A bend's round join sweeps
# the copper ``width/2`` past the centerline, so a corner whose
# centerline sits in ``(clearance, clearance + width/2)`` of an obstacle
# is a real DRC violation even though a centerline-only probe never
# sees it.  ``_walkaround_solids`` therefore probes at
# ``clearance + width/2`` and verifies the closest hit against the
# buffered line; the walkaround hull additionally carries
# CLEARANCE_EPS, so bounded lines keep strictly more than ``clearance``
# and never re-trigger.


class PnsFailure(RuntimeError):
    """Engine could not produce a valid path (walkaround stuck / shove
    incomplete) — the caller surfaces this as a RouteFailure with real
    cause.

    ``last_path`` optionally carries the polyline the walkaround was
    working on when it failed (non-empty for oscillation / stuck
    failures), ``last_hit`` a human description of the obstacle that
    triggered the last walkaround, and ``shoved_pairs`` the shove
    displacements successfully completed *before* the failure — the
    caller (router) dumps these so the failure state is inspectable in
    the viz pipeline.

    ``frames`` optionally carries the *process* leading to the failure:
    one entry per walkaround iteration / shove hit / promote round, each
    ``{"stage": str, "path": [...], "hit": str|None, "note": str}``.
    Router dumps each frame as its own viz stage (``fail-pns-000``,
    ``fail-pns-001``, ...) so the failure is rendered as a sequence,
    not a single snapshot.
    """

    def __init__(
        self,
        message: str,
        *,
        last_path: list[tuple[float, float]] | None = None,
        last_hit: str | None = None,
        shoved_pairs: list[tuple[TrackObstacle, TrackObstacle]] | None = None,
        frames: list[dict] | None = None,
    ):
        super().__init__(message)
        self.last_path = last_path
        self.last_hit = last_hit
        self.shoved_pairs = shoved_pairs if shoved_pairs is not None else []
        self.frames = frames if frames is not None else []


@dataclass
class EngineResult:
    """Route polyline plus the tracks that were shoved out of the way.

    ``trace`` is the untouched skeleton (with rounded-corner arcs) when
    neither walkaround nor shove modified the route — the caller then
    emits the skeleton's anchor points and arcs directly.  When the path
    had to detour, ``trace`` is None and ``path`` carries the walked
    polyline (KiCad linearizes arcs it detours around; see plan §3.3).
    """

    path: list[tuple[float, float]]
    shoved_tracks: list[TrackObstacle] = field(default_factory=list)
    arcs: list[ArcSeg] = field(default_factory=list)
    trace: Trace | None = None
    # (original, displaced) shove pairs — the pre-shove track (as it
    # exists in the PCB file) and the pushed replacement — so the write
    # path can persist the displacement.  Empty when nothing was pushed.
    moved_pairs: list[tuple[TrackObstacle, TrackObstacle]] = field(default_factory=list)
    # identity (``id()``) of the obstacle entries whose tracks were
    # displaced — the final audit exempts their original (now
    # copper-free) locations.  Needed by callers that re-audit the
    # polyline after their own post-engine adjustments.
    orig_obstacle_ids: set[int] = field(default_factory=set)


def _line_in_board(pts: Sequence[tuple[float, float]], board_limit: Polygon) -> bool:
    """True iff the whole polyline (centerline) lies inside ``board_limit``."""
    if not pts:
        return True
    return board_limit.covers(LineString(pts))


def route_engine(
    start: tuple[float, float],
    end: tuple[float, float],
    obstacles: Sequence[Obstacle],
    track_width: float,
    clearance: float,
    corner_mode: CornerMode | str = CornerMode.MITERED_45,
    max_shove_depth: float | None = None,
    extra_fixed: Sequence[Obstacle] = (),
    net: str | None = None,
    board_outline: Polygon | None = None,
    edge_clearance: float = 0.0,
    edge_pad_zones: Sequence[Polygon] = (),
    cancel: CancelToken | None = None,
) -> EngineResult:
    """Route ``start`` → ``end`` through the obstacle set with walkaround
    + shove, returning the final polyline and the pushed tracks.

    ``max_shove_depth=0`` runs the walkaround-only strategy (movable
    tracks are treated as fixed solids and never displaced).  ``None``
    (default) is the pre-existing behavior: shove with
    ``MAX_SHOVE_DEPTH`` as the chain cap.

    ``extra_fixed`` extends the fixed-solid set that *shoved* tracks must
    keep clear of, without making the route walk around it.  Two users:
    multi-leg routes hand over earlier-leg copper (same-net to the route —
    legal to touch — but foreign to every shoved track), and the router
    hands over the route's own net copper (pads incl. endpoint pads,
    tracks, vias), which a shoved foreign track must clear even though the
    route line may touch it.

    ``net`` is the route's net, used by the final DRC audit to exempt
    same-net copper (the route's own pads / earlier legs): same-net
    copper needs no gap.  ``None`` audits conservatively (no exemption).

    ``board_outline`` is the Edge.Cuts outer boundary polygon.  When
    given, every exploration (lane / walkaround / detour) is confined to
    it: a candidate polyline that leaves the outline is rejected instead
    of being emitted, and the final audit re-checks the route against it
    so a detour can never escape the board.  ``edge_clearance`` adds the
    board-edge copper rule to that confinement: the centerline is limited
    to the outline shrunk by ``track_width / 2 + edge_clearance`` so the
    track copper edge keeps the effective board-edge clearance.
    ``edge_pad_zones`` are optional endpoint-pad exemption polygons
    (already expanded by the edge clearance) unioned into the allowed
    region for edge-mounted pads that legitimately straddle the outline.

    Output contract: whatever leaves the engine is DRC-clean **or the
    route fails loudly** —

    * every polyline disturbed by walkaround/shove is re-snapped onto the
      0/45/90 family (KiCad's optimizer-pass analogue; the untouched
      skeleton keeps its fillet arcs), and
    * a final all-copper audit re-checks route + every displacement
      against the whole obstacle set at ``clearance``, raising
      :class:`PnsFailure` on the first violation instead of writing DRY
      errors.
    """
    trace = build_initial_trace(start, end, corner_mode)
    skeleton = trace.as_polyline(arc_pts=16)

    # Edge.Cuts constraint: the route COPPER must stay inside the outer
    # outline with the effective board-edge clearance, so the centerline is
    # confined to the outline shrunk by ``track_width / 2 + edge_clearance``
    # (mirrors ``_check_segments_in_board``).  Endpoint pad exemption zones
    # (expanded by the edge clearance) are unioned in so edge-mounted pads
    # remain routable.  A degenerate outline removes the constraint — the
    # tool-layer postcheck reports it before anything is written.
    if board_outline is not None and not board_outline.is_empty:
        inset = track_width / 2.0 + max(0.0, float(edge_clearance))
        board_limit = board_outline.buffer(-inset)
        if board_limit is None or board_limit.is_empty:
            board_limit = None
        for zone in edge_pad_zones:
            if zone is None or zone.is_empty:
                continue
            board_limit = zone if board_limit is None else board_limit.union(zone)
    else:
        board_limit = None

    # Movable: simple rect tracks shovable at their endpoints' disposal.
    # Everything else (vias, pads, keepouts, arcs) is fixed.
    # Prefer the exact segment endpoints recorded by the world model —
    # reverse-deriving the centerline from the buffered rect flips the
    # axis for tracks shorter than their width (0.2 mm tap-in segment
    # inside a 0.5 mm pad entry).  Tracks with no metadata fall back to
    # the rect-geometry derivation.  Sub-width tracks are left fixed:
    # shoving a track shorter than it is wide has no well-defined
    # displacement direction, so treat it as a solid.
    movable: list[TrackObstacle] = []
    movable_shapes: list[Obstacle] = []
    for obs in obstacles:
        if obs.kind != "track":
            continue
        if obs.track_centerline is not None and obs.track_width is not None:
            centerline = list(obs.track_centerline)
            width_obs = obs.track_width
        else:
            centerline = _track_centerline(obs.shape)
            if centerline is None:
                continue
            width_obs = _track_width(obs.shape)
        seg_len = math.hypot(
            centerline[1][0] - centerline[0][0], centerline[1][1] - centerline[0][1]
        )
        if seg_len <= width_obs:
            continue  # degenerate short tap-in: fixed solid, not shovable
        track = TrackObstacle(
            points=tuple(centerline),
            width=width_obs,
            net=obs.net,
            layer=sorted(obs.layers)[0] if obs.layers else None,
        )
        movable.append(track)
        movable_shapes.append(obs)

    shove_enabled = max_shove_depth != 0
    # Placement stages work on clearance + CLEARANCE_EPS so the final
    # geometry is *strictly* clear; the audit below re-checks against the
    # true clearance.  The walkaround applies the epsilon to its hull
    # margin itself and triggers on the copper-true clearance (see
    # ``_walkaround_solids``); the shove stage below keeps using
    # ``place_clearance``.
    place_clearance = clearance + CLEARANCE_EPS
    # Tracks that the shove cannot move are promoted to fixed solids and
    # the pass is retried — KiCad's semantics: shove what can be shoved,
    # walk around the rest.  Every promotion pins at least one track, so
    # the loop terminates (a track whose endpoint sits on its pad, e.g.
    # the first p7→J1/12 segment at U11/p7, has no legal displacement).
    promoted: set[int] = set()
    out_path: list[tuple[float, float]] | None = None
    pushed: list[TrackObstacle] = []
    moved_pairs: list[tuple[TrackObstacle, TrackObstacle]] = []
    movable_active: list[TrackObstacle] = []

    # Originals displaced from the file (their obstacle entries are
    # gone).  Geometric match against the shoved LINEs, not identity:
    # the merged chain object differs from the movable segments it was
    # built from.  Used after every pass to map displaced chains back to
    # their file segments (audit exemption) and to the movable track
    # being promoted when a displacement cannot be 45-snapped.
    def _chain_contains(chain: TrackObstacle, seg: TrackObstacle) -> bool:
        """True when ``seg`` is one segment (consecutive point pair) of
        ``chain`` — the write path matches file segments against the
        shoved LINE geometrically, since the merged chain object is not
        identity-equal to the movable segments it was built from."""
        if chain.net is not None and seg.net is not None and chain.net != seg.net:
            return False
        pts = chain.points
        for a, b in zip(pts, pts[1:]):
            if (
                abs(a[0] - seg.start[0]) <= 1e-6
                and abs(a[1] - seg.start[1]) <= 1e-6
                and abs(b[0] - seg.end[0]) <= 1e-6
                and abs(b[1] - seg.end[1]) <= 1e-6
            ) or (
                abs(a[0] - seg.end[0]) <= 1e-6
                and abs(a[1] - seg.end[1]) <= 1e-6
                and abs(b[0] - seg.start[0]) <= 1e-6
                and abs(b[1] - seg.start[1]) <= 1e-6
            ):
                return True
        return False

    # Failure-process trace: one frame per walkaround iteration / shove
    # hit / promote round so the failure dumps (and renders) as a
    # sequence, with the hit track's fixed endpoints marked.
    frames: list[dict] = []
    while True:
        check_cancel(cancel, "shove-round")
        movable_active = [t for i, t in enumerate(movable) if i not in promoted]
        movable_shapes_active = [s for i, s in enumerate(movable_shapes) if i not in promoted]
        # Movable tracks are shove candidates only when shoving is
        # enabled (``max_shove_depth != 0``); the walkaround-only
        # strategy treats every track as a fixed solid and routes around
        # it — DRC-clean, but the track is never displaced.
        # Build the walk set by identity: obstacles and movable_shapes hold
        # the same objects, so id-membership is exact and avoids O(n*m)
        # dataclass/shape equality on boards with many tracks.
        movable_shape_ids = {id(s) for s in movable_shapes_active}
        walk_obstacles = (
            obstacles
            if not shove_enabled
            else [o for o in obstacles if id(o) not in movable_shape_ids]
        )
        if promoted:
            frames.append(
                {
                    "stage": f"promote-round-{len(frames):02d}",
                    "path": list(out_path if out_path is not None else skeleton),
                    "hit": f"pinned {len(promoted)} movable track segment(s) as fixed",
                    "note": f"promoted segments: {sorted(promoted)}",
                    # The walk set this round: movable tracks (not yet
                    # promoted) are excluded, everything else is solid.
                    "obstacles": list(walk_obstacles),
                }
            )
        node = ObstacleNode(walk_obstacles)
        check_cancel(cancel, "walkaround")
        walked: list[tuple[float, float]] | None = None
        walk_err: PnsFailure | None = None
        # Lane-first: when the direct line itself is genuinely blocked
        # (its copper would violate clearance — the same test walkaround
        # uses before detouring), prefer the shortest fully-clear
        # straight lane offset from it over per-obstacle walkaround,
        # which snakes through the row.  A boundary-clean direct line
        # (copper exactly at clearance) is not blocked — it stays the
        # clean direct line, so lane search must not replace it with an
        # offset stub pair.
        nearest_hit = node.nearest([start, end], dfence=clearance + track_width / 2.0)
        direct_blocked = nearest_hit is not None and (
            LineString([start, end])
            .buffer(track_width / 2.0, cap_style="round")
            .distance(nearest_hit.obstacle.shape)
            < clearance - 1e-9
        )
        lane = (
            _try_parallel_lane(start, end, node, track_width, clearance, cancel=cancel)
            if direct_blocked
            else None
        )
        if lane is not None and board_limit is not None and not _line_in_board(lane, board_limit):
            lane = None  # a lane leaving the board outline is not a route
        if lane is not None:
            walked = lane
        else:
            try:
                walked = _walkaround_solids(
                    skeleton, node, track_width, clearance, frames=frames, cancel=cancel
                )
                if (
                    walked is not None
                    and board_limit is not None
                    and not _line_in_board(walked, board_limit)
                ):
                    # The walked line escapes the board outline — not a
                    # viable route; let the shove-first fallback see the
                    # failure state and fail loudly instead of emitting
                    # copper that the file audit would reject.
                    walk_err = PnsFailure(
                        "walkaround left the Edge.Cuts outline",
                        last_path=list(walked),
                        frames=frames,
                    )
                    walked = None
            except PnsFailure as exc:
                walk_err = exc
                walked = None
            # Optimization 0 — visibility-graph detour.  Lane probes a
            # straight parallel offset and walkaround hugs single
            # obstacle hulls; when the blockage is a *cluster* (the J1
            # THT pad column fused with a bundle of parallel tracks)
            # both single-context searches fail — the free lane runs
            # around the whole cluster, never beside its surface.  The
            # visibility graph over every obstacle (movable tracks
            # included — a genuine last resort before shove) finds the
            # global family-only detour; the shove stage below then has
            # nothing left to push, exactly like the proven A* result.
            if walked is None:
                walked = _visibility_detour(
                    start,
                    end,
                    ObstacleNode(list(obstacles)),
                    track_width,
                    clearance,
                    frames=frames,
                    board_limit=board_limit,
                    cancel=cancel,
                )

        # Optimization 1 — shove-first fallback.  KiCad's SHOVE
        # semantics: when walkaround cannot find a detour, do not give
        # up — let the line run straight and *push* the movable tracks
        # that block it (chain propagation, each pushed track kept clear
        # of fixed solids).  After the push, the current line may still
        # cross fixed copper, so walkaround is retried.  Honest limits:
        #   * the retry starts from the failure state
        #     (``walk_err.last_path`` — the oscillation's last line, not
        #     the plain skeleton), so it is a genuinely different
        #     initial condition, and
        #   * a pure fixed-solid lockup cannot be opened by shove —
        #     fixed solids are never displaced — but the attempt is made
        #     explicitly and BOTH stages' intermediate state is carried
        #     to the caller for the viz dump.  A space competition in
        #     which movable tracks are part of the blockage is resolved
        #     here.
        shove_done = False
        if walked is None and movable_active and shove_enabled:
            shove_done = True
            seed = list(walk_err.last_path) if walk_err.last_path else list(skeleton)
            try:
                first: ShoveResult = shove_path(
                    seed,
                    movable_active,
                    width=track_width,
                    clearance=place_clearance,
                    max_depth=MAX_SHOVE_DEPTH if max_shove_depth is None else max_shove_depth,
                    fixed_obstacles=[
                        *walk_obstacles,
                        *extra_fixed,
                        _route_centerline_obstacle(seed, track_width, net),
                    ],
                    cancel=cancel,
                )
                # shove_path never moves the caller's path: the current
                # line is still the seed polyline.  It may now cross
                # fixed solids; clear those — the retry starts from the
                # *failed* line (not the skeleton), so when movable
                # tracks were part of the lockup, the pushed state can
                # converge where the first pass did not.
                walked = _walkaround_solids(
                    seed, node, track_width, clearance, frames=frames, cancel=cancel
                )
                if (
                    walked is not None
                    and board_limit is not None
                    and not _line_in_board(walked, board_limit)
                ):
                    raise PnsFailure(
                        "walkaround left the Edge.Cuts outline after shove",
                        last_path=list(walked),
                        frames=frames,
                    )
                out_path = walked
                pushed = first.pushed
                moved_pairs = first.moved_pairs
            except ShoveFailure as exc:
                # A track the shove cannot move (pad-pinned endpoint,
                # fixed-solid block) is promoted to fixed and the pass
                # retries around it; without a hit there is nothing to
                # promote, so surface the merged failure.
                if exc.hit is not None:
                    hit_desc = (
                        f"track {exc.hit.start} -> {exc.hit.end}"
                        if hasattr(exc.hit, "start") and hasattr(exc.hit, "end")
                        else f"track obstacle ({exc.hit.net or ''})"
                    )
                    frames.append(
                        {
                            "stage": f"shove-hit-{len(frames):02d}",
                            "path": list(exc.cur_line or seed),
                            "hit": hit_desc,
                            "note": f"shove could not move track: {exc}",
                            "pinned": _pinned_endpoints(exc.hit, walk_obstacles),
                            "obstacles": list(walk_obstacles),
                        }
                    )
                if exc.hit is not None and _promote_track_group(exc.hit, movable, promoted):
                    continue
                raise PnsFailure(
                    f"walkaround failed ({walk_err}); shove-first also failed: {exc}",
                    last_path=walk_err.last_path,
                    last_hit=walk_err.last_hit,
                    shoved_pairs=exc.moved_pairs,
                    frames=frames,
                ) from walk_err
            except PnsFailure as exc:
                raise PnsFailure(
                    f"walkaround failed ({walk_err}); shove-first pushed "
                    f"{len(first.moved_pairs)} track(s) but the route still "
                    f"cannot clear fixed solids: {exc}",
                    last_path=walk_err.last_path,
                    last_hit=walk_err.last_hit,
                    shoved_pairs=list(first.moved_pairs),
                    frames=frames,
                ) from exc
        elif walked is None:
            # No movable tracks (or shove disabled): propagate the
            # original walkaround failure with its state attached.
            raise walk_err from None

        if movable_active and shove_enabled and not shove_done:
            # Shoved tracks must also stay clear of every FIXED solid
            # (pads, vias, keepouts, openings, non-shovable tracks): the
            # shove stage only gauges other movable tracks, so without
            # this a displaced track can be landed on top of a pad.
            # ``walk_obstacles`` is exactly the fixed set here;
            # ``extra_fixed`` adds the route's own earlier-leg copper
            # (foreign to every shoved track), and the route centerline
            # is added as copper too — a pushed track must hold DRC
            # clearance from the route itself, or the final audit
            # rejects the whole route (P1-2).
            fixed = [
                *walk_obstacles,
                *extra_fixed,
                _route_centerline_obstacle(walked, track_width, net),
            ]
            try:
                shoved: ShoveResult = shove_path(
                    walked,
                    movable_active,
                    width=track_width,
                    clearance=place_clearance,
                    max_depth=MAX_SHOVE_DEPTH if max_shove_depth is None else max_shove_depth,
                    fixed_obstacles=fixed,
                    cancel=cancel,
                )
            except ShoveFailure as exc:
                # Same promotion path as the fallback: a pad-pinned
                # track (or one that cannot clear fixed copper) becomes
                # a fixed solid and the pass retries around it.
                if exc.hit is not None:
                    hit_desc = (
                        f"track {exc.hit.start} -> {exc.hit.end}"
                        if hasattr(exc.hit, "start") and hasattr(exc.hit, "end")
                        else f"track obstacle ({exc.hit.net or ''})"
                    )
                    frames.append(
                        {
                            "stage": f"shove-hit-{len(frames):02d}",
                            "path": list(exc.cur_line or walked),
                            "hit": hit_desc,
                            "note": f"main shove could not move track: {exc}",
                            "pinned": _pinned_endpoints(exc.hit, walk_obstacles),
                            "obstacles": list(walk_obstacles),
                        }
                    )
                if exc.hit is not None and _promote_track_group(exc.hit, movable, promoted):
                    continue
                # The caller (auto_route_pair) only knows PnsFailure; a
                # raw ShoveFailure would bubble past router and tool
                # into FastMCP's "success: true + text error" wrapper.
                # Carry the partial shove state so the failure dump
                # shows what had already been displaced.
                raise PnsFailure(
                    f"shove failed: {exc}",
                    last_path=list(walked),
                    last_hit=exc.hit.net if exc.hit is not None and exc.hit.net else None,
                    shoved_pairs=exc.moved_pairs,
                    frames=frames,
                ) from exc
            out_path = shoved.path
            pushed = shoved.pushed
            moved_pairs = shoved.moved_pairs
        else:
            out_path = walked
            pushed = []
            moved_pairs = []

        # ------------------------------------------------------------------
        # KiCad optimizer analogue: re-snap disturbed polylines onto the
        # 0/45/90 family.  The skeleton is born on the family (with
        # optional fillet arcs); a line disturbed by walkaround/shove
        # rides obstacle hulls and picks up arbitrary-angle chords.  Each
        # snapped line keeps the DRC margin to the world it is given
        # (exact-margin boundary riding allowed, same as the walkaround
        # placement); a Manhattan corner that would not fit falls back to
        # the original segment, so snapping never creates a violation by
        # itself.  Skeleton-surviving legs (``out_path == skeleton``)
        # keep their arcs (see below).
        # ------------------------------------------------------------------
        if moved_pairs:
            disp_pts: list[list[tuple[float, float]]] = [
                list(disp.points) for _orig, disp in moved_pairs
            ]
            stay_movable = [
                t for t in movable if not any(_chain_contains(orig, t) for orig, _ in moved_pairs)
            ]
            # Displaced tracks snap FIRST (world: fixed solids + route +
            # other movables + other displacements, already-snapped
            # positions for the ones processed earlier); the route snaps
            # LAST.
            for i, (_orig, disp) in enumerate(moved_pairs):
                check_cancel(cancel, "shove-round")
                wk = disp.width
                hulls: list[Polygon] = [
                    _family_hull(o.shape, place_clearance + wk / 2.0)
                    for o in [*walk_obstacles, *extra_fixed]
                    if o.shape is not None and not o.shape.is_empty
                ]
                hulls.append(
                    LineString(out_path).buffer(
                        track_width / 2.0 + place_clearance + wk / 2.0,
                        cap_style="round",
                    )
                )
                for t in stay_movable:
                    hulls.append(
                        _family_hull(
                            LineString(t.points),
                            t.width / 2.0 + place_clearance + wk / 2.0,
                        )
                    )
                for j, (_oj, dj) in enumerate(moved_pairs):
                    if j == i:
                        continue
                    hulls.append(
                        _family_hull(
                            LineString(disp_pts[j]),
                            dj.width / 2.0 + place_clearance + wk / 2.0,
                        )
                    )
                disp_pts[i] = _snap45_line(disp_pts[i], hulls)

            # Family contract on displaced tracks: snap45 keeps an
            # unsnappable chord verbatim (fallback), and — unlike the
            # route polyline below — a displaced track previously went
            # straight to the file, so arbitrary-angle segments could
            # leak out.  Run the same coalesce+merge pipeline the route
            # gets; a merged candidate is DRC-audited (a violation keeps
            # the snapped line, same as the route side).
            #
            # When a displaced track still carries a non-family segment
            # after both passes there is no DRC-clean family solution
            # for it, and the mitered45 contract forbids writing it.
            # The track is PROMOTED to a fixed solid and the pass retries
            # around it (KiCad's shove-failure semantics) — the route
            # then walks around the track instead of riding it, which is
            # legal, family-clean, and DRC-audited.  This beats both
            # keeping the walked route (which was computed on a world
            # WITHOUT the movable track, so it can cross the very copper
            # it was supposed to avoid) and failing the whole leg for
            # geometry that genuinely has a low-cost detour.  Only when
            # every movable track has already been promoted does the
            # shove-failure path raise (nothing left to retry with).
            gate_failed: int | None = None
            for i, (_orig, disp) in enumerate(moved_pairs):
                check_cancel(cancel, "shove-round")
                snapped = list(disp_pts[i])
                merged = _coalesce_stub_pairs(snapped)
                merged = _merge_family_chain(merged)
                if merged != snapped:
                    merged_pairs = [
                        (
                            o,
                            TrackObstacle(
                                points=tuple(merged if j == i else disp_pts[j]),
                                width=d.width,
                                net=d.net,
                                layer=d.layer,
                            ),
                        )
                        for j, (o, d) in enumerate(moved_pairs)
                    ]
                    try:
                        _audit_final_copper(
                            out_path=out_path,
                            width=track_width,
                            net=net,
                            obstacles=obstacles,
                            extra_fixed=extra_fixed,
                            moved_pairs=merged_pairs,
                            orig_obstacle_ids={
                                id(movable_shapes_active[k])
                                for k, track in enumerate(movable_active)
                                if any(_chain_contains(orig2, track) for orig2, _ in moved_pairs)
                            },
                            clearance=clearance,
                            cancel=cancel,
                        )
                        disp_pts[i] = merged
                    except PnsFailure:
                        pass  # merged line would violate DRC: keep snapped
                if not _line_is_family(disp_pts[i]):
                    gate_failed = i
                    break
            if gate_failed is not None:
                hit_chain = moved_pairs[gate_failed][0]
                if _promote_track_group(hit_chain, movable, promoted):
                    frames.append(
                        {
                            "stage": f"family-promote-{len(frames):02d}",
                            "path": list(disp_pts[gate_failed]),
                            "hit": (
                                f"track {hit_chain.start} -> {hit_chain.end}"
                                if hasattr(hit_chain, "start") and hasattr(hit_chain, "end")
                                else f"track obstacle ({hit_chain.net or ''})"
                            ),
                            "note": (
                                f"shoved track {hit_chain.net} snapped off the "
                                "0/45/90 family; promoting it and retrying "
                                "around it"
                            ),
                            "obstacles": [*walk_obstacles, *extra_fixed],
                        }
                    )
                    continue
                raise PnsFailure(
                    f"shoved track {hit_chain.net} snapped off the 0/45/90 "
                    "family (a segment cannot be placed at a family angle; "
                    "widen the gap)",
                    last_path=list(disp_pts[gate_failed]),
                    frames=frames,
                )
            moved_pairs = [
                (
                    orig,
                    TrackObstacle(
                        points=tuple(disp_pts[i]),
                        width=disp.width,
                        net=disp.net,
                        layer=disp.layer,
                    ),
                )
                for i, (orig, disp) in enumerate(moved_pairs)
            ]
            pushed = [disp for _orig, disp in moved_pairs]
        break

    # Originals displaced are exempt from the audit (their file entries
    # are replaced by the pushed lines).  Geometric match against the
    # shoved LINEs: the merged chain object differs from the movable
    # segments it was built from, so match by segment coordinates, not
    # identity.
    orig_obstacle_ids: set[int] = set()
    for i, track in enumerate(movable_active):
        if any(_chain_contains(orig, track) for orig, _ in moved_pairs):
            orig_obstacle_ids.add(id(movable_shapes_active[i]))

    if out_path != skeleton:
        route_hulls = family_hulls(obstacles, clearance, track_width, moved_pairs, cancel=cancel)
        out_path = _snap45_line(out_path, route_hulls)

    # Coalesce the walkaround's stub pairs.  When a polyline passes
    # within a hair of a family hull corner, the graph traversal emits a
    # pair of ~0.04 mm segments (e.g. a 45° hull-edge sliver plus the
    # axial return onto the original line) whose combined direction is
    # halfway between two family slots.  merge_family_chain can't touch
    # them (not collinear) and snap45 can't realign the pair into one
    # family run — they would survive to the output as a visible zigzag.
    # Absorb each pair into the long family legs flanking it; the merged
    # point lies on both flanking lines so the restart stays on the
    # family.  The final copper audit below is the DRC gate — a merged
    # candidate that violates net clearance keeps the original path.
    if out_path != skeleton:
        merged = _coalesce_stub_pairs(out_path)
        merged = _merge_family_chain(merged)
        if merged != out_path:
            try:
                _audit_final_copper(
                    out_path=merged,
                    width=track_width,
                    net=net,
                    obstacles=obstacles,
                    extra_fixed=extra_fixed,
                    moved_pairs=moved_pairs,
                    orig_obstacle_ids=orig_obstacle_ids,
                    clearance=clearance,
                    cancel=cancel,
                )
                out_path = merged
            except PnsFailure:
                pass  # merged line would violate DRC: keep walked path

        # Corner shouldering: a 45-family route must not carry 90-degree
        # turns.  The walkaround (flat hull-edge entry) and the parallel
        # lane (perpendicular stubs) both leave family segments meeting
        # at 90 degrees, which every direction-only guard above accepts.
        # Shoulder them after stub coalescing (so the passes do not fight
        # over the same vertices); a candidate is kept only when it is
        # family-clean, introduces no sub-width segment and passes the
        # copper audit.  Manhattan corner modes are excluded: 90 degrees
        # is the intended output there.  The pass tries more than one
        # shoulder offset per corner (see ``_shoulder_family_corners``),
        # so a short leg does not silently leave the corner in place.
        if corner_mode in (CornerMode.MITERED_45, CornerMode.ROUNDED_45):
            shouldered = _shoulder_family_corners(
                out_path, route_hulls, track_width, board_limit=board_limit
            )
            if shouldered != out_path:
                try:
                    _audit_final_copper(
                        out_path=shouldered,
                        width=track_width,
                        net=net,
                        obstacles=obstacles,
                        extra_fixed=extra_fixed,
                        moved_pairs=moved_pairs,
                        orig_obstacle_ids=orig_obstacle_ids,
                        clearance=clearance,
                        cancel=cancel,
                    )
                    out_path = shouldered
                except PnsFailure:
                    pass  # shoulder would violate DRC: keep walked path

            # Sliding-run merge (#217): two parallel-but-offset 45-degree
            # legs joined by an axis run become one diagonal plus the
            # translated run — identical length, one fewer vertex.  Run
            # last (the corner cut above can create exactly this shape)
            # and gate every candidate on the same copper audit the
            # caller applies, so a merge can never trade segments for a
            # DRC error.

            def _audit_candidate(cand: list[tuple[float, float]]) -> bool:
                try:
                    _audit_final_copper(
                        out_path=cand,
                        width=track_width,
                        net=net,
                        obstacles=obstacles,
                        extra_fixed=extra_fixed,
                        moved_pairs=moved_pairs,
                        orig_obstacle_ids=orig_obstacle_ids,
                        clearance=clearance,
                        cancel=cancel,
                    )
                except PnsFailure:
                    return False
                return True

            # Same-net copper imposes no spacing rule (the audit exempts
            # it as well), so only obstacles that demand a gap bound a
            # rewritten segment.  The walkaround/shoulder stages keep the
            # net-inclusive ``route_hulls``; this narrower set gates the
            # straight-run rewrites only.
            clearance_hulls = route_hulls
            if net is not None:
                clearance_hulls = family_hulls(
                    [o for o in obstacles if o.net != net],
                    clearance,
                    track_width,
                    moved_pairs,
                    cancel=cancel,
                )

            merged_diag = merge_parallel_diagonals(
                out_path,
                clearance_hulls,
                track_width,
                board_limit=board_limit,
                audit=_audit_candidate,
                cancel=cancel,
            )
            if merged_diag != out_path:
                out_path = merged_diag

            # Terminal stub absorption (#216): a sub-width first/last
            # segment is a residual connector between the pinned anchor
            # and the nearest legal family run.  Slide that run onto the
            # anchor's line when every gate — including the same copper
            # audit — accepts; otherwise the stub is structural and stays.
            absorbed = _absorb_terminal_stubs(
                out_path,
                clearance_hulls,
                track_width,
                board_limit=board_limit,
                audit=_audit_candidate,
                cancel=cancel,
            )
            if absorbed != out_path:
                out_path = absorbed

    # Final all-copper DRC audit: the route and every displacement must
    # keep ``clearance`` from every foreign-net copper item of the final
    # state (fixed solids, unmoved tracks, other displacements, same-net
    # excepted).  Any violation means the engine would write a DRC error
    # — fail loudly instead.
    _audit_final_copper(
        out_path=out_path,
        width=track_width,
        net=net,
        obstacles=obstacles,
        extra_fixed=extra_fixed,
        moved_pairs=moved_pairs,
        orig_obstacle_ids=orig_obstacle_ids,
        clearance=clearance,
        cancel=cancel,
    )

    # Edge.Cuts containment: a route that escaped the outline would be
    # caught by the tool-layer audit after the fact; fail here with the
    # proper "no path" semantics so the caller never sees a route that
    # exits the board.
    if board_limit is not None and not _line_in_board(out_path, board_limit):
        raise PnsFailure(
            f"route left the Edge.Cuts outline (centerline not fully inside "
            f"board shrunk by {track_width / 2.0 + max(0.0, float(edge_clearance)):.4f} mm"
            f": track half-width {track_width / 2.0:.4f} mm plus edge clearance "
            f"{max(0.0, float(edge_clearance)):.4f} mm)",
            last_path=list(out_path),
            frames=frames,
        )

    # Rounded skeleton arcs survive only when walkaround left the path
    # untouched (a detour linearizes the arc it goes around).
    arcs: list[ArcSeg] = []
    kept_trace: Trace | None = None
    if out_path == skeleton and not pushed:
        arcs = [a for a in trace.arcs if a is not None]
        kept_trace = trace
    return EngineResult(
        path=out_path,
        shoved_tracks=pushed,
        arcs=arcs,
        trace=kept_trace,
        moved_pairs=moved_pairs,
        orig_obstacle_ids=orig_obstacle_ids,
    )


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _route_centerline_obstacle(
    pts: Sequence[tuple[float, float]],
    width: float,
    net: str | None,
) -> Obstacle:
    """The current route polyline as a fixed copper obstacle.

    Shoved tracks must keep DRC clearance from the *route* itself, not
    only from pads/vias/keepouts: ``shove_path`` pushes tracks around
    the route hull but its acceptance tolerance (10 um deep-penetration
    slack) lets a pushed track ride tens of um into the route's
    clearance envelope, and the final audit then rejects the whole
    route for a gap the old grid-A* engine never created.  Feeding the
    route centerline (buffered by half its width, per ``Obstacle.shape``
    convention) into the fixed set makes ``_shove_clear_of_fixed`` walk
    each pushed track clear of the route with the exact DRC margin —
    the audit then passes on boards the push can actually clear.

    Caps are SQUARE, not round: the walkaround that displaces a track
    around this hull emits straight legs when the cap edges are
    straight, and a square cap covers the round cap it replaces (the
    semicircle is inscribed), so no pushed track gains clearance by the
    swap — the audit's round-cap copper still governs.  A round cap
    would sample the arc into dense micro-segments that snap45 cannot
    put back on the 0/45/90 family (P1-1 gate would fail the shove even
    though the push itself is legal).
    """

    return Obstacle(
        shape=LineString(pts).buffer(width / 2.0, cap_style="square"),
        layers=frozenset(),
        net=net,
        kind="track",
    )


def _line_is_family(
    pts: Sequence[tuple[float, float]],
    tol: float = 1e-6,
) -> bool:
    """True when every segment of ``pts`` lies on a 0/45/90/135 slot.

    The mitered45 output contract: every copper segment the engine emits
    must run at 0, 45, 90 or 135 degrees.  Used to verify displaced
    tracks after snapping — ``_snap45_line`` keeps an unsnappable chord
    verbatim (see its docstring), and a displaced track would otherwise
    reach the file as arbitrary-angle copper with no audit gate.  A line
    with fewer than two points has no segments, so it cannot violate the
    family (trivially true).
    """
    it = iter(pts)
    try:
        x1, y1 = next(it)
    except StopIteration:
        return True
    for x2, y2 in it:
        dx = x2 - x1
        dy = y2 - y1
        if abs(dx) > tol and abs(dy) > tol and abs(abs(dx) - abs(dy)) > tol:
            return False
        x1, y1 = x2, y2
    return True


def _snap45_line(
    pts: Sequence[tuple[float, float]],
    hulls: Sequence[Polygon],
) -> list[tuple[float, float]]:
    """Replace every non-family segment with a 45-family short-leg corner.

    The candidate is the *shortest* 45-family hook between the two
    points: one long leg on the axis (0/90) plus a 45-degree short leg.
    Because every step stays in the family and the turn angle is exactly
    45 degrees, an L-shaped (90-degree) corner can never be produced —
    slots between family directions force the intermediate 45-degree
    segment, which is precisely the miter shoulder KiCad's optimizer
    emits.  No explicit miter/radius parameter is needed: the shoulder
    length falls out of the geometry.

    The candidate is accepted only when both legs stay clear of every
    hull, and when the entry turn (previous segment -> first leg) and
    the exit turn (second leg -> following segment) are each <= 45
    degrees — direction-continuity, no re-entry angles (DRC min-angle
    class).  When no candidate fits, the original segment is kept —
    snapping must never create a DRC violation by itself (the final
    audit is the gate).  Fallback geometry that follows a hull may keep
    larger turns: that is the cost of the walkaround, not a snapping
    choice.  Corner smoothing (fillet arcs) is deliberately out of scope
    until the polyline scheme is stable.

    Clear means: no *interior* entry into a hull (``touches``-only
    boundary riding is the walkaround's exact-margin placement and is
    legal).  First/last points are pinned, so a snapped displacement
    keeps the physical track connected.
    """

    def _turn_le_45(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> bool:
        """True when the smallest angle at ``b`` from ``a`` to ``c`` is
        <= 45 degrees (zero-length legs count as no turn)."""
        v1x, v1y = b[0] - a[0], b[1] - a[1]
        v2x, v2y = c[0] - b[0], c[1] - b[1]
        l1 = math.hypot(v1x, v1y)
        l2 = math.hypot(v2x, v2y)
        if l1 < 1e-12 or l2 < 1e-12:
            return True
        dot = v1x * v2x + v1y * v2y
        # cos(45 deg) = sqrt(0.5); tolerance absorbs float noise at the
        # boundary without admitting > 45-degree turns.
        return dot >= (math.sqrt(0.5) - 1e-9) * l1 * l2

    def _seg_clear(p1: tuple[float, float], p2: tuple[float, float]) -> bool:
        line = LineString([p1, p2])
        return not any(line.intersects(h) and not line.touches(h) for h in hulls)

    out: list[tuple[float, float]] = [pts[0]]
    for i in range(1, len(pts)):
        x1, y1 = out[-1]
        x2, y2 = pts[i]
        dx, dy = x2 - x1, y2 - y1
        if abs(dx) < 1e-9 or abs(dy) < 1e-9 or abs(abs(dx) - abs(dy)) < 1e-9:
            out.append((x2, y2))
            continue
        # Shortest 45-family hook: long axis leg then 45-degree leg.
        # Unique for a non-family segment — the mirror walk overshoots
        # the target, so no other candidate exists.
        if abs(dx) > abs(dy):
            mid = (x2 - math.copysign(abs(dy), dx), y1)
        else:
            mid = (x1, y2 - math.copysign(abs(dx), dy))
        chosen: tuple[float, float] | None = None
        if _seg_clear(out[-1], mid) and _seg_clear(mid, (x2, y2)):
            # Direction-continuity: no >45-degree turn into or out of
            # the hook (the hook's own axis->45 turn is exactly 45).
            if len(out) < 2 or _turn_le_45(out[-2], out[-1], mid):
                if i + 1 >= len(pts) or _turn_le_45(mid, (x2, y2), pts[i + 1]):
                    chosen = mid
        if chosen is not None:
            out.append(chosen)
        out.append((x2, y2))
    deduped: list[tuple[float, float]] = [out[0]]
    for p in out[1:]:
        if abs(p[0] - deduped[-1][0]) > 1e-9 or abs(p[1] - deduped[-1][1]) > 1e-9:
            deduped.append(p)
    if len(deduped) < 2:
        return [pts[0], pts[-1]]
    return _merge_family_chain(deduped)


def _coalesce_stub_pairs(
    pts: Sequence[tuple[float, float]],
    max_stub: float = 0.12,
) -> list[tuple[float, float]]:
    """Absorb a walkaround stub pair into the long legs flanking it.

    When a polyline passes within a hair of a family hull corner, the
    graph traversal emits a pair of very short segments — one 45-degree
    hull-edge sliver plus the axial/diagonal return onto the original
    line (e.g. ``116.78,79.8083 -> 116.8093,79.779 -> 116.8093,79.7376``,
    both ~0.041 mm).  Their combined direction is halfway between two
    family slots, so ``_merge_family_chain`` keeps them (not collinear)
    and ``_snap45_line`` cannot realign the pair into one family run —
    they would survive to the output as a visible zigzag.

    The pair (a -> b -> c) is absorbed into its neighbors: extend the
    long leg *before* ``a`` and the long leg *after* ``c`` until the
    two extension lines meet at ``p``; replacing [a, b, c] with [p]
    merges both micro-segments into one diagonal whose endpoints lie on
    the two flanking family lines (no off-family direction introduced).
    When the pair is not flanked by two long family legs the pair is
    kept — coalescing must never rewrite a legitimate short feature.

    The candidate is later DRC-audited; if the merged line violates net
    clearance the caller keeps the original path, so this pass is
    strictly an improvement (fewer segments) or a no-op.
    """
    if len(pts) < 4:
        return list(pts)

    def _slot(p: tuple[float, float], q: tuple[float, float]) -> int | None:
        dx = q[0] - p[0]
        dy = q[1] - p[1]
        if abs(dx) < 1e-9 and abs(dy) < 1e-9:
            return None
        if abs(dx) < 1e-9:
            return 0  # V
        if abs(dy) < 1e-9:
            return 1  # H
        if abs(abs(dx) - abs(dy)) < 1e-6:
            return 2 if dx * dy > 0 else 3  # D+ / D-
        return None

    out = list(pts)
    i = 1
    while i < len(out) - 2:
        a = out[i - 1]
        b = out[i]
        c = out[i + 1]
        d_ab = math.hypot(b[0] - a[0], b[1] - a[1])
        d_bc = math.hypot(c[0] - b[0], c[1] - b[1])
        if d_ab >= max_stub or d_bc >= max_stub:
            i += 1
            continue
        if i < 2 or i + 2 >= len(out):
            i += 1
            continue  # needs a sane long leg before a and after c
        prev = out[i - 2]
        nxt = out[i + 2]
        leg1 = (a[0] - prev[0], a[1] - prev[1])
        leg2 = (nxt[0] - c[0], nxt[1] - c[1])
        if _slot(prev, a) is None or _slot(c, nxt) is None:
            i += 1
            continue  # flanking legs must stay on the family
        # Extend leg1 (prev -> a) beyond a and leg2 (c -> nxt) beyond c;
        # their intersection becomes the merged point p.
        det = leg1[0] * leg2[1] - leg1[1] * leg2[0]
        if abs(det) < 1e-12:
            i += 1
            continue  # parallel legs: the pair is a real step, keep it
        # Solve prev + t1*leg1 == c + t2*leg2  (t1 counts from prev,
        # extended past a when t1 > 1; t2 counts from c, extended past c
        # when t2 < 1 keeps p -> nxt pointing along leg2).
        ox, oy = c[0] - prev[0], c[1] - prev[1]
        t1 = (ox * leg2[1] - oy * leg2[0]) / det
        t2 = (ox * leg1[1] - oy * leg1[0]) / det
        if t1 < 1.0 - 1e-9 or t2 > 1.0 + 1e-9:
            i += 1
            continue  # intersection is not ahead of a on leg1 / before nxt on leg2
        if t1 * math.hypot(*leg1) < 1e-9:
            i += 1
            continue
        p = (prev[0] + t1 * leg1[0], prev[1] + t1 * leg1[1])
        # Keep a little distance sanity: the merge point must not fly
        # off catastrophically (a degenerate hull sliver would).
        if math.hypot(p[0] - a[0], p[1] - a[1]) > 4 * max_stub:
            i += 1
            continue
        out[i - 1 : i + 2] = [p]
        i = max(1, i - 1)  # re-check the new vertex against its neighbors
    return out


def _dedupe(seq: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Drop zero-length vertex repeats (leg boundaries can share a point)."""
    deduped = [seq[0]]
    for p in seq[1:]:
        if abs(p[0] - deduped[-1][0]) > 1e-9 or abs(p[1] - deduped[-1][1]) > 1e-9:
            deduped.append(p)
    return deduped


def _merge_family_chain(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Merge runs of consecutive segments in the same 0/45/90 slot.

    A polyline that snaps onto the family can still carry redundant
    vertices: walkaround rides obstacle hulls densely and snap45 turns
    each chord into a family hook, so a straight run on one family
    direction ends up split into many short collinear segments.  Every
    interior vertex between two segments that share the same direction
    slot (V/V, H/H, or same-sign D/D) lies exactly on the line between
    its neighbors — dropping it changes nothing geometrically, so no
    DRC re-check is needed (the final audit already ran on this line
    and still sees the identical copper).  First/last points are pinned
    (pads / via anchors stay connected).

    This is the "merge collinear / 45-degree chain" pass of KiCad's
    optimizer that the engine previously skipped: the walked path kept
    one vertex per hull-sample chord (tens of 2-30 um segments where
    there is one straight leg).
    """
    if len(pts) < 3:
        return pts

    def _slot(p: tuple[float, float], q: tuple[float, float]) -> int | None:
        dx = q[0] - p[0]
        dy = q[1] - p[1]
        if abs(dx) < 1e-9 and abs(dy) < 1e-9:
            return None
        if abs(dx) < 1e-9:
            return 0  # V
        if abs(dy) < 1e-9:
            return 1  # H
        if abs(abs(dx) - abs(dy)) < 1e-6:
            return 2 if dx * dy > 0 else 3  # D+ / D-
        return None  # not on the family (should not happen post-snap)

    out: list[tuple[float, float]] = [pts[0]]
    for i in range(1, len(pts)):
        prev_slot = _slot(out[-1], pts[i])
        next_slot = _slot(pts[i], pts[i + 1]) if i + 1 < len(pts) else None
        if prev_slot is not None and prev_slot == next_slot:
            continue  # same family direction on both sides: drop the vertex
        out.append(pts[i])
    if len(out) < 2:
        return [pts[0], pts[-1]]
    return out


def _hull_clearer(hulls: Sequence[Polygon]):
    """Build a ``clear(p, q)`` predicate that allows boundary riding.

    The walkaround places segments on the hull margin, so a rewritten
    segment may ride a hull's 45-degree chamfer or touch a hull corner.
    Comparing against the exact hull cannot distinguish "on the
    boundary" from "a float ulp inside" (``touches`` flips on the
    latter), so shrink each hull by ``penetration_eps`` and reject only
    overlap that survives the erosion.  The ``intersects`` probe keeps
    the common far-from-hull comparison cheap.
    """
    penetration_eps = 1e-9
    eroded_hulls = [h.buffer(-penetration_eps) for h in hulls if not h.is_empty]

    def clear(p: tuple[float, float], q: tuple[float, float]) -> bool:
        """True when ``p -> q`` does not cut into a hull.

        Boundary contact and penetration up to ``penetration_eps`` are
        allowed (float roundoff from the walkaround/merge placement);
        anything that genuinely crosses the eroded hull is rejected.
        """
        line = LineString([p, q])
        for h in eroded_hulls:
            if h.is_empty or not h.intersects(line):
                continue
            if line.length - line.difference(h).length > penetration_eps:
                return False
        return True

    return clear


def _shoulder_family_corners(
    pts: Sequence[tuple[float, float]],
    hulls: Sequence[Polygon],
    width: float,
    board_limit: Polygon | None = None,
) -> list[tuple[float, float]]:
    """Replace 90-degree family corners with 45-degree shoulders.

    A walkaround that meets a family hull's flat edge perpendicularly
    (or a parallel lane that shifts a straight run sideways) leaves the
    path with two family legs meeting at 90 degrees.  Every *segment*
    is on the 0/45/90 family, so ``_line_is_family``, ``_snap45_line``,
    ``_merge_family_chain`` and ``_coalesce_stub_pairs`` all accept the
    corner; a mitered45 route must nevertheless never emit one (#214).

    For a corner ``a -> b -> c`` the two legs are shortened by ``t`` and
    the cut points are joined by the 45-degree bisector ``[b - e*t,
    b + x*t]`` (``e``/``x`` are the unit leg directions).  The emitted
    shape is ``leg -> 45 shoulder -> leg``: two 45-degree turns instead
    of one 90-degree turn, with both endpoints still on their original
    lines (no off-family direction is introduced).  Geometrically this
    slides the straight passage sideways by the shoulder offset, which
    is exactly the missing "merge-obtuse / merge-step" optimizer move.

    ``t`` is chosen per corner from the offsets the two legs allow, and
    each candidate is judged solely by the emitted geometry: the
    candidate set is ``min(t_cap, l1, l2)`` (the smallest shoulder that
    is a full track width when standalone) and ``min(l1, l2)`` (consume
    the short leg so no sub-width remainder is left).  A candidate whose
    leftover leg is narrower than the track is rejected by
    ``_new_segments_wide`` — the offset itself is never used as a
    legality proxy.  When a leg is consumed down to its adjacent vertex
    and the following segment is collinear with the bisector (the J3 pad
    geometry, where the shoulder rides the hull's 45-degree chamfer) the
    family merge absorbs that vertex and the emitted diagonal grows past
    ``t_cap`` instead of emitting a sub-width stub.

    Scope boundary: this is an *inward* cut — the bisector replaces the
    corner on the side the turn wraps around.  When that side is
    occupied by the hull (a walkaround entering a flat edge and turning
    around the hull), an inward cut runs into the hull: ``_seg_clear``
    rejects that candidate, and when no legal offset remains the corner
    is left in place.  The pass removes every 90-degree corner that has
    a free shoulder, not every such corner; an occupied inside is a
    walkaround-geometry limitation, not a shouldering bug.

    A shoulder is accepted only when the whole polyline stays on the
    family, both new turns are <= 45 degrees, every *new* segment is at
    least ``width`` long (pre-existing short segments are exempt, as
    before), the bisector stays clear of ``hulls`` (which already carry
    the route margin; boundary contact and float-ulp overlap are allowed,
    only penetration beyond a nanometre is rejected, as with the
    walkaround), and the result stays inside ``board_limit``.  Among the
    accepted offsets the shortest resulting polyline wins (ties: fewest
    vertices, then smallest offset), and a corner is left untouched when
    no candidate shortens the path, so a rewrite never lengthens the
    polyline and never emits an unverified candidate — the same policy
    as ``_coalesce_stub_pairs``.  That guarantee is per corner, not a
    cross-version stability guarantee: more than one offset can be
    legal, so a corner that an earlier engine version shouldered one way
    may now take a different (still shorter) shoulder.  The caller's
    final copper audit remains the DRC gate.
    """
    out = list(pts)
    if len(out) < 3 or width <= 0.0:
        return out

    t_cap = width / math.sqrt(2.0)

    def _on_family(p: tuple[float, float], q: tuple[float, float]) -> bool:
        dx, dy = q[0] - p[0], q[1] - p[1]
        return abs(dx) < 1e-9 or abs(dy) < 1e-9 or abs(abs(dx) - abs(dy)) < 1e-6

    def _turn(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        """Unsigned turn at ``b`` in degrees (zero-length legs count as 0)."""
        v1x, v1y = b[0] - a[0], b[1] - a[1]
        v2x, v2y = c[0] - b[0], c[1] - b[1]
        l1 = math.hypot(v1x, v1y)
        l2 = math.hypot(v2x, v2y)
        if l1 < 1e-12 or l2 < 1e-12:
            return 0.0
        cos_t = (v1x * v2x + v1y * v2y) / (l1 * l2)
        return math.degrees(math.acos(max(-1.0, min(1.0, cos_t))))

    # Boundary riding is legal (see ``_hull_clearer``): the walkaround
    # places segments on the hull margin and a shoulder diagonal may ride
    # a hull's 45-degree chamfer.
    _seg_clear = _hull_clearer(hulls)

    def _total_len(seq: list[tuple[float, float]]) -> float:
        """Sum of segment lengths (``_path_len`` is a vector norm, not this)."""
        return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(seq, seq[1:]))

    def _seg_key(
        a: tuple[float, float], b: tuple[float, float]
    ) -> tuple[tuple[float, float], tuple[float, float]]:
        ka = (round(a[0], 6), round(a[1], 6))
        kb = (round(b[0], 6), round(b[1], 6))
        return (ka, kb) if ka <= kb else (kb, ka)

    # Segments that were already short in the *input* are exempt from the
    # width floor (the pass inherits them; it must not create new ones).
    # Accepted shoulders only ever add segments that passed the floor,
    # so this set never needs to grow as ``out`` changes.
    short_existing = {
        _seg_key(a, b)
        for a, b in zip(out, out[1:])
        if math.hypot(b[0] - a[0], b[1] - a[1]) < width - 1e-9
    }

    def _new_segments_wide(cand: list[tuple[float, float]]) -> bool:
        """Every segment this shoulder introduced is >= track width."""
        for a, b in zip(cand, cand[1:]):
            if math.hypot(b[0] - a[0], b[1] - a[1]) >= width - 1e-9:
                continue
            if _seg_key(a, b) not in short_existing:
                return False
        return True

    max_steps = 4 * len(out) + 16
    steps = 0
    i = 1
    while i < len(out) - 1 and steps < max_steps:
        steps += 1
        a, b, c = out[i - 1], out[i], out[i + 1]
        if abs(_turn(a, b, c) - 90.0) > 1e-4 or not (_on_family(a, b) and _on_family(b, c)):
            i += 1
            continue
        l1 = math.hypot(b[0] - a[0], b[1] - a[1])
        l2 = math.hypot(c[0] - b[0], c[1] - b[1])
        if l1 < 1e-9 or l2 < 1e-9:
            i += 1
            continue
        ex, ey = (b[0] - a[0]) / l1, (b[1] - a[1]) / l1
        xx, xy = (c[0] - b[0]) / l2, (c[1] - b[1]) / l2

        # Candidate offsets, smallest first.  Only offsets that cut back
        # *within* both legs are considered: t > l1/l2 would push the
        # cut point beyond the adjacent vertex and turn the shoulder into
        # a backtrack.  The width floor decides whether an offset is
        # usable; t_cap is only the first guess, not a legality cap.
        offsets: list[float] = []
        for t in (min(t_cap, l1, l2), min(l1, l2)):
            if t > 1e-9 and t <= l1 + 1e-9 and t <= l2 + 1e-9:
                if not any(abs(t - u) <= 1e-9 for u in offsets):
                    offsets.append(t)

        best: list[tuple[float, float]] | None = None
        best_key = (math.inf, 0, 0.0)
        for t in offsets:
            a2 = (b[0] - ex * t, b[1] - ey * t)
            c2 = (b[0] + xx * t, b[1] + xy * t)

            # Cut point on the entry leg.  When it coincides with ``a``
            # the leg is fully consumed and ``a`` becomes the shoulder
            # vertex: the turn there now runs from the outer neighbour to
            # the bisector, so re-check it.
            if abs(a2[0] - a[0]) <= 1e-9 and abs(a2[1] - a[1]) <= 1e-9:
                if i >= 2 and _turn(out[i - 2], a, c2) > 45.0 + 1e-6:
                    continue
            elif _turn(a, a2, c2) > 45.0 + 1e-6:
                continue
            # Same on the exit leg.
            if abs(c2[0] - c[0]) <= 1e-9 and abs(c2[1] - c[1]) <= 1e-9:
                if i + 2 < len(out) and _turn(a2, c, out[i + 2]) > 45.0 + 1e-6:
                    continue
            elif _turn(a2, c2, c) > 45.0 + 1e-6:
                continue

            trial = _dedupe(out[:i] + [a2, c2] + out[i + 1 :])
            trial = _merge_family_chain(trial)
            if (
                not _line_is_family(trial)
                or not _seg_clear(a2, c2)
                or not _new_segments_wide(trial)
                or (board_limit is not None and not _line_in_board(trial, board_limit))
            ):
                continue
            # More than one offset can be legal (the minimal cut and the
            # cut that consumes the short leg).  Prefer the shortest
            # resulting polyline, so a newly legal small shoulder cannot
            # lengthen a corner that a larger cut already fixed; then
            # fewest vertices, then the smallest offset.
            key = (_total_len(trial), len(trial), t)
            if key < best_key:
                best, best_key = trial, key
        if best is None or best_key[0] >= _total_len(out) - 1e-12:
            i += 1
            continue
        out = best
        i = max(1, i - 1)  # the merge may have moved the neighbourhood

    # A fully-consumed leg can replace the last vertex by its recomputed
    # cut point (equal to the input endpoint up to float noise); pin the
    # physical anchors exactly.
    out[0] = (pts[0][0], pts[0][1])
    out[-1] = (pts[-1][0], pts[-1][1])
    return out


def family_hulls(
    obstacles: Sequence[Obstacle],
    clearance: float,
    width: float,
    moved_pairs: Sequence[tuple[TrackObstacle, TrackObstacle]] = (),
    cancel: CancelToken | None = None,
) -> list[Polygon]:
    """Hulls the post-processing passes ride, built exactly like the
    engine builds them.

    Every obstacle shape is inflated by ``clearance + width / 2`` (plus
    the placement epsilon) and snapped to the 45 family, so a segment
    that stays outside the hull is at least ``clearance`` from the
    obstacle's copper; a displaced track is hulled where it was moved
    to.  ``router.py`` calls this with the same obstacle list it fed the
    engine, so a merge after leg concatenation judges clearance against
    the identical geometry.
    """
    place_clearance = clearance + CLEARANCE_EPS
    hulls: list[Polygon] = []
    for oi, o in enumerate(obstacles):
        if oi % 64 == 0:
            check_cancel(cancel, "postprocess")
        if o.shape is not None and not o.shape.is_empty:
            hulls.append(_family_hull(o.shape, place_clearance + width / 2.0))
    for _orig, disp in moved_pairs:
        hulls.append(
            LineString(disp.points).buffer(
                disp.width / 2.0 + place_clearance + width / 2.0,
                cap_style="round",
            )
        )
    return hulls


def moved_pairs_for_layer(
    moved_pairs: Sequence[tuple[TrackObstacle, TrackObstacle]],
    layer: str,
    net: str | None,
) -> list[tuple[TrackObstacle, TrackObstacle]]:
    """The displaced tracks a single-layer run must respect.

    ``shove_path`` accumulates ``(original, displaced)`` pairs across
    every leg and layer of a request.  A per-layer hull set and copper
    audit must see this layer's foreign-net copper only: another
    layer's displaced track cannot collide with a single-layer run, and
    same-net copper imposes no spacing rule (the audit exempts it).
    A pair with an unknown layer stays in: a hull that cannot be
    attributed must keep blocking (over-rejection is the safe side).
    A ``None`` net is kept for the same reason: ``_audit_final_copper``
    exempts a net only when both nets are non-``None`` and equal, so an
    unknown net is still audited and must still veto here.
    """
    return [
        (orig, disp)
        for orig, disp in moved_pairs
        if (disp.layer is None or disp.layer == layer) and (disp.net is None or disp.net != net)
    ]


def merge_parallel_diagonals(
    pts: Sequence[tuple[float, float]],
    hulls: Sequence[Polygon],
    width: float,
    board_limit: Polygon | None = None,
    audit: Callable[[list[tuple[float, float]]], bool] | None = None,
    anchors: Sequence[tuple[tuple[float, float], float]] = (),
    keep_anchor_vertices: bool = False,
    cancel: CancelToken | None = None,
) -> list[tuple[float, float]]:
    """Merge 45-family staircases that no vertex-local pass can reach (#217).

    Two families, both emitting **one 45-degree diagonal plus the
    flanking runs** instead of a stair:

    *Family A — translate the axis run.*  ``[D, axis run, D]`` with both
    diagonals in the same slot but on different supporting lines.  The
    trailing line is the leading line translated by the run vector, so
    any point ``q1`` on the leading line has ``q2 = q1 + v`` on the
    trailing one: the total length is invariant.  Only the two
    *consuming* translations are tried (forward: run advances to ``d``;
    mirror: run retreats to ``a``); an intermediate ``q1`` keeps three
    segments and leaves sub-width remainders.

    *Family B — collapse a stair onto a hull tangent.*  ``[axis run,
    stair..., axis run]`` with the two runs parallel: a stair that
    crosses a pad corner (the waypoint-split #217 case) is replaced by
    a single diagonal ``A -> B`` where ``A`` lies on the first run's
    line and ``B`` on the second's, with ``B - A`` the family
    displacement that reaches from one line to the other.  ``A`` slides
    along its run and ``B`` moves with it, so the run one side loses
    and the run the other side gains cancel: the length is invariant in
    the slide, and the slide only chooses *where* the diagonal sits.
    The legal placements are bounded by the hull tangencies, so the
    candidates are the hull support extremes of the diagonal's normal
    (both sides) — the placement through the existing vertices can sit
    inside another solid's clearance envelope.  On the #217 waypoint
    repro the naive merge rides at 0.1616 mm to /AD4 (audit FAIL) while
    the nearest legal placement is the /AD4 hull tangent at 0.2100 mm
    (CLEAN); that is exactly the ``x - y = 27.3016`` support value.

    Families run in order A then B.  The guarantees are narrow and
    exact: the segment count after each merge never increases (every
    acceptance removes at least one vertex), the total length never
    increases (A: equal; B: the chord is no longer than the stair it
    replaces and the flank it consumes shrinks), and the minimum segment
    length stays ``>= width``.  ``keep_anchor_vertices`` can add
    collinear vertices back afterwards (one split per anchor, each half
    ``>= width``, length unchanged), so the *returned* path may have
    more segments than the input when anchors cut a merged segment.
    The minimum itself *can* drop — a merge that shortens a flank can
    leave a segment shorter than the path's previous minimum, as long as
    it clears ``width`` — so this pass does not preserve the minimum the
    way :func:`_absorb_terminal_stubs` does.  Density, not length, is
    what changes; a candidate is accepted only when it passes every gate
    below.

    Acceptance: the whole candidate stays on the 0/45/90 family, every
    segment is at least ``width`` (strict — this pass must never emit or
    retain a sub-width segment), the moved segments clear the route
    hulls (boundary riding allowed through :func:`_hull_clearer`), the
    polyline stays inside ``board_limit``, every ``anchors`` entry
    ``(point, tol)`` keeps ``distance(point, candidate) <= tol``, and
    ``audit(candidate)`` — the caller's ``_audit_final_copper`` wrapper
    — accepts it.  Both families also re-check the rewired joints stay
    ``<= 45`` degrees, measured on the **candidate** so a slide that
    lands a joint exactly on an untouched vertex still sees the real
    turn (see ``_joint_turns_ok``).  Any failure keeps the original
    path; endpoints are pinned exactly.

    ``keep_anchor_vertices``: by default an anchor that survives inside
    a merged segment is left as an interior point (distance 0 — the
    path still passes through it).  When a caller requires the anchor
    as a node, set this and any anchor resting on a merged segment is
    re-inserted as a collinear split (only when both halves stay at
    least ``width`` long, so the invariant above still holds).

    Bounded and idempotent: one ``_scan_runs`` call walks at most
    ``4 * len(pts) + 16`` vertices; one ``_scan_stairs`` call tries at
    most ``2 * len(pts) ** 2 + 64`` flank pairs, each with at most
    ``4 * len(hulls) + 4`` slides.  Those are *per-scan* caps.  Each
    candidate attempt costs O(n) (``_dedupe`` plus the ``_joint_turns_ok``
    lookup), so one stairs scan is O(n^3 * |hulls|), and the two scans
    alternate for at most ``len(pts)`` rounds while a round keeps
    changing something: the worst case is O(n^4 * |hulls|).  No tighter
    bound is claimed — the caps count attempts, not accepted merges.
    Observed on a staircase generator: 321 vertices 39 ms, 1281 vertices
    514 ms, 2401 vertices 1.72 s (roughly quadratic on this shape, second
    call 0 ms).  Acceptance is greedy (the first slide that passes wins)
    and the joint gate is local, so a candidate refused for a transient
    spike can leave a legal merge on the table — 54 of 41,127 merges in
    a 60,000-path fuzz corpus, 52 of those old outputs carrying an
    invalid turn, and 6 replaced outputs up to 0.94 mm longer — while
    every returned path stays family/width/turn-valid.  A complete pass accepts each merge at most once per
    removed vertex, and after a merge the scan restarts one vertex back,
    so re-running the pass on its own output is a no-op.
    """
    out = list(pts)
    if len(out) < 4 or width <= 0.0:
        return out

    def _slot(p: tuple[float, float], q: tuple[float, float]) -> int | None:
        dx, dy = q[0] - p[0], q[1] - p[1]
        if abs(dx) < 1e-9 and abs(dy) < 1e-9:
            return None
        if abs(dx) < 1e-9:
            return 0  # V
        if abs(dy) < 1e-9:
            return 1  # H
        if abs(abs(dx) - abs(dy)) < 1e-6:
            return 2 if dx * dy > 0 else 3  # D+ / D-
        return None

    def _turn_deg(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> float:
        """Unsigned turn at ``q`` in degrees (zero-length legs count as 0)."""
        v1x, v1y = q[0] - p[0], q[1] - p[1]
        v2x, v2y = r[0] - q[0], r[1] - q[1]
        l1 = math.hypot(v1x, v1y)
        l2 = math.hypot(v2x, v2y)
        if l1 < 1e-12 or l2 < 1e-12:
            return 0.0
        cos_t = (v1x * v2x + v1y * v2y) / (l1 * l2)
        return math.degrees(math.acos(max(-1.0, min(1.0, cos_t))))

    def _joint_turns_ok(
        cand: list[tuple[float, float]],
        joints: Sequence[tuple[float, float]],
    ) -> bool:
        """Every rewired joint keeps a turn ``<= 45`` in ``cand``.

        Measuring against the *pre-merge* path is wrong when a slide
        lands the joint exactly on an untouched vertex: the neighbour
        there is then a zero-length leg, ``_turn_deg`` returns 0, and a
        135-degree fold passes the gate unseen.  In the candidate the
        dedupe drops the coincident vertex, so the measured turn is the
        real one.  Endpoints have no turn to check (and a merge may
        legitimately remove a pre-existing leg-boundary turn elsewhere,
        which is why this is local to the two new joints and not a
        whole-path gate).
        """
        for p in joints:
            k = min(
                range(len(cand)),
                key=lambda z: (cand[z][0] - p[0]) ** 2 + (cand[z][1] - p[1]) ** 2,
            )
            if k == 0 or k == len(cand) - 1:
                continue
            if _turn_deg(cand[k - 1], cand[k], cand[k + 1]) > 45.0 + 1e-6:
                return False
        return True

    def _total_len(seq: list[tuple[float, float]]) -> float:
        return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(seq, seq[1:]))

    _seg_clear = _hull_clearer(hulls)
    anchor_pts = [(tuple(a), float(tol)) for a, tol in anchors]

    def _anchor_ok(cand: list[tuple[float, float]]) -> bool:
        if not anchor_pts:
            return True
        cand_line = LineString(cand)
        return all(float(cand_line.distance(Point(*p))) <= tol + 1e-9 for p, tol in anchor_pts)

    def _accept(
        cand: list[tuple[float, float]],
        moved: list[tuple[tuple[float, float], tuple[float, float]]],
    ) -> bool:
        if not _line_is_family(cand):
            return False
        for a, b in zip(cand, cand[1:]):
            if math.hypot(b[0] - a[0], b[1] - a[1]) < width - 1e-9:
                return False
        if board_limit is not None and not _line_in_board(cand, board_limit):
            return False
        if not all(_seg_clear(a, b) for a, b in moved):
            return False
        if not _anchor_ok(cand):
            return False
        # No length gate is needed: both rewrites only remove copper.
        # Family A translates a run (exact length), and Family B's chord
        # is no longer than the stair it replaces while the flank that is
        # consumed shrinks (progression gates) — so a merge can never
        # lengthen the path.  The tests pin the exact totals.
        return audit is None or audit(cand)

    def _scan_runs() -> bool:
        """Family A: translate the axis run of ``[D, axis run, D]``."""
        nonlocal out
        changed = False
        max_steps = 4 * len(out) + 16
        steps = 0
        i = 1
        while i < len(out) - 2 and steps < max_steps:
            steps += 1
            a, b, c, d = out[i - 1], out[i], out[i + 1], out[i + 2]
            lead_slot = _slot(a, b)
            run_slot = _slot(b, c)
            trail_slot = _slot(c, d)
            if lead_slot not in (2, 3) or lead_slot != trail_slot or run_slot not in (0, 1):
                i += 1
                continue
            l1 = math.hypot(b[0] - a[0], b[1] - a[1])
            l3 = math.hypot(d[0] - c[0], d[1] - c[1])
            if l1 < 1e-9 or l3 < 1e-9:
                i += 1
                continue
            u1 = ((b[0] - a[0]) / l1, (b[1] - a[1]) / l1)
            u3 = ((d[0] - c[0]) / l3, (d[1] - c[1]) / l3)
            run = (c[0] - b[0], c[1] - b[1])
            # The two diagonals are parallel by construction (same slot)
            # and necessarily offset: a collinear pair would need a
            # zero-length run, which ``_slot`` rejects above.

            accepted = False
            # Forward: consume the trailing diagonal, ending the run at ``d``.
            # ``q1 = d - run = c + l3*u3 - (c - b) = b + l3*u3`` and ``u3`` is
            # parallel to ``u1`` (same slot), so ``q1`` lands on the ``a->b``
            # line exactly; there is no separate collinearity test to make,
            # and ``_line_is_family`` re-checks the emitted segment.
            q1 = (d[0] - run[0], d[1] - run[1])
            join_ok_f = i + 3 >= len(out) or _turn_deg(q1, d, out[i + 3]) <= 45.0 + 1e-6
            if (
                join_ok_f
                and (q1[0] - a[0]) * u1[0] + (q1[1] - a[1]) * u1[1] >= width - 1e-9
                and math.hypot(run[0], run[1]) >= width - 1e-9
            ):
                cand = _dedupe(out[:i] + [q1] + out[i + 2 :])
                if len(cand) == len(out) - 1 and _accept(cand, [(a, q1), (q1, d)]):
                    out = cand
                    accepted = True
            if not accepted:
                # Mirror: consume the leading diagonal, starting the run at ``a``.
                # ``q2 = a + run = b - l1*u1 + (c - b)`` sits on the ``c->d``
                # line by the same algebra as the forward case.
                q2 = (a[0] + run[0], a[1] + run[1])
                join_ok_m = i < 2 or _turn_deg(out[i - 2], a, q2) <= 45.0 + 1e-6
                if (
                    join_ok_m
                    and (d[0] - q2[0]) * u3[0] + (d[1] - q2[1]) * u3[1] >= width - 1e-9
                    and math.hypot(run[0], run[1]) >= width - 1e-9
                ):
                    # out[:i] ends at ``a``: the leading diagonal a -> b is
                    # consumed, the run starts at ``a`` and the trailing
                    # diagonal is re-anchored at ``q2`` on its own line.
                    cand = _dedupe(out[:i] + [q2] + out[i + 2 :])
                    if len(cand) == len(out) - 1 and _accept(cand, [(a, q2), (q2, d)]):
                        out = cand
                        accepted = True
            if accepted:
                changed = True
                i = max(1, i - 1)
            else:
                i += 1
        return changed

    # ---- Family B: collapse a stair onto one 45-degree diagonal ----
    #
    # For parallel axis runs at ``out[i-1:i]`` and ``out[j:j+1]`` the
    # connecting stair ``out[i:j+1]`` is replaced by ``A -> B`` with
    # ``B - A`` the family displacement reaching from one run's line to
    # the other.  ``A = out[i] + t * e`` slides along the first run;
    # every candidate has the same total length, so the smallest legal
    # slide (nearest the untouched vertices) wins and the hull support
    # values bound the legal region.
    axis_normal = {0: (1.0, 0.0), 1: (0.0, 1.0)}  # perpendicular offset axis
    # Support values (min/max of x+y and x-y over every hull) do not
    # depend on the pair, only on the diagonal's normal, so cache them.
    support_cache: dict[tuple[float, float], list[float]] = {}

    def _hull_supports(nx: float, ny: float) -> list[float]:
        key = (nx, ny)
        cached = support_cache.get(key)
        if cached is not None:
            return cached
        values: set[float] = set()
        for h in hulls:
            exterior = getattr(h, "exterior", None)
            if exterior is None:
                continue
            cs = [nx * x + ny * y for x, y in exterior.coords]
            if cs:
                values.add(min(cs))
                values.add(max(cs))
        support_cache[key] = sorted(values)
        return support_cache[key]

    def _scan_stairs() -> bool:
        nonlocal out
        changed = False
        max_pairs = 2 * len(out) * len(out) + 64
        pairs = 0
        i = 1
        while i <= len(out) - 4 and pairs < max_pairs:
            f1_slot = _slot(out[i - 1], out[i])
            if f1_slot not in (0, 1):
                i += 1
                continue
            n_perp = axis_normal[f1_slot]
            prev_dir_len = math.hypot(out[i][0] - out[i - 1][0], out[i][1] - out[i - 1][1])
            if prev_dir_len < 1e-9:
                i += 1
                continue
            d1 = (
                (out[i][0] - out[i - 1][0]) / prev_dir_len,
                (out[i][1] - out[i - 1][1]) / prev_dir_len,
            )
            # Travel direction of the first run.  The slide parameter and
            # the displacement's axial component follow it, so the merged
            # diagonal keeps the path's heading (a run that travels -y
            # needs the -y diagonal, not the mirror one).
            e = d1
            accepted = False
            for j in range(i + 2, len(out) - 1):
                if _slot(out[j], out[j + 1]) != f1_slot:
                    continue
                pairs += 1
                if pairs >= max_pairs:
                    break
                next_dir_len = math.hypot(out[j + 1][0] - out[j][0], out[j + 1][1] - out[j][1])
                if next_dir_len < 1e-9:
                    continue
                d2 = (
                    (out[j + 1][0] - out[j][0]) / next_dir_len,
                    (out[j + 1][1] - out[j][1]) / next_dir_len,
                )
                off = (out[j][0] - out[i][0]) * n_perp[0] + (out[j][1] - out[i][1]) * n_perp[1]
                if abs(off) <= 1e-9:
                    continue  # the runs are collinear: _merge_family_chain's job
                for sgn in (1.0, -1.0):
                    d_par = sgn * abs(off)
                    disp = (off * n_perp[0] + d_par * e[0], off * n_perp[1] + d_par * e[1])
                    disp_len = math.hypot(disp[0], disp[1])
                    nl = (disp[1] / disp_len, -disp[0] / disp_len)
                    denom = e[0] * nl[0] + e[1] * nl[1]
                    if abs(denom) < 1e-9:
                        continue
                    c0 = out[i][0] * nl[0] + out[i][1] * nl[1]
                    # Candidate slides: the untouched vertices first, then
                    # every hull tangent on both sides (nearest first).  A
                    # 45-degree normal has |nx| == |ny|, so the cached
                    # unscaled supports map onto the unit-normal values by
                    # one shared factor.
                    sx = 1.0 if nl[0] >= 0.0 else -1.0
                    sy = 1.0 if nl[1] >= 0.0 else -1.0
                    scale = abs(nl[0])
                    slides = [0.0]
                    slides.extend((scale * c - c0) / denom for c in _hull_supports(sx, sy))
                    slides.sort(key=abs)
                    for t in slides:
                        A = (out[i][0] + t * e[0], out[i][1] + t * e[1])
                        B = (A[0] + disp[0], A[1] + disp[1])
                        # Progression: A must not retreat behind the
                        # flank's tail and B must not pass the next run's
                        # head.  Touching is allowed (the dedupe then
                        # drops the consumed flank / vertex).  The two
                        # rewired joints are checked on the candidate —
                        # the displacement is 45 degrees to the run, so
                        # the only alternatives there are 45 and 135.
                        if (A[0] - out[i - 1][0]) * d1[0] + (A[1] - out[i - 1][1]) * d1[1] < -1e-12:
                            continue
                        if (out[j + 1][0] - B[0]) * d2[0] + (out[j + 1][1] - B[1]) * d2[1] < -1e-12:
                            continue
                        # ``len(cand) < len(out)`` always holds without a
                        # check: the pre-dedupe length is
                        # ``len(out) + i - j + 1 <= len(out) - 1`` for
                        # ``j >= i + 2`` and ``_dedupe`` only shrinks it.
                        cand = _dedupe(out[:i] + [A, B] + out[j + 1 :])
                        if not _joint_turns_ok(cand, (A, B)):
                            continue
                        if _accept(cand, [(out[i - 1], A), (A, B), (B, out[j + 1])]):
                            out = cand
                            accepted = True
                            changed = True
                            break
                    if accepted:
                        break
                if accepted:
                    break
            if accepted:
                i = max(1, i - 1)
            else:
                i += 1
        return changed

    # A collapse can expose the other family's pattern (a merged stair
    # leaves a run/diagonal/run triple, and vice versa), so alternate
    # until a full round changes nothing.  Each accepting round removes
    # at least one vertex, hence at most ``len(pts)`` rounds.
    for _round in range(max(1, len(pts))):
        check_cancel(cancel, "postprocess")
        changed_a = _scan_runs()
        changed_b = _scan_stairs()
        if not changed_a and not changed_b:
            break

    if keep_anchor_vertices and anchor_pts:
        out = _insert_collinear_anchors(out, anchor_pts, width, cancel=cancel)

    # Physical anchors stay exact (a consumed leg may have sourced the
    # new vertex from a float-noisy subtraction).
    out[0] = (pts[0][0], pts[0][1])
    out[-1] = (pts[-1][0], pts[-1][1])
    return out


def _insert_collinear_anchors(
    pts: Sequence[tuple[float, float]],
    anchors: Sequence[tuple[tuple[float, float], float]],
    width: float,
    *,
    cancel: CancelToken | None = None,
) -> list[tuple[float, float]]:
    """Re-insert anchors resting on a segment as collinear split points.

    ``merge_parallel_diagonals(keep_anchor_vertices=True)``: a merged
    segment may pass exactly through an anchor that the caller needs as
    a node (pin-exact pass-through semantics).  The split point is the
    anchor's projection when it lies on the segment within its ``tol``;
    a split is skipped when either half would be shorter than ``width``
    (the pass's no-sub-width invariant wins over node identity).
    """
    out: list[tuple[float, float]] = [pts[0]]
    for si, (a, b) in enumerate(zip(pts, pts[1:])):
        if si % 256 == 0:
            check_cancel(cancel, "postprocess")
        dx, dy = b[0] - a[0], b[1] - a[1]
        seg_len2 = dx * dx + dy * dy
        if seg_len2 <= 1e-18:
            out.append(b)
            continue
        cuts: list[tuple[float, tuple[float, float]]] = []
        for p, tol in anchors:
            u = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / seg_len2
            if u <= 1e-9 or u >= 1.0 - 1e-9:
                continue
            proj = (a[0] + u * dx, a[1] + u * dy)
            if math.hypot(proj[0] - p[0], proj[1] - p[1]) > tol + 1e-9:
                continue
            cuts.append((u, proj))
        cuts.sort()
        prev = a
        for u, proj in cuts:
            if (
                math.hypot(proj[0] - prev[0], proj[1] - prev[1]) >= width - 1e-9
                and math.hypot(b[0] - proj[0], b[1] - proj[1]) >= width - 1e-9
            ):
                out.append(proj)
                prev = proj
        out.append(b)
    return out


def _absorb_terminal_stubs(
    pts: Sequence[tuple[float, float]],
    hulls: Sequence[Polygon],
    width: float,
    board_limit: Polygon | None = None,
    audit: Callable[[list[tuple[float, float]]], bool] | None = None,
    cancel: CancelToken | None = None,
) -> list[tuple[float, float]]:
    """Absorb a sub-width stub at either end into the adjacent run (#216).

    ``cancel`` is checked before each end's search; the pass is bounded by
    the polyline length.

    The walkaround / lane / pad-exit stages can leave a path whose first
    or last segment is shorter than the track width: the anchoring
    family line (the run next to it) sits just off the pinned endpoint,
    and the residual connector is the stub.  Unlike an interior chamfer
    — which is the family transition around a hull and cannot go away
    without moving the run off its clearance line — a *terminal* stub
    can be absorbed by **sliding the adjacent run onto the anchor**: the
    run's line is translated parallel to itself so it passes through the
    pinned endpoint, and the run's far end is re-anchored onto the
    neighbouring segment's supporting line.  This is the same
    "translate a straight run off its supporting line" move as
    :func:`merge_parallel_diagonals`; every vertex-local pass misses it.

    The two shapes handled are ``[prev, p, q, E]`` (last segment
    ``q -> E`` is the stub, ``p -> q`` the run) and ``[S, q, r, next]``
    (first segment ``S -> q`` is the stub, ``q -> r`` the run).  The run
    direction and both endpoint anchors are preserved exactly, so no new
    turn is introduced: the join turn at the moved run end equals the
    original turn there, and the stub's turn disappears with it.

    A candidate is accepted only when it is family-clean, the minimum
    segment length does **not decrease** (the stub is the usual
    minimum, so this is the "absorb, do not trade one stub for another"
    rule), the path does not get longer, both moved segments clear the
    route hulls (boundary riding via :func:`_hull_clearer`), the
    polyline stays inside ``board_limit``, and ``audit(candidate)``
    accepts.  For family input the slide is never longer than the stub
    path it replaces (the extension of the neighbouring segment is at
    most ``|stub| * sqrt(2)`` and the run shrinks by the stub's
    component along it), so the length check is a safety net, not a
    selection criterion.  A stub whose run cannot slide onto the anchor
    without entering a hull's clearance envelope is left in place — the
    copper audit would reject that candidate — even when a *different*
    (longer, re-routed) path could remove it.  Every gate is
    improvement-or-no-op, like the other post-processing passes.

    The remaining sub-width segments after this pass are structural:
    a segment that has to reach a pinned pad-centre anchor from the
    nearest legal family line (the anchor sits inside the clearance
    envelope of every full-width family run, or the anchor pair's
    ``|dx - dy|`` family residual is itself below the width).  Those are
    pinned by tests; the pass never moves an anchor to hide them.

    The progression checks (the re-anchored run must not retreat behind
    its own tail or pass the stub) are a *direction* assertion: a fold
    is also refused by the length gate, because folding a run back needs
    the run nearly parallel to the neighbouring line, and the
    re-anchored segment then grows with the run's offset.  They stay
    local so the invariant does not depend on that derivation.

    Idempotent and bounded: each acceptance removes one vertex, and the
    scan stops after ``4 * len(pts) + 16`` attempts.
    """
    out = list(pts)
    if len(out) < 4 or width <= 0.0:
        return out

    def _len(a: tuple[float, float], b: tuple[float, float]) -> float:
        return math.hypot(b[0] - a[0], b[1] - a[1])

    def _unit(p: tuple[float, float], q: tuple[float, float]) -> tuple[float, float] | None:
        length = _len(p, q)
        if length < 1e-12:
            return None
        return ((q[0] - p[0]) / length, (q[1] - p[1]) / length)

    def _intersection(
        pt: tuple[float, float],
        u: tuple[float, float],
        ref: tuple[float, float],
        w: tuple[float, float],
    ) -> tuple[float, float] | None:
        """Intersection of the lines ``pt + t*u`` and ``ref + s*w``."""
        det = u[0] * w[1] - u[1] * w[0]
        if abs(det) < 1e-12:
            return None  # parallel: the run cannot re-anchor onto this line
        t = ((ref[0] - pt[0]) * w[1] - (ref[1] - pt[1]) * w[0]) / det
        return (pt[0] + u[0] * t, pt[1] + u[1] * t)

    def _dot(origin: tuple[float, float], p: tuple[float, float], u: tuple[float, float]) -> float:
        return (p[0] - origin[0]) * u[0] + (p[1] - origin[1]) * u[1]

    def _total_len(seq: list[tuple[float, float]]) -> float:
        return sum(_len(a, b) for a, b in zip(seq, seq[1:]))

    _seg_clear = _hull_clearer(hulls)

    def _accept(
        cand: list[tuple[float, float]],
        moved: list[tuple[tuple[float, float], tuple[float, float]]],
        min_len: float,
    ) -> bool:
        if len(cand) < 2 or not _line_is_family(cand):
            return False
        if min(_len(a, b) for a, b in zip(cand, cand[1:])) < min_len - 1e-9:
            return False
        if board_limit is not None and not _line_in_board(cand, board_limit):
            return False
        if not all(_seg_clear(a, b) for a, b in moved):
            return False
        if _total_len(cand) > _total_len(out) + 1e-9:
            return False
        return audit is None or audit(cand)

    for _ in range(4 * len(out) + 16):
        check_cancel(cancel, "postprocess")
        if len(out) < 4:
            break  # nothing left to absorb against a run
        min_len = min(_len(a, b) for a, b in zip(out, out[1:]))

        # Trailing stub: [.., prev, p, q, E] with q -> E sub-width.
        if _len(out[-2], out[-1]) < width - 1e-9:
            e, q, p, prev = out[-1], out[-2], out[-3], out[-4]
            u_run = _unit(p, q)
            u_prev = _unit(prev, p)
            if u_run is not None and u_prev is not None:
                p2 = _intersection(e, u_run, prev, u_prev)
                if p2 is not None and _dot(prev, p2, u_prev) > 1e-12 and _dot(p2, e, u_run) > 1e-12:
                    cand = _dedupe(out[:-3] + [p2, e])
                    if _accept(cand, [(prev, p2), (p2, e)], min_len):
                        out = cand
                        continue

        # Leading stub: [S, q, r, next, ..] with S -> q sub-width.
        if _len(out[0], out[1]) < width - 1e-9:
            s, q, r, nxt = out[0], out[1], out[2], out[3]
            u_run = _unit(q, r)
            u_next = _unit(r, nxt)
            if u_run is not None and u_next is not None:
                r2 = _intersection(s, u_run, r, u_next)
                if r2 is not None and _dot(s, r2, u_run) > 1e-12 and _dot(r2, nxt, u_next) > 1e-12:
                    cand = _dedupe([s, r2] + out[3:])
                    if _accept(cand, [(s, r2), (r2, nxt)], min_len):
                        out = cand
                        continue
        break

    # Anchors are never moved by construction; pin them anyway.
    out[0] = (pts[0][0], pts[0][1])
    out[-1] = (pts[-1][0], pts[-1][1])
    return out


def _clip_halfplane(
    verts: list[tuple[float, float]],
    nx: float,
    ny: float,
    s: float,
) -> list[tuple[float, float]]:
    """Sutherland–Hodgman clip of a convex CCW ring by ``n·p <= s``."""
    out: list[tuple[float, float]] = []
    n = len(verts)
    for i in range(n):
        cur = verts[i]
        nxt = verts[(i + 1) % n]
        d_cur = nx * cur[0] + ny * cur[1] - s
        d_nxt = nx * nxt[0] + ny * nxt[1] - s
        if d_cur <= 0:
            out.append(cur)
        if (d_cur > 0) != (d_nxt > 0):
            t = d_cur / (d_cur - d_nxt)
            out.append((cur[0] + t * (nxt[0] - cur[0]), cur[1] + t * (nxt[1] - cur[1])))
    return out


def _outer_family_polygon(poly: Polygon, margin: float = 0.0) -> Polygon | None:
    """45-family outer octagon covering ``poly`` (plus ``margin``).

    Take the support half-plane in each of the 8 family normals
    (0/45/90/135/… degrees) and intersect them.  The result is a convex
    polygon whose every edge is a 0/45/90-family line and that contains
    ``poly`` — a walkaround that rides this octagon produces family
    directions only.  Returns None when clipping degenerates.
    """
    if poly is None or poly.is_empty:
        return None
    big = 1e6
    clip: list[tuple[float, float]] = [
        (-big, -big),
        (big, -big),
        (big, big),
        (-big, big),
    ]
    coords = [(c[0], c[1]) for c in poly.exterior.coords]
    for k in range(8):
        ang = math.radians(k * 45.0)
        nx, ny = math.cos(ang), math.sin(ang)
        s = max(nx * x + ny * y for x, y in coords) + margin
        clip = _clip_halfplane(clip, nx, ny, s)
        if len(clip) < 3:
            return None
    if len(clip) < 3:
        return None
    return Polygon(clip)


def _pinned_endpoints(
    hit: TrackObstacle,
    fixed: Sequence[Obstacle],
) -> list[dict]:
    """Which endpoints of ``hit`` lie inside fixed copper (pads/vias).

    A shove failure on a segment whose endpoint sits on a pad is a
    *pinned-endpoint* failure: the segment cannot translate without
    snapping that endpoint off its pad (KiCad's via-anchored rule).  The
    returned list (one entry per pinned endpoint: ``{"x", "y", "pad"}``)
    is dumped into the failure frames so the renderer can mark the
    locked points on the figure.
    """
    eps = 1e-6
    pinned: list[dict] = []
    pts: list[tuple[float, float]] = []
    if hasattr(hit, "start") and hasattr(hit, "end"):
        pts = [hit.start, hit.end]
    elif hasattr(hit, "points") and hit.points:
        pts = list(hit.points)
    for pt in pts:
        for o in fixed:
            if o.shape is None or o.shape.is_empty:
                continue
            if o.kind not in ("pad", "via"):
                continue
            if o.shape.distance(Point(*pt)) <= eps:
                pinned.append({"x": pt[0], "y": pt[1], "pad": o.ref or o.net or ""})
    return pinned


def _promote_track_group(
    hit: TrackObstacle,
    movable: Sequence[TrackObstacle],
    promoted: set[int],
) -> bool:
    """Promote ``hit`` and every connected segment of its physical track
    to the fixed set.

    A single logical track is stored as consecutive file segments; its
    segments share the net and touch at endpoints.  Shoving one segment
    of such a chain while leaving its neighbours in place would tear the
    track apart, so the whole chain is promoted together.  Returns True
    when at least one track was newly pinned (the caller retries the
    walkaround+shove pass), False when there is nothing left to promote.
    """
    eps = 1e-6
    if not hasattr(hit, "points") or not hasattr(hit, "net"):
        return False  # not a shovable track; nothing to pin
    group: list[int] = []
    frontier: list[TrackObstacle] = [hit]
    seen: set[TrackObstacle] = set()
    while frontier:
        cur = frontier.pop()
        if cur in seen:
            continue
        seen.add(cur)
        for i, t in enumerate(movable):
            if i in promoted or t in seen:
                continue
            if t.net != cur.net:
                continue
            # Touching endpoints (either direction) mark the same
            # physical track; also accept a midpoint-on-segment touch so
            # a route that lands exactly on another segment's interior
            # pins the whole line.
            touches = any(
                math.hypot(a[0] - b[0], a[1] - b[1]) <= eps for a in cur.points for b in t.points
            )
            if touches:
                group.append(i)
                frontier.append(t)
    # The hit itself is part of the chain and must be fixed too —
    # otherwise it stays movable, the walkaround keeps treating it as
    # pushable (and does not detour around it), and the same shove hit
    # repeats forever with nothing left to promote.
    for i, t in enumerate(movable):
        if i not in promoted and t is hit:
            group.append(i)
            break
    newly = [i for i in group if i not in promoted]
    promoted.update(newly)
    return bool(newly)


def _family_hull(shape, margin: float) -> Polygon:
    """Walkaround/shove hull snapped onto the 0/45/90 family.

    The buffered shape (round-cap pads/vias, rounded track ends, keepout
    solids) is covered by its 45-family outer octagon, so the detector
    walks along family edges and every resulting segment is already
    0/45/90 — no per-segment re-snap needed.  A long thin hull (a track
    being routed around) inflates beyond the guard ratio, so its
    original rounded-rect unlock hull is kept instead: the octagon
    would force a needlessly wide detour, and the track centerline is
    already a single straight run the walkaround rides without
    chopping.  The final DRC audit still measures against the true
    obstacle shapes, so a slightly larger hull can only add margin.

    The guard ratio 1.35: a circle's outer octagon is ~1.055x the
    round's area, an axis-aligned square's octagon ~1.2x; anything
    above 1.35 is a long strip whose octagon detour is excessive.
    """
    hull = shape.buffer(margin, cap_style="round")
    if hull.is_empty:
        return hull
    oct_ = _outer_family_polygon(hull)
    if oct_ is None or len(oct_.exterior.coords) < 4:
        return hull
    if oct_.area <= hull.area * 1.35:
        return oct_
    return hull


def _obstacle_desc(o: Obstacle) -> str:
    """Human-readable obstacle identity for DRC failure messages.

    Pads carry their footprint reference and pad name (``pad R5.1``) so a
    failed audit names the exact copper that was hit, not just its kind.
    """
    ident = ".".join(part for part in (o.ref, o.name) if part)
    if ident:
        return f"{o.kind} {ident} (net {o.net})"
    return f"{o.kind} (net {o.net})"


def _audit_final_copper(
    out_path: Sequence[tuple[float, float]],
    width: float,
    net: str | None,
    obstacles: Sequence[Obstacle],
    extra_fixed: Sequence[Obstacle],
    moved_pairs: Sequence[tuple[TrackObstacle, TrackObstacle]],
    orig_obstacle_ids: set[int],
    clearance: float,
    *,
    terminal_pads: Sequence[tuple[str | None, str | None]] = (),
    cancel: CancelToken | None = None,
) -> None:
    """Final post-shove DRC audit of the engine output.

    The final copper state is: fixed solids + unmoved tracks (the
    obstacle set minus the displaced originals), the earlier-leg copper
    (``extra_fixed``), the displaced tracks in their final places, and
    the route line itself.  Every audited line (route + displacements)
    must keep ``clearance`` (edge-to-edge) from every foreign-net item;
    equal non-None nets are exempt (same-net copper needs no gap, ``None``
    nets are always audited).  Raises :class:`PnsFailure` on the first
    violation — the engine never hands back a DRC-violating polyline.

    ``terminal_pads`` optionally names the route's own start/end pads as
    ``(ref, pad_number)``.  Such a pad is exempt for the route line even
    when its net metadata is missing or has been rewritten, but only the
    instance that actually touches/contains one of the route endpoints
    (a same-named edge-connector finger elsewhere is still audited).
    When identities ARE supplied they are authoritative: a pad near an
    endpoint that is not one of them is foreign copper and is audited
    (no distance-based guessing).  When no identities are supplied (the
    engine's internal audits), only a pad whose copper genuinely contains
    the route's first or last point is treated as the terminal pad; a
    pad merely grazing an endpoint is still audited.
    """
    displaced_copper: list[tuple[Polygon, str | None, str, None]] = [
        (
            LineString(disp.points).buffer(disp.width / 2.0, cap_style="round", quad_segs=512),
            disp.net,
            f"shoved track (net {disp.net})",
            None,
        )
        for _orig, disp in moved_pairs
    ]
    world: list[tuple[Polygon, str | None, str, Obstacle | None]] = [
        (o.shape, o.net, _obstacle_desc(o), o)
        for o in obstacles
        if (o.shape is not None and not o.shape.is_empty and id(o) not in orig_obstacle_ids)
    ]
    world.extend(
        (o.shape, o.net, _obstacle_desc(o), o)
        for o in extra_fixed
        if o.shape is not None and not o.shape.is_empty
    )
    world.extend(displaced_copper)

    if not out_path or len(out_path) < 2:
        return
    route_copper = LineString(list(out_path)).buffer(width / 2.0, cap_style="round", quad_segs=512)
    world.append((route_copper, net, f"route line (net {net})", None))
    terminal_pts = (Point(*out_path[0]), Point(*out_path[-1]))
    terminal_ids = set(terminal_pads)

    def _is_terminal_pad(other: Obstacle | None, poly: Polygon) -> bool:
        if other is None or other.kind != "pad" or poly is not route_copper:
            return False
        if (other.ref, other.name) in terminal_ids:
            # Identity alone is not enough: an edge connector may declare
            # another finger with the same (ref, pad number) far from
            # this route.  Only exempt the instance that actually touches
            # one of the route's endpoints.
            return any(
                other.shape.contains(pt) or other.shape.distance(pt) <= 1e-6 for pt in terminal_pts
            )
        if terminal_ids:
            # The caller named the terminal pads, so anything else is
            # foreign copper.  Never guess: a pad within float noise of
            # an endpoint is still a real clearance violation.
            return False
        # Engine-internal audit (no terminal identities available): the
        # pad whose copper covers the route's own endpoint is the
        # terminal pad, even when its net metadata is missing.  Mere
        # proximity is not enough -- a foreign pad grazing the endpoint
        # must still be audited.
        return any(other.shape.contains(pt) for pt in terminal_pts)

    tree = STRtree([w[0] for w in world])
    auditees: list[tuple[Polygon, str | None, str]] = [(route_copper, net, "route line")]
    auditees.extend((poly, n, label) for poly, n, label, _o in displaced_copper)
    for poly, n, label in auditees:
        check_cancel(cancel, "postprocess")
        for ci, gi in enumerate(tree.query(poly.buffer(clearance))):
            if ci % 64 == 0:
                check_cancel(cancel, "postprocess")
            other_poly, other_net, other_desc, other = world[gi]
            if other_poly is poly:
                continue
            if _is_terminal_pad(other, poly):
                continue
            if n is not None and other_net is not None and n == other_net:
                continue  # same net: no DRC gap required
            d = float(poly.distance(other_poly))
            if d < clearance - 1e-9:
                raise PnsFailure(
                    f"final DRC audit: {label} comes within {d:.4f} mm of "
                    f"{other_desc} (needs {clearance} mm clearance)",
                    last_path=list(out_path),
                )


def _try_parallel_lane(
    start: tuple[float, float],
    end: tuple[float, float],
    node: ObstacleNode,
    track_width: float,
    clearance: float,
    max_offset: float = 4.0,
    step: float = 0.4,
    cancel: CancelToken | None = None,
) -> list[tuple[float, float]] | None:
    """Try a DRC-clean straight lane offset from the direct line.

    When the direct line brushes a row of solids (a THT pad column, a
    keepout strip), per-obstacle walkaround snakes through the row even
    when a parallel lane a few tenths of a millimetre off to the side is
    completely clear.  Prefer that lane: shift the whole line along the
    family axes and emit ``[start, s2, e2, end]`` — a straight hug
    instead of a zig-zag.

    The lane ALWAYS consists of 0/45/90-family segments: the end-to-end
    displacement is decomposed onto one family direction ``u`` and its
    perpendicular family normal ``v`` (``end - start = u*a + v*b``).
    The candidate is ``[start, start+v*b1, start+v*b1+u*a, end]`` — the
    two stubs run on ``v``, the main run on ``u`` — so every emitted
    angle is a family angle no matter how oblique the direct line is
    (a normal-offset lane of an arbitrary-angle line would emit
    arbitrary-angle stubs, breaking the mitered45 output contract).

    Returns the shortest clean lane (smallest ``|b1|``) or ``None`` when
    no tested offset in any family orientation keeps ``clearance``
    edge-to-edge from every obstacle.
    """
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    length = math.hypot(dx, dy)
    if length < 1e-9:
        return None
    margin = clearance + track_width / 2.0

    # Whole-line clearance check: every segment of the candidate three-
    # segment polyline ([start, s2] v-stub, [s2, e2] u-run, [e2, end]
    # v-stub) must keep the margin from all solids.
    def _lane_clear(s2: tuple[float, float], e2: tuple[float, float]) -> bool:
        lane = LineString([start, s2, e2, end])
        for oi, o in enumerate(node.obstacles()):
            if oi % 64 == 0:
                check_cancel(cancel, "walkaround")
            if o.shape is None or o.shape.is_empty:
                continue
            if float(o.shape.distance(lane)) < margin - 1e-9:
                return False
        return True

    hops = int(math.ceil(max_offset / step))
    best: list[tuple[float, float]] | None = None
    best_key = math.inf  # total polyline length (stubs + main run)
    for th in (0.0, math.pi / 4.0, math.pi / 2.0, 3.0 * math.pi / 4.0):
        ux, uy = math.cos(th), math.sin(th)
        a = dx * ux + dy * uy
        if abs(a) < 1e-9:
            continue  # no projection on this axis: lane degenerates
        vx, vy = -uy, ux  # perpendicular family normal
        b = dx * vx + dy * vy
        for i in range(-hops, hops + 1):
            off = i * step
            s2 = (start[0] + vx * off, start[1] + vy * off)
            e2 = (s2[0] + ux * a, s2[1] + uy * a)
            if not _lane_clear(s2, e2):
                continue
            # Cost = the whole lane (both v-stubs + the u-run): among
            # clean candidates the shortest path wins, so a diagonal
            # family axis is only chosen when it is genuinely shorter
            # than the axial one, not merely because its stub pair is
            # smaller.
            length = abs(off) + abs(a) + abs(b - off)
            if length < best_key:
                best_key = length
                best = [start, s2, e2, end]
    return best


def _walkaround_solids(
    path: list[tuple[float, float]],
    node: ObstacleNode,
    track_width: float,
    clearance: float,
    max_iter: int = MAX_WALKAROUND_ITER,
    frames: list[dict] | None = None,
    cancel: CancelToken | None = None,
) -> list[tuple[float, float]]:
    """Bump the path around every fixed solid until collision-free.

    Each iteration: nearest obstacle within the copper trigger distance,
    walk its hull both CW and CCW, keep the shorter result; repeat.
    Mirrors KiCad's WALKAROUND::Route single-step loop.

    ``frames`` optionally accumulates one entry per iteration
    (``{"stage", "path", "hit", "note"}``) so a failure renders as a
    process sequence, and the hit track's pinned endpoints are visible.

    The trigger mirrors the final DRC audit exactly: it fires when the
    route COPPER (the centerline buffered by half the track width, round
    caps) comes within ``clearance`` of an obstacle edge.  A bend's
    round join sweeps the copper ``width/2`` beyond the centerline, so a
    corner may violate clearance while its centerline is still clear of
    a centerline-only probe.  Because copper distance equals
    ``max(0, centerline distance - width/2)`` for round caps, every
    candidate whose copper can reach ``clearance`` sits within
    ``clearance + width/2`` of the centerline — probe there, then verify
    the closest hit against the buffered line.  If the closest candidate
    is boundary-clean (copper exactly at ``clearance``), every farther
    one is cleaner too (distance is monotone), so the loop can stop.

    The walk hull is inflated by ``clearance + width/2 + CLEARANCE_EPS``
    so a bounded line keeps strictly more than ``clearance`` edge-to-edge
    and never re-triggers the probe on the same obstacle.
    """
    pts = list(path)
    half_w = track_width / 2.0
    hull_margin = clearance + CLEARANCE_EPS + half_w
    probe = clearance + half_w
    # Oscillation guard: two obstacles that interlock (e.g. a pad whose
    # detour re-hits its own neighboring track) make greedy single-
    # obstacle walking ping-pong between the same two polylines forever.
    # Remember every visited path signature (per-segment dx/dy at viz
    # precision); revisiting one means no progress is possible — fail
    # fast instead of burning the whole ``max_iter`` budget (and the
    # caller's wall clock) on a zero-progress 2-cycle.
    seen_paths: set[tuple[tuple[int, int], ...]] = set()
    # Snap segments to 0.01 mm — the same precision the viz dump uses,
    # so a repeated signature is exactly the repeated path the frames
    # show (a coarse snap could hide real detours; a finer one could
    # fail to match two identical polylines after float noise).
    _SNAP = 0.01

    def _sig(p: list[tuple[float, float]]) -> tuple[tuple[int, int], ...]:
        return tuple(
            (round((b[0] - a[0]) / _SNAP), round((b[1] - a[1]) / _SNAP)) for a, b in zip(p, p[1:])
        )

    def _hull_for(obs: Obstacle) -> Polygon:
        """Family hull for ``obs``, keeping the terminal anchors reachable.

        A route terminal may sit exactly on the true clearance envelope
        of a foreign obstacle (a pad one pitch away, the route's own
        half-width included).  The hull margin carries CLEARANCE_EPS
        beyond that envelope, so the hull would swallow the anchor and
        ``walkaround_line`` would then project the end onto an arbitrary
        hull side -- returning a polyline that never reaches the
        requested endpoint.  The pad-replacement pass later bridges that
        gap with straight copper through the neighbour, which is exactly
        the direction-dependent ``0.0000 mm`` audit failure (#359).
        Drop the epsilon only for such a hull: at the true envelope the
        anchor lies on the hull edge (allowed, endpoint preserved).  An
        anchor genuinely inside the envelope keeps the inflated hull, so
        the walkaround cannot place it and fails loudly ("cannot walk
        around ... obstacle") instead of emitting copper; the final DRC
        audit remains the backstop.

        Known limitation: when the anchor lies on the exact envelope of
        a long thin obstacle, ``_family_hull`` keeps its rounded buffer
        (the octagon guard rejects the area ratio).  Walking the sampled
        arc chords can then cut a few micrometres inside the envelope,
        and the final audit rejects the route.  This is loud (never
        silent copper) and only affects anchors in a non-0/45° direction
        around such a hull; 0°/45° anchors ride the flat family edges and
        are routed.  Anchors that fall on the family octagon's slack --
        on the true envelope but inside the octagon, i.e. a non-0/45°
        direction -- take the inflated hull and fail likewise (measured
        at 10°/22.5°/30°; at 10° forward fails while reverse routes,
        which is pre-existing behaviour, not introduced by this fix).
        In every case the route either comes back audit-clean or fails
        loudly; it never emits silent copper.  Fixing these would need an
        arc/slack-aware hull, which is out of scope for #359.
        """
        hull = _family_hull(obs.shape, hull_margin)
        if hull.is_empty:
            return hull
        anchors = (pts[0], pts[-1])
        if not any(hull.contains(Point(*p)) for p in anchors):
            return hull
        exact = _family_hull(obs.shape, clearance + half_w)
        if exact.is_empty:
            return hull
        # ``contains`` is False for a point on the boundary, but the
        # exact envelope lands the anchor exactly on it and float noise
        # can put it a few ulps inside; treat that as on the edge (the
        # case this whole branch is for).
        if any(
            exact.contains(Point(*p)) and exact.boundary.distance(Point(*p)) > 1e-9 for p in anchors
        ):
            return hull  # anchor genuinely inside the clearance envelope
        return exact

    seen_paths.add(_sig(pts))
    for it in range(max_iter):
        check_cancel(cancel, "walkaround")
        hit = node.nearest(pts, dfence=probe)
        if frames is not None:
            frames.append(
                {
                    "stage": f"walk-iter-{it:02d}",
                    "path": list(pts),
                    "hit": f"{hit.obstacle.kind} {hit.obstacle.ref or hit.obstacle.net or ''}".strip()
                    if hit is not None
                    else None,
                    "note": f"walkaround iteration {it}",
                    # The obstacle set the engine actually consults at
                    # this iteration (movable tracks excluded after
                    # promote rounds) — the dump renders THESE, not the
                    # static board model, so a hit is attributable.
                    "obstacles": list(node.obstacles()),
                }
            )
        if hit is None:
            return pts
        if (
            LineString(pts).buffer(half_w, cap_style="round").distance(hit.obstacle.shape)
            >= clearance - 1e-9
        ):
            return pts  # closest candidate is boundary-clean: all are clean
        obs = hit.obstacle
        # Obstacle shape already carries its own half-width; add the
        # route half-width + clearance so the walked line gets DRC margin.
        # The hull is snapped onto the 0/45/90 family (outer octagon):
        # walking family edges yields family-only segments, so no
        # arbitrary-angle chords remain on the detour.
        hull = _hull_for(obs)
        if hull.is_empty:
            raise PnsFailure(
                f"obstacle {obs.kind} has an empty hull",
                last_path=list(pts),
                last_hit=f"{obs.kind} {obs.ref or obs.net or ''}".strip(),
                frames=frames,
            )
        best: list[tuple[float, float]] | None = None
        for cw in (True, False):
            try:
                walked = walkaround_line(pts, hull, cw=cw, cancel=cancel)
            except WalkFailure:
                continue
            if best is None or _path_len(walked) < _path_len(best):
                best = walked
        if best is None:
            raise PnsFailure(
                f"cannot walk around {obs.kind} obstacle {obs.ref}",
                last_path=list(pts),
                last_hit=f"{obs.kind} {obs.ref or obs.net or ''}".strip(),
                frames=frames,
            )
        pts = best
        # Oscillation guard: if this iteration's walk produced a polyline
        # identical (at viz precision) to one we already emitted, the two
        # obstacles interlock — walking around A detours into B and
        # walking around B detours back into A.  Greedy single-obstacle
        # walking can never leave that 2-cycle, so fail now instead of
        # burning the remaining ``max_iter`` budget on the same two
        # paths (mirrors the pad↔track ping-pong the viz frames show).
        if _sig(pts) in seen_paths:
            raise PnsFailure(
                "walkaround oscillating between the same polylines "
                "(two obstacles interlock; no progress possible)",
                last_path=list(pts),
                last_hit=f"{obs.kind} {obs.ref or obs.net or ''}".strip(),
                frames=frames,
            )
        seen_paths.add(_sig(pts))
    hit = node.nearest(pts, dfence=probe)
    raise PnsFailure(
        f"walkaround did not converge in {max_iter} iterations",
        last_path=list(pts),
        last_hit=f"{hit.obstacle.kind} {hit.obstacle.ref or hit.obstacle.net or ''}".strip()
        if hit is not None
        else None,
        frames=frames,
    )


def _visibility_detour(
    start: tuple[float, float],
    end: tuple[float, float],
    node: ObstacleNode,
    track_width: float,
    clearance: float,
    frames: list[dict] | None = None,
    board_limit: Polygon | None = None,
    cancel: CancelToken | None = None,
) -> list[tuple[float, float]] | None:
    """Multi-bend detour via the visibility graph.

    Lane probes a straight parallel offset; walkaround hugs one obstacle
    at a time.  Both are single-context searches: when the direct line
    is blocked by a *cluster* (a THT pad column, a bundle of parallel
    tracks), the free lane may lie around the whole cluster, not just
    beside the surface of the nearest member, and neither search looks
    there.  The visibility graph over ``node``'s obstacles — every
    obstacle-family hull, connected by clear-of-obstacles segments —
    finds the global geometric shortest path with any number of bends.

    The graph is built over the family-hull octagons (``margin =
    clearance + width/2``), so every graph edge is already DRC-clean:
    vertices sit at the hull (which carries the route margin) and edges
    are the straight runs between them that cross no hull.  Octagon
    vertices are 0/45/90-family so the detour is family-only, exactly
    like the walkaround hulls.  Returns the polyline ``[start, ..., end]``
    or ``None`` when the graph has no start→end connection (start/end in
    different connected components — a genuine enclosure).
    """
    from kcaa.router.world_model import Obstacle as _Obstacle

    margin = clearance + CLEARANCE_EPS + track_width / 2.0
    try:
        obs = node.obstacles()
    except Exception:
        return None
    layers: dict[str, None] = {}
    for o in obs:
        for l in o.layers:
            layers[l] = None
    if not layers:
        return None
    # The engine runs one layer at a time; if a stray obstacle carries a
    # foreign layer the graph builder would filter it out anyway.
    layer = next(iter(layers))
    hulls: list[_Obstacle] = []
    for o in obs:
        if o.shape is None or o.shape.is_empty:
            continue
        hull = _family_hull(o.shape, margin)
        if hull.is_empty:
            continue
        hulls.append(
            _Obstacle(
                shape=hull,
                layers=frozenset({layer}),
                net=None,  # graph builder treats net-carrying solids as "route" copper
                kind=o.kind,
            )
        )
    if not hulls:
        return None
    graph = build_visibility_graph(
        hulls,
        [layer],
        start,
        end,
        start_layer=layer,
        end_layer=layer,
        board_limit=board_limit,
        cancel=cancel,
    )
    ids = graph.shortest_path(0, 1, cancel=cancel)
    if not ids:
        return None
    pts = [(graph.nodes[i].x, graph.nodes[i].y) for i in ids]
    # A detour must actually detour: a direct sightline would have been
    # caught by ``direct_blocked``/walkaround; if the graph still yields
    # the two-point skeleton (start,end) it means the direct line is
    # clear under the graph's hull metric but not ours — reject.
    if len(pts) <= 2:
        return None
    if frames is not None:
        frames.append(
            {
                "stage": f"vis-graph-{len(frames):02d}",
                "path": list(pts),
                "hit": None,
                "note": f"visibility-graph detour ({len(pts)} pts)",
                "obstacles": list(obs),
            }
        )
    return pts


def _path_len(pts: Sequence[tuple[float, float]]) -> float:
    return sum((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2 for a, b in zip(pts, pts[1:])) ** 0.5


def _rect_medians(
    poly,
) -> tuple[tuple[float, float], tuple[float, float], float, float] | None:
    """Long and short axis of a 4-vertex rect.

    Returns ``((a_long, b_long), long_len, short_len)`` — the endpoints
    of the long median (which is the track centerline) and both axis
    lengths.  Works for axis-aligned and oriented rectangles regardless
    of vertex winding."""
    coords = list(poly.exterior.coords)[:-1]
    if len(coords) != 4:
        return None
    medians: list[tuple[float, float, float, float, float]] = []
    for i in range(2):
        a1, b1 = coords[i], coords[(i + 1) % 4]
        a2, b2 = coords[(i + 2) % 4], coords[(i + 3) % 4]
        m1 = ((a1[0] + b1[0]) / 2.0, (a1[1] + b1[1]) / 2.0)
        m2 = ((a2[0] + b2[0]) / 2.0, (a2[1] + b2[1]) / 2.0)
        d = math.hypot(m2[0] - m1[0], m2[1] - m1[1])
        medians.append((m1[0], m1[1], m2[0], m2[1], d))
    medians.sort(key=lambda m: m[4], reverse=True)
    m_long = medians[0]
    m_short = medians[1]
    return (
        (m_long[0], m_long[1]),
        (m_long[2], m_long[3]),
        m_long[4],
        m_short[4],
    )


def _track_centerline(poly) -> list[tuple[float, float]] | None:
    """Centerline of a track-obstacle rect (long axis endpoints), or
    None if the shape is not a simple 4-vertex rectangle (e.g. arcs) or
    the axis is ambiguous (near-square)."""
    if poly is None or poly.is_empty or len(poly.exterior.coords) != 5:
        return None
    med = _rect_medians(poly)
    if med is None:
        return None
    a, b, long_len, short_len = med
    if long_len <= 0.0 or short_len / long_len > 0.8:
        return None  # near-square: direction is not well-defined
    return [a, b]


def _track_width(poly) -> float:
    """Track width of a rect obstacle: the short axis length."""
    med = _rect_medians(poly)
    if med is None:
        return 0.0
    _, _, _, short = med
    return short
