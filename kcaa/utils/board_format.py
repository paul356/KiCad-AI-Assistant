"""KiCad 10-only board format policy and early dialect detection.

KiCad-AI-Assistant supports KiCad 10 boards only.  KiCad 10 writes name-only
net references (``(net "NAME")``), has no numbered top-level net table, and
identifies zones with ``(uuid "...")``.  Pre-KiCad-10 boards carry a lower
board version, numbered net references, or board/object-level ``(tstamp ...)``
ids outside footprints (zone ids use ``zone_tstamp_id``).  Legacy
footprint-local ``(tstamp ...)`` tokens embedded from allowed ``.kicad_mod``
seeds are ignored because they are not board-dialect markers.

This module deliberately does not parse or convert the legacy syntaxes.  It
only detects the board version and the dialect markers so callers can fail
early with a structured ``unsupported_board_format`` error instead of
returning partial/empty results.  Detection is read-only and works on either
a parsed S-expression tree or raw board text; the raw-text scanner is used
for early tool-entry checks before a full parse.
"""

from __future__ import annotations

from typing import Any

from kcaa.utils.atomic_io import read_text_utf8
from kcaa.utils.pcb_sexp_utils import parse_pcb_text
from kcaa.utils.sexp_utils import sym_str

# KiCad 10 board file-format floor (same floor the fixture guard pins).  KiCad
# 10.0.x writes 20260206; older header dates are pre-KiCad-10 boards.
MIN_KICAD10_BOARD_VERSION = 20251028

UNSUPPORTED_BOARD_FORMAT = "unsupported_board_format"

_DIALECT_ORDER = (
    "numbered_net_refs",
    "zone_tstamp_id",
    "tstamp_id",
    "pre_kicad10_version",
    "missing_version",
)

_SUPPORTED_SUGGESTION = (
    "Open the board in KiCad 10 and re-save it (KiCad 10 board version >= "
    f"{MIN_KICAD10_BOARD_VERSION}); legacy board formats are not converted."
)


class _Frame:
    __slots__ = ("head", "expect_head", "arg_index", "in_zone", "in_footprint")

    def __init__(self, in_zone: bool, in_footprint: bool) -> None:
        self.head: str | None = None
        self.expect_head = True
        self.arg_index = 0
        self.in_zone = in_zone
        self.in_footprint = in_footprint


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_int_token(text: str) -> bool:
    body = text[1:] if text[:1] in ("+", "-") else text
    return bool(body) and body.isdigit()


def _top_level_version(data: list[Any]) -> int | None:
    for child in data[1:]:
        if not (isinstance(child, list) and child and isinstance(child[0], str)):
            continue
        if sym_str(child[0]) != "version":
            continue
        if len(child) >= 2:
            value = child[1]
            if _is_plain_int(value):
                return int(value)
            if isinstance(value, str) and _is_int_token(value.strip()):
                return int(value.strip())
        return None
    return None


def _build_issue(
    version: int | None,
    dialects: list[str],
) -> dict[str, Any] | None:
    unique = list(dict.fromkeys(dialects))
    if version is None:
        if "missing_version" not in unique:
            unique.append("missing_version")
    elif version < MIN_KICAD10_BOARD_VERSION and "pre_kicad10_version" not in unique:
        unique.append("pre_kicad10_version")
    if not unique:
        return None
    ordered = [name for name in _DIALECT_ORDER if name in unique]
    ordered.extend(name for name in unique if name not in _DIALECT_ORDER)
    dialect = "+".join(ordered)
    version_text = str(version) if version is not None else "missing"
    error = (
        f"{UNSUPPORTED_BOARD_FORMAT}: KiCad-AI-Assistant supports KiCad 10 boards "
        f"only (detected board version {version_text}, format dialect {dialect}); "
        f"open and re-save the board in KiCad 10 (version >= "
        f"{MIN_KICAD10_BOARD_VERSION}) before using this tool."
    )
    return {
        "reason": UNSUPPORTED_BOARD_FORMAT,
        "error": error,
        "board_version": version,
        "detected_version": version,
        "format_dialect": dialect,
        "detected_dialects": ordered,
        "min_board_version": MIN_KICAD10_BOARD_VERSION,
        "suggestion": _SUPPORTED_SUGGESTION,
    }


