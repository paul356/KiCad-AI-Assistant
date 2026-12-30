"""Coarse congestion map: per-layer region graph and per-edge capacity.

The board is coarsened into an axis-aligned square grid at ``pitch_mm``,
anchored at the board bounding-box minimum, once per copper layer.  A
region exists when its square has positive-area overlap with the board
outline (or the bounding box when there is no outline).  Adjacency is
**4-neighbour (orthogonal) only**: the shared boundary of two cells is a
single straight segment, and its length is what the capacity model
consumes.  Diagonal neighbours share only a point, so they are not edges
and are never emitted.

Capacity
--------

For an edge, ``usable_mm`` is the length of the shared boundary that is
inside the board and not covered by that layer's copper obstacles, after
those obstacles are buffered by ``clearance_mm``.  Track obstacles are
already buffered by half their track width by
:mod:`kcaa.router.world_model`; pads, vias, keepouts and board cutouts are
raw polygons.  The capacity model buffers every obstacle by the clearance
only.  It does **not** add half the planned track width a second time:
the denominator already contains ``track_width_mm``, so a pad-adjacent
boundary is reduced by the raw pad copper plus clearance, not by half the
planned track.  The capacity is::

    capacity = usable_mm / (track_width_mm + clearance_mm)

clamped at zero.  A boundary fully covered by a pad, track, via, keepout
or board cutout therefore has ``capacity == 0.0``.

This stage is deliberately read-only and capacity-only: no subnet has
been assigned yet, so the payload carries no usage or overflow.  The
module never writes to the board file (no backup, no temp sibling) and
holds no mutable global state.  Obstacles come exclusively from
:func:`kcaa.router.world_model.build_world_model`; this module does not
re-parse copper geometry.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from shapely.geometry import LineString, Polygon, box
from shapely.ops import unary_union

from kcaa.router.world_model import WorldModel, build_world_model
from kcaa.utils.cancellation import CancelToken, check_cancel
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str

# Default region pitch.  The issue allows 0.5--1.0 mm; 1.0 mm is the
# default because board-level negotiation over 0.5 mm quadruples the node
# count for a benefit this coarse stage does not need.
DEFAULT_PITCH_MM = 1.0

# Guard against a floating-point ratio such as 49.00000000000001 turning
# into an extra, empty grid column.
_CELL_COUNT_EPS = 1e-9


@dataclass(frozen=True)
class _Region:
    """One grid cell that overlaps the board."""

    col: int
    row: int
    bbox: tuple[float, float, float, float]
    free_fraction: float


@dataclass(frozen=True)
class _Edge:
    """One orthogonal adjacency between two regions."""

    a: tuple[int, int]
    b: tuple[int, int]
    usable_mm: float
    capacity: float


def _positive_float(value: Any, name: str) -> float:
    """Validate and normalise a positive, finite, non-boolean scalar."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    result = float(value)
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    return result


def _cell_count(span_mm: float, pitch_mm: float) -> int:
    """Number of pitch-wide cells needed to cover ``span_mm``."""
    if span_mm <= 0.0:
        return 0
    return max(0, math.ceil(span_mm / pitch_mm - _CELL_COUNT_EPS))


def _copper_layers(data: list[Any]) -> list[str]:
    """Copper layer names from a parsed board's ``(layers ...)`` table.

    The layer table is the authority for which copper layers exist; a pad
    on ``*.Cu`` expands to layers the board does not actually have, and an
    inner layer with no copper at all never appears in the obstacle list.
    """
    names: list[str] = []
    seen: set[str] = set()
    for item in data:
        if not (isinstance(item, list) and item and sym_str(item[0]) == "layers"):
            continue
        for entry in item[1:]:
            if not (isinstance(entry, list) and len(entry) >= 3):
                continue
            number, name = entry[0], entry[1]
            if isinstance(number, bool) or not isinstance(number, int):
                continue
            if not 0 <= number <= 31:
                continue
            if not isinstance(name, str) or not name.endswith(".Cu"):
                continue
            layer = str(name)
            if layer not in seen:
                seen.add(layer)
                names.append(layer)
    return names


