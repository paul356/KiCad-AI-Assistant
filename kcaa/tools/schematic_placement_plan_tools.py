"""Flow-aware schematic placement planning and application tools.

``schematic_plan_placement`` is strictly read-only: it computes a deterministic
placement plan (groups, rows/columns, orientations, per-unit moves and metrics)
from the schematic's ``placement_group`` properties and connectivity.  It never
writes the ``.kicad_sch`` file, never changes its mtime and creates no ``.bak``.

``schematic_apply_placement_plan`` applies a reviewed plan (optionally a
subset of references/units with per-symbol coordinate/rotation overrides)
after re-checking the file fingerprint, wired symbols and all hard geometric
constraints.  The write is atomic with a byte-exact ``.bak`` backup.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from typing import Any

from fastmcp import Context, FastMCP
import sexpdata

from kcaa.tools.placement_helpers import _default_title_block_bbox, _parse_paper_size
from kcaa.tools.schematic_group_tools import (
    _GROUP_PROPERTY,
    _get_sym_property,
    _iter_symbols,
)
from kcaa.tools.sheet_tools import _normalize_collection
from kcaa.tools.symbol_edit_tools import (
    _cached_lib_symbol_raw,
    _placement_at_value,
    _raw_placement_unit_style,
    _reposition_symbol_fields,
)
from kcaa.utils.atomic_io import atomic_write_with
from kcaa.utils.board_locks import route_lock_for
from kcaa.utils.project_resolution import find_project_file
from kcaa.utils.schematic_sexp_utils import save_schematic
from kcaa.utils.skip_compat import safe_schematic
from kcaa.utils.skip_helpers import sym_pin_world_coords
from kcaa.utils.symbol_geometry import (
    BBox,
    _rotate_lib_point,
    bboxes_overlap,
    compute_unit_bboxes,
    inflate_bbox,
    lib_bbox_to_world,
    lib_point_to_world,
    union_bboxes,
)

log = logging.getLogger(__name__)

GRID_MM = 1.27
DEFAULT_MIN_CLEARANCE_MM = 2.54
MIN_CLEARANCE_FLOOR_MM = 1.27
PAGE_MARGIN_MM = 10.0
WIRE_TOLERANCE_MM = 0.01
ALIGNMENT_TOLERANCE_MM = 0.01
_PLACEMENT_LOCK_TIMEOUT_S = 3.0

_VALID_ROTATIONS = (0, 90, 180, 270)


# ---------------------------------------------------------------------------
# Plan store and clock
# ---------------------------------------------------------------------------


def _plan_now() -> float:
    """Clock used for plan creation and expiry (monkeypatchable in tests)."""
    return time.time()


@dataclass
class _SchematicPlacementPlan:
    """One reviewable schematic placement proposal."""

    plan_id: str
    schematic_path: str
    fingerprint: str
    created_at: float
    parameters: dict[str, Any]
    targets: dict[tuple[str, int], dict[str, Any]]
    usable_area: dict[str, float]
    title_block: dict[str, float]
    min_clearance_mm: float
    row_anchors: dict[tuple[str, int], float] = field(default_factory=dict)
    col_anchors: dict[tuple[str, int], float] = field(default_factory=dict)
    is_multipage: bool = False
    root_path: str | None = None
    source_path: str | None = None
    project_file: str | None = None
    project_fingerprint: str | None = None
    pages: list[Any] = field(default_factory=list)


@dataclass
class _PagePlacementPlan:
    """Per-page placement snapshot stored in a multi-page plan."""

    sheet_path: str
    sheet_file: str
    sheet_name: str
    is_root: bool
    fingerprint: str
    abs_path: str
    usable_area: dict[str, float]
    title_block: dict[str, float]
    targets: dict[tuple[Any, ...], dict[str, Any]] = field(default_factory=dict)
    row_anchors: dict[tuple[str, int], float] = field(default_factory=dict)
    col_anchors: dict[tuple[str, int], float] = field(default_factory=dict)
    payload: dict[str, Any] = field(default_factory=dict)
    sheets: list[Any] = field(default_factory=list)


_SCHEMATIC_PLANS: dict[str, _SchematicPlacementPlan] = {}
_SCHEMATIC_PLANS_LOCK = threading.Lock()
_SCHEMATIC_PLAN_LIMIT = 64
_SCHEMATIC_PLAN_TTL_SECONDS = 3600.0


def _prune_schematic_plans(now: float | None = None) -> None:
    """Drop expired plans and enforce the plan limit (oldest evicted first)."""
    current = _plan_now() if now is None else now
    expired = [
        pid
        for pid, rec in _SCHEMATIC_PLANS.items()
        if current - rec.created_at > _SCHEMATIC_PLAN_TTL_SECONDS
    ]
    for pid in expired:
        _SCHEMATIC_PLANS.pop(pid, None)
    while len(_SCHEMATIC_PLANS) > _SCHEMATIC_PLAN_LIMIT:
        oldest = min(_SCHEMATIC_PLANS, key=lambda pid: _SCHEMATIC_PLANS[pid].created_at)
        _SCHEMATIC_PLANS.pop(oldest, None)


# ---------------------------------------------------------------------------
# Small parsing / numerical helpers
# ---------------------------------------------------------------------------


def _is_node(value: Any) -> bool:
    return isinstance(value, list) and len(value) >= 1 and isinstance(value[0], sexpdata.Symbol)


def _tag(node: Any) -> str | None:
    if _is_node(node):
        return node[0].value()
    return None


def _child(node: Any, tag: str) -> list[Any] | None:
    if not isinstance(node, list):
        return None
    for item in node[1:]:
        if _tag(item) == tag:
            return item
    return None


def _children(node: Any, tag: str) -> list[list[Any]]:
    if not isinstance(node, list):
        return []
    return [item for item in node[1:] if _tag(item) == tag]


def _atom_text(value: Any) -> str:
    if isinstance(value, sexpdata.Symbol):
        return value.value()
    return str(value) if value is not None else ""


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _snap_grid(value: float) -> float:
    """Snap *value* to the nearest 1.27 mm grid multiple."""
    return round(round(value / GRID_MM) * GRID_MM, 4)


def _snap_up(value: float, step: float = GRID_MM) -> float:
    """Snap *value* upward onto the grid lattice anchored at 0."""
    return round(math.ceil(value / step - 1e-9) * step, 4)


def _snap_down(value: float, step: float = GRID_MM) -> float:
    """Snap *value* downward onto the grid lattice anchored at 0."""
    return round(math.floor(value / step + 1e-9) * step, 4)


def _on_grid(value: float, tol: float = 1e-6) -> bool:
    nearest = round(value / GRID_MM) * GRID_MM
    return abs(nearest - value) <= tol


def _round4(value: float) -> float:
    return round(float(value), 4)


def _freeze_number(value: float) -> float:
    """Return a JSON-friendly finite number rounded to 4 decimals."""
    return round(float(value), 4)


def _fingerprint_file(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _read_raw_schematic(path: str) -> tuple[str, str, Any]:
    """Return ``(fingerprint, text, raw_sexp_tree)`` for *path*."""
    with open(path, "rb") as fh:
        data = fh.read()
    fingerprint = hashlib.sha256(data).hexdigest()
    text = data.decode("utf-8-sig")
    tree = sexpdata.loads(text)
    return fingerprint, text, tree


def _extract_drawing_items(tree: Any) -> dict[str, Any]:
    """Extract wires, junctions, labels and no-connect flags from a raw tree."""
    wires: list[tuple[float, float, float, float]] = []
    junctions: list[tuple[float, float]] = []
    labels: list[tuple[float, float, str, str]] = []
    no_connects: list[tuple[float, float]] = []

    for item in tree[1:] if isinstance(tree, list) else []:
        tag = _tag(item)
        if tag == "wire":
            pts = _child(item, "pts")
            if pts is None:
                continue
            xys = _children(pts, "xy")
            if len(xys) >= 2:
                s = (_num(xys[0][1]), _num(xys[0][2]))
                e = (_num(xys[1][1]), _num(xys[1][2]))
                wires.append((s[0], s[1], e[0], e[1]))
        elif tag == "junction":
            at = _child(item, "at")
            if at is not None and len(at) >= 3:
                junctions.append((_num(at[1]), _num(at[2])))
        elif tag in ("label", "global_label", "hierarchical_label"):
            at = _child(item, "at")
            if at is not None and len(at) >= 3:
                text = _atom_text(item[1]) if len(item) > 1 else ""
                labels.append((_num(at[1]), _num(at[2]), text, tag))
        elif tag == "no_connect":
            at = _child(item, "at")
            if at is not None and len(at) >= 3:
                no_connects.append((_num(at[1]), _num(at[2])))

    return {
        "wires": wires,
        "junctions": junctions,
        "labels": labels,
        "no_connects": no_connects,
    }


def _usable_area_for(schematic_path: str) -> tuple[dict[str, float], dict[str, float]]:
    """Return usable page rectangle and title-block bbox (mm, +Y down).

    Mirrors ``get_schematic_sheet_info`` semantics: page margins are 10 mm and
    the conservative default title-block reservation is excluded.
    """
    _, width, height, _ = _parse_paper_size(schematic_path)
    title_bb = _default_title_block_bbox(width, height)
    margin = PAGE_MARGIN_MM
    usable = {
        "min_x": margin,
        "min_y": margin,
        "max_x": max(margin, width - margin),
        "max_y": max(margin, title_bb.min_y - margin),
    }
    return usable, title_bb.to_dict()


# ---------------------------------------------------------------------------
# Symbol/unit extraction and geometry
# ---------------------------------------------------------------------------

_POWER_GROUND_MARKERS = ("GND", "VSS", "VEE", "0V", "PGND", "AGND", "DGND")
_POWER_RAIL_MARKERS = (
    "VCC",
    "VDD",
    "VBAT",
    "VIN",
    "+3",
    "+5",
    "+12",
    "V+",
    "V-",
    "PWR",
    "VBUS",
    "3V3",
    "5V",
)


def _is_ground_name(name: str) -> bool:
    upper = (name or "").upper().replace(" ", "")
    return any(marker in upper for marker in _POWER_GROUND_MARKERS)


def _is_power_rail_name(name: str) -> bool:
    if _is_ground_name(name):
        return False
    upper = (name or "").upper().replace(" ", "")
    return any(marker in upper for marker in _POWER_RAIL_MARKERS)


def _is_power_symbol_ref(ref: str, lib_id: str) -> bool:
    return ref.startswith("#PWR") or ref.startswith("#FLG") or lib_id.lower().startswith("power:")


@dataclass
class _SymUnit:
    ref: str
    unit: int
    sym: Any
    lib_id: str
    lib_raw: Any
    value: str
    group: str | None
    x: float
    y: float
    rotation: float
    rot_int: int
    mirror: str | None
    body_style: int
    lib_bbox: BBox | None
    lib_pins: list[dict[str, Any]]
    current_pins: list[dict[str, Any]]
    is_power: bool
    is_ground: bool
    role: str = "other"
    plan_rotation: int = 0
    row_hint: int = 0
    col_hint: int = 0
    plan_bbox: BBox | None = None
    # populated during plan/apply metrics
    extra: dict[str, Any] = field(default_factory=dict)
    # Hierarchical sheet symbols are opaque rectangular units in the parent
    # page layout (they are never expanded into their child page contents).
    is_sheet: bool = False
    sheet_uuid: str | None = None
    sheet_name: str | None = None
    target_sheet_file: str | None = None
    # Raw placement_group on a sheet symbol (None when unset), so predicted
    # review alignment can use the reviewer's resolved group instead of the
    # planner's implicit "sheets" fallback group.
    sheet_group: str | None = None

    @property
    def key(self) -> tuple[str, int]:
        return (self.ref, self.unit)


def _unit_lib_bbox(unit_bboxes: dict[int, BBox], unit: int) -> BBox | None:
    return unit_bboxes.get(unit) or unit_bboxes.get(1)


def _lib_pins_from_raw(lib_raw: Any, unit: int, style: int) -> list[dict[str, Any]]:
    """Extract pins for one unit/body-style from a raw lib symbol list."""
    if not (isinstance(lib_raw, list) and len(lib_raw) >= 2 and isinstance(lib_raw[1], str)):
        return []
    local_name = lib_raw[1].split(":", 1)[-1]
    prefix = local_name + "_"
    allowed_styles = {0, style}
    pins: list[dict[str, Any]] = []
    seen_numbers: set[str] = set()

    for entry in lib_raw[2:]:
        if _tag(entry) != "symbol" or len(entry) < 2 or not isinstance(entry[1], str):
            continue
        name = entry[1]
        if not name.startswith(prefix):
            continue
        suffix = name[len(prefix) :]
        parts = suffix.split("_")
        if len(parts) < 2:
            continue
        try:
            sub_unit = int(parts[0])
            sub_style = int(parts[1])
        except ValueError:
            continue
        if sub_unit not in (0, unit) or sub_style not in allowed_styles:
            continue
        for child in entry[2:]:
            if _tag(child) != "pin":
                continue
            at = _child(child, "at")
            if at is None or len(at) < 3:
                continue
            length_node = _child(child, "length")
            name_node = _child(child, "name")
            number_node = _child(child, "number")
            number = (
                _atom_text(number_node[1])
                if number_node is not None and len(number_node) > 1
                else ""
            )
            if number and number in seen_numbers:
                continue
            if number:
                seen_numbers.add(number)
            electrical = (
                _atom_text(child[1]) if len(child) > 1 and not isinstance(child[1], list) else ""
            )
            pins.append(
                {
                    "number": number,
                    "name": _atom_text(name_node[1])
                    if name_node is not None and len(name_node) > 1
                    else "",
                    "electrical": electrical,
                    "x": _num(at[1]),
                    "y": _num(at[2]),
                    "angle": _num(at[3]) if len(at) > 3 else 0.0,
                    "length": _num(length_node[1])
                    if length_node is not None and len(length_node) > 1
                    else 0.0,
                }
            )
    return pins


def _mirror_value(sym: Any) -> str | None:
    try:
        mv = sym.mirror.value
        text = mv.value() if hasattr(mv, "value") else mv
        return str(text) if text else None
    except AttributeError:
        return None


def _lib_pins_from_world(unit: _SymUnit) -> list[dict[str, Any]]:
    """Best-effort inverse transform of current world pins to library frame."""
    if not unit.current_pins:
        return []
    inv_rot = (-unit.rot_int) % 360
    out: list[dict[str, Any]] = []
    for pin in unit.current_pins:
        rx = pin["x"] - unit.x
        ry = -(pin["y"] - unit.y)
        lx, ly = _rotate_lib_point(rx, ry, inv_rot)
        if unit.mirror == "x":
            lx = -lx
        elif unit.mirror == "y":
            ly = -ly
        angle = (pin["angle"] - 180.0 - unit.rot_int) % 360.0
        if unit.mirror == "x" and angle % 180 == 0:
            angle = (angle + 180.0) % 360.0
        elif unit.mirror == "y" and angle % 180 != 0:
            angle = (angle + 180.0) % 360.0
        out.append(
            {
                "number": pin["number"],
                "name": pin["name"],
                "electrical": pin["electrical"],
                "x": round(lx, 4),
                "y": round(ly, 4),
                "angle": round(angle, 4),
                "length": 0.0,
            }
        )
    return out


def _collect_units(sch: Any) -> list[_SymUnit]:
    """Read every placed symbol/unit from *sch* with geometry and group info."""
    raw_units: list[_SymUnit] = []
    lib_cache: dict[tuple[str, int, int], tuple[dict[int, BBox], list[dict[str, Any]]]] = {}

    for sym in _iter_symbols(sch):
        ref = _get_sym_property(sym, "Reference") or ""
        if not ref:
            continue
        value = _get_sym_property(sym, "Value") or ""
        lib_id = ""
        try:
            lib_id = str(sym.lib_id.value)
        except AttributeError:
            pass
        x = y = 0.0
        rotation = 0.0
        try:
            at = sym.at.value
            x = _num(at[0])
            y = _num(at[1])
            rotation = _num(at[2]) if len(at) > 2 else 0.0
        except (AttributeError, IndexError, TypeError):
            pass
        rot_int = int(round(rotation)) % 360
        try:
            unit_no = int(sym.unit.value)
        except (AttributeError, TypeError, ValueError):
            unit_no = 1
        if unit_no < 1:
            unit_no = 1
        body_style = 1
        try:
            body_style = _raw_placement_unit_style(sym._pv._tree)[1]
        except Exception:
            body_style = 1
        group = _get_sym_property(sym, _GROUP_PROPERTY) or None
        lib_raw = _cached_lib_symbol_raw(sch, lib_id) if lib_id else None

        cache_key = (lib_id, unit_no, body_style)
        if cache_key not in lib_cache:
            unit_bboxes: dict[int, BBox] = {}
            pins: list[dict[str, Any]] = []
            if lib_raw is not None:
                try:
                    unit_bboxes = compute_unit_bboxes(lib_raw, style=body_style)
                except Exception:
                    unit_bboxes = {}
                pins = _lib_pins_from_raw(lib_raw, unit_no, body_style)
            lib_cache[cache_key] = (unit_bboxes, pins)
        unit_bboxes, lib_pins = lib_cache[cache_key]

        current_pins: list[dict[str, Any]] = []
        try:
            for p in sym_pin_world_coords(sym):
                current_pins.append(
                    {
                        "number": p.number,
                        "name": p.name,
                        "electrical": p.electrical_type,
                        "x": _num(p.x),
                        "y": _num(p.y),
                        "angle": _num(p.angle),
                    }
                )
        except Exception:
            current_pins = []

        mirror = _mirror_value(sym)
        is_power = _is_power_symbol_ref(ref, lib_id)
        is_ground = is_power and _is_ground_name(value)
        unit_obj = _SymUnit(
            ref=ref,
            unit=unit_no,
            sym=sym,
            lib_id=lib_id,
            lib_raw=lib_raw,
            value=value,
            group=group,
            x=x,
            y=y,
            rotation=rotation,
            rot_int=rot_int,
            mirror=mirror,
            body_style=body_style,
            lib_bbox=_unit_lib_bbox(unit_bboxes, unit_no),
            lib_pins=lib_pins,
            current_pins=current_pins,
            is_power=is_power,
            is_ground=is_ground,
        )
        if not unit_obj.lib_pins and unit_obj.current_pins:
            unit_obj.lib_pins = _lib_pins_from_world(unit_obj)
        raw_units.append(unit_obj)

    # Multi-unit group inheritance: assigning a reference often writes the
    # property on the first placed unit only.
    group_by_ref: dict[str, str] = {}
    for unit in raw_units:
        if unit.group and unit.ref not in group_by_ref:
            group_by_ref[unit.ref] = unit.group
    for unit in raw_units:
        if not unit.group and unit.ref in group_by_ref:
            unit.group = group_by_ref[unit.ref]

    return raw_units


def _collect_sheet_units(page: Any) -> list[_SymUnit]:
    """Build opaque block units for the sheet symbols declared on *page*.

    Each sheet symbol is laid out as a rectangle at its ``(at)`` origin with
    its ``(size)``; its sheet pins become pins (absolute coordinates in
    ``current_pins`` and sheet-relative coordinates in ``lib_pins``).  The
    symbol is translation-only: rotation is preserved and never changed.
    """
    sheets = getattr(page, "sheets", None)
    if not sheets:
        return []
    units: list[_SymUnit] = []
    for sheet in sheets:
        lib_pins: list[dict[str, Any]] = []
        current_pins: list[dict[str, Any]] = []
        for pin in sheet.pins:
            lib_pins.append(
                {
                    "number": pin.name,
                    "name": pin.name,
                    "electrical": pin.electrical_type,
                    "x": pin.abs_x - sheet.at_x,
                    "y": -(pin.abs_y - sheet.at_y),
                    "angle": pin.angle,
                    "length": 0.0,
                }
            )
            current_pins.append(
                {
                    "number": pin.name,
                    "name": pin.name,
                    "electrical": pin.electrical_type,
                    "x": pin.abs_x,
                    "y": pin.abs_y,
                    "angle": pin.angle,
                }
            )
        rotation = sheet.rotation
        units.append(
            _SymUnit(
                ref=f"SHEET:{sheet.uuid}",
                unit=1,
                sym=None,
                lib_id="",
                lib_raw=None,
                value=sheet.sheet_name or sheet.target_sheet_file or sheet.sheet_file,
                group=sheet.group or "sheets",
                x=sheet.at_x,
                y=sheet.at_y,
                rotation=rotation,
                rot_int=int(round(rotation)) % 360,
                mirror=None,
                body_style=1,
                lib_bbox=BBox(0.0, -sheet.height, sheet.width, 0.0),
                lib_pins=lib_pins,
                current_pins=current_pins,
                is_power=False,
                is_ground=False,
                role="sheet_block",
                is_sheet=True,
                sheet_uuid=sheet.uuid,
                sheet_name=sheet.sheet_name,
                target_sheet_file=sheet.target_sheet_file,
                sheet_group=sheet.group,
            )
        )
    return units


def _rel_bbox(unit: _SymUnit, rotation: int) -> BBox:
    """World bbox of *unit* relative to its anchor at *rotation*."""
    if unit.lib_bbox is not None:
        return lib_bbox_to_world(unit.lib_bbox, 0.0, 0.0, int(rotation), unit.mirror)
    if unit.lib_pins:
        points = [
            lib_point_to_world(p["x"], p["y"], 0.0, 0.0, int(rotation), unit.mirror)
            for p in unit.lib_pins
        ]
        return BBox(
            min(p[0] for p in points),
            min(p[1] for p in points),
            max(p[0] for p in points),
            max(p[1] for p in points),
        )
    return BBox(-GRID_MM, -GRID_MM, GRID_MM, GRID_MM)


def _world_bbox_at(unit: _SymUnit, x: float, y: float, rotation: int) -> BBox:
    rel = _rel_bbox(unit, rotation)
    return BBox(rel.min_x + x, rel.min_y + y, rel.max_x + x, rel.max_y + y)


def _current_bbox(unit: _SymUnit) -> BBox:
    """World bbox of *unit* at its current position/rotation."""
    return _world_bbox_at(unit, unit.x, unit.y, unit.rot_int)


def _pin_positions_at(
    unit: _SymUnit, x: float, y: float, rotation: int
) -> list[tuple[str, str, float, float]]:
    """Return ``(number, name, x, y)`` for each pin at a hypothetical placement."""
    out: list[tuple[str, str, float, float]] = []
    for pin in unit.lib_pins:
        lx, ly = lib_point_to_world(pin["x"], pin["y"], 0.0, 0.0, int(rotation), unit.mirror)
        out.append((pin["number"], pin["name"], x + lx, y + ly))
    if not out:
        for pin in unit.current_pins:
            out.append((pin["number"], pin["name"], pin["x"], pin["y"]))
    return out


# ---------------------------------------------------------------------------
# Connectivity
# ---------------------------------------------------------------------------


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[tuple[float, float], tuple[float, float]] = {}

    def find(self, point: tuple[float, float]) -> tuple[float, float]:
        self.parent.setdefault(point, point)
        root = point
        while self.parent[root] != root:
            root = self.parent[root]
        node = point
        while self.parent[node] != root:
            self.parent[node], node = root, self.parent[node]
        return root

    def union(self, a: tuple[float, float], b: tuple[float, float]) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def _pt(x: float, y: float) -> tuple[float, float]:
    return (round(float(x), 4), round(float(y), 4))


def _point_on_segment(
    px: float,
    py: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    tol: float = 1e-4,
) -> bool:
    """True when (px, py) lies on the closed segment within *tol*."""
    dx = x2 - x1
    dy = y2 - y1
    length_sq = dx * dx + dy * dy
    if length_sq <= tol * tol:
        return math.hypot(px - x1, py - y1) <= tol
    t = ((px - x1) * dx + (py - y1) * dy) / length_sq
    t = max(0.0, min(1.0, t))
    proj_x = x1 + t * dx
    proj_y = y1 + t * dy
    return math.hypot(px - proj_x, py - proj_y) <= tol


def _point_segment_distance(
    px: float, py: float, x1: float, y1: float, x2: float, y2: float
) -> float:
    dx = x2 - x1
    dy = y2 - y1
    length_sq = dx * dx + dy * dy
    if length_sq <= 1e-12:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / length_sq
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _build_geometry_union_find(
    units: list[_SymUnit],
    drawing: dict[str, Any],
    extra_points: list[tuple[float, float]] | None = None,
) -> tuple[
    _UnionFind,
    list[tuple[tuple[str, int, str], tuple[float, float]]],
    list[tuple[tuple[float, float], tuple[float, float]]],
    list[tuple[float, float]],
    list[tuple[float, float]],
]:
    """Build the geometric connectivity union-find shared by connectivity checks."""
    uf = _UnionFind()
    pin_points: list[tuple[tuple[str, int, str], tuple[float, float]]] = []
    for unit in units:
        for pin in unit.current_pins:
            point = _pt(pin["x"], pin["y"])
            uf.find(point)
            pin_points.append(((unit.ref, unit.unit, pin["number"]), point))
    for extra in extra_points or []:
        uf.find(_pt(extra[0], extra[1]))

    wire_segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for x1, y1, x2, y2 in drawing.get("wires", []):
        a = _pt(x1, y1)
        b = _pt(x2, y2)
        uf.union(a, b)
        wire_segments.append((a, b))

    # Anchor points: pins, labels, junctions.
    label_points = [_pt(x, y) for x, y, _text, _kind in drawing.get("labels", [])]
    junction_points = [_pt(x, y) for x, y in drawing.get("junctions", [])]
    anchors = (
        set(label_points)
        | set(junction_points)
        | {point for _key, point in pin_points}
        | {_pt(x, y) for x, y in (extra_points or [])}
    )
    for point in anchors:
        uf.find(point)
        for a, b in wire_segments:
            if point in (a, b):
                continue
            if _point_on_segment(point[0], point[1], a[0], a[1], b[0], b[1]):
                uf.union(point, a)
                break

    # Junction dots join every wire passing through them.
    for jp in junction_points:
        hits = [
            a for a, b in wire_segments if _point_on_segment(jp[0], jp[1], a[0], a[1], b[0], b[1])
        ]
        for other in hits[1:]:
            uf.union(hits[0], other)
    return uf, pin_points, wire_segments, label_points, junction_points


def _build_connectivity(
    units: list[_SymUnit], drawing: dict[str, Any]
) -> tuple[
    dict[tuple[str, int, str], str], dict[str, list[tuple[str, int, str]]], set[str], set[str]
]:
    """Build pin→net and net→pins from geometry (wires, labels, power symbols).

    Returns ``(pin_to_net, net_pins, power_nets, ground_nets)``.  This is
    deterministic and does not require ``kicad-cli``.
    """
    uf, pin_points, _wire_segments, _label_points, _junction_points = _build_geometry_union_find(
        units, drawing
    )

    # Declared names from labels and power symbols.
    declared: dict[tuple[float, float], list[str]] = {}

    def _declare(point: tuple[float, float], name: str) -> None:
        if not name:
            return
        declared.setdefault(uf.find(point), []).append(name)

    for x, y, text, _kind in drawing.get("labels", []):
        _declare(_pt(x, y), text)

    for unit in units:
        if unit.is_power and unit.value:
            for pin in unit.current_pins:
                _declare(_pt(pin["x"], pin["y"]), unit.value)
            if not unit.current_pins:
                _declare(_pt(unit.x, unit.y), unit.value)

    all_roots = sorted({uf.find(point) for point in uf.parent})
    root_index = {root: idx for idx, root in enumerate(all_roots)}

    root_names: dict[tuple[float, float], str] = {}
    for root in all_roots:
        names = sorted(set(declared.get(root, [])))
        root_names[root] = names[0] if names else f"N${root_index[root] + 1}"

    pin_to_net: dict[tuple[str, int, str], str] = {}
    net_pins: dict[str, list[tuple[str, int, str]]] = {}
    for key, point in pin_points:
        net = root_names[uf.find(point)]
        pin_to_net[key] = net
        net_pins.setdefault(net, []).append(key)
    for net in net_pins:
        net_pins[net] = sorted(set(net_pins[net]))

    ground_nets: set[str] = set()
    power_nets: set[str] = set()
    for unit in units:
        if not unit.is_power:
            continue
        nets: set[str] = set()
        for pin in unit.current_pins:
            net = pin_to_net.get((unit.ref, unit.unit, pin["number"]))
            if net:
                nets.add(net)
        if not nets and unit.value:
            # Power symbol with no resolvable pin still declares its value.
            nets = {unit.value} if unit.value in net_pins else set()
        if unit.is_ground or _is_ground_name(unit.value):
            ground_nets |= nets
        elif _is_power_rail_name(unit.value) or unit.is_power:
            power_nets |= nets
    for net in net_pins:
        if _is_ground_name(net):
            ground_nets.add(net)
        elif _is_power_rail_name(net):
            power_nets.add(net)
    power_nets -= ground_nets

    return pin_to_net, net_pins, power_nets, ground_nets


# ---------------------------------------------------------------------------
# Orientation, roles, rows and intra-group ordering
# ---------------------------------------------------------------------------


def _natural_pin_key(number: str) -> tuple[int, str]:
    try:
        return (0, f"{int(number):08d}")
    except (TypeError, ValueError):
        return (1, str(number))


def _upright_rotation(unit: _SymUnit) -> tuple[int, str]:
    """Choose the upright rotation for a power/GND symbol (0/90/180/270)."""
    want_above = not unit.is_ground
    for rotation in _VALID_ROTATIONS:
        rel = _rel_bbox(unit, rotation)
        center_y = (rel.min_y + rel.max_y) / 2.0
        if want_above and center_y < -1e-6:
            return rotation, "power symbol oriented up (rotation 0 preferred)"
        if not want_above and center_y > 1e-6:
            return rotation, "GND symbol oriented down (rotation 0 preferred)"
    # Fall back to the library default orientation.
    return 0, "power/GND symbol kept upright (rotation 0)"


def _multi_pin_rule_rotation(unit: _SymUnit) -> int:
    """Rule-derived rotation placing pin 1's exit to the left (180 deg)."""
    ordered_pins = sorted(unit.lib_pins, key=lambda p: _natural_pin_key(p["number"]))
    pin1 = ordered_pins[0]
    angle = _num(pin1.get("angle"))
    if unit.mirror == "x":
        raw = (180.0 + angle) % 360.0
    elif unit.mirror == "y":
        raw = angle % 360.0
    else:
        raw = (-angle) % 360.0
    rotation = int(round(raw / 90.0) * 90) % 360
    if rotation not in _VALID_ROTATIONS:
        rotation = min(
            _VALID_ROTATIONS,
            key=lambda r: min(abs(r - raw), 360.0 - abs(r - raw)),
        )
    return rotation


