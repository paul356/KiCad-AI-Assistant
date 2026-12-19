"""End-to-end analytic placement: global solve followed by legalization.

``plan_placement`` is the single entry point used by the MCP tool and the
tests.  It runs :func:`kcaa.placement.analytic.solve_analytic_placement` and
then :func:`kcaa.placement.legalizer.legalize_placement`, so the two halves
cannot drift apart.  Neither half mutates the parsed board tree; callers apply
:attr:`PlacementPlan.positions` with
:func:`kcaa.placement.analytic.apply_positions`.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any

from kcaa.placement.analytic import (
    DEFAULT_ITERATIONS,
    AnalyticResult,
    solve_analytic_placement,
)
from kcaa.placement.legalizer import LegalizationResult, legalize_placement
from kcaa.placement.objective import ObjectiveWeights
from kcaa.utils.cancellation import CancelToken
from kcaa.utils.pcb_footprint_utils import get_fp_property
from kcaa.utils.sexp_utils import sym_str as _sym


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
    locked_refs: Collection[str] = (),
    cancel: CancelToken | None = None,
    progress: Callable[[int], None] | None = None,
    net_weights: Mapping[str, float] | None = None,
) -> PlacementPlan:
    """Solve and legalize a placement for *data* without mutating it.

    Args:
        data: Parsed PCB S-expression tree.
        iterations: Maximum Nesterov iterations for the analytic solve.
        weights: Objective weights; the density and decap weights shape the
            smooth surrogate.  The exact objective is evaluated by the caller.
        locked_refs: References that must not move, in addition to the KiCad
            ``locked`` flag and the fixed tiers.  They still contribute to the
            objective.  An unknown reference is an error.
        cancel: Optional cooperative cancellation token.
        progress: Optional callback receiving completed iteration counts.
        net_weights: Optional per-net HPWL multipliers (issue #434).  They
            enter the smooth wirelength surrogate; the exact objective is
            evaluated by the caller with the same mapping.

    Returns:
        The legal plan plus both stages' diagnostics.

    Raises:
        ValueError: Invalid iteration count or weights, or *locked_refs*
            names a footprint that is not on the board.
        kcaa.placement.legalizer.PlacementLegalizationError: The board has no
            overlap-free legal placement.
        kcaa.utils.cancellation.RouteCancelled: *cancel* was set.
    """
    refs = set(locked_refs)
    known = {
        get_fp_property(node, "Reference") or ""
        for node in data
        if isinstance(node, list) and len(node) > 0 and _sym(node[0]) == "footprint"
    }
    unknown = sorted(refs - known)
    if unknown:
        raise ValueError(f"locked_refs names unknown footprint(s): {', '.join(unknown)}")

    analytic = solve_analytic_placement(
        data,
        iterations=iterations,
        weights=weights,
        locked_refs=refs,
        cancel=cancel,
        progress=progress,
        net_weights=net_weights,
    )
    targets = {ref: analytic.positions[ref] for ref in analytic.movable}
    legalization = legalize_placement(data, targets, set(analytic.movable), locked_refs=refs)
    return PlacementPlan(
        positions=legalization.positions,
        movable=analytic.movable,
        analytic=analytic,
        legalization=legalization,
    )
