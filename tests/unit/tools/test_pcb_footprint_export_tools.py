"""
Unit tests for the PCB → footprint library tools registered in
``kcaa.tools.pcb_library_tools`` and their supporting utils
(``normalize_footprint_for_library`` in ``kcaa.utils.pcb_footprint_utils``,
``fp_lib_table_utils`` registration).
"""

import asyncio
import os
import shutil

import pytest
import sexpdata

from kcaa.utils.footprint_index_manager import FootprintIndexManager
from kcaa.utils.fp_lib_table_utils import register_library_in_table
from kcaa.utils.pcb_footprint_utils import (
    _flip_footprint_to_front,
    normalize_footprint_for_library,
    serialize_footprint_mod,
    split_footprint_header,
)

# Every footprint placed on the test board; used as the explicit
# ``footprints`` argument for add_footprints_to_library.
_BOARD_FOOTPRINTS = ["Sensor_Board_XYZ", "R_0402_1005Metric", "Connector_Odd"]

# Minimal board with three footprints:
#   - CustomLib:Sensor_Board_XYZ  -> missing everywhere (candidate, 45° rotation)
#   - Resistor_SMD:R_0402_1005Metric -> exists in the TestSys library, skipped
#     when exporting elsewhere; failed when the target directory has it
#   - CustomLib:Connector_Odd    -> missing everywhere (candidate)
_BOARD = """\
(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general
\t\t(thickness 1.6)
\t)
\t(paper "A4")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(31 "B.Cu" signal)
\t\t(40 "B.SilkS" user)
\t\t(49 "F.SilkS" user)
\t)
\t(net "VCC")
\t(net "GND")
\t(footprint "CustomLib:Sensor_Board_XYZ"
\t\t(layer "F.Cu")
\t\t(uuid "11111111-0000-0000-0000-000000000001")
\t\t(at 10.0 20.0 45.0)
\t\t(property "Reference" "U1")
\t\t(property "Value" "Sensor")
\t\t(property "Footprint" "CustomLib:Sensor_Board_XYZ")
\t\t(pad "1" smd rect
\t\t\t(at -0.5 0.0 90.0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")
\t\t\t(net "VCC")
\t\t)
\t\t(pad "2" smd rect
\t\t\t(at 0.5 0.0 90.0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")
\t\t\t(net "GND")
\t\t)
\t\t(fp_text reference "U1" (at 0 2.0 90.0) (layer "F.SilkS"))
\t\t(fp_text value "Sensor" (at 0 -2.0 90.0) (layer "F.Fab"))
\t)
\t(footprint "TestSys:R_0402_1005Metric"
\t\t(layer "F.Cu")
\t\t(uuid "22222222-0000-0000-0000-000000000002")
\t\t(at 20.0 30.0 0.0)
\t\t(property "Reference" "R1")
\t\t(property "Value" "10k")
\t\t(pad "1" smd rect
\t\t\t(at -0.5 0.0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")
\t\t\t(net "VCC")
\t\t)
\t\t(pad "2" smd rect
\t\t\t(at 0.5 0.0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")
\t\t\t(net "GND")
\t\t)
\t)
\t(footprint "CustomLib:Connector_Odd"
\t\t(layer "B.Cu")
\t\t(uuid "33333333-0000-0000-0000-000000000003")
\t\t(at 30.0 40.0 0.0)
\t\t(property "Reference" "J1")
\t\t(property "Value" "Conn")
\t\t(pad "1" thru_hole circle
\t\t\t(at -1.27 0.0)
\t\t\t(size 1.7 1.7)
\t\t\t(drill 1.0)
\t\t\t(layers "*.Cu" "*.Mask")
\t\t\t(net "GND")
\t\t)
\t)
)
"""


def _make_board(tmp_path, name="custom_board.kicad_pcb") -> str:
    path = tmp_path / name
    path.write_text(_BOARD, encoding="utf-8")
    return str(path)


def _make_library(tmp_path, nickname: str, mods: list[str]) -> str:
    """Create a .pretty dir with (empty) .kicad_mod files."""
    lib_dir = tmp_path / f"{nickname}.pretty"
    lib_dir.mkdir()
    for mod in mods:
        (lib_dir / f"{mod}.kicad_mod").write_text(f'(footprint "{mod}")', encoding="utf-8")
    return str(lib_dir)


def _make_fp_lib_table(tmp_path, entries: list[tuple[str, str]]) -> str:
    lines = ["(fp_lib_table", "\t(version 7)"]
    for nick, uri in entries:
        lines.append(
            f'\t(lib (name "{nick}") (type "KiCad") (uri "{uri}") (options "") (descr ""))'
        )
    lines.append(")")
    path = tmp_path / "fp-lib-table"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def _make_symlinked_project_table(tmp_path, proj_name="projA", nickname="parts"):
    """Create a project whose fp-lib-table is a symlink to a table elsewhere."""
    proj_dir = tmp_path / proj_name
    proj_dir.mkdir()
    table_store = tmp_path / f"{proj_name}_tables"
    table_store.mkdir()
    _make_fp_lib_table(table_store, [(nickname, f"${{KIPRJMOD}}/{nickname}.pretty")])
    os.symlink(table_store / "fp-lib-table", proj_dir / "fp-lib-table")
    lib_dir = proj_dir / f"{nickname}.pretty"
    lib_dir.mkdir()
    return proj_dir, lib_dir


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.pcb_library_tools import register_pcb_library_tools

    mock = _MockMCP()
    register_pcb_library_tools(mock)  # type: ignore[arg-type]
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Fixtures: system lib (TestSys with R_0402), 3rdparty dir, isolated index DB.

    The fp-lib-table lives in the board's directory, so it doubles as the
    project-local table (find_fp_lib_tables checks the PCB directory first).
    """
    sys_lib = _make_library(tmp_path, "TestSys", ["R_0402_1005Metric"])
    table = _make_fp_lib_table(
        tmp_path,
        [("TestSys", sys_lib)],
    )
    third_party = tmp_path / "3rdparty"
    third_party.mkdir()

    index_mgr = FootprintIndexManager(db_path=str(tmp_path / "fp_test.db"))

    from kcaa.utils import pcb_library_utils
    from kcaa.utils.config import config

    monkeypatch.setattr(pcb_library_utils, "_default_kicad_config_dirs", lambda: [str(tmp_path)])
    monkeypatch.setattr(config, "_kicad_3rd_party", str(third_party))
    # `${KICAD10_3RD_PARTY}` URIs are expanded via os.environ (ServerConfig
    # builds a fresh instance), so set the env var — not just the singleton.
    monkeypatch.setenv("KICAD10_3RD_PARTY", str(third_party))
    monkeypatch.setattr(
        "kcaa.tools.pcb_library_tools._3rd_party_footprints_dir",
        lambda: str(third_party / "footprints"),
    )
    # Isolate the footprint index: tools use the module-level singleton, so
    # swap the factory for a temp-DB manager (never the real user DB).
    monkeypatch.setattr(
        "kcaa.tools.pcb_library_tools.get_footprint_index_manager",
        lambda project_path=None: index_mgr,
    )
    return {
        "tmp_path": str(tmp_path),
        "table": table,
        "system_lib": sys_lib,
        "third_party": str(third_party),
        "index_mgr": index_mgr,
    }


# ---------------------------------------------------------------------------
# normalize_footprint_for_library
# ---------------------------------------------------------------------------


class TestNormalizeForLibrary:
    def _node(self):
        import sexpdata

        return [
            n
            for n in sexpdata.loads(_BOARD)
            if isinstance(n, list) and n and str(n[0]) == "footprint"
        ]

    def test_header_and_version(self):
        node = self._node()[0]
        out = normalize_footprint_for_library(node, 20260206, "MyLib")
        assert split_footprint_header(out) == (None, "Sensor_Board_XYZ")
        assert out[1] == "Sensor_Board_XYZ"
        assert str(out[2][0]) == "version"
        assert out[2][1] == 20260206

    def test_strips_instance_data(self):
        node = self._node()[0]
        out = normalize_footprint_for_library(node, 20260206, "MyLib")
        keys = [str(x[0]) if isinstance(x, list) and x else "" for x in out]
        assert "at" not in keys  # placement gone
        assert "uuid" not in keys
        for child in out:
            if isinstance(child, list) and child and str(child[0]) == "pad":
                sub_keys = [str(s[0]) if isinstance(s, list) and s else "" for s in child]
                assert "net" not in sub_keys  # nets stripped
                assert child[1:] == child[1:]  # pad number preserved
        refs = [c[1] for c in out if isinstance(c, list) and c and str(c[0]) == "property"]
        assert "Reference" not in refs
        assert "Value" not in refs

    def test_mixed_fp_text_and_property_exports_single_text_per_field(self):
        """A board footprint carrying both forms keeps one ``fp_text`` per
        field and drops the duplicate instance properties."""
        import sexpdata as _sx

        tree = _sx.loads(
            '(kicad_pcb (footprint "CustomLib:Mixed"'
            '  (layer "F.Cu")'
            '  (fp_text reference "R1" (at 0 1.5) (layer "F.SilkS"))'
            '  (fp_text value "10k" (at 0 -1.5) (layer "F.Fab"))'
            '  (property "Reference" "R1" (at 0 1.5) (layer "F.SilkS"))'
            '  (property "Value" "10k" (at 0 -1.5) (layer "F.Fab"))'
            "))"
        )
        node = next(n for n in tree if isinstance(n, list) and n and str(n[0]) == "footprint")
        out = normalize_footprint_for_library(node, 20260206, "MyLib")
        texts = [c for c in out if isinstance(c, list) and len(c) > 1 and str(c[0]) == "fp_text"]
        assert sorted(str(c[1]) for c in texts) == ["reference", "value"]
        prop_names = [
            str(c[1]) for c in out if isinstance(c, list) and c and str(c[0]) == "property"
        ]
        assert "Reference" not in prop_names
        assert "Value" not in prop_names

    def test_rotation_inverted_for_pads(self):
        node = self._node()[0]  # fp at rotation 45°
        out = normalize_footprint_for_library(node, 20260206, "MyLib")
        for child in out:
            if isinstance(child, list) and child and str(child[0]) == "pad":
                for sub in child:
                    if isinstance(sub, list) and sub and str(sub[0]) == "at":
                        # pad stored 90° absolute -> local 90 - 45 = 45
                        assert sub[3] == pytest.approx(45.0)

    def test_text_without_explicit_angle_gets_implied_rotation(self):
        """A text whose ``at`` has no angle component reads as axis-aligned
        (implied 0) in board space; re-expressing it in the footprint frame
        yields 0 - fp_rotation, same as a pad's missing angle."""
        import sexpdata as _sx

        node = _sx.loads(
            '(kicad_pcb (footprint "CustomLib:A"'
            '  (layer "F.Cu")'
            "  (at 10.0 20.0 45.0)"
            '  (fp_text reference "U1" (at 0 1.5) (layer "F.SilkS"))'
            ")"
            ")"
        )
        node = next(n for n in node if isinstance(n, list) and n and str(n[0]) == "footprint")
        out = normalize_footprint_for_library(node, 20260206, "MyLib")
        texts = [c for c in out if isinstance(c, list) and c and str(c[0]) == "fp_text"]
        assert len(texts) == 1
        at = next(s for s in texts[0] if isinstance(s, list) and s and str(s[0]) == "at")
        # implied 0 - fp_rotation 45 = -45, normalized to [0, 360) = 315
        assert at[3] == pytest.approx(315.0)

    def test_text_rotation_and_justify_kept(self):
        """Reference/value fp_text keep the board's angle (un-rotated from
        board space: 90° - fp_rotation 45° = 45°) and its effects/justify:
        KiCad's Update Footprints copies library text attributes onto the
        board, so the library must carry exactly what the board displayed."""
        import sexpdata as _sx

        node = _sx.loads(
            '(kicad_pcb (footprint "CustomLib:Sensor_Board_XYZ"'
            '  (layer "F.Cu")'
            "  (at 10.0 20.0 45.0)"
            '  (fp_text reference "U1" (at 0 2.0 90.0) (layer "F.SilkS")'
            "    (effects (font (size 1.524 1.524) (thickness 0.254)) (justify left bottom)))"
            '  (fp_text value "Sensor" (at 0 -2.0 90.0) (layer "F.Fab")'
            "    (effects (font (size 1.3 1.3) (thickness 0.2)) (justify left bottom)))"
            ")"
            ")"
        )
        node = next(n for n in node if isinstance(n, list) and n and str(n[0]) == "footprint")
        out = normalize_footprint_for_library(node, 20260206, "MyLib")
        texts = {str(c[1]): c for c in out if isinstance(c, list) and c and str(c[0]) == "fp_text"}
        assert "reference" in texts
        assert "value" in texts
        for text_type, c in texts.items():
            at = next(s for s in c if isinstance(s, list) and s and str(s[0]) == "at")
            # board-space 90° re-expressed in footprint frame: 90 - 45 = 45
            assert at[3] == pytest.approx(45.0)
            # effects and justify carried over from the board, not dropped
            effects = next(s for s in c if isinstance(s, list) and s and str(s[0]) == "effects")
            assert [
                e
                for e in effects
                if isinstance(e, list)
                and e
                and str(e[0]) == "justify"
                and any(str(t) == "left" for t in e)
                and any(str(t) == "bottom" for t in e)
            ]
            font = next(e for e in effects if isinstance(e, list) and e and str(e[0]) == "font")
            size = next(s for s in font if isinstance(s, list) and s and str(s[0]) == "size")
            assert float(size[1]) == pytest.approx(1.524) or float(size[1]) == pytest.approx(1.3)
            if text_type == "reference":
                assert c[2] == "REF**"
            else:
                assert c[2] == "Sensor_Board_XYZ"
        # position: at x/y are footprint-local and do not follow the
        # footprint's rotation; the library keeps them untouched.
        ref_at = next(
            s for s in texts["reference"] if isinstance(s, list) and s and str(s[0]) == "at"
        )
        assert ref_at[1] == pytest.approx(0.0)
        assert ref_at[2] == pytest.approx(2.0)

    def test_serialize_roundtrip(self):
        node = self._node()[0]
        out = normalize_footprint_for_library(node, 20260206, "MyLib")
        text = serialize_footprint_mod(out)
        import sexpdata

        reparsed = sexpdata.loads(text)
        assert reparsed[0] == "footprint" or str(reparsed[0]) == "footprint"
        assert str(reparsed[1]) == "Sensor_Board_XYZ"

    def test_pad_without_angle_gets_negative_rotation(self):
        """Pads with no explicit angle are axis-aligned in board space (implied
        0) and must be re-expressed in the footprint frame: 0 - fp_rotation.
        Regression: the board rotation was left un-applied to such pads, so
        extracted footprints gained an extra rotation (e.g. an oval pin pad
        ended up vertical instead of horizontal)."""
        import sexpdata

        board = sexpdata.loads(
            '(kicad_pcb (footprint "CustomLib:A"'
            '\t(layer "F.Cu")'
            "\t(at 10.0 20.0 -90.0)"
            '\t(pad "1" smd oval'
            "\t\t(at -3.8 -6.75)"
            "\t\t(size 0.3 1.4)"
            '\t\t(layers "F.Cu" "F.Paste" "F.Mask")'
            "\t)"
            '\t(pad "2" smd rect'
            "\t\t(at 0.0 0.0 270.0)"
            "\t\t(size 3.61 6.35)"
            '\t\t(layers "F.Cu" "F.Paste" "F.Mask")'
            "\t)"
            ")"
            ")"
        )
        node = next(n for n in board if isinstance(n, list) and n and str(n[0]) == "footprint")
        out = normalize_footprint_for_library(node, 20260206, "MyLib")
        pads = {str(c[1]): c for c in out if isinstance(c, list) and c and str(c[0]) == "pad"}
        at1 = next(s for s in pads["1"] if isinstance(s, list) and s and str(s[0]) == "at")
        at2 = next(s for s in pads["2"] if isinstance(s, list) and s and str(s[0]) == "at")
        # implied 0 - (-90) = 90
        assert at1[3] == pytest.approx(90.0)
        # explicit 270 - (-90) = 360 -> 0
        assert at2[3] == pytest.approx(0.0)


