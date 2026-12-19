"""Non-saturated strict-density benchmark (issue #433).

``test_benchmark.py`` pins the integrated improvement on the real
``board_mozc_dial`` fixture, but that board's peak courtyard area fraction is
saturated at 1.0 by fixed footprints that each fully cover a 5 mm cell, so it
cannot assert a strict density decrease.  This synthetic board has no fixed
footprints and no decaps, so the density term is the only face of ``J`` and
the electrostatic repulsion must strictly lower the peak.  This test catches a
zeroed or sign-flipped gradient (the solver normalizes step length, so a
uniform *scale* error cancels in the descent path); absolute scale and the
per-axis factors are pinned by the finite-difference test in
``test_analytic.py``.

The fixtures are built as S-expression trees, like the other synthetic
placement fixtures.  Each movable footprint carries two coincident pads on a
private net: the solver divides its smooth objective by the initial
log-sum-exp wirelength, so a board with no multi-pad net divides by zero, and
coincident pads keep that term translation-invariant (zero gradient, exact
HPWL 0) so the density term is the only thing the solve can improve.
"""

from __future__ import annotations

from typing import Any

import pytest
import sexpdata

from kcaa.placement.analytic import apply_positions
from kcaa.placement.objective import (
    ObjectiveBaseline,
    ObjectiveWeights,
    PlacementObjective,
)
from kcaa.placement.planner import plan_placement

BOARD_WIDTH = 20.0
BOARD_HEIGHT = 5.0
COURTYARD_MM = 1.8
CELL_MM = 5.0
ITERATIONS = 30

# Four 1.8 x 1.8 mm courtyards packed into the 5 x 5 mm cell at the board
# origin.  The 1.0 mm gaps between them survive the legalizer's 1.27 mm snap,
# so only the density repulsion can lower the peak: centres keep every
# courtyard fully inside that cell (0.2..2.0 and 3.0..4.8 in x; same rows in y).
_ANCHORS = ((1.1, 1.1), (3.9, 1.1), (1.1, 3.9), (3.9, 3.9))


def _footprint(ref: str, x: float, y: float) -> str:
    """A movable two-pad footprint with a 1.8 x 1.8 mm courtyard."""
    half = COURTYARD_MM / 2.0
    pads = "\n".join(
        f'  (pad "{index}" smd rect (at 0 0) (size 0.3 0.3) '
        f'(layers "F.Cu" "F.Mask" "F.Paste") (net "N{ref}"))'
        for index in (1, 2)
    )
    return (
        f'(footprint "Test:{ref}"\n'
        '  (layer "F.Cu")\n'
        f"  (at {x} {y})\n"
        f'  (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))\n'
        f"  (fp_rect (start {-half} {-half}) (end {half} {half})\n"
        '    (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))\n'
        f"{pads}\n"
        ")"
    )


def _board_text() -> str:
    body = "\n".join(
        _footprint(f"R{index}", x, y) for index, (x, y) in enumerate(_ANCHORS, start=1)
    )
    return (
        "(kicad_pcb\n"
        '  (version 20260206) (generator "pcbnew") (generator_version "10.0")\n'
        '  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))\n'
        f"  (gr_rect (start 0 0) (end {BOARD_WIDTH} {BOARD_HEIGHT})\n"
        '    (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))\n'
        f"{body}\n"
        ")"
    )


def _board() -> list[Any]:
    return sexpdata.loads(_board_text())


def _boxes() -> list[tuple[float, float, float, float]]:
    """The four courtyard boxes, derived from the anchors, not from the code."""
    half = COURTYARD_MM / 2.0
    return [(x - half, y - half, x + half, y + half) for x, y in _ANCHORS]


def _covered_fraction_in_origin_cell() -> float:
    """Independent box∩cell arithmetic for the single occupied 5 mm cell.

    Every courtyard lies wholly inside the cell x 0..5, y 0..5, so the
    fraction is simply the sum of their areas over the cell area.
    """
    area = 0.0
    for min_x, min_y, max_x, max_y in _boxes():
        width = min(max_x, CELL_MM) - max(min_x, 0.0)
        height = min(max_y, CELL_MM) - max(min_y, 0.0)
        area += max(0.0, width) * max(0.0, height)
    return area / (CELL_MM * CELL_MM)


def test_non_saturated_peak_strictly_decreases() -> None:
    """The optimizer strictly lowers the peak courtyard area fraction.

    Derived before-state (independent arithmetic): four disjoint 1.8 x 1.8 mm
    courtyards, all inside the origin cell, cover 4 * 3.24 = 12.96 mm^2 of the
    25 mm^2 cell -> peak fraction 12.96 / 25 = 0.5184.  There are no tier-1/2
    footprints, so the fixed-only peak is 0 and nothing pins the floor; a
    spread-out placement can put one courtyard per cell (3.24 / 25).

    Diagnostics on the same board: the 12.96 mm^2 of courtyard over the
    4 x 25 = 100 mm^2 grid gives ``mean_density = 0.1296`` before and after
    (moving parts does not change the total), and ``peak_component_count``
    falls 4 -> 2 as the cluster splits into two cells.

    With no exact wirelength and no decaps, ``J = 0.3 * peak / peak_0``:
    lowering the peak strictly lowers ``J``.  The assertions demand a
    *material* decrease, not merely strict inequality: the legalizer's snap can
    shave a few 1e-16 off the peak on its own, so an ulp-sized drop would let a
    broken density gradient pass.  A zeroed or sign-flipped gradient cannot get
    below 0.75 * peak_0 here; the gradient's absolute scale and axis factors
    are pinned by the finite-difference test.
    """
    board = _board()
    derived_before_peak = _covered_fraction_in_origin_cell()
    assert derived_before_peak == pytest.approx(12.96 / 25.0, abs=1e-12)

    baseline = ObjectiveBaseline.from_board(board)
    # Coincident private pads -> exact HPWL 0; no decaps -> no decap term.
    assert baseline.hpwl_mm == 0.0
    assert baseline.decap_proximity_mm is None
    assert baseline.peak_density == pytest.approx(derived_before_peak, abs=1e-9)

    objective = PlacementObjective(ObjectiveWeights(), baseline)
    before = objective.evaluate(board)
    assert before.density_term == pytest.approx(1.0, abs=1e-12)
    assert before.j == pytest.approx(0.3, abs=1e-12)
    # 12.96 mm^2 over the 4 x 25 mm^2 grid; four centres share the origin cell.
    assert before.mean_density == pytest.approx(12.96 / 100.0, abs=1e-12)
    assert before.peak_component_count == 4

    plan = plan_placement(board, iterations=ITERATIONS)
    # No fixed footprint: every part is movable, so nothing holds peak at 1.0.
    assert set(plan.movable) == {"R1", "R2", "R3", "R4"}

    placed = _board()
    apply_positions(placed, plan.positions)
    after = objective.evaluate(placed)

    assert after.peak_density < before.peak_density
    # Material decrease: legalizer snapping alone moves the peak by <= 1 ulp.
    assert after.peak_density < before.peak_density * 0.75
    assert after.density_term is not None
    assert after.density_term < 0.75
    # Mean is invariant: moving parts does not change the total covered area.
    assert after.mean_density == pytest.approx(12.96 / 100.0, abs=1e-12)
    assert after.mean_density == pytest.approx(before.mean_density, abs=1e-12)
    # Legacy centre-bucket diagnostic: the cluster split into two cells.
    assert after.peak_component_count == 2
    assert after.peak_component_count < before.peak_component_count
    assert after.j is not None
    assert after.j < before.j
