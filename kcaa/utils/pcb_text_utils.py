"""
Board-level ``gr_text`` helpers for KiCad PCB files.

Covers node construction, parsing, lookup/removal, layer validation and
the documented bounding-box estimate used by the PCB text tools.  No MCP
or file I/O lives here — callers load/save through
:mod:`kcaa.utils.pcb_sexp_utils`.

Coordinate convention (repo-wide for PCB tools):
  - Millimetres, +X right, **+Y down**; rotation is **CCW-positive on
    screen** (0 = reading left→right, 90 = reading bottom→top).
"""

import math
from typing import Any

import sexpdata

from kcaa.utils.sexp_utils import normalize_number
from kcaa.utils.sexp_utils import sym_str as _sym

#: Layers a board-level text item may live on, using the names KiCad's UI
#: shows.  Everything else (copper, Edge.Cuts, Margin, courtyards, …) is
#: rejected by the text tools.
ALLOWED_TEXT_LAYERS = frozenset(
    {
        "F.SilkS",
        "B.SilkS",
        "F.Fab",
        "B.Fab",
        "User.Drawings",
        "User.Comments",
        "User.1",
        "User.2",
        "User.3",
        "User.4",
        "User.5",
        "User.6",
        "User.7",
        "User.8",
        "User.9",
    }
)

#: Standard user layers as stored in the ``(layers …)`` table, with their
#: fixed KiCad layer ids.  ``User.Drawings``/``User.Comments`` are only UI
#: aliases: the file token is ``Dwgs.User``/``Cmts.User``, and kicad-cli
#: refuses to load a board whose items use the alias spelling.
_USER_LAYER_IDS = {
    "Dwgs.User": 17,
    "Cmts.User": 19,
    "User.1": 39,
    "User.2": 41,
    "User.3": 43,
    "User.4": 45,
    "User.5": 47,
    "User.6": 49,
    "User.7": 51,
    "User.8": 53,
    "User.9": 55,
}
_LAYER_ALIASES = {"User.Drawings": "Dwgs.User", "User.Comments": "Cmts.User"}
_LAYER_DISPLAY_NAMES = {canonical: alias for alias, canonical in _LAYER_ALIASES.items()}

#: Canonical file-layer tokens allowed for text items.
CANONICAL_TEXT_LAYERS = frozenset(_LAYER_ALIASES.get(layer, layer) for layer in ALLOWED_TEXT_LAYERS)

#: Layers whose text KiCad DRC checks for the silkscreen minimums.
SILK_TEXT_LAYERS = frozenset({"F.SilkS", "B.SilkS"})

#: Conservative per-character advance, in multiples of the glyph width.
#: KiCad's stroke font advances a little over one glyph width per
#: character; the widest glyph ink measured with kicad-cli 10.0.6 (``M``)
#: is ~1.06 × size, so 1.1 brackets every glyph.
_CHAR_ADVANCE_FACTOR = 1.1

#: Interline pitch, in multiples of the glyph height.  kicad-cli 10.0.6
#: renders ``MM\nMM`` at size 1 with an ink height of 2.610 mm, i.e. one
#: extra line adds 1.61 × height.
LINE_PITCH_FACTOR = 1.61

_JUSTIFY_TOKENS = frozenset({"center", "left", "right", "top", "bottom"})


def _make_sym(name: str) -> sexpdata.Symbol:
    return sexpdata.Symbol(name)


def _child(node: list[Any], key: str) -> list[Any] | None:
    """Return the first direct child of *node* whose head is *key*."""
    if not isinstance(node, list):
        return None
    for sub in node:
        if isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == key:
            return sub
    return None


def _grandchild(node: list[Any], parent_key: str, key: str) -> list[Any] | None:
    parent = _child(node, parent_key)
    return _child(parent, key) if parent is not None else None


def canonical_layer(layer: str) -> str:
    """Return the ``.kicad_pcb`` layer token for *layer*.

    ``User.Drawings``/``User.Comments`` are UI names; the file uses
    ``Dwgs.User``/``Cmts.User``.  Every other allowed layer is its own
    canonical name.
    """
    return _LAYER_ALIASES.get(layer, layer)


def display_layer(layer: str) -> str:
    """Return the KiCad UI name for a canonical file layer token."""
    return _LAYER_DISPLAY_NAMES.get(layer, layer)


def is_text_layer(layer: str) -> bool:
    """Return True when *layer* can carry a board-level text item."""
    return canonical_layer(layer) in CANONICAL_TEXT_LAYERS


