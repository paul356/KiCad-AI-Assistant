"""Regression: a collision-free but high-HPWL group must still be improved.

The retired group placer returned the current position unchanged when it was
already collision-free, even if that position had a bad wirelength.  The
analytic placer must actually improve the shared objective in that situation.

The fixture is the real ``google/mozc-dial`` board extract (see
``fixtures/README.md``).  Two real decoupling capacitors on the same ``+3V3``
net are moved together to a far, empty corner of the board: the resulting
placement is collision-free, but its HPWL — and therefore the shared J — is
worse than the designer's original placement.
"""

from __future__ import annotations

from pathlib import Path

from kcaa.placement.analytic import apply_positions
from kcaa.placement.objective import (
    ObjectiveBaseline,
    ObjectiveWeights,
    PlacementObjective,
    hpwl_mm,
)
from kcaa.placement.planner import plan_placement
from kcaa.tools.pcb_placement_helpers import find_collisions, find_nearest_free_position
from kcaa.utils.pcb_footprint_utils import find_footprint, get_fp_at, set_fp_at
from kcaa.utils.pcb_sexp_utils import load_pcb

FIXTURE = Path(__file__).parent / "fixtures" / "board_mozc_dial.kicad_pcb"
ITERATIONS = 30

# Two real decoupling capacitors sharing the +3V3 rail, moved as a group to
# empty corners of the real board outline.
_GROUP = ("C106", "C108")
_TARGETS = {"C106": (20.0, 100.0), "C108": (30.0, 100.0)}


def test_placer_improves_collision_free_high_hpwl_group() -> None:
    """J falls below both the relocated state and the designer's original board."""
    original = load_pcb(str(FIXTURE))
    baseline = ObjectiveBaseline.from_board(original)
    objective = PlacementObjective(ObjectiveWeights(), baseline)

    relocated = load_pcb(str(FIXTURE))
    proposals = []
    for reference in _GROUP:
        node = find_footprint(relocated, reference)
        _, _, rotation = get_fp_at(node)
        target_x, target_y = _TARGETS[reference]
        position = find_nearest_free_position(relocated, reference, target_x, target_y, rotation)
        assert position is not None, f"no free far position for {reference}"
        set_fp_at(node, position[0], position[1], rotation)
        proposals.append((reference, position[0], position[1], rotation))

    # The relocated group is legal: nothing overlaps at the new positions.
    assert find_collisions(relocated, proposals) == []

    high_hpwl = objective.evaluate(relocated)
    original_evaluation = objective.evaluate(original)
    assert hpwl_mm(relocated) > hpwl_mm(original)
    assert high_hpwl.j > original_evaluation.j

    plan = plan_placement(relocated, iterations=ITERATIONS)
    apply_positions(relocated, plan.positions)
    improved = objective.evaluate(relocated)

    assert improved.j < high_hpwl.j
    assert improved.j < original_evaluation.j
    # Under the area-fraction caliber the density term is saturated (constant
    # 1.0) on this board: five fixed tier-1/2 footprints each fully cover one
    # 5 mm cell (U201, J201, U104, U106, U110), so no placement can lower the
    # peak below 1.0 -- including the relocated-corner state, which does not
    # raise any cell above it.  ``mean`` is invariant for placements inside
    # the reporting grid, so it is compared with the J baseline: the
    # relocated-corner state is not a valid mean reference, because C106
    # lands at x = 16.51 and 1.6744 mm^2 of its courtyard is clipped outside
    # the grid (origin x = 18), making that state's mean artificially low.
    # J here falls via decap (and HPWL), not density.  Non-worsening is the
    # caliber-correct guard; the strict density contract lives in
    # test_density_benchmark_nonsaturated.py.
    assert improved.density_term is not None
    assert high_hpwl.density_term is not None
    assert improved.density_term <= high_hpwl.density_term + 1e-12
    assert improved.peak_density <= high_hpwl.peak_density + 1e-12
    assert improved.mean_density <= original_evaluation.mean_density + 1e-12
