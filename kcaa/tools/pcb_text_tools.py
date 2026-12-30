"""
PCB board-level text (``gr_text``) tools for the KiCad MCP server.

Provides CRUD for text items on silkscreen, fabrication and user layers:

  - ``pcb_add_text``    — place a new text item.
  - ``pcb_list_text``   — read text items, optionally filtered by layer.
  - ``pcb_update_text`` — change content, layer, position, angle or style.
  - ``pcb_delete_text`` — remove one item by uuid.

PCB coordinate convention (all tools here):
  millimetres, +X right, **+Y down**, rotation **CCW-positive on screen**
  (0 = reading left→right, 90 = reading bottom→top).

Every mutation that changes the file creates a ``.kicad_pcb.bak``
backup before writing.  Add and update re-read the saved file and roll
the write back if it did not round-trip; delete relies on the atomic
save alone.  An update with no changed fields writes nothing (and takes
no backup).  Invalid input never writes anything: errors come back as
``{"error": "..."}`` dicts.
"""

import logging
import math
from typing import Any
import uuid as _uuid

from fastmcp import Context, FastMCP

from kcaa.tools.pcb_edit_tools import (
    _apply_text_at,
    _apply_text_justify,
    _apply_text_rotation,
    _apply_text_size,
    _apply_text_thickness,
    _child,
)
from kcaa.utils.atomic_io import atomic_write_with
from kcaa.utils.pcb_design_rules import get_effective_design_rules_from_file
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.pcb_text_utils import (
    ALLOWED_TEXT_LAYERS,
    SILK_TEXT_LAYERS,
    canonical_layer,
    default_mirror,
    display_layer,
    ensure_layer_declared,
    find_text_item,
    get_text_items,
    is_text_layer,
    make_gr_text,
    parse_justify,
    parse_text_item,
    remove_text_item,
    set_font_token,
    set_locked,
)

log = logging.getLogger(__name__)

# KiCad defaults for board.design_settings.rules.min_text_height and
# min_text_thickness; used when the project file cannot be read.
_DEFAULT_MIN_SILK_TEXT_HEIGHT = 0.8
_DEFAULT_MIN_SILK_TEXT_THICKNESS = 0.08

# Defaults applied when the caller omits size/width; clamped up to the
# project's silkscreen minimums.
_DEFAULT_TEXT_HEIGHT = 1.0
_DEFAULT_TEXT_THICKNESS = 0.15

_NUMERIC_TOLERANCE = 1e-6
_ALLOWED_LAYERS_TEXT = ", ".join(sorted(ALLOWED_TEXT_LAYERS))


def _layer_error(layer: str) -> dict[str, Any]:
    return {"error": (f"Layer '{layer}' is not a text layer; allowed: {_ALLOWED_LAYERS_TEXT}")}


def _silk_minimums(pcb_path: str) -> tuple[float, float]:
    """Project silkscreen text minimums; KiCad defaults when unavailable."""
    try:
        result = get_effective_design_rules_from_file(pcb_path)
    except Exception:  # noqa: BLE001 - a missing/broken project keeps defaults
        return _DEFAULT_MIN_SILK_TEXT_HEIGHT, _DEFAULT_MIN_SILK_TEXT_THICKNESS
    if not result.get("success"):
        return _DEFAULT_MIN_SILK_TEXT_HEIGHT, _DEFAULT_MIN_SILK_TEXT_THICKNESS
    rules = result.get("design_rules") or {}
    return (
        float(rules.get("min_silk_text_height", _DEFAULT_MIN_SILK_TEXT_HEIGHT)),
        float(rules.get("min_silk_text_thickness", _DEFAULT_MIN_SILK_TEXT_THICKNESS)),
    )


def _is_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _numbers_equal(a: float, b: float) -> bool:
    return math.isclose(float(a), float(b), rel_tol=0.0, abs_tol=_NUMERIC_TOLERANCE)


def _angles_equal(a: float, b: float) -> bool:
    diff = abs(float(a) - float(b)) % 360.0
    return diff < _NUMERIC_TOLERANCE or 360.0 - diff < _NUMERIC_TOLERANCE