def default_mirror(layer: str) -> bool:
    """Default mirror flag for a text layer: back-side layers mirror."""
    return canonical_layer(layer).startswith("B.")


def ensure_layer_declared(data: list[Any], layer: str) -> bool:
    """Declare *layer* in the board's ``(layers …)`` table when missing.

    KiCad refuses to load a board whose items sit on an undeclared user
    layer ("One or more items were found on undefined layers"), so a text
    added to ``User.N`` must also enable that layer.  Silkscreen and fab
    layers are standard and need no declaration.

    :returns: True when a declaration was appended.
    """
    canonical = canonical_layer(layer)
    layer_id = _USER_LAYER_IDS.get(canonical)
    if layer_id is None:
        return False
    table = None
    for node in data:
        if isinstance(node, list) and len(node) > 0 and _sym(node[0]) == "layers":
            table = node
            break
    if table is None:
        return False
    for entry in table[1:]:
        if isinstance(entry, list) and len(entry) >= 2 and _sym(entry[1]) == canonical:
            return False
    declaration: list[Any] = [layer_id, canonical, _make_sym("user")]
    display = _LAYER_DISPLAY_NAMES.get(canonical)
    if display is not None:
        declaration.append(display)
    table.append(declaration)
    return True


def parse_justify(justify: str) -> list[str]:
    """Return the KiCad justify flags for a user-facing *justify* string.

    ``"center"`` yields no flags (KiCad's default for a ``gr_text`` with
    no ``(justify …)`` clause); horizontal and vertical flags combine as
    ``"left top"`` etc.  ``"center"`` may appear with other tokens and is
    simply dropped.

    :raises ValueError: On an unknown token or a contradictory pair
        (``left`` + ``right``, ``top`` + ``bottom``).
    """
    tokens = [token.lower() for token in str(justify).split()]
    unknown = sorted(set(tokens) - _JUSTIFY_TOKENS)
    if unknown:
        raise ValueError(
            f"invalid justify tokens: {unknown}. Valid: center, left, right, top, bottom"
        )
    flags: list[str] = []
    if "left" in tokens and "right" in tokens:
        raise ValueError("justify must not contain both 'left' and 'right'")
    if "top" in tokens and "bottom" in tokens:
        raise ValueError("justify must not contain both 'top' and 'bottom'")
    for flag in ("left", "right", "top", "bottom"):
        if flag in tokens:
            flags.append(flag)
    return flags


def text_bbox(
    text: str,
    x: float,
    y: float,
    rotation: float,
    size_height: float,
    size_width: float,
    justify: list[str],
    thickness: float = 0.0,
    mirror: bool = False,
) -> dict[str, float]:
    """Conservative axis-aligned bounding box of a text item.

    The repo has no stroke-font metrics, so the box is an over-estimate:
    ``width = max_line_len_chars * 1.1 * size_width``,
    ``height = size_height + (n_lines - 1) * 1.61 * size_height``, plus
    ``thickness / 2`` of stroke on every side.  The unrotated box is
    anchored per *justify* — mirrored horizontally when *mirror* is set,
    matching the renderer's reflected glyph placement — and then rotated
    CCW on screen (KiCad file convention, +Y down) before being reduced
    to its axis-aligned bounds.  Narrow glyphs such as ``I`` (~0.43 ×
    size) are therefore still over-reported.

    :param text: Text content; ``\\n`` starts a new line.
    :param x: Anchor X in mm.
    :param y: Anchor Y in mm (+Y down).
    :param rotation: Text angle in degrees, CCW-positive on screen.
    :param size_height: Glyph height in mm.
    :param size_width: Glyph width in mm.
    :param justify: Effective justify flags (``left``/``right``/``top``/
        ``bottom``); empty means centred on both axes.
    :param thickness: Stroke width in mm; the box grows by half of it on
        each side (0 means automatic/unknown stroke width).
    :param mirror: True for mirrored glyphs; a left-justified mirrored
        item extends left of the anchor, exactly as it is drawn.
    :returns: ``{"x1", "y1", "x2", "y2"}`` in mm, ``x1 <= x2`` and
        ``y1 <= y2``.
    """
    lines = str(text).split("\n")
    max_line_len = max(len(line) for line in lines) if lines else 0
    width = max_line_len * _CHAR_ADVANCE_FACTOR * size_width
    height = size_height + (len(lines) - 1) * LINE_PITCH_FACTOR * size_height

    if "left" in justify:
        x0, x1 = 0.0, width
    elif "right" in justify:
        x0, x1 = -width, 0.0
    else:
        x0, x1 = -width / 2.0, width / 2.0

    # Mirrored text is reflected about the anchor in the renderer, so the
    # horizontal anchoring flips with it (left extends left of the anchor).
    if mirror:
        x0, x1 = -x1, -x0

    # +Y is down, so ``top`` means the anchor is the top edge and the
    # text body extends downwards.
    if "top" in justify:
        y0, y1 = 0.0, height
    elif "bottom" in justify:
        y0, y1 = -height, 0.0
    else:
        y0, y1 = -height / 2.0, height / 2.0

    if thickness:
        pad = thickness / 2.0
        x0 -= pad
        x1 += pad
        y0 -= pad
        y1 += pad

    rad = math.radians(rotation)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    xs: list[float] = []
    ys: list[float] = []
    for dx, dy in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
        # CCW on screen in a +Y-down frame: (x, y) -> (x·cos + y·sin,
        # y·cos - x·sin).
        xs.append(x + dx * cos_a + dy * sin_a)
        ys.append(y + dy * cos_a - dx * sin_a)

    return {"x1": min(xs), "y1": min(ys), "x2": max(xs), "y2": max(ys)}


