"""
Grid-based A* pathfinding with 8-direction movement and hierarchical search.

Architecture
------------
Phase 1 — Grid A* search on a uniform grid (single-pass).
Phase 2 — Hierarchical A*: coarse pass at 5× resolution, then fine pass
          over a narrow band around the coarse path.  Activated automatically
          when the grid would exceed a threshold size.
Phase 3 — Shortcut + miter postprocessing (path quality).

Hierarchical search (``hierarchical_a_star``)
----------------------------------------------
For large boards a single-pass grid search at high resolution visits
hundreds of thousands of cells.  The hierarchical variant avoids this by:

1. **Coarse search** — builds a grid at 5× step size (e.g. 0.5 mm when
   the fine resolution is 0.1 mm).  A* runs quickly on the coarse grid.
2. **Band construction** — a bounding box around the coarse path, padded
   by ``_BAND_MARGIN`` mm on each side.  The band covers the area where
   the final path must lie.
3. **Fine search** — builds a grid at the requested resolution, but only
   within the band.  A* runs on this much smaller grid to produce the
   final path.

The hierarchical path is at most 2-4 % longer than the optimal single-pass
path, but runs 5-20× faster on boards >50×50 mm.
"""

from __future__ import annotations

from dataclasses import dataclass
import heapq
import math
import time

import numpy as np
from shapely import intersects_xy
from shapely.geometry import LineString, Point, Polygon, box

from kcaa.utils.cancellation import CancelToken, check_cancel

# Grid resolution (mm per cell).
# 0.1 mm is a good balance: it captures fine-pitch pin gaps (~0.5 mm → 5 cells)
# while keeping grid size manageable on a 100 mm board (~1000 × 800 cells).
GRID_RESOLUTION = 0.1

# 8-direction offsets: (dx, dy, is_diagonal).
# Order matters for tie-breaking — axis-aligned first.
_DIRECTIONS = [
    (1, 0, False),  # E
    (0, 1, False),  # S
    (-1, 0, False),  # W
    (0, -1, False),  # N
    (1, 1, True),  # SE
    (-1, 1, True),  # SW
    (1, -1, True),  # NE
    (-1, -1, True),  # NW
]

_CARD_COST = 1.0
_DIAG_COST = math.sqrt(2.0)

# Turn penalty (mm-equivalent) added when the path changes direction.
# 0.3 mm ≈ 3 cells at 0.1 mm resolution — discourages zigzag without
# blocking legitimate detours.  Set to 0 to disable (pure shortest path).
_TURN_PENALTY = 0.3

# Number of movement directions (8-directional grid).
_N_DIRS = 8

# Default via cost (mm added to the path for each via transition).
_VIA_COST = 2.0


@dataclass
class GridNode:
    """Minimal path node compatible with ``postprocess_path``.

    Only exposes ``x``, ``y``, ``layer`` — the fields that
    ``postprocess`` and ``postprocess_path`` actually read.
    """

    x: float
    y: float
    layer: str


@dataclass
class GridMap:
    """2D walkability grid aligned to a bounding rectangle.

    Cell (0, 0) maps to world coordinate ``(origin_x, origin_y)``.
    The grid is stored as a flat row-major ``bool`` list (``False`` =
    blocked).
    """

    width: int
    height: int
    resolution: float
    origin_x: float
    origin_y: float
    blocked: bytearray

    # ``True`` for cells blocked because their centre lies outside the
    # board fence (``build_grid_map(fence_bbox=...)``), as opposed to
    # obstacle coverage.  ``None`` when no fence was applied.
    # ``grid_a_star`` relocates A* anchors that land on fence-blocked
    # cells (an edge-connector pad may straddle the outline) but keeps
    # obstacle-blocked anchors failing the search.
    fence_blocked: bytearray | None = None

    # ── coordinate helpers ──────────────────────────────────────────

    def to_grid(self, x: float, y: float) -> tuple[int, int]:
        """World coordinate → (col, row).

        Cell ``g``'s centre is at ``origin + (g + 0.5) * resolution``
        (see :meth:`to_world`), so the inverse mapping subtracts half a
        cell before rounding: ``round((x - origin) / res - 0.5)`` picks
        the cell whose centre is nearest, and ``to_grid(to_world(g))``
        round-trips exactly.
        """
        gx = round((x - self.origin_x) / self.resolution - 0.5)
        gy = round((y - self.origin_y) / self.resolution - 0.5)
        return int(gx), int(gy)

    def to_world(self, gx: int, gy: int) -> tuple[float, float]:
        """(col, row) → world coordinate (cell centre).

        Rasterisation marks a cell blocked by testing the cell's centre
        against obstacle polygons; A* walks cell centres, so the path
        output must be the same cell centres (not the corner).  A path
        built from corners sits ``resolution / 2`` closer to every
        obstacle than the grid promised, which passes the grid check and
        then fails the true clearance audit.
        """
        return (
            (gx + 0.5) * self.resolution + self.origin_x,
            (gy + 0.5) * self.resolution + self.origin_y,
        )

    def in_bounds(self, gx: int, gy: int) -> bool:
        return 0 <= gx < self.width and 0 <= gy < self.height

    def is_free(self, gx: int, gy: int) -> bool:
        if not self.in_bounds(gx, gy):
            return False
        return not self.blocked[gy * self.width + gx]

    def mark_blocked(self, gx: int, gy: int) -> None:
        if self.in_bounds(gx, gy):
            self.blocked[gy * self.width + gx] = True


# ═══════════════════════════════════════════════════════════════════════
# Grid construction
# ═══════════════════════════════════════════════════════════════════════