def _walk_dialects(
    node: list[Any],
    in_zone: bool,
    in_footprint: bool,
    dialects: list[str],
) -> None:
    if not node or not isinstance(node[0], str):
        return
    head = sym_str(node[0])
    # Legacy footprint-local tstamps come from allowed old .kicad_mod seeds;
    # they are not the pre-KiCad-10 board/object dialect (which lives outside
    # footprints, including zone tstamps).  A zone nested inside a footprint
    # stays footprint-local too.
    if head == "tstamp" and not in_footprint:
        dialects.append("zone_tstamp_id" if in_zone else "tstamp_id")
    # Numbered net references are pre-KiCad-10 wherever they appear, including
    # the legacy ``(zone (net 2) (net_name "GND"))`` zone dialect.
    if head == "net" and len(node) >= 2 and _is_plain_int(node[1]):
        dialects.append("numbered_net_refs")
    child_in_zone = in_zone or head == "zone"
    child_in_footprint = in_footprint or head == "footprint"
    for child in node[1:]:
        if isinstance(child, list):
            _walk_dialects(child, child_in_zone, child_in_footprint, dialects)


def detect_board_format(data: Any) -> dict[str, Any] | None:
    """Return an error-issue dict when *data* is not a KiCad 10 board.

    ``None`` means the parsed tree passed the version/dialect policy.  The
    detector does not judge net extraction coverage; callers combine this
    with :func:`board_net_coverage` where a zero-extraction result could
    otherwise look like a successful empty board.
    """
    if not isinstance(data, list) or not data:
        return None
    if not isinstance(data[0], str) or sym_str(data[0]) != "kicad_pcb":
        return None
    version = _top_level_version(data)
    dialects: list[str] = []
    _walk_dialects(data, False, False, dialects)
    return _build_issue(version, dialects)


def detect_board_format_text(text: str) -> dict[str, Any] | None:
    """Scan raw board *text* for the format policy without full parsing.

    Returns the same issue dict as :func:`detect_board_format`, or ``None``
    when the text is structurally balanced KiCad 10 text or is malformed
    (malformed input is left to the normal parser error path).
    """
    length = len(text)
    index = 0
    stack: list[_Frame] = []
    root_count = 0
    root_head: str | None = None
    version: int | None = None
    dialects: list[str] = []

    def handle_token(token: str | None, is_string: bool) -> bool:
        nonlocal root_head, version
        if not stack:
            return False
        frame = stack[-1]
        if frame.expect_head:
            frame.expect_head = False
            frame.head = None if is_string else token
            if frame.head == "kicad_pcb" and len(stack) == 1:
                root_head = frame.head
            if frame.head == "zone":
                frame.in_zone = True
            if frame.head == "footprint":
                frame.in_footprint = True
            if frame.head == "tstamp" and not frame.in_footprint:
                dialects.append("zone_tstamp_id" if frame.in_zone else "tstamp_id")
            return True
        if frame.arg_index == 0 and token is not None and not is_string:
            if (
                frame.head == "version"
                and len(stack) == 2
                and stack[0].head == "kicad_pcb"
                and _is_int_token(token)
            ):
                version = int(token)
            elif frame.head == "net" and _is_int_token(token):
                dialects.append("numbered_net_refs")
        frame.arg_index += 1
        return True

    while index < length:
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if char == ";":
            # sexpdata's default line comment: ``;`` outside a string skips
            # everything through the end of the line, including parens/quotes.
            newline = text.find("\n", index + 1)
            index = length if newline == -1 else newline + 1
            continue
        if char == "(":
            if not stack:
                root_count += 1
                if root_count > 1:
                    return None
                parent_in_zone = False
                parent_in_footprint = False
            else:
                stack[-1].arg_index += 1
                parent_in_zone = stack[-1].in_zone
                parent_in_footprint = stack[-1].in_footprint
            stack.append(_Frame(parent_in_zone, parent_in_footprint))
            index += 1
            continue
        if char == ")":
            if not stack:
                return None
            stack.pop()
            index += 1
            continue
        if char == '"':
            index += 1
            closed = False
            while index < length:
                current = text[index]
                if current == "\\":
                    index += 2
                    continue
                if current == '"':
                    index += 1
                    closed = True
                    break
                index += 1
            if not closed:
                return None
            if not handle_token(None, True):
                return None
            continue
        start = index
        while index < length:
            current = text[index]
            if current.isspace() or current in '()";':
                break
            index += 1
        if index == start:
            return None
        if not handle_token(text[start:index], False):
            return None

    if stack or root_count != 1 or root_head != "kicad_pcb":
        return None
    return _build_issue(version, dialects)


def read_board_format_issue(path: str) -> dict[str, Any] | None:
    """Return the format issue for *path*, or ``None`` when unreadable/valid."""
    try:
        raw = read_text_utf8(path)
    except (OSError, ValueError):
        return None
    return detect_board_format_text(raw)