def _two_pin_rule_rotation(unit: _SymUnit, role: str) -> int:
    """Rule-derived rotation for a 2-pin symbol (series horizontal, else vertical)."""
    ordered_pins = sorted(unit.lib_pins, key=lambda p: _natural_pin_key(p["number"]))
    p1, p2 = ordered_pins[0], ordered_pins[1]
    want_horizontal = role == "series"
    best: tuple[tuple[float, int, int], int] | None = None
    for rotation in _VALID_ROTATIONS:
        ax, ay = lib_point_to_world(p1["x"], p1["y"], 0.0, 0.0, rotation, unit.mirror)
        bx, by = lib_point_to_world(p2["x"], p2["y"], 0.0, 0.0, rotation, unit.mirror)
        dx, dy = bx - ax, by - ay
        if want_horizontal:
            score = (-abs(dx), 0 if dx >= 0 else 1, rotation)
        else:
            score = (-abs(dy), 0 if dy >= 0 else 1, rotation)
        if best is None or score < best[0]:
            best = (score, rotation)
    return best[1] if best is not None else 0


def _expected_rotation_for_role(unit: _SymUnit, role: str) -> int:
    """Published orientation rule table, independent of a computed move."""
    if unit.is_sheet:
        return unit.rot_int % 360
    if unit.is_power or role in ("power", "ground"):
        return _upright_rotation(unit)[0]
    pin_count = len(unit.lib_pins)
    if pin_count >= 3:
        return _multi_pin_rule_rotation(unit)
    if pin_count == 2:
        return _two_pin_rule_rotation(unit, role)
    return 0


def _choose_rotation(unit: _SymUnit, role: str) -> tuple[int, str]:
    if unit.is_sheet:
        return unit.rot_int % 360, "sheet block kept at its existing rotation; translation only"
    if unit.is_power:
        return _upright_rotation(unit)
    rotation = _expected_rotation_for_role(unit, role)
    pin_count = len(unit.lib_pins)
    if pin_count >= 3:
        suffix = "; mirror accounted" if unit.mirror else ""
        return rotation, f"pin-1 direction unified to left (180 deg exit{suffix})"
    if pin_count == 2:
        if role == "series":
            return rotation, "2-pin series device placed along row (pin 1 left)"
        if role == "decoupling":
            return rotation, "decoupling device placed perpendicular to trunk (pin 1 top)"
        return rotation, "2-pin parallel branch placed perpendicular to trunk (pin 1 top)"
    return rotation, "single/zero-pin symbol kept at rotation 0"


def _classify_roles(
    members: list[_SymUnit],
    pin_to_net: dict[tuple[str, int, str], str],
    power_nets: set[str],
    ground_nets: set[str],
) -> None:
    by_key = {unit.key: unit for unit in members}
    signal_pairs: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for unit in members:
        if unit.is_sheet:
            unit.role = "sheet_block"
            continue
        if unit.is_power:
            unit.role = "ground" if (unit.is_ground or _is_ground_name(unit.value)) else "power"
            continue
        pins = sorted(unit.lib_pins, key=lambda p: _natural_pin_key(p["number"]))
        if not pins:
            pins = [
                {"number": p["number"], "name": p["name"], "electrical": p["electrical"]}
                for p in unit.current_pins
            ]
        pin_count = len(pins)
        if pin_count == 2:
            nets = [pin_to_net.get((unit.ref, unit.unit, p["number"]), "") for p in pins]
            ground_hits = sum(1 for n in nets if n in ground_nets or _is_ground_name(n))
            power_hits = sum(1 for n in nets if n in power_nets or _is_power_rail_name(n))
            if ground_hits and power_hits:
                unit.role = "decoupling"
            elif ground_hits:
                unit.role = "parallel_ground"
            elif power_hits:
                unit.role = "parallel_power"
            else:
                unit.role = "series"
                n1, n2 = nets
                if n1 and n2 and n1 != n2:
                    signal_pairs.setdefault(tuple(sorted((n1, n2))), []).append(unit.key)
        elif pin_count >= 3:
            unit.role = "ic"
        else:
            unit.role = "other"

    for keys in signal_pairs.values():
        if len(keys) >= 2:
            for key in keys:
                by_key[key].role = "parallel"


def _order_chain(
    component: list[tuple[str, int]], adj: dict[tuple[str, int], set[tuple[str, int]]]
) -> list[tuple[str, int]]:
    if len(component) <= 1:
        return list(component)
    degrees = {k: len(adj.get(k, set())) for k in component}
    if max(degrees.values()) <= 2:
        starts = sorted(k for k in component if degrees[k] <= 1) or [min(component)]
        start = starts[0]
        order: list[tuple[str, int]] = []
        visited: set[tuple[str, int]] = set()
        current: tuple[str, int] | None = start
        while current is not None and current not in visited:
            visited.add(current)
            order.append(current)
            candidates = [n for n in sorted(adj.get(current, set())) if n not in visited]
            current = candidates[0] if candidates else None
        for key in sorted(component):
            if key not in visited:
                order.append(key)
        return order
    # Branching component: deterministic DFS pre-order.
    order = []
    visited = set()
    stack = [min(component)]
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        order.append(current)
        for neighbor in sorted(adj.get(current, set()), reverse=True):
            if neighbor not in visited:
                stack.append(neighbor)
    return order


def _assign_rows(
    units: list[_SymUnit], pin_to_net, net_pins, power_nets, ground_nets
) -> tuple[dict[int, list[_SymUnit]], dict[int, _SymUnit], dict[tuple[str, int], int]]:
    """Assign non-power members to rows and power symbols to rail row slots."""
    _classify_roles(units, pin_to_net, power_nets, ground_nets)
    for unit in units:
        if not unit.is_power:
            unit.plan_rotation, _ = _choose_rotation(unit, unit.role)

    by_key = {u.key: u for u in units}
    non_power = [u for u in units if not u.is_power]
    chain_nodes = {u.key for u in non_power if u.role in ("series", "ic", "other", "sheet_block")}

    adj: dict[tuple[str, int], set[tuple[str, int]]] = {k: set() for k in chain_nodes}
    for net, pins in sorted(net_pins.items()):
        if net in ground_nets or net in power_nets:
            continue
        if _is_ground_name(net) or _is_power_rail_name(net):
            continue
        keys = sorted(
            {(ref, unit_no) for ref, unit_no, _pin in pins if (ref, unit_no) in chain_nodes}
        )
        # Nets may touch more than two chain nodes (junctions/branches); keep
        # all pairwise adjacency instead of silently dropping the net.
        for idx, a in enumerate(keys):
            for b in keys[idx + 1 :]:
                if a != b:
                    adj[a].add(b)
                    adj[b].add(a)

    components: list[list[tuple[str, int]]] = []
    seen: set[tuple[str, int]] = set()
    for node in sorted(chain_nodes):
        if node in seen:
            continue
        comp: list[tuple[str, int]] = []
        stack = [node]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            comp.append(cur)
            for n in sorted(adj[cur]):
                if n not in seen:
                    stack.append(n)
        components.append(sorted(comp))

    def _pin_total(keys: list[tuple[str, int]]) -> int:
        return sum(len(by_key[k].lib_pins) or len(by_key[k].current_pins) for k in keys)

    main_comp: list[tuple[str, int]] = []
    if components:
        main_comp = min(
            components,
            key=lambda c: (-len(c), -_pin_total(c), min(c)),
        )
    remaining_comps = [c for c in components if c is not main_comp]

    isolated: list[tuple[str, int]] = []
    branch_chains: list[list[tuple[str, int]]] = []
    for comp in sorted(remaining_comps, key=lambda c: min(c)):
        if len(comp) == 1:
            isolated.append(comp[0])
        else:
            branch_chains.append(comp)

    main_order = _order_chain(main_comp, adj) + sorted(isolated)

    rows: dict[int, list[_SymUnit]] = {}
    row_of: dict[tuple[str, int], int] = {}

    def _place_row(row_id: int, keys: list[tuple[str, int]]) -> None:
        rows.setdefault(row_id, [])
        for key in keys:
            rows[row_id].append(by_key[key])
            row_of[key] = row_id

    if main_order:
        _place_row(0, main_order)

    next_below = 2
    next_above = -2
    for idx, comp in enumerate(branch_chains):
        ordered = _order_chain(comp, adj)
        if idx % 2 == 0:
            row_id = next_below
            next_below += 1
        else:
            row_id = next_above
            next_above -= 1
        _place_row(row_id, ordered)

    # Signal-parallel 2-pin devices are branches off the trunk: place each
    # on an alternating row below/above the trunk, never inside the chain row.
    parallel_signal = sorted([u for u in non_power if u.role == "parallel"], key=lambda u: u.key)
    for idx, unit in enumerate(parallel_signal):
        if idx % 2 == 0:
            row_id = next_below
            next_below += 1
        else:
            row_id = next_above
            next_above -= 1
        _place_row(row_id, [unit.key])

    parallel_power = sorted(
        [u for u in non_power if u.role == "parallel_power"], key=lambda u: u.key
    )
    parallel_ground = sorted(
        [u for u in non_power if u.role == "parallel_ground"], key=lambda u: u.key
    )
    if parallel_power:
        _place_row(-1, [u.key for u in parallel_power])
    if parallel_ground:
        _place_row(1, [u.key for u in parallel_ground])

    decoupling = sorted([u for u in non_power if u.role == "decoupling"], key=lambda u: u.key)
    for unit in decoupling:
        target_row = 0
        its_nets = [
            pin_to_net.get((unit.ref, unit.unit, p["number"]), "")
            for p in (unit.lib_pins or unit.current_pins)
        ]
        matched_rows: list[int] = []
        for net in its_nets:
            if net not in power_nets and not _is_power_rail_name(net):
                continue
            for ref, unit_no, _pin in net_pins.get(net, []):
                key = (ref, unit_no)
                if key != unit.key and key in row_of:
                    matched_rows.append(row_of[key])
        if matched_rows:
            target_row = sorted(matched_rows)[0]
        elif 0 in rows:
            target_row = 0
        else:
            target_row = 0
        _place_row(target_row, [unit.key])
        # Keep decoupling at the end of its row so it sits next to the rail.
        rows[target_row].remove(unit)
        rows[target_row].append(unit)

    # Remove empty rows that may have been created as decoupling defaults.
    rows = {rid: members for rid, members in rows.items() if members}

    # Power symbols occupy the rail column; each gets a row slot.
    power_units = sorted(
        [u for u in units if u.is_power],
        key=lambda u: (0 if not (u.is_ground or _is_ground_name(u.value)) else 1, u.ref, u.unit),
    )
    rail_members: dict[int, _SymUnit] = {}
    row_ids = sorted(rows.keys())
    for unit in power_units:
        unit.plan_rotation, _ = _choose_rotation(unit, unit.role)
        target_row: int | None = None
        its_nets = [
            pin_to_net.get((unit.ref, unit.unit, p["number"]), "")
            for p in (unit.lib_pins or unit.current_pins)
        ]
        matched: list[tuple[str, int]] = []
        for net in its_nets:
            for ref, unit_no, _pin in net_pins.get(net, []):
                if (ref, unit_no) != unit.key and (ref, unit_no) in row_of:
                    matched.append((ref, unit_no))
        for key in sorted(matched):
            target_row = row_of[key]
            break
        is_ground_sym = unit.is_ground or _is_ground_name(unit.value)
        if target_row is None:
            if row_ids:
                target_row = row_ids[-1] if is_ground_sym else row_ids[0]
        if target_row is not None and target_row in rows and target_row not in rail_members:
            rail_members[target_row] = unit
            row_of[unit.key] = target_row
            continue
        candidates = list(reversed(row_ids)) if is_ground_sym else list(row_ids)
        chosen = next((rid for rid in candidates if rid in rows and rid not in rail_members), None)
        if chosen is None:
            all_ids = set(rows.keys()) | set(rail_members.keys())
            if is_ground_sym:
                chosen = (max(all_ids) + 1) if all_ids else 0
            else:
                chosen = (min(all_ids) - 1) if all_ids else 0
            rows.setdefault(chosen, [])
            row_ids = sorted(set(row_ids) | {chosen})
        rail_members[chosen] = unit
        row_of[unit.key] = chosen

    rows = dict(sorted(rows.items()))
    return rows, rail_members, row_of


# ---------------------------------------------------------------------------
# Grid layout, scoring and local adjacent-swap optimization
# ---------------------------------------------------------------------------


