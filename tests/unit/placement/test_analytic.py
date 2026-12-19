"""Tests for the global analytic placement solver.

The benchmark fixture is a verbatim extract of a real board; see
``fixtures/README.md`` for provenance.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import sexpdata

from kcaa.placement.analytic import (
    _build_cells,
    _Problem,
    apply_positions,
    solve_analytic_placement,
)
from kcaa.placement.objective import ObjectiveWeights, decap_pairs
from kcaa.placement.planner import plan_placement
from kcaa.tools.pcb_placement_helpers import (
    _classify_footprint,
    _get_board_bounds_or_fallback,
)
from kcaa.utils.pcb_footprint_utils import get_fp_at, get_fp_property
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


def _footprint_node(data: list, reference: str) -> list:
    for node in data:
        if isinstance(node, list) and node and _sym(node[0]) == "footprint":
            if (get_fp_property(node, "Reference") or "") == reference:
                return node
    raise AssertionError(f"fixture has no footprint {reference!r}")


def test_smooth_objective_and_decap_term_decrease(plan) -> None:
    """The solve must decrease its own smooth objective and the decap term."""
    analytic = plan.analytic

    assert analytic.iterations > 0
    assert analytic.smooth_objective < analytic.smooth_objective_initial
    assert analytic.decap_distance_initial is not None
    assert analytic.decap_distance is not None
    assert analytic.decap_distance <= analytic.decap_distance_initial


def test_density_energy_decreases_when_it_is_the_only_field_term(board: list) -> None:
    """The electrostatic surrogate still descends on its own density energy.

    With the default weights the decap spring can win the trade on this dense
    real board: capacitors move into IC neighbourhoods, raising the courtyard
    area fraction slightly, while the smooth objective falls.  ``F`` does not
    promise every component falls.  With the decap weight at zero the density
    field is the only non-wirelength term and must decrease.
    """
    result = solve_analytic_placement(
        board,
        iterations=ITERATIONS,
        weights=ObjectiveWeights(decap=0.0),
    )

    assert result.density_energy < result.density_energy_initial


def test_solve_is_deterministic(board: list) -> None:
    """Two identical solves return identical positions."""
    first = solve_analytic_placement(board, iterations=10)
    second = solve_analytic_placement(board, iterations=10)

    assert first.positions == second.positions
    assert first.movable == second.movable


def test_locked_footprint_is_never_moved(board: list) -> None:
    """A ``(locked yes)`` footprint is excluded and keeps its exact anchor."""
    data = load_pcb(str(FIXTURE))
    candidate = next(cell for cell in _build_cells(data) if cell.movable)
    node = _footprint_node(data, candidate.reference)
    node.append([sexpdata.Symbol("locked"), sexpdata.Symbol("yes")])

    locked_plan = plan_placement(data, iterations=10)

    assert candidate.reference not in locked_plan.movable
    assert locked_plan.positions[candidate.reference] == (candidate.x, candidate.y)


def test_locked_refs_parameter_pins_an_unflagged_footprint(board: list) -> None:
    """``locked_refs`` pins a reference that carries no KiCad ``locked`` flag."""
    cell = next(cell for cell in _build_cells(board) if cell.movable)

    locked_plan = plan_placement(board, iterations=10, locked_refs=[cell.reference])

    assert cell.reference not in locked_plan.movable
    assert locked_plan.positions[cell.reference] == (cell.x, cell.y)


def test_unknown_locked_ref_is_rejected(board: list) -> None:
    """An unknown ``locked_refs`` entry is an error, not silently ignored."""
    with pytest.raises(ValueError, match="locked_refs names unknown footprint"):
        plan_placement(board, iterations=1, locked_refs=["NO_SUCH_REF"])


def test_anchor_and_semi_fixed_tiers_do_not_move(plan, board: list) -> None:
    """Tier 1/2 footprints keep their exact original positions."""
    for node in board:
        if not (isinstance(node, list) and node and _sym(node[0]) == "footprint"):
            continue
        reference = get_fp_property(node, "Reference") or ""
        pad_count = sum(1 for sub in node if isinstance(sub, list) and _sym(sub[0]) == "pad")
        value = get_fp_property(node, "Value") or ""
        if _classify_footprint(reference, pad_count, value) >= 3:
            continue
        x, y, _ = get_fp_at(node)
        assert plan.positions[reference] == (x, y), reference
        assert reference not in plan.movable


def test_density_gradient_points_away_from_crowding(board: list) -> None:
    """The electrostatic gradient is a descent direction for the density energy.

    One movable cell is stepped along ``-grad``; its energy must fall.  This
    pins the sign of the Poisson/field convention, which is easy to invert.
    """
    problem = _Problem(
        _build_cells(board),
        _get_board_bounds_or_fallback(board),
        decap_pairs(board),
    )
    pos = problem.x0.copy()
    energy, grad = problem.density(pos, with_gradient=True)
    movable = [i for i, cell in enumerate(problem.cells) if cell.movable]
    index = max(movable, key=lambda i: abs(grad[i, 0]))
    # Half a density bin: enough to cross a bin edge, small enough to stay local.
    step = 1.0
    moved = pos.copy()
    moved[index, 0] -= step
    energy_after, _ = problem.density(moved, with_gradient=False)

    assert grad[index, 0] != 0.0
    assert energy_after < energy


def test_apply_positions_writes_only_given_references() -> None:
    """``apply_positions`` moves named footprints and leaves rotations intact."""
    data = load_pcb(str(FIXTURE))
    reference = next(cell.reference for cell in _build_cells(data) if cell.movable)
    node = _footprint_node(data, reference)
    old_x, old_y, rotation = get_fp_at(node)

    apply_positions(data, {reference: (old_x + 1.0, old_y + 2.0)})

    new_x, new_y, new_rotation = get_fp_at(node)
    assert (new_x, new_y) == (old_x + 1.0, old_y + 2.0)
    assert new_rotation == rotation
