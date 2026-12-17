"""Benchmark: the analytic placer lowers the shared objective on a real board.

Fixture provenance is recorded in ``fixtures/README.md``.  The board is a
verbatim extract of a real 112-footprint KiCad project board (a rotary dial
keyboard); the placement is the designer's original one, not a synthetic grid.

The accepted objective is the shared :class:`PlacementObjective` — the same
implementation ``score_placement`` reports.  The numbers printed here are the
PR's before/after evidence.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kcaa.placement.analytic import apply_positions
from kcaa.placement.objective import (
    ObjectiveBaseline,
    ObjectiveWeights,
    PlacementObjective,
)
from kcaa.placement.planner import plan_placement
from kcaa.utils.pcb_sexp_utils import load_pcb

FIXTURE = Path(__file__).parent / "fixtures" / "board_mozc_dial.kicad_pcb"
ITERATIONS = 30


def test_analytic_placer_lowers_shared_objective(capsys) -> None:
    """J after solve+legalize is strictly below the pre-placement baseline."""
    original = load_pcb(str(FIXTURE))
    baseline = ObjectiveBaseline.from_board(original)
    objective = PlacementObjective(ObjectiveWeights(), baseline)
    before = objective.evaluate(original)

    plan = plan_placement(original, iterations=ITERATIONS)
    placed = load_pcb(str(FIXTURE))
    apply_positions(placed, plan.positions)
    after = objective.evaluate(placed)

    with capsys.disabled():
        print(
            "\nbenchmark board_mozc_dial.kicad_pcb: "
            f"J {before.j:.6f} -> {after.j:.6f}; "
            f"terms hpwl {after.hpwl_term:.4f} density {after.density_term:.4f} "
            f"decap {after.decap_term:.4f}; "
            f"hpwl {before.hpwl_mm:.2f}->{after.hpwl_mm:.2f} mm, "
            f"peak {before.peak_density}->{after.peak_density}, "
            f"decap {before.decap_proximity_mm:.3f}->{after.decap_proximity_mm:.3f} mm"
        )

    # Pin the fixture's measured baseline metrics.  (Comparing J with the
    # effective weight sum would be tautological: evaluating a board against
    # its own baseline always yields that sum.)
    assert before.hpwl_mm == pytest.approx(4476.6784, abs=1e-3)
    assert before.peak_density == 4
    assert before.decap_proximity_mm == pytest.approx(10.4424375, abs=1e-6)
    assert after.j is not None and before.j is not None
    assert after.j < before.j
    assert after.density_term is not None and after.density_term < before.density_term
    assert after.decap_term is not None and after.decap_term < before.decap_term
    assert after.peak_density < before.peak_density