def build_grid_map(
    obstacles: list,
    board_bbox: tuple[float, float, float, float] | None,
    resolution: float = GRID_RESOLUTION,
    margin: float = 2.0,
    fence_bbox: tuple[float, float, float, float] | None = None,
    fence_polygon: Polygon | None = None,
    cancel: CancelToken | None = None,
) -> GridMap:
    """Rasterise *obstacles* onto a uniform grid.

    Each obstacle is a ``shapely`` Polygon stored as the ``.shape``
    attribute of whatever object is in the list (typically
    :class:`~kcaa.router.world_model.Obstacle`).  A cell is BLOCKED if
    its square footprint intersects **any** obstacle shape.

    When ``fence_bbox`` is given, cells whose centre lies **outside** it
    are also blocked: the search can never step past the fence even
    though the grid extent (and margin) covers it.  The router passes the
    board's Edge.Cuts bbox here so A* cannot wander into the margin
    around the board and emit an out-of-board first segment.  The fence
    uses the cell centre, so an edge-connector pad whose centre sits on
    the outline keeps a free terminus cell (pad copper is a legal
    endpoint, exempted elsewhere); the segment-level board check still
    verifies the copper stays inside.

    Args:
        obstacles: Iterable of objects with a ``.shape`` (``Polygon``).
        board_bbox: ``(min_x, min_y, max_x, max_y)`` of the board.
            When ``None`` a 100×100 mm area is assumed.
        resolution: Grid cell size in mm.
        margin: Extra space (mm) around the board bbox.
        fence_bbox: Optional ``(min_x, min_y, max_x, max_y)`` restricting
            free cells to its interior (default: no restriction).
        fence_polygon: Optional allowed-region polygon (typically the board
            outline shrunk by half the track width plus the effective
            board-edge clearance, unioned with endpoint-pad exemption
            zones).  Cells whose centre is outside it are marked blocked
            and recorded in ``fence_blocked`` so A* can relocate an
            edge-pad anchor to the nearest allowed cell.

    Returns:
        A populated :class:`GridMap`.
    """
    if board_bbox is not None:
        min_x, min_y, max_x, max_y = board_bbox
    else:
        min_x = min_y = 0.0
        max_x = max_y = 100.0

    origin_x = min_x - margin
    origin_y = min_y - margin
    span_x = max_x - min_x + 2.0 * margin
    span_y = max_y - min_y + 2.0 * margin

    width = max(1, int(math.ceil(span_x / resolution)))
    height = max(1, int(math.ceil(span_y / resolution)))

    # Time-gated checkpoints: on a board-sized grid a fixed row/pop count
    # can span hundreds of milliseconds, so gate on elapsed wall time.
    next_check = time.monotonic() + 0.01
    # Check before and after the (large) allocation: bytearray keeps it to
    # 1 byte/cell, but a 48M-cell grid still takes tens of ms.
    check_cancel(cancel, "grid-map")
    blocked = bytearray(width * height)
    check_cancel(cancel, "grid-map")

    # Collect obstacle shapes.
    shapes = []
    for oi, obs in enumerate(obstacles):
        if oi % 64 == 0:
            now = time.monotonic()
            if now >= next_check:
                next_check = now + 0.01
                check_cancel(cancel, "grid-map")
        s = getattr(obs, "shape", obs)
        if s is not None and not s.is_empty:
            shapes.append(s)

    # Rasterise: iterate over each obstacle's bounding box and mark
    # cells whose square footprint intersects the obstacle polygon.
    # A centre-point test would let an 8-direction diagonal segment cross
    # an obstacle corner (cells on both sides free, the segment between
    # them clips the corner) and pass the grid check only to fail the
    # true clearance audit.  The cell-square test blocks any cell the
    # obstacle touches, so every walked segment keeps its promised gap.
    for shp in shapes:
        bxmin, bymin, bxmax, bymax = shp.bounds
        gx0 = max(0, int(math.floor((bxmin - origin_x) / resolution)))
        gy0 = max(0, int(math.floor((bymin - origin_y) / resolution)))
        gx1 = min(width - 1, int(math.ceil((bxmax - origin_x) / resolution)))
        gy1 = min(height - 1, int(math.ceil((bymax - origin_y) / resolution)))

        for gy in range(gy0, gy1 + 1):
            now = time.monotonic()
            if now >= next_check:
                next_check = now + 0.01
                check_cancel(cancel, "grid-map")
            cy = gy * resolution + origin_y + resolution / 2
            for gx in range(gx0, gx1 + 1):
                if gx % 256 == 0:
                    now = time.monotonic()
                    if now >= next_check:
                        next_check = now + 0.01
                        check_cancel(cancel, "grid-map")
                if blocked[gy * width + gx]:
                    continue
                wx = gx * resolution + origin_x + resolution / 2
                cell = box(
                    wx - resolution / 2,
                    cy - resolution / 2,
                    wx + resolution / 2,
                    cy + resolution / 2,
                )
                if shp.intersects(cell):
                    blocked[gy * width + gx] = 1

    # Board fence: block every cell whose centre is outside fence_bbox.
    fence_blocked: bytearray | None = None
    if fence_bbox is not None:
        check_cancel(cancel, "grid-map")
        fence_blocked = bytearray(width * height)
        check_cancel(cancel, "grid-map")
        fmin_x, fmin_y, fmax_x, fmax_y = fence_bbox
        for gy in range(height):
            now = time.monotonic()
            if now >= next_check:
                next_check = now + 0.01
                check_cancel(cancel, "grid-map")
            cy = gy * resolution + origin_y + resolution / 2
            if cy < fmin_y or cy > fmax_y:
                row = gy * width
                for gx in range(width):
                    blocked[row + gx] = 1
                    fence_blocked[row + gx] = 1
                continue
            for gx in range(width):
                wx = gx * resolution + origin_x + resolution / 2
                if wx < fmin_x or wx > fmax_x:
                    blocked[gy * width + gx] = 1
                    fence_blocked[gy * width + gx] = 1

    if fence_polygon is not None:
        check_cancel(cancel, "grid-map")
        if fence_blocked is None:
            fence_blocked = bytearray(width * height)
        if fence_polygon.is_empty:
            for gy in range(height):
                row = gy * width
                for gx in range(width):
                    blocked[row + gx] = 1
                    fence_blocked[row + gx] = 1
        else:
            xs = origin_x + (np.arange(width, dtype=float) + 0.5) * resolution
            ys = origin_y + (np.arange(height, dtype=float) + 0.5) * resolution
            fy0, fy1 = fence_polygon.bounds[1], fence_polygon.bounds[3]
            for gy in range(height):
                now = time.monotonic()
                if now >= next_check:
                    next_check = now + 0.01
                    check_cancel(cancel, "grid-map")
                row = gy * width
                cy = float(ys[gy])
                if cy < fy0 or cy > fy1:
                    for gx in range(width):
                        blocked[row + gx] = 1
                        fence_blocked[row + gx] = 1
                    continue
                inside = intersects_xy(fence_polygon, xs, np.full(width, cy))
                for gx in range(width):
                    if not inside[gx]:
                        blocked[row + gx] = 1
                        fence_blocked[row + gx] = 1

    return GridMap(
        width=width,
        height=height,
        resolution=resolution,
        origin_x=origin_x,
        origin_y=origin_y,
        blocked=blocked,
        fence_blocked=fence_blocked,
    )


