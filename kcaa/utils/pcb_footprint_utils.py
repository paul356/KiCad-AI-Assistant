"""
Helpers for working with footprint S-expression nodes inside a PCB tree.

Handles: locating footprints, reading/writing the `at` position, and
reading/writing named `property` entries.  The layer-flip map used by
flip_footprint also lives here.

Also includes the PCB → library export helpers: iterating board-embedded
footprint nodes, normalizing them into library-ready `.kicad_mod` nodes,
and serializing/writing them without overwriting existing files, plus the
KiCad ≤5 → KiCad 10 legacy footprint upgrade used when loading library
footprints and boards.
"""

from collections.abc import Iterator
import copy
import logging
import math
import os
import re
from typing import Any
import uuid

import sexpdata

from kcaa.utils.atomic_io import atomic_write_text
from kcaa.utils.sexp_utils import normalize_number
from kcaa.utils.sexp_utils import sym_str as _sym

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Layer flip map — F.* ↔ B.*
# ---------------------------------------------------------------------------

LAYER_FLIP_MAP: dict[str, str] = {
    # Dot-separated layer names
    "F.Cu": "B.Cu",
    "B.Cu": "F.Cu",
    "F.Adhes": "B.Adhes",
    "B.Adhes": "F.Adhes",
    # KiCad writes the layer id as "F.Adhes" and the long spelling as the
    # entry's user name ("F.Adhesive"); accept the long form too in case a
    # file uses it as the id.
    "F.Adhesive": "B.Adhesive",
    "B.Adhesive": "F.Adhesive",
    "F.Paste": "B.Paste",
    "B.Paste": "F.Paste",
    "F.SilkS": "B.SilkS",
    "B.SilkS": "F.SilkS",
    "F.Mask": "B.Mask",
    "B.Mask": "F.Mask",
    "F.Fab": "B.Fab",
    "B.Fab": "F.Fab",
    "F.Courtyard": "B.Courtyard",
    "B.Courtyard": "F.Courtyard",
    # Canonical courtyard name (the "F.Courtyard" aliases above are
    # user names KiCad writes as secondary strings, not the layer id)
    "F.CrtYd": "B.CrtYd",
    "B.CrtYd": "F.CrtYd",
    # Underscore aliases
    "F_Cu": "B_Cu",
    "B_Cu": "F_Cu",
    "F_Fab": "B_Fab",
    "B_Fab": "F_Fab",
    "F_SilkS": "B_SilkS",
    "B_SilkS": "F_SilkS",
    "F_Mask": "B_Mask",
    "B_Mask": "F_Mask",
    "F_Paste": "B_Paste",
    "B_Paste": "F_Paste",
    "F_Courtyard": "B_Courtyard",
    "B_Courtyard": "F_Courtyard",
    "F_Adhes": "B_Adhes",
    "B_Adhes": "F_Adhes",
}


# ---------------------------------------------------------------------------
# Legacy (KiCad ≤5) footprint upgrade
# ---------------------------------------------------------------------------

_LEGACY_ARC_TAGS = frozenset({"fp_arc", "gr_arc", "arc"})
_LEGACY_TEXT_PROPERTIES = {"reference": "Reference", "value": "Value"}


def _arc_xy(node: list[Any]) -> tuple[float, float] | None:
    """Return the first two numeric coordinates of *node*, or None."""
    if len(node) < 3:
        return None
    try:
        return float(node[1]), float(node[2])
    except (TypeError, ValueError):
        return None


def upgrade_legacy_arc(node: list[Any]) -> bool:
    """Rewrite a legacy ``(start/end/angle)`` arc to KiCad 10 ``(start/mid/end)``.

    KiCad ≤5 stored a footprint/board arc as centre (``start``), arc start
    point (``end``) and a signed sweep ``angle`` in degrees.  KiCad 10 stores
    three points ``start``/``mid``/``end``; leaving the legacy form in a
    board makes KiCad 10 refuse to load it (``Expecting 'mid'``).  Modern
    arcs (already carrying ``mid``) and non-arc nodes are left untouched.

    The sweep-dependent point order matches KiCad's own legacy loader: a
    positive angle keeps ``start`` at the legacy end point, a negative angle
    swaps the endpoints so the stored start→mid→end sweep is positive.

    :returns: True when *node* was rewritten in place.
    """
    if not (isinstance(node, list) and node and _sym(node[0]) in _LEGACY_ARC_TAGS):
        return False
    children = [sub for sub in node[1:] if isinstance(sub, list) and sub]
    start_node = next((s for s in children if _sym(s[0]) == "start"), None)
    end_node = next((s for s in children if _sym(s[0]) == "end"), None)
    angle_node = next((s for s in children if _sym(s[0]) == "angle"), None)
    if start_node is None or end_node is None or angle_node is None:
        return False
    if any(_sym(s[0]) == "mid" for s in children):
        return False
    center = _arc_xy(start_node)
    start_point = _arc_xy(end_node)
    if center is None or start_point is None or len(angle_node) < 2:
        return False
    try:
        sweep = float(angle_node[1])
    except (TypeError, ValueError):
        return False

    cx, cy = center
    dx, dy = start_point[0] - cx, start_point[1] - cy

    def _rotated(degrees: float) -> tuple[float, float]:
        rad = math.radians(degrees)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        return cx + dx * cos_a - dy * sin_a, cy + dx * sin_a + dy * cos_a

    end_point = _rotated(sweep)
    mid_point = _rotated(sweep / 2.0)
    if sweep < 0:
        start_point, end_point = end_point, start_point

    def _point(name: str, xy: tuple[float, float]) -> list[Any]:
        return [
            sexpdata.Symbol(name),
            normalize_number(round(xy[0], 6)),
            normalize_number(round(xy[1], 6)),
        ]

    rebuilt: list[Any] = [
        node[0],
        _point("start", start_point),
        _point("mid", mid_point),
        _point("end", end_point),
    ]
    for sub in node[1:]:
        if isinstance(sub, list) and sub and _sym(sub[0]) in ("start", "mid", "end", "angle"):
            continue
        rebuilt.append(sub)
    node[:] = rebuilt
    return True


def _strip_legacy_fp_text_hide(node: list[Any]) -> bool:
    """Remove legacy hide markers from *node* and return whether it was hidden.

    KiCad 6/7 writes visibility as a bare ``hide`` token (directly or inside
    ``(effects ...)``); KiCad 10 writes a node-level ``(hide yes)`` on the
    property.  Removing every legacy marker lets the caller re-emit one
    canonical node-level marker while preserving all effects/justify data.
    """
    hidden = False
    for index in range(len(node) - 1, 2, -1):
        sub = node[index]
        if isinstance(sub, sexpdata.Symbol) and str(sub) == "hide":
            hidden = True
            del node[index]
            continue
        if not (isinstance(sub, list) and sub):
            continue
        key = _sym(sub[0])
        if key == "hide":
            if not (len(sub) > 1 and _sym(sub[1]) == "no"):
                hidden = True
            del node[index]
        elif key == "effects":
            for eff_index in range(len(sub) - 1, 0, -1):
                eff = sub[eff_index]
                if isinstance(eff, sexpdata.Symbol) and str(eff) == "hide":
                    hidden = True
                    del sub[eff_index]
                elif isinstance(eff, list) and eff and _sym(eff[0]) == "hide":
                    if not (len(eff) > 1 and _sym(eff[1]) == "no"):
                        hidden = True
                    del sub[eff_index]
    return hidden


