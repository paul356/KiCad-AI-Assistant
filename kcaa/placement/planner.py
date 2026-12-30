"""End-to-end analytic placement: solve, legalize, optionally refine.

``plan_placement`` is the single entry point used by the MCP tool and the
tests.  It runs :func:`kcaa.placement.analytic.solve_analytic_placement`,
then :func:`kcaa.placement.legalizer.legalize_placement`, and optionally
:func:`kcaa.placement.refinement.refine_placement`, so the stages cannot
drift apart.  None of them mutates the parsed board tree; callers apply
:attr:`PlacementPlan.positions` (and
:attr:`PlacementPlan.refinement.rotations <kcaa.placement.refinement.RefinementResult.rotations>`
when present) with :func:`kcaa.placement.analytic.apply_positions`.

Discrete refinement is **off by default** here.  The golden fixtures under
``tests/unit/placement/fixtures/golden/`` pin the legalized output of
``plan_placement(..., iterations=30)`` (positions, board bytes and the
score-tool payload), and this issue deliberately leaves those pins untouched.
The MCP placement job passes ``refine=True`` by default, so the user-facing
job path still refines; callers of ``plan_placement`` opt in explicitly.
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
from kcaa.placement.objective import ObjectiveBaseline, ObjectiveWeights
from kcaa.placement.refinement import (
    RefinementConfig,
    RefinementResult,
    refine_placement,
)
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
        refinement: Discrete-refinement result when ``refine=True``, else
            ``None``.
    """

    positions: dict[str, tuple[float, float]]
    movable: frozenset[str]
    analytic: AnalyticResult
    legalization: LegalizationResult
    refinement: RefinementResult | None = None


def plan_placement(
    data: list[Any],
    *,
    iterations: int = DEFAULT_ITERATIONS,
    weights: ObjectiveWeights | None = None,
    locked_refs: Collection[str] = (),
    cancel: CancelToken | None = None,
    progress: Callable[[int], None] | None = None,
    net_weights: Mapping[str, float] | None = None,
    refine: bool = False,
    refinement: RefinementConfig | None = None,
    edge_clearance_mm: float | None = None,
) -> PlacementPlan:
    """Solve, legalize and optionally refine a placement without mutating *data*.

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
            enter the smooth wirelength surrogate and the refinement objective;
            the exact objective is evaluated by the caller with the same
            mapping.
        refine: Run deterministic discrete refinement after legalization.
            Defaults to ``False`` so the golden legalized output is unchanged;
            the MCP placement job opts in (``refine=True`` by default).
        refinement: Optional :class:`RefinementConfig` for the refine stage.
        edge_clearance_mm: Optional tier-1 edge-clearance override forwarded to
            the refinement legality diagnostics.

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
    refinement_result: RefinementResult | None = None
    final_positions = legalization.positions
    if refine:
        weights_used = weights if weights is not None else ObjectiveWeights()
        baseline = ObjectiveBaseline.from_board(data, net_weights)
        refinement_result = refine_placement(
            data,
            legalization.positions,
            analytic.movable,
            weights=weights_used,
            baseline=baseline,
            net_weights=net_weights,
            config=refinement,
            locked_refs=refs,
            edge_clearance_mm=edge_clearance_mm,
            cancel=cancel,
        )
        final_positions = refinement_result.positions
    return PlacementPlan(
        positions=final_positions,
        movable=analytic.movable,
        analytic=analytic,
        legalization=legalization,
        refinement=refinement_result,
    )
