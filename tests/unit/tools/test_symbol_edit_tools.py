"""
Tests for symbol_edit_tools.py (add_symbol_to_schematic /
remove_symbol_from_schematic).

All tests that write to disk work on a temporary copy of
tests/unit/tools/tools_test.kicad_sch so the original is never modified.

The SymbolExtractor / extract_lib_symbol_raw helper is NOT mocked.
Instead, tests/unit/tools/test_symbols.kicad_sym is used as a real library
fixture so the extraction runs on disk.  Only the index manager
(_get_index_manager) is patched to point records at that fixture file.
"""

import asyncio
import contextlib
import math
import os
from pathlib import Path
import shutil
import tempfile
from unittest.mock import MagicMock, patch

import pytest
import sexpdata
import skip

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

SCHEMATIC_PATH = str(Path(__file__).parent / "fixtures/tools_test.kicad_sch")
SHEET_SCHEMATIC_PATH = str(Path(__file__).parent / "fixtures/sheet_netlist_test.kicad_sch")
TEST_SYM_PATH = str(Path(__file__).parent / "fixtures/test_symbols.kicad_sym")
# U1 = myLib:DUAL with units 1 (100,100,90°) and 2 (120,100,0°).
MULTI_UNIT_PATH = str(Path(__file__).parent.parent / "utils/fixtures/multi_unit.kicad_sch")

# The symbol and library names used across tests.
_LIB_NAME = "Device"
_SYM_NAME = "R_Small"

# Library symbol carrying KiCad 9/10 private fields (issue #259).  The first
# property is private, proving it does not hijack Reference/Value selection;
# a second private field sits before Footprint/Datasheet/Description, proving
# those fields keep their own name/value instead of shifting.
_PRIVATE_FIELD_LIB_TEXT = """
(symbol "PrivateFields"
  (property private "KLC_S3.3" "The rectangle is not a symbol body but a graphical element"
    (at 0 -12.7 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
  (property "Value" "PrivateFields" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
  (property private "KLC_S4.1" "Pin numbers should not be visible when they match the pin name"
    (at 0 -10.16 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Footprint" "Package:PRIV" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Datasheet" "https://example.invalid/priv.pdf"
    (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Description" "Private field test symbol"
    (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (symbol "PrivateFields_0_1" (polyline (pts (xy -1 0) (xy 1 0))))
  (symbol "PrivateFields_1_1"
    (pin passive line (at 0 5.08 270) (length 2.54)
      (name "" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
)
"""

# Bare (unquoted) name/value atoms, which KiCad's field grammar also accepts.
_BARE_ATOM_LIB_TEXT = """
(symbol "BareAtoms"
  (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
  (property "Value" "BareAtoms" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
  (property Foo "bar" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Baz" qux (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (symbol "BareAtoms_1_1"
    (pin passive line (at 0 5.08 270) (length 2.54)
      (name "" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
)
"""

# A genuine user field whose *name* is the quoted string "private".
_QUOTED_PRIVATE_LIB_TEXT = """
(symbol "QuotedPrivate"
  (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
  (property "Value" "QuotedPrivate" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
  (property "private" "kept value" (at 0 0 0) (effects (font (size 1.27 1.27))))
  (symbol "QuotedPrivate_1_1"
    (pin passive line (at 0 5.08 270) (length 2.54)
      (name "" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
)
"""

# Private value containing an escaped quote and backslash.
_PRIVATE_ESCAPE_LIB_TEXT = r"""
(symbol "PrivateEscape"
  (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
  (property "Value" "PrivateEscape" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
  (property private "KLC_S3.3" "The \"value\" has a \\ backslash"
    (at 0 -12.7 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (symbol "PrivateEscape_1_1"
    (pin passive line (at 0 5.08 270) (length 2.54)
      (name "" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
)
"""

# A private field named Value must still be filtered like any mandatory field.
_PRIVATE_VALUE_LIB_TEXT = """
(symbol "PrivateValue"
  (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
  (property private "Value" "LIBVAL" (at 0 2.54 0)
    (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Value" "PrivateValue" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
  (property "Footprint" "Package:PV" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (symbol "PrivateValue_1_1"
    (pin passive line (at 0 5.08 270) (length 2.54)
      (name "" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
)
"""

# Asymmetric body (bbox centre is off-anchor and changes under 180/270) with a
# non-Reference field on the body's right side.  Used to prove that field
# offsets rotate in the world frame rather than the lib frame.
_ASYMMETRIC_LIB_TEXT = """
(symbol "Asym"
  (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
  (property "Value" "Asym" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
  (property "MPN" "XYZ-1" (at 5 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (symbol "Asym_0_1"
    (rectangle (start -1 2) (end 1 -1)))
  (symbol "Asym_0_2"
    (rectangle (start -4 20) (end 4 -10)))
  (symbol "Asym_1_1"
    (pin passive line (at -3 -0.5 0) (length 2)
      (name "" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
)
"""

# Base symbols for the (extends ...) merge tests (issue #261).  KLCBase
# carries two private fields plus an ordinary field shared with the variants;
# TLP3123 reproduces the stock KiCad 10 Relay_SolidState base.
EXTENDS_BASE_PATH = str(Path(__file__).parent / "fixtures/extends_base_symbols.kicad_sym")

# Base KLC_A/KLC_B + variant KLC_C/KLC_D: all four must survive the merge and
# the placement.  The ordinary "Shared" property exercises override semantics.
_EXTENDS_PRIVATE_LIB_TEXT = """
(symbol "DerivedPrivate"
  (extends "KLCBase")
  (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
  (property "Value" "DerivedPrivate" (at 0 2.54 0)
    (effects (font (size 1.27 1.27))))
  (property private "KLC_C" "Derived note C" (at 0 -10.16 0)
    (effects (font (size 1.27 1.27)) (hide yes)))
  (property private "KLC_D" "Derived note D" (at 0 -12.7 0)
    (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Shared" "derived-shared" (at 0 -15.24 0)
    (effects (font (size 1.27 1.27)) (hide yes)))
)
"""

# The variant redefines the base's KLC_B; the derived value must win and the
# name must appear exactly once.
_EXTENDS_OVERRIDE_LIB_TEXT = """
(symbol "DerivedOverride"
  (extends "KLCBase")
  (property private "KLC_B" "Derived note B" (at 0 -5.08 0)
    (effects (font (size 1.27 1.27)) (hide yes)))
  (property private "KLC_C" "Derived note C" (at 0 -10.16 0)
    (effects (font (size 1.27 1.27)) (hide yes)))
)
"""

# Same field name with a changed private flag: the variant node replaces the
# base node and the surviving node carries the variant's own marker.
_EXTENDS_PUBLIC_OVERRIDE_LIB_TEXT = """
(symbol "DerivedPublicOverride"
  (extends "KLCBase")
  (property "KLC_A" "Derived public note A" (at 0 -2.54 0)
    (effects (font (size 1.27 1.27)) (hide yes)))
)
"""

_EXTENDS_PRIVATE_OVERRIDE_PUBLIC_LIB_TEXT = """
(symbol "DerivedPrivateOverridePublic"
  (extends "KLCPublicBase")
  (property private "KLC_A" "Derived private note A" (at 0 -2.54 0)
    (effects (font (size 1.27 1.27)) (hide yes)))
)
"""

# Stock-shape derived symbol: Relay_SolidState/AQY282S extends TLP3123 and adds
# a single KLC note.  The base lives in EXTENDS_BASE_PATH.
_REAL_AQY282S_LIB_TEXT = """
(symbol "AQY282S"
  (extends "TLP3123")
  (property "Reference" "U" (at -5.08 5.08 0)
    (show_name no) (do_not_autoplace no)
    (effects (font (size 1.27 1.27)) (justify left)))
  (property "Value" "AQY282S" (at 0 5.08 0)
    (show_name no) (do_not_autoplace no)
    (effects (font (size 1.27 1.27)) (justify left)))
  (property "Footprint" "Package_SO:SO-4_4.4x4.3mm_P2.54mm" (at -5.08 -5.08 0)
    (show_name no) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27) (italic yes)) (justify left)))
  (property "Datasheet" "https://www.lcsc.com/datasheet/C5377929.pdf" (at 0 0 0)
    (show_name no) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27)) (justify left)))
  (property "Description" "Solid State Relay (Photo MOSFET) 60V, 0.5A, 2.5Ohm, SO-4"
    (at 0 0 0) (show_name no) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27))))
  (property private "KLC_S6.2" "1-Form-A describes the internal structure of the relay"
    (at 0 -7.62 0) (show_name yes) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27))))
  (property "ki_keywords" "MOSFET Output Photorelay 1-Form-A" (at 0 0 0)
    (show_name no) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27))))
  (property "ki_fp_filters" "SO*4.4x4.3mm*P2.54mm*" (at 0 0 0)
    (show_name no) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27))))
  (embedded_fonts no)
)
"""


# Minimal placed-symbol schematic that omits the optional ``dnp`` / ``on_board``
# flag nodes (but keeps ``in_pos_files``) — used to prove missing flags are
# inserted without disturbing existing nodes.
_MINIMAL_NO_FLAG_SCH_TEXT = """(kicad_sch (version 20260306) (generator "eeschema") (generator_version "10.0")
  (uuid "11111111-1111-1111-1111-111111111111") (paper "A4")
  (lib_symbols)
  (symbol (lib_id "Device:R_Small") (at 100 100 0) (unit 1) (body_style 1)
    (exclude_from_sim no) (in_bom yes) (in_pos_files yes)
    (uuid "22222222-2222-2222-2222-222222222222")
    (property "Reference" "R1" (at 0 0 0) (effects (font (size 1.27 1.27))))
    (property "Value" "R_Small" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (property "Description" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (pin "1" (uuid "33333333-3333-3333-3333-333333333333"))
    (instances (project "test" (path "/11111111-1111-1111-1111-111111111111"
      (reference "R1") (unit 1))))
  )
  (sheet_instances (path "/" (page "1")))
)
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_temp_copy() -> str:
    """Return path to a fresh temporary copy of tools_test.kicad_sch."""
    tmp = tempfile.NamedTemporaryFile(suffix=".kicad_sch", delete=False, dir=tempfile.gettempdir())
    tmp.close()
    shutil.copy(SCHEMATIC_PATH, tmp.name)
    return tmp.name


class _MockMCP:
    """Minimal FastMCP stand-in that captures @mcp.tool()-decorated functions."""

    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.symbol_edit_tools import register_symbol_edit_tools

    mock = _MockMCP()
    register_symbol_edit_tools(mock)
    return mock.tools


def _make_mock_manager(sym_path: str = TEST_SYM_PATH) -> MagicMock:
    """
    Return a mock SymbolIndexManager whose library/symbol records point at the
    given .kicad_sym fixture.  mtime and file_size are set to 0 so that
    extract_lib_symbol_raw uses the fallback (full-parse) path.
    """
    mgr = MagicMock()

    lib_rec = MagicMock()
    lib_rec.file_path = sym_path
    lib_rec.mtime = 0.0  # force fallback parse
    lib_rec.file_size = 0

    sym_rec = MagicMock()
    sym_rec.file_index = 0

    mgr.get_library_by_name.return_value = lib_rec
    mgr.get_symbol.return_value = sym_rec

    return mgr


def _property_nodes(raw_node: list) -> list[list]:
    """Return direct ``(property ...)`` child nodes."""
    import sexpdata

    return [
        child
        for child in raw_node
        if isinstance(child, list)
        and len(child) >= 2
        and isinstance(child[0], sexpdata.Symbol)
        and child[0].value() == "property"
    ]


def _property_atom_text(atom: object) -> str:
    """Return an atom's text (bare symbol or quoted string) for assertions."""
    import sexpdata

    if isinstance(atom, sexpdata.Symbol):
        return atom.value()
    return str(atom)


def _property_parts(node: list) -> tuple[bool, object, object]:
    """Return ``(is_private, name_atom, value_atom)`` for a property node."""
    import sexpdata

    atoms = list(node[1:])
    is_private = bool(
        atoms and isinstance(atoms[0], sexpdata.Symbol) and atoms[0].value() == "private"
    )
    if is_private:
        atoms = atoms[1:]
    assert len(atoms) >= 2, f"property node has no name/value: {node!r}"
    return is_private, atoms[0], atoms[1]


def _property_pairs(raw_node: list) -> dict[str, str]:
    """Extract {name: value} from raw (property ...) nodes by content.

    Handles the optional literal ``private`` marker and bare/quoted atoms, so
    it stays independent of the production parser and of fixed list indices.
    """
    pairs: dict[str, str] = {}
    for node in _property_nodes(raw_node):
        _, name_atom, value_atom = _property_parts(node)
        pairs[_property_atom_text(name_atom)] = _property_atom_text(value_atom)
    return pairs


def _private_property_nodes(raw_node: list) -> list[list]:
    """Return property nodes carrying the literal ``private`` marker."""
    return [node for node in _property_nodes(raw_node) if _property_parts(node)[0]]


def _private_pairs(raw_node: list) -> dict[str, str]:
    """Extract {name: value} from private properties only."""
    pairs: dict[str, str] = {}
    for node in _private_property_nodes(raw_node):
        _, name_atom, value_atom = _property_parts(node)
        pairs[_property_atom_text(name_atom)] = _property_atom_text(value_atom)
    return pairs


def _property_identities(raw_node: list) -> list[tuple[bool, str]]:
    """Return ``(is_private, name)`` for every property, preserving duplicates."""
    return [
        (_property_parts(node)[0], _property_atom_text(_property_parts(node)[1]))
        for node in _property_nodes(raw_node)
    ]


def _single_property(raw_node: list, name: str) -> tuple[bool, str]:
    """Return ``(is_private, value)`` for the sole property called *name*."""
    nodes = [
        node
        for node in _property_nodes(raw_node)
        if _property_atom_text(_property_parts(node)[1]) == name
    ]
    assert len(nodes) == 1, f"expected one {name!r} property, got {len(nodes)}"
    is_private, _, value_atom = _property_parts(nodes[0])
    return is_private, _property_atom_text(value_atom)


def _effects_hide_yes(node: list) -> bool:
    """Return True if *node* contains ``(hide yes)`` anywhere."""
    import sexpdata

    def walk(value: object) -> bool:
        if isinstance(value, list):
            if (
                len(value) >= 2
                and isinstance(value[0], sexpdata.Symbol)
                and value[0].value() == "hide"
                and isinstance(value[1], sexpdata.Symbol)
                and value[1].value() == "yes"
            ):
                return True
            return any(walk(child) for child in value)
        return False

    return walk(node)


def _symbol_units(path: str, reference: str) -> list:
    """Return every placed unit in *path* whose Reference equals *reference*."""
    sch = skip.Schematic(path)
    units = []
    for sym in sch.symbol:
        try:
            if sym.property.Reference.value == reference:
                units.append(sym)
        except AttributeError:
            continue
    return units


def _flag_node(raw_node: list, name: str) -> list | None:
    """Return the direct ``(name ...)`` flag child of a placed symbol node."""
    import sexpdata

    for child in raw_node:
        if (
            isinstance(child, list)
            and child
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == name
        ):
            return child
    return None


def _flag_value(raw_node: list, name: str) -> str | None:
    """Return a flag's atom text (``yes`` / ``no`` / arbitrary), or None."""
    import sexpdata

    node = _flag_node(raw_node, name)
    if node is None or len(node) < 2:
        return None
    atom = node[1]
    return atom.value() if isinstance(atom, sexpdata.Symbol) else str(atom)


def _flag_count(raw_node: list, name: str) -> int:
    """Count direct flag children named *name*."""
    import sexpdata

    return sum(
        1
        for child in raw_node
        if isinstance(child, list)
        and child
        and isinstance(child[0], sexpdata.Symbol)
        and child[0].value() == name
    )


def _node_text(node: list) -> str:
    """Serialise an s-expression node for byte-level content comparison."""
    import sexpdata

    return sexpdata.dumps(node)


def _child_tags(raw_node: list) -> list[str]:
    """Return the head tag of every list child of an s-expression node."""
    import sexpdata

    return [
        child[0].value()
        for child in raw_node
        if isinstance(child, list) and child and isinstance(child[0], sexpdata.Symbol)
    ]


def _sexp_tag(node: object) -> str | None:
    """Return an s-expression node's head symbol, or None for non-nodes."""
    if not (isinstance(node, list) and node and isinstance(node[0], sexpdata.Symbol)):
        return None
    return node[0].value()


def _sexp_child(node: list, tag: str) -> list | None:
    """Return the first direct child of *node* whose head is *tag*."""
    for child in node[1:]:
        if _sexp_tag(child) == tag:
            return child
    return None


def _fixture_lib_symbol(name: str = "Device:R_Small") -> list:
    """Return the raw library ``(symbol ...)`` node from the schematic fixture."""
    tree = sexpdata.loads(Path(SCHEMATIC_PATH).read_text())
    lib_symbols = next(node for node in tree if _sexp_tag(node) == "lib_symbols")
    return next(
        node
        for node in lib_symbols[1:]
        if _sexp_tag(node) == "symbol" and len(node) >= 2 and node[1] == name
    )


def _r_small_rotated_half_height(rotation: int) -> float:
    """Half-height of R_Small's world-space geometry at *rotation*.

    Computed from the fixture's rectangle corners and pin endpoints, so the
    assertion does not reuse the production bbox helper or its variables.
    """
    lib = _fixture_lib_symbol()
    points: list[tuple[float, float]] = []
    for unit in lib[2:]:
        if _sexp_tag(unit) != "symbol":
            continue
        for primitive in unit[2:]:
            tag = _sexp_tag(primitive)
            if tag == "rectangle":
                start = _sexp_child(primitive, "start")
                end = _sexp_child(primitive, "end")
                points.extend(
                    [
                        (float(start[1]), float(start[2])),
                        (float(end[1]), float(end[2])),
                    ]
                )
            elif tag == "pin":
                at = _sexp_child(primitive, "at")
                length = _sexp_child(primitive, "length")
                x, y = float(at[1]), float(at[2])
                points.append((x, y))
                if length is not None:
                    radians = math.radians(float(at[3]) if len(at) > 3 else 0.0)
                    points.append(
                        (
                            x + float(length[1]) * math.cos(radians),
                            y + float(length[1]) * math.sin(radians),
                        )
                    )

    def rotate(px: float, py: float) -> tuple[float, float]:
        r = rotation % 360
        if r == 0:
            return px, py
        if r == 90:
            return -py, px
        if r == 180:
            return -px, -py
        if r == 270:
            return py, -px
        raise AssertionError(f"unsupported rotation {rotation}")

    # lib is Y-up; the placed world frame is Y-down.
    world_ys = [-rotate(px, py)[1] for px, py in points]
    return (max(world_ys) - min(world_ys)) / 2.0