def _upgrade_legacy_fp_text(node: list[Any], existing_properties: set[str]) -> bool:
    """Convert a legacy ``fp_text reference/value`` to a board ``property``.

    Legacy modules and KiCad 6/7-shaped ``(footprint ...)`` board nodes carry
    the designator/value as ``fp_text`` children; KiCad 10 board footprints
    expose them as ``property`` nodes, which is also what every kcaa board
    reader looks up.  An existing property of the same name wins: the legacy
    ``fp_text`` is left untouched instead of creating a duplicate.  Position,
    layer, text, effects and justification are preserved; bare legacy hide
    markers become the node-level ``(hide yes)`` KiCad 10 writes.
    """
    if not (isinstance(node, list) and len(node) >= 3 and _sym(node[0]) == "fp_text"):
        return False
    prop_name = _LEGACY_TEXT_PROPERTIES.get(_sym(node[1]))
    if prop_name is None or prop_name in existing_properties:
        return False
    value = node[2]
    if isinstance(value, bool) or not isinstance(value, (str, sexpdata.Symbol, int, float)):
        return False
    hidden = _strip_legacy_fp_text_hide(node)
    node[0] = sexpdata.Symbol("property")
    node[1] = prop_name
    node[2] = str(value)
    if hidden:
        _set_fp_property_hidden(node)
    existing_properties.add(prop_name)
    return True


def upgrade_legacy_footprint_node(node: list[Any]) -> list[Any]:
    """Upgrade a parsed legacy footprint node to KiCad 10 board form in place.

    Accepts a parsed ``.kicad_mod`` or board footprint node.  A legacy
    ``(module ...)`` head becomes ``(footprint ...)`` (and its unquoted name
    is normalized to a string); legacy ``fp_text reference``/``value``
    children become board ``property`` nodes whenever no property of that
    field already exists (an existing property wins, so mixed files never
    gain duplicate properties); legacy ``(start/end/angle)`` arcs become
    KiCad 10 ``(start/mid/end)`` arcs.  Modern ``(footprint ...)`` nodes keep
    unrelated ``fp_text user`` children as-is and still get legacy arcs
    repaired.  Returns *node*.
    """
    if not (
        isinstance(node, list)
        and len(node) >= 2
        and isinstance(node[0], sexpdata.Symbol)
        and _sym(node[0]) in ("footprint", "module")
    ):
        return node
    if _sym(node[0]) == "module":
        node[0] = sexpdata.Symbol("footprint")
    if isinstance(node[1], sexpdata.Symbol):
        node[1] = str(node[1])
    existing_properties = {
        _sym(child[1])
        for child in node[2:]
        if isinstance(child, list) and len(child) >= 2 and _sym(child[0]) == "property"
    }
    for child in node[2:]:
        if not (isinstance(child, list) and child):
            continue
        head = _sym(child[0])
        if head in _LEGACY_ARC_TAGS:
            upgrade_legacy_arc(child)
        elif head == "fp_text":
            _upgrade_legacy_fp_text(child, existing_properties)
    return node


def find_footprint(data: list[Any], reference: str) -> list[Any]:
    """Return the footprint S-expression node matching *reference*.

    :param data: Parsed PCB S-expression tree (from load_pcb).
    :param reference: Footprint reference designator, e.g. ``"R1"``.
    :returns: The footprint list node.
    :raises KeyError: If no footprint with that reference is found.
    """
    for item in data:
        if not (isinstance(item, list) and len(item) > 0):
            continue
        if _sym(item[0]) != "footprint":
            continue
        ref = get_fp_reference(item)
        if ref == reference:
            return item
    raise KeyError(f"Footprint '{reference}' not found in PCB")


def get_fp_reference(fp_node: list[Any]) -> str | None:
    """Extract the Reference value from a footprint node.

    Reads the ``(property "Reference" ...)`` node KiCad 10 writes.
    """
    for sub in fp_node:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "property":
            name = _sym(sub[1])
            if name == "Reference":
                return _sym(sub[2])
    return None


def get_fp_at(fp_node: list[Any]) -> tuple[float, float, float]:
    """Return ``(x, y, rotation)`` from a footprint's ``at`` entry.

    Rotation defaults to 0.0 if absent.
    """
    for sub in fp_node:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "at":
            x = float(sub[1])
            y = float(sub[2])
            rot = float(sub[3]) if len(sub) > 3 else 0.0
            return x, y, rot
    return 0.0, 0.0, 0.0


def get_fp_locked(fp_node: list[Any]) -> bool:
    """Return True when the footprint carries a ``(locked yes)`` child.

    KiCad writes ``(locked yes)`` only for locked footprints; an absent node
    means unlocked.
    """
    for sub in fp_node:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "locked":
            return _sym(sub[1]) == "yes"
    return False


# Children that carry board-space geometry or per-instance data.  The
# footprint-level ``uuid`` and ``at`` must precede every one of them (see
# ``fp_header_insert_index``).
_FP_AT_BODY_TYPES = frozenset(
    {
        "pad",
        "fp_line",
        "fp_rect",
        "fp_circle",
        "fp_arc",
        "fp_poly",
        "fp_curve",
        "fp_text",
        "fp_text_box",
        "property",
        "model",
        "zone",
        "group",
    }
)


def fp_header_insert_index(fp_node: list[Any]) -> int:
    """Return the index just past a footprint's ``layer``/``uuid`` header.

    This is the canonical slot for the board-instance ``uuid`` and for the
    footprint-level ``at`` node: KiCad writes ``layer``, ``uuid``, then
    ``at``, always before any geometry.  The order matters because KiCad
    applies the footprint rotation to pads while parsing, and pads store
    absolute board-space angles; an ``at`` placed after the pads rotates
    every pad a second time.

    The header children may appear in either order and either may be
    absent; the index is always just past whichever of them precede the
    first geometry/property child.  Without any header child the slot is
    immediately before that first geometry/property child, or at the end
    of the node when it has none.
    """
    body_index = len(fp_node)
    for index, sub in enumerate(fp_node):
        if isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) in _FP_AT_BODY_TYPES:
            body_index = index
            break

    header_index = None
    for index in range(body_index):
        sub = fp_node[index]
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) in ("layer", "uuid"):
            header_index = index

    return body_index if header_index is None else header_index + 1


def set_fp_at(fp_node: list[Any], x: float, y: float, rotation: float) -> None:
    """Update the ``at`` entry of a footprint node in-place.

    The node is kept (or moved) in KiCad's canonical position — after the
    footprint header (``layer`` and ``uuid``) and before any pad or other
    geometry, since KiCad applies the footprint rotation to pads while
    parsing and pads store absolute board-space angles.
    An existing ``at`` in the wrong slot is relocated rather than copied, so
    the call stays idempotent and repairs nodes written by older versions.

    Also propagates any rotation change to child ``pad``, ``property``, and
    ``fp_text`` nodes, which store their orientation as absolute board-space
    degrees (CCW-positive, same convention as the footprint) in KiCad 10
    PCB format.
    """
    at_node = None
    at_index = None
    for index, sub in enumerate(fp_node):
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "at":
            at_node = sub
            at_index = index
            break

    if at_node is None:
        at_node = [sexpdata.Symbol("at"), x, y, rotation]
        old_rot = 0.0
    else:
        old_rot = float(at_node[3]) if len(at_node) > 3 else 0.0
        at_node[1] = x
        at_node[2] = y
        if len(at_node) > 3:
            at_node[3] = rotation
        elif rotation != 0.0:
            at_node.append(rotation)

    target = fp_header_insert_index(fp_node)
    if at_index is None:
        fp_node.insert(target, at_node)
    elif at_index != target:
        fp_node.pop(at_index)
        if at_index < target:
            target -= 1
        fp_node.insert(target, at_node)

    _propagate_rotation_delta(fp_node, rotation - old_rot)


