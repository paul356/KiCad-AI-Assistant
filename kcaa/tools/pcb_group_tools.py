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
``start_placement_job`` (which drives ``kcaa.placement``), optimizing the
shared objective and legalizing the whole board.

PCB coordinate convention: mm, +X right, +Y down; file rotation is
CCW-positive on screen (KiCad convention: 0=right, 90=up).
"""

import logging
import math
from typing import Any

from fastmcp import Context, FastMCP

from kcaa.tools.pcb_placement_helpers import (
    _TIER_NAMES,
    _classify_footprint,
    _compute_group_hpwl,
    find_collisions,
)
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