def _raw_property_node(raw_node: list, name: str) -> list:
    """Return the direct ``(property ...)`` child named *name*."""
    for node in _property_nodes(raw_node):
        if _property_atom_text(_property_parts(node)[1]) == name:
            return node
    raise AssertionError(f"property {name!r} not found in {raw_node!r}")


def _raw_property_at(raw_node: list, name: str) -> tuple[float, float, int]:
    """Return ``(x, y, rotation)`` from a placed property's ``at`` child."""
    at = _sexp_child(_raw_property_node(raw_node, name), "at")
    assert at is not None, f"property {name!r} has no at node"
    rotation = int(float(at[3])) if len(at) > 3 else 0
    return float(at[1]), float(at[2]), rotation


def _raw_property_justify(raw_node: list, name: str) -> list[str]:
    """Return a placed property's ``justify`` token texts (empty if absent)."""
    effects = _sexp_child(_raw_property_node(raw_node, name), "effects")
    if effects is None:
        return []
    justify = _sexp_child(effects, "justify")
    if justify is None:
        return []
    return [
        token.value() if isinstance(token, sexpdata.Symbol) else str(token) for token in justify[1:]
    ]


def _asym_lib_raw() -> list:
    """Return the asymmetric test library symbol raw node."""
    return sexpdata.loads(_ASYMMETRIC_LIB_TEXT)


def _disk_symbol_nodes(path: str, reference: str) -> list[list]:
    """Return the raw placed ``(symbol ...)`` nodes for *reference* from disk.

    Reads the written file with sexpdata so assertions see exactly the
    serialised atoms (position, rotation, justify flags), not skip's parsed
    view or the production helpers.
    """
    tree = sexpdata.loads(Path(path).read_text())
    return [
        node
        for node in tree
        if _sexp_tag(node) == "symbol" and _property_pairs(node).get("Reference") == reference
    ]


def _disk_property_node(path: str, reference: str, name: str) -> list:
    """Return the raw on-disk property node *name* of a single-unit symbol."""
    nodes = _disk_symbol_nodes(path, reference)
    assert len(nodes) == 1, f"expected one placed unit for {reference!r}, got {len(nodes)}"
    return _raw_property_node(nodes[0], name)


def _write_asym_schematic(
    path: Path,
    placements: list[tuple[str, float, float]],
    body_style: int = 1,
) -> list:
    """Copy the fixture and insert asymmetric symbols at ``(ref, x, y)``."""
    from kcaa.tools.symbol_edit_tools import _add_lib_symbol, _build_placed_symbol
    from kcaa.utils.schematic_sexp_utils import save_schematic

    shutil.copy(SCHEMATIC_PATH, path)
    sch = skip.Schematic(str(path))
    lib_raw = _asym_lib_raw()
    _add_lib_symbol(sch.lib_symbols, lib_raw, "Test")
    for reference, x, y in placements:
        sch.new_from_list(
            _build_placed_symbol(
                "Test:Asym",
                x,
                y,
                0,
                1,
                reference,
                "Asym",
                "sch-uuid",
                "proj",
                lib_raw,
                body_style=body_style,
            )
        )
    save_schematic(str(path), sch)
    return lib_raw


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


@pytest.fixture()
def tmp_sch():
    """Yield a temp copy of the schematic, then clean up."""
    path = _make_temp_copy()
    yield path
    for p in [path, path + ".bak"]:
        if os.path.exists(p):
            os.unlink(p)


@pytest.fixture()
def tmp_multi_sch():
    """Fresh temp copy of the multi-unit fixture (U1, two units)."""
    path = tempfile.NamedTemporaryFile(
        suffix=".kicad_sch", delete=False, dir=tempfile.gettempdir()
    ).name
    shutil.copy(MULTI_UNIT_PATH, path)
    yield path
    for p in [path, path + ".bak"]:
        if os.path.exists(p):
            os.unlink(p)


@pytest.fixture()
def tmp_sheet_sch(tmp_path):
    path = tmp_path / "sheet_netlist_test.kicad_sch"
    shutil.copy(SHEET_SCHEMATIC_PATH, path)
    yield str(path)
    backup = str(path) + ".bak"
    if os.path.exists(backup):
        os.unlink(backup)


# ---------------------------------------------------------------------------
# TestAddSymbolToSchematic
# ---------------------------------------------------------------------------


class TestAddSymbolToSchematic:
    def test_adds_symbol_and_assigns_reference(self, tools, tmp_sch):
        """Adding a symbol should succeed and assign a reference like 'R*'."""
        mgr = _make_mock_manager()
        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name=_LIB_NAME,
                    symbol_name=_SYM_NAME,
                    x=50.0,
                    y=50.0,
                )
            )
        assert result.get("success") is True, result
        ref = result["reference_assigned"]
        assert ref.startswith("R"), f"expected reference like R1, got {ref!r}"
        assert result["units_added"] >= 1

    def test_add_works_after_library_path_relocation(self, tools, tmp_sch, tmp_path):
        """A symbol library indexed through a symlink alias stores its
        canonical path and add_symbol_to_schematic still resolves it after
        relocation (issue #536)."""
        from kcaa.utils.symbol_index_manager import SymbolIndexManager
        from kcaa.utils.symbol_index_reader import LibraryTableEntry

        real_dir = tmp_path / "real_lib"
        real_dir.mkdir()
        real_lib = real_dir / "Device.kicad_sym"
        real_lib.write_text(Path(TEST_SYM_PATH).read_text(encoding="utf-8"), encoding="utf-8")
        alias_dir = tmp_path / "alias_lib"
        os.symlink(real_dir, alias_dir)
        alias_lib = alias_dir / "Device.kicad_sym"

        class _Reader:
            def get_libraries(self):
                return [
                    LibraryTableEntry(
                        name="Device",
                        lib_type="KiCad",
                        uri=str(alias_lib),
                        options="",
                        descr="",
                        table_path="",
                    )
                ]

        mgr = SymbolIndexManager(_Reader(), db_path=":memory:")
        try:
            stats = mgr.sync()
            assert stats.failed == 0
            assert mgr.get_library_by_name("Device").file_path == os.path.realpath(str(real_lib))
            with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
                result = asyncio.run(
                    tools["add_symbol_to_schematic"](
                        schematic_path=tmp_sch,
                        library_name="Device",
                        symbol_name="R_Small",
                        x=50.0,
                        y=50.0,
                    )
                )
            assert result.get("success") is True, result
            assert result["reference_assigned"].startswith("R")
        finally:
            mgr.close()

    def test_add_works_after_old_to_new_library_path_relocation(self, tools, tmp_sch, tmp_path):
        """A library indexed at old path A, then moved to new path B, is
        relocated by sync to one canonical row and stays usable for add."""
        from kcaa.utils.symbol_index_manager import SymbolIndexManager
        from kcaa.utils.symbol_index_reader import LibraryTableEntry

        old_dir = tmp_path / "old_lib"
        new_dir = tmp_path / "new_lib"
        old_dir.mkdir()
        new_dir.mkdir()
        old_lib = old_dir / "Device.kicad_sym"
        old_lib.write_text(Path(TEST_SYM_PATH).read_text(encoding="utf-8"), encoding="utf-8")
        new_lib = new_dir / "Device.kicad_sym"

        class _MutableReader:
            def __init__(self, uri: Path):
                self.uri = uri

            def get_libraries(self):
                return [
                    LibraryTableEntry(
                        name="Device",
                        lib_type="KiCad",
                        uri=str(self.uri),
                        options="",
                        descr="",
                        table_path="",
                    )
                ]

        reader = _MutableReader(old_lib)
        mgr = SymbolIndexManager(reader, db_path=str(tmp_path / "symbols.db"))
        try:
            assert mgr.sync().failed == 0
            assert len(mgr.get_all_libraries()) == 1
            assert mgr.get_library_by_name("Device").file_path == os.path.realpath(str(old_lib))

            shutil.move(str(old_lib), str(new_lib))
            reader.uri = new_lib
            stats = mgr.sync()
            assert stats.failed == 0
            libs = mgr.get_all_libraries()
            assert len(libs) == 1
            assert libs[0].file_path == os.path.realpath(str(new_lib))
            assert not os.path.exists(old_lib)

            with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
                result = asyncio.run(
                    tools["add_symbol_to_schematic"](
                        schematic_path=tmp_sch,
                        library_name="Device",
                        symbol_name="R_Small",
                        x=50.0,
                        y=50.0,
                    )
                )
            assert result.get("success") is True, result
            assert result["reference_assigned"].startswith("R")
        finally:
            mgr.close()

    def test_creates_backup(self, tools, tmp_sch):
        """A .bak file should appear next to the schematic after adding."""
        mgr = _make_mock_manager()
        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name=_LIB_NAME,
                    symbol_name=_SYM_NAME,
                    x=50.0,
                    y=50.0,
                )
            )
        assert os.path.exists(tmp_sch + ".bak")

    def test_grid_alignment(self, tools, tmp_sch):
        """Coordinates should be aligned to the 1.27 mm (50 mil) grid in the response."""
        mgr = _make_mock_manager()
        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name=_LIB_NAME,
                    symbol_name=_SYM_NAME,
                    x=50.3,  # not on 1.27 mm grid
                    y=49.7,
                )
            )
        assert result.get("success") is True, result
        pos = result["position"]
        grid = 1.27  # KiCad default schematic grid: 50 mils = 1.27 mm
        # Must be a multiple of 1.27 mm
        assert abs(pos["x"] / grid - round(pos["x"] / grid)) < 1e-6, pos
        assert abs(pos["y"] / grid - round(pos["y"] / grid)) < 1e-6, pos

    def test_auto_increments_reference(self, tools, tmp_sch):
        """Successive add_symbol calls should yield distinct reference designators."""
        mgr = _make_mock_manager()
        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            r1 = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name=_LIB_NAME,
                    symbol_name=_SYM_NAME,
                    x=50.0,
                    y=50.0,
                )
            )
            r2 = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name=_LIB_NAME,
                    symbol_name=_SYM_NAME,
                    x=60.0,
                    y=60.0,
                )
            )
        assert r1.get("success") and r2.get("success"), (r1, r2)
        assert r1["reference_assigned"] != r2["reference_assigned"]

    def test_invalid_rotation_returns_error(self, tools, tmp_sch):
        """rotation=45 is not valid; should return an error dict."""
        mgr = _make_mock_manager()
        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name=_LIB_NAME,
                    symbol_name=_SYM_NAME,
                    x=50.0,
                    y=50.0,
                    rotation=45,
                )
            )
        assert "error" in result

    def test_invalid_extension_returns_error(self, tools, tmp_dir=None):
        """A non-.kicad_sch path should be rejected immediately."""
        result = asyncio.run(
            tools["add_symbol_to_schematic"](
                schematic_path="/tmp/bogus.txt",
                library_name=_LIB_NAME,
                symbol_name=_SYM_NAME,
                x=50.0,
                y=50.0,
            )
        )
        assert "error" in result

    def test_library_not_found_returns_error(self, tools, tmp_sch):
        """When the library is absent from the index, return an error."""
        mgr = MagicMock()
        mgr.get_library_by_name.return_value = None
        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name="NonExistentLib",
                    symbol_name=_SYM_NAME,
                    x=50.0,
                    y=50.0,
                )
            )
        project_dir = os.path.realpath(os.path.dirname(tmp_sch))
        assert result["error"] == (
            "Library 'NonExistentLib' not found in the index "
            f"(searched: global libraries plus the project libraries of {project_dir}). "
            "Verify the library name is correct."
        )

    def test_symbol_not_found_returns_error(self, tools, tmp_sch):
        """When the symbol is absent from the index, return an error."""
        mgr = MagicMock()
        mgr.get_library_by_name.return_value = MagicMock()
        mgr.get_symbol.return_value = None
        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name=_LIB_NAME,
                    symbol_name="NoSuchSymbol",
                    x=50.0,
                    y=50.0,
                )
            )
        project_dir = os.path.realpath(os.path.dirname(tmp_sch))
        assert result["error"] == (
            f"Symbol 'NoSuchSymbol' not found in library '{_LIB_NAME}' "
            f"(searched: global libraries plus the project libraries of {project_dir}). "
            "Verify the symbol name."
        )

    def test_library_resolved_in_schematic_project_scope(self, tools, tmp_sch):
        """add_symbol_to_schematic looks the library up scoped to the
        schematic's project, so project-sym-lib-table libraries resolve.

        A global-scope lookup must NOT be used: project-local libraries are
        invisible there (issue #167) — the lookup must carry the schematic
        path so the index manager scopes to the project.
        """
        calls: list[str | None] = []

        def dispatch(project_path: str | None = None):
            calls.append(project_path)
            if project_path is None:
                global_mgr = MagicMock()
                global_mgr.get_library_by_name.return_value = None
                global_mgr.get_symbol.return_value = None
                return global_mgr
            return _make_mock_manager()

        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", side_effect=dispatch):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name="ProjectLib:R",
                    symbol_name=_SYM_NAME,
                    x=50.0,
                    y=50.0,
                )
            )
        assert result.get("success") is True, result
        # The scope-carrying call must reach the manager factory; no
        # unscoped (global-only) call may have satisfied the lookup.
        assert calls and calls[0] == tmp_sch

    def test_extends_resolution_scoped_to_project(self):
        """_resolve_extends_symbol must look the (extends ...) base symbol
        up in the project scope, so a base living in a project-local
        library resolves (issue #167). A global-scope lookup would miss
        it and silently inject an incomplete definition."""
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _resolve_extends_symbol

        variant = [Sexp("symbol"), "Variant", [Sexp("extends"), "BaseR"]]
        calls: list[str | None] = []

        def dispatch(project_path: str | None = None):
            calls.append(project_path)
            if project_path is None:
                global_mgr = MagicMock()
                global_mgr.get_symbol.return_value = None
                global_mgr.get_library_by_name.return_value = None
                return global_mgr
            return _make_mock_manager()

        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", side_effect=dispatch):
            _resolve_extends_symbol(
                variant, "ProjectLib:Variant", project_path="/work/proj/sch.kicad_sch"
            )

        # The base lookup must be scoped to the given project; an unscoped
        # call (project_path=None) would mean the global index was queried.
        assert calls, "extends base lookup never reached the manager factory"
        assert all(c is not None for c in calls), f"unscoped lookup used: {calls}"
        assert "/work/proj/sch.kicad_sch" in calls


class TestPrivateLibraryFields:
    """Library properties with the ``private`` marker (issue #259)."""

    @staticmethod
    def _build(text: str, reference: str = "U9", value: str = "CUSTOM_VALUE") -> list:
        import sexpdata

        from kcaa.tools.symbol_edit_tools import _build_placed_symbol

        raw = sexpdata.loads(text)
        return _build_placed_symbol(
            "Device:R_Small",
            10.0,
            20.0,
            0,
            1,
            reference,
            value,
            "sch-uuid",
            "proj",
            raw,
        )

    def test_private_fields_copied_with_marker_name_value_and_hide(self):
        """Both private fields keep the marker, full name/value and hide flag."""
        import sexpdata

        placed = self._build(_PRIVATE_FIELD_LIB_TEXT)
        serialized = sexpdata.dumps(placed)

        assert (
            '(property private "KLC_S3.3" '
            '"The rectangle is not a symbol body but a graphical element"' in serialized
        )
        assert (
            '(property private "KLC_S4.1" '
            '"Pin numbers should not be visible when they match the pin name"' in serialized
        )

        private_nodes = _private_property_nodes(placed)
        assert len(private_nodes) == 2
        assert [_property_atom_text(_property_parts(n)[1]) for n in private_nodes] == [
            "KLC_S3.3",
            "KLC_S4.1",
        ]
        assert [_property_atom_text(_property_parts(n)[2]) for n in private_nodes] == [
            "The rectangle is not a symbol body but a graphical element",
            "Pin numbers should not be visible when they match the pin name",
        ]
        assert all(_effects_hide_yes(node) for node in private_nodes)

    def test_fields_after_private_keep_their_names_and_values(self):
        """Private fields must not shift Footprint/Datasheet/Description."""
        placed = self._build(_PRIVATE_FIELD_LIB_TEXT)
        pairs = _property_pairs(placed)

        assert pairs["Footprint"] == "Package:PRIV"
        assert pairs["Datasheet"] == "https://example.invalid/priv.pdf"
        assert pairs["Description"] == "Private field test symbol"
        assert pairs["KLC_S3.3"] == ("The rectangle is not a symbol body but a graphical element")
        assert pairs["KLC_S4.1"] == (
            "Pin numbers should not be visible when they match the pin name"
        )

    def test_bare_atom_name_and_value_supported(self):
        """KiCad accepts both quoted strings and bare atoms for name/value."""
        placed = self._build(_BARE_ATOM_LIB_TEXT)
        pairs = _property_pairs(placed)
        assert pairs["Foo"] == "bar"
        assert pairs["Baz"] == "qux"

    def test_leading_private_does_not_hijack_reference_value(self):
        """A private field first in the library must not affect Reference/Value."""
        placed = self._build(_PRIVATE_FIELD_LIB_TEXT, reference="R7", value="10k")
        pairs = _property_pairs(placed)
        assert pairs["Reference"] == "R7"
        assert pairs["Value"] == "10k"
        assert "private" not in pairs  # the marker is not a field name

    def test_quoted_private_name_is_a_normal_field(self):
        """(property "private" "x" ...) has no marker and keeps its value."""
        import sexpdata

        placed = self._build(_QUOTED_PRIVATE_LIB_TEXT)
        pairs = _property_pairs(placed)
        assert pairs["private"] == "kept value"

        serialized = sexpdata.dumps(placed)
        assert '(property "private" "kept value"' in serialized
        assert "(property private" not in serialized

    def test_private_value_preserves_quotes_and_backslashes(self):
        """The private value is copied verbatim, including sexp escapes."""
        import sexpdata

        placed = self._build(_PRIVATE_ESCAPE_LIB_TEXT)
        node = _private_property_nodes(placed)[0]
        assert _property_atom_text(_property_parts(node)[2]) == 'The "value" has a \\ backslash'

        serialized = sexpdata.dumps(placed)
        assert '(property private "KLC_S3.3" "The \\"value\\" has a \\\\ backslash"' in serialized

    def test_private_value_does_not_override_caller_value(self):
        """Reference/Value/ki_* filtering applies regardless of the marker."""
        import sexpdata

        placed = self._build(_PRIVATE_VALUE_LIB_TEXT, value="16MHz")
        value_nodes = [
            node
            for node in _property_nodes(placed)
            if _property_atom_text(_property_parts(node)[1]) == "Value"
        ]
        assert len(value_nodes) == 1
        is_private, _, value_atom = _property_parts(value_nodes[0])
        assert is_private is False
        assert _property_atom_text(value_atom) == "16MHz"
        assert "LIBVAL" not in sexpdata.dumps(placed)

    def test_extra_atom_after_value_rejected(self):
        """A stray atom after the value must raise instead of being ignored."""
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _parse_lib_property

        node = [Sexp("property"), "A", "B", "C", [Sexp("at"), 0, 0, 0]]
        with pytest.raises(ValueError, match="unexpected atom after value") as exc:
            _parse_lib_property(node)
        assert "'C'" in str(exc.value)

    def test_empty_property_name_rejected(self):
        """KiCad rejects empty field names; the parser must too."""
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _parse_lib_property

        node = [Sexp("property"), "", "B", [Sexp("at"), 0, 0, 0]]
        with pytest.raises(ValueError, match="empty name"):
            _parse_lib_property(node)

    def test_private_field_survives_save_and_reparse(self, tmp_sch):
        """A real save/reload keeps the private marker and a non-empty value."""
        from kcaa.utils.schematic_sexp_utils import save_schematic

        placed = self._build(_PRIVATE_FIELD_LIB_TEXT)
        sch = skip.Schematic(tmp_sch)
        sch.new_from_list(placed)
        save_schematic(tmp_sch, sch)

        text = Path(tmp_sch).read_text()
        assert '(property private "KLC_S3.3"' in text

        reparsed = skip.Schematic(tmp_sch)
        found: dict[str, str] = {}
        for sym in reparsed.symbol:
            try:
                raw_tree = sym._pv._tree
            except AttributeError:
                continue
            for node in _property_nodes(raw_tree):
                is_private, name_atom, value_atom = _property_parts(node)
                if is_private:
                    found[_property_atom_text(name_atom)] = _property_atom_text(value_atom)
        assert found.get("KLC_S3.3") == (
            "The rectangle is not a symbol body but a graphical element"
        )
        assert found["KLC_S3.3"]  # non-empty after the round trip

    def test_malformed_property_raises_with_context(self):
        """Unparseable nodes must raise instead of shifting name/value."""
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _parse_lib_property

        bad_nodes = [
            [Sexp("property")],
            [Sexp("property"), Sexp("private")],
            [Sexp("property"), Sexp("private"), "only-name"],
            [Sexp("property"), ["not-an-atom"], "value"],
        ]
        for bad in bad_nodes:
            with pytest.raises(ValueError, match="Malformed property node"):
                _parse_lib_property(bad)


