"""
Unit tests for kcaa/tools/pcb_placement_tools.py
"""

import asyncio
import math
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import sexpdata

from kcaa.placement.analytic import apply_positions
from kcaa.placement.legalizer import legalize_placement
from kcaa.tools.pcb_placement_helpers import (
    _bboxes_overlap,
    _get_all_footprint_bboxes,
)
from kcaa.utils.kicad_cli import find_kicad_cli
from kcaa.utils.pcb_footprint_utils import (
    find_footprint,
    flip_fp_geometry,
    get_copper_layer_count,
    get_fp_at,
    get_fp_layer,
    get_fp_property,
)
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
BOARD_FIXTURE = os.path.join(FIXTURE_DIR, "test_board.kicad_pcb")
BOARD_WITH_OUTLINE_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_with_outline.kicad_pcb")
GROUP_PLACEMENT_FIXTURE = os.path.join(FIXTURE_DIR, "test_group_placement.kicad_pcb")
SIDES_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_sides.kicad_pcb")
_GRID_TOLERANCE = 0.2  # legalizer snap (1.27 mm grid) moves an anchor at most one step
FOUR_LAYER_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_four_layers.kicad_pcb")
ROUTING_BOARD_FIXTURE = os.path.normpath(
    os.path.join(
        os.path.dirname(__file__),
        "..",
        "..",
        "integration",
        "fixtures",
        "test_routing_board.kicad_pcb",
    )
)


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.pcb_placement_tools import register_pcb_placement_tools

    mock = _MockMCP()
    register_pcb_placement_tools(mock)
    return mock.tools


def _board_bytes(path: str) -> bytes:
    return Path(path).read_bytes()


def _get_query_tools() -> dict:
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


@pytest.fixture(scope="module")
def query_tools():
    return _get_query_tools()


@pytest.fixture
def board_copy(tmp_path):
    """Return path to a temporary copy of the test board."""
    dest = tmp_path / "board.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, dest)
    return str(dest)


@pytest.fixture
def board_with_outline_copy(tmp_path):
    dest = tmp_path / "board_with_outline.kicad_pcb"
    shutil.copy(BOARD_WITH_OUTLINE_FIXTURE, dest)
    return str(dest)


@pytest.fixture
def group_board_copy(tmp_path):
    """Board with courtyard geometry (0603/SOD-123/USB-C), for collision tests."""
    dest = tmp_path / "group_placement.kicad_pcb"
    shutil.copy(GROUP_PLACEMENT_FIXTURE, dest)
    return str(dest)


@pytest.fixture
def routing_board_copy(tmp_path):
    """Board whose R1 sits at (30, 30) with pads at local (±0.5, 0)."""
    dest = tmp_path / "routing_board.kicad_pcb"
    shutil.copy(ROUTING_BOARD_FIXTURE, dest)
    return str(dest)


@pytest.fixture
def four_layer_board_copy(tmp_path):
    """Empty 4-copper-layer board (F.Cu, In1.Cu, In2.Cu, B.Cu)."""
    dest = tmp_path / "four_layers.kicad_pcb"
    shutil.copy(FOUR_LAYER_FIXTURE, dest)
    return str(dest)


def _get_helper_tools() -> dict:
    from kcaa.tools.pcb_placement_helpers import register_pcb_placement_helper_tools

    mock = _MockMCP()
    register_pcb_placement_helper_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def helper_tools():
    return _get_helper_tools()


@pytest.fixture
def sides_board_copy(tmp_path):
    """Board with mixed F.Cu/B.Cu parts and one footprint without a layer.

    KiCad always writes a layer for a footprint, so the committed fixture
    carries ``F.Cu`` on R5.  The unknown-side case is reconstructed here by
    removing that node: a footprint whose side cannot be read must collide
    with both sides.
    """
    dest = tmp_path / "board_sides.kicad_pcb"
    shutil.copy(SIDES_FIXTURE, dest)
    data = load_pcb(str(dest))
    r5 = find_footprint(data, "R5")
    r5[:] = [
        child
        for child in r5
        if not (isinstance(child, list) and child and str(child[0]) == "layer")
    ]
    save_pcb(str(dest), data)
    return str(dest)


def _run(coro):
    return asyncio.run(coro)


