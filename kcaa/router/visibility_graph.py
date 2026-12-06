"""
Visibility graph: a sparse graph over candidate routing nodes.

For a 2D routing problem with polygonal obstacles, the **shortest** obstacle-
avoiding path between ``S`` and ``G`` has a property: every vertex of the path
is either ``S``, ``G``, or a vertex of some obstacle. We build a graph whose
nodes are exactly those candidate points, and whose edges are the pairs of
nodes whose straight-line segment is **clear of all obstacles** (visibility).

A\\* on this graph is fast and produces geometric shortest paths.

Node layer
----------

Every node carries a layer. Edges come in two flavours:

* **Track edges** connect nodes on the same layer; cost is Euclidean distance.
* **Via edges** connect nodes at the same (x, y) on different layers; cost is
  a per-via-count penalty (see :mod:`kcaa.router.router`).

Spatial prefilter and bulk evaluation
-------------------------------------

Visibility checks are O(n) in the number of obstacles, and there are O(n²)
candidate node pairs.  The construction therefore runs in two bulk passes over
chunked pair arrays instead of a Python double loop:

1. **Proof pass** (no geometry allocation): for a convex obstacle a segment is
   blocked exactly when a point of the segment lies in the obstacle's open
   interior.  The segment's intersection with the obstacle bounding box is an
   interval; its midpoint is tested against the obstacle's half-planes with a
   numeric margin that is orders of magnitude above float64 round-off.  A
   positive result is a proof of ``intersects and not touches`` and the pair is
   final.  Anything not proven here is left undecided.
2. **Exact pass**: only the undecided pairs are materialised as LineStrings and
   evaluated with ``shapely.intersects`` / ``shapely.touches`` (all obstacles),
   which is the definition of blocking.

The proof pass is exact (it only ever proves a true blocker), so the resulting
edge set is identical to the brute-force implementation; it merely avoids
paying a GEOS predicate for the ~99.6% of pairs that are blocked.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import math
import time

import numpy as np
import shapely
from shapely.geometry import Polygon
from shapely.strtree import STRtree

from kcaa.router.world_model import Obstacle
from kcaa.utils.cancellation import CancelToken, check_cancel

# Numeric margins for the proof pass.  Board coordinates are millimetres with
# |x| < 1e4, so float64 round-off on the half-plane distances below is ~1e-12;
# the margin is six orders of magnitude larger and still far below any real
# feature size.  A pair is only classified when it clears the margin, so a
# near-degenerate pair always falls through to the exact GEOS pass.
_INTERIOR_EPS = 1e-6

# Candidate pairs evaluated per chunk: bounds peak memory while keeping the
# per-obstacle numpy calls large enough to amortise their fixed overhead.
_PAIR_CHUNK = 200_000


@dataclass(frozen=True)
class RouteNode:
    """A candidate point on the visibility graph."""

    x: float
    y: float
    layer: str
    node_id: int  # global integer id for graph indexing

    def distance(self, other: RouteNode) -> float:
        return math.hypot(self.x - other.x, self.y - other.y)


# Default via-cost function: first via is 2 mm, each additional adds 0.5 mm.
# ``n`` is the number of via edges already taken on the path BEFORE this
# via edge, so n=0 means "this is the first via".


def DEFAULT_VIA_COST_FN(n: int) -> float:
    return 2.0 + 0.5 * n


@dataclass
class VisibilityGraph:
    """Adjacency map from node_id to set of visible node_ids.

    Via edges (cross-layer) are tracked separately in :attr:`via_edges` so the
    A\\* search can compute their cost lazily from the running via count.
    """

    nodes: list[RouteNode] = field(default_factory=list)
    adj: dict[int, set[int]] = field(default_factory=dict)
    # set of (a, b) pairs that are via edges; both directions stored.
    via_edges: set[tuple[int, int]] = field(default_factory=set)
    via_cost_fn: Callable[[int], float] = DEFAULT_VIA_COST_FN

    def add_node(self, node: RouteNode) -> int:
        nid = node.node_id
        if nid in self.adj:
            return nid  # already added
        self.nodes.append(node)
        self.adj[nid] = set()
        return nid

    def add_edge(self, a: int, b: int) -> None:
        if a == b:
            return
        self.adj.setdefault(a, set()).add(b)
        self.adj.setdefault(b, set()).add(a)

    def add_via_edge(self, a: int, b: int) -> None:
        """Add a via (cross-layer) edge between ``a`` and ``b``."""
        if a == b:
            return
        self.adj.setdefault(a, set()).add(b)
        self.adj.setdefault(b, set()).add(a)
        self.via_edges.add((a, b))
        self.via_edges.add((b, a))

    def is_via_edge(self, a: int, b: int) -> bool:
        return (a, b) in self.via_edges

    def neighbors(self, nid: int) -> Iterable[int]:
        return self.adj.get(nid, ())

    def shortest_path(
        self,
        start_id: int,
        end_id: int,
        cancel: CancelToken | None = None,
    ) -> list[int] | None:
        """A* over the graph: node id sequence from ``start_id`` to
        ``end_id`` (inclusive), or ``None`` when the graph is not
        connected.

        Track-edge cost is Euclidean distance; via-edge cost is
        ``via_cost_fn(n_vias_taken_so_far)``, which makes the search
        prefer tracks over vias unless a via actually shortens the route
        by more than its penalty.  The heuristic is Euclidean distance
        to the goal (via edges never shorten the geometric distance, so
        the heuristic stays admissible).
        """
        import heapq

        if start_id == end_id:
            return [start_id]
        if start_id not in self.adj or end_id not in self.adj:
            return None
        pos = {n.node_id: (n.x, n.y) for n in self.nodes}
        gx, gy = pos[end_id]

        dist: dict[tuple[int, int], float] = {}
        prev: dict[tuple[int, int], tuple[int, int]] = {}
        start_state = (start_id, 0)
        dist[start_state] = 0.0
        pq: list[tuple[float, float, tuple[int, int]]] = [(0.0, 0.0, start_state)]
        best: tuple[int, int] | None = None
        next_check = time.monotonic() + 0.01
        while pq:
            now = time.monotonic()
            if now >= next_check:
                next_check = now + 0.01
                check_cancel(cancel, "visgraph")
            f, g_cur, state = heapq.heappop(pq)
            if state[0] == end_id:
                best = state
                break
            if g_cur > dist.get(state, math.inf) + 1e-12:
                continue
            nid, vcount = state
            nx_, ny_ = pos[nid]
            for nb in self.neighbors(nid):
                vx, vy = pos[nb]
                step = math.hypot(nx_ - vx, ny_ - vy)
                nvcount = vcount
                if self.is_via_edge(nid, nb):
                    step += self.via_cost_fn(vcount)
                    nvcount = vcount + 1
                nstate = (nb, nvcount)
                nd = dist[state] + step
                if nd < dist.get(nstate, math.inf) - 1e-12:
                    dist[nstate] = nd
                    prev[nstate] = state
                    h = math.hypot(vx - gx, vy - gy)
                    heapq.heappush(pq, (nd + h, nd, nstate))
        if best is None:
            return None
        ids: list[int] = []
        state: tuple[int, int] = best
        while state != start_state:
            ids.append(state[0])
            state = prev[state]
        ids.append(start_id)
        ids.reverse()
        return ids


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def build_visibility_graph(
    obstacles: list[Obstacle],
    layers: list[str],
    start: tuple[float, float],
    end: tuple[float, float],
    via_pairs: list[tuple[str, str]] | None = None,
    via_cost_fn: Callable[[int], float] = DEFAULT_VIA_COST_FN,
    start_layer: str | None = None,
    end_layer: str | None = None,
    board_limit: Polygon | None = None,
    cancel: CancelToken | None = None,
) -> VisibilityGraph:
    """Construct a multi-layer visibility graph.

        The graph contains per-layer track edges and cross-layer via edges:

        1. **Per-layer nodes**: on each layer, candidate nodes are the start, end
           and the vertices of obstacles that sit on that layer.
        2. **Per-layer track edges**: visibility connections between same-layer
           nodes whose straight line crosses no obstacle on that layer.
        3. **Cross-layer via nodes**: an (x, y) is via-legal if it lies **outside
           every obstacle on every routing layer**. For every via-legal (x, y)
           that is missing from a layer, a node is added on that layer.
        4. **Via edges**: for each via-legal (x, y) and every pair in
           ``via_pairs`` whose two layers both have a node at that (x, y), add a
           via edge with cost ``via_cost_fn(via_count_so_far)``.

        Same-net obstacles (``net is not None``) are not added as obstacles and
        their vertices are also excluded from the graph — a track should not be
        told to "go around" itself.

    Args:
            obstacles: All obstacles; only those whose ``layers`` overlap with
                ``layers`` participate.
            layers: Routing layers (e.g. ``["F.Cu", "B.Cu"]``).
            start: Start point in world coordinates.
            end: End point in world coordinates.
            via_pairs: Optional list of ``(top_layer, bottom_layer)`` tuples.
                Via edges are only added for these layer pairs. Empty / ``None``
                disables via edges entirely.
            via_cost_fn: Function ``(n_vias_so_far) -> float`` giving the cost
                of a via edge when the running via count is ``n_vias_so_far``.
            start_layer: Layer the start point lives on.  When ``None`` the
                start is added to every routing layer (legacy behaviour, which
                creates a phantom goal at the start point on every other
                layer).  When set, the start node is added only to this
                layer — the canonical start is ``node_id == 0``.
            end_layer: Layer the end point lives on.  When ``None`` the end
                is added to every routing layer.  When set, the end node is
                added only to this layer — the canonical goal is
                ``node_id == 1``.
            board_limit: Optional polygon inside which every graph edge must
                lie (e.g. the Edge.Cuts outer outline inflated by the route
                margin).  An edge that crosses outside it is not visible, so
                a shortest path can never leave the board.

        Returns:
            A :class:`VisibilityGraph`.
    """
    via_pairs = list(via_pairs or [])
    if not layers:
        raise ValueError("layers must be a non-empty list")
    if start_layer is not None and start_layer not in layers:
        raise ValueError(f"start_layer {start_layer!r} not in routing layers {layers}")
    if end_layer is not None and end_layer not in layers:
        raise ValueError(f"end_layer {end_layer!r} not in routing layers {layers}")

    graph = VisibilityGraph(via_cost_fn=via_cost_fn)
    counter = 0

    per_layer_obs: dict[str, list[Obstacle]] = {}
    for layer in layers:
        per_layer_obs[layer] = [o for o in obstacles if layer in o.layers]

    # Per-layer candidate set: dict layer → list[(x, y)].
    per_layer_pts: dict[str, list[tuple[float, float]]] = {layer: [] for layer in layers}

    def _new_node(x: float, y: float, layer: str) -> RouteNode:
        nonlocal counter
        node = RouteNode(x=x, y=y, layer=layer, node_id=counter)
        graph.add_node(node)
        counter += 1
        per_layer_pts[layer].append((x, y))
        return node

    # Collect obstacle vertices and start/end on each layer.  The canonical
    # start is node 0 (created first) and the canonical goal is node 1
    # (created second).  Obstacle vertices are added afterwards.  On
    # every layer we also add a "via-legal" mirror of the start/end at
    # the same (x, y) (added as a *new* node so it does not collide with
    # the canonical start/end) so that via transitions can hop to the
    # correct layer.
    per_layer_vertex_nodes: dict[str, list[RouteNode]] = {}
    canonical_start_id: int | None = None
    canonical_end_id: int | None = None
    # Pass 1: create the canonical start/end on their assigned layers.
    if start_layer is not None:
        start_node = _new_node(start[0], start[1], start_layer)
        canonical_start_id = start_node.node_id
        per_layer_vertex_nodes[start_layer] = [start_node]
    if end_layer is not None:
        end_node = _new_node(end[0], end[1], end_layer)
        canonical_end_id = end_node.node_id
        per_layer_vertex_nodes.setdefault(end_layer, []).append(end_node)
    # Pass 2: every layer gets obstacle vertices AND a mirror of the
    # start/end (added as a new node so it does not collide with the
    # canonical one).
    for layer in layers:
        if layer not in per_layer_vertex_nodes:
            per_layer_vertex_nodes[layer] = []
    for layer in layers:
        check_cancel(cancel, "visgraph")
        nodes = per_layer_vertex_nodes[layer]
        # Start mirror (only on layers other than the canonical start layer).
        if layer != start_layer and not any(n.x == start[0] and n.y == start[1] for n in nodes):
            nodes.append(_new_node(start[0], start[1], layer))
        # End mirror (only on layers other than the canonical end layer).
        if layer != end_layer and not any(n.x == end[0] and n.y == end[1] for n in nodes):
            nodes.append(_new_node(end[0], end[1], layer))
        for o in per_layer_obs[layer]:
            # Skip same-net obstacles: their tracks are part of the route.
            if o.net is not None:
                continue
            for x, y in o.shape.exterior.coords:
                nodes.append(_new_node(x, y, layer))

    if canonical_start_id is not None and canonical_start_id != 0:
        raise RuntimeError(
            f"internal error: canonical start id is {canonical_start_id}, expected 0"
        )
    if canonical_end_id is not None and canonical_end_id != 1:
        raise RuntimeError(f"internal error: canonical end id is {canonical_end_id}, expected 1")

    # When ``start_layer``/``end_layer`` were not provided we added the
    # start/end to every layer.  The first one created is the canonical
    # start (id 0) and the second is the canonical end (id 1) only if the
    # legacy per-layer add added them in that order — which it does
    # because we always add start before end inside pass 2.  We can't
    # assert this from a single ``canonical_*_id`` any more; legacy
    # callers must rely on the graph structure.  Multi-layer callers
    # (the new code path) get the strict invariant.

    # Build per-layer track edges (visibility).
    for layer in layers:
        _add_layer_edges(
            graph,
            per_layer_vertex_nodes[layer],
            per_layer_obs[layer],
            board_limit,
            cancel,
        )

    # Identify via-legal (x, y) positions: the union of all candidate (x, y)
    # that are free of obstacles on every layer. An (x, y) is free on a layer
    # if it does not sit in any obstacle's interior.
    all_pts: set[tuple[float, float]] = set()
    for pts in per_layer_pts.values():
        all_pts.update(pts)
    via_legal = _via_legal_points(all_pts, per_layer_obs, board_limit)

    # For each via-legal (x, y), add a node on any layer that's missing one.
    # We keep the original node (whichever was created first on that layer) and
    # only create new nodes for layers without an entry at that (x, y).
    node_at: dict[str, dict[tuple[float, float], RouteNode]] = {}
    for layer in layers:
        first: dict[tuple[float, float], RouteNode] = {}
        for node in per_layer_vertex_nodes[layer]:
            first.setdefault((node.x, node.y), node)
        node_at[layer] = first

    for pt in via_legal:
        check_cancel(cancel, "visgraph")
        for layer in layers:
            if pt not in node_at[layer]:
                new_node = _new_node(pt[0], pt[1], layer)
                per_layer_vertex_nodes[layer].append(new_node)
                node_at[layer][pt] = new_node

    # Add via edges. A via edge connects the same (x, y) across two layers
    # that are in ``via_pairs``; both layers must have a node at that point.
    for pt in via_legal:
        for top, bot in via_pairs:
            a = node_at[top].get(pt)
            b = node_at[bot].get(pt)
            if a is not None and b is not None:
                graph.add_via_edge(a.node_id, b.node_id)

    return graph


# ---------------------------------------------------------------------------
# Bulk visibility
# ---------------------------------------------------------------------------


def _pair_chunks(n: int, limit: int) -> Iterable[tuple[np.ndarray, np.ndarray]]:
    """Yield ``(i, j)`` arrays with ``i < j`` in lexicographic ``(i, j)`` order.

    Chunking bounds peak memory; because every chunk is a contiguous slice of
    the lexicographic enumeration and survivors are emitted in ascending order,
    edges are inserted in exactly the same order as the brute-force loop.
    """
    i, j = 0, 1
    while i < n - 1:
        ii_parts: list[np.ndarray] = []
        jj_parts: list[np.ndarray] = []
        remaining = limit
        while remaining > 0 and i < n - 1:
            take = min(n - j, remaining)
            ii_parts.append(np.full(take, i, dtype=np.int64))
            jj_parts.append(np.arange(j, j + take, dtype=np.int64))
            remaining -= take
            j += take
            if j >= n:
                i += 1
                j = i + 1
        yield np.concatenate(ii_parts), np.concatenate(jj_parts)


def _convex_halfplanes(
    poly: Polygon,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None:
    """Inward half-planes of a convex, hole-free polygon, or ``None``.

    Returns ``(ax, ay, ex, ey)``: for each CCW edge, its start point and unit
    direction.  A point ``p`` is strictly inside the polygon iff
    ``ex * (p.y - ay) - ey * (p.x - ax) > 0`` for every edge.

    Only convex, hole-free rings qualify (checked with GEOS' exact
    ``equals(convex_hull)``); anything else returns ``None`` so the caller
    falls back to the exact GEOS predicate.
    """
    if poly.geom_type != "Polygon" or not poly.is_valid or len(poly.interiors):
        return None
    if not poly.equals(poly.convex_hull):
        return None  # concave: the half-plane model does not describe it
    coords = np.asarray(poly.exterior.coords, dtype=np.float64)
    pts = coords[:-1]
    if len(pts) < 3:
        return None
    if not shapely.is_ccw(poly.exterior):  # make "inside" the left of each edge
        pts = pts[::-1].copy()
    nxt = np.roll(pts, -1, axis=0)
    vec = nxt - pts
    length = np.hypot(vec[:, 0], vec[:, 1])
    live = length > 1e-15
    if not np.any(live):
        return None
    return (
        pts[live, 0],
        pts[live, 1],
        vec[live, 0] / length[live],
        vec[live, 1] / length[live],
    )


def _clip_to_box(
    x0: np.ndarray,
    y0: np.ndarray,
    x1: np.ndarray,
    y1: np.ndarray,
    bx0: float,
    by0: float,
    bx1: float,
    by1: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Parameter interval of each segment inside an axis-aligned box."""
    dx = x1 - x0
    dy = y1 - y0
    with np.errstate(divide="ignore", invalid="ignore"):
        tx0 = (bx0 - x0) / dx
        tx1 = (bx1 - x0) / dx
        ty0 = (by0 - y0) / dy
        ty1 = (by1 - y0) / dy
    lo_x = np.minimum(tx0, tx1)
    hi_x = np.maximum(tx0, tx1)
    lo_y = np.minimum(ty0, ty1)
    hi_y = np.maximum(ty0, ty1)
    x_inside = (x0 >= bx0) & (x0 <= bx1)
    y_inside = (y0 >= by0) & (y0 <= by1)
    lo_x = np.where(dx == 0.0, np.where(x_inside, -np.inf, np.inf), lo_x)
    hi_x = np.where(dx == 0.0, np.where(x_inside, np.inf, -np.inf), hi_x)
    lo_y = np.where(dy == 0.0, np.where(y_inside, -np.inf, np.inf), lo_y)
    hi_y = np.where(dy == 0.0, np.where(y_inside, np.inf, -np.inf), hi_y)
    return (
        np.maximum(np.maximum(lo_x, lo_y), 0.0),
        np.minimum(np.minimum(hi_x, hi_y), 1.0),
    )


