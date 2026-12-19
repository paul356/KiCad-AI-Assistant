"""Shared helpers for reading and locating spans in S-expression text.

``sexpdata`` is the parser of record: callers that need a full tree load it
with ``sexpdata.loads``.  Format-preserving writers cannot round-trip a tree,
so they instead scan the original text for the byte spans to rewrite.  The
primitives below are the quote-aware scanning core shared by
:mod:`kcaa.router.stackup_write` and
:mod:`kcaa.utils.symbol_library_utils`; each caller keeps its own
orchestration (tree building vs. flat spans, comment skipping, BOM handling,
raise-vs-graceful errors) on top of them.

Contract shared by every scanner here:

* Strings are delimited by ``"``.  A backslash escapes the following
  character (``\\"`` does not close the string), exactly as KiCad writes and
  reads them.
* A quoted span is returned *including* its quotes; decoded content is
  returned separately by :func:`read_token` / :func:`decode_string`.
* The scanners are not comment-aware.  ``;`` is an ordinary character here;
  callers that treat ``;`` to end of line as a comment skip it themselves.
* Scanning is half-open and never passes the supplied ``end`` (default
  ``len(text)``).  An unterminated string or unbalanced list yields ``None``;
  deciding whether that is fatal is the caller's job.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

__all__ = [
    "STRING_ESCAPES",
    "balanced_close",
    "decode_string",
    "normalize_number",
    "read_token",
    "scan_bare_atom",
    "scan_string",
    "skip_whitespace",
    "sym_str",
]

# KiCad's fixed escape map for quoted strings.  Unknown escapes fall back to
# the escaped character itself (see :func:`decode_string`).
STRING_ESCAPES: Mapping[str, str] = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}

# Whitespace accepted around tokens by the flat symbol-library scanner: the
# four ASCII whitespace characters, and nothing else.
_TOKEN_WHITESPACE = " \t\r\n"  # nosec B105 -- KiCad S-expression token whitespace, not a password
# Bare atoms read by :func:`read_token` stop at whitespace, parentheses and a
# quote.  Square brackets are ordinary atom characters there.
_TOKEN_STOPS = _TOKEN_WHITESPACE + '()"'


def sym_str(value: Any) -> str:
    """Return *value* as a plain ``str``.

    ``sexpdata.Symbol`` (the default representation of unquoted symbol atoms) and
    ``sexpdata.String`` (produced only when a caller parses with
    ``string_to=sexpdata.String``) both subclass ``str`` but their ``__eq__``
    also requires the two sides to be the same class, so such an atom never
    compares equal to the plain ``str`` holding the same characters. Every
    ``Symbol`` or ``String`` atom read out of a parse tree must therefore go
    through ``str()`` before it is compared, used as a dict key, or returned to
    callers.

    Only equality fails: both classes hash exactly like ``str``, so
    hashes still match and a dict or set lookup still misses, because equality
    is checked after the hash.

    Write-back paths must keep the original atom and must not use this helper.
    """
    return str(value)


def normalize_number(value: int | float) -> int | float:
    """Return *value* as an ``int`` when it is integral.

    Contract: *value* must be an ``int`` or ``float``.  ``int`` values are
    returned unchanged (never round-tripped through ``float``, so values
    above 2**53 are not truncated); integral ``float`` values become ``int``;
    other ``float`` values are returned as-is.  ``bool``, ``Decimal``, numeric
    strings, and all other types are outside the contract and raise
    :class:`TypeError`.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"normalize_number() expects int or float, got {type(value).__name__}")
    if isinstance(value, int):
        return value
    if value.is_integer():
        return int(value)
    return value


def skip_whitespace(
    text: str,
    pos: int,
    *,
    end: int | None = None,
    chars: str | None = None,
    extra: str = "",
) -> int:
    """Advance *pos* past whitespace and return the next index.

    When *chars* is ``None`` (the default) any character for which
    ``str.isspace()`` is true counts as whitespace.  When *chars* is given,
    only those exact characters count.  Characters in *extra* are always
    skipped as well, whatever *chars* says — this is how a leading BOM is
    tolerated.  The scan stops at *end* (default ``len(text)``).
    """
    if end is None:
        end = len(text)
    while pos < end and (
        text[pos] in extra or (text[pos].isspace() if chars is None else text[pos] in chars)
    ):
        pos += 1
    return pos