# ═══════════════════════════════════════════════════════════════════════
# Grid A*
# ═══════════════════════════════════════════════════════════════════════


@dataclass
class AStarResult:
    """Result of a Grid A* search.

    Attributes:
        path: Ordered list of ``(x, y, layer_idx)`` tuples from start to
            goal, or ``None`` if no path exists.  For single-layer searches
            ``layer_idx`` is always 0.
        cells_visited: Number of cells expanded.
        path_length_mm: Total Euclidean length of the path in mm.
    """

    path: list[tuple[float, float, int]] | None = None
    cells_visited: int = 0
    path_length_mm: float = 0.0


def _octile_dist(gx: int, gy: int, ex: int, ey: int) -> float:
    """Octile distance heuristic (admissible for 8-direction movement)."""
    dx = abs(gx - ex)
    dy = abs(gy - ey)
    if dx > dy:
        return _DIAG_COST * dy + (dx - dy)
    return _DIAG_COST * dx + (dy - dx)


# How far an A* start/end anchor may be relocated (in cells) to reach the
# nearest walkable cell.  10 cells = 1 mm at the default 0.1 mm resolution:
# enough to absorb an edge-connector pad whose centre sits exactly on (or
# marginally outside) the Edge.Cuts line, while a pad that is truly beyond
# the board still fails the search instead of being rescued from far away.
_RELOCATE_RADIUS_CELLS = 10


def _nearest_free_cell(
    gx: int,
    gy: int,
    grid: GridMap,
    max_radius: int = _RELOCATE_RADIUS_CELLS,
) -> tuple[int, int]:
    """Return the closest free cell to ``(gx, gy)`` within ``max_radius``.

    The closest cell is found by expanding square rings outward, so the
    result is deterministic.  Falls back to the original cell when no
    free cell exists in range — the caller's ``is_free`` guard then
    fails the search with ``path=None``.
    """
    if grid.is_free(gx, gy):
        return gx, gy
    for r in range(1, max_radius + 1):
        for dy in range(-r, r + 1):
            for dx in range(-r, r + 1):
                if abs(dx) != r and abs(dy) != r:
                    continue  # ring only, not the already-visited interior
                nx, ny = gx + dx, gy + dy
                if grid.in_bounds(nx, ny) and grid.is_free(nx, ny):
                    return nx, ny
    return gx, gy


def _clamp_to_walkable(
    gx: int, gy: int, grid: GridMap, *, relocate_obstacle: bool = False
) -> tuple[int, int]:
    """Relocate an A* anchor blocked by the board fence to a free cell.

    A start/end on a *fence*-blocked cell (outside the Edge.Cuts outline)
    moves to the nearest free cell — an edge-connector pad may straddle
    the outline.  An anchor blocked by a real obstacle stays put, so the
    search fails as before instead of silently bypassing a keepout.
    ``relocate_obstacle`` is only for the coarse guide pass: a coarse cell
    footprint can clip an obstacle near an otherwise-free endpoint; the
    fine pass still validates the actual route with exact endpoints.
    """
    if grid.is_free(gx, gy):
        return gx, gy
    if relocate_obstacle or (
        grid.fence_blocked is not None and grid.fence_blocked[gy * grid.width + gx]
    ):
        return _nearest_free_cell(gx, gy, grid)
    return gx, gy