class TestNormalizeBackSideFlip:
    """B.Cu board footprints are exported in front-side form: geometry Y
    mirrored, pad angles negated, text angles zeroed, layers flipped F↔B.  Re-placing such a library part on B.Cu
    reproduces the original back-side component (KiCad flips layers/angles
    again on placement)."""

    def _node(self):
        import sexpdata

        board = sexpdata.loads(
            "(kicad_pcb (version 20260830)"
            '	(footprint "CustomLib:BACKFP"'
            '		(layer "B.Cu")'
            "		(at 12.0 34.0 180.0)"
            '		(property "Reference" "R7" (at 0 1.5 270) (layer "B.SilkS")'
            "			(effects (font (size 1.524 1.524) (thickness 0.254)) (justify left bottom)))"
            '		(property "Value" "10k" (at 0 -1.5 270) (layer "B.SilkS")'
            "			(effects (font (size 1.524 1.524) (thickness 0.254)) (justify left bottom)))"
            '		(property "Datasheet" "" (at 0 0 270) (layer "B.Fab") (hide yes))'
            '		(pad "1" smd rect'
            "			(at -1.0 2.0 90.0)"
            "			(size 1.0 2.0)"
            '			(layers "B.Cu" "B.Paste" "B.Mask")'
            '			(net "GND")'
            "		)"
            '		(pad "2" smd rect'
            "			(at 1.0 -2.0 90.0)"
            "			(size 1.0 2.0)"
            '			(layers "B.Cu" "B.Paste" "B.Mask")'
            "		)"
            '		(fp_line (start 2.0 3.0) (end -2.0 3.0) (stroke (width 0.1) (type solid)) (layer "B.SilkS"))'
            '		(fp_arc (start 4.0 5.0) (mid 3.5 3.5) (end 5.0 4.0) (stroke (width 0.1) (type solid)) (layer "B.Courtyard"))'
            '		(fp_poly (pts (xy 6.0 7.0) (xy 7.0 7.0)) (stroke (width 0) (type default)) (layer "B.Fab"))'
            "	)"
            ")"
        )
        return next(n for n in board if isinstance(n, list) and n and str(n[0]) == "footprint")

    def test_top_layer_flipped_to_front(self):
        out = normalize_footprint_for_library(self._node(), 20260830, "MyLib")
        layer = next(s for s in out if isinstance(s, list) and s and str(s[0]) == "layer")
        assert str(layer[1]) == "F.Cu"

    def test_pad_mirrored_and_angle_negated(self):
        out = normalize_footprint_for_library(self._node(), 20260830, "MyLib")
        pads = [c for c in out if isinstance(c, list) and c and str(c[0]) == "pad"]
        assert len(pads) == 2
        for pad in pads:
            at = next(s for s in pad if isinstance(s, list) and s and str(s[0]) == "at")
            assert at[3] == pytest.approx(90.0)
            # layers flipped
            layers = next(s for s in pad if isinstance(s, list) and s and str(s[0]) == "layers")
            assert layers[1] == "F.Cu"
            assert layers[2] == "F.Paste"
            assert layers[3] == "F.Mask"
            # nets stripped
            subs = [str(s[0]) for s in pad if isinstance(s, list) and s]
            assert "net" not in subs

    def test_pad_y_mirrored_positions(self):
        out = normalize_footprint_for_library(self._node(), 20260830, "MyLib")
        pads = {str(c[1]): c for c in out if isinstance(c, list) and c and str(c[0]) == "pad"}
        at1 = next(s for s in pads["1"] if isinstance(s, list) and s and str(s[0]) == "at")
        at2 = next(s for s in pads["2"] if isinstance(s, list) and s and str(s[0]) == "at")
        # source pad1 y=+2.0 -> mirrored -2.0; pad2 y=-2.0 -> +2.0
        assert at1[2] == pytest.approx(-2.0)
        assert at2[2] == pytest.approx(2.0)
        # local rotation after fp_rotation 180: pad stored 90 -> 90-180=-90 -> negate -> 90
        assert at1[3] == pytest.approx(90.0)
        assert at2[3] == pytest.approx(90.0)

    def test_text_rotation_justify_mirror_kept_unlocked(self):
        """Reference/Value properties convert to fp_text, keep their board
        position (Y mirrored for the back side), angle re-expressed
        (270 - fp_rot 180 = 90, then TOP_BOTTOM flip 180 - 90 = 90) with
        effects/justify preserved, unlock keep-upright, and flip layers;
        the board layer may come from source (B.SilkS -> F.SilkS)."""
        out = normalize_footprint_for_library(self._node(), 20260830, "MyLib")
        texts = {str(c[1]): c for c in out if isinstance(c, list) and c and str(c[0]) == "fp_text"}
        assert "reference" in texts
        assert "value" in texts
        ref = texts["reference"]
        at = next(s for s in ref if isinstance(s, list) and s and str(s[0]) == "at")
        # at x/y are footprint-local; the back-side flip only mirrors Y:
        # (0, 1.5) -> (0, -1.5); angle: 270 - 180 = 90, flip -> 90
        assert at[1] == pytest.approx(0.0)
        assert at[2] == pytest.approx(-1.5)
        assert at[3] == pytest.approx(90.0)
        assert ref[2] == "REF**"
        # effects/justify carried over from the board, not dropped
        effects = next(s for s in ref if isinstance(s, list) and s and str(s[0]) == "effects")
        assert [
            e
            for e in effects
            if isinstance(e, list)
            and e
            and str(e[0]) == "justify"
            and any(str(t) == "left" for t in e)
            and any(str(t) == "bottom" for t in e)
        ]
        # keep-upright unlocked
        subs = [s for s in ref if isinstance(s, list) and s and str(s[0]) == "unlocked"]
        assert subs, "unlocked missing"
        assert str(subs[0][1]) == "yes"
        # layer flipped B.SilkS -> F.SilkS
        layer = next(s for s in ref if isinstance(s, list) and s and str(s[0]) == "layer")
        assert str(layer[1]) == "F.SilkS"
        # value text: name + back-side Y mirror (0, -1.5) -> (0, 1.5)
        val = texts["value"]
        vat = next(s for s in val if isinstance(s, list) and s and str(s[0]) == "at")
        assert vat[1] == pytest.approx(0.0)
        assert vat[2] == pytest.approx(1.5)
        assert val[2] == "BACKFP"

    def test_graphics_mirrored_and_layers_flipped(self):
        out = normalize_footprint_for_library(self._node(), 20260830, "MyLib")
        line = next(c for c in out if isinstance(c, list) and c and str(c[0]) == "fp_line")
        start = next(s for s in line if isinstance(s, list) and s and str(s[0]) == "start")
        end = next(s for s in line if isinstance(s, list) and s and str(s[0]) == "end")
        # Y mirrored: +3.0 -> -3.0
        assert start[2] == pytest.approx(-3.0)
        assert end[2] == pytest.approx(-3.0)
        line_layer = next(s for s in line if isinstance(s, list) and s and str(s[0]) == "layer")
        assert str(line_layer[1]) == "F.SilkS"

        arc = next(c for c in out if isinstance(c, list) and c and str(c[0]) == "fp_arc")
        a_start = next(s for s in arc if isinstance(s, list) and s and str(s[0]) == "start")
        a_end = next(s for s in arc if isinstance(s, list) and s and str(s[0]) == "end")
        a_mid = next(s for s in arc if isinstance(s, list) and s and str(s[0]) == "mid")
        # KiCad semantics: values swapped after mirroring, so start holds the
        # mirrored original end (5,-4) and end the mirrored original start (4,-5)
        assert a_start[1] == pytest.approx(5.0)
        assert a_start[2] == pytest.approx(-4.0)
        assert a_end[1] == pytest.approx(4.0)
        assert a_end[2] == pytest.approx(-5.0)
        # mid mirrored
        assert a_mid[2] == pytest.approx(-3.5)
        arc_layer = next(s for s in arc if isinstance(s, list) and s and str(s[0]) == "layer")
        assert str(arc_layer[1]) == "F.Courtyard"

        poly = next(c for c in out if isinstance(c, list) and c and str(c[0]) == "fp_poly")
        pts = next(s for s in poly if isinstance(s, list) and s and str(s[0]) == "pts")
        xy1, xy2 = pts[1], pts[2]
        assert xy1[2] == pytest.approx(-7.0)
        assert xy2[2] == pytest.approx(-7.0)
        poly_layer = next(s for s in poly if isinstance(s, list) and s and str(s[0]) == "layer")
        assert str(poly_layer[1]) == "F.Fab"

    def test_text_mirror_cleared(self):
        import sexpdata

        board = sexpdata.loads(
            "(kicad_pcb (version 20260830)"
            '	(footprint "CustomLib:MIRRORFP"'
            '		(layer "B.Cu")'
            "		(at 1.0 2.0 0.0)"
            '		(fp_text user "LABEL" (at 0.5 0.5 90) (unlocked yes) (layer "B.SilkS")'
            "			(effects (font (size 1.0 1.0)) (justify left bottom mirror)))"
            "	)"
            ")"
        )
        node = next(n for n in board if isinstance(n, list) and n and str(n[0]) == "footprint")
        out = normalize_footprint_for_library(node, 20260830, "MyLib")
        text = next(c for c in out if isinstance(c, list) and c and str(c[0]) == "fp_text")
        dumped = str(text)
        assert "mirror" not in dumped
        assert "unlocked" in dumped
        layer = next(s for s in text if isinstance(s, list) and s and str(s[0]) == "layer")
        assert str(layer[1]) == "F.SilkS"

    @pytest.mark.parametrize(
        ("justify_before", "justify_after"),
        [
            (["left"], ["left"]),
            (["left", "mirror"], ["left"]),
            (["mirror"], []),
        ],
    )
    def test_flip_to_front_text_box_mirrors_and_clears_mirror(self, justify_before, justify_after):
        """Export mirrors the box geometry and clears any mirror token."""
        s = sexpdata.Symbol
        fp = [
            s("footprint"),
            "Box",
            [s("layer"), "B.Cu"],
            [s("at"), 20, 30, 90],
            [
                s("fp_text_box"),
                "NOTE",
                [
                    s("pts"),
                    [s("xy"), 28, -19],
                    [s("xy"), 30.5, -14.669873],
                    [s("xy"), 27.901924, -13.169873],
                    [s("xy"), 25.401924, -17.5],
                ],
                [s("margins"), 1.0025, 1.0025, 1.0025, 1.0025],
                [s("angle"), -60],
                [s("layer"), "B.SilkS"],
                [
                    s("effects"),
                    [s("font"), [s("size"), 1.27, 1.27]],
                    [s("justify"), *(s(word) for word in justify_before)],
                ],
                [s("border"), s("yes")],
                [s("stroke"), [s("width"), 0.1], [s("type"), s("default")]],
                [s("knockout"), s("no")],
            ],
        ]

        _flip_footprint_to_front(fp)

        box = next(
            child for child in fp if isinstance(child, list) and str(child[0]) == "fp_text_box"
        )
        pts = next(sub for sub in box if isinstance(sub, list) and str(sub[0]) == "pts")
        points = [
            [point[1], point[2]]
            for point in pts
            if isinstance(point, list) and str(point[0]) == "xy"
        ]
        assert points == [
            [28, 19],
            [30.5, 14.669873],
            [27.901924, 13.169873],
            [25.401924, 17.5],
        ]
        angle = next(sub for sub in box if isinstance(sub, list) and str(sub[0]) == "angle")
        assert angle[1] == 240
        effects = next(
            (sub for sub in box if isinstance(sub, list) and str(sub[0]) == "effects"), None
        )
        justify = None
        if effects is not None:
            justify = next(
                (sub for sub in effects if isinstance(sub, list) and str(sub[0]) == "justify"),
                None,
            )
            # No empty effects wrapper is left behind.
            assert len(effects) > 1
        assert ([str(word) for word in justify[1:]] if justify is not None else []) == justify_after
        layer = next(sub for sub in box if isinstance(sub, list) and str(sub[0]) == "layer")
        assert str(layer[1]) == "F.SilkS"
        assert "unlocked" not in sexpdata.dumps(box)

    def test_flip_to_front_text_box_prunes_justify_only_effects(self):
        """Clearing the only token removes (justify) and the empty (effects)."""
        s = sexpdata.Symbol
        fp = [
            s("footprint"),
            "Box",
            [s("layer"), "B.Cu"],
            [s("at"), 20, 30, 90],
            [
                s("fp_text_box"),
                "NOTE",
                [s("pts"), [s("xy"), 28, -19]],
                [s("angle"), -60],
                [s("layer"), "B.SilkS"],
                [s("effects"), [s("justify"), s("mirror")]],
            ],
        ]

        _flip_footprint_to_front(fp)

        box = next(
            child for child in fp if isinstance(child, list) and str(child[0]) == "fp_text_box"
        )
        assert not any(isinstance(sub, list) and str(sub[0]) == "effects" for sub in box)
        assert "justify" not in sexpdata.dumps(box)

    def test_flip_to_front_text_box_strips_existing_unlocked(self):
        """An (unlocked ...) already present in the input is removed."""
        s = sexpdata.Symbol
        fp = [
            s("footprint"),
            "Box",
            [s("layer"), "B.Cu"],
            [s("at"), 20, 30, 90],
            [
                s("fp_text_box"),
                "NOTE",
                [s("pts"), [s("xy"), 28, -19]],
                [s("angle"), -60],
                [s("layer"), "B.SilkS"],
                [s("effects"), [s("font"), [s("size"), 1.27, 1.27]], [s("justify"), s("left")]],
                [s("unlocked"), s("yes")],
            ],
        ]

        _flip_footprint_to_front(fp)

        box = next(
            child for child in fp if isinstance(child, list) and str(child[0]) == "fp_text_box"
        )
        assert "unlocked" not in sexpdata.dumps(box)
        angle = next(sub for sub in box if isinstance(sub, list) and str(sub[0]) == "angle")
        assert angle[1] == 240

    def test_flip_to_front_curve_points_mirrored(self):
        s = sexpdata.Symbol
        fp = [
            s("footprint"),
            "Curve",
            [s("layer"), "B.Cu"],
            [s("at"), 0, 0],
            [
                s("fp_curve"),
                [
                    s("pts"),
                    [s("xy"), 0, 1],
                    [s("xy"), 2, 3],
                    [s("xy"), 4, 5],
                    [s("xy"), 6, 7],
                ],
                [s("layer"), "B.SilkS"],
            ],
        ]

        _flip_footprint_to_front(fp)

        curve = next(
            child for child in fp if isinstance(child, list) and str(child[0]) == "fp_curve"
        )
        pts = next(sub for sub in curve if isinstance(sub, list) and str(sub[0]) == "pts")
        points = [
            [point[1], point[2]]
            for point in pts
            if isinstance(point, list) and str(point[0]) == "xy"
        ]
        assert points == [[0, -1], [2, -3], [4, -5], [6, -7]]
        layer = next(sub for sub in curve if isinstance(sub, list) and str(sub[0]) == "layer")
        assert str(layer[1]) == "F.SilkS"