def get_fp_property(fp_node: list[Any], name: str) -> str | None:
    """Return the value of a named ``property`` in a footprint node, or None."""
    for sub in fp_node:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "property":
            prop_name = _sym(sub[1])
            if prop_name == name:
                return _sym(sub[2])
    return None


def set_fp_property(fp_node: list[Any], name: str, value: str) -> bool:
    """Update a named ``property`` in a footprint node in-place.

    :returns: True if the property was found and updated; False if not found.
    """
    for sub in fp_node:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "property":
            prop_name = _sym(sub[1])
            if prop_name == name:
                sub[2] = value
                return True
    return False


def _fp_property_is_hidden(node: list[Any]) -> bool:
    """True when a property node carries a hide marker.

    KiCad serializes footprint property visibility as a ``hide`` token.
    Files written by current KiCad (8/9/10) put it directly on the property
    node as ``(hide yes)``; the legacy form, still read on input, is a bare
    ``(hide)`` token inside the node's ``(effects ...)`` block.  A node with
    no hide token (or an explicit ``(hide no)``) is visible.
    """
    for sub in node[3:]:
        if not (isinstance(sub, list) and len(sub) > 0):
            continue
        key = _sym(sub[0])
        if key == "hide":
            if len(sub) > 1 and _sym(sub[1]) == "no":
                continue
            return True
        if key == "effects":
            for eff in sub[1:]:
                is_hide = (isinstance(eff, sexpdata.Symbol) and str(eff) == "hide") or (
                    isinstance(eff, list) and len(eff) > 0 and _sym(eff[0]) == "hide"
                )
                if is_hide and not (
                    isinstance(eff, list) and len(eff) > 1 and _sym(eff[1]) == "no"
                ):
                    return True
    return False


def _set_fp_property_hidden(node: list[Any]) -> None:
    """Mark a property node hidden with a node-level ``(hide yes)`` marker.

    Matches what KiCad 10 itself writes: the marker is a direct child of the
    property node, after any ``(at ...)``/``(layer ...)`` and before
    ``(uuid ...)``/``(effects ...)``.  KiCad applies hide tokens
    sequentially and the last one wins, so the new ``(hide yes)`` is always
    the trailing hide token: the insertion anchor is the later of the walk
    position and the slot right after the last hide token found anywhere in
    the node's children — a stale hand-written ``(hide no)`` stays ordered
    before it no matter where it sits.  Idempotent: a node that already
    carries a hide marker (in any accepted form) is left untouched.
    """
    if _fp_property_is_hidden(node):
        return
    hide = [sexpdata.Symbol("hide"), sexpdata.Symbol("yes")]
    insert_at = len(node)
    for index in range(3, len(node)):
        sub = node[index]
        if isinstance(sub, sexpdata.Symbol):
            if str(sub) == "hide":
                insert_at = index + 1
                continue
            break
        if not (isinstance(sub, list) and len(sub) > 0):
            break
        key = _sym(sub[0])
        if key in ("at", "layer") or key == "hide":
            insert_at = index + 1
        else:
            break
    # Hand-written hide tokens can sit past the walk's break point (after
    # uuid/effects); anchor after the LAST one in the node regardless.
    for index in range(len(node) - 1, 2, -1):
        sub = node[index]
        is_hide = (isinstance(sub, sexpdata.Symbol) and str(sub) == "hide") or (
            isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == "hide"
        )
        if is_hide:
            insert_at = max(insert_at, index + 1)
            break
    node.insert(insert_at, hide)


def upsert_fp_property(fp_node: list[Any], name: str, value: str, *, hidden: bool = False) -> None:
    """Update a named property in a footprint node, or create it if absent.

    Unlike ``set_fp_property``, this never fails: if the property does not
    exist it is appended as a minimal ``(property name value)`` node.

    This is the lightweight shape for agent-internal markers (e.g.
    ``placement_group``); it deliberately carries no ``at``/``layer``/
    ``uuid``/``effects``.  For a user-visible assembly field, use
    :func:`create_fp_property`, which produces a full KiCad-shaped node
    cloned from the footprint's ``Value`` property.

    When *hidden* is true the node is marked invisible on the PCB canvas
    with a node-level ``(hide yes)`` marker — the form KiCad 10 writes
    for hidden properties.  A pre-existing node that is still visible gets
    the marker added as well, so markers written by older servers are
    healed on the next update.  Hidden is a presentation flag for
    agent-internal metadata (e.g. the ``placement_group`` marker), never a
    value change.  With the default ``hidden=False`` the node's visibility
    is never touched, keeping callers like the Reference designator exactly
    as visible as before.
    """
    node = None
    for sub in fp_node:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "property":
            prop_name = _sym(sub[1])
            if prop_name == name:
                node = sub
                break
    if node is None:
        node = [sexpdata.Symbol("property"), name, value]
        if hidden:
            node.append([sexpdata.Symbol("hide"), sexpdata.Symbol("yes")])
        fp_node.append(node)
        return
    node[2] = value
    if hidden:
        _set_fp_property_hidden(node)


def create_fp_property(fp_node: list[Any], name: str, value: str) -> bool:
    """Append a full KiCad-shaped property cloned from the footprint's ``Value``.

    Unlike :func:`upsert_fp_property`, which writes a minimal
    ``(property name value)`` marker, this produces the node KiCad itself
    would author for a user-visible assembly field: the footprint's own
    ``Value`` property is deep-copied, renamed, given *value* and a fresh
    uuid, and marked ``(hide yes)`` (only Reference and Value are visible
    on the canvas).  The clone's ``at``/``layer``/``effects`` shape is kept.

    The new node is inserted as a **direct child of the footprint**, right
    after the last existing ``property`` child (KiCad's writer order).  It
    is never nested inside an existing property.

    :returns: True if the property was added; False if the footprint has no
        ``Value`` node to clone.
    """
    template = None
    last_property_index = -1
    for index, sub in enumerate(fp_node):
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "property":
            last_property_index = index
            if template is None and _sym(sub[1]) == "Value":
                template = sub
    if template is None:
        return False
    insert_at = last_property_index + 1

    new_prop = copy.deepcopy(template)
    new_prop[1] = name
    new_prop[2] = value
    fresh_uuid = str(uuid.uuid4())
    for sub in new_prop:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "uuid":
            sub[1] = fresh_uuid
            break
    else:
        new_prop.append([sexpdata.Symbol("uuid"), fresh_uuid])
    if not any(
        isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == "effects" for sub in new_prop
    ):
        # Keep the created property full-shape even when its template is a
        # legacy fp_text/Value node that omitted effects (KiCad's default).
        new_prop.append(
            [
                sexpdata.Symbol("effects"),
                [
                    sexpdata.Symbol("font"),
                    [sexpdata.Symbol("size"), 1.27, 1.27],
                ],
            ]
        )
    _set_fp_property_hidden(new_prop)
    fp_node.insert(insert_at, new_prop)
    return True


