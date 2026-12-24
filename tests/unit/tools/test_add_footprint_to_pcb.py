"""Tests for the pure-batch ``add_footprints_to_pcb`` / ``remove_footprints_from_pcb`` MCP tools.

Covers: placing library footprints onto a board copy with correct
``(at ...)`` / reference / nets-netting, the §4 local→world rotation
transform, per-item required ``nets`` (missing pad -> hard error, ``""`` ->
unconnected), name-only pad net references with no top-level net table, every
validation error branch (duplicate reference,
unknown footprint, unknown library prefix, missing board, unsafe name),
batch placement with partial failure, backup creation, and the outline
placement warning.  Also covers batch removal with partial not-found,
repeated references and the no-write guarantees.  No single-footprint call
form exists anywhere in these tests.
"""

import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import sys

import pytest
import sexpdata

from kcaa.utils.kicad_cli import find_kicad_cli
from kcaa.utils.pcb_footprint_utils import (
    get_fp_property,
    iter_footprint_nodes,
)
from kcaa.utils.pcb_sexp_utils import load_pcb

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "integration", "fixtures")
BOARD_FIXTURE = os.path.join(FIXTURE_DIR, "test_routing_board.kicad_pcb")
OUTLINE_BOARD_FIXTURE = os.path.join(
    os.path.dirname(__file__), "fixtures", "test_board_with_outline.kicad_pcb"
)

# Minimal but real KiCad 10 footprint library file: 2 SMD pads at local
# (-0.5, 0) / (0.5, 0), courtyard, silkscreen text, 3D model.
FOOTPRINT_MOD = """(footprint "R_0402_1005Metric"
\t(layer "F.Cu")
\t(attr smd)
\t(fp_text reference "R" (at 0 -1.5) (layer "F.SilkS") hide)
\t(fp_text value "R_0402_1005Metric" (at 0 1.5) (layer "F.Fab"))
\t(fp_line (start -1.05 -0.6) (end 1.05 -0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start 1.05 -0.6) (end 1.05 0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start 1.05 0.6) (end -1.05 0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start -1.05 0.6) (end -1.05 -0.6) (layer "F.CrtYd") (width 0.05))
\t(pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(model "${KICAD8_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0402_1005Metric.wrl")
)
"""

FP_TABLE = """(fp_lib_table
\t(lib (name "TestLib") (type "KiCad") (uri "${KIPRJMOD}/TestLib.pretty") (options "") (descr ""))
)
"""

# The test footprint has exactly 2 pads; helper for the common "both
# unconnected" case.
UNCONNECTED = {"1": "", "2": ""}

# Legacy KiCad ≤5 footprint file (module head, old fp_arc start/end/angle,
# fp_text reference/value, unquoted atoms) with tricky text values.
LEGACY_FOOTPRINT_MOD = (
    '(module "LEGACY_CONN"\n'
    "  (layer F.Cu)\n"
    "  (tedit 5A0F0A2B)\n"
    "  (at 0 0)\n"
    '  (descr "legacy \\"quoted\\" \\\\ path (mid 1 2) (net 3) (footprint \\"fake\\") ü 中文")\n'
    '  (tags "local (gr_line (start 0 0) (end 1 1))")\n'
    "  (attr through_hole)\n"
    "  (fp_text reference REF** (at 0 -3) (layer F.SilkS) hide)\n"
    '  (fp_text value "LOVE (mid 1 2) \\"q\\" \\\\ end" (at 0 3) (layer F.Fab))\n'
    "  (fp_arc (start 0 0) (end 1 0) (angle 90) (layer F.SilkS) (width 0.12))\n"
    "  (fp_arc (start 5 5) (end 6 5) (angle -90) (layer F.Fab) (width 0.12))\n"
    "  (fp_line (start -1 -1) (end 1 -1) (layer F.SilkS) (width 0.12))\n"
    "  (pad 1 thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers *.Cu *.Mask))\n"
    "  (pad 2 thru_hole circle (at 2.54 0) (size 1 1) (drill 0.5) (layers *.Cu *.Mask))\n"
    ")\n"
)

_LEGACY_VALUE = 'LOVE (mid 1 2) "q" \\ end'
_LEGACY_DESCR = 'legacy "quoted" \\ path (mid 1 2) (net 3) (footprint "fake") ü 中文'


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
    register_pcb_library_tools(mock)
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


def _local_to_world(fp_x: float, fp_y: float, rot_deg: float, lx: float, ly: float):
    """§4 local→world transform (board mm, +Y down, CCW-positive rotation)."""
    theta = math.radians(rot_deg)
    return (
        fp_x + lx * math.cos(theta) + ly * math.sin(theta),
        fp_y - lx * math.sin(theta) + ly * math.cos(theta),
    )


def _sym(value) -> str:
    return str(value)


def _fp_node(board_path: str, reference: str) -> list:
    data = load_pcb(board_path)
    for node in iter_footprint_nodes(data):
        if get_fp_property(node, "Reference") == reference:
            return node
    raise KeyError(f"footprint {reference!r} not on board")


def _pads(fp_node: list) -> list[list]:
    return [sub for sub in fp_node if isinstance(sub, list) and _sym(sub[0]) == "pad"]


def _pad_at(pad: list) -> tuple[float, float, float]:
    for sub in pad:
        if isinstance(sub, list) and _sym(sub[0]) == "at":
            rot = float(sub[3]) if len(sub) > 3 else 0.0
            return float(sub[1]), float(sub[2]), rot
    raise KeyError("pad has no (at ...)")


def _pad_net(pad: list) -> str | None:
    for sub in pad:
        if isinstance(sub, list) and _sym(sub[0]) == "net":
            return _sym(sub[1]) if len(sub) > 1 and isinstance(sub[1], str) else None
    return None


def _net_names(board_path: str) -> list[str]:
    """Return the name of every top-level net declaration, in file order."""
    data = load_pcb(board_path)
    names = []
    for item in data:
        if not (isinstance(item, list) and len(item) >= 2 and _sym(item[0]) == "net"):
            continue
        for value in reversed(item[1:]):
            if isinstance(value, str):
                names.append(_sym(value))
                break
    return names


