"""
PCB placement helpers: spatial query tool and shared collision utilities.

Provides:
  - ``find_free_pcb_area`` MCP tool — find valid non-overlapping placement
    positions on a 1.27 mm grid inside the board outline.
  - ``find_collisions`` — module-level function imported by all five
    footprint-positioning tools to enforce the collision guard.

PCB coordinate convention: mm, +X right, **+Y down**, rotation
**CCW-positive on screen** (KiCad convention: 0=right, 90=up).
"""

from collections import defaultdict
import contextlib
import logging
import math
import re
from typing import Any

from fastmcp import Context, FastMCP

from kcaa.utils.pcb_board_utils import get_edge_cuts_items, get_fp_courtyard_bbox
from kcaa.utils.pcb_footprint_utils import (
    get_fp_layer,
    get_fp_property,
    iter_footprint_nodes,
)
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

log = logging.getLogger(__name__)

# 1.27 mm = 50 mil — standard KiCad PCB layout grid (matches schematic GRID_MM)
_GRID_MM: float = 1.27


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _get_board_bounds(data: list[Any]) -> dict[str, float] | None:
    """Return min/max bounding box of the board Edge.Cuts outline.

    Handles all Edge.Cuts item types:
    - ``gr_line``, ``gr_rect``: start/end points
    - ``gr_arc``: start/mid/end points (sufficient for corner arcs)
    - ``gr_circle``: center ± radius

    Returns ``None`` if no Edge.Cuts items are present (caller should fall back).
    """
    items = get_edge_cuts_items(data)
    if not items:
        return None

    xs: list[float] = []
    ys: list[float] = []

    for item in items:
        kind = item.get("type", "")
        if kind in ("gr_line", "gr_rect"):
            for k in ("x1", "x2"):
                if k in item:
                    xs.append(item[k])
            for k in ("y1", "y2"):
                if k in item:
                    ys.append(item[k])
        elif kind == "gr_arc":
            for k in ("start_x", "mid_x", "end_x"):
                if k in item:
                    xs.append(item[k])
            for k in ("start_y", "mid_y", "end_y"):
                if k in item:
                    ys.append(item[k])
        elif kind == "gr_circle":
            cx = item.get("cx", 0.0)
            cy = item.get("cy", 0.0)
            ex = item.get("ex", cx)
            ey = item.get("ey", cy)
            r = math.hypot(ex - cx, ey - cy)
            xs.extend([cx - r, cx + r])
            ys.extend([cy - r, cy + r])

    if not xs:
        return None

    return {
        "min_x": min(xs),
        "min_y": min(ys),
        "max_x": max(xs),
        "max_y": max(ys),
    }


def _get_board_bounds_or_fallback(data: list[Any]) -> dict[str, float]:
    """Return board bounds from Edge.Cuts; fall back to footprint union + 5 mm."""
    bounds = _get_board_bounds(data)
    if bounds:
        return bounds

    # Fallback: union of all footprint courtyard bboxes + 5 mm padding
    all_bboxes = _get_all_footprint_bboxes(data)
    if not all_bboxes:
        return {"min_x": 0.0, "min_y": 0.0, "max_x": 100.0, "max_y": 100.0}

    return {
        "min_x": min(b["min_x"] for b in all_bboxes) - 5.0,
        "min_y": min(b["min_y"] for b in all_bboxes) - 5.0,
        "max_x": max(b["max_x"] for b in all_bboxes) + 5.0,
        "max_y": max(b["max_y"] for b in all_bboxes) + 5.0,
    }


def _fp_side(layer: str | None) -> str | None:
    """Return the board side (``"F"``/``"B"``) for a footprint layer.

    Only ``F.Cu`` and ``B.Cu`` identify a side.  A missing layer, a ``*.Cu``
    wildcard, or any other layer name returns ``None`` so callers can treat
    the side as unknown instead of guessing.
    """
    if layer == "F.Cu":
        return "F"
    if layer == "B.Cu":
        return "B"
    return None


def _sides_can_collide(a: str | None, b: str | None) -> bool:
    """Return True when two footprints can occupy the same board area.

    Footprints collide only when they sit on the same side.  An unknown side
    (``None``) conservatively collides with both sides, so an unparseable
    layer can never silently disable the collision guard.
    """
    return a is None or b is None or a == b