def load_supported_pcb(path: str) -> tuple[list[Any], dict[str, Any] | None]:
    """Read *path* once and return ``(tree, issue)``.

    Unsupported boards are rejected from their text before the full parser
    can upgrade legacy nodes; malformed or unreadable boards raise the same
    errors as :func:`kcaa.utils.pcb_sexp_utils.load_pcb`.  When *issue* is
    not ``None`` the returned tree is empty and must not be used.
    """
    raw = read_text_utf8(path)
    issue = detect_board_format_text(raw)
    if issue is not None:
        return [], issue
    tree = parse_pcb_text(raw, path)
    # Parsed-tree fallback: whatever the raw scanner skipped (comments,
    # escaping edge cases) is caught before a caller can use the tree.
    issue = detect_board_format(tree)
    if issue is not None:
        return [], issue
    return tree, None


def board_net_coverage(data: list[Any]) -> dict[str, Any]:
    """Count the board's pads and net declarations without extracting nets."""
    pad_count = 0
    pads_with_named_net = 0
    pads_with_net_node = 0
    numbered_net_refs = 0
    malformed_net_refs = 0
    named_pad_nets: set[str] = set()
    declared_named_nets: set[str] = set()
    footprint_count = 0

    for item in data[1:]:
        if not (isinstance(item, list) and item and isinstance(item[0], str)):
            continue
        head = sym_str(item[0])
        if head == "net" and len(item) >= 2:
            value = item[1]
            if isinstance(value, str):
                name = sym_str(value).strip()
                if name:
                    declared_named_nets.add(name)
            elif _is_plain_int(value):
                numbered_net_refs += 1
                continue
        elif head in ("footprint", "module"):
            footprint_count += 1
            for child in item[1:]:
                if not (
                    isinstance(child, list)
                    and child
                    and isinstance(child[0], str)
                    and sym_str(child[0]) == "pad"
                ):
                    continue
                pad_count += 1
                for sub in child[1:]:
                    if not (
                        isinstance(sub, list)
                        and sub
                        and isinstance(sub[0], str)
                        and sym_str(sub[0]) == "net"
                    ):
                        continue
                    pads_with_net_node += 1
                    if len(sub) >= 2 and isinstance(sub[1], str):
                        name = sym_str(sub[1]).strip()
                        if name:
                            pads_with_named_net += 1
                            named_pad_nets.add(name)
                    elif len(sub) >= 2 and _is_plain_int(sub[1]):
                        numbered_net_refs += 1
                    else:
                        malformed_net_refs += 1
                    break

    return {
        "footprint_count": footprint_count,
        "pad_count": pad_count,
        "pads_with_net_node": pads_with_net_node,
        "pads_with_named_net": pads_with_named_net,
        "named_pad_nets": sorted(named_pad_nets),
        "declared_named_nets": sorted(declared_named_nets),
        "numbered_net_refs": numbered_net_refs,
        "malformed_net_refs": malformed_net_refs,
    }


def has_unresolvable_net_refs(coverage: dict[str, Any]) -> bool:
    """True when *coverage* shows pads/nets that must be extractable.

    A board with zero pads and zero declared nets is a legitimate empty board;
    anything else must yield extracted nets or fail the coverage guard.
    """
    return bool(
        coverage.get("pads_with_named_net", 0) > 0
        or coverage.get("malformed_net_refs", 0) > 0
        or coverage.get("numbered_net_refs", 0) > 0
        or (coverage.get("pad_count", 0) > 0 and coverage.get("declared_named_nets"))
    )


def net_coverage_issue(data: list[Any]) -> dict[str, Any]:
    """Build a structured issue for a board whose net extraction came up empty."""
    version = _top_level_version(data)
    dialect = "unrecognized_net_references"
    version_text = str(version) if version is not None else "missing"
    return {
        "reason": UNSUPPORTED_BOARD_FORMAT,
        "error": (
            f"{UNSUPPORTED_BOARD_FORMAT}: board contains pads/nets but net "
            f"extraction found zero nets (board version {version_text}, format "
            f'dialect {dialect}); expected KiCad 10 name-only (net "NAME") '
            "references."
        ),
        "board_version": version,
        "detected_version": version,
        "format_dialect": dialect,
        "detected_dialects": [dialect],
        "min_board_version": MIN_KICAD10_BOARD_VERSION,
        "suggestion": _SUPPORTED_SUGGESTION,
    }


def format_issue_payload(issue: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """Return a structured error payload (``success: false``) for an issue."""
    payload: dict[str, Any] = {"success": False}
    payload.update(issue)
    payload.update(extra)
    return payload