def get_fp_layer(fp_node: list[Any]) -> str | None:
    """Return the primary layer of a footprint (e.g. ``'F.Cu'``)."""
    for sub in fp_node:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "layer":
            return _sym(sub[1])
    return None


# Child node types whose `at` rotation must track footprint rotation.
# In KiCad 10 PCB format pads and property/fp_text nodes store absolute
# board-space rotation.  When the footprint rotates by delta, their stored
# angle advances by the same +delta (the sign KiCad uses for pads too).
#
# fp_text_box is deliberately NOT here: it has no `(at ...)` node, its
# `(angle ...)` is already footprint-relative, so a rotation keeps it valid.
_PAD_TYPES = {"pad"}
_TEXT_TYPES = {"property", "fp_text"}
_ROTATING_CHILD_TYPES = _PAD_TYPES | _TEXT_TYPES


def _propagate_rotation_delta(fp_node: list[Any], delta: float) -> None:
    """Add *delta* degrees to the ``at`` rotation of pads and text children.

    Only ``pad`` and ``property``/``fp_text`` nodes (which store an absolute
    board-space angle in their ``at`` node) receive ``+delta``.  Text boxes
    store a footprint-relative ``(angle ...)`` and are left untouched.  The
    result is normalised to [0, 360).
    """
    if delta == 0.0:
        return
    for child in fp_node:
        if not (isinstance(child, list) and len(child) >= 1):
            continue
        child_type = _sym(child[0])
        if child_type not in _ROTATING_CHILD_TYPES:
            continue
        for sub in child:
            if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "at":
                old_rot = float(sub[3]) if len(sub) > 3 else 0.0
                new_rot = normalize_number((old_rot + delta) % 360)
                if len(sub) > 3:
                    sub[3] = new_rot
                elif new_rot != 0.0:
                    sub.append(new_rot)
                break


# ---------------------------------------------------------------------------
# Text field geometry — board properties and fp_text user nodes
# ---------------------------------------------------------------------------

_DEFAULT_TEXT_SIZE_MM = 1.27


def _child(node: Any, key: str) -> list[Any] | None:
    """Return the first direct child of *node* whose head is *key*."""
    if not isinstance(node, list):
        return None
    for sub in node:
        if isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == key:
            return sub
    return None


def _fp_text_field_name(node: list[Any]) -> str:
    """Return the user-facing field name for a ``property``/``fp_text user`` node."""
    if _sym(node[0]) == "property":
        return _sym(node[1])
    # ``fp_text user "NAME"`` carries the field name as its text value.
    return _sym(node[2]) if len(node) > 2 else ""


def iter_fp_text_fields(fp_node: list[Any]) -> Iterator[tuple[str, list[Any]]]:
    """Yield ``(field_name, node)`` for every text field of a footprint.

    Supports KiCad 10 ``property`` nodes and ``fp_text user`` nodes. Board-side
    ``fp_text reference``/``fp_text value`` are the pre-KiCad-10 dialect and are
    ignored. ``fp_text_box`` is intentionally
    excluded: it has no ``(at ...)`` node and is handled by the flip path;
    text boxes are out of scope for this change.
    """
    for sub in fp_node:
        if not (isinstance(sub, list) and len(sub) >= 3):
            continue
        key = _sym(sub[0])
        if key == "property":
            yield _sym(sub[1]), sub
        elif key == "fp_text" and _sym(sub[1]) == "user":
            yield _fp_text_field_name(sub), sub


def find_fp_text_field(fp_node: list[Any], field: str) -> tuple[str, list[Any]] | None:
    """Return ``(canonical_field_name, node)`` matching *field* case-insensitively."""
    target = field.casefold()
    for name, node in iter_fp_text_fields(fp_node):
        if name.casefold() == target:
            return name, node
    return None


def fp_local_to_world(
    fp_x: float, fp_y: float, fp_rotation: float, dx: float, dy: float
) -> tuple[float, float]:
    """Transform a footprint-local offset to board coordinates (mm, +Y down)."""
    theta = math.radians(fp_rotation)
    cos_t = math.cos(theta)
    sin_t = math.sin(theta)
    return fp_x + dx * cos_t + dy * sin_t, fp_y - dx * sin_t + dy * cos_t


def fp_world_to_local(
    fp_x: float, fp_y: float, fp_rotation: float, x: float, y: float
) -> tuple[float, float]:
    """Transform board coordinates to a footprint-local offset (mm, +Y down)."""
    theta = math.radians(fp_rotation)
    cos_t = math.cos(theta)
    sin_t = math.sin(theta)
    offset_x = x - fp_x
    offset_y = y - fp_y
    return offset_x * cos_t - offset_y * sin_t, offset_x * sin_t + offset_y * cos_t


def get_fp_text_geometry(fp_node: list[Any], node: list[Any]) -> dict[str, Any]:
    """Return the geometry/style of one footprint text field.

    ``x``/``y`` are board coordinates derived from the node's local ``at``
    offset and the footprint's placement/rotation.  ``rotation_deg`` and the
    ``justify`` flags are returned exactly as stored in the file.
    """
    fp_x, fp_y, fp_rotation = get_fp_at(fp_node)

    dx = dy = 0.0
    rotation = 0.0
    at_node = _child(node, "at")
    if at_node is not None:
        if len(at_node) > 1:
            dx = float(at_node[1])
        if len(at_node) > 2:
            dy = float(at_node[2])
        if len(at_node) > 3:
            rotation = float(at_node[3])

    effects = _child(node, "effects")
    font = _child(effects, "font")
    size_node = _child(font, "size")
    if size_node is not None and len(size_node) > 1:
        size_h = float(size_node[1])
        size_w = float(size_node[2]) if len(size_node) > 2 else size_h
    else:
        size_h = size_w = _DEFAULT_TEXT_SIZE_MM

    thickness_node = _child(font, "thickness")
    thickness = float(thickness_node[1]) if thickness_node is not None else 0.0

    justify: list[str] = []
    justify_node = _child(effects, "justify")
    if justify_node is not None:
        justify = [_sym(value) for value in justify_node[1:]]

    layer_node = _child(node, "layer")
    layer = _sym(layer_node[1]) if layer_node is not None and len(layer_node) > 1 else ""

    x, y = fp_local_to_world(fp_x, fp_y, fp_rotation, dx, dy)
    return {
        "size_mm": size_h,
        "size_width_mm": size_w,
        "thickness_mm": thickness,
        "x": x,
        "y": y,
        "relative_x": dx,
        "relative_y": dy,
        "rotation_deg": rotation,
        "justify": justify,
        "mirrored": "mirror" in justify,
        "layer": layer,
        "visible": not _fp_property_is_hidden(node),
    }


def flip_fp_layers(
    fp_node: list[Any],
    copper_layer_count: int | None = None,
    copper_layer_names: list[str] | None = None,
) -> None:
    """Flip all layer references in a footprint node from F.* to B.* and vice-versa.

    :param copper_layer_count: Total copper layer count of the board (2 for a
        plain two-layer board, 4 for F.Cu + In1.Cu + In2.Cu + B.Cu, …).  When
        given, canonical inner copper layers are mirrored across the stackup
        (``In1.Cu`` ↔ ``In2.Cu`` on a 4-layer board).
    :param copper_layer_names: Copper layer names in stack order (front to
        back) as declared by the board's ``(layers …)`` table.  When given,
        every copper layer — including renamed ones such as ``GND``/``PWR`` —
        maps to the layer at the mirrored stack position.  This is the
        authoritative path; *copper_layer_count* is only the fallback for
        callers that have no layer table.  With neither argument inner layers
        are left untouched — the library-export path relies on that because it
        has no board context.
    """
    copper_map = None
    if copper_layer_names:
        count = len(copper_layer_names)
        if count >= 2:
            copper_map = {
                copper_layer_names[i]: copper_layer_names[count - 1 - i] for i in range(count)
            }
    _flip_layers_recursive(fp_node, copper_layer_count, copper_map)