class TestPlaceSymbolFieldPlacement:
    """Reference/Value follow the rotated body, not a constant offset (#380)."""

    @staticmethod
    def _build(
        rotation: int,
        anchor: tuple[float, float] = (50.0, 60.0),
        fields_autoplaced: bool = True,
    ) -> list:
        from kcaa.tools.symbol_edit_tools import _build_placed_symbol

        return _build_placed_symbol(
            "Device:R_Small",
            anchor[0],
            anchor[1],
            rotation,
            1,
            "R9",
            "1k",
            "sch-uuid",
            "proj",
            _fixture_lib_symbol(),
            fields_autoplaced=fields_autoplaced,
        )

    @pytest.mark.parametrize("fields_autoplaced", [True, False])
    @pytest.mark.parametrize("rotation", [0, 90, 180, 270])
    def test_fields_sit_horizontally_above_the_rotated_body(self, rotation, fields_autoplaced):
        anchor_x, anchor_y = 50.0, 60.0
        raw = self._build(rotation, (anchor_x, anchor_y), fields_autoplaced)
        half_height = _r_small_rotated_half_height(rotation)

        ref_x, ref_y, ref_rot = _raw_property_at(raw, "Reference")
        val_x, val_y, val_rot = _raw_property_at(raw, "Value")

        assert ref_x == pytest.approx(anchor_x, abs=1e-6)
        assert val_x == pytest.approx(anchor_x, abs=1e-6)
        # Literal 2.6 mm is the KiCad 10 calibration value, independent of the
        # production FIELD_GAP constant this test is meant to constrain.
        assert ref_y == pytest.approx(anchor_y - half_height - 2.6, abs=1e-6)
        assert val_y == pytest.approx(ref_y + 2.4, abs=1e-6)
        assert ref_rot == 0
        assert val_rot == 0
        assert _raw_property_justify(raw, "Reference") == []
        assert _raw_property_justify(raw, "Value") == []

        expected_marker = None if fields_autoplaced else "yes"
        for name in ("Reference", "Value", "Footprint"):
            node = _raw_property_node(raw, name)
            assert _flag_value(node, "do_not_autoplace") == expected_marker
            tags = _child_tags(node)
            if fields_autoplaced:
                assert tags[-1] == "effects"
            else:
                # Every property -- not just Reference/Value -- must follow
                # KiCad's canonical order: (at ...) (do_not_autoplace ...)
                # (effects ...).
                assert tags[-2:] == ["do_not_autoplace", "effects"]


class TestNonReferenceFieldRotation:
    """Non-Reference/Value fields rotate with the body in world coordinates."""

    @pytest.mark.parametrize(
        ("rotation", "ref_xy", "val_xy"),
        [
            (0, (49.0, 55.4), (49.0, 57.8)),
            (90, (49.5, 56.4), (49.5, 58.8)),
            (180, (51.0, 56.4), (51.0, 58.8)),
            (270, (50.5, 54.4), (50.5, 56.8)),
        ],
    )
    def test_reference_and_value_use_the_asymmetric_bbox_centre(self, rotation, ref_xy, val_xy):
        """Pin the off-anchor bbox centre so centring cannot regress silently."""
        from kcaa.tools.symbol_edit_tools import _build_placed_symbol

        raw = _build_placed_symbol(
            "Test:Asym",
            50.0,
            60.0,
            rotation,
            1,
            "U9",
            "Asym",
            "sch-uuid",
            "proj",
            _asym_lib_raw(),
        )
        assert _raw_property_at(raw, "Reference")[:2] == pytest.approx(ref_xy, abs=1e-6)
        assert _raw_property_at(raw, "Value")[:2] == pytest.approx(val_xy, abs=1e-6)

    @pytest.mark.parametrize(
        ("rotation", "expected_dx", "expected_dy"),
        [
            (0, 5.0, 0.0),
            (90, 0.0, -5.0),
            (180, -5.0, 0.0),
            (270, 0.0, 5.0),
        ],
    )
    def test_mpn_stays_on_the_same_world_side_of_the_body(self, rotation, expected_dx, expected_dy):
        from kcaa.tools.symbol_edit_tools import _build_placed_symbol

        anchor_x, anchor_y = 50.0, 60.0
        raw = _build_placed_symbol(
            "Test:Asym",
            anchor_x,
            anchor_y,
            rotation,
            1,
            "U9",
            "Asym",
            "sch-uuid",
            "proj",
            _asym_lib_raw(),
        )

        mpn_x, mpn_y, _ = _raw_property_at(raw, "MPN")
        assert mpn_x == pytest.approx(anchor_x + expected_dx, abs=1e-6)
        assert mpn_y == pytest.approx(anchor_y + expected_dy, abs=1e-6)


