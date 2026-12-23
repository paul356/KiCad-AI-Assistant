"""Net-based schematic wiring planning and application tools.

``schematic_plan_wiring`` is strictly read-only: it computes a deterministic
wiring plan (orthogonal wire routes, junction dots, net labels and reported
conflicts) from the schematic's current placement, ``placement_group``
properties, existing wiring and pin geometry.  It never writes the
``.kicad_sch`` file, never changes its mtime and creates no ``.bak``.

``schematic_apply_wiring_plan`` applies a reviewed plan (optionally a subset of
nets/items with per-net strategy and label-name overrides) after re-checking
the file fingerprint, pin geometry, conflicts and netlist equivalence.  The
write only appends the selected wire/junction/label nodes and uses the shared
atomic schematic save with a ``.bak`` backup.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import heapq
import json
import logging
import math
import os
import threading
import time
from typing import Any
import uuid

from fastmcp import Context, FastMCP
import sexpdata

from kcaa.tools.schematic_placement_plan_tools import (
    GRID_MM,
    _build_geometry_union_find,
    _collect_units,
    _current_bbox,
    _drawing_unsupported_reason,
    _extract_drawing_items,
    _fingerprint_file,
    _point_on_segment,
    _pt,
    _read_raw_schematic,
    _usable_area_for,
)
from kcaa.tools.wire_edit_tools import (
    _PIN_COLLISION_TOL,
    _dir_vec,
    _point_on_open_segment,
    _route_candidates,
    _segments_overlap,
)
from kcaa.utils.board_locks import route_lock_for
from kcaa.utils.schematic_sexp_utils import save_schematic
from kcaa.utils.skip_compat import safe_schematic
from kcaa.utils.symbol_geometry import BBox

log = logging.getLogger(__name__)

WIRING_PLAN_TTL_SECONDS = 3600.0
_WIRING_PLANS: dict[str, _SchematicWiringPlan] = {}
_WIRING_PLANS_LOCK = threading.Lock()
_WIRING_PLAN_LIMIT = 64
_WIRING_LOCK_TIMEOUT_S = 3.0
_WIRING_PLAN_TTL_SECONDS = WIRING_PLAN_TTL_SECONDS

_UUID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "kcaa.schematic.wiring")

_VALID_CROSS_GROUP = ("label", "wire")
_PIN_TOL = 0.01


# ---------------------------------------------------------------------------
# Plan store and clock
# ---------------------------------------------------------------------------


def _plan_now() -> float:
    """Clock used for plan creation and expiry (monkeypatchable in tests)."""
    return time.time()


@dataclass
class _SchematicWiringPlan:
    """One reviewable schematic wiring proposal."""

    plan_id: str
    schematic_path: str
    fingerprint: str
    created_at: float
    expires_at: float
    parameters: dict[str, Any]
    selected_nets: list[str]
    payload: dict[str, Any]
    pin_snapshot: dict[tuple[str, int, str], dict[str, Any]] = field(default_factory=dict)


def _prune_wiring_plans(now: float | None = None) -> None:
    current = _plan_now() if now is None else now
    expired = [
        pid
        for pid, rec in _WIRING_PLANS.items()
        if current - rec.created_at > _WIRING_PLAN_TTL_SECONDS
    ]
    for pid in expired:
        _WIRING_PLANS.pop(pid, None)
    while len(_WIRING_PLANS) > _WIRING_PLAN_LIMIT:
        oldest = min(_WIRING_PLANS, key=lambda pid: _WIRING_PLANS[pid].created_at)
        _WIRING_PLANS.pop(oldest, None)


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _wiring_unsupported_reason(tree: Any) -> str | None:
    base = _drawing_unsupported_reason(tree)
    if base:
        return base.replace("schematic_plan_placement", "schematic_plan_wiring")
    if not isinstance(tree, list):
        return None
    for item in tree[1:]:
        if not isinstance(item, list) or not item:
            continue
        head = getattr(item[0], "value", None)
        if callable(head):
            tag = head()
        else:
            tag = str(item[0])
        if tag in ("hierarchical_label", "bus", "bus_entry", "bus_alias"):
            if tag == "hierarchical_label":
                return (
                    "unsupported schematic: hierarchical labels are not supported; "
                    "schematic_plan_wiring handles a single-sheet schematic without "
                    "hierarchical/bus objects"
                )
            return (
                f"unsupported schematic: bus objects ({tag}) are not supported by "
                "schematic_plan_wiring v1"
            )
    return None


def _extract_labels_full(tree: Any) -> list[dict[str, Any]]:
    """Extract local/global labels with position, angle and shape."""
    labels: list[dict[str, Any]] = []
    for item in tree[1:] if isinstance(tree, list) else []:
        if not isinstance(item, list) or not item:
            continue
        head = getattr(item[0], "value", None)
        tag = head() if callable(head) else str(item[0])
        if tag not in ("label", "global_label"):
            continue
        text = str(item[1]) if len(item) > 1 else ""
        at = None
        shape = None
        for child in item[2:]:
            if not isinstance(child, list) or not child:
                continue
            ch = getattr(child[0], "value", None)
            ctag = ch() if callable(ch) else str(child[0])
            if ctag == "at" and at is None:
                try:
                    at = (
                        float(child[1]),
                        float(child[2]),
                        float(child[3]) if len(child) > 3 else 0.0,
                    )
                except (IndexError, TypeError, ValueError):
                    at = None
            elif ctag == "shape" and len(child) > 1:
                val = child[1]
                shape = val.value() if hasattr(val, "value") else str(val)
        if at is not None:
            labels.append(
                {
                    "x": at[0],
                    "y": at[1],
                    "angle": at[2] % 360.0,
                    "text": text,
                    "kind": tag,
                    "shape": shape,
                }
            )
    return labels


def _sanitize_net_code(name: str) -> str:
    out = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in str(name))
    return out or "NET"


def _sanitize_name_part(value: str) -> str:
    out = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in str(value))
    return out or "X"


# ---------------------------------------------------------------------------
# Geometry / obstacle helpers
# ---------------------------------------------------------------------------


def _labels_overlap(a: BBox, b: BBox) -> bool:
    a_xdeg = a.max_x - a.min_x <= 1e-6
    a_ydeg = a.max_y - a.min_y <= 1e-6
    b_xdeg = b.max_x - b.min_x <= 1e-6
    b_ydeg = b.max_y - b.min_y <= 1e-6
    x_positive = min(a.max_x, b.max_x) - max(a.min_x, b.min_x) > 1e-6
    y_positive = min(a.max_y, b.max_y) - max(a.min_y, b.min_y) > 1e-6
    x_contains = min(a.max_x, b.max_x) >= max(a.min_x, b.min_x) - 1e-6
    y_contains = min(a.max_y, b.max_y) >= max(a.min_y, b.min_y) - 1e-6
    if a_xdeg or b_xdeg or a_ydeg or b_ydeg:
        x_ok = x_contains if (a_xdeg or b_xdeg) else x_positive
        y_ok = y_contains if (a_ydeg or b_ydeg) else y_positive
        return x_ok and y_ok
    return x_positive and y_positive


def _label_bbox(x: float, y: float, angle: float, width: float, height: float = 1.27) -> BBox:
    a = int(round(angle)) % 360
    if a in (0, 180):
        if a == 0:
            return BBox(x, y - height / 2.0, x + width, y + height / 2.0)
        return BBox(x - width, y - height / 2.0, x, y + height / 2.0)
    if a == 90:
        return BBox(x - height / 2.0, y - width, x + height / 2.0, y)
    return BBox(x - height / 2.0, y, x + height / 2.0, y + width)


def _label_text_width(text: str) -> float:
    # Approximate rendered width for a 1.27 mm KiCad label font.
    return max(1.27, len(text) * 1.0 + 0.5)


def _segment_enters_bbox_open(
    ax: float, ay: float, bx: float, by: float, bbox: BBox, tol: float = 0.01
) -> bool:
    """True when an axis-aligned segment enters/overlaps *bbox*.

    Normal boxes test the open interior shrunk by *tol*.  Zero-width/zero-height
    boxes (e.g. a power-symbol stem line) are degenerate and have no open
    interior, so they are treated as line obstacles with the short axis closed
    and the long axis using the same tol-interior rule.
    """
    xdeg = (bbox.max_x - bbox.min_x) <= 2.0 * tol + 1e-9
    ydeg = (bbox.max_y - bbox.min_y) <= 2.0 * tol + 1e-9
    if xdeg and ydeg:
        px = bbox.min_x
        py = bbox.min_y
        if abs(ay - by) <= tol:
            return abs(ay - py) <= tol + 1e-9 and min(ax, bx) + tol < px < max(ax, bx) - tol
        if abs(ax - bx) <= tol:
            return abs(ax - px) <= tol + 1e-9 and min(ay, by) + tol < py < max(ay, by) - tol
        return False
    if abs(ay - by) <= tol:
        lo_x, hi_x = min(ax, bx), max(ax, bx)
        if ydeg:
            return abs(ay - bbox.min_y) <= tol + 1e-9 and max(lo_x, bbox.min_x + tol) < min(
                hi_x, bbox.max_x - tol
            )
        if xdeg:
            return (
                bbox.min_y + tol < ay < bbox.max_y - tol and lo_x - tol <= bbox.min_x <= hi_x + tol
            )
        xmin = bbox.min_x + tol
        xmax = bbox.max_x - tol
        if not (max(lo_x, xmin) < min(hi_x, xmax)):
            return False
        return bbox.min_y + tol < ay < bbox.max_y - tol
    if abs(ax - bx) <= tol:
        lo_y, hi_y = min(ay, by), max(ay, by)
        if xdeg:
            return abs(ax - bbox.min_x) <= tol + 1e-9 and max(lo_y, bbox.min_y + tol) < min(
                hi_y, bbox.max_y - tol
            )
        if ydeg:
            return (
                bbox.min_x + tol < ax < bbox.max_x - tol and lo_y - tol <= bbox.min_y <= hi_y + tol
            )
        ymin = bbox.min_y + tol
        ymax = bbox.max_y - tol
        if not (max(lo_y, ymin) < min(hi_y, ymax)):
            return False
        return bbox.min_x + tol < ax < bbox.max_x - tol
    # Non-axis-aligned fallback: clip against the ordinary shrunk box.
    xmin = bbox.min_x + tol
    xmax = bbox.max_x - tol
    ymin = bbox.min_y + tol
    ymax = bbox.max_y - tol
    if xmin >= xmax or ymin >= ymax:
        return False
    dx = bx - ax
    dy = by - ay
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, ax - xmin),
        (dx, xmax - ax),
        (-dy, ay - ymin),
        (dy, ymax - ay),
    ):
        if abs(p) < 1e-12:
            if q < 0:
                return False
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return False
    return t1 - t0 > 1e-9


def _point_in_bbox_open(px: float, py: float, bbox: BBox, tol: float = 0.01) -> bool:
    return bbox.min_x + tol < px < bbox.max_x - tol and bbox.min_y + tol < py < bbox.max_y - tol


def _point_eq(a: tuple[float, float], b: tuple[float, float], tol: float = _PIN_TOL) -> bool:
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


@dataclass
class _ObstacleSet:
    bboxes: list[BBox]
    pins: list[tuple[float, float]]
    existing_wires: list[tuple[float, float, float, float]]
    junctions: list[tuple[float, float]]
    label_points: list[tuple[float, float]]
    label_boxes: list[BBox]
    no_connects: list[tuple[float, float]]
    usable: dict[str, float]
    label_boxes_by_id: list[tuple[str | None, BBox]] = field(default_factory=list)


def _build_obstacles(
    units: list[Any],
    drawing: dict[str, Any],
    full_labels: list[dict[str, Any]],
    usable: dict[str, float],
) -> _ObstacleSet:
    bboxes = [_current_bbox(unit) for unit in units]
    pins: list[tuple[float, float]] = []
    for unit in units:
        for pin in unit.current_pins:
            pins.append((float(pin["x"]), float(pin["y"])))
    label_boxes: list[BBox] = []
    label_bbox_records: list[tuple[str | None, BBox]] = []
    for lbl in full_labels:
        box = _label_bbox(
            float(lbl["x"]),
            float(lbl["y"]),
            float(lbl.get("angle", 0.0)),
            _label_text_width(str(lbl.get("text", ""))),
        )
        label_boxes.append(box)
        label_bbox_records.append((str(lbl.get("text", "")), box))
    return _ObstacleSet(
        bboxes=bboxes,
        pins=pins,
        existing_wires=[tuple(float(v) for v in w) for w in drawing.get("wires", [])],
        junctions=[_pt(x, y) for x, y in drawing.get("junctions", [])],
        label_points=[_pt(x, y) for x, y, _t, _k in drawing.get("labels", [])],
        label_boxes=label_boxes,
        no_connects=[_pt(x, y) for x, y in drawing.get("no_connects", [])],
        usable=usable,
        label_boxes_by_id=label_bbox_records,
    )


def _wire_touch_conflict(
    seg: tuple[float, float, float, float],
    other: tuple[float, float, float, float],
    allowed_points: tuple[tuple[float, float], ...],
    tol: float = _PIN_TOL,
) -> bool:
    """True if *seg* collides with *other* wire.

    Overlap and interior crossings always conflict.  A pure endpoint touch is
    allowed only when the shared point is one of the route's own endpoints
    (joining an existing endpoint at a pin is a T-connection).
    """
    ax, ay, bx, by = seg
    cx, cy, dx, dy = other
    if _segments_overlap(ax, ay, bx, by, cx, cy, dx, dy, tol):
        return True
    seg_h = abs(ay - by) <= tol
    seg_v = abs(ax - bx) <= tol
    oth_h = abs(cy - dy) <= tol
    oth_v = abs(cx - dx) <= tol
    if seg_h and oth_h:
        if abs(ay - cy) > tol:
            return False
        lo1, hi1 = min(ax, bx), max(ax, bx)
        lo2, hi2 = min(cx, dx), max(cx, dx)
        touch = max(lo1, lo2)
        if touch <= min(hi1, hi2) + tol:
            # Only a zero-length touch remains (overlap handled above).
            p = (_snap_coord(touch), _snap_coord(ay))
            return not any(_point_eq(p, ok, tol) for ok in allowed_points)
        return False
    if seg_v and oth_v:
        if abs(ax - cx) > tol:
            return False
        lo1, hi1 = min(ay, by), max(ay, by)
        lo2, hi2 = min(cy, dy), max(cy, dy)
        touch = max(lo1, lo2)
        if touch <= min(hi1, hi2) + tol:
            p = (_snap_coord(ax), _snap_coord(touch))
            return not any(_point_eq(p, ok, tol) for ok in allowed_points)
        return False
    # One horizontal, one vertical.
    if seg_h and oth_v:
        px, py = cx, ay
    elif seg_v and oth_h:
        px, py = ax, cy
    else:
        return True
    if (
        min(ax, bx) - tol <= px <= max(ax, bx) + tol
        and min(ay, by) - tol <= py <= max(ay, by) + tol
        and min(cx, dx) - tol <= px <= max(cx, dx) + tol
        and min(cy, dy) - tol <= py <= max(cy, dy) + tol
    ):
        p = (_snap_coord(px), _snap_coord(py))
        if not any(_point_eq(p, ok, tol) for ok in allowed_points):
            return True
        # At an allowed endpoint a crossing is fine only at the other wire's end.
        return not (_point_eq(p, (cx, cy), tol) or _point_eq(p, (dx, dy), tol))
    return False


def _snap_coord(v: float) -> float:
    return round(float(v), 4)


def _polyline_clear(
    points: list[tuple[float, float]],
    obstacles: _ObstacleSet,
    planned_wires: list[tuple[float, float, float, float]],
    *,
    allow_bbox_endpoint: bool = True,
) -> bool:
    """Check an axis-aligned polyline against static obstacles."""
    if len(points) < 2:
        return False
    start, end = points[0], points[-1]
    allowed = (start, end)
    usable = obstacles.usable
    for p in points:
        if not (
            usable["min_x"] - 1e-6 <= p[0] <= usable["max_x"] + 1e-6
            and usable["min_y"] - 1e-6 <= p[1] <= usable["max_y"] + 1e-6
        ):
            return False
    segments: list[tuple[float, float, float, float]] = []
    for a, b in zip(points, points[1:]):
        if abs(a[0] - b[0]) > 1e-6 and abs(a[1] - b[1]) > 1e-6:
            return False
        if abs(a[0] - b[0]) <= 1e-6 and abs(a[1] - b[1]) <= 1e-6:
            continue
        segments.append((a[0], a[1], b[0], b[1]))
    if not segments:
        return False
    # Other pins must not lie on a segment interior or intermediate corner.
    for px, py in obstacles.pins:
        if any(_point_eq((px, py), ok) for ok in allowed):
            continue
        for ax, ay, bx, by in segments:
            if _point_on_open_segment(px, py, ax, ay, bx, by, _PIN_COLLISION_TOL):
                return False
            if (abs(px - ax) <= _PIN_TOL and abs(py - ay) <= _PIN_TOL) or (
                abs(px - bx) <= _PIN_TOL and abs(py - by) <= _PIN_TOL
            ):
                # An intermediate corner landing on another pin is a collision.
                if not _point_eq((px, py), start) and not _point_eq((px, py), end):
                    return False
    # Static anchor points.
    for anchor in obstacles.junctions + obstacles.label_points + obstacles.no_connects:
        if any(_point_eq(anchor, ok) for ok in allowed):
            continue
        for ax, ay, bx, by in segments:
            if (
                _point_on_open_segment(anchor[0], anchor[1], ax, ay, bx, by, _PIN_COLLISION_TOL)
                or _point_eq(anchor, (ax, ay))
                or _point_eq(anchor, (bx, by))
            ):
                return False
    for ax, ay, bx, by in segments:
        for bbox in obstacles.bboxes:
            if _segment_enters_bbox_open(ax, ay, bx, by, bbox):
                return False
        for bbox in obstacles.label_boxes:
            if _segment_enters_bbox_open(ax, ay, bx, by, bbox):
                return False
        for other in obstacles.existing_wires + planned_wires:
            if _wire_touch_conflict((ax, ay, bx, by), other, allowed):
                return False
    return True


def _simplify_points(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Remove duplicate and collinear interior points."""
    out: list[tuple[float, float]] = []
    for p in points:
        rp = (_snap_coord(p[0]), _snap_coord(p[1]))
        if not out or not _point_eq(out[-1], rp, 1e-9):
            out.append(rp)
    changed = True
    while changed and len(out) > 2:
        changed = False
        merged: list[tuple[float, float]] = [out[0]]
        i = 1
        while i < len(out) - 1:
            a, b, c = merged[-1], out[i], out[i + 1]
            if (abs(a[0] - b[0]) <= 1e-9 and abs(b[0] - c[0]) <= 1e-9) or (
                abs(a[1] - b[1]) <= 1e-9 and abs(b[1] - c[1]) <= 1e-9
            ):
                changed = True
                i += 1
                continue
            merged.append(b)
            i += 1
        merged.append(out[-1])
        out = merged
    return out


