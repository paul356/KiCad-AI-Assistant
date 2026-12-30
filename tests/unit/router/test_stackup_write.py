"""Tests for ``kcaa/router/stackup_write.py`` — format-preserving stackup edits."""

from pathlib import Path

import pytest

from kcaa.router.length import parse_stackup, read_stackup
from kcaa.router.stackup_write import _parse_document, set_stackup_layer
from kcaa.utils.pcb_footprint_utils import get_fp_property, iter_footprint_nodes
from kcaa.utils.pcb_sexp_utils import load_pcb
from tests.unit.router.test_length import _STACKUP, _write_board

_PAD = ("A", "1", 0.0, 0.0, "N1", "F.Cu")
_DIELECTRIC = "dielectric 1"


def _board(tmp_path, *, stackup=_STACKUP, name="board"):
    return _write_board(tmp_path, [_PAD], name=name, stackup=stackup)


def _read_bytes(path: str) -> bytes:
    return Path(path).read_bytes()


def test_edits_only_the_target_sub_values_and_keeps_every_other_byte(tmp_path):
    path = _board(tmp_path)
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=1.2, epsilon_r=6.0)

    assert "error" not in result
    after = _read_bytes(path)
    expected = before.replace(b"(thickness 1.53)", b"(thickness 1.2)").replace(
        b"(epsilon_r 4.2)", b"(epsilon_r 6)"
    )
    assert after == expected
    assert after != before
    assert result["changed"] is True
    assert Path(result["backup_path"]).read_bytes() == before
    assert result["backup_path"] == path + ".bak"


def test_success_reports_written_values_and_derived_board_thickness(tmp_path):
    path = _board(tmp_path)

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=1.0, epsilon_r=4.7)

    assert "error" not in result
    assert result["pcb_path"] == path
    assert result["layer_name"] == _DIELECTRIC
    assert result["changed"] is True
    assert result["thickness_mm"] == pytest.approx(1.0)
    assert result["epsilon_r"] == pytest.approx(4.7)
    assert result["board_thickness_mm"] == pytest.approx(0.035 + 1.0 + 0.035)
    assert result["thickness_source"] == "stackup"

    reported = read_stackup(path)
    assert reported["thickness_mm"] == pytest.approx(1.07)
    assert reported["thickness_source"] == "stackup"
    layer = next(item for item in reported["layers"] if item["name"] == _DIELECTRIC)
    assert layer["thickness_mm"] == pytest.approx(1.0)
    assert layer["epsilon_r"] == pytest.approx(4.7)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"thickness_mm": 0}, "thickness_mm"),
        ({"thickness_mm": -0.1}, "thickness_mm"),
        ({"thickness_mm": float("nan")}, "thickness_mm"),
        ({"thickness_mm": float("inf")}, "thickness_mm"),
        ({"epsilon_r": 0.99}, "epsilon_r"),
        ({"epsilon_r": 0}, "epsilon_r"),
        ({"epsilon_r": float("nan")}, "epsilon_r"),
        ({}, "at least one"),
    ],
)
def test_invalid_values_leave_the_file_byte_identical(tmp_path, kwargs, message):
    path = _board(tmp_path)
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, **kwargs)

    assert "error" in result
    assert message in result["error"]
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()


def test_unknown_layer_is_refused_without_creating_a_record(tmp_path):
    path = _board(tmp_path)
    before = _read_bytes(path)

    result = set_stackup_layer(path, "dielectric 9", thickness_mm=1.0)

    assert "error" in result
    assert "dielectric 9" in result["error"]
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()
    names = [record.name for record in parse_stackup(path).layers]
    assert names.count(_DIELECTRIC) == 1
    assert "dielectric 9" not in names


def test_board_without_a_stackup_is_refused_and_no_block_is_fabricated(tmp_path):
    path = _board(tmp_path, stackup=None, name="no_stackup")
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=1.0)

    assert "error" in result
    assert "stackup" in result["error"].lower()
    assert "KiCad" in result["error"]
    assert _read_bytes(path) == before
    assert b"(stackup" not in before
    assert not Path(path + ".bak").exists()


def test_missing_epsilon_r_is_inserted_inside_the_record_only(tmp_path):
    stackup = (
        '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53))\n'
        '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    )
    path = _board(tmp_path, stackup=stackup, name="no_er")
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, epsilon_r=4.7)

    assert "error" not in result
    after = _read_bytes(path)
    old_record = b'(layer "dielectric 1" (type "core") (thickness 1.53))'
    new_record = b'(layer "dielectric 1" (type "core") (thickness 1.53) (epsilon_r 4.7))'
    assert after == before.replace(old_record, new_record)
    assert read_stackup(path)["layers"][1]["epsilon_r"] == pytest.approx(4.7)


