"""
PCB board editing tools for KiCad MCP server.

Provides tools to:
  - Read, draw, and clear the board outline (Edge.Cuts layer).
  - Edit non-placement PCB data such as footprint properties.

PCB coordinate convention (all tools here):
  millimetres, +X right, **+Y down**, rotation **CCW-positive on screen**
  (KiCad PCB convention: 0=right, 90=up, 180=left, 270=down).

All mutation tools create a ``.kicad_pcb.bak`` backup before writing.
"""

import logging
import math
from typing import Any

from fastmcp import Context, FastMCP
import sexpdata

from kcaa.utils.pcb_board_utils import (
    add_gr_arc,
    add_gr_line,
    add_gr_rect,
    get_edge_cuts_items,
    remove_edge_cuts_items,
)
from kcaa.utils.pcb_footprint_utils import (
    _fp_property_is_hidden,
    create_fp_property,
    find_footprint,
    find_fp_text_field,
    fp_world_to_local,
    get_fp_at,
    get_fp_property,
    get_fp_text_geometry,
    set_fp_property,
)
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.sexp_utils import normalize_number
from kcaa.utils.sexp_utils import sym_str as _sym

log = logging.getLogger(__name__)

_TEXT_ITEM_KEYS = frozenset(
    {
        "reference",
        "field",
        "size_mm",
        "size_width_mm",
        "thickness_mm",
        "relative_x",
        "relative_y",
        "x",
        "y",
        "rotation_deg",
        "visible",
        "justify",
    }
)
_TEXT_GEOMETRY_KEYS = _TEXT_ITEM_KEYS - {"reference", "field"}
_TEXT_NUMERIC_KEYS = frozenset(
    {
        "size_mm",
        "size_width_mm",
        "thickness_mm",
        "relative_x",
        "relative_y",
        "x",
        "y",
        "rotation_deg",
    }
)
_TEXT_JUSTIFY_FLAGS = frozenset({"left", "right", "top", "bottom", "mirror"})


def _child(node: list[Any], key: str) -> list[Any] | None:
    """Return the first direct child of *node* whose head is *key*."""
    for sub in node:
        if isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == key:
            return sub
    return None


def _ensure_effects(node: list[Any]) -> list[Any]:
    """Return the node's ``effects`` block, creating an empty one if absent."""
    effects = _child(node, "effects")
    if effects is None:
        effects = [sexpdata.Symbol("effects")]
        node.append(effects)
    return effects


def _ensure_font(node: list[Any]) -> list[Any]:
    """Return the ``font`` block inside ``effects``, creating it if absent."""
    effects = _ensure_effects(node)
    font = _child(effects, "font")
    if font is None:
        font = [sexpdata.Symbol("font")]
        effects.insert(0, font)
    return font


def _apply_text_size(node: list[Any], height: float, width: float) -> None:
    font = _ensure_font(node)
    size = _child(font, "size")
    values = [sexpdata.Symbol("size"), normalize_number(height), normalize_number(width)]
    if size is None:
        font.append(values)
    else:
        size[:] = values


def _apply_text_thickness(node: list[Any], thickness: float) -> None:
    if thickness == 0:
        font = _child(_child(node, "effects"), "font")
        if font is not None:
            font[:] = [
                sub
                for sub in font
                if not (isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == "thickness")
            ]
        return
    font = _ensure_font(node)
    thickness_node = _child(font, "thickness")
    values = [sexpdata.Symbol("thickness"), normalize_number(thickness)]
    if thickness_node is None:
        font.append(values)
    else:
        thickness_node[:] = values


def _is_hide_token(node: Any) -> bool:
    if isinstance(node, sexpdata.Symbol):
        return str(node) == "hide"
    return isinstance(node, list) and len(node) > 0 and _sym(node[0]) == "hide"