class TestExtendsPropertyMerge:
    """Properties merged from an ``(extends ...)`` base (issue #261).

    The merge key must distinguish private fields by name: the raw second
    element of ``(property private <name> ...)`` is the literal marker, so
    keying on it collapses every private field onto one slot.
    """

    @staticmethod
    def _resolve(text: str, library_name: str) -> list:
        import sexpdata

        from kcaa.tools.symbol_edit_tools import _resolve_extends_symbol

        with patch(
            "kcaa.tools.symbol_edit_tools._get_index_manager",
            return_value=_make_mock_manager(EXTENDS_BASE_PATH),
        ):
            return _resolve_extends_symbol(sexpdata.loads(text), library_name)

    @staticmethod
    def _place(merged: list) -> list:
        from kcaa.tools.symbol_edit_tools import _build_placed_symbol

        return _build_placed_symbol(
            "Device:Derived",
            10.0,
            20.0,
            0,
            1,
            "U9",
            "CUSTOM_VALUE",
            "sch-uuid",
            "proj",
            merged,
        )

    def test_all_distinct_private_fields_survive_merge_and_placement(self):
        """Base KLC_A/KLC_B and variant KLC_C/KLC_D all reach the instance."""
        merged = self._resolve(_EXTENDS_PRIVATE_LIB_TEXT, "Device/DerivedPrivate")
        expected = {
            "KLC_A": "Base note A",
            "KLC_B": "Base note B",
            "KLC_C": "Derived note C",
            "KLC_D": "Derived note D",
        }

        assert _private_pairs(merged) == expected
        assert len(_private_property_nodes(merged)) == 4

        placed = self._place(merged)
        assert _private_pairs(placed) == expected
        assert len(_private_property_nodes(placed)) == 4

    def test_derived_private_field_overrides_same_named_base_field(self):
        """Same private name: the variant wins and appears exactly once."""
        merged = self._resolve(_EXTENDS_OVERRIDE_LIB_TEXT, "Device/DerivedOverride")

        assert _private_pairs(merged) == {
            "KLC_A": "Base note A",
            "KLC_B": "Derived note B",
            "KLC_C": "Derived note C",
        }
        identities = _property_identities(merged)
        assert len(identities) == len(set(identities))
        assert identities.count((True, "KLC_B")) == 1

    def test_derived_public_field_overrides_base_private_field(self):
        """Same name, derived public: one node, derived value, no marker."""
        merged = self._resolve(_EXTENDS_PUBLIC_OVERRIDE_LIB_TEXT, "Device/DerivedPublicOverride")

        assert _single_property(merged, "KLC_A") == (False, "Derived public note A")
        assert _private_pairs(merged)["KLC_B"] == "Base note B"

        placed = self._place(merged)
        assert _single_property(placed, "KLC_A") == (False, "Derived public note A")
        assert "KLC_A" not in _private_pairs(placed)

    def test_derived_private_field_overrides_base_public_field(self):
        """Same name, derived private: one node, derived value, marker kept."""
        merged = self._resolve(
            _EXTENDS_PRIVATE_OVERRIDE_PUBLIC_LIB_TEXT,
            "Device/DerivedPrivateOverridePublic",
        )

        assert _single_property(merged, "KLC_A") == (True, "Derived private note A")
        assert _private_pairs(merged) == {"KLC_A": "Derived private note A"}

        placed = self._place(merged)
        assert _single_property(placed, "KLC_A") == (True, "Derived private note A")
        assert _private_pairs(placed) == {"KLC_A": "Derived private note A"}

    def test_malformed_base_property_skipped_without_aborting_merge(self, caplog):
        """An unparseable base field is skipped; variant fields still merge.

        Library extraction (skip) drops malformed property nodes, so the base
        raw list is injected directly to exercise the merge's own guard.
        """
        import logging

        import sexpdata
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _resolve_extends_symbol
        from kcaa.utils.symbol_extractor import extract_lib_symbol_raw

        base_raw = extract_lib_symbol_raw(EXTENDS_BASE_PATH, 0, "KLCBase", 0.0, 0)
        base_raw.append([Sexp("property"), "NoValue"])
        variant = sexpdata.loads(_EXTENDS_PRIVATE_LIB_TEXT)

        with (
            patch(
                "kcaa.tools.symbol_edit_tools._get_index_manager",
                return_value=_make_mock_manager(EXTENDS_BASE_PATH),
            ),
            patch(
                "kcaa.tools.symbol_edit_tools.extract_lib_symbol_raw",
                return_value=base_raw,
            ),
            caplog.at_level(logging.WARNING),
        ):
            merged = _resolve_extends_symbol(variant, "Device/DerivedPrivate")

        assert _private_pairs(merged) == {
            "KLC_A": "Base note A",
            "KLC_B": "Base note B",
            "KLC_C": "Derived note C",
            "KLC_D": "Derived note D",
        }
        assert all(name != "NoValue" for _, name in _property_identities(merged))
        assert "Skipping unparseable property" in caplog.text

    def test_bare_property_base_node_skipped_like_any_unparseable_field(self, caplog):
        """A base ``(property)`` node with no name/value is dropped and logged.

        The drop must go through the same guarded path as every other
        unparseable base field; a bare node must not slip past a prefilter.
        """
        import logging

        import sexpdata
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _resolve_extends_symbol
        from kcaa.utils.symbol_extractor import extract_lib_symbol_raw

        base_raw = extract_lib_symbol_raw(EXTENDS_BASE_PATH, 0, "KLCBase", 0.0, 0)
        bare = [Sexp("property")]
        base_raw.append(bare)
        variant = sexpdata.loads(_EXTENDS_PRIVATE_LIB_TEXT)
        sink: list[str] = []

        with (
            patch(
                "kcaa.tools.symbol_edit_tools._get_index_manager",
                return_value=_make_mock_manager(EXTENDS_BASE_PATH),
            ),
            patch(
                "kcaa.tools.symbol_edit_tools.extract_lib_symbol_raw",
                return_value=base_raw,
            ),
            caplog.at_level(logging.WARNING),
        ):
            merged = _resolve_extends_symbol(variant, "Device/DerivedPrivate", warnings=sink)

        assert bare not in merged
        assert _private_pairs(merged) == {
            "KLC_A": "Base note A",
            "KLC_B": "Base note B",
            "KLC_C": "Derived note C",
            "KLC_D": "Derived note D",
        }
        assert "Skipping unparseable property" in caplog.text
        assert len(sink) == 1
        assert "extends base symbol 'KLCBase'" in sink[0]

    def test_tool_reports_skipped_base_field_as_warning(self, tools, tmp_sch):
        """add_symbol_to_schematic returns the dropped base field as a warning."""
        import sexpdata
        from sexpdata import Symbol as Sexp

        from kcaa.utils.symbol_extractor import extract_lib_symbol_raw

        base_raw = extract_lib_symbol_raw(EXTENDS_BASE_PATH, 0, "KLCBase", 0.0, 0)
        base_raw.append([Sexp("property"), "NoValue"])
        variant_raw = sexpdata.loads(_EXTENDS_PRIVATE_LIB_TEXT)

        def fake_extract(file_path, file_index, symbol_name, mtime, file_size):
            return variant_raw if symbol_name == "DerivedPrivate" else base_raw

        with (
            patch(
                "kcaa.tools.symbol_edit_tools._get_index_manager",
                return_value=_make_mock_manager(EXTENDS_BASE_PATH),
            ),
            patch(
                "kcaa.tools.symbol_edit_tools.extract_lib_symbol_raw",
                side_effect=fake_extract,
            ),
        ):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name="Device",
                    symbol_name="DerivedPrivate",
                    x=50.0,
                    y=50.0,
                )
            )

        assert result.get("success") is True, result
        warnings = result.get("warnings")
        assert isinstance(warnings, list) and len(warnings) == 1, result
        assert "NoValue" in warnings[0]
        assert "KLCBase" in warnings[0]

        # The skipped field must not abort the merge of the remaining ones.
        sch = skip.Schematic(tmp_sch)
        assert _private_pairs(sch.lib_symbols["Device:DerivedPrivate"].raw) == {
            "KLC_A": "Base note A",
            "KLC_B": "Base note B",
            "KLC_C": "Derived note C",
            "KLC_D": "Derived note D",
        }

    def test_malformed_variant_property_still_raises(self):
        """A malformed variant field keeps failing instead of being skipped."""
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _resolve_extends_symbol

        variant = [
            Sexp("symbol"),
            "BadVariant",
            [Sexp("extends"), "KLCBase"],
            [Sexp("property"), "NoValue"],
        ]
        with patch(
            "kcaa.tools.symbol_edit_tools._get_index_manager",
            return_value=_make_mock_manager(EXTENDS_BASE_PATH),
        ):
            with pytest.raises(ValueError, match="Malformed property node"):
                _resolve_extends_symbol(variant, "Device/BadVariant")

    def test_very_long_malformed_base_property_warning_is_bounded(self):
        """A huge malformed node must not produce a huge warning string."""
        import sexpdata
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _resolve_extends_symbol
        from kcaa.utils.symbol_extractor import extract_lib_symbol_raw

        base_raw = extract_lib_symbol_raw(EXTENDS_BASE_PATH, 0, "KLCBase", 0.0, 0)
        base_raw.append([Sexp("property"), "Huge", "v", "x" * 200_000])
        variant = sexpdata.loads(_EXTENDS_PRIVATE_LIB_TEXT)
        sink: list[str] = []

        with (
            patch(
                "kcaa.tools.symbol_edit_tools._get_index_manager",
                return_value=_make_mock_manager(EXTENDS_BASE_PATH),
            ),
            patch(
                "kcaa.tools.symbol_edit_tools.extract_lib_symbol_raw",
                return_value=base_raw,
            ),
        ):
            merged = _resolve_extends_symbol(variant, "Device/DerivedPrivate", warnings=sink)

        assert len(sink) == 1
        assert len(sink[0]) < 400, len(sink[0])
        assert "Huge" in sink[0]  # name kept outside the truncated node
        assert "..." in sink[0]
        assert _private_pairs(merged) == {
            "KLC_A": "Base note A",
            "KLC_B": "Base note B",
            "KLC_C": "Derived note C",
            "KLC_D": "Derived note D",
        }

    def test_very_long_malformed_base_property_name_warning_is_bounded(self):
        """A huge property *name* is bounded before it is repr-ed.

        The name is copied into the diagnostic label outside the node
        rendering, so it needs the same cap: without it the warning grows with
        the name and defeats ``_format_property_node``.
        """
        import sexpdata
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _resolve_extends_symbol
        from kcaa.utils.symbol_extractor import extract_lib_symbol_raw

        base_raw = extract_lib_symbol_raw(EXTENDS_BASE_PATH, 0, "KLCBase", 0.0, 0)
        base_raw.append([Sexp("property"), "N" * 200_000])  # name, no value
        variant = sexpdata.loads(_EXTENDS_PRIVATE_LIB_TEXT)
        sink: list[str] = []

        with (
            patch(
                "kcaa.tools.symbol_edit_tools._get_index_manager",
                return_value=_make_mock_manager(EXTENDS_BASE_PATH),
            ),
            patch(
                "kcaa.tools.symbol_edit_tools.extract_lib_symbol_raw",
                return_value=base_raw,
            ),
        ):
            merged = _resolve_extends_symbol(variant, "Device/DerivedPrivate", warnings=sink)

        assert len(sink) == 1
        assert len(sink[0]) < 400, len(sink[0])
        # The beginning of the name survives and the cut is marked explicitly.
        assert "Skipping unparseable property 'NNNNNNNN" in sink[0]
        assert "..." in sink[0]
        assert "200000 chars" in sink[0]
        assert _private_pairs(merged) == {
            "KLC_A": "Base note A",
            "KLC_B": "Base note B",
            "KLC_C": "Derived note C",
            "KLC_D": "Derived note D",
        }

    def test_bare_property_base_message_reports_missing_name_value(self):
        """A bare base property reports its real shape, not "not a property"."""
        import sexpdata
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _parse_lib_property, _resolve_extends_symbol
        from kcaa.utils.symbol_extractor import extract_lib_symbol_raw

        base_raw = extract_lib_symbol_raw(EXTENDS_BASE_PATH, 0, "KLCBase", 0.0, 0)
        base_raw.append([Sexp("property")])
        variant = sexpdata.loads(_EXTENDS_PRIVATE_LIB_TEXT)
        sink: list[str] = []

        with (
            patch(
                "kcaa.tools.symbol_edit_tools._get_index_manager",
                return_value=_make_mock_manager(EXTENDS_BASE_PATH),
            ),
            patch(
                "kcaa.tools.symbol_edit_tools.extract_lib_symbol_raw",
                return_value=base_raw,
            ),
        ):
            _resolve_extends_symbol(variant, "Device/DerivedPrivate", warnings=sink)

        assert len(sink) == 1
        assert "missing name/value" in sink[0]
        assert "not a property" not in sink[0]

        # Genuine non-property nodes keep the old wording.
        with pytest.raises(ValueError, match=r"not a property"):
            _parse_lib_property([Sexp("symbol"), "X"])

    def test_bare_variant_property_raises_through_tool_boundary(self, tools, tmp_sch):
        """A variant ``(property)`` node fails the call instead of vanishing."""
        import sexpdata
        from sexpdata import Symbol as Sexp

        from kcaa.utils.symbol_extractor import extract_lib_symbol_raw

        variant_raw = sexpdata.loads(_EXTENDS_PRIVATE_LIB_TEXT)
        variant_raw.append([Sexp("property")])
        base_raw = extract_lib_symbol_raw(EXTENDS_BASE_PATH, 0, "KLCBase", 0.0, 0)

        def fake_extract(file_path, file_index, symbol_name, mtime, file_size):
            return variant_raw if symbol_name == "DerivedPrivate" else base_raw

        with (
            patch(
                "kcaa.tools.symbol_edit_tools._get_index_manager",
                return_value=_make_mock_manager(EXTENDS_BASE_PATH),
            ),
            patch(
                "kcaa.tools.symbol_edit_tools.extract_lib_symbol_raw",
                side_effect=fake_extract,
            ),
        ):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name="Device",
                    symbol_name="DerivedPrivate",
                    x=50.0,
                    y=50.0,
                )
            )

        assert result.get("success") is False, result
        assert "Malformed property node (missing name/value)" in result["error"]

    def test_unresolved_base_symbol_reports_warning(self):
        """An unresolvable base leaves a warning naming the base symbol id."""
        import sexpdata

        from kcaa.tools.symbol_edit_tools import _resolve_extends_symbol

        variant = sexpdata.loads(_EXTENDS_PRIVATE_LIB_TEXT)
        sink: list[str] = []
        mgr = MagicMock()
        mgr.get_symbol.return_value = None
        mgr.get_library_by_name.return_value = None

        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            merged = _resolve_extends_symbol(variant, "Device/DerivedPrivate", warnings=sink)

        assert merged == variant
        assert len(sink) == 1
        assert "not found" in sink[0]
        assert "Device/KLCBase:KLCBase" in sink[0]
        assert "Could not extract" not in sink[0]

    def test_extract_failure_reports_warning(self, tools, tmp_sch):
        """A failing base extraction degrades the merge but reports a warning."""
        import sexpdata

        variant_raw = sexpdata.loads(_EXTENDS_PRIVATE_LIB_TEXT)

        def fake_extract(file_path, file_index, symbol_name, mtime, file_size):
            if symbol_name == "DerivedPrivate":
                return variant_raw
            raise RuntimeError("boom")

        with (
            patch(
                "kcaa.tools.symbol_edit_tools._get_index_manager",
                return_value=_make_mock_manager(EXTENDS_BASE_PATH),
            ),
            patch(
                "kcaa.tools.symbol_edit_tools.extract_lib_symbol_raw",
                side_effect=fake_extract,
            ),
        ):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name="Device",
                    symbol_name="DerivedPrivate",
                    x=50.0,
                    y=50.0,
                )
            )

        assert result.get("success") is True, result
        warnings = result["warnings"]
        assert len(warnings) == 1, result
        assert "Could not extract extends base symbol" in warnings[0]
        assert "boom" in warnings[0]
        assert "not found" not in warnings[0]

    def test_long_extends_base_id_warning_bounded_and_lookup_exact(self):
        """A 200k-char base id is bounded in the warning, exact in the lookup."""
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _resolve_extends_symbol

        long_base = "B" * 200_000
        variant = [Sexp("symbol"), "Derived", [Sexp("extends"), long_base]]
        sink: list[str] = []
        mgr = MagicMock()
        mgr.get_symbol.return_value = None
        mgr.get_library_by_name.return_value = None

        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            merged = _resolve_extends_symbol(variant, "Device", warnings=sink)

        assert merged == variant
        assert len(sink) == 1
        assert len(sink[0]) < 400, len(sink[0])
        assert "extends base symbol 'Device:BBBBBBBB" in sink[0]
        assert "..." in sink[0]
        assert "200000 chars" in sink[0]
        # Resolution used the exact, untruncated id.
        assert mgr.get_symbol.call_args.args == ("Device", long_base)
        assert mgr.get_library_by_name.call_args.args == ("Device",)

    def test_tool_reports_long_base_name_skipped_field_bounded(self, tools, tmp_sch):
        """The skipped-field warning stays bounded for a 200k-char base name."""
        import sexpdata
        from sexpdata import Symbol as Sexp

        from kcaa.utils.symbol_extractor import extract_lib_symbol_raw

        long_base = "B" * 200_000
        variant_raw = sexpdata.loads(_EXTENDS_PRIVATE_LIB_TEXT)
        variant_raw[2] = [Sexp("extends"), long_base]  # replace the extends clause
        base_raw = extract_lib_symbol_raw(EXTENDS_BASE_PATH, 0, "KLCBase", 0.0, 0)
        base_raw.append([Sexp("property"), "NoValue"])
        extracted: list[str] = []

        def fake_extract(file_path, file_index, symbol_name, mtime, file_size):
            extracted.append(symbol_name)
            return variant_raw if symbol_name == "DerivedPrivate" else base_raw

        with (
            patch(
                "kcaa.tools.symbol_edit_tools._get_index_manager",
                return_value=_make_mock_manager(EXTENDS_BASE_PATH),
            ),
            patch(
                "kcaa.tools.symbol_edit_tools.extract_lib_symbol_raw",
                side_effect=fake_extract,
            ),
        ):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name="Device",
                    symbol_name="DerivedPrivate",
                    x=50.0,
                    y=50.0,
                )
            )

        assert result.get("success") is True, result
        warnings = result["warnings"]
        assert len(warnings) == 1, result
        assert len(warnings[0]) < 400, len(warnings[0])
        assert "Skipping unparseable property 'NoValue'" in warnings[0]
        assert "'BBBBBBBB" in warnings[0]
        assert "..." in warnings[0]
        # The base was still looked up and extracted under its exact name.
        assert long_base in extracted

    def test_long_property_names_keep_distinct_merge_identity(self):
        """Names longer than the display bound still key by their exact value.

        A merge keyed on the bounded display label would collapse both base
        fields (they share their first 64 characters) into one identity.
        """
        from sexpdata import Symbol as Sexp

        from kcaa.tools.symbol_edit_tools import _resolve_extends_symbol

        prefix = "K" * (64 + 10)
        name_a = prefix + "_A"
        name_b = prefix + "_B"
        base_raw = [
            Sexp("symbol"),
            "KLCBase",
            [Sexp("property"), name_a, "base-a"],
            [Sexp("property"), name_b, "base-b"],
        ]
        variant = [
            Sexp("symbol"),
            "Derived",
            [Sexp("extends"), "KLCBase"],
            [Sexp("property"), name_a, "derived-a"],
        ]

        with (
            patch(
                "kcaa.tools.symbol_edit_tools._get_index_manager",
                return_value=_make_mock_manager(EXTENDS_BASE_PATH),
            ),
            patch(
                "kcaa.tools.symbol_edit_tools.extract_lib_symbol_raw",
                return_value=base_raw,
            ),
        ):
            merged = _resolve_extends_symbol(variant, "Device/Derived")

        assert _property_pairs(merged) == {name_a: "derived-a", name_b: "base-b"}
        identities = [name for _, name in _property_identities(merged)]
        assert len(identities) == 2
        assert identities.count(name_a) == 1
        assert identities.count(name_b) == 1

    def test_tool_places_all_private_fields_end_to_end(self, tools, tmp_sch):
        """add_symbol_to_schematic keeps KLC_A..D in lib_symbols and instance."""
        expected = {
            "KLC_A": "Base note A",
            "KLC_B": "Base note B",
            "KLC_C": "Derived note C",
            "KLC_D": "Derived note D",
        }

        with patch(
            "kcaa.tools.symbol_edit_tools._get_index_manager",
            return_value=_make_mock_manager(EXTENDS_BASE_PATH),
        ):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name="Device",
                    symbol_name="DerivedPrivate",
                    x=50.0,
                    y=50.0,
                )
            )
        assert result.get("success") is True, result
        assert result.get("warnings") == [], result

        sch = skip.Schematic(tmp_sch)
        lib_symbol = sch.lib_symbols["Device:DerivedPrivate"]
        assert _private_pairs(lib_symbol.raw) == expected

        placed = [s for s in sch.symbol if s.lib_id.value == "Device:DerivedPrivate"]
        assert len(placed) == 1
        assert _private_pairs(placed[0].raw) == expected

    def test_ordinary_property_override_semantics_unchanged(self):
        """Ordinary properties and structural attributes keep today's rules."""
        import sexpdata

        merged = self._resolve(_EXTENDS_PRIVATE_LIB_TEXT, "Device/DerivedPrivate")
        ordinary: dict[str, str] = {}
        for node in _property_nodes(merged):
            is_private, name_atom, value_atom = _property_parts(node)
            if not is_private:
                ordinary[_property_atom_text(name_atom)] = _property_atom_text(value_atom)

        assert ordinary["Shared"] == "derived-shared"
        assert ordinary["Reference"] == "U"
        assert ordinary["Value"] == "DerivedPrivate"
        assert _property_identities(merged).count((False, "Shared")) == 1

        tags = [
            child[0].value()
            for child in merged[2:]
            if isinstance(child, list) and len(child) >= 1 and isinstance(child[0], sexpdata.Symbol)
        ]
        assert "exclude_from_sim" in tags

        sub_symbols = [
            child[1]
            for child in merged[2:]
            if isinstance(child, list)
            and len(child) >= 2
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "symbol"
        ]
        assert "DerivedPrivate_0_1" in sub_symbols
        assert "DerivedPrivate_1_1" in sub_symbols

    def test_private_marker_preserved_after_merge(self):
        """Every merged private field keeps the ``private`` marker."""
        import sexpdata

        merged = self._resolve(_EXTENDS_PRIVATE_LIB_TEXT, "Device/DerivedPrivate")
        serialized = sexpdata.dumps(merged)

        private_names = [name for is_private, name in _property_identities(merged) if is_private]
        assert sorted(private_names) == ["KLC_A", "KLC_B", "KLC_C", "KLC_D"]
        for name in private_names:
            assert f'(property private "{name}"' in serialized

        shared = [
            node
            for node in _property_nodes(merged)
            if _property_atom_text(_property_parts(node)[1]) == "Shared"
        ]
        assert len(shared) == 1
        assert _property_parts(shared[0])[0] is False

    def test_stock_relay_extends_shape_merges_private_field(self):
        """Real Relay_SolidState/AQY282S shape keeps its KLC note.

        This is real-world shape coverage, not a #261 regression test: the
        stock pair has a single private field on one side, so it also passes
        with the old ``child[1]`` key.
        """
        merged = self._resolve(_REAL_AQY282S_LIB_TEXT, "Relay_SolidState/AQY282S")
        private = {"KLC_S6.2": "1-Form-A describes the internal structure of the relay"}
        assert _private_pairs(merged) == private

        pairs = _property_pairs(merged)
        assert pairs["Footprint"] == "Package_SO:SO-4_4.4x4.3mm_P2.54mm"
        assert pairs["Datasheet"] == "https://www.lcsc.com/datasheet/C5377929.pdf"
        assert pairs["Description"] == ("Solid State Relay (Photo MOSFET) 60V, 0.5A, 2.5Ohm, SO-4")

        placed = self._place(merged)
        assert _private_pairs(placed) == private
        placed_pairs = _property_pairs(placed)
        assert placed_pairs["Footprint"] == pairs["Footprint"]
        assert placed_pairs["Datasheet"] == pairs["Datasheet"]
        assert placed_pairs["Description"] == pairs["Description"]

        placed_names = [name for _, name in _property_identities(placed)]
        assert placed_names.count("Reference") == 1
        assert placed_names.count("Value") == 1
        assert "ki_keywords" not in placed_names
        assert "ki_fp_filters" not in placed_names


# ---------------------------------------------------------------------------
# TestRemoveSymbolFromSchematic
# ---------------------------------------------------------------------------


class TestRemoveSymbolFromSchematic:
    def test_removes_existing_symbol(self, tools, tmp_sch):
        """remove_symbol_from_schematic should remove R2 successfully."""
        result = asyncio.run(
            tools["remove_symbol_from_schematic"](
                schematic_path=tmp_sch,
                references=["R2"],
            )
        )
        assert result.get("success") is True, result
        assert result["total_removed_units"] >= 1
        assert result["results"]["R2"]["removed_units"] >= 1

    def test_removed_symbol_no_longer_in_schematic(self, tools, tmp_sch):
        """After removing R2, loading the schematic should show no R2."""
        asyncio.run(
            tools["remove_symbol_from_schematic"](
                schematic_path=tmp_sch,
                references=["R2"],
            )
        )
        sch = skip.Schematic(tmp_sch)
        refs = []
        try:
            for sym in sch.symbol:
                with contextlib.suppress(AttributeError):
                    refs.append(sym.property.Reference.value)
        except AttributeError:
            pass
        assert "R2" not in refs

    def test_other_symbols_preserved(self, tools, tmp_sch):
        """Removing R2 should leave R3, R4, R5 intact."""
        asyncio.run(
            tools["remove_symbol_from_schematic"](
                schematic_path=tmp_sch,
                references=["R2"],
            )
        )
        sch = skip.Schematic(tmp_sch)
        refs = set()
        try:
            for sym in sch.symbol:
                with contextlib.suppress(AttributeError):
                    refs.add(sym.property.Reference.value)
        except AttributeError:
            pass
        for expected in ("R3", "R4", "R5"):
            assert expected in refs, f"{expected} missing after removing R2"

    def test_creates_backup(self, tools, tmp_sch):
        """A .bak file should appear next to the schematic after removal."""
        asyncio.run(
            tools["remove_symbol_from_schematic"](
                schematic_path=tmp_sch,
                references=["R2"],
            )
        )
        assert os.path.exists(tmp_sch + ".bak")

    def test_reference_not_found_returns_error(self, tools, tmp_sch):
        """Removing a non-existent reference should return an error."""
        result = asyncio.run(
            tools["remove_symbol_from_schematic"](
                schematic_path=tmp_sch,
                references=["Z99"],
            )
        )
        assert "error" in result

    def test_invalid_extension_returns_error(self, tools):
        """A non-.kicad_sch path should be rejected immediately."""
        result = asyncio.run(
            tools["remove_symbol_from_schematic"](
                schematic_path="/tmp/bogus.txt",
                references=["R2"],
            )
        )
        assert "error" in result

    def test_empty_references_list_returns_error(self, tools, tmp_sch):
        """An empty references list should be rejected immediately."""
        result = asyncio.run(
            tools["remove_symbol_from_schematic"](
                schematic_path=tmp_sch,
                references=[],
            )
        )
        assert "error" in result

    def test_batch_remove_multiple_symbols(self, tools, tmp_sch):
        """Batch delete R2 and R3 in one call; both should be gone afterwards."""
        result = asyncio.run(
            tools["remove_symbol_from_schematic"](
                schematic_path=tmp_sch,
                references=["R2", "R3"],
            )
        )
        assert result.get("success") is True, result
        assert result["total_removed_units"] >= 2
        assert result["results"]["R2"]["removed_units"] >= 1
        assert result["results"]["R3"]["removed_units"] >= 1

        sch = skip.Schematic(tmp_sch)
        refs = set()
        try:
            for sym in sch.symbol:
                with contextlib.suppress(AttributeError):
                    refs.add(sym.property.Reference.value)
        except AttributeError:
            pass
        assert "R2" not in refs, "R2 should have been removed"
        assert "R3" not in refs, "R3 should have been removed"

    def test_batch_partial_not_found_reports_per_entry(self, tools, tmp_sch):
        """When some references exist and some don't, successes and errors are reported per entry."""
        result = asyncio.run(
            tools["remove_symbol_from_schematic"](
                schematic_path=tmp_sch,
                references=["R2", "Z99"],
            )
        )
        # Overall: at least one was removed so success=True
        assert result.get("success") is True, result
        assert result["results"]["R2"]["removed_units"] >= 1
        assert "error" in result["results"]["Z99"]


# ---------------------------------------------------------------------------
# TestSetComponentProperty
# ---------------------------------------------------------------------------