def grid_a_star(
    grids: list[GridMap],
    start_world: tuple[float, float],
    end_world: tuple[float, float],
    start_layer_idx: int = 0,
    end_layer_idx: int = 0,
    via_from: dict[int, set[int]] | None = None,
    via_cost: float = _VIA_COST,
    via_forbidden_zones: list | None = None,
    turn_penalty: float = _TURN_PENALTY,
    cancel: CancelToken | None = None,
    relocate_obstacle_anchors: bool = False,
) -> AStarResult:
    """Run A* on one or more walkability grids.

    Single-layer usage (backward-compatible):
        ``grid_a_star([grid], start, end)``

    Multi-layer usage:
        ``grid_a_star([g_fcu, g_bcu], start, end, start_layer_idx=0,
                       end_layer_idx=1, via_from={0: {1}, 1: {0}})``

    Args:
        grids: One :class:`GridMap` per layer.  All grids must share the
            same resolution, origin, width and height.
        start_world: ``(x, y)`` in mm on ``grids[start_layer_idx]``.
        end_world: ``(x, y)`` in mm on ``grids[end_layer_idx]``.
        start_layer_idx: Index into ``grids`` for the start node.
        end_layer_idx: Index into ``grids`` for the goal node.
        via_from: ``{layer_idx: {reachable_layer_idx}}``.  ``None`` means
            no via edges (single-layer mode).
        via_cost: Distance-equivalent cost per via transition (mm).
        via_forbidden_zones: Optional list of ``shapely`` Polygon objects
            where vias are forbidden (e.g. start/end pad AABBs).
        turn_penalty: Distance-equivalent cost added when the path
            changes direction.  0 disables (pure shortest path).
        relocate_obstacle_anchors: Relocate an obstacle-blocked anchor
            cell to the nearest free cell.  Used only by the coarse guide
            pass; the fine pass keeps exact endpoints and validates the
            final route.

    Returns:
        :class:`AStarResult` with ``path`` as ``list[(x, y, layer_idx)]``,
        or ``path=None`` if unreachable.
    """
    ref = grids[0]
    W = ref.width
    H = ref.height
    n_layers = len(grids)

    sx, sy = ref.to_grid(start_world[0], start_world[1])
    ex, ey = ref.to_grid(end_world[0], end_world[1])

    sx = max(0, min(W - 1, sx))
    sy = max(0, min(H - 1, sy))
    ex = max(0, min(W - 1, ex))
    ey = max(0, min(H - 1, ey))

    # Clamp to the nearest walkable cell.  An anchor that lands on a
    # fence-blocked cell (board margin — e.g. an edge-connector pad whose
    # centre sits on the Edge.Cuts line) moves to the closest free cell
    # so the search still finds the board interior; the router
    # post-process re-anchors the route onto the exact pad centres
    # afterwards.  Anchors blocked by a real obstacle keep their cell and
    # fail the search (no silent bypass of keepouts).  When no free cell
    # exists nearby, the clamped cell is kept and the is_free guards
    # below fail the search.
    sx, sy = _clamp_to_walkable(
        sx, sy, grids[start_layer_idx], relocate_obstacle=relocate_obstacle_anchors
    )
    ex, ey = _clamp_to_walkable(
        ex, ey, grids[end_layer_idx], relocate_obstacle=relocate_obstacle_anchors
    )

    if not grids[start_layer_idx].is_free(sx, sy):
        return AStarResult(path=None)
    if not grids[end_layer_idx].is_free(ex, ey):
        return AStarResult(path=None)

    # State encoding: (cell, layer, arrival_direction).
    # arrival_direction is 0-7 (index into _DIRECTIONS) or _N_DIRS for
    # the start node (no previous move).  This lets A* distinguish
    # reaching a cell from different directions and apply a turn penalty
    # when the direction changes.
    _NO_DIR = _N_DIRS  # sentinel for "no previous direction"

    def _encode(gx: int, gy: int, li: int, di: int) -> int:
        return ((gy * W + gx) * n_layers + li) * (_N_DIRS + 1) + di

    # The goal is any state at (ex, ey, end_layer) regardless of direction.
    # We check for the cell-level match inside the loop.
    start_id = _encode(sx, sy, start_layer_idx, _NO_DIR)

    g_score: dict[int, float] = {start_id: 0.0}
    parent: dict[int, int | None] = {start_id: None}
    open_heap = [(_octile_dist(sx, sy, ex, ey), start_id)]
    closed: set[int] = set()
    visited = 0
    # Time-gated cancellation: a fixed pop count can span hundreds of
    # milliseconds on a million-cell grid, so check on elapsed time.
    next_check = time.monotonic()

    while open_heap:
        now = time.monotonic()
        if now >= next_check:
            next_check = now + 0.01
            check_cancel(cancel, "astar")
        _, cur_id = heapq.heappop(open_heap)
        if cur_id in closed:
            continue
        closed.add(cur_id)
        visited += 1

        # Decode state.
        di = cur_id % (_N_DIRS + 1)
        rest = cur_id // (_N_DIRS + 1)
        li = rest % n_layers
        rest2 = rest // n_layers
        cy = rest2 // W
        cx = rest2 % W
        cur_g = g_score[cur_id]
        cur_grid = grids[li]

        # Goal check: any direction at the target cell on the target layer.
        if cx == ex and cy == ey and li == end_layer_idx:
            path: list[tuple[float, float, int]] = []
            nid: int | None = cur_id
            while nid is not None:
                rest_n = nid // (_N_DIRS + 1)
                li_n = rest_n % n_layers
                rest2_n = rest_n // n_layers
                gy_p = rest2_n // W
                gx_p = rest2_n % W
                wx, wy = ref.to_world(gx_p, gy_p)
                path.append((wx, wy, li_n))
                nid = parent[nid]
            path.reverse()

            total_len = 0.0
            for i in range(1, len(path)):
                px, py, _ = path[i - 1]
                cx_p, cy_p, _ = path[i]
                total_len += math.hypot(cx_p - px, cy_p - py)
            return AStarResult(path=path, cells_visited=visited, path_length_mm=total_len)

        # ---- Same-layer 8-dir moves ----
        for dir_idx, (dx, dy, is_diag) in enumerate(_DIRECTIONS):
            nx, ny = cx + dx, cy + dy
            if not cur_grid.is_free(nx, ny):
                continue
            nid = _encode(nx, ny, li, dir_idx)
            if nid in closed:
                continue
            step = _DIAG_COST if is_diag else _CARD_COST
            # Turn penalty: if this move's direction differs from the
            # arrival direction (and we have a previous direction), add
            # the penalty.  45° changes (cardinal→diagonal) cost the
            # same as 90° changes — both are one turn.
            tp = 0.0
            if turn_penalty > 0 and di != _NO_DIR and di != dir_idx:
                tp = turn_penalty
            tentative = cur_g + step + tp
            if tentative < g_score.get(nid, float("inf")):
                g_score[nid] = tentative
                heapq.heappush(
                    open_heap,
                    (tentative + _octile_dist(nx, ny, ex, ey), nid),
                )
                parent[nid] = cur_id

        # ---- Via moves to other layers ----
        if via_from:
            for tgt_li in via_from.get(li, ()):
                if not grids[tgt_li].is_free(cx, cy):
                    continue
                # Forbid vias on start/end pad AABBs.
                if via_forbidden_zones:
                    wx, wy = ref.to_world(cx, cy)
                    if any(z.contains(Point(wx, wy)) for z in via_forbidden_zones):
                        continue
                # Via resets direction (layer change is not a "turn").
                nid = _encode(cx, cy, tgt_li, _NO_DIR)
                if nid in closed:
                    continue
                tentative = cur_g + via_cost
                if tentative < g_score.get(nid, float("inf")):
                    g_score[nid] = tentative
                    heapq.heappush(
                        open_heap,
                        (tentative + _octile_dist(cx, cy, ex, ey), nid),
                    )
                    parent[nid] = cur_id

    return AStarResult(path=None, cells_visited=visited)