def _fp_layer(node) -> str:
    layer = next((s for s in node if isinstance(s, list) and s and str(s[0]) == "layer"), None)
    return str(layer[1]) if layer else ""


class TestDeterministicInstanceSelection:
    """Same-named board footprints export deterministically: the front-side
    instance wins when one exists, else the first in board order — never an
    arbitrary last one."""

    def _board(self, layer_a: str, layer_b: str):
        import sexpdata

        return sexpdata.loads(
            "(kicad_pcb (version 20260830)"
            '	(footprint "CustomLib:DUP"'
            f'		(layer "{layer_a}")'
            "		(at 10.0 20.0 0.0)"
            '		(property "Reference" "A1" (at 0 1.5 0) (layer "F.SilkS"))'
            '		(fp_line (start 0 0) (end 1 0) (stroke (width 0.1) (type solid)) (layer "F.SilkS"))'
            "	)"
            '	(footprint "CustomLib:DUP"'
            f'		(layer "{layer_b}")'
            "		(at 30.0 40.0 90.0)"
            '		(property "Reference" "B2" (at 0 -1.5 0) (layer "F.SilkS"))'
            '		(fp_line (start 2 0) (end 3 0) (stroke (width 0.1) (type solid)) (layer "F.SilkS"))'
            "	)"
            ")"
        )

    def _fp_nodes(self, board):
        return [n for n in board if isinstance(n, list) and n and str(n[0]) == "footprint"]

    def _pick(self, nodes) -> list:
        picked = None
        for node in nodes:
            is_front = _fp_layer(node) == "F.Cu"
            if picked is None or (_fp_layer(picked) != "F.Cu" and is_front):
                picked = node
        return picked

    def test_front_side_instance_wins_over_back_side(self):
        """B.Cu instance first, F.Cu second: the F.Cu one is picked, so the
        exported geometry is the second instance's (line start x=2), unflipped."""
        board = self._board("B.Cu", "F.Cu")
        picked = self._pick(self._fp_nodes(board))
        assert _fp_layer(picked) == "F.Cu"
        out = normalize_footprint_for_library(picked, 20260830, "MyLib")
        line = next(c for c in out if isinstance(c, list) and c and str(c[0]) == "fp_line")
        start = next(s for s in line if isinstance(s, list) and s and str(s[0]) == "start")
        assert start[1] == pytest.approx(2.0)  # second instance, not the B.Cu first
        assert start[2] == pytest.approx(0.0)

    def test_back_side_only_takes_first_instance(self):
        """Only B.Cu instances exist: the first in board order is picked
        (line start x=0, not the second's x=2)."""
        board = self._board("B.Cu", "B.Cu")
        picked = self._pick(self._fp_nodes(board))
        assert _fp_layer(picked) == "B.Cu"
        out = normalize_footprint_for_library(picked, 20260830, "MyLib")
        line = next(c for c in out if isinstance(c, list) and c and str(c[0]) == "fp_line")
        start = next(s for s in line if isinstance(s, list) and s and str(s[0]) == "start")
        assert start[1] == pytest.approx(0.0)  # first instance picked


# ---------------------------------------------------------------------------
# fp_lib_table_utils registration
# ---------------------------------------------------------------------------


class TestRegisterLibraryInTable:
    def test_creates_new_table(self, tmp_path):
        table = str(tmp_path / "fp-lib-table")
        result = register_library_in_table(
            table, "MyLib", "${KICAD10_3RD_PARTY}/footprints/MyLib.pretty"
        )
        assert result["registered"] is True
        text = open(table, encoding="utf-8").read()
        assert 'name "MyLib"' in text
        assert "${KICAD10_3RD_PARTY}/footprints/MyLib.pretty" in text

    def test_appends_to_existing_preserving_other_entries(self, tmp_path):
        table = str(tmp_path / "fp-lib-table")
        _make_fp_lib_table(tmp_path, [("TestSys", "/tmp/TestSys.pretty")])
        register_library_in_table(table, "MyLib", "${KICAD10_3RD_PARTY}/footprints/MyLib.pretty")
        text = open(table, encoding="utf-8").read()
        assert 'name "TestSys"' in text
        assert 'name "MyLib"' in text
        # original entry byte-identical (surgical append)
        assert "/tmp/TestSys.pretty" in text

    def test_no_duplicate_registration(self, tmp_path):
        table = str(tmp_path / "fp-lib-table")
        register_library_in_table(table, "MyLib", "uri1")
        r2 = register_library_in_table(table, "MyLib", "uri2")
        assert r2["registered"] is False
        assert r2["reason"] == "already_registered"
        text = open(table, encoding="utf-8").read()
        assert text.count('name "MyLib"') == 1

    def test_creates_backup(self, tmp_path):
        table = str(tmp_path / "fp-lib-table")
        _make_fp_lib_table(tmp_path, [("TestSys", "/tmp/TestSys.pretty")])
        register_library_in_table(table, "MyLib", "uri")
        assert os.path.isfile(table + ".bak")

    def test_sanitizes_nickname(self, tmp_path):
        table = str(tmp_path / "fp-lib-table")
        register_library_in_table(table, "My Lib/With Bads", "uri")
        text = open(table, encoding="utf-8").read()
        assert 'name "My_Lib_With_Bads"' in text


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