class TestSetComponentProperty:
    def test_update_existing_value(self, tools, tmp_sch):
        """Updating the Value property of an existing component should succeed."""
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "R1", "property_name": "Value", "property_value": "999k"}],
            )
        )
        assert result.get("success") is True, result
        assert result["results"][0]["action"] == "updated"
        assert result["results"][0]["units_where_updated"] == 1
        assert result["results"][0]["units_where_added"] == 0

    def test_different_properties_per_item(self, tools, tmp_sch):
        """Each items entry carries its own property/value pair."""
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {"reference": "R1", "property_name": "Value", "property_value": "22k"},
                    {
                        "reference": "R2",
                        "property_name": "MPN",
                        "property_value": "RC0402FR-0710KL",
                    },
                ],
            )
        )
        assert result.get("success") is True, result
        assert result["applied_count"] == 2
        assert result["results"][0]["reference"] == "R1"
        assert result["results"][0]["action"] == "updated"
        assert result["results"][1]["reference"] == "R2"
        assert result["results"][1]["action"] == "added"
        assert result["results"][1]["units_where_added"] == 1

    def test_update_persists_after_write(self, tools, tmp_sch):
        """The updated Value should be readable from the written file."""
        asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "R1", "property_name": "Value", "property_value": "47k"}],
            )
        )
        sch = skip.Schematic(tmp_sch)
        for sym in sch.symbol:
            try:
                if sym.property.Reference.value == "R1":
                    assert sym.property.Value.value == "47k"
                    return
            except AttributeError:
                continue
        pytest.fail("R1 not found in written schematic")

    def test_add_new_property(self, tools, tmp_sch):
        """Adding a new custom property (MPN) should report action=='added'."""
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {"reference": "R1", "property_name": "MPN", "property_value": "RC0402FR-0710KL"}
                ],
            )
        )
        assert result.get("success") is True, result
        assert result["results"][0]["action"] == "added"
        assert result["results"][0]["units_where_added"] == 1
        assert result["results"][0]["units_where_updated"] == 0

    def test_new_property_persists_after_write(self, tools, tmp_sch):
        """A newly added property should be readable from the written file."""
        asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {"reference": "R1", "property_name": "MPN", "property_value": "RC0402FR-0710KL"}
                ],
            )
        )
        sch = skip.Schematic(tmp_sch)
        for sym in sch.symbol:
            try:
                if sym.property.Reference.value == "R1":
                    assert "MPN" in sym.property
                    assert sym.property.MPN.value == "RC0402FR-0710KL"
                    return
            except AttributeError:
                continue
        pytest.fail("R1 not found in written schematic")

    def test_new_property_is_hidden(self, tools, tmp_sch):
        """Non-standard properties should have (hide yes) in their effects."""
        import sexpdata

        asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {"reference": "R1", "property_name": "Manufacturer", "property_value": "Yageo"}
                ],
            )
        )
        sch = skip.Schematic(tmp_sch)
        for sym in sch.symbol:
            try:
                if sym.property.Reference.value != "R1":
                    continue
            except AttributeError:
                continue
            # Walk the raw tree to verify (hide yes) — both key AND value.
            for prop in sym.property:
                try:
                    if prop.children[0] != "Manufacturer":
                        continue
                except (AttributeError, IndexError):
                    continue
                raw_tree = prop._pv._tree
                for child in raw_tree:
                    if (
                        isinstance(child, list)
                        and len(child) >= 1
                        and isinstance(child[0], sexpdata.Symbol)
                        and child[0].value() == "effects"
                    ):
                        hide_yes_found = any(
                            isinstance(c, list)
                            and len(c) >= 2
                            and isinstance(c[0], sexpdata.Symbol)
                            and c[0].value() == "hide"
                            and isinstance(c[1], sexpdata.Symbol)
                            and c[1].value() == "yes"
                            for c in child
                        )
                        assert hide_yes_found, (
                            f"Expected (hide yes) in effects of new property, got effects: {child}"
                        )
                        return
                pytest.fail("No effects node found on Manufacturer property")
        pytest.fail("R1 not found in written schematic")

    def test_creates_backup(self, tools, tmp_sch):
        """A .bak file should appear next to the schematic after editing."""
        asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "R1", "property_name": "Value", "property_value": "1k"}],
            )
        )
        assert os.path.exists(tmp_sch + ".bak")

    def test_reference_not_found_returns_error(self, tools, tmp_sch):
        """An unknown reference yields a per-reference error, not a call failure."""
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "Z99", "property_name": "Value", "property_value": "1k"}],
            )
        )
        assert result.get("success") is False, result
        assert result["results"][0]["reference"] == "Z99"
        assert "error" in result["results"][0]
        assert result["applied_count"] == 0

    def test_empty_reference_returns_error(self, tools, tmp_sch):
        """An empty reference string should be rejected."""
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "", "property_name": "Value", "property_value": "1k"}],
            )
        )
        assert "error" in result

    def test_empty_property_name_returns_error(self, tools, tmp_sch):
        """An empty property_name should be rejected."""
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "R1", "property_name": "", "property_value": "1k"}],
            )
        )
        assert "error" in result

    def test_unknown_item_field_rejected(self, tools, tmp_sch):
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {
                        "reference": "R1",
                        "property_name": "Value",
                        "property_value": "1k",
                        "bogus": 1,
                    }
                ],
            )
        )
        assert "error" in result
        assert "bogus" in result["error"]

    def test_partial_mutation_rolled_back_on_failure(self, tools, tmp_sch, monkeypatch):
        """If applying an item fails mid-way, its partial tree mutation must
        not reach the saved file (partial-apply contract)."""
        import kcaa.tools.symbol_edit_tools as sym_tools

        real_safe = sym_tools.safe_schematic
        calls = {"n": 0}

        def fake_safe(path):
            calls["n"] += 1
            sch = real_safe(path)
            if calls["n"] == 1:
                # First parse: make R2's clone SUCCEED (attaching a property
                # to the tree — a genuine partial mutation) and then raise.
                for sym in sch.symbol:
                    try:
                        if sym.property.Reference.value == "R2":
                            orig_clone = sym.property.Value.clone

                            def bad_clone(_orig_clone=orig_clone, *a, **k):
                                _orig_clone(*a, **k)
                                raise RuntimeError("simulated post-clone failure")

                            sym.property.Value.clone = bad_clone
                            break
                    except AttributeError:
                        continue
            return sch

        monkeypatch.setattr(sym_tools, "safe_schematic", fake_safe)

        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {"reference": "R1", "property_name": "Value", "property_value": "22k"},
                    {"reference": "R2", "property_name": "MPN", "property_value": "X1"},
                ],
            )
        )
        assert result["applied_count"] == 1, result
        assert result["failure_count"] == 1, result
        assert "error" in result["results"][1]

        # The written file must contain R1's change but NOT the failed
        # item's partial residue (no stray duplicate Value/MPN on R2).
        sch = skip.Schematic(tmp_sch)
        for sym in sch.symbol:
            try:
                ref = sym.property.Reference.value
            except AttributeError:
                continue
            if ref == "R1":
                assert sym.property.Value.value == "22k"
            elif ref == "R2":
                names = [p.children[0] for p in sym.property]
                assert names.count("Value") == 1, names
                assert "MPN" not in names

    def test_invalid_extension_returns_error(self, tools):
        """A non-.kicad_sch path should be rejected immediately."""
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path="/tmp/bogus.txt",
                items=[{"reference": "R1", "property_name": "Value", "property_value": "1k"}],
            )
        )
        assert "error" in result

    def test_update_is_idempotent(self, tools, tmp_sch):
        """Calling set_symbol_property twice should not duplicate properties."""
        asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {"reference": "R1", "property_name": "MPN", "property_value": "RC0402FR-0710KL"}
                ],
            )
        )
        result2 = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {"reference": "R1", "property_name": "MPN", "property_value": "RC0402FR-0710KL"}
                ],
            )
        )
        # Second call should update (not add) the existing property.
        assert result2.get("success") is True, result2
        assert result2["results"][0]["action"] == "updated", (
            f"Second call should be 'updated', got {result2['results'][0]['action']!r}"
        )
        # Reload from disk: exactly one MPN property should exist.
        sch = skip.Schematic(tmp_sch)
        for sym in sch.symbol:
            try:
                if sym.property.Reference.value != "R1":
                    continue
            except AttributeError:
                continue
            mpn_count = sum(1 for p in sym.property if getattr(p, "children", [None])[0] == "MPN")
            assert mpn_count == 1, f"Expected 1 MPN property, found {mpn_count}"
            assert sym.property.MPN.value == "RC0402FR-0710KL"
            return
        pytest.fail("R1 not found in written schematic")

    def test_units_updated_count(self, tools, tmp_sch):
        """units_updated should equal the number of units with the reference."""
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "R1", "property_name": "Value", "property_value": "2k2"}],
            )
        )
        assert result.get("success") is True, result
        # tools_test.kicad_sch has single-unit symbols; R1 has 1 unit.
        assert result["results"][0]["units_updated"] == 1

    def test_empty_property_value_accepted(self, tools, tmp_sch):
        """An empty property_value is valid and should be persisted."""
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "R1", "property_name": "Value", "property_value": ""}],
            )
        )
        assert result.get("success") is True, result
        sch = skip.Schematic(tmp_sch)
        for sym in sch.symbol:
            try:
                if sym.property.Reference.value == "R1":
                    assert sym.property.Value.value == ""
                    return
            except AttributeError:
                continue
        pytest.fail("R1 not found in written schematic")

    def test_file_not_found_returns_error(self, tools):
        """A path to a non-existent .kicad_sch file should return an error."""
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path="/tmp/does_not_exist.kicad_sch",
                items=[{"reference": "R1", "property_name": "Value", "property_value": "1k"}],
            )
        )
        assert "error" in result

    def test_footprint_update_is_hidden(self, tools, tmp_sch):
        """When adding a new Footprint property, it should be hidden per KiCad convention."""
        import sexpdata

        # Use a reference whose Footprint property is absent in the fixture.
        # Add a fresh symbol first (R8 doesn't exist), then set its Footprint.
        # Alternatively, confirm an existing component's Footprint value can be
        # updated and its hidden state is preserved from the original.
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {"reference": "R1", "property_name": "Footprint", "property_value": "R_0402"}
                ],
            )
        )
        assert result.get("success") is True, result
        # Footprint already exists on placed symbols; updating preserves its
        # existing hide state (which is hide=yes per KiCad convention).
        sch = skip.Schematic(tmp_sch)
        for sym in sch.symbol:
            try:
                if sym.property.Reference.value != "R1":
                    continue
            except AttributeError:
                continue
            for prop in sym.property:
                try:
                    if prop.children[0] != "Footprint":
                        continue
                except (AttributeError, IndexError):
                    continue
                assert prop.value == "R_0402", f"Unexpected Footprint value: {prop.value}"
                # Confirm the property is still hidden in the written file.
                raw_tree = prop._pv._tree
                for child in raw_tree:
                    if (
                        isinstance(child, list)
                        and len(child) >= 1
                        and isinstance(child[0], sexpdata.Symbol)
                        and child[0].value() == "hide"
                        and len(child) >= 2
                        and isinstance(child[1], sexpdata.Symbol)
                        and child[1].value() == "yes"
                    ):
                        return  # hide=yes confirmed
                # Also check inside (effects ...) for KiCad10 format
                for child in raw_tree:
                    if (
                        isinstance(child, list)
                        and len(child) >= 1
                        and isinstance(child[0], sexpdata.Symbol)
                        and child[0].value() == "effects"
                    ):
                        hide_yes = any(
                            isinstance(c, list)
                            and len(c) >= 2
                            and isinstance(c[0], sexpdata.Symbol)
                            and c[0].value() == "hide"
                            and isinstance(c[1], sexpdata.Symbol)
                            and c[1].value() == "yes"
                            for c in child
                        )
                        if hide_yes:
                            return
                pytest.fail("Footprint property is not hidden after update")
        pytest.fail("R1 not found in written schematic")

    @staticmethod
    def _assert_rejected(tools, path, items):
        """Assert an item batch is rejected without touching the file."""
        before = Path(path).read_bytes()
        result = asyncio.run(tools["set_symbol_property"](schematic_path=path, items=items))
        assert "error" in result, result
        assert Path(path).read_bytes() == before
        assert not os.path.exists(path + ".bak")
        return result

    def test_sets_dnp_and_bom_flags(self, tools, tmp_sch):
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "R1", "attributes": {"in_bom": False, "dnp": True}}],
            )
        )
        assert result.get("success") is True, result
        item = result["results"][0]
        assert item["action"] == "attributes"
        assert item["attributes_applied"] == ["dnp", "in_bom"]
        assert item["units_updated"] == 1
        assert item["units_where_updated"] == 0
        assert item["units_where_added"] == 0

        raw = _symbol_units(tmp_sch, "R1")[0]._pv._tree
        assert _flag_value(raw, "dnp") == "yes"
        assert _flag_value(raw, "in_bom") == "no"

        listed = asyncio.run(
            tools["list_symbol_properties"](schematic_path=tmp_sch, references=["R1"])
        )
        attributes = listed["results"][0]["attributes"]
        assert attributes["dnp"] is True
        assert attributes["in_bom"] is False

    def test_flags_written_to_every_unit(self, tools, tmp_multi_sch):
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_multi_sch,
                items=[{"reference": "U1", "attributes": {"dnp": True, "on_board": False}}],
            )
        )
        assert result.get("success") is True, result
        assert result["results"][0]["units_updated"] == 2
        units = _symbol_units(tmp_multi_sch, "U1")
        assert len(units) == 2
        for unit in units:
            raw = unit._pv._tree
            assert _flag_value(raw, "dnp") == "yes"
            assert _flag_value(raw, "on_board") == "no"

    def test_sets_exclude_from_sim_on_every_unit(self, tools, tmp_multi_sch):
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_multi_sch,
                items=[
                    {
                        "reference": "U1",
                        "attributes": {"exclude_from_sim": True, "in_bom": False},
                    }
                ],
            )
        )
        assert result.get("success") is True, result
        assert result["results"][0]["units_updated"] == 2
        units = _symbol_units(tmp_multi_sch, "U1")
        assert len(units) == 2
        for unit in units:
            raw = unit._pv._tree
            assert _flag_value(raw, "exclude_from_sim") == "yes"
            assert _flag_value(raw, "in_bom") == "no"

        listed = asyncio.run(
            tools["list_symbol_properties"](schematic_path=tmp_multi_sch, references=["U1"])
        )
        attributes = listed["results"][0]["attributes"]
        assert attributes["exclude_from_sim"] is True
        assert attributes["in_bom"] is False

    def test_only_requested_flags_change(self, tools, tmp_sch):
        asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "R1", "attributes": {"dnp": True}}],
            )
        )
        raw = _symbol_units(tmp_sch, "R1")[0]._pv._tree
        assert _flag_value(raw, "exclude_from_sim") == "no"
        assert _flag_value(raw, "in_bom") == "yes"
        assert _flag_value(raw, "on_board") == "yes"
        assert _flag_value(raw, "dnp") == "yes"

    def test_property_and_attributes_share_one_backup(self, tools, tmp_sch):
        before = Path(tmp_sch).read_bytes()
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {
                        "reference": "R2",
                        "property_name": "MPN",
                        "property_value": "X1",
                        "attributes": {"dnp": True, "on_board": False},
                    }
                ],
            )
        )
        assert result.get("success") is True, result
        assert result["results"][0]["action"] == "added"
        raw = _symbol_units(tmp_sch, "R2")[0]._pv._tree
        assert _flag_value(raw, "dnp") == "yes"
        assert _flag_value(raw, "on_board") == "no"
        assert _property_pairs(raw)["MPN"] == "X1"

        backups = list(Path(tmp_sch).parent.glob(Path(tmp_sch).name + ".bak*"))
        assert len(backups) == 1
        assert Path(tmp_sch + ".bak").read_bytes() == before

    def test_inserts_missing_flags_and_keeps_existing_nodes(self, tools, tmp_path):
        path = tmp_path / "no_flags.kicad_sch"
        path.write_text(_MINIMAL_NO_FLAG_SCH_TEXT, encoding="utf-8")

        before_raw = _symbol_units(str(path), "R1")[0]._pv._tree
        before_pos_node = _node_text(_flag_node(before_raw, "in_pos_files"))

        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=str(path),
                items=[{"reference": "R1", "attributes": {"dnp": True, "on_board": False}}],
            )
        )
        assert result.get("success") is True, result

        after_raw = _symbol_units(str(path), "R1")[0]._pv._tree
        assert _flag_value(after_raw, "on_board") == "no"
        assert _flag_value(after_raw, "dnp") == "yes"
        assert _node_text(_flag_node(after_raw, "in_pos_files")) == before_pos_node
        after_tags = _child_tags(after_raw)
        # Existing nodes are not rewritten. New flags take their canonical
        # place around the in_pos_files anchor, which therefore shifts right.
        assert (
            after_tags.index("on_board")
            < after_tags.index("in_pos_files")
            < after_tags.index("dnp")
            < after_tags.index("uuid")
        )
        assert _flag_value(after_raw, "exclude_from_sim") == "no"
        assert _flag_value(after_raw, "in_bom") == "yes"

    def test_normalises_flag_node_with_extra_atoms(self, tools, tmp_path):
        text = _MINIMAL_NO_FLAG_SCH_TEXT.replace(
            "(in_pos_files yes)", "(in_pos_files yes) (dnp yes extra)"
        )
        path = tmp_path / "extra_atoms.kicad_sch"
        path.write_text(text, encoding="utf-8")

        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=str(path),
                items=[{"reference": "R1", "attributes": {"dnp": False}}],
            )
        )
        assert result.get("success") is True, result
        raw = _symbol_units(str(path), "R1")[0]._pv._tree
        assert _flag_count(raw, "dnp") == 1
        assert _node_text(_flag_node(raw, "dnp")) == "(dnp no)"

    def test_removes_duplicate_flag_nodes(self, tools, tmp_path):
        text = _MINIMAL_NO_FLAG_SCH_TEXT.replace(
            "(in_pos_files yes)", "(in_pos_files yes) (dnp no) (dnp yes)"
        )
        path = tmp_path / "duplicate_flags.kicad_sch"
        path.write_text(text, encoding="utf-8")

        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=str(path),
                items=[{"reference": "R1", "attributes": {"dnp": True}}],
            )
        )
        assert result.get("success") is True, result
        raw = _symbol_units(str(path), "R1")[0]._pv._tree
        assert _flag_count(raw, "dnp") == 1
        assert _node_text(_flag_node(raw, "dnp")) == "(dnp yes)"

    def test_dedupes_unrequested_flag_nodes(self, tools, tmp_path):
        text = _MINIMAL_NO_FLAG_SCH_TEXT.replace(
            "(in_pos_files yes)", "(in_pos_files yes) (dnp yes) (dnp no)"
        )
        path = tmp_path / "unrequested_duplicates.kicad_sch"
        path.write_text(text, encoding="utf-8")

        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=str(path),
                items=[{"reference": "R1", "attributes": {"in_bom": False}}],
            )
        )
        assert result.get("success") is True, result
        raw = _symbol_units(str(path), "R1")[0]._pv._tree
        assert _flag_value(raw, "in_bom") == "no"
        assert _flag_count(raw, "dnp") == 1
        assert _node_text(_flag_node(raw, "dnp")) == "(dnp no)"

        listed = asyncio.run(
            tools["list_symbol_properties"](schematic_path=str(path), references=["R1"])
        )
        assert listed["results"][0]["attributes"]["dnp"] is False

    def test_missing_flag_inserted_in_canonical_position(self, tools, tmp_path):
        text = _MINIMAL_NO_FLAG_SCH_TEXT.replace("(exclude_from_sim no) ", "").replace(
            "(in_bom yes)", "(in_bom yes) (on_board yes)"
        )
        path = tmp_path / "missing_exclude.kicad_sch"
        path.write_text(text, encoding="utf-8")

        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=str(path),
                items=[{"reference": "R1", "attributes": {"exclude_from_sim": True}}],
            )
        )
        assert result.get("success") is True, result
        raw = _symbol_units(str(path), "R1")[0]._pv._tree
        assert _flag_value(raw, "exclude_from_sim") == "yes"
        tags = _child_tags(raw)
        assert tags.index("exclude_from_sim") < tags.index("in_bom")
        assert tags.index("on_board") < tags.index("in_pos_files")
        assert _node_text(_flag_node(raw, "in_pos_files")) == "(in_pos_files yes)"

    def test_rejects_non_bool_attribute_value(self, tools, tmp_sch):
        result = self._assert_rejected(
            tools, tmp_sch, [{"reference": "R1", "attributes": {"dnp": "yes"}}]
        )
        assert "bool" in result["error"]

    def test_rejects_int_attribute_value(self, tools, tmp_sch):
        result = self._assert_rejected(
            tools, tmp_sch, [{"reference": "R1", "attributes": {"dnp": 1}}]
        )
        assert "int" in result["error"]

    def test_rejects_none_attribute_value(self, tools, tmp_sch):
        result = self._assert_rejected(
            tools, tmp_sch, [{"reference": "R1", "attributes": {"dnp": None}}]
        )
        assert "NoneType" in result["error"]

    def test_rejects_unknown_attribute_name(self, tools, tmp_sch):
        result = self._assert_rejected(
            tools, tmp_sch, [{"reference": "R1", "attributes": {"bogus": True}}]
        )
        assert "bogus" in result["error"]

    def test_rejects_empty_attributes(self, tools, tmp_sch):
        self._assert_rejected(tools, tmp_sch, [{"reference": "R1", "attributes": {}}])

    def test_rejects_item_without_property_or_attributes(self, tools, tmp_sch):
        self._assert_rejected(tools, tmp_sch, [{"reference": "R1"}])

    def test_rejects_property_named_like_flag(self, tools, tmp_sch):
        result = self._assert_rejected(
            tools,
            tmp_sch,
            [{"reference": "R1", "property_name": "dnp", "property_value": "yes"}],
        )
        assert "dnp" in result["error"]

    def test_rejects_attributes_without_reference(self, tools, tmp_sch):
        self._assert_rejected(tools, tmp_sch, [{"attributes": {"dnp": True}}])

    def test_rejects_non_dict_attributes(self, tools, tmp_sch):
        self._assert_rejected(tools, tmp_sch, [{"reference": "R1", "attributes": ["dnp"]}])

    def test_rejects_partial_property_pair(self, tools, tmp_sch):
        self._assert_rejected(tools, tmp_sch, [{"reference": "R1", "property_name": "Value"}])

    def test_partial_apply_writes_valid_item(self, tools, tmp_sch):
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {"reference": "Z99", "attributes": {"dnp": True}},
                    {
                        "reference": "R2",
                        "property_name": "MPN",
                        "property_value": "X1",
                        "attributes": {"dnp": True},
                    },
                ],
            )
        )
        assert result["success"] is False, result
        assert result["applied_count"] == 1
        assert result["failure_count"] == 1
        assert result["results"][0]["reference"] == "Z99"
        assert "error" in result["results"][0]
        assert result["results"][1]["success"] is True
        raw = _symbol_units(tmp_sch, "R2")[0]._pv._tree
        assert _flag_value(raw, "dnp") == "yes"
        assert _property_pairs(raw)["MPN"] == "X1"

    def test_flag_write_is_idempotent(self, tools, tmp_path):
        path = tmp_path / "idempotent_flags.kicad_sch"
        path.write_text(_MINIMAL_NO_FLAG_SCH_TEXT, encoding="utf-8")
        for _ in range(2):
            result = asyncio.run(
                tools["set_symbol_property"](
                    schematic_path=str(path),
                    items=[{"reference": "R1", "attributes": {"dnp": True, "on_board": True}}],
                )
            )
            assert result.get("success") is True, result
            raw = _symbol_units(str(path), "R1")[0]._pv._tree
            assert _flag_count(raw, "dnp") == 1
            assert _flag_count(raw, "on_board") == 1
            assert _flag_value(raw, "dnp") == "yes"
            assert _flag_value(raw, "on_board") == "yes"