def _snap_candidate_route(
    segments: list[tuple[float, float, float, float]],
    sx: float,
    sy: float,
    ex: float,
    ey: float,
) -> list[tuple[float, float]]:
    """Convert candidate segments to a route and snap internal coords to grid."""
    raw_points: list[tuple[float, float]] = [(sx, sy)]
    for ax, ay, bx, by in segments:
        if not raw_points or not _point_eq(raw_points[-1], (ax, ay), 1e-6):
            raw_points.append((ax, ay))
        raw_points.append((bx, by))
    if not raw_points or not _point_eq(raw_points[-1], (ex, ey), 1e-6):
        raw_points.append((ex, ey))
    # Snap each distinct coordinate value except the endpoint values.
    xs = sorted({round(p[0], 4) for p in raw_points})
    ys = sorted({round(p[1], 4) for p in raw_points})
    xmap = {}
    ymap = {}
    for x in xs:
        if abs(x - sx) <= 1e-6 or abs(x - ex) <= 1e-6:
            xmap[x] = x
        else:
            xmap[x] = round(round(x / GRID_MM) * GRID_MM, 4)
    for y in ys:
        if abs(y - sy) <= 1e-6 or abs(y - ey) <= 1e-6:
            ymap[y] = y
        else:
            ymap[y] = round(round(y / GRID_MM) * GRID_MM, 4)
    pts = [(xmap[round(p[0], 4)], ymap[round(p[1], 4)]) for p in raw_points]
    # Remove degenerate points and reject diagonals introduced by snapping.
    cleaned: list[tuple[float, float]] = []
    for p in pts:
        if not cleaned or not _point_eq(cleaned[-1], p, 1e-9):
            cleaned.append(p)
    for a, b in zip(cleaned, cleaned[1:]):
        if abs(a[0] - b[0]) > 1e-6 and abs(a[1] - b[1]) > 1e-6:
            return []
    return _simplify_points(cleaned)


class _GridRouter:
    def __init__(
        self,
        obstacles: _ObstacleSet,
        planned_wires: list[tuple[float, float, float, float]],
    ) -> None:
        self.obstacles = obstacles
        self.planned_wires = planned_wires
        usable = obstacles.usable
        self.kmin_x = int(math.ceil(usable["min_x"] / GRID_MM - 1e-9))
        self.kmax_x = int(math.floor(usable["max_x"] / GRID_MM + 1e-9))
        self.kmin_y = int(math.ceil(usable["min_y"] / GRID_MM - 1e-9))
        self.kmax_y = int(math.floor(usable["max_y"] / GRID_MM + 1e-9))

    def _coord(self, kx: int, ky: int) -> tuple[float, float]:
        return (round(kx * GRID_MM, 4), round(ky * GRID_MM, 4))

    def _node_blocked(self, kx: int, ky: int, start: tuple, end: tuple) -> bool:
        px, py = self._coord(kx, ky)
        point = (px, py)
        for bbox in self.obstacles.bboxes:
            if _point_in_bbox_open(px, py, bbox):
                return True
        for anchor in (
            self.obstacles.junctions + self.obstacles.label_points + self.obstacles.no_connects
        ):
            if _point_eq(point, anchor, 0.3):
                return True
        for bbox in self.obstacles.label_boxes:
            if _point_in_bbox_open(px, py, bbox):
                return True
        for pin in self.obstacles.pins:
            if _point_eq(point, pin, 0.3):
                if _point_eq(point, start) or _point_eq(point, end):
                    continue
                return True
        return False

    def _edge_allowed(
        self, a: tuple[int, int], b: tuple[int, int], start: tuple, end: tuple
    ) -> bool:
        pa = self._coord(*a)
        pb = self._coord(*b)
        if self._node_blocked(*b, start, end):
            return False
        seg = (pa[0], pa[1], pb[0], pb[1])
        allowed = (start, end)
        for bbox in self.obstacles.bboxes:
            if _segment_enters_bbox_open(*seg, bbox):
                return False
        for bbox in self.obstacles.label_boxes:
            if _segment_enters_bbox_open(*seg, bbox):
                return False
        for px, py in self.obstacles.pins:
            if _point_eq((px, py), start) or _point_eq((px, py), end):
                continue
            if _point_on_open_segment(px, py, *seg, _PIN_COLLISION_TOL):
                return False
        for anchor in (
            self.obstacles.junctions + self.obstacles.label_points + self.obstacles.no_connects
        ):
            if _point_eq(anchor, start) or _point_eq(anchor, end):
                continue
            if _point_on_open_segment(anchor[0], anchor[1], *seg, _PIN_COLLISION_TOL):
                return False
        for other in self.obstacles.existing_wires + self.planned_wires:
            if _wire_touch_conflict(seg, other, allowed):
                return False
        return True

    def _lattice_candidates(
        self, point: tuple[float, float], angle: float, other: tuple[float, float]
    ) -> list[tuple[int, int, list[tuple[float, float]]]]:
        px, py = point
        out: list[tuple[int, int, list[tuple[float, float]]]] = []
        kx0 = round(px / GRID_MM)
        ky0 = round(py / GRID_MM)
        on_grid = abs(kx0 * GRID_MM - px) <= 1e-4 and abs(ky0 * GRID_MM - py) <= 1e-4
        if on_grid:
            if self.kmin_x <= kx0 <= self.kmax_x and self.kmin_y <= ky0 <= self.kmax_y:
                out.append((int(kx0), int(ky0), []))
            return out
        # Off-grid pins: leave along the natural exit direction (or any cardinal)
        # to a reachable grid point on a shared axis.
        angles = [angle] + [a for a in (0.0, 90.0, 180.0, 270.0) if abs(a - angle % 360.0) > 1e-6]
        for a in angles:
            dx, dy = _dir_vec(a)
            for step in range(1, 25):
                if abs(dx) > 1e-9:
                    kx = (
                        math.floor(px / GRID_MM) + step
                        if dx > 0
                        else math.ceil(px / GRID_MM) - step
                    )
                    ky = math.floor(py / GRID_MM) + 1 if dy >= 0 else math.floor(py / GRID_MM)
                    # Keep y exact only when it already lies on a grid line.
                    if abs(round(py / GRID_MM) * GRID_MM - py) > 1e-4:
                        continue
                    ky = int(round(py / GRID_MM))
                    gx = round(kx * GRID_MM, 4)
                    pts = [(px, py), (gx, py)]
                else:
                    if abs(round(px / GRID_MM) * GRID_MM - px) > 1e-4:
                        continue
                    kx = int(round(px / GRID_MM))
                    ky = (
                        math.floor(py / GRID_MM) + step
                        if dy > 0
                        else math.ceil(py / GRID_MM) - step
                    )
                    gy = round(ky * GRID_MM, 4)
                    pts = [(px, py), (px, gy)]
                if not (self.kmin_x <= kx <= self.kmax_x and self.kmin_y <= ky <= self.kmax_y):
                    continue
                if _polyline_clear(pts, self.obstacles, self.planned_wires):
                    out.append((int(kx), int(ky), pts[1:]))
                    break
            if out:
                break
        return out

    def route(
        self, start: tuple[float, float], end: tuple[float, float], start_angle: float
    ) -> list[tuple[float, float]] | None:
        starts = self._lattice_candidates(start, start_angle, end)
        ends = self._lattice_candidates(end, (start_angle + 180.0) % 360.0, start)
        if not starts or not ends:
            return None
        goal_nodes = {(kx, ky): prefix for kx, ky, prefix in ends}
        start_candidates = {(kx, ky): prefix for kx, ky, prefix in starts}
        if start == end:
            return None
        # Fast path: single lattice node to lattice node.
        best: tuple[float, int, int, int, list[tuple[int, int]]] | None = None
        heap: list[tuple[float, float, tuple[int, int], tuple[int, int]]] = []
        parents: dict[tuple[int, int], tuple[int, int] | None] = {}
        g_score: dict[tuple[int, int], float] = {}
        for sk, prefix in sorted(start_candidates.items()):
            skx, sky = sk
            slen = len(prefix)
            g_score[sk] = float(slen)
            parents[sk] = None
            min_h = min(abs(skx - gx) + abs(sky - gy) for gx, gy in goal_nodes)
            heapq.heappush(heap, (slen + min_h, float(slen), sk, (0, 0)))
        while heap and best is None:
            f, g, node, _ = heapq.heappop(heap)
            if g > g_score.get(node, float("inf")) + 1e-9:
                continue
            if node in goal_nodes:
                # Reconstruct path.
                path_nodes: list[tuple[int, int]] = []
                cur: tuple[int, int] | None = node
                while cur is not None:
                    path_nodes.append(cur)
                    cur = parents[cur]
                path_nodes.reverse()
                coords = [self._coord(kx, ky) for kx, ky in path_nodes]
                start_prefix = list(reversed(start_candidates[path_nodes[0]]))
                pts0 = [start] + [p for p in start_prefix if not _point_eq(p, start, 1e-9)]
                pts = (
                    pts0
                    + coords
                    + [p for p in goal_nodes[node] if not _point_eq(p, end, 1e-9)]
                    + [end]
                )
                pts = _simplify_points(pts)
                if pts and _polyline_clear(pts, self.obstacles, self.planned_wires):
                    best = (g, 0, 0, 0, pts)  # type: ignore[assignment]
                    break
                continue
            kx, ky = node
            for dkx, dky in ((1, 0), (0, 1), (-1, 0), (0, -1)):
                nk = (kx + dkx, ky + dky)
                if not (
                    self.kmin_x <= nk[0] <= self.kmax_x and self.kmin_y <= nk[1] <= self.kmax_y
                ):
                    continue
                if nk not in goal_nodes and self._node_blocked(nk[0], nk[1], start, end):
                    continue
                if not self._edge_allowed(node, nk, start, end):
                    continue
                ng = g + 1.0
                if ng + 1e-9 >= g_score.get(nk, float("inf")):
                    continue
                g_score[nk] = ng
                parents[nk] = node
                min_h = min(abs(nk[0] - gx) + abs(nk[1] - gy) for gx, gy in goal_nodes)
                heapq.heappush(heap, (ng + min_h, ng, nk, (0, 0)))
        if best is None:
            return None
        return best[4]