def scan_string(text: str, start: int, *, end: int | None = None) -> int | None:
    """Return the index just past the quoted string opening at *start*.

    *start* must point at the opening ``"``.  A backslash consumes the next
    character, so ``\\"`` does not close the string.  Returns ``None`` when no
    closing quote is found before *end* (default ``len(text)``).
    """
    if end is None:
        end = len(text)
    index = start + 1
    while index < end:
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == '"':
            return index + 1
        index += 1
    return None


def scan_bare_atom(
    text: str,
    start: int,
    *,
    end: int | None = None,
    stops: str = "",
    whitespace: bool = True,
) -> int:
    """Return the index where the bare atom starting at *start* ends.

    Characters are consumed until *end* (default ``len(text)``), a character
    in *stops*, or — when *whitespace* is true — a Unicode whitespace
    character.  *start* is returned unchanged when the first character is
    already a stop, letting callers detect "no atom here".
    """
    if end is None:
        end = len(text)
    index = start
    while index < end:
        char = text[index]
        if char in stops or (whitespace and char.isspace()):
            break
        index += 1
    return index


def balanced_close(text: str, start: int, *, end: int | None = None) -> int | None:
    """Return the index just past the ``)`` balancing the ``(`` at *start*.

    Quote-aware: parentheses inside quoted strings do not count and escapes
    are honoured.  Not comment-aware; ``;`` has no special meaning.  Returns
    ``None`` when the parentheses do not balance or a string is unterminated
    before *end* (default ``len(text)``).
    """
    if end is None:
        end = len(text)
    depth = 0
    index = start
    while index < end:
        char = text[index]
        if char == '"':
            close = scan_string(text, index, end=end)
            if close is None:
                return None
            index = close
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return None


def decode_string(raw: str, *, escapes: Mapping[str, str] | None = None) -> str:
    """Decode the backslash escapes in the content of a quoted string.

    *raw* is the text between the quotes.  ``\\`` followed by a character in
    *escapes* (default :data:`STRING_ESCAPES`) becomes that replacement; any
    other escaped character yields itself, matching KiCad's lenient reader.
    A trailing lone backslash is preserved.
    """
    table = STRING_ESCAPES if escapes is None else escapes
    out: list[str] = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "\\" and index + 1 < len(raw):
            out.append(table.get(raw[index + 1], raw[index + 1]))
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def read_token(
    text: str,
    index: int,
    *,
    end: int | None = None,
    escapes: Mapping[str, str] | None = None,
) -> tuple[str | None, int, int, int]:
    """Read one token (quoted string or bare atom) at or after *index*.

    Leading ``" \\t\\r\\n"`` is skipped.  A quoted string is returned decoded
    (quotes excluded) via :func:`decode_string`; a bare atom runs until ASCII
    whitespace (space, ``\\t``, ``\\r``, ``\\n``) or one of ``()"`` (square
    brackets are ordinary atom characters, and non-ASCII whitespace stays
    inside the atom).  A stray paren consumes itself and returns ``None`` so
    callers cannot loop forever; an unterminated string returns ``None`` with
    the span collapsed to *end*.

    :returns: ``(value, start, end, next_index)``.  ``start``/``end`` span
        the token in *text*, including its quotes for a quoted string.
    """
    if end is None:
        end = len(text)
    index = skip_whitespace(text, index, end=end, chars=_TOKEN_WHITESPACE)
    if index >= end:
        return None, index, index, index
    if text[index] == '"':
        start = index
        close = scan_string(text, index, end=end)
        if close is None:
            return None, start, end, end
        return decode_string(text[start + 1 : close - 1], escapes=escapes), start, close, close
    start = index
    index = scan_bare_atom(text, index, end=end, stops=_TOKEN_STOPS, whitespace=False)
    if index == start:
        return None, start, start, index + 1
    return text[start:index], start, index, index