def _apply_text_visible(node: list[Any], visible: bool) -> None:
    hidden = _fp_property_is_hidden(node)
    if hidden == (not visible):
        return
    effects = _child(node, "effects")
    parents = [node] if effects is None else [node, effects]
    for parent in parents:
        parent[:] = [sub for sub in parent if not _is_hide_token(sub)]
    if visible:
        return
    hide = [sexpdata.Symbol("hide"), sexpdata.Symbol("yes")]
    layer_index: int | None = None
    at_index: int | None = None
    for index, sub in enumerate(node):
        if not (isinstance(sub, list) and len(sub) > 0):
            continue
        key = _sym(sub[0])
        if key == "layer" and layer_index is None:
            layer_index = index
        elif key == "at" and at_index is None:
            at_index = index
    if layer_index is not None:
        insert_at = layer_index + 1
    elif at_index is not None:
        insert_at = at_index + 1
    else:
        insert_at = min(3, len(node))
    node.insert(insert_at, hide)


def _apply_text_justify(node: list[Any], flags: list[str]) -> None:
    effects = _child(node, "effects")
    if not flags:
        if effects is not None:
            effects[:] = [
                sub
                for sub in effects
                if not (isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == "justify")
            ]
        return
    effects = _ensure_effects(node)
    values = [sexpdata.Symbol("justify")] + [sexpdata.Symbol(flag) for flag in flags]
    justify = _child(effects, "justify")
    if justify is None:
        effects.append(values)
    else:
        justify[:] = values


def _apply_text_at(node: list[Any], dx: float, dy: float) -> None:
    at = _child(node, "at")
    if at is None:
        node.insert(
            min(3, len(node)),
            [sexpdata.Symbol("at"), normalize_number(dx), normalize_number(dy), 0],
        )
        return
    while len(at) < 3:
        at.append(0)
    at[1] = normalize_number(dx)
    at[2] = normalize_number(dy)


def _apply_text_rotation(node: list[Any], rotation: float) -> None:
    at = _child(node, "at")
    if at is None:
        node.insert(
            min(3, len(node)),
            [sexpdata.Symbol("at"), 0, 0, normalize_number(rotation)],
        )
        return
    if len(at) > 3:
        at[3] = normalize_number(rotation)
    else:
        while len(at) < 3:
            at.append(0)
        at.append(normalize_number(rotation))