def _resolve_style(
    pcb_path: str,
    layer: str,
    size: tuple[float, float] | None,
    thickness: float | None,
) -> tuple[float, float, float, dict[str, Any] | None]:
    """Resolve size/thickness for *layer*, enforcing the silkscreen minimums.

    :returns: ``(height, width, thickness, error)``; *error* is an error
        dict when the request is invalid.
    """
    min_height, min_thickness = _silk_minimums(pcb_path)

    if size is None:
        height = max(_DEFAULT_TEXT_HEIGHT, min_height)
        width = height
    else:
        if not isinstance(size, (list, tuple)) or len(size) != 2:
            return 0.0, 0.0, 0.0, {"error": "size must be a (height, width) pair in mm"}
        height, width = size
        if not _is_number(height) or not _is_number(width):
            return 0.0, 0.0, 0.0, {"error": "size must contain finite numbers"}
        height, width = float(height), float(width)
        if height <= 0 or width <= 0:
            return 0.0, 0.0, 0.0, {"error": "size values must be > 0"}
        if layer in SILK_TEXT_LAYERS and height < min_height:
            return (
                0.0,
                0.0,
                0.0,
                {
                    "error": (
                        f"size {height:g} mm is below the silkscreen minimum "
                        f"{min_height:g} mm (board.design_settings.rules.min_text_height)"
                    )
                },
            )

    if thickness is None:
        thickness = max(_DEFAULT_TEXT_THICKNESS, min_thickness)
    else:
        if not _is_number(thickness):
            return 0.0, 0.0, 0.0, {"error": "thickness must be a finite number"}
        thickness = float(thickness)
        if thickness < 0:
            return 0.0, 0.0, 0.0, {"error": "thickness must be >= 0"}
        if layer in SILK_TEXT_LAYERS and thickness < min_thickness:
            return (
                0.0,
                0.0,
                0.0,
                {
                    "error": (
                        f"thickness {thickness:g} mm is below the silkscreen minimum "
                        f"{min_thickness:g} mm "
                        "(board.design_settings.rules.min_text_thickness)"
                    )
                },
            )

    return height, width, thickness, None


def _load_or_error(
    path: str,
) -> tuple[list[Any] | None, dict[str, Any] | None]:
    """Load *path*, returning ``(data, None)`` or ``(None, error_dict)``."""
    try:
        return load_pcb(path), None
    except (OSError, ValueError) as exc:
        return None, {"error": f"Failed to read PCB file: {exc}"}


def _snapshot(path: str) -> bytes:
    """Return the current bytes of *path* for post-write rollback."""
    with open(path, "rb") as fh:
        return fh.read()


def _verify_written_item(pcb_path: str, uuid: str, expected: dict[str, Any]) -> str | None:
    """Re-read *pcb_path* and compare the saved item against *expected*.

    :returns: ``None`` when the write round-trips, otherwise a description
        of the mismatched fields.  The caller rolls the write back.
    """
    try:
        disk_data = load_pcb(pcb_path)
    except Exception as exc:  # noqa: BLE001 - report, never raise
        return f"could not re-read '{pcb_path}': {exc}"
    node = find_text_item(disk_data, uuid)
    if node is None:
        return f"text item '{uuid}' is missing from the saved file"

    actual = parse_text_item(node)
    problems: list[str] = []
    if actual["text"] != expected["text"]:
        problems.append(f"text is {actual['text']!r}, expected {expected['text']!r}")
    if actual["layer"] != expected["layer"]:
        problems.append(f"layer is {actual['layer']!r}, expected {expected['layer']!r}")
    if not _numbers_equal(actual["at"]["x"], expected["at"]["x"]) or not _numbers_equal(
        actual["at"]["y"], expected["at"]["y"]
    ):
        problems.append(
            f"position is ({actual['at']['x']}, {actual['at']['y']}), expected "
            f"({expected['at']['x']}, {expected['at']['y']})"
        )
    if not _angles_equal(actual["at"]["rotation"], expected["at"]["rotation"]):
        problems.append(
            f"rotation is {actual['at']['rotation']}, expected {expected['at']['rotation']}"
        )
    if not _numbers_equal(actual["size"]["height"], expected["size"]["height"]) or not (
        _numbers_equal(actual["size"]["width"], expected["size"]["width"])
    ):
        problems.append(
            f"font size is ({actual['size']['height']}, {actual['size']['width']}), "
            f"expected ({expected['size']['height']}, {expected['size']['width']})"
        )
    if not _numbers_equal(actual["thickness"], expected["thickness"]):
        problems.append(f"thickness is {actual['thickness']}, expected {expected['thickness']}")
    for flag in ("bold", "italic", "mirror", "locked"):
        if actual[flag] != expected[flag]:
            problems.append(f"{flag} is {actual[flag]}, expected {expected[flag]}")
    if actual["justify"] != expected["justify"]:
        problems.append(f"justify is {actual['justify']}, expected {expected['justify']}")

    return "; ".join(problems) if problems else None