def _board_geometry(
    model: WorldModel, pitch_mm: float
) -> tuple[Polygon | None, float, float, int, int]:
    """Return board polygon, origin, and grid dimensions.

    The origin is the board AABB minimum.  When the model has no AABB, the
    outline bounds are the fallback; when it has neither (an incomplete
    board with no Edge.Cuts), there is no board area and the grid is empty.
    """
    if model.board_bbox is not None:
        origin_x, origin_y, max_x, max_y = model.board_bbox
    elif model.board_outline is not None:
        origin_x, origin_y, max_x, max_y = model.board_outline.bounds
    else:
        return None, 0.0, 0.0, 0, 0

    if model.board_outline is not None:
        board: Polygon | None = model.board_outline
        # The AABB covers every Edge.Cuts graphic, including stray lines
        # outside the chosen outer loop; make sure the grid covers the
        # outline too even if the AABB were somehow narrower.
        max_x = max(max_x, model.board_outline.bounds[2])
        max_y = max(max_y, model.board_outline.bounds[3])
    elif model.board_bbox is not None:
        board = box(*model.board_bbox)
    else:
        board = None

    return (
        board,
        float(origin_x),
        float(origin_y),
        _cell_count(max_x - origin_x, pitch_mm),
        _cell_count(max_y - origin_y, pitch_mm),
    )


def blocked_area(model: WorldModel, layer: str, clearance_mm: float) -> Polygon:
    """Union of that layer's obstacles buffered by the clearance.

    Public so Stage B's coarse via-legality test uses the exact same
    notion of "blocked" as the capacity model.
    """
    shapes = [obstacle.shape.buffer(clearance_mm) for obstacle in model.on_layer(layer)]
    if not shapes:
        return Polygon()
    return unary_union(shapes)


def _build_layer(
    layer: str,
    model: WorldModel,
    board: Polygon,
    origin_x: float,
    origin_y: float,
    cols: int,
    rows: int,
    pitch_mm: float,
    blocked: Polygon,
    track_width_mm: float,
    clearance_mm: float,
    cancel: CancelToken | None,
) -> dict[str, Any]:
    """Build the region and edge payload for one copper layer."""
    cell_area = pitch_mm * pitch_mm
    regions: list[_Region] = []
    present: set[tuple[int, int]] = set()

    for row in range(rows):
        for col in range(cols):
            check_cancel(cancel, "congestion-map")
            x0 = origin_x + col * pitch_mm
            y0 = origin_y + row * pitch_mm
            square = box(x0, y0, x0 + pitch_mm, y0 + pitch_mm)
            inside = square.intersection(board)
            if inside.is_empty or inside.area <= 0.0:
                # Fully outside the board (or inside a cutout): no region.
                continue
            free_area = inside.area
            if not blocked.is_empty:
                free_area -= inside.intersection(blocked).area
            free_fraction = min(1.0, max(0.0, free_area / cell_area))
            regions.append(
                _Region(
                    col=col,
                    row=row,
                    bbox=(x0, y0, x0 + pitch_mm, y0 + pitch_mm),
                    free_fraction=free_fraction,
                )
            )
            present.add((col, row))

    edges: list[_Edge] = []
    denominator = track_width_mm + clearance_mm
    for row in range(rows):
        for col in range(cols):
            if (col, row) not in present:
                continue
            x0 = origin_x + col * pitch_mm
            y0 = origin_y + row * pitch_mm
            for neighbour in ((col + 1, row), (col, row + 1)):
                if neighbour not in present:
                    continue
                check_cancel(cancel, "congestion-map")
                if neighbour[0] == col + 1:
                    boundary = LineString(
                        [
                            (x0 + pitch_mm, y0),
                            (x0 + pitch_mm, y0 + pitch_mm),
                        ]
                    )
                else:
                    boundary = LineString(
                        [
                            (x0, y0 + pitch_mm),
                            (x0 + pitch_mm, y0 + pitch_mm),
                        ]
                    )
                clipped = boundary.intersection(board)
                usable_mm = 0.0
                if not clipped.is_empty:
                    if not blocked.is_empty:
                        clipped = clipped.difference(blocked)
                    usable_mm = max(0.0, clipped.length)
                a, b = (col, row), neighbour
                if b < a:
                    a, b = b, a
                edges.append(
                    _Edge(
                        a=a,
                        b=b,
                        usable_mm=usable_mm,
                        capacity=usable_mm / denominator,
                    )
                )

    regions.sort(key=lambda region: (region.col, region.row))
    edges.sort(key=lambda edge: (edge.a, edge.b))

    return {
        "cols": cols,
        "rows": rows,
        "regions": [
            {
                "col": region.col,
                "row": region.row,
                "bbox": list(region.bbox),
                "free_fraction": region.free_fraction,
            }
            for region in regions
        ],
        "edges": [
            {
                "a": list(edge.a),
                "b": list(edge.b),
                "usable_mm": edge.usable_mm,
                "capacity": edge.capacity,
            }
            for edge in edges
        ],
        "total_capacity": sum(edge.capacity for edge in edges),
        "zero_capacity_edges": sum(1 for edge in edges if edge.capacity == 0.0),
    }


