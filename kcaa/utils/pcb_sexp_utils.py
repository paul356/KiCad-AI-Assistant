"""
Low-level S-expression I/O for KiCad PCB files (.kicad_pcb).

Concerns: load/validate, save, and backup, plus the structural checks and
KiCad ≤5 → KiCad 10 footprint/arc syntax upgrades that keep every board
reader from silently accepting a partial board.
"""

import re
from typing import Any

import sexpdata

from kcaa.utils.atomic_io import atomic_write_text, read_text_utf8
from kcaa.utils.pcb_footprint_utils import (
    upgrade_legacy_arc,
    upgrade_legacy_footprint_node,
)

# Top-level PCB elements that should start on their own line for readability.
_NEWLINE_ELEMENTS = [
    "footprint",
    "net",
    "segment",
    "via",
    "zone",
    "gr_line",
    "gr_arc",
    "gr_text",
    "gr_rect",
    "gr_circle",
    "gr_curve",
    "arc",
    "generated",
    "embedded_fonts",
    "layers",
    "setup",
    "general",
]

# Characters the reflow scanner must stop at: quoted strings, escapes and
# element openings.
_SCAN_RE = re.compile(r'["\\()]')

# ``(`` + optional whitespace + one of the readability element names.
_REFLOW_RE = re.compile(
    r"\(\s*(" + "|".join(re.escape(name) for name in _NEWLINE_ELEMENTS) + r")\b"
)


def parse_pcb_text(raw: str, path: str) -> list[Any]:
    """Parse *raw* board text and validate/upgrade the tree.

    Shared by :func:`load_pcb` and format-policy callers that already hold
    the file text, so a board is read once and the parsed tree is validated
    by the same rules.
    """
    try:
        data = sexpdata.loads(raw)
    except Exception as exc:
        raise ValueError(f"Failed to parse PCB file '{path}': {exc}") from exc
    return validate_and_upgrade_board(data, path)


def load_pcb(path: str) -> list[Any]:
    """Parse and validate a .kicad_pcb file and return its S-expression tree.

    Beyond the S-expression syntax ``sexpdata`` parses, the tree is checked
    for the board structure readers rely on: a ``(kicad_pcb ...)`` root whose
    direct children are ``(element ...)`` lists, and no footprint/module
    nested below the top level.  A missing closing parenthesis (for example
    two merged footprints) is accepted silently by ``sexpdata`` but hides the
    nested footprint from every top-level reader, so it is rejected here.

    Legacy ``(module ...)`` footprints and legacy ``(start/end/angle)`` arcs
    are upgraded to KiCad 10 form in memory (see
    :func:`~kcaa.utils.pcb_footprint_utils.upgrade_legacy_footprint_node`).

    :param path: Absolute path to the .kicad_pcb file.
    :returns: A list representing the parsed S-expression tree.
    :raises FileNotFoundError: If path does not exist.
    :raises ValueError: If the file is not valid UTF-8, cannot be parsed, or
        is not a structurally valid KiCad PCB tree.
    """
    return parse_pcb_text(read_text_utf8(path), path)


def _reject_nested_footprints(node: list[Any], path: str) -> None:
    """Raise when any descendant of *node* is a footprint/module node.

    Footprints are top-level board elements.  A nested footprint means the
    file was truncated or two footprints were merged (missing closing
    parenthesis), which ``sexpdata`` parses into a tree that top-level
    readers silently treat as a smaller, partial board.
    """
    stack = [sub for sub in node[1:] if isinstance(sub, list)]
    while stack:
        child = stack.pop()
        if not child:
            continue
        first = child[0]
        if isinstance(first, sexpdata.Symbol) and str(first) in ("footprint", "module"):
            raise ValueError(
                f"Failed to parse PCB file '{path}': footprint node nested inside "
                "another element (missing closing parenthesis or merged footprints)"
            )
        stack.extend(sub for sub in child[1:] if isinstance(sub, list))