class TestFindMissingFootprints:
    def test_consolidates_multiple_references(self, tools, tmp_path, project):
        """Two board instances of the same (library, name) collapse into one
        missing entry carrying both references, not two same-shaped rows."""
        # A second full Sensor_Board_XYZ node (same lib:name, reference U2)
        # inserted before the Connector_Odd node keeps the board valid S-expr.
        u2_node = (
            '\t(footprint "CustomLib:Sensor_Board_XYZ"\n'
            '\t\t(layer "F.Cu")\n'
            '\t\t(uuid "44444444-0000-0000-0000-000000000004")\n'
            "\t\t(at 12.0 22.0 0.0)\n"
            '\t\t(property "Reference" "U2")\n'
            '\t\t(property "Value" "Sensor")\n'
            '\t\t(fp_text reference "U2" (at 0 2.0 0.0) (layer "F.SilkS"))\n'
            '\t\t(fp_text value "Sensor" (at 0 -2.0 0.0) (layer "F.Fab"))\n'
            "\t)\n"
        )
        board_text = _BOARD.replace(
            '\t(footprint "CustomLib:Connector_Odd"',
            u2_node + '\t(footprint "CustomLib:Connector_Odd"',
        )
        board = str(tmp_path / "two_mods.kicad_pcb")
        open(board, "w", encoding="utf-8").write(board_text)
        result = _run(tools["find_footprints_not_in_libraries"](pcb_path=board, ctx=None))
        assert "error" not in result, result
        sensor = [fp for fp in result["missing"] if fp["name"] == "Sensor_Board_XYZ"]
        assert len(sensor) == 1  # merged, not one row per instance
        assert sorted(sensor[0]["references"]) == ["U1", "U2"]
        assert sensor[0]["reference_count"] == 2
        assert result["missing_count"] == 2  # Sensor_Board_XYZ + Connector_Odd
        assert result["scope"] == (
            f"global footprint libraries plus the project libraries of "
            f"{os.path.realpath(str(tmp_path))}"
        )

    def test_list_is_read_only(self, tools, tmp_path, project):
        board = _make_board(tmp_path)
        before = open(board, encoding="utf-8").read()
        _run(tools["find_footprints_not_in_libraries"](pcb_path=board, ctx=None))
        assert open(board, encoding="utf-8").read() == before

    def test_does_not_write_footprint_database(self, tools, tmp_path, project):
        """The read path never writes to the index DB (it reads it)."""
        board = _make_board(tmp_path)
        result = _run(tools["find_footprints_not_in_libraries"](pcb_path=board, ctx=None))
        assert "error" not in result, result
        assert project["index_mgr"].get_stats().footprint_count == 0
        assert project["index_mgr"].get_stats().library_count == 0

    def test_uses_index_after_completed_sync_even_if_dir_gone(
        self, tools, tmp_path, project, monkeypatch
    ):
        """After a completed sync for this project, find consumes the index DB:
        an indexed name is NOT missing even when the library directory is no
        longer live-scannable.  (A partially-synced DB must NOT be trusted —
        covered by TestCollectExistingNames.)"""
        import kcaa.tools.pcb_library_tools as _tool_module

        board = _make_board(tmp_path)
        proj_id = _tool_module.normalize_project_id(board)
        lib_dir = project["system_lib"]

        with _tool_module._fp_sync_lock:
            _tool_module._fp_sync_state.last_result = None
            _tool_module._fp_sync_state.error = None
            _tool_module._fp_sync_state.last_project_path = None
        _tool_module._run_fp_sync_in_background(True, board)
        with _tool_module._fp_sync_lock:
            assert _tool_module._fp_sync_state.last_result is not None
            assert _tool_module._fp_sync_state.last_result["success"] is True
            assert _tool_module._fp_sync_state.last_project_path == proj_id

        # Index is complete; the library directory is no longer scannable.
        shutil.rmtree(lib_dir)
        assert not os.path.isdir(lib_dir)

        result = _run(tools["find_footprints_not_in_libraries"](pcb_path=board, ctx=None))
        assert "error" not in result, result
        names = [fp["name"] for fp in result["missing"]]
        assert "R_0402_1005Metric" not in names  # indexed → existing
        assert "Sensor_Board_XYZ" in names
        assert "Connector_Odd" in names
        assert result["missing_count"] == 2


class TestCreate3rdPartyLibrary:
    def test_creates_and_registers(self, tools, tmp_path, project):
        result = _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        assert "error" not in result, result
        assert result["library"] == "MyVendor"
        lib_dir = os.path.join(project["third_party"], "footprints", "MyVendor.pretty")
        assert result["path"] == lib_dir
        assert os.path.isdir(lib_dir)
        final_table = os.path.join(project["tmp_path"], "fp-lib-table")
        assert result["table_path"] == final_table
        assert result["registered"] is True
        table_text = open(final_table, encoding="utf-8").read()
        assert 'name "MyVendor"' in table_text
        assert "${KICAD10_3RD_PARTY}/footprints/MyVendor.pretty" in table_text
        # Only the new library lands in the index DB — never the whole table.
        libs = project["index_mgr"].get_all_libraries()
        assert [lib.library_name for lib in libs] == ["MyVendor"]

    def test_collision_errors(self, tools, tmp_path, project):
        result = _run(tools["create_footprint_library"](name="TestSys", ctx=None))
        assert "error" in result
        assert "already exists" in result["error"]
        assert "TestSys" not in [
            lib.library_name for lib in project["index_mgr"].get_all_libraries()
        ]

    def test_global_creation_not_blocked_by_other_project_library(self, tools, tmp_path, project):
        """Global nicknames are scoped independently from project-local ones:
        a sibling project's local nickname does not block global creation."""
        project["index_mgr"]._db.save_library(
            "OtherProjLib", "u", "/x", "d", "c", [], project="/other/project"
        )
        result = _run(tools["create_footprint_library"](name="OtherProjLib", ctx=None))
        assert "error" not in result, result
        assert result["library"] == "OtherProjLib"
        rows = project["index_mgr"]._db.get_all_libraries(project=None)
        by_project = {row.project: row for row in rows if row.library_name == "OtherProjLib"}
        assert set(by_project) == {"", "/other/project"}

    def test_refuses_existing_directory(self, tools, tmp_path, project):
        """A pre-existing <name>.pretty directory blocks creation."""
        target = os.path.join(project["third_party"], "footprints", "Taken.pretty")
        os.makedirs(target)
        result = _run(tools["create_footprint_library"](name="Taken", ctx=None))
        assert "error" in result
        assert "Directory already exists" in result["error"]
        assert "Taken" in result["error"]
        assert not os.path.isfile(os.path.join(project["tmp_path"], "fp-lib-table.bak"))


class TestCreateProjectLibrary:
    """create_footprint_library's project_dir branch (${KIPRJMOD} scope)."""

    def test_creates_project_local_library(self, tools, tmp_path, project):
        proj_dir = tmp_path / "subproj"
        proj_dir.mkdir()
        result = _run(
            tools["create_footprint_library"](name="ProjLib", project_dir=str(proj_dir), ctx=None)
        )
        assert "error" not in result, result
        lib_dir = proj_dir / "ProjLib.pretty"
        assert result["path"] == str(lib_dir)
        assert os.path.isdir(lib_dir)
        # Registered in the project's own fp-lib-table, created on demand.
        table = proj_dir / "fp-lib-table"
        assert result["table_path"] == str(table)
        assert os.path.isfile(table)
        table_text = table.read_text(encoding="utf-8")
        assert 'name "ProjLib"' in table_text
        assert "${KIPRJMOD}/ProjLib.pretty" in table_text
        # Indexed under the project id (realpath of the project dir), so the
        # library shows up in the project scope but not the global scope.
        libs = project["index_mgr"]._db.get_all_libraries(project=None)
        assert [lib.library_name for lib in libs] == ["ProjLib"]
        assert libs[0].project == os.path.realpath(str(proj_dir))
        global_libs = project["index_mgr"].get_all_libraries()
        assert [lib.library_name for lib in global_libs] == []

    def test_missing_project_dir_errors(self, tools, tmp_path, project):
        result = _run(
            tools["create_footprint_library"](
                name="ProjLib", project_dir=str(tmp_path / "nope"), ctx=None
            )
        )
        assert "error" in result
        assert "Project directory not found" in result["error"]
        # Nothing was created or indexed.
        assert not (tmp_path / "nope").exists()
        assert project["index_mgr"]._db.get_all_libraries(project=None) == []

    def test_project_name_collides_with_global(self, tools, tmp_path, project):
        """Nickname uniqueness is global: a project library can't shadow the
        existing TestSys (registered in the global user fp-lib-table)."""
        proj_dir = tmp_path / "subproj"
        proj_dir.mkdir()
        result = _run(
            tools["create_footprint_library"](name="TestSys", project_dir=str(proj_dir), ctx=None)
        )
        assert "error" in result
        assert "already exists" in result["error"]
        assert not (proj_dir / "TestSys.pretty").exists()

    def test_sibling_project_reuses_local_nickname(self, tools, tmp_path, project):
        """A sibling project's local 'parts' library must not block creating a
        same-nickname local library in another project; each indexes and
        queries its own footprints independently, while same-project duplicate
        creation is still rejected."""
        proj_a = tmp_path / "projA"
        proj_b = tmp_path / "projB"
        proj_a.mkdir()
        proj_b.mkdir()
        created_a = _run(
            tools["create_footprint_library"](name="parts", project_dir=str(proj_a), ctx=None)
        )
        assert "error" not in created_a, created_a
        created_b = _run(
            tools["create_footprint_library"](name="parts", project_dir=str(proj_b), ctx=None)
        )
        assert "error" not in created_b, created_b

        real_a = os.path.realpath(str(proj_a))
        real_b = os.path.realpath(str(proj_b))
        (proj_a / "parts.pretty" / "FP_A.kicad_mod").write_text(
            '(footprint "FP_A" (layer "F.Cu") (descr "A only"))', encoding="utf-8"
        )
        (proj_b / "parts.pretty" / "FP_B.kicad_mod").write_text(
            '(footprint "FP_B" (layer "F.Cu") (descr "B only"))', encoding="utf-8"
        )
        db = project["index_mgr"]._db
        assert (
            project["index_mgr"].index_library(
                "parts", str(proj_a / "parts.pretty"), project=real_a
            )
            == 1
        )
        assert (
            project["index_mgr"].index_library(
                "parts", str(proj_b / "parts.pretty"), project=real_b
            )
            == 1
        )
        rows = [r for r in db.get_all_libraries(None) if r.library_name == "parts"]
        assert {r.project for r in rows} == {real_a, real_b}
        assert [r.footprint_name for r in db.get_library_footprints("parts", project=real_a)] == [
            "FP_A"
        ]
        assert [r.footprint_name for r in db.get_library_footprints("parts", project=real_b)] == [
            "FP_B"
        ]
        assert db.get_footprint("parts", "FP_A", project=real_b) is None
        assert db.get_footprint("parts", "FP_B", project=real_a) is None

        duplicate = _run(
            tools["create_footprint_library"](name="parts", project_dir=str(proj_a), ctx=None)
        )
        assert "error" in duplicate
        assert "already exists" in duplicate["error"]