def _normalize_wire_segments(
    raw: list[tuple[float, float, float, float]],
) -> list[tuple[float, float, float, float]]:
    """Merge overlapping collinear new wires and split at branch points.

    New wires on the same net may share a trunk (reusing the same route) and
    branch at a pin or at a T point.  The returned segments are the union of
    the raw geometry, split at every endpoint/intersection that acts as a
    junction so every T-branch has explicit endpoints and can carry a junction.
    """
    if not raw:
        return []
    # Collect split points: endpoints lying on other segments and perpendicular
    # intersections.
    split_points: set[tuple[float, float]] = set()

    def _pt_key(x: float, y: float) -> tuple[float, float]:
        return (round(x, 4), round(y, 4))

    def _is_h(seg: tuple[float, float, float, float]) -> bool:
        return abs(seg[1] - seg[3]) <= 1e-6

    def _is_v(seg: tuple[float, float, float, float]) -> bool:
        return abs(seg[0] - seg[2]) <= 1e-6

    for i, a in enumerate(raw):
        ax, ay, bx, by = a
        for p in ((ax, ay), (bx, by)):
            for j, b in enumerate(raw):
                if i == j:
                    continue
                if _point_on_segment(p[0], p[1], b[0], b[1], b[2], b[3], 1e-6):
                    split_points.add(_pt_key(*p))
                    break
        for j in range(i + 1, len(raw)):
            b = raw[j]
            if _is_h(a) and _is_v(b):
                x, y = b[0], a[1]
                if (
                    min(a[0], a[2]) - 1e-6 <= x <= max(a[0], a[2]) + 1e-6
                    and min(b[1], b[3]) - 1e-6 <= y <= max(b[1], b[3]) + 1e-6
                ):
                    split_points.add(_pt_key(x, y))
            elif _is_v(a) and _is_h(b):
                x, y = a[0], b[1]
                if (
                    min(a[1], a[3]) - 1e-6 <= y <= max(a[1], a[3]) + 1e-6
                    and min(b[0], b[2]) - 1e-6 <= x <= max(b[0], b[2]) + 1e-6
                ):
                    split_points.add(_pt_key(x, y))

    # Union intervals per orientation/fixed coordinate.
    h_groups: dict[float, list[tuple[float, float]]] = {}
    v_groups: dict[float, list[tuple[float, float]]] = {}
    for ax, ay, bx, by in raw:
        if _is_h((ax, ay, bx, by)):
            y = round(ay, 4)
            h_groups.setdefault(y, []).append((min(ax, bx), max(ax, bx)))
        elif _is_v((ax, ay, bx, by)):
            x = round(ax, 4)
            v_groups.setdefault(x, []).append((min(ay, by), max(ay, by)))

    def _merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
        merged: list[tuple[float, float]] = []
        for lo, hi in sorted(intervals):
            if not merged or lo > merged[-1][1] + 1e-6:
                merged.append((lo, hi))
            else:
                merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        return merged

    out: list[tuple[float, float, float, float]] = []
    for y in sorted(h_groups):
        for lo, hi in _merge_intervals(h_groups[y]):
            cuts = sorted(
                {
                    round(px, 4)
                    for px, py in split_points
                    if abs(py - y) <= 1e-6 and lo + 1e-6 < px < hi - 1e-6
                }
            )
            ends = [round(lo, 4)] + cuts + [round(hi, 4)]
            for x1, x2 in zip(ends, ends[1:]):
                if x2 - x1 > 1e-6:
                    out.append((round(x1, 4), round(y, 4), round(x2, 4), round(y, 4)))
    for x in sorted(v_groups):
        for lo, hi in _merge_intervals(v_groups[x]):
            cuts = sorted(
                {
                    round(py, 4)
                    for px, py in split_points
                    if abs(px - x) <= 1e-6 and lo + 1e-6 < py < hi - 1e-6
                }
            )
            ends = [round(lo, 4)] + cuts + [round(hi, 4)]
            for y1, y2 in zip(ends, ends[1:]):
                if y2 - y1 > 1e-6:
                    out.append((round(x, 4), round(y1, 4), round(x, 4), round(y2, 4)))
    # Stable deterministic order: horizontals then verticals, by y/x and start.
    out.sort(key=lambda s: (0 if abs(s[1] - s[3]) <= 1e-6 else 1, s[1], s[0], s[2], s[3]))
    return out


def _route_between_pins(
    from_pin: dict[str, Any],
    to_pin: dict[str, Any],
    obstacles: _ObstacleSet,
    planned_wires: list[tuple[float, float, float, float]],
    existing_wire_interior: tuple[float, float] | None,
) -> tuple[list[tuple[float, float]] | None, str | None]:
    """Route one orthogonal wire between two pins.

    Returns ``(polyline, conflict_reason)``.
    """
    sx, sy = float(from_pin["x"]), float(from_pin["y"])
    ex, ey = float(to_pin["x"]), float(to_pin["y"])
    if existing_wire_interior is not None:
        return None, "existing_wire"
    start_angle = float(from_pin.get("angle", 0.0))
    cands = _route_candidates(sx, sy, ex, ey)
    for cand in cands:
        pts = _snap_candidate_route(cand, sx, sy, ex, ey)
        if not pts:
            continue
        if _polyline_clear(pts, obstacles, planned_wires):
            return pts, None
    router = _GridRouter(obstacles, planned_wires)
    pts = router.route((sx, sy), (ex, ey), start_angle)
    if pts is not None and _polyline_clear(pts, obstacles, planned_wires):
        return pts, None
    # Classify the conflict when an existing wire is the blocking geometry.
    for wx1, wy1, wx2, wy2 in obstacles.existing_wires:
        if _point_on_open_segment(sx, sy, wx1, wy1, wx2, wy2, _PIN_TOL) or _point_on_open_segment(
            ex, ey, wx1, wy1, wx2, wy2, _PIN_TOL
        ):
            return None, "existing_wire"
    if obstacles.label_boxes:
        for box in obstacles.label_boxes:
            if _point_in_bbox_open(sx, sy, box) or _point_in_bbox_open(ex, ey, box):
                return None, "existing_label"
    return None, "blocked_path"


def _label_placement_clear(
    x: float,
    y: float,
    angle: float,
    text: str,
    obstacles: _ObstacleSet,
    own_pin: tuple[float, float],
    planned_wires: list[tuple[float, float, float, float]],
) -> bool:
    box = _label_bbox(x, y, angle, _label_text_width(text))
    usable = obstacles.usable
    if (
        box.min_x < usable["min_x"] - 1e-6
        or box.max_x > usable["max_x"] + 1e-6
        or box.min_y < usable["min_y"] - 1e-6
        or box.max_y > usable["max_y"] + 1e-6
    ):
        return False
    for ob in obstacles.bboxes:
        if _labels_overlap(box, ob):
            return False
    for ob in obstacles.label_boxes:
        if _labels_overlap(box, ob):
            return False
    for pin in obstacles.pins:
        if _point_eq(pin, own_pin):
            continue
        if (
            box.min_x - 0.01 <= pin[0] <= box.max_x + 0.01
            and box.min_y - 0.01 <= pin[1] <= box.max_y + 0.01
        ):
            return False
    for ax, ay, bx, by in obstacles.existing_wires + planned_wires:
        if (
            _segment_enters_bbox_open(ax, ay, bx, by, box, tol=0.0)
            or _point_in_bbox_open(ax, ay, box, 0.0)
            or _point_in_bbox_open(bx, by, box, 0.0)
        ):
            return False
    for anchor in obstacles.junctions + obstacles.no_connects:
        if (
            box.min_x - 0.01 <= anchor[0] <= box.max_x + 0.01
            and box.min_y - 0.01 <= anchor[1] <= box.max_y + 0.01
        ):
            return False
    return True


def _place_label_for_component(
    pins: list[dict[str, Any]],
    text: str,
    label_type: str,
    obstacles: _ObstacleSet,
    planned_wires: list[tuple[float, float, float, float]],
) -> tuple[dict[str, Any] | None, tuple[float, float, float, float] | None, dict[str, Any] | None]:
    """Place one label for a cluster/component.

    Returns ``(label, stub_segment, conflict)``.
    """
    ordered = sorted(pins, key=lambda p: (p["ref"], p["unit"], p["pin"]))
    angles = [0.0, 90.0, 180.0, 270.0]
    for pin in ordered:
        px, py = float(pin["x"]), float(pin["y"])
        natural = int(round(float(pin.get("angle", 0.0)))) % 360
        angle_order = [natural] + [a for a in angles if int(a) != natural]
        for angle in angle_order:
            if _label_placement_clear(
                px, py, float(angle), text, obstacles, (px, py), planned_wires
            ):
                return (
                    {
                        "text": text,
                        "x": round(px, 4),
                        "y": round(py, 4),
                        "angle": int(angle),
                        "label_type": label_type,
                        "shape": "input" if label_type == "global" else None,
                        "pin": {"ref": pin["ref"], "pin": pin["pin"]},
                    },
                    None,
                    None,
                )
        # Try short stubs along the exit/outward directions.
        dirs = [natural] + [a for a in (0, 90, 180, 270) if a != natural]
        for angle in dirs:
            dx, dy = _dir_vec(float(angle))
            for steps in (1, 2, 3):
                tx = round(px + dx * steps * GRID_MM, 4)
                ty = round(py + dy * steps * GRID_MM, 4)
                if not _polyline_clear([(px, py), (tx, ty)], obstacles, planned_wires):
                    continue
                if not _label_placement_clear(
                    tx, ty, float(angle), text, obstacles, (px, py), planned_wires
                ):
                    continue
                return (
                    {
                        "text": text,
                        "x": tx,
                        "y": ty,
                        "angle": int(angle),
                        "label_type": label_type,
                        "shape": "input" if label_type == "global" else None,
                        "pin": {"ref": pin["ref"], "pin": pin["pin"]},
                    },
                    (px, py, tx, ty),
                    None,
                )
    first = ordered[0]
    return (
        None,
        None,
        {
            "x_mm": round(float(first["x"]), 4),
            "y_mm": round(float(first["y"]), 4),
            "reason": "label_no_space",
            "pins": [{"ref": first["ref"], "pin": first["pin"]}],
            "detail": f"no collision-free label anchor for net label {text!r}",
        },
    )


# ---------------------------------------------------------------------------
# Net enumeration and planning core
# ---------------------------------------------------------------------------


def _pin_public(pin: dict[str, Any]) -> dict[str, Any]:
    return {
        "ref": pin["ref"],
        "pin": pin["pin"],
        "x_mm": round(float(pin["x"]), 4),
        "y_mm": round(float(pin["y"]), 4),
    }


