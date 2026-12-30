"""Format-preserving write of stackup layer thickness and relative permittivity.

:mod:`kcaa.router.length` stays the single source of truth for what a stackup
declares: this module only validates through :func:`parse_stackup`, then
locates the byte spans of the target ``(layer ...)`` record's
``(thickness ...)`` / ``(epsilon_r ...)`` values and rewrites exactly those
spans.  Every other byte of the ``.kicad_pcb`` file is preserved, and the
file is replaced atomically with a ``.bak`` backup.

The small scanner below is a span locator, not a second stackup parser: it
records where S-expression lists and atoms start and end so the edit can be
applied to the original text.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import math
import os
from typing import Any

import sexpdata

from kcaa.router.length import parse_stackup
from kcaa.utils.atomic_io import atomic_write_text
from kcaa.utils.pcb_sexp_utils import validate_and_upgrade_board
from kcaa.utils.sexp_utils import scan_bare_atom, scan_string, skip_whitespace

# The scanner skips a leading byte-order mark so the BOM of a KiCad file is
# preserved rather than treated as content.
_BOM = "\ufeff"

# ``sexpdata``'s parse failures are plain ``Exception`` subclasses without a
# common parent, so they must be named explicitly to honour the structured
# error contract.
_SEXPDATA_ERRORS = (
    sexpdata.ExpectClosingBracket,
    sexpdata.ExpectNothing,
    sexpdata.ExpectSExp,
)
PARSE_ERRORS = (OSError, ValueError, *_SEXPDATA_ERRORS)

# Layer kinds that accept ``epsilon_r``.  ``parse_stackup`` classifies a copper
# record as ``"copper"``, a typed dielectric as its type, and an untyped
# dielectric as ``"dielectric"``.
DIELECTRIC_KINDS = frozenset({"core", "prepreg", "dielectric"})


@dataclass(frozen=True)
class Atom:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Node:
    start: int
    end: int
    items: tuple[Node | Atom, ...]


def _parse_list(text: str, pos: int) -> tuple[Node, int]:
    """Parse one list starting at *pos*, returning the node and the next offset."""
    pos = skip_whitespace(text, pos, extra=_BOM)
    if pos >= len(text) or text[pos] != "(":
        raise ValueError(f"expected '(' at offset {pos}")
    start = pos
    pos += 1
    items: list[Node | Atom] = []
    while True:
        pos = skip_whitespace(text, pos, extra=_BOM)
        if pos >= len(text):
            raise ValueError(f"unterminated list starting at offset {start}")
        char = text[pos]
        if char == ")":
            return Node(start, pos + 1, tuple(items)), pos + 1
        if char == "(":
            child, pos = _parse_list(text, pos)
            items.append(child)
            continue
        atom_start = pos
        if char == '"':
            close = scan_string(text, pos)
            if close is None:
                raise ValueError(f"unterminated string at offset {atom_start}")
            pos = close
        else:
            # A bare atom cannot contain square brackets: rejecting them here
            # keeps the locator in agreement with sexpdata, which treats
            # ``[``/``]`` as structural and would otherwise raise a plain
            # Exception after the scanner had accepted the atom.
            pos = scan_bare_atom(text, pos, stops="()[]")
            if pos == atom_start:
                raise ValueError(f"unexpected character {char!r} at offset {pos}")
        items.append(Atom(atom_start, pos, text[atom_start:pos]))


def parse_document(text: str) -> Node:
    """Parse the single top-level list and reject trailing content."""
    root, end = _parse_list(text, 0)
    if skip_whitespace(text, end, extra=_BOM) != len(text):
        raise ValueError("trailing content after the top-level list")
    return root


def head(node: Node) -> str | None:
    first = node.items[0] if node.items else None
    return first.text if isinstance(first, Atom) else None


def child(node: Node, tag: str) -> Node | None:
    for item in node.items:
        if isinstance(item, Node) and head(item) == tag:
            return item
    return None


def atom_value(atom: Atom) -> str:
    """Decode a quoted atom (layer name) with sexpdata, else return it raw."""
    if atom.text.startswith('"'):
        try:
            return str(sexpdata.loads(atom.text))
        except Exception:
            return atom.text[1:-1]
    return atom.text


def _find_layers(stackup: Node, layer_name: str) -> list[Node]:
    """Return every ``(layer ...)`` record whose name matches exactly."""
    matches: list[Node] = []
    for item in stackup.items:
        if not (isinstance(item, Node) and head(item) == "layer"):
            continue
        if len(item.items) < 2 or not isinstance(item.items[1], Atom):
            continue
        if atom_value(item.items[1]) == layer_name:
            matches.append(item)
    return matches


def format_number(value: float) -> str:
    """Render *value* as a plain decimal (no exponent), integral values as ints."""
    if float(value).is_integer():
        return str(int(value))
    return format(Decimal(repr(float(value))), "f")


def _field_edit(
    layer: Node,
    tag: str,
    value: float,
    *,
    edits: list[tuple[int, int, str]],
    appended: list[str],
) -> None:
    """Queue the edit for one ``(tag value)`` field inside *layer*."""
    field = child(layer, tag)
    if field is None:
        appended.append(f" ({tag} {format_number(value)})")
        return
    has_value = len(field.items) >= 2 and isinstance(field.items[1], Atom)
    if has_value:
        atom = field.items[1]
        edits.append((atom.start, atom.end, format_number(value)))
    else:
        edits.append((field.start, field.end, f"({tag} {format_number(value)})"))


def apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    """Apply non-overlapping span replacements, preserving the rest verbatim."""
    out: list[str] = []
    last = 0
    for start, end, replacement in sorted(edits, key=lambda edit: edit[0]):
        if start < last:
            raise ValueError("overlapping stackup edits")
        out.append(text[last:start])
        out.append(replacement)
        last = end
    out.append(text[last:])
    return "".join(out)


def checked_number(
    value: float | None,
    name: str,
    minimum: float,
    *,
    exclusive: bool,
) -> tuple[float | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"{name} must be a number"
    try:
        number = float(value)
    except (OverflowError, TypeError):
        return None, f"{name} must be a finite number"
    if not math.isfinite(number):
        return None, f"{name} must be a finite number"
    if exclusive:
        if number <= minimum:
            return None, f"{name} must be > {minimum:g}"
    elif number < minimum:
        return None, f"{name} must be >= {minimum:g}"
    return number, None


def set_stackup_layer(
    pcb_path: str,
    layer_name: str,
    thickness_mm: float | None = None,
    epsilon_r: float | None = None,
) -> dict[str, Any]:
    """Set an existing stackup layer's dielectric thickness and/or er.

    Only the target record's ``(thickness ...)`` and ``(epsilon_r ...)``
    sub-expressions are changed; the rest of the file is preserved byte for
    byte.  A missing sub-field is inserted inside that one record.  A real
    change is written atomically with a ``.bak`` backup; writing a value the
    record already declares is a no-op (``changed: false``, no backup
    rotation, file untouched).

    Args:
        pcb_path: Path to the ``.kicad_pcb`` file.
        layer_name: Name of an existing ``(layer "<name>" ...)`` stackup record.
        thickness_mm: New dielectric thickness in mm; must be > 0.
        epsilon_r: New relative permittivity; must be >= 1 and only applies to
            a dielectric record (``core``/``prepreg``/``dielectric``).

    Returns:
        On success ``pcb_path``, ``backup_path`` (``None`` on a no-op),
        ``layer_name``, ``changed``, the current ``thickness_mm`` /
        ``epsilon_r`` after the edit, the derived ``board_thickness_mm`` and
        its ``thickness_source``.  On failure ``{"error": "<message>"}`` with
        the file unchanged.
    """
    if thickness_mm is None and epsilon_r is None:
        return {"error": "at least one of thickness_mm or epsilon_r is required"}

    checked_thickness, error = checked_number(thickness_mm, "thickness_mm", 0.0, exclusive=True)
    if error is not None:
        return {"error": error}
    checked_epsilon, error = checked_number(epsilon_r, "epsilon_r", 1.0, exclusive=False)
    if error is not None:
        return {"error": error}

    path = os.path.abspath(pcb_path)
    if not os.path.isfile(path):
        return {"error": f"PCB not found: {pcb_path}"}
    try:
        with open(path, "rb") as handle:
            text = handle.read().decode("utf-8")
    except UnicodeDecodeError as exc:
        return {"error": f"PCB file is not valid UTF-8: {exc}"}
    except OSError as exc:
        return {"error": f"Cannot read PCB: {exc}"}

    try:
        document = parse_document(text)
    except ValueError as exc:
        return {"error": f"Cannot parse PCB text: {exc}"}

    try:
        parsed_tree = validate_and_upgrade_board(sexpdata.loads(text.lstrip("\ufeff")), path)
    except PARSE_ERRORS as exc:
        return {"error": f"Cannot read PCB stackup: {exc}"}
    setup = child(document, "setup")
    stackup_node = child(setup, "stackup") if setup is not None else None
    if stackup_node is None:
        return {"error": "board has no (stackup ...) block; define a stackup in KiCad first"}
    try:
        stackup = parse_stackup(path, data=parsed_tree)
    except PARSE_ERRORS as exc:
        return {"error": f"Cannot read PCB stackup: {exc}"}
    existing = [record for record in stackup.layers if record.name == layer_name]
    if not existing:
        return {"error": f"layer {layer_name!r} is not declared in the board stackup"}
    if len(existing) > 1:
        return {
            "error": (
                f"layer {layer_name!r} appears {len(existing)} times in the board "
                "stackup; refusing an ambiguous edit"
            )
        }
    if checked_epsilon is not None and existing[0].kind not in DIELECTRIC_KINDS:
        return {
            "error": (
                f"epsilon_r applies only to dielectric layers (core/prepreg); "
                f"layer {layer_name!r} is {existing[0].kind!r}"
            )
        }

    layer_nodes = _find_layers(stackup_node, layer_name)
    if len(layer_nodes) > 1:
        return {
            "error": (
                f"layer {layer_name!r} appears {len(layer_nodes)} times in the "
                "stackup text; refusing an ambiguous edit"
            )
        }
    if not layer_nodes:
        return {"error": f"Cannot locate the text of layer {layer_name!r} in the stackup"}
    layer_node = layer_nodes[0]

    edits: list[tuple[int, int, str]] = []
    appended: list[str] = []
    if checked_thickness is not None:
        _field_edit(layer_node, "thickness", checked_thickness, edits=edits, appended=appended)
    if checked_epsilon is not None:
        _field_edit(layer_node, "epsilon_r", checked_epsilon, edits=edits, appended=appended)
    if appended:
        insert_at = layer_node.end - 1
        edits.append((insert_at, insert_at, "".join(appended)))

    new_text = apply_edits(text, edits)

    # Validate the intended result through the same parser the readers use
    # before anything touches the disk.
    try:
        new_tree = validate_and_upgrade_board(sexpdata.loads(new_text.lstrip("\ufeff")), path)
        new_stackup = parse_stackup(path, data=new_tree)
    except PARSE_ERRORS as exc:
        return {"error": f"edited stackup would be unreadable: {exc}"}
    record = next((item for item in new_stackup.layers if item.name == layer_name), None)
    if record is None:
        return {"error": f"edited stackup no longer declares layer {layer_name!r}"}
    if checked_thickness is not None and (
        record.thickness_mm is None
        or not math.isclose(record.thickness_mm, checked_thickness, rel_tol=0.0, abs_tol=1e-9)
    ):
        return {"error": "edited thickness did not read back as written"}
    if checked_epsilon is not None and (
        record.epsilon_r is None
        or not math.isclose(record.epsilon_r, checked_epsilon, rel_tol=0.0, abs_tol=1e-9)
    ):
        return {"error": "edited epsilon_r did not read back as written"}

    changed = new_text != text
    backup_path: str | None = None
    if changed:
        try:
            backup_path = atomic_write_text(path, new_text, create_backup=True)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}

    return {
        "pcb_path": path,
        "backup_path": backup_path,
        "layer_name": layer_name,
        "changed": changed,
        "thickness_mm": None if record.thickness_mm is None else round(record.thickness_mm, 6),
        "epsilon_r": None if record.epsilon_r is None else round(record.epsilon_r, 6),
        "board_thickness_mm": round(new_stackup.thickness_mm, 6),
        "thickness_source": new_stackup.thickness_source,
    }


# Backwards-compatible private aliases for the promoted scanner/edit helpers.
_PARSE_ERRORS = PARSE_ERRORS
_DIELECTRIC_KINDS = DIELECTRIC_KINDS
_Atom = Atom
_Node = Node
_parse_document = parse_document
_head = head
_child = child
_atom_value = atom_value
_format_number = format_number
_apply_edits = apply_edits
_checked_number = checked_number