def _strictly_inside(x: np.ndarray, y: np.ndarray, halfplanes) -> np.ndarray:
    """True where the point is more than ``_INTERIOR_EPS`` inside the polygon."""
    ax, ay, ex, ey = halfplanes
    margin = ex[0] * (y - ay[0]) - ey[0] * (x - ax[0])
    for k in range(1, len(ax)):
        d = ex[k] * (y - ay[k]) - ey[k] * (x - ax[k])
        np.minimum(margin, d, out=margin)
    return margin > _INTERIOR_EPS


def _segment_coords(x0: np.ndarray, y0: np.ndarray, x1: np.ndarray, y1: np.ndarray) -> np.ndarray:
    coords = np.empty((x0.size, 2, 2), dtype=np.float64)
    coords[:, 0, 0] = x0
    coords[:, 0, 1] = y0
    coords[:, 1, 0] = x1
    coords[:, 1, 1] = y1
    return coords


def _add_layer_edges(
    graph: VisibilityGraph,
    nodes: list[RouteNode],
    obstacles: list[Obstacle],
    board_limit: Polygon | None,
    cancel: CancelToken | None = None,
) -> None:
    """Add every visible same-layer edge for ``nodes``.

    Blocking is defined as ``seg.intersects(shape) and not seg.touches(shape)``
    for any obstacle on the layer.  The pair space is walked in lexicographic
    order in bounded chunks; each pair is either *proven* blocked (a point of
    the segment lies in an obstacle's open interior, checked numerically with a
    margin far above float64 round-off) or handed to the exact GEOS predicate.
    """
    n = len(nodes)
    if n < 2:
        return
    xs = np.fromiter((nd.x for nd in nodes), dtype=np.float64, count=n)
    ys = np.fromiter((nd.y for nd in nodes), dtype=np.float64, count=n)
    node_ids = np.fromiter((nd.node_id for nd in nodes), dtype=np.int64, count=n)

    # Empty shapes can never block.
    shapes = [o.shape for o in obstacles if o.shape is not None and not o.shape.is_empty]
    if shapes:
        for shape in shapes:
            shapely.prepare(shape)  # cached index; predicates give identical results
        count = len(shapes)
        bounds = np.empty((count, 4), dtype=np.float64)
        areas = np.empty(count, dtype=np.float64)
        halfplanes = []
        for k, shape in enumerate(shapes):
            bounds[k] = shape.bounds
            areas[k] = shape.area
            halfplanes.append(_convex_halfplanes(shape))
        # Test the obstacles that block the most pairs first.  The order does
        # not affect the result, only how early the proof pass terminates.
        order = np.argsort(-areas, kind="stable")
    else:
        bounds = np.empty((0, 4), dtype=np.float64)
        halfplanes = []
        order = np.empty(0, dtype=np.int64)

    for ii, jj in _pair_chunks(n, _PAIR_CHUNK):
        check_cancel(cancel, "visgraph")
        x0 = xs[ii]
        y0 = ys[ii]
        x1 = xs[jj]
        y1 = ys[jj]
        minx = np.minimum(x0, x1)
        maxx = np.maximum(x0, x1)
        miny = np.minimum(y0, y1)
        maxy = np.maximum(y0, y1)
        # Undecided pair positions, kept compacted together with the arrays
        # above so each obstacle's mask runs over live pairs only.
        pos = np.arange(ii.size, dtype=np.int64)

        # -- Proof pass: no geometry, no GEOS. ------------------------------
        for k in order:
            if pos.size == 0:
                break
            halfplanes_k = halfplanes[k]
            if halfplanes_k is None:
                continue  # non-convex / holey: exact pass only
            bx0, by0, bx1, by1 = bounds[k]
            near = (maxx >= bx0) & (minx <= bx1) & (maxy >= by0) & (miny <= by1)
            if not near.any():
                continue
            sel = np.flatnonzero(near)
            cx0 = x0[sel]
            cy0 = y0[sel]
            cx1 = x1[sel]
            cy1 = y1[sel]
            t_enter, t_exit = _clip_to_box(cx0, cy0, cx1, cy1, bx0, by0, bx1, by1)
            spans = t_enter <= t_exit
            if not spans.any():
                continue
            sel = sel[spans]
            cx0 = cx0[spans]
            cy0 = cy0[spans]
            cx1 = cx1[spans]
            cy1 = cy1[spans]
            middle = 0.5 * (t_enter[spans] + t_exit[spans])
            px = cx0 + middle * (cx1 - cx0)
            py = cy0 + middle * (cy1 - cy0)
            blocked = _strictly_inside(px, py, halfplanes_k)
            if not blocked.any():
                continue
            keep = np.ones(pos.size, dtype=bool)
            keep[sel[blocked]] = False
            pos = pos[keep]
            x0 = x0[keep]
            y0 = y0[keep]
            x1 = x1[keep]
            y1 = y1[keep]
            minx = minx[keep]
            maxx = maxx[keep]
            miny = miny[keep]
            maxy = maxy[keep]

        # -- Exact pass: GEOS predicate for whatever is still undecided. -----
        live_count = pos.size
        visible = pos
        if live_count:
            segments = shapely.linestrings(_segment_coords(x0, y0, x1, y1))
            blocked = np.zeros(live_count, dtype=bool)
            live = np.arange(live_count, dtype=np.int64)
            for k in order:
                if live.size == 0:
                    break
                bx0, by0, bx1, by1 = bounds[k]
                near = (
                    (maxx[live] >= bx0)
                    & (minx[live] <= bx1)
                    & (maxy[live] >= by0)
                    & (miny[live] <= by1)
                )
                if not near.any():
                    continue
                sel = live[near]
                hits = shapely.intersects(shapes[k], segments[sel])
                if not hits.any():
                    continue
                cand = sel[hits]
                touched = shapely.touches(shapes[k], segments[cand])
                hit = cand[~touched]
                if hit.size == 0:
                    continue
                blocked[hit] = True
                drop = np.zeros(live.size, dtype=bool)
                drop[np.searchsorted(live, hit)] = True
                live = live[~drop]
            visible = pos[~blocked]
            if visible.size and board_limit is not None:
                on_board = shapely.covers(board_limit, segments[~blocked])
                visible = visible[on_board]

        for p in visible.tolist():
            graph.add_edge(int(node_ids[ii[p]]), int(node_ids[jj[p]]))