def _is_same_group(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return bool(a.get("group")) and a.get("group") == b.get("group")


def _build_wiring_connectivity(
    units: list[Any], drawing: dict[str, Any]
) -> tuple[
    Any,
    dict[tuple[str, int, str], str],
    dict[str, list[tuple[str, int, str]]],
    set[str],
    set[str],
]:
    """Build wiring connectivity with same-name labels joined (KiCad semantics).

    Returns ``(uf, pin_to_net, net_pins, power_nets, named_nets)``.
    ``uf`` is the geometric union-find after same-name label roots are unioned,
    so label-connected pins form one logical cluster.  Power symbols are not
    unioned globally: they declare a net name, and ``power_nets`` records nets
    that actually contain a power-symbol pin so callers can skip only real
    power nets (never name-substring matches).
    """
    uf, pin_points, _wires, _label_points, _junction_points = _build_geometry_union_find(
        units, drawing
    )

    label_roots: dict[str, tuple[float, float]] = {}
    for x, y, text, _kind in drawing.get("labels", []):
        text = str(text)
        if not text:
            continue
        point = _pt(x, y)
        root = uf.find(point)
        if text in label_roots:
            uf.union(label_roots[text], root)
        else:
            label_roots[text] = root

    declared: dict[tuple[float, float], list[str]] = {}

    def _declare(point: tuple[float, float], name: str) -> None:
        if not name:
            return
        declared.setdefault(uf.find(point), []).append(name)

    for x, y, text, _kind in drawing.get("labels", []):
        _declare(_pt(x, y), str(text))
    for unit in units:
        if unit.is_power and unit.value:
            for pin in unit.current_pins:
                _declare(_pt(pin["x"], pin["y"]), str(unit.value))
            if not unit.current_pins:
                _declare(_pt(unit.x, unit.y), str(unit.value))

    all_roots = sorted({uf.find(point) for point in list(uf.parent)})
    root_index = {root: idx for idx, root in enumerate(all_roots)}
    root_names: dict[tuple[float, float], str] = {}
    named_roots: set[tuple[float, float]] = set()
    for root in all_roots:
        names = sorted(set(declared.get(root, [])))
        if names:
            root_names[root] = names[0]
            named_roots.add(root)
        else:
            root_names[root] = f"N${root_index[root] + 1}"

    pin_to_net: dict[tuple[str, int, str], str] = {}
    net_pins: dict[str, list[tuple[str, int, str]]] = {}
    for key, point in pin_points:
        net = root_names[uf.find(point)]
        pin_to_net[key] = net
        net_pins.setdefault(net, []).append(key)
    for net in net_pins:
        net_pins[net] = sorted(set(net_pins[net]))

    power_nets: set[str] = set()
    for unit in units:
        if not unit.is_power:
            continue
        for pin in unit.current_pins:
            net = pin_to_net.get((unit.ref, unit.unit, pin["number"]))
            if net:
                power_nets.add(net)
        if not unit.current_pins and unit.value in net_pins:
            power_nets.add(str(unit.value))
    named_nets = {root_names[root] for root in named_roots}
    return uf, pin_to_net, net_pins, power_nets, named_nets


def _pin_snapshot(units: list[Any]) -> dict[tuple[str, int, str], dict[str, Any]]:
    snap: dict[tuple[str, int, str], dict[str, Any]] = {}
    for unit in sorted(units, key=lambda u: (u.ref, u.unit)):
        for pin in unit.current_pins:
            key = (unit.ref, unit.unit, str(pin["number"]))
            snap[key] = {
                "ref": unit.ref,
                "unit": unit.unit,
                "pin": str(pin["number"]),
                "x": float(pin["x"]),
                "y": float(pin["y"]),
                "angle": float(pin["angle"]) % 360.0,
                "group": unit.group,
            }
    return snap


def _build_pin_records(units: list[Any], drawing: dict[str, Any]) -> list[dict[str, Any]]:
    no_connect_points = [_pt(x, y) for x, y in drawing.get("no_connects", [])]
    records: list[dict[str, Any]] = []
    for unit in sorted(units, key=lambda u: (u.ref, u.unit)):
        for pin in unit.current_pins:
            point = _pt(pin["x"], pin["y"])
            is_nc = any(_point_eq(point, ncp, _PIN_TOL) for ncp in no_connect_points)
            role = "power_symbol" if unit.is_power else ("no_connect" if is_nc else "signal")
            records.append(
                {
                    "key": (unit.ref, unit.unit, str(pin["number"])),
                    "ref": unit.ref,
                    "unit": unit.unit,
                    "pin": str(pin["number"]),
                    "x": float(pin["x"]),
                    "y": float(pin["y"]),
                    "angle": float(pin["angle"]),
                    "group": unit.group,
                    "role": role,
                    "is_power": bool(unit.is_power),
                    "point": point,
                }
            )
    return records


def _allocate_generated_names(
    net_pins: dict[str, list[tuple[str, int, str]]],
    declared_names: set[str],
    pin_lookup: dict[tuple[str, int, str], dict[str, Any]],
) -> tuple[dict[str, str], dict[str, str]]:
    public_names: dict[str, str] = {}
    sources: dict[str, str] = {}
    used: set[str] = set(declared_names)
    # Existing declared names first.
    for raw in sorted(net_pins):
        if raw in declared_names:
            public_names[raw] = raw
            sources[raw] = "existing"
            used.add(raw)
    anonymous: list[tuple[tuple[str, str, str], str]] = []
    for raw, keys in net_pins.items():
        if raw in declared_names:
            continue
        ordered = sorted(keys)
        lowest = ordered[0] if ordered else ("R?", 1, "?")
        rec = pin_lookup.get(lowest)
        ref = rec["ref"] if rec else lowest[0]
        pin = rec["pin"] if rec else lowest[2]
        anonymous.append(((str(ref), str(pin), raw), raw))
    anonymous.sort(key=lambda item: item[0])
    for (_ref, _pin, raw), _ in anonymous:
        keys = sorted(net_pins[raw])
        rec = pin_lookup.get(keys[0]) if keys else None
        ref = rec["ref"] if rec else "R"
        pin = rec["pin"] if rec else "1"
        base = f"NET_{_sanitize_name_part(ref)}_{_sanitize_name_part(pin)}"
        name = base
        suffix = 2
        while name in used:
            name = f"{base}_{suffix}"
            suffix += 1
        used.add(name)
        public_names[raw] = name
        sources[raw] = "generated"
    return public_names, sources


def _select_pin_pair(
    cluster_a_pins: list[dict[str, Any]],
    cluster_b_pins: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], tuple[Any, ...], float]:
    best: tuple[tuple[Any, ...], dict[str, Any], dict[str, Any], float] | None = None
    for pa in cluster_a_pins:
        for pb in cluster_b_pins:
            same_group = _is_same_group(pa, pb)
            same_rowcol = abs(pa["x"] - pb["x"]) <= _PIN_TOL or abs(pa["y"] - pb["y"]) <= _PIN_TOL
            dist = round(abs(pa["x"] - pb["x"]) + abs(pa["y"] - pb["y"]), 4)
            key = (
                0 if same_group else 1,
                0 if same_rowcol else 1,
                dist,
                pa["ref"],
                pa["pin"],
                pa["unit"],
                pb["ref"],
                pb["pin"],
                pb["unit"],
            )
            if best is None or key < best[0]:
                best = (key, pa, pb, dist)
    if best is None:
        raise ValueError("cannot select a pin pair from empty clusters")
    return best[1], best[2], best[0], best[3]


def _choose_cluster_anchor(
    pins: list[dict[str, Any]],
    existing_wires: list[tuple[float, float, float, float]],
) -> dict[str, Any]:
    ordered = sorted(pins, key=lambda p: (p["ref"], p["unit"], p["pin"]))
    for pin in ordered:
        pt = (pin["x"], pin["y"])
        for ax, ay, bx, by in existing_wires:
            if _point_eq(pt, (ax, ay)) or _point_eq(pt, (bx, by)):
                return pin
    return ordered[0]


def _mst_edges(
    clusters: list[dict[str, Any]],
) -> list[tuple[int, int, dict[str, Any], dict[str, Any]]]:
    """Deterministic Kruskal MST over cluster nodes."""
    n = len(clusters)
    if n <= 1:
        return []
    candidates: list[tuple[tuple[Any, ...], int, int, dict[str, Any], dict[str, Any]]] = []
    for i in range(n):
        for j in range(i + 1, n):
            pa = clusters[i]["anchor"]
            pb = clusters[j]["anchor"]
            same_group = _is_same_group(pa, pb)
            same_rowcol = abs(pa["x"] - pb["x"]) <= _PIN_TOL or abs(pa["y"] - pb["y"]) <= _PIN_TOL
            dist = round(abs(pa["x"] - pb["x"]) + abs(pa["y"] - pb["y"]), 4)
            sort_key = (
                0 if same_group else 1,
                0 if same_rowcol else 1,
                dist,
                pa["ref"],
                pa["pin"],
                pa["unit"],
                pb["ref"],
                pb["pin"],
                pb["unit"],
                i,
                j,
            )
            candidates.append((sort_key, i, j, pa, pb))
    candidates.sort(key=lambda c: c[0])
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    selected: list[tuple[int, int, dict[str, Any], dict[str, Any]]] = []
    for _key, i, j, pa, pb in candidates:
        ri, rj = find(i), find(j)
        if ri == rj:
            continue
        parent[rj] = ri
        selected.append((i, j, pa, pb))
        if len(selected) == n - 1:
            break
    return selected