# ---------------------------------------------------------------------------
# TestSymbolText
# ---------------------------------------------------------------------------


class TestSymbolText:
    """Text-field geometry for placed symbol properties (issue #399)."""

    @staticmethod
    def _set(tools, path, items):
        return asyncio.run(tools["set_symbol_text"](schematic_path=path, items=items))

    @staticmethod
    def _get(tools, path, references=None):
        return asyncio.run(tools["get_symbol_text"](schematic_path=path, references=references))

    @staticmethod
    def _get_property(tools, path, reference, name):
        result = TestSymbolText._get(tools, path, [reference])
        assert result["not_found"] == [], result
        return next(
            item
            for item in result["items"]
            if item["reference"] == reference and item["property_name"] == name
        )

    def test_writes_position_rotation_justify_and_property_level_hide(self, tools, tmp_sch):
        result = self._set(
            tools,
            tmp_sch,
            [
                {
                    "reference": "R1",
                    "property_name": "Value",
                    "x": 170.25,
                    "y": 110.5,
                    "rotation_deg": 90.0,
                    "justify": ["Left"],
                    "visible": False,
                }
            ],
        )
        assert result["success"] is True, result
        assert result["count"] == 1
        assert result["applied_count"] == 1
        assert result["failure_count"] == 0

        node = _disk_property_node(tmp_sch, "R1", "Value")
        at = _sexp_child(node, "at")
        assert at is not None
        assert (at[1], at[2], at[3]) == (170.25, 110.5, 90)
        assert isinstance(at[3], int)
        assert _raw_property_justify(_disk_symbol_nodes(tmp_sch, "R1")[0], "Value") == ["left"]

        # KiCad 10 writes (hide yes) on the property, right after (at ...),
        # and not inside (effects ...).
        hide = _sexp_child(node, "hide")
        effects = _sexp_child(node, "effects")
        assert hide is not None and hide[1].value() == "yes"
        assert effects is not None
        assert _sexp_child(effects, "hide") is None
        assert node.index(hide) == node.index(at) + 1
        assert node.index(hide) < node.index(effects)
        assert _sexp_child(node, "do_not_autoplace")[1].value() == "yes"

    @pytest.mark.parametrize(("requested", "saved"), [(90, 90), (90.0, 90), (-90, 270), (450, 90)])
    def test_rotation_is_rounded_and_normalised(self, tools, tmp_sch, requested, saved):
        result = self._set(
            tools,
            tmp_sch,
            [{"reference": "R1", "property_name": "Value", "rotation_deg": requested}],
        )
        assert result["success"] is True, result
        at = _sexp_child(_disk_property_node(tmp_sch, "R1", "Value"), "at")
        assert at is not None
        assert at[3] == saved
        assert isinstance(at[3], int)
        assert self._get_property(tools, tmp_sch, "R1", "Value")["rotation_deg"] == saved

    def test_justify_empty_list_clears_alignment(self, tools, tmp_sch):
        # Value starts with (justify left) in the fixture; [] means centred.
        result = self._set(
            tools,
            tmp_sch,
            [{"reference": "R1", "property_name": "Value", "justify": []}],
        )
        assert result["success"] is True, result
        effects = _sexp_child(_disk_property_node(tmp_sch, "R1", "Value"), "effects")
        assert effects is not None
        assert _sexp_child(effects, "justify") is None
        assert self._get_property(tools, tmp_sch, "R1", "Value")["justify"] == []

    def test_visible_toggles_property_level_hide(self, tools, tmp_sch):
        # R1's Footprint ships with a property-level (hide yes) after (at ...).
        node = _disk_property_node(tmp_sch, "R1", "Footprint")
        assert _sexp_child(node, "hide") is not None
        assert _sexp_child(_sexp_child(node, "effects"), "hide") is None

        shown = self._set(
            tools,
            tmp_sch,
            [{"reference": "R1", "property_name": "Footprint", "visible": True}],
        )
        assert shown["success"] is True, shown
        node = _disk_property_node(tmp_sch, "R1", "Footprint")
        assert _sexp_child(node, "hide") is None
        effects = _sexp_child(node, "effects")
        assert effects is not None
        assert _sexp_child(effects, "hide") is None
        assert self._get_property(tools, tmp_sch, "R1", "Footprint")["visible"] is True

        hidden = self._set(
            tools,
            tmp_sch,
            [{"reference": "R1", "property_name": "Footprint", "visible": False}],
        )
        assert hidden["success"] is True, hidden
        node = _disk_property_node(tmp_sch, "R1", "Footprint")
        hide = _sexp_child(node, "hide")
        assert hide is not None and hide[1].value() == "yes"
        effects = _sexp_child(node, "effects")
        assert effects is not None
        assert _sexp_child(effects, "hide") is None
        assert self._get_property(tools, tmp_sch, "R1", "Footprint")["visible"] is False

    def test_visible_true_clears_effects_level_hide(self, tools, tmp_sch):
        # R3's Description carries (hide yes) inside (effects ...), not on the
        # property itself (tests/unit/tools/fixtures/tools_test.kicad_sch:91).
        node = _disk_property_node(tmp_sch, "R3", "Description")
        assert _sexp_child(node, "hide") is None
        effects = _sexp_child(node, "effects")
        assert effects is not None
        assert _sexp_child(effects, "hide") is not None
        assert self._get_property(tools, tmp_sch, "R3", "Description")["visible"] is False

        shown = self._set(
            tools,
            tmp_sch,
            [{"reference": "R3", "property_name": "Description", "visible": True}],
        )
        assert shown["success"] is True, shown
        node = _disk_property_node(tmp_sch, "R3", "Description")
        assert _sexp_child(node, "hide") is None
        effects = _sexp_child(node, "effects")
        assert effects is not None
        assert _sexp_child(effects, "hide") is None
        assert self._get_property(tools, tmp_sch, "R3", "Description")["visible"] is True

    def test_custom_property_is_matched_case_insensitively_and_keeps_its_value(
        self, tools, tmp_sch
    ):
        added = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "R1", "property_name": "MPN", "property_value": "RC0402FR"}],
            )
        )
        assert added.get("success") is True, added

        result = self._set(
            tools,
            tmp_sch,
            [{"reference": "R1", "property_name": "mpn", "relative_x": 1.5}],
        )
        assert result["success"] is True, result
        assert result["results"][0]["property_name"] == "MPN"

        node = _disk_property_node(tmp_sch, "R1", "MPN")
        at = _sexp_child(node, "at")
        assert at is not None
        assert float(at[1]) == pytest.approx(162.79)
        # The text value is untouched; set_symbol_text only moves the field.
        assert _property_pairs(_disk_symbol_nodes(tmp_sch, "R1")[0])["MPN"] == "RC0402FR"

    def test_missing_or_empty_property_name_is_rejected_before_parsing(self, tools, tmp_sch):
        before = Path(tmp_sch).read_bytes()
        for item in (
            {"reference": "R1", "x": 1.0},
            {"reference": "R1", "property_name": "", "x": 1.0},
        ):
            result = self._set(tools, tmp_sch, [item])
            assert "error" in result
            assert "property_name" in result["error"]
        assert Path(tmp_sch).read_bytes() == before
        assert not os.path.exists(tmp_sch + ".bak")

    def test_unknown_property_is_a_per_item_error_listing_available_names(self, tools, tmp_sch):
        result = self._set(
            tools,
            tmp_sch,
            [{"reference": "R1", "property_name": "NOPE", "relative_x": 1.0}],
        )
        assert result["success"] is False
        assert result["applied_count"] == 0
        assert result["failure_count"] == 1
        error = result["results"][0]["error"]
        assert "NOPE" in error
        assert "Reference" in error
        assert "Value" in error
        assert not os.path.exists(tmp_sch + ".bak")

    def test_multi_unit_relative_offsets_use_each_anchor_and_absolute_is_rejected(
        self, tools, tmp_multi_sch
    ):
        before = Path(tmp_multi_sch).read_bytes()
        rejected = self._set(
            tools,
            tmp_multi_sch,
            [{"reference": "U1", "property_name": "Value", "x": 10.0, "y": 20.0}],
        )
        assert rejected["success"] is False, rejected
        assert rejected["applied_count"] == 0
        assert "relative_x" in rejected["results"][0]["error"]
        assert Path(tmp_multi_sch).read_bytes() == before
        assert not os.path.exists(tmp_multi_sch + ".bak")

        applied = self._set(
            tools,
            tmp_multi_sch,
            [{"reference": "U1", "property_name": "Value", "relative_x": 2.54}],
        )
        assert applied["success"] is True, applied
        nodes = _disk_symbol_nodes(tmp_multi_sch, "U1")
        assert len(nodes) == 2
        # U1's units are anchored at x=100 and x=120.
        assert [_raw_property_at(node, "Value")[0] for node in nodes] == [102.54, 122.54]

    @pytest.mark.parametrize(
        ("items", "expected"),
        [
            (
                [{"reference": "R1", "property_name": "Value", "x": 1.0, "relative_x": 1.0}],
                "mix",
            ),
            (
                [{"reference": "R1", "property_name": "Value", "x": 1.0, "bogus": 1}],
                "bogus",
            ),
            (
                [{"reference": "R1", "property_name": "Value", "justify": ["left", "right"]}],
                "left",
            ),
            (
                [{"reference": "R1", "property_name": "Value", "justify": ["diagonal"]}],
                "justify",
            ),
            (
                [{"reference": "R1", "property_name": "Value", "justify": ["top", "bottom"]}],
                "top",
            ),
            (
                [
                    {"reference": "R1", "property_name": "Value", "x": 1.0},
                    {"reference": "R1", "property_name": "value", "x": 2.0},
                ],
                "duplicate",
            ),
            (
                [{"reference": "R1", "property_name": "dnp", "x": 1.0}],
                "attributes",
            ),
            (
                [{"reference": "R1", "property_name": "Value", "x": True}],
                "number",
            ),
            (
                [{"reference": "R1", "property_name": "Value", "relative_x": float("inf")}],
                "finite",
            ),
            (
                [{"reference": "R1", "property_name": "Value", "x": 10**400}],
                "finite",
            ),
            (
                [{"reference": "R1", "property_name": "Value", "rotation_deg": 10**400}],
                "finite",
            ),
            (
                [{"reference": "R1", "property_name": "Value", "rotation_deg": "90"}],
                "rotation_deg",
            ),
            (
                [{"reference": "R1", "property_name": "Value", "visible": 1}],
                "boolean",
            ),
        ],
    )
    def test_batch_validation_rejects_without_touching_disk(self, tools, tmp_sch, items, expected):
        before = Path(tmp_sch).read_bytes()
        result = self._set(tools, tmp_sch, items)
        assert "error" in result, result
        assert expected in result["error"]
        assert Path(tmp_sch).read_bytes() == before
        assert not os.path.exists(tmp_sch + ".bak")

    def test_partial_apply_writes_success_and_one_backup(self, tools, tmp_sch):
        before = Path(tmp_sch).read_bytes()
        result = self._set(
            tools,
            tmp_sch,
            [
                {"reference": "R1", "property_name": "MPN", "relative_x": 1.0},
                {"reference": "R2", "property_name": "Value", "relative_x": 2.0},
            ],
        )
        assert result["success"] is False
        assert result["count"] == 2
        assert result["applied_count"] == 1
        assert result["failure_count"] == 1
        assert "MPN" in result["results"][0]["error"]
        assert result["results"][1]["success"] is True

        assert _property_pairs(_disk_symbol_nodes(tmp_sch, "R1")[0]).get("MPN") is None
        assert _raw_property_at(_disk_symbol_nodes(tmp_sch, "R2")[0], "Value")[0] == 102.0
        assert Path(tmp_sch).read_bytes() != before
        assert os.path.exists(tmp_sch + ".bak")
        assert Path(tmp_sch + ".bak").read_bytes() == before

    def test_get_reports_file_geometry_and_anchor_relative_offsets(self, tools, tmp_sch):
        written = self._set(
            tools,
            tmp_sch,
            [
                {
                    "reference": "R1",
                    "property_name": "Value",
                    "x": 170.5,
                    "y": 110.25,
                    "rotation_deg": -90,
                    "justify": ["Right", "Top"],
                    "visible": False,
                }
            ],
        )
        assert written["success"] is True, written

        at = _sexp_child(_disk_property_node(tmp_sch, "R1", "Value"), "at")
        assert at is not None
        value = self._get_property(tools, tmp_sch, "R1", "Value")
        assert (value["x"], value["y"]) == (float(at[1]), float(at[2]))
        assert value["relative_x"] == round(float(at[1]) - 161.29, 4)
        assert value["relative_y"] == round(float(at[2]) - 105.41, 4)
        assert value["unit"] == 1
        assert value["text"] == "R_Small"
        assert value["rotation_deg"] == 270
        assert value["justify"] == ["right", "top"]
        assert value["visible"] is False
        assert value["do_not_autoplace"] is True

    def test_get_falls_back_to_anchor_when_property_has_no_at(self, tools, tmp_sch):
        text = Path(tmp_sch).read_text()
        needle = '(property "Value" "R_Small" (at 163.83 106.6799 0)'
        assert needle in text
        Path(tmp_sch).write_text(text.replace(needle, '(property "Value" "R_Small"', 1))

        value = self._get_property(tools, tmp_sch, "R1", "Value")
        assert (value["x"], value["y"]) == (161.29, 105.41)
        assert (value["relative_x"], value["relative_y"]) == (0.0, 0.0)
        assert value["rotation_deg"] == 0

    def test_geometry_write_inserts_at_after_value_when_property_has_no_at(self, tools, tmp_sch):
        text = Path(tmp_sch).read_text()
        needle = '(property "Value" "R_Small" (at 163.83 106.6799 0)'
        assert needle in text
        Path(tmp_sch).write_text(text.replace(needle, '(property "Value" "R_Small"', 1))

        result = self._set(
            tools, tmp_sch, [{"reference": "R1", "property_name": "Value", "x": 170.0, "y": 110.0}]
        )
        assert result["success"] is True, result

        node = _disk_property_node(tmp_sch, "R1", "Value")
        _, _, value_atom = _property_parts(node)
        assert _property_atom_text(value_atom) == "R_Small"
        at = _sexp_child(node, "at")
        assert at is not None
        assert _flag_count(node, "at") == 1
        # (property, name, value, at, ...): the new node must follow the value.
        assert node.index(at) == 3
        assert (at[1], at[2]) == (170.0, 110.0)

    def test_private_grammar_write_inserts_at_after_value(self, tools, tmp_sch):
        """The ``private`` marker shifts the at-node insertion index to 4.

        KiCad's library grammar is ``(property private "Name" "Value" ...)``,
        so the name is at index 2 and the value at index 3.  Inserting
        ``(at ...)`` at index 3 would split the name/value pair.
        """
        text = Path(tmp_sch).read_text()
        needle = '(property "Value" "R_Small" (at 163.83 106.6799 0)'
        assert needle in text
        Path(tmp_sch).write_text(
            text.replace(needle, '(property private "KLC_X" "private value text"', 1)
        )

        result = self._set(
            tools,
            tmp_sch,
            [{"reference": "R1", "property_name": "KLC_X", "x": 170.0, "y": 110.0}],
        )
        assert result["success"] is True, result

        node = _disk_property_node(tmp_sch, "R1", "KLC_X")
        is_private, name_atom, value_atom = _property_parts(node)
        assert is_private is True
        assert _property_atom_text(name_atom) == "KLC_X"
        assert _property_atom_text(value_atom) == "private value text"
        at = _sexp_child(node, "at")
        assert at is not None
        assert _flag_count(node, "at") == 1
        # (property, private, name, value, at, ...): index 4, not 3.
        assert node.index(at) == 4
        assert (at[1], at[2]) == (170.0, 110.0)

    def test_relative_write_rejects_unit_without_anchor(self, tools, tmp_sch):
        text = Path(tmp_sch).read_text()
        needle = '(symbol (lib_id "Device:R_Small") (at 161.29 105.41 0) (unit 1)'
        assert needle in text
        Path(tmp_sch).write_text(
            text.replace(needle, '(symbol (lib_id "Device:R_Small") (unit 1)', 1)
        )
        before = Path(tmp_sch).read_bytes()

        result = self._set(
            tools,
            tmp_sch,
            [{"reference": "R1", "property_name": "Value", "relative_x": 1.0}],
        )
        assert result["success"] is False, result
        assert result["applied_count"] == 0
        assert "no (at ...) anchor" in result["results"][0]["error"]
        assert Path(tmp_sch).read_bytes() == before
        assert not os.path.exists(tmp_sch + ".bak")

    def test_repeated_identical_writes_are_idempotent_and_ordered(self, tools, tmp_sch):
        items = [
            {
                "reference": "R1",
                "property_name": "Value",
                "x": 170.25,
                "y": 110.5,
                "rotation_deg": 90,
                "justify": ["left"],
                "visible": False,
            }
        ]
        first = self._set(tools, tmp_sch, items)
        assert first["success"] is True, first
        after_first = Path(tmp_sch).read_bytes()

        second = self._set(tools, tmp_sch, items)
        assert second["success"] is True, second
        assert Path(tmp_sch).read_bytes() == after_first

        node = _disk_property_node(tmp_sch, "R1", "Value")
        assert _child_tags(node) == [
            "at",
            "hide",
            "show_name",
            "do_not_autoplace",
            "effects",
        ]
        assert _flag_count(node, "at") == 1
        assert _flag_count(node, "hide") == 1
        assert _flag_count(node, "do_not_autoplace") == 1
        effects = _sexp_child(node, "effects")
        assert effects is not None
        assert _flag_count(effects, "justify") == 1

    def test_existing_autoplace_marker_moves_before_effects(self, tools, tmp_sch):
        text = Path(tmp_sch).read_text()
        needle = '(property "Value" "10k" (at 101.778 100.0 90) (effects (font (size 1.27 1.27))))'
        assert needle in text
        with_marker = needle[:-1] + " (do_not_autoplace no))"
        Path(tmp_sch).write_text(text.replace(needle, with_marker, 1))

        result = self._set(
            tools, tmp_sch, [{"reference": "R2", "property_name": "Value", "x": 105.0}]
        )
        assert result["success"] is True, result

        node = _disk_property_node(tmp_sch, "R2", "Value")
        assert _child_tags(node) == ["at", "do_not_autoplace", "effects"]
        assert _flag_value(node, "do_not_autoplace") == "yes"

    def test_non_coordinate_writes_do_not_pin_the_field(self, tools, tmp_sch):
        # R2's Value starts without (do_not_autoplace ...).
        node = _disk_property_node(tmp_sch, "R2", "Value")
        assert _sexp_child(node, "do_not_autoplace") is None

        for item in (
            {"visible": False},
            {"justify": ["left"]},
        ):
            result = self._set(
                tools, tmp_sch, [{"reference": "R2", "property_name": "Value", **item}]
            )
            assert result["success"] is True, result
            node = _disk_property_node(tmp_sch, "R2", "Value")
            assert _sexp_child(node, "do_not_autoplace") is None

        moved = self._set(
            tools, tmp_sch, [{"reference": "R2", "property_name": "Value", "x": 105.0}]
        )
        assert moved["success"] is True, moved
        node = _disk_property_node(tmp_sch, "R2", "Value")
        assert _flag_value(node, "do_not_autoplace") == "yes"

    def test_justify_write_preserves_mirror_token(self, tools, tmp_sch):
        text = Path(tmp_sch).read_text()
        needle = (
            '(property "Value" "R_Small" (at 163.83 106.6799 0) (show_name no) '
            "(do_not_autoplace no) (effects (font (size 1.27 1.27)) (justify left)))"
        )
        assert needle in text
        Path(tmp_sch).write_text(
            text.replace(needle, needle.replace("(justify left)", "(justify left mirror)"), 1)
        )
        read = self._get_property(tools, tmp_sch, "R1", "Value")
        assert read["justify"] == ["left", "mirror"]

        # Replaying get_symbol_text output must round-trip unchanged.
        round_trip = self._set(
            tools,
            tmp_sch,
            [{"reference": "R1", "property_name": "Value", "justify": read["justify"]}],
        )
        assert round_trip["success"] is True, round_trip
        assert _raw_property_justify(_disk_symbol_nodes(tmp_sch, "R1")[0], "Value") == [
            "left",
            "mirror",
        ]

        # A write that only names alignment flags still keeps the mirror token.
        replaced = self._set(
            tools,
            tmp_sch,
            [{"reference": "R1", "property_name": "Value", "justify": ["right"]}],
        )
        assert replaced["success"] is True, replaced
        assert _raw_property_justify(_disk_symbol_nodes(tmp_sch, "R1")[0], "Value") == [
            "right",
            "mirror",
        ]

    def test_get_all_references_and_not_found(self, tools, tmp_sch):
        every = self._get(tools, tmp_sch, None)
        assert every["not_found"] == []
        assert {item["reference"] for item in every["items"]} == {
            "R1",
            "R2",
            "R3",
            "R4",
            "R5",
            "R6",
            "R7",
            "C1",
        }
        assert every["count"] == len(every["items"])

        partial = self._get(tools, tmp_sch, ["R1", "Z99", "Z99"])
        assert partial["not_found"] == ["Z99"]
        assert {item["reference"] for item in partial["items"]} == {"R1"}

    def test_get_multi_unit_returns_each_unit(self, tools, tmp_multi_sch):
        values = [
            item
            for item in self._get(tools, tmp_multi_sch, ["U1"])["items"]
            if item["property_name"] == "Value"
        ]
        assert [item["unit"] for item in values] == [1, 2]
        assert [(item["x"], item["y"]) for item in values] == [
            (163.83, 106.6799),
            (163.83, 106.6799),
        ]
        # Unit anchors are x=100 and x=120.
        assert [item["relative_x"] for item in values] == [63.83, 43.83]

    def test_set_symbol_property_rejects_geometry_keys(self, tools, tmp_sch):
        """Baseline: geometry lives in set_symbol_text, not set_symbol_property."""
        before = Path(tmp_sch).read_bytes()
        result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "R1", "property_name": "Value", "x": 1.0}],
            )
        )
        assert "error" in result
        assert "Unknown item fields" in result["error"]
        assert "x" in result["error"]
        assert Path(tmp_sch).read_bytes() == before
        assert not os.path.exists(tmp_sch + ".bak")