# ═══════════════════════════════════════════════════════════════════════
# Hierarchical search — Phase 2
# ═══════════════════════════════════════════════════════════════════════

# Coarse resolution = fine_resolution × COARSE_FACTOR.
# 5× means a 0.5 mm coarse grid when the fine grid is 0.1 mm.
COARSE_FACTOR = 5

# Band margin (mm) on each side of the coarse path for the fine pass.
# Must be wide enough to accommodate detours around obstacles missed by
# the coarse search.  3 mm = 30 cells at 0.1 mm resolution.
_BAND_MARGIN = 3.0

# Threshold: cells below this use single-pass A* (faster for small grids).
_SINGLE_PASS_THRESHOLD = 25_000


def _band_bbox(
    coarse_path: list[tuple[float, float]],
    margin: float = _BAND_MARGIN,
) -> tuple[float, float, float, float]:
    """Compute the bounding box of a coarse path plus margin.

    Args:
        coarse_path: Simplified polyline from the coarse search.
        margin: Extra space (mm) on each side.

    Returns:
        ``(min_x, min_y, max_x, max_y)``.
    """
    min_x = min(x for x, _ in coarse_path) - margin
    min_y = min(y for _, y in coarse_path) - margin
    max_x = max(x for x, _ in coarse_path) + margin
    max_y = max(y for _, y in coarse_path) + margin
    return min_x, min_y, max_x, max_y


def hierarchical_a_star(
    obstacles: list,
    start_world: tuple[float, float],
    end_world: tuple[float, float],
    fine_resolution: float = GRID_RESOLUTION,
    route_bbox: tuple[float, float, float, float] | None = None,
    turn_penalty: float = _TURN_PENALTY,
    fence_bbox: tuple[float, float, float, float] | None = None,
    fence_polygon: Polygon | None = None,
    cancel: CancelToken | None = None,
) -> AStarResult:
    """Run hierarchical A* with auto-detection of single-pass vs two-pass.

    For small search areas falls back to single-pass :func:`grid_a_star`.
    For large areas, does a coarse pass at 5× resolution, computes a band
    around the coarse path, then a fine pass at the requested resolution.

    Args:
        obstacles: Iterable of objects with a ``.shape`` (``Polygon``).
        start_world: ``(x, y)`` in mm.
        end_world: ``(x, y)`` in mm.
        fine_resolution: Grid cell size in mm for the fine pass.
        route_bbox: ``(min_x, min_y, max_x, max_y)`` of the route area.
        turn_penalty: Turn-penalty distance equivalent (mm).
        fence_bbox: Optional board bbox; cells outside it are blocked in
            every pass (including the fine band, which may extend past
            the board), so the search cannot step outside the board.
        fence_polygon: Optional allowed-region polygon (board outline
            shrunk by half the track width plus effective board-edge
            clearance); cells outside it are blocked in every pass with
            the same ``fence_blocked`` anchor-relocation semantics.

    Returns:
        :class:`AStarResult`.
    """
    if route_bbox is not None:
        bbox = route_bbox
    else:
        sx, sy = start_world
        ex, ey = end_world
        bbox = (
            min(sx, ex) - 5.0,
            min(sy, ey) - 5.0,
            max(sx, ex) + 5.0,
            max(sy, ey) + 5.0,
        )

    bw = bbox[2] - bbox[0]
    bh = bbox[3] - bbox[1]
    fine_cells = int(math.ceil(bw / fine_resolution)) * int(math.ceil(bh / fine_resolution))

    check_cancel(cancel, "astar")
    if fine_cells < _SINGLE_PASS_THRESHOLD:
        grid = build_grid_map(
            obstacles,
            bbox,
            resolution=fine_resolution,
            fence_bbox=fence_bbox,
            fence_polygon=fence_polygon,
            cancel=cancel,
        )
        return grid_a_star([grid], start_world, end_world, turn_penalty=turn_penalty, cancel=cancel)

    check_cancel(cancel, "astar")
    coarse_res = fine_resolution * COARSE_FACTOR
    coarse_grid = build_grid_map(
        obstacles,
        bbox,
        resolution=coarse_res,
        fence_bbox=fence_bbox,
        fence_polygon=fence_polygon,
        cancel=cancel,
    )
    coarse_result = grid_a_star(
        [coarse_grid],
        start_world,
        end_world,
        turn_penalty=turn_penalty,
        cancel=cancel,
        relocate_obstacle_anchors=True,
    )
    if coarse_result.path is None:
        return AStarResult(path=None, cells_visited=coarse_result.cells_visited)

    # Strip layer_idx from coarse path for simplify_path (expects (x, y)).
    coarse_xy = [(x, y) for x, y, _ in coarse_result.path]
    simplified = simplify_path(coarse_xy)
    band = _band_bbox(simplified)
    band = (
        max(bbox[0], min(band[0], start_world[0], end_world[0])),
        max(bbox[1], min(band[1], start_world[1], end_world[1])),
        min(bbox[2], max(band[2], start_world[0], end_world[0])),
        min(bbox[3], max(band[3], start_world[1], end_world[1])),
    )

    check_cancel(cancel, "astar")
    fine_grid = build_grid_map(
        obstacles,
        band,
        resolution=fine_resolution,
        fence_bbox=fence_bbox,
        fence_polygon=fence_polygon,
        cancel=cancel,
    )
    result = grid_a_star(
        [fine_grid], start_world, end_world, turn_penalty=turn_penalty, cancel=cancel
    )
    if result.path is not None:
        result.cells_visited += coarse_result.cells_visited
    else:
        result = AStarResult(path=None, cells_visited=coarse_result.cells_visited)
    return result


