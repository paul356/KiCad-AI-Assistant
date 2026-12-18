"""Deterministic legalization of continuous placements.

The analytic solver returns overlapping continuous positions.  This module
turns them into a legal board placement with four guarantees:

1. no courtyard the legalizer places overlaps a fixed courtyard or another
   placed courtyard on the same board side (fixed-fixed pairs are input);
2. every courtyard stays inside the board outline — the true Edge.Cuts
   polygon for a non-rectangular single outline, the router's usable
   max-area face for a panel, and the Edge.Cuts bounding box for a
   rectangular or open outline (the historical behaviour);
3. no courtyard the legalizer places intrudes into a blocking keepout zone
   or an internal Edge.Cuts opening (openings are enforced on non-rectangular
   and panel outlines and on rectangular boards with cutouts);
4. locked footprints and every footprint the solver was not allowed to move
   keep their exact original position.

The geometry helpers are the shared ones: courtyard boxes come from
:func:`kcaa.utils.pcb_board_utils.get_fp_courtyard_bbox`, board geometry from
:mod:`kcaa.placement.legality` (which itself reuses the router's
:mod:`kcaa.router.world_model` parsing), and the **authoritative** courtyard
verdict from :func:`kcaa.tools.pcb_placement_helpers.find_collisions`.  Every
completed placement is re-checked with ``find_collisions`` and with the hard
legality gate in :func:`kcaa.placement.legality.hard_gate`; a disagreement
raises instead of returning an illegal board.

Candidate scanning uses a private :func:`_is_clear` filter built from the same
``_bboxes_overlap`` / ``_sides_can_collide`` primitives plus the shared
:func:`kcaa.placement.legality.placement_clear` predicate.  It exists because
``find_collisions`` re-derives every static courtyard bbox per call: on the
112-footprint benchmark it costs about 5.2 ms per candidate, and the search
evaluates ~400 candidates (about 2 s), versus ~0.14 s for the whole
legalization.  The differential tests in
``tests/unit/placement/test_legalizer_differential.py`` pin case-matrix
agreement with ``find_collisions``, including opposite-side and unknown-side
footprints.  On a rectangular board with no keepouts the added checks are
no-ops, so candidate order and results are unchanged.

The legalizer places components in decreasing courtyard size, then by current
anchor position, then by reference.  Positions come from a 1.27 mm lattice
anchored at each footprint's snapped target; a position clamped to the board
edge can be off the global 1.27 mm grid.  For each component it scans lattice
points by increasing distance from its analytic target and keeps the first
that is inside the board and clear of every already-placed courtyard on the
same side.  If no such position exists the legalizer raises
:class:`PlacementLegalizationError` (carrying the structured violations that
explain the refusal) instead of emitting an illegal board.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
import math
from typing import Any

from kcaa.placement.legality import (
    AREA_EPS_MM2,
    CourtyardBox,
    KeepoutRule,
    OutlineGeometry,
    courtyard_box_at,
    courtyard_overlap_area,
    hard_gate,
    keepout_rules,
    measure_violations,
    outline_excess_area,
    outline_geometry,
    placement_clear,
)
from kcaa.tools.pcb_placement_helpers import (
    _GRID_MM,
    _get_footprint_sides,
    _sides_can_collide,
    find_collisions,
)
from kcaa.utils.pcb_footprint_utils import get_fp_at, get_fp_locked, get_fp_property
from kcaa.utils.sexp_utils import sym_str as _sym


class PlacementLegalizationError(RuntimeError):
    """Raised when no legal position exists inside the board outline.

    ``violations`` carries the structured legality findings behind the
    refusal (empty when no specific finding applies), so callers can report
    them without re-deriving the rules.
    """

    def __init__(self, message: str, violations: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.violations: list[dict[str, Any]] = list(violations or [])


@dataclass(frozen=True)
class LegalizationResult:
    """Legal board positions produced by :func:`legalize_placement`.

    Attributes:
        positions: Reference -> legal ``(x, y)`` anchor for every footprint.
        moved: Number of movable footprints whose position changed.
        max_displacement_mm: Largest anchor displacement applied.
        outside_fixed: Fixed footprints whose courtyard already extended past
            the board outline before legalization.  They are design
            constraints (edge connectors commonly overhang); the legalizer
            leaves them untouched and reports them rather than "fixing" them.
    """

    positions: dict[str, tuple[float, float]]
    moved: int
    max_displacement_mm: float
    outside_fixed: tuple[str, ...]


@dataclass
class _Item:
    reference: str
    x: float
    y: float
    rotation: float
    side: str | None
    offset: tuple[float, float, float, float]
    has_geometry: bool
    movable: bool

    @property
    def width(self) -> float:
        return self.offset[2] - self.offset[0]

    @property
    def height(self) -> float:
        return self.offset[3] - self.offset[1]


def legalize_placement(
    data: list[Any],
    targets: dict[str, tuple[float, float]],
    movable: set[str],
    *,
    locked_refs: Collection[str] = (),
    grid_mm: float = _GRID_MM,
) -> LegalizationResult:
    """Legalize *targets* on *data* without mutating the board tree.

    Args:
        data: Parsed PCB S-expression tree (source of rotations, courtyards,
            sides and locked flags).
        targets: Continuous anchor positions for movable references.  A
            target for a reference outside *movable* is rejected.
        movable: References the analytic solver was allowed to move.  All
            other footprints are fixed.
        locked_refs: References that must stay at their exact position even
            if listed in *movable* (the explicit lock set on top of the KiCad
            ``locked`` flag).
        grid_mm: Legalization grid pitch in mm.

    Returns:
        Legal positions for every footprint.

    Raises:
        ValueError: A target names a fixed or locked footprint, *locked_refs*
            names an unknown footprint, a *movable* reference has no target,
            or *grid_mm* is not positive.
        PlacementLegalizationError: A movable footprint cannot be placed
            without overlapping or leaving the board.
    """
    if grid_mm <= 0.0:
        raise ValueError(f"grid_mm must be positive, got {grid_mm!r}")

    items = _read_items(data)
    known = {item.reference for item in items}
    unknown = sorted(set(targets) - known)
    if unknown:
        raise ValueError(f"Targets name unknown footprint(s): {', '.join(unknown)}")
    without_target = sorted(set(movable) - set(targets))
    if without_target:
        raise ValueError("Movable footprint(s) without a target: " + ", ".join(without_target))
    locks = set(locked_refs)
    unknown_locks = sorted(locks - known)
    if unknown_locks:
        raise ValueError(f"locked_refs names unknown footprint(s): {', '.join(unknown_locks)}")

    geometry = outline_geometry(data)
    keepouts = keepout_rules(data)
    bounds = geometry.bbox
    placed: list[_Item] = []
    positions: dict[str, tuple[float, float]] = {}
    moved = 0
    max_displacement = 0.0
    outside_fixed: list[str] = []

    def _snapshot(override: str | None = None) -> dict[str, tuple[float, float]]:
        snapshot = {item.reference: (item.x, item.y) for item in items}
        if override is not None:
            snapshot[override] = positions[override]
        return snapshot

    for item in items:
        item.movable = item.movable and item.reference in movable and item.reference not in locks
        if item.reference in targets and not item.movable:
            # Locked/anchor/geometry-less footprints are pinned; a target for
            # one of them is a caller bug, not something to silently ignore.
            raise ValueError(f"Footprint {item.reference!r} is fixed and cannot be targeted")
        if not item.movable:
            positions[item.reference] = (item.x, item.y)
            placed.append(item)
            if item.has_geometry and _outside(item, geometry):
                outside_fixed.append(item.reference)

    order = sorted(
        (item for item in items if item.movable),
        key=lambda item: (-max(item.width, item.height), item.x, item.y, item.reference),
    )

    for item in order:
        target_x, target_y = targets[item.reference]
        low_x = bounds["min_x"] - item.offset[0]
        high_x = bounds["max_x"] - item.offset[2]
        low_y = bounds["min_y"] - item.offset[1]
        high_y = bounds["max_y"] - item.offset[3]
        if low_x > high_x or low_y > high_y:
            positions[item.reference] = (target_x, target_y)
            violations = _violations_for_placement(
                data, _snapshot(item.reference), targets, item.reference
            )
            raise PlacementLegalizationError(
                f"Footprint {item.reference!r} is larger than the board outline",
                violations=violations,
            )

        new_position = _nearest_free(
            item=item,
            target_x=target_x,
            target_y=target_y,
            low_x=low_x,
            high_x=high_x,
            low_y=low_y,
            high_y=high_y,
            placed=placed,
            grid_mm=grid_mm,
            geometry=geometry,
            keepouts=keepouts,
        )
        if new_position is None:
            positions[item.reference] = (
                _clamp(target_x, low_x, high_x),
                _clamp(target_y, low_y, high_y),
            )
            violations = _violations_for_placement(
                data, _snapshot(item.reference), targets, item.reference
            )
            raise PlacementLegalizationError(
                f"No overlap-free position inside the board outline for footprint "
                f"{item.reference!r}",
                violations=violations,
            )
        new_x, new_y = new_position
        displacement = math.hypot(new_x - item.x, new_y - item.y)
        if displacement > 1e-9:
            moved += 1
            max_displacement = max(max_displacement, displacement)
        item.x, item.y = new_x, new_y
        item.movable = False  # it is now part of the static set
        positions[item.reference] = (new_x, new_y)
        placed.append(item)

    # Authoritative verdict from the shared collision rule.  The scan above is
    # only an accelerator; if it disagrees, refuse to return an illegal board.
    if targets:
        rotations = {item.reference: item.rotation for item in items}
        proposals = [
            (reference, positions[reference][0], positions[reference][1], rotations[reference])
            for reference in targets
        ]
        conflicts = find_collisions(data, proposals)
        if conflicts:
            details = "; ".join(
                f"{entry['ref']} overlaps {', '.join(entry['overlapping_with'])}"
                for entry in conflicts
            )
            raise PlacementLegalizationError(
                f"legalized placement fails the shared courtyard collision check: {details}"
            )

        # Hard legality gate: the authoritative structured-rule check on the
        # final positions.  Fixed-fixed findings are the designer's input;
        # only findings attributed to a movable reference block.
        gate_violations = measure_violations(
            data,
            positions,
            edge_clearance_mm=0.0,
            movable=targets,
        )
        blocking = hard_gate(gate_violations, targets)
        if blocking:
            details = "; ".join(
                f"{violation.reference} {violation.rule} {violation.value:.6g}"
                for violation in blocking
            )
            raise PlacementLegalizationError(
                f"legalized placement fails the hard legality gate: {details}",
                violations=[violation.to_dict() for violation in blocking],
            )

    return LegalizationResult(
        positions=positions,
        moved=moved,
        max_displacement_mm=max_displacement,
        outside_fixed=tuple(outside_fixed),
    )


def _violations_for_placement(
    data: list[Any],
    snapshot: dict[str, tuple[float, float]],
    targets: dict[str, tuple[float, float]],
    reference: str,
) -> list[dict[str, Any]]:
    """Structured findings that explain a failed placement of *reference*."""
    violations = measure_violations(
        data,
        snapshot,
        edge_clearance_mm=0.0,
        movable=targets,
    )
    matched = [
        violation
        for violation in violations
        if violation.reference == reference or violation.extra.get("other_reference") == reference
    ]
    return [violation.to_dict() for violation in matched]


def _read_items(data: list[Any]) -> list[_Item]:
    """Read anchors, rotations, sides and courtyard offsets for every footprint."""
    sides = _get_footprint_sides(data)
    items: list[_Item] = []
    for node in data:
        if not (isinstance(node, list) and len(node) > 0 and _sym(node[0]) == "footprint"):
            continue
        reference = get_fp_property(node, "Reference") or ""
        x, y, rotation = get_fp_at(node)
        box = courtyard_box_at(node, 0.0, 0.0, rotation)
        if box is None:
            # No geometry to bound or overlap-check: keep it fixed and out of
            # the legalizer's movable set.
            items.append(
                _Item(
                    reference=reference,
                    x=x,
                    y=y,
                    rotation=rotation,
                    side=sides.get(reference),
                    offset=(0.0, 0.0, 0.0, 0.0),
                    has_geometry=False,
                    movable=False,
                )
            )
            continue
        items.append(
            _Item(
                reference=reference,
                x=x,
                y=y,
                rotation=rotation,
                side=sides.get(reference),
                offset=(box.min_x, box.min_y, box.max_x, box.max_y),
                has_geometry=True,
                movable=not get_fp_locked(node),
            )
        )
    return items


def _nearest_free(
    *,
    item: _Item,
    target_x: float,
    target_y: float,
    low_x: float,
    high_x: float,
    low_y: float,
    high_y: float,
    placed: list[_Item],
    grid_mm: float,
    geometry: OutlineGeometry,
    keepouts: tuple[KeepoutRule, ...],
) -> tuple[float, float] | None:
    """Return the lattice position closest to the target that is clear and inside.

    The lattice is anchored at the snapped, board-clamped target, so a clamped
    edge position need not be a multiple of the global 1.27 mm grid.  Returns
    ``None`` when no candidate passes the shared legality predicate.
    """
    snap_x = _clamp(_snap(target_x, grid_mm), low_x, high_x)
    snap_y = _clamp(_snap(target_y, grid_mm), low_y, high_y)

    candidates = _grid_candidates(snap_x, snap_y, low_x, high_x, low_y, high_y, grid_mm)
    for x, y in candidates:
        box = CourtyardBox(
            min_x=x + item.offset[0],
            min_y=y + item.offset[1],
            max_x=x + item.offset[2],
            max_y=y + item.offset[3],
        )
        if _is_clear(item, box, placed, geometry, keepouts):
            return x, y

    return None


def _outside(item: _Item, geometry: OutlineGeometry) -> bool:
    """True when the item's courtyard is not fully inside the board outline."""
    if geometry.mode == "true_outline":
        box = CourtyardBox(
            min_x=item.x + item.offset[0],
            min_y=item.y + item.offset[1],
            max_x=item.x + item.offset[2],
            max_y=item.y + item.offset[3],
        )
        return outline_excess_area(box, geometry) > AREA_EPS_MM2
    bounds = geometry.bbox
    return (
        item.x + item.offset[0] < bounds["min_x"] - 1e-6
        or item.y + item.offset[1] < bounds["min_y"] - 1e-6
        or item.x + item.offset[2] > bounds["max_x"] + 1e-6
        or item.y + item.offset[3] > bounds["max_y"] + 1e-6
    )