# ---------------------------------------------------------------------------
# TestListComponentProperties
# ---------------------------------------------------------------------------


class TestListComponentProperties:
    def test_returns_expected_properties(self, tools, tmp_sch):
        """list_symbol_properties should return Reference, Value, etc. for R1."""
        result = asyncio.run(
            tools["list_symbol_properties"](
                schematic_path=tmp_sch,
                references=["R1"],
            )
        )
        assert result.get("success") is True, result
        assert result["results"][0]["reference"] == "R1"
        names = [p["name"] for p in result["results"][0]["properties"]]
        assert "Reference" in names
        assert "Value" in names
        # Baseline contract: properties carry name/value only, no geometry.
        for prop in result["results"][0]["properties"]:
            assert set(prop) == {"name", "value"}

    def test_returns_correct_values(self, tools, tmp_sch):
        """The values returned should match what is in the fixture schematic."""
        result = asyncio.run(
            tools["list_symbol_properties"](
                schematic_path=tmp_sch,
                references=["R1"],
            )
        )
        assert result.get("success") is True, result
        by_name = {p["name"]: p["value"] for p in result["results"][0]["properties"]}
        assert by_name["Reference"] == "R1"
        assert by_name["Value"] == "R_Small"

    def test_reference_not_found_returns_error(self, tools, tmp_sch):
        """An unknown reference should return an error dict."""
        result = asyncio.run(
            tools["list_symbol_properties"](
                schematic_path=tmp_sch,
                references=["Z99"],
            )
        )
        assert result["failure_count"] == 1
        assert "error" in result["results"][0]

    def test_empty_reference_returns_error(self, tools, tmp_sch):
        """An empty reference string should be rejected."""
        result = asyncio.run(
            tools["list_symbol_properties"](
                schematic_path=tmp_sch,
                references=[""],
            )
        )
        assert "error" in result

    def test_invalid_extension_returns_error(self, tools):
        """A non-.kicad_sch path should be rejected immediately."""
        result = asyncio.run(
            tools["list_symbol_properties"](
                schematic_path="/tmp/bogus.txt",
                references=["R1"],
            )
        )
        assert "error" in result

    def test_file_not_found_returns_error(self, tools):
        """A path to a non-existent .kicad_sch file should return an error."""
        result = asyncio.run(
            tools["list_symbol_properties"](
                schematic_path="/tmp/does_not_exist.kicad_sch",
                references=["R1"],
            )
        )
        assert "error" in result

    def test_does_not_create_backup(self, tools, tmp_sch):
        """list_symbol_properties is read-only and must not write a backup."""
        asyncio.run(
            tools["list_symbol_properties"](
                schematic_path=tmp_sch,
                references=["R1"],
            )
        )
        assert not os.path.exists(tmp_sch + ".bak")

    def test_batch_multiple_references(self, tools, tmp_sch):
        """One call lists properties for several components."""
        result = asyncio.run(
            tools["list_symbol_properties"](
                schematic_path=tmp_sch,
                references=["R1", "R2"],
            )
        )
        assert result.get("success") is True, result
        assert result["count"] == 2
        assert result["results"][0]["reference"] == "R1"
        assert result["results"][1]["reference"] == "R2"
        assert "Value" in {p["name"] for p in result["results"][1]["properties"]}

    def test_duplicate_references_rejected(self, tools, tmp_sch):
        result = asyncio.run(
            tools["list_symbol_properties"](
                schematic_path=tmp_sch,
                references=["R1", "R1"],
            )
        )
        assert "error" in result
        assert "duplicate" in result["error"]

    def test_round_trip_with_set_property(self, tools, tmp_sch):
        """A property added via set_symbol_property should appear in the list."""
        add_result = asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[
                    {"reference": "R1", "property_name": "MPN", "property_value": "RC0402FR-0710KL"}
                ],
            )
        )
        assert add_result.get("success") is True, f"Setup failed: {add_result}"
        result = asyncio.run(
            tools["list_symbol_properties"](
                schematic_path=tmp_sch,
                references=["R1"],
            )
        )
        assert result.get("success") is True, result
        by_name = {p["name"]: p["value"] for p in result["results"][0]["properties"]}
        assert "MPN" in by_name, f"MPN not found in properties: {list(by_name)}"
        assert by_name["MPN"] == "RC0402FR-0710KL"

    def test_reports_symbol_flags(self, tools, tmp_sch):
        result = asyncio.run(
            tools["list_symbol_properties"](
                schematic_path=tmp_sch,
                references=["R1"],
            )
        )
        assert result.get("success") is True, result
        entry = result["results"][0]
        assert entry["attributes"] == {
            "exclude_from_sim": False,
            "in_bom": True,
            "on_board": True,
            "dnp": False,
        }
        # Flags are not (property ...) nodes and must not leak into properties.
        assert "dnp" not in {p["name"] for p in entry["properties"]}

    def test_missing_or_invalid_flag_is_null(self, tools, tmp_path):
        text = _MINIMAL_NO_FLAG_SCH_TEXT.replace("(in_bom yes)", "(in_bom yes) (dnp maybe)")
        path = tmp_path / "odd_flags.kicad_sch"
        path.write_text(text, encoding="utf-8")
        result = asyncio.run(
            tools["list_symbol_properties"](
                schematic_path=str(path),
                references=["R1"],
            )
        )
        assert result.get("success") is True, result
        assert result["results"][0]["attributes"] == {
            "exclude_from_sim": False,
            "in_bom": True,
            "on_board": None,
            "dnp": None,
        }


# ---------------------------------------------------------------------------
# TestDeleteComponentProperty
# ---------------------------------------------------------------------------


class TestDeleteComponentProperty:
    def _add_custom_property(self, tools, tmp_sch, name="MPN", value="RC0402FR-0710KL"):
        """Helper: add a custom property to R1 and return the result."""
        return asyncio.run(
            tools["set_symbol_property"](
                schematic_path=tmp_sch,
                items=[{"reference": "R1", "property_name": name, "property_value": value}],
            )
        )

    def test_delete_custom_property_succeeds(self, tools, tmp_sch):
        """Deleting a custom property should return success."""
        add_result = self._add_custom_property(tools, tmp_sch)
        assert add_result.get("success") is True, f"Setup failed: {add_result}"
        result = asyncio.run(
            tools["delete_symbol_property"](
                schematic_path=tmp_sch,
                reference="R1",
                property_name="MPN",
            )
        )
        assert result.get("success") is True, result
        assert result["units_updated"] == 1

    def test_deleted_property_absent_on_reload(self, tools, tmp_sch):
        """After deletion the property should not appear when reloading the file."""
        add_result = self._add_custom_property(tools, tmp_sch)
        assert add_result.get("success") is True, f"Setup failed: {add_result}"
        asyncio.run(
            tools["delete_symbol_property"](
                schematic_path=tmp_sch,
                reference="R1",
                property_name="MPN",
            )
        )
        sch = skip.Schematic(tmp_sch)
        for sym in sch.symbol:
            try:
                if sym.property.Reference.value != "R1":
                    continue
            except AttributeError:
                continue
            names = []
            try:
                for prop in sym.property:
                    with contextlib.suppress(AttributeError, IndexError):
                        names.append(prop.children[0])
            except AttributeError:
                pass
            assert "MPN" not in names, f"MPN still present after deletion: {names}"
            return
        pytest.fail("R1 not found in reloaded schematic")

    def test_creates_backup(self, tools, tmp_sch):
        """A .bak file should appear next to the schematic after deletion."""
        add_result = self._add_custom_property(tools, tmp_sch)
        assert add_result.get("success") is True, f"Setup failed: {add_result}"
        asyncio.run(
            tools["delete_symbol_property"](
                schematic_path=tmp_sch,
                reference="R1",
                property_name="MPN",
            )
        )
        assert os.path.exists(tmp_sch + ".bak")

    def test_delete_reference_is_rejected(self, tools, tmp_sch):
        """Attempting to delete the Reference property should return an error."""
        result = asyncio.run(
            tools["delete_symbol_property"](
                schematic_path=tmp_sch,
                reference="R1",
                property_name="Reference",
            )
        )
        assert "error" in result
        # File must be unchanged — R1 reference must still exist.
        sch = skip.Schematic(tmp_sch)
        refs = [
            sym.property.Reference.value
            for sym in sch.symbol
            if hasattr(sym, "property") and hasattr(sym.property, "Reference")
        ]
        assert "R1" in refs

    def test_delete_value_is_rejected(self, tools, tmp_sch):
        """Attempting to delete the Value property should return an error."""
        result = asyncio.run(
            tools["delete_symbol_property"](
                schematic_path=tmp_sch,
                reference="R1",
                property_name="Value",
            )
        )
        assert "error" in result
        # File must be unchanged — Value must still exist on R1.
        sch = skip.Schematic(tmp_sch)
        for sym in sch.symbol:
            try:
                if sym.property.Reference.value == "R1":
                    assert sym.property.Value.value == "R_Small"
                    return
            except AttributeError:
                continue
        pytest.fail("R1 not found after rejected delete")

    def test_property_not_found_returns_error(self, tools, tmp_sch):
        """Deleting a property that does not exist should return an error."""
        result = asyncio.run(
            tools["delete_symbol_property"](
                schematic_path=tmp_sch,
                reference="R1",
                property_name="NonExistentProp",
            )
        )
        assert "error" in result

    def test_reference_not_found_returns_error(self, tools, tmp_sch):
        """An unknown reference should return an error dict."""
        result = asyncio.run(
            tools["delete_symbol_property"](
                schematic_path=tmp_sch,
                reference="Z99",
                property_name="MPN",
            )
        )
        assert "error" in result

    def test_empty_reference_returns_error(self, tools, tmp_sch):
        """An empty reference string should be rejected."""
        result = asyncio.run(
            tools["delete_symbol_property"](
                schematic_path=tmp_sch,
                reference="",
                property_name="MPN",
            )
        )
        assert "error" in result

    def test_empty_property_name_returns_error(self, tools, tmp_sch):
        """An empty property_name should be rejected."""
        result = asyncio.run(
            tools["delete_symbol_property"](
                schematic_path=tmp_sch,
                reference="R1",
                property_name="",
            )
        )
        assert "error" in result

    def test_file_not_found_returns_error(self, tools):
        """A path to a non-existent .kicad_sch file should return an error."""
        result = asyncio.run(
            tools["delete_symbol_property"](
                schematic_path="/tmp/does_not_exist.kicad_sch",
                reference="R1",
                property_name="MPN",
            )
        )
        assert "error" in result

    def test_invalid_extension_returns_error(self, tools):
        """A non-.kicad_sch path should be rejected immediately."""
        result = asyncio.run(
            tools["delete_symbol_property"](
                schematic_path="/tmp/bogus.txt",
                reference="R1",
                property_name="MPN",
            )
        )
        assert "error" in result