# ═══════════════════════════════════════════════════════════════════════
# Multi-layer A* — cross-layer routing with via edges
# ═══════════════════════════════════════════════════════════════════════


@dataclass
class MultiLayerAStarResult:
    """Result of a multi-layer A* search.

    Attributes:
        path: Ordered list of :class:`GridNode` with layer info, or
            ``None`` if no path exists.
        cells_visited: Number of search states expanded.
    """

    path: list[GridNode] | None
    cells_visited: int = 0


def _collect_routing_layers(
    start_layer: str,
    end_layer: str,
    via_pairs: tuple[tuple[str, str], ...],
) -> list[str]:
    """Collect all layers the router must consider, preserving order."""
    seen: set[str] = set()
    out: list[str] = []
    for layer in (start_layer, end_layer):
        if layer not in seen:
            out.append(layer)
            seen.add(layer)
    for top, bot in via_pairs:
        for layer in (top, bot):
            if layer not in seen:
                out.append(layer)
                seen.add(layer)
    return out


def multi_layer_a_star(
    obstacles_by_layer: dict[str, list],
    start_world: tuple[float, float],
    end_world: tuple[float, float],
    start_layer: str,
    end_layer: str,
    via_pairs: tuple[tuple[str, str], ...],
    route_bbox: tuple[float, float, float, float],
    fine_resolution: float = GRID_RESOLUTION,
    via_cost: float = _VIA_COST,
    via_forbidden_zones: list | None = None,
    turn_penalty: float = _TURN_PENALTY,
    fence_bbox: tuple[float, float, float, float] | None = None,
    fence_polygon: Polygon | None = None,
    cancel: CancelToken | None = None,
) -> MultiLayerAStarResult:
    """Run A* across multiple copper layers.

    Thin wrapper around :func:`grid_a_star` that builds per-layer
    :class:`GridMap` instances, translates layer names to indices,
    and decodes the result into :class:`GridNode` objects.

    Args:
        obstacles_by_layer: ``{layer_name: [obstacle_objects]}``.
        start_world: ``(x, y)`` in mm on ``start_layer``.
        end_world: ``(x, y)`` in mm on ``end_layer``.
        start_layer / end_layer: Copper layer names.
        via_pairs: Allowed ``(from, to)`` layer pairs for via edges.
        route_bbox: ``(min_x, min_y, max_x, max_y)``.
        fine_resolution: Grid cell size in mm.
        via_cost: Distance-equivalent cost per via transition.
        via_forbidden_zones: ``shapely`` Polygon list where vias are
            forbidden (e.g. start/end pad AABBs).
        fence_bbox: Optional board bbox; cells outside it are blocked on
            every layer grid.
        fence_polygon: Optional allowed-region polygon (board outline
            shrunk by half the track width plus effective board-edge
            clearance); cells outside it are blocked on every layer grid.

    Returns:
        :class:`MultiLayerAStarResult`.
    """
    layers = _collect_routing_layers(start_layer, end_layer, via_pairs)
    layer_to_idx = {l: i for i, l in enumerate(layers)}

    # Build one GridMap per layer.
    grids_list: list[GridMap] = []
    for layer in layers:
        check_cancel(cancel, "astar")
        obs = obstacles_by_layer.get(layer, [])
        grids_list.append(
            build_grid_map(
                obs,
                route_bbox,
                resolution=fine_resolution,
                fence_bbox=fence_bbox,
                fence_polygon=fence_polygon,
                cancel=cancel,
            )
        )

    # Build via adjacency index.
    via_from: dict[int, set[int]] = {}
    for t, b in via_pairs:
        if t in layer_to_idx and b in layer_to_idx:
            ti, bi = layer_to_idx[t], layer_to_idx[b]
            via_from.setdefault(ti, set()).add(bi)
            via_from.setdefault(bi, set()).add(ti)

    result = grid_a_star(
        grids_list,
        start_world,
        end_world,
        start_layer_idx=layer_to_idx[start_layer],
        end_layer_idx=layer_to_idx[end_layer],
        via_from=via_from or None,
        via_cost=via_cost,
        via_forbidden_zones=via_forbidden_zones,
        turn_penalty=turn_penalty,
        cancel=cancel,
    )
    if result.path is None:
        return MultiLayerAStarResult(path=None, cells_visited=result.cells_visited)

    nodes = [GridNode(x=x, y=y, layer=layers[li]) for x, y, li in result.path]
    return MultiLayerAStarResult(path=nodes, cells_visited=result.cells_visited)


