"""Deterministic discrete local search for PCB placement (issue #435).

This module refines a legalized placement with a small, fixed neighborhood
search.  All decisions are pure enumeration in sorted order; there is no
randomness, annealing or genetic search.  Three neighborhood classes are
tried per pass, in this fixed order:

1. **Single-footprint moves** -- each actor is tried at ``+step X``,
   ``-step X``, ``+step Y`` and ``-step Y`` in that order.  The first
   improving move for a footprint is accepted (first-improvement), then the
   search continues with the next footprint.
2. **Pairwise swaps** -- every pair of actors ``(a, b)`` in lexicographic
   order swaps their anchors; an accepted swap is kept and later pairs see
   the updated state.
3. **90-degree rotations** -- when enabled, each actor tries
   ``(rotation + 90) % 360`` and then ``(rotation + 270) % 360``; the first
   improving rotation for that footprint is accepted.

Acceptance criterion
--------------------
A candidate is accepted when the shared placement objective improves by at
least a positive tolerance and the shared hard legality gate passes::

    J_new <= J_old - eps      (eps = 1e-9 by default)

and ``measure_violations(..., movable=set(movable))`` yields no blocking
finding for any movable reference in :func:`kcaa.placement.legality.hard_gate`
(passing the full movable set, not just the actors, so conflicts between a
fixed footprint and a moved actor are caught on the movable side).  Rejected
candidates are rolled back with :func:`set_fp_at`.

The objective is consumed exclusively from
:class:`kcaa.placement.objective.PlacementObjective` (A1/A2) and legality is
consumed exclusively from :func:`kcaa.placement.legality.measure_violations`
and :func:`kcaa.placement.legality.hard_gate` (A4).  This module re-implements
neither J nor the legality rules: rotations are applied through
:func:`set_fp_at` so pads, courtyards and property text angles propagate
exactly as the rest of the placement code expects.

Determinism and budgets
-----------------------
Inputs are never mutated: the search runs on an internal ``deepcopy`` of the
board tree.  Actors are sorted references; directions, pairs and rotation
deltas have fixed orders; every evaluation is deterministic.  Default limits
are :data:`DEFAULT_MAX_PASSES` passes, :data:`DEFAULT_MAX_ACTIONS` candidate
evaluations total (attempted, not accepted), a per-pass move step that decays
through :data:`DEFAULT_MOVE_STEPS_MM` (2.54 mm then 1.27 mm), and
:data:`DEFAULT_TIME_LIMIT_S` seconds of wall-clock time.  The limits are
checked before every attempt: cancellation first, then the action budget, then
the time budget.  Hitting a limit returns a structured result with the reason
``"max_actions"`` or ``"time_limit"``; a pass with no accepted action stops
with ``"converged"``; exhausting the pass loop stops with ``"max_passes"``.

Tier-1 anchor footprints (connectors, mounting holes, test points, antennas)
and KiCad ``locked`` / caller-locked footprints are not actors unless
``RefinementConfig.allow_anchor_actions`` is enabled for tier-1 anchors;
locked footprints never move regardless.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
import copy
from dataclasses import dataclass
import math
import time
from typing import Any

from kcaa.placement.legality import (
    hard_gate,
    legality_payload,
    measure_violations,
    outline_geometry,
    resolve_edge_clearance_mm,
)
from kcaa.placement.objective import (
    ObjectiveBaseline,
    ObjectiveWeights,
    PlacementObjective,
)
from kcaa.tools.pcb_placement_helpers import _classify_footprint
from kcaa.utils.cancellation import CancelToken, check_cancel
from kcaa.utils.pcb_footprint_utils import (
    get_fp_at,
    get_fp_locked,
    get_fp_property,
    set_fp_at,
)
from kcaa.utils.sexp_utils import sym_str as _sym

#: Move step per pass in mm: 2x and 1x the 1.27 mm KiCad grid pitch.  Later
#: passes reuse the last entry when there are more passes than steps.
DEFAULT_MOVE_STEPS_MM: tuple[float, ...] = (2.54, 1.27)

#: Maximum number of coordinate-descent passes over the three neighborhoods.
DEFAULT_MAX_PASSES: int = 4

#: Maximum number of candidate evaluations (attempts, not accepted actions).
DEFAULT_MAX_ACTIONS: int = 120

#: Wall-clock time budget for the refinement loop in seconds.
DEFAULT_TIME_LIMIT_S: float = 15.0

#: Positive acceptance tolerance: accept iff ``J_new <= J_old - eps``.
DEFAULT_ACCEPT_EPS: float = 1e-9


@dataclass(frozen=True)
class RefinementConfig:
    """Budgets and switches for :func:`refine_placement`.

    ``move_steps_mm`` is non-empty and every step is positive and finite;
    ``max_passes`` and ``max_actions`` are at least 1; ``time_limit_s`` is
    positive and finite; ``eps`` is non-negative and finite.
    ``allow_anchor_actions`` is off by default so tier-1 anchors stay fixed.
    """

    move_steps_mm: tuple[float, ...] = DEFAULT_MOVE_STEPS_MM
    max_passes: int = DEFAULT_MAX_PASSES
    max_actions: int = DEFAULT_MAX_ACTIONS
    time_limit_s: float = DEFAULT_TIME_LIMIT_S
    eps: float = DEFAULT_ACCEPT_EPS
    allow_anchor_actions: bool = False
    allow_rotations: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.move_steps_mm, (tuple, list)) or not self.move_steps_mm:
            raise ValueError("move_steps_mm must be a non-empty sequence of positive numbers")
        steps: list[float] = []
        for step in self.move_steps_mm:
            if (
                isinstance(step, bool)
                or not isinstance(step, (int, float))
                or not math.isfinite(float(step))
                or float(step) <= 0.0
            ):
                raise ValueError(
                    f"move_steps_mm entries must be positive finite numbers, got {step!r}"
                )
            steps.append(float(step))
        object.__setattr__(self, "move_steps_mm", tuple(steps))
        if (
            isinstance(self.max_passes, bool)
            or not isinstance(self.max_passes, int)
            or self.max_passes < 1
        ):
            raise ValueError(f"max_passes must be an integer >= 1, got {self.max_passes!r}")
        if (
            isinstance(self.max_actions, bool)
            or not isinstance(self.max_actions, int)
            or self.max_actions < 1
        ):
            raise ValueError(f"max_actions must be an integer >= 1, got {self.max_actions!r}")
        if (
            isinstance(self.time_limit_s, bool)
            or not isinstance(self.time_limit_s, (int, float))
            or not math.isfinite(float(self.time_limit_s))
            or float(self.time_limit_s) <= 0.0
        ):
            raise ValueError(
                f"time_limit_s must be a positive finite number, got {self.time_limit_s!r}"
            )
        if (
            isinstance(self.eps, bool)
            or not isinstance(self.eps, (int, float))
            or not math.isfinite(float(self.eps))
            or float(self.eps) <= 0.0
        ):
            raise ValueError(f"eps must be a positive finite number, got {self.eps!r}")

    def as_dict(self) -> dict[str, Any]:
        """Return all configuration fields as a plain JSON-friendly dict."""
        return {
            "move_steps_mm": list(self.move_steps_mm),
            "max_passes": self.max_passes,
            "max_actions": self.max_actions,
            "time_limit_s": self.time_limit_s,
            "eps": self.eps,
            "allow_anchor_actions": self.allow_anchor_actions,
            "allow_rotations": self.allow_rotations,
        }


@dataclass(frozen=True)
class RefinementResult:
    """Outcome of one :func:`refine_placement` run."""

    positions: dict[str, tuple[float, float]]
    rotations: dict[str, float]
    objective_before: float | None
    objective_after: float | None
    actions_attempted: int
    actions_accepted: int
    actions_rejected: int
    accepted_moves: int
    accepted_swaps: int
    accepted_rotations: int
    passes_completed: int
    stopped_reason: str
    legality_before: dict[str, Any]
    legality_after: dict[str, Any]
    config: RefinementConfig

    def as_dict(self) -> dict[str, Any]:
        """Return the report fields, omitting the bulky position/rotation maps."""
        return {
            "objective_before": self.objective_before,
            "objective_after": self.objective_after,
            "actions_attempted": self.actions_attempted,
            "actions_accepted": self.actions_accepted,
            "actions_rejected": self.actions_rejected,
            "accepted_moves": self.accepted_moves,
            "accepted_swaps": self.accepted_swaps,
            "accepted_rotations": self.accepted_rotations,
            "passes_completed": self.passes_completed,
            "stopped_reason": self.stopped_reason,
            "legality_before": self.legality_before,
            "legality_after": self.legality_after,
            "config": self.config.as_dict(),
        }


def _pad_count(node: list[Any]) -> int:
    """Count ``pad`` children the same way :mod:`kcaa.placement.legality` does."""
    return sum(
        1 for sub in node if isinstance(sub, list) and len(sub) >= 4 and _sym(sub[0]) == "pad"
    )


def _normalize_rotation(rotation: float) -> float:
    """Normalize an angle into ``[0.0, 360.0)`` with 360 -> 0."""
    value = rotation % 360.0
    if value >= 360.0:
        value = 0.0
    return float(value)


def refine_placement(
    data: list[Any],
    positions: Mapping[str, tuple[float, float]],
    movable: Collection[str],
    *,
    weights: ObjectiveWeights,
    baseline: ObjectiveBaseline,
    net_weights: Mapping[str, float] | None = None,
    config: RefinementConfig | None = None,
    locked_refs: Collection[str] = (),
    edge_clearance_mm: float | None = None,
    cancel: CancelToken | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> RefinementResult:
    """Refine *positions* deterministically without mutating *data*.

    Args:
        data: Parsed PCB S-expression tree.  Never modified; the search runs
            on an internal deep copy.
        positions: Reference -> ``(x, y)`` anchors representing the legal
            starting placement.
        movable: References the caller may move (the solver's movable set).
        weights: Shared objective weights (A1/A2).
        baseline: Objective baseline captured from the original board.
        net_weights: Optional per-net HPWL multipliers; must match *baseline*.
        config: Search budgets/switches; defaults to :class:`RefinementConfig`.
        locked_refs: References pinned in addition to KiCad-locked footprints.
            An unknown reference raises ``ValueError`` like the legalizer.
        edge_clearance_mm: Optional tier-1 edge-clearance override used for the
            diagnostic legality payload fields only.
        cancel: Optional cooperative cancellation token; checked before every
            candidate attempt.
        clock: Monotonic clock callable, injectable for deterministic tests.

    Returns:
        A :class:`RefinementResult` carrying final positions/rotations for
        every footprint, before/after J, per-neighborhood accept counts,
        legality payloads and the stop reason.

    Raises:
        ValueError: *locked_refs* names an unknown footprint.
        kcaa.utils.cancellation.RouteCancelled: *cancel* was set.
    """
    config_used = RefinementConfig() if config is None else config
    working = copy.deepcopy(data)

    nodes: dict[str, list[Any]] = {}
    for node in working:
        if not (isinstance(node, list) and node and _sym(node[0]) == "footprint"):
            continue
        reference = get_fp_property(node, "Reference") or ""
        nodes[reference] = node
    known_refs = set(nodes)

    locks = set(locked_refs)
    unknown_locks = sorted(locks - known_refs)
    if unknown_locks:
        raise ValueError(f"locked_refs names unknown footprint(s): {', '.join(unknown_locks)}")

    # Collect every locked reference before seeding positions: KiCad-locked
    # footprints stay at their board anchor/rotation regardless of the
    # caller-supplied positions map.
    for reference, node in nodes.items():
        if get_fp_locked(node):
            locks.add(reference)

    # Seed the working tree with the starting positions while preserving each
    # footprint's current rotation.
    for reference, node in nodes.items():
        if reference in positions and reference not in locks:
            x, y, rotation = get_fp_at(node)
            new_x, new_y = positions[reference]
            set_fp_at(node, new_x, new_y, rotation)

    actors: list[str] = []
    for reference in sorted(set(movable)):
        if reference not in positions or reference not in nodes or reference in locks:
            continue
        if not config_used.allow_anchor_actions:
            node = nodes[reference]
            value = get_fp_property(node, "Value") or ""
            if _classify_footprint(reference, _pad_count(node), value) == 1:
                continue
        actors.append(reference)

    current_positions: dict[str, tuple[float, float]] = {}
    current_rotations: dict[str, float] = {}
    for reference, node in nodes.items():
        x, y, rotation = get_fp_at(node)
        current_positions[reference] = (float(x), float(y))
        current_rotations[reference] = float(rotation)

    clearance = resolve_edge_clearance_mm(None, edge_clearance_mm)
    movable_set = set(movable)

    def _legality_payload() -> dict[str, Any]:
        violations = measure_violations(
            working,
            {},
            edge_clearance_mm=clearance,
            movable=movable_set,
        )
        return legality_payload(
            violations,
            gate_passed=not hard_gate(violations, movable_set),
            edge_clearance_mm=clearance,
            outline_mode=outline_geometry(working).mode,
        )

    legality_before = _legality_payload()
    objective = PlacementObjective(weights, baseline, net_weights=net_weights)
    j_cur = objective.evaluate(working).j
    objective_before = j_cur

    actions_attempted = 0
    actions_accepted = 0
    actions_rejected = 0
    accepted_moves = 0
    accepted_swaps = 0
    accepted_rotations = 0
    passes_completed = 0
    stopped_reason = "converged"

    if j_cur is None:
        return RefinementResult(
            positions=dict(current_positions),
            rotations=dict(current_rotations),
            objective_before=objective_before,
            objective_after=j_cur,
            actions_attempted=0,
            actions_accepted=0,
            actions_rejected=0,
            accepted_moves=0,
            accepted_swaps=0,
            accepted_rotations=0,
            passes_completed=0,
            stopped_reason="converged",
            legality_before=legality_before,
            legality_after=_legality_payload(),
            config=config_used,
        )

    start = clock()

    def _attempt(changes: Mapping[str, tuple[float, float, float]], kind: str) -> str:
        """Evaluate one candidate; return ``accepted``/``rejected``/limit."""
        nonlocal j_cur, actions_attempted, actions_accepted, actions_rejected
        nonlocal accepted_moves, accepted_swaps, accepted_rotations
        check_cancel(cancel, "refinement")
        if actions_attempted >= config_used.max_actions:
            return "max_actions"
        if clock() - start > config_used.time_limit_s:
            return "time_limit"

        # Snapshot the whole footprint subtree so a rejected rotation or move
        # restores child pad/text ``at`` nodes byte-for-byte, not merely the
        # footprint-level anchor.  Restoring in place keeps ``nodes`` and the
        # working board's footprint object identity intact.
        saved_nodes = {reference: copy.deepcopy(nodes[reference]) for reference in changes}
        for reference, (nx, ny, nrot) in changes.items():
            set_fp_at(nodes[reference], nx, ny, nrot)

        j_new = objective.evaluate(working).j
        actions_attempted += 1

        accepted = False
        # Inclusive tolerance: a candidate improves iff J_new <= J_old - eps.
        if j_new is not None and j_new <= j_cur - config_used.eps:
            violations = measure_violations(
                working,
                {},
                edge_clearance_mm=clearance,
                movable=movable_set,
            )
            if not hard_gate(violations, movable_set):
                accepted = True

        if accepted:
            j_cur = j_new
            for reference in changes:
                x, y, rotation = get_fp_at(nodes[reference])
                current_positions[reference] = (float(x), float(y))
                current_rotations[reference] = float(rotation)
            actions_accepted += 1
            if kind == "move":
                accepted_moves += 1
            elif kind == "swap":
                accepted_swaps += 1
            else:
                accepted_rotations += 1
            return "accepted"

        for reference, snapshot in saved_nodes.items():
            nodes[reference][:] = snapshot
        actions_rejected += 1
        return "rejected"

    movedirs = ((1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0))
    stopped_reason = "max_passes"
    for pass_index in range(config_used.max_passes):
        step = config_used.move_steps_mm[min(pass_index, len(config_used.move_steps_mm) - 1)]
        accepted_this_pass = 0
        stop_reason: str | None = None

        # 1) Single-footprint moves, first-improvement per footprint.
        for reference in actors:
            x, y = current_positions[reference]
            rotation = current_rotations[reference]
            for sx, sy in movedirs:
                outcome = _attempt(
                    {reference: (x + sx * step, y + sy * step, rotation)},
                    "move",
                )
                if outcome in ("max_actions", "time_limit"):
                    stop_reason = outcome
                    break
                if outcome == "accepted":
                    accepted_this_pass += 1
                    break
            if stop_reason is not None:
                break
        if stop_reason is not None:
            stopped_reason = stop_reason
            break

        # 2) Pairwise swaps in lexicographic actor order.
        for index, first in enumerate(actors):
            for second in actors[index + 1 :]:
                x_first, y_first = current_positions[first]
                x_second, y_second = current_positions[second]
                rot_first = current_rotations[first]
                rot_second = current_rotations[second]
                outcome = _attempt(
                    {
                        first: (x_second, y_second, rot_first),
                        second: (x_first, y_first, rot_second),
                    },
                    "swap",
                )
                if outcome in ("max_actions", "time_limit"):
                    stop_reason = outcome
                    break
                if outcome == "accepted":
                    accepted_this_pass += 1
            if stop_reason is not None:
                break
        if stop_reason is not None:
            stopped_reason = stop_reason
            break

        # 3) 90-degree rotations, first-improvement per footprint.
        if config_used.allow_rotations:
            for reference in actors:
                x, y = current_positions[reference]
                rotation = current_rotations[reference]
                for delta in (90.0, 270.0):
                    new_rot = _normalize_rotation(rotation + delta)
                    outcome = _attempt(
                        {reference: (x, y, new_rot)},
                        "rotation",
                    )
                    if outcome in ("max_actions", "time_limit"):
                        stop_reason = outcome
                        break
                    if outcome == "accepted":
                        accepted_this_pass += 1
                        break
                if stop_reason is not None:
                    break
            if stop_reason is not None:
                stopped_reason = stop_reason
                break

        passes_completed += 1
        if accepted_this_pass == 0:
            stopped_reason = "converged"
            break
    else:
        stopped_reason = "max_passes"

    return RefinementResult(
        positions=dict(current_positions),
        rotations=dict(current_rotations),
        objective_before=objective_before,
        objective_after=j_cur,
        actions_attempted=actions_attempted,
        actions_accepted=actions_accepted,
        actions_rejected=actions_rejected,
        accepted_moves=accepted_moves,
        accepted_swaps=accepted_swaps,
        accepted_rotations=accepted_rotations,
        passes_completed=passes_completed,
        stopped_reason=stopped_reason,
        legality_before=legality_before,
        legality_after=_legality_payload(),
        config=config_used,
    )
