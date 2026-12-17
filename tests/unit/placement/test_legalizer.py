"""Tests for the placement legalizer's three guarantees.

Each guarantee has its own test so a disabled check fails a distinct test.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import sexpdata

from kcaa.placement.analytic import _build_cells, apply_positions
from kcaa.placement.legalizer import PlacementLegalizationError, legalize_placement
from kcaa.placement.planner import plan_placement
from kcaa.tools.pcb_placement_helpers import (
    _GRID_MM,
    _bboxes_overlap,
    _fp_side,
    _get_all_footprint_bboxes,
    _get_board_bounds_or_fallback,
    _sides_can_collide,
)
from kcaa.utils.pcb_footprint_utils import get_fp_property
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

FIXTURE = Path(__file__).parent / "fixtures" / "board_mozc_dial.kicad_pcb"
ITERATIONS = 30


@pytest.fixture(scope="module")
def board() -> list:
    return load_pcb(str(FIXTURE))


@pytest.fixture(scope="module")
def plan(board: list):
    return plan_placement(board, iterations=ITERATIONS)


def _placed_board(plan) -> list:
    data = load_pcb(str(FIXTURE))
    apply_positions(data, plan.positions)
    return data


def _footprint_node(data: list, reference: str) -> list:
    for node in data:
        if isinstance(node, list) and node and _sym(node[0]) == "footprint":
            if (get_fp_property(node, "Reference") or "") == reference:
                return node
    raise AssertionError(f"fixture has no footprint {reference!r}")


def test_no_courtyard_overlaps_after_legalization(plan) -> None:
    """No two same-side footprint courtyards overlap in the legal placement."""
    data = _placed_board(plan)
    bboxes = _get_all_footprint_bboxes(data)

    overlaps: list[tuple[str, str]] = []
    for index, first in enumerate(bboxes):
        for second in bboxes[index + 1 :]:
            if not _sides_can_collide(_fp_side(first["layer"]), _fp_side(second["layer"])):
                continue
            if _bboxes_overlap(first, second):
                overlaps.append((first["ref"], second["ref"]))

    assert overlaps == []


def test_every_placed_footprint_is_inside_the_outline(plan) -> None:
    """Every footprint the legalizer places lies inside the Edge.Cuts bounds.

    Fixed footprints are constraints: pre-existing overhang is reported in
    ``outside_fixed`` and the footprint is not moved.
    """
    data = _placed_board(plan)
    bounds = _get_board_bounds_or_fallback(data)
    bboxes = {item["ref"]: item for item in _get_all_footprint_bboxes(data)}

    original_bounds = _get_board_bounds_or_fallback(load_pcb(str(FIXTURE)))
    expected_outside = {
        bbox["ref"]
        for bbox in _get_all_footprint_bboxes(load_pcb(str(FIXTURE)))
        if bbox["min_x"] < original_bounds["min_x"] - 1e-6
        or bbox["min_y"] < original_bounds["min_y"] - 1e-6
        or bbox["max_x"] > original_bounds["max_x"] + 1e-6
        or bbox["max_y"] > original_bounds["max_y"] + 1e-6
    }
    assert set(plan.legalization.outside_fixed) == expected_outside
    assert expected_outside  # the fixture really does have overhanging connectors

    for reference in plan.movable:
        bbox = bboxes[reference]
        assert bbox["min_x"] >= bounds["min_x"] - 1e-6, reference
        assert bbox["min_y"] >= bounds["min_y"] - 1e-6, reference
        assert bbox["max_x"] <= bounds["max_x"] + 1e-6, reference
        assert bbox["max_y"] <= bounds["max_y"] + 1e-6, reference


def test_legalizer_pulls_out_of_board_targets_inside(board: list) -> None:
    """Out-of-board targets are clamped inside the outline, not honoured as-is."""
    cells = [cell for cell in _build_cells(board) if cell.movable]
    movable = {cell.reference for cell in cells}
    targets = {cell.reference: (-50.0, 200.0) for cell in cells}

    result = legalize_placement(board, targets, movable)

    data = load_pcb(str(FIXTURE))
    apply_positions(data, result.positions)
    bounds = _get_board_bounds_or_fallback(data)
    for bbox in _get_all_footprint_bboxes(data):
        if bbox["ref"] not in movable:
            continue
        assert bbox["min_x"] >= bounds["min_x"] - 1e-6, bbox["ref"]
        assert bbox["min_y"] >= bounds["min_y"] - 1e-6, bbox["ref"]
        assert bbox["max_x"] <= bounds["max_x"] + 1e-6, bbox["ref"]
        assert bbox["max_y"] <= bounds["max_y"] + 1e-6, bbox["ref"]


def test_fixed_footprints_keep_their_positions(plan, board: list) -> None:
    """Fixed footprints (anchors, semi-fixed, locked) never move."""
    for node in board:
        if not (isinstance(node, list) and node and _sym(node[0]) == "footprint"):
            continue
        reference = get_fp_property(node, "Reference") or ""
        if reference in plan.movable:
            continue
        at = next(sub for sub in node if isinstance(sub, list) and _sym(sub[0]) == "at")
        assert plan.positions[reference] == (float(at[1]), float(at[2])), reference


def test_locked_footprint_stays_bit_identical(board: list) -> None:
    """A locked footprint is neither targeted nor moved, even when movable by tier."""
    data = load_pcb(str(FIXTURE))
    cell = next(cell for cell in _build_cells(data) if cell.movable)
    node = _footprint_node(data, cell.reference)
    node.append([sexpdata.Symbol("locked"), sexpdata.Symbol("yes")])

    locked_plan = plan_placement(data, iterations=10)

    assert cell.reference not in locked_plan.movable
    assert locked_plan.positions[cell.reference] == (cell.x, cell.y)


def test_legalizer_rejects_targets_for_fixed_footprints(board: list) -> None:
    """A target for a fixed reference is a caller bug and raises."""
    anchors = [cell.reference for cell in _build_cells(board) if not cell.movable]
    reference = anchors[0]

    with pytest.raises(ValueError, match="is fixed and cannot be targeted"):
        legalize_placement(board, {reference: (50.0, 50.0)}, set())


def test_legalizer_resolves_severe_overlap(board: list) -> None:
    """Every movable footprint piled on one target is separated legally."""
    cells = [cell for cell in _build_cells(board) if cell.movable]
    movable = {cell.reference for cell in cells}
    targets = {cell.reference: (60.0, 60.0) for cell in cells}

    result = legalize_placement(board, targets, movable)

    data = load_pcb(str(FIXTURE))
    apply_positions(data, result.positions)
    bboxes = _get_all_footprint_bboxes(data)
    bounds = _get_board_bounds_or_fallback(data)
    for index, first in enumerate(bboxes):
        if first["ref"] in movable:
            assert first["min_x"] >= bounds["min_x"] - 1e-6
            assert first["min_y"] >= bounds["min_y"] - 1e-6
            assert first["max_x"] <= bounds["max_x"] + 1e-6
            assert first["max_y"] <= bounds["max_y"] + 1e-6
        for second in bboxes[index + 1 :]:
            if _sides_can_collide(_fp_side(first["layer"]), _fp_side(second["layer"])):
                assert not _bboxes_overlap(first, second), (first["ref"], second["ref"])


def test_legalizer_raises_when_no_grid_position_is_legal(board: list) -> None:
    """An empty candidate grid raises instead of emitting an illegal board."""
    reference = next(cell.reference for cell in _build_cells(board) if cell.movable)

    with pytest.raises(PlacementLegalizationError):
        legalize_placement(
            board,
            {reference: (0.0, 0.0)},
            {reference},
            grid_mm=1000.0,
        )


def test_legalizer_rejects_movable_without_target(board: list) -> None:
    """A movable reference with no target is a ValueError, not a KeyError."""
    reference = next(cell.reference for cell in _build_cells(board) if cell.movable)

    with pytest.raises(ValueError, match="without a target"):
        legalize_placement(board, {}, {reference})


def test_edge_clamp_can_leave_a_position_off_the_global_grid(board: list) -> None:
    """The documented off-grid caveat: an edge clamp is not a global-grid snap.

    The 1.27 mm lattice is anchored at the footprint's snapped target; the
    board-edge clamp uses outline-derived bounds, so a clamped position need
    not be a multiple of the global grid.  This pins the wording in the
    module docstring and ``docs/pcb-placement.md``.
    """
    cell = next(cell for cell in _build_cells(board) if cell.movable)

    result = legalize_placement(board, {cell.reference: (-500.0, -500.0)}, {cell.reference})

    placed = load_pcb(str(FIXTURE))
    apply_positions(placed, result.positions)
    bboxes = {bbox["ref"]: bbox for bbox in _get_all_footprint_bboxes(placed)}
    bounds = _get_board_bounds_or_fallback(placed)
    bbox = bboxes[cell.reference]
    assert bbox["min_x"] >= bounds["min_x"] - 1e-6
    assert bbox["min_y"] >= bounds["min_y"] - 1e-6
    assert bbox["max_x"] <= bounds["max_x"] + 1e-6
    assert bbox["max_y"] <= bounds["max_y"] + 1e-6

    x, y = result.positions[cell.reference]
    off_grid = (
        abs(x / _GRID_MM - round(x / _GRID_MM)) > 1e-6
        or abs(y / _GRID_MM - round(y / _GRID_MM)) > 1e-6
    )
    assert off_grid, (x, y)