def test_missing_thickness_is_inserted_inside_the_record_only(tmp_path):
    stackup = (
        '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '\t\t\t(layer "dielectric 1" (type "core") (epsilon_r 4.2))\n'
        '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    )
    path = _board(tmp_path, stackup=stackup, name="no_thickness")
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=0.8)

    assert "error" not in result
    after = _read_bytes(path)
    old_record = b'(layer "dielectric 1" (type "core") (epsilon_r 4.2))'
    new_record = b'(layer "dielectric 1" (type "core") (epsilon_r 4.2) (thickness 0.8))'
    assert after == before.replace(old_record, new_record)
    assert read_stackup(path)["thickness_mm"] == pytest.approx(0.87)


def test_crlf_line_endings_are_preserved(tmp_path):
    path = _board(tmp_path, name="crlf")
    unix = Path(path).read_text(encoding="utf-8")
    Path(path).write_bytes(unix.replace("\n", "\r\n").encode("utf-8"))
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, epsilon_r=5.0)

    assert "error" not in result
    after = _read_bytes(path)
    assert b"\r\n" in after
    assert after.replace(b"\r\n", b"").count(b"\n") == 0
    expected = before.replace(b"(epsilon_r 4.2)", b"(epsilon_r 5)")
    assert after == expected


def test_only_the_named_dielectric_record_changes(tmp_path):
    stackup = (
        '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '\t\t\t(layer "dielectric 1" (type "prepreg") (thickness 0.4) (epsilon_r 4.3))\n'
        '\t\t\t(layer "In1.Cu" (type "copper") (thickness 0.035))\n'
        '\t\t\t(layer "dielectric 2" (type "core") (thickness 0.5) (epsilon_r 4.6))\n'
        '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    )
    path = _board(tmp_path, stackup=stackup, name="two_dielectrics")
    before = _read_bytes(path)

    result = set_stackup_layer(path, "dielectric 2", thickness_mm=0.5, epsilon_r=4.9)

    assert "error" not in result
    after = _read_bytes(path)
    assert after == before.replace(b"(epsilon_r 4.6)", b"(epsilon_r 4.9)")
    assert read_stackup(path)["layers"][1]["epsilon_r"] == pytest.approx(4.3)


def _nest_footprint_inside_existing(path):
    """Make a balanced tree where the second footprint is nested in the first."""
    text = Path(path).read_text(encoding="utf-8")
    tail = "\t)\n)\n"
    assert text.endswith(tail)
    nested = (
        '\t\t(footprint "Test:NESTED"\n'
        '\t\t\t(layer "F.Cu")\n'
        "\t\t\t(at 20 20)\n"
        '\t\t\t(pad "1" smd rect (at 20 20) (size 0.5 0.5) (layers "F.Cu"))\n'
        "\t\t)\n"
    )
    Path(path).write_text(text[: -len(tail)] + nested + tail, encoding="utf-8")
    return path


def test_nested_footprint_board_is_rejected_before_edit(tmp_path):
    path = _nest_footprint_inside_existing(_board(tmp_path, name="nested"))
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=1.2)

    assert "error" in result
    assert "nested" in result["error"]
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()


def test_legacy_module_board_is_accepted_and_preserved(tmp_path):
    path = _board(tmp_path, name="legacy_module")
    text = Path(path).read_text(encoding="utf-8")
    legacy = text.replace('\t(footprint "Test:PAD"\n', '\t(module "Test:PAD"\n', 1)
    assert legacy != text
    Path(path).write_text(legacy, encoding="utf-8")
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=1.2)

    assert "error" not in result, result
    after = _read_bytes(path)
    assert after == before.replace(b"(thickness 1.53)", b"(thickness 1.2)")
    assert b'(module "Test:PAD"' in after
    fps = list(iter_footprint_nodes(load_pcb(path)))
    assert len(fps) == 1
    assert get_fp_property(fps[0], "Reference") == "A"


def test_malformed_bracket_atom_returns_a_structured_error(tmp_path):
    path = _board(tmp_path, name="bracket")
    text = Path(path).read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    Path(path).write_text(text[:-1] + "\t(a ])\n)\n", encoding="utf-8")
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=1.0)

    assert "error" in result
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()


def test_oversized_integer_returns_a_structured_error(tmp_path):
    path = _board(tmp_path, name="huge")
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=10**400)

    assert "error" in result
    assert "finite" in result["error"]
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()


def test_epsilon_r_on_copper_is_refused(tmp_path):
    path = _board(tmp_path, name="er_on_copper")
    before = _read_bytes(path)

    result = set_stackup_layer(path, "F.Cu", epsilon_r=6.0)

    assert "error" in result
    assert "dielectric" in result["error"]
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()


def test_thickness_on_copper_is_still_allowed(tmp_path):
    path = _board(tmp_path, name="thickness_on_copper")

    result = set_stackup_layer(path, "F.Cu", thickness_mm=0.07)

    assert "error" not in result
    assert result["changed"] is True
    layer = next(item for item in read_stackup(path)["layers"] if item["name"] == "F.Cu")
    assert layer["thickness_mm"] == pytest.approx(0.07)


