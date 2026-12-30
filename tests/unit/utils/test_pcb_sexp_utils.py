"""Tests for PCB S-expression load/save atomicity and encoding."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess

import pytest
import sexpdata

from kcaa.utils import atomic_io, pcb_sexp_utils
from kcaa.utils.pcb_footprint_utils import get_fp_property, get_fp_reference, iter_footprint_nodes
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

PCB_TEXT = '(kicad_pcb (version 20240108) (generator "kcaa") (layers))\n'


def _tmp_files(directory: Path) -> list[Path]:
    return list(directory.glob("*.tmp"))


def _stage_pcb(tmp_path: Path) -> tuple[Path, list]:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(PCB_TEXT, encoding="utf-8")
    return path, load_pcb(str(path))


def test_save_pcb_backs_up_previous_version(tmp_path: Path) -> None:
    path, data = _stage_pcb(tmp_path)
    original = path.read_bytes()

    bak = save_pcb(str(path), data)

    assert bak == str(path) + ".bak"
    assert Path(bak).read_bytes() == original
    assert path.read_text(encoding="utf-8").startswith("(kicad_pcb")
    assert _tmp_files(tmp_path) == []


def test_serialize_failure_leaves_target_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, data = _stage_pcb(tmp_path)
    original = path.read_bytes()

    def _explode(tree: object) -> str:
        raise ValueError("bad tree")

    monkeypatch.setattr(pcb_sexp_utils, "_serialize", _explode)

    with pytest.raises(ValueError, match="bad tree"):
        save_pcb(str(path), data)

    assert path.read_bytes() == original
    assert not (tmp_path / "board.kicad_pcb.bak").exists()
    assert _tmp_files(tmp_path) == []


def test_write_failure_keeps_target_and_removes_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, data = _stage_pcb(tmp_path)
    original = path.read_bytes()

    def _fail_replace(source: str, target: str) -> None:
        raise OSError("rename refused")

    monkeypatch.setattr(atomic_io.os, "replace", _fail_replace)

    with pytest.raises(OSError, match="rename refused"):
        save_pcb(str(path), data)

    assert path.read_bytes() == original
    assert Path(str(path) + ".bak").read_bytes() == original
    assert _tmp_files(tmp_path) == []


def test_load_pcb_rejects_gbk_with_guidance(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_pcb"
    path.write_bytes("(kicad_pcb 中文)".encode("gbk"))

    with pytest.raises(ValueError) as excinfo:
        load_pcb(str(path))

    message = str(excinfo.value)
    assert "not valid UTF-8" in message
    assert ".bak" in message


# --- Reflow must never rewrite string literals ------------------------------
# The readability pass inserts newlines before top-level element names.  It
# used to run that regex over the whole dump, so a text literal containing
# "(gr_line" / "(net 3)" / "(uuid" gained a line break and the board text
# changed.  The oracle below is the pre-fix implementation, frozen to prove
# that ordinary boards still serialise byte-for-byte identically.

_BOARD_WITH_TEXT = (
    Path(__file__).resolve().parents[1] / "tools" / "fixtures" / "test_board_with_text.kicad_pcb"
)
_TESTS_ROOT = Path(__file__).resolve().parents[2]
_KICAD_PCB_FIXTURES = sorted(_TESTS_ROOT.rglob("*.kicad_pcb"))

# Local copy of the pre-fix element list and algorithm: the oracle must not
# depend on the module under test.
_PRE_FIX_NEWLINE_ELEMENTS = [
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


def _pre_fix_serialize(data: list) -> str:
    text = sexpdata.dumps(data)
    for elname in _PRE_FIX_NEWLINE_ELEMENTS:
        text = re.sub(r"\(\s*" + elname + r"\b", f"\n({elname}", text)
    return text


def test_serialize_keeps_element_names_inside_strings() -> None:
    text = 'see (gr_line (start 0 0)) (net 3) (uuid abc) here\nq"\\'
    node = [sexpdata.Symbol("kicad_pcb"), [sexpdata.Symbol("gr_text"), text]]

    out = pcb_sexp_utils._serialize(node)

    # Exactly one reflow newline (before the top-level gr_text); none may
    # appear inside the quoted string.
    assert out.count("\n") == 1
    assert out.startswith("(kicad_pcb \n(gr_text ")
    assert sexpdata.loads(out)[1][1] == text


def test_save_pcb_round_trips_element_names_in_text(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_pcb"
    text = 'see (gr_line (start 0 0)) (net 3) (uuid abc)\nq"\\'
    data = [sexpdata.Symbol("kicad_pcb"), [sexpdata.Symbol("gr_text"), text]]

    save_pcb(str(path), data)

    assert load_pcb(str(path))[1][1] == text
    # The top-level element still starts its own line.
    assert "\n(gr_text " in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "board",
    _KICAD_PCB_FIXTURES,
    ids=[str(path.relative_to(_TESTS_ROOT)) for path in _KICAD_PCB_FIXTURES],
)
def test_serialize_unchanged_for_real_board(board: Path) -> None:
    data = load_pcb(str(board))
    serialized = pcb_sexp_utils._serialize(data)

    assert serialized == _pre_fix_serialize(data)
    # Reparse-then-serialise is idempotent.
    assert pcb_sexp_utils._serialize(sexpdata.loads(serialized)) == serialized


def test_save_is_idempotent_for_real_board(tmp_path: Path) -> None:
    data = load_pcb(str(_BOARD_WITH_TEXT))
    first = tmp_path / "first.kicad_pcb"
    save_pcb(str(first), data)

    second = tmp_path / "second.kicad_pcb"
    save_pcb(str(second), load_pcb(str(first)))

    assert second.read_bytes() == first.read_bytes()


def test_serialize_handles_escaped_quote_inside_bare_atom() -> None:
    """A quoted-away ``"`` in a bare atom must not open a string.

    sexpdata emits a symbol containing a quote as ``a\\"b`` without
    delimiters.  A split-on-strings reflow would pair that escape with the
    next real delimiter and corrupt the following literal.
    """
    data = [
        sexpdata.Symbol("kicad_pcb"),
        [sexpdata.Symbol("foo"), sexpdata.Symbol('a"b')],
        [sexpdata.Symbol("gr_text"), "keep (net 3) literal"],
    ]

    out = pcb_sexp_utils._serialize(data)

    parsed = sexpdata.loads(out)
    assert parsed[2][1] == "keep (net 3) literal"
    assert out.count("\n") == 1  # only the top-level gr_text reflow


def test_save_pcb_round_trips_escaped_quote_in_bare_atom(tmp_path: Path) -> None:
    data = [
        sexpdata.Symbol("kicad_pcb"),
        [sexpdata.Symbol("foo"), sexpdata.Symbol('a"b')],
        [sexpdata.Symbol("gr_text"), "keep (net 3) literal"],
    ]
    path = tmp_path / "board.kicad_pcb"

    save_pcb(str(path), data)

    assert load_pcb(str(path))[2][1] == "keep (net 3) literal"


_TRICKY_FOOTPRINT_TEXT = (
    'quote " and backslash \\ and (mid 1 2) (net 3) (footprint "fake") '
    "(gr_line (start 0 0) (end 1 1))\n"
    "unicode ü 中文 — long value " + "x" * 400
)


def _tricky_footprint_node() -> list:
    return [
        sexpdata.Symbol("footprint"),
        "parts:tricky",
        [sexpdata.Symbol("version"), 20260206],
        [sexpdata.Symbol("generator"), "pcbnew"],
        [sexpdata.Symbol("layer"), "F.Cu"],
        [sexpdata.Symbol("uuid"), "11111111-1111-1111-1111-111111111111"],
        [sexpdata.Symbol("at"), 10.0, 20.0, 0.0],
        [
            sexpdata.Symbol("property"),
            "Reference",
            "J2",
            [sexpdata.Symbol("at"), 0.0, -3.0, 0.0],
            [sexpdata.Symbol("layer"), "F.SilkS"],
        ],
        [
            sexpdata.Symbol("property"),
            "Description",
            _TRICKY_FOOTPRINT_TEXT,
            [sexpdata.Symbol("at"), 0.0, 3.0, 0.0],
            [sexpdata.Symbol("layer"), "F.Fab"],
        ],
        [
            sexpdata.Symbol("fp_arc"),
            [sexpdata.Symbol("start"), 1.0, 0.0],
            [sexpdata.Symbol("mid"), 0.707107, 0.707107],
            [sexpdata.Symbol("end"), 0.0, 1.0],
            [sexpdata.Symbol("layer"), "F.SilkS"],
            [
                sexpdata.Symbol("stroke"),
                [sexpdata.Symbol("width"), 0.12],
                [sexpdata.Symbol("type"), sexpdata.Symbol("solid")],
            ],
        ],
        [
            sexpdata.Symbol("pad"),
            "1",
            sexpdata.Symbol("smd"),
            sexpdata.Symbol("rect"),
            [sexpdata.Symbol("at"), 0.0, 0.0],
            [sexpdata.Symbol("size"), 0.5, 0.5],
            [sexpdata.Symbol("layers"), "F.Cu", "F.Mask"],
            [sexpdata.Symbol("net"), "/J2_1"],
        ],
    ]


def _assert_kicad_cli_loads_board(board: Path) -> None:
    from kcaa.utils.kicad_cli import find_kicad_cli

    cli = find_kicad_cli()
    if not cli:
        pytest.skip("kicad-cli not available")
    proc = subprocess.run(
        [
            cli,
            "pcb",
            "drc",
            "--output",
            str(board.with_name(f"{board.stem}-drc.rpt")),
            str(board),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert "Failed to load board" not in combined, combined
    assert proc.returncode != 3, combined


def test_serialize_round_trips_local_footprint_tricky_text(tmp_path: Path) -> None:
    board = tmp_path / "tricky.kicad_pcb"
    data = load_pcb(str(_BOARD_WITH_TEXT))
    data.append(_tricky_footprint_node())

    save_pcb(str(board), data)

    raw = board.read_text(encoding="utf-8")
    assert raw.count('\n(footprint "') == 4
    loaded = load_pcb(str(board))
    fps = list(iter_footprint_nodes(loaded))
    assert len(fps) == 4
    props = {
        str(sub[1]): sub[2]
        for sub in fps[-1]
        if isinstance(sub, list) and len(sub) >= 3 and str(sub[0]) == "property"
    }
    assert props["Reference"] == "J2"
    assert props["Description"] == _TRICKY_FOOTPRINT_TEXT
    _assert_kicad_cli_loads_board(board)


def test_load_pcb_upgrades_legacy_module_and_arcs(tmp_path: Path) -> None:
    path = tmp_path / "legacy.kicad_pcb"
    path.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(module "parts:old"\n'
        "\t\t(layer F.Cu)\n"
        "\t\t(at 0 10)\n"
        "\t\t(fp_text reference REF** (at 0 -3) (layer F.SilkS) hide)\n"
        "\t\t(fp_text value Old (at 0 3) (layer F.Fab))\n"
        "\t\t(fp_arc (start 0 0) (end 1 0) (angle 90) (layer F.SilkS) (width 0.12))\n"
        "\t\t(fp_arc (start 5 5) (end 6 5) (angle -90) (layer F.Fab) (width 0.12))\n"
        "\t\t(pad 1 thru_hole circle (at 0 0) (size 1 1) (layers *.Cu *.Mask))\n"
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )

    data = load_pcb(str(path))

    fps = list(iter_footprint_nodes(data))
    assert len(fps) == 1
    fp = fps[0]
    assert str(fp[0]) == "footprint"
    assert fp[1] == "parts:old"
    props = {
        str(sub[1]): sub[2]
        for sub in fp
        if isinstance(sub, list) and len(sub) >= 3 and str(sub[0]) == "property"
    }
    assert props["Reference"] == "REF**"
    assert props["Value"] == "Old"
    arcs = [sub for sub in fp if isinstance(sub, list) and str(sub[0]) == "fp_arc"]
    assert len(arcs) == 2

    def _points(arc: list) -> dict[str, tuple[float, float]]:
        return {
            str(sub[0]): (float(sub[1]), float(sub[2]))
            for sub in arc
            if isinstance(sub, list) and len(sub) >= 3 and str(sub[0]) in ("start", "mid", "end")
        }

    first = _points(arcs[0])
    assert first["start"] == pytest.approx((1.0, 0.0))
    assert first["mid"] == pytest.approx((0.707107, 0.707107), abs=1e-6)
    assert first["end"] == pytest.approx((0.0, 1.0))
    second = _points(arcs[1])
    assert second["start"] == pytest.approx((5.0, 4.0))
    assert second["mid"] == pytest.approx((5.707107, 4.292893), abs=1e-6)
    assert second["end"] == pytest.approx((6.0, 5.0))

    saved = tmp_path / "legacy_saved.kicad_pcb"
    save_pcb(str(saved), data)
    _assert_kicad_cli_loads_board(saved)


def test_load_pcb_rejects_nested_merged_footprints(tmp_path: Path) -> None:
    path = tmp_path / "merged.kicad_pcb"
    path.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(footprint "parts:A"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(property "Reference" "A" (at 0 0) (layer "F.SilkS"))\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))\n'
        '\t\t(footprint "parts:B"\n'
        '\t\t\t(layer "F.Cu")\n'
        "\t\t\t(at 10 10)\n"
        '\t\t\t(property "Reference" "B" (at 0 0) (layer "F.SilkS"))\n'
        '\t\t\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))\n'
        "\t\t)\n"
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="nested"):
        load_pcb(str(path))


def test_load_pcb_ignores_top_level_hash_comment_tokens(tmp_path: Path) -> None:
    path = tmp_path / "commented.kicad_pcb"
    path.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        "\t# X1: edge connector pads; keep out comment tokens\n"
        '\t(footprint "parts:A"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(property "Reference" "A" (at 0 0) (layer "F.SilkS"))\n'
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )

    data = load_pcb(str(path))

    fps = list(iter_footprint_nodes(data))
    assert len(fps) == 1
    assert get_fp_property(fps[0], "Reference") == "A"


def test_load_pcb_upgrades_modern_footprint_and_board_legacy_arcs(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy_arcs.kicad_pcb"
    path.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        "\t(gr_arc (start 0 0) (end 2 0) (angle 90) (layer Edge.Cuts) (width 0.1))\n"
        "\t(footprint parts:UnquotedName\n"
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 5 5)\n"
        '\t\t(property "Reference" "U5" (at 0 0) (layer "F.SilkS"))\n'
        "\t\t(fp_arc (start 0 0) (end 1 0) (angle 180) "
        '(layer "F.SilkS") (width 0.12))\n'
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )

    data = load_pcb(str(path))

    assert str(data[2][0]) == "gr_arc"
    gr_arc = {
        str(sub[0]): (float(sub[1]), float(sub[2]))
        for sub in data[2]
        if isinstance(sub, list) and str(sub[0]) in ("start", "mid", "end")
    }
    assert gr_arc["start"] == pytest.approx((2.0, 0.0))
    assert gr_arc["mid"] == pytest.approx((1.414214, 1.414214), abs=1e-6)
    assert gr_arc["end"] == pytest.approx((0.0, 2.0))

    fp = data[3]
    assert str(fp[0]) == "footprint"
    assert fp[1] == "parts:UnquotedName"
    fp_arc = next(sub for sub in fp if isinstance(sub, list) and str(sub[0]) == "fp_arc")
    heads = {str(sub[0]) for sub in fp_arc if isinstance(sub, list)}
    assert {"start", "mid", "end"} <= heads
    assert "angle" not in heads

    saved = tmp_path / "legacy_arcs_saved.kicad_pcb"
    save_pcb(str(saved), data)
    _assert_kicad_cli_loads_board(saved)


def test_load_pcb_upgrades_kicad67_fp_text_footprint(tmp_path: Path) -> None:
    path = tmp_path / "kicad67.kicad_pcb"
    path.write_text(
        "(kicad_pcb\n"
        "\t(version 20221018)\n"
        '\t(generator "pcbnew")\n'
        '\t(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (25 "Edge.Cuts" user))\n'
        "\t(gr_rect (start 0 0) (end 40 40) (stroke (width 0.1) (type solid)) "
        '(fill no) (layer "Edge.Cuts"))\n'
        '\t(footprint "Test:R7"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(tstamp 11111111-1111-1111-1111-111111111111)\n"
        "\t\t(at 10 20)\n"
        '\t\t(fp_text reference "R7" (at 0 -1.5) (layer "F.SilkS")\n'
        "\t\t\t(effects (font (size 1 1)) (justify left) hide) "
        "(tstamp 22222222-2222-2222-2222-222222222222))\n"
        '\t\t(fp_text value "10k" (at 0 1.5) (layer "F.Fab")\n'
        "\t\t\t(effects (font (size 1.25 1.25) (thickness 0.2))))\n"
        '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) '
        '(layers "F.Cu" "F.Paste" "F.Mask"))\n'
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )

    data = load_pcb(str(path))

    fps = list(iter_footprint_nodes(data))
    assert len(fps) == 1
    fp = fps[0]
    assert get_fp_reference(fp) == "R7"
    assert get_fp_property(fp, "Reference") == "R7"
    assert get_fp_property(fp, "Value") == "10k"
    assert not any(isinstance(sub, list) and str(sub[0]) == "fp_text" for sub in fp), (
        "fp_text reference/value should be normalized to properties"
    )
    properties = [
        sub for sub in fp if isinstance(sub, list) and len(sub) >= 3 and str(sub[0]) == "property"
    ]
    assert [str(sub[1]) for sub in properties] == ["Reference", "Value"]

    ref_prop, val_prop = properties
    assert any(
        isinstance(sub, list) and len(sub) >= 2 and str(sub[0]) == "hide" and str(sub[1]) == "yes"
        for sub in ref_prop
    )
    ref_effects = next(
        sub for sub in ref_prop if isinstance(sub, list) and str(sub[0]) == "effects"
    )
    assert not any(isinstance(eff, sexpdata.Symbol) and str(eff) == "hide" for eff in ref_effects)
    assert any(isinstance(eff, list) and str(eff[0]) == "justify" for eff in ref_effects)
    assert any(isinstance(sub, list) and str(sub[0]) == "tstamp" for sub in ref_prop)
    val_effects = next(
        sub for sub in val_prop if isinstance(sub, list) and str(sub[0]) == "effects"
    )
    font = next(eff for eff in val_effects if isinstance(eff, list) and str(eff[0]) == "font")
    assert any(isinstance(f, list) and str(f[0]) == "size" and f[1] == 1.25 for f in font)
    assert not any(isinstance(sub, list) and str(sub[0]) == "hide" for sub in val_prop)

    saved = tmp_path / "kicad67_saved.kicad_pcb"
    save_pcb(str(saved), data)
    _assert_kicad_cli_loads_board(saved)


def test_load_pcb_prefers_existing_property_over_fp_text(tmp_path: Path) -> None:
    path = tmp_path / "mixed_props.kicad_pcb"
    path.write_text(
        "(kicad_pcb\n"
        "\t(version 20221018)\n"
        '\t(generator "pcbnew")\n'
        '\t(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (25 "Edge.Cuts" user))\n'
        "\t(gr_rect (start 0 0) (end 40 40) (stroke (width 0.1) (type solid)) "
        '(fill no) (layer "Edge.Cuts"))\n'
        '\t(footprint "Test:R9"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(property "Reference" "KEEP" (at 0 0) (layer "F.SilkS"))\n'
        '\t\t(property "Value" "KEEPVAL" (at 0 0) (layer "F.Fab"))\n'
        '\t\t(fp_text reference "LEGACY" (at 0 -2) (layer "F.SilkS"))\n'
        '\t\t(fp_text value "LEGVAL" (at 0 2) (layer "F.Fab"))\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) '
        '(layers "F.Cu" "F.Paste" "F.Mask"))\n'
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )

    data = load_pcb(str(path))
    fp = next(iter_footprint_nodes(data))
    assert get_fp_reference(fp) == "KEEP"
    assert get_fp_property(fp, "Value") == "KEEPVAL"
    props = [
        str(sub[1])
        for sub in fp
        if isinstance(sub, list) and len(sub) >= 3 and str(sub[0]) == "property"
    ]
    assert props.count("Reference") == 1
    assert props.count("Value") == 1

    saved = tmp_path / "mixed_props_saved.kicad_pcb"
    save_pcb(str(saved), data)
    _assert_kicad_cli_loads_board(saved)


def test_load_pcb_rejects_non_pcb_root(tmp_path: Path) -> None:
    path = tmp_path / "not_a_pcb.kicad_pcb"
    path.write_text("(foo bar)\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Not a KiCad PCB file"):
        load_pcb(str(path))