_INNER_COPPER_RE = re.compile(r"^In(\d+)\.Cu$")


def _flip_layer_name(
    name: str,
    copper_layer_count: int | None,
    copper_map: dict[str, str] | None,
) -> str | None:
    """Return the flipped form of *name*, or None when it has no counterpart.

    *copper_map* (stack-position pairs from the board layer table) wins, so
    custom copper names are mirrored correctly.  Otherwise canonical inner
    copper mirrors by position: with *M* inner layers, ``In{k}.Cu`` ↔
    ``In{M+1-k}.Cu`` (``M = copper_layer_count - 2``).  Everything else comes
    from :data:`LAYER_FLIP_MAP`.
    """
    if copper_map is not None:
        flipped = copper_map.get(name)
        if flipped:
            return flipped
    if copper_layer_count is not None and copper_layer_count > 2:
        match = _INNER_COPPER_RE.match(name)
        if match:
            inner_count = copper_layer_count - 2
            index = int(match.group(1))
            if 1 <= index <= inner_count:
                return f"In{inner_count + 1 - index}.Cu"
            return None
    return LAYER_FLIP_MAP.get(name)


def _flip_layers_recursive(
    node: Any,
    copper_layer_count: int | None = None,
    copper_map: dict[str, str] | None = None,
) -> None:
    """Recursively walk node and flip every layer string.

    Copper layers use :func:`_flip_layer_name`; everything else goes through
    :data:`LAYER_FLIP_MAP`.
    """
    if not isinstance(node, list):
        return
    for i, sub in enumerate(node):
        if isinstance(sub, list):
            if len(sub) >= 2 and _sym(sub[0]) == "layer":
                # (layer "F.Cu") — singular layer reference
                flipped = _flip_layer_name(_sym(sub[1]), copper_layer_count, copper_map)
                if flipped:
                    sub[1] = flipped
            elif len(sub) >= 2 and _sym(sub[0]) == "layers":
                # (layers "F.Cu" "F.Paste" "F.Mask") — SMD pad multi-layer list
                for j in range(1, len(sub)):
                    flipped = _flip_layer_name(_sym(sub[j]), copper_layer_count, copper_map)
                    if flipped:
                        sub[j] = flipped
            else:
                _flip_layers_recursive(sub, copper_layer_count, copper_map)


_COPPER_LAYER_RE = re.compile(r"^(?:F\.Cu|B\.Cu|In\d+\.Cu)$")
_NON_COPPER_LAYER_TYPE = "user"


def get_copper_layer_stack(data: list[Any]) -> list[str]:
    """Return the copper layer names in stack order (front to back).

    Copper entries are recognised by their canonical name or, when the board
    renames them (e.g. ``(4 "GND" signal)``), by a layer type other than
    ``user``.  Returns ``[]`` when the board has no usable top-level
    ``(layers …)`` table.
    """
    for item in data:
        if not (isinstance(item, list) and len(item) > 0 and _sym(item[0]) == "layers"):
            continue
        stack: list[str] = []
        for entry in item[1:]:
            if not (isinstance(entry, list) and len(entry) >= 2):
                continue
            name = _sym(entry[1])
            is_copper = bool(_COPPER_LAYER_RE.match(name))
            if not is_copper and len(entry) >= 3:
                is_copper = _sym(entry[2]) != _NON_COPPER_LAYER_TYPE
            if is_copper:
                stack.append(name)
        return stack
    return []


def get_copper_layer_count(data: list[Any]) -> int:
    """Return the number of copper layers declared by the board.

    Derives the stack from the top-level ``(layers …)`` table, so renamed
    copper layers (``GND``/``PWR``) are still counted.  Returns 0 when no
    layer table exists.
    """
    return len(get_copper_layer_stack(data))


# ---------------------------------------------------------------------------
# PCB → library export
# ---------------------------------------------------------------------------

# Node keys that are placement/identity data — never legal in a library file.
_INSTANCE_ONLY_KEYS = {"at", "uuid", "tstamp", "tedit", "path"}
# Properties that carry per-board-instance values.
_INSTANCE_PROPERTIES = {"Reference", "Value"}


def iter_footprint_nodes(data: list[Any]) -> Iterator[list[Any]]:
    """Yield each top-level ``(footprint ...)`` node from a parsed PCB tree."""
    for item in data:
        if isinstance(item, list) and len(item) > 0 and _sym(item[0]) == "footprint":
            yield item


def get_pcb_version(data: list[Any]) -> int:
    """Return the board-format version from the ``(version N)`` header."""
    if len(data) > 1 and isinstance(data[1], list) and len(data[1]) > 1:
        if _sym(data[1][0]) == "version":
            try:
                return int(data[1][1])
            except (TypeError, ValueError):
                pass
    return 0


def split_footprint_header(node: list[Any]) -> tuple[str | None, str]:
    """Return ``(library_nickname, footprint_name)`` from a footprint node.

    The header string is ``"Library:Name"`` when the footprint came from a
    library, or just ``"Name"`` for footprints created on the board.
    """
    header = _sym(node[1]) if len(node) > 1 and isinstance(node[1], str) else ""
    if ":" in header:
        lib, _, name = header.rpartition(":")
        return (lib or None), name
    return None, header


def is_safe_footprint_name(name: str) -> bool:
    """True when *name* is safe as a ``<name>.kicad_mod`` filename.

    Blacklist approach: only the constructs that can escape or corrupt the
    target path are rejected — empty names, ``.``/``..``, path separators
    (``/`` and ``\\``), and NUL.  Everything else is allowed, including
    spaces and non-ASCII, matching what KiCad accepts in footprint names
    (e.g. ``M3 Hole``).  Boards from collaborators can be crafted; never
    build a target path from an unvalidated header string.
    """
    if not name:
        return False
    if name in ("..", "."):
        return False
    if "/" in name or "\\" in name:
        return False
    if "\x00" in name:
        return False
    return True


def _child_at_rotation(child: list[Any]) -> float | None:
    """Return the explicit rotation of a child's ``at`` node, or None."""
    for sub in child:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "at":
            return float(sub[3]) if len(sub) > 3 else None
    return None


def _set_child_at_rotation(child: list[Any], rotation: float) -> None:
    """Set (or append) the rotation component of a child's ``at`` node."""
    rotation %= 360.0
    for sub in child:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "at":
            if len(sub) > 3:
                sub[3] = rotation
            elif rotation != 0.0:
                sub.append(rotation)
            return