def _assert_name_only_net_refs(board_path: str) -> None:
    """Fail if the written board contains a numbered ``(net <id> ...)``."""
    text = open(board_path, encoding="utf-8").read()
    assert re.search(r"\(net \d", text) is None, "wrote a numeric net reference"


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


@pytest.fixture
def lib_dir(tmp_path):
    d = tmp_path / "TestLib.pretty"
    d.mkdir()
    (d / "R_0402_1005Metric.kicad_mod").write_text(FOOTPRINT_MOD)
    return d


@pytest.fixture
def board_copy(tmp_path):
    dest = tmp_path / "board.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, dest)
    return str(dest)


@pytest.fixture
def board_with_table(tmp_path, lib_dir):
    dest = tmp_path / "board.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, dest)
    (tmp_path / "fp-lib-table").write_text(FP_TABLE)
    return str(dest)


@pytest.fixture
def outline_board_copy(tmp_path):
    dest = tmp_path / "outline.kicad_pcb"
    shutil.copy(OUTLINE_BOARD_FIXTURE, dest)
    return str(dest)


@pytest.fixture
def outline_board_with_table(tmp_path, lib_dir):
    dest = tmp_path / "outline.kicad_pcb"
    shutil.copy(OUTLINE_BOARD_FIXTURE, dest)
    (tmp_path / "fp-lib-table").write_text(FP_TABLE)
    return str(dest)


def _board_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def _add(tools, pcb_path, footprints):
    """Call add_footprints_to_pcb (pure batch) and return the batch dict."""
    return _run(tools["add_footprints_to_pcb"](pcb_path=pcb_path, footprints=footprints))


def _add_one(tools, pcb_path, footprint, reference, x, y, nets=UNCONNECTED, rotation=0.0):
    """One-item batch; returns the batch dict (results[0] is that item)."""
    return _add(
        tools,
        pcb_path,
        [
            {
                "footprint": footprint,
                "reference": reference,
                "x": x,
                "y": y,
                "rotation": rotation,
                "nets": nets,
            }
        ],
    )


def _remove(tools, pcb_path, *references):
    """Call remove_footprints_from_pcb (pure batch) and return the dict."""
    return _run(tools["remove_footprints_from_pcb"](pcb_path=pcb_path, references=list(references)))