def set_font_token(node: list[Any], token: str, enabled: bool) -> None:
    """Add or remove a bare font token (``bold``/``italic``) in *node*."""
    font = _child(_child(node, "effects"), "font")
    if font is None:
        if not enabled:
            return
        effects = [_make_sym("effects")]
        node.append(effects)
        font = [_make_sym("font")]
        effects.insert(0, font)
    present = any(isinstance(sub, sexpdata.Symbol) and _sym(sub) == token for sub in font)
    if enabled and not present:
        font.append(_make_sym(token))
    elif not enabled and present:
        font[:] = [
            sub for sub in font if not (isinstance(sub, sexpdata.Symbol) and _sym(sub) == token)
        ]


def set_locked(node: list[Any], locked: bool) -> None:
    """Add or remove the ``(locked yes)`` clause on a graphic item."""
    existing = _child(node, "locked")
    if existing is not None:
        node.remove(existing)
    if locked:
        uuid_index: int | None = None
        for index, sub in enumerate(node):
            if isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == "uuid":
                uuid_index = index
                break
        insert_at = uuid_index + 1 if uuid_index is not None else min(3, len(node))
        node.insert(insert_at, [_make_sym("locked"), _make_sym("yes")])


def make_gr_text(
    text: str,
    layer: str,
    x: float,
    y: float,
    rotation: float,
    size_height: float,
    size_width: float,
    thickness: float,
    bold: bool,
    italic: bool,
    justify: list[str],
    mirror: bool,
    locked: bool,
    uuid: str,
) -> list[Any]:
    """Build a KiCad 10 ``gr_text`` node.

    *justify* holds horizontal/vertical flags only; *mirror* is appended
    as the ``mirror`` token inside the same ``(justify …)`` clause.  The
    ``at`` angle token is omitted when *rotation* is 0, matching what
    KiCad writes.

    :returns: A new S-expression node (not inserted anywhere).
    """
    rotation = normalize_number(rotation % 360.0)
    if rotation == 0:
        at_node: list[Any] = [_make_sym("at"), normalize_number(x), normalize_number(y)]
    else:
        at_node = [
            _make_sym("at"),
            normalize_number(x),
            normalize_number(y),
            rotation,
        ]

    node: list[Any] = [
        _make_sym("gr_text"),
        str(text),
        at_node,
        [_make_sym("layer"), canonical_layer(layer)],
        [_make_sym("uuid"), str(uuid)],
    ]
    if locked:
        node.append([_make_sym("locked"), _make_sym("yes")])

    font: list[Any] = [
        _make_sym("font"),
        [_make_sym("size"), normalize_number(size_height), normalize_number(size_width)],
    ]
    if thickness:
        font.append([_make_sym("thickness"), normalize_number(thickness)])
    if bold:
        font.append(_make_sym("bold"))
    if italic:
        font.append(_make_sym("italic"))

    effects: list[Any] = [_make_sym("effects"), font]
    flags = list(justify)
    if mirror:
        flags.append("mirror")
    if flags:
        effects.append([_make_sym("justify")] + [_make_sym(flag) for flag in flags])
    node.append(effects)

    return node