# ---------------------------------------------------------------------------
# TestMoveComponent
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Tests for cross-file _next_reference
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Helper: generate a symbol s-expression that skip can parse
# ---------------------------------------------------------------------------


def _make_skip_symbol(ref: str, x: float, y: float, uid: str) -> str:
    """Return a minimal symbol s-expression with pins that ``skip.Schematic`` accepts."""
    return (
        f'  (symbol (lib_id "Device:R") (at {x} {y} 180) (unit 1) (body_style 1)\n'
        f"    (exclude_from_sim no) (in_bom yes) (on_board yes)"
        f" (in_pos_files yes) (dnp no) (fields_autoplaced yes)\n"
        f'    (uuid "{uid}")\n'
        f'    (property "Reference" "{ref}" (at {x + 3} {y - 1} 0)'
        f" (show_name no) (do_not_autoplace no)"
        f" (effects (font (size 1.27 1.27))))\n"
        f'    (property "Value" "10k" (at {x + 3} {y + 1} 0)'
        f" (show_name no) (do_not_autoplace no)"
        f" (effects (font (size 1.27 1.27))))\n"
        f'    (property "Footprint" "" (at {x} {y - 3} 0)'
        f" (show_name no) (do_not_autoplace no) (hide yes)"
        f" (effects (font (size 1.27 1.27))))\n"
        f'    (property "Datasheet" "~" (at {x} {y} 0)'
        f" (show_name no) (do_not_autoplace no) (hide yes)"
        f" (effects (font (size 1.27 1.27))))\n"
        f'    (pin "1" (number "1") (name "~"))\n'
        f'    (pin "2" (number "2") (name "~"))\n'
        f'    (instances (project "test"'
        f' (path "/fake" (reference "{ref}") (unit 1))))\n'
        f"  )\n"
    )


class TestNextReferenceCrossFile:
    """Tests for _next_reference with project-wide scanning."""

    @pytest.fixture()
    def project_dir(self, tmp_path):
        """Create a minimal KiCad project with two schematic files that skip can parse."""
        proj = tmp_path / "test_proj"
        proj.mkdir()
        (proj / "test_proj.kicad_pro").write_text("{}")

        sym1 = _make_skip_symbol("R1", 0, 0, "aaaaaaaa-aaaa-aaaa-aaaa-000000000001")
        sym2 = _make_skip_symbol("R3", 10, 0, "aaaaaaaa-aaaa-aaaa-aaaa-000000000002")
        parent_sch = proj / "test_proj.kicad_sch"
        parent_sch.write_text(
            '(kicad_sch (version 20240108) (generator "eeschema")\n'
            + sym1
            + sym2
            + "  (sheet (at 10 10) (size 20 10)\n"
            + '    (uuid "11111111-1111-1111-1111-111111111111")\n'
            + '    (property "Sheet name" "Sub" (at 20 10 0)'
            + " (effects (font (size 1.27 1.27))))\n"
            + '    (property "Sheet file" "sub/sub.kicad_sch" (at 20 10 0)'
            + " (effects (font (size 1.27 1.27))))\n"
            + "  )\n"
            + '  (sheet_instances (path "/" (page "1")))\n'
            + ")\n"
        )

        sym3 = _make_skip_symbol("R2", 0, 0, "aaaaaaaa-aaaa-aaaa-aaaa-000000000003")
        sub_dir = proj / "sub"
        sub_dir.mkdir()
        sub_sch = sub_dir / "sub.kicad_sch"
        sub_sch.write_text(
            '(kicad_sch (version 20240108) (generator "eeschema")\n'
            + sym3
            + '  (sheet_instances (path "/" (page "1")))\n'
            + ")\n"
        )
        return proj, parent_sch, sub_sch

    def test_find_project_dir_found(self):
        """_find_project_dir returns the dir containing .kicad_pro."""
        import tempfile

        from kcaa.tools.symbol_edit_tools import _find_project_dir

        with tempfile.TemporaryDirectory() as td:
            proj_dir = Path(td) / "proj"
            proj_dir.mkdir()
            (proj_dir / "proj.kicad_pro").write_text("{}")
            sch = proj_dir / "proj.kicad_sch"
            sch.write_text("(kicad_sch)\n")
            result = _find_project_dir(str(sch))
            assert result == proj_dir

    def test_find_project_dir_not_found(self, tmp_path, isolated_project_search):
        """_find_project_dir returns None when no .kicad_pro exists."""
        from kcaa.tools.symbol_edit_tools import _find_project_dir

        sch = tmp_path / "orphan.kicad_sch"
        sch.write_text("(kicad_sch)\n")
        result = _find_project_dir(str(sch))
        assert result is None

    def test_locators_resolve_nested_sheet_to_project_root(self, tmp_path):
        """Nested sheet with a different stem maps to the owning project."""
        from kcaa.tools.symbol_edit_tools import _find_project_dir, _find_root_schematic
        from kcaa.utils.project_resolution import project_name

        pro = tmp_path / "aria.kicad_pro"
        pro.write_text("{}")
        root_sch = tmp_path / "aria.kicad_sch"
        root_sch.write_text("(kicad_sch)\n")
        hardware = tmp_path / "hardware"
        hardware.mkdir()
        nested = hardware / "main_bus.kicad_sch"
        nested.write_text("(kicad_sch)\n")

        assert _find_project_dir(str(nested)) == tmp_path
        assert project_name(str(nested)) == "aria"
        assert _find_root_schematic(str(nested)) == str(root_sch)

    def test_collect_project_references(self, project_dir):
        """_collect_hierarchy_references gathers refs from the sheet hierarchy."""
        from kcaa.tools.symbol_edit_tools import _collect_hierarchy_references

        proj, parent_sch, sub_sch = project_dir
        refs = _collect_hierarchy_references(str(parent_sch))
        assert len(refs) == 2  # two .kicad_sch files
        parent_refs = refs[str(parent_sch.resolve())]
        sub_refs = refs[str(sub_sch.resolve())]
        assert set(parent_refs.keys()) == {"R1", "R3"}
        assert set(sub_refs.keys()) == {"R2"}
        # UUIDs should be present.
        assert all(len(v) == 36 for v in parent_refs.values())
        assert all(len(v) == 36 for v in sub_refs.values())

    def test_next_reference_skips_own_file_but_scans_others(self, project_dir):
        """_next_reference should see R1, R3 from parent + R2 from sub,
        giving R4 (not R2 which only exists in sub-sheet)."""
        from kcaa.tools.symbol_edit_tools import _next_reference

        proj, parent_sch, sub_sch = project_dir

        # Create a mock sch that has no symbols of its own, so the
        # cross-file scan is the sole source of reference data.
        class _FakeSym:
            class _Prop:
                Reference = type("Ref", (), {"value": "R0"})()

            property = _Prop()

        class _FakeSch:
            symbol = [_FakeSym()]

        fake_sch = _FakeSch()

        # From the project, parent has R1,R3 and sub has R2; max is 3 → R4.
        ref = _next_reference(fake_sch, "R", schematic_path=str(sub_sch))
        assert ref == "R4"

    def test_next_reference_no_project_uses_current_sch_only(self, tmp_sch):
        """When there's no project, _next_reference falls back to current file only."""
        from kcaa.tools.symbol_edit_tools import _next_reference
        from kcaa.utils.skip_compat import safe_schematic

        sch = safe_schematic(tmp_sch)
        # Only scan the current schematic (no schematic_path); the fixture has
        # R1 through R7, so max is 7 and next should be 8.
        ref_no_path = _next_reference(sch, "R")
        assert ref_no_path == "R8"
        # With schematic_path but no project found, should return the same.
        ref_with_path = _next_reference(sch, "R", schematic_path=tmp_sch)
        assert ref_with_path == "R8"


# ---------------------------------------------------------------------------
# Tests for rename_symbol
# ---------------------------------------------------------------------------


class TestRenameSymbol:
    """Tests for the rename_symbol tool."""

    def test_successful_rename(self, tools, tmp_sch):
        """Renaming R1 to R10 should update the reference."""
        result = asyncio.run(
            tools["rename_symbol"](
                schematic_path=tmp_sch,
                symbol_uuid="a27313ed-36db-4154-9e69-a66c07529185",
                target_reference="R10",
            )
        )
        assert result.get("success") is True, result
        assert result["current_reference"] == "R1"
        assert result["target_reference"] == "R10"
        assert result["units_updated"] >= 1

        from kcaa.tools.symbol_edit_tools import _read_instance_reference

        # Verify the file was actually changed, including instances reference.
        sch = skip.Schematic(tmp_sch)
        found_new = False
        found_old = False
        instances_updated = False
        for sym in sch.symbol:
            try:
                ref = sym.property.Reference.value
                if ref == "R10":
                    found_new = True
                    # Verify instances path reference matches.
                    iref = _read_instance_reference(sym)
                    if iref == "R10":
                        instances_updated = True
                if ref == "R1":
                    found_old = True
            except AttributeError:
                continue
        assert found_new, "R10 should exist after rename"
        assert not found_old, "R1 should not exist after rename"
        assert instances_updated, "instances reference should also be R10"

    def test_current_reference_not_found(self, tools, tmp_sch):
        """Renaming a non-existent UUID should return an error."""
        result = asyncio.run(
            tools["rename_symbol"](
                schematic_path=tmp_sch,
                symbol_uuid="00000000-0000-0000-0000-000000000000",
                target_reference="R10",
            )
        )
        assert "error" in result

    def test_target_reference_already_exists(self, tools, tmp_sch):
        """Renaming to an existing reference should return an error."""
        # R5 already exists in tmp_sch.
        result = asyncio.run(
            tools["rename_symbol"](
                schematic_path=tmp_sch,
                symbol_uuid="a27313ed-36db-4154-9e69-a66c07529185",
                target_reference="R5",
            )
        )
        assert "error" in result
        assert "already exists" in result["error"]

    def test_same_current_and_target(self, tools, tmp_sch):
        """Renaming R1 to R1 should return an error."""
        result = asyncio.run(
            tools["rename_symbol"](
                schematic_path=tmp_sch,
                symbol_uuid="a27313ed-36db-4154-9e69-a66c07529185",
                target_reference="R1",
            )
        )
        assert "error" in result

    def test_empty_current_reference(self, tools, tmp_sch):
        """Empty symbol_uuid should return an error."""
        result = asyncio.run(
            tools["rename_symbol"](
                schematic_path=tmp_sch,
                symbol_uuid="",
                target_reference="R10",
            )
        )
        assert "error" in result

    def test_auto_assign_next_reference(self, tools, tmp_sch):
        """When target_reference is omitted, auto-assign the next free reference."""
        result = asyncio.run(
            tools["rename_symbol"](
                schematic_path=tmp_sch,
                symbol_uuid="a27313ed-36db-4154-9e69-a66c07529185",
                # target_reference omitted — auto-assign
            )
        )
        assert result.get("success") is True, result
        assert result["auto_assigned"] is True
        # tmp_sch has R1..R7, so next should be R8.
        assert result["target_reference"] == "R8"

        # Verify R1 is gone and R8 is present, including instances.
        from kcaa.tools.symbol_edit_tools import _read_instance_reference

        sch = skip.Schematic(tmp_sch)
        refs = set()
        instances_ok = False
        for sym in sch.symbol:
            try:
                ref = sym.property.Reference.value
                refs.add(ref)
                if ref == "R8":
                    if _read_instance_reference(sym) == "R8":
                        instances_ok = True
            except AttributeError:
                continue
        assert "R1" not in refs
        assert "R8" in refs
        assert instances_ok, "instances reference should also be R8"

    def test_explicit_target_reference_not_auto_assigned(self, tools, tmp_sch):
        """When target_reference is provided, auto_assigned should be False."""
        result = asyncio.run(
            tools["rename_symbol"](
                schematic_path=tmp_sch,
                symbol_uuid="a27313ed-36db-4154-9e69-a66c07529185",
                target_reference="R10",
            )
        )
        assert result.get("success") is True, result
        assert result["auto_assigned"] is False
        assert result["target_reference"] == "R10"

    def test_file_not_found(self, tools):
        """Non-existent file should return an error."""
        result = asyncio.run(
            tools["rename_symbol"](
                schematic_path="/nonexistent/schematic.kicad_sch",
                symbol_uuid="a27313ed-36db-4154-9e69-a66c07529185",
                target_reference="R10",
            )
        )
        assert "error" in result


# ---------------------------------------------------------------------------
# Tests for check_reference_conflicts
# ---------------------------------------------------------------------------


class TestCheckReferenceConflicts:
    """Tests for the check_reference_conflicts tool."""

    @pytest.fixture()
    def clean_project(self, tmp_path):
        """Create a project with unique references across sheets."""
        proj = tmp_path / "clean_proj"
        proj.mkdir()
        (proj / "clean_proj.kicad_pro").write_text("{}")
        parent = proj / "clean_proj.kicad_sch"
        sym1 = _make_skip_symbol("R1", 0, 0, "bbbbbbbb-bbbb-bbbb-bbbb-000000000001")
        parent.write_text(
            '(kicad_sch (version 20240108) (generator "eeschema")\n'
            + sym1
            + "  (sheet (at 10 10) (size 20 10)\n"
            + '    (uuid "22222222-2222-2222-2222-222222222222")\n'
            + '    (property "Sheet name" "Power" (at 20 10 0)'
            + " (effects (font (size 1.27 1.27))))\n"
            + '    (property "Sheet file" "power.kicad_sch" (at 20 10 0)'
            + " (effects (font (size 1.27 1.27))))\n"
            + "  )\n"
            + '  (sheet_instances (path "/" (page "1")))\n'
            + ")\n"
        )
        sub = proj / "power.kicad_sch"
        sym2 = _make_skip_symbol("R2", 0, 0, "bbbbbbbb-bbbb-bbbb-bbbb-000000000002")
        sub.write_text(
            '(kicad_sch (version 20240108) (generator "eeschema")\n'
            + sym2
            + '  (sheet_instances (path "/" (page "1")))\n'
            + ")\n"
        )
        return proj, parent, sub

    @pytest.fixture()
    def conflict_project(self, tmp_path):
        """Create a project with conflicting references across sheets."""
        proj = tmp_path / "conflict_proj"
        proj.mkdir()
        (proj / "conflict_proj.kicad_pro").write_text("{}")
        # Parent has R1 and C1.
        parent = proj / "conflict_proj.kicad_sch"
        sym1 = _make_skip_symbol("R1", 0, 0, "cccccccc-cccc-cccc-cccc-000000000001")
        sym2 = _make_skip_symbol("C1", 10, 0, "cccccccc-cccc-cccc-cccc-000000000002")
        parent.write_text(
            '(kicad_sch (version 20240108) (generator "eeschema")\n'
            + sym1
            + sym2
            + "  (sheet (at 10 10) (size 20 10)\n"
            + '    (uuid "33333333-3333-3333-3333-333333333333")\n'
            + '    (property "Sheet name" "Power" (at 20 10 0)'
            + " (effects (font (size 1.27 1.27))))\n"
            + '    (property "Sheet file" "power.kicad_sch" (at 20 10 0)'
            + " (effects (font (size 1.27 1.27))))\n"
            + "  )\n"
            + '  (sheet_instances (path "/" (page "1")))\n'
            + ")\n"
        )
        # Sub-sheet has R1 (conflict!) and C2.
        sub = proj / "power.kicad_sch"
        sym3 = _make_skip_symbol("R1", 0, 0, "cccccccc-cccc-cccc-cccc-000000000003")
        sym4 = _make_skip_symbol("C2", 10, 0, "cccccccc-cccc-cccc-cccc-000000000004")
        sub.write_text(
            '(kicad_sch (version 20240108) (generator "eeschema")\n'
            + sym3
            + sym4
            + '  (sheet_instances (path "/" (page "1")))\n'
            + ")\n"
        )
        return proj, parent, sub

    def test_detects_conflict(self, tools, conflict_project):
        """Should detect R1 appearing in both parent and sub-sheet."""
        proj, parent, sub = conflict_project
        result = asyncio.run(
            tools["check_reference_conflicts"](
                schematic_path=str(parent),
            )
        )
        assert result.get("success") is True, result
        assert result["schematics_scanned"] == 2
        conflicts = result["conflicts"]
        assert len(conflicts) == 1
        assert conflicts[0]["reference"] == "R1"
        assert len(conflicts[0]["instances"]) == 2
        sheets = [inst["sheet"] for inst in conflicts[0]["instances"]]
        assert str(parent) in sheets
        assert str(sub) in sheets
        # Verify UUIDs are included.
        for inst in conflicts[0]["instances"]:
            assert len(inst["uuid"]) == 36

    def test_no_conflicts(self, tools, clean_project):
        """A clean project should have zero conflicts."""
        proj, parent_sch, sub_sch = clean_project
        result = asyncio.run(
            tools["check_reference_conflicts"](
                schematic_path=str(parent_sch),
            )
        )
        assert result.get("success") is True, result
        assert result["schematics_scanned"] == 2
        assert result["conflicts"] == []

    def test_no_project_found(self, tools, tmp_sch, monkeypatch):
        """When no .kicad_pro is found, return empty with a message."""
        monkeypatch.setattr("kcaa.tools.symbol_edit_tools.find_project_file", lambda path: None)
        result = asyncio.run(
            tools["check_reference_conflicts"](
                schematic_path=tmp_sch,
            )
        )
        assert result.get("success") is True, result
        assert result["root_schematic"] is None
        assert result["schematics_scanned"] == 0
        assert result["conflicts"] == []

    def test_invalid_file_extension(self, tools):
        """Non-.kicad_sch paths should return an error."""
        result = asyncio.run(
            tools["check_reference_conflicts"](
                schematic_path="/tmp/test.kicad_pcb",
            )
        )
        assert "error" in result


class TestAddSymbolOrphanProjectFallback:
    def test_orphan_schematic_uses_filename_stem_for_instances(
        self, tools, tmp_path, isolated_project_search
    ):
        schematic = tmp_path / "orphan.kicad_sch"
        shutil.copy(SCHEMATIC_PATH, schematic)
        before = schematic.read_text().count('(project "project"')
        mgr = _make_mock_manager()

        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            result = asyncio.run(
                tools["add_symbol_to_schematic"](
                    schematic_path=str(schematic),
                    library_name=_LIB_NAME,
                    symbol_name=_SYM_NAME,
                    x=50.0,
                    y=50.0,
                )
            )

        assert result.get("success") is True, result
        text = schematic.read_text()
        assert '(project "orphan"' in text
        assert text.count('(project "project"') == before