class TestPlacement:
    def test_places_bare_name_from_project_table(self, tools, board_with_table):
        res = _add_one(tools, board_with_table, "R_0402_1005Metric", "R9", 20.0, 25.0)
        assert "error" not in res, res
        assert res["success"] is True
        result = res["results"][0]["result"]
        assert result["reference"] == "R9"
        assert result["placed_at"] == [20.0, 25.0]
        assert result["rotation"] == 0.0
        assert result["pad_count"] == 2
        assert result["pads_net"] == [{"pad": "1", "net": ""}, {"pad": "2", "net": ""}]
        assert os.path.isfile(result["backup_path"])

        node = _fp_node(board_with_table, "R9")
        assert node[1] == "R_0402_1005Metric"  # bare name -> board-created header
        at_node = [sub for sub in node if _sym(sub[0]) == "at"][0]
        assert (float(at_node[1]), float(at_node[2])) == (20.0, 25.0)
        for pad in _pads(node):
            assert _pad_net(pad) == ""
        # Other footprints untouched, board still parses as a board.
        assert get_fp_property(_fp_node(board_with_table, "R1"), "Reference") == "R1"

    def test_places_lib_colon_name(self, tools, board_with_table):
        res = _add_one(tools, board_with_table, "TestLib:R_0402_1005Metric", "R7", 10.0, 10.0)
        assert "error" not in res, res
        assert res["success"] is True
        node = _fp_node(board_with_table, "R7")
        assert node[1] == "TestLib:R_0402_1005Metric"
        assert res["results"][0]["result"]["pad_count"] == 2

    def test_places_legacy_module_footprint_as_kicad10_footprint(
        self, tools, board_with_table, lib_dir, tmp_path
    ):
        (lib_dir / "LEGACY_CONN.kicad_mod").write_text(LEGACY_FOOTPRINT_MOD, encoding="utf-8")

        res = _add_one(
            tools,
            board_with_table,
            "LEGACY_CONN",
            "J2",
            0.0,
            20.0,
            nets={"1": "/J2_1", "2": "/J2_2"},
        )
        assert res["success"] is True, res

        raw = open(board_with_table, encoding="utf-8").read()
        assert '(module "' not in raw
        assert '\n(footprint "LEGACY_CONN"' in raw

        node = _fp_node(board_with_table, "J2")
        assert str(node[0]) == "footprint"
        assert node[1] == "LEGACY_CONN"
        assert get_fp_property(node, "Reference") == "J2"
        assert get_fp_property(node, "Value") == _LEGACY_VALUE
        descr = next(sub for sub in node if isinstance(sub, list) and str(sub[0]) == "descr")
        assert descr[1] == _LEGACY_DESCR

        arcs = [sub for sub in node if isinstance(sub, list) and str(sub[0]) == "fp_arc"]
        assert len(arcs) == 2
        for arc in arcs:
            heads = {str(sub[0]) for sub in arc if isinstance(sub, list) and sub}
            assert {"start", "mid", "end"} <= heads
            assert "angle" not in heads

        pads = _pads(node)
        assert [_pad_net(pad) for pad in pads] == ["/J2_1", "/J2_2"]

        cli = find_kicad_cli()
        if cli:
            proc = subprocess.run(
                [
                    cli,
                    "pcb",
                    "drc",
                    "--output",
                    str(tmp_path / "legacy-drc.rpt"),
                    board_with_table,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            combined = proc.stdout + proc.stderr
            assert "Failed to load board" not in combined, combined
            assert proc.returncode != 3, combined

    def test_new_footprint_header_order_layer_uuid_at_before_pads(self, tools, board_with_table):
        # A newly placed footprint must be written in KiCad's own header
        # order: (layer ...) (uuid ...) (at ...), with geometry/pads after.
        # The library .kicad_mod has no uuid, so the board node adds one.
        res = _add_one(tools, board_with_table, "R_0402_1005Metric", "R9", 20.0, 25.0)
        assert "error" not in res, res
        assert res["success"] is True

        node = _fp_node(board_with_table, "R9")
        keys = [_sym(sub[0]) for sub in node if isinstance(sub, list)]
        assert keys[:3] == ["layer", "uuid", "at"]
        assert keys.index("at") < keys.index("pad")

    def test_rotation_pad_world_transform(self, tools, board_with_table):
        # Footprint at (50, 40), rot 45°.  Pad local coords (-0.5, 0) /
        # (0.5, 0) must map through the §4 matrix to the expected world
        # positions; the stored pad (at ...) keeps LOCAL coordinates with the
        # absolute rotation field = footprint rotation (KiCad convention).
        res = _add_one(
            tools,
            board_with_table,
            "R_0402_1005Metric",
            "R9",
            50.0,
            40.0,
            nets={"1": "A", "2": "B"},
            rotation=45.0,
        )
        assert "error" not in res, res
        assert res["success"] is True

        node = _fp_node(board_with_table, "R9")
        pads = _pads(node)
        assert len(pads) == 2
        # Pads keep local coordinates and gain the absolute rotation field.
        assert _pad_at(pads[0]) == (-0.5, 0.0, 45.0)
        assert _pad_at(pads[1]) == (0.5, 0.0, 45.0)
        # World positions match the §4 transform.
        for pad, (lx, ly) in zip(pads, [(-0.5, 0.0), (0.5, 0.0)]):
            wx, wy = _local_to_world(50.0, 40.0, 45.0, lx, ly)
            # Recover world from the stored (at ...) via the matrix.
            stored_x, stored_y, _ = _pad_at(pad)
            calc_x, calc_y = _local_to_world(50.0, 40.0, 45.0, stored_x, stored_y)
            assert calc_x == pytest.approx(wx, abs=1e-9)
            assert calc_y == pytest.approx(wy, abs=1e-9)

    def test_assigns_same_net_to_all_pads(self, tools, board_with_table):
        res = _add_one(
            tools,
            board_with_table,
            "R_0402_1005Metric",
            "R9",
            20.0,
            20.0,
            nets={"1": "VCC", "2": "VCC"},
        )
        assert "error" not in res, res
        assert res["results"][0]["result"]["pads_net"] == [
            {"pad": "1", "net": "VCC"},
            {"pad": "2", "net": "VCC"},
        ]
        for pad in _pads(_fp_node(board_with_table, "R9")):
            assert _pad_net(pad) == "VCC"
        assert _net_names(board_with_table) == []
        _assert_name_only_net_refs(board_with_table)

    def test_named_net_writes_no_top_level_declaration(self, tools, board_with_table):
        assert _net_names(board_with_table) == []
        res = _add_one(
            tools,
            board_with_table,
            "R_0402_1005Metric",
            "R9",
            20.0,
            20.0,
            nets={"1": "NEWNET", "2": "NEWNET"},
        )
        assert "error" not in res, res
        assert _net_names(board_with_table) == []
        for pad in _pads(_fp_node(board_with_table, "R9")):
            assert _pad_net(pad) == "NEWNET"
        _assert_name_only_net_refs(board_with_table)


class TestNets:
    def test_different_nets_per_pad(self, tools, board_with_table):
        res = _add_one(
            tools,
            board_with_table,
            "R_0402_1005Metric",
            "R9",
            20.0,
            20.0,
            nets={"1": "A", "2": "B"},
        )
        assert "error" not in res, res
        assert res["success"] is True
        result = res["results"][0]["result"]
        assert result["pad_count"] == 2
        assert result["pads_net"] == [{"pad": "1", "net": "A"}, {"pad": "2", "net": "B"}]

        assert _net_names(board_with_table) == []
        pads = _pads(_fp_node(board_with_table, "R9"))
        assert len(pads) == 2
        pad1_net, pad2_net = _pad_net(pads[0]), _pad_net(pads[1])
        assert pad1_net == "A"
        assert pad2_net == "B"

    def test_named_net_and_net_zero(self, tools, board_with_table):
        res = _add_one(
            tools,
            board_with_table,
            "R_0402_1005Metric",
            "R9",
            20.0,
            20.0,
            nets={"1": "A", "2": ""},
        )
        assert "error" not in res, res
        assert res["results"][0]["result"]["pads_net"] == [
            {"pad": "1", "net": "A"},
            {"pad": "2", "net": ""},
        ]

        pads = _pads(_fp_node(board_with_table, "R9"))
        assert _pad_net(pads[0]) == "A"
        assert _pad_net(pads[1]) == ""

    def test_all_net_zero_via_empty_strings(self, tools, board_with_table):
        res = _add_one(tools, board_with_table, "R_0402_1005Metric", "R9", 20.0, 20.0)
        assert "error" not in res, res
        assert res["results"][0]["result"]["pads_net"] == [
            {"pad": "1", "net": ""},
            {"pad": "2", "net": ""},
        ]
        assert "" not in _net_names(board_with_table)
        for pad in _pads(_fp_node(board_with_table, "R9")):
            assert _pad_net(pad) == ""
        _assert_name_only_net_refs(board_with_table)

    def test_none_net_value_means_net_zero(self, tools, board_with_table):
        res = _add_one(
            tools,
            board_with_table,
            "R_0402_1005Metric",
            "R9",
            20.0,
            20.0,
            nets={"1": "A", "2": None},
        )
        assert "error" not in res, res
        assert res["results"][0]["result"]["pads_net"] == [
            {"pad": "1", "net": "A"},
            {"pad": "2", "net": ""},
        ]
        pads = _pads(_fp_node(board_with_table, "R9"))
        assert _pad_net(pads[1]) == ""

    def test_missing_pad_net_is_hard_error_no_write(self, tools, board_with_table):
        before = _board_bytes(board_with_table)
        res = _add_one(
            tools,
            board_with_table,
            "R_0402_1005Metric",
            "R9",
            20.0,
            20.0,
            nets={"1": "A"},
        )
        assert res["success"] is False
        assert "missing net for pad(s): 2" in res["failed"][0]["error"]
        # Nothing written: file bytes identical, no backup, no footprint.
        assert _board_bytes(board_with_table) == before
        assert not os.path.exists(board_with_table + ".bak")
        data = load_pcb(board_with_table)
        assert all(get_fp_property(n, "Reference") != "R9" for n in iter_footprint_nodes(data))

    def test_places_name_only_net_without_top_level_table(self, tools, board_with_table):
        """Named and unconnected pads both get name-only references; the
        board gains no top-level net declaration."""
        res = _add_one(
            tools,
            board_with_table,
            "R_0402_1005Metric",
            "R9",
            20.0,
            20.0,
            nets={"1": "GND", "2": ""},
        )
        assert "error" not in res, res
        assert res["results"][0]["result"]["pads_net"] == [
            {"pad": "1", "net": "GND"},
            {"pad": "2", "net": ""},
        ]
        assert _net_names(board_with_table) == []
        pad1, pad2 = _pads(_fp_node(board_with_table, "R9"))
        net_node = next(c for c in pad1 if isinstance(c, list) and _sym(c[0]) == "net")
        assert len(net_node) == 2 and _sym(net_node[1]) == "GND"
        assert _pad_net(pad2) == ""
        _assert_name_only_net_refs(board_with_table)

    def test_digit_name_net_stays_name_only(self, tools, board_with_table):
        """A pure-digit net name is written as the name ``(net "7")``, never
        as a numbered reference."""
        res = _add_one(
            tools,
            board_with_table,
            "R_0402_1005Metric",
            "R9",
            20.0,
            20.0,
            nets={"1": "7", "2": ""},
        )
        assert "error" not in res, res
        assert res["results"][0]["result"]["pads_net"] == [
            {"pad": "1", "net": "7"},
            {"pad": "2", "net": ""},
        ]
        assert _net_names(board_with_table) == []
        pad1 = _pads(_fp_node(board_with_table, "R9"))[0]
        net_node = next(c for c in pad1 if isinstance(c, list) and _sym(c[0]) == "net")
        assert len(net_node) == 2 and _sym(net_node[1]) == "7"
        assert not isinstance(net_node[1], int)
        _assert_name_only_net_refs(board_with_table)

    def test_resolve_board_net_returns_name(self):
        """The resolver normalizes the name and treats empty/None as unconnected."""
        from kcaa.tools.pcb_library_tools import _resolve_board_net

        assert _resolve_board_net("GND") == "GND"
        assert _resolve_board_net("NEW") == "NEW"
        assert _resolve_board_net("") is None
        assert _resolve_board_net(None) is None

    def test_numeric_net_value_rejected_no_write(self, tools, board_with_table):
        """P2-2: a JSON slip with a numeric ``net`` value must fail the item
        with a clear error before any write — it would otherwise serialize
        an orphan ``(net N 12)`` declaration KiCad rejects."""
        before = _board_bytes(board_with_table)
        res = _add_one(
            tools,
            board_with_table,
            "R_0402_1005Metric",
            "R9",
            20.0,
            20.0,
            nets={"1": 12, "2": ""},
        )
        assert res["success"] is False
        assert "net name must be a string" in res["failed"][0]["error"]
        assert "pad(s) 1" in res["failed"][0]["error"]
        assert _board_bytes(board_with_table) == before
        data = load_pcb(board_with_table)
        assert all(get_fp_property(n, "Reference") != "R9" for n in iter_footprint_nodes(data))


class TestRemoveFootprint:
    def _place(self, tools, board_path, ref, x, y, nets=UNCONNECTED):
        return _add_one(tools, board_path, "R_0402_1005Metric", ref, x, y, nets=nets)

    def _refs(self, board_path):
        data = load_pcb(board_path)
        return [get_fp_property(n, "Reference") for n in iter_footprint_nodes(data)]

    def test_removes_one_footprint_keeps_others_and_nets(self, tools, board_with_table):
        shared = {"1": "NEWNET", "2": "NEWNET"}
        assert self._place(tools, board_with_table, "R9", 20.0, 20.0, nets=shared)["success"]
        assert self._place(tools, board_with_table, "R10", 30.0, 20.0, nets=shared)["success"]

        result = _remove(tools, board_with_table, "R9")
        assert "error" not in result, result
        assert result["success"] is True
        assert result["removed_count"] == 1
        assert result["not_found_count"] == 0
        assert result["results"][0] == {"reference": "R9", "success": True, "removed": 1}
        assert result["pcb_path"] == board_with_table
        assert os.path.isfile(result["backup_path"])

        refs = self._refs(board_with_table)
        assert "R9" not in refs
        assert "R10" in refs
        # Net names live on the surviving pads; no top-level table is written.
        assert _net_names(board_with_table) == []
        for pad in _pads(_fp_node(board_with_table, "R10")):
            assert _pad_net(pad) == "NEWNET"

    def test_remove_again_returns_not_found_untouched(self, tools, board_with_table):
        assert self._place(tools, board_with_table, "R9", 20.0, 20.0)["success"]
        assert _remove(tools, board_with_table, "R9")["success"] is True
        before = _board_bytes(board_with_table)
        result = _remove(tools, board_with_table, "R9")
        assert result["success"] is False
        assert result["removed_count"] == 0
        assert result["results"][0]["success"] is False
        assert "not found" in result["results"][0]["error"]
        assert _board_bytes(board_with_table) == before

    def test_remove_unknown_reference_tolerated(self, tools, board_copy):
        before = _board_bytes(board_copy)
        result = _remove(tools, board_copy, "ZZ9")
        assert result["success"] is False
        assert result["removed_count"] == 0
        assert result["not_found_count"] == 1
        assert result["results"][0]["reference"] == "ZZ9"
        assert "not found" in result["results"][0]["error"]
        assert _board_bytes(board_copy) == before

    def test_remove_empty_references_is_error_no_write(self, tools, board_copy):
        before = _board_bytes(board_copy)
        result = _run(tools["remove_footprints_from_pcb"](pcb_path=board_copy, references=[]))
        assert "error" in result
        assert "non-empty" in result["error"]
        assert _board_bytes(board_copy) == before
        assert not os.path.exists(board_copy + ".bak")

    def test_remove_bad_pcb_path(self, tools, tmp_path):
        result = _run(
            tools["remove_footprints_from_pcb"](
                pcb_path=str(tmp_path / "missing.kicad_pcb"), references=["R9"]
            )
        )
        assert "error" in result
        assert "cannot read board" in result["error"]

    def test_remove_reference_of_fixture_footprint(self, tools, board_copy):
        # The fixture board already carries C1/U1/D1/R1 footprints.
        result = _remove(tools, board_copy, "R1")
        assert result["success"] is True
        assert result["removed_count"] == 1
        refs = self._refs(board_copy)
        assert "R1" not in refs
        assert "U1" in refs


class TestBatchRemove:
    def _place(self, tools, board_path, ref, x, y, nets=UNCONNECTED):
        return _add_one(tools, board_path, "R_0402_1005Metric", ref, x, y, nets=nets)

    def _refs(self, board_path):
        data = load_pcb(board_path)
        return [get_fp_property(n, "Reference") for n in iter_footprint_nodes(data)]

    def test_batch_removes_three_with_one_missing(self, tools, board_with_table):
        shared = {"1": "NET_KEEP", "2": "NET_KEEP"}
        assert self._place(tools, board_with_table, "R9", 20.0, 20.0, nets=shared)["success"]
        assert self._place(tools, board_with_table, "R10", 30.0, 20.0, nets=shared)["success"]
        assert self._place(tools, board_with_table, "R11", 40.0, 20.0, nets=shared)["success"]

        result = _remove(tools, board_with_table, "R9", "R10", "ZZ9")
        assert "error" not in result, result
        assert result["success"] is False  # not every item removed
        assert result["removed_count"] == 2
        assert result["not_found_count"] == 1
        assert len(result["not_found"]) == 1
        assert result["not_found"][0]["reference"] == "ZZ9"
        assert "not found" in result["not_found"][0]["error"]
        assert len(result["results"]) == 3
        assert result["results"][0] == {"reference": "R9", "success": True, "removed": 1}
        assert result["results"][1] == {"reference": "R10", "success": True, "removed": 1}
        assert result["results"][2]["reference"] == "ZZ9"
        assert result["results"][2]["success"] is False
        assert result["results"][2]["removed"] == 0
        assert "not found" in result["results"][2]["error"]
        assert result["pcb_path"] == board_with_table
        assert os.path.isfile(result["backup_path"])

        refs = self._refs(board_with_table)
        assert "R9" not in refs and "R10" not in refs
        assert "R11" in refs  # untouched batch survivor
        assert "C1" in refs and "U1" in refs and "D1" in refs and "R1" in refs
        # Surviving pads keep their net names; no top-level table is written.
        assert _net_names(board_with_table) == []
        for pad in _pads(_fp_node(board_with_table, "R11")):
            assert _pad_net(pad) == "NET_KEEP"

    def test_batch_all_fixture_footprints_success(self, tools, board_copy):
        result = _remove(tools, board_copy, "R1", "C1", "U1")
        assert "error" not in result, result
        assert result["success"] is True
        assert result["removed_count"] == 3
        assert result["not_found_count"] == 0
        assert result["not_found"] == []
        assert os.path.isfile(result["backup_path"])
        refs = self._refs(board_copy)
        assert "R1" not in refs and "C1" not in refs and "U1" not in refs
        assert "D1" in refs

    def test_batch_duplicate_reference_second_is_not_found(self, tools, board_copy):
        result = _remove(tools, board_copy, "R1", "R1")
        assert "error" not in result, result
        assert result["success"] is False
        assert result["removed_count"] == 1
        assert result["not_found_count"] == 1
        assert result["results"][0]["success"] is True
        assert result["results"][1]["reference"] == "R1"
        assert result["results"][1]["success"] is False
        assert "not found" in result["results"][1]["error"]
        refs = self._refs(board_copy)
        assert refs.count("R1") == 0

    def test_batch_empty_string_item_fails_only_that_item(self, tools, board_copy):
        result = _remove(tools, board_copy, "R1", "")
        assert "error" not in result, result
        assert result["removed_count"] == 1
        assert result["not_found_count"] == 1
        assert result["results"][1]["reference"] == ""
        assert result["results"][1]["success"] is False
        assert "non-empty" in result["results"][1]["error"]
        refs = self._refs(board_copy)
        assert "R1" not in refs

    def test_batch_all_not_found_no_write(self, tools, board_copy):
        before = _board_bytes(board_copy)
        result = _remove(tools, board_copy, "ZZ1", "ZZ2")
        assert "error" not in result, result
        assert result["success"] is False
        assert result["removed_count"] == 0
        assert result["not_found_count"] == 2
        assert result["backup_path"] is None
        assert {nf["reference"] for nf in result["not_found"]} == {"ZZ1", "ZZ2"}
        # Nothing written: bytes identical, no backup, footprints intact.
        assert _board_bytes(board_copy) == before
        assert not os.path.exists(board_copy + ".bak")
        assert len(self._refs(board_copy)) == 4


class TestBatchPlacement:
    def test_batch_places_three_with_partial_failure(self, tools, board_with_table):
        res = _add(
            tools,
            board_with_table,
            [
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R9",
                    "x": 20.0,
                    "y": 20.0,
                    "nets": {"1": "BATCH_A", "2": "BATCH_A"},
                },
                {
                    "footprint": "NoSuchPart",
                    "reference": "R10",
                    "x": 30.0,
                    "y": 20.0,
                    "nets": {"1": "BATCH_B", "2": "BATCH_B"},
                },
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R11",
                    "x": 40.0,
                    "y": 20.0,
                    "nets": {"1": "BATCH_A", "2": "BATCH_A"},
                },
            ],
        )
        assert "error" not in res, res
        assert res["success"] is False  # not all placed
        assert res["placed_count"] == 2
        assert res["failed_count"] == 1
        assert len(res["failed"]) == 1
        assert res["failed"][0]["reference"] == "R10"
        assert "not found" in res["failed"][0]["error"]
        # Per-item results in order: ok, fail, ok.
        assert res["results"][0]["success"] is True
        assert res["results"][0]["reference"] == "R9"
        assert res["results"][0]["result"]["pads_net"] == [
            {"pad": "1", "net": "BATCH_A"},
            {"pad": "2", "net": "BATCH_A"},
        ]
        assert res["results"][1]["success"] is False
        assert res["results"][1]["reference"] == "R10"
        assert "not found" in res["results"][1]["error"]
        assert res["results"][2]["success"] is True

        refs = [
            get_fp_property(n, "Reference")
            for n in iter_footprint_nodes(load_pcb(board_with_table))
        ]
        assert "R9" in refs and "R11" in refs
        assert "R10" not in refs  # failed item never landed
        assert _net_names(board_with_table) == []
        for pad in _pads(_fp_node(board_with_table, "R9")) + _pads(
            _fp_node(board_with_table, "R11")
        ):
            assert _pad_net(pad) == "BATCH_A"

    def test_batch_all_ok(self, tools, board_with_table):
        res = _add(
            tools,
            board_with_table,
            [
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R7",
                    "x": 10.0,
                    "y": 10.0,
                    "nets": {"1": "A", "2": "B"},
                },
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R8",
                    "x": 12.0,
                    "y": 10.0,
                    "rotation": 90.0,
                    "nets": {"1": "C", "2": "D"},
                },
            ],
        )
        assert "error" not in res, res
        assert res["success"] is True
        assert res["placed_count"] == 2
        assert res["failed_count"] == 0
        assert res["results"][1]["result"]["rotation"] == 90.0

    def test_batch_item_missing_pad_fails_that_item(self, tools, board_with_table):
        res = _add(
            tools,
            board_with_table,
            [
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R9",
                    "x": 20.0,
                    "y": 20.0,
                    "nets": {"1": "A", "2": "A"},
                },
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R10",
                    "x": 30.0,
                    "y": 20.0,
                    "nets": {"1": "B"},
                },  # covers pad 1 only -> item fails
            ],
        )
        assert res["placed_count"] == 1
        assert res["failed_count"] == 1
        assert "missing net for pad(s): 2" in res["failed"][0]["error"]
        assert res["failed"][0]["reference"] == "R10"
        refs = [
            get_fp_property(n, "Reference")
            for n in iter_footprint_nodes(load_pcb(board_with_table))
        ]
        assert "R9" in refs and "R10" not in refs

    def test_batch_item_missing_nets_fails_that_item(self, tools, board_with_table):
        res = _add(
            tools,
            board_with_table,
            [
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R9",
                    "x": 20.0,
                    "y": 20.0,
                    "nets": {"1": "A", "2": "A"},
                },
                {"footprint": "R_0402_1005Metric", "reference": "R10", "x": 30.0, "y": 20.0},
            ],
        )
        assert res["placed_count"] == 1
        assert res["failed_count"] == 1
        assert "nets must be an object" in res["failed"][0]["error"]
        refs = [
            get_fp_property(n, "Reference")
            for n in iter_footprint_nodes(load_pcb(board_with_table))
        ]
        assert "R9" in refs and "R10" not in refs

    def test_batch_duplicate_reference_fails_that_item(self, tools, board_with_table):
        res = _add(
            tools,
            board_with_table,
            [
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R9",
                    "x": 20.0,
                    "y": 20.0,
                    "nets": UNCONNECTED,
                },
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R9",
                    "x": 30.0,
                    "y": 20.0,
                    "nets": UNCONNECTED,
                },
            ],
        )
        assert res["placed_count"] == 1
        assert res["failed_count"] == 1
        assert "already exists" in res["failed"][0]["error"]
        refs = [
            get_fp_property(n, "Reference")
            for n in iter_footprint_nodes(load_pcb(board_with_table))
        ]
        assert refs.count("R9") == 1

    def test_batch_missing_x_y_and_junk_item(self, tools, board_with_table):
        res = _add(
            tools,
            board_with_table,
            [
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R9",
                    "x": 20.0,
                    "y": 20.0,
                    "nets": UNCONNECTED,
                },
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R10",
                    "nets": UNCONNECTED,
                },  # missing x/y
                "not-an-object",
            ],
        )
        assert res["placed_count"] == 1
        assert res["failed_count"] == 2
        assert "x and y are required" in res["failed"][0]["error"]
        assert res["failed"][0]["reference"] == "R10"
        assert res["failed"][1]["reference"] == ""
        assert "must be an object" in res["failed"][1]["error"]

    def test_batch_new_net_shared_across_items(self, tools, board_with_table):
        # Auto-added nets are resolved against the live board, so a net
        # created by the first item is reused (same number) by the second.
        items = []
        for i, ref in enumerate(("R9", "R10")):
            items.append(
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": ref,
                    "x": 20.0 + 10.0 * i,
                    "y": 20.0,
                    "nets": {"1": "SHARED_NEW", "2": "SHARED_NEW"},
                }
            )
        res = _add(tools, board_with_table, items)
        assert "error" not in res, res
        assert res["success"] is True
        assert _net_names(board_with_table) == []
        for ref in ("R9", "R10"):
            for pad in _pads(_fp_node(board_with_table, ref)):
                assert _pad_net(pad) == "SHARED_NEW"

    def test_batch_outline_warning_only_on_outside_item(self, tools, outline_board_with_table):
        res = _add(
            tools,
            outline_board_with_table,
            [
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R9",
                    "x": 25.0,
                    "y": 20.0,
                    "nets": UNCONNECTED,
                },
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R10",
                    "x": 5000.0,
                    "y": 5000.0,
                    "nets": UNCONNECTED,
                },
            ],
        )
        assert "error" not in res, res
        assert res["success"] is True
        assert "warnings" not in res["results"][0]["result"]
        warnings = res["results"][1]["result"].get("warnings") or []
        assert "outside the board outline" in warnings[0]

    def test_batch_item_library_key_is_ignored(self, tools, board_with_table):
        # The per-item library restriction was removed; a stray key does not
        # break placement and the footprint resolves through the fp-lib-table.
        res = _add(
            tools,
            board_with_table,
            [
                {
                    "footprint": "R_0402_1005Metric",
                    "reference": "R9",
                    "x": 20.0,
                    "y": 20.0,
                    "nets": UNCONNECTED,
                    "library": "Whatever",
                }
            ],
        )
        assert "error" not in res, res
        assert res["success"] is True
        assert _fp_node(board_with_table, "R9")[1] == "R_0402_1005Metric"