def _build_grid_layout(
    rows: dict[int, list[_SymUnit]],
    rail_members: dict[int, _SymUnit],
    gap: float,
) -> tuple[dict[tuple[str, int], dict[str, Any]], dict[int, float], dict[int, float]]:
    """Compute local placements plus the row/column anchors on the 1.27 mm grid."""
    all_row_ids = sorted(set(rows.keys()) | set(rail_members.keys()))
    non_empty_rows: list[int] = []
    for rid in all_row_ids:
        if rows.get(rid) or rid in rail_members:
            non_empty_rows.append(rid)
    max_cols = max((len(rows.get(rid, [])) for rid in non_empty_rows), default=0)
    rail_col = max_cols
    col_count = max_cols + (1 if rail_members else 0)
    if col_count == 0:
        return {}, {}, {}

    col_of: dict[tuple[str, int], int] = {}
    row_of: dict[tuple[str, int], int] = {}
    units_by_key: dict[tuple[str, int], _SymUnit] = {}
    for rid in non_empty_rows:
        for idx, unit in enumerate(rows.get(rid, [])):
            col_of[unit.key] = idx
            row_of[unit.key] = rid
            units_by_key[unit.key] = unit
        if rid in rail_members:
            unit = rail_members[rid]
            col_of[unit.key] = rail_col
            row_of[unit.key] = rid
            units_by_key[unit.key] = unit

    rel_boxes = {key: _rel_bbox(unit, unit.plan_rotation) for key, unit in units_by_key.items()}

    col_min: dict[int, float] = {}
    col_max: dict[int, float] = {}
    for key, col in col_of.items():
        bb = rel_boxes[key]
        col_min[col] = min(col_min.get(col, bb.min_x), bb.min_x)
        col_max[col] = max(col_max.get(col, bb.max_x), bb.max_x)

    col_anchor: dict[int, float] = {}
    cursor = 0.0
    for col in sorted(col_min):
        anchor = _snap_up(cursor - col_min[col])
        col_anchor[col] = anchor
        cursor = anchor + col_max[col] + gap

    row_top: dict[int, float] = {}
    row_bottom: dict[int, float] = {}
    for rid in non_empty_rows:
        members = list(rows.get(rid, []))
        if rid in rail_members:
            members.append(rail_members[rid])
        for unit in members:
            bb = rel_boxes[unit.key]
            row_top[rid] = min(row_top.get(rid, bb.min_y), bb.min_y)
            row_bottom[rid] = max(row_bottom.get(rid, bb.max_y), bb.max_y)

    row_anchor: dict[int, float] = {}
    cursor = 0.0
    for rid in non_empty_rows:
        anchor = _snap_up(cursor - row_top[rid])
        row_anchor[rid] = anchor
        cursor = anchor + row_bottom[rid] + gap

    placements: dict[tuple[str, int], dict[str, Any]] = {}
    for key, unit in units_by_key.items():
        rid = row_of[key]
        col = col_of[key]
        placements[key] = {
            "x": col_anchor[col],
            "y": row_anchor[rid],
            "row": rid,
            "col": col,
            "bbox": (
                rel_boxes[key].min_x + col_anchor[col],
                rel_boxes[key].min_y + row_anchor[rid],
                rel_boxes[key].max_x + col_anchor[col],
                rel_boxes[key].max_y + row_anchor[rid],
            ),
        }
    return placements, row_anchor, col_anchor


