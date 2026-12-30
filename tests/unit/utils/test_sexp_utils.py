"""Tests for the shared ``sexpdata`` parse-tree helpers and span scanner."""

import sexpdata

from kcaa.utils.sexp_utils import (
    STRING_ESCAPES,
    balanced_close,
    decode_string,
    read_token,
    scan_bare_atom,
    scan_string,
    skip_whitespace,
    sym_str,
)


def test_sym_str_returns_plain_string_for_symbol():
    """A Symbol must become a str that compares equal to the same characters."""
    assert sym_str(sexpdata.Symbol("edge")) == "edge"


def test_sym_str_result_is_not_a_symbol():
    """The result must not carry Symbol equality semantics."""
    result = sym_str(sexpdata.Symbol("edge"))

    assert type(result) is str


def test_sym_str_converts_non_symbol_values():
    """Non-Symbol input still converts through str()."""
    assert sym_str(3) == "3"


def test_sym_str_returns_plain_string_for_string_atom():
    """Guards callers that parse with string_to=sexpdata.String: same trap."""
    assert sym_str(sexpdata.String("F.Cu")) == "F.Cu"


# ---------------------------------------------------------------------------
# Shared quote-aware span scanner
# ---------------------------------------------------------------------------


def test_skip_whitespace_defaults_to_unicode_whitespace():
    assert skip_whitespace(" \t\r\n(x", 0) == 4
    assert skip_whitespace("\u00a0x", 0) == 1


def test_skip_whitespace_can_be_restricted_to_ascii():
    """The symbol-library scanner accepts only the four ASCII whitespace chars."""
    assert skip_whitespace("\u00a0x", 0, chars=" \t\r\n") == 0
    assert skip_whitespace(" \t\r\nx", 0, chars=" \t\r\n") == 4


def test_skip_whitespace_skips_bom_only_when_requested():
    """A BOM is not Unicode whitespace, so it must be an explicit extra."""
    text = "\ufeff\r\n(board"
    assert skip_whitespace(text, 0, extra="\ufeff") == 3
    assert skip_whitespace(text, 0) == 0


def test_skip_whitespace_never_passes_end():
    assert skip_whitespace("   x", 0, end=2) == 2
    assert skip_whitespace("x", 0, end=0) == 0


def test_scan_string_keeps_parentheses_inside_the_quotes():
    text = '(a "(b)" c)'
    assert scan_string(text, 3) == 8
    assert text[3:8] == '"(b)"'


def test_scan_string_ignores_an_escaped_quote():
    text = r'"a\"b"'
    assert scan_string(text, 0) == len(text)


def test_scan_string_ignores_backslash_escapes():
    text = r'"a\\b"'
    assert scan_string(text, 0) == len(text)


def test_scan_string_reports_an_unterminated_string():
    assert scan_string('"abc', 0) is None
    assert scan_string("", 0) is None


def test_scan_bare_atom_rejects_brackets_only_when_configured():
    """stackup_write treats ``[]`` as structural; the symbol scanner does not."""
    assert scan_bare_atom("a]b c", 0, stops="()[]") == 1
    assert scan_bare_atom("a]b c", 0, stops=' \t\r\n()"', whitespace=False) == 3


def test_scan_bare_atom_keeps_full_substring_names():
    """Names must not be prefix-truncated: ``In1.Cu_x`` and ``AB`` stay whole."""
    assert scan_bare_atom("In1.Cu_x", 0, stops=' \t\r\n()"', whitespace=False) == 8
    assert scan_bare_atom("AB", 0, stops=' \t\r\n()"', whitespace=False) == 2


def test_decode_string_uses_the_fixed_kicad_escape_map():
    assert STRING_ESCAPES == {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}
    assert decode_string(r"a\"b") == 'a"b'
    assert decode_string(r"line\ntwo") == "line\ntwo"
    assert decode_string(r"tab\there") == "tab\there"
    assert decode_string(r"back\\slash") == "back\\slash"


def test_decode_string_is_lenient_about_unknown_and_trailing_escapes():
    assert decode_string(r"a\qb") == "aqb"
    assert decode_string("a\\") == "a\\"


def test_balanced_close_handles_nested_lists_and_quoted_parens():
    text = '(a (b "c)d") e)'
    assert balanced_close(text, 0) == len(text)


def test_balanced_close_ignores_an_escaped_quote_inside_a_string():
    text = '(a "x\\"y" b)'  # (a "x\"y" b)
    assert balanced_close(text, 0) == len(text)


def test_balanced_close_reports_unbalanced_and_unterminated():
    assert balanced_close("(a (b)", 0) is None
    assert balanced_close('(a "b)', 0) is None
    assert balanced_close("", 0) is None


def test_balanced_close_does_not_treat_semicolon_as_a_comment():
    """Comment skipping is caller orchestration, not part of the shared core."""
    text = "(a ; )\n b)"
    assert balanced_close(text, 0) == text.index(")") + 1


def test_read_token_decodes_a_quoted_string_and_spans_the_quotes():
    value, start, end, next_index = read_token(r'(x "a\"b")', 3)
    assert value == 'a"b'
    assert (start, end, next_index) == (3, 9, 9)


def test_read_token_skips_leading_whitespace_and_returns_bare_atoms():
    assert read_token("  In1.Cu_x rest", 0) == ("In1.Cu_x", 2, 10, 10)


def test_read_token_does_not_prefix_match_symbol_names():
    assert read_token("AB (symbol A)", 0)[0] == "AB"
    assert read_token("(symbol AB)", 8)[0] == "AB"


def test_read_token_treats_brackets_as_atom_characters():
    assert read_token("a]b", 0) == ("a]b", 0, 3, 3)


def test_read_token_consumes_a_stray_paren_once():
    assert read_token("(", 0) == (None, 0, 0, 1)


def test_read_token_reports_empty_and_unterminated_input():
    assert read_token("", 0) == (None, 0, 0, 0)
    assert read_token("   ", 0) == (None, 3, 3, 3)
    text = '"abc'
    assert read_token(text, 0) == (None, 0, len(text), len(text))


def test_read_token_respects_the_end_bound():
    """A quoted token that starts inside the bound cannot read past it."""
    text = '  "name" ignored'
    assert read_token(text, 0, end=7) == (None, 2, 7, 7)


def test_symbol_bare_atoms_keep_a_unicode_space():
    """Symbol path: only ASCII stops end an atom, so an NBSP stays inside."""
    value, start, end, next_index = read_token("a\u00a0b rest", 0)
    assert (value, start, end, next_index) == ("a\u00a0b", 0, 3, 3)


def test_bare_atom_unicode_space_policy_differs_per_caller():
    text = "a\u00a0b"
    # Symbol side: read_token uses ASCII stops, so NBSP stays inside the atom.
    value, _, _, next_index = read_token(text, 0)
    assert (value, next_index) == ("a\u00a0b", 3)
    # stackup side: Unicode whitespace terminates the atom.
    assert scan_bare_atom(text, 0, stops="()[]") == 1
