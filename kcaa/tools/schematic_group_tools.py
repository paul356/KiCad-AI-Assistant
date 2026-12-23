"""
Schematic symbol group management tools.

Groups are stored as a ``placement_group`` property on each symbol, so group
assignments persist in the .kicad_sch file and are visible in the KiCad GUI's
symbol properties dialog.  Use these tools to tag symbols, then plan and
apply flow-aware placement with ``schematic_plan_placement`` and
``schematic_apply_placement_plan``.

Workflow:
  1. ``assign_symbols_to_group`` — tag symbols with a group name (batch).
  2. ``list_symbol_groups``      — inspect all groups on the schematic.
  3. ``get_symbol_group``        — details for one group (members, bbox, anchor).

Schematic coordinate convention: mm, +X right, +Y down; file rotation is
CCW-positive on screen (KiCad convention, 0=right, 90=up).
"""

import logging
from typing import Any

from fastmcp import Context, FastMCP
import sexpdata

logger = logging.getLogger(__name__)

from kcaa.tools.symbol_edit_tools import _find_property_by_name
from kcaa.utils.netlist_parser import SchematicParser
from kcaa.utils.schematic_sexp_utils import save_schematic
from kcaa.utils.skip_compat import safe_schematic

log = logging.getLogger(__name__)

# KiCad symbol property key used to store the group assignment.
_GROUP_PROPERTY = "placement_group"

# ---------------------------------------------------------------------------
# Property helpers
# ---------------------------------------------------------------------------


def _get_sym_property(sym: Any, name: str) -> str | None:
    """Return the value of a named property on a symbol, or None."""
    prop = _find_property_by_name(sym, name)
    if prop is not None:
        try:
            val = prop.value
            return str(val) if val is not None else None
        except AttributeError:
            return None
    return None


def _set_sym_property(sym: Any, name: str, value: str) -> None:
    """Set a property on a symbol, creating it if absent.

    If the property does not exist it is cloned from the ``Value`` property
    to get the correct structure (at, effects).  Non-standard properties
    (anything other than Reference / Value) are hidden by default.
    """
    existing = _find_property_by_name(sym, name)
    if existing is not None:
        existing.value = value
        return

    # Clone the Value property to get correct structure.
    try:
        new_prop = sym.property.Value.clone()
        new_prop.name = name
        new_prop.value = value
    except (AttributeError, RuntimeError, TypeError) as exc:
        logger.debug("set property %r failed: %s", name, exc)
        return

    # Non-standard properties are hidden by default in KiCad.
    if name not in ("Reference", "Value"):
        raw_tree = new_prop._pv._tree
        for child in raw_tree:
            if (
                isinstance(child, list)
                and len(child) >= 1
                and isinstance(child[0], sexpdata.Symbol)
                and child[0].value() == "effects"
            ):
                child.append([sexpdata.Symbol("hide"), sexpdata.Symbol("yes")])
                break


def _delete_sym_property(sym: Any, name: str) -> bool:
    """Delete a property from a symbol.  Returns True if deleted.

    Raises if the underlying kipy delete operation fails, matching the
    behaviour of the same ``prop._pv.delete()`` call in
    :func:`symbol_edit_tools.delete_symbol_property`.
    """
    prop = _find_property_by_name(sym, name)
    if prop is not None:
        try:
            prop._pv.delete()
            return True
        except (AttributeError, RuntimeError, TypeError) as exc:
            logger.debug("delete property %r failed: %s", name, exc)
    return False


# ---------------------------------------------------------------------------
# Symbol iteration and basic info
# ---------------------------------------------------------------------------


def _iter_symbols(sch: Any):
    """Yield each symbol object from the parsed schematic."""
    try:
        yield from sch.symbol
    except AttributeError:
        pass


def _get_sym_pin_count(sym: Any) -> int:
    """Return the number of pins on a symbol."""
    try:
        pins = sym.pins
        return len(pins) if pins is not None else 0
    except AttributeError:
        return 0


def _get_sym_at(sym: Any) -> tuple[float, float, float]:
    """Return (x, y, rotation) of a symbol, or (0, 0, 0) on failure."""
    try:
        at_val = sym.at.value
        return (float(at_val[0]), float(at_val[1]), float(at_val[2]) if len(at_val) > 2 else 0.0)
    except (AttributeError, IndexError, TypeError, ValueError):
        return (0.0, 0.0, 0.0)


def _get_sym_body_bbox(sym: Any, geometry: dict[str, Any]) -> dict[str, float] | None:
    """Return the union body_bbox of a symbol's reference from *geometry*.

    The netlist stores one body_bbox per unit; the union is the occupied
    region of the whole multi-unit symbol. Returns None if no unit has a
    bbox.
    """
    try:
        ref = _get_sym_property(sym, "Reference")
    except Exception:
        return None
    if not ref:
        return None
    comp = (geometry.get("components") or {}).get(ref)
    if comp:
        from kcaa.utils.netlist_parser import component_body_bbox

        return component_body_bbox(comp)
    return None