def _get_footprint_sides(data: list[Any]) -> dict[str, str | None]:
    """Map each footprint reference to its board side (``"F"``/``"B"``/``None``)."""
    sides: dict[str, str | None] = {}
    for fp_node in iter_footprint_nodes(data):
        ref = get_fp_property(fp_node, "Reference")
        if ref:
            sides[ref] = _fp_side(get_fp_layer(fp_node))
    return sides


def _get_all_footprint_bboxes(
    data: list[Any],
    exclude_refs: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return world-coordinate courtyard bboxes for all footprints.

    Args:
        data: Parsed PCB S-expression tree.
        exclude_refs: References to skip (e.g. the footprint being repositioned).

    Returns:
        List of ``{ref, layer, min_x, min_y, max_x, max_y}`` dicts.  ``layer``
        is the footprint's primary layer string; it is ``None`` when the
        footprint has no layer node.
    """
    result: list[dict[str, Any]] = []
    for item in iter_footprint_nodes(data):
        ref = get_fp_property(item, "Reference") or ""
        if exclude_refs and ref in exclude_refs:
            continue

        fp_layer = get_fp_layer(item)

        # Extract position
        fp_x, fp_y, fp_rot = 0.0, 0.0, 0.0
        for sub in item:
            if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "at":
                fp_x, fp_y = float(sub[1]), float(sub[2])
                fp_rot = float(sub[3]) if len(sub) > 3 else 0.0
                break

        bbox = get_fp_courtyard_bbox(item, fp_x, fp_y, fp_rot)
        if bbox is None:
            continue

        result.append(
            {
                "ref": ref,
                "layer": fp_layer,
                "min_x": bbox["min_x"],
                "min_y": bbox["min_y"],
                "max_x": bbox["max_x"],
                "max_y": bbox["max_y"],
            }
        )

    return result


def _get_footprint_bbox_at(
    data: list[Any],
    reference: str,
    x: float,
    y: float,
    rotation: float,
) -> dict[str, float] | None:
    """Compute the courtyard bbox for a footprint placed at a hypothetical position.

    Args:
        data: Parsed PCB S-expression tree.
        reference: Footprint reference designator.
        x: Hypothetical X anchor in mm.
        y: Hypothetical Y anchor in mm.
        rotation: Hypothetical rotation in degrees (CCW-positive on screen).

    Returns:
        ``{min_x, min_y, max_x, max_y, width, height}`` dict, or ``None`` if
        the footprint has no usable courtyard geometry.
    """
    for item in data:
        if not (isinstance(item, list) and len(item) > 0):
            continue
        if _sym(item[0]) != "footprint":
            continue
        for sub in item:
            if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "property":
                prop_name = _sym(sub[1])
                if prop_name == "Reference":
                    ref_val = _sym(sub[2])
                    if ref_val == reference:
                        return get_fp_courtyard_bbox(item, x, y, rotation)
    return None


def _bboxes_overlap(a: dict[str, float], b: dict[str, float]) -> bool:
    """Return True if two axis-aligned bboxes overlap (touching edges = overlap)."""
    return not (
        a["max_x"] <= b["min_x"]
        or b["max_x"] <= a["min_x"]
        or a["max_y"] <= b["min_y"]
        or b["max_y"] <= a["min_y"]
    )


# ---------------------------------------------------------------------------
# Footprint classification and HPWL helpers
# ---------------------------------------------------------------------------


def _classify_footprint(ref: str, pad_count: int, value: str = "") -> int:
    """Classify a footprint into a priority tier for placement ordering.

    Returns:
        1 — Anchor (connectors, mounting holes): placed first, never shoved.
        2 — Semi-fixed (ICs, transistors, high-pin-count): placed after anchors.
        3 — Flexible (crystals, relays, large passives): default tier.
        4 — Free (small 2-pad passives): placed last, easiest to reposition.
    """
    m = re.match(r"[A-Za-z]+", ref)
    prefix = m.group(0).upper() if m else ""

    # Tier 1: connectors, mounting holes, test points, antennas
    if pad_count == 1 or prefix in ("J", "P", "CN", "TP", "MH", "H", "ANT", "FIDUCIAL"):
        return 1

    # Tier 2: ICs, transistors, voltage regulators, switches, high-pad-count parts
    if prefix in ("U", "IC", "Q", "T", "VR", "PS", "SW", "RLY", "K") or pad_count > 8:
        return 2

    # Tier 4: small 2-pad passives (resistors, caps, inductors, diodes, fuses)
    if prefix in ("R", "C", "L", "D", "LED", "F", "FB", "Z", "ZD") and pad_count <= 2:
        return 4

    # Tier 3: everything else (crystals, batteries, relays, larger passives)
    return 3


_TIER_NAMES = {1: "anchor", 2: "semi-fixed", 3: "flexible", 4: "free"}


def _get_fp_pads_world(fp_node: list[Any]) -> list[dict[str, Any]]:
    """Return all pads of a footprint with world coordinates and net names.

    Applies the footprint's rotation (CCW-positive on screen) to
    transform local pad coordinates into board world coordinates.

    Returns:
        List of ``{x, y, net}`` dicts in world mm.
    """
    fp_x, fp_y, fp_rot_deg = 0.0, 0.0, 0.0
    for sub in fp_node:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "at":
            fp_x, fp_y = float(sub[1]), float(sub[2])
            fp_rot_deg = float(sub[3]) if len(sub) > 3 else 0.0
            break

    theta = math.radians(fp_rot_deg)
    cos_t = math.cos(theta)
    sin_t = math.sin(theta)

    pads: list[dict[str, Any]] = []
    for sub in fp_node:
        if not (isinstance(sub, list) and len(sub) >= 4 and _sym(sub[0]) == "pad"):
            continue
        rel_x, rel_y = 0.0, 0.0
        net_name = ""
        for psub in sub:
            if isinstance(psub, list) and len(psub) >= 3 and _sym(psub[0]) == "at":
                with contextlib.suppress(ValueError, TypeError):
                    rel_x, rel_y = float(psub[1]), float(psub[2])
            elif isinstance(psub, list) and len(psub) >= 2 and _sym(psub[0]) == "net":
                net_name = _sym(psub[1]) if isinstance(psub[1], str) else ""
        abs_x = fp_x + rel_x * cos_t + rel_y * sin_t
        abs_y = fp_y - rel_x * sin_t + rel_y * cos_t
        pads.append({"x": abs_x, "y": abs_y, "net": net_name})
    return pads


def _get_fp_local_pads(fp_node: list[Any]) -> list[dict[str, Any]]:
    """Return all pads with raw local coordinates (no fp position/rotation applied).

    Unlike ``_get_fp_pads_world``, this does NOT apply the footprint's
    position or rotation — it returns pad coordinates in the footprint's
    own reference frame (origin at the footprint anchor, rotation = 0).
    Callers apply hypothetical rotations and offsets for scoring purposes.

    Returns:
        List of ``{lx, ly, net}`` dicts in local mm.
    """
    pads: list[dict[str, Any]] = []
    for sub in fp_node:
        if not (isinstance(sub, list) and len(sub) >= 4 and _sym(sub[0]) == "pad"):
            continue
        lx, ly = 0.0, 0.0
        pad_rot = 0.0
        pad_w, pad_h = 0.0, 0.0
        net_name = ""
        for psub in sub:
            if isinstance(psub, list) and len(psub) >= 3 and _sym(psub[0]) == "at":
                try:
                    lx, ly = float(psub[1]), float(psub[2])
                    if len(psub) >= 4:
                        pad_rot = float(psub[3])
                except (ValueError, TypeError):
                    pass
            elif isinstance(psub, list) and len(psub) >= 3 and _sym(psub[0]) == "size":
                with contextlib.suppress(ValueError, TypeError):
                    pad_w, pad_h = float(psub[1]), float(psub[2])
            elif isinstance(psub, list) and len(psub) >= 2 and _sym(psub[0]) == "net":
                net_name = _sym(psub[1]) if isinstance(psub[1], str) else ""
        pads.append(
            {
                "lx": lx,
                "ly": ly,
                "net": net_name,
                "pad_rot": pad_rot,
                "pad_w": pad_w,
                "pad_h": pad_h,
            }
        )
    return pads


def _compute_hpwl(data: list[Any]) -> float:
    """Compute total Half-Perimeter Wirelength (HPWL) for the board.

    For each net, sums the bounding-box half-perimeter of all pad world
    positions in that net.  Lower is better — it estimates the minimum
    total copper length needed to route the board.

    Args:
        data: Parsed PCB S-expression tree.

    Returns:
        Total HPWL in mm.
    """
    net_pads: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for item in data:
        if not (isinstance(item, list) and len(item) > 0 and _sym(item[0]) == "footprint"):
            continue
        for pad in _get_fp_pads_world(item):
            if pad["net"]:
                net_pads[pad["net"]].append((pad["x"], pad["y"]))

    total = 0.0
    for positions in net_pads.values():
        if len(positions) < 2:
            continue
        xs = [p[0] for p in positions]
        ys = [p[1] for p in positions]
        total += (max(xs) - min(xs)) + (max(ys) - min(ys))
    return total


def _compute_group_hpwl(data: list[Any], refs: set[str]) -> float:
    """Compute HPWL for the subset of nets internal to a component group.

    Only counts nets where at least two of the pads belong to footprints
    in *refs*.  This measures how efficiently group members are arranged
    relative to each other, independent of external connections.

    Args:
        data: Parsed PCB S-expression tree.
        refs: Set of footprint reference designators in the group.

    Returns:
        Intra-group HPWL in mm.
    """
    net_pads: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for item in data:
        if not (isinstance(item, list) and len(item) > 0 and _sym(item[0]) == "footprint"):
            continue
        # extract reference
        ref = ""
        for sub in item:
            if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "property":
                pname = _sym(sub[1])
                if pname == "Reference":
                    ref = _sym(sub[2])
                    break
        if ref not in refs:
            continue
        for pad in _get_fp_pads_world(item):
            if pad["net"]:
                net_pads[pad["net"]].append((pad["x"], pad["y"]))

    total = 0.0
    for positions in net_pads.values():
        if len(positions) < 2:
            continue
        xs = [p[0] for p in positions]
        ys = [p[1] for p in positions]
        total += (max(xs) - min(xs)) + (max(ys) - min(ys))
    return total


def _compute_layout_hpwl(
    fp_cache: dict[str, list[Any]],
    layout: list[dict[str, Any]],
) -> float:
    """Compute intra-group HPWL for a hypothetical relative layout.

    All positions are given as anchor-relative offsets; no world coordinates
    are read from the PCB tree.  This is translation-invariant and suitable
    for scoring candidate group orientations before board placement.

    Args:
        fp_cache: ``{ref: fp_node}`` mapping for all group members.
        layout: List of ``{ref, dx, dy, rotation}`` dicts.  The anchor
            should be included at (dx=0, dy=0).

    Returns:
        Intra-group HPWL in mm.  Only counts nets where ≥2 pads from
        different layout members share the same net name.
    """
    net_pads: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for pos in layout:
        fp_node = fp_cache.get(pos["ref"])
        if fp_node is None:
            continue
        local_pads = _get_fp_local_pads(fp_node)
        theta = math.radians(pos.get("rotation", 0.0))
        cos_t = math.cos(theta)
        sin_t = math.sin(theta)
        dx = pos.get("dx", 0.0)
        dy = pos.get("dy", 0.0)
        for pad in local_pads:
            if not pad["net"]:
                continue
            # KiCad rotation is CCW on screen:
            #   x' = dx + lx*cos + ly*sin,  y' = dy - lx*sin + ly*cos
            wx = dx + pad["lx"] * cos_t + pad["ly"] * sin_t
            wy = dy - pad["lx"] * sin_t + pad["ly"] * cos_t
            net_pads[pad["net"]].append((wx, wy))

    total = 0.0
    for positions in net_pads.values():
        if len(positions) < 2:
            continue
        xs = [p[0] for p in positions]
        ys = [p[1] for p in positions]
        total += (max(xs) - min(xs)) + (max(ys) - min(ys))
    return total


# ---------------------------------------------------------------------------
# Public collision-check function (imported by positioning tools)
# ---------------------------------------------------------------------------


def find_collisions(
    data: list[Any],
    proposals: list[tuple[str, float, float, float]],
    extra_exclude_refs: set[str] | None = None,
    layer: str | None = None,
    check_within_group: bool = True,
) -> list[dict[str, Any]]:
    """Check a list of proposed footprint positions for courtyard collisions.

    Args:
        data: Parsed PCB S-expression tree.
        proposals: List of ``(reference, x, y, rotation)`` proposed positions.
        extra_exclude_refs: Additional refs to exclude from the static footprint
            check (besides the refs already present in ``proposals``).
        layer: The board layer the proposals live on.  When given it defines
            the proposal side, so footprints on the opposite side are never
            reported as overlapping.  ``flip_footprint`` passes the
            destination layer here because it flips the footprint before
            checking.  Omitting it derives each proposal's side from its
            footprint node.
        check_within_group: If False, skip collision checks between proposals
            themselves.  Use this when moving a group as a rigid unit — their
            relative positions are unchanged so any pre-existing intra-group
            overlaps should not block the move.

    Only same-side footprints collide: a footprint on ``F.Cu`` never conflicts
    with one on ``B.Cu``.  A footprint whose layer cannot be determined is
    conservatively treated as colliding with both sides.

    Returns:
        List of ``{ref: str, overlapping_with: [str, ...]}`` for every proposal
        that overlaps an existing footprint or another proposal.  An empty list
        means no collisions detected.
    """
    # All refs being moved are always excluded from the static set
    proposal_refs: set[str] = {ref for ref, _, _, _ in proposals}
    all_excluded = proposal_refs.copy()
    if extra_exclude_refs:
        all_excluded.update(extra_exclude_refs)

    # Static footprint bboxes (everything not in the proposal set)
    static_bboxes = _get_all_footprint_bboxes(data, exclude_refs=all_excluded)

    # Side of each proposal.  An explicit `layer` wins (flip_footprint has
    # already moved the footprint to its destination layer); otherwise read
    # the footprint's own layer node.  Unknown stays None → collides with both.
    proposal_side = _fp_side(layer)
    sides = _get_footprint_sides(data) if layer is None else {}

    # Compute proposed bboxes
    proposed: list[tuple[str, dict[str, float] | None, str | None]] = [
        (
            ref,
            _get_footprint_bbox_at(data, ref, x, y, rot),
            proposal_side if layer is not None else sides.get(ref),
        )
        for ref, x, y, rot in proposals
    ]

    collisions: list[dict[str, Any]] = []
    for i, (ref, bbox, side) in enumerate(proposed):
        if bbox is None:
            continue  # No courtyard geometry — skip

        overlapping_with: list[str] = []

        # Check against static footprints on the same side
        for sb in static_bboxes:
            if _bboxes_overlap(bbox, sb) and _sides_can_collide(side, _fp_side(sb["layer"])):
                overlapping_with.append(sb["ref"])

        # Check against other proposals (use their proposed bboxes)
        if check_within_group:
            for j, (other_ref, other_bbox, other_side) in enumerate(proposed):
                if (
                    i != j
                    and other_bbox is not None
                    and _bboxes_overlap(bbox, other_bbox)
                    and _sides_can_collide(side, other_side)
                ):
                    overlapping_with.append(other_ref)

        if overlapping_with:
            collisions.append({"ref": ref, "overlapping_with": overlapping_with})

    return collisions


def find_nearest_free_position(
    data: list[Any],
    reference: str,
    target_x: float,
    target_y: float,
    rotation: float,
    search_radius_mm: float = 20.0,
) -> tuple[float, float] | None:
    """Find the nearest grid-aligned free position for a footprint near a target.

    Scans a ``_GRID_MM`` grid centred on ``(target_x, target_y)`` within
    ``search_radius_mm``, returning the closest anchor position where the
    footprint's courtyard does not overlap any existing footprint courtyard
    **on the same side of the board**.  Footprints on the opposite side share
    the same XY area without colliding, so they never push the search away.
    An unknown side (missing/unparseable layer) keeps the footprint blocked by
    both sides.

    Args:
        data: Parsed PCB S-expression tree.
        reference: Footprint reference to check (excluded from static set).
        target_x: Desired X anchor in mm.
        target_y: Desired Y anchor in mm.
        rotation: Footprint rotation in degrees (CCW-positive on screen).
        search_radius_mm: Maximum search radius in mm (default 20 mm).

    Returns:
        ``(x, y)`` of the nearest free anchor, or ``None`` if none found
        within ``search_radius_mm``.
    """
    # Courtyard offsets at the requested rotation anchored at origin
    bbox_at_origin = _get_footprint_bbox_at(data, reference, 0.0, 0.0, rotation)
    if bbox_at_origin is None:
        # No courtyard geometry — any position is free; snap to grid
        snap_x = round(round(target_x / _GRID_MM) * _GRID_MM, 9)
        snap_y = round(round(target_y / _GRID_MM) * _GRID_MM, 9)
        return (snap_x, snap_y)

    off_min_x = bbox_at_origin["min_x"]
    off_min_y = bbox_at_origin["min_y"]
    off_max_x = bbox_at_origin["max_x"]
    off_max_y = bbox_at_origin["max_y"]

    # Only same-side footprints can block; unknown sides block both ways.
    own_side = _get_footprint_sides(data).get(reference)
    static_bboxes = [
        sb
        for sb in _get_all_footprint_bboxes(data, exclude_refs={reference})
        if _sides_can_collide(own_side, _fp_side(sb["layer"]))
    ]

    # Snap target to nearest grid point, then scan outward sorted by distance
    snap_x = round(round(target_x / _GRID_MM) * _GRID_MM, 9)
    snap_y = round(round(target_y / _GRID_MM) * _GRID_MM, 9)
    steps = math.ceil(search_radius_mm / _GRID_MM)

    candidates: list[tuple[float, float, float]] = []
    for di in range(-steps, steps + 1):
        for dj in range(-steps, steps + 1):
            cx = round(snap_x + di * _GRID_MM, 9)
            cy = round(snap_y + dj * _GRID_MM, 9)
            dist = math.hypot(cx - target_x, cy - target_y)
            if dist <= search_radius_mm + 1e-9:
                candidates.append((dist, cx, cy))

    candidates.sort()

    for _dist, cx, cy in candidates:
        candidate_bbox = {
            "min_x": cx + off_min_x,
            "min_y": cy + off_min_y,
            "max_x": cx + off_max_x,
            "max_y": cy + off_max_y,
        }
        if not any(_bboxes_overlap(candidate_bbox, sb) for sb in static_bboxes):
            return (cx, cy)

    return None


def _compute_min_push(
    static_box: dict[str, float],
    member_bboxes: list[dict[str, float]],
) -> tuple[float, float] | None:
    """Compute the minimum axis-aligned push to clear *static_box* from all *member_bboxes*.

    The axis (X or Y) with the smaller maximum required displacement is
    chosen.  Returns ``(push_dx, push_dy)`` or ``None`` if the overlaps
    demand pushes in opposite directions on both axes (unresolvable with a
    single rigid translation).
    """
    s_cx = (static_box["min_x"] + static_box["max_x"]) / 2.0
    s_cy = (static_box["min_y"] + static_box["max_y"]) / 2.0

    best_dx = 0.0
    best_dy = 0.0
    x_conflict = False
    y_conflict = False

    for mb in member_bboxes:
        ov_x = min(static_box["max_x"], mb["max_x"]) - max(static_box["min_x"], mb["min_x"])
        ov_y = min(static_box["max_y"], mb["max_y"]) - max(static_box["min_y"], mb["min_y"])
        if ov_x <= 0.0 or ov_y <= 0.0:
            continue  # not actually overlapping

        m_cx = (mb["min_x"] + mb["max_x"]) / 2.0
        m_cy = (mb["min_y"] + mb["max_y"]) / 2.0

        dx = ov_x if s_cx >= m_cx else -ov_x
        dy = ov_y if s_cy >= m_cy else -ov_y

        if best_dx == 0.0:
            best_dx = dx
        elif (best_dx > 0) != (dx > 0):
            x_conflict = True
        elif abs(dx) > abs(best_dx):
            best_dx = dx

        if best_dy == 0.0:
            best_dy = dy
        elif (best_dy > 0) != (dy > 0):
            y_conflict = True
        elif abs(dy) > abs(best_dy):
            best_dy = dy

    if best_dx == 0.0 and best_dy == 0.0:
        return (0.0, 0.0)  # no actual overlap

    # Choose the axis with the smaller required displacement; skip axes
    # where members sit on both sides (conflicting directions).
    if not x_conflict and not y_conflict:
        if abs(best_dx) <= abs(best_dy):
            return (best_dx, 0.0)
        return (0.0, best_dy)
    if not x_conflict:
        return (best_dx, 0.0)
    if not y_conflict:
        return (0.0, best_dy)
    return None  # both axes conflict — unresolvable


# ---------------------------------------------------------------------------
# MCP tool registration
# ---------------------------------------------------------------------------


def register_pcb_placement_helper_tools(mcp: FastMCP) -> None:
    """Register PCB placement spatial query tools with the MCP server."""

    @mcp.tool()
    async def find_free_pcb_area(
        pcb_path: str,
        footprint_ref: str | None = None,
        width: float | None = None,
        height: float | None = None,
        prefer_near_ref: str | None = None,
        margin: float = 0.5,
        max_candidates: int = 5,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Find valid non-overlapping positions for a footprint on the PCB.

        Scans the board area on a **1.27 mm (50 mil) grid** and returns
        candidate anchor positions where the footprint's courtyard fits
        without overlapping any existing component courtyard.

        Only footprints on the same side of the board block candidates: an
        F.Cu footprint may sit directly over a B.Cu one.  The side comes from
        ``footprint_ref``; without it there is no side to compare, so parts on
        both sides block the same way they always have.

        The board Edge.Cuts outline is used as the candidate search area
        (soft boundary — footprints may still be placed outside the
        outline intentionally; this tool simply confines the search).

        PCB coordinates: mm, +X right, **+Y down**.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            footprint_ref: Reference of an existing footprint to use as the
                size template (its courtyard bbox determines width/height).
                Provide this **or** explicit ``width``/``height``.
            width: Footprint width in mm.  Used when ``footprint_ref`` is
                not supplied.
            height: Footprint height in mm.  Used when ``footprint_ref`` is
                not supplied.
            prefer_near_ref: If given, sort candidates by ascending distance
                to this footprint's courtyard centre.
            margin: Extra clearance in mm around each existing footprint
                courtyard before testing overlap (default 0.5 mm).
            max_candidates: Maximum number of candidate positions to return
                (default 5).
            ctx: MCP context (unused).

        Returns:
            dict with:
                candidates: list of ``{x, y, rank}`` (and ``distance_mm``
                    when ``prefer_near_ref`` is set).
                board_bounds: ``{min_x, min_y, max_x, max_y}`` of the
                    search area.
                footprint_size: ``{width, height}`` used for candidate bbox.
                search_grid_mm: grid step used (always 1.27).
        """
        data = load_pcb(pcb_path)

        # ------------------------------------------------------------------
        # Determine footprint courtyard offsets from its anchor
        # ------------------------------------------------------------------
        _off_min_x: float | None = None
        _off_min_y: float | None = None
        _off_max_x: float | None = None
        _off_max_y: float | None = None
        ref_side: str | None = None

        if footprint_ref:
            bbox_at_origin = _get_footprint_bbox_at(data, footprint_ref, 0.0, 0.0, 0.0)
            if bbox_at_origin:
                _off_min_x = bbox_at_origin["min_x"]
                _off_min_y = bbox_at_origin["min_y"]
                _off_max_x = bbox_at_origin["max_x"]
                _off_max_y = bbox_at_origin["max_y"]
            ref_side = _get_footprint_sides(data).get(footprint_ref)

        if _off_min_x is None or _off_min_y is None or _off_max_x is None or _off_max_y is None:
            # Fall back to explicit width / height (centred on anchor)
            fw = float(width) if width is not None else None
            fh = float(height) if height is not None else None
            if fw is None or fh is None:
                return {
                    "error": (
                        "Footprint size could not be determined. "
                        "Provide footprint_ref (to auto-detect size from its "
                        "courtyard) or explicit width and height."
                    )
                }
            _off_min_x = -fw / 2.0
            _off_min_y = -fh / 2.0
            _off_max_x = fw / 2.0
            _off_max_y = fh / 2.0

        fp_off_min_x: float = _off_min_x
        fp_off_min_y: float = _off_min_y
        fp_off_max_x: float = _off_max_x
        fp_off_max_y: float = _off_max_y

        fp_width = fp_off_max_x - fp_off_min_x
        fp_height = fp_off_max_y - fp_off_min_y

        # ------------------------------------------------------------------
        # Board search bounds (soft constraint)
        # ------------------------------------------------------------------
        bounds = _get_board_bounds_or_fallback(data)

        # ------------------------------------------------------------------
        # Static footprint bboxes, inflated by margin
        # ------------------------------------------------------------------
        exclude: set[str] | None = {footprint_ref} if footprint_ref else None
        static_bboxes = _get_all_footprint_bboxes(data, exclude_refs=exclude)
        # `ref_side` is None when no footprint_ref was given → every footprint
        # blocks (no side to compare).  Unknown side also blocks both ways.
        blocking_bboxes = [
            sb for sb in static_bboxes if _sides_can_collide(ref_side, _fp_side(sb["layer"]))
        ]
        inflated_bboxes = [
            {
                "ref": sb["ref"],
                "min_x": sb["min_x"] - margin,
                "min_y": sb["min_y"] - margin,
                "max_x": sb["max_x"] + margin,
                "max_y": sb["max_y"] + margin,
            }
            for sb in blocking_bboxes
        ]

        # ------------------------------------------------------------------
        # prefer_near centre (from static_bboxes)
        # ------------------------------------------------------------------
        prefer_cx: float | None = None
        prefer_cy: float | None = None
        if prefer_near_ref:
            for sb in static_bboxes:
                if sb["ref"] == prefer_near_ref:
                    prefer_cx = (sb["min_x"] + sb["max_x"]) / 2.0
                    prefer_cy = (sb["min_y"] + sb["max_y"]) / 2.0
                    break

        # ------------------------------------------------------------------
        # Scan grid — ensure candidate courtyard stays inside board bounds
        # ------------------------------------------------------------------
        scan_min_x = bounds["min_x"] - fp_off_min_x
        scan_max_x = bounds["max_x"] - fp_off_max_x
        scan_min_y = bounds["min_y"] - fp_off_min_y
        scan_max_y = bounds["max_y"] - fp_off_max_y

        # Snap scan start to grid
        def _snap_up(v: float) -> float:
            return math.ceil(v / _GRID_MM) * _GRID_MM

        def _snap_down(v: float) -> float:
            return math.floor(v / _GRID_MM) * _GRID_MM

        scan_min_x = _snap_up(scan_min_x)
        scan_min_y = _snap_up(scan_min_y)
        scan_max_x = _snap_down(scan_max_x)
        scan_max_y = _snap_down(scan_max_y)

        if scan_min_x > scan_max_x or scan_min_y > scan_max_y:
            return {
                "candidates": [],
                "board_bounds": {k: round(v, 4) for k, v in bounds.items()},
                "footprint_size": {
                    "width": round(fp_width, 4),
                    "height": round(fp_height, 4),
                },
                "search_grid_mm": _GRID_MM,
                "note": "Board area too small for this footprint size.",
            }

        valid: list[dict[str, Any]] = []
        x = scan_min_x
        while x <= scan_max_x + 1e-9:
            y = scan_min_y
            while y <= scan_max_y + 1e-9:
                candidate_bbox = {
                    "min_x": x + fp_off_min_x,
                    "min_y": y + fp_off_min_y,
                    "max_x": x + fp_off_max_x,
                    "max_y": y + fp_off_max_y,
                }
                if not any(_bboxes_overlap(candidate_bbox, ib) for ib in inflated_bboxes):
                    entry: dict[str, Any] = {"x": round(x, 4), "y": round(y, 4)}
                    if prefer_cx is not None and prefer_cy is not None:
                        entry["distance_mm"] = round(math.hypot(x - prefer_cx, y - prefer_cy), 4)
                    valid.append(entry)
                y = round(y + _GRID_MM, 9)
            x = round(x + _GRID_MM, 9)

        # Sort: by distance when prefer given, else top-left first
        if prefer_cx is not None:
            valid.sort(key=lambda e: e.get("distance_mm", 0.0))
        else:
            valid.sort(key=lambda e: (e["y"], e["x"]))

        candidates = [
            {**entry, "rank": rank} for rank, entry in enumerate(valid[:max_candidates], start=1)
        ]

        return {
            "candidates": candidates,
            "board_bounds": {k: round(v, 4) for k, v in bounds.items()},
            "footprint_size": {
                "width": round(fp_width, 4),
                "height": round(fp_height, 4),
            },
            "search_grid_mm": _GRID_MM,
        }
