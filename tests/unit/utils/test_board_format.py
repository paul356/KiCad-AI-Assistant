"""Raw-text and parsed-tree board format policy tests.

Covers the semicolon comment syntax ``sexpdata`` accepts and the parsed-tree
fallback that keeps unsupported boards out of tool code even if the raw
scanner ever misses an edge case.
"""

from __future__ import annotations

from pathlib import Path

import kcaa.utils.board_format as board_format

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "tools" / "fixtures"
KICAD10_BOARD = FIXTURE_DIR / "minimal_kicad10.kicad_pcb"
KICAD7_BOARD = FIXTURE_DIR / "unsupported_format" / "kicad7_numbered_nets.kicad_pcb"


def test_text_scanner_skips_leading_and_inline_semicolon_comments():
    valid = KICAD10_BOARD.read_text(encoding="utf-8")
    leading = '; comment with (paren) and "quote" and \\ backslash\n;; second line\n'
    inline = valid.replace(
        "(kicad_pcb",
        '(kicad_pcb ; inline comment with (paren) and "quote" and \\ backslash\n',
        1,
    )
    assert board_format.detect_board_format_text(leading + valid) is None
    assert board_format.detect_board_format_text(inline) is None


def test_text_scanner_detects_unsupported_format_after_comments():
    unsupported = KICAD7_BOARD.read_text(encoding="utf-8")
    commented = '; comment with (paren) and "quote"\n' + unsupported.replace(
        "(kicad_pcb",
        '(kicad_pcb ; inline comment (paren) "quote\n',
        1,
    )
    issue = board_format.detect_board_format_text(commented)
    assert issue is not None
    assert issue["reason"] == board_format.UNSUPPORTED_BOARD_FORMAT
    assert issue["board_version"] == 20221018
    assert "numbered_net_refs" in issue["detected_dialects"]


def test_text_scanner_ignores_semicolons_inside_strings():
    text = (
        "(kicad_pcb\n"
        "  (version 20260206)\n"
        '  (generator "pcbnew")\n'
        '  (descr "semicolon ; (net 0 \\"fake\\") and escaped \\\\ ; still string")\n'
        ")\n"
    )
    assert board_format.detect_board_format_text(text) is None


def test_text_scanner_treats_comment_only_lines_as_empty():
    assert board_format.detect_board_format_text("; only a comment\n;; another\n") is None
    valid = KICAD10_BOARD.read_text(encoding="utf-8")
    assert board_format.detect_board_format_text("; header\n\n;;\n" + valid) is None


def test_load_supported_pcb_falls_back_to_parsed_tree(monkeypatch, tmp_path):
    board = tmp_path / KICAD7_BOARD.name
    board.write_bytes(KICAD7_BOARD.read_bytes())
    monkeypatch.setattr(board_format, "detect_board_format_text", lambda text: None)

    tree, issue = board_format.load_supported_pcb(str(board))

    assert tree == []
    assert issue is not None
    assert issue["reason"] == board_format.UNSUPPORTED_BOARD_FORMAT
    assert issue["board_version"] == 20221018
    assert "numbered_net_refs" in issue["detected_dialects"]


def test_load_supported_pcb_accepts_commented_valid_board(tmp_path):
    text = '; leading comment ( ) "\n' + KICAD10_BOARD.read_text(encoding="utf-8").replace(
        "(kicad_pcb",
        '(kicad_pcb ; inline comment ( ) "\n',
        1,
    )
    board = tmp_path / "commented_valid.kicad_pcb"
    board.write_text(text, encoding="utf-8")

    tree, issue = board_format.load_supported_pcb(str(board))

    assert issue is None
    assert tree