def register_pcb_edit_tools(mcp: FastMCP) -> None:
    """Register PCB board-editing tools with the MCP server."""

    # ------------------------------------------------------------------
    # Board outline — query
    # ------------------------------------------------------------------

    @mcp.tool()
    async def get_board_outline(
        pcb_path: str,
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Return all graphic items on the Edge.Cuts (board outline) layer.

        PCB coordinates: mm, +X right, **+Y down**, rotation
        **CCW-positive on screen** (0=right, 90=up).

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            ctx: MCP context (unused, for interface consistency).

        Returns:
            dict with:
                items: list of graphic-item dicts.  Each has ``type`` and
                    ``layer`` plus type-specific keys:

                    - ``gr_line``: ``x1``, ``y1``, ``x2``, ``y2``, ``width``
                    - ``gr_rect``: ``x1``, ``y1``, ``x2``, ``y2``, ``width``
                    - ``gr_arc``: ``start_x``, ``start_y``, ``mid_x``,
                      ``mid_y``, ``end_x``, ``end_y``, ``width``
                    - ``gr_circle``: ``cx``, ``cy``, ``ex``, ``ey``,
                      ``width`` (``ex``/``ey`` is a point on the circumference)

                count: total number of Edge.Cuts items.
        """
        data = load_pcb(pcb_path)
        items = get_edge_cuts_items(data)
        return {"items": items, "count": len(items)}

    # ------------------------------------------------------------------
    # Board outline — clear
    # ------------------------------------------------------------------

    @mcp.tool()
    async def clear_board_outline(
        pcb_path: str,
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Remove all graphic items on the Edge.Cuts (board outline) layer.

        Use this before re-drawing the outline with
        ``add_board_outline_segment`` / ``set_board_outline_rect``.
        A .kicad_pcb.bak backup is created before writing.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            ctx: MCP context (unused).

        Returns:
            dict with removed_count, backup_path, pcb_path.
        """
        data = load_pcb(pcb_path)
        removed = remove_edge_cuts_items(data)
        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}
        return {"removed_count": removed, "backup_path": backup_path, "pcb_path": pcb_path}

    # ------------------------------------------------------------------
    # Board outline — add segment
    # ------------------------------------------------------------------

    @mcp.tool()
    async def add_board_outline_segment(
        pcb_path: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        width: float,
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Add a straight line segment to the board outline (Edge.Cuts layer).

        PCB coordinates: mm, +X right, **+Y down**.  Build a closed
        rectangular outline by calling this four times (one per side), or
        use ``set_board_outline_rect`` as a convenience shortcut.
        A .kicad_pcb.bak backup is created before writing.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            x1: Start X in mm.
            y1: Start Y in mm (+Y down).
            x2: End X in mm.
            y2: End Y in mm (+Y down).
            width: Line width in mm (KiCad default for Edge.Cuts is 0.05 mm).
            ctx: MCP context (unused).

        Returns:
            dict with added segment info, backup_path, pcb_path.
        """
        data = load_pcb(pcb_path)
        add_gr_line(data, x1, y1, x2, y2, width=width, layer="Edge.Cuts")
        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}
        return {
            "added": {"type": "gr_line", "x1": x1, "y1": y1, "x2": x2, "y2": y2, "width": width},
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }

    # ------------------------------------------------------------------
    # Board outline — add arc
    # ------------------------------------------------------------------

    @mcp.tool()
    async def add_board_outline_arc(
        pcb_path: str,
        cx: float,
        cy: float,
        radius: float,
        start_angle_deg: float,
        end_angle_deg: float,
        width: float,
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Add an arc to the board outline (Edge.Cuts layer).

        Angles follow KiCad's file-angle convention: CCW-positive on
        screen (0=right, 90=up).  To draw a 90° rounded
        corner at the top-left of a rectangular board — centre at
        ``(corner_r, corner_r)``, radius ``corner_r``, from 90° to 180°.

        A .kicad_pcb.bak backup is created before writing.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            cx: Arc centre X in mm.
            cy: Arc centre Y in mm (+Y down).
            radius: Arc radius in mm.
            start_angle_deg: Start angle in degrees, CCW from +X
                (KiCad file convention).
            end_angle_deg: End angle in degrees, CCW from +X.
            width: Line width in mm (default Edge.Cuts is 0.05 mm).
            ctx: MCP context (unused).

        Returns:
            dict with added arc parameters, backup_path, pcb_path.
        """
        data = load_pcb(pcb_path)
        add_gr_arc(
            data, cx, cy, radius, start_angle_deg, end_angle_deg, width=width, layer="Edge.Cuts"
        )
        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}
        return {
            "added": {
                "type": "gr_arc",
                "cx": cx,
                "cy": cy,
                "radius": radius,
                "start_angle_deg": start_angle_deg,
                "end_angle_deg": end_angle_deg,
                "width": width,
            },
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }

    # ------------------------------------------------------------------
    # Board outline — set rectangular board
    # ------------------------------------------------------------------

    @mcp.tool()
    async def set_board_outline_rect(
        pcb_path: str,
        x: float,
        y: float,
        width: float,
        height: float,
        line_width: float,
        corner_radius: float,
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Set a rectangular board outline, replacing the current Edge.Cuts.

        Removes all existing Edge.Cuts items, then draws the rectangle.
        When ``corner_radius > 0`` the four corners are replaced with 90°
        arcs (rounded rectangle outline using four lines + four arcs).
        When ``corner_radius == 0`` a single ``gr_rect`` is used.

        PCB coordinates: mm, +X right, **+Y down**.
        A .kicad_pcb.bak backup is created before writing.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            x: Left edge X of the board in mm.
            y: Top edge Y of the board in mm (+Y down, so this is the
               *smaller* Y value).
            width: Board width in mm (extends right from x).
            height: Board height in mm (extends down from y).
            line_width: Edge.Cuts line width in mm (typically 0.05).
            corner_radius: Radius of rounded corners in mm.  0 for sharp
                corners (emitted as a single gr_rect).
            ctx: MCP context (unused).

        Returns:
            dict with board rect parameters, items_added, backup_path, pcb_path.
        """
        if width <= 0 or height <= 0:
            return {"error": "width and height must be positive."}
        if corner_radius < 0:
            return {"error": "corner_radius must be >= 0."}
        if corner_radius * 2 > min(width, height):
            return {"error": "corner_radius is too large for the given width/height."}

        data = load_pcb(pcb_path)
        remove_edge_cuts_items(data)

        x2 = x + width
        y2 = y + height
        items_added = 0

        if corner_radius == 0:
            add_gr_rect(data, x, y, x2, y2, width=line_width, layer="Edge.Cuts")
            items_added = 1
        else:
            r = corner_radius
            # Four straight edges (inset by corner_radius)
            add_gr_line(data, x + r, y, x2 - r, y, width=line_width)  # top
            add_gr_line(data, x2, y + r, x2, y2 - r, width=line_width)  # right
            add_gr_line(data, x2 - r, y2, x + r, y2, width=line_width)  # bottom
            add_gr_line(data, x, y2 - r, x, y + r, width=line_width)  # left
            # Four corner arcs (CCW file angles)
            add_gr_arc(data, x2 - r, y + r, r, 0, 90, width=line_width)  # top-right
            add_gr_arc(data, x2 - r, y2 - r, r, 270, 360, width=line_width)  # bottom-right
            add_gr_arc(data, x + r, y2 - r, r, 180, 270, width=line_width)  # bottom-left
            add_gr_arc(data, x + r, y + r, r, 90, 180, width=line_width)  # top-left
            items_added = 8

        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}

        return {
            "board_rect": {
                "x": x,
                "y": y,
                "width": width,
                "height": height,
                "x2": x2,
                "y2": y2,
                "corner_radius": corner_radius,
            },
            "items_added": items_added,
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }

    @mcp.tool()
    async def set_footprint_property(
        pcb_path: str,
        items: list[dict[str, Any]],
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Create or update a property on footprints of the PCB board.

        Common property names: ``Reference``, ``Value``, ``Datasheet``,
        ``Description``.  Custom user fields (for example ``LCSC Part #``)
        are created when absent: the new ``(property ...)`` node is cloned
        from the footprint's own ``Value`` property, given a fresh uuid,
        marked hidden like KiCad's other user fields, and inserted after the
        footprint's last existing property child, still as a direct child of
        the footprint.  Existing properties are updated
        in place and keep their current visibility.

        Note the parameter naming difference between the two sibling
        property tools: this tool takes the new text as ``value``, while
        ``set_symbol_property`` (schematic) takes ``property_value``.

        Each item in *items* carries its own property and value
        (``{"reference": ..., "property_name": ..., "value": ...}``).
        All items are processed in one parse + one save (single ``.bak``).
        Partial-apply: a footprint that cannot be found keeps its own error
        in ``results`` while the remaining footprints are still applied and
        saved.  Empty, duplicate, or malformed items are rejected up front.

        A .kicad_pcb.bak backup is created before writing.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            items: List of per-footprint specs, e.g. ``[{"reference":
                "R1", "property_name": "Value", "value": "22k"}]``.
                Keys: ``reference`` (str, required, unique),
                ``property_name`` (str, required),
                ``value`` (str, required).

        Returns:
            dict with: results (per-footprint {reference, property_name,
            previous_value, new_value, created} or {reference, error};
            ``created`` is True when the property did not exist and was
            added, False when an existing property was updated;
            ``previous_value`` is None for a created property),
            success (all applied), count, applied_count, failure_count,
            backup_path, pcb_path.
        """
        _ITEM_KEYS = {"reference", "property_name", "value"}
        if not items:
            return {"error": "items must not be empty"}
        for item in items:
            if not isinstance(item, dict):
                return {"error": "each item must be a dict with reference, property_name, value"}
            unknown = set(item) - _ITEM_KEYS
            if unknown:
                return {
                    "error": f"Unknown item fields: {sorted(unknown)}. Valid: {sorted(_ITEM_KEYS)}"
                }
            ref = item.get("reference")
            if not isinstance(ref, str) or not ref:
                return {"error": "items must not contain empty or missing references"}
            if not isinstance(item.get("property_name"), str) or not item["property_name"]:
                return {"error": "items must contain a non-empty property_name"}
            if not isinstance(item.get("value"), str):
                return {"error": "items must contain a string value"}
        refs = [item["reference"] for item in items]
        if len(set(refs)) != len(refs):
            return {"error": "items must not contain duplicate references"}

        data = load_pcb(pcb_path)

        def apply_one(item: dict[str, Any]) -> dict[str, Any]:
            ref = item["reference"]
            name = item["property_name"]
            val = item["value"]
            try:
                fp = find_footprint(data, ref)
            except KeyError as exc:
                return {"error": str(exc), "reference": ref}

            old_value = get_fp_property(fp, name)
            created = old_value is None
            if created:
                if not create_fp_property(fp, name, val):
                    return {
                        "error": (
                            f"Footprint '{ref}' has no Value property to clone "
                            f"when creating '{name}'."
                        ),
                        "reference": ref,
                    }
            elif not set_fp_property(fp, name, val):
                return {
                    "error": f"Failed to update property '{name}' on '{ref}'.",
                    "reference": ref,
                }

            return {
                "success": True,
                "reference": ref,
                "property_name": name,
                "previous_value": old_value,
                "new_value": val,
                "created": created,
            }

        results: list[dict[str, Any]] = []
        for item in items:
            ref = item["reference"]
            try:
                results.append(apply_one(item))
            except Exception as exc:
                log.warning("set_footprint_property: reference %r failed: %s", ref, exc)
                results.append({"error": f"{ref}: {exc}", "reference": ref})

        applied_count = sum(1 for r in results if r.get("success"))

        backup_path: str | None = None
        if applied_count > 0:
            try:
                backup_path = save_pcb(pcb_path, data)
            except OSError as exc:
                return {"error": f"Failed to write PCB file: {exc}"}

        return {
            "success": applied_count == len(results) and len(results) > 0,
            "results": results,
            "count": len(results),
            "applied_count": applied_count,
            "failure_count": len(results) - applied_count,
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }

    @mcp.tool()
    async def set_footprint_text(
        pcb_path: str,
        items: list[dict[str, Any]],
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Set geometry and style of footprint text fields on the PCB.

        Use this to fix dense or overlapping silkscreen text: move a field,
        change its size/weight, rotate it, align it, or hide/show it.  The
        field text value itself is untouched; use ``set_footprint_property``
        for that.

        Each item is applied to one ``(reference, field)`` pair and may set
        any subset of geometry/style keys (at least one is required).  All
        items are processed in one parse + one save (single ``.bak``).
        Partial-apply: a missing footprint or field keeps its own error in
        ``results`` while the remaining items are still applied and saved.
        Invalid batches are rejected up front without touching the file.

        Coordinates are mm, +X right, **+Y down**, rotation CCW-positive on
        screen.  ``relative_x``/``relative_y`` are footprint-local offsets;
        ``x``/``y`` are absolute board coordinates and are converted back to
        the local offset before writing.  ``rotation_deg`` is the absolute
        board angle written as the file's ``at`` angle (the footprint's own
        rotation is not added), normalized to ``[0, 360)``.

        Back-side (B.Cu) fields use the same rotation + translation transform
        as front-side fields: a flip mirrors the field's local Y offset, and
        that local offset is exactly the frame consumed here, so absolute
        ``x``/``y`` need no extra board-frame mirror.

        Text angles are written in ``[0, 360)``.  A flip normalizes text
        angles into ``[0, 180)``; both draw identically because orientation is
        periodic modulo 180, so compare stored angles modulo 180.

        A .kicad_pcb.bak backup is created before writing.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            items: List of per-field specs.  Keys: ``reference`` (required),
                ``field`` (default ``"Reference"``; case-insensitive),
                ``size_mm`` (sets both height and width),
                ``size_width_mm`` (overrides width only; the current height
                is preserved when given alone), ``thickness_mm``,
                ``relative_x``, ``relative_y``, ``x``, ``y``,
                ``rotation_deg`` (absolute board angle), ``visible``,
                ``justify`` (list of
                ``left``/``right``/``top``/``bottom``/``mirror``; ``[]``
                clears alignment to centered).
            ctx: MCP context (unused).

        Returns:
            dict with: results (per-item {success, reference, field, previous}
            or {error, reference, field}), success (all applied), count,
            applied_count, failure_count, backup_path, pcb_path.
        """
        if not isinstance(items, list) or not items:
            return {"error": "items must not be empty"}
        for item in items:
            if not isinstance(item, dict):
                return {"error": "each item must be a dict"}
            unknown = set(item) - _TEXT_ITEM_KEYS
            if unknown:
                return {
                    "error": (
                        f"Unknown item fields: {sorted(unknown)}. Valid: {sorted(_TEXT_ITEM_KEYS)}"
                    )
                }
            ref = item.get("reference")
            if not isinstance(ref, str) or not ref:
                return {"error": "items must not contain empty or missing references"}
            field = item.get("field", "Reference")
            if not isinstance(field, str) or not field:
                return {"error": "field must be a non-empty string"}
            for key in _TEXT_NUMERIC_KEYS:
                if key not in item:
                    continue
                value = item[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return {"error": f"{key} must be a number"}
                if not math.isfinite(value):
                    return {"error": f"{key} must be a finite number"}
            if "visible" in item and not isinstance(item["visible"], bool):
                return {"error": "visible must be a boolean"}
            if "justify" in item and (
                not isinstance(item["justify"], list)
                or any(not isinstance(flag, str) for flag in item["justify"])
            ):
                return {"error": "justify must be a list of flag strings"}
            if not (_TEXT_GEOMETRY_KEYS & set(item)):
                return {
                    "error": (
                        f"item for '{ref}' ('{field}') must set at least one "
                        "geometry or style field"
                    )
                }
            has_absolute = "x" in item or "y" in item
            has_relative = "relative_x" in item or "relative_y" in item
            if has_absolute and has_relative:
                return {
                    "error": (
                        f"item for '{ref}' must not mix absolute (x/y) and "
                        "relative (relative_x/relative_y) coordinates"
                    )
                }
            if "justify" in item:
                flags = [flag.lower() for flag in item["justify"]]
                invalid = set(flags) - _TEXT_JUSTIFY_FLAGS
                if invalid:
                    return {
                        "error": (
                            f"invalid justify flags: {sorted(invalid)}. "
                            f"Valid: {sorted(_TEXT_JUSTIFY_FLAGS)}"
                        )
                    }
                if "left" in flags and "right" in flags:
                    return {"error": "justify must not contain both 'left' and 'right'"}
                if "top" in flags and "bottom" in flags:
                    return {"error": "justify must not contain both 'top' and 'bottom'"}
            if "size_mm" in item and item["size_mm"] <= 0:
                return {"error": "size_mm must be > 0"}
            if "size_width_mm" in item and item["size_width_mm"] <= 0:
                return {"error": "size_width_mm must be > 0"}
            if "thickness_mm" in item and item["thickness_mm"] < 0:
                return {"error": "thickness_mm must be >= 0"}

        pairs = [(item["reference"], item.get("field", "Reference").casefold()) for item in items]
        if len(set(pairs)) != len(pairs):
            return {"error": "items must not contain duplicate (reference, field) pairs"}

        data = load_pcb(pcb_path)

        def apply_one(item: dict[str, Any]) -> dict[str, Any]:
            ref = item["reference"]
            field = item.get("field", "Reference")
            try:
                fp = find_footprint(data, ref)
            except KeyError as exc:
                return {"error": str(exc), "reference": ref, "field": field}

            found = find_fp_text_field(fp, field)
            if found is None:
                return {
                    "error": (
                        f"Text field '{field}' not found on footprint '{ref}'. "
                        "Use get_footprint_text to see available fields."
                    ),
                    "reference": ref,
                    "field": field,
                }
            canonical_field, node = found
            before = get_fp_text_geometry(fp, node)
            previous: dict[str, Any] = {}

            has_absolute = "x" in item or "y" in item
            has_relative = "relative_x" in item or "relative_y" in item
            if has_absolute:
                fp_x, fp_y, fp_rotation = get_fp_at(fp)
                abs_x = float(item.get("x", before["x"]))
                abs_y = float(item.get("y", before["y"]))
                dx, dy = fp_world_to_local(fp_x, fp_y, fp_rotation, abs_x, abs_y)
                if "x" in item:
                    previous["x"] = before["x"]
                if "y" in item:
                    previous["y"] = before["y"]
            else:
                dx = float(item["relative_x"]) if "relative_x" in item else before["relative_x"]
                dy = float(item["relative_y"]) if "relative_y" in item else before["relative_y"]
                if "relative_x" in item:
                    previous["relative_x"] = before["relative_x"]
                if "relative_y" in item:
                    previous["relative_y"] = before["relative_y"]
            if has_absolute or has_relative:
                _apply_text_at(node, dx, dy)
            if "rotation_deg" in item:
                previous["rotation_deg"] = before["rotation_deg"]
                _apply_text_rotation(node, float(item["rotation_deg"]) % 360.0)

            if "size_mm" in item or "size_width_mm" in item:
                height = float(item["size_mm"]) if "size_mm" in item else before["size_mm"]
                width = (
                    float(item["size_width_mm"])
                    if "size_width_mm" in item
                    else (height if "size_mm" in item else before["size_width_mm"])
                )
                if "size_mm" in item:
                    previous["size_mm"] = before["size_mm"]
                    previous["size_width_mm"] = before["size_width_mm"]
                elif "size_width_mm" in item:
                    previous["size_width_mm"] = before["size_width_mm"]
                _apply_text_size(node, height, width)

            if "thickness_mm" in item:
                previous["thickness_mm"] = before["thickness_mm"]
                _apply_text_thickness(node, float(item["thickness_mm"]))
            if "visible" in item:
                previous["visible"] = before["visible"]
                _apply_text_visible(node, item["visible"])
            if "justify" in item:
                previous["justify"] = list(before["justify"])
                _apply_text_justify(
                    node, list(dict.fromkeys(flag.lower() for flag in item["justify"]))
                )

            return {
                "success": True,
                "reference": ref,
                "field": canonical_field,
                "previous": previous,
            }

        results: list[dict[str, Any]] = []
        for item in items:
            ref = item["reference"]
            try:
                results.append(apply_one(item))
            except Exception as exc:
                log.warning("set_footprint_text: reference %r failed: %s", ref, exc)
                results.append(
                    {
                        "error": f"{ref}: {exc}",
                        "reference": ref,
                        "field": item.get("field", "Reference"),
                    }
                )

        applied_count = sum(1 for result in results if result.get("success"))

        backup_path: str | None = None
        if applied_count > 0:
            try:
                backup_path = save_pcb(pcb_path, data)
            except OSError as exc:
                return {"error": f"Failed to write PCB file: {exc}"}

        return {
            "success": applied_count == len(results) and len(results) > 0,
            "results": results,
            "count": len(results),
            "applied_count": applied_count,
            "failure_count": len(results) - applied_count,
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }
