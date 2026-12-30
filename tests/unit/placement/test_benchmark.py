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
    """J after solve+legalize is strictly below the pre-placement baseline.

    On this real board the courtyard-area peak fraction is pinned at the 1.0
    floor by fixed geometry (see the saturation derivation below), so the
    strict improvement in ``J`` is carried by HPWL and decap; density is
    guarded as non-worsening.  The strict density-improvement contract is
    exercised on a non-saturated synthetic board in
    ``test_density_benchmark_nonsaturated.py``.
    """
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
            f"peak {before.peak_density:.6f}->{after.peak_density:.6f}, "
            f"mean {before.mean_density:.6f}->{after.mean_density:.6f}, "
            f"count {before.peak_component_count}->{after.peak_component_count}, "
            f"decap {before.decap_proximity_mm:.3f}->{after.decap_proximity_mm:.3f} mm"
        )

    # Pin the fixture's measured baseline metrics.  (Comparing J with the
    # effective weight sum would be tautological: evaluating a board against
    # its own baseline always yields that sum.)
    assert before.hpwl_mm == pytest.approx(4476.6784, abs=1e-3)
    # Area-fraction caliber (issue #433): peak and mean are dimensionless.
    assert before.peak_density == pytest.approx(1.0, abs=1e-12)
    assert before.mean_density == pytest.approx(0.3178996933333333, abs=1e-12)
    assert before.peak_component_count == 4
    assert before.decap_proximity_mm == pytest.approx(10.4424375, abs=1e-6)
    assert after.j is not None and before.j is not None
    assert after.j < before.j
    assert after.decap_term is not None and after.decap_term < before.decap_term

    # Why density here is NON-WORSENING, not strictly lower: five FIXED
    # (tier-1/2) footprints each fully cover exactly one 5 mm cell at their
    # fixed anchor on the real grid (origin (18, 33), 20 x 15 cells):
    #   U201 -> (6, 5), J201 -> (7, 0), U104 -> (7, 8), U106 -> (9, 8),
    #   U110 -> (14, 8)
    # Fixed-only peak area fraction is therefore 1.0.  Movable footprint
    # courtyards only ADD covered area, so peak >= 1.0 for EVERY placement:
    # the optimizer starts at the floor and `after.peak < before.peak` and
    # `after.density_term < before.density_term` can never hold.  This is a
    # caliber correction (the old count peak could fall 4 -> ...), not a
    # regression.  Mean is also invariant here: the total clipped courtyard
    # area divided by the grid area does not change when movable parts move.
    # The strict density contract is guarded by
    # test_density_benchmark_nonsaturated.py, which has no fixed parts.
    assert after.density_term is not None
    assert after.density_term <= before.density_term + 1e-12
    assert after.peak_density <= before.peak_density + 1e-12
    assert after.mean_density <= before.mean_density + 1e-12