def _snap(value: float, grid_mm: float) -> float:
    return round(round(value / grid_mm) * grid_mm, 9)


def _clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


def _grid_candidates(
    snap_x: float,
    snap_y: float,
    low_x: float,
    high_x: float,
    low_y: float,
    high_y: float,
    grid_mm: float,
) -> list[tuple[float, float]]:
    """Grid positions inside the allowed anchor range, nearest to the snap first."""
    i_low = math.ceil((low_x - snap_x) / grid_mm - 1e-9)
    i_high = math.floor((high_x - snap_x) / grid_mm + 1e-9)
    j_low = math.ceil((low_y - snap_y) / grid_mm - 1e-9)
    j_high = math.floor((high_y - snap_y) / grid_mm + 1e-9)
    if i_low > i_high or j_low > j_high:
        return []
    candidates = [
        (snap_x + i * grid_mm, snap_y + j * grid_mm)
        for i in range(i_low, i_high + 1)
        for j in range(j_low, j_high + 1)
    ]
    candidates.sort(key=lambda point: (point[0] - snap_x) ** 2 + (point[1] - snap_y) ** 2)
    return candidates


def _is_clear(
    item: _Item,
    box: CourtyardBox,
    placed: list[_Item],
    geometry: OutlineGeometry,
    keepouts: tuple[KeepoutRule, ...],
) -> bool:
    """True when *box* is clear of placed courtyards and blocking geometry.

    Courtyard overlap uses the shared :func:`courtyard_overlap_area` (which
    wraps ``_bboxes_overlap``) and the same ``AREA_EPS_MM2`` as the gate, so
    touching/zero-area contact and sub-epsilon slivers are treated identically
    by the scan and the reported rule.  The outline/keepout/opening part is
    the shared :func:`kcaa.placement.legality.placement_clear` predicate.
    """
    for other in placed:
        if not other.has_geometry:
            continue  # no courtyard geometry
        other_box = CourtyardBox(
            min_x=other.x + other.offset[0],
            min_y=other.y + other.offset[1],
            max_x=other.x + other.offset[2],
            max_y=other.y + other.offset[3],
        )
        if (
            _sides_can_collide(item.side, other.side)
            and courtyard_overlap_area(box, other_box) > AREA_EPS_MM2
        ):
            return False
    return placement_clear(box, item.side, geometry, keepouts)