class TestValidation:
    def test_duplicate_reference_rejected(self, tools, board_copy):
        before = _board_bytes(board_copy)
        res = _add_one(tools, board_copy, "R_0402_1005Metric", "R1", 20.0, 20.0)
        assert res["success"] is False
        assert "already exists" in res["failed"][0]["error"]
        # File untouched, no backup created.
        assert _board_bytes(board_copy) == before
        assert not os.path.exists(board_copy + ".bak")

    def test_unknown_footprint_rejected(self, tools, board_with_table):
        before = _board_bytes(board_with_table)
        res = _add_one(tools, board_with_table, "NoSuchPart", "R9", 20.0, 20.0)
        assert res["success"] is False
        assert "not found" in res["failed"][0]["error"]
        assert "NoSuchPart" in res["failed"][0]["error"]
        assert _board_bytes(board_with_table) == before

    def test_unknown_library_prefix_rejected(self, tools, board_copy):
        before = _board_bytes(board_copy)
        res = _add_one(tools, board_copy, "NoSuchLib:R_0402_1005Metric", "R9", 20.0, 20.0)
        assert res["success"] is False
        assert "NoSuchLib" in res["failed"][0]["error"]
        assert "fp-lib-table" in res["failed"][0]["error"]
        assert _board_bytes(board_copy) == before

    def test_library_argument_miss_reports_scope(self, tmp_path, monkeypatch):
        """The private library= branch carries the scope suffix too."""
        import kcaa.tools.pcb_library_tools as mod

        monkeypatch.setattr(mod, "build_effective_library_list", lambda project_path=None: [])
        board = tmp_path / "b.kicad_pcb"
        board.write_text("(kicad_pcb)\n", encoding="utf-8")

        with pytest.raises(ValueError) as excinfo:
            mod._find_footprint_mod_path("R_0402_1005Metric", "NoSuchLib", str(board))

        assert str(excinfo.value) == (
            "library 'NoSuchLib' not found (expected a registered nickname, "
            "a .pretty directory path, or a directory name) "
            f"(searched: global footprint libraries plus the project libraries of "
            f"{os.path.realpath(str(tmp_path))}); "
            "scanned libraries: (no fp-lib-table libraries found)"
        )

    def test_no_libraries_reports_scope(self, tools, board_with_table, tmp_path, monkeypatch):
        """When no fp-lib-table libraries resolve, the placement error names
        the scope searched (the board's project plus global libraries)."""
        import kcaa.tools.pcb_library_tools as mod

        monkeypatch.setattr(mod, "build_effective_library_list", lambda project_path=None: [])
        res = _add_one(tools, board_with_table, "R_0402_1005Metric", "R9", 20.0, 20.0)

        error = res["failed"][0]["error"]
        assert "searched: global footprint libraries plus the project libraries of" in error
        assert f"{os.path.realpath(str(tmp_path))}" in error
        assert "(no fp-lib-table libraries found)" in error

    def test_missing_pcb_file_rejected(self, tools, tmp_path):
        res = _add_one(
            tools, str(tmp_path / "missing.kicad_pcb"), "R_0402_1005Metric", "R9", 20.0, 20.0
        )
        assert res["success"] is False
        assert "cannot read board" in res["failed"][0]["error"]

    def test_empty_reference_rejected(self, tools, board_copy):
        res = _add_one(tools, board_copy, "R_0402_1005Metric", "", 20.0, 20.0)
        assert res["success"] is False
        assert "non-empty" in res["failed"][0]["error"]

    def test_empty_footprints_list_rejected(self, tools, board_copy):
        before = _board_bytes(board_copy)
        res = _run(tools["add_footprints_to_pcb"](pcb_path=board_copy, footprints=[]))
        assert "error" in res
        assert "non-empty" in res["error"]
        assert _board_bytes(board_copy) == before

    def test_backup_created_on_success(self, tools, board_with_table):
        assert not os.path.exists(board_with_table + ".bak")
        res = _add_one(tools, board_with_table, "R_0402_1005Metric", "R9", 1.0, 2.0)
        assert "error" not in res, res
        assert res["success"] is True
        assert os.path.exists(board_with_table + ".bak")
        # .bak holds the ORIGINAL board (pre-placement).
        assert "R9" not in open(board_with_table + ".bak", encoding="utf-8").read()