def _readjust_rotation(child: list[Any], fp_rotation: float) -> None:
    """Re-express one child's rotation in the footprint's own frame.

    Both pads and text store absolute board-space rotation (local +
    fp_rotation); re-expressing in the footprint frame subtracts the
    footprint's rotation.  For text this is the inverse of KiCad's Update
    Footprints flow, which adds the footprint rotation back on placement, so
    the exported angle survives an update unchanged.  Only children with an
    explicit rotation component need adjustment; implied rotations rotate with
    the footprint and are already relative.
    """
    if fp_rotation == 0.0:
        return
    stored = _child_at_rotation(child)
    child_type = _sym(child[0]) if len(child) > 0 else ""
    if child_type in _PAD_TYPES:
        # A pad without an explicit angle reads back as axis-aligned in board
        # space, i.e. an implied 0; re-express it in the footprint frame the
        # same way an explicit angle would be.
        _set_child_at_rotation(child, (stored if stored is not None else 0.0) - fp_rotation)
    elif child_type in _TEXT_TYPES:
        # A text without an explicit angle is axis-aligned (implied 0),
        # handled exactly like a pad's missing angle.
        _set_child_at_rotation(child, (stored if stored is not None else 0.0) - fp_rotation)


def _negate_y_coord(value: Any) -> int | float:
    """Return the negated Y coordinate, normalised (no ``-0.0``, no ``.0``)."""
    return normalize_number(-float(value))


def _mirror_primitives(node: list[Any]) -> None:
    """Mirror the ``gr_*`` shapes inside a custom pad's ``(primitives …)``."""
    for prim in node[1:]:
        if not (isinstance(prim, list) and len(prim) > 0):
            continue
        key = _sym(prim[0])
        if not key.startswith("gr_"):
            continue
        _mirror_child_y(prim)
        if key == "gr_arc":
            _swap_arc_start_end(prim)


def _mirror_child_y(child: list[Any]) -> None:
    """Negate the Y coordinate of every position-bearing node in *child*.

    Mirrors ``at``, ``start``, ``end``, ``mid``, ``center`` and ``pts`` (via
    ``polygon``/``fill``) subnodes about the footprint's X axis — the geometry
    half of a top-bottom flip, matching KiCad's library-frame mirroring.

    Pad-local data is mirrored too: ``(drill (offset x y))``, ``(rect_delta
    x y)`` and custom-pad ``(primitives …)`` (``gr_line``/``gr_poly``/
    ``gr_circle``/``gr_arc``/``gr_rect``; a ``gr_arc`` additionally swaps
    start/end after mirroring, exactly like ``fp_arc``).
    """
    for sub in child:
        if not isinstance(sub, list) or len(sub) < 1:
            continue
        key = _sym(sub[0])
        if key in ("at", "start", "end", "mid", "center", "xy") and len(sub) >= 3:
            sub[2] = _negate_y_coord(sub[2])
        elif key in ("pts", "polygon"):
            _mirror_child_y(sub)
        elif key == "fill" and any(
            isinstance(s, list) and len(s) > 0 and _sym(s[0]) == "polygon" for s in sub
        ):
            _mirror_child_y(sub)
        elif key == "drill":
            for dsub in sub[1:]:
                if isinstance(dsub, list) and len(dsub) >= 3 and _sym(dsub[0]) == "offset":
                    dsub[2] = _negate_y_coord(dsub[2])
        elif key == "rect_delta" and len(sub) >= 3:
            sub[2] = _negate_y_coord(sub[2])
        elif key == "primitives":
            _mirror_primitives(sub)


def _swap_arc_start_end(child: list[Any]) -> None:
    """Swap the coordinate values of an ``fp_arc`` node's ``start``/``end``.

    KiCad's PCB_SHAPE::Flip mirrors an arc by negating all three points and
    then swapping start/end; a plain Y-mirror reverses its direction.  Mirror
    the geometry, then swap so the stored arc still sweeps the same way.
    """
    start_node = end_node = None
    for sub in child:
        if not (isinstance(sub, list) and len(sub) >= 3):
            continue
        key = _sym(sub[0])
        if key == "start":
            start_node = sub
        elif key == "end":
            end_node = sub
    if start_node is not None and end_node is not None:
        start_node[1], end_node[1] = end_node[1], start_node[1]
        start_node[2], end_node[2] = end_node[2], start_node[2]


# ---------------------------------------------------------------------------
# Board-side flip — mirror of KiCad's FOOTPRINT::Flip(TOP_BOTTOM)
# ---------------------------------------------------------------------------

# All of these rules were measured against KiCad 10.0.6
# (``fp.Flip(fp.GetPosition(), False)`` on pcbnew): the flip is a mirror about
# the footprint's own X axis, so local Y coordinates negate, while the stored
# angles follow the TOP_BOTTOM reflection rather than a plain negation.


def _flip_fp_rotation(fp_node: list[Any]) -> None:
    """Set the footprint ``at`` rotation to ``(180 - rot) % 360``.

    X/Y stay put: the component's placement anchor does not move on the board.
    A resulting 0 drops the angle token (KiCad omits ``(at x y 0)``).
    """
    for sub in fp_node:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "at":
            rot = float(sub[3]) if len(sub) > 3 else 0.0
            new_rot = (180.0 - rot) % 360.0
            if new_rot == 0.0:
                del sub[3:]
            elif len(sub) > 3:
                sub[3] = normalize_number(new_rot)
            else:
                sub.append(normalize_number(new_rot))
            return


def _flip_pad_rotation(child: list[Any]) -> None:
    """Apply KiCad's pad angle flip: ``a' = (180 - a) % 360``.

    Not ``-a`` and not ``2*rot - a``: the pad is reflected, so its stored
    orientation becomes the mirror of the old one.  An absent angle is an
    implied 0; a resulting 0 omits the angle token, matching KiCad output and
    keeping a flip → unflip round-trip identical.
    """
    stored = _child_at_rotation(child)
    angle = (180.0 - (stored if stored is not None else 0.0)) % 360.0
    for sub in child:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "at":
            if angle == 0.0:
                del sub[3:]
            elif len(sub) > 3:
                sub[3] = normalize_number(angle)
            else:
                sub.append(normalize_number(angle))
            return


def _flip_text_rotation(child: list[Any]) -> None:
    """Apply KiCad's text angle flip: ``a' = (180 - a) % 180``.

    The reflected text angle depends only on the text's own angle, not on the
    footprint rotation (pcbnew measurement: a=30 -> 150 and a=100 -> 80 for
    every footprint orientation).  Text orientation has a 180° period, so the
    result is normalised into [0, 180) and stays "upright".
    """
    stored = _child_at_rotation(child)
    angle = (180.0 - (stored if stored is not None else 0.0)) % 180.0
    _set_child_at_rotation(child, angle)
    for sub in child:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "at":
            if len(sub) > 3:
                sub[3] = normalize_number(float(sub[3]))
            return


def _toggle_text_mirror(child: list[Any]) -> None:
    """Toggle the ``mirror`` token of a text node's ``(effects … (justify …))``.

    KiCad appends ``mirror`` on a flip and drops it on the reverse flip; it
    never touches the horizontal-align token, so ``(justify right)`` becomes
    ``(justify right mirror)``.

    A text node with no ``(effects)`` gets one appended (KiCad semantics need
    an effects block before a text can be mirrored).  When the toggle removes
    ``mirror`` it also drops a now-empty ``(justify)`` and then a now-empty
    ``(effects)``, so the flip is exactly self-inverse.
    """
    effects = None
    for sub in child:
        if isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == "effects":
            effects = sub
            break
    if effects is None:
        effects = [sexpdata.Symbol("effects")]
        child.append(effects)

    justify = None
    for eff in effects:
        if isinstance(eff, list) and len(eff) > 0 and _sym(eff[0]) == "justify":
            justify = eff
            break
    if justify is None:
        justify = [sexpdata.Symbol("justify")]
        effects.append(justify)

    mirror_at = None
    for index, word in enumerate(justify[1:], start=1):
        if word == "mirror" or (isinstance(word, sexpdata.Symbol) and str(word) == "mirror"):
            mirror_at = index
            break
    if mirror_at is None:
        justify.append(sexpdata.Symbol("mirror"))
        return
    del justify[mirror_at]
    if len(justify) == 1:
        effects.remove(justify)
        if len(effects) == 1:
            child.remove(effects)


