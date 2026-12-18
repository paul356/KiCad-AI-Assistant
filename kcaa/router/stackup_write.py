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


@dataclass(frozen=True)
class _Atom:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class _Node:
    start: int
    end: int
    items: tuple[_Node | _Atom, ...]


def _skip_space(text: str, pos: int) -> int:
    """Skip whitespace and a leading BOM while scanning *text*."""
    length = len(text)
    while pos < length and (text[pos].isspace() or text[pos] == "\ufeff"):
        pos += 1
    return pos


def _parse_list(text: str, pos: int) -> tuple[_Node, int]:
    """Parse one list starting at *pos*, returning the node and the next offset."""
    pos = _skip_space(text, pos)
    if pos >= len(text) or text[pos] != "(":
        raise ValueError(f"expected '(' at offset {pos}")
    start = pos
    pos += 1
    items: list[_Node | _Atom] = []
    while True:
        pos = _skip_space(text, pos)
        if pos >= len(text):
            raise ValueError(f"unterminated list starting at offset {start}")
        char = text[pos]
        if char == ")":
            return _Node(start, pos + 1, tuple(items)), pos + 1
        if char == "(":
            child, pos = _parse_list(text, pos)
            items.append(child)
            continue
        atom_start = pos
        if char == '"':
            pos += 1
            while pos < len(text):
                if text[pos] == "\\":
                    pos += 2
                    continue
                if text[pos] == '"':
                    pos += 1
                    break
                pos += 1
            else:
                raise ValueError(f"unterminated string at offset {atom_start}")
        else:
            while pos < len(text) and not text[pos].isspace() and text[pos] not in "()":
                pos += 1
            if pos == atom_start:
                raise ValueError(f"unexpected character {char!r} at offset {pos}")
        items.append(_Atom(atom_start, pos, text[atom_start:pos]))


def _parse_document(text: str) -> _Node:
    """Parse the single top-level list and reject trailing content."""
    root, end = _parse_list(text, 0)
    if _skip_space(text, end) != len(text):
        raise ValueError("trailing content after the top-level list")
    return root


def _head(node: _Node) -> str | None:
    first = node.items[0] if node.items else None
    return first.text if isinstance(first, _Atom) else None


def _child(node: _Node, tag: str) -> _Node | None:
    for item in node.items:
        if isinstance(item, _Node) and _head(item) == tag:
            return item
    return None


def _atom_value(atom: _Atom) -> str:
    """Decode a quoted atom (layer name) with sexpdata, else return it raw."""
    if atom.text.startswith('"'):
        try:
            return str(sexpdata.loads(atom.text))
        except Exception:
            return atom.text[1:-1]
    return atom.text


def _find_layer(stackup: _Node, layer_name: str) -> _Node | None:
    for item in stackup.items:
        if not (isinstance(item, _Node) and _head(item) == "layer"):
            continue
        if len(item.items) < 2 or not isinstance(item.items[1], _Atom):
            continue
        if _atom_value(item.items[1]) == layer_name:
            return item
    return None


def _format_number(value: float) -> str:
    """Render *value* as a plain decimal (no exponent), integral values as ints."""
    if float(value).is_integer():
        return str(int(value))
    return format(Decimal(repr(float(value))), "f")


def _field_edit(
    layer: _Node,
    tag: str,
    value: float,
    *,
    edits: list[tuple[int, int, str]],
    appended: list[str],
) -> None:
    """Queue the edit for one ``(tag value)`` field inside *layer*."""
    field = _child(layer, tag)
    if field is None:
        appended.append(f" ({tag} {_format_number(value)})")
        return
    has_value = len(field.items) >= 2 and isinstance(field.items[1], _Atom)
    if has_value:
        atom = field.items[1]
        edits.append((atom.start, atom.end, _format_number(value)))
    else:
        edits.append((field.start, field.end, f"({tag} {_format_number(value)})"))


def _apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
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


def _checked_number(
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
    number = float(value)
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
    byte.  A missing sub-field is inserted inside that one record.  The board
    file is written atomically with a ``.bak`` backup.

    Args:
        pcb_path: Path to the ``.kicad_pcb`` file.
        layer_name: Name of an existing ``(layer "<name>" ...)`` stackup record.
        thickness_mm: New dielectric thickness in mm; must be > 0.
        epsilon_r: New relative permittivity; must be >= 1.

    Returns:
        On success ``pcb_path``, ``backup_path``, ``layer_name``, the current
        ``thickness_mm`` / ``epsilon_r`` after the edit, the derived
        ``board_thickness_mm`` and its ``thickness_source``.  On failure
        ``{"error": "<message>"}`` with the file unchanged.
    """
    if thickness_mm is None and epsilon_r is None:
        return {"error": "at least one of thickness_mm or epsilon_r is required"}

    checked_thickness, error = _checked_number(
        thickness_mm, "thickness_mm", 0.0, exclusive=True
    )
    if error is not None:
        return {"error": error}
    checked_epsilon, error = _checked_number(epsilon_r, "epsilon_r", 1.0, exclusive=False)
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
        document = _parse_document(text)
    except ValueError as exc:
        return {"error": f"Cannot parse PCB text: {exc}"}
    setup = _child(document, "setup")
    stackup_node = _child(setup, "stackup") if setup is not None else None
    if stackup_node is None:
        return {"error": "board has no (stackup ...) block; define a stackup in KiCad first"}

    try:
        parsed_tree = sexpdata.loads(text.lstrip("\ufeff"))
        stackup = parse_stackup(path, data=parsed_tree)
    except (OSError, ValueError) as exc:
        return {"error": f"Cannot read PCB stackup: {exc}"}
    if layer_name not in {record.name for record in stackup.layers}:
        return {"error": f"layer {layer_name!r} is not declared in the board stackup"}

    layer_node = _find_layer(stackup_node, layer_name)
    if layer_node is None:
        return {"error": f"Cannot locate the text of layer {layer_name!r} in the stackup"}

    edits: list[tuple[int, int, str]] = []
    appended: list[str] = []
    if checked_thickness is not None:
        _field_edit(
            layer_node, "thickness", checked_thickness, edits=edits, appended=appended
        )
    if checked_epsilon is not None:
        _field_edit(layer_node, "epsilon_r", checked_epsilon, edits=edits, appended=appended)
    if appended:
        insert_at = layer_node.end - 1
        edits.append((insert_at, insert_at, "".join(appended)))

    new_text = _apply_edits(text, edits)

    # Validate the intended result through the same parser the readers use
    # before anything touches the disk.
    try:
        new_tree = sexpdata.loads(new_text.lstrip("\ufeff"))
        new_stackup = parse_stackup(path, data=new_tree)
    except (OSError, ValueError) as exc:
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

    try:
        backup_path = atomic_write_text(path, new_text, create_backup=True)
    except OSError as exc:
        return {"error": f"Failed to write PCB file: {exc}"}

    return {
        "pcb_path": path,
        "backup_path": backup_path,
        "layer_name": layer_name,
        "thickness_mm": None if record.thickness_mm is None else round(record.thickness_mm, 6),
        "epsilon_r": None if record.epsilon_r is None else round(record.epsilon_r, 6),
        "board_thickness_mm": round(new_stackup.thickness_mm, 6),
        "thickness_source": new_stackup.thickness_source,
    }
