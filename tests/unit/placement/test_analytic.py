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

    Decision B (issue #433 ruling), measured on ``board_mozc_dial`` with the
    default weights: the density energy rises slightly,
    ``U0 = 6837.2422 -> U = 6853.7235`` (+0.241%), while the smooth objective
    falls ``F = 1.5 -> 1.2971``.  Cause: the decap spring trades a tiny
    density rise for a much larger decap gain (mean decap-to-IC distance
    10.4424 -> 0.1456 mm before legalization).  ``F`` is a weighted sum, so one
    component may rise slightly when another dominates; that is expected, not
    a masked regression.

    With the decap weight at zero the same density path descends
    ``U 6837.2422 -> 5642.9189`` (-17.4%), which is what this test pins: the
    density machinery is healthy when it is the only non-wirelength term.
    """
    result = solve_analytic_placement(
        board,
        iterations=ITERATIONS,
        weights=ObjectiveWeights(decap=0.0),
    )

    assert result.density_energy < result.density_energy_initial


def test_density_gradient_matches_finite_differences_on_a_non_square_courtyard() -> None:
    """The electrostatic gradient is the derivative of the reported energy.

    The solver normalizes its step by ``max|grad|``, so a uniform scale error
    cancels in the descent path and cannot be caught by a descent test.  This
    central-difference check pins the absolute scale and the per-axis factor:
    with unit areal mass ``dU/dx`` is ``(phi_r - phi_l) * height``, not the
    pre-#433 unit-total-mass form ``(phi_r - phi_l) / width``.

    The movable courtyard is deliberately non-square (2.0 x 4.0 mm) and its
    edges sit on the 2 mm bin grid, so the edge-midpoint quadrature is exact
    to a few parts in 10^4.  A revert to the old ``/width``, ``/height`` form
    (a factor of the box area, 8x here) or a uniform 0.01 scale would miss
    these values by orders of magnitude.
    """
    board = sexpdata.loads(
        "(kicad_pcb\n"
        '  (version 20260206) (generator "pcbnew") (generator_version "10.0")\n'
        '  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))\n'
        "  (gr_rect (start 0 0) (end 20 20)\n"
        '    (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))\n'
        '  (footprint "Test:R1" (layer "F.Cu") (at 10 11)\n'
        '    (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))\n'
        "    (fp_rect (start -1 -2) (end 1 2)\n"
        '      (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd")))\n'
        '  (footprint "Test:R2" (layer "F.Cu") (at 16 14)\n'
        '    (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS"))\n'
        "    (fp_rect (start -2 -2) (end 2 2)\n"
        '      (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd")))\n'
        ")"
    )
    problem = _Problem(
        _build_cells(board),
        _get_board_bounds_or_fallback(board),
        decap_pairs(board),
    )
    assert problem.cells[0].bbox_off == (-1.0, -2.0, 1.0, 2.0)

    pos = problem.x0.copy()
    _, grad = problem.density(pos, with_gradient=True)
    assert grad[0, 0] != 0.0
    assert grad[0, 1] != 0.0

    epsilon = 1e-6
    for axis in (0, 1):
        plus = pos.copy()
        plus[0, axis] += epsilon
        minus = pos.copy()
        minus[0, axis] -= epsilon
        energy_plus, _ = problem.density(plus, with_gradient=False)
        energy_minus, _ = problem.density(minus, with_gradient=False)
        finite_difference = (energy_plus - energy_minus) / (2.0 * epsilon)
        # rel=1e-3 leaves a 5x margin over the measured quadrature error
        # (2.1e-4 on x, 6e-10 on y) while catching scale/axis mutants.
        assert finite_difference == pytest.approx(grad[0, axis], rel=1e-3, abs=1e-9)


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