def _restore_bytes(path: str, payload: bytes) -> None:
    """Atomically restore *path* to *payload* (the pre-write bytes)."""

    def _write(tmp_path: str) -> None:
        with open(tmp_path, "wb") as fh:
            fh.write(payload)

    atomic_write_with(path, _write)


def _verify_and_rollback(
    pcb_path: str,
    uuid: str,
    expected: dict[str, Any],
    original_bytes: bytes,
    backup_path: str | None,
) -> dict[str, Any] | None:
    """Verify the saved item; restore the pre-write file on a mismatch.

    :returns: ``None`` when the write round-trips, otherwise the error
        dict.  A failed verification is never left on disk: the original
        bytes are written back before returning.
    """
    reason = _verify_written_item(pcb_path, uuid, expected)
    if reason is None:
        return None
    try:
        _restore_bytes(pcb_path, original_bytes)
    except OSError as exc:
        if backup_path is None:
            suffix = f"rollback failed: {exc}; no backup is available"
        else:
            suffix = f"rollback failed: {exc}; original content is in '{backup_path}'"
    else:
        suffix = "the change was rolled back"
    return {
        "error": f"Post-write verification failed: {reason} ({suffix})",
        "uuid": uuid,
    }


def register_pcb_text_tools(mcp: FastMCP) -> None:
    """Register PCB board-level text tools with the MCP server."""

    @mcp.tool()
    async def pcb_add_text(
        pcb_path: str,
        text: str,
        layer: str,
        x: float,
        y: float,
        rotation: float = 0.0,
        size: tuple[float, float] | None = None,
        thickness: float | None = None,
        bold: bool = False,
        italic: bool = False,
        justify: str = "center",
        mirror: bool | None = None,
        locked: bool = False,
        dry_run: bool = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Add a board-level text item (``gr_text``) to the PCB.

        PCB coordinates: mm, +X right, **+Y down**; rotation is
        **CCW-positive on screen** (0 = reading left→right, 90 = reading
        bottom→top).  Any angle is accepted and stored in ``[0, 360)``.

        Allowed layers: ``F.SilkS``, ``B.SilkS``, ``F.Fab``, ``B.Fab``,
        ``User.Drawings``, ``User.Comments``, ``User.1`` … ``User.9``.
        Copper, ``Edge.Cuts``, ``Margin`` and courtyard layers are
        rejected without touching the file.  ``User.Drawings`` /
        ``User.Comments`` are stored as ``Dwgs.User`` / ``Cmts.User``
        (KiCad's canonical file tokens).  A user layer missing from the
        board's ``(layers …)`` table is declared automatically, because
        KiCad refuses to load a board whose items sit on an undeclared
        user layer.

        ``size`` defaults to ``(1.0, 1.0)`` mm (height, width) and
        ``thickness`` to 0.15 mm; when omitted both are clamped up to the
        project's silkscreen minimums (``min_text_height`` /
        ``min_text_thickness``).  An explicit size/thickness below those
        minimums is rejected on ``F.SilkS``/``B.SilkS`` (KiCad DRC only
        checks silk); fab and user layers have no minimum.

        ``justify`` accepts ``center``, ``left``, ``right``, ``top``,
        ``bottom`` and horizontal+vertical pairs such as ``"left top"``.
        ``center`` is KiCad's default and emits no ``(justify …)`` clause.
        ``mirror`` defaults to True on back-side layers (``B.*``) and
        False elsewhere on add; an explicit value wins.  ``pcb_update_text``
        preserves the stored flag when ``mirror`` is omitted.

        ``bbox`` is a conservative upper bound, not exact stroke-font metrics:
        it assumes the widest glyph advance and over-reports narrow glyphs
        (``I`` inks about 0.43 × size).

        A ``.kicad_pcb.bak`` backup is created before writing, and the
        saved file is re-read to verify the item.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            text: Text content; a real newline starts a new line.
            layer: Target text layer.
            x: Anchor X in mm.
            y: Anchor Y in mm (+Y down).
            rotation: Text angle in degrees, CCW-positive on screen.
            size: ``(height, width)`` in mm; default ``(1.0, 1.0)``.
            thickness: Stroke width in mm; default 0.15.
            bold: Draw with a bold stroke.
            italic: Draw with an italic slant.
            justify: Alignment of the text about the anchor.
            mirror: Mirror the glyphs; default depends on the layer side.
            locked: Mark the item locked.
            dry_run: Compute the result but do not write the file.
            ctx: MCP context (unused).

        Returns:
            dict with uuid, layer, at (x/y/rotation), bbox, backup_path,
            pcb_path.  With ``dry_run=True``: uuid None, backup_path
            None and ``dry_run`` True.
        """
        if not is_text_layer(layer):
            return _layer_error(layer)
        canonical = canonical_layer(layer)
        if not isinstance(text, str):
            return {"error": "text must be a string"}
        if not _is_number(x) or not _is_number(y) or not _is_number(rotation):
            return {"error": "x, y and rotation must be finite numbers"}
        for name, value in (("bold", bold), ("italic", italic), ("locked", locked)):
            if not isinstance(value, bool):
                return {"error": f"{name} must be a boolean"}
        if mirror is not None and not isinstance(mirror, bool):
            return {"error": "mirror must be a boolean or None"}
        try:
            justify_flags = parse_justify(justify)
        except ValueError as exc:
            return {"error": str(exc)}

        height, width, stroke, error = _resolve_style(pcb_path, canonical, size, thickness)
        if error is not None:
            return error

        rotation = float(rotation) % 360.0
        effective_mirror = default_mirror(canonical) if mirror is None else mirror
        uuid = str(_uuid.uuid4())

        node = make_gr_text(
            text=text,
            layer=canonical,
            x=float(x),
            y=float(y),
            rotation=rotation,
            size_height=height,
            size_width=width,
            thickness=stroke,
            bold=bold,
            italic=italic,
            justify=justify_flags,
            mirror=effective_mirror,
            locked=locked,
            uuid=uuid,
        )
        expected = parse_text_item(node)

        if dry_run:
            return {
                "uuid": None,
                "layer": expected["layer"],
                "at": expected["at"],
                "bbox": expected["bbox"],
                "backup_path": None,
                "pcb_path": pcb_path,
                "dry_run": True,
            }

        data, error = _load_or_error(pcb_path)
        if error is not None:
            return error
        try:
            original_bytes = _snapshot(pcb_path)
        except OSError as exc:
            return {"error": f"Failed to read PCB file: {exc}"}
        ensure_layer_declared(data, canonical)
        data.append(node)
        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}

        verification_error = _verify_and_rollback(
            pcb_path, uuid, expected, original_bytes, backup_path
        )
        if verification_error is not None:
            return verification_error

        return {
            "uuid": uuid,
            "layer": expected["layer"],
            "at": expected["at"],
            "bbox": expected["bbox"],
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }

    @mcp.tool()
    async def pcb_list_text(
        pcb_path: str,
        layer: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List board-level text items (``gr_text``) on the PCB.

        PCB coordinates: mm, +X right, **+Y down**, rotation
        CCW-positive on screen.

        Each item has ``uuid``, ``text``, ``layer``, ``at`` (x/y/rotation),
        ``size`` (height/width), ``thickness``, ``bold``, ``italic``,
        ``justify`` (flags without ``mirror``), ``mirror``, ``locked`` and
        ``bbox`` (a conservative axis-aligned estimate).

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            layer: Optional layer name to filter on (e.g. ``"F.SilkS"``).
                ``User.Drawings``/``User.Comments`` and their file tokens
                ``Dwgs.User``/``Cmts.User`` are interchangeable.
            ctx: MCP context (unused).

        Returns:
            dict with items and count.
        """
        data, error = _load_or_error(pcb_path)
        if error is not None:
            return error
        items = get_text_items(data, layer=layer)
        return {"items": items, "count": len(items)}

    @mcp.tool()
    async def pcb_update_text(
        pcb_path: str,
        uuid: str,
        text: str | None = None,
        layer: str | None = None,
        x: float | None = None,
        y: float | None = None,
        rotation: float | None = None,
        size: tuple[float, float] | None = None,
        thickness: float | None = None,
        bold: bool | None = None,
        italic: bool | None = None,
        justify: str | None = None,
        mirror: bool | None = None,
        locked: bool | None = None,
        dry_run: bool = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Update one board-level text item, identified by uuid.

        Only the fields that are not None are considered, and only fields
        whose value actually changes are reported in ``updated``.  Use
        ``pcb_list_text`` to discover uuids.

        Moving/rotating is just ``x``/``y``/``rotation``.  A new layer must
        be a text layer.  When the effective layer is ``F.SilkS`` /
        ``B.SilkS`` the effective size and thickness are checked, not just
        supplied values: an explicit value below the minimum is refused,
        and so is an edit to an item whose stored size is below it (a
        stored thickness of 0 means KiCad's automatic stroke and is
        exempt).  ``rotation`` is normalized to ``[0, 360)`` and follows
        the CCW-positive-on-screen convention.  ``mirror`` is preserved
        when omitted — the per-layer default applies only on add, so an
        update never flips a flag the caller did not ask for.

        A ``.kicad_pcb.bak`` backup is created before writing, and the
        saved file is re-read to verify the item.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            uuid: Uuid of the text item to change.
            text: New text content.
            layer: New text layer.
            x: New anchor X in mm.
            y: New anchor Y in mm (+Y down).
            rotation: New angle in degrees, CCW-positive on screen.
            size: New ``(height, width)`` in mm.
            thickness: New stroke width in mm.
            bold: Bold on/off.
            italic: Italic on/off.
            justify: New alignment string.
            mirror: Mirror on/off.
            locked: Locked on/off.
            dry_run: Compute the change but do not write the file.
            ctx: MCP context (unused).

        Returns:
            dict with uuid, updated (only changed fields), bbox,
            backup_path, pcb_path.  With ``dry_run=True``: backup_path
            None and ``dry_run`` True.
        """
        data, error = _load_or_error(pcb_path)
        if error is not None:
            return error
        node = find_text_item(data, uuid)
        if node is None:
            return {"error": f"No text item with uuid '{uuid}'"}
        before = parse_text_item(node)

        if text is not None and not isinstance(text, str):
            return {"error": "text must be a string"}
        if layer is not None and not is_text_layer(layer):
            return _layer_error(layer)
        for name, value in (("x", x), ("y", y), ("rotation", rotation)):
            if value is not None and not _is_number(value):
                return {"error": f"{name} must be a finite number or None"}
        for name, value in (
            ("bold", bold),
            ("italic", italic),
            ("mirror", mirror),
            ("locked", locked),
        ):
            if value is not None and not isinstance(value, bool):
                return {"error": f"{name} must be a boolean or None"}

        effective_layer = (
            canonical_layer(before["layer"]) if layer is None else canonical_layer(layer)
        )
        height = width = stroke = 0.0
        if size is not None or thickness is not None:
            height, width, stroke, error = _resolve_style(
                pcb_path,
                effective_layer,
                size,
                thickness,
            )
            if error is not None:
                return error

        # A layer move can make an existing item illegal on silk even when
        # the caller supplies no new size/thickness, so check the effective
        # values (requested or stored) against the effective layer.
        if effective_layer in SILK_TEXT_LAYERS:
            min_height, min_thickness = _silk_minimums(pcb_path)
            effective_height = before["size"]["height"] if size is None else height
            effective_thickness = before["thickness"] if thickness is None else stroke
            if effective_height < min_height:
                return {
                    "error": (
                        f"size {effective_height:g} mm is below the silkscreen minimum "
                        f"{min_height:g} mm "
                        "(board.design_settings.rules.min_text_height)"
                    )
                }
            # A stored thickness of 0 means KiCad's automatic stroke width;
            # only an explicit (or stored) positive value is checked.
            if 0 < effective_thickness < min_thickness:
                return {
                    "error": (
                        f"thickness {effective_thickness:g} mm is below the silkscreen "
                        f"minimum {min_thickness:g} mm "
                        "(board.design_settings.rules.min_text_thickness)"
                    )
                }

        justify_flags: list[str] | None = None
        if justify is not None:
            try:
                justify_flags = parse_justify(justify)
            except ValueError as exc:
                return {"error": str(exc)}

        updated: dict[str, Any] = {}

        if text is not None and text != before["text"]:
            node[1] = text
            updated["text"] = text

        if layer is not None and canonical_layer(layer) != canonical_layer(before["layer"]):
            layer_node = _child(node, "layer")
            if layer_node is not None:
                layer_node[1] = canonical_layer(layer)
                updated["layer"] = display_layer(canonical_layer(layer))
                ensure_layer_declared(data, canonical_layer(layer))

        if x is not None or y is not None:
            new_x = float(x) if x is not None else before["at"]["x"]
            new_y = float(y) if y is not None else before["at"]["y"]
            if not _numbers_equal(new_x, before["at"]["x"]) or not _numbers_equal(
                new_y, before["at"]["y"]
            ):
                _apply_text_at(node, new_x, new_y)
                if not _numbers_equal(new_x, before["at"]["x"]):
                    updated["x"] = new_x
                if not _numbers_equal(new_y, before["at"]["y"]):
                    updated["y"] = new_y

        if rotation is not None:
            new_rotation = float(rotation) % 360.0
            if not _angles_equal(new_rotation, before["at"]["rotation"]):
                _apply_text_rotation(node, new_rotation)
                updated["rotation"] = new_rotation

        if size is not None and (
            not _numbers_equal(height, before["size"]["height"])
            or not _numbers_equal(width, before["size"]["width"])
        ):
            _apply_text_size(node, height, width)
            updated["size"] = {"height": height, "width": width}

        if thickness is not None and not _numbers_equal(stroke, before["thickness"]):
            _apply_text_thickness(node, stroke)
            updated["thickness"] = stroke

        if bold is not None and bold != before["bold"]:
            set_font_token(node, "bold", bold)
            updated["bold"] = bold

        if italic is not None and italic != before["italic"]:
            set_font_token(node, "italic", italic)
            updated["italic"] = italic

        new_justify = before["justify"] if justify_flags is None else justify_flags
        new_mirror = before["mirror"] if mirror is None else mirror
        if new_justify != before["justify"] or new_mirror != before["mirror"]:
            _apply_text_justify(node, list(new_justify) + (["mirror"] if new_mirror else []))
            if new_justify != before["justify"]:
                updated["justify"] = list(new_justify)
            if new_mirror != before["mirror"]:
                updated["mirror"] = new_mirror

        if locked is not None and locked != before["locked"]:
            set_locked(node, locked)
            updated["locked"] = locked

        after = parse_text_item(node)

        if dry_run:
            return {
                "uuid": uuid,
                "updated": updated,
                "bbox": after["bbox"],
                "backup_path": None,
                "pcb_path": pcb_path,
                "dry_run": True,
            }

        if not updated:
            # Nothing changed: do not rewrite the file or take a backup.
            return {
                "uuid": uuid,
                "updated": {},
                "bbox": after["bbox"],
                "backup_path": None,
                "pcb_path": pcb_path,
            }

        try:
            original_bytes = _snapshot(pcb_path)
        except OSError as exc:
            return {"error": f"Failed to read PCB file: {exc}"}
        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}

        verification_error = _verify_and_rollback(
            pcb_path, uuid, after, original_bytes, backup_path
        )
        if verification_error is not None:
            return verification_error

        return {
            "uuid": uuid,
            "updated": updated,
            "bbox": after["bbox"],
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }

    @mcp.tool()
    async def pcb_delete_text(
        pcb_path: str,
        uuid: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Delete one board-level text item, identified by uuid.

        Only the item with a matching uuid is removed; all other board
        content is untouched.  Use ``pcb_list_text`` to discover uuids.
        A ``.kicad_pcb.bak`` backup is created before writing.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            uuid: Uuid of the text item to remove.
            ctx: MCP context (unused).

        Returns:
            dict with uuid, removed (the deleted item), backup_path,
            pcb_path.  An unknown uuid returns an error dict.
        """
        data, error = _load_or_error(pcb_path)
        if error is not None:
            return error
        removed = remove_text_item(data, uuid)
        if removed is None:
            return {"error": f"No text item with uuid '{uuid}'"}
        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}
        return {
            "uuid": uuid,
            "removed": removed,
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }


__all__ = ["register_pcb_text_tools"]