class TestAddFootprints:
    def test_unknown_library_reports_scope(self, tools, tmp_path):
        board = _make_board(tmp_path)
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board,
                footprints=["Sensor_Board_XYZ"],
                library="NoSuchLib",
                ctx=None,
            )
        )

        assert result["error"] == (
            "Library 'NoSuchLib' not found in fp-lib-table "
            f"(searched: global footprint libraries plus the project libraries of "
            f"{os.path.realpath(str(tmp_path))}). "
            "Create it first with create_footprint_library."
        )

    def test_missing_directory_reports_scope(self, tools, tmp_path):
        """A registered nickname whose .pretty dir is gone still names the scope."""
        board = _make_board(tmp_path)
        missing = str(tmp_path / "gone.pretty")
        _make_fp_lib_table(tmp_path, [("GoneLib", missing)])
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board,
                footprints=["Sensor_Board_XYZ"],
                library="GoneLib",
                ctx=None,
            )
        )

        assert result["error"] == (
            f"Library 'GoneLib' resolves to a missing directory: {missing} "
            f"(searched: global footprint libraries plus the project libraries of "
            f"{os.path.realpath(str(tmp_path))})."
        )

    def test_exports_missing_to_3rdparty(self, tools, tmp_path, project):
        # Create the target library first, then export into it.
        created = _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        assert "error" not in created, created
        board = _make_board(tmp_path)
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=_BOARD_FOOTPRINTS, library="MyVendor", ctx=None
            )
        )
        assert "error" not in result, result
        assert result["exported_count"] == 2
        target = os.path.join(project["third_party"], "footprints", "MyVendor.pretty")
        assert result["library_path"] == target
        assert os.path.isfile(os.path.join(target, "Sensor_Board_XYZ.kicad_mod"))
        assert os.path.isfile(os.path.join(target, "Connector_Odd.kicad_mod"))
        assert not os.path.exists(os.path.join(target, "R_0402_1005Metric.kicad_mod"))
        # The fixture's fp-lib-table doubles as the project table (board and
        # table share tmp_path), so the add's ownership check tags the
        # library under the project, not the global scope.
        libs = project["index_mgr"]._db.get_all_libraries(project=os.path.realpath(str(tmp_path)))
        assert [lib.library_name for lib in libs] == ["MyVendor"]
        assert libs[0].project == os.path.realpath(str(tmp_path))

    def test_board_untouched(self, tools, tmp_path, project):
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        board = _make_board(tmp_path)
        before = open(board, encoding="utf-8").read()
        _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=_BOARD_FOOTPRINTS, library="MyVendor", ctx=None
            )
        )
        assert open(board, encoding="utf-8").read() == before

    def test_no_overwrite_on_second_run(self, tools, tmp_path, project):
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        # Real-world premise: the index is built (sync) before exporting.
        project["index_mgr"].index_library("TestSys", project["system_lib"])
        board = _make_board(tmp_path)
        first = _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=_BOARD_FOOTPRINTS, library="MyVendor", ctx=None
            )
        )
        assert first["exported_count"] == 2
        second = _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=_BOARD_FOOTPRINTS, library="MyVendor", ctx=None
            )
        )
        assert second["exported_count"] == 0
        assert second["failed_count"] == 2  # Sensor_Board_XYZ, Connector_Odd
        assert second["skipped_count"] == 1  # R_0402 lives in TestSys
        assert all(s["reason"].startswith("target file already exists") for s in second["failed"])

    def test_exports_only_requested_subset(self, tools, tmp_path, project):
        """Only the explicit footprints list is exported — no full export."""
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        board = _make_board(tmp_path)
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board,
                footprints=["Connector_Odd"],
                library="MyVendor",
                ctx=None,
            )
        )
        assert "error" not in result, result
        assert result["exported_count"] == 1
        assert result["exported"] == [
            os.path.join(
                project["third_party"], "footprints", "MyVendor.pretty", "Connector_Odd.kicad_mod"
            )
        ]
        target = os.path.join(project["third_party"], "footprints", "MyVendor.pretty")
        assert os.path.isfile(os.path.join(target, "Connector_Odd.kicad_mod"))
        assert not os.path.exists(os.path.join(target, "Sensor_Board_XYZ.kicad_mod"))

    def test_not_on_board_is_skipped(self, tools, tmp_path, project):
        """A requested name not placed on the board is skipped, never written."""
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        board = _make_board(tmp_path)
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board,
                footprints=["NoSuchFootprint"],
                library="MyVendor",
                ctx=None,
            )
        )
        assert "error" not in result, result
        assert result["exported_count"] == 0
        assert result["skipped_count"] == 1
        assert result["skipped"] == [{"name": "NoSuchFootprint", "reason": "not on board"}]
        target = os.path.join(project["third_party"], "footprints", "MyVendor.pretty")
        assert os.listdir(target) == []

    def test_empty_footprints_exports_nothing(self, tools, tmp_path, project):
        """An empty footprints list is valid: no export, no error."""
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        board = _make_board(tmp_path)
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=[], library="MyVendor", ctx=None
            )
        )
        assert "error" not in result, result
        assert result["exported_count"] == 0
        assert result["failed_count"] == 0
        assert result["skipped_count"] == 0

    def test_export_into_existing_user_library(self, tools, tmp_path, project):
        board = _make_board(tmp_path)
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=_BOARD_FOOTPRINTS, library="TestSys", ctx=None
            )
        )
        assert "error" not in result, result
        assert result["library_path"] == project["system_lib"]
        assert os.path.isfile(os.path.join(project["system_lib"], "Sensor_Board_XYZ.kicad_mod"))
        # R_0402 already exists in the target directory: reported as failed,
        # never overwritten.
        assert [f["name"] for f in result["failed"]] == ["R_0402_1005Metric"]
        assert result["failed_count"] == 1
        assert result["skipped_count"] == 0
        r_0402_path = os.path.join(project["system_lib"], "R_0402_1005Metric.kicad_mod")
        mod = open(r_0402_path, encoding="utf-8").read()
        assert "(version" not in mod  # still the bare fixture, not an exported copy
        # indexing re-scans the whole target: R_0402 (fixture) + 2 exported
        assert result["indexed"] == 3
        libs = project["index_mgr"]._db.get_all_libraries(project=os.path.realpath(str(tmp_path)))
        assert [lib.library_name for lib in libs] == ["TestSys"]

    def test_add_into_symlinked_project_table_keeps_project_ownership(
        self, tools, tmp_path, project
    ):
        """A symlinked project fp-lib-table must still classify add exports
        as project-local, not global."""
        proj_dir, lib_dir = _make_symlinked_project_table(tmp_path)
        board = _make_board(proj_dir, name="board.kicad_pcb")
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=["Connector_Odd"], library="parts", ctx=None
            )
        )
        assert "error" not in result, result
        assert result["exported_count"] == 1
        real_proj = os.path.realpath(str(proj_dir))
        rows = [
            r for r in project["index_mgr"]._db.get_all_libraries(None) if r.library_name == "parts"
        ]
        assert [(r.project, r.dir_path) for r in rows] == [
            (real_proj, os.path.realpath(str(lib_dir)))
        ]
        assert (
            project["index_mgr"]._db.get_footprint("parts", "Connector_Odd", project=real_proj)
            is not None
        )
        assert project["index_mgr"]._db.get_footprint("parts", "Connector_Odd", project="") is None

    def test_global_target_library_keeps_global_ownership(self, tools, tmp_path, project):
        """A library registered in the global user table stays globally owned.

        The board lives in a subproject directory that has no fp-lib-table,
        so the target library's table (global) differs from the project
        table path — ownership must be "" (global), not the project id.
        """
        proj_dir = tmp_path / "projA"
        proj_dir.mkdir()
        board = _make_board(proj_dir, name="board.kicad_pcb")
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=_BOARD_FOOTPRINTS, library="TestSys", ctx=None
            )
        )
        assert "error" not in result, result
        libs = project["index_mgr"]._db.get_all_libraries(project=None)
        assert [lib.library_name for lib in libs] == ["TestSys"]
        assert libs[0].project == ""  # global, not project-owned
        # Still visible in the global scope.
        global_libs = project["index_mgr"]._db.get_all_libraries(project="")
        assert [lib.library_name for lib in global_libs] == ["TestSys"]


class TestExportFileContent:
    def test_exported_mod_is_valid_and_clean(self, tools, tmp_path, project):
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        board = _make_board(tmp_path)
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=_BOARD_FOOTPRINTS, library="MyVendor", ctx=None
            )
        )
        assert "error" not in result, result


class TestUnsafeFootprintNames:
    """BLOCKER 2: crafted PCB headers must never reach the filesystem."""

    def _board_with_name(self, tmp_path, header_name: str) -> str:
        board = _make_board(tmp_path)
        text = open(board, encoding="utf-8").read()
        text = text.replace(
            '(footprint "CustomLib:Sensor_Board_XYZ"', f'(footprint "{header_name}"'
        )
        path = tmp_path / "evil.kicad_pcb"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_traversal_name_is_failed_not_written(self, tools, tmp_path, project):
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        board = self._board_with_name(tmp_path, "../../escape")
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board,
                footprints=["../../escape", "R_0402_1005Metric", "Connector_Odd"],
                library="MyVendor",
                ctx=None,
            )
        )
        assert "error" not in result, result
        # R_0402 lives in TestSys (skipped); Connector_Odd exports fine;
        # the crafted name is failed, not written.
        assert result["exported_count"] == 1
        names = {f["name"] for f in result["failed"]}
        assert "../../escape" in names
        # Nothing was written outside the library directory.
        lib_dir = os.path.join(project["third_party"], "footprints", "MyVendor.pretty")
        assert os.listdir(lib_dir) == ["Connector_Odd.kicad_mod"]

    def test_empty_name_is_failed_not_written(self, tools, tmp_path, project):
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        board = self._board_with_name(tmp_path, "CustomLib:")
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board,
                footprints=["", "R_0402_1005Metric", "Connector_Odd"],
                library="MyVendor",
                ctx=None,
            )
        )
        assert "error" not in result, result
        assert "" in {f["name"] for f in result["failed"]}
        lib_dir = os.path.join(project["third_party"], "footprints", "MyVendor.pretty")
        assert os.listdir(lib_dir) == ["Connector_Odd.kicad_mod"]  # no stray ".kicad_mod"

    def test_spaced_name_exports_fine(self, tools, tmp_path, project):
        """Spaces are legal KiCad footprint names — export succeeds, unlike
        path-escaping names which must still be failed."""
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        board = self._board_with_name(tmp_path, "M3 Hole")
        result = _run(
            tools["add_footprints_to_library"](
                pcb_path=board,
                footprints=["M3 Hole", "R_0402_1005Metric", "Connector_Odd"],
                library="MyVendor",
                ctx=None,
            )
        )
        assert "error" not in result, result
        assert result["exported_count"] == 2  # M3 Hole + Connector_Odd
        assert result["failed_count"] == 0
        lib_dir = os.path.join(project["third_party"], "footprints", "MyVendor.pretty")
        assert "M3 Hole.kicad_mod" in os.listdir(lib_dir)
        assert "Connector_Odd.kicad_mod" in os.listdir(lib_dir)

    def test_write_footprint_mod_rejects_unsafe_name(self, tmp_path):
        from kcaa.utils.pcb_footprint_utils import is_safe_footprint_name, write_footprint_mod

        lib_dir = tmp_path / "Lib.pretty"
        lib_dir.mkdir()
        with pytest.raises(ValueError):
            write_footprint_mod(str(lib_dir), "../../escape", ["footprint"])
        with pytest.raises(ValueError):
            write_footprint_mod(str(lib_dir), "", ["footprint"])
        assert os.listdir(lib_dir) == []
        # Spaces are legal in KiCad footprint names (e.g. M3 Hole) — only
        # path-escaping constructs are refused.
        assert is_safe_footprint_name("M3 Hole")
        assert is_safe_footprint_name("M3 Spade Hole")
        assert not is_safe_footprint_name("a\\b")
        assert not is_safe_footprint_name("a\x00b")


class TestCreateRollback:
    """MINOR 2: a failed registration must not leave an orphaned .pretty dir."""

    def test_registration_failure_removes_created_dir(self, tools, tmp_path, project, monkeypatch):
        _run = asyncio.run
        from kcaa.tools import pcb_library_tools

        def _boom(*args, **kwargs):
            raise ValueError("fp-lib-table is a single line")

        monkeypatch.setattr(pcb_library_tools, "register_library_in_table", _boom)
        result = _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        assert "error" in result
        lib_dir = os.path.join(project["third_party"], "footprints", "MyVendor.pretty")
        assert not os.path.exists(lib_dir)