def build_congestion_map(
    pcb_path: str,
    *,
    pitch_mm: float = DEFAULT_PITCH_MM,
    track_width_mm: float,
    clearance_mm: float,
    data: list[Any] | None = None,
    cancel: CancelToken | None = None,
) -> dict[str, Any]:
    """Build the serializable Stage-A congestion map for a board.

    The result is a plain ``dict`` that ``json.dumps(payload,
    sort_keys=True)`` can encode without a custom encoder.  Keys::

        pitch_mm, track_width_mm, clearance_mm, origin,
        layers: {layer: {cols, rows, regions, edges,
                         total_capacity, zero_capacity_edges}}

    Regions are sorted by ``(col, row)``; edges by ``(a, b)`` with
    ``a < b``.  Building the map is read-only: the board file is parsed,
    never written.

    Args:
        pcb_path: Path to the ``.kicad_pcb`` file.
        pitch_mm: Region square size in millimetres, 0.5--1.0.
        track_width_mm: Planned track width used as the capacity
            denominator.  Positive finite.
        clearance_mm: Additional clearance buffered around existing
            copper and used as the capacity denominator.  Positive finite.
        data: Optional pre-parsed S-expression tree of ``pcb_path``; when
            given it is parsed once and forwarded to
            :func:`~kcaa.router.world_model.build_world_model`.  The
            layer table is read from the same tree.
        cancel: Optional cooperative cancellation token, checked inside
            the per-region and per-edge loops.

    Returns:
        The congestion-map payload described above.

    Raises:
        ValueError: If any of ``pitch_mm``, ``track_width_mm`` or
            ``clearance_mm`` is not a positive finite non-boolean number.
        RouteCancelled: If ``cancel`` is set.
    """
    pitch_mm = _positive_float(pitch_mm, "pitch_mm")
    if not 0.5 <= pitch_mm <= 1.0:
        raise ValueError(f"pitch_mm must be between 0.5 and 1.0 mm, got {pitch_mm!r}")
    track_width_mm = _positive_float(track_width_mm, "track_width_mm")
    clearance_mm = _positive_float(clearance_mm, "clearance_mm")

    tree = data if data is not None else load_pcb(pcb_path)
    model = build_world_model(pcb_path, data=tree, cancel=cancel)

    board, origin_x, origin_y, cols, rows = _board_geometry(model, pitch_mm)
    layers: dict[str, Any] = {}
    for layer in _copper_layers(tree):
        if board is None or cols == 0 or rows == 0:
            layers[layer] = {
                "cols": cols,
                "rows": rows,
                "regions": [],
                "edges": [],
                "total_capacity": 0.0,
                "zero_capacity_edges": 0,
            }
            continue
        blocked = blocked_area(model, layer, clearance_mm)
        layers[layer] = _build_layer(
            layer=layer,
            model=model,
            board=board,
            origin_x=origin_x,
            origin_y=origin_y,
            cols=cols,
            rows=rows,
            pitch_mm=pitch_mm,
            blocked=blocked,
            track_width_mm=track_width_mm,
            clearance_mm=clearance_mm,
            cancel=cancel,
        )

    return {
        "pitch_mm": pitch_mm,
        "track_width_mm": track_width_mm,
        "clearance_mm": clearance_mm,
        "origin": [origin_x, origin_y],
        "layers": layers,
    }