def _mirror_text_box(child: list[Any]) -> None:
    """Mirror a text box's polygon points and relative angle.

    The serialized ``fp_text_box`` has no ``(at ...)`` node.  Its ``pts`` are
    footprint-frame coordinates (negate Y), and ``(angle ...)`` is relative to
    the footprint.  pcbnew 10.0.6 measurement (footprint rot 90, stored angle
    -60) gives ``240``.

    The footprint rotation cancels out of the angle formula, so the mirrored
    relative angle is simply ``(180 - stored) % 360`` for both the board flip
    and the library export.  ``justify`` is not touched here — callers decide
    whether to toggle (board flip) or clear (library export) ``mirror``.
    """
    _mirror_child_y(child)

    stored = 0.0
    for sub in child:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "angle":
            stored = float(sub[1])
            break
    angle = (180.0 - stored) % 360.0
    for sub in child:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "angle":
            sub[1] = normalize_number(angle)
            break
    else:
        child.append([sexpdata.Symbol("angle"), normalize_number(angle)])


def _flip_text_box(child: list[Any]) -> None:
    """Board-side text box flip: shared geometry mirror plus ``mirror`` toggle.

    No ``(unlocked ...)`` token is written because ``fp_text_box`` does not
    accept one.
    """
    _mirror_text_box(child)
    _toggle_text_mirror(child)


def flip_fp_geometry(fp_node: list[Any]) -> None:
    """Mirror a footprint's geometry about its own X axis (a side flip).

    Implements the same transformation KiCad 10.0.6 applies in
    ``FOOTPRINT::Flip(TOP_BOTTOM)``, measured on pcbnew:

    * footprint ``(at x y rot)``: x/y unchanged, ``rot' = (180 - rot) % 360``;
    * pad ``(at x y a)``: ``y' = -y``, ``a' = (180 - a) % 360``;
    * ``fp_line``/``fp_rect``/``fp_circle``/``fp_poly``/``fp_curve``: every
      ``start``/``end``/``center``/``mid``/``xy`` Y negates;
    * ``fp_arc``: all three points mirror, then ``start``/``end`` swap so the
      arc keeps its sweep direction;
    * text (``property``/``fp_text``) ``(at x y a)``: ``y' = -y``,
      ``a' = (180 - a) % 180``; ``mirror`` is toggled in ``(justify …)``,
      creating ``(effects (justify mirror))`` when the text has no effects;
    * ``fp_text_box``: polygon ``pts`` Y negates, ``(angle ...)`` mirrors to
      ``(180 - stored) % 360`` (footprint-relative), ``mirror`` toggled in
      ``justify``; no ``unlocked`` token is emitted;
    * ``zone`` outlines: **known divergence** — pcbnew also mirrors the zone
      outline about the footprint position, while this implementation leaves
      the geometry untouched and only flips its layer (see
      :func:`flip_fp_layers`).  Do not treat the current behaviour as KiCad
      parity.

    Layers are NOT flipped here; call :func:`flip_fp_layers` afterwards.  The
    transformation is self-inverse for geometry and orientation, but text
    angles are stored modulo 180: flipping twice restores the text's
    orientation, not necessarily its serialized value (270 -> 90 -> 90).
    """
    _flip_fp_rotation(fp_node)
    for child in fp_node:
        if not (isinstance(child, list) and len(child) > 0):
            continue
        key = _sym(child[0])
        if key in _PAD_TYPES:
            _mirror_child_y(child)
            _flip_pad_rotation(child)
        elif key in _TEXT_TYPES:
            _mirror_child_y(child)
            _flip_text_rotation(child)
            _toggle_text_mirror(child)
        elif key == "fp_text_box":
            _flip_text_box(child)
        elif key in ("fp_line", "fp_rect", "fp_circle", "fp_poly", "fp_curve"):
            _mirror_child_y(child)
        elif key == "fp_arc":
            _mirror_child_y(child)
            _swap_arc_start_end(child)
        elif key == "zone":
            pass


def _clear_text_mirror(child: list[Any]) -> None:
    """Remove ``mirror`` from a text node's ``(effects … (justify …))``.

    Prunes a ``justify`` left with no tokens and then an ``effects`` wrapper
    whose only child was that justify, mirroring ``_toggle_text_mirror`` so a
    cleared text box leaves no empty ``(justify)``/``(effects)`` behind.
    """
    for sub in list(child):
        if not (isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == "effects"):
            continue
        for eff in list(sub[1:]):
            if not (isinstance(eff, list) and len(eff) > 0 and _sym(eff[0]) == "justify"):
                continue
            eff[:] = [
                e
                for e in eff
                if not (e == "mirror" or (isinstance(e, sexpdata.Symbol) and str(e) == "mirror"))
            ]
            if len(eff) == 1:
                sub.remove(eff)
        if len(sub) == 1:
            child.remove(sub)


def _strip_unlocked(child: list[Any]) -> None:
    """Remove any ``(unlocked ...)`` child.

    ``unlocked`` is not valid inside ``fp_text_box`` — KiCad fails to parse a
    board/library containing it — so an input that already carries one is
    healed on export.
    """
    child[:] = [
        sub
        for sub in child
        if not (isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == "unlocked")
    ]


def _ensure_unlocked(child: list[Any]) -> None:
    """Add ``(unlocked yes)`` if the child (a text node) lacks one.

    ``unlocked`` disables keep-upright in KiCad, so the upright angle chosen
    by :func:`_flip_footprint_to_front` survives placement unchanged.
    """
    for sub in child:
        if isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == "unlocked":
            return
    child.append([sexpdata.Symbol("unlocked"), sexpdata.Symbol("yes")])


def _flip_footprint_to_front(node: list[Any]) -> None:
    """Transform a back-side (B.Cu) footprint node in place to the canonical
    front-side library form: negate child Y (the geometry mirror), negate pad
    angles, mirror text angles (180-angle), and flip every layer F↔B.

    This is the inverse of KiCad placing the footprint on the back side for
    pads, graphics and text (including text boxes), so re-placing the exported
    library part on B.Cu yields the original component.  Zones are a known
    divergence: the board flip mirrors zone outlines about the footprint
    position, while this path leaves their geometry untouched and only flips
    the layer (see :func:`flip_fp_geometry`).
    """
    for i in list(range(len(node) - 1, 1, -1)):
        child = node[i]
        if not (isinstance(child, list) and len(child) > 0):
            continue
        key = _sym(child[0])
        if key in _PAD_TYPES:
            _mirror_child_y(child)
            stored = _child_at_rotation(child)
            # KiCad's PAD::Flip (TOP_BOTTOM) negates the pad orientation
            # (SetFPRelativeOrientation(-GetFPRelativeOrientation())); a pad
            # without an explicit angle reads as axis-aligned (0), so the
            # negated 0 stays 0 and nothing is written.
            _set_child_at_rotation(child, -(stored if stored is not None else 0.0))
        elif key in _TEXT_TYPES:
            _mirror_child_y(child)
            stored = _child_at_rotation(child)
            # KiCad's PCB_TEXT::Flip (TOP_BOTTOM) maps angle -> 180-angle;
            # re-flipping on B.Cu placement restores the original.  A text
            # without an explicit angle reads as 0, so it stores 180.
            _set_child_at_rotation(child, 180.0 - (stored if stored is not None else 0.0))
            _clear_text_mirror(child)
            _ensure_unlocked(child)
        elif key == "fp_text_box":
            _mirror_text_box(child)
            _clear_text_mirror(child)
            _strip_unlocked(child)
        elif key in ("fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_curve"):
            _mirror_child_y(child)
            if key == "fp_arc":
                _swap_arc_start_end(child)
        elif key == "fp_poly":
            _mirror_child_y(child)
        elif key == "zone":
            # Known divergence: pcbnew mirrors zone outlines about the
            # footprint position on flip, but this export path leaves the
            # geometry untouched (only the layer is flipped below).  See
            # flip_fp_geometry's docstring.
            pass
    _flip_layers_recursive(node)