class TestOutlineWarning:
    def test_outside_outline_warns(self, tools, outline_board_with_table):
        res = _add_one(tools, outline_board_with_table, "R_0402_1005Metric", "R9", 5000.0, 5000.0)
        assert "error" not in res, res
        assert res["success"] is True
        warnings = res["results"][0]["result"].get("warnings") or []
        assert "outside the board outline" in warnings[0]

    def test_inside_outline_no_warning(self, tools, outline_board_with_table):
        res = _add_one(tools, outline_board_with_table, "R_0402_1005Metric", "R9", 25.0, 20.0)
        assert "error" not in res, res
        assert res["success"] is True
        assert "warnings" not in res["results"][0]["result"]

    def test_outline_less_board_no_warning(self, tools, board_with_table):
        res = _add_one(tools, board_with_table, "R_0402_1005Metric", "R9", 25.0, 20.0)
        assert "error" not in res, res
        assert res["success"] is True
        assert "warnings" not in res["results"][0]["result"]


# ---------------------------------------------------------------------------
# Real-KiCad read-back of placed pad orientation
# ---------------------------------------------------------------------------

# The official pcbnew bindings are built for the interpreter bundled with
# KiCad, not this project's venv, so verification runs in a subprocess.
# The default paths are the KiCad 10 AppImage layout on the build host; the
# tests skip when that install (or the real footprint libraries) is absent.
_KCAA_KICAD_APP_DIR = (
    os.environ.get("KCAA_KICAD_APP_DIR")
    or os.environ.get("KICAD_APP_PATH")
    or "/home/user1/opt/kicad10/AppDir"
)


