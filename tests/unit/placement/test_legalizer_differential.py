"""Differential tests: legalizer verdicts vs the shared collision rule.

The legalizer's candidate scan uses a fast private predicate so it does not
re-derive every static courtyard bbox per candidate.  ``find_collisions`` is
the authoritative implementation of the same-side courtyard rule; these tests
pin agreement with it across same-side, opposite-side, unknown-side and clear
single-target cases.  This is a targeted case matrix, not an exhaustive
pairwise sweep.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kcaa.placement.analytic import _build_cells
import kcaa.placement.legalizer as legalizer
from kcaa.placement.legalizer import (
    PlacementLegalizationError,
    legalize_placement,
)
from kcaa.tools.pcb_placement_helpers import (
    _GRID_MM,
    _get_board_bounds_or_fallback,
    find_collisions,
    find_nearest_free_position,
)
from kcaa.utils.pcb_footprint_utils import find_footprint, get_fp_at
from kcaa.utils.pcb_sexp_utils import load_pcb

FIXTURE = Path(__file__).parent / "fixtures" / "board_mozc_dial.kicad_pcb"
SIDES_FIXTURE = (
    Path(__file__).resolve().parent.parent / "tools" / "fixtures" / "test_board_sides.kicad_pcb"
)


def _sides_data(unknown_layer: bool = False) -> list:
    data = load_pcb(str(SIDES_FIXTURE))
    if unknown_layer:
        r5 = find_footprint(data, "R5")
        r5[:] = [
            child
            for child in r5
            if not (isinstance(child, list) and child and str(child[0]) == "layer")
        ]
    return data


def _snap(value: float) -> float:
    return round(round(value / _GRID_MM) * _GRID_MM, 9)


@pytest.mark.parametrize(
    ("reference", "target", "unknown_layer"),
    [
        # Opposite sides: B.Cu R2 over the F.Cu R1 courtyard is legal.
        ("R2", (10.0, 10.0), False),
        # Opposite sides: B.Cu R4 over the F.Cu R3 courtyard is legal.
        ("R4", (30.0, 10.0), False),
        # Same side: F.Cu R1 over the F.Cu R3 courtyard is a collision.
        ("R1", (30.0, 10.0), False),
        # Same side: B.Cu R4 over the B.Cu R2 courtyard is a collision.
        ("R4", (10.0, 10.0), False),
        # Unknown side collides with both: R5 without a layer over R1 (F.Cu).
        ("R5", (10.0, 10.0), True),
        # Unknown side collides with both: R5 without a layer over R2 (B.Cu).
        ("R5", (10.0, 10.0), False),
        # Clear area: kept exactly on the snapped target.
        ("R3", (50.0, 30.0), False),
    ],
)
def test_pairwise_verdict_matches_find_collisions(
    reference: str, target: tuple[float, float], unknown_layer: bool
) -> None:
    """The legalizer moves a footprint exactly when ``find_collisions`` reports it."""
    data = _sides_data(unknown_layer=unknown_layer)
    rotation = get_fp_at(find_footprint(data, reference))[2]
    shared = find_collisions(data, [(reference, target[0], target[1], rotation)])

    result = legalize_placement(data, {reference: target}, {reference})

    snapped = (_snap(target[0]), _snap(target[1]))
    kept = result.positions[reference] == snapped
    assert bool(shared) == (not kept), (
        f"{reference} at {target}: shared conflicts {shared}, "
        f"legalizer position {result.positions[reference]}, snapped {snapped}"
    )


def test_unknown_side_blocks_both_sides_pair_for_pair() -> None:
    """A layer-less footprint collides with F.Cu and B.Cu statics alike."""
    data = _sides_data(unknown_layer=True)

    conflicts = find_collisions(data, [("R5", 10.0, 10.0, 0.0)])

    overlapping = set()
    for entry in conflicts:
        if entry["ref"] == "R5":
            overlapping.update(entry["overlapping_with"])
    assert {"R1", "R2"}.issubset(overlapping)
    result = legalize_placement(data, {"R5": (10.0, 10.0)}, {"R5"})
    assert result.positions["R5"] != (_snap(10.0), _snap(10.0))


def test_legalized_benchmark_passes_shared_collision_check() -> None:
    """The full legalized benchmark layout is legal under ``find_collisions``."""
    data = load_pcb(str(FIXTURE))
    movable = {cell.reference for cell in _build_cells(data) if cell.movable}
    targets = dict.fromkeys(movable, (60.0, 60.0))

    result = legalize_placement(data, targets, movable)

    rotations = {reference: get_fp_at(find_footprint(data, reference))[2] for reference in movable}
    proposals = [
        (
            reference,
            result.positions[reference][0],
            result.positions[reference][1],
            rotations[reference],
        )
        for reference in movable
    ]
    assert find_collisions(data, proposals) == []


def test_legalizer_raises_when_shared_collision_check_fails(monkeypatch) -> None:
    """The authoritative check is wired in: a reported conflict refuses the board."""
    data = _sides_data()

    def fake_find_collisions(*args, **kwargs):
        return [{"ref": "R1", "overlapping_with": ["R3"]}]

    monkeypatch.setattr(legalizer, "find_collisions", fake_find_collisions)

    with pytest.raises(PlacementLegalizationError, match="shared courtyard collision check"):
        legalize_placement(data, {"R1": (50.0, 30.0)}, {"R1"})


def test_legalizer_containment_is_stricter_than_nearest_free_helper() -> None:
    """The private search differs from the shared helper by enforcing the outline.

    ``find_nearest_free_position`` budgets a search radius and does not know
    the board outline, so an out-of-board target can yield an out-of-board
    position.  The legalizer's search is board-bounded.  This difference is
    deliberate and documented in ``docs/pcb-placement.md``.
    """
    data = load_pcb(str(FIXTURE))
    reference = next(cell.reference for cell in _build_cells(data) if cell.movable)
    _, _, rotation = get_fp_at(find_footprint(data, reference))
    bounds = _get_board_bounds_or_fallback(data)

    helper_position = find_nearest_free_position(data, reference, -50.0, 200.0, rotation)
    assert helper_position is not None
    helper_x, helper_y = helper_position
    assert (
        helper_x < bounds["min_x"]
        or helper_y < bounds["min_y"]
        or helper_x > bounds["max_x"]
        or helper_y > bounds["max_y"]
    )

    result = legalize_placement(data, {reference: (-50.0, 200.0)}, {reference})
    placed_x, placed_y = result.positions[reference]
    assert bounds["min_x"] <= placed_x <= bounds["max_x"]
    assert bounds["min_y"] <= placed_y <= bounds["max_y"]