def _detect_junction_points(
    candidate_points: set[tuple[float, float]],
    wire_segments: list[tuple[float, float, float, float]],
    existing_junctions: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Return sorted branch points that need a new junction.

    Candidate points that coincide with an existing junction are always
    skipped: the schematic already marks that node, so appending another
    junction there would duplicate it.
    """
    out: list[tuple[float, float]] = []
    for pt in sorted(candidate_points):
        if any(_point_eq(pt, ej, _PIN_TOL) for ej in existing_junctions):
            continue
        arms = 0
        for ax, ay, bx, by in wire_segments:
            if _point_eq(pt, (ax, ay)) or _point_eq(pt, (bx, by)):
                arms += 1
            elif _point_on_open_segment(pt[0], pt[1], ax, ay, bx, by, _PIN_TOL):
                arms += 2
        if arms >= 3:
            out.append(pt)
    return out


def _compute_wiring_core(
    schematic_path: str,
    *,
    nets_filter: list[str] | None,
    cross_group: str,
    use_power_symbols: bool,
    use_global_labels: bool,
    net_strategy_overrides: dict[str, str] | None = None,
    label_name_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compute the wiring plan core or return an error dictionary."""
    try:
        fingerprint, _text, raw_tree = _read_raw_schematic(schematic_path)
    except Exception as exc:
        return {"error": f"Failed to read schematic: {exc}", "reason": "invalid_argument"}
    unsupported = _wiring_unsupported_reason(raw_tree)
    if unsupported:
        return {"error": unsupported, "reason": "unsupported"}
    if not os.path.isfile(schematic_path):
        return {"error": f"Schematic not found: {schematic_path}", "reason": "invalid_argument"}
    try:
        sch = safe_schematic(schematic_path)
        units = _collect_units(sch)
    except Exception as exc:
        return {"error": f"Failed to open schematic: {exc}", "reason": "invalid_argument"}
    drawing = _extract_drawing_items(raw_tree)
    full_labels = _extract_labels_full(raw_tree)
    usable, title_block = _usable_area_for(schematic_path)
    if usable["max_x"] <= usable["min_x"] or usable["max_y"] <= usable["min_y"]:
        return {
            "error": "Usable page area is empty; cannot plan wiring",
            "reason": "unsupported",
        }

    (
        uf,
        pin_to_net,
        net_pins_raw,
        power_nets,
        _named_nets,
    ) = _build_wiring_connectivity(units, drawing)
    records = _build_pin_records(units, drawing)
    pin_lookup = {rec["key"]: rec for rec in records}

    declared_names: set[str] = set()
    for lbl in full_labels:
        if lbl.get("text"):
            declared_names.add(str(lbl["text"]))
    for unit in units:
        if unit.is_power and unit.value:
            declared_names.add(str(unit.value))

    public_names, sources = _allocate_generated_names(net_pins_raw, declared_names, pin_lookup)
    raw_by_public = {public_names[raw]: raw for raw in public_names}
    public_sources = {public_names[raw]: sources[raw] for raw in public_names}
    all_public = sorted(raw_by_public)

    if nets_filter:
        unknown = sorted(set(nets_filter) - set(all_public))
        if unknown:
            return {
                "error": f"Unknown net name(s): {', '.join(unknown)}",
                "reason": "invalid_argument",
                "unknown_nets": unknown,
            }
        selected_set = set(nets_filter)
    else:
        selected_set = set(all_public)
    selected_nets = [name for name in all_public if name in selected_set]

    # Validate label-name overrides before any geometry work.
    for net_name, text in (label_name_overrides or {}).items():
        if (
            net_name in public_sources
            and public_sources[net_name] != "generated"
            and text != net_name
        ):
            return {
                "error": (
                    f"cannot rename existing net {net_name!r}; label_names only applies "
                    "to unnamed nets"
                ),
                "reason": "invalid_argument",
            }

    # Deterministic id prefixes per net.
    prefix_map: dict[str, str] = {}
    used_prefix: dict[str, int] = {}
    for name in all_public:
        base = _sanitize_net_code(name)
        count = used_prefix.get(base, 0) + 1
        used_prefix[base] = count
        prefix_map[name] = base if count == 1 else f"{base}_{count}"

    # Existing labels grouped by geometric root.
    labels_by_root: dict[tuple[float, float], list[dict[str, Any]]] = {}
    for lbl in full_labels:
        root = uf.find(_pt(float(lbl["x"]), float(lbl["y"])))
        labels_by_root.setdefault(root, []).append(lbl)

    obstacles_base = _build_obstacles(units, drawing, full_labels, usable)
    existing_wire_segments = [tuple(float(v) for v in w) for w in drawing.get("wires", [])]
    existing_junctions = [_pt(x, y) for x, y in drawing.get("junctions", [])]

    net_payloads: list[dict[str, Any]] = []
    top_conflicts: list[dict[str, Any]] = []
    total_spans = total_segments = total_junctions = total_labels = total_skipped = 0
    all_planned_wire_segs: list[tuple[float, float, float, float]] = []

    for public_net in selected_nets:
        raw_net = raw_by_public[public_net]
        prefix = prefix_map[public_net]
        net_keys = sorted(net_pins_raw.get(raw_net, []))
        net_pins = [pin_lookup[key] for key in net_keys if key in pin_lookup]
        name_source = sources[raw_net]
        strategy_override = (net_strategy_overrides or {}).get(public_net)
        effective_cross = strategy_override or cross_group
        strategy = {"within_group": "wire", "cross_group": effective_cross}
        label_text_default = (label_name_overrides or {}).get(public_net, public_net)
        label_type = "global" if use_global_labels else "local"

        pins_payload = [
            {
                "ref": p["ref"],
                "pin": p["pin"],
                "x_mm": round(p["x"], 4),
                "y_mm": round(p["y"], 4),
                "group": p["group"],
                "role": p["role"],
            }
            for p in net_pins
        ]

        skipped: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        spans: list[dict[str, Any]] = []
        segments: list[dict[str, Any]] = []
        junctions: list[dict[str, Any]] = []
        labels: list[dict[str, Any]] = []
        conflict_idx = 0
        edge_idx = 0
        seg_idx = 0
        label_idx = 0

        is_power_net = raw_net in power_nets
        if use_power_symbols and is_power_net:
            if net_pins:
                skipped.append(
                    {
                        "reason": "power_symbol",
                        "pins": [{"ref": p["ref"], "pin": p["pin"]} for p in net_pins],
                        "detail": (
                            f"net {public_net!r} has power-symbol pin(s); handled by power "
                            "symbols (use_power_symbols=False to wire/label explicitly)"
                        ),
                    }
                )
            net_payloads.append(
                {
                    "net": public_net,
                    "name_source": name_source,
                    "strategy": strategy,
                    "pins": pins_payload,
                    "spans": spans,
                    "edges": edges,
                    "segments": segments,
                    "junctions": junctions,
                    "labels": labels,
                    "skipped": skipped,
                    "conflicts": conflicts,
                }
            )
            total_skipped += len(skipped)
            continue

        # No-connect pins are skipped and not wired.
        nc_pins = [p for p in net_pins if p["role"] == "no_connect"]
        for p in nc_pins:
            skipped.append(
                {
                    "reason": "no_connect",
                    "pins": [{"ref": p["ref"], "pin": p["pin"]}],
                    "detail": f"pin {p['ref']}.{p['pin']} carries a no_connect flag",
                }
            )

        active_pins = [p for p in net_pins if p["role"] == "signal" and not p["is_power"]]
        # Group active pins into existing geometric clusters.
        clusters_map: dict[tuple[float, float], dict[str, Any]] = {}
        for p in active_pins:
            root = uf.find(p["point"])
            cluster = clusters_map.setdefault(
                root,
                {
                    "root": root,
                    "pins": [],
                    "labels": list(labels_by_root.get(root, [])),
                },
            )
            cluster["pins"].append(p)
        clusters = sorted(
            clusters_map.values(),
            key=lambda c: min((p["ref"], p["unit"], p["pin"]) for p in c["pins"]),
        )
        for cluster in clusters:
            cluster["pins"].sort(key=lambda p: (p["ref"], p["unit"], p["pin"]))
            cluster["anchor"] = _choose_cluster_anchor(cluster["pins"], existing_wire_segments)

        # Record pins already connected within a cluster.
        for cluster in clusters:
            if len(cluster["pins"]) >= 2:
                has_cluster_wire = False
                for wire in existing_wire_segments:
                    if uf.find(_pt(wire[0], wire[1])) == cluster["root"]:
                        has_cluster_wire = True
                        break
                reason = "already_connected" if has_cluster_wire else "existing_label"
                skipped.append(
                    {
                        "reason": reason,
                        "pins": [{"ref": p["ref"], "pin": p["pin"]} for p in cluster["pins"]],
                        "detail": (
                            "pins already connected through existing wire geometry"
                            if reason == "already_connected"
                            else "pins already connected through existing labels"
                        ),
                    }
                )
            elif (
                len(cluster["pins"]) == 1
                and any(str(lbl.get("text", "")) == public_net for lbl in cluster["labels"])
                and len(clusters) == 1
            ):
                skipped.append(
                    {
                        "reason": "existing_label",
                        "pins": [
                            {"ref": cluster["pins"][0]["ref"], "pin": cluster["pins"][0]["pin"]}
                        ],
                        "detail": f"pin already carries net label {public_net!r}",
                    }
                )

        mst = _mst_edges(clusters)

        # Determine edge kinds first.
        edge_records: list[dict[str, Any]] = []
        for i, j, pa, pb in mst:
            same_group = _is_same_group(pa, pb)
            if same_group:
                kind = "within_group"
            elif effective_cross == "wire":
                kind = "cross_group_wire"
            else:
                kind = "label"
            edge_records.append(
                {
                    "i": i,
                    "j": j,
                    "from": pa,
                    "to": pb,
                    "kind": kind,
                    "status": None,
                    "reason": None,
                    "route": [],
                }
            )

        # Route all wire edges deterministically.
        planned_wire_segs: list[tuple[float, float, float, float]] = []
        new_uf = _UnionFindLite(len(clusters))
        for edge in edge_records:
            if edge["kind"] not in ("within_group", "cross_group_wire"):
                continue
            from_pin, to_pin = edge["from"], edge["to"]
            interior = None
            for wx1, wy1, wx2, wy2 in existing_wire_segments:
                if _point_eq((from_pin["x"], from_pin["y"]), (wx1, wy1)) or _point_eq(
                    (from_pin["x"], from_pin["y"]), (wx2, wy2)
                ):
                    continue
                if _point_on_open_segment(
                    from_pin["x"], from_pin["y"], wx1, wy1, wx2, wy2, _PIN_TOL
                ):
                    interior = (from_pin["x"], from_pin["y"])
                    break
                if _point_eq((to_pin["x"], to_pin["y"]), (wx1, wy1)) or _point_eq(
                    (to_pin["x"], to_pin["y"]), (wx2, wy2)
                ):
                    continue
                if _point_on_open_segment(to_pin["x"], to_pin["y"], wx1, wy1, wx2, wy2, _PIN_TOL):
                    interior = (to_pin["x"], to_pin["y"])
                    break
            obstacles = _ObstacleSet(
                bboxes=obstacles_base.bboxes,
                pins=obstacles_base.pins,
                existing_wires=obstacles_base.existing_wires,
                junctions=obstacles_base.junctions,
                label_points=obstacles_base.label_points,
                label_boxes=obstacles_base.label_boxes,
                no_connects=obstacles_base.no_connects,
                usable=obstacles_base.usable,
                label_boxes_by_id=obstacles_base.label_boxes_by_id,
            )
            pts, reason = _route_between_pins(
                from_pin, to_pin, obstacles, all_planned_wire_segs, interior
            )
            if pts is None:
                edge["status"] = "conflict"
                edge["reason"] = reason or "blocked_path"
                conflict_id = f"{prefix}/C{conflict_idx}"
                conflict_idx += 1
                conflict_entry = {
                    "id": conflict_id,
                    "x_mm": round(float(from_pin["x"]), 4),
                    "y_mm": round(float(from_pin["y"]), 4),
                    "reason": edge["reason"],
                    "pins": [
                        {"ref": from_pin["ref"], "pin": from_pin["pin"]},
                        {"ref": to_pin["ref"], "pin": to_pin["pin"]},
                    ],
                    "detail": (
                        f"cannot route {public_net!r} from "
                        f"{from_pin['ref']}.{from_pin['pin']} to "
                        f"{to_pin['ref']}.{to_pin['pin']}: {edge['reason']}"
                    ),
                }
                conflicts.append(conflict_entry)
                continue
            edge["status"] = "routed"
            edge["route"] = [[round(x, 4), round(y, 4)] for x, y in pts]
            new_uf.union(edge["i"], edge["j"])
            for a, b in zip(pts, pts[1:]):
                seg_tuple = (round(a[0], 4), round(a[1], 4), round(b[0], 4), round(b[1], 4))
                if _point_eq(a, b, 1e-9):
                    continue
                planned_wire_segs.append(seg_tuple)
                segments.append(
                    {
                        "id": f"{prefix}/S{seg_idx}",
                        "x1": seg_tuple[0],
                        "y1": seg_tuple[1],
                        "x2": seg_tuple[2],
                        "y2": seg_tuple[3],
                        "role": "wire",
                    }
                )
                seg_idx += 1

        # Merge shared trunks and split new wires at branch points.
        if planned_wire_segs:
            merged_wires = _normalize_wire_segments(planned_wire_segs)
            segments = [s for s in segments if s.get("role") != "wire"]
            seg_idx = 0
            for seg_tuple in merged_wires:
                segments.append(
                    {
                        "id": f"{prefix}/S{seg_idx}",
                        "x1": seg_tuple[0],
                        "y1": seg_tuple[1],
                        "x2": seg_tuple[2],
                        "y2": seg_tuple[3],
                        "role": "wire",
                    }
                )
                seg_idx += 1
            all_planned_wire_segs.extend(merged_wires)

        # Label edges: merge within-group wire-connected clusters into
        # components, then place one label per component that lacks one.
        label_comp_edges: list[dict[str, Any]] = [e for e in edge_records if e["kind"] == "label"]
        component_label_state: dict[int, dict[str, Any]] = {}
        if label_comp_edges:
            comp_pins: dict[int, list[dict[str, Any]]] = {}
            for ci, cluster in enumerate(clusters):
                root = new_uf.find(ci)
                comp_pins.setdefault(root, []).extend(cluster["pins"])
            comp_has_existing: dict[int, bool] = {}
            for root, pins in comp_pins.items():
                labels_here: list[dict[str, Any]] = []
                for pin in pins:
                    pin_root = uf.find(pin["point"])
                    labels_here.extend(labels_by_root.get(pin_root, []))
                comp_has_existing[root] = any(
                    str(lbl.get("text", "")) == label_text_default for lbl in labels_here
                )
            # Components involved in label edges need labels if they lack one.
            involved_roots = sorted(
                {new_uf.find(e["i"]) for e in label_comp_edges}
                | {new_uf.find(e["j"]) for e in label_comp_edges}
            )
            for root in involved_roots:
                if comp_has_existing.get(root):
                    component_label_state[root] = {
                        "existing": True,
                        "label": None,
                        "conflict": None,
                    }
                    continue
                pins_for_label = sorted(
                    comp_pins[root], key=lambda p: (p["ref"], p["unit"], p["pin"])
                )
                label_obj, stub_seg, conflict_obj = _place_label_for_component(
                    pins_for_label,
                    label_text_default,
                    label_type,
                    obstacles_base,
                    all_planned_wire_segs,
                )
                if conflict_obj is not None:
                    component_label_state[root] = {
                        "existing": False,
                        "label": None,
                        "conflict": conflict_obj,
                    }
                    continue
                if label_obj is None:
                    component_label_state[root] = {
                        "existing": False,
                        "label": None,
                        "conflict": conflict_obj,
                    }
                    continue
                label_id = f"{prefix}/L{label_idx}"
                label_idx += 1
                label_obj["id"] = label_id
                labels.append(
                    {
                        "id": label_obj["id"],
                        "text": label_obj["text"],
                        "x": label_obj["x"],
                        "y": label_obj["y"],
                        "angle": label_obj["angle"],
                        "label_type": label_obj["label_type"],
                        "shape": label_obj["shape"],
                        "pin": label_obj["pin"],
                    }
                )
                # Add the label box to obstacles so later labels avoid it.
                lbox = _label_bbox(
                    label_obj["x"],
                    label_obj["y"],
                    float(label_obj["angle"]),
                    _label_text_width(label_obj["text"]),
                )
                obstacles_base.label_boxes.append(lbox)
                if stub_seg is not None:
                    sx1, sy1, sx2, sy2 = (round(v, 4) for v in stub_seg)
                    all_planned_wire_segs.append((sx1, sy1, sx2, sy2))
                    segments.append(
                        {
                            "id": f"{prefix}/S{seg_idx}",
                            "x1": sx1,
                            "y1": sy1,
                            "x2": sx2,
                            "y2": sy2,
                            "role": "stub",
                        }
                    )
                    seg_idx += 1
                component_label_state[root] = {
                    "existing": False,
                    "label": label_obj,
                    "conflict": None,
                }

        # Resolve label edges.
        for edge in label_comp_edges:
            ri = new_uf.find(edge["i"])
            rj = new_uf.find(edge["j"])
            slot_i = component_label_state.get(ri)
            slot_j = component_label_state.get(rj)
            if slot_i is None or slot_j is None:
                # Component not involved (should not happen); treat as conflict.
                edge["status"] = "conflict"
                edge["reason"] = "label_no_space"
                cid = f"{prefix}/C{conflict_idx}"
                conflict_idx += 1
                conflicts.append(
                    {
                        "id": cid,
                        "x_mm": round(float(edge["from"]["x"]), 4),
                        "y_mm": round(float(edge["from"]["y"]), 4),
                        "reason": "label_no_space",
                        "pins": [
                            {"ref": edge["from"]["ref"], "pin": edge["from"]["pin"]},
                            {"ref": edge["to"]["ref"], "pin": edge["to"]["pin"]},
                        ],
                        "detail": f"no label anchor available for net {public_net!r}",
                    }
                )
                continue
            bad = None
            for slot in (slot_i, slot_j):
                if slot.get("conflict"):
                    bad = slot["conflict"]
                    break
            if bad is not None:
                edge["status"] = "conflict"
                edge["reason"] = "label_no_space"
                cid = f"{prefix}/C{conflict_idx}"
                conflict_idx += 1
                conflicts.append(
                    {
                        "id": cid,
                        "x_mm": bad["x_mm"],
                        "y_mm": bad["y_mm"],
                        "reason": "label_no_space",
                        "pins": [
                            {"ref": edge["from"]["ref"], "pin": edge["from"]["pin"]},
                            {"ref": edge["to"]["ref"], "pin": edge["to"]["pin"]},
                        ],
                        "detail": bad["detail"],
                    }
                )
                continue
            if slot_i.get("existing") and slot_j.get("existing"):
                edge["status"] = "skipped"
                edge["reason"] = "existing_label"
                skipped.append(
                    {
                        "reason": "existing_label",
                        "pins": [
                            {"ref": edge["from"]["ref"], "pin": edge["from"]["pin"]},
                            {"ref": edge["to"]["ref"], "pin": edge["to"]["pin"]},
                        ],
                        "detail": (
                            f"both clusters of net {public_net!r} already carry label "
                            f"{label_text_default!r}"
                        ),
                    }
                )
            else:
                edge["status"] = "labelled"
                edge["reason"] = None

        # An explicit label_names override on an anonymous net names that net
        # even when the net has no cross-group edge to carry a label.
        if (
            name_source == "generated"
            and public_net in (label_name_overrides or {})
            and label_text_default != public_net
            and not labels
            and clusters
        ):
            pins_for_label = sorted(
                clusters[0]["pins"], key=lambda p: (p["ref"], p["unit"], p["pin"])
            )
            label_obj, stub_seg, conflict_obj = _place_label_for_component(
                pins_for_label,
                label_text_default,
                label_type,
                obstacles_base,
                all_planned_wire_segs,
            )
            if conflict_obj is not None:
                conflict_id = f"{prefix}/C{conflict_idx}"
                conflict_idx += 1
                conflicts.append(
                    {
                        "id": conflict_id,
                        "x_mm": conflict_obj["x_mm"],
                        "y_mm": conflict_obj["y_mm"],
                        "reason": "label_no_space",
                        "pins": conflict_obj["pins"],
                        "detail": conflict_obj["detail"],
                    }
                )
            elif label_obj is not None:
                label_obj["id"] = f"{prefix}/L{label_idx}"
                label_idx += 1
                labels.append(
                    {
                        "id": label_obj["id"],
                        "text": label_obj["text"],
                        "x": label_obj["x"],
                        "y": label_obj["y"],
                        "angle": label_obj["angle"],
                        "label_type": label_obj["label_type"],
                        "shape": label_obj["shape"],
                        "pin": label_obj["pin"],
                    }
                )
                lbox = _label_bbox(
                    label_obj["x"],
                    label_obj["y"],
                    float(label_obj["angle"]),
                    _label_text_width(label_obj["text"]),
                )
                obstacles_base.label_boxes.append(lbox)
                if stub_seg is not None:
                    sx1, sy1, sx2, sy2 = (round(v, 4) for v in stub_seg)
                    all_planned_wire_segs.append((sx1, sy1, sx2, sy2))
                    segments.append(
                        {
                            "id": f"{prefix}/S{seg_idx}",
                            "x1": sx1,
                            "y1": sy1,
                            "x2": sx2,
                            "y2": sy2,
                            "role": "stub",
                        }
                    )
                    seg_idx += 1

        # Build public spans and edges in deterministic order.
        for edge_idx, edge in enumerate(edge_records):
            from_p, to_p = edge["from"], edge["to"]
            if edge["status"] == "skipped":
                span_kind = "existing"
            elif edge["kind"] == "within_group":
                span_kind = "within_group"
            else:
                span_kind = "cross_group_wire"
            spans.append(
                {
                    "from": _pin_public(from_p),
                    "to": _pin_public(to_p),
                    "kind": span_kind,
                }
            )
            edges.append(
                {
                    "id": f"{prefix}/E{edge_idx}",
                    "from": _pin_public(from_p),
                    "to": _pin_public(to_p),
                    "kind": edge["kind"],
                    "route": edge["route"],
                    "status": edge["status"],
                    "reason": edge["reason"],
                }
            )

        # Junction detection on new + existing net wire geometry.
        candidate_points: set[tuple[float, float]] = set()
        for seg in segments:
            candidate_points.add(_pt(seg["x1"], seg["y1"]))
            candidate_points.add(_pt(seg["x2"], seg["y2"]))
        for p in active_pins:
            candidate_points.add(p["point"])
        net_cluster_roots = {c["root"] for c in clusters}
        net_existing_wires: list[tuple[float, float, float, float]] = []
        for wire in existing_wire_segments:
            root = uf.find(_pt(wire[0], wire[1]))
            root2 = uf.find(_pt(wire[2], wire[3]))
            if root in net_cluster_roots or root2 in net_cluster_roots:
                net_existing_wires.append(wire)
                candidate_points.add(_pt(wire[0], wire[1]))
                candidate_points.add(_pt(wire[2], wire[3]))
        all_new_wires = [
            (float(s["x1"]), float(s["y1"]), float(s["x2"]), float(s["y2"])) for s in segments
        ]
        for junc_idx, pt in enumerate(
            _detect_junction_points(
                candidate_points, net_existing_wires + all_new_wires, existing_junctions
            )
        ):
            junctions.append(
                {
                    "id": f"{prefix}/J{junc_idx}",
                    "x": round(pt[0], 4),
                    "y": round(pt[1], 4),
                }
            )

        net_payload = {
            "net": public_net,
            "name_source": name_source,
            "strategy": strategy,
            "pins": pins_payload,
            "spans": spans,
            "edges": edges,
            "segments": segments,
            "junctions": junctions,
            "labels": labels,
            "skipped": skipped,
            "conflicts": conflicts,
        }
        net_payloads.append(net_payload)
        total_spans += len(spans)
        total_segments += len(segments)
        total_junctions += len(junctions)
        total_labels += len(labels)
        total_skipped += len(skipped)
        for c in conflicts:
            flat = dict(c)
            flat["net"] = public_net
            top_conflicts.append(flat)

    metrics = {
        "net_count": len(net_payloads),
        "span_count": total_spans,
        "segment_count": total_segments,
        "junction_count": total_junctions,
        "label_count": total_labels,
        "skipped_count": total_skipped,
        "conflict_count": len(top_conflicts),
    }
    return {
        "success": True,
        "schematic_path": os.path.realpath(os.path.abspath(schematic_path)),
        "fingerprint": fingerprint,
        "parameters": {
            "nets": sorted(nets_filter) if nets_filter is not None else None,
            "cross_group": cross_group,
            "use_power_symbols": use_power_symbols,
            "use_global_labels": use_global_labels,
            "grid_mm": GRID_MM,
        },
        "nets": net_payloads,
        "metrics": metrics,
        "conflicts": top_conflicts,
        "selected_nets": selected_nets,
        "pin_snapshot": {f"{k[0]}\x1f{k[1]}\x1f{k[2]}": v for k, v in _pin_snapshot(units).items()},
        "_raw_title_block": title_block,
    }


class _UnionFindLite:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _public_plan_payload(
    core: dict[str, Any], plan_id: str, created_at: float, expires_at: float
) -> dict[str, Any]:
    return {
        "success": True,
        "plan_id": plan_id,
        "schematic_path": core["schematic_path"],
        "fingerprint": core["fingerprint"],
        "created_at": created_at,
        "expires_at": expires_at,
        "parameters": core["parameters"],
        "nets": core["nets"],
        "metrics": core["metrics"],
        "conflicts": core["conflicts"],
    }


# ---------------------------------------------------------------------------
# Public planning computation (read-only)
# ---------------------------------------------------------------------------


def _build_wiring_plan_payload(
    schematic_path: str,
    nets: list[str] | None,
    cross_group: str,
    use_power_symbols: bool,
    use_global_labels: bool,
) -> dict[str, Any]:
    if not isinstance(schematic_path, str) or not schematic_path.endswith(".kicad_sch"):
        return {
            "error": f"Not a .kicad_sch file: {schematic_path!r}",
            "reason": "invalid_argument",
        }
    if not os.path.isfile(schematic_path):
        return {
            "error": f"Schematic not found: {schematic_path}",
            "reason": "invalid_argument",
        }
    if cross_group not in _VALID_CROSS_GROUP:
        return {
            "error": f"cross_group must be one of {list(_VALID_CROSS_GROUP)} (got {cross_group!r})",
            "reason": "invalid_argument",
        }
    if not isinstance(use_power_symbols, bool):
        return {
            "error": f"use_power_symbols must be a bool (got {use_power_symbols!r})",
            "reason": "invalid_argument",
        }
    if not isinstance(use_global_labels, bool):
        return {
            "error": f"use_global_labels must be a bool (got {use_global_labels!r})",
            "reason": "invalid_argument",
        }
    if nets is not None:
        if not isinstance(nets, list) or not all(isinstance(n, str) and n for n in nets):
            return {
                "error": "nets must be null or a list of non-empty strings",
                "reason": "invalid_argument",
            }
    norm_nets = list(nets) if nets else None

    core = _compute_wiring_core(
        schematic_path,
        nets_filter=norm_nets,
        cross_group=cross_group,
        use_power_symbols=use_power_symbols,
        use_global_labels=use_global_labels,
    )
    if core.get("error"):
        return core

    params_for_id = {
        "kind": "schematic-wiring-v1",
        "path": core["schematic_path"],
        "fingerprint": core["fingerprint"],
        "nets": sorted(core["selected_nets"]),
        "cross_group": cross_group,
        "use_power_symbols": use_power_symbols,
        "use_global_labels": use_global_labels,
        "grid_mm": GRID_MM,
    }
    digest = hashlib.sha256(
        json.dumps(params_for_id, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:24]
    plan_id = f"wiringplan-{digest}"

    now = _plan_now()
    with _WIRING_PLANS_LOCK:
        existing = _WIRING_PLANS.get(plan_id)
        if existing is not None and now - existing.created_at <= _WIRING_PLAN_TTL_SECONDS:
            return existing.payload
        if existing is not None:
            _WIRING_PLANS.pop(plan_id, None)
        expires_at = now + _WIRING_PLAN_TTL_SECONDS
        payload = _public_plan_payload(core, plan_id, now, expires_at)
        snapshot_clean: dict[tuple[str, int, str], dict[str, Any]] = {}
        for k, v in core["pin_snapshot"].items():
            parts = k.split("\x1f")
            snapshot_clean[(parts[0], int(parts[1]), parts[2])] = v
        record = _SchematicWiringPlan(
            plan_id=plan_id,
            schematic_path=core["schematic_path"],
            fingerprint=core["fingerprint"],
            created_at=now,
            expires_at=expires_at,
            parameters=core["parameters"],
            selected_nets=list(core["selected_nets"]),
            payload=payload,
            pin_snapshot=snapshot_clean,
        )
        _WIRING_PLANS[plan_id] = record
        _prune_wiring_plans(now)
    return payload


# ---------------------------------------------------------------------------
# Apply helpers
# ---------------------------------------------------------------------------


def _parse_snapshot_key(key: str) -> tuple[str, int, str]:
    parts = key.split("\x1f")
    return (parts[0], int(parts[1]), parts[2])


def _validate_pin_snapshot(record: _SchematicWiringPlan, units: list[Any]) -> dict[str, Any] | None:
    current = _pin_snapshot(units)
    for key in sorted(record.pin_snapshot):
        expected = record.pin_snapshot[key]
        actual = current.get(key)
        if actual is None:
            return {
                "error": (
                    f"Pin {expected['ref']}.{expected['pin']} (unit {expected['unit']}) "
                    "no longer exists; create a new wiring plan."
                ),
                "reason": "stale_plan",
                "detail": {
                    "ref": expected["ref"],
                    "unit": expected["unit"],
                    "pin": expected["pin"],
                    "change": "missing",
                },
            }
        angle_delta = ((float(actual["angle"]) - float(expected["angle"]) + 180.0) % 360.0) - 180.0
        if (
            abs(float(actual["x"]) - float(expected["x"])) > _PIN_TOL
            or abs(float(actual["y"]) - float(expected["y"])) > _PIN_TOL
            or abs(angle_delta) > 1e-3
        ):
            return {
                "error": (
                    f"Pin {expected['ref']}.{expected['pin']} (unit {expected['unit']}) "
                    "moved or rotated since the wiring plan was created; create a new plan."
                ),
                "reason": "stale_plan",
                "detail": {
                    "ref": expected["ref"],
                    "unit": expected["unit"],
                    "pin": expected["pin"],
                    "change": "moved_or_rotated",
                },
            }
    for key in sorted(current):
        if key not in record.pin_snapshot:
            actual = current[key]
            return {
                "error": (
                    f"New pin {actual['ref']}.{actual['pin']} (unit {actual['unit']}) "
                    "appeared since the wiring plan was created; create a new plan."
                ),
                "reason": "stale_plan",
                "detail": {
                    "ref": actual["ref"],
                    "unit": actual["unit"],
                    "pin": actual["pin"],
                    "change": "added",
                },
            }
    return None


def _collect_plan_item_ids(payload: dict[str, Any]) -> dict[str, list[str]]:
    by_net: dict[str, list[str]] = {}
    for net in payload.get("nets", []):
        ids: list[str] = []
        for key in ("segments", "junctions", "labels"):
            for item in net.get(key, []):
                ids.append(str(item["id"]))
        by_net[str(net["net"])] = ids
    return by_net


def _pin_partition(
    units: list[Any], drawing: dict[str, Any]
) -> list[frozenset[tuple[str, int, str]]]:
    _uf, pin_to_net, _net_pins, _power, _named = _build_wiring_connectivity(units, drawing)
    groups: dict[str, set[tuple[str, int, str]]] = {}
    for key, net in pin_to_net.items():
        if str(key[0]).startswith("#"):
            continue
        groups.setdefault(net, set()).add(key)
    return sorted((frozenset(g) for g in groups.values()), key=lambda g: sorted(g))


def _named_pin_map(units: list[Any], drawing: dict[str, Any]) -> dict[tuple[str, int, str], str]:
    _uf, pin_to_net, _net_pins, _power, named_nets = _build_wiring_connectivity(units, drawing)
    return {
        key: net
        for key, net in pin_to_net.items()
        if net in named_nets and not str(key[0]).startswith("#")
    }


def _check_legality(
    units: list[Any],
    before_drawing: dict[str, Any],
    selected_nets_objs: list[dict[str, Any]],
) -> dict[str, Any] | None:
    before = _pin_partition(units, before_drawing)
    before_named = _named_pin_map(units, before_drawing)
    after_drawing = {
        "wires": list(before_drawing.get("wires", [])),
        "junctions": list(before_drawing.get("junctions", [])),
        "labels": list(before_drawing.get("labels", [])),
        "no_connects": list(before_drawing.get("no_connects", [])),
    }
    for net_obj in selected_nets_objs:
        for seg in net_obj["segments"]:
            after_drawing["wires"].append(
                (float(seg["x1"]), float(seg["y1"]), float(seg["x2"]), float(seg["y2"]))
            )
        for j in net_obj["junctions"]:
            after_drawing["junctions"].append((float(j["x"]), float(j["y"])))
        for lbl in net_obj["labels"]:
            kind = "global_label" if lbl.get("label_type") == "global" else "label"
            after_drawing["labels"].append(
                (float(lbl["x"]), float(lbl["y"]), str(lbl["text"]), kind)
            )
    after = _pin_partition(units, after_drawing)
    if before != after:
        return {
            "error": (
                "Applying the selected wiring plan would change the schematic's pin "
                "connectivity partition; nothing written."
            ),
            "reason": "legality_failed",
            "detail": {
                "before_net_count": len(before),
                "after_net_count": len(after),
            },
        }
    after_named = _named_pin_map(units, after_drawing)
    changed_named = [
        {
            "ref": key[0],
            "unit": key[1],
            "pin": key[2],
            "before": before_named[key],
            "after": after_named.get(key),
        }
        for key in sorted(before_named)
        if after_named.get(key) != before_named[key]
    ]
    if changed_named:
        return {
            "error": (
                "Applying the selected wiring plan would rename or merge an existing "
                "named net; nothing written."
            ),
            "reason": "legality_failed",
            "detail": {"changed_named_pins": changed_named[:20]},
        }
    return None


def _deterministic_uuid(plan_id: str, item_id: str) -> str:
    return str(uuid.uuid5(_UUID_NAMESPACE, f"{plan_id}:{item_id}"))


def _wire_node(ax: float, ay: float, bx: float, by: float, uid: str) -> list[Any]:
    return [
        sexpdata.Symbol("wire"),
        [
            sexpdata.Symbol("pts"),
            [sexpdata.Symbol("xy"), ax, ay],
            [sexpdata.Symbol("xy"), bx, by],
        ],
        [
            sexpdata.Symbol("stroke"),
            [sexpdata.Symbol("width"), 0],
            [sexpdata.Symbol("type"), sexpdata.Symbol("default")],
        ],
        [sexpdata.Symbol("uuid"), uid],
    ]


def _junction_node(x: float, y: float, uid: str) -> list[Any]:
    return [
        sexpdata.Symbol("junction"),
        [sexpdata.Symbol("at"), x, y],
        [sexpdata.Symbol("diameter"), 0],
        [sexpdata.Symbol("color"), 0, 0, 0, 0],
        [sexpdata.Symbol("uuid"), uid],
    ]


def _label_node(
    text: str, x: float, y: float, angle: int, label_type: str, shape: str | None, uid: str
) -> list[Any]:
    justify = "right" if angle in (180, 270) else "left"
    if label_type == "global":
        shape_value = shape or "input"
        return [
            sexpdata.Symbol("global_label"),
            text,
            [sexpdata.Symbol("shape"), sexpdata.Symbol(shape_value)],
            [sexpdata.Symbol("at"), x, y, angle],
            [
                sexpdata.Symbol("effects"),
                [sexpdata.Symbol("font"), [sexpdata.Symbol("size"), 1.27, 1.27]],
                [sexpdata.Symbol("justify"), sexpdata.Symbol(justify)],
            ],
            [sexpdata.Symbol("uuid"), uid],
        ]
    return [
        sexpdata.Symbol("label"),
        text,
        [sexpdata.Symbol("at"), x, y, angle],
        [
            sexpdata.Symbol("effects"),
            [sexpdata.Symbol("font"), [sexpdata.Symbol("size"), 1.27, 1.27]],
            [
                sexpdata.Symbol("justify"),
                sexpdata.Symbol(justify),
                sexpdata.Symbol("bottom"),
            ],
        ],
        [sexpdata.Symbol("uuid"), uid],
    ]


def _validate_apply_args(
    payload: dict[str, Any],
    nets: Any,
    items: Any,
    net_strategies: Any,
    label_names: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Validate selection/override arguments.

    Explicit empty ``nets``/``items`` lists and an empty intersection are
    ``invalid_argument``; ``label_names`` may only rename
    ``name_source == "generated"`` nets (the same existing name is a no-op).
    Returns ``(error, parsed)`` where parsed has normalized selections.
    """
    plan_net_names = [str(n["net"]) for n in payload.get("nets", [])]
    plan_net_sources = {
        str(n["net"]): str(n.get("name_source", "existing")) for n in payload.get("nets", [])
    }
    item_ids_by_net = _collect_plan_item_ids(payload)
    all_item_ids = {item for ids in item_ids_by_net.values() for item in ids}

    selected_nets_filter: set[str] | None = None
    if nets is not None:
        if not isinstance(nets, list) or not all(isinstance(n, str) and n for n in nets):
            return (
                {
                    "error": "nets must be null or a list of plan net names",
                    "reason": "invalid_argument",
                },
                {},
            )
        if len(set(nets)) != len(nets):
            return (
                {"error": "nets must not contain duplicate entries", "reason": "invalid_argument"},
                {},
            )
        if not nets:
            return (
                {
                    "error": "empty selection; omit the argument to apply the whole plan",
                    "reason": "invalid_argument",
                },
                {},
            )
        unknown = sorted(set(nets) - set(plan_net_names))
        if unknown:
            return (
                {
                    "error": f"Unknown plan net name(s): {', '.join(unknown)}",
                    "reason": "invalid_argument",
                },
                {},
            )
        if nets:
            selected_nets_filter = set(nets)

    item_filter: set[str] | None = None
    if items is not None:
        if not isinstance(items, list) or not all(isinstance(i, str) and i for i in items):
            return (
                {
                    "error": "items must be null or a list of plan item ids",
                    "reason": "invalid_argument",
                },
                {},
            )
        if len(set(items)) != len(items):
            return (
                {
                    "error": "items must not contain duplicate entries",
                    "reason": "invalid_argument",
                },
                {},
            )
        if not items:
            return (
                {
                    "error": "empty selection; omit the argument to apply the whole plan",
                    "reason": "invalid_argument",
                },
                {},
            )
        unknown_items = sorted(set(items) - all_item_ids)
        if unknown_items:
            return (
                {
                    "error": f"Unknown plan item id(s): {', '.join(unknown_items)}",
                    "reason": "invalid_argument",
                },
                {},
            )
        if items:
            item_filter = set(items)

    strategies: dict[str, str] = {}
    if net_strategies is not None:
        if not isinstance(net_strategies, dict):
            return (
                {
                    "error": "net_strategies must be an object mapping net name to 'label'|'wire'",
                    "reason": "invalid_argument",
                },
                {},
            )
        for net_name, strategy in net_strategies.items():
            if net_name not in plan_net_names:
                return (
                    {
                        "error": f"net_strategies references unknown plan net {net_name!r}",
                        "reason": "invalid_argument",
                    },
                    {},
                )
            if strategy not in _VALID_CROSS_GROUP:
                return (
                    {
                        "error": (
                            f"net_strategies[{net_name!r}] must be 'label' or 'wire' "
                            f"(got {strategy!r})"
                        ),
                        "reason": "invalid_argument",
                    },
                    {},
                )
            strategies[net_name] = strategy

    overrides: dict[str, str] = {}
    if label_names is not None:
        if not isinstance(label_names, dict):
            return (
                {
                    "error": "label_names must be an object mapping net name to label text",
                    "reason": "invalid_argument",
                },
                {},
            )
        for net_name, text in label_names.items():
            if net_name not in plan_net_names:
                return (
                    {
                        "error": f"label_names references unknown plan net {net_name!r}",
                        "reason": "invalid_argument",
                    },
                    {},
                )
            if (
                not isinstance(text, str)
                or not text
                or text != text.strip()
                or any(ch in text for ch in ("\n", "\r", "\t"))
            ):
                return (
                    {
                        "error": (
                            f"label_names[{net_name!r}] must be a non-empty single-line "
                            "string without leading/trailing whitespace"
                        ),
                        "reason": "invalid_argument",
                    },
                    {},
                )
            if plan_net_sources.get(net_name) != "generated" and text != net_name:
                return (
                    {
                        "error": (
                            f"cannot rename existing net {net_name!r}; label_names only "
                            "applies to unnamed nets"
                        ),
                        "reason": "invalid_argument",
                    },
                    {},
                )
            overrides[net_name] = text
        # Different nets may not end up with the same label name.
        final_names: dict[str, str] = {}
        for net_name in plan_net_names:
            final = overrides.get(net_name, net_name)
            if final in final_names and final_names[final] != net_name:
                return (
                    {
                        "error": (
                            f"label name {final!r} is assigned to two different nets "
                            f"({final_names[final]!r} and {net_name!r})"
                        ),
                        "reason": "invalid_argument",
                    },
                    {},
                )
            final_names[final] = net_name

    return (
        None,
        {
            "selected_nets_filter": selected_nets_filter,
            "item_filter": item_filter,
            "strategies": strategies,
            "label_names": overrides,
            "plan_net_names": plan_net_names,
        },
    )


def _select_recomputed_objects(
    payload: dict[str, Any],
    selected_nets_filter: set[str] | None,
    item_filter: set[str] | None,
    strategies: dict[str, str],
    label_names: dict[str, str],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for net in payload.get("nets", []):
        net_name = str(net["net"])
        if selected_nets_filter is not None and net_name not in selected_nets_filter:
            continue
        segs = [s for s in net.get("segments", []) if item_filter is None or s["id"] in item_filter]
        juncs = [
            j for j in net.get("junctions", []) if item_filter is None or j["id"] in item_filter
        ]
        labels = [l for l in net.get("labels", []) if item_filter is None or l["id"] in item_filter]
        if not (segs or juncs or labels):
            continue
        out.append(
            {
                "net": net_name,
                "segments": segs,
                "junctions": juncs,
                "labels": labels,
                "cross_group": strategies.get(
                    net_name, (net.get("strategy") or {}).get("cross_group", "label")
                ),
            }
        )
    return out


def _write_selected_objects(
    path: str,
    plan_id: str,
    selected: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    """Append selected objects to the schematic.

    Returns ``(backup_path, error_message)``.
    """
    try:
        sch = safe_schematic(path)
    except Exception as exc:
        return None, f"Failed to open schematic for writing: {exc}"
    try:
        for net_obj in selected:
            for seg in net_obj["segments"]:
                uid = _deterministic_uuid(plan_id, str(seg["id"]))
                sch.new_from_list(
                    _wire_node(
                        float(seg["x1"]),
                        float(seg["y1"]),
                        float(seg["x2"]),
                        float(seg["y2"]),
                        uid,
                    )
                )
            for j in net_obj["junctions"]:
                uid = _deterministic_uuid(plan_id, str(j["id"]))
                sch.new_from_list(_junction_node(float(j["x"]), float(j["y"]), uid))
            for lbl in net_obj["labels"]:
                uid = _deterministic_uuid(plan_id, str(lbl["id"]))
                sch.new_from_list(
                    _label_node(
                        str(lbl["text"]),
                        float(lbl["x"]),
                        float(lbl["y"]),
                        int(lbl.get("angle", 0)),
                        str(lbl.get("label_type", "local")),
                        lbl.get("shape"),
                        uid,
                    )
                )
        backup = save_schematic(path, sch)
        return backup, None
    except OSError as exc:
        return None, f"Failed to write schematic: {exc}"
    except Exception as exc:
        return None, f"Failed to apply wiring plan: {exc}"


def _apply_wiring_plan(
    plan_id: str,
    schematic_path: str,
    nets: list[str] | None,
    items: list[str] | None,
    net_strategies: dict[str, str] | None,
    label_names: dict[str, str] | None,
) -> dict[str, Any]:
    if not isinstance(plan_id, str) or not plan_id:
        return {"error": "plan_id must be a non-empty string", "reason": "invalid_argument"}
    if not isinstance(schematic_path, str) or not schematic_path:
        return {
            "error": "schematic_path must be a non-empty string",
            "reason": "invalid_argument",
        }

    with _WIRING_PLANS_LOCK:
        record = _WIRING_PLANS.get(plan_id)
        if record is None:
            return {
                "error": f"Unknown schematic wiring plan {plan_id!r}; create a new plan.",
                "reason": "plan_not_found",
            }
        now = _plan_now()
        if now - record.created_at > _WIRING_PLAN_TTL_SECONDS:
            _WIRING_PLANS.pop(plan_id, None)
            return {
                "error": f"Schematic wiring plan {plan_id!r} has expired; create a new plan.",
                "reason": "plan_expired",
            }
        plan_path = record.schematic_path
        expected_fp = record.fingerprint

    if os.path.realpath(os.path.abspath(schematic_path)) != plan_path:
        return {
            "error": (
                f"schematic_path {schematic_path!r} does not match the path recorded in "
                f"plan {plan_id!r} ({plan_path!r})"
            ),
            "reason": "invalid_argument",
        }

    lock = route_lock_for(plan_path)
    if not lock.acquire(timeout=_WIRING_LOCK_TIMEOUT_S):
        return {
            "error": f"Timed out waiting for the schematic file lock on {plan_path!r}",
            "reason": "busy",
        }
    try:
        with _WIRING_PLANS_LOCK:
            record = _WIRING_PLANS.get(plan_id)
            if record is None:
                return {
                    "error": f"Unknown schematic wiring plan {plan_id!r}; create a new plan.",
                    "reason": "plan_not_found",
                }
            now = _plan_now()
            if now - record.created_at > _WIRING_PLAN_TTL_SECONDS:
                _WIRING_PLANS.pop(plan_id, None)
                return {
                    "error": f"Schematic wiring plan {plan_id!r} has expired; create a new plan.",
                    "reason": "plan_expired",
                }
            record_copy = record

        if not os.path.isfile(plan_path):
            return {
                "error": f"Schematic file no longer exists: {plan_path}",
                "reason": "stale_plan",
            }
        try:
            fingerprint_now = _fingerprint_file(plan_path)
        except OSError as exc:
            return {"error": f"Failed to read schematic: {exc}", "reason": "stale_plan"}
        if fingerprint_now != expected_fp:
            return {
                "error": (
                    f"Schematic {plan_path!r} changed since the wiring plan was created; "
                    "nothing written. Create a new plan."
                ),
                "reason": "stale_plan",
            }

        error, parsed = _validate_apply_args(
            record_copy.payload, nets, items, net_strategies, label_names
        )
        if error is not None:
            return error

        try:
            _fp, _text, raw_tree = _read_raw_schematic(plan_path)
            sch = safe_schematic(plan_path)
            units = _collect_units(sch)
        except Exception as exc:
            return {
                "error": f"Failed to open schematic: {exc}",
                "reason": "invalid_argument",
            }

        snapshot_error = _validate_pin_snapshot(record_copy, units)
        if snapshot_error is not None:
            return snapshot_error

        # Recompute the plan in memory with overrides for the recorded net set.
        recomputed = _compute_wiring_core(
            plan_path,
            nets_filter=list(record_copy.selected_nets),
            cross_group=str(record_copy.parameters.get("cross_group", "label")),
            use_power_symbols=bool(record_copy.parameters.get("use_power_symbols", True)),
            use_global_labels=bool(record_copy.parameters.get("use_global_labels", False)),
            net_strategy_overrides=parsed["strategies"],
            label_name_overrides=parsed["label_names"],
        )
        if recomputed.get("error"):
            return recomputed

        selected_filter = parsed["selected_nets_filter"]
        item_filter = parsed["item_filter"]

        selected_objs = _select_recomputed_objects(
            recomputed,
            selected_filter,
            item_filter,
            parsed["strategies"],
            parsed["label_names"],
        )

        # Validate requested item ids still exist in the recomputed plan for
        # selected nets (overrides can change item composition).
        if item_filter is not None:
            recomputed_all_ids = {
                str(item["id"])
                for net in recomputed.get("nets", [])
                for key in ("segments", "junctions", "labels")
                for item in net.get(key, [])
            }
            missing_after_override = sorted(i for i in item_filter if i not in recomputed_all_ids)
            if missing_after_override:
                return {
                    "error": (
                        "Item id(s) not available after overrides: "
                        + ", ".join(missing_after_override)
                    ),
                    "reason": "invalid_argument",
                }
            if not selected_objs:
                return {
                    "error": "selection matches no items; nothing written",
                    "reason": "invalid_argument",
                }

        # Conflict re-check is scoped to the nets actually selected by the
        # nets/items filters (all nets only when neither filter is given).
        if selected_filter is None and item_filter is None:
            selected_names_for_conflict = {
                str(net.get("net")) for net in recomputed.get("nets", [])
            }
        else:
            selected_names_for_conflict = set()
            for net in recomputed.get("nets", []):
                net_name = str(net.get("net"))
                if selected_filter is not None and net_name not in selected_filter:
                    continue
                if item_filter is not None:
                    net_ids = {
                        str(item["id"])
                        for key in ("segments", "junctions", "labels")
                        for item in net.get(key, [])
                    }
                    if not (net_ids & item_filter):
                        continue
                selected_names_for_conflict.add(net_name)
        relevant_conflicts = [
            c
            for c in recomputed.get("conflicts", [])
            if c.get("net") in selected_names_for_conflict
        ]
        if relevant_conflicts:
            return {
                "error": (
                    f"Wiring plan has {len(relevant_conflicts)} conflict(s) on the selected "
                    "net(s); nothing written."
                ),
                "reason": "conflicts",
                "conflicts": relevant_conflicts,
            }

        before_drawing = _extract_drawing_items(raw_tree)
        existing_label_texts = {
            str(label[2]) for label in before_drawing.get("labels", []) if len(label) >= 3
        }
        _uf, _pin_to_net, _net_pins, _power, existing_named_nets = _build_wiring_connectivity(
            units, before_drawing
        )
        for net_name, text in parsed["label_names"].items():
            if text != net_name and (text in existing_label_texts or text in existing_named_nets):
                return {
                    "error": (
                        f"label name {text!r} for net {net_name!r} is already used by an "
                        "existing schematic net"
                    ),
                    "reason": "invalid_argument",
                }
        legality_error = _check_legality(units, before_drawing, selected_objs)
        if legality_error is not None:
            return legality_error

        if not selected_objs:
            return {
                "success": True,
                "plan_id": plan_id,
                "schematic_path": plan_path,
                "applied": {
                    "nets": [],
                    "items": [],
                    "segments": 0,
                    "junctions": 0,
                    "labels": 0,
                    "per_net": [],
                },
                "backup_path": None,
                "fingerprint_before": fingerprint_now,
                "fingerprint_after": fingerprint_now,
            }

        # Re-check the fingerprint immediately before writing.
        if _fingerprint_file(plan_path) != expected_fp:
            return {
                "error": (
                    f"Schematic {plan_path!r} changed while the wiring plan was being "
                    "applied; nothing written."
                ),
                "reason": "stale_plan",
            }

        backup_path, write_error = _write_selected_objects(plan_path, plan_id, selected_objs)
        if write_error is not None:
            return {"error": write_error, "reason": "write_failed"}

        try:
            fingerprint_after = _fingerprint_file(plan_path)
        except OSError as exc:
            return {
                "error": f"Failed to stamp written schematic: {exc}",
                "reason": "write_failed",
            }

        written_ids: list[str] = []
        per_net: list[dict[str, Any]] = []
        total_segments = total_junctions = total_labels = 0
        for net_obj in sorted(selected_objs, key=lambda o: o["net"]):
            segs = net_obj["segments"]
            juncs = net_obj["junctions"]
            labels = net_obj["labels"]
            total_segments += len(segs)
            total_junctions += len(juncs)
            total_labels += len(labels)
            written_ids.extend(str(s["id"]) for s in segs)
            written_ids.extend(str(j["id"]) for j in juncs)
            written_ids.extend(str(l["id"]) for l in labels)
            per_net.append(
                {
                    "net": net_obj["net"],
                    "segments": len(segs),
                    "junctions": len(juncs),
                    "labels": len(labels),
                    "label_names": sorted({str(l["text"]) for l in labels}),
                    "cross_group": net_obj["cross_group"],
                }
            )

        return {
            "success": True,
            "plan_id": plan_id,
            "schematic_path": plan_path,
            "applied": {
                "nets": [n["net"] for n in per_net],
                "items": sorted(written_ids),
                "segments": total_segments,
                "junctions": total_junctions,
                "labels": total_labels,
                "per_net": per_net,
            },
            "backup_path": backup_path,
            "fingerprint_before": fingerprint_now,
            "fingerprint_after": fingerprint_after,
        }
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# MCP tool registration
# ---------------------------------------------------------------------------


def register_schematic_wiring_plan_tools(mcp: FastMCP) -> None:
    """Register schematic wiring plan/apply tools."""

    @mcp.tool()
    async def schematic_plan_wiring(
        schematic_path: str,
        nets: list[str] | None = None,
        cross_group: str = "label",
        use_power_symbols: bool = True,
        use_global_labels: bool = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Plan net-based schematic wiring without writing the schematic.

        Read-only: the ``.kicad_sch`` bytes, mtime and backups are untouched
        and no ``.bak`` is created.  v1 handles a single-sheet schematic
        without hierarchical labels or buses; unsupported objects return an
        explicit ``unsupported`` error.

        Nets are enumerated with pure-Python KiCad connectivity (existing
        wires, junctions, same-name local/global labels and power symbols);
        same-name labels connect pins electrically and are not duplicated.
        Existing connections are skipped (``already_connected`` /
        ``existing_label`` / ``power_symbol`` / ``no_connect``).  Power nets
        are skipped only when the net contains a power-symbol pin, never by
        name substrings.  Multi-pin nets are decomposed into a deterministic
        Manhattan minimum spanning tree, favouring pins in the same non-empty
        ``placement_group`` and same row/column, with a fixed (ref, pin)
        tie-break.  Within a group, pins are connected by orthogonal wires on
        the 1.27 mm grid; across groups or for ungrouped pins, the default
        ``cross_group="label"`` places one local (or global with
        ``use_global_labels=True``) label per group-connected cluster, while
        ``cross_group="wire"`` routes wires.  Nets with power-symbol pins are
        skipped when ``use_power_symbols=True`` (default); with ``False`` they
        are treated as ordinary nets.  Unnamed anonymous nets receive a
        deterministic generated name ``NET_<lowest_ref>_<lowest_pin>``.

        The returned plan contains ``plan_id``, ``fingerprint``,
        ``parameters`` (including sorted ``parameters.nets`` and
        ``grid_mm: 1.27``), per-net
        ``pins``/``spans``/``edges``/``segments``/``junctions``/``labels``/
        ``skipped``/``conflicts``, aggregate ``metrics`` and flattened
        top-level ``conflicts``.          Routes and label/stub placement avoid symbol bodies (including
        degenerate boxes), pins, existing wires/junctions/labels/no-connects,
        all planned wires/labels from earlier nets, page margins and the title
        block.  When a route or label has no collision-free placement the edge is
        marked ``conflict`` (``blocked_path`` / ``existing_wire`` /
        ``existing_label`` / ``label_no_space``); existing objects are never
        modified or deleted.  Repeated calls with the same file and
        parameters return the same ``plan_id`` and byte-identical payload.
        """
        return _build_wiring_plan_payload(
            schematic_path,
            nets,
            cross_group,
            use_power_symbols,
            use_global_labels,
        )

    @mcp.tool()
    async def schematic_apply_wiring_plan(
        plan_id: str,
        schematic_path: str,
        *,
        nets: list[str] | None = None,
        items: list[str] | None = None,
        net_strategies: dict[str, str] | None = None,
        label_names: dict[str, str] | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Apply a reviewed schematic wiring plan, appending only new objects.

        Validates, inside the per-schematic file lock, that the plan exists
        and is not expired (TTL 3600 s), that ``schematic_path`` matches the
        plan's canonical path, that the file fingerprint still matches
        (external edits → ``stale_plan``), and that all recorded pins still
        exist with unchanged coordinates and orientation.  Selection is by
        ``nets`` (plan net names) and/or ``items`` (plan segment/junction/
        label ids such as ``N1/S0``, ``N1/J0``, ``N1/L0``); when both are
        given the result is their intersection, and when neither is given
        the whole plan's successful objects are applied.  Explicit empty
        ``nets``/``items`` lists and an empty nets/items intersection return
        ``invalid_argument``.

        ``net_strategies`` overrides ``cross_group`` per net (``"label"`` or
        ``"wire"``).  ``label_names`` overrides label text only for anonymous
        nets (``name_source == "generated"``); a different name for an
        existing named net is rejected, while the same name is a no-op.
        Overrides are re-planned in memory and re-checked for conflicts on
        the nets actually selected by ``nets``/``items``; any selected
        conflict returns ``conflicts`` without writing.  A pure-Python
        pin-connectivity partition and existing-named-net preservation check
        must pass before writing (new labels may name an anonymous net;
        merging, splitting or renaming nets is ``legality_failed``).  Only the selected segments/junctions/labels
        are appended; existing symbols, wires, labels, junctions and
        properties are untouched.  The write uses the shared atomic
        schematic save with a ``.kicad_sch.bak`` backup.

        Returns ``applied`` counts and per-net summary, ``backup_path`` and
        before/after fingerprints.  Errors use ``{"error": ..., "reason":
        <code>}`` with ``invalid_argument``, ``plan_not_found``,
        ``plan_expired``, ``stale_plan``, ``conflicts``, ``legality_failed``,
        ``busy`` or ``write_failed``.
        """
        return _apply_wiring_plan(
            plan_id,
            schematic_path,
            nets,
            items,
            net_strategies,
            label_names,
        )