def _kicad_footprint_dir() -> str | None:
    for directory in (
        os.environ.get("KICAD10_FOOTPRINT_DIR"),
        os.path.join(_KCAA_KICAD_APP_DIR, "share", "kicad", "footprints"),
        os.path.join(_KCAA_KICAD_APP_DIR, "usr", "share", "kicad", "footprints"),
    ):
        if directory and os.path.isdir(directory):
            return directory
    return None


def _pcbnew_runner() -> tuple[str, dict[str, str]] | None:
    """Return ``(python, env)`` for an interpreter that imports pcbnew."""
    app = _KCAA_KICAD_APP_DIR
    dist_packages = os.path.join(app, "shared", "lib", "python3.11", "dist-packages")
    lib_dirs = [
        os.path.join(app, "shared", "lib", "tmp", "AppDir", "usr", "lib", "x86_64-linux-gnu"),
        os.path.join(app, "lib"),
        os.path.join(app, "usr", "lib"),
        os.path.join(app, "lib", "x86_64-linux-gnu"),
        os.path.join(app, "usr", "lib", "x86_64-linux-gnu"),
    ]
    if not os.path.isdir(dist_packages) or not any(os.path.isdir(d) for d in lib_dirs):
        return None

    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [dist_packages, env.get("PYTHONPATH")]))
    env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, [*lib_dirs, env.get("LD_LIBRARY_PATH")]))
    interpreters = [
        os.environ.get("KCAA_PCBNEW_PYTHON"),
        sys.executable,
        "/usr/bin/python3",
        "/usr/bin/python3.11",
    ]
    for interpreter in dict.fromkeys(i for i in interpreters if i):
        try:
            probe = subprocess.run(
                [interpreter, "-c", "import pcbnew"],
                env=env,
                capture_output=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0:
            return interpreter, env
    return None


def _pcbnew_pad(
    python: str, env: dict[str, str], board_path: str, reference: str, pad: str
) -> dict:
    """Load *board_path* with pcbnew and return the pad's angle and bbox."""
    script = (
        "import json, pcbnew\n"
        f"board = pcbnew.LoadBoard({board_path!r})\n"
        f"footprint = board.FindFootprintByReference({reference!r})\n"
        f"pad = footprint.FindPadByNumber({pad!r})\n"
        "bbox = pad.GetBoundingBox()\n"
        "print(json.dumps({\n"
        "    'orientation': pad.GetOrientationDegrees(),\n"
        "    'bbox': [pcbnew.ToMM(bbox.GetWidth()), pcbnew.ToMM(bbox.GetHeight())],\n"
        "}))\n"
    )
    completed = subprocess.run(
        [python, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _pad_nets(mod_path: str) -> dict[str, str]:
    """Net map covering every pad (pad number -> net 0)."""
    with open(mod_path, encoding="utf-8") as fh:
        tree = sexpdata.loads(fh.read())
    return {
        str(sub[1]): "" for sub in tree if isinstance(sub, list) and sub and str(sub[0]) == "pad"
    }


@pytest.fixture(scope="module")
def pcbnew_runner():
    runner = _pcbnew_runner()
    if runner is None:
        pytest.skip("pcbnew python bindings are not available in this environment")
    return runner


@pytest.fixture
def real_footprint_board(tmp_path):
    """Board copy plus a library exposing two real KiCad footprints."""
    footprint_dir = _kicad_footprint_dir()
    sources = {
        "Connector_USB.pretty/USB_C_Receptacle_HCTL_HC-TYPE-C-16P-01A.kicad_mod": None,
        "Resistor_SMD.pretty/R_0402_1005Metric.kicad_mod": None,
    }
    if footprint_dir is None:
        pytest.skip("KiCad 10 footprint libraries not found")
    missing = []
    for rel in sources:
        path = os.path.join(footprint_dir, rel)
        if not os.path.isfile(path):
            missing.append(rel)
        else:
            sources[rel] = path
    if missing:
        pytest.skip(f"real footprint library file(s) missing: {', '.join(missing)}")

    lib_dir = tmp_path / "TestLib.pretty"
    lib_dir.mkdir()
    for source in sources.values():
        shutil.copy(source, lib_dir / os.path.basename(source))
    (tmp_path / "fp-lib-table").write_text(FP_TABLE)
    board = tmp_path / "board.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, board)
    return {"board": str(board), "lib": lib_dir}


class TestPadOrientationAfterPlacement:
    """KiCad must read back a placed pad's angle exactly once.

    Before the footprint ``at`` node was kept before the pads, KiCad applied
    the footprint rotation a second time on load (90 read back as 180, with
    the pad bbox unrotated), which made adjacent pads overlap.

    CI has no KiCad Python bindings, so these pcbnew read-back tests skip
    there.  Run them locally with::

        KICAD_VERSION=10 PYTHONPATH=$PWD .venv/bin/python -m pytest \
            tests/unit/tools/test_add_footprint_to_pcb.py \
            -k TestPadOrientationAfterPlacement -q

    ``KCAA_KICAD_APP_DIR`` overrides the KiCad install path used to locate
    the bindings.
    """

    USB = "USB_C_Receptacle_HCTL_HC-TYPE-C-16P-01A"
    R0402 = "R_0402_1005Metric"

    def _place(self, tools, board_info, name, reference, x, y, rotation):
        res = _add_one(
            tools,
            board_info["board"],
            f"TestLib:{name}",
            reference,
            x,
            y,
            nets=_pad_nets(str(board_info["lib"] / f"{name}.kicad_mod")),
            rotation=rotation,
        )
        assert "error" not in res, res
        assert res["success"] is True, res

    def test_usb_c_rot_90_reads_back_90(self, tools, pcbnew_runner, real_footprint_board):
        python, env = pcbnew_runner
        self._place(tools, real_footprint_board, self.USB, "J1", 5.0, 20.0, 90.0)

        pad = _pcbnew_pad(python, env, real_footprint_board["board"], "J1", "A1")
        assert pad["orientation"] == pytest.approx(90.0)
        assert pad["bbox"] == pytest.approx([1.3, 0.6], abs=1e-6)

    def test_0402_rot_270_reads_back_270(self, tools, pcbnew_runner, real_footprint_board):
        python, env = pcbnew_runner
        self._place(tools, real_footprint_board, self.R0402, "R9", 30.0, 30.0, 270.0)

        pad = _pcbnew_pad(python, env, real_footprint_board["board"], "R9", "1")
        assert pad["orientation"] == pytest.approx(270.0)
        assert pad["bbox"] == pytest.approx([0.64, 0.54], abs=1e-6)

    def test_0402_rot_0_unchanged(self, tools, pcbnew_runner, real_footprint_board):
        python, env = pcbnew_runner
        self._place(tools, real_footprint_board, self.R0402, "R8", 40.0, 30.0, 0.0)

        pad = _pcbnew_pad(python, env, real_footprint_board["board"], "R8", "1")
        assert pad["orientation"] == pytest.approx(0.0)
        assert pad["bbox"] == pytest.approx([0.54, 0.64], abs=1e-6)