def _has_fp_text_of_type(node: list[Any], text_type: str) -> bool:
    """True when *node* already contains an ``fp_text`` of *text_type*."""
    for sub in node:
        if (
            isinstance(sub, list)
            and len(sub) > 1
            and _sym(sub[0]) == "fp_text"
            and _sym(sub[1]) == text_type
        ):
            return True
    return False


def _property_to_fp_text(child: list[Any], prop_name: str, new_value: str) -> list[Any]:
    """Convert a board ``property`` node to library ``fp_text`` form.

    Board footprints carry the reference/value text as properties (with
    ``(at …)``/``(layer …)``/``(effects …)``).  Library footprints use
    ``fp_text`` instead.  The node's position, layer, and effects are kept so
    the exported reference/value sits where the board displayed it; only the
    header name/value change.
    """
    # The type token must serialize as a bare Symbol (``fp_text reference``),
    # not a quoted string; a quoted type fails to parse in KiCad.
    text_type = "reference" if prop_name == "Reference" else "value"
    fp_text_node = [sexpdata.Symbol("fp_text"), sexpdata.Symbol(text_type), new_value]
    for sub in child[3:]:
        if isinstance(sub, list) and len(sub) > 0:
            fp_text_node.append(sub)
    return fp_text_node


def normalize_footprint_for_library(
    fp_node: list[Any],
    pcb_version: int,
    new_library: str,
) -> list[Any]:
    """Return a library-ready copy of a board footprint node.

    :param fp_node: Parsed ``(footprint ...)`` node from the board.
    :param pcb_version: Board file format version (becomes the library
        footprint's ``version``).
    :param new_library: Nickname of the target library; used for the
        ``Footprint`` property.
    :returns: A deep copy suitable for writing as ``.kicad_mod``.
    """
    node = copy.deepcopy(fp_node)

    _, name = split_footprint_header(node)
    # Back-side footprint: exported as front-side form after mirroring, matching
    # the all-front convention of KiCad library footprints.
    flip_from_back = get_fp_layer(node) == "B.Cu"
    # Header: bare footprint name (no "Library:" prefix).
    node[1] = name

    # Capture placement rotation, then drop instance-only nodes.
    fp_rotation = 0.0
    child_at_nodes: list[list[Any]] = []
    for i in list(range(len(node) - 1, 1, -1)):
        child = node[i]
        if not (isinstance(child, list) and len(child) > 0):
            continue
        key = _sym(child[0])
        if key == "at" and len(child) >= 3:
            try:
                fp_rotation = float(child[3]) if len(child) > 3 else 0.0
            except (TypeError, ValueError):
                fp_rotation = 0.0
            del node[i]
        elif key in _INSTANCE_ONLY_KEYS:
            del node[i]
        elif key == "property":
            prop_name = _sym(child[1]) if len(child) > 1 and isinstance(child[1], str) else ""
            if prop_name in _INSTANCE_PROPERTIES:
                text_type = "reference" if prop_name == "Reference" else "value"
                if _has_fp_text_of_type(node, text_type):
                    # The board already carries the text as fp_text; drop the
                    # duplicate property copy.
                    del node[i]
                else:
                    # Convert to the library's fp_text form, keeping the board
                    # position/effects; value is normalized to REF** / name below.
                    text_value = "REF**" if prop_name == "Reference" else name
                    node[i] = _property_to_fp_text(child, prop_name, text_value)
                    child_at_nodes.append(node[i])
            elif prop_name == "Footprint":
                # Re-point at the new library (KiCad "Save Copy As" behavior).
                child[2] = f"{new_library}:{name}"
        elif key in ("pad", "fp_text", "property"):
            child_at_nodes.append(child)

    # Re-express child rotations in the footprint's own frame: the board
    # stores text/pad angles in board space (they follow the footprint's
    # rotation), so subtract fp_rotation.  Child at x/y are already
    # footprint-local in the file format and are left untouched.
    for child in child_at_nodes:
        _readjust_rotation(child, fp_rotation)
        if _sym(child[0]) == "pad":
            # Strip net connections (per-instance routing data).
            for j in list(range(len(child) - 1, -1, -1)):
                sub = child[j]
                if isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == "net":
                    del child[j]
        elif _sym(child[0]) == "fp_text":
            text_type = _sym(child[1]) if len(child) > 1 else ""
            if text_type in ("reference", "value"):
                # Keep the board's text effects, justify, and un-rotated
                # angle as-is: KiCad's Update Footprints copies the library
                # text attributes onto the board, so the library must carry
                # exactly what the board displayed to avoid a reset.
                if text_type == "reference" and len(child) > 2:
                    child[2] = "REF**"
                elif text_type == "value" and len(child) > 2:
                    child[2] = name

    # Restore a back-side footprint to the front-side library form: mirror
    # geometry, negate pad angles, set text upright, flip layers F↔B.
    if flip_from_back:
        _flip_footprint_to_front(node)

    # Insert the format version right after the header name.
    node.insert(2, [sexpdata.Symbol("version"), pcb_version])
    return node


def serialize_footprint_mod(node: list[Any]) -> str:
    """Serialize a footprint node as ``.kicad_mod`` text.

    KiCad layout: ``(footprint "Name"`` and the closing ``)`` on their own
    lines, each child element on one tab-indented line — matching the format
    KiCad itself writes for ``.kicad_mod`` files.
    """
    name = node[1] if len(node) > 1 else ""
    lines = [f"(footprint {sexpdata.dumps(name)}"]
    for child in node[2:]:
        lines.append("\t" + sexpdata.dumps(child))
    lines.append(")")
    return "\n".join(lines) + "\n"


def write_footprint_mod(library_dir: str, name: str, node: list[Any]) -> str:
    """Write *node* to ``<library_dir>/<name>.kicad_mod`` (no overwrite).

    :returns: Path written.
    :raises FileExistsError: When the file already exists (never overwrite
        an existing footprint, per design decision).
    :raises ValueError: When *name* is unsafe for a filename (path traversal
        guard — see :func:`is_safe_footprint_name`).
    """
    if not is_safe_footprint_name(name):
        raise ValueError(f"Unsafe footprint name: {name!r}")
    os.makedirs(library_dir, exist_ok=True)
    path = os.path.join(library_dir, f"{name}.kicad_mod")
    if os.path.exists(path):
        raise FileExistsError(f"Footprint already exists: {path}")
    text = serialize_footprint_mod(node)
    atomic_write_text(path, text)
    log.info("Exported footprint %s -> %s", name, path)
    return path