# ---------------------------------------------------------------------------
# Group member helpers
# ---------------------------------------------------------------------------


def _get_group_members(sch: Any, schematic_path: str, group_name: str) -> list[dict[str, Any]]:
    """Return detailed info dicts for all symbols in *group_name*.

    Geometry only: group membership, bboxes and scoring never read net
    membership, so these tools keep working without a KiCad installation.
    """
    geometry = SchematicParser(schematic_path).parse_geometry()

    members: list[dict[str, Any]] = []

    for sym in _iter_symbols(sch):
        group = _get_sym_property(sym, _GROUP_PROPERTY)
        if group != group_name:
            continue
        ref = _get_sym_property(sym, "Reference") or ""
        if not ref:
            continue
        value = _get_sym_property(sym, "Value") or ""
        x, y, rot = _get_sym_at(sym)
        pin_count = _get_sym_pin_count(sym)
        body_bbox = _get_sym_body_bbox(sym, geometry)

        members.append(
            {
                "reference": ref,
                "value": value,
                "x": x,
                "y": y,
                "rotation": rot,
                "pin_count": pin_count,
                "body_bbox": body_bbox,
            }
        )
    return members


def _find_anchor(members: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the member with the highest pin count as the anchor.

    Ties are broken by reference string sort order (stable, deterministic).
    Returns ``None`` if *members* is empty.
    """
    if not members:
        return None
    return max(members, key=lambda m: (m["pin_count"], m["reference"]))


# ---------------------------------------------------------------------------
# MCP tool registration
# ---------------------------------------------------------------------------


def register_schematic_group_tools(mcp: FastMCP) -> None:
    """Register schematic symbol group management tools."""

    @mcp.tool()
    async def assign_symbols_to_group(
        schematic_path: str,
        references: list[str],
        group_name: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Assign a list of symbols to a named placement group.

        The group name is stored as the ``placement_group`` property on
        each symbol, so it persists in the .kicad_sch file.  If a
        symbol is already in a different group it is reassigned.
        Pass ``group_name=""`` to remove a symbol from any group.

        A .kicad_sch.bak backup is created before writing.

        Args:
            schematic_path: Absolute path to the .kicad_sch file.
            references: List of symbol reference designators.
            group_name: Name for the group (e.g. ``"power_supply"``).

        Returns:
            dict with assigned, not_found, group_name, backup_path.
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        assigned: list[str] = []
        not_found: list[str] = []

        for ref in references:
            found = False
            for sym in _iter_symbols(sch):
                if _get_sym_property(sym, "Reference") == ref:
                    if group_name:
                        _set_sym_property(sym, _GROUP_PROPERTY, group_name)
                    else:
                        _delete_sym_property(sym, _GROUP_PROPERTY)
                    assigned.append(ref)
                    found = True
                    break
            if not found:
                not_found.append(ref)

        if not assigned:
            return {
                "error": "No matching symbols found.",
                "not_found": not_found,
            }

        try:
            backup_path = save_schematic(schematic_path, sch)
        except OSError as exc:
            return {"error": f"Failed to write schematic: {exc}"}

        return {
            "group_name": group_name or "(unassigned)",
            "assigned": assigned,
            "not_found": not_found,
            "backup_path": backup_path,
            "schematic_path": schematic_path,
        }

    @mcp.tool()
    async def list_symbol_groups(
        schematic_path: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List all placement groups defined on the schematic.

        Returns one entry per unique ``placement_group`` property value,
        with the member count, anchor reference, and approximate bounding
        box for each group.

        Args:
            schematic_path: Absolute path to the .kicad_sch file.

        Returns:
            dict with ``groups`` (list of group summaries) and
            ``ungrouped_count`` (symbols without a group assignment).
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        groups_map: dict[str, list[dict]] = {}
        ungrouped = 0

        for sym in _iter_symbols(sch):
            ref = _get_sym_property(sym, "Reference") or ""
            if not ref:
                continue
            value = _get_sym_property(sym, "Value") or ""
            group_name = _get_sym_property(sym, _GROUP_PROPERTY) or ""
            x, y, rot = _get_sym_at(sym)
            pin_count = _get_sym_pin_count(sym)

            if not group_name:
                ungrouped += 1
                continue

            member = {
                "reference": ref,
                "value": value,
                "x": x,
                "y": y,
                "pin_count": pin_count,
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
    async def get_symbol_group(
        schematic_path: str,
        group_name: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Get detailed information about a specific symbol placement group.

        Returns the full member list with positions, rotations, pin counts,
        body bboxes, the identified anchor (highest pin-count member), and
        the group's approximate bounding box.

        Args:
            schematic_path: Absolute path to the .kicad_sch file.
            group_name: Name of the group to inspect.

        Returns:
            dict with group_name, anchor_ref, members (detailed), bbox.
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        members = _get_group_members(sch, schematic_path, group_name)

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