def test_duplicate_layer_names_are_refused_as_ambiguous(tmp_path):
    stackup = (
        '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '\t\t\t(layer "dielectric 1" (type "prepreg") (thickness 0.4) (epsilon_r 4.3))\n'
        '\t\t\t(layer "dielectric 1" (type "core") (thickness 0.5) (epsilon_r 4.6))\n'
        '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    )
    path = _board(tmp_path, stackup=stackup, name="duplicate")
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=0.3)

    assert "error" in result
    assert "ambiguous" in result["error"]
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()


def test_quoted_parens_and_escaped_quotes_are_preserved(tmp_path):
    stackup = (
        '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) '
        '(material "FR4 ) \\"high\\" (Tg)") (epsilon_r 4.2))\n'
        '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    )
    path = _board(tmp_path, stackup=stackup, name="quoted")
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=1.2, epsilon_r=6.0)

    assert "error" not in result
    after = _read_bytes(path)
    expected = before.replace(b"(thickness 1.53)", b"(thickness 1.2)").replace(
        b"(epsilon_r 4.2)", b"(epsilon_r 6)"
    )
    assert after == expected
    assert b'(material "FR4 ) \\"high\\" (Tg)")' in after


def test_leading_bom_is_preserved(tmp_path):
    path = _board(tmp_path, name="bom")
    raw = _read_bytes(path)
    Path(path).write_bytes(b"\xef\xbb\xbf" + raw)

    result = set_stackup_layer(path, _DIELECTRIC, epsilon_r=5.0)

    assert "error" not in result
    after = _read_bytes(path)
    assert after.startswith(b"\xef\xbb\xbf")
    assert after == b"\xef\xbb\xbf" + raw.replace(b"(epsilon_r 4.2)", b"(epsilon_r 5)")


def test_substring_layer_names_select_the_exact_record(tmp_path):
    stackup = (
        '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '\t\t\t(layer "dielectric 1" (type "prepreg") (thickness 0.4) (epsilon_r 4.3))\n'
        '\t\t\t(layer "dielectric 10" (type "core") (thickness 0.5) (epsilon_r 4.6))\n'
        '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    )
    path = _board(tmp_path, stackup=stackup, name="substring")
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=0.3)

    assert "error" not in result
    after = _read_bytes(path)
    expected = before.replace(
        b'(layer "dielectric 1" (type "prepreg") (thickness 0.4)',
        b'(layer "dielectric 1" (type "prepreg") (thickness 0.3)',
    )
    assert after == expected
    records = {item["name"]: item for item in read_stackup(path)["layers"]}
    assert records["dielectric 1"]["thickness_mm"] == pytest.approx(0.3)
    assert records["dielectric 10"]["thickness_mm"] == pytest.approx(0.5)


def test_noop_edit_skips_the_write_and_backup_rotation(tmp_path):
    path = _board(tmp_path, name="noop")
    Path(path + ".bak").write_bytes(b"sentinel")
    before = _read_bytes(path)

    result = set_stackup_layer(path, _DIELECTRIC, epsilon_r=4.2)

    assert "error" not in result
    assert result["changed"] is False
    assert result["backup_path"] is None
    assert _read_bytes(path) == before
    assert Path(path + ".bak").read_bytes() == b"sentinel"


# ---------------------------------------------------------------------------
# Parser contract: exact error text/offsets and bare-atom whitespace policy
# ---------------------------------------------------------------------------


def test_parse_document_reports_unterminated_string_offset():
    with pytest.raises(ValueError) as excinfo:
        _parse_document('(a "b)')

    assert str(excinfo.value) == "unterminated string at offset 3"


@pytest.mark.parametrize("bad", ["]", "["])
def test_parse_document_reports_unexpected_character_offset(bad):
    with pytest.raises(ValueError) as excinfo:
        _parse_document(f"(a {bad})")

    assert str(excinfo.value) == f"unexpected character {bad!r} at offset 3"


def test_parse_document_rejects_trailing_content():
    with pytest.raises(ValueError) as excinfo:
        _parse_document("(a) junk")

    assert str(excinfo.value) == "trailing content after the top-level list"


def test_set_stackup_layer_surfaces_the_parser_error_text(tmp_path):
    path = _board(tmp_path, name="trailing_content")
    Path(path).write_bytes(_read_bytes(path) + b" (extra)\n")

    result = set_stackup_layer(path, _DIELECTRIC, thickness_mm=1.0)

    assert result["error"] == "Cannot parse PCB text: trailing content after the top-level list"
    assert not Path(path + ".bak").exists()


def test_unicode_space_separates_stackup_bare_atoms():
    """stackup scans bare atoms with Unicode whitespace, unlike the symbol path."""
    root = _parse_document("(a\u00a0b c)")

    assert [item.text for item in root.items] == ["a", "b", "c"]