def parse_text_item(node: list[Any]) -> dict[str, Any]:
    """Parse one ``gr_text`` node into the tool-facing item dict.

    :param node: A ``gr_text`` S-expression node.
    :returns: ``uuid``, ``text``, ``layer``, ``at`` (x/y/rotation), ``size``
        (height/width), ``thickness``, ``bold``, ``italic``, ``justify``
        (flags without ``mirror``), ``mirror``, ``locked`` and ``bbox``.
    """
    text = str(node[1]) if len(node) > 1 and isinstance(node[1], str) else ""

    at_node = _child(node, "at")
    x = float(at_node[1]) if at_node is not None and len(at_node) > 1 else 0.0
    y = float(at_node[2]) if at_node is not None and len(at_node) > 2 else 0.0
    rotation = float(at_node[3]) if at_node is not None and len(at_node) > 3 else 0.0

    layer_node = _child(node, "layer")
    layer = (
        display_layer(_sym(layer_node[1])) if layer_node is not None and len(layer_node) > 1 else ""
    )

    uuid_node = _child(node, "uuid")
    uuid = _sym(uuid_node[1]) if uuid_node is not None and len(uuid_node) > 1 else ""

    font = _grandchild(node, "effects", "font")
    size_node = _child(font, "size") if font is not None else None
    if size_node is not None and len(size_node) > 1:
        size_height = float(size_node[1])
        size_width = float(size_node[2]) if len(size_node) > 2 else size_height
    else:
        size_height = size_width = 1.0
    thickness_node = _child(font, "thickness") if font is not None else None
    thickness = float(thickness_node[1]) if thickness_node is not None else 0.0

    font_tokens = {_sym(sub) for sub in font or [] if isinstance(sub, sexpdata.Symbol)}
    bold = "bold" in font_tokens
    italic = "italic" in font_tokens

    justify_node = _grandchild(node, "effects", "justify")
    stored_flags = [_sym(value) for value in justify_node[1:]] if justify_node is not None else []
    mirror = "mirror" in stored_flags
    justify = [flag for flag in stored_flags if flag != "mirror"]

    locked_node = _child(node, "locked")
    locked = locked_node is not None and (
        len(locked_node) == 1
        or (len(locked_node) > 1 and _sym(locked_node[1]).lower() not in ("no", "false", "0"))
    )

    rotation %= 360.0

    return {
        "uuid": uuid,
        "text": text,
        "layer": layer,
        "at": {"x": x, "y": y, "rotation": rotation},
        "size": {"height": size_height, "width": size_width},
        "thickness": thickness,
        "bold": bold,
        "italic": italic,
        "justify": justify,
        "mirror": mirror,
        "locked": locked,
        "bbox": text_bbox(
            text,
            x,
            y,
            rotation,
            size_height,
            size_width,
            justify,
            thickness,
            mirror,
        ),
    }


def get_text_items(data: list[Any], layer: str | None = None) -> list[dict[str, Any]]:
    """Return parsed ``gr_text`` items, optionally filtered to one layer.

    :param data: Parsed PCB S-expression tree.
    :param layer: Layer name to keep (``User.Drawings`` and ``Dwgs.User``
        are interchangeable), or ``None`` for every layer.
    """
    items: list[dict[str, Any]] = []
    for node in data:
        if not (isinstance(node, list) and len(node) > 0 and _sym(node[0]) == "gr_text"):
            continue
        item = parse_text_item(node)
        if layer is not None and canonical_layer(item["layer"]) != canonical_layer(layer):
            continue
        items.append(item)
    return items


def find_text_item(data: list[Any], uuid: str) -> list[Any] | None:
    """Return the ``gr_text`` node whose uuid is *uuid*, or ``None``."""
    for node in data:
        if not (isinstance(node, list) and len(node) > 0 and _sym(node[0]) == "gr_text"):
            continue
        uuid_node = _child(node, "uuid")
        if uuid_node is not None and len(uuid_node) > 1 and _sym(uuid_node[1]) == uuid:
            return node
    return None


def remove_text_item(data: list[Any], uuid: str) -> dict[str, Any] | None:
    """Remove the ``gr_text`` node with *uuid* from *data* in-place.

    :returns: The removed item dict, or ``None`` when no item matched.
    """
    node = find_text_item(data, uuid)
    if node is None:
        return None
    removed = parse_text_item(node)
    data.remove(node)
    return removed