class TestSetFootprintPosition:
    def test_moves_xy(self, tools, board_copy):
        result = _run(
            tools["set_footprint_position"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "x": 99.0, "y": 88.0, "rotation": None}],
                ctx=None,
            )
        )
        assert "error" not in result
        data = load_pcb(board_copy)
        fp = find_footprint(data, "R1")
        x, y, _ = get_fp_at(fp)
        assert x == pytest.approx(99.0)
        assert y == pytest.approx(88.0)

    def test_updates_rotation(self, tools, board_copy):
        result = _run(
            tools["set_footprint_position"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "x": None, "y": None, "rotation": 45.0}],
                ctx=None,
            )
        )
        assert "error" not in result
        data = load_pcb(board_copy)
        fp = find_footprint(data, "R1")
        _, _, rot = get_fp_at(fp)
        assert rot == pytest.approx(45.0)

    def test_batch_moves_all_items(self, tools, board_copy):
        moves = [
            {"reference": "R1", "x": 100.0, "y": 100.0, "rotation": 0.0},
            {"reference": "C1", "x": 120.0, "y": 100.0, "rotation": 0.0},
        ]
        result = _run(tools["set_footprint_position"](pcb_path=board_copy, items=moves, ctx=None))
        assert result["success"] is True, result
        assert result["applied_count"] == 2
        assert result["failure_count"] == 0
        assert os.path.isfile(result["backup_path"])
        data = load_pcb(board_copy)
        for item in moves:
            x, y, rotation = get_fp_at(find_footprint(data, item["reference"]))
            assert (x, y, rotation) == pytest.approx((item["x"], item["y"], item["rotation"]))

    def test_batch_missing_reference_rejects_all_without_moving(self, tools, board_copy):
        before = _board_bytes(board_copy)
        data = load_pcb(board_copy)
        orig_x, orig_y, orig_rot = get_fp_at(find_footprint(data, "R1"))
        result = _run(
            tools["set_footprint_position"](
                pcb_path=board_copy,
                items=[
                    {"reference": "R1", "x": 1.0, "y": 2.0, "rotation": None},
                    {"reference": "U99", "x": 3.0, "y": 4.0, "rotation": None},
                ],
                ctx=None,
            )
        )
        assert result["success"] is False
        assert result["applied_count"] == 0
        assert result["failure_count"] == 2
        assert result["backup_path"] is None
        assert _board_bytes(board_copy) == before
        data = load_pcb(board_copy)
        assert get_fp_at(find_footprint(data, "R1")) == pytest.approx((orig_x, orig_y, orig_rot))

    def test_batch_write_failure_leaves_board_untouched(self, tools, board_copy, monkeypatch):
        from kcaa.utils import atomic_io

        before = _board_bytes(board_copy)

        def _fail_replace(source, target):
            raise OSError("rename refused")

        monkeypatch.setattr(atomic_io.os, "replace", _fail_replace)
        result = _run(
            tools["set_footprint_position"](
                pcb_path=board_copy,
                items=[
                    {"reference": "R1", "x": 90.0, "y": 90.0, "rotation": None},
                    {"reference": "C1", "x": 110.0, "y": 90.0, "rotation": None},
                ],
                ctx=None,
            )
        )
        assert result["success"] is False
        assert "Failed to write PCB file" in result["error"]
        assert result["backup_path"] is None
        assert _board_bytes(board_copy) == before

    def test_partial_update_preserves_unchanged(self, tools, board_copy):
        original_data = load_pcb(board_copy)
        original_fp = find_footprint(original_data, "R1")
        _, orig_y, orig_rot = get_fp_at(original_fp)

        _run(
            tools["set_footprint_position"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "x": 5.0, "y": None, "rotation": None}],
                ctx=None,
            )
        )
        data = load_pcb(board_copy)
        fp = find_footprint(data, "R1")
        x, y, rot = get_fp_at(fp)
        assert x == pytest.approx(5.0)
        assert y == pytest.approx(orig_y)
        assert rot == pytest.approx(orig_rot)

    def test_creates_backup(self, tools, board_copy):
        result = _run(
            tools["set_footprint_position"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "x": 1.0, "y": 2.0, "rotation": None}],
                ctx=None,
            )
        )
        assert "error" not in result
        assert os.path.isfile(result["backup_path"])

    def test_error_on_missing_reference(self, tools, board_copy):
        result = _run(
            tools["set_footprint_position"](
                pcb_path=board_copy,
                items=[{"reference": "U99", "x": 1.0, "y": None, "rotation": None}],
                ctx=None,
            )
        )
        assert result.get("success") is False, result
        assert result["results"][0]["reference"] == "U99"
        assert "error" in result["results"][0]

    def test_error_when_no_coords_given(self, tools, board_copy):
        result = _run(
            tools["set_footprint_position"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "x": None, "y": None, "rotation": None}],
                ctx=None,
            )
        )
        assert "error" in result

    def test_unknown_item_field_rejected(self, tools, board_copy):
        result = _run(
            tools["set_footprint_position"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "x": 1.0, "bogus": 1}],
                ctx=None,
            )
        )
        assert "error" in result
        assert "bogus" in result["error"]

    def test_non_numeric_coordinate_rejected_upfront(self, tools, board_copy):
        result = _run(
            tools["set_footprint_position"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "x": "10"}],
                ctx=None,
            )
        )
        assert "error" in result
        assert "non-numeric" in result["error"]

    def test_force_false_adjusts_to_free_spot(self, tools, group_board_copy):
        """Moving R1 onto R2's anchor collides; force=False auto-adjusts to
        the nearest collision-free position."""
        result = _run(
            tools["set_footprint_position"](
                pcb_path=group_board_copy,
                items=[{"reference": "R1", "x": 96.52, "y": 90.17, "rotation": None}],
                ctx=None,
                force=False,
            )
        )
        assert result.get("success") is True, result
        entry = result["results"][0]
        assert entry["status"] == "placed_at_adjusted_position"
        assert entry["requested_position"]["x"] == pytest.approx(96.52)
        assert entry["requested_position"]["y"] == pytest.approx(90.17)
        assert entry["placed_at"]["x"] != pytest.approx(96.52) or entry["placed_at"][
            "y"
        ] != pytest.approx(90.17)

    def test_force_true_places_with_warning(self, tools, group_board_copy):
        result = _run(
            tools["set_footprint_position"](
                pcb_path=group_board_copy,
                items=[{"reference": "R1", "x": 96.52, "y": 90.17, "rotation": None}],
                ctx=None,
                force=True,
            )
        )
        assert result.get("success") is True, result
        entry = result["results"][0]
        assert entry["status"] == "placed"
        assert "warnings" in entry
        assert entry["warnings"]["courtyard_overlaps"]

    def test_force_false_no_free_spot_returns_error(self, tools, group_board_copy, monkeypatch):
        """No free spot within the search radius -> footprint is NOT moved."""
        import kcaa.tools.pcb_placement_tools as placement_tools

        monkeypatch.setattr(placement_tools, "find_nearest_free_position", lambda *a, **k: None)
        result = _run(
            tools["set_footprint_position"](
                pcb_path=group_board_copy,
                items=[{"reference": "R1", "x": 96.52, "y": 90.17, "rotation": None}],
                ctx=None,
                force=False,
            )
        )
        assert result["failure_count"] == 1
        assert "error" in result["results"][0]
        data = load_pcb(group_board_copy)
        x, y, _ = get_fp_at(find_footprint(data, "R1"))
        assert x == pytest.approx(106.68)
        assert y == pytest.approx(80.01)

    def test_batch_moves_kicad67_fp_text_footprints(self, tools, tmp_path):
        board = tmp_path / "kicad67.kicad_pcb"
        board.write_text(
            "(kicad_pcb\n"
            "\t(version 20221018)\n"
            '\t(generator "pcbnew")\n'
            "\t(layers\n"
            '\t\t(0 "F.Cu" signal)\n'
            '\t\t(31 "B.Cu" signal)\n'
            '\t\t(25 "Edge.Cuts" user)\n'
            "\t)\n"
            "\t(gr_rect (start 0 0) (end 100 100) (stroke (width 0.1) (type solid)) "
            '(fill no) (layer "Edge.Cuts"))\n'
            '\t(footprint "Test:R7"\n'
            '\t\t(layer "F.Cu")\n'
            "\t\t(at 10 20)\n"
            '\t\t(fp_text reference "R7" (at 0 -1.5) (layer "F.SilkS")\n'
            "\t\t\t(effects (font (size 1 1))))\n"
            '\t\t(fp_text value "10k" (at 0 1.5) (layer "F.Fab")\n'
            "\t\t\t(effects (font (size 1 1))))\n"
            '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) '
            '(layers "F.Cu" "F.Paste" "F.Mask"))\n'
            "\t)\n"
            '\t(footprint "Test:R8"\n'
            '\t\t(layer "F.Cu")\n'
            "\t\t(at 30 20)\n"
            '\t\t(property "Reference" "R8" (at 0 0) (layer "F.SilkS"))\n'
            '\t\t(property "Value" "20k" (at 0 0) (layer "F.Fab"))\n'
            '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) '
            '(layers "F.Cu" "F.Paste" "F.Mask"))\n'
            "\t)\n"
            ")\n",
            encoding="utf-8",
        )

        result = _run(
            tools["set_footprint_position"](
                pcb_path=str(board),
                items=[
                    {"reference": "R7", "x": 50.0, "y": 60.0, "rotation": 90.0},
                    {"reference": "R8", "x": 80.0, "y": 70.0, "rotation": 0.0},
                ],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        assert result["applied_count"] == 2
        assert result["failure_count"] == 0

        text = board.read_text(encoding="utf-8")
        assert "fp_text reference" not in text
        assert "fp_text value" not in text
        data = load_pcb(str(board))
        r7 = find_footprint(data, "R7")
        assert get_fp_property(r7, "Reference") == "R7"
        assert get_fp_property(r7, "Value") == "10k"
        assert get_fp_at(r7) == pytest.approx((50.0, 60.0, 90.0))
        assert get_fp_at(find_footprint(data, "R8")) == pytest.approx((80.0, 70.0, 0.0))

        cli = find_kicad_cli()
        if cli:
            proc = subprocess.run(
                [
                    cli,
                    "pcb",
                    "drc",
                    "--output",
                    str(tmp_path / "kicad67-drc.rpt"),
                    str(board),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            combined = proc.stdout + proc.stderr
            assert "Failed to load board" not in combined, combined
            assert proc.returncode != 3, combined


def _child(node: list, key: str) -> list | None:
    """Return the first direct child list whose head symbol is *key*."""
    for sub in node:
        if isinstance(sub, list) and len(sub) > 0 and str(sub[0]) == key:
            return sub
    return None


def _pad_ats(fp_node: list) -> list[tuple[float, float, float]]:
    """Return ``(x, y, angle)`` for every pad, angle defaulting to 0."""
    result = []
    for sub in fp_node:
        if isinstance(sub, list) and len(sub) > 0 and str(sub[0]) == "pad":
            at = _child(sub, "at")
            assert at is not None
            angle = float(at[3]) if len(at) > 3 else 0.0
            result.append((float(at[1]), float(at[2]), angle))
    return result


def _property(fp_node: list, name: str) -> list:
    for sub in fp_node:
        if (
            isinstance(sub, list)
            and len(sub) > 2
            and str(sub[0]) == "property"
            and str(sub[1]) == name
        ):
            return sub
    raise AssertionError(f"property {name!r} not found")


def _justify_tokens(text_node: list) -> list[str]:
    effects = _child(text_node, "effects")
    if effects is None:
        return []
    justify = _child(effects, "justify")
    return [str(token) for token in justify[1:]] if justify is not None else []


class TestFlipFootprint:
    def test_flips_f_to_b(self, tools, board_copy):
        result = _run(tools["flip_footprint"](pcb_path=board_copy, reference="R1", ctx=None))
        assert "error" not in result
        data = load_pcb(board_copy)
        fp = find_footprint(data, "R1")
        assert get_fp_layer(fp) == "B.Cu"

    def test_flips_b_to_f(self, tools, board_copy):
        result = _run(tools["flip_footprint"](pcb_path=board_copy, reference="J1", ctx=None))
        assert "error" not in result
        data = load_pcb(board_copy)
        fp = find_footprint(data, "J1")
        assert get_fp_layer(fp) == "F.Cu"

    def test_double_flip_restores_layer(self, tools, board_copy):
        original_layer = get_fp_layer(find_footprint(load_pcb(board_copy), "R1"))
        _run(tools["flip_footprint"](pcb_path=board_copy, reference="R1", ctx=None))
        _run(tools["flip_footprint"](pcb_path=board_copy, reference="R1", ctx=None))
        final_layer = get_fp_layer(find_footprint(load_pcb(board_copy), "R1"))
        assert final_layer == original_layer

    def test_creates_backup(self, tools, board_copy):
        result = _run(tools["flip_footprint"](pcb_path=board_copy, reference="R1", ctx=None))
        assert os.path.isfile(result["backup_path"])

    def test_error_on_missing_reference(self, tools, board_copy):
        result = _run(tools["flip_footprint"](pcb_path=board_copy, reference="U99", ctx=None))
        assert "error" in result

    @pytest.mark.parametrize(
        ("rotation", "expected_fp_rotation", "expected_pad_angle"),
        [
            (0, 180, 180),
            (90, 90, 90),
            (180, 0, 0),
            (270, 270, 270),
        ],
    )
    def test_geometry_matches_kicad_flip_rules(
        self, tools, routing_board_copy, rotation, expected_fp_rotation, expected_pad_angle
    ):
        """KiCad 10 `FOOTPRINT::Flip(TOP_BOTTOM)` reference values.

        R1 sits at (30, 30) with pads at local (±0.5, 0).  The footprint keeps
        its anchor; rot becomes (180 - rot) % 360 and every pad angle becomes
        (180 - a) % 360 with local y negated (0 -> 0, so ±0.5 stays).
        """
        from kcaa.utils.pcb_footprint_utils import set_fp_at

        data = load_pcb(routing_board_copy)
        set_fp_at(find_footprint(data, "R1"), 30.0, 30.0, rotation)
        save_pcb(routing_board_copy, data)

        result = _run(
            tools["flip_footprint"](pcb_path=routing_board_copy, reference="R1", ctx=None)
        )
        assert "error" not in result, result

        fp = find_footprint(load_pcb(routing_board_copy), "R1")
        assert get_fp_at(fp) == (30.0, 30.0, expected_fp_rotation)
        assert _pad_ats(fp) == [
            (-0.5, 0.0, expected_pad_angle),
            (0.5, 0.0, expected_pad_angle),
        ]

    def test_text_mirrored_and_rotated_270_to_90(self, tools, board_copy):
        """C1 at rot 0 with text/pads at 270: text -> (50, -10, 90) + mirror."""
        data = load_pcb(board_copy)
        fp = find_footprint(data, "C1")
        _child(fp, "at")[3] = 0
        for sub in fp:
            if isinstance(sub, list) and len(sub) > 0 and str(sub[0]) in ("pad", "property"):
                at = _child(sub, "at")
                if at is not None:
                    at[3:] = [270]
        save_pcb(board_copy, data)

        result = _run(tools["flip_footprint"](pcb_path=board_copy, reference="C1", ctx=None))
        assert "error" not in result, result

        fp = find_footprint(load_pcb(board_copy), "C1")
        assert get_fp_layer(fp) == "B.Cu"
        at = _child(_property(fp, "Reference"), "at")
        assert (float(at[1]), float(at[2]), float(at[3])) == (50.0, -10.0, 90.0)
        assert _justify_tokens(_property(fp, "Reference")) == ["mirror"]
        assert get_fp_at(fp) == (20.0, 30.0, 180.0)
        assert _pad_ats(fp) == [(-0.5, 0.0, 270.0), (0.5, 0.0, 270.0)]

    def test_text_at_rot90_stays_level_and_gets_mirror(self, tools, board_copy):
        """C1 at rot 90 with text at 0: text -> (50, -10, 0) + mirror."""
        result = _run(tools["flip_footprint"](pcb_path=board_copy, reference="C1", ctx=None))
        assert "error" not in result, result

        fp = find_footprint(load_pcb(board_copy), "C1")
        assert get_fp_layer(fp) == "B.Cu"
        at = _child(_property(fp, "Reference"), "at")
        assert (float(at[1]), float(at[2]), float(at[3])) == (50.0, -10.0, 0.0)
        assert _justify_tokens(_property(fp, "Reference")) == ["mirror"]
        assert get_fp_at(fp) == (20.0, 30.0, 90.0)

    def test_flipped_text_query_reports_local_and_world_coords(
        self, tools, query_tools, board_copy
    ):
        """Query sees the field after a flip, with section-4 world coordinates.

        The fixture has C1 at (20, 30, 90) on F.Cu with the Reference field at
        local (50, 10).  A flip mirrors the field's local Y (10 -> -10), keeps
        the footprint rotation at (180 - 90) % 360 = 90, and moves the field
        to B.SilkS.  Section 4 at d = 90 gives x' = dx*cos90 + dy*sin90 = dy
        = -10 and y' = -dx*sin90 + dy*cos90 = -dx = -50, so the world
        position is (20 - 10, 30 - 50) = (10, -20).
        """
        result = _run(tools["flip_footprint"](pcb_path=board_copy, reference="C1", ctx=None))
        assert "error" not in result, result

        result = _run(
            query_tools["get_footprint_text"](pcb_path=board_copy, references=["C1"], ctx=None)
        )
        item = next(item for item in result["items"] if item["field"] == "Reference")
        assert item["relative_x"] == pytest.approx(50.0)
        assert item["relative_y"] == pytest.approx(-10.0)
        assert item["layer"] == "B.SilkS"
        assert item["x"] == pytest.approx(10.0)
        assert item["y"] == pytest.approx(-20.0)

    @pytest.mark.parametrize("phi", [0, 30, 45, 135, 200, 315])
    @pytest.mark.parametrize(("before", "after"), [(30, 150), (100, 80)])
    def test_text_angle_independent_of_footprint_rotation(
        self, tools, board_copy, phi, before, after
    ):
        """pcbnew: text angle flips as (180 - a) % 180 regardless of phi.

        Measured with pcbnew after forcing the text angle to 30 and 100 on a
        stored board: every footprint orientation yields 150 and 80.
        """
        from kcaa.utils.pcb_footprint_utils import set_fp_at

        data = load_pcb(board_copy)
        fp = find_footprint(data, "C1")
        set_fp_at(fp, 20.0, 30.0, phi)
        _child(_property(fp, "Reference"), "at")[3] = before
        save_pcb(board_copy, data)

        result = _run(tools["flip_footprint"](pcb_path=board_copy, reference="C1", ctx=None))
        assert "error" not in result, result

        fp = find_footprint(load_pcb(board_copy), "C1")
        ref_at = _child(_property(fp, "Reference"), "at")
        assert (float(ref_at[1]), float(ref_at[2]), float(ref_at[3])) == (
            50.0,
            -10.0,
            float(after),
        )

    def test_rotate_then_flip_updates_text_and_pad_angles(self, tools, board_copy):
        """C1 at 90 -> 45 advances mixed text/pad angles, then flips them.

        Text starts at 30 and pads at 100: both receive the -45 footprint
        delta (30 -> 345, 100 -> 55).  Flip then gives text
        (180 - 345) % 180 = 15 and pads (180 - 55) % 360 = 125.  The
        different moduli are only distinguishable with distinct input angles.
        """
        from kcaa.utils.pcb_footprint_utils import set_fp_at

        data = load_pcb(board_copy)
        fp = find_footprint(data, "C1")
        for child in fp:
            if not (isinstance(child, list) and child):
                continue
            tag = str(child[0])
            at = _child(child, "at")
            if at is None:
                continue
            if tag == "pad":
                at[3:] = [100]
            elif tag == "property" and str(child[1]) == "Reference":
                at[3:] = [30]
        set_fp_at(fp, 20.0, 30.0, 45.0)
        save_pcb(board_copy, data)

        result = _run(tools["flip_footprint"](pcb_path=board_copy, reference="C1", ctx=None))
        assert "error" not in result, result

        fp = find_footprint(load_pcb(board_copy), "C1")
        ref_at = _child(_property(fp, "Reference"), "at")
        assert (float(ref_at[1]), float(ref_at[2]), float(ref_at[3])) == (50.0, -10.0, 15.0)
        assert _pad_ats(fp) == [(-0.5, 0.0, 125.0), (0.5, 0.0, 125.0)]

    def test_existing_justify_kept_and_mirror_appended(self, tools, board_copy):
        data = load_pcb(board_copy)
        ref = _property(find_footprint(data, "C1"), "Reference")
        _child(ref, "effects").append([sexpdata.Symbol("justify"), sexpdata.Symbol("right")])
        save_pcb(board_copy, data)

        _run(tools["flip_footprint"](pcb_path=board_copy, reference="C1", ctx=None))
        ref = _property(find_footprint(load_pcb(board_copy), "C1"), "Reference")
        assert _justify_tokens(ref) == ["right", "mirror"]

        _run(tools["flip_footprint"](pcb_path=board_copy, reference="C1", ctx=None))
        ref = _property(find_footprint(load_pcb(board_copy), "C1"), "Reference")
        assert _justify_tokens(ref) == ["right"]

    @pytest.mark.parametrize("reference", ["R1", "C1"])
    def test_double_flip_restores_footprint(self, tools, board_copy, reference):
        original = sexpdata.dumps(find_footprint(load_pcb(board_copy), reference))

        _run(tools["flip_footprint"](pcb_path=board_copy, reference=reference, ctx=None))
        _run(tools["flip_footprint"](pcb_path=board_copy, reference=reference, ctx=None))

        restored = sexpdata.dumps(find_footprint(load_pcb(board_copy), reference))
        assert restored == original

    def test_double_flip_restores_orientation_not_raw_270(self, tools, board_copy):
        """Text angles are stored modulo 180: 270 -> 90 -> 90, same orientation."""
        data = load_pcb(board_copy)
        _child(_property(find_footprint(data, "C1"), "Reference"), "at")[3] = 270
        save_pcb(board_copy, data)

        _run(tools["flip_footprint"](pcb_path=board_copy, reference="C1", ctx=None))
        _run(tools["flip_footprint"](pcb_path=board_copy, reference="C1", ctx=None))

        ref = _property(find_footprint(load_pcb(board_copy), "C1"), "Reference")
        at = _child(ref, "at")
        assert (float(at[1]), float(at[2]), float(at[3])) == (50.0, 10.0, 90.0)
        assert _justify_tokens(ref) == []

    def test_fp_arc_mirrors_y_and_swaps_start_end(self):
        s = sexpdata.Symbol
        fp = [
            s("footprint"),
            "ArcTest",
            [s("layer"), "F.Cu"],
            [s("at"), 10, 20],
            [
                s("fp_arc"),
                [s("start"), 1, 2],
                [s("mid"), 3, 4],
                [s("end"), 5, 6],
                [s("layer"), "F.SilkS"],
            ],
        ]

        flip_fp_geometry(fp)

        arc = _child(fp, "fp_arc")
        assert _child(arc, "mid")[1:] == [3, -4]
        assert _child(arc, "start")[1:] == [5, -6]
        assert _child(arc, "end")[1:] == [1, -2]
        assert _child(fp, "at")[1:] == [10, 20, 180]

    def test_pad_local_geometry_mirrored(self):
        s = sexpdata.Symbol
        fp = [
            s("footprint"),
            "PadTest",
            [s("layer"), "F.Cu"],
            [s("at"), 0, 0],
            [
                s("pad"),
                "1",
                s("smd"),
                s("custom"),
                [s("at"), 0, 0],
                [s("drill"), [s("offset"), 0, 0.3]],
                [s("rect_delta"), 0.2, -0.1],
                [
                    s("primitives"),
                    [s("gr_poly"), [s("pts"), [s("xy"), 0, 0.5]]],
                    [s("gr_line"), [s("start"), 0, 0.25], [s("end"), 1, -0.75]],
                ],
            ],
        ]

        flip_fp_geometry(fp)

        pad = _child(fp, "pad")
        assert _child(pad, "at")[1:] == [0, 0, 180]
        assert _child(_child(pad, "drill"), "offset")[1:] == [0, -0.3]
        assert _child(pad, "rect_delta")[1:] == [0.2, 0.1]

        primitives = _child(pad, "primitives")
        xy = _child(_child(_child(primitives, "gr_poly"), "pts"), "xy")
        assert xy[1:] == [0, -0.5]
        line = _child(primitives, "gr_line")
        assert _child(line, "start")[1:] == [0, -0.25]
        assert _child(line, "end")[1:] == [1, 0.75]

    def test_courtyard_layers_flip_to_b_crtyd(self, tools, routing_board_copy):
        """KiCad 10 writes courtyard as F.CrtYd/B.CrtYd (not F.Courtyard)."""
        result = _run(
            tools["flip_footprint"](pcb_path=routing_board_copy, reference="R1", ctx=None)
        )
        assert "error" not in result, result

        fp = find_footprint(load_pcb(routing_board_copy), "R1")
        lines = [child for child in fp if isinstance(child, list) and str(child[0]) == "fp_line"]
        assert len(lines) == 4
        assert [str(_child(line, "layer")[1]) for line in lines] == ["B.CrtYd"] * 4

    def test_inner_copper_layers_mirrored(self, tools, four_layer_board_copy):
        """A 4-layer board mirrors In1.Cu <-> In2.Cu while F.Cu <-> B.Cu."""
        s = sexpdata.Symbol
        data = load_pcb(four_layer_board_copy)
        data.append(
            [
                s("footprint"),
                "Test:THT",
                [s("layer"), "F.Cu"],
                [s("property"), "Reference", "U1"],
                [s("at"), 10, 10],
                [
                    s("pad"),
                    "1",
                    s("thru_hole"),
                    s("circle"),
                    [s("at"), 0, 0],
                    [s("size"), 1.6, 1.6],
                    [s("drill"), 0.8],
                    [s("layers"), "F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
                ],
            ]
        )
        save_pcb(four_layer_board_copy, data)
        assert get_copper_layer_count(load_pcb(four_layer_board_copy)) == 4

        result = _run(
            tools["flip_footprint"](pcb_path=four_layer_board_copy, reference="U1", ctx=None)
        )
        assert "error" not in result, result

        fp = find_footprint(load_pcb(four_layer_board_copy), "U1")
        layers = [str(entry) for entry in _child(_child(fp, "pad"), "layers")[1:]]
        assert layers == ["B.Cu", "In2.Cu", "In1.Cu", "F.Cu"]

        _run(tools["flip_footprint"](pcb_path=four_layer_board_copy, reference="U1", ctx=None))
        fp = find_footprint(load_pcb(four_layer_board_copy), "U1")
        layers = [str(entry) for entry in _child(_child(fp, "pad"), "layers")[1:]]
        assert layers == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]

    def test_renamed_copper_layers_mirror_by_stack_position(self, tools, four_layer_board_copy):
        """Renamed inner layers (GND/PWR) still mirror across the stack.

        Recognition must come from the ordered (layers ...) table, not the
        canonical In*.Cu names: a name-only count sees 2 coppers here and
        would leave GND untouched.
        """
        s = sexpdata.Symbol
        data = load_pcb(four_layer_board_copy)
        renamed = []
        for entry in _child(data, "layers")[1:]:
            if isinstance(entry, list) and len(entry) > 1:
                name = str(entry[1])
                if name == "In1.Cu":
                    entry[1] = "GND"
                    renamed.append("GND")
                elif name == "In2.Cu":
                    entry[1] = "PWR"
                    renamed.append("PWR")
        assert renamed == ["GND", "PWR"]

        data.append(
            [
                s("footprint"),
                "Test:THT",
                [s("layer"), "F.Cu"],
                [s("property"), "Reference", "U2"],
                [s("at"), 10, 10],
                [
                    s("pad"),
                    "1",
                    s("thru_hole"),
                    s("circle"),
                    [s("at"), 0, 0],
                    [s("size"), 1.6, 1.6],
                    [s("drill"), 0.8],
                    [s("layers"), "F.Cu", "GND", "B.Cu"],
                ],
            ]
        )
        save_pcb(four_layer_board_copy, data)
        assert get_copper_layer_count(load_pcb(four_layer_board_copy)) == 4

        result = _run(
            tools["flip_footprint"](pcb_path=four_layer_board_copy, reference="U2", ctx=None)
        )
        assert "error" not in result, result

        fp = find_footprint(load_pcb(four_layer_board_copy), "U2")
        layers = [str(entry) for entry in _child(_child(fp, "pad"), "layers")[1:]]
        assert layers == ["B.Cu", "PWR", "F.Cu"]

    def test_collision_check_uses_flipped_rotation(self, tools, tmp_path):
        """Flipping A moves its one-sided courtyard to the other side of the origin.

        A is on F.Cu at (0, 0) rot 0 with a courtyard spanning local
        x 0..10, y 0..2.  B on B.Cu covers world x -5.5..-4.5, y 0.5..1.5.
        Before the flip A covers x 0..10 and misses B.  After the flip the
        courtyard is mirrored (y 0..-2) and rolled to rot 180, so A covers
        x -10..0 and overlaps B.  Using either the old rotation or the old
        geometry would miss the overlap and wrongly allow the flip.
        """
        s = sexpdata.Symbol

        def box(ref, layer, x, y, start, end):
            return [
                s("footprint"),
                "Test:Box",
                [s("layer"), layer],
                [s("property"), "Reference", ref],
                [s("at"), x, y],
                [
                    s("fp_rect"),
                    [s("start"), *start],
                    [s("end"), *end],
                    [s("layer"), "F.Courtyard"],
                ],
            ]

        board_path = str(tmp_path / "collision.kicad_pcb")
        save_pcb(
            board_path,
            [
                s("kicad_pcb"),
                [s("version"), 20260206],
                box("A", "F.Cu", 0, 0, (0, 0), (10, 2)),
                box("B", "B.Cu", -5, 1, (-0.5, -0.5), (0.5, 0.5)),
            ],
        )

        result = _run(tools["flip_footprint"](pcb_path=board_path, reference="A", ctx=None))

        assert "error" in result
        assert result["overlapping_with"] == ["B"]
        fp = find_footprint(load_pcb(board_path), "A")
        assert get_fp_layer(fp) == "F.Cu"
        assert get_fp_at(fp) == (0.0, 0.0, 0.0)


class TestAlignFootprints:
    def test_align_y_to_mean(self, tools, board_with_outline_copy):
        from kcaa.utils.pcb_footprint_utils import set_fp_at
        from kcaa.utils.pcb_sexp_utils import save_pcb

        data = load_pcb(board_with_outline_copy)
        fp = find_footprint(data, "R3")
        ox, oy, rot = get_fp_at(fp)
        set_fp_at(fp, ox, 30.0, rot)
        save_pcb(board_with_outline_copy, data)

        result = _run(
            tools["align_footprints"](
                pcb_path=board_with_outline_copy,
                references=["R1", "R2", "R3"],
                axis="y",
                coordinate=None,
                ctx=None,
            )
        )
        assert "error" not in result
        expected_mean = (20.0 + 20.0 + 30.0) / 3.0
        assert result["target_coordinate"] == pytest.approx(expected_mean, abs=1e-4)
        data2 = load_pcb(board_with_outline_copy)
        for ref in ("R1", "R2", "R3"):
            _, py, _ = get_fp_at(find_footprint(data2, ref))
            assert py == pytest.approx(expected_mean, abs=1e-4)

    def test_align_y_to_explicit_coordinate(self, tools, board_with_outline_copy):
        result = _run(
            tools["align_footprints"](
                pcb_path=board_with_outline_copy,
                references=["R1", "R2"],
                axis="y",
                coordinate=25.0,
                ctx=None,
            )
        )
        assert "error" not in result
        for entry in result["aligned"]:
            assert entry["new_y"] == pytest.approx(25.0)

    def test_align_x_to_explicit(self, tools, board_with_outline_copy):
        from kcaa.utils.pcb_footprint_utils import set_fp_at
        from kcaa.utils.pcb_sexp_utils import save_pcb

        data = load_pcb(board_with_outline_copy)
        fp = find_footprint(data, "R3")
        ox, _, rot = get_fp_at(fp)
        set_fp_at(fp, ox, 30.0, rot)
        save_pcb(board_with_outline_copy, data)

        result = _run(
            tools["align_footprints"](
                pcb_path=board_with_outline_copy,
                references=["R1", "R3"],
                axis="x",
                coordinate=15.0,
                ctx=None,
            )
        )
        assert "error" not in result
        for entry in result["aligned"]:
            assert entry["new_x"] == pytest.approx(15.0)

    def test_not_found_listed(self, tools, board_with_outline_copy):
        result = _run(
            tools["align_footprints"](
                pcb_path=board_with_outline_copy,
                references=["R1", "NOTHERE"],
                axis="y",
                coordinate=20.0,
                ctx=None,
            )
        )
        assert "NOTHERE" in result["not_found"]

    def test_invalid_axis_rejected(self, tools, board_with_outline_copy):
        result = _run(
            tools["align_footprints"](
                pcb_path=board_with_outline_copy,
                references=["R1"],
                axis="z",
                coordinate=None,
                ctx=None,
            )
        )
        assert "error" in result

    def test_backup_created(self, tools, board_with_outline_copy):
        _run(
            tools["align_footprints"](
                pcb_path=board_with_outline_copy,
                references=["R1", "R2"],
                axis="y",
                coordinate=20.0,
                ctx=None,
            )
        )
        assert os.path.exists(board_with_outline_copy + ".bak")


class TestDistributeFootprints:
    def test_three_footprints_evenly_spaced(self, tools, board_with_outline_copy):
        from kcaa.utils.pcb_footprint_utils import set_fp_at
        from kcaa.utils.pcb_sexp_utils import save_pcb

        data = load_pcb(board_with_outline_copy)
        for ref, new_x in (("R2", 12.0), ("R3", 30.0)):
            fp = find_footprint(data, ref)
            ox, oy, rot = get_fp_at(fp)
            set_fp_at(fp, new_x, oy, rot)
        save_pcb(board_with_outline_copy, data)

        result = _run(
            tools["distribute_footprints"](
                pcb_path=board_with_outline_copy,
                references=["R1", "R2", "R3"],
                axis="x",
                ctx=None,
            )
        )
        assert "error" not in result
        assert result["spacing_mm"] == pytest.approx(10.0)
        new_xs = {e["reference"]: e["new_x"] for e in result["distributed"]}
        assert new_xs["R1"] == pytest.approx(10.0)
        assert new_xs["R2"] == pytest.approx(20.0)
        assert new_xs["R3"] == pytest.approx(30.0)
        data2 = load_pcb(board_with_outline_copy)
        px, _, _ = get_fp_at(find_footprint(data2, "R2"))
        assert px == pytest.approx(20.0)

    def test_two_refs_unchanged(self, tools, board_with_outline_copy):
        result = _run(
            tools["distribute_footprints"](
                pcb_path=board_with_outline_copy, references=["R1", "R2"], axis="x", ctx=None
            )
        )
        assert "error" not in result
        assert result["spacing_mm"] == pytest.approx(20.0)

    def test_invalid_axis_rejected(self, tools, board_with_outline_copy):
        result = _run(
            tools["distribute_footprints"](
                pcb_path=board_with_outline_copy, references=["R1", "R2"], axis="z", ctx=None
            )
        )
        assert "error" in result

    def test_too_few_refs_rejected(self, tools, board_with_outline_copy):
        result = _run(
            tools["distribute_footprints"](
                pcb_path=board_with_outline_copy, references=["R1"], axis="x", ctx=None
            )
        )
        assert "error" in result


class TestMoveFootprintsByDelta:
    def test_moves_by_delta(self, tools, board_with_outline_copy):
        result = _run(
            tools["move_footprints_by_delta"](
                pcb_path=board_with_outline_copy,
                references=["R1", "R2"],
                dx=5.0,
                dy=-3.0,
                ctx=None,
            )
        )
        assert "error" not in result
        moves = {e["reference"]: e for e in result["moved"]}
        assert moves["R1"]["new_x"] == pytest.approx(15.0)
        assert moves["R1"]["new_y"] == pytest.approx(17.0)
        assert moves["R2"]["new_x"] == pytest.approx(35.0)

    def test_zero_delta_rejected(self, tools, board_with_outline_copy):
        result = _run(
            tools["move_footprints_by_delta"](
                pcb_path=board_with_outline_copy, references=["R1"], dx=0.0, dy=0.0, ctx=None
            )
        )
        assert "error" in result

    def test_empty_refs_rejected(self, tools, board_with_outline_copy):
        result = _run(
            tools["move_footprints_by_delta"](
                pcb_path=board_with_outline_copy, references=[], dx=1.0, dy=0.0, ctx=None
            )
        )
        assert "error" in result

    def test_not_found_listed(self, tools, board_with_outline_copy):
        result = _run(
            tools["move_footprints_by_delta"](
                pcb_path=board_with_outline_copy,
                references=["R1", "MISSING"],
                dx=1.0,
                dy=0.0,
                ctx=None,
            )
        )
        assert "MISSING" in result["not_found"]
        assert len(result["moved"]) == 1

    def test_backup_created(self, tools, board_with_outline_copy):
        _run(
            tools["move_footprints_by_delta"](
                pcb_path=board_with_outline_copy, references=["R1"], dx=0.0, dy=1.0, ctx=None
            )
        )
        assert os.path.exists(board_with_outline_copy + ".bak")


class TestSideAwareCollisions:
    """Courtyard collisions only apply to footprints on the same board side.

    Fixture layout (``test_board_sides.kicad_pcb``), every courtyard is
    ``(-1.0, -0.5) .. (1.0, 0.5)``:

      R1 — F.Cu at (10, 10)
      R2 — B.Cu at (10, 10)   (overlaps R1 in XY, opposite side)
      R3 — F.Cu at (30, 10)   (same side as R1)
      R4 — B.Cu at (12.7, 10) (B-side-only obstacle next to R1)
      R5 — no layer node at (20, 10)  (unknown side; the test fixture copy
           strips the F.Cu layer KiCad writes)
    """

    def test_move_across_sides_allowed(self, tools, sides_board_copy):
        result = _run(
            tools["set_footprint_position"](
                pcb_path=sides_board_copy,
                items=[{"reference": "R1", "x": 10.5, "y": 10.0, "rotation": None}],
                ctx=None,
            )
        )
        assert "error" not in result, result
        entry = result["results"][0]
        assert entry["success"] is True
        assert entry["status"] == "placed"
        assert entry["placed_at"]["x"] == pytest.approx(10.5)
        data = load_pcb(sides_board_copy)
        x, y, _ = get_fp_at(find_footprint(data, "R1"))
        assert x == pytest.approx(10.5)
        assert y == pytest.approx(10.0)

    def test_move_same_side_rejected(self, tools, sides_board_copy, monkeypatch):
        import kcaa.tools.pcb_placement_tools as placement_tools

        monkeypatch.setattr(placement_tools, "find_nearest_free_position", lambda *a, **k: None)
        result = _run(
            tools["set_footprint_position"](
                pcb_path=sides_board_copy,
                items=[{"reference": "R1", "x": 30.0, "y": 10.0, "rotation": None}],
                ctx=None,
            )
        )
        assert result["failure_count"] == 1
        entry = result["results"][0]
        assert "error" in entry
        assert entry["proposed_position_overlaps"] == ["R3"]
        data = load_pcb(sides_board_copy)
        x, y, _ = get_fp_at(find_footprint(data, "R1"))
        assert x == pytest.approx(10.0)
        assert y == pytest.approx(10.0)

    def test_flip_to_occupied_side_rejected(self, tools, sides_board_copy):
        result = _run(tools["flip_footprint"](pcb_path=sides_board_copy, reference="R1", ctx=None))
        assert "error" in result
        assert result["overlapping_with"] == ["R2"]
        data = load_pcb(sides_board_copy)
        assert get_fp_layer(find_footprint(data, "R1")) == "F.Cu"

    def test_flip_to_clear_side_succeeds(self, tools, sides_board_copy):
        result = _run(tools["flip_footprint"](pcb_path=sides_board_copy, reference="R3", ctx=None))
        assert "error" not in result, result
        data = load_pcb(sides_board_copy)
        assert get_fp_layer(find_footprint(data, "R3")) == "B.Cu"

    def test_flip_back_to_front_rejected(self, tools, sides_board_copy):
        result = _run(tools["flip_footprint"](pcb_path=sides_board_copy, reference="R2", ctx=None))
        assert "error" in result
        assert result["overlapping_with"] == ["R1"]
        data = load_pcb(sides_board_copy)
        assert get_fp_layer(find_footprint(data, "R2")) == "B.Cu"

    def test_align_cross_side_overlap_not_flagged(self, tools, sides_board_copy):
        result = _run(
            tools["align_footprints"](
                pcb_path=sides_board_copy,
                references=["R2", "R3"],
                axis="x",
                coordinate=30.0,
                ctx=None,
            )
        )
        assert "error" not in result, result
        new_xs = {entry["reference"]: entry["new_x"] for entry in result["aligned"]}
        assert new_xs["R2"] == pytest.approx(30.0)
        data = load_pcb(sides_board_copy)
        assert get_fp_at(find_footprint(data, "R2"))[0] == pytest.approx(30.0)

    def test_align_same_side_overlap_flagged(self, tools, sides_board_copy):
        result = _run(
            tools["align_footprints"](
                pcb_path=sides_board_copy,
                references=["R1", "R3"],
                axis="x",
                coordinate=30.0,
                ctx=None,
            )
        )
        assert "error" in result
        flagged = {c["ref"]: c["overlapping_with"] for c in result["collisions"]}
        assert flagged["R1"] == ["R3"]
        assert flagged["R3"] == ["R1"]
        data = load_pcb(sides_board_copy)
        assert get_fp_at(find_footprint(data, "R1"))[0] == pytest.approx(10.0)

    def test_nearest_free_position_ignores_opposite_side(self, sides_board_copy):
        from kcaa.tools.pcb_placement_helpers import find_nearest_free_position

        data = load_pcb(sides_board_copy)
        # R2 is on B.Cu; R1 (F.Cu) sits exactly on the target but must not
        # push the search away.
        assert find_nearest_free_position(data, "R2", 10.0, 10.0, 0.0) == (
            pytest.approx(10.16),
            pytest.approx(10.16),
        )

    def test_nearest_free_position_still_blocked_by_unknown_side(self, sides_board_copy):
        from kcaa.tools.pcb_placement_helpers import find_nearest_free_position

        data = load_pcb(sides_board_copy)
        # R5 has no layer node; the conservative rule keeps it blocking R1.
        free = find_nearest_free_position(data, "R1", 20.0, 10.0, 0.0)
        assert free is not None
        x, y = free
        assert not (x - 1.0 < 21.0 and x + 1.0 > 19.0 and y - 0.5 < 10.5 and y + 0.5 > 9.5)

    def test_unknown_layer_still_collides(self, tools, sides_board_copy, monkeypatch):
        import kcaa.tools.pcb_placement_tools as placement_tools

        monkeypatch.setattr(placement_tools, "find_nearest_free_position", lambda *a, **k: None)
        result = _run(
            tools["set_footprint_position"](
                pcb_path=sides_board_copy,
                items=[{"reference": "R1", "x": 20.0, "y": 10.0, "rotation": None}],
                ctx=None,
            )
        )
        assert result["failure_count"] == 1
        entry = result["results"][0]
        assert "error" in entry
        assert entry["proposed_position_overlaps"] == ["R5"]

    def test_find_free_pcb_area_ignores_opposite_side(self, helper_tools, sides_board_copy):
        result = _run(
            helper_tools["find_free_pcb_area"](
                pcb_path=sides_board_copy,
                footprint_ref="R2",
                prefer_near_ref="R1",
                margin=0.0,
                max_candidates=5,
                ctx=None,
            )
        )
        assert "candidates" in result, result
        first = result["candidates"][0]
        assert first["x"] == pytest.approx(10.16)
        assert first["y"] == pytest.approx(10.16)
        # The candidate really does sit on top of R1 (opposite side).
        assert first["x"] - 1.0 < 11.0 and first["x"] + 1.0 > 9.0
        assert first["y"] - 0.5 < 10.5 and first["y"] + 0.5 > 9.5

    def test_find_free_pcb_area_without_ref_blocks_both_sides(self, helper_tools, sides_board_copy):
        result = _run(
            helper_tools["find_free_pcb_area"](
                pcb_path=sides_board_copy,
                width=2.0,
                height=1.0,
                prefer_near_ref="R1",
                margin=0.0,
                max_candidates=200,
                ctx=None,
            )
        )
        assert result["candidates"], result
        for cand in result["candidates"]:
            # R1 is F.Cu, R4 is B.Cu.  Without footprint_ref there is no side
            # to compare, so both must still block: a candidate at (12.7,
            # 10.16) would overlap R4 alone and only appear if the no-ref path
            # wrongly assumed the F side.
            overlaps_r1 = (
                cand["x"] - 1.0 < 11.0
                and cand["x"] + 1.0 > 9.0
                and cand["y"] - 0.5 < 10.5
                and cand["y"] + 0.5 > 9.5
            )
            assert not overlaps_r1, cand
            overlaps_r4 = (
                cand["x"] - 1.0 < 13.7
                and cand["x"] + 1.0 > 11.7
                and cand["y"] - 0.5 < 10.5
                and cand["y"] + 0.5 > 9.5
            )
            assert not overlaps_r4, cand

    def test_unknown_proposal_side_collides_with_both(self, tools, sides_board_copy, monkeypatch):
        """A layer-less proposal must not default to either real side."""
        import kcaa.tools.pcb_placement_tools as placement_tools

        monkeypatch.setattr(placement_tools, "find_nearest_free_position", lambda *a, **k: None)
        result = _run(
            tools["set_footprint_position"](
                pcb_path=sides_board_copy,
                items=[{"reference": "R5", "x": 10.0, "y": 10.0, "rotation": None}],
                ctx=None,
            )
        )
        assert result["failure_count"] == 1
        entry = result["results"][0]
        assert "error" in entry
        assert entry["proposed_position_overlaps"] == ["R1", "R2"]

    def test_legalizer_allows_opposite_side_target_overlap(self, sides_board_copy):
        """A B.Cu footprint targeted over an F.Cu courtyard is not displaced."""
        data = load_pcb(sides_board_copy)

        result = legalize_placement(data, {"R2": (10.0, 10.0)}, {"R2"})

        x, y = result.positions["R2"]
        assert abs(x - 10.0) < _GRID_TOLERANCE
        assert abs(y - 10.0) < _GRID_TOLERANCE

    def test_legalizer_relocates_same_side_target_overlap(self, sides_board_copy):
        """An F.Cu footprint targeted onto an F.Cu courtyard is moved clear."""
        data = load_pcb(sides_board_copy)

        result = legalize_placement(data, {"R1": (30.0, 10.0)}, {"R1"})

        x, y = result.positions["R1"]
        assert math.hypot(x - 30.0, y - 10.0) > 1.0
        placed = load_pcb(sides_board_copy)
        apply_positions(placed, result.positions)
        bboxes = {b["ref"]: b for b in _get_all_footprint_bboxes(placed)}
        assert not _bboxes_overlap(bboxes["R1"], bboxes["R3"])

    def test_legalizer_separates_two_same_side_targets(self, sides_board_copy):
        """The replacement for the push-shove cross-check: both moves stay legal.

        The retired push-shove path could accept two pushed footprints that
        overlapped each other.  The legalizer places movable footprints one at
        a time against the already-placed set, so a same-side pair targeted at
        the same point cannot overlap.
        """
        data = load_pcb(sides_board_copy)

        result = legalize_placement(data, {"R1": (30.0, 10.0), "R3": (30.0, 10.0)}, {"R1", "R3"})

        placed = load_pcb(sides_board_copy)
        apply_positions(placed, result.positions)
        bboxes = {b["ref"]: b for b in _get_all_footprint_bboxes(placed)}
        assert not _bboxes_overlap(bboxes["R1"], bboxes["R3"])
        assert result.positions["R1"] != result.positions["R3"]


class TestFootprintTextAngleTracksRotation:
    """KiCad 10 stores footprint text angles that advance by the same delta.

    The position of a field is footprint-local, but its ``at`` angle is
    absolute; rotating the footprint therefore rotates its text by +delta,
    exactly like a pad.  Regression for #380's PCB half.
    """

    @staticmethod
    def _reference_angle(path: str, reference: str) -> tuple[float, float]:
        fp = find_footprint(load_pcb(path), reference)
        ref_at = _child(_property(fp, "Reference"), "at")
        return get_fp_at(fp)[2], float(ref_at[3])

    def test_set_fp_at_45_serializes_text_angle_equal_to_footprint(self, board_copy):
        from kcaa.utils.pcb_footprint_utils import set_fp_at

        data = load_pcb(board_copy)
        set_fp_at(find_footprint(data, "R1"), 10.0, 20.0, 45.0)
        save_pcb(board_copy, data)

        fp_rot, ref_rot = self._reference_angle(board_copy, "R1")
        assert fp_rot == 45.0
        assert ref_rot == 45.0
        assert _pad_ats(find_footprint(load_pcb(board_copy), "R1")) == [
            (-0.5, 0.0, 45.0),
            (0.5, 0.0, 45.0),
        ]

    def test_set_fp_at_90_serializes_text_angle_equal_to_footprint(self, board_copy):
        from kcaa.utils.pcb_footprint_utils import set_fp_at

        data = load_pcb(board_copy)
        set_fp_at(find_footprint(data, "R1"), 10.0, 20.0, 90.0)
        save_pcb(board_copy, data)

        fp_rot, ref_rot = self._reference_angle(board_copy, "R1")
        assert fp_rot == 90.0
        assert ref_rot == 90.0

    def test_mixed_text_and_pad_angles_advance_independently(self, board_copy):
        """Text and pads each add +delta to their own starting angle."""
        from kcaa.utils.pcb_footprint_utils import set_fp_at

        data = load_pcb(board_copy)
        fp = find_footprint(data, "R1")
        _child(_property(fp, "Reference"), "at")[3:] = [30]
        for child in fp:
            if isinstance(child, list) and child and str(child[0]) == "pad":
                _child(child, "at")[3:] = [100]
        set_fp_at(fp, 10.0, 20.0, 45.0)
        save_pcb(board_copy, data)

        fp = find_footprint(load_pcb(board_copy), "R1")
        ref_at = _child(_property(fp, "Reference"), "at")
        assert float(ref_at[3]) == 75.0
        assert _pad_ats(fp) == [(-0.5, 0.0, 145.0), (0.5, 0.0, 145.0)]

    def test_successive_rotations_accumulate_text_angle(self, board_copy):
        from kcaa.utils.pcb_footprint_utils import set_fp_at

        for rotation in (45.0, 90.0, 135.0):
            data = load_pcb(board_copy)
            set_fp_at(find_footprint(data, "R1"), 10.0, 20.0, rotation)
            save_pcb(board_copy, data)

        fp_rot, ref_rot = self._reference_angle(board_copy, "R1")
        assert fp_rot == 135.0
        assert ref_rot == 135.0
