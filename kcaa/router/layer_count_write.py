"""Format-preserving board copper layer count and layer role writer.

:func:`set_board_layer_count` changes a board's copper layer count to one of
the standard presets (2 / 4 / 6) and keeps both the ``(layers ...)`` table
and the ``(setup (stackup ...))`` block in sync.  The file is edited through
the shared span scanner in :mod:`kcaa.router.stackup_write`; every byte
outside the edited spans is preserved and a real write goes through
:func:`kcaa.utils.atomic_io.atomic_write_text` with a ``.bak`` backup.

The tool does not migrate copper between layers: reducing the layer count is
refused when tracks, vias, pads or zones still reference a layer that would
be removed.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
import math
import os
from typing import Any

import sexpdata

from kcaa.router.length import parse_stackup
from kcaa.router.stackup_write import (
    DIELECTRIC_KINDS,
    PARSE_ERRORS,
    Atom,
    Node,
    apply_edits,
    atom_value,
    checked_number,
    child,
    format_number,
    head,
    parse_document,
)
from kcaa.utils.atomic_io import atomic_write_text, detect_newline
from kcaa.utils.pcb_sexp_utils import validate_and_upgrade_board

# KiCad 10 layer ids (verified with pcbnew 10.0.6 ``SetCopperLayerCount``):
# F.Cu=0, B.Cu=2, In1.Cu=4, In2.Cu=6, In3.Cu=8, In4.Cu=10.
# Role token ``power`` is KiCad's on-disk spelling of ``LT_POWER``.
_COPPER_PRESETS: dict[int, tuple[tuple[int, str, str], ...]] = {
    2: (
        (0, "F.Cu", "signal"),
        (2, "B.Cu", "signal"),
    ),
    4: (
        (0, "F.Cu", "signal"),
        (4, "In1.Cu", "power"),
        (6, "In2.Cu", "power"),
        (2, "B.Cu", "signal"),
    ),
    6: (
        (0, "F.Cu", "signal"),
        (4, "In1.Cu", "power"),
        (6, "In2.Cu", "signal"),
        (8, "In3.Cu", "signal"),
        (10, "In4.Cu", "power"),
        (2, "B.Cu", "signal"),
    ),
}

#: Dielectric stack profiles per layer count: ``(type, thickness_mm)`` in
#: stack order (one dielectric between each adjacent pair of copper layers).
_DIELECTRIC_PROFILES: dict[int, tuple[tuple[str, float], ...]] = {
    2: (("core", 1.53),),
    4: (("prepreg", 0.2), ("core", 1.06), ("prepreg", 0.2)),
    6: (("prepreg", 0.2), ("core", 0.4), ("prepreg", 0.2), ("core", 0.4), ("prepreg", 0.2)),
}

#: Default FR4 copper / dielectric values used for generated stackup records.
DEFAULT_COPPER_THICKNESS_MM = 0.035
DEFAULT_EPSILON_R = 4.5
DEFAULT_LOSS_TANGENT = 0.02
DEFAULT_MATERIAL = "FR4"


@dataclass(frozen=True)
class _LayerEntry:
    node: Node
    id_text: str
    name: str
    role: str


def _layer_entry_node(node: Node) -> _LayerEntry | None:
    """Return a parsed layer-table entry, or ``None`` for malformed nodes."""
    if len(node.items) < 2:
        return None
    id_atom, name_atom = node.items[0], node.items[1]
    if not isinstance(id_atom, Atom) or not isinstance(name_atom, Atom):
        return None
    role = ""
    if len(node.items) >= 3 and isinstance(node.items[2], Atom):
        role = atom_value(node.items[2])
    return _LayerEntry(node, id_atom.text, atom_value(name_atom), role)


def _copper_entries(layers_node: Node) -> list[_LayerEntry]:
    entries: list[_LayerEntry] = []
    for item in layers_node.items[1:]:
        if not isinstance(item, Node):
            continue
        entry = _layer_entry_node(item)
        if entry is None:
            continue
        if entry.name.endswith(".Cu") and not entry.name.startswith("*"):
            entries.append(entry)
    return entries


def _format_layer_record(layer_id: int, name: str, role: str) -> str:
    return f'({layer_id} "{name}" {role})'


def _line_start(text: str, pos: int) -> int:
    newline = text.rfind("\n", 0, pos)
    return newline + 1 if newline != -1 else 0


def _line_indent(text: str, pos: int) -> str:
    start = _line_start(text, pos)
    prefix = text[start:pos]
    return prefix if prefix.strip() == "" else ""


def _insert_after_line_end(text: str, pos: int) -> tuple[int, bool]:
    """Return the offset after the line containing *pos* and whether found."""
    cursor = pos
    while cursor < len(text) and text[cursor] in " \t":
        cursor += 1
    if text.startswith("\r\n", cursor):
        return cursor + 2, True
    if cursor < len(text) and text[cursor] == "\n":
        return cursor + 1, True
    return pos, False


def _deletion_span(text: str, node: Node) -> tuple[int, int]:
    """Include the line indentation and newline when *node* is alone on a line."""
    start = _line_start(text, node.start)
    if text[start : node.start].strip() != "":
        return node.start, node.end
    end = node.end
    while end < len(text) and text[end] in " \t":
        end += 1
    if text.startswith("\r\n", end):
        return start, end + 2
    if end < len(text) and text[end] == "\n":
        return start, end + 1
    return start, node.end


def _layer_edits(
    text: str,
    layers_node: Node,
    entries: list[_LayerEntry],
    preset: tuple[tuple[int, str, str], ...],
) -> tuple[list[tuple[int, int, str]], str | None]:
    edits: list[tuple[int, int, str]] = []
    by_name: dict[str, _LayerEntry] = {}
    for entry in entries:
        if entry.name in by_name:
            return [], f"copper layer {entry.name!r} appears twice in (layers ...)"
        by_name[entry.name] = entry

    target_names = {name for _layer_id, name, _role in preset}
    nl = detect_newline(text)

    for entry in entries:
        if entry.name not in target_names:
            start, end = _deletion_span(text, entry.node)
            edits.append((start, end, ""))

    for layer_id, name, role in preset:
        existing = by_name.get(name)
        if existing is None:
            continue
        node = existing.node
        if existing.id_text != str(layer_id) and isinstance(node.items[0], Atom):
            atom = node.items[0]
            edits.append((atom.start, atom.end, str(layer_id)))
        if existing.name != name and isinstance(node.items[1], Atom):
            atom = node.items[1]
            edits.append((atom.start, atom.end, f'"{name}"'))
        if existing.role != role:
            if len(node.items) >= 3 and isinstance(node.items[2], Atom):
                atom = node.items[2]
                edits.append((atom.start, atom.end, role))
            else:
                insert_at = node.end - 1
                edits.append((insert_at, insert_at, f" {role}"))

    # Insert missing copper entries so the table stays in stack order.  The
    # anchor is the next preset layer that already exists, else the previous.
    grouped: dict[tuple[int, str], list[tuple[int, str, str]]] = {}
    for index, layer in enumerate(preset):
        _layer_id, name, _role = layer
        if name in by_name:
            continue
        anchor: _LayerEntry | None = None
        side = "before"
        for later in preset[index + 1 :]:
            if later[1] in by_name:
                anchor = by_name[later[1]]
                break
        if anchor is None:
            for earlier in reversed(preset[:index]):
                if earlier[1] in by_name:
                    anchor = by_name[earlier[1]]
                    side = "after"
                    break
        if anchor is None:
            return [], "cannot locate an existing copper layer to anchor the update"
        grouped.setdefault((anchor.node.start, side), []).append(layer)

    default_indent = _line_indent(text, layers_node.start) + "\t"
    for (anchor_start, side), layers in grouped.items():
        indent = _line_indent(text, anchor_start) or default_indent
        records = "".join(
            f"{indent}{_format_layer_record(layer_id, name, role)}{nl}"
            for layer_id, name, role in layers
        )
        if side == "before":
            line_start = _line_start(text, anchor_start)
            if text[line_start:anchor_start].strip() == "":
                edits.append((line_start, line_start, records))
            else:
                joined = " ".join(
                    _format_layer_record(layer_id, name, role) for layer_id, name, role in layers
                )
                edits.append((anchor_start, anchor_start, joined + " "))
        else:
            insert_at, on_line = _insert_after_line_end(text, anchor_start)
            if on_line:
                edits.append((insert_at, insert_at, records))
            else:
                joined = " ".join(
                    _format_layer_record(layer_id, name, role) for layer_id, name, role in layers
                )
                edits.append((insert_at, insert_at, " " + joined))
    return edits, None


def _node_atom_value(node: Node, tag: str) -> str | None:
    field = child(node, tag)
    if field is None or len(field.items) < 2 or not isinstance(field.items[1], Atom):
        return None
    return atom_value(field.items[1])


def _is_copper_or_dielectric_node(node: Node) -> bool:
    if head(node) != "layer" or len(node.items) < 2:
        return False
    if not isinstance(node.items[1], Atom):
        return False
    name = atom_value(node.items[1])
    layer_type = _node_atom_value(node, "type") or ""
    return (
        name.endswith(".Cu")
        or name.startswith("dielectric")
        or layer_type in DIELECTRIC_KINDS
        or layer_type == "copper"
    )


def _stackup_core_nodes(stackup_node: Node) -> list[Node]:
    return [
        item
        for item in stackup_node.items[1:]
        if isinstance(item, Node) and _is_copper_or_dielectric_node(item)
    ]


def _target_stackup_records(
    layer_count: int,
    dielectric_thickness_mm: float | None,
    epsilon_r: float | None,
) -> list[str]:
    coppers = _COPPER_PRESETS[layer_count]
    dielectrics = _DIELECTRIC_PROFILES[layer_count]
    records: list[str] = []
    for index, (_layer_id, name, _role) in enumerate(coppers):
        records.append(
            f'(layer "{name}" (type "copper") '
            f"(thickness {format_number(DEFAULT_COPPER_THICKNESS_MM)}))"
        )
        if index < len(dielectrics):
            kind, default_thickness = dielectrics[index]
            thickness = (
                dielectric_thickness_mm
                if dielectric_thickness_mm is not None
                else default_thickness
            )
            er = epsilon_r if epsilon_r is not None else DEFAULT_EPSILON_R
            records.append(
                f'(layer "dielectric {index + 1}" (type "{kind}") '
                f"(thickness {format_number(thickness)}) "
                f'(material "{DEFAULT_MATERIAL}") '
                f"(epsilon_r {format_number(er)}) "
                f"(loss_tangent {format_number(DEFAULT_LOSS_TANGENT)}))"
            )
    return records


def _stackup_block(records: list[str], nl: str, stackup_indent: str, layer_indent: str) -> str:
    body = "".join(f"{layer_indent}{record}{nl}" for record in records)
    return f"(stackup{nl}{body}{stackup_indent})"


def _stackup_edits(
    text: str,
    document: Node,
    records: list[str],
) -> tuple[list[tuple[int, int, str]], str | None]:
    edits: list[tuple[int, int, str]] = []
    nl = detect_newline(text)
    setup = child(document, "setup")
    stackup_node = child(setup, "stackup") if setup is not None else None

    if stackup_node is not None:
        core_nodes = _stackup_core_nodes(stackup_node)
        if core_nodes:
            first, last = core_nodes[0], core_nodes[-1]
            indent = _line_indent(text, first.start) or (
                _line_indent(text, stackup_node.start) + "\t"
            )
            replacement = (nl + indent).join(records)
            edits.append((first.start, last.end, replacement))
            return edits, None

        stackup_indent = _line_indent(text, stackup_node.start) or "\t\t"
        layer_indent = stackup_indent + "\t"
        close_pos = stackup_node.end - 1
        close_line_start = _line_start(text, close_pos)
        block_records = "".join(f"{layer_indent}{record}{nl}" for record in records)
        if text[close_line_start:close_pos].strip() == "":
            edits.append((close_line_start, close_line_start, block_records))
        else:
            edits.append((close_pos, close_pos, f"{nl}{block_records}{stackup_indent}"))
        return edits, None

    if setup is not None:
        setup_indent = _line_indent(text, setup.start) or "\t"
        child_indent = setup_indent + "\t"
        layer_indent = child_indent + "\t"
        block = _stackup_block(records, nl, child_indent, layer_indent)
        close_pos = setup.end - 1
        close_line_start = _line_start(text, close_pos)
        if text[close_line_start:close_pos].strip() == "":
            edits.append((close_line_start, close_line_start, f"{child_indent}{block}{nl}"))
        else:
            edits.append(
                (
                    close_pos,
                    close_pos,
                    f"{nl}{child_indent}{block}{nl}{setup_indent}",
                )
            )
        return edits, None

    layers_node = child(document, "layers")
    if layers_node is None:
        return [], "board has no (setup ...) or (layers ...) section"
    setup_indent = _line_indent(text, layers_node.start) or "\t"
    child_indent = setup_indent + "\t"
    layer_indent = child_indent + "\t"
    stackup_block = _stackup_block(records, nl, child_indent, layer_indent)
    setup_block = f"(setup{nl}{child_indent}{stackup_block}{nl}{setup_indent})"
    insert_at, on_line = _insert_after_line_end(text, layers_node.end)
    if on_line:
        edits.append((insert_at, insert_at, f"{setup_indent}{setup_block}{nl}"))
    else:
        edits.append((layers_node.end, layers_node.end, f"{nl}{setup_indent}{setup_block}"))
    return edits, None


def _node_uuid(node: Node) -> str | None:
    for item in node.items[1:]:
        if isinstance(item, Node) and head(item) == "uuid":
            if len(item.items) >= 2 and isinstance(item.items[1], Atom):
                return atom_value(item.items[1])
    return None


def _node_net(node: Node) -> str | None:
    for item in node.items[1:]:
        if not (isinstance(item, Node) and head(item) == "net"):
            continue
        atoms = [entry for entry in item.items[1:] if isinstance(entry, Atom)]
        # KiCad 10 writes (net "NAME"); older files may write (net <id> "NAME").
        if len(atoms) >= 2:
            return atom_value(atoms[-1])
        if atoms:
            value = atom_value(atoms[0])
            if not value.isdigit():
                return value
    return None


def _node_layer_names(node: Node) -> list[str]:
    names: list[str] = []
    node_head = head(node)
    if node_head == "layer" and len(node.items) >= 2 and isinstance(node.items[1], Atom):
        names.append(atom_value(node.items[1]))
    elif node_head == "layers":
        for entry in node.items[1:]:
            if isinstance(entry, Atom):
                names.append(atom_value(entry))
    return names


def _direct_child_layer_names(node: Node) -> list[str]:
    names: list[str] = []
    for item in node.items[1:]:
        if isinstance(item, Node) and head(item) in ("layer", "layers"):
            names.extend(_node_layer_names(item))
    return names


def _walk_nodes(node: Node):
    for item in node.items:
        if isinstance(item, Node):
            yield item
            yield from _walk_nodes(item)


def _is_copper_wildcard(name: str) -> bool:
    return name.endswith(".Cu") and any(char in name for char in "*?&")


def _expand_copper_wildcard(name: str, copper_layers: set[str]) -> set[str] | None:
    """Expand a known KiCad copper wildcard against the board's copper layers.

    ``*.Cu`` expands to every actual copper layer and ``F&B.Cu`` to the front
    and back copper layers.  Other ``*`` glob tokens expand through the actual
    copper names; unknown tokens (including other ``&`` forms) return ``None``
    so callers can fall back to a conservative match.
    """
    if name == "F&B.Cu":
        matches = {"F.Cu", "B.Cu"} & copper_layers
        return matches or None
    if not _is_copper_wildcard(name) or "&" in name:
        return None
    matches = {layer for layer in copper_layers if fnmatchcase(layer, name)}
    return matches or None


def _removed_layer_hits(
    names: list[str],
    removed_layers: set[str],
    copper_layers: set[str],
) -> tuple[list[str], list[str]]:
    hits: set[str] = set()
    patterns: set[str] = set()
    for name in names:
        if name in removed_layers:
            hits.add(name)
        elif _is_copper_wildcard(name):
            expanded = _expand_copper_wildcard(name, copper_layers)
            matched = removed_layers if expanded is None else expanded & removed_layers
            if matched:
                hits.update(matched)
                patterns.add(name)
    return sorted(hits), sorted(patterns)


def _through_hole_layer_names(
    names: list[str],
    removed_layers: set[str],
    copper_layers: set[str],
) -> list[str]:
    """Drop through-hole copper wildcards that still match surviving copper."""
    surviving = copper_layers - removed_layers
    filtered: list[str] = []
    for name in names:
        expanded = _expand_copper_wildcard(name, copper_layers)
        if expanded is not None and expanded & surviving:
            # A wildcard such as `*.Cu` adapts to the remaining copper layers
            # instead of stranding a through-hole pad on a disabled one.
            continue
        filtered.append(name)
    return filtered


def _conflict_entry(
    node: Node,
    *,
    kind: str,
    hits: list[str],
    patterns: list[str],
    parent_uuid: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "type": kind,
        "head": kind,
        "layer": hits[0],
        "layers": hits,
        "net": _node_net(node),
        "uuid": _node_uuid(node),
    }
    if patterns:
        entry["layer_patterns"] = patterns
    if parent_uuid is not None:
        entry["parent_uuid"] = parent_uuid
    return entry


def _subtree_layer_names(node: Node) -> list[str]:
    names = _direct_child_layer_names(node)
    for descendant in _walk_nodes(node):
        names.extend(_direct_child_layer_names(descendant))
    return names


def _footprint_descendant_conflicts(
    footprint: Node,
    removed_layers: set[str],
    copper_layers: set[str],
    parent_uuid: str | None,
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []

    def walk(node: Node) -> None:
        for child_node in node.items[1:]:
            if not isinstance(child_node, Node):
                continue
            child_head = head(child_node)
            if child_head == "zone":
                names = _subtree_layer_names(child_node)
                hits, patterns = _removed_layer_hits(names, removed_layers, copper_layers)
                if hits:
                    conflicts.append(
                        _conflict_entry(
                            child_node,
                            kind="zone",
                            hits=hits,
                            patterns=patterns,
                            parent_uuid=parent_uuid,
                        )
                    )
                continue
            names = _direct_child_layer_names(child_node)
            if child_head == "pad" and child(child_node, "drill") is not None:
                names = _through_hole_layer_names(names, removed_layers, copper_layers)
            if names:
                hits, patterns = _removed_layer_hits(names, removed_layers, copper_layers)
                if hits:
                    conflicts.append(
                        _conflict_entry(
                            child_node,
                            kind=child_head or "item",
                            hits=hits,
                            patterns=patterns,
                            parent_uuid=parent_uuid,
                        )
                    )
            walk(child_node)

    walk(footprint)
    return conflicts


def _conflicts(
    document: Node,
    removed_layers: set[str],
    copper_layers: set[str],
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    for item in document.items[1:]:
        if not isinstance(item, Node):
            continue
        item_head = head(item)
        if item_head == "zone":
            names = _subtree_layer_names(item)
            hits, patterns = _removed_layer_hits(names, removed_layers, copper_layers)
            if hits:
                conflicts.append(_conflict_entry(item, kind="zone", hits=hits, patterns=patterns))
            continue
        names = _direct_child_layer_names(item)
        if names:
            hits, patterns = _removed_layer_hits(names, removed_layers, copper_layers)
            if hits:
                conflicts.append(
                    _conflict_entry(
                        item,
                        kind=item_head or "item",
                        hits=hits,
                        patterns=patterns,
                    )
                )
        if item_head == "footprint":
            conflicts.extend(
                _footprint_descendant_conflicts(
                    item, removed_layers, copper_layers, _node_uuid(item)
                )
            )
    return conflicts


def _layers_payload(entries: list[_LayerEntry]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for entry in entries:
        layer_id: int | str = entry.id_text
        try:
            layer_id = int(layer_id)
        except ValueError:
            pass
        out.append(
            {
                "id": layer_id,
                "name": entry.name,
                "role": entry.role,
                "type": entry.role,
            }
        )
    return out


def _preset_payload(
    preset: tuple[tuple[int, str, str], ...],
) -> list[dict[str, Any]]:
    return [
        {"id": layer_id, "name": name, "role": role, "type": role}
        for layer_id, name, role in preset
    ]


def _stackup_payload(stackup: Any) -> list[dict[str, Any]]:
    return [
        {
            "name": record.name,
            "kind": record.kind,
            "thickness_mm": None if record.thickness_mm is None else round(record.thickness_mm, 6),
            "epsilon_r": record.epsilon_r,
        }
        for record in stackup.layers
    ]


def _error_result(
    message: str,
    *,
    requested_layer_count: int,
    dry_run: bool,
    errors: list[Any] | None = None,
    layers: list[dict[str, Any]] | None = None,
    stackup: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "success": False,
        "changed": False,
        "dry_run": bool(dry_run),
        "layer_count": requested_layer_count,
        "layers": layers or [],
        "stackup": stackup or [],
        "backup": None,
        "backup_path": None,
        "errors": errors or [{"type": "error", "message": message}],
        "error": message,
    }
    result.update(extra)
    return result


def _validate_edited_tree(
    tree: Any,
    path: str,
    layer_count: int,
    dielectric_thickness_mm: float | None,
    epsilon_r: float | None,
) -> str | None:
    """Return an error string when *tree* does not read back as intended."""
    # Check the (layers ...) table.
    layers_node = None
    for item in tree:
        if isinstance(item, list) and item and str(item[0]) == "layers":
            layers_node = item
            break
    if layers_node is None:
        return "edited board has no (layers ...) table"
    found: list[tuple[int | str, str, str]] = []
    for entry in layers_node[1:]:
        if not (isinstance(entry, list) and len(entry) >= 2):
            continue
        name = str(entry[1])
        if not (name.endswith(".Cu") and not name.startswith("*")):
            continue
        role = str(entry[2]) if len(entry) >= 3 else ""
        layer_id: int | str = entry[0]
        if not isinstance(layer_id, int):
            layer_id = str(layer_id)
        found.append((layer_id, name, role))
    expected = [(lid, name, role) for lid, name, role in _COPPER_PRESETS[layer_count]]
    if found != expected:
        return f"edited layer table does not match the {layer_count}-layer preset"

    try:
        stackup = parse_stackup(path, data=tree)
    except PARSE_ERRORS as exc:
        return f"edited stackup would be unreadable: {exc}"

    copper_names = [
        record.name
        for record in stackup.layers
        if record.kind == "copper" or record.name.endswith(".Cu")
    ]
    expected_names = [name for _lid, name, _role in _COPPER_PRESETS[layer_count]]
    if copper_names != expected_names:
        return "edited stackup copper records do not match the layer table"
    dielectrics = [
        record
        for record in stackup.layers
        if record.kind in DIELECTRIC_KINDS or record.name.startswith("dielectric")
    ]
    if len(dielectrics) != layer_count - 1:
        return f"edited stackup declares {len(dielectrics)} dielectrics; expected {layer_count - 1}"
    profile = _DIELECTRIC_PROFILES[layer_count]
    for index, (record, (_kind, default_thickness)) in enumerate(
        zip(dielectrics, profile), start=1
    ):
        expected_thickness = (
            dielectric_thickness_mm if dielectric_thickness_mm is not None else default_thickness
        )
        expected_er = epsilon_r if epsilon_r is not None else DEFAULT_EPSILON_R
        if record.thickness_mm is None or not math.isclose(
            record.thickness_mm, expected_thickness, rel_tol=0.0, abs_tol=1e-9
        ):
            return f"dielectric {index} thickness did not read back as written"
        if record.epsilon_r is None or not math.isclose(
            record.epsilon_r, expected_er, rel_tol=0.0, abs_tol=1e-9
        ):
            return f"dielectric {index} epsilon_r did not read back as written"
    return None


def set_board_layer_count(
    pcb_path: str,
    layer_count: int,
    *,
    dielectric_thickness_mm: float | None = None,
    epsilon_r: float | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Change a board's copper layer count and layer roles to a standard preset.

    Supported presets (verified against KiCad 10 layer ids/roles):

    * 2 layers — F.Cu signal, B.Cu signal
    * 4 layers — F.Cu signal, In1.Cu power, In2.Cu power, B.Cu signal
    * 6 layers — F.Cu signal, In1.Cu power, In2.Cu signal, In3.Cu signal,
      In4.Cu power, B.Cu signal

    Both the ``(layers ...)`` table and the ``(setup (stackup ...))`` block
    are updated together.  A board without a stackup gets a standard FR4
    stackup block created; an existing block is rewritten in place.  The
    generated default stackup uses 0.035 mm copper, FR4 material with
    ``epsilon_r`` 4.5 and loss tangent 0.02, and these dielectric thicknesses:

    * 2 layers — core 1.53 mm
    * 4 layers — prepreg 0.2 mm, core 1.06 mm, prepreg 0.2 mm
    * 6 layers — prepreg 0.2 mm, core 0.4 mm, prepreg 0.2 mm, core 0.4 mm,
      prepreg 0.2 mm

    When *dielectric_thickness_mm* is supplied it replaces every dielectric
    thickness; when *epsilon_r* is supplied it replaces every dielectric
    ``epsilon_r``.

    Removing layers is guarded: if tracks, arcs, vias, pads, zones, graphics
    or footprint items still reference a copper layer that would be removed,
    the call is refused with the conflicts listed and the file stays
    untouched.  Targeting the current layer count is a no-op (``changed:
    false``, file bytes unchanged).  A real change is format-preserving
    (only the edited spans change) and is written atomically with a ``.bak``
    backup.

    Args:
        pcb_path: Path to the ``.kicad_pcb`` file.
        layer_count: Target copper layer count; only 2, 4 or 6 are accepted.
        dielectric_thickness_mm: Optional thickness in mm (> 0) for every
            dielectric record in the target stackup.
        epsilon_r: Optional relative permittivity (>= 1) for every dielectric
            record in the target stackup.
        dry_run: When true (default), report the target layers/stackup and
            change flag without writing the file.

    Returns:
        A dict with ``success``, ``changed``, ``dry_run``, ``layer_count``,
        ``layers``, ``stackup``, ``backup`` (``None`` unless written),
        ``errors`` (empty on success), plus ``pcb_path``, ``backup_path``,
        ``added_layers``, ``removed_layers``, ``added_layer_names`` and
        ``removed_layer_names``.  Failures also carry ``error``; a removal
        refusal carries ``conflicts``.  On any failure the board file is
        unchanged.
    """
    requested = (
        layer_count if isinstance(layer_count, int) and not isinstance(layer_count, bool) else 0
    )
    if isinstance(layer_count, bool) or not isinstance(layer_count, int):
        message = f"layer_count must be an integer (2, 4 or 6), got {layer_count!r}"
        return _error_result(
            message,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "invalid_layer_count", "message": message}],
        )
    if layer_count not in _COPPER_PRESETS:
        message = f"layer_count must be one of 2, 4 or 6, got {layer_count}"
        return _error_result(
            message,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "invalid_layer_count", "message": message}],
        )

    checked_thickness, error = checked_number(
        dielectric_thickness_mm, "dielectric_thickness_mm", 0.0, exclusive=True
    )
    if error is not None:
        return _error_result(
            error,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "invalid_value", "message": error}],
        )
    checked_epsilon, error = checked_number(epsilon_r, "epsilon_r", 1.0, exclusive=False)
    if error is not None:
        return _error_result(
            error,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "invalid_value", "message": error}],
        )

    path = os.path.abspath(pcb_path)
    if not os.path.isfile(path):
        message = f"PCB not found: {pcb_path}"
        return _error_result(
            message,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "file_not_found", "message": message}],
        )
    try:
        with open(path, "rb") as handle:
            text = handle.read().decode("utf-8")
    except UnicodeDecodeError as exc:
        message = f"PCB file is not valid UTF-8: {exc}"
        return _error_result(
            message,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "decode_error", "message": message}],
        )
    except OSError as exc:
        message = f"Cannot read PCB: {exc}"
        return _error_result(
            message,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "read_error", "message": message}],
        )

    try:
        document = parse_document(text)
    except ValueError as exc:
        message = f"Cannot parse PCB text: {exc}"
        return _error_result(
            message,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "parse_error", "message": message}],
        )

    layers_node = child(document, "layers")
    if layers_node is None:
        message = "board has no (layers ...) table"
        return _error_result(
            message,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "missing_layers", "message": message}],
        )
    entries = _copper_entries(layers_node)
    current_names = [entry.name for entry in entries]
    current_count = len(entries)
    current_layers_payload = _layers_payload(entries)

    try:
        original_tree = validate_and_upgrade_board(sexpdata.loads(text.lstrip("\ufeff")), path)
        original_stackup = parse_stackup(path, data=original_tree)
    except PARSE_ERRORS as exc:
        message = f"Cannot read PCB stackup: {exc}"
        return _error_result(
            message,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "parse_error", "message": message}],
            layers=current_layers_payload,
        )
    original_stackup_payload = _stackup_payload(original_stackup)

    if current_count == layer_count:
        return {
            "success": True,
            "changed": False,
            "dry_run": bool(dry_run),
            "layer_count": layer_count,
            "layers": current_layers_payload,
            "stackup": original_stackup_payload,
            "backup": None,
            "backup_path": None,
            "errors": [],
            "pcb_path": path,
            "added_layers": [],
            "removed_layers": [],
            "added_layer_names": [],
            "removed_layer_names": [],
        }
    if current_count == 0:
        message = "board declares no copper layers in (layers ...)"
        return _error_result(
            message,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "invalid_board", "message": message}],
            layers=current_layers_payload,
            stackup=original_stackup_payload,
        )

    target_names = [name for _lid, name, _role in _COPPER_PRESETS[layer_count]]
    removed_names = [name for name in current_names if name not in target_names]
    added_names = [name for name in target_names if name not in current_names]

    if removed_names:
        conflicts = _conflicts(document, set(removed_names), set(current_names))
        if conflicts:
            message = (
                "cannot remove copper layer(s) "
                + ", ".join(removed_names)
                + f" while {len(conflicts)} object(s) still reference them"
            )
            structured = [
                {
                    "type": "layers_in_use",
                    "message": message,
                    "layers": removed_names,
                    "conflicts": conflicts,
                }
            ]
            return _error_result(
                message,
                requested_layer_count=requested,
                dry_run=dry_run,
                errors=structured,
                layers=current_layers_payload,
                stackup=original_stackup_payload,
                conflicts=conflicts,
            )

    preset = _COPPER_PRESETS[layer_count]
    edits, error = _layer_edits(text, layers_node, entries, preset)
    if error is not None:
        return _error_result(
            error,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "invalid_board", "message": error}],
            layers=current_layers_payload,
            stackup=original_stackup_payload,
        )

    records = _target_stackup_records(layer_count, checked_thickness, checked_epsilon)
    stackup_edits, error = _stackup_edits(text, document, records)
    if error is not None:
        return _error_result(
            error,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "invalid_board", "message": error}],
            layers=current_layers_payload,
            stackup=original_stackup_payload,
        )
    edits.extend(stackup_edits)

    try:
        new_text = apply_edits(text, edits)
    except ValueError as exc:
        message = f"Cannot apply edits: {exc}"
        return _error_result(
            message,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "edit_error", "message": message}],
            layers=current_layers_payload,
            stackup=original_stackup_payload,
        )

    try:
        new_tree = validate_and_upgrade_board(sexpdata.loads(new_text.lstrip("\ufeff")), path)
    except PARSE_ERRORS as exc:
        message = f"edited board would be unreadable: {exc}"
        return _error_result(
            message,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "validation_error", "message": message}],
            layers=current_layers_payload,
            stackup=original_stackup_payload,
        )
    error = _validate_edited_tree(new_tree, path, layer_count, checked_thickness, checked_epsilon)
    if error is not None:
        return _error_result(
            error,
            requested_layer_count=requested,
            dry_run=dry_run,
            errors=[{"type": "validation_error", "message": error}],
            layers=current_layers_payload,
            stackup=original_stackup_payload,
        )
    new_stackup = parse_stackup(path, data=new_tree)

    changed = new_text != text
    backup_path: str | None = None
    if changed and not dry_run:
        try:
            backup_path = atomic_write_text(path, new_text, create_backup=True)
        except OSError as exc:
            message = f"Failed to write PCB file: {exc}"
            return _error_result(
                message,
                requested_layer_count=requested,
                dry_run=dry_run,
                errors=[{"type": "write_error", "message": message}],
                layers=current_layers_payload,
                stackup=original_stackup_payload,
            )

    target_payload = _preset_payload(preset)
    current_by_name = {entry.name: entry for entry in entries}
    return {
        "success": True,
        "changed": changed,
        "dry_run": bool(dry_run),
        "layer_count": layer_count,
        "layers": target_payload,
        "stackup": _stackup_payload(new_stackup),
        "backup": backup_path,
        "backup_path": backup_path,
        "errors": [],
        "pcb_path": path,
        "added_layers": [layer for layer in target_payload if layer["name"] not in current_by_name],
        "removed_layers": _layers_payload([current_by_name[name] for name in removed_names]),
        "added_layer_names": added_names,
        "removed_layer_names": removed_names,
    }