def _orient(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _segments_cross(
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    p4: tuple[float, float],
) -> bool:
    for a in (p1, p2):
        for b in (p3, p4):
            if abs(a[0] - b[0]) < 1e-6 and abs(a[1] - b[1]) < 1e-6:
                return False
    eps = 1e-7
    o1 = _orient(p1, p2, p3)
    o2 = _orient(p1, p2, p4)
    o3 = _orient(p3, p4, p1)
    o4 = _orient(p3, p4, p2)
    return ((o1 > eps and o2 < -eps) or (o1 < -eps and o2 > eps)) and (
        (o3 > eps and o4 < -eps) or (o3 < -eps and o4 > eps)
    )


def _score_placements(
    units_by_key: dict[tuple[str, int], _SymUnit],
    placements: dict[tuple[str, int], tuple[float, float]],
    rotations: dict[tuple[str, int], int],
    pin_to_net: dict[tuple[str, int, str], str],
) -> tuple[int, float]:
    """Return ``(estimated_crossings, estimated_wirelength_mm)``."""
    net_points: dict[str, list[tuple[float, float]]] = {}
    for key in sorted(units_by_key):
        unit = units_by_key[key]
        if key not in placements:
            continue
        ax, ay = placements[key]
        rot = rotations.get(key, unit.rot_int)
        for number, _name, px, py in _pin_positions_at(unit, ax, ay, rot):
            net = pin_to_net.get((unit.ref, unit.unit, number))
            if not net:
                continue
            net_points.setdefault(net, []).append((round(px, 4), round(py, 4)))

    wirelength = 0.0
    segments: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    for net in sorted(net_points):
        points = sorted(set(net_points[net]))
        if len(points) < 2:
            continue
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        wirelength += (max(xs) - min(xs)) + (max(ys) - min(ys))
        for a, b in zip(points, points[1:]):
            segments.append((net, a, b))

    crossings = 0
    for i in range(len(segments)):
        for j in range(i + 1, len(segments)):
            if segments[i][0] == segments[j][0]:
                continue
            if _segments_cross(segments[i][1], segments[i][2], segments[j][1], segments[j][2]):
                crossings += 1
    return crossings, round(wirelength, 3)


def _optimize_row_order(
    rows: dict[int, list[_SymUnit]],
    rail_members: dict[int, _SymUnit],
    gap: float,
    pin_to_net: dict[tuple[str, int, str], str],
) -> tuple[
    dict[int, list[_SymUnit]],
    dict[tuple[str, int], dict[str, Any]],
    dict[tuple[str, int], tuple[float, float]],
    int,
    float,
    dict[int, float],
    dict[int, float],
]:
    """Local adjacent swaps to reduce crossings then wirelength (deterministic)."""
    rows = {rid: list(members) for rid, members in rows.items()}
    all_units: dict[tuple[str, int], _SymUnit] = {}
    for members in rows.values():
        for unit in members:
            all_units[unit.key] = unit
    for unit in rail_members.values():
        all_units[unit.key] = unit

    def _evaluate(
        candidate_rows: dict[int, list[_SymUnit]],
    ) -> tuple[
        dict[tuple[str, int], dict[str, Any]],
        dict[tuple[str, int], tuple[float, float]],
        int,
        float,
        dict[int, float],
        dict[int, float],
    ]:
        layout, row_anchors, col_anchors = _build_grid_layout(candidate_rows, rail_members, gap)
        positions = {key: (val["x"], val["y"]) for key, val in layout.items()}
        rotations = {key: unit.plan_rotation for key, unit in all_units.items()}
        score = _score_placements(all_units, positions, rotations, pin_to_net)
        return layout, positions, score[0], score[1], row_anchors, col_anchors

    best_layout, best_positions, best_cross, best_wire, best_row_anchors, best_col_anchors = (
        _evaluate(rows)
    )
    best_score = (best_cross, best_wire)
    row_ids = sorted(rid for rid, members in rows.items() if len(members) > 1)
    total_units = sum(len(v) for v in rows.values())
    max_iterations = max(1, total_units * total_units)

    for _ in range(max_iterations):
        improved = False
        for rid in row_ids:
            members = rows[rid]
            for idx in range(len(members) - 1):
                members[idx], members[idx + 1] = members[idx + 1], members[idx]
                layout, positions, cross, wire, row_anchors, col_anchors = _evaluate(rows)
                score = (cross, wire)
                if score < best_score:
                    best_layout, best_positions = layout, positions
                    best_cross, best_wire = cross, wire
                    best_row_anchors, best_col_anchors = row_anchors, col_anchors
                    best_score = score
                    improved = True
                    break
                members[idx], members[idx + 1] = members[idx + 1], members[idx]
            if improved:
                break
        if not improved:
            break

    return (
        rows,
        best_layout,
        best_positions,
        best_cross,
        best_wire,
        best_row_anchors,
        best_col_anchors,
    )


# ---------------------------------------------------------------------------
# Plan assembly
# ---------------------------------------------------------------------------


def _recommended_group_order(
    groups: list[str],
    group_nets: dict[str, set[str]],
) -> list[str]:
    """Order groups along shared signal-net connectivity (deterministic).

    ``group_nets`` normally maps group name -> set of net names.  A
    net -> set of group owners map is also accepted for callers that work
    directly from the connectivity table.
    """
    if not groups:
        return []
    names = sorted(groups)
    name_set = set(names)
    net_owners: dict[str, set[str]] = {}
    group_keyed = (
        bool(group_nets)
        and set(group_nets).issubset(name_set)
        and not all(all(owner in name_set for owner in owners) for owners in group_nets.values())
    )
    if group_keyed:
        for group, nets in group_nets.items():
            for net in set(nets):
                net_owners.setdefault(str(net), set()).add(group)
    else:
        for net, owners in group_nets.items():
            filtered = {owner for owner in owners if owner in name_set}
            if filtered:
                net_owners[str(net)] = filtered

    weights: dict[tuple[str, str], int] = {}
    for net, owners in sorted(net_owners.items()):
        ordered = sorted(owners)
        for i in range(len(ordered)):
            for j in range(i + 1, len(ordered)):
                a, b = ordered[i], ordered[j]
                weights[(a, b)] = weights.get((a, b), 0) + 1
                weights[(b, a)] = weights.get((b, a), 0) + 1

    def _degree(name: str) -> int:
        return sum(weights.get((name, other), 0) for other in names if other != name)

    start = min(names, key=lambda n: (-_degree(n), n))
    order = [start]
    remaining = set(names) - {start}
    while remaining:
        last = order[-1]
        nxt = min(
            remaining,
            key=lambda n: (
                -weights.get((last, n), 0),
                -_degree(n),
                n,
            ),
        )
        order.append(nxt)
        remaining.remove(nxt)
    return order


def _plan_for_group(
    group_name: str,
    members: list[_SymUnit],
    pin_to_net: dict[tuple[str, int, str], str],
    net_pins: dict[str, list[tuple[str, int, str]]],
    power_nets: set[str],
    ground_nets: set[str],
    clearance: float,
) -> dict[str, Any]:
    """Compute the intra-group local layout and orientation rules."""
    rows, rail_members, _row_of = _assign_rows(
        members, pin_to_net, net_pins, power_nets, ground_nets
    )
    (
        rows,
        layout,
        positions,
        crossings,
        wirelength,
        row_anchors,
        col_anchors,
    ) = _optimize_row_order(rows, rail_members, clearance, pin_to_net)

    # Compute local group bbox from placed member bboxes.
    boxes: list[BBox] = []
    for key, placement in layout.items():
        x0, y0, x1, y1 = placement["bbox"]
        boxes.append(BBox(x0, y0, x1, y1))
    local_bbox = union_bboxes(boxes)
    if local_bbox is None:
        local_bbox = BBox(0.0, 0.0, GRID_MM, GRID_MM)

    orientations: dict[tuple[str, int], tuple[int, str]] = {}
    for unit in members:
        orientations[unit.key] = _choose_rotation(unit, unit.role)

    # Row ordering top-to-bottom normalised to contiguous ranks.
    ordered_rows = sorted(
        {
            rid
            for rid in list(rows.keys()) + list(rail_members.keys())
            if rows.get(rid) or rid in rail_members
        }
    )
    row_rank = {rid: idx for idx, rid in enumerate(ordered_rows)}
    col_rank = sorted({p["col"] for p in layout.values()})
    col_rank_map = {col: idx for idx, col in enumerate(col_rank)}
    normalized_row_anchors = {
        row_rank[rid]: float(y_value) for rid, y_value in row_anchors.items() if rid in row_rank
    }
    normalized_col_anchors = {
        col_rank_map[col]: float(x_value)
        for col, x_value in col_anchors.items()
        if col in col_rank_map
    }

    placements_normalized: dict[tuple[str, int], dict[str, Any]] = {}
    for key, placement in layout.items():
        placements_normalized[key] = {
            "x": placement["x"],
            "y": placement["y"],
            "row": row_rank[placement["row"]],
            "col": col_rank_map[placement["col"]],
            "bbox": placement["bbox"],
        }

    row_members: dict[int, list[_SymUnit]] = {rid: list(rows.get(rid, [])) for rid in ordered_rows}
    for rid in ordered_rows:
        if rid in rail_members:
            row_members[rid].append(rail_members[rid])

    return {
        "group": group_name,
        "members": sorted(members, key=lambda u: u.key),
        "local_bbox": local_bbox,
        "placements": placements_normalized,
        "row_members": row_members,
        "row_rank": row_rank,
        "row_anchors": normalized_row_anchors,
        "col_anchors": normalized_col_anchors,
        "orientations": orientations,
        "crossings": crossings,
        "wirelength": wirelength,
    }


def _move_sort_key(move: dict[str, Any]) -> tuple[str, int]:
    if "key" in move:
        return (str(move["key"]), 0)
    return (str(move["ref"]), int(move["unit"]))


def _plan_page_core(
    units: list[_SymUnit],
    drawing: dict[str, Any],
    usable_area: dict[str, float],
    title_block: dict[str, float],
    group_order: list[str] | None,
    clearance: float,
) -> dict[str, Any]:
    """Plan one page independently (symbols + opaque sheet-symbol blocks)."""
    pin_to_net, net_pins, power_nets, ground_nets = _build_connectivity(units, drawing)

    grouped: dict[str, list[_SymUnit]] = {}
    ungrouped_units: list[_SymUnit] = []
    for unit in units:
        if unit.group:
            grouped.setdefault(unit.group, []).append(unit)
        else:
            ungrouped_units.append(unit)

    group_names = sorted(grouped)
    warnings: list[str] = []
    effective_order: list[str] = []
    if group_order:
        seen: set[str] = set()
        for name in group_order:
            if name in seen:
                warnings.append(f"group_order contains duplicate entry {name!r}; ignored")
                continue
            seen.add(name)
            if name not in grouped:
                warnings.append(f"group_order entry {name!r} matches no placement_group")
                continue
            effective_order.append(name)

    units_by_key_for_groups = {(u.ref, u.unit): u for u in units}
    signal_group_nets: dict[str, set[str]] = {name: set() for name in group_names}
    for net, pins in net_pins.items():
        if (
            net in power_nets
            or net in ground_nets
            or _is_ground_name(net)
            or _is_power_rail_name(net)
        ):
            continue
        for ref, unit_no, _pin in pins:
            unit = units_by_key_for_groups.get((ref, unit_no))
            if unit is not None and unit.group:
                signal_group_nets[unit.group].add(net)
    recommended = _recommended_group_order(group_names, signal_group_nets)
    for name in recommended:
        if name not in effective_order:
            effective_order.append(name)

    group_plans: dict[str, dict[str, Any]] = {}
    for name in effective_order:
        group_plans[name] = _plan_for_group(
            name,
            grouped[name],
            pin_to_net,
            net_pins,
            power_nets,
            ground_nets,
            clearance,
        )

    obstacle_boxes = [_current_bbox(u) for u in ungrouped_units]
    placed_boxes: list[BBox] = []
    page_placements: dict[str, dict[str, Any]] = {}
    violations: list[dict[str, Any]] = []

    for name in effective_order:
        plan = group_plans[name]
        local_bb: BBox = plan["local_bbox"]
        sx_min = _snap_up(usable_area["min_x"] - local_bb.min_x)
        sx_max = _snap_down(usable_area["max_x"] - local_bb.max_x)
        sy_min = _snap_up(usable_area["min_y"] - local_bb.min_y)
        sy_max = _snap_down(usable_area["max_y"] - local_bb.max_y)
        if sx_min > sx_max + 1e-9 or sy_min > sy_max + 1e-9:
            violations.append(
                {
                    "type": "group_does_not_fit",
                    "group": name,
                    "message": (
                        f"group {name!r} bbox {local_bb.width:.2f}x{local_bb.height:.2f} mm "
                        f"does not fit inside the usable page area"
                    ),
                    "group_size_mm": {
                        "width": round(local_bb.width, 4),
                        "height": round(local_bb.height, 4),
                    },
                    "usable_area": usable_area,
                }
            )
            continue

        found: tuple[float, float, BBox] | None = None
        sy = sy_min
        while sy <= sy_max + 1e-9 and found is None:
            sx = sx_min
            while sx <= sx_max + 1e-9:
                candidate = BBox(
                    local_bb.min_x + sx,
                    local_bb.min_y + sy,
                    local_bb.max_x + sx,
                    local_bb.max_y + sy,
                )
                blocked = False
                for obs in obstacle_boxes:
                    if bboxes_overlap(candidate, inflate_bbox(obs, clearance)):
                        blocked = True
                        break
                if not blocked:
                    for placed in placed_boxes:
                        if bboxes_overlap(candidate, inflate_bbox(placed, clearance)):
                            blocked = True
                            break
                if not blocked:
                    found = (sx, sy, candidate)
                    break
                sx = round(sx + GRID_MM, 4)
            sy = round(sy + GRID_MM, 4)

        if found is None:
            violations.append(
                {
                    "type": "page_overflow",
                    "group": name,
                    "message": (
                        f"group {name!r} cannot be placed inside the usable page without "
                        "overlapping existing symbols or previously placed groups"
                    ),
                    "usable_area": usable_area,
                }
            )
            continue

        sx, sy, candidate = found
        placed_boxes.append(candidate)
        page_placements[name] = {
            "shift_x": sx,
            "shift_y": sy,
            "bbox": candidate,
        }

    ungrouped_payload = [
        {
            "ref": unit.ref,
            "unit": unit.unit,
            "value": unit.value,
            "x_mm": _round4(unit.x),
            "y_mm": _round4(unit.y),
            "rotation_deg": _finite_rotation(unit.rotation),
            "is_power": unit.is_power,
            "bbox": _current_bbox(unit).to_dict(),
        }
        for unit in sorted(ungrouped_units, key=lambda u: u.key)
    ]

    if violations:
        return {
            "ok": False,
            "violations": violations,
            "groups": [],
            "moves": [],
            "ungrouped": ungrouped_payload,
            "warnings": warnings,
            "effective_group_order": effective_order,
        }

    groups_payload: list[dict[str, Any]] = []
    moves: list[dict[str, Any]] = []
    targets: dict[tuple[str, int], dict[str, Any]] = {}
    all_layout_placements: dict[tuple[str, int], tuple[float, float]] = {}
    all_layout_rotations: dict[tuple[str, int], int] = {}
    canonical_row_anchors: dict[tuple[str, int], float] = {}
    canonical_col_anchors: dict[tuple[str, int], float] = {}
    units_by_key = {u.key: u for u in units}
    total_symbol_area = 0.0
    move_keys: list[tuple[str, int]] = []

    for name in effective_order:
        plan = group_plans[name]
        shift_x = page_placements[name]["shift_x"]
        shift_y = page_placements[name]["shift_y"]
        bbox: BBox = page_placements[name]["bbox"]

        member_payload: list[dict[str, Any]] = []
        for unit in plan["members"]:
            key = unit.key
            placement = plan["placements"][key]
            ax = placement["x"] + shift_x
            ay = placement["y"] + shift_y
            row = placement["row"]
            col = placement["col"]
            all_layout_placements[key] = (ax, ay)
            rot, orientation_rationale = plan["orientations"][key]
            all_layout_rotations[key] = rot
            expected_rot = _expected_rotation_for_role(unit, unit.role)
            alignment_rationale = (
                f"row {row} shares anchor Y={ay:.4f}; column {col} shares anchor X={ax:.4f}"
            )
            to = {
                "x_mm": _round4(ax),
                "y_mm": _round4(ay),
                "rotation_deg": rot,
            }
            from_pos = {
                "x_mm": _round4(unit.x),
                "y_mm": _round4(unit.y),
                "rotation_deg": _finite_rotation(unit.rotation),
            }
            moved = abs(unit.x - ax) > 1e-6 or abs(unit.y - ay) > 1e-6 or unit.rot_int != rot
            if unit.is_sheet:
                move = {
                    "key": unit.ref,
                    "kind": "sheet_symbol",
                    "sheet_uuid": unit.sheet_uuid,
                    "sheet_name": unit.sheet_name,
                    "target_sheet_file": unit.target_sheet_file,
                    "from": from_pos,
                    "to": to,
                    "group": name,
                    "row": row,
                    "col": col,
                    "role": "sheet_block",
                    "alignment": alignment_rationale,
                    "orientation": orientation_rationale,
                    "moved": moved,
                }
                member_payload.append(
                    {
                        "key": unit.ref,
                        "kind": "sheet_symbol",
                        "sheet_uuid": unit.sheet_uuid,
                        "sheet_name": unit.sheet_name,
                        "target_sheet_file": unit.target_sheet_file,
                        "role": unit.role,
                        "row": row,
                        "col": col,
                        "x_mm": _round4(ax),
                        "y_mm": _round4(ay),
                        "rotation_deg": rot,
                    }
                )
            else:
                move = {
                    "ref": unit.ref,
                    "unit": unit.unit,
                    "from": from_pos,
                    "to": to,
                    "group": name,
                    "row": row,
                    "col": col,
                    "role": unit.role,
                    "alignment": alignment_rationale,
                    "orientation": orientation_rationale,
                    "moved": moved,
                }
                member_payload.append(
                    {
                        "ref": unit.ref,
                        "unit": unit.unit,
                        "value": unit.value,
                        "role": unit.role,
                        "row": row,
                        "col": col,
                        "x_mm": _round4(ax),
                        "y_mm": _round4(ay),
                        "rotation_deg": rot,
                    }
                )
            moves.append(move)
            move_keys.append(key)
            abs_bbox = _world_bbox_at(unit, ax, ay, rot)
            total_symbol_area += abs_bbox.width * abs_bbox.height
            target: dict[str, Any] = {
                "x_mm": _round4(ax),
                "y_mm": _round4(ay),
                "rotation_deg": rot,
                "expected_rotation_deg": expected_rot,
                "group": name,
                "row": row,
                "col": col,
                "role": unit.role,
                "alignment": alignment_rationale,
                "orientation": orientation_rationale,
            }
            if unit.is_sheet:
                target["kind"] = "sheet_symbol"
                target["sheet_uuid"] = unit.sheet_uuid
                target["sheet_name"] = unit.sheet_name
                target["target_sheet_file"] = unit.target_sheet_file
            targets[key] = target

        rows_payload = []
        for rid in sorted(plan["row_members"]):
            members_in_row = plan["row_members"][rid]
            if not members_in_row:
                continue
            rank = plan["row_rank"][rid]
            anchor_y = plan["row_anchors"][rank] + shift_y
            canonical_row_anchors[(name, rank)] = _round4(anchor_y)
            rows_payload.append(
                {
                    "row": rank,
                    "y_mm": _round4(anchor_y),
                    "members": [
                        (
                            {"key": u.ref, "kind": "sheet_symbol"}
                            if u.is_sheet
                            else {"ref": u.ref, "unit": u.unit}
                        )
                        for u in members_in_row
                    ],
                }
            )
        cols_payload = []
        for col, x_value in sorted(plan["col_anchors"].items()):
            anchor_x = x_value + shift_x
            canonical_col_anchors[(name, col)] = _round4(anchor_x)
            cols_payload.append({"col": col, "x_mm": _round4(anchor_x)})
        groups_payload.append(
            {
                "group": name,
                "bbox": bbox.to_dict(),
                "rows": rows_payload,
                "cols": cols_payload,
                "members": sorted(member_payload, key=_move_sort_key),
            }
        )

    moves.sort(key=_move_sort_key)

    placements_for_metrics: dict[tuple[str, int], tuple[float, float]] = {}
    rotations_for_metrics: dict[tuple[str, int], int] = {}
    for unit in units:
        if unit.key in all_layout_placements:
            placements_for_metrics[unit.key] = all_layout_placements[unit.key]
            rotations_for_metrics[unit.key] = all_layout_rotations[unit.key]
        else:
            placements_for_metrics[unit.key] = (unit.x, unit.y)
            rotations_for_metrics[unit.key] = unit.rot_int

    total_symbol_area += sum(
        _current_bbox(u).width * _current_bbox(u).height for u in ungrouped_units
    )
    crossings, wirelength = _score_placements(
        units_by_key, placements_for_metrics, rotations_for_metrics, pin_to_net
    )

    planned_units = [unit for unit in units if unit.key in all_layout_placements]
    prediction_positions = {
        unit.key: (
            all_layout_placements[unit.key][0],
            all_layout_placements[unit.key][1],
            all_layout_rotations[unit.key],
        )
        for unit in planned_units
    }
    prediction_bboxes = {
        unit.key: _world_bbox_at(unit, *prediction_positions[unit.key]) for unit in planned_units
    }
    predicted_review = _predicted_alignment_review(
        planned_units, prediction_bboxes, prediction_positions
    )
    alignment_violations = predicted_review["alignment_violations"]
    orientation_inconsistency = sum(
        1
        for key, move in zip(move_keys, moves)
        if move["to"]["rotation_deg"] != targets[key]["expected_rotation_deg"]
    )
    usable_area_mm2 = (usable_area["max_x"] - usable_area["min_x"]) * (
        usable_area["max_y"] - usable_area["min_y"]
    )
    fill_ratio = (total_symbol_area / usable_area_mm2) if usable_area_mm2 > 0 else 0.0
    blank_ratio = max(0.0, 1.0 - fill_ratio)

    metrics = {
        "alignment_violations": alignment_violations,
        "orientation_inconsistency_count": orientation_inconsistency,
        "estimated_crossings": crossings,
        "estimated_wirelength_mm": wirelength,
        "fill_ratio": round(fill_ratio, 6),
        "blank_ratio": round(blank_ratio, 6),
        "total_symbol_area_mm2": round(total_symbol_area, 2),
        "usable_area_mm2": round(usable_area_mm2, 2),
        "group_count": len(groups_payload),
        "placed_symbol_count": len(moves),
        "moved_count": sum(1 for move in moves if move["moved"]),
    }

    return {
        "ok": True,
        "groups": groups_payload,
        "moves": moves,
        "violations": [],
        "ungrouped": ungrouped_payload,
        "warnings": warnings,
        "metrics": metrics,
        "predicted_review": predicted_review,
        "targets": targets,
        "row_anchors": canonical_row_anchors,
        "col_anchors": canonical_col_anchors,
        "effective_group_order": effective_order,
        "pins_for_metrics": placements_for_metrics,
    }


def _empty_predicted_review() -> dict[str, Any]:
    return {
        "clean": True,
        "alignment_violations": 0,
        "alignment_deviations": [],
        "alignment_baselines": [],
        "alignment_max_deviation_mm": 0.0,
    }


def _zero_page_metrics(usable_area: dict[str, float]) -> dict[str, Any]:
    usable_area_mm2 = (usable_area["max_x"] - usable_area["min_x"]) * (
        usable_area["max_y"] - usable_area["min_y"]
    )
    return {
        "alignment_violations": 0,
        "orientation_inconsistency_count": 0,
        "estimated_crossings": 0,
        "estimated_wirelength_mm": 0.0,
        "fill_ratio": 0.0,
        "blank_ratio": 1.0,
        "total_symbol_area_mm2": 0.0,
        "usable_area_mm2": round(usable_area_mm2, 2),
        "group_count": 0,
        "placed_symbol_count": 0,
        "moved_count": 0,
    }


def _decorate_page_items(
    items: list[dict[str, Any]], sheet_path: str, sheet_file: str
) -> list[dict[str, Any]]:
    return [{**item, "sheet_path": sheet_path, "sheet_file": sheet_file} for item in items]


def _decorate_predicted_review(
    predicted_review: dict[str, Any], sheet_path: str, sheet_file: str
) -> dict[str, Any]:
    return {
        **predicted_review,
        "alignment_deviations": _decorate_page_items(
            list(predicted_review.get("alignment_deviations", [])),
            sheet_path,
            sheet_file,
        ),
        "alignment_baselines": _decorate_page_items(
            list(predicted_review.get("alignment_baselines", [])),
            sheet_path,
            sheet_file,
        ),
    }


def _build_multipage_plan_payload(
    model: Any,
    source_path: str,
    group_order: list[str] | None,
    clearance: float,
) -> dict[str, Any]:
    """Plan every reachable page independently and assemble a hierarchy plan."""
    page_payloads: list[dict[str, Any]] = []
    page_records: list[_PagePlacementPlan] = []
    all_groups: list[dict[str, Any]] = []
    all_moves: list[dict[str, Any]] = []
    all_ungrouped: list[dict[str, Any]] = []
    all_violations: list[dict[str, Any]] = []
    all_warnings: list[str] = []
    any_violation = False
    root_usable: dict[str, float] = {}
    root_title: dict[str, float] = {}
    root_effective_order: list[str] = []
    aggregated: dict[str, Any] = {
        "alignment_violations": 0,
        "orientation_inconsistency_count": 0,
        "estimated_crossings": 0,
        "estimated_wirelength_mm": 0.0,
        "total_symbol_area_mm2": 0.0,
        "usable_area_mm2": 0.0,
        "group_count": 0,
        "placed_symbol_count": 0,
        "moved_count": 0,
    }
    per_page_metrics: dict[str, dict[str, Any]] = {}

    for page in model.pages:
        usable, title_block = _usable_area_for(page.abs_path)
        if page.is_root:
            root_usable = usable
            root_title = title_block
        page_violations: list[dict[str, Any]] = []
        core: dict[str, Any] | None = None
        if usable["max_x"] <= usable["min_x"] or usable["max_y"] <= usable["min_y"]:
            page_violations = [
                {
                    "type": "usable_area_empty",
                    "message": "page margins and title block leave no usable placement area",
                }
            ]
            core = {
                "ok": False,
                "violations": page_violations,
                "groups": [],
                "moves": [],
                "ungrouped": [],
                "warnings": [],
                "effective_group_order": [],
            }
        else:
            try:
                sch = safe_schematic(page.abs_path)
                symbol_units = _collect_units(sch)
            except Exception as exc:
                return {
                    "error": f"Failed to open schematic {os.path.basename(page.abs_path)!r}: {exc}",
                    "reason": "unsupported",
                    "hierarchy_error": "parse_error",
                    "sheet_path": page.sheet_path,
                }
            sheet_units = _collect_sheet_units(page)
            units = symbol_units + sheet_units
            if not units:
                core = {
                    "ok": True,
                    "groups": [],
                    "moves": [],
                    "violations": [],
                    "ungrouped": [],
                    "warnings": [],
                    "metrics": _zero_page_metrics(usable),
                    "predicted_review": _empty_predicted_review(),
                    "targets": {},
                    "row_anchors": {},
                    "col_anchors": {},
                    "effective_group_order": [],
                }
            else:
                drawing = _extract_drawing_items(page.tree)
                core = _plan_page_core(units, drawing, usable, title_block, group_order, clearance)
            if not core["ok"]:
                page_violations = list(core["violations"])

        if page.is_root and core is not None:
            root_effective_order = list(core.get("effective_group_order", []))
        warnings = list(core.get("warnings", [])) if core is not None else []
        if page_violations or (core is not None and not core["ok"]):
            any_violation = True
            page_violations = _decorate_page_items(
                page_violations, page.sheet_path, page.sheet_file
            )
            all_violations.extend(page_violations)
            ungrouped_page = _decorate_page_items(
                list(core.get("ungrouped", [])) if core is not None else [],
                page.sheet_path,
                page.sheet_file,
            )
            page_metrics = _zero_page_metrics(usable)
            page_payload = {
                "sheet_path": page.sheet_path,
                "sheet_file": page.sheet_file,
                "sheet_name": page.sheet_name,
                "is_root": page.is_root,
                "fingerprint": page.fingerprint,
                "groups": [],
                "moves": [],
                "violations": page_violations,
                "metrics": page_metrics,
                "predicted_review": _empty_predicted_review(),
                "ungrouped": ungrouped_page,
                "warnings": warnings,
            }
            page_payloads.append(page_payload)
            per_page_metrics[page.sheet_path] = page_metrics
            all_ungrouped.extend(ungrouped_page)
            all_warnings.extend(warnings)
            page_records.append(
                _PagePlacementPlan(
                    sheet_path=page.sheet_path,
                    sheet_file=page.sheet_file,
                    sheet_name=page.sheet_name,
                    is_root=page.is_root,
                    fingerprint=page.fingerprint,
                    abs_path=page.abs_path,
                    usable_area=usable,
                    title_block=title_block,
                    payload=page_payload,
                    sheets=list(page.sheets),
                )
            )
            continue

        groups_page = _decorate_page_items(core["groups"], page.sheet_path, page.sheet_file)
        moves_page = _decorate_page_items(core["moves"], page.sheet_path, page.sheet_file)
        ungrouped_page = _decorate_page_items(core["ungrouped"], page.sheet_path, page.sheet_file)
        page_metrics = core["metrics"]
        core_predicted = core.get("predicted_review") or _empty_predicted_review()
        page_predicted = _decorate_predicted_review(
            core_predicted, page.sheet_path, page.sheet_file
        )
        page_payload = {
            "sheet_path": page.sheet_path,
            "sheet_file": page.sheet_file,
            "sheet_name": page.sheet_name,
            "is_root": page.is_root,
            "fingerprint": page.fingerprint,
            "groups": groups_page,
            "moves": moves_page,
            "violations": [],
            "metrics": page_metrics,
            "predicted_review": page_predicted,
            "ungrouped": ungrouped_page,
            "warnings": warnings,
        }
        page_payloads.append(page_payload)
        per_page_metrics[page.sheet_path] = page_metrics
        all_groups.extend(groups_page)
        all_moves.extend(moves_page)
        all_ungrouped.extend(ungrouped_page)
        all_warnings.extend(warnings)
        for key in (
            "alignment_violations",
            "orientation_inconsistency_count",
            "estimated_crossings",
            "estimated_wirelength_mm",
            "total_symbol_area_mm2",
            "usable_area_mm2",
            "group_count",
            "placed_symbol_count",
            "moved_count",
        ):
            aggregated[key] += page_metrics.get(key, 0)

        internal_targets: dict[tuple[Any, ...], dict[str, Any]] = {}
        for key, target in core["targets"].items():
            if key[0].startswith("SHEET:"):
                internal_targets[("sheet", key[0].split(":", 1)[1])] = dict(target)
            else:
                internal_targets[("symbol", key[0], int(key[1]))] = dict(target)
        page_records.append(
            _PagePlacementPlan(
                sheet_path=page.sheet_path,
                sheet_file=page.sheet_file,
                sheet_name=page.sheet_name,
                is_root=page.is_root,
                fingerprint=page.fingerprint,
                abs_path=page.abs_path,
                usable_area=usable,
                title_block=title_block,
                targets=internal_targets,
                row_anchors=dict(core["row_anchors"]),
                col_anchors=dict(core["col_anchors"]),
                payload=page_payload,
                sheets=list(page.sheets),
            )
        )

    root_usable_value = root_usable
    if not root_usable_value:
        root_usable_value = _usable_area_for(source_path)[0]
    params = {
        "group_order": list(group_order) if group_order is not None else None,
        "effective_group_order": root_effective_order,
        "min_clearance_mm": clearance,
        "grid_mm": GRID_MM,
        "usable_area": root_usable_value,
        "title_block": root_title,
        "fingerprint": model.fingerprint,
        "sheet_paths": model.page_paths(),
    }

    if any_violation:
        return {
            "error": "Schematic placement plan violates page constraints; no plan created.",
            "reason": "does_not_fit",
            "violations": all_violations,
            "groups": [],
            "moves": [],
            "ungrouped": all_ungrouped,
            "warnings": all_warnings,
            "parameters": params,
            "pages": page_payloads,
        }

    total_area = aggregated["total_symbol_area_mm2"]
    usable_area_mm2 = aggregated["usable_area_mm2"]
    fill_ratio = (total_area / usable_area_mm2) if usable_area_mm2 > 0 else 0.0
    blank_ratio = max(0.0, 1.0 - fill_ratio)
    metrics: dict[str, Any] = {
        "alignment_violations": aggregated["alignment_violations"],
        "orientation_inconsistency_count": aggregated["orientation_inconsistency_count"],
        "estimated_crossings": aggregated["estimated_crossings"],
        "estimated_wirelength_mm": round(aggregated["estimated_wirelength_mm"], 3),
        "fill_ratio": round(fill_ratio, 6),
        "blank_ratio": round(blank_ratio, 6),
        "total_symbol_area_mm2": round(total_area, 2),
        "usable_area_mm2": round(usable_area_mm2, 2),
        "group_count": aggregated["group_count"],
        "placed_symbol_count": aggregated["placed_symbol_count"],
        "moved_count": aggregated["moved_count"],
        "page_count": len(page_payloads),
        "per_page": per_page_metrics,
    }

    predicted_deviations = [
        item
        for page_payload in page_payloads
        for item in page_payload.get("predicted_review", {}).get("alignment_deviations", [])
    ]
    predicted_baselines = [
        item
        for page_payload in page_payloads
        for item in page_payload.get("predicted_review", {}).get("alignment_baselines", [])
    ]
    predicted_max = max(
        (
            float(page_payload.get("predicted_review", {}).get("alignment_max_deviation_mm", 0.0))
            for page_payload in page_payloads
        ),
        default=0.0,
    )
    predicted_review = {
        "clean": not predicted_deviations,
        "alignment_violations": len(predicted_deviations),
        "alignment_deviations": predicted_deviations,
        "alignment_baselines": predicted_baselines,
        "alignment_max_deviation_mm": _round4(predicted_max),
    }
    params_for_id = {
        "kind": "schematic-placement-hierarchy-v1",
        "root_path": model.root_path,
        "fingerprint": model.fingerprint,
        "group_order": list(group_order) if group_order is not None else None,
        "min_clearance_mm": clearance,
    }
    digest = hashlib.sha256(
        json.dumps(params_for_id, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:24]
    plan_id = f"schplan-{digest}"
    created_at = _plan_now()
    source_real = os.path.realpath(os.path.abspath(source_path))
    record = _SchematicPlacementPlan(
        plan_id=plan_id,
        schematic_path=source_real,
        fingerprint=model.fingerprint,
        created_at=created_at,
        parameters=params,
        targets={},
        usable_area=root_usable_value,
        title_block=root_title,
        min_clearance_mm=clearance,
        row_anchors={},
        col_anchors={},
        is_multipage=True,
        root_path=model.root_path,
        source_path=source_real,
        project_file=model.project_file,
        project_fingerprint=model.project_fingerprint,
        pages=page_records,
    )
    with _SCHEMATIC_PLANS_LOCK:
        existing_plan = _SCHEMATIC_PLANS.get(plan_id)
        if existing_plan is not None and existing_plan.root_path != record.root_path:
            base_plan_id = plan_id
            suffix = hashlib.sha256(record.root_path.encode("utf-8")).hexdigest()[:12]
            plan_id = f"{base_plan_id}-{suffix}"
            collision = 2
            while (
                existing_plan := _SCHEMATIC_PLANS.get(plan_id)
            ) is not None and existing_plan.root_path != record.root_path:
                plan_id = f"{base_plan_id}-{suffix}-{collision}"
                collision += 1
            record.plan_id = plan_id
        _SCHEMATIC_PLANS[plan_id] = record
        _prune_schematic_plans(created_at)

    return {
        "success": True,
        "plan_id": plan_id,
        "schematic_path": record.schematic_path,
        "fingerprint": model.fingerprint,
        "parameters": record.parameters,
        "groups": all_groups,
        "moves": all_moves,
        "metrics": metrics,
        "predicted_review": predicted_review,
        "predicted_review_clean": predicted_review["clean"],
        "violations": [],
        "ungrouped": all_ungrouped,
        "warnings": all_warnings,
        "pages": page_payloads,
    }


def _build_plan_payload(
    schematic_path: str,
    group_order: list[str] | None,
    min_clearance_mm: float,
) -> dict[str, Any]:
    """Read-only plan computation; returns the public payload or an error."""
    if not isinstance(schematic_path, str) or not schematic_path.endswith(".kicad_sch"):
        return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
    if not os.path.isfile(schematic_path):
        return {"error": f"Schematic not found: {schematic_path}"}

    if isinstance(min_clearance_mm, bool) or not isinstance(min_clearance_mm, (int, float)):
        return {"error": f"min_clearance_mm must be a finite number (got {min_clearance_mm!r})"}
    clearance = float(min_clearance_mm)
    if not math.isfinite(clearance):
        return {"error": f"min_clearance_mm must be finite (got {min_clearance_mm!r})"}
    if clearance < MIN_CLEARANCE_FLOOR_MM - 1e-9:
        return {
            "error": (f"min_clearance_mm must be >= {MIN_CLEARANCE_FLOOR_MM} mm (got {clearance})")
        }

    if group_order is not None:
        if not isinstance(group_order, list) or not all(
            isinstance(name, str) and name.strip() for name in group_order
        ):
            return {"error": "group_order must be a list of non-empty group names"}

    from kcaa.tools.schematic_hierarchy_plan import resolve_schematic_hierarchy

    model, hierarchy_error = resolve_schematic_hierarchy(schematic_path)
    if hierarchy_error is not None:
        return hierarchy_error

    if model.is_multi_page:
        return _build_multipage_plan_payload(model, schematic_path, group_order, clearance)

    try:
        fingerprint_before, _text, raw_tree = _read_raw_schematic(schematic_path)
    except Exception as exc:
        return {"error": f"Failed to read schematic: {exc}"}

    drawing = _extract_drawing_items(raw_tree)

    try:
        sch = safe_schematic(schematic_path)
    except Exception as exc:
        return {"error": f"Failed to open schematic: {exc}"}

    units = _collect_units(sch)
    if not units:
        return {
            "error": "Schematic contains no placed symbols to plan",
            "reason": "empty_schematic",
        }

    usable_area, title_block = _usable_area_for(schematic_path)
    if usable_area["max_x"] <= usable_area["min_x"] or usable_area["max_y"] <= usable_area["min_y"]:
        return {
            "error": "Usable page area is empty (page margins and title block leave no room)",
            "reason": "does_not_fit",
            "violations": [
                {
                    "type": "usable_area_empty",
                    "message": "page margins and title block leave no usable placement area",
                }
            ],
            "groups": [],
            "moves": [],
        }

    core = _plan_page_core(units, drawing, usable_area, title_block, group_order, clearance)
    effective_order = core["effective_group_order"]
    warnings = core["warnings"]
    if not core["ok"]:
        return {
            "error": "Schematic placement plan violates page constraints; no plan created.",
            "reason": "does_not_fit",
            "violations": core["violations"],
            "groups": [],
            "moves": [],
            "ungrouped": core["ungrouped"],
            "warnings": warnings,
            "parameters": {
                "group_order": list(group_order) if group_order is not None else None,
                "effective_group_order": effective_order,
                "min_clearance_mm": clearance,
                "grid_mm": GRID_MM,
                "usable_area": usable_area,
                "title_block": title_block,
                "fingerprint": fingerprint_before,
            },
        }

    groups_payload = core["groups"]
    moves = core["moves"]
    targets = core["targets"]
    metrics = core["metrics"]
    ungrouped_payload = core["ungrouped"]
    canonical_row_anchors = core["row_anchors"]
    canonical_col_anchors = core["col_anchors"]
    fingerprint_after = _fingerprint_file(schematic_path)
    if fingerprint_after != fingerprint_before:
        return {
            "error": "Schematic changed while the placement plan was being read; retry.",
            "reason": "conflict",
        }

    params_for_id = {
        "fingerprint": fingerprint_before,
        "path": os.path.realpath(os.path.abspath(schematic_path)),
        "group_order": list(group_order) if group_order is not None else None,
        "min_clearance_mm": clearance,
    }
    digest = hashlib.sha256(
        json.dumps(params_for_id, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:24]
    plan_id = f"schplan-{digest}"

    created_at = _plan_now()
    record = _SchematicPlacementPlan(
        plan_id=plan_id,
        schematic_path=os.path.realpath(os.path.abspath(schematic_path)),
        fingerprint=fingerprint_before,
        created_at=created_at,
        parameters={
            "group_order": list(group_order) if group_order is not None else None,
            "effective_group_order": effective_order,
            "min_clearance_mm": clearance,
            "grid_mm": GRID_MM,
            "usable_area": usable_area,
            "title_block": title_block,
            "fingerprint": fingerprint_before,
        },
        targets=targets,
        usable_area=usable_area,
        title_block=title_block,
        min_clearance_mm=clearance,
        row_anchors=canonical_row_anchors,
        col_anchors=canonical_col_anchors,
    )
    with _SCHEMATIC_PLANS_LOCK:
        _SCHEMATIC_PLANS[plan_id] = record
        _prune_schematic_plans(created_at)

    root_page = model.pages[0]
    raw_predicted = core.get("predicted_review") or _empty_predicted_review()
    predicted_review = _decorate_predicted_review(
        raw_predicted, root_page.sheet_path, root_page.sheet_file
    )
    return {
        "success": True,
        "plan_id": plan_id,
        "schematic_path": record.schematic_path,
        "fingerprint": fingerprint_before,
        "parameters": record.parameters,
        "groups": groups_payload,
        "moves": moves,
        "metrics": metrics,
        "predicted_review": predicted_review,
        "predicted_review_clean": predicted_review["clean"],
        "violations": [],
        "ungrouped": ungrouped_payload,
        "warnings": warnings,
    }


def _finite_rotation(rotation: float) -> int | float:
    if abs(float(rotation) - round(float(rotation))) < 1e-9:
        return int(round(float(rotation)))
    return _round4(rotation)


def _planned_pin_baseline(unit: _SymUnit, x: float, y: float, rotation: int) -> tuple[float, float]:
    """Geometry-derived baseline (mean pin position, or body center without pins)."""
    pins = _pin_positions_at(unit, x, y, rotation)
    if pins:
        return (
            sum(px for _number, _name, px, _py in pins) / len(pins),
            sum(py for _number, _name, _px, py in pins) / len(pins),
        )
    box = _world_bbox_at(unit, x, y, rotation)
    return ((box.min_x + box.max_x) / 2.0, (box.min_y + box.max_y) / 2.0)


def _alignment_review_identity(unit: Any) -> tuple[str, str | None, str | None]:
    """Map planner/review units to the public review alignment identity.

    Review sheet symbols use ``#SHEET_<uuid>`` refs, their resolved
    ``placement_group`` (or ungrouped) and ``kind="sheet_symbol"``; planner
    sheet units use the internal ``SHEET:<uuid>`` key and an implicit
    ``"sheets"`` layout group.  Normalizing here keeps plan predictions and
    actual review output identical without changing public plan moves.
    """
    if getattr(unit, "is_sheet", False):
        uuid = getattr(unit, "sheet_uuid", None)
        group = getattr(unit, "sheet_group", getattr(unit, "group", None))
        return f"#SHEET_{uuid}", group, "sheet_symbol"
    extra = getattr(unit, "extra", None)
    if isinstance(extra, dict) and extra.get("is_sheet_symbol"):
        return unit.ref, unit.group, "sheet_symbol"
    return unit.ref, unit.group, None


def _alignment_baseline(unit: _SymUnit, x: float, y: float, rotation: int) -> tuple[float, float]:
    """Placement alignment baseline shared by plan prediction and review.

    Both the planner and the placement review align symbols by their
    placement origin (the 1.27 mm row/column grid anchor).  Mixed-shape
    symbols have different intrinsic pin-mean or body-center offsets from
    their origin (connectors of different pin counts, ICs vs power/mounting
    symbols); those shape offsets are not placement misalignment.  A genuinely
    misaligned row/column still shows up as a deviation of the placement
    origin beyond ``ALIGNMENT_TOLERANCE_MM``.  ``_planned_pin_baseline``
    remains the geometry helper for same-kind alignment and diagnostics.
    """
    return (float(x), float(y))


def _alignment_review_geometry(
    units: list[Any],
    bboxes: dict[tuple[str, int], BBox],
    *,
    positions: dict[tuple[str, int], tuple[float, float, int]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], float]:
    """Row/column origin-baseline deviations within each placement_group.

    Units whose world bboxes overlap along an axis belong to the same candidate
    row/column; their placement-origin baselines are compared to the median.
    Shared by the read-only placement review and the planner's predicted review
    report so both use one alignment convention and grouping rule.
    """
    identities = {unit.key: _alignment_review_identity(unit) for unit in units}
    buckets: dict[str, list[Any]] = {}
    for unit in units:
        _ref, group, _kind = identities[unit.key]
        buckets.setdefault(group or "__ungrouped__", []).append(unit)

    deviations: list[dict[str, Any]] = []
    baselines: list[dict[str, Any]] = []
    max_dev = 0.0

    def _components(members: list[Any], axis: str) -> list[list[Any]]:
        n = len(members)
        parent = list(range(n))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(i: int, j: int) -> None:
            ri, rj = find(i), find(j)
            if ri != rj:
                parent[rj] = ri

        for i in range(n):
            bi = bboxes[members[i].key]
            for j in range(i + 1, n):
                bj = bboxes[members[j].key]
                if axis == "row":
                    overlap = min(bi.max_y, bj.max_y) - max(bi.min_y, bj.min_y)
                else:
                    overlap = min(bi.max_x, bj.max_x) - max(bi.min_x, bj.min_x)
                if overlap > 1e-6:
                    union(i, j)
        comps: dict[int, list[Any]] = {}
        for i in range(n):
            comps.setdefault(find(i), []).append(members[i])
        return [comps[k] for k in sorted(comps)]

    for group in sorted(buckets):
        members = sorted(buckets[group], key=lambda u: u.key)
        for axis in ("row", "col"):
            for comp in _components(members, axis):
                if len(comp) < 2:
                    continue
                values: list[tuple[Any, float, float, float]] = []
                for unit in comp:
                    if positions is not None and unit.key in positions:
                        ux, uy, urot = positions[unit.key]
                    else:
                        ux, uy, urot = unit.x, unit.y, unit.rot_int
                    bx, by = _alignment_baseline(unit, ux, uy, urot)
                    values.append((unit, ux, uy, by if axis == "row" else bx))
                ordered_vals = sorted(v for _unit, _ux, _uy, v in values)
                reference = ordered_vals[len(ordered_vals) // 2]
                ordered_items = sorted(
                    values,
                    key=lambda item: (identities[item[0].key][0], item[0].unit),
                )
                baseline_kind = identities[ordered_items[0][0].key][2]
                baseline_entry: dict[str, Any] = {
                    "axis": axis,
                    "group": group,
                    "coordinate_mm": _round4(reference),
                    "refs": [identities[u.key][0] for u, _ux, _uy, _v in ordered_items],
                }
                if baseline_kind is not None:
                    baseline_entry["kind"] = baseline_kind
                baselines.append(baseline_entry)
                for unit, ux, uy, value in ordered_items:
                    ref, _unit_group, kind = identities[unit.key]
                    deviation = abs(value - reference)
                    if deviation > ALIGNMENT_TOLERANCE_MM:
                        max_dev = max(max_dev, deviation)
                        entry: dict[str, Any] = {
                            "rule": "alignment_violation",
                            "type": "alignment_violation",
                            "group": group,
                            "axis": "row" if axis == "row" else "column",
                            "ref": ref,
                            "unit": unit.unit,
                            "baseline_mm": _round4(value),
                            "reference_mm": _round4(reference),
                            "deviation_mm": _round4(deviation),
                            "x_mm": _round4(ux),
                            "y_mm": _round4(uy),
                            "message": (
                                f"{ref} unit {unit.unit} breaks {group} "
                                f"{'row' if axis == 'row' else 'column'} baseline by "
                                f"{deviation:.4f} mm"
                            ),
                        }
                        if kind is not None:
                            entry["kind"] = kind
                        deviations.append(entry)
    return deviations, baselines, _round4(max_dev)


def _predicted_alignment_review(
    units: list[_SymUnit],
    bboxes: dict[tuple[str, int], BBox],
    positions: dict[tuple[str, int], tuple[float, float, int]],
) -> dict[str, Any]:
    """Predict ``schematic_review_placement`` alignment for planned geometry.

    Ordinary symbols and sheet symbols are grouped separately, matching review;
    shared normalization maps planner sheet units onto review's public
    ``#SHEET_<uuid>``/resolved-group/``kind`` identifiers.
    """
    symbol_units = [unit for unit in units if not unit.is_sheet]
    sheet_units = [unit for unit in units if unit.is_sheet]
    symbol_devs, symbol_baselines, symbol_max = _alignment_review_geometry(
        symbol_units, bboxes, positions=positions
    )
    sheet_devs, sheet_baselines, sheet_max = _alignment_review_geometry(
        sheet_units, bboxes, positions=positions
    )
    deviations = symbol_devs + sheet_devs
    baselines = symbol_baselines + sheet_baselines
    return {
        "clean": not deviations,
        "alignment_violations": len(deviations),
        "alignment_deviations": deviations,
        "alignment_baselines": baselines,
        "alignment_max_deviation_mm": max(symbol_max, sheet_max),
    }


def _alignment_violations(
    moves: list[dict[str, Any]],
    *,
    units_by_key: dict[tuple[str, int], _SymUnit] | None = None,
    row_anchors: dict[tuple[str, int], float] | None = None,
    col_anchors: dict[tuple[str, int], float] | None = None,
) -> int:
    """Count moves whose anchor or origin baseline breaks row/column alignment.

    Row/column anchors come from the independent layout anchors (when supplied)
    rather than from regrouping the same move values.  Geometry baselines use
    the shared placement-origin convention, so mixed-shape pin/body offsets do
    not masquerade as misalignment; a perturbed origin still counts.
    """
    violations = 0
    if row_anchors:
        for move in moves:
            anchor = row_anchors.get((move["group"], move["row"]))
            if anchor is not None and abs(move["to"]["y_mm"] - anchor) > ALIGNMENT_TOLERANCE_MM:
                violations += 1
    else:
        by_group_row: dict[tuple[str, int], list[float]] = {}
        for move in moves:
            by_group_row.setdefault((move["group"], move["row"]), []).append(move["to"]["y_mm"])
        for values in by_group_row.values():
            reference = values[0]
            violations += sum(
                1 for value in values if abs(value - reference) > ALIGNMENT_TOLERANCE_MM
            )

    if col_anchors:
        for move in moves:
            anchor = col_anchors.get((move["group"], move["col"]))
            if anchor is not None and abs(move["to"]["x_mm"] - anchor) > ALIGNMENT_TOLERANCE_MM:
                violations += 1
    else:
        by_group_col: dict[tuple[str, int], list[float]] = {}
        for move in moves:
            by_group_col.setdefault((move["group"], move["col"]), []).append(move["to"]["x_mm"])
        for values in by_group_col.values():
            reference = values[0]
            violations += sum(
                1 for value in values if abs(value - reference) > ALIGNMENT_TOLERANCE_MM
            )

    if units_by_key:
        row_baselines: dict[tuple[str, int], list[float]] = {}
        col_baselines: dict[tuple[str, int], list[float]] = {}
        for move in moves:
            if "key" in move:
                unit = units_by_key.get((str(move["key"]), 1))
            else:
                unit = units_by_key.get((move["ref"], move["unit"]))
            if unit is None:
                continue
            to = move["to"]
            baseline_x, baseline_y = _alignment_baseline(
                unit, float(to["x_mm"]), float(to["y_mm"]), int(to["rotation_deg"])
            )
            row_baselines.setdefault((move["group"], move["row"]), []).append(baseline_y)
            col_baselines.setdefault((move["group"], move["col"]), []).append(baseline_x)
        for values in row_baselines.values():
            if len(values) < 2:
                continue
            reference = sorted(values)[len(values) // 2]
            violations += sum(
                1 for value in values if abs(value - reference) > ALIGNMENT_TOLERANCE_MM
            )
        for values in col_baselines.values():
            if len(values) < 2:
                continue
            reference = sorted(values)[len(values) // 2]
            violations += sum(
                1 for value in values if abs(value - reference) > ALIGNMENT_TOLERANCE_MM
            )
    return violations


# ---------------------------------------------------------------------------
# Apply helpers
# ---------------------------------------------------------------------------


def _validate_override_value(
    key: str, ref_label: str, value: Any
) -> tuple[float | None, str | None]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"override {key} for {ref_label!r} must be a finite number, got {value!r}"
    try:
        numeric = float(value)
    except (OverflowError, TypeError, ValueError):
        return None, f"override {key} for {ref_label!r} must be a finite number, got {value!r}"
    if not math.isfinite(numeric):
        return None, f"override {key} for {ref_label!r} must be a finite number, got {value!r}"
    return numeric, None


def _select_movers(
    plan_keys: set[tuple[str, int]],
    refs: list[str] | None,
    units: list[str | int] | None,
) -> tuple[set[tuple[str, int]] | None, str | None]:
    """Return the selected plan keys or an error message."""
    ref_set: set[tuple[str, int]] | None = None
    if refs is not None:
        if not isinstance(refs, list) or not refs:
            return None, "refs must be a non-empty list of reference designators"
        if not all(isinstance(r, str) and r for r in refs):
            return None, "refs must contain non-empty strings"
        if len(set(refs)) != len(refs):
            return None, "refs must not contain duplicate references"
        matched = {key for key in plan_keys if key[0] in set(refs)}
        unknown = sorted(set(refs) - {key[0] for key in plan_keys})
        if unknown:
            return None, (
                "refs must name movable symbols from this plan; unknown or ungrouped: "
                + ", ".join(unknown)
            )
        ref_set = matched

    unit_set: set[tuple[str, int]] | None = None
    if units is not None:
        if not isinstance(units, list) or not units:
            return None, "units must be a non-empty list of unit selectors"
        matched_units: set[tuple[str, int]] = set()
        for entry in units:
            if isinstance(entry, bool):
                return None, "units entries must be 'REF.UNIT' strings or positive integers"
            if isinstance(entry, int):
                if entry < 1:
                    return None, f"unit number must be positive (got {entry})"
                candidates = {key for key in plan_keys if key[1] == entry}
                if not candidates:
                    return None, f"no plan mover has unit {entry}"
                matched_units |= candidates
            elif isinstance(entry, str) and entry:
                if "." not in entry:
                    return None, (
                        f"unit selector {entry!r} must be formatted 'REF.UNIT' (for example 'U1.2')"
                    )
                ref_part, unit_part = entry.rsplit(".", 1)
                if not ref_part or not unit_part.isdigit() or int(unit_part) < 1:
                    return None, f"invalid unit selector {entry!r}; expected 'REF.UNIT'"
                key = (ref_part, int(unit_part))
                if key not in plan_keys:
                    return None, f"unit selector {entry!r} matches no movable unit in this plan"
                matched_units.add(key)
            else:
                return None, (
                    f"units entries must be 'REF.UNIT' strings or positive integers, got {entry!r}"
                )
        if len(matched_units) == 0:
            return None, "units selection matches no movable units in this plan"
        unit_set = matched_units

    if ref_set is None and unit_set is None:
        return set(plan_keys), None
    if ref_set is not None and unit_set is not None:
        selected = ref_set & unit_set
    elif ref_set is not None:
        selected = ref_set
    else:
        selected = unit_set or set()
    if not selected:
        return None, "the requested refs/units selection matches no movable units in this plan"
    return selected, None


def _detect_wired_symbols(
    selected_keys: set[tuple[str, int]],
    units_by_key: dict[tuple[str, int], _SymUnit],
    drawing: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return symbols whose existing pins touch a wire, junction or label."""
    wired: list[dict[str, Any]] = []
    wires = drawing.get("wires", [])
    junctions = drawing.get("junctions", [])
    labels = drawing.get("labels", [])
    tol = WIRE_TOLERANCE_MM

    for key in sorted(selected_keys):
        unit = units_by_key.get(key)
        if unit is None:
            continue
        for pin in unit.current_pins:
            px, py = pin["x"], pin["y"]
            hit: dict[str, Any] | None = None
            for x1, y1, x2, y2 in wires:
                if _point_segment_distance(px, py, x1, y1, x2, y2) <= tol:
                    hit = {
                        "connection": "wire",
                        "wire": {
                            "start": {"x_mm": _round4(x1), "y_mm": _round4(y1)},
                            "end": {"x_mm": _round4(x2), "y_mm": _round4(y2)},
                        },
                    }
                    break
            if hit is None:
                for jx, jy in junctions:
                    if math.hypot(px - jx, py - jy) <= tol:
                        hit = {"connection": "junction"}
                        break
            if hit is None:
                for lx, ly, text, kind in labels:
                    if math.hypot(px - lx, py - ly) <= tol:
                        hit = {
                            "connection": "label",
                            "label_type": kind,
                            "label_text": text,
                        }
                        break
            if hit is not None:
                entry = {
                    "ref": unit.ref,
                    "unit": unit.unit,
                    "pin": pin["number"],
                    "x_mm": _round4(px),
                    "y_mm": _round4(py),
                }
                entry.update(hit)
                wired.append(entry)
    return wired


def _drawing_item_nets(
    units: list[_SymUnit],
    drawing: dict[str, Any],
    pin_to_net: dict[tuple[str, int, str], str],
) -> tuple[_UnionFind, dict[tuple[float, float], set[str]]]:
    """Union-find and current net names for existing drawing geometry."""
    uf, _pin_points, _wire_segments, _label_points, _junction_points = _build_geometry_union_find(
        units, drawing
    )
    root_nets: dict[tuple[float, float], set[str]] = {}
    for unit in units:
        for pin in unit.current_pins:
            net = pin_to_net.get((unit.ref, unit.unit, pin["number"]), "")
            if net:
                root_nets.setdefault(uf.find(_pt(pin["x"], pin["y"])), set()).add(net)
    for x, y, text, _kind in drawing.get("labels", []):
        if text:
            root_nets.setdefault(uf.find(_pt(x, y)), set()).add(text)
    return uf, root_nets


def _is_own_no_connect(
    key: tuple[str, int],
    number: str,
    no_connect: tuple[float, float],
    current_pins: list[tuple[tuple[str, int], str, float, float]],
    final_pins: list[tuple[tuple[str, int], str, float, float]],
    tol: float,
) -> bool:
    """Return True when *no_connect* is the checked pin's intentional flag.

    A KiCad ``no_connect`` flag stores only a coordinate, so ownership is
    inferred geometrically.  The flag is treated as intentional for the
    checked pin only when that pin's current endpoint already coincided with
    it and the checked pin is the sole pin endpoint at that coordinate in the
    evaluated (final) layout; the caller separately requires the evaluated
    pin endpoint to coincide with the flag.  Review evaluates current
    positions as final positions, so a flag on its own pin is exempt unless
    another pin shares the point; placement plans require the destination pin
    to remain on its own current flag, so a different pin (or a flag placed at
    a mover's new destination) still reports ``pin_no_connect_collision``.
    """
    nx, ny = no_connect
    own_current = any(
        pin_key == key and pin_num == number and math.hypot(cx - nx, cy - ny) <= tol
        for pin_key, pin_num, cx, cy in current_pins
    )
    if not own_current:
        return False
    coincident = [
        (pin_key, pin_num)
        for pin_key, pin_num, fx, fy in final_pins
        if math.hypot(fx - nx, fy - ny) <= tol
    ]
    return coincident == [(key, number)]


def _destination_pin_collisions(
    units_by_key: dict[tuple[str, int], _SymUnit],
    final_positions: dict[tuple[str, int], tuple[float, float, int]],
    selected_keys: set[tuple[str, int]],
    drawing: dict[str, Any] | None,
    pin_to_net: dict[tuple[str, int, str], str] | None,
) -> list[dict[str, Any]]:
    """Return structured violations for selected pins landing on static wiring.

    The check uses the final placement of each selected pin and the existing
    (unmoved) wires, junctions, labels and no-connect flags.  Tolerance is the
    shared 0.01 mm wire tolerance.  Every hit at the pin point is collected:
    same-net hits are allowed only when all wire/junction/label hits resolve
    to the pin's own net and no foreign or unresolved hit exists.  A
    no-connect flag on the checked pin's own endpoint (``_is_own_no_connect``)
    is an intentional pin no-connect and is exempt; a flag colliding with a
    different pin, a flag added at a mover's destination, or a flag on a point
    shared by multiple pins still reports ``pin_no_connect_collision``.
    """
    if not drawing or not selected_keys:
        return []
    wires = drawing.get("wires", [])
    junctions = drawing.get("junctions", [])
    labels = drawing.get("labels", [])
    no_connects = drawing.get("no_connects", [])
    if not (wires or junctions or labels or no_connects):
        return []

    nets_map = pin_to_net or {}
    uf, root_nets = _drawing_item_nets(list(units_by_key.values()), drawing, nets_map)
    tol = WIRE_TOLERANCE_MM
    current_pins: list[tuple[tuple[str, int], str, float, float]] = []
    final_pins: list[tuple[tuple[str, int], str, float, float]] = []
    for unit_key, unit in units_by_key.items():
        for pin_num, _pin_name, cx, cy in _pin_positions_at(unit, unit.x, unit.y, unit.rot_int):
            current_pins.append((unit_key, pin_num, cx, cy))
        final = final_positions.get(unit_key, (unit.x, unit.y, unit.rot_int))
        for pin_num, _pin_name, fx, fy in _pin_positions_at(
            unit, float(final[0]), float(final[1]), int(final[2])
        ):
            final_pins.append((unit_key, pin_num, fx, fy))
    violations: list[dict[str, Any]] = []
    for key in sorted(selected_keys):
        unit = units_by_key.get(key)
        if unit is None:
            continue
        final = final_positions.get(key, (unit.x, unit.y, unit.rot_int))
        for number, _name, px, py in _pin_positions_at(
            unit, float(final[0]), float(final[1]), int(final[2])
        ):
            pin_net = nets_map.get((unit.ref, unit.unit, number), "")
            hits: list[dict[str, Any]] = []
            for x1, y1, x2, y2 in wires:
                if _point_segment_distance(px, py, x1, y1, x2, y2) <= tol:
                    nets = sorted(root_nets.get(uf.find(_pt(x1, y1)), set()))
                    hits.append(
                        {
                            "type": "pin_wire_collision",
                            "connection": "wire",
                            "net": nets[0] if nets else None,
                            "nets": nets,
                            "wire": {
                                "start": {"x_mm": _round4(x1), "y_mm": _round4(y1)},
                                "end": {"x_mm": _round4(x2), "y_mm": _round4(y2)},
                            },
                        }
                    )
            for jx, jy in junctions:
                if math.hypot(px - jx, py - jy) <= tol:
                    nets = sorted(root_nets.get(uf.find(_pt(jx, jy)), set()))
                    hits.append(
                        {
                            "type": "pin_wire_collision",
                            "connection": "junction",
                            "net": nets[0] if nets else None,
                            "nets": nets,
                            "junction": {"x_mm": _round4(jx), "y_mm": _round4(jy)},
                        }
                    )
            for lx, ly, text, kind in labels:
                if math.hypot(px - lx, py - ly) <= tol:
                    nets = sorted(root_nets.get(uf.find(_pt(lx, ly)), set()))
                    if text and text not in nets:
                        nets = sorted(set(nets) | {text})
                    hits.append(
                        {
                            "type": "pin_label_collision",
                            "connection": "label",
                            "net": text or (nets[0] if nets else None),
                            "nets": nets,
                            "label": {"text": text, "label_type": kind},
                        }
                    )
            for nx, ny in no_connects:
                if math.hypot(px - nx, py - ny) <= tol:
                    nc_hit: dict[str, Any] = {
                        "type": "pin_no_connect_collision",
                        "connection": "no_connect",
                        "net": None,
                        "nets": [],
                        "no_connect": {"x_mm": _round4(nx), "y_mm": _round4(ny)},
                    }
                    if _is_own_no_connect(key, number, (nx, ny), current_pins, final_pins, tol):
                        nc_hit["_own_no_connect"] = True
                    hits.append(nc_hit)
            for hit in hits:
                if hit.pop("_own_no_connect", False):
                    # Intentional no-connect flag on its own pin.
                    continue
                found_nets = hit.get("nets") or []
                if (
                    hit["type"] != "pin_no_connect_collision"
                    and pin_net
                    and found_nets
                    and all(net == pin_net for net in found_nets)
                ):
                    # This individual wire/junction/label already carries the
                    # pin's own net; keep checking every other hit at the point.
                    continue
                hit.update(
                    {
                        "ref": unit.ref,
                        "unit": unit.unit,
                        "pin": number,
                        "x_mm": _round4(px),
                        "y_mm": _round4(py),
                        "pin_net": pin_net or None,
                        "tolerance_mm": tol,
                        "message": (
                            f"destination pin {unit.ref}.{unit.unit}.{number} at "
                            f"({_round4(px)}, {_round4(py)}) collides with existing "
                            f"{hit['connection']}"
                        ),
                    }
                )
                violations.append(hit)
    return violations


def _layout_violations(
    units: list[_SymUnit],
    final_positions: dict[tuple[str, int], tuple[float, float, int]],
    usable_area: dict[str, float],
    title_block: dict[str, float],
    *,
    selected_keys: set[tuple[str, int]] | None = None,
    drawing: dict[str, Any] | None = None,
    pin_to_net: dict[tuple[str, int, str], str] | None = None,
) -> list[dict[str, Any]]:
    """Validate page bounds, title block, pairwise overlaps and wiring collisions."""
    violations: list[dict[str, Any]] = []
    title_bb = BBox(
        title_block["min_x"],
        title_block["min_y"],
        title_block["max_x"],
        title_block["max_y"],
    )
    bboxes: dict[tuple[str, int], BBox] = {}
    for unit in sorted(units, key=lambda u: u.key):
        x, y, rot = final_positions.get(unit.key, (unit.x, unit.y, unit.rot_int))
        bb = _world_bbox_at(unit, x, y, rot)
        bboxes[unit.key] = bb
        out_of_page = (
            bb.min_x < usable_area["min_x"] - 1e-6
            or bb.max_x > usable_area["max_x"] + 1e-6
            or bb.min_y < usable_area["min_y"] - 1e-6
            or bb.max_y > usable_area["max_y"] + 1e-6
        )
        if out_of_page:
            violations.append(
                {
                    "type": "out_of_page",
                    "ref": unit.ref,
                    "unit": unit.unit,
                    "message": (
                        f"symbol {unit.ref} unit {unit.unit} bbox {bb.to_dict()} leaves "
                        f"usable area {usable_area}"
                    ),
                }
            )
        if bboxes_overlap(bb, title_bb):
            violations.append(
                {
                    "type": "title_block_intrusion",
                    "ref": unit.ref,
                    "unit": unit.unit,
                    "message": (
                        f"symbol {unit.ref} unit {unit.unit} bbox overlaps the title block"
                    ),
                }
            )

    keys = sorted(bboxes)
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            ka, kb = keys[i], keys[j]
            if not bboxes_overlap(bboxes[ka], bboxes[kb]):
                continue
            if ka[0] == kb[0]:
                violations.append(
                    {
                        "type": "multi_unit_overlap",
                        "ref": ka[0],
                        "units": [ka[1], kb[1]],
                        "message": (f"units {ka[1]} and {kb[1]} of {ka[0]} overlap"),
                    }
                )
            else:
                violations.append(
                    {
                        "type": "symbol_overlap",
                        "refs": [ka[0], kb[0]],
                        "units": [ka[1], kb[1]],
                        "message": (f"symbol bboxes overlap: {ka[0]}.{ka[1]} and {kb[0]}.{kb[1]}"),
                    }
                )
    if selected_keys:
        units_by_key = {unit.key: unit for unit in units}
        violations.extend(
            _destination_pin_collisions(
                units_by_key,
                final_positions,
                selected_keys,
                drawing,
                pin_to_net,
            )
        )
    return violations


def _apply_final_metrics(
    units: list[_SymUnit],
    selected_keys: set[tuple[str, int]],
    final_state: dict[tuple[str, int], tuple[float, float, int]],
    plan: _SchematicPlacementPlan,
    applied_moves: list[dict[str, Any]],
    pin_to_net: dict[tuple[str, int, str], str],
) -> dict[str, Any]:
    """Compute final metrics over the merged layout and applied moves."""
    units_by_key = {u.key: u for u in units}
    placements = {key: (state[0], state[1]) for key, state in final_state.items()}
    rotations = {key: state[2] for key, state in final_state.items()}
    crossings, wirelength = _score_placements(units_by_key, placements, rotations, pin_to_net)

    # Alignment violations only apply to the applied movers; unselected plan
    # movers keep their current positions and are not part of this plan's rows.
    alignment_violations = _alignment_violations(
        applied_moves,
        units_by_key=units_by_key,
        row_anchors=plan.row_anchors,
        col_anchors=plan.col_anchors,
    )

    orientation_inconsistency = 0
    for key in sorted(selected_keys):
        target = plan.targets[key]
        actual_rot = final_state[key][2]
        unit = units_by_key.get(key)
        if unit is None:
            continue
        expected_rot = _expected_rotation_for_role(unit, target["role"])
        if actual_rot % 360 != expected_rot:
            orientation_inconsistency += 1

    total_area = 0.0
    for unit in units:
        x, y, rot = final_state[unit.key]
        bb = _world_bbox_at(unit, x, y, rot)
        total_area += bb.width * bb.height
    usable = plan.usable_area
    usable_area_mm2 = (usable["max_x"] - usable["min_x"]) * (usable["max_y"] - usable["min_y"])
    fill_ratio = (total_area / usable_area_mm2) if usable_area_mm2 > 0 else 0.0
    blank_ratio = max(0.0, 1.0 - fill_ratio)

    return {
        "alignment_violations": alignment_violations,
        "orientation_inconsistency_count": orientation_inconsistency,
        "estimated_crossings": crossings,
        "estimated_wirelength_mm": wirelength,
        "fill_ratio": round(fill_ratio, 6),
        "blank_ratio": round(blank_ratio, 6),
        "total_symbol_area_mm2": round(total_area, 2),
        "usable_area_mm2": round(usable_area_mm2, 2),
        "applied_count": len(applied_moves),
    }


def _detect_wired_sheet_blocks(
    sheet_units: list[_SymUnit], drawing: dict[str, Any]
) -> list[dict[str, Any]]:
    """Return sheet-block pins at their current position touching existing wiring."""
    wires = drawing.get("wires", [])
    junctions = drawing.get("junctions", [])
    labels = drawing.get("labels", [])
    no_connects = drawing.get("no_connects", [])
    tol = WIRE_TOLERANCE_MM
    wired: list[dict[str, Any]] = []
    for unit in sorted(sheet_units, key=lambda u: u.key):
        for pin in unit.current_pins:
            px, py = float(pin["x"]), float(pin["y"])
            hit: dict[str, Any] | None = None
            for x1, y1, x2, y2 in wires:
                if _point_segment_distance(px, py, x1, y1, x2, y2) <= tol:
                    hit = {
                        "connection": "wire",
                        "wire": {
                            "start": {"x_mm": _round4(x1), "y_mm": _round4(y1)},
                            "end": {"x_mm": _round4(x2), "y_mm": _round4(y2)},
                        },
                    }
                    break
            if hit is None:
                for jx, jy in junctions:
                    if math.hypot(px - jx, py - jy) <= tol:
                        hit = {"connection": "junction"}
                        break
            if hit is None:
                for lx, ly, text, kind in labels:
                    if math.hypot(px - lx, py - ly) <= tol:
                        hit = {
                            "connection": "label",
                            "label_type": kind,
                            "label_text": text,
                        }
                        break
            if hit is None:
                for nx, ny in no_connects:
                    if math.hypot(px - nx, py - ny) <= tol:
                        hit = {"connection": "no_connect"}
                        break
            if hit is not None:
                entry = {
                    "key": unit.ref,
                    "kind": "sheet_symbol",
                    "sheet_uuid": unit.sheet_uuid,
                    "pin": pin["number"],
                    "x_mm": _round4(px),
                    "y_mm": _round4(py),
                }
                entry.update(hit)
                wired.append(entry)
    return wired


def _raw_uuid_node(node: Any) -> str | None:
    if not isinstance(node, list):
        return None
    for item in node[1:]:
        if (
            isinstance(item, list)
            and len(item) > 1
            and getattr(item[0], "value", lambda: "")() == "uuid"
            and isinstance(item[1], str)
        ):
            return item[1]
    return None


def _raw_at_node(node: Any) -> list[Any] | None:
    if not isinstance(node, list):
        return None
    for item in node[1:]:
        if (
            isinstance(item, list)
            and len(item) > 2
            and getattr(item[0], "value", lambda: "")() == "at"
        ):
            return item
    return None


def _sheet_raw_nodes(sch: Any) -> dict[str, list[Any]]:
    nodes: dict[str, list[Any]] = {}
    try:
        raw_sheets = sch.sheet
    except AttributeError:
        raw_sheets = None
    # skip exposes a lone sheet as a single ``SheetWrapper`` and multiple
    # sheets as a list; normalize both (and None) into a list of wrappers.
    for wrapper in _normalize_collection(raw_sheets):
        pv = getattr(wrapper, "_pv", None)
        tree = getattr(pv, "_tree", None)
        uid = _raw_uuid_node(tree)
        if uid is not None and isinstance(tree, list):
            nodes[uid] = tree
    return nodes


def _restore_bytes_atomic(path: str, data: bytes) -> None:
    def _writer(tmp_path: str) -> None:
        with open(tmp_path, "wb") as fh:
            fh.write(data)

    atomic_write_with(path, _writer)


def _multipage_stale(record: Any, message: str) -> dict[str, Any]:
    return {"error": message, "reason": "stale_plan"}


def _check_record_fingerprints(record: Any) -> dict[str, Any] | None:
    for page in record.pages:
        if not os.path.isfile(page.abs_path):
            return _multipage_stale(
                record,
                f"Planned sheet file {page.sheet_file!r} no longer exists; nothing written.",
            )
        try:
            digest = _fingerprint_file(page.abs_path)
        except OSError as exc:
            return _multipage_stale(record, f"Failed to read {page.abs_path!r}: {exc}")
        if digest != page.fingerprint:
            return _multipage_stale(
                record,
                (
                    f"Sheet {page.sheet_file!r} (sheet_path {page.sheet_path!r}) changed "
                    "since the placement plan was created; nothing written. Create a new plan."
                ),
            )
    current_project = find_project_file(record.root_path) if record.root_path else None
    if current_project != record.project_file:
        return _multipage_stale(
            record,
            "The project file association changed since the placement plan was created; "
            "nothing written. Create a new plan.",
        )
    if record.project_file is not None:
        try:
            project_fp = _fingerprint_file(record.project_file)
        except OSError as exc:
            return _multipage_stale(record, f"Failed to read project file: {exc}")
        if project_fp != record.project_fingerprint:
            return _multipage_stale(
                record,
                "The project file changed since the placement plan was created; "
                "nothing written. Create a new plan.",
            )
    return None


def _normalize_sheet_uuid(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    text = value[6:] if value.startswith("SHEET:") else value
    return text or None


def _aggregate_applied_metrics(page_metrics: list[dict[str, Any]]) -> dict[str, Any]:
    totals: dict[str, Any] = {
        "alignment_violations": 0,
        "orientation_inconsistency_count": 0,
        "estimated_crossings": 0,
        "estimated_wirelength_mm": 0.0,
        "total_symbol_area_mm2": 0.0,
        "usable_area_mm2": 0.0,
        "applied_count": 0,
    }
    per_page: dict[str, dict[str, Any]] = {}
    for entry in page_metrics:
        metrics = entry["metrics"]
        per_page[entry["sheet_path"]] = metrics
        for key in (
            "alignment_violations",
            "orientation_inconsistency_count",
            "estimated_crossings",
            "estimated_wirelength_mm",
            "total_symbol_area_mm2",
            "usable_area_mm2",
            "applied_count",
        ):
            totals[key] += metrics.get(key, 0)
    total_area = totals["total_symbol_area_mm2"]
    usable_area = totals["usable_area_mm2"]
    fill_ratio = (total_area / usable_area) if usable_area > 0 else 0.0
    totals["fill_ratio"] = round(fill_ratio, 6)
    totals["blank_ratio"] = round(max(0.0, 1.0 - fill_ratio), 6)
    totals["estimated_wirelength_mm"] = round(totals["estimated_wirelength_mm"], 3)
    totals["total_symbol_area_mm2"] = round(total_area, 2)
    totals["usable_area_mm2"] = round(usable_area, 2)
    totals["per_page"] = per_page
    return totals


def _apply_plan_multipage_locked(
    plan_id: str,
    record: Any,
    refs: list[str] | None,
    units_arg: list[str | int] | None,
    overrides: dict[str, dict[str, Any]] | None,
    sheet_paths_arg: list[str] | None,
    sheet_blocks_arg: list[str] | None,
) -> dict[str, Any]:
    def invalid(message: str) -> dict[str, Any]:
        return {"error": message, "reason": "invalid_argument"}

    stale = _check_record_fingerprints(record)
    if stale is not None:
        return stale

    # --- page filter -------------------------------------------------------
    known_paths = [page.sheet_path for page in record.pages]
    if sheet_paths_arg is not None:
        if (
            not isinstance(sheet_paths_arg, list)
            or not sheet_paths_arg
            or not all(isinstance(p, str) and p for p in sheet_paths_arg)
        ):
            return invalid("sheet_paths must be a non-empty list of planned sheet_path strings")
        if len(set(sheet_paths_arg)) != len(sheet_paths_arg):
            return invalid("sheet_paths must not contain duplicate entries")
        unknown = sorted(set(sheet_paths_arg) - set(known_paths))
        if unknown:
            return invalid(f"Unknown sheet_path(s): {', '.join(unknown)}")
        affected_paths = set(sheet_paths_arg)
        affected_pages = [p for p in record.pages if p.sheet_path in affected_paths]
    else:
        affected_pages = list(record.pages)

    # --- gather target tables ---------------------------------------------
    symbol_targets: dict[tuple[str, str, int], dict[str, Any]] = {}
    sheet_targets: dict[tuple[str, str], dict[str, Any]] = {}
    for page in affected_pages:
        for key, target in page.targets.items():
            if key[0] == "symbol":
                symbol_targets[(page.sheet_path, str(key[1]), int(key[2]))] = target
            elif key[0] == "sheet":
                sheet_targets[(page.sheet_path, str(key[1]))] = target

    ref_pages: dict[str, set[str]] = {}
    for sheet_path, ref, _unit in symbol_targets:
        ref_pages.setdefault(ref, set()).add(sheet_path)

    # --- symbol selectors (refs / units) ----------------------------------
    ref_selected: set[tuple[str, str, int]] | None = None
    refs_provided = refs is not None
    if refs_provided:
        if not isinstance(refs, list) or not refs:
            return invalid("refs must be a non-empty list of reference designators")
        if not all(isinstance(r, str) and r for r in refs):
            return invalid("refs must contain non-empty strings")
        if len(set(refs)) != len(refs):
            return invalid("refs must not contain duplicate references")
        matched_ref: set[tuple[str, str, int]] = set()
        unknown_refs: list[str] = []
        ambiguous_refs: list[str] = []
        for ref in refs:
            pages_with_ref = ref_pages.get(ref, set())
            if not pages_with_ref:
                unknown_refs.append(ref)
                continue
            if len(pages_with_ref) > 1:
                ambiguous_refs.append(ref)
                continue
            matched_ref |= {key for key in symbol_targets if key[1] == ref}
        if unknown_refs:
            return invalid(
                "refs must name movable symbols from this plan; unknown or ungrouped: "
                + ", ".join(sorted(unknown_refs))
            )
        if ambiguous_refs:
            return invalid(
                "ambiguous reference designator(s) present on multiple pages; pass "
                "sheet_paths to disambiguate: " + ", ".join(sorted(ambiguous_refs))
            )
        ref_selected = matched_ref

    unit_selected: set[tuple[str, str, int]] | None = None
    units_provided = units_arg is not None
    if units_provided:
        if not isinstance(units_arg, list) or not units_arg:
            return invalid("units must be a non-empty list of unit selectors")
        matched_units: set[tuple[str, str, int]] = set()
        for entry in units_arg:
            if isinstance(entry, bool):
                return invalid("units entries must be 'REF.UNIT' strings or positive integers")
            if isinstance(entry, int):
                if entry < 1:
                    return invalid(f"unit number must be positive (got {entry})")
                candidates = {key for key in symbol_targets if key[2] == entry}
                if not candidates:
                    return invalid(f"no plan mover has unit {entry}")
                matched_units |= candidates
            elif isinstance(entry, str) and entry:
                if "." not in entry:
                    return invalid(
                        f"unit selector {entry!r} must be formatted 'REF.UNIT' (for example 'U1.2')"
                    )
                ref_part, unit_part = entry.rsplit(".", 1)
                if not ref_part or not unit_part.isdigit() or int(unit_part) < 1:
                    return invalid(f"invalid unit selector {entry!r}; expected 'REF.UNIT'")
                matches = {
                    key for key in symbol_targets if key[1] == ref_part and key[2] == int(unit_part)
                }
                if not matches:
                    return invalid(f"unit selector {entry!r} matches no movable unit in this plan")
                if len({key[0] for key in matches}) > 1:
                    return invalid(
                        f"unit selector {entry!r} is ambiguous across pages; pass sheet_paths"
                    )
                matched_units |= matches
            else:
                return invalid(
                    f"units entries must be 'REF.UNIT' strings or positive integers, got {entry!r}"
                )
        if not matched_units:
            return invalid("units selection matches no movable units in this plan")
        unit_selected = matched_units

    sheet_selected: set[tuple[str, str]] | None = None
    sheets_provided = sheet_blocks_arg is not None
    if sheets_provided:
        if not isinstance(sheet_blocks_arg, list) or not sheet_blocks_arg:
            return invalid("sheet_blocks must be a non-empty list of 'SHEET:<uuid>' selectors")
        normalized_uuids: list[str] = []
        for entry in sheet_blocks_arg:
            uuid_value = _normalize_sheet_uuid(entry)
            if uuid_value is None:
                return invalid(
                    "sheet_blocks entries must be non-empty 'SHEET:<uuid>' or uuid strings"
                )
            normalized_uuids.append(uuid_value)
        if len(set(normalized_uuids)) != len(normalized_uuids):
            return invalid("sheet_blocks must not contain duplicate entries")
        matched_sheets: set[tuple[str, str]] = set()
        unknown_sheets: list[str] = []
        for uuid_value in normalized_uuids:
            matches = {key for key in sheet_targets if key[1] == uuid_value}
            if not matches:
                unknown_sheets.append(f"SHEET:{uuid_value}")
                continue
            if len({key[0] for key in matches}) > 1:
                return invalid(
                    f"sheet block SHEET:{uuid_value} is ambiguous across pages; pass sheet_paths"
                )
            matched_sheets |= matches
        if unknown_sheets:
            return invalid(
                "sheet_blocks must name movable sheet symbols from this plan; unknown: "
                + ", ".join(sorted(unknown_sheets))
            )
        sheet_selected = matched_sheets

    any_symbol_filter = refs_provided or units_provided
    if any_symbol_filter:
        if refs_provided and units_provided:
            selected_symbols = (ref_selected or set()) & (unit_selected or set())
        elif refs_provided:
            selected_symbols = set(ref_selected or set())
        else:
            selected_symbols = set(unit_selected or set())
    else:
        selected_symbols = set() if sheets_provided else set(symbol_targets)

    if sheets_provided:
        selected_sheets = set(sheet_selected or set())
    else:
        selected_sheets = set() if any_symbol_filter else set(sheet_targets)

    selected_all = {("symbol",) + key for key in selected_symbols} | {
        ("sheet",) + key for key in selected_sheets
    }
    if not selected_all:
        return invalid("the requested selection matches no movable units/sheet blocks in this plan")

    # --- overrides ---------------------------------------------------------
    override_map: dict[tuple[Any, ...], dict[str, Any]] = {}
    if overrides is not None:
        if not isinstance(overrides, dict):
            return invalid("overrides must be an object keyed by reference or SHEET:<uuid>")
        for label, payload in overrides.items():
            if not isinstance(label, str) or not label:
                return invalid("override keys must be non-empty strings")
            if not isinstance(payload, dict) or not payload:
                return invalid(f"override for {label!r} must be a non-empty object")
            uuid_candidate = _normalize_sheet_uuid(label)
            sheet_matches = (
                {key for key in sheet_targets if key[1] == uuid_candidate}
                if uuid_candidate is not None
                else set()
            )
            if sheet_matches and label.startswith("SHEET:"):
                if len({key[0] for key in sheet_matches}) > 1:
                    return invalid(
                        f"override key {label!r} is ambiguous across pages; pass sheet_paths"
                    )
                selected_sheet_keys = sheet_matches & selected_sheets
                if not selected_sheet_keys:
                    return invalid(
                        f"override key {label!r} targets a sheet block that is not in the "
                        "selected movement subset"
                    )
                allowed_fields = {"x_mm", "y_mm"}
                if "rotation_deg" in payload:
                    return invalid(
                        f"sheet block {label!r} does not support rotation_deg overrides; "
                        "sheet blocks only translate"
                    )
                unknown_fields = sorted(set(payload) - allowed_fields)
                if unknown_fields:
                    return invalid(
                        f"unknown override field(s) for {label!r}: " + ", ".join(unknown_fields)
                    )
                cleaned: dict[str, Any] = {}
                for field_name, raw_value in payload.items():
                    numeric, err = _validate_override_value(field_name, label, raw_value)
                    if err:
                        return invalid(err)
                    cleaned[field_name] = _snap_grid(numeric)
                target_key = ("sheet", next(iter(selected_sheet_keys))[0], uuid_candidate)
                if target_key in override_map:
                    return invalid(f"duplicate override for {label!r}")
                override_map[target_key] = cleaned
                continue

            # Symbol override key: REF or REF.UNIT.
            matches: set[tuple[str, str, int]] = set()
            if "." in label:
                ref_part, unit_part = label.rsplit(".", 1)
                if not ref_part or not unit_part.isdigit() or int(unit_part) < 1:
                    return invalid(
                        f"unknown override key {label!r}; use 'REF', 'REF.UNIT' or 'SHEET:<uuid>'"
                    )
                matches = {
                    key for key in symbol_targets if key[1] == ref_part and key[2] == int(unit_part)
                }
            else:
                matches = {key for key in symbol_targets if key[1] == label and key[2] == 1}
            if not matches:
                return invalid(
                    f"unknown override key {label!r}; use 'REF', 'REF.UNIT' or 'SHEET:<uuid>' "
                    "from the plan"
                )
            if len({key[0] for key in matches}) > 1:
                return invalid(
                    f"override key {label!r} is ambiguous across pages; pass sheet_paths"
                )
            selected_match = matches & selected_symbols
            if not selected_match:
                return invalid(
                    f"override key {label!r} targets a symbol that is not in the selected subset"
                )
            allowed_fields = {"x_mm", "y_mm", "rotation_deg"}
            unknown_fields = sorted(set(payload) - allowed_fields)
            if unknown_fields:
                return invalid(
                    f"unknown override field(s) for {label!r}: " + ", ".join(unknown_fields)
                )
            cleaned = {}
            for field_name, raw_value in payload.items():
                numeric, err = _validate_override_value(field_name, label, raw_value)
                if err:
                    return invalid(err)
                if field_name == "rotation_deg":
                    if numeric not in _VALID_ROTATIONS:
                        return invalid(
                            f"override rotation_deg for {label!r} must be one of "
                            f"0, 90, 180, 270 (got {raw_value!r})"
                        )
                    cleaned[field_name] = int(numeric)
                else:
                    cleaned[field_name] = _snap_grid(numeric)
            sheet_path, ref, unit_no = next(iter(selected_match))
            target_key = ("symbol", sheet_path, ref, unit_no)
            if target_key in override_map:
                return invalid(f"duplicate override for {label!r}")
            override_map[target_key] = cleaned

    # --- validate every affected page in memory ---------------------------
    selected_by_page: dict[str, set[tuple[Any, ...]]] = {}
    for kind, sheet_path, ident, *rest in selected_all:
        selected_by_page.setdefault(sheet_path, set()).add((kind, ident, *rest))
    prepared: list[dict[str, Any]] = []
    for page in record.pages:
        page_selection = selected_by_page.get(page.sheet_path)
        if not page_selection:
            continue
        try:
            raw_fp, _text, raw_tree = _read_raw_schematic(page.abs_path)
            sch = safe_schematic(page.abs_path)
            symbol_units = _collect_units(sch)
        except Exception as exc:
            return invalid(f"Failed to open sheet {page.sheet_file!r}: {exc}")
        sheet_units = _collect_sheet_units(page)
        units = symbol_units + sheet_units
        units_by_key = {unit.key: unit for unit in units}
        symbol_units_by_key = {(u.ref, u.unit): u for u in symbol_units}
        sheet_units_by_uuid = {u.sheet_uuid: u for u in sheet_units if u.sheet_uuid}

        # Missing plan targets are an invalid/stale state.
        for key in page.targets:
            if key[0] == "symbol":
                if (str(key[1]), int(key[2])) not in symbol_units_by_key:
                    return invalid(
                        f"plan references a symbol missing from sheet {page.sheet_file!r}: "
                        f"{key[1]}.{key[2]}"
                    )
            elif key[0] == "sheet":
                if str(key[1]) not in sheet_units_by_uuid:
                    return invalid(
                        f"plan references a sheet symbol missing from sheet "
                        f"{page.sheet_file!r}: SHEET:{key[1]}"
                    )

        final_state: dict[tuple[str, int], tuple[float, float, int]] = {}
        for unit in units:
            final_state[unit.key] = (unit.x, unit.y, unit.rot_int)
        selected_unit_keys: set[tuple[str, int]] = set()
        selected_sheet_units: list[_SymUnit] = []
        selected_symbol_units: list[_SymUnit] = []
        page_override: dict[tuple[str, int], dict[str, Any]] = {}
        for sel in page_selection:
            kind = sel[0]
            if kind == "symbol":
                ref, unit_no = str(sel[1]), int(sel[2])
                unit = symbol_units_by_key[(ref, unit_no)]
                if unit.key not in units_by_key:
                    continue
                target = page.targets[("symbol", ref, unit_no)]
                x = float(target["x_mm"])
                y = float(target["y_mm"])
                rot = int(target["rotation_deg"])
                ov = override_map.get(("symbol", page.sheet_path, ref, unit_no), {})
                x = float(ov.get("x_mm", x))
                y = float(ov.get("y_mm", y))
                rot = int(ov.get("rotation_deg", rot))
                final_state[unit.key] = (x, y, rot)
                selected_unit_keys.add(unit.key)
                selected_symbol_units.append(unit)
                if ov:
                    page_override[unit.key] = ov
            elif kind == "sheet":
                uuid_value = str(sel[1])
                unit = sheet_units_by_uuid[uuid_value]
                target = page.targets[("sheet", uuid_value)]
                x = float(target["x_mm"])
                y = float(target["y_mm"])
                ov = override_map.get(("sheet", page.sheet_path, uuid_value), {})
                x = float(ov.get("x_mm", x))
                y = float(ov.get("y_mm", y))
                final_state[unit.key] = (x, y, unit.rot_int)
                selected_unit_keys.add(unit.key)
                selected_sheet_units.append(unit)
                if ov:
                    page_override[unit.key] = ov

        drawing = _extract_drawing_items(raw_tree)
        wired_sym = _detect_wired_symbols(
            {(u.ref, u.unit) for u in selected_symbol_units}, units_by_key, drawing
        )
        wired_sheet = _detect_wired_sheet_blocks(selected_sheet_units, drawing)
        if wired_sym or wired_sheet:
            combined = wired_sym + wired_sheet
            labels = []
            for entry in combined:
                if "ref" in entry:
                    labels.append(f"{entry['ref']}.{entry['unit']}")
                else:
                    labels.append(str(entry.get("key", "sheet")))
            return {
                "error": (
                    "Refusing to move symbols/sheet blocks with existing wires/junctions/"
                    "labels/no-connects on their pins: "
                    + ", ".join(sorted(set(labels)))
                    + ". Remove or clean up the wiring first, then re-plan."
                ),
                "reason": "wired_symbols",
                "wired_symbols": combined,
            }

        pin_to_net, _net_pins, _power_nets, _ground_nets = _build_connectivity(units, drawing)
        violations = _layout_violations(
            units,
            final_state,
            page.usable_area,
            page.title_block,
            selected_keys=selected_unit_keys,
            drawing=drawing,
            pin_to_net=pin_to_net,
        )
        if violations:
            decorated = _decorate_page_items(violations, page.sheet_path, page.sheet_file)
            return {
                "error": (
                    f"Final layout violates {len(decorated)} hard constraint(s); nothing written."
                ),
                "reason": "legality_failed",
                "violations": decorated,
            }

        original_bytes = Path(page.abs_path).read_bytes()
        bak_path = page.abs_path + ".bak"
        bak_before = Path(bak_path).read_bytes() if os.path.isfile(bak_path) else None
        prepared.append(
            {
                "page": page,
                "sch": sch,
                "raw_tree": raw_tree,
                "raw_fp": raw_fp,
                "units": units,
                "units_by_key": units_by_key,
                "selected_unit_keys": selected_unit_keys,
                "selected_symbol_units": selected_symbol_units,
                "selected_sheet_units": selected_sheet_units,
                "final_state": final_state,
                "page_override": page_override,
                "pin_to_net": pin_to_net,
                "original_bytes": original_bytes,
                "bak_path": bak_path,
                "bak_before": bak_before,
                "applied_moves": [],
            }
        )

    if not prepared:
        return invalid("the requested selection matches no movable units in this plan")

    # --- mutate in-memory trees (no disk write yet) -----------------------
    for prep in prepared:
        page = prep["page"]
        for unit in prep["selected_symbol_units"]:
            key = unit.key
            target = page.targets[("symbol", unit.ref, unit.unit)]
            new_x, new_y, new_rot = prep["final_state"][key]
            old_x, old_y, old_rot_int = unit.x, unit.y, unit.rot_int
            override = prep["page_override"].get(key, {})
            prep["applied_moves"].append(
                {
                    "ref": unit.ref,
                    "unit": unit.unit,
                    "from": {
                        "x_mm": _round4(old_x),
                        "y_mm": _round4(old_y),
                        "rotation_deg": _finite_rotation(unit.rotation),
                    },
                    "to": {
                        "x_mm": _round4(new_x),
                        "y_mm": _round4(new_y),
                        "rotation_deg": int(new_rot),
                    },
                    "group": target["group"],
                    "row": target["row"],
                    "col": target["col"],
                    "role": target["role"],
                    "alignment": target["alignment"],
                    "orientation": target["orientation"],
                    "override_applied": bool(override),
                    "sheet_path": page.sheet_path,
                    "sheet_file": page.sheet_file,
                }
            )
            old_at = list(unit.sym.at.value)
            unit.sym.at.value = _placement_at_value(old_at, new_x, new_y, float(new_rot))
            try:
                lib_raw = unit.lib_raw
                mirror_val = unit.mirror
                unit_no, body_style = _raw_placement_unit_style(unit.sym._pv._tree)
                _reposition_symbol_fields(
                    unit.sym._pv._tree,
                    old_x=old_x,
                    old_y=old_y,
                    old_rot=float(old_rot_int),
                    new_x=new_x,
                    new_y=new_y,
                    new_rot=float(new_rot),
                    lib_sym_raw=lib_raw if lib_raw is not None else [],
                    unit=unit_no,
                    body_style=body_style,
                    mirror=mirror_val,
                    reflow_fields=True,
                )
            except Exception:
                log.debug(
                    "schematic_apply_placement_plan: failed to reposition fields for %s.%s",
                    unit.ref,
                    unit.unit,
                    exc_info=True,
                )
        sheet_nodes = _sheet_raw_nodes(prep["sch"])
        for unit in prep["selected_sheet_units"]:
            key = unit.key
            uuid_value = str(unit.sheet_uuid)
            target = page.targets[("sheet", uuid_value)]
            new_x, new_y, _new_rot = prep["final_state"][key]
            override = prep["page_override"].get(key, {})
            prep["applied_moves"].append(
                {
                    "key": unit.ref,
                    "kind": "sheet_symbol",
                    "sheet_uuid": uuid_value,
                    "sheet_name": unit.sheet_name,
                    "target_sheet_file": unit.target_sheet_file,
                    "from": {
                        "x_mm": _round4(unit.x),
                        "y_mm": _round4(unit.y),
                        "rotation_deg": _finite_rotation(unit.rotation),
                    },
                    "to": {
                        "x_mm": _round4(new_x),
                        "y_mm": _round4(new_y),
                        "rotation_deg": _finite_rotation(unit.rotation),
                    },
                    "group": target["group"],
                    "row": target["row"],
                    "col": target["col"],
                    "role": "sheet_block",
                    "alignment": target["alignment"],
                    "orientation": target["orientation"],
                    "override_applied": bool(override),
                    "sheet_path": page.sheet_path,
                    "sheet_file": page.sheet_file,
                }
            )
            tree = sheet_nodes.get(uuid_value)
            if tree is None:
                return invalid(f"sheet symbol SHEET:{uuid_value} could not be located for writing")
            at_node = _raw_at_node(tree)
            if at_node is None:
                return invalid(f"sheet symbol SHEET:{uuid_value} has no (at ...) node")
            old_sheet_x, old_sheet_y = unit.x, unit.y
            at_node[1] = _round4(new_x)
            at_node[2] = _round4(new_y)
            sheet_info = next(
                (s for s in getattr(page, "sheets", []) if s.uuid == uuid_value),
                None,
            )
            if sheet_info is not None:
                delta_x = new_x - old_sheet_x
                delta_y = new_y - old_sheet_y
                pin_nodes: dict[str, list[Any]] = {}
                ordered_pin_nodes: list[list[Any]] = []
                for child in tree[1:]:
                    if not isinstance(child, list) or not child:
                        continue
                    child_head = getattr(child[0], "value", None)
                    child_tag = child_head() if callable(child_head) else str(child[0])
                    if child_tag != "pin":
                        continue
                    ordered_pin_nodes.append(child)
                    pin_uuid = _raw_uuid_node(child)
                    if pin_uuid is not None:
                        pin_nodes[pin_uuid] = child
                for index, pin_info in enumerate(sheet_info.pins):
                    if pin_info.relative:
                        continue
                    pin_node = pin_nodes.get(pin_info.uuid) if pin_info.uuid else None
                    if pin_node is None and index < len(ordered_pin_nodes):
                        pin_node = ordered_pin_nodes[index]
                    if pin_node is None:
                        continue
                    pin_at_node = _raw_at_node(pin_node)
                    if pin_at_node is None:
                        continue
                    pin_at_node[1] = _round4(float(pin_at_node[1]) + delta_x)
                    pin_at_node[2] = _round4(float(pin_at_node[2]) + delta_y)

    # Re-check fingerprints immediately before writing.
    stale = _check_record_fingerprints(record)
    if stale is not None:
        return stale

    # --- transactional write ----------------------------------------------
    written: list[dict[str, Any]] = []
    try:
        for prep in prepared:
            page = prep["page"]
            backup = save_schematic(page.abs_path, prep["sch"])
            prep["backup_path"] = backup
            written.append(prep)
            prep["fingerprint_after"] = _fingerprint_file(page.abs_path)
    except Exception as exc:
        written_paths = [w["page"].sheet_path for w in written]
        written_ids = {id(w) for w in written}
        rolled: list[str] = []
        # Restore target bytes only for pages that were actually written; also
        # restore backup files to their pre-transaction state for every
        # prepared page (the failing page may already have been backed up).
        for prep in reversed(prepared):
            page = prep["page"]
            try:
                if id(prep) in written_ids:
                    _restore_bytes_atomic(page.abs_path, prep["original_bytes"])
                bak_path = prep["bak_path"]
                if prep["bak_before"] is None:
                    if os.path.isfile(bak_path):
                        os.unlink(bak_path)
                else:
                    _restore_bytes_atomic(bak_path, prep["bak_before"])
                if id(prep) in written_ids:
                    rolled.append(page.sheet_path)
            except Exception:
                log.warning(
                    "Failed to roll back sheet %s after write failure",
                    page.abs_path,
                    exc_info=True,
                )
        return {
            "error": f"Failed to write schematic sheet(s): {exc}",
            "reason": "write_failed",
            "rolled_back": rolled,
            "pages_written": written_paths,
        }

    # --- assemble response ------------------------------------------------
    all_moves: list[dict[str, Any]] = []
    pages_payload: list[dict[str, Any]] = []
    backup_paths: dict[str, str | None] = {}
    metrics_entries: list[dict[str, Any]] = []
    for prep in prepared:
        page = prep["page"]
        all_moves.extend(prep["applied_moves"])
        backup_paths[page.sheet_path] = prep.get("backup_path")
        page_metrics = _apply_final_metrics(
            prep["units"],
            prep["selected_unit_keys"],
            prep["final_state"],
            _PageLikePlan(record, page),
            prep["applied_moves"],
            prep["pin_to_net"],
        )
        metrics_entries.append({"sheet_path": page.sheet_path, "metrics": page_metrics})
        pages_payload.append(
            {
                "sheet_path": page.sheet_path,
                "sheet_file": page.sheet_file,
                "applied_count": len(prep["applied_moves"]),
                "moves": prep["applied_moves"],
                "backup_path": prep.get("backup_path"),
                "fingerprint_before": page.fingerprint,
                "fingerprint_after": prep["fingerprint_after"],
            }
        )

    total_applied = len(all_moves)
    root_backup = next(
        (backup_paths.get(prep["page"].sheet_path) for prep in prepared if prep["page"].is_root),
        None,
    )
    if root_backup is None and pages_payload:
        root_backup = pages_payload[0]["backup_path"]
    return {
        "success": True,
        "plan_id": plan_id,
        "schematic_path": record.schematic_path,
        "applied_count": total_applied,
        "moves": all_moves,
        "metrics": _aggregate_applied_metrics(metrics_entries),
        "backup_path": root_backup,
        "backup_paths": backup_paths,
        "pages": pages_payload,
    }


def _apply_plan_multipage(
    plan_id: str,
    record: Any,
    refs: list[str] | None,
    units_arg: list[str | int] | None,
    overrides: dict[str, dict[str, Any]] | None,
    sheet_paths_arg: list[str] | None,
    sheet_blocks_arg: list[str] | None,
) -> dict[str, Any]:
    lock_paths = sorted(
        {page.abs_path for page in record.pages}
        | ({record.root_path} if record.root_path else set())
    )
    locks: list[Any] = []
    for lock_path in lock_paths:
        lock = route_lock_for(lock_path)
        if not lock.acquire(timeout=_PLACEMENT_LOCK_TIMEOUT_S):
            for acquired in reversed(locks):
                acquired.release()
            return {
                "error": f"Timed out waiting for the schematic file lock on {lock_path!r}",
                "reason": "busy",
            }
        locks.append(lock)
    try:
        return _apply_plan_multipage_locked(
            plan_id,
            record,
            refs,
            units_arg,
            overrides,
            sheet_paths_arg,
            sheet_blocks_arg,
        )
    finally:
        for acquired in reversed(locks):
            acquired.release()


class _PageLikePlan:
    """Adapter exposing per-page anchors/usable area to ``_apply_final_metrics``."""

    def __init__(self, record: Any, page: Any) -> None:
        self._record = record
        self._page = page
        self.usable_area = page.usable_area
        self.title_block = page.title_block
        self.min_clearance_mm = record.min_clearance_mm
        targets: dict[tuple[str, int], dict[str, Any]] = {}
        for key, target in page.targets.items():
            if key[0] == "symbol":
                targets[(str(key[1]), int(key[2]))] = target
            elif key[0] == "sheet":
                targets[(f"SHEET:{key[1]}", 1)] = target
        self.targets = targets
        self.row_anchors = page.row_anchors
        self.col_anchors = page.col_anchors


def _apply_plan(
    plan_id: str,
    refs: list[str] | None,
    units_arg: list[str | int] | None,
    overrides: dict[str, dict[str, Any]] | None,
    sheet_paths: list[str] | None = None,
    sheet_blocks: list[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(plan_id, str) or not plan_id:
        return {"error": "plan_id must be a non-empty string", "reason": "invalid_argument"}

    with _SCHEMATIC_PLANS_LOCK:
        record = _SCHEMATIC_PLANS.get(plan_id)
        if record is None:
            return {
                "error": f"Unknown schematic placement plan {plan_id!r}; create a new plan.",
                "reason": "plan_not_found",
            }
        now = _plan_now()
        if now - record.created_at > _SCHEMATIC_PLAN_TTL_SECONDS:
            _SCHEMATIC_PLANS.pop(plan_id, None)
            return {
                "error": f"Schematic placement plan {plan_id!r} has expired; create a new plan.",
                "reason": "plan_expired",
            }
        if record.is_multipage:
            multipage_record = record
        else:
            multipage_record = None
            # Copy references/params we need after releasing the store lock.
            plan_path = record.schematic_path
            expected_fp = record.fingerprint
            plan_keys = set(record.targets)
            usable_area = dict(record.usable_area)
            title_block = dict(record.title_block)

    if multipage_record is not None:
        return _apply_plan_multipage(
            plan_id,
            multipage_record,
            refs,
            units_arg,
            overrides,
            sheet_paths,
            sheet_blocks,
        )

    if sheet_paths is not None or sheet_blocks is not None:
        return {
            "error": (
                "sheet_paths/sheet_blocks only apply to multi-page hierarchical placement plans"
            ),
            "reason": "invalid_argument",
        }

    if not os.path.isfile(plan_path):
        return {
            "error": f"Schematic file no longer exists: {plan_path}",
            "reason": "plan_not_found",
        }

    try:
        fingerprint_now = _fingerprint_file(plan_path)
    except OSError as exc:
        return {"error": f"Failed to read schematic: {exc}", "reason": "stale_plan"}
    if fingerprint_now != expected_fp:
        return {
            "error": (
                f"Schematic {plan_path!r} changed since the placement plan was created; "
                "nothing written. Create a new plan."
            ),
            "reason": "stale_plan",
        }

    selected, selection_error = _select_movers(plan_keys, refs, units_arg)
    if selection_error is not None or selected is None:
        return {"error": selection_error or "invalid selection", "reason": "invalid_argument"}
    if not selected:
        return {
            "error": "the plan has no movable symbols to apply",
            "reason": "invalid_argument",
        }

    try:
        _fp, _text, raw_tree = _read_raw_schematic(plan_path)
        sch = safe_schematic(plan_path)
    except Exception as exc:
        return {"error": f"Failed to open schematic: {exc}", "reason": "invalid_argument"}

    drawing = _extract_drawing_items(raw_tree)
    units = _collect_units(sch)
    units_by_key = {u.key: u for u in units}

    missing = sorted(key for key in plan_keys if key not in units_by_key)
    if missing:
        names = ", ".join(f"{ref}.{unit}" for ref, unit in missing)
        return {
            "error": f"Plan references symbols that no longer exist: {names}",
            "reason": "invalid_argument",
        }

    # Override validation.
    key_lookup: dict[str, tuple[str, int]] = {}
    for ref, unit_no in sorted(plan_keys):
        key_lookup[f"{ref}.{unit_no}"] = (ref, unit_no)
    for ref, unit_no in sorted(plan_keys):
        if unit_no == 1:
            key_lookup.setdefault(ref, (ref, unit_no))

    override_map: dict[tuple[str, int], dict[str, Any]] = {}
    override_applied: set[tuple[str, int]] = set()
    if overrides is not None:
        if not isinstance(overrides, dict):
            return {
                "error": "overrides must be an object keyed by reference or REF.UNIT",
                "reason": "invalid_argument",
            }
        allowed_fields = {"x_mm", "y_mm", "rotation_deg"}
        for label, payload in overrides.items():
            if not isinstance(label, str) or not label:
                return {
                    "error": "override keys must be non-empty strings",
                    "reason": "invalid_argument",
                }
            target_key = key_lookup.get(label)
            if target_key is None:
                return {
                    "error": f"unknown override key {label!r}; use 'REF' or 'REF.UNIT' from the plan",
                    "reason": "invalid_argument",
                }
            if target_key not in selected:
                return {
                    "error": (
                        f"override key {label!r} targets a symbol that is not in the selected "
                        "refs/units subset"
                    ),
                    "reason": "invalid_argument",
                }
            if target_key in override_map:
                return {
                    "error": f"duplicate override for {label!r}",
                    "reason": "invalid_argument",
                }
            if not isinstance(payload, dict) or not payload:
                return {
                    "error": f"override for {label!r} must be a non-empty object",
                    "reason": "invalid_argument",
                }
            unknown_fields = sorted(set(payload) - allowed_fields)
            if unknown_fields:
                return {
                    "error": (
                        f"unknown override field(s) for {label!r}: " + ", ".join(unknown_fields)
                    ),
                    "reason": "invalid_argument",
                }
            cleaned: dict[str, Any] = {}
            for field_name, raw_value in payload.items():
                numeric, err = _validate_override_value(field_name, label, raw_value)
                if err:
                    return {"error": err, "reason": "invalid_argument"}
                if field_name == "rotation_deg":
                    if numeric not in _VALID_ROTATIONS:
                        return {
                            "error": (
                                f"override rotation_deg for {label!r} must be one of "
                                f"0, 90, 180, 270 (got {raw_value!r})"
                            ),
                            "reason": "invalid_argument",
                        }
                    cleaned[field_name] = int(numeric)
                else:
                    cleaned[field_name] = _snap_grid(numeric)
            override_map[target_key] = cleaned
            override_applied.add(target_key)

    # Build final state for every unit: selected movers get plan target plus
    # overrides; every other unit keeps its exact current placement.
    final_state: dict[tuple[str, int], tuple[float, float, int]] = {}
    for unit in units:
        final_state[unit.key] = (unit.x, unit.y, unit.rot_int)
    for key in selected:
        target = record.targets[key]
        x = target["x_mm"]
        y = target["y_mm"]
        rotation = target["rotation_deg"]
        override = override_map.get(key, {})
        x = override.get("x_mm", x)
        y = override.get("y_mm", y)
        rotation = override.get("rotation_deg", rotation)
        final_state[key] = (float(x), float(y), int(rotation))

    # Wire/label protection: inspect pins of movers at their CURRENT positions.
    wired = _detect_wired_symbols(selected, units_by_key, drawing)
    if wired:
        refs_wired = sorted({f"{w['ref']}.{w['unit']}" for w in wired})
        return {
            "error": (
                "Refusing to move symbols with existing wires/junctions/labels on their pins: "
                + ", ".join(refs_wired)
                + ". Remove or clean up the wiring first, then re-plan."
            ),
            "reason": "wired_symbols",
            "wired_symbols": wired,
        }

    # Snapshot pin connectivity for final metrics and destination collision checks.
    pin_to_net, _net_pins, _power_nets, _ground_nets = _build_connectivity(units, drawing)

    # Hard constraints on the final merged layout.
    violations = _layout_violations(
        units,
        final_state,
        usable_area,
        title_block,
        selected_keys=selected,
        drawing=drawing,
        pin_to_net=pin_to_net,
    )
    if violations:
        return {
            "error": (
                f"Final layout violates {len(violations)} hard constraint(s); nothing written."
            ),
            "reason": "legality_failed",
            "violations": violations,
        }
    applied_payload: list[dict[str, Any]] = []
    for key in sorted(selected):
        unit = units_by_key[key]
        target = record.targets[key]
        old_x, old_y, old_rot_int = unit.x, unit.y, unit.rot_int
        new_x, new_y, new_rot = final_state[key]
        old_rotation = _finite_rotation(unit.rotation)
        override = override_map.get(key, {})
        applied_payload.append(
            {
                "ref": unit.ref,
                "unit": unit.unit,
                "from": {
                    "x_mm": _round4(old_x),
                    "y_mm": _round4(old_y),
                    "rotation_deg": old_rotation,
                },
                "to": {
                    "x_mm": _round4(new_x),
                    "y_mm": _round4(new_y),
                    "rotation_deg": int(new_rot),
                },
                "group": target["group"],
                "row": target["row"],
                "col": target["col"],
                "role": target["role"],
                "alignment": target["alignment"],
                "orientation": target["orientation"],
                "override_applied": bool(override),
            }
        )

        # Mutate only the selected symbol node.
        old_at = list(unit.sym.at.value)
        unit.sym.at.value = _placement_at_value(old_at, new_x, new_y, float(new_rot))
        try:
            lib_raw = unit.lib_raw
            mirror_val = unit.mirror
            unit_no, body_style = _raw_placement_unit_style(unit.sym._pv._tree)
            _reposition_symbol_fields(
                unit.sym._pv._tree,
                old_x=old_x,
                old_y=old_y,
                old_rot=float(old_rot_int),
                new_x=new_x,
                new_y=new_y,
                new_rot=float(new_rot),
                lib_sym_raw=lib_raw if lib_raw is not None else [],
                unit=unit_no,
                body_style=body_style,
                mirror=mirror_val,
                reflow_fields=True,
            )
        except Exception:
            log.debug(
                "schematic_apply_placement_plan: failed to reposition fields for %s.%s",
                unit.ref,
                unit.unit,
                exc_info=True,
            )

    if _fingerprint_file(plan_path) != expected_fp:
        return {
            "error": (
                f"Schematic {plan_path!r} changed while the placement plan was being "
                "applied; nothing written."
            ),
            "reason": "stale_plan",
        }

    try:
        backup_path = save_schematic(plan_path, sch)
    except OSError as exc:
        return {"error": f"Failed to write schematic: {exc}", "reason": "write_failed"}

    metrics = _apply_final_metrics(
        units,
        selected,
        final_state,
        record,
        applied_payload,
        pin_to_net,
    )
    return {
        "success": True,
        "plan_id": plan_id,
        "schematic_path": plan_path,
        "applied_count": len(applied_payload),
        "moves": applied_payload,
        "metrics": metrics,
        "backup_path": backup_path,
    }


# ---------------------------------------------------------------------------
# MCP tool registration
# ---------------------------------------------------------------------------


def register_schematic_placement_plan_tools(mcp: FastMCP) -> None:
    """Register schematic placement plan/apply tools."""

    @mcp.tool()
    async def schematic_plan_placement(
        schematic_path: str,
        group_order: list[str] | None = None,
        min_clearance_mm: float = DEFAULT_MIN_CLEARANCE_MM,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Plan a flow-aware schematic symbol placement without writing the file.

        Read-only: the ``.kicad_sch`` bytes, mtime and backups are untouched
        and no ``.bak`` is created.  Groups come from the existing
        ``placement_group`` symbol property; symbols without a group are
        reported under ``ungrouped`` and are not moved automatically (assign
        them with ``assign_symbols_to_group`` first).  The input may be a root
        or child ``.kicad_sch``; a hierarchical design is resolved through the
        project/root-marker metadata and every reachable page is planned
        independently from its own paper size, title block and
        ``placement_group`` values.  Parent page sheet symbols are treated as
        opaque ``sheet_block`` units (bbox plus sheet pins; translation only,
        never rotation) in their ``placement_group`` (or the implicit
        ``"sheets"`` group), never expanded into child geometry.  Child pages
        are never moved by parent moves.  Unresolvable hierarchies (cycles,
        reused child files, missing/invalid children, contradictory project
        metadata) return ``reason: "unsupported"`` with ``hierarchy_error``.

        Deterministic layout rules:
          * All output coordinates are snapped to the 1.27 mm grid and kept
            inside the usable page area (10 mm page margins, title block
            excluded, matching ``get_schematic_sheet_info``'s
            ``recommended_area``).  A plan that cannot fit returns explicit
            ``violations`` and no moves, never an out-of-bounds plan.
          * Groups are placed in ``group_order`` first (left-to-right, then
            top-to-bottom); groups absent from the hint follow a deterministic
            order derived from shared signal-net connectivity (power/GND rails
            are excluded from the inter-group weight).
          * Inside a group, connectivity identifies series chains (one row,
            left-to-right), parallel 2-pin branches (devices sharing two
            signal nets, detected even on nets with more than two connected
            nodes; rows above/below the trunk), shared power/GND rails (one
            rail column beside the group) and decoupling devices (moved next
            to their power row).  Adjacent swaps reduce estimated crossings
            then estimated wirelength with a fixed tie-break.
          * Orientations use only rotations 0/90/180/270 and never change a
            symbol's mirror: multi-pin devices unify pin 1's exit direction
            to the left (180 deg, accounting for any existing mirror), series
            2-pin devices lie along the row with pin 1 left, parallel /
            decoupling 2-pin devices are perpendicular to the trunk (vertical
            for a horizontal trunk, pin 1 top), power symbols point up and
            GND symbols point down.
          * Same-row members share anchor Y and same-column members share
            anchor X.  Reference/Value fields follow the shared autoplace
            rule when a move is applied (above the body, centred).
          * ``predicted_review`` / ``metrics.alignment_violations`` use the
            shared bbox-overlap placement-origin alignment geometry (same rule
            as ``schematic_review_placement``); apply-time metrics verify
            selected moves against independent layout row/column anchors and
            the same origin baseline, and orientation metrics against the
            published role-orientation rule table (not copied from move
            values).  Alignment shares the review's placement-origin
            convention, so mixed-shape pin/body offsets in a planned row or
            column are not misalignment while real origin drift is reported.
          * ``predicted_review`` / ``predicted_review_clean`` expose the
            predicted ``schematic_review_placement`` alignment status for the
            planned movers at their planned geometry (same nested alignment
            fields as review: ``clean``, ``alignment_violations``,
            ``alignment_deviations``, ``alignment_baselines`` and
            ``alignment_max_deviation_mm``); entries carry
            ``sheet_path``/``sheet_file`` and sheet blocks use review
            identifiers (``#SHEET_<uuid>``, resolved ``placement_group`` or
            ``__ungrouped__``, ``kind: "sheet_symbol"``).  It matches the
            actual review alignment after apply.
            ``metrics.alignment_violations`` equals the predicted count.
          * Same inputs always produce the same plan (including ``plan_id``);
            the plan is bound to the file fingerprint and request options.

        Args:
            schematic_path: Path to the ``.kicad_sch`` file.
            group_order: Optional list of ``placement_group`` names in the
                desired flow order (for example power -> input -> processing ->
                output -> connector).  Unknown names are ignored with a
                warning; groups not listed follow the connectivity-derived
                order.
            min_clearance_mm: Minimum edge-to-edge clearance between symbol
                bboxes in mm (default 2.54, must be >= 1.27 and finite).

        Returns:
            Single-page payloads keep the existing keys plus
            ``predicted_review``/``predicted_review_clean``:
            ``{"success": True, "plan_id", "schematic_path", "fingerprint",
            "parameters", "groups", "moves", "metrics", "predicted_review",
            "predicted_review_clean", "violations", "ungrouped",
            "warnings"}``.  Each ``groups[]`` entry has
            ``group``, ``bbox``, ``rows`` (``row``, ``y_mm``, ``members``),
            ``cols`` and ``members``.  Each ``moves[]`` entry has ``ref``,
            ``unit``, ``from``/``to`` objects with ``x_mm``/``y_mm``/
            ``rotation_deg``, ``group``, ``row``, ``col``, ``role``,
            ``alignment``, ``orientation`` and ``moved``.  ``metrics`` carries
            ``alignment_violations``, ``orientation_inconsistency_count``,
            ``estimated_crossings``, ``estimated_wirelength_mm``,
            ``fill_ratio`` and ``blank_ratio``, plus top-level
            ``predicted_review`` and ``predicted_review_clean`` (the predicted
            review alignment status; its
            ``alignment_violations``/``alignment_deviations`` match review
            after apply).  Multi-page plans add
            ``pages[]`` (per-page ``sheet_path``, ``sheet_file``,
            ``sheet_name``, ``is_root``, ``fingerprint``, ``groups``,
            ``moves``, ``violations``, ``metrics``, ``predicted_review``,
            ``ungrouped``, ``warnings``), flatten top-level
            ``moves``/``groups``/``ungrouped``/``violations`` with
            ``sheet_path``/``sheet_file``, aggregate ``metrics`` (and
            ``predicted_review``) with ``page_count``/``per_page``, and add
            ``sheet_paths`` to ``parameters``.  Sheet block moves use
            ``key: "SHEET:<uuid>"``, ``kind: "sheet_symbol"``, ``sheet_uuid``,
            ``sheet_name``, ``target_sheet_file``, ``role: "sheet_block"`` and
            no ``ref``/``unit``; groups/rows members identify them with
            ``{"key", "kind": "sheet_symbol"}``.  A refused plan returns
            ``{"error", "reason", ...}`` without a ``plan_id`` (``violations``
            for layout failures, ``hierarchy_error`` for ``unsupported``).
        """
        return _build_plan_payload(schematic_path, group_order, min_clearance_mm)

    @mcp.tool()
    async def schematic_apply_placement_plan(
        plan_id: str,
        refs: list[str] | None = None,
        units: list[str | int] | None = None,
        overrides: dict[str, dict[str, float]] | None = None,
        sheet_paths: list[str] | None = None,
        sheet_blocks: list[str] | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Apply a schematic placement plan (full, subset, or overrides) atomically.

        ``plan_id`` must come from ``schematic_plan_placement`` and the
        schematic's content fingerprint must still match (an external edit
        returns ``reason: "stale_plan"`` and writes nothing).  Plans expire
        after one hour.

        Selection: when ``refs`` and ``units`` are both absent every planned
        unit is applied.  ``refs`` selects reference designators (all planned
        units of each); ``units`` selects ``"REF.UNIT"`` strings (for example
        ``"U1.2"``) or positive integer unit numbers (combined with ``refs``
        when both are supplied, acting as an intersection).  Multi-page plans
        additionally accept ``sheet_paths`` (restrict to planned pages) and
        ``sheet_blocks`` (``"SHEET:<uuid>"`` or bare uuid sheet-symbol
        selectors); explicit empty/unknown/duplicate selectors, ambiguous
        references present on multiple pages without ``sheet_paths``, and any
        selection matching no mover return ``invalid_argument``.  Only
        selected symbols/sheet blocks move; all other symbols keep their exact
        current position and rotation, and constraints are checked on the
        final merged layout (sheet blocks remain translation-only).  On
        multi-page plans every affected page and the project file are
        fingerprinted first (any change -> ``stale_plan`` with nothing
        written); per-page validation and writes are transactional, any write
        failure rolls already-written pages and ``.bak`` files back to their
        pre-transaction state and returns ``write_failed`` with
        ``rolled_back``/``pages_written``.  Multi-page success adds
        ``pages[]`` (per-page applied count/moves/backup/fingerprints) and
        ``backup_paths`` (``{sheet_path: path}``); single-page responses are
        unchanged.

        Overrides: ``overrides`` is an object keyed by ``"REF"`` (meaning
        unit 1 / a single-unit symbol) or ``"REF.UNIT"`` (for example
        ``{"U1": {"x_mm": 50.8}, "U1.2": {"rotation_deg": 90}}``), or by
        ``"SHEET:<uuid>"`` for a sheet block (translation fields ``x_mm``/
        ``y_mm`` only; ``rotation_deg`` is rejected).  Each value may contain
        any subset of ``x_mm``, ``y_mm`` and ``rotation_deg``; numbers must be
        finite and rotations must be one of 0/90/180/270.  Coordinates are
        snapped to the 1.27 mm grid and the actual snapped values are
        returned.  Overrides must target selected movers; unknown keys/fields
        or malformed entries are rejected before any write.  A rotation-only
        override still counts as moving the symbol.

        Validation: the final bbox of every symbol is recomputed and checked
        against the usable page area and title block; symbol bboxes must not
        overlap, and units of the same multi-unit symbol must not overlap.
        Destination wiring is also checked: if any pin of a selected mover at
        its final position lands within 0.01 mm of an existing wire segment
        (endpoint or interior), junction dot or label anchor belonging to
        another net (or whose net cannot be resolved), or of a no-connect flag
        not intentionally owned by that same pin, the call refuses with
        structured ``pin_wire_collision``, ``pin_label_collision`` or
        ``pin_no_connect_collision`` violations (with ref, pin, connection,
        tolerance and detected net where known).  A no-connect flag is
        intentionally owned only when the destination pin was already on that
        flag at its current position and remains the sole pin endpoint there
        (so an unchanged/own flag is allowed while a pin moving onto another
        pin's flag, or onto a flag newly placed at its destination, is still
        refused).
        Any violation returns ``reason: "legality_failed"`` with structured
        ``violations`` and writes nothing.  Wired protection: if any pin of a
        symbol to be moved lies within 0.01 mm of a wire segment (endpoint or
        interior), junction dot, or local/global/hierarchical label anchor at
        its current position, the call refuses with ``reason:
        "wired_symbols"`` and ``wired_symbols`` details; no wires/labels are
        ever deleted automatically.

        The write uses the shared atomic schematic save (temporary file,
        fsync, atomic replace) and creates a byte-exact ``.kicad_sch.bak``
        backup.  Only ``at`` positions/rotations and the moved symbols'
        property text positions change; connectivity, pin definitions,
        properties and all non-selected symbols stay unchanged.

        Args:
            plan_id: Plan id returned by ``schematic_plan_placement``.
            refs: Optional reference designator subset.
            units: Optional unit selectors (``"REF.UNIT"`` strings and/or
                positive integers).
            overrides: Optional ``{key: {x_mm?, y_mm?, rotation_deg?}}`` map.

        Returns:
            On success: ``{"success": True, "plan_id", "schematic_path",
            "applied_count", "moves", "metrics", "backup_path"}`` where each
            move carries the actual snapped ``to`` values and the plan's
            ``group``/``row``/``col``/``alignment``/``orientation`` metadata.
            Error payloads carry ``{"error", "reason"}`` with ``reason`` one
            of ``invalid_argument``, ``plan_not_found``, ``plan_expired``,
            ``stale_plan``, ``wired_symbols``, ``legality_failed`` or
            ``write_failed``; failures never modify the schematic.
        """
        return _apply_plan(
            plan_id,
            refs,
            units,
            overrides,
            sheet_paths,
            sheet_blocks,
        )