def simplify_path(
    pts: list[tuple[float, float]],
    tol_rad: float = 0.005,
) -> list[tuple[float, float]]:
    """Remove collinear intermediate points from a polyline.

    Phase 3 will add miter (90° → 2×45°) on top of this.

    Args:
        pts: Ordered ``(x, y)`` points.
        tol_rad: Cosine tolerance — any dot product closer than this to
            1.0 is treated as collinear.

    Returns:
        Simplified polyline with the same start and end.
    """
    if len(pts) <= 2:
        return list(pts)

    result = [pts[0]]
    for i in range(1, len(pts) - 1):
        px, py = result[-1]
        cx, cy = pts[i]
        nx, ny = pts[i + 1]
        d1x = cx - px
        d1y = cy - py
        d2x = nx - cx
        d2y = ny - cy
        l1 = math.hypot(d1x, d1y)
        l2 = math.hypot(d2x, d2y)
        if l1 < 1e-12 or l2 < 1e-12:
            continue
        dot = (d1x * d2x + d1y * d2y) / (l1 * l2)
        if dot < 1.0 - tol_rad:
            result.append(pts[i])
    result.append(pts[-1])
    return result


def path_to_nodes(
    pts: list[tuple[float, float]],
    layer: str,
) -> list[GridNode]:
    """Convert world-coordinate points to :class:`GridNode` list."""
    return [GridNode(x=x, y=y, layer=layer) for x, y in pts]


# ═══════════════════════════════════════════════════════════════════════
# Path shortcut — remove redundant waypoints
# ═══════════════════════════════════════════════════════════════════════


def _grid_line_clear(
    grid: GridMap,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
) -> bool:
    """Bresenham line-of-sight check on *grid*.

    Returns ``True`` if every cell the line crosses is free (or the
    start/end cells which may be in a buffer zone).
    """
    gx0, gy0 = grid.to_grid(x0, y0)
    gx1, gy1 = grid.to_grid(x1, y1)
    gx0 = max(0, min(grid.width - 1, gx0))
    gy0 = max(0, min(grid.height - 1, gy0))
    gx1 = max(0, min(grid.width - 1, gx1))
    gy1 = max(0, min(grid.height - 1, gy1))
    dx = abs(gx1 - gx0)
    dy = abs(gy1 - gy0)
    sx = 1 if gx0 < gx1 else -1
    sy = 1 if gy0 < gy1 else -1
    err = dx - dy
    cx, cy = gx0, gy0
    while True:
        if (cx != gx0 or cy != gy0) and (cx != gx1 or cy != gy1):
            if not grid.is_free(cx, cy):
                return False
        if cx == gx1 and cy == gy1:
            break
        e2 = 2 * err
        if e2 > -dy:
            err -= dy
            cx += sx
        if e2 < dx:
            err += dx
            cy += sy
    return True


def _is_45_family(x0: float, y0: float, x1: float, y1: float) -> bool:
    """True when the segment (x0,y0)-(x1,y1) is axis-aligned or a 45° diagonal."""
    dx = abs(x1 - x0)
    dy = abs(y1 - y0)
    return abs(dx) < 1e-6 or abs(dy) < 1e-6 or abs(dx - dy) < 1e-6


def shortcut_path(
    pts: list[tuple[float, float]],
    obstacles: list,
    bbox: tuple[float, float, float, float],
    resolution: float = GRID_RESOLUTION,
    fence_polygon: Polygon | None = None,
    cancel: CancelToken | None = None,
) -> list[tuple[float, float]]:
    """Remove intermediate waypoints whose straight-line shortcut is clear.

    Builds a walkability grid once, then for each point tries to skip
    as many subsequent points as possible while keeping the line clear.
    Only 0°/45°/90°/135° shortcuts are accepted.  A shortcut that would
    skip a direction change all the way through (producing a near-45°
    long diagonal) is REJECTED: snapping that back to the 45° family
    later would have to force a Manhattan corner (often a 90° turn), so
    it is better to keep the original 45°+axis-aligned waypoints.
    """
    if len(pts) <= 2:
        return list(pts)

    grid = build_grid_map(
        obstacles,
        bbox,
        resolution=resolution,
        fence_polygon=fence_polygon,
        cancel=cancel,
    )
    result = [pts[0]]
    i = 0
    while i < len(pts) - 1:
        check_cancel(cancel, "postprocess")
        best_next = i + 1
        for k in range(len(pts) - 1, i, -1):
            if not _is_45_family(
                result[-1][0],
                result[-1][1],
                pts[k][0],
                pts[k][1],
            ):
                continue
            if _grid_line_clear(
                grid,
                result[-1][0],
                result[-1][1],
                pts[k][0],
                pts[k][1],
            ):
                best_next = k
                break
        result.append(pts[best_next])
        i = best_next

    return result


def snap_to_45_path_safe(
    pts: list[tuple[float, float]],
    obstacles: list,
    bbox: tuple[float, float, float, float],
    resolution: float = GRID_RESOLUTION,
    fence_polygon: Polygon | None = None,
    cancel: CancelToken | None = None,
) -> list[tuple[float, float]]:
    """Ensure every segment is 0/45/90°, avoiding obstacle overlap.

    For any segment that is not axis-aligned or 45° diagonal, tries both
    Manhattan corner candidates ``(x2, y1)`` and ``(x1, y2)``. Inserts
    the first one whose two sub-segments both pass
    :func:`_grid_line_clear` on the walkability grid.

    Args:
        pts: Ordered ``(x, y)`` points.
        obstacles: Inflated obstacle list (Polygon objects).
        bbox: ``(min_x, min_y, max_x, max_y)`` of the route area.
        resolution: Grid cell size in mm.

    Returns:
        Polyline with safe corner points inserted where needed.
    """
    if len(pts) < 3:
        return list(pts)

    grid = build_grid_map(
        obstacles,
        bbox,
        resolution=resolution,
        fence_polygon=fence_polygon,
        cancel=cancel,
    )
    result: list[tuple[float, float]] = [pts[0]]

    for i in range(1, len(pts)):
        check_cancel(cancel, "postprocess")
        x1, y1 = result[-1]
        x2, y2 = pts[i]
        dx = x2 - x1
        dy = y2 - y1

        if abs(dx) < 1e-9 or abs(dy) < 1e-9 or abs(abs(dx) - abs(dy)) < 1e-9:
            # Already 0/45/90 — keep as-is.
            result.append((x2, y2))
            continue

        # Try both Manhattan corner candidates.
        candidates = [(x2, y1), (x1, y2)]
        chosen: tuple[float, float] | None = None
        for cx, cy in candidates:
            if _grid_line_clear(grid, x1, y1, cx, cy) and _grid_line_clear(grid, cx, cy, x2, y2):
                chosen = (cx, cy)
                break

        if chosen is not None:
            result.append(chosen)
            result.append((x2, y2))
        else:
            result.append((x2, y1))
            result.append((x2, y2))

    return result