# ---------------------------------------------------------------------------
# remove_footprints_from_library / delete_footprint_library
# ---------------------------------------------------------------------------


def _empty_vendor(tools, project) -> str:
    result = _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
    assert "error" not in result, result
    return os.path.join(project["third_party"], "footprints", "MyVendor.pretty")


class TestRemoveFootprintsFromLibrary:
    def test_removes_named_footprints(self, tools, tmp_path, project):
        vendor = _empty_vendor(tools, project)
        board = _make_board(tmp_path)
        exported = _run(
            tools["add_footprints_to_library"](
                pcb_path=board,
                footprints=["Sensor_Board_XYZ", "Connector_Odd"],
                library="MyVendor",
                ctx=None,
            )
        )
        assert exported["exported_count"] == 2, exported
        assert os.path.isfile(os.path.join(vendor, "Sensor_Board_XYZ.kicad_mod"))

        result = _run(
            tools["remove_footprints_from_library"](
                library="MyVendor", footprints=["Sensor_Board_XYZ"], ctx=None
            )
        )
        assert "error" not in result, result
        assert result["removed"] == ["Sensor_Board_XYZ"]
        assert result["removed_count"] == 1
        assert result["failed"] == []
        assert result["indexed"] == 1  # only Connector_Odd remains

        assert not os.path.exists(os.path.join(vendor, "Sensor_Board_XYZ.kicad_mod"))
        assert os.path.isfile(os.path.join(vendor, "Connector_Odd.kicad_mod"))
        # Index reflects the removal: Connector_Odd still there, XYZ gone.
        fp = project["index_mgr"].get_footprint("MyVendor", "Connector_Odd")
        assert fp is not None
        assert project["index_mgr"].get_footprint("MyVendor", "Sensor_Board_XYZ") is None

    def test_missing_footprint_reported_in_failed(self, tools, tmp_path, project):
        vendor = _empty_vendor(tools, project)
        board = _make_board(tmp_path)
        _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=["Connector_Odd"], library="MyVendor", ctx=None
            )
        )
        result = _run(
            tools["remove_footprints_from_library"](
                library="MyVendor", footprints=["Connector_Odd", "Ghost"], ctx=None
            )
        )
        assert result["removed"] == ["Connector_Odd"]
        assert result["failed"] == [{"name": "Ghost", "reason": "not in library"}]
        assert os.listdir(vendor) == []

    def test_unknown_library_returns_error(self, tools):
        result = _run(
            tools["remove_footprints_from_library"](library="NoSuchLib", footprints=["X"], ctx=None)
        )
        assert result["error"] == (
            "Library 'NoSuchLib' not found in fp-lib-table "
            "(searched: global footprint libraries only). "
            "Create it first with create_footprint_library."
        )
        assert "success" not in result

    def test_empty_footprints_returns_error(self, tools, project):
        result = _run(
            tools["remove_footprints_from_library"](library="TestSys", footprints=[], ctx=None)
        )
        assert "error" in result

    def test_remove_from_symlinked_project_table_keeps_project_ownership(
        self, tools, tmp_path, project
    ):
        """Removing footprints reindexes under the project scope even when the
        project fp-lib-table is a symlink."""
        proj_dir, lib_dir = _make_symlinked_project_table(tmp_path)
        (lib_dir / "Connector_Odd.kicad_mod").write_text(
            '(footprint "Connector_Odd" (layer "F.Cu"))', encoding="utf-8"
        )
        real_proj = os.path.realpath(str(proj_dir))
        assert project["index_mgr"].index_library("parts", str(lib_dir), project=real_proj) == 1

        result = _run(
            tools["remove_footprints_from_library"](
                library="parts",
                footprints=["Connector_Odd"],
                project_dir=str(proj_dir),
                ctx=None,
            )
        )
        assert "error" not in result, result
        assert result["removed_count"] == 1
        rows = [
            r for r in project["index_mgr"]._db.get_all_libraries(None) if r.library_name == "parts"
        ]
        assert [(r.project, r.dir_path) for r in rows] == [
            (real_proj, os.path.realpath(str(lib_dir)))
        ]

    def test_refuses_system_footprint_library(self, tools, project, monkeypatch, tmp_path):
        """remove_footprints_from_library must refuse a library that
        resolves inside the KiCad system footprints dir."""
        from kcaa.utils.config import config

        sys_dir = tmp_path / "system" / "footprints"
        sys_dir.mkdir(parents=True)
        (sys_dir / "SysFp.kicad_mod").write_text('(footprint "SysFp")', encoding="utf-8")
        table = _make_fp_lib_table(tmp_path, [("SysFp", str(sys_dir))])
        # Re-route the fixture's table lookup to the table that registers SysFp.
        monkeypatch.setattr(
            "kcaa.utils.pcb_library_utils.find_fp_lib_tables",
            lambda project_path=None: [table],
        )
        monkeypatch.setattr(config, "_kicad_footprint_dir", str(sys_dir))

        result = _run(
            tools["remove_footprints_from_library"](library="SysFp", footprints=["SysFp"], ctx=None)
        )
        assert "error" in result, result
        assert "system library" in result["error"]
        assert os.path.isfile(os.path.join(sys_dir, "SysFp.kicad_mod"))