def validate_and_upgrade_board(data: Any, path: str) -> list[Any]:
    """Validate a parsed board tree and upgrade legacy footprint/arc nodes.

    Shared by :func:`load_pcb` and format-preserving editors that parse the
    full board tree themselves, so every production board parser rejects
    nested/merged footprints before editing.  Mutates *data* in place to
    upgrade legacy nodes in memory; callers that edit original text preserve
    their own formatting.

    :param data: Parsed S-expression tree for the board at *path*.
    :param path: Path used in error messages.
    :returns: The validated (and legacy-upgraded) tree.
    :raises ValueError: If the tree is not a structurally valid PCB board or
        contains a nested footprint/module node.
    """
    if (
        not isinstance(data, list)
        or not data
        or not isinstance(data[0], sexpdata.Symbol)
        or str(data[0]) != "kicad_pcb"
    ):
        raise ValueError(f"Not a KiCad PCB file '{path}': expected a (kicad_pcb ...) root")
    for child in data[1:]:
        if not isinstance(child, list):
            # KiCad ``#`` comment lines are tokenized by sexpdata into stray
            # top-level atoms; readers ignore them, so validation does too.
            continue
        if not child or not isinstance(child[0], sexpdata.Symbol):
            rendered = repr(child)
            if len(rendered) > 80:
                rendered = rendered[:77] + "..."
            raise ValueError(
                f"Failed to parse PCB file '{path}': expected a top-level "
                f"(element ...) list, got {rendered}"
            )
        head = str(child[0])
        if head in ("footprint", "module"):
            if len(child) < 2 or not isinstance(child[1], (str, sexpdata.Symbol)):
                raise ValueError(
                    f"Failed to parse PCB file '{path}': {head} node has no footprint name"
                )
            _reject_nested_footprints(child, path)
            upgrade_legacy_footprint_node(child)
        else:
            _reject_nested_footprints(child, path)
            if head in ("gr_arc", "arc"):
                upgrade_legacy_arc(child)
    return data


def save_pcb(path: str, data: list[Any]) -> str | None:
    """Write *data* back to *path*, creating a .bak backup first.

    Uses an atomic write: serializes to a .tmp sibling file then
    renames it over the target so a crash or disk-full error never
    leaves the PCB file partially written or empty.

    :param path: Absolute path to the .kicad_pcb file to overwrite.
    :param data: The (possibly mutated) S-expression tree.
    :returns: Path to the backup file, or ``None`` if the target
        did not exist when it was saved.
    :raises OSError: If the backup, write, sync, or atomic rename fails.
        The original file is left untouched in every case.
    """
    text = _serialize(data)
    return atomic_write_text(path, text, create_backup=True)


def _serialize(data: list[Any]) -> str:
    """Convert an S-expression tree to a KiCad-compatible string.

    Uses sexpdata.dumps for the base serialisation, then inserts newlines
    before top-level PCB elements so the file remains readable (same
    technique used by skip's writeTree).

    The reflow is a small scanner, not a blind regex: it copies quoted
    strings verbatim (honouring backslash escapes) and only rewrites text
    outside them.  Backslash-escaped characters outside strings cover
    bare atoms that sexpdata quotes (e.g. a symbol containing ``\"``), so
    a ``"`` there never opens a string.  Output is unchanged whenever no
    string contains an element name.
    """
    text = sexpdata.dumps(data)
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        special = _SCAN_RE.search(text, index)
        if special is None:
            out.append(text[index:])
            break
        start = special.start()
        if start > index:
            out.append(text[index:start])
        index = start
        char = text[index]
        if char == "\\":
            # Escaped character in a bare atom; copy the pair verbatim.
            out.append(text[index : index + 2])
            index += 2
        elif char == '"':
            # Copy the whole quoted string, skipping escaped characters.
            end = index + 1
            while end < length:
                if text[end] == "\\":
                    end += 2
                    continue
                if text[end] == '"':
                    end += 1
                    break
                end += 1
            out.append(text[index:end])
            index = end
        elif char == "(":
            element = _REFLOW_RE.match(text, index)
            if element is not None:
                out.append("\n(" + element.group(1))
                index = element.end()
            else:
                out.append("(")
                index += 1
        else:  # ")" — never a reflow start, copy as-is
            out.append(char)
            index += 1
    return "".join(out)
