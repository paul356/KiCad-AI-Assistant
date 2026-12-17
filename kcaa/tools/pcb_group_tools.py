"""
PCB component group management and batch placement tools.

Groups are stored as a ``placement_group`` property on each footprint,
so group assignments persist in the .kicad_pcb file and are visible in
the KiCad GUI's footprint properties dialog.

Workflow:
  1. ``assign_footprints_to_group`` — tag footprints with a group name (batch).
  2. ``list_footprint_groups``      — inspect all groups on the board.
  3. ``get_footprint_group``        — details for one group (members, bbox, anchor).
  4. ``score_footprint_group``      — intra-group HPWL quality metric.
  5. ``move_footprint_group``       — translate a group as a rigid unit.
  6. ``rotate_footprint_group``     — rotate a group around its anchor.

Board-wide automatic placement is no longer a group operation: use
``place_components_analytic`` (``kcaa.placement``), which optimizes the
shared objective and legalizes the whole board.

PCB coordinate convention: mm, +X right, +Y down; file rotation is
CCW-positive on screen (KiCad convention: 0=right, 90=up).
"""

import logging
import math
from typing import Any

from fastmcp import Context, FastMCP

from kcaa.tools.pcb_placement_helpers import (
    _GRID_MM,
    _TIER_NAMES,
    _classify_footprint,
    _compute_group_hpwl,
    find_collisions,
)
from kcaa.utils.pcb_board_utils import get_fp_courtyard_bbox
from kcaa.utils.pcb_footprint_utils import (
    find_footprint,
    get_fp_at,
    get_fp_layer,
    get_fp_property,
    set_fp_at,
    upsert_fp_property,
)
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

log = logging.getLogger(__name__)

# KiCad footprint property key used to store the group assignment.
_GROUP_PROPERTY = "placement_group"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _iter_footprints(data: list[Any]):
    """Yield each footprint S-expression node from the parsed PCB tree."""
    for item in data:
        if isinstance(item, list) and len(item) > 0 and _sym(item[0]) == "footprint":
            yield item


def _fp_pad_count(fp_node: list[Any]) -> int:
    """Return the number of pad nodes in a footprint."""
    return sum(
        1 for sub in fp_node if isinstance(sub, list) and len(sub) >= 4 and _sym(sub[0]) == "pad"
    )


def _get_group_members(data: list[Any], group_name: str) -> list[dict[str, Any]]:
    """Return footprint info dicts for all members of *group_name*."""
    members = []
    for fp in _iter_footprints(data):
        if get_fp_property(fp, _GROUP_PROPERTY) == group_name:
            ref = get_fp_property(fp, "Reference") or ""
            value = get_fp_property(fp, "Value") or ""
            x, y, rot = get_fp_at(fp)
            layer = get_fp_layer(fp) or ""
            pad_count = _fp_pad_count(fp)
            members.append(
                {
                    "reference": ref,
                    "value": value,
                    "x": x,
                    "y": y,
                    "rotation": rot,
                    "layer": layer,
                    "pad_count": pad_count,
                    "tier": _classify_footprint(ref, pad_count, value),
                    "tier_name": _TIER_NAMES.get(
                        _classify_footprint(ref, pad_count, value), "unknown"
                    ),
                }
            )
    return members