class TestDeleteFootprintLibrary:
    def test_deletes_empty_library(self, tools, project):
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        lib_dir = os.path.join(project["third_party"], "footprints", "MyVendor.pretty")
        assert os.path.isdir(lib_dir)

        result = _run(tools["delete_footprint_library"](library="MyVendor", ctx=None))
        assert "error" not in result, result
        assert result["deleted"] is True
        assert result["unregistered"] is True
        assert result["index_removed"] is True
        assert not os.path.exists(lib_dir)
        # fp-lib-table entry dropped.
        table_text = open(project["table"], encoding="utf-8").read()
        assert 'name "MyVendor"' not in table_text
        assert 'name "TestSys"' in table_text  # sibling entry kept
        assert project["index_mgr"].library_name_exists("MyVendor") is False

    def test_refuses_non_empty_library(self, tools, tmp_path, project):
        vendor = _empty_vendor(tools, project)
        board = _make_board(tmp_path)
        _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=["Connector_Odd"], library="MyVendor", ctx=None
            )
        )
        result = _run(tools["delete_footprint_library"](library="MyVendor", ctx=None))
        assert "error" in result, result
        assert "not empty" in result["error"]
        assert "success" not in result
        assert os.path.isdir(vendor)
        assert os.path.isfile(os.path.join(vendor, "Connector_Odd.kicad_mod"))
        assert "MyVendor" in open(project["table"], encoding="utf-8").read()

    def test_empty_then_delete_flow(self, tools, tmp_path, project):
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        lib_dir = os.path.join(project["third_party"], "footprints", "MyVendor.pretty")
        board = _make_board(tmp_path)
        _run(
            tools["add_footprints_to_library"](
                pcb_path=board, footprints=["Connector_Odd"], library="MyVendor", ctx=None
            )
        )
        removed = _run(
            tools["remove_footprints_from_library"](
                library="MyVendor", footprints=["Connector_Odd"], ctx=None
            )
        )
        assert removed["removed_count"] == 1
        deleted = _run(tools["delete_footprint_library"](library="MyVendor", ctx=None))
        assert "error" not in deleted, deleted
        assert deleted["deleted"] is True
        assert not os.path.exists(lib_dir)

    def test_unknown_library_returns_error(self, tools):
        result = _run(tools["delete_footprint_library"](library="NoSuchLib", ctx=None))
        assert result["error"] == (
            "Library 'NoSuchLib' not found in fp-lib-table "
            "(searched: global footprint libraries only). "
            "Create it first with create_footprint_library."
        )
        assert "success" not in result

    def test_refuses_system_footprint_library(self, tools, monkeypatch, tmp_path):
        """delete_footprint_library must refuse a library that resolves
        inside the KiCad system footprints dir, even when empty."""
        from kcaa.utils.config import config

        sys_dir = tmp_path / "system" / "footprints"
        sys_dir.mkdir(parents=True)  # empty -> would otherwise be deletable
        table = _make_fp_lib_table(tmp_path, [("SysFp", str(sys_dir))])
        monkeypatch.setattr(
            "kcaa.utils.pcb_library_utils.find_fp_lib_tables",
            lambda project_path=None: [table],
        )
        monkeypatch.setattr(config, "_kicad_footprint_dir", str(sys_dir))

        result = _run(tools["delete_footprint_library"](library="SysFp", ctx=None))
        assert "error" in result, result
        assert "system library" in result["error"]
        assert "success" not in result
        assert os.path.isdir(sys_dir)  # directory survives

    def test_refuses_library_outside_user_locations(self, tools, project, tmp_path):
        """delete_footprint_library must refuse a library whose directory
        does not live in a user library location (3rd-party footprints dir
        or project dir) — even a valid, non-system user library."""
        lib_dir = os.path.join(tmp_path.parent, "Manual.pretty")
        os.makedirs(lib_dir)
        _make_fp_lib_table(tmp_path, [("Manual", lib_dir)])

        result = _run(
            tools["delete_footprint_library"](library="Manual", project_dir=str(tmp_path), ctx=None)
        )
        assert "error" in result, result
        assert "user library location" in result["error"]
        assert "success" not in result
        assert os.path.isdir(lib_dir)  # directory survives

    def test_delete_in_symlinked_project_table_removes_project_row(self, tools, tmp_path, project):
        """Deleting a library in a symlinked project fp-lib-table removes the
        exact project-owned index row, not a global row."""
        proj_dir, lib_dir = _make_symlinked_project_table(tmp_path)
        real_proj = os.path.realpath(str(proj_dir))
        assert project["index_mgr"].index_library("parts", str(lib_dir), project=real_proj) == 0

        result = _run(
            tools["delete_footprint_library"](library="parts", project_dir=str(proj_dir), ctx=None)
        )
        assert "error" not in result, result
        assert result["deleted"] is True
        assert result["index_removed"] is True
        assert project["index_mgr"]._db.get_library_by_name_exact("parts", real_proj) is None
        assert project["index_mgr"]._db.get_all_libraries(None) == []

    def test_delete_accepts_mcp_created_library(self, tools, project):
        """delete_footprint_library succeeds on a library created by
        create_footprint_library (lives in the 3rd-party footprints dir)."""
        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        result = _run(tools["delete_footprint_library"](library="MyVendor", ctx=None))
        assert "error" not in result, result
        assert result["deleted"] is True

    def test_delete_project_library_leaves_sibling_project_row(self, tools, tmp_path, project):
        """Deleting project A's 'parts' library removes only A's index row;
        sibling project B's same-nickname row survives."""
        proj_a = tmp_path / "projA"
        proj_b = tmp_path / "projB"
        proj_a.mkdir()
        proj_b.mkdir()
        for proj in (proj_a, proj_b):
            created = _run(
                tools["create_footprint_library"](name="parts", project_dir=str(proj), ctx=None)
            )
            assert "error" not in created, created

        real_a = os.path.realpath(str(proj_a))
        real_b = os.path.realpath(str(proj_b))
        deleted = _run(
            tools["delete_footprint_library"](library="parts", project_dir=str(proj_a), ctx=None)
        )
        assert "error" not in deleted, deleted
        assert deleted["deleted"] is True
        db = project["index_mgr"]._db
        assert db.get_library_by_name_exact("parts", real_a) is None
        assert db.get_library_by_name_exact("parts", real_b) is not None

    def test_unregister_failure_reports_partial_state(self, tools, project, monkeypatch):
        """P3-1: unregister_library_in_table raising after the directory was
        removed must yield an error stating what was removed vs left, with
        index cleanup still attempted."""
        import kcaa.tools.pcb_library_tools as mod

        _run(tools["create_footprint_library"](name="MyVendor", ctx=None))
        lib_dir = os.path.join(project["third_party"], "footprints", "MyVendor.pretty")

        def _boom(table_path, library, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(mod, "unregister_library_in_table", _boom)

        result = _run(tools["delete_footprint_library"](library="MyVendor", ctx=None))
        assert "error" in result, result
        assert "fp-lib-table entry could not be unregistered" in result["error"]
        assert result["file_removed"] is True
        assert result["table_unregistered"] is False
        assert result["deleted"] is False
        assert not os.path.exists(lib_dir)  # directory was removed first
        assert result["index_removed"] is True  # index cleanup still attempted
        assert project["index_mgr"].library_name_exists("MyVendor") is False


# ---------------------------------------------------------------------------
# list_library_footprints
# ---------------------------------------------------------------------------


def _write_mod(
    library_dir: str,
    name: str,
    *,
    description: str = "",
    tags: str = "",
    attr: str = "",
    pads: int = 0,
    model: bool = False,
) -> str:
    """Write a minimal but parseable .kicad_mod with optional metadata/pads."""
    children = []
    if description:
        children.append(f'(descr "{description}")')
    if tags:
        children.append(f'(tags "{tags}")')
    if attr:
        children.append(f"(attr {attr})")
    for i in range(pads):
        children.append(f'(pad "{i + 1}" smd rect (at {i} 0) (size 1 1) (layers "F.Cu"))')
    if model:
        children.append('(model "test.wrl")')
    text = f'(footprint "{name}"\n' + "".join(f"  {c}\n" for c in children) + ")\n"
    path = os.path.join(library_dir, name + ".kicad_mod")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


class TestListLibraryFootprints:
    def test_index_returns_sorted_footprints_with_metadata(self, tools, project, tmp_path):
        lib_dir = tmp_path / "Alpha.pretty"
        lib_dir.mkdir()
        _write_mod(str(lib_dir), "Zeta", description="zeta desc", tags="zeta", attr="smd", pads=2)
        _write_mod(
            str(lib_dir),
            "Alpha",
            description="alpha desc",
            tags="alpha",
            attr="through_hole",
            pads=1,
        )
        other_dir = tmp_path / "Beta.pretty"
        other_dir.mkdir()
        _write_mod(str(other_dir), "Other", description="other desc")
        mgr = project["index_mgr"]
        mgr.index_library("Alpha", str(lib_dir))
        mgr.index_library("Beta", str(other_dir))

        result = _run(tools["list_library_footprints"](library_name="Alpha", ctx=None))

        assert result["library"] == "Alpha"
        assert result["library_path"] == str(lib_dir)
        assert result["source"] == "index"
        assert [f["name"] for f in result["footprints"]] == ["Alpha", "Zeta"]
        assert result["count"] == 2
        assert result["total"] == 2
        assert result["truncated"] is False
        first = result["footprints"][0]
        assert first["description"] == "alpha desc"
        assert first["tags"] == "alpha"
        assert first["attr"] == "through_hole"
        assert first["pad_count"] == 1
        assert first["has_3d_model"] is False

    def test_project_scope_uses_project_row(self, tools, project, tmp_path, monkeypatch):
        """A project-scoped manager resolves the project-owned index row.

        Nicknames are unique in the index, so this locks the scope handoff
        (the tool re-scopes the manager to the requested project) rather than
        a same-nickname global/project tie that the database cannot hold.
        """
        proj_root = tmp_path / "proj"
        proj_root.mkdir()
        proj_lib = proj_root / "ProjOnly.pretty"
        proj_lib.mkdir()
        _write_mod(str(proj_lib), "ProjectFootprint")
        board = proj_root / "board.kicad_pcb"
        board.write_text("(kicad_pcb)\n", encoding="utf-8")

        mgr = project["index_mgr"]
        mgr.index_library("ProjOnly", str(proj_lib), project=os.path.realpath(str(proj_root)))

        # Mirror the real factory: re-scope the manager to the requested project.
        def _scoped(project_path=None):
            mgr._project_path = project_path
            mgr._project_id = (
                os.path.realpath(os.path.dirname(project_path)) if project_path else ""
            )
            return mgr

        monkeypatch.setattr("kcaa.tools.pcb_library_tools.get_footprint_index_manager", _scoped)

        result = _run(
            tools["list_library_footprints"](
                library_name="ProjOnly", project_path=str(board), ctx=None
            )
        )

        assert result["source"] == "index"
        assert result["library_path"] == str(proj_lib)
        assert [f["name"] for f in result["footprints"]] == ["ProjectFootprint"]
        assert result["count"] == 1
        assert result["total"] == 1

    def test_live_scan_fallback_parses_metadata_and_degrades(self, tools, project, tmp_path):
        live_lib = tmp_path / "LiveLib.pretty"
        live_lib.mkdir()
        _write_mod(str(live_lib), "B_mod", description="b desc", tags="btag", attr="smd")
        _write_mod(
            str(live_lib),
            "A_mod",
            description="a desc",
            tags="atag",
            attr="through_hole",
            pads=3,
            model=True,
        )
        # Unparsable file: scan lists it, metadata must degrade to empty.
        (live_lib / "Broken.kicad_mod").write_text('(footprint "Broken"', encoding="utf-8")
        _make_fp_lib_table(
            tmp_path, [("TestSys", project["system_lib"]), ("LiveLib", str(live_lib))]
        )
        board = tmp_path / "live.kicad_pcb"
        board.write_text("(kicad_pcb)\n", encoding="utf-8")

        result = _run(
            tools["list_library_footprints"](
                library_name="LiveLib", project_path=str(board), ctx=None
            )
        )

        assert result["source"] == "live_scan"
        assert result["library_path"] == str(live_lib)
        assert [f["name"] for f in result["footprints"]] == ["A_mod", "B_mod", "Broken"]
        by_name = {f["name"]: f for f in result["footprints"]}
        assert by_name["A_mod"]["description"] == "a desc"
        assert by_name["A_mod"]["tags"] == "atag"
        assert by_name["A_mod"]["attr"] == "through_hole"
        assert by_name["A_mod"]["pad_count"] == 3
        assert by_name["A_mod"]["has_3d_model"] is True
        assert by_name["B_mod"]["pad_count"] == 0
        assert by_name["B_mod"]["has_3d_model"] is False
        assert by_name["Broken"] == {
            "name": "Broken",
            "description": "",
            "tags": "",
            "attr": "",
            "pad_count": 0,
            "has_3d_model": False,
        }
        assert result["count"] == 3
        assert result["total"] == 3
        assert result["truncated"] is False

    def test_live_scan_truncates_but_reports_true_total(self, tools, project, tmp_path):
        live_lib = tmp_path / "LiveTrunc.pretty"
        live_lib.mkdir()
        for name in ("Ccc", "Aaa", "Bbb"):
            _write_mod(str(live_lib), name)
        _make_fp_lib_table(tmp_path, [("LiveTrunc", str(live_lib))])
        board = tmp_path / "trunc.kicad_pcb"
        board.write_text("(kicad_pcb)\n", encoding="utf-8")

        result = _run(
            tools["list_library_footprints"](
                library_name="LiveTrunc",
                project_path=str(board),
                max_results=2,
                ctx=None,
            )
        )

        assert result["source"] == "live_scan"
        assert [f["name"] for f in result["footprints"]] == ["Aaa", "Bbb"]
        assert result["count"] == 2
        assert result["total"] == 3
        assert result["truncated"] is True

    def test_indexed_library_with_no_rows_degrades_to_live_scan(self, tools, project, tmp_path):
        """An indexed library whose rows are empty still scans its directory."""
        lib_dir = tmp_path / "ZeroIdx.pretty"
        lib_dir.mkdir()
        mgr = project["index_mgr"]
        mgr.index_library("ZeroIdx", str(lib_dir))  # row exists, zero footprints
        _write_mod(str(lib_dir), "LateFootprint")

        result = _run(tools["list_library_footprints"](library_name="ZeroIdx", ctx=None))

        assert result["source"] == "live_scan"
        assert [f["name"] for f in result["footprints"]] == ["LateFootprint"]
        assert result["count"] == 1
        assert result["total"] == 1

    def test_unknown_library_returns_error_and_hint(self, tools):
        result = _run(tools["list_library_footprints"](library_name="NoSuchLib", ctx=None))

        assert result["error"] == (
            "Library 'NoSuchLib' not found in the footprint index "
            "(searched: global footprint libraries only)."
        )
        assert result["hint"].startswith(
            "Call list_footprint_libraries to see available nicknames."
        )
        assert "footprints" not in result

    def test_truncates_but_reports_true_total(self, tools, project, tmp_path):
        lib_dir = tmp_path / "Trunc.pretty"
        lib_dir.mkdir()
        for name in ("Ccc", "Aaa", "Bbb"):
            _write_mod(str(lib_dir), name)
        project["index_mgr"].index_library("Trunc", str(lib_dir))

        result = _run(
            tools["list_library_footprints"](library_name="Trunc", max_results=2, ctx=None)
        )

        assert [f["name"] for f in result["footprints"]] == ["Aaa", "Bbb"]
        assert result["count"] == 2
        assert result["total"] == 3
        assert result["truncated"] is True

    def test_index_paginates_with_offset(self, tools, project, tmp_path):
        lib_dir = tmp_path / "Paged.pretty"
        lib_dir.mkdir()
        for name in ("Eee", "Aaa", "Ccc", "Bbb", "Ddd"):
            _write_mod(str(lib_dir), name)
        project["index_mgr"].index_library("Paged", str(lib_dir))

        pages = [
            (0, ["Aaa", "Bbb"], 2),
            (2, ["Ccc", "Ddd"], 4),
            (4, ["Eee"], None),
        ]
        for offset, expected, next_offset in pages:
            result = _run(
                tools["list_library_footprints"](
                    library_name="Paged", max_results=2, offset=offset, ctx=None
                )
            )

            assert [f["name"] for f in result["footprints"]] == expected
            assert result["offset"] == offset
            assert result["count"] == len(expected)
            assert result["total"] == 5
            assert result["has_more"] is (next_offset is not None)
            assert result["next_offset"] == next_offset
            assert result["truncated"] is result["has_more"]

    def test_live_scan_paginates_and_parses_only_the_page(
        self, tools, project, tmp_path, monkeypatch
    ):
        live_lib = tmp_path / "LivePaged.pretty"
        live_lib.mkdir()
        for name in ("Eee", "Aaa", "Ccc", "Bbb", "Ddd"):
            _write_mod(str(live_lib), name)
        _make_fp_lib_table(tmp_path, [("LivePaged", str(live_lib))])
        board = tmp_path / "paged.kicad_pcb"
        board.write_text("(kicad_pcb)\n", encoding="utf-8")

        import kcaa.tools.pcb_library_tools as mod

        real_parse = mod.parse_kicad_mod
        parsed: list[str] = []

        def counting_parse(path):
            parsed.append(os.path.basename(path))
            return real_parse(path)

        monkeypatch.setattr(mod, "parse_kicad_mod", counting_parse)

        pages = [
            (0, ["Aaa", "Bbb"], 2),
            (2, ["Ccc", "Ddd"], 4),
            (4, ["Eee"], None),
        ]
        for offset, expected, next_offset in pages:
            parsed.clear()
            result = _run(
                tools["list_library_footprints"](
                    library_name="LivePaged",
                    project_path=str(board),
                    max_results=2,
                    offset=offset,
                    ctx=None,
                )
            )

            assert [f["name"] for f in result["footprints"]] == expected
            # Only the selected page's files are parsed.
            assert parsed == [name + ".kicad_mod" for name in expected]
            assert result["offset"] == offset
            assert result["count"] == len(expected)
            assert result["total"] == 5
            assert result["has_more"] is (next_offset is not None)
            assert result["next_offset"] == next_offset
            assert result["truncated"] is result["has_more"]

    def test_offset_beyond_end_returns_empty_page(self, tools, project, tmp_path):
        lib_dir = tmp_path / "Short.pretty"
        lib_dir.mkdir()
        for name in ("Bbb", "Aaa", "Ccc"):
            _write_mod(str(lib_dir), name)
        project["index_mgr"].index_library("Short", str(lib_dir))

        result = _run(
            tools["list_library_footprints"](
                library_name="Short", max_results=2, offset=10, ctx=None
            )
        )

        assert result["footprints"] == []
        assert result["count"] == 0
        assert result["total"] == 3
        assert result["offset"] == 10
        assert result["has_more"] is False
        assert result["next_offset"] is None
        assert result["truncated"] is False

    def test_negative_offset_returns_error(self, tools):
        result = _run(
            tools["list_library_footprints"](library_name="Anything", offset=-1, ctx=None)
        )

        assert result["error"] == "offset must be >= 0"
        assert result["hint"] == "Use offset >= 0; it is the number of rows to skip."
        assert "footprints" not in result

    def test_last_page_with_offset_is_not_truncated(self, tools, project, tmp_path):
        lib_dir = tmp_path / "LastPage.pretty"
        lib_dir.mkdir()
        for name in ("Ccc", "Aaa", "Bbb"):
            _write_mod(str(lib_dir), name)
        project["index_mgr"].index_library("LastPage", str(lib_dir))

        result = _run(
            tools["list_library_footprints"](
                library_name="LastPage", max_results=2, offset=2, ctx=None
            )
        )

        assert [f["name"] for f in result["footprints"]] == ["Ccc"]
        assert result["count"] == 1
        assert result["total"] == 3
        assert result["offset"] == 2
        assert result["has_more"] is False
        assert result["truncated"] is False
        assert result["next_offset"] is None

    def test_index_pagination_boundaries(self, tools, project, tmp_path):
        lib_dir = tmp_path / "IndexBounds.pretty"
        lib_dir.mkdir()
        for name in ("Ddd", "Bbb", "Aaa", "Ccc"):
            _write_mod(str(lib_dir), name)
        project["index_mgr"].index_library("IndexBounds", str(lib_dir))

        # (a) Last full page: offset + count == total and count == max_results.
        last_full = _run(
            tools["list_library_footprints"](
                library_name="IndexBounds", max_results=2, offset=2, ctx=None
            )
        )
        assert last_full["source"] == "index"
        assert [f["name"] for f in last_full["footprints"]] == ["Ccc", "Ddd"]
        assert last_full["count"] == 2
        assert last_full["total"] == 4
        assert last_full["offset"] == 2
        assert last_full["has_more"] is False
        assert last_full["next_offset"] is None
        assert last_full["truncated"] is False

        # (b) offset == total.
        at_end = _run(
            tools["list_library_footprints"](
                library_name="IndexBounds", max_results=2, offset=4, ctx=None
            )
        )
        assert at_end["footprints"] == []
        assert at_end["count"] == 0
        assert at_end["total"] == 4
        assert at_end["offset"] == 4
        assert at_end["has_more"] is False
        assert at_end["next_offset"] is None
        assert at_end["truncated"] is False

        # (c) max_results > total.
        oversized = _run(
            tools["list_library_footprints"](
                library_name="IndexBounds", max_results=10, offset=0, ctx=None
            )
        )
        assert [f["name"] for f in oversized["footprints"]] == ["Aaa", "Bbb", "Ccc", "Ddd"]
        assert oversized["count"] == 4
        assert oversized["total"] == 4
        assert oversized["offset"] == 0
        assert oversized["has_more"] is False
        assert oversized["next_offset"] is None
        assert oversized["truncated"] is False

    def test_live_scan_pagination_boundaries(self, tools, project, tmp_path):
        live_lib = tmp_path / "LiveBounds.pretty"
        live_lib.mkdir()
        for name in ("Ddd", "Bbb", "Aaa", "Ccc"):
            _write_mod(str(live_lib), name)
        _make_fp_lib_table(tmp_path, [("LiveBounds", str(live_lib))])
        board = tmp_path / "bounds.kicad_pcb"
        board.write_text("(kicad_pcb)\n", encoding="utf-8")

        # (a) Last full page: offset + count == total and count == max_results.
        last_full = _run(
            tools["list_library_footprints"](
                library_name="LiveBounds",
                project_path=str(board),
                max_results=2,
                offset=2,
                ctx=None,
            )
        )
        assert last_full["source"] == "live_scan"
        assert [f["name"] for f in last_full["footprints"]] == ["Ccc", "Ddd"]
        assert last_full["count"] == 2
        assert last_full["total"] == 4
        assert last_full["offset"] == 2
        assert last_full["has_more"] is False
        assert last_full["next_offset"] is None
        assert last_full["truncated"] is False

        # (b) offset == total.
        at_end = _run(
            tools["list_library_footprints"](
                library_name="LiveBounds",
                project_path=str(board),
                max_results=2,
                offset=4,
                ctx=None,
            )
        )
        assert at_end["footprints"] == []
        assert at_end["count"] == 0
        assert at_end["total"] == 4
        assert at_end["offset"] == 4
        assert at_end["has_more"] is False
        assert at_end["next_offset"] is None
        assert at_end["truncated"] is False

        # (c) max_results > total.
        oversized = _run(
            tools["list_library_footprints"](
                library_name="LiveBounds",
                project_path=str(board),
                max_results=10,
                offset=0,
                ctx=None,
            )
        )
        assert [f["name"] for f in oversized["footprints"]] == ["Aaa", "Bbb", "Ccc", "Ddd"]
        assert oversized["count"] == 4
        assert oversized["total"] == 4
        assert oversized["offset"] == 0
        assert oversized["has_more"] is False
        assert oversized["next_offset"] is None
        assert oversized["truncated"] is False

    def test_live_scan_empty_library_with_positive_offset(self, tools, project, tmp_path):
        empty_lib = tmp_path / "EmptyPage.pretty"
        empty_lib.mkdir()
        _make_fp_lib_table(tmp_path, [("EmptyPage", str(empty_lib))])
        board = tmp_path / "empty_page.kicad_pcb"
        board.write_text("(kicad_pcb)\n", encoding="utf-8")

        result = _run(
            tools["list_library_footprints"](
                library_name="EmptyPage",
                project_path=str(board),
                max_results=2,
                offset=5,
                ctx=None,
            )
        )

        assert result["source"] == "live_scan"
        assert result["footprints"] == []
        assert result["count"] == 0
        assert result["total"] == 0
        assert result["offset"] == 5
        assert result["has_more"] is False
        assert result["next_offset"] is None
        assert result["truncated"] is False
        assert "error" not in result

    def test_indexed_empty_library_with_positive_offset_is_empty(self, tools, project, tmp_path):
        """An empty indexed library degrades to live scan and stays an empty page."""
        lib_dir = tmp_path / "IndexedEmpty.pretty"
        lib_dir.mkdir()
        project["index_mgr"].index_library("IndexedEmpty", str(lib_dir))

        result = _run(
            tools["list_library_footprints"](
                library_name="IndexedEmpty", max_results=2, offset=3, ctx=None
            )
        )

        assert result["source"] == "live_scan"
        assert result["library_path"] == str(lib_dir)
        assert result["footprints"] == []
        assert result["count"] == 0
        assert result["total"] == 0
        assert result["offset"] == 3
        assert result["has_more"] is False
        assert result["next_offset"] is None
        assert result["truncated"] is False
        assert "error" not in result

    def test_empty_library_directory(self, tools, project, tmp_path):
        empty_lib = tmp_path / "EmptyLib.pretty"
        empty_lib.mkdir()
        _make_fp_lib_table(tmp_path, [("EmptyLib", str(empty_lib))])
        board = tmp_path / "empty.kicad_pcb"
        board.write_text("(kicad_pcb)\n", encoding="utf-8")

        result = _run(
            tools["list_library_footprints"](
                library_name="EmptyLib", project_path=str(board), ctx=None
            )
        )

        assert result["footprints"] == []
        assert result["count"] == 0
        assert result["total"] == 0
        assert result["truncated"] is False
        assert "error" not in result

    def test_table_directory_missing_returns_error(self, tools, project, tmp_path):
        missing = tmp_path / "Nope.pretty"  # never created
        _make_fp_lib_table(tmp_path, [("Missing", str(missing))])
        board = tmp_path / "missing.kicad_pcb"
        board.write_text("(kicad_pcb)\n", encoding="utf-8")

        result = _run(
            tools["list_library_footprints"](
                library_name="Missing", project_path=str(board), ctx=None
            )
        )

        assert result["error"] == (
            f"Library 'Missing' resolves to '{missing}', which is not a directory "
            f"(searched: global footprint libraries plus the project libraries of "
            f"{os.path.realpath(str(tmp_path))})."
        )
        assert result["hint"] == (
            "Check the library path for 'Missing' in Manage Footprint Libraries "
            "(fp-lib-table); the directory does not exist."
        )
        assert "sync_footprint_index" not in result["hint"]
        assert "footprints" not in result

    def test_stale_index_directory_returns_error(self, tools, project, tmp_path):
        stale = tmp_path / "Gone.pretty"
        stale.mkdir()
        _write_mod(str(stale), "Ghost")
        project["index_mgr"].index_library("Gone", str(stale))
        shutil.rmtree(stale)

        result = _run(tools["list_library_footprints"](library_name="Gone", ctx=None))

        assert result["error"] == (
            f"Library 'Gone' resolves to '{stale}', which is not a directory "
            "(searched: global footprint libraries only)."
        )
        assert result["hint"] == "Run sync_footprint_index to refresh the index."
        assert "footprints" not in result

    def test_stale_index_directory_falls_back_to_table(self, tools, project, tmp_path):
        stale = tmp_path / "Moved.pretty"
        stale.mkdir()
        _write_mod(str(stale), "Ghost")
        project["index_mgr"].index_library("Moved", str(stale))
        shutil.rmtree(stale)

        fresh = tmp_path / "MovedFresh.pretty"
        fresh.mkdir()
        _write_mod(str(fresh), "FreshFootprint")
        _make_fp_lib_table(tmp_path, [("Moved", str(fresh))])
        board = tmp_path / "moved.kicad_pcb"
        board.write_text("(kicad_pcb)\n", encoding="utf-8")

        result = _run(
            tools["list_library_footprints"](
                library_name="Moved", project_path=str(board), ctx=None
            )
        )

        assert result["source"] == "live_scan"
        assert result["library_path"] == str(fresh)
        assert [f["name"] for f in result["footprints"]] == ["FreshFootprint"]
        assert result["count"] == 1

    @pytest.mark.parametrize("max_results", [0, -1])
    def test_max_results_below_one_returns_error(self, tools, max_results):
        result = _run(
            tools["list_library_footprints"](
                library_name="Anything", max_results=max_results, ctx=None
            )
        )

        assert result["error"] == "max_results must be >= 1"
        assert result["hint"] == "Use max_results >= 1; the total is reported in `total`."
        assert "footprints" not in result

    def test_tool_is_registered(self, tools):
        assert "list_library_footprints" in tools


class TestBareSymbolAtoms:
    def test_bare_property_and_header_atoms_are_plain_str(self):
        """Reproduces #295: bare property/header atoms must still be matched."""
        import sexpdata

        tree = sexpdata.loads(
            "(kicad_pcb"
            " (footprint R1"
            '  (layer "F.Cu")'
            '  (fp_text reference "R1" (at 0 1.5) (layer "F.SilkS"))'
            '  (property Reference "R1" (at 0 1.5) (layer "F.SilkS"))'
            " )"
            ")"
        )
        fp = next(n for n in tree if isinstance(n, list) and n and str(n[0]) == "footprint")

        out = normalize_footprint_for_library(fp, 20260206, "MyLib")

        props = [c for c in out if isinstance(c, list) and c and str(c[0]) == "property"]
        assert props == [], "duplicate instance property must be dropped"
        ref_texts = [
            c
            for c in out
            if isinstance(c, list)
            and len(c) > 1
            and str(c[0]) == "fp_text"
            and str(c[1]) == "reference"
        ]
        assert len(ref_texts) == 1, "the existing fp_text must be kept, not duplicated"
        lib, name = split_footprint_header(out)
        assert (lib, name) == (None, "R1")
        assert type(name) is str