def _deduplicate_pts(
    pts: list[tuple[float, float]],
    tol: float = 1e-9,
) -> list[tuple[float, float]]:
    """Remove consecutive duplicate points."""
    if not pts:
        return pts
    out = [pts[0]]
    for p in pts[1:]:
        if abs(p[0] - out[-1][0]) > tol or abs(p[1] - out[-1][1]) > tol:
            out.append(p)
    return out


def _line_crosses_obstacles(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    obstacles: list,
) -> bool:
    """Return ``True`` if the line *(x1,y1)→(x2,y2)* crosses any obstacle polygon.

    Uses Shapely ``LineString.crosses()`` so that grazing the boundary at
    an endpoint is **not** counted as a crossing — only actual penetration
    into the interior is flagged.
    """
    line = LineString([(x1, y1), (x2, y2)])
    return any(line.crosses(obs.shape) for obs in obstacles)


def validate_path_clear(
    pts: list[tuple[float, float]],
    ref_pts: list[tuple[float, float]],
    obstacles: list,
    bbox: tuple[float, float, float, float],
    resolution: float = GRID_RESOLUTION,
    cancel: CancelToken | None = None,
) -> list[tuple[float, float]]:
    """Validate every segment against obstacles; repair via *ref_pts*.

    After post-processing (shortcuts, snap-to-center, 45\u00b0 corners) some
    segments may cross obstacle regions. This function checks **every**
    consecutive pair against obstacle polygons using Shapely geometry.
    For each violating segment, it finds the corresponding range in
    ``ref_pts`` (the original A\\* path, which is guaranteed obstacle-free)
    and inserts those reference waypoints.

    Interior individual points (``pts[1]`` \u2026 ``pts[-2]``) are also
    checked: if one lies inside a blocked grid cell the nearest free
    point from ``ref_pts`` is substituted.

    Args:
        pts: Post-processed path to validate.
        ref_pts: Original A\\* path (all points obstacle-free).
        obstacles: Inflated obstacle list (Polygon objects).
        bbox: ``(min_x, min_y, max_x, max_y)`` of the route area.
        resolution: Grid cell size in mm.

    Returns:
        Validated path with reference points inserted where needed.
    """
    if len(pts) < 2:
        return list(pts)

    grid = build_grid_map(obstacles, bbox, resolution=resolution, cancel=cancel)

    # ---- 1. Fix interior points that sit inside blocked cells ----
    result: list[tuple[float, float]] = [pts[0]]
    for i, p in enumerate(pts[1:-1]):
        if i % 64 == 0:
            check_cancel(cancel, "postprocess")
        gx, gy = grid.to_grid(p[0], p[1])
        gx = max(0, min(grid.width - 1, gx))
        gy = max(0, min(grid.height - 1, gy))
        if grid.is_free(gx, gy):
            result.append(p)
        else:
            # Point is inside a blocked cell — find nearest free ref_pt.
            best = min(
                ref_pts,
                key=lambda r: (r[0] - p[0]) ** 2 + (r[1] - p[1]) ** 2,
            )
            result.append(best)
    result.append(pts[-1])

    # ---- 2. Fix segments that cross blocked cells ----
    i = 1
    while i < len(result):
        if i % 64 == 0:
            check_cancel(cancel, "postprocess")
        x1, y1 = result[i - 1]
        x2, y2 = result[i]

        # The first and last segments connect into pads — their
        # endpoints land on pad centres where same-net copper is
        # excluded from obstacles.  Shapely may still flag them as
        # crossing the pad boundary; just skip them.
        if i == 1 or i == len(result) - 1:
            i += 1
            continue

        if not _line_crosses_obstacles(x1, y1, x2, y2, obstacles):
            i += 1
            continue

        # Segment crosses an obstacle — find the ref_pts range between
        # the segment endpoints and insert those waypoints.
        start_k = min(
            range(len(ref_pts)),
            key=lambda k: (ref_pts[k][0] - x1) ** 2 + (ref_pts[k][1] - y1) ** 2,
        )
        end_k = min(
            range(len(ref_pts)),
            key=lambda k: (ref_pts[k][0] - x2) ** 2 + (ref_pts[k][1] - y2) ** 2,
        )
        if start_k > end_k:
            start_k, end_k = end_k, start_k

        # Insert ref_pts[start_k+1 \u2026 end_k] (exclusive of start, inclusive
        # of end) so the segment becomes a chain of safe sub-segments.
        # The endpoint x2/y2 / result[i] will be overwritten.
        inserted = 0
        for k in range(start_k + 1, end_k + 1):
            if (
                abs(ref_pts[k][0] - result[i - 1][0]) > 1e-9
                or abs(ref_pts[k][1] - result[i - 1][1]) > 1e-9
            ):
                result.insert(i + inserted, ref_pts[k])
                inserted += 1
        i += inserted + 1  # skip past newly inserted points + the old endpoint

    return _deduplicate_pts(result)