def _find_anchor(members: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the member with the lowest (highest-priority) tier.

    Ties are broken by reference string sort order (stable, deterministic).
    Returns ``None`` if *members* is empty.
    """
    if not members:
        return None
    return min(members, key=lambda m: (m["tier"], m["reference"]))


# ---------------------------------------------------------------------------
# Grid-based layout helpers
# ---------------------------------------------------------------------------


def _is_ground_net(net: str) -> bool:
    """Return True when *net* is a ground net (GND in the name, case-insensitive)."""
    return "GND" in net.upper()


def _get_edge_normal_direction(
    pad_x: float, pad_y: float, courtyard: dict[str, float] | None
) -> tuple[float, float]:
    """Classify pad to nearest courtyard edge and return unit normal direction.

    For elongated connectors (e.g. long double-row DIN), this ensures all pads
    in the same column/row get the same directional preference, creating better
    clustering than using raw pad positions.

    Args:
        pad_x, pad_y: Pad position relative to footprint center
        courtyard: Bounding box dict with keys min_x, max_x, min_y, max_y

    Returns:
        Unit vector pointing away from the nearest edge:
        LEFT edge   → (-1, 0)
        RIGHT edge  → (+1, 0)
        ABOVE edge  → (0, -1)
        BELOW edge  → (0, +1)

    If courtyard is None, falls back to raw pad position (normalized).
    """
    if courtyard is None:
        # No courtyard: use raw pad direction
        dist = math.sqrt(pad_x * pad_x + pad_y * pad_y)
        if dist < 0.001:
            return (1.0, 0.0)  # Default to RIGHT
        return (pad_x / dist, pad_y / dist)

    # Calculate distance to each courtyard edge
    dist_to_left = abs(pad_x - courtyard["min_x"])
    dist_to_right = abs(pad_x - courtyard["max_x"])
    dist_to_top = abs(pad_y - courtyard["min_y"])
    dist_to_bottom = abs(pad_y - courtyard["max_y"])

    # Find nearest edge
    min_dist = min(dist_to_left, dist_to_right, dist_to_top, dist_to_bottom)

    if min_dist == dist_to_left:
        return (-1.0, 0.0)  # LEFT edge
    elif min_dist == dist_to_right:
        return (+1.0, 0.0)  # RIGHT edge
    elif min_dist == dist_to_top:
        return (0.0, -1.0)  # ABOVE edge
    else:
        return (0.0, +1.0)  # BELOW edge


def _generate_grid_candidates(
    radius_mm: float,
    center_x: float = 0.0,
    center_y: float = 0.0,
    prefer_direction: tuple[float, float] | None = None,
    anchor_pad_size: tuple[float, float] | None = None,
    member_pad_offset: tuple[float, float] | None = None,
    member_pad_size: tuple[float, float] | None = None,
) -> list[tuple[float, float]]:
    """Return all _GRID_MM-spaced positions within *radius_mm* of the origin,
    sorted to minimize edge-to-edge routing distance between pads.

    When prefer_direction is provided, candidates are scored by the actual
    edge-to-edge routing distance, NOT centroid-to-centroid. We route from
    the facing edges of the two pads:

    - If member pad is RIGHT of anchor: anchor.right_edge → member.left_edge
    - If member pad is LEFT of anchor: anchor.left_edge → member.right_edge
    - If member pad is BELOW anchor: anchor.bottom_edge → member.top_edge
    - If member pad is ABOVE anchor: anchor.top_edge → member.bottom_edge

    This gives the true minimum routing length between the pad edges, accounting
    for the rectangular extents of both pads in the actual routing direction.

    Callers are responsible for skipping the anchor position (0, 0) if it
    must not be used as a placement target.

    Args:
        radius_mm: Search radius around the board origin in mm.
        center_x: X coordinate of the sort centre (anchor-relative, mm).
            Pass the X position of the connecting anchor pad so that
            candidates nearest that pad are tried first.
        center_y: Y coordinate of the sort centre (anchor-relative, mm).
        prefer_direction: Optional (dx, dy) vector pointing to anchor pad.
            Candidates in this direction are strongly prioritized.
        anchor_pad_size: Optional (width, height) of the anchor pad in mm.
            Used to calculate edge positions.
        member_pad_offset: Optional (lx, ly) local offset of the member pad
            from the footprint center. Used to calculate where the member
            pad would actually be placed.
        member_pad_size: Optional (width, height) of the member pad in mm.
            Used to calculate edge positions.

    Returns:
        List of (x, y) tuples on the _GRID_MM grid, sorted by edge-to-edge
        routing distance between the pads.
    """
    steps = int(math.ceil(radius_mm / _GRID_MM))
    candidates: list[tuple[float, float, float]] = []

    # Normalize preferred direction if provided
    prefer_dx, prefer_dy = 0.0, 0.0
    if prefer_direction:
        mag = math.hypot(prefer_direction[0], prefer_direction[1])
        if mag > 0.01:
            prefer_dx = prefer_direction[0] / mag
            prefer_dy = prefer_direction[1] / mag

    for row in range(-steps, steps + 1):
        for col in range(-steps, steps + 1):
            x = round(col * _GRID_MM, 9)
            y = round(row * _GRID_MM, 9)
            dx = x - center_x
            dy = y - center_y
            dist_sq = dx * dx + dy * dy

            # Calculate directional score if prefer_direction provided
            if prefer_direction and mag > 0.01:
                # Member pad position (where it would be at this candidate)
                if member_pad_offset:
                    member_pad_cx = x + member_pad_offset[0]
                    member_pad_cy = y + member_pad_offset[1]
                else:
                    member_pad_cx, member_pad_cy = x, y

                # Anchor pad position (from prefer_direction, which is anchor_pad_cx, anchor_pad_cy)
                anchor_pad_cx = prefer_direction[0]
                anchor_pad_cy = prefer_direction[1]

                # Calculate edge-to-edge routing distance
                # We route from the facing edges, not from centroids

                # Get pad dimensions (default to 0 if not provided)
                aw = anchor_pad_size[0] if anchor_pad_size else 0.0
                ah = anchor_pad_size[1] if anchor_pad_size else 0.0
                mw = member_pad_size[0] if member_pad_size else 0.0
                mh = member_pad_size[1] if member_pad_size else 0.0

                # Calculate distances between edges
                # Horizontal distance: distance between left/right edges
                if member_pad_cx >= anchor_pad_cx:
                    # Member is to the RIGHT of anchor
                    # Connect anchor RIGHT edge to member LEFT edge
                    horiz_dist = (member_pad_cx - mw / 2) - (anchor_pad_cx + aw / 2)
                else:
                    # Member is to the LEFT of anchor
                    # Connect anchor LEFT edge to member RIGHT edge
                    horiz_dist = (anchor_pad_cx - aw / 2) - (member_pad_cx + mw / 2)

                # Vertical distance: distance between top/bottom edges
                if member_pad_cy >= anchor_pad_cy:
                    # Member is BELOW anchor (remember +Y is down)
                    # Connect anchor BOTTOM edge to member TOP edge
                    vert_dist = (member_pad_cy - mh / 2) - (anchor_pad_cy + ah / 2)
                else:
                    # Member is ABOVE anchor
                    # Connect anchor TOP edge to member BOTTOM edge
                    vert_dist = (anchor_pad_cy - ah / 2) - (member_pad_cy + mh / 2)

                # The effective routing distance is the larger of the two
                # (We need to route in both directions if both are positive)
                # If either is negative, pads overlap in that dimension
                horiz_dist = max(0.0, horiz_dist)
                vert_dist = max(0.0, vert_dist)

                # Use Euclidean distance for diagonal routing
                # (Manhattan distance would be horiz_dist + vert_dist)
                effective_dist = math.sqrt(horiz_dist * horiz_dist + vert_dist * vert_dist)

                # Apply directional preference: favor positions in same direction as anchor pad
                # Calculate direction from anchor origin to member pad
                member_dist = math.sqrt(
                    member_pad_cx * member_pad_cx + member_pad_cy * member_pad_cy
                )
                if member_dist > 0.001:
                    # Normalized direction to member pad
                    member_dir_x = member_pad_cx / member_dist
                    member_dir_y = member_pad_cy / member_dist

                    # Dot product with preferred direction (already normalized earlier)
                    # prefer_dx, prefer_dy are normalized direction to anchor pad
                    dot = member_dir_x * prefer_dx + member_dir_y * prefer_dy

                    # Map dot product [-1, 1] to multiplier [1.5, 0.7]
                    # dot = +1 (same direction): multiplier = 0.7 (30% discount)
                    # dot =  0 (perpendicular): multiplier = 1.1 (10% penalty)
                    # dot = -1 (opposite): multiplier = 1.5 (50% penalty)
                    direction_multiplier = 1.1 - 0.4 * dot

                    effective_dist = effective_dist * direction_multiplier

                # Use effective distance as primary sort key
                score = (effective_dist * effective_dist, dist_sq)
            else:
                score = (dist_sq, 0.0)

            candidates.append((x, y, score[0], score[1]))

    # Sort by effective distance (directional), then absolute distance (tie-breaker)
    candidates.sort(key=lambda c: (c[2], c[3]))
    return [(c[0], c[1]) for c in candidates]


def _choose_rotation_for_connection(
    member_pad_lx: float,
    member_pad_ly: float,
    anchor_pad_cx: float,
    anchor_pad_cy: float,
    anchor_bbox: dict[str, float] | None,
    member_footprint: list[Any] | None = None,
) -> tuple[float, float, float]:
    """Determine rotation that places member component body OUTSIDE anchor courtyard.

    Strategy:
    1. Determine which direction the anchor_pad is from anchor center (0, 0)
    2. Choose rotation so member pad faces that direction
    3. Calculate ideal footprint center that clears anchor courtyard (considering member courtyard)
    4. Derive ideal pad position from ideal footprint center
    5. Return (rotation, ideal_pad_x, ideal_pad_y)

    This ensures the component body extends AWAY from the anchor and fully clears its courtyard.
    """
    if not anchor_bbox:
        # No courtyard - place at anchor pad with 0° rotation
        return 0.0, anchor_pad_cx, anchor_pad_cy

    # Determine which direction the anchor pad is from anchor center
    # This tells us which SIDE of the anchor the pad is on
    angle_from_center = math.degrees(math.atan2(anchor_pad_cy, anchor_pad_cx))

    # Normalize to [0, 360) and round to nearest 90°
    direction_90 = round(angle_from_center / 90) * 90
    direction_90 = direction_90 % 360

    # Calculate pad angle at 0° rotation
    pad_angle_0 = math.degrees(math.atan2(member_pad_ly, member_pad_lx))

    # Determine rotation and target angle based on direction
    gap = 1.0  # mm clearance outside courtyard

    if direction_90 == 0:  # Anchor pad on RIGHT side
        # Place member to RIGHT, pad faces LEFT (180°)
        target_angle = 180.0
    elif direction_90 == 180:  # Anchor pad on LEFT side
        # Place member to LEFT, pad faces RIGHT (0°)
        target_angle = 0.0
    elif direction_90 == 90:  # Anchor pad on BOTTOM side (+Y down)
        # Place member below, pad faces UP (270°)
        target_angle = 270.0
    else:  # direction_90 == 270, Anchor pad on TOP side
        # Place member above, pad faces DOWN (90°)
        target_angle = 90.0

    # Calculate rotation needed
    needed_rotation = target_angle - pad_angle_0
    best_rot = round(needed_rotation / 90) * 90
    best_rot = best_rot % 360

    # Get member courtyard at this rotation to calculate clearances
    member_cy_half_width = 0.0
    member_cy_half_height = 0.0
    if member_footprint:
        member_bbox = get_fp_courtyard_bbox(member_footprint, 0.0, 0.0, best_rot)
        if member_bbox:
            member_cy_half_width = (member_bbox["max_x"] - member_bbox["min_x"]) / 2.0
            member_cy_half_height = (member_bbox["max_y"] - member_bbox["min_y"]) / 2.0

    # Calculate ideal FOOTPRINT CENTER that clears anchor courtyard
    # For horizontal (RIGHT/LEFT) placement, only move in X to clear
    # For vertical (TOP/BOTTOM) placement, only move in Y to clear
    if direction_90 == 0:  # RIGHT side
        ideal_fp_cx = anchor_bbox["max_x"] + gap + member_cy_half_width
        ideal_fp_cy = anchor_pad_cy  # Match anchor pad Y position
    elif direction_90 == 180:  # LEFT side
        ideal_fp_cx = anchor_bbox["min_x"] - gap - member_cy_half_width
        ideal_fp_cy = anchor_pad_cy  # Match anchor pad Y position
    elif direction_90 == 90:  # BOTTOM side
        ideal_fp_cx = anchor_pad_cx  # Match anchor pad X position
        ideal_fp_cy = anchor_bbox["max_y"] + gap + member_cy_half_height
    else:  # TOP side (direction_90 == 270)
        ideal_fp_cx = anchor_pad_cx  # Match anchor pad X position
        ideal_fp_cy = anchor_bbox["min_y"] - gap - member_cy_half_height

    # Convert ideal footprint center to ideal pad position
    # Y-down CCW rotation: x' = x*cos + y*sin, y' = -x*sin + y*cos
    rot_rad = math.radians(best_rot)
    rotated_pad_lx = member_pad_lx * math.cos(rot_rad) + member_pad_ly * math.sin(rot_rad)
    rotated_pad_ly = -member_pad_lx * math.sin(rot_rad) + member_pad_ly * math.cos(rot_rad)
    ideal_pad_x = ideal_fp_cx + rotated_pad_lx
    ideal_pad_y = ideal_fp_cy + rotated_pad_ly

    return best_rot, ideal_pad_x, ideal_pad_y


def _choose_rotation_for_grid(
    mfp: list[Any],
    cx: float,
    cy: float,
    base_rot: float,
    connecting_pairs: list[tuple[float, float, float, float, float, float]],
) -> float:
    """Calculate the rotation that orients connecting pad(s) toward anchor pad(s).

    **Goal**: Orient the component so its connecting pad(s) face toward the
    anchor pad(s) they connect to, minimizing track length.

    **Algorithm**:
    1. For the primary connecting pad, calculate the direction from component
       position to its anchor pad target.
    2. Calculate which rotation (0°, 90°, 180°, or 270°) best aligns the
       pad's direction with the target direction.
    3. For components with multiple pads, use the first connecting pair.

    Args:
        mfp: Footprint S-expression node (unused, kept for compatibility).
        cx: Candidate X position (anchor-relative, mm).
        cy: Candidate Y position (anchor-relative, mm).
        base_rot: Component's current rotation (degrees, used if no connections).
        connecting_pairs: List of (lx, ly, ax, ay, aw, ah, mw, mh) tuples where
            lx,ly are member pad local coordinates, ax,ay are anchor pad
            coordinates. Empty for unconnected members.

    Returns:
        Rotation in degrees (one of 0, 90, 180, 270) that orients the
        connecting pad toward its anchor pad.
    """
    # If no connecting pads, use base rotation
    if not connecting_pairs:
        return 0

    # Use the first connecting pair (primary connection)
    lx, ly, ax, ay, _, _, _, _ = connecting_pairs[0]

    # Direction from component position to anchor pad
    target_dx = ax - cx
    target_dy = ay - cy

    # Angle from component center to anchor pad
    target_angle = math.degrees(math.atan2(target_dy, target_dx))

    # Current angle of the pad at 0° rotation
    pad_angle = math.degrees(math.atan2(ly, lx))

    # Rotation needed to align pad with target
    needed_rotation = target_angle - pad_angle

    # Round to nearest 90° and normalize to [0, 360)
    best_rot = round(needed_rotation / 90) * 90
    best_rot = best_rot % 360

    return best_rot


def _rotate_layout(
    layout: list[dict[str, Any]],
    angle_deg: float,
) -> list[dict[str, Any]]:
    """Return a copy of *layout* with all positions rotated by *angle_deg*.

    Rotation is CCW-positive on screen (KiCad convention), around the
    origin (0, 0).  The ``rotation`` field of each entry is incremented by
    *angle_deg*.  The input list is not mutated.

    Args:
        layout: List of placement dicts with ``ref``, ``dx``, ``dy``,
            ``rotation`` keys.
        angle_deg: Rotation in degrees, CCW-positive on screen.

    Returns:
        New list with rotated positions and updated ``rotation`` fields.
    """
    theta = math.radians(angle_deg)
    cos_t = math.cos(theta)
    sin_t = math.sin(theta)
    result = []
    for entry in layout:
        new_entry = dict(entry)
        x, y = entry["dx"], entry["dy"]
        new_entry["dx"] = x * cos_t + y * sin_t
        new_entry["dy"] = -x * sin_t + y * cos_t
        new_entry["rotation"] = (entry["rotation"] + angle_deg) % 360.0
        result.append(new_entry)
    return result


# ---------------------------------------------------------------------------
# MCP tool registration
# ---------------------------------------------------------------------------


def register_pcb_group_tools(mcp: FastMCP) -> None:
    """Register PCB component group management and placement tools."""

    @mcp.tool()
    async def assign_footprints_to_group(
        pcb_path: str,
        references: list[str],
        group_name: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Assign a list of footprints to a named placement group.

        The group name is stored as the ``placement_group`` property on
        each footprint, so it persists in the .kicad_pcb file.  If a
        footprint is already in a different group it is reassigned.
        Pass ``group_name=""`` to remove a footprint from any group.

        A .kicad_pcb.bak backup is created before writing.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            references: List of footprint reference designators.
            group_name: Name for the group (e.g. ``"power_supply"``).

        Returns:
            dict with assigned, not_found, group_name, backup_path.
        """
        data = load_pcb(pcb_path)
        assigned: list[str] = []
        not_found: list[str] = []

        for ref in references:
            try:
                fp = find_footprint(data, ref)
            except KeyError:
                not_found.append(ref)
                continue
            upsert_fp_property(fp, _GROUP_PROPERTY, group_name, hidden=True)
            assigned.append(ref)

        if not assigned:
            return {
                "error": "No matching footprints found.",
                "not_found": not_found,
            }

        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}

        return {
            "group_name": group_name,
            "assigned": assigned,
            "not_found": not_found,
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }

    @mcp.tool()
    async def list_footprint_groups(
        pcb_path: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List all placement groups defined on the PCB board.

        Returns one entry per unique ``placement_group`` property value,
        with the member count, anchor reference, and approximate bounding
        box for each group.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.

        Returns:
            dict with ``groups`` (list of group summaries) and
            ``ungrouped_count`` (footprints without a group assignment).
        """
        data = load_pcb(pcb_path)

        groups_map: dict[str, list[dict]] = {}
        ungrouped = 0

        for fp in _iter_footprints(data):
            ref = get_fp_property(fp, "Reference") or ""
            value = get_fp_property(fp, "Value") or ""
            group_name = get_fp_property(fp, _GROUP_PROPERTY) or ""
            x, y, rot = get_fp_at(fp)
            layer = get_fp_layer(fp) or ""
            pad_count = _fp_pad_count(fp)

            if not group_name:
                ungrouped += 1
                continue

            member = {
                "reference": ref,
                "value": value,
                "x": x,
                "y": y,
                "layer": layer,
                "pad_count": pad_count,
                "tier": _classify_footprint(ref, pad_count, value),
            }
            groups_map.setdefault(group_name, []).append(member)

        groups = []
        for gname, members in sorted(groups_map.items()):
            anchor = _find_anchor(members)
            xs = [m["x"] for m in members]
            ys = [m["y"] for m in members]
            groups.append(
                {
                    "group_name": gname,
                    "member_count": len(members),
                    "anchor_ref": anchor["reference"] if anchor else None,
                    "members": [m["reference"] for m in members],
                    "bbox": {
                        "min_x": round(min(xs), 3),
                        "min_y": round(min(ys), 3),
                        "max_x": round(max(xs), 3),
                        "max_y": round(max(ys), 3),
                    },
                }
            )

        return {
            "groups": groups,
            "group_count": len(groups),
            "ungrouped_count": ungrouped,
        }

    @mcp.tool()
    async def get_footprint_group(
        pcb_path: str,
        group_name: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Get detailed information about a specific placement group.

        Returns the full member list with positions, the identified anchor
        (highest-priority member), and the group's approximate bounding box.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            group_name: Name of the group to inspect.

        Returns:
            dict with group_name, anchor_ref, members (detailed), bbox.
        """
        data = load_pcb(pcb_path)
        members = _get_group_members(data, group_name)

        if not members:
            return {"error": f"Group '{group_name}' not found or is empty."}

        anchor = _find_anchor(members)
        xs = [m["x"] for m in members]
        ys = [m["y"] for m in members]

        return {
            "group_name": group_name,
            "anchor_ref": anchor["reference"] if anchor else None,
            "member_count": len(members),
            "members": members,
            "bbox": {
                "min_x": round(min(xs), 3),
                "min_y": round(min(ys), 3),
                "max_x": round(max(xs), 3),
                "max_y": round(max(ys), 3),
            },
        }

    @mcp.tool()
    async def score_footprint_group(
        pcb_path: str,
        group_name: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Compute the intra-group placement quality for a named group.

        Calculates the Half-Perimeter Wirelength (HPWL) using only the pads
        of group members, for nets where at least two group members share the
        net.  Lower is better — it measures how efficiently the group's
        members are arranged relative to each other, independent of external
        connections.

        Also reports the mean distance between each member and the group
        centroid as a spread metric.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            group_name: Name of the group to score.

        Returns:
            dict with group_name, intra_hpwl_mm, mean_spread_mm,
            member_count, anchor_ref.
        """
        data = load_pcb(pcb_path)
        members = _get_group_members(data, group_name)

        if not members:
            return {"error": f"Group '{group_name}' not found or is empty."}

        refs = {m["reference"] for m in members}
        intra_hpwl = _compute_group_hpwl(data, refs)

        # Mean distance from each member to the group centroid
        cx = sum(m["x"] for m in members) / len(members)
        cy = sum(m["y"] for m in members) / len(members)
        mean_spread = sum(math.hypot(m["x"] - cx, m["y"] - cy) for m in members) / len(members)

        anchor = _find_anchor(members)
        return {
            "group_name": group_name,
            "intra_hpwl_mm": round(intra_hpwl, 2),
            "mean_spread_mm": round(mean_spread, 2),
            "member_count": len(members),
            "anchor_ref": anchor["reference"] if anchor else None,
        }

    @mcp.tool()
    async def move_footprint_group(
        pcb_path: str,
        group_name: str,
        anchor_x: float,
        anchor_y: float,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Translate a placed group as a rigid unit to a new anchor position.

        All group members are translated by the same delta that moves the
        anchor from its current position to (anchor_x, anchor_y).  The
        relative layout of members within the group is preserved exactly.

        Inter-group collisions are checked before writing.

        A .kicad_pcb.bak backup is created before writing.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            group_name: Name of the group to move.
            anchor_x: Target X position for the anchor in mm.
            anchor_y: Target Y position for the anchor in mm.

        Returns:
            group_name, anchor_ref, anchor_position, moved_count,
            inter_group_collisions (if any), backup_path.
        """
        data = load_pcb(pcb_path)
        members = _get_group_members(data, group_name)

        if not members:
            return {
                "error": (
                    f"Group '{group_name}' has no members. "
                    "Use assign_footprints_to_group to add footprints first."
                )
            }

        anchor = _find_anchor(members)
        delta_x = float(anchor_x) - anchor["x"]
        delta_y = float(anchor_y) - anchor["y"]

        proposals = [
            (m["reference"], m["x"] + delta_x, m["y"] + delta_y, m["rotation"]) for m in members
        ]

        collisions = find_collisions(data, proposals, check_within_group=False)
        if collisions:
            return {
                "error": (
                    "Inter-group collision detected; group was NOT moved. "
                    "Use move_footprint_group with a different target position."
                ),
                "inter_group_collisions": [
                    {"ref": c["ref"], "overlapping_with": c["overlapping_with"]} for c in collisions
                ],
                "group_name": group_name,
            }

        for ref, x, y, rot in proposals:
            fp = find_footprint(data, ref)
            set_fp_at(fp, x, y, rot)

        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}

        return {
            "group_name": group_name,
            "anchor_ref": anchor["reference"],
            "anchor_position": {"x": float(anchor_x), "y": float(anchor_y)},
            "moved_count": len(members),
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }

    @mcp.tool()
    async def rotate_footprint_group(
        pcb_path: str,
        group_name: str,
        rotation_delta: float,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Rotate a placed group as a rigid unit around its anchor.

        All member positions are rotated around the current anchor position
        using the rigid-body rotation formula.  Each member's own rotation
        is also incremented by rotation_delta so parts keep their board
        orientation.

        Positive angles rotate the group counter-clockwise on screen,
        matching KiCad's CCW-positive file-angle convention.  Member
        rotations INCREMENT by delta so parts keep their board
        orientation relative to the group.  Inter-group collisions are
        checked before writing.

        A .kicad_pcb.bak backup is created before writing.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            group_name: Name of the group to rotate.
            rotation_delta: Rotation in degrees (counter-clockwise on screen,
                KiCad file convention) to apply to the group.  E.g. 90
                rotates the whole group 90° CCW around the anchor.

        Returns:
            group_name, anchor_ref, rotation_delta, rotated_count,
            inter_group_collisions (if any), backup_path.
        """
        data = load_pcb(pcb_path)
        members = _get_group_members(data, group_name)

        if not members:
            return {
                "error": (
                    f"Group '{group_name}' has no members. "
                    "Use assign_footprints_to_group to add footprints first."
                )
            }

        anchor = _find_anchor(members)
        anchor_ref = anchor["reference"]
        ax, ay = anchor["x"], anchor["y"]

        # PCB screen coords: +X right, +Y down.  Rotate counter-clockwise on
        # screen (KiCad file convention): (dx, dy) → (dx·cos + dy·sin,
        # −dx·sin + dy·cos).  Member file rotations increment by the same
        # delta so the group stays rigid.
        theta = math.radians(rotation_delta)
        cos_t = math.cos(theta)
        sin_t = math.sin(theta)

        proposals = []
        for m in members:
            # Component orientations INCREMENT by rotation_delta (CCW file angles),
            # matching the CCW position sweep, so each part keeps its
            # orientation relative to the group's local frame (e.g. USB-C
            # pads continue facing the resistors they connect to).
            #
            # Example: Component at 0° pointing RIGHT, group rotates 90° CCW
            #   - Position moves from RIGHT to ABOVE the anchor
            #   - Orientation: 0° + 90° = 90° = component now points UP
            #   - Result: component still points toward anchor (relative
            #     orientation preserved)
            new_rot = (m["rotation"] + rotation_delta) % 360.0
            if m["reference"] == anchor_ref:
                proposals.append((anchor_ref, ax, ay, new_rot))
            else:
                dx = m["x"] - ax
                dy = m["y"] - ay
                new_x = round(ax + dx * cos_t + dy * sin_t, 9)
                new_y = round(ay - dx * sin_t + dy * cos_t, 9)
                proposals.append((m["reference"], new_x, new_y, new_rot))

        collisions = find_collisions(data, proposals, check_within_group=False)
        if collisions:
            return {
                "error": (
                    "Inter-group collision detected; group was NOT rotated. "
                    "Try a different rotation_delta or move the group first."
                ),
                "inter_group_collisions": [
                    {"ref": c["ref"], "overlapping_with": c["overlapping_with"]} for c in collisions
                ],
                "group_name": group_name,
            }

        for ref, x, y, rot in proposals:
            fp = find_footprint(data, ref)
            set_fp_at(fp, x, y, rot)

        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}

        return {
            "group_name": group_name,
            "anchor_ref": anchor_ref,
            "rotation_delta": rotation_delta,
            "rotated_count": len(members),
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }
