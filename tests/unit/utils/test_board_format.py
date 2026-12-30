"""Raw-text and parsed-tree board format policy tests.

Covers the semicolon comment syntax ``sexpdata`` accepts and the parsed-tree
fallback that keeps unsupported boards out of tool code even if the raw
scanner ever misses an edge case.
"""

from __future__ import annotations

from pathlib import Path

import sexpdata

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


# ---------------------------------------------------------------------------
# Footprint-local legacy tstamp tokens vs board/object-level dialect markers
# ---------------------------------------------------------------------------


def _board_text(body: str, *, version: int = 20260206) -> str:
    return f'(kicad_pcb\n  (version {version})\n  (generator "pcbnew")\n  {body}\n)\n'


def _both_issues(text: str):
    tree = sexpdata.loads(text)
    return board_format.detect_board_format_text(text), board_format.detect_board_format(tree)


def _assert_both_valid(text: str) -> None:
    text_issue, tree_issue = _both_issues(text)
    assert text_issue is None
    assert tree_issue is None


def _assert_both_dialects(text: str, dialects: set[str], *, version: int = 20260206) -> None:
    text_issue, tree_issue = _both_issues(text)
    assert text_issue is not None
    assert tree_issue is not None
    assert text_issue["reason"] == board_format.UNSUPPORTED_BOARD_FORMAT
    assert tree_issue["reason"] == board_format.UNSUPPORTED_BOARD_FORMAT
    assert text_issue["board_version"] == version
    assert tree_issue["board_version"] == version
    assert set(text_issue["detected_dialects"]) == dialects
    assert set(tree_issue["detected_dialects"]) == dialects
    assert text_issue["format_dialect"] == tree_issue["format_dialect"]


def test_footprint_local_tstamp_tokens_accepted_by_both_detectors():
    text = _board_text(
        '(footprint "MountingHole:MountingHole_3.1mm"\n'
        "    (tstamp 11111111-1111-4111-8111-111111111111)\n"
        '    (property "Reference" "H1"\n'
        "      (at 0 0 0)\n"
        "      (tstamp 22222222-2222-4222-8222-222222222222)\n"
        "    )\n"
        "    (fp_line\n"
        "      (start -1 -1) (end 1 -1)\n"
        "      (tstamp 33333333-3333-4333-8333-333333333333)\n"
        "    )\n"
        '    (pad "1" thru_hole circle\n'
        "      (at 0 0)\n"
        '      (net "GND")\n'
        "      (tstamp 44444444-4444-4444-8444-444444444444)\n"
        "    )\n"
        '    (zone (net "GND") (tstamp 55555555-5555-4555-8555-555555555555))\n'
        "  )"
    )
    _assert_both_valid(text)


def test_nested_footprint_tstamp_variants_ignored_by_both_detectors():
    text = _board_text(
        '(footprint "Test:Parent"\n'
        "    (tstamp 11111111-1111-4111-8111-111111111111)\n"
        '    (footprint "Test:Child"\n'
        "      (tstamp 22222222-2222-4222-8222-222222222222)\n"
        '      (fp_text reference "H2" (at 0 0) (tstamp 33333333-3333-4333-8333-333333333333))\n'
        "    )\n"
        '    (descr "string with fake (tstamp 44444444-4444-4444-8444-444444444444)")\n'
        "  )"
    )
    _assert_both_valid(text)


def test_outside_footprint_object_tstamp_rejected_by_both_detectors():
    text = _board_text('(segment (start 0 0) (end 1 1) (net "GND") (tstamp deadbeef))')
    _assert_both_dialects(text, {"tstamp_id"})


def test_outside_footprint_zone_tstamp_rejected_by_both_detectors():
    text = _board_text('(zone (net "GND") (layer "F.Cu") (tstamp deadbeef))')
    _assert_both_dialects(text, {"zone_tstamp_id"})


def test_mixed_zone_tstamp_and_footprint_local_tstamp_still_rejected():
    text = _board_text(
        '(footprint "Test:MountingHole" (tstamp local-fp))\n'
        '  (zone (net "GND") (layer "F.Cu") (tstamp zone-id))'
    )
    _assert_both_dialects(text, {"zone_tstamp_id"})


def test_mixed_object_tstamp_and_footprint_local_tstamp_rejected():
    text = _board_text(
        '(footprint "Test:MountingHole" (tstamp local-fp))\n'
        "  (gr_line (start 0 0) (end 1 1) (tstamp line-id))"
    )
    _assert_both_dialects(text, {"tstamp_id"})


def test_old_version_with_footprint_local_tstamp_still_pre_kicad10():
    text = _board_text(
        '(footprint "Test:MountingHole" (tstamp local-fp))',
        version=20221018,
    )
    _assert_both_dialects(text, {"pre_kicad10_version"}, version=20221018)


def test_numbered_nets_rejected_even_inside_footprint():
    text = _board_text(
        '(net 1 "GND")\n'
        '  (footprint "Test:R"\n'
        "    (tstamp local-fp)\n"
        '    (pad "1" smd rect (at 0 0) (net 1 "GND"))\n'
        "  )"
    )
    _assert_both_dialects(text, {"numbered_net_refs"})


def test_load_supported_pcb_fallback_catches_outside_tstamp(monkeypatch, tmp_path):
    board = tmp_path / "object_tstamp.kicad_pcb"
    board.write_text(
        _board_text('(segment (start 0 0) (end 1 1) (net "GND") (tstamp deadbeef))'),
        encoding="utf-8",
    )
    monkeypatch.setattr(board_format, "detect_board_format_text", lambda text: None)

    tree, issue = board_format.load_supported_pcb(str(board))

    assert tree == []
    assert issue is not None
    assert issue["reason"] == board_format.UNSUPPORTED_BOARD_FORMAT
    assert issue["board_version"] == 20260206
    assert issue["detected_dialects"] == ["tstamp_id"]


def test_raw_scanner_malformed_text_remains_parser_error_path():
    assert board_format.detect_board_format_text("(kicad_pcb (version 20260206)") is None
    assert board_format.detect_board_format_text('(kicad_pcb "unterminated') is None