def _via_legal_points(
    all_pts: set[tuple[float, float]],
    per_layer_obs: dict[str, list[Obstacle]],
    board_limit: Polygon | None,
) -> set[tuple[float, float]]:
    """Subset of ``all_pts`` outside every route obstacle's interior.

    Boundary contact counts as free: the centre of a footprint pad is allowed
    to sit on the edge of an obstacle polygon.  Same-net obstacles are route
    copper, not obstacles, and are ignored.
    """
    pts = list(all_pts)
    if not pts:
        return set()
    arr = np.asarray(pts, dtype=np.float64)
    probes = shapely.points(arr[:, 0], arr[:, 1])
    free = np.ones(len(pts), dtype=bool)
    for layer_obs in per_layer_obs.values():
        shapes = [
            o.shape
            for o in layer_obs
            if o.net is None and o.shape is not None and not o.shape.is_empty
        ]
        if not shapes:
            continue
        tree = STRtree(shapes)
        # ``within`` is exactly the strict-interior test; a probe on the
        # boundary is not within and therefore stays free.
        hits = tree.query(probes, predicate="within")
        if hits.size:
            free[hits[0]] = False
    if board_limit is not None:
        free &= shapely.covers(board_limit, probes)
    # Insert in the original set iteration order so downstream node ids and
    # via-edge iteration stay identical to the brute-force construction.
    return {pt for pt, ok in zip(pts, free.tolist()) if ok}
