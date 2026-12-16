"""End-to-end analytic placement: global solve followed by legalization.

``plan_placement`` is the single entry point used by the MCP tool and the
tests.  It runs :func:`kcaa.placement.analytic.solve_analytic_placement` and
then :func:`kcaa.placement.legalizer.legalize_placement`, so the two halves
cannot drift apart.  Neither half mutates the parsed board tree; callers apply
:attr:`PlacementPlan.positions` with
:func:`kcaa.placement.analytic.apply_positions`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from kcaa.placement.analytic import (
    DEFAULT_ITERATIONS,
    AnalyticResult,
    solve_analytic_placement,
)
from kcaa.placement.legalizer import LegalizationResult, legalize_placement
from kcaa.placement.objective import ObjectiveWeights


@dataclass(frozen=True)
class PlacementPlan:
    """Result of one complete analytic placement run.

    Attributes:
        positions: Reference -> legal ``(x, y)`` anchor for every footprint.
        movable: References the analytic solver was allowed to move.
        analytic: Continuous-placement diagnostics.
        legalization: Legalizer diagnostics.
    """

    positions: dict[str, tuple[float, float]]
    movable: frozenset[str]
    analytic: AnalyticResult
    legalization: LegalizationResult


def plan_placement(
    data: list[Any],
    *,
    iterations: int = DEFAULT_ITERATIONS,
    weights: ObjectiveWeights | None = None,
) -> PlacementPlan:
    """Solve and legalize a placement for *data* without mutating it.

    Args:
        data: Parsed PCB S-expression tree.
        iterations: Maximum Nesterov iterations for the analytic solve.
        weights: Objective weights; the density and decap weights shape the
            smooth surrogate.  The exact objective is evaluated by the caller.

    Returns:
        The legal plan plus both stages' diagnostics.

    Raises:
        ValueError: Invalid iteration count or weights.
        kcaa.placement.legalizer.PlacementLegalizationError: The board has no
            overlap-free legal placement.
    """
    analytic = solve_analytic_placement(data, iterations=iterations, weights=weights)
    targets = {ref: analytic.positions[ref] for ref in analytic.movable}
    legalization = legalize_placement(data, targets, set(analytic.movable))
    return PlacementPlan(
        positions=legalization.positions,
        movable=analytic.movable,
        analytic=analytic,
        legalization=legalization,
    )
