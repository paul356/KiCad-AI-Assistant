"""Caliber tests for the shared courtyard-area density (issue #433).

The density metric was a component count per 5 mm cell.  It is now the
courtyard **area fraction** of a cell, computed by exactly one implementation
(:func:`kcaa.placement.objective.accumulate_courtyard_area`) that the
electrostatic solver also uses.  These tests pin the new arithmetic and the
one-implementation property; the older per-module tests pin the surrounding
behaviour.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import sexpdata

from kcaa.placement.analytic import _build_cells, _Problem
from kcaa.placement.objective import (
    DENSITY_GRID_MM,
    ObjectiveBaseline,
    ObjectiveWeights,
    PlacementObjective,
    accumulate_courtyard_area,
    decap_pairs,
    peak_density,
)
from kcaa.tools.pcb_placement_helpers import (
    _get_all_footprint_bboxes,
    _get_board_bounds_or_fallback,
)
from kcaa.utils.pcb_sexp_utils import load_pcb

FIXTURE = Path(__file__).parent / "fixtures" / "board_mozc_dial.kicad_pcb"


def _footprint(ref: str, x: float, y: float, width: float, height: float) -> str:
    """An F.Cu footprint with a rectangular courtyard of the given size."""
    half_w = width / 2.0
    half_h = height / 2.0
    return (
        f'(footprint "Test:{ref}"\n'
        '  (layer "F.Cu")\n'
        f"  (at {x} {y})\n"
        f'  (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))\n'
        f"  (fp_rect (start {-half_w} {-half_h}) (end {half_w} {half_h})\n"
        '    (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))\n'
        ")"
    )


def _board_text(width: float, height: float, footprints: list[str]) -> str:
    """A rectangular board with a deterministic Edge.Cuts outline."""
    body = "\n".join(footprints)
    return (
        "(kicad_pcb\n"
        '  (version 20260206) (generator "pcbnew") (generator_version "10.0")\n'
        '  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))\n'
        f"  (gr_rect (start 0 0) (end {width} {height})\n"
        '    (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))\n'
        f"{body}\n"
        ")"
    )


def _board(width: float, height: float, footprints: list[str]) -> list[Any]:
    return sexpdata.loads(_board_text(width, height, footprints))


def _clip_area(
    bbox: dict[str, Any], min_x: float, min_y: float, max_x: float, max_y: float
) -> float:
    width = min(bbox["max_x"], max_x) - max(bbox["min_x"], min_x)
    height = min(bbox["max_y"], max_y) - max(bbox["min_y"], min_y)
    return max(0.0, width) * max(0.0, height)


class _MockMCP:
    """Minimal FastMCP stand-in that captures ``@mcp.tool()`` functions."""

    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def score_placement():
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools["score_placement"]


def test_count_and_area_calibers_diverge_on_package_size() -> None:
    """One 4x4 part outranks eight 0402-class parts, the reverse of a count.

    Board 10 x 5 mm -> two 5 mm cells.  Everything sits in cell (0, 0):

    - one footprint with a 4.0 x 4.0 courtyard: area 16 mm^2 -> 16/25;
    - eight footprints with 1.0 x 0.6 courtyards: area 4.8 mm^2 -> 4.8/25.

    The count caliber prefers (b) (8 > 1); area fraction prefers (a)
    (0.64 > 0.192).  Both boards place every footprint inside the same cell
    and none of the small courtyards overlap.
    """
    one_big = _board(10.0, 5.0, [_footprint("U1", 2.5, 2.5, 4.0, 4.0)])
    eight_small = _board(
        10.0,
        5.0,
        [
            _footprint(f"R{row}{column}", 0.7 + 1.2 * column, 0.5 + 0.9 * row, 1.0, 0.6)
            for row in range(2)
            for column in range(4)
        ],
    )

    big = peak_density(one_big)
    small = peak_density(eight_small)

    assert big.peak_component_count == 1
    assert small.peak_component_count == 8
    assert big.peak == pytest.approx(16.0 / 25.0, abs=1e-12)
    assert small.peak == pytest.approx(4.8 / 25.0, abs=1e-12)

    # The two calibers rank these placements in opposite orders.
    assert small.peak_component_count > big.peak_component_count
    assert big.peak > small.peak


def test_mean_is_over_all_cells_and_ties_break_lexicographically() -> None:
    """Mean averages every cell; equal peaks resolve to smallest (ix, iy).

    Board 10 x 10 mm -> four 5 mm cells (25 mm^2 each).  Two 2.5 x 2.5
    courtyards (6.25 mm^2 = 0.25 fraction) sit in cells (0, 1) and (1, 0).
    The mean is 0.5 / 4 = 0.125 over all cells, not 0.25 over occupied cells.
    Both peaks tie at 0.25; lexicographic (ix, iy) order picks (0, 1) over
    (1, 0), i.e. hotspot (2.5, 7.5), whereas a row-major scan would pick
    (1, 0) = (7.5, 2.5).
    """
    board = _board(
        10.0,
        10.0,
        [
            _footprint("R1", 1.25, 6.25, 2.5, 2.5),
            _footprint("R2", 6.25, 1.25, 2.5, 2.5),
        ],
    )

    density = peak_density(board)

    assert density.peak == pytest.approx(6.25 / 25.0, abs=1e-12)
    assert density.mean == pytest.approx(0.5 / 4.0, abs=1e-12)
    assert density.hotspot_x == pytest.approx(2.5)
    assert density.hotspot_y == pytest.approx(7.5)


def test_courtyard_area_outside_the_grid_is_clipped() -> None:
    """Only the part of a courtyard inside the grid is counted.

    Board 10 x 5 mm -> cells x 0..5 and 5..10.  A 4 x 2 courtyard centred at
    x = 9.5 spans 7.5..11.5, so 1.5 mm of its width lies past the grid edge:
    covered area 2.5 x 2.0 = 5 mm^2 -> peak 5/25 and mean 5/50.
    """
    board = _board(10.0, 5.0, [_footprint("R1", 9.5, 2.5, 4.0, 2.0)])

    density = peak_density(board)

    assert density.peak == pytest.approx(5.0 / 25.0, abs=1e-12)
    assert density.mean == pytest.approx(5.0 / 50.0, abs=1e-12)


def test_analytic_occupancy_equals_the_shared_grid_accumulator() -> None:
    """The solver's bin field is the shared accumulator, not a second copy.

    Board 9 x 7 mm -> analytic bins of 9/5 = 1.8 mm by 7/4 = 1.75 mm, so the
    comparison exercises non-square, non-integer bins.  Rebuilding the same
    boxes through :func:`accumulate_courtyard_area` must reproduce the
    solver's occupancy to machine precision.
    """
    board = _board(
        9.0,
        7.0,
        [
            _footprint("U1", 2.0, 2.0, 3.0, 2.0),
            _footprint("R1", 7.5, 5.0, 1.0, 0.6),
        ],
    )
    problem = _Problem(
        _build_cells(board),
        _get_board_bounds_or_fallback(board),
        decap_pairs(board),
    )
    pos = problem.x0
    expected = np.zeros((problem.ny, problem.nx), dtype=float)
    for index, cell in enumerate(problem.cells):
        if cell.bbox_off is None:
            continue
        min_x = pos[index, 0] + cell.bbox_off[0]
        min_y = pos[index, 1] + cell.bbox_off[1]
        max_x = pos[index, 0] + cell.bbox_off[2]
        max_y = pos[index, 1] + cell.bbox_off[3]
        accumulate_courtyard_area(
            expected,
            (min_x, min_y, max_x, max_y),
            problem.bounds["min_x"],
            problem.bounds["min_y"],
            problem.bin_w,
            problem.bin_h,
        )

    actual = problem.occupancy(pos)

    np.testing.assert_allclose(actual, expected, rtol=0.0, atol=1e-12)
    assert actual.shape == (problem.ny, problem.nx)


def test_area_conservation_on_the_real_board() -> None:
    """Both grids measure the same physical quantity: courtyard area.

    On ``board_mozc_dial`` the 5 mm reporting grid totals the courtyard area
    clipped to the grid, and the analytic bins total the area clipped to the
    board outline.  The grid has up to one 5 mm cell of slack beyond the
    outline (98 x 71 mm board -> 20 x 15 cells = 100 x 75 mm); the J301
    connector's 1.069 mm overhang past x = 116 falls in that slack, so the
    two totals differ by exactly that overhang -- and by the J201 top
    overhang, which both grids clip.
    """
    data = load_pcb(str(FIXTURE))
    bounds = _get_board_bounds_or_fallback(data)
    bboxes = _get_all_footprint_bboxes(data)

    width = bounds["max_x"] - bounds["min_x"]
    height = bounds["max_y"] - bounds["min_y"]
    nx = max(1, int(np.ceil(width / DENSITY_GRID_MM)))
    ny = max(1, int(np.ceil(height / DENSITY_GRID_MM)))
    grid: list[list[float]] = [[0.0] * nx for _ in range(ny)]
    for bbox in bboxes:
        accumulate_courtyard_area(
            grid,
            (bbox["min_x"], bbox["min_y"], bbox["max_x"], bbox["max_y"]),
            bounds["min_x"],
            bounds["min_y"],
            DENSITY_GRID_MM,
            DENSITY_GRID_MM,
        )
    grid_area = sum(sum(row) for row in grid)

    problem = _Problem(_build_cells(data), bounds, decap_pairs(data))
    analytic_area = float(problem.occupancy(problem.x0).sum())

    grid_max_x = bounds["min_x"] + nx * DENSITY_GRID_MM
    grid_max_y = bounds["min_y"] + ny * DENSITY_GRID_MM
    board_clipped = sum(
        _clip_area(bbox, bounds["min_x"], bounds["min_y"], bounds["max_x"], bounds["max_y"])
        for bbox in bboxes
    )
    grid_clipped = sum(
        _clip_area(bbox, bounds["min_x"], bounds["min_y"], grid_max_x, grid_max_y)
        for bbox in bboxes
    )
    total = sum(
        (bbox["max_x"] - bbox["min_x"]) * (bbox["max_y"] - bbox["min_y"]) for bbox in bboxes
    )

    # Conservation inside each grid, tied to the public reporting path: the
    # mean fraction times the grid area is the grid's total covered area.
    density = peak_density(data)
    assert density.mean * nx * ny * DENSITY_GRID_MM * DENSITY_GRID_MM == pytest.approx(
        grid_clipped, rel=1e-12
    )
    assert grid_area == pytest.approx(grid_clipped, rel=1e-12)
    assert analytic_area == pytest.approx(board_clipped, rel=1e-12)
    assert grid_area - analytic_area == pytest.approx(grid_clipped - board_clipped, rel=1e-12)

    # Pinned measured totals (mm^2) and the clipping deltas.
    assert total == pytest.approx(2386.6418, abs=1e-6)
    assert grid_area == pytest.approx(2384.2477, abs=1e-6)
    assert analytic_area == pytest.approx(2374.7336, abs=1e-6)
    # J201's 0.269 mm top overhang is clipped by both grids; J301's 1.069 mm
    # right overhang survives only in the reporting grid's slack.
    assert total - grid_area == pytest.approx(2.3941, abs=1e-6)
    assert grid_area - analytic_area == pytest.approx(9.5141, abs=1e-6)


def test_baseline_and_j_chain_tracks_courtyard_area(tmp_path: Path, score_placement) -> None:
    """Baseline -> evaluate -> score_placement agree on the area fraction.

    Board 20 x 5 mm -> four 5 mm cells.  Cell 0 holds a 3 x 4 courtyard
    (12 mm^2) and a 2 x 4 courtyard (8 mm^2): 20/25 = 0.8.  Moving the big
    one into empty cell 2 leaves 8/25 at the origin and 12/25 at the
    destination, so the peak falls to 0.48 and J's density term with it.
    """
    crowded_footprints = [
        _footprint("R1", 1.5, 2.5, 3.0, 4.0),
        _footprint("R2", 4.0, 2.5, 2.0, 4.0),
    ]
    moved_footprints = [
        _footprint("R1", 12.5, 2.5, 3.0, 4.0),
        _footprint("R2", 4.0, 2.5, 2.0, 4.0),
    ]
    crowded = _board(20.0, 5.0, crowded_footprints)
    moved = _board(20.0, 5.0, moved_footprints)

    baseline = ObjectiveBaseline.from_board(crowded)
    assert baseline.peak_density == pytest.approx(20.0 / 25.0, abs=1e-12)

    objective = PlacementObjective(ObjectiveWeights(), baseline)
    at_baseline = objective.evaluate(crowded)
    assert at_baseline.density_term == pytest.approx(1.0, abs=1e-12)
    # No nets and no decaps: only the density term contributes.
    assert at_baseline.j == pytest.approx(0.3, abs=1e-12)

    lower = objective.evaluate(moved)
    assert lower.peak_density == pytest.approx(12.0 / 25.0, abs=1e-12)
    assert lower.density_term == pytest.approx(0.6, abs=1e-12)
    assert lower.j < at_baseline.j

    path = tmp_path / "chain.kicad_pcb"
    path.write_text(_board_text(20.0, 5.0, moved_footprints), encoding="utf-8")
    reported = asyncio.run(score_placement(str(path), baseline=baseline.as_dict()))

    assert reported["objective_terms"]["density"] == pytest.approx(0.6, abs=1e-12)
    assert reported["objective"] == pytest.approx(0.18, abs=1e-6)


def test_empty_board_zero_density_omits_the_term() -> None:
    """No courtyard geometry -> zero metrics and an omitted (not zero) term."""
    board = _board(10.0, 5.0, [])

    density = peak_density(board)

    assert density.peak == 0.0
    assert density.mean == 0.0
    assert density.peak_component_count == 0
    assert (density.hotspot_x, density.hotspot_y) == (0.0, 0.0)

    baseline = ObjectiveBaseline.from_board(board)
    assert baseline.peak_density == 0.0
    result = PlacementObjective(ObjectiveWeights(), baseline).evaluate(board)
    assert result.density_term is None
    assert result.effective_weight_sum == 0.0
    assert result.j is None


def test_overlapping_courtyards_exceed_one_without_clamping() -> None:
    """Overlapping courtyards are illegal and show up as a fraction above 1.

    One 5 x 5 mm cell holds two fully overlapping 4 x 4 courtyards:
    32 mm^2 of courtyard in 25 mm^2 of cell -> 1.28, deliberately not clamped.
    """
    board = _board(
        5.0,
        5.0,
        [_footprint("R1", 2.5, 2.5, 4.0, 4.0), _footprint("R2", 2.5, 2.5, 4.0, 4.0)],
    )

    density = peak_density(board)

    assert density.peak == pytest.approx(32.0 / 25.0, abs=1e-12)
    assert density.peak > 1.0
    assert density.mean == pytest.approx(32.0 / 25.0, abs=1e-12)
    assert density.peak_component_count == 2
