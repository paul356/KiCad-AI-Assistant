"""Tests for deterministic discrete placement refinement (issue #435).

All synthetic boards are small in-memory S-expressions unless a test needs
``save_pcb`` byte comparison or the MCP job tool.  One test runs the real
``board_mozc_dial.kicad_pcb`` fixture to pin the end-to-end budget and
legality guarantees.
"""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
import time

import pytest
import sexpdata

from kcaa.placement.analytic import apply_positions
from kcaa.placement.legality import (
    hard_gate,
    measure_violations,
)
from kcaa.placement.objective import (
    ObjectiveBaseline,
    ObjectiveWeights,
    PlacementObjective,
)
from kcaa.placement.planner import plan_placement
from kcaa.placement.refinement import (
    DEFAULT_ACCEPT_EPS,
    DEFAULT_MAX_ACTIONS,
    DEFAULT_MAX_PASSES,
    DEFAULT_MOVE_STEPS_MM,
    DEFAULT_TIME_LIMIT_S,
    RefinementConfig,
    refine_placement,
)
from kcaa.tools.pcb_placement_helpers import _classify_footprint, _get_fp_pads_world
from kcaa.utils.pcb_board_utils import get_fp_courtyard_bbox
from kcaa.utils.pcb_footprint_utils import get_fp_at, get_fp_property
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

FIXTURE_DIR = Path(__file__).parent / "fixtures"
MOZC_DIAL = FIXTURE_DIR / "board_mozc_dial.kicad_pcb"

HPWL_ONLY = ObjectiveWeights(hpwl=1.0, density=0.0, decap=0.0)


def _pad(
    name: str,
    *,
    net: str | None = None,
    at: tuple[float, float] = (0.0, 0.0),
    size: tuple[float, float] = (0.4, 0.4),
) -> str:
    net_text = f' (net "{net}")' if net else ""
    return (
        f'(pad "{name}" smd rect (at {at[0]} {at[1]}) '
        f'(size {size[0]} {size[1]}) (layers "F.Cu"){net_text})'
    )


def _fp(
    ref: str,
    x: float,
    y: float,
    pads: list[str] | str,
    *,
    courtyard: tuple[float, float, float, float] = (-1.0, -1.0, 1.0, 1.0),
    rotation: float | None = None,
    locked: bool = False,
    value: str = "X",
) -> str:
    pad_text = pads if isinstance(pads, str) else "".join(pads)
    at_text = f"{x} {y}" if rotation is None else f"{x} {y} {rotation}"
    lock_text = " (locked yes)" if locked else ""
    return (
        f'(footprint "Test:{ref}" (layer "F.Cu") (at {at_text}){lock_text}\n'
        f'  (property "Reference" "{ref}")\n'
        f'  (property "Value" "{value}")\n'
        f"  (fp_rect (start {courtyard[0]} {courtyard[1]}) "
        f"(end {courtyard[2]} {courtyard[3]}) "
        '(stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))\n'
        f"  {pad_text}\n)"
    )


def _board(
    body: list[str] | str,
    *,
    width: float = 40.0,
    height: float = 40.0,
    nets: tuple[str, ...] = (),
    extra: str = "",
) -> str:
    body_text = body if isinstance(body, str) else "\n".join(body)
    net_decls = " ".join(f'(net {index} "{name}")' for index, name in enumerate(nets, 1))
    return (
        '(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")\n'
        '  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))\n'
        '  (net 0 "")\n'
        f"  {net_decls}\n"
        f"  (gr_line (start 0 0) (end {width} 0) (stroke (width 0.1) (type solid)) "
        '(layer "Edge.Cuts"))\n'
        f"  (gr_line (start {width} 0) (end {width} {height}) "
        '(stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        f"  (gr_line (start {width} {height}) (end 0 {height}) "
        '(stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        f"  (gr_line (start 0 {height}) (end 0 0) "
        '(stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        f"  {extra}\n"
        f"  {body_text}\n)\n"
    )


def _degraded_board_text() -> str:
    return _board(
        [
            _fp(
                "U1",
                10,
                10,
                [_pad("1", net="N1", at=(0, 0)), _pad("2", at=(1, 0))],
            ),
            _fp(
                "R1",
                12,
                10,
                [_pad("1", net="N1", at=(0, 0)), _pad("2", at=(1, 0))],
                value="10k",
            ),
        ],
        nets=("N1",),
    )


def _optimal_board_text() -> str:
    return _degraded_board_text()


def _swap_board_text() -> str:
    small = (-0.5, -0.5, 0.5, 0.5)

    def r_pads(net: str) -> list[str]:
        return [_pad("1", net=net, at=(0, 0)), _pad("2", at=(0.5, 0))]

    obstacles = [
        (12.54, 10.0),
        (7.46, 10.0),
        (10.0, 12.54),
        (10.0, 7.46),
        (42.54, 10.0),
        (37.46, 10.0),
        (40.0, 12.54),
        (40.0, 7.46),
    ]
    body = [
        _fp("R1", 10, 10, r_pads("B_NET")),
        _fp("R2", 40, 10, r_pads("A_NET")),
        _fp(
            "U1",
            10,
            15,
            [_pad("1", net="A_NET", at=(0, 0)), _pad("2", at=(0.5, 0))],
            courtyard=small,
        ),
        _fp(
            "U2",
            40,
            15,
            [_pad("1", net="B_NET", at=(0, 0)), _pad("2", at=(0.5, 0))],
            courtyard=small,
        ),
    ]
    for index, (x, y) in enumerate(obstacles, 3):
        body.append(
            _fp(
                f"U{index}",
                x,
                y,
                [_pad("1", at=(0, 0)), _pad("2", at=(0.5, 0))],
                courtyard=small,
                value="obstacle",
            )
        )
    return _board(body, width=60, nets=("A_NET", "B_NET"))


def _rotation_board_text() -> str:
    return _board(
        [
            _fp(
                "U1",
                20,
                16,
                [_pad("1", net="N1", at=(0, 0)), _pad("2", at=(1, 0))],
                courtyard=(-0.5, -0.5, 0.5, 0.5),
            ),
            _fp(
                "R1",
                20,
                20,
                [_pad("1", net="N1", at=(3, 0)), _pad("2", at=(0, 0))],
                courtyard=(-1.0, -1.0, 3.0, 1.0),
            ),
        ],
        nets=("N1",),
    )


def _blocked_board(
    rule: str,
) -> tuple[list, dict[str, tuple[float, float]], tuple[float, float], str]:
    """Return a board with one improving-but-illegal move for *rule*."""
    if rule == "overlap":
        text = _board(
            [
                _fp(
                    "U1",
                    20,
                    20,
                    [_pad("1", net="N1", at=(0, 0)), _pad("2", at=(1, 0))],
                    courtyard=(-2.0, -2.0, 2.0, 2.0),
                ),
                _fp("R1", 25, 20, [_pad("1", net="N1", at=(0, 0)), _pad("2", at=(0.5, 0))]),
            ],
            nets=("N1",),
        )
        candidate = (25.0 - 2.54, 20.0)
        expected_rule = "courtyard_overlap"
    elif rule == "outline":
        text = _board(
            [
                _fp(
                    "U1",
                    15,
                    20,
                    [_pad("1", net="N1", at=(24.5, 0)), _pad("2", at=(25.5, 0))],
                    courtyard=(-0.5, -0.5, 0.5, 0.5),
                ),
                _fp("R1", 37, 20, [_pad("1", net="N1", at=(0, 0)), _pad("2", at=(0.5, 0))]),
            ],
            nets=("N1",),
        )
        candidate = (37.0 + 2.54, 20.0)
        expected_rule = "outline_violation"
    elif rule == "keepout":
        keepout = (
            '(zone (net 0 "") (layer "F.Cu") '
            "(keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) "
            "(copperpour not_allowed) (footprints not_allowed)) "
            "(hatch edge 0.5) "
            "(polygon (pts (xy 30 15) (xy 35 15) (xy 35 25) (xy 30 25))))"
        )
        text = _board(
            [
                _fp(
                    "U1",
                    15,
                    20,
                    [_pad("1", net="N1", at=(16.5, 0)), _pad("2", at=(17.5, 0))],
                    courtyard=(-0.5, -0.5, 0.5, 0.5),
                ),
                _fp("R1", 27, 20, [_pad("1", net="N1", at=(0, 0)), _pad("2", at=(0.5, 0))]),
            ],
            nets=("N1",),
            extra=keepout,
        )
        candidate = (27.0 + 2.54, 20.0)
        expected_rule = "keepout_violation"
    else:  # pragma: no cover - test helper guard
        raise AssertionError(rule)
    data = sexpdata.loads(text)
    positions = _positions_from_data(data)
    return data, positions, candidate, expected_rule


def _positions_from_data(data: list) -> dict[str, tuple[float, float]]:
    positions: dict[str, tuple[float, float]] = {}
    for node in data:
        if isinstance(node, list) and node and str(node[0]) == "footprint":
            positions[get_fp_property(node, "Reference") or ""] = get_fp_at(node)[:2]
    return positions


def _footprint_node(data: list, reference: str) -> list:
    for node in data:
        if isinstance(node, list) and node and str(node[0]) == "footprint":
            if (get_fp_property(node, "Reference") or "") == reference:
                return node
    raise AssertionError(f"board has no footprint {reference!r}")


# ---------------------------------------------------------------------------
# 1. A legal but degraded placement is improved and reaches the baseline J
# ---------------------------------------------------------------------------


def test_degraded_legal_positions_are_improved_to_baseline_j() -> None:
    """J before/after pinned from the measured run on this synthetic fixture.

    Baseline board: U1 at (10, 10), R1 at (12, 10), net N1 pad distance 2 mm,
    so the baseline HPWL is 2 mm and baseline J = 1.0 with hpwl-only weights.
    Starting legal positions move R1 to (14.54, 10): HPWL 4.54 mm, J = 2.27.
    One 2.54 mm step lands at (12, 10) with HPWL 2 mm, J = 1.0.  The pinned
    numbers are the pre-commit measurements of this fixture.
    """
    data = sexpdata.loads(_degraded_board_text())
    baseline = ObjectiveBaseline.from_board(data)
    objective = PlacementObjective(HPWL_ONLY, baseline)
    baseline_j = objective.evaluate(data).j

    result = refine_placement(
        data,
        {"U1": (10.0, 10.0), "R1": (14.54, 10.0)},
        {"R1"},
        weights=HPWL_ONLY,
        baseline=baseline,
    )

    assert result.objective_before == pytest.approx(2.27, abs=1e-6)
    assert result.objective_after == pytest.approx(1.0, abs=1e-6)
    assert baseline_j is not None
    assert result.objective_after < result.objective_before - DEFAULT_ACCEPT_EPS
    assert result.objective_after <= baseline_j + 1e-12
    assert result.positions["R1"] == (12.0, 10.0)
    assert result.stopped_reason == "converged"


# ---------------------------------------------------------------------------
# 2. Single-footprint move
# ---------------------------------------------------------------------------


def test_single_footprint_move_accepts_grid_step() -> None:
    """Only a single-footprint move can improve this one-actor board."""
    data = sexpdata.loads(_degraded_board_text())
    baseline = ObjectiveBaseline.from_board(data)
    start = {"U1": (10.0, 10.0), "R1": (14.54, 10.0)}

    result = refine_placement(
        data,
        start,
        {"R1"},
        weights=HPWL_ONLY,
        baseline=baseline,
        config=RefinementConfig(max_passes=1, allow_rotations=False),
    )

    assert result.accepted_moves >= 1
    assert result.accepted_swaps == 0
    assert result.accepted_rotations == 0
    assert result.positions["R1"][1] == pytest.approx(10.0)
    assert 14.54 - result.positions["R1"][0] == pytest.approx(2.54)
    assert result.objective_after < result.objective_before


# ---------------------------------------------------------------------------
# 3. Pairwise swap
# ---------------------------------------------------------------------------


def test_pairwise_swap_exchanges_two_equal_courtyard_footprints() -> None:
    """R1 and R2 are boxed in by fixed obstacles; only swapping them lowers J."""
    data = sexpdata.loads(_swap_board_text())
    baseline = ObjectiveBaseline.from_board(data)
    old_r1 = (10.0, 10.0)
    old_r2 = (40.0, 10.0)

    result = refine_placement(
        data,
        {"R1": old_r1, "R2": old_r2},
        {"R1", "R2"},
        weights=HPWL_ONLY,
        baseline=baseline,
        config=RefinementConfig(max_passes=1, allow_rotations=False),
    )

    assert result.accepted_swaps >= 1
    assert result.accepted_moves == 0
    assert result.objective_after < result.objective_before
    assert result.positions["R1"] == old_r2
    assert result.positions["R2"] == old_r1


# ---------------------------------------------------------------------------
# 4. 90-degree rotation
# ---------------------------------------------------------------------------


def test_90_degree_rotation_shrinks_asymmetric_pad_distance() -> None:
    """Asymmetric courtyard and pad offset make rotation 90 improve J.

    Hand derivation for the rotated node at anchor (20, 20), rotation 90:
    a local point ``(lx, ly)`` maps to
    ``wx = 20 + lx*cos(90) + ly*sin(90) = 20 + ly`` and
    ``wy = 20 - lx*sin(90) + ly*cos(90) = 20 - lx``.
    Courtyard local x in [-1, 3], y in [-1, 1] therefore spans
    ``x in [19, 21]`` and ``y in [17, 21]``.  Pad 1 at local (3, 0) lands at
    (20, 17), one millimetre from U1's pad at (20, 16); at rotation 0 it was
    at (23, 20), 6 mm away (dx=3, dy=4, HPWL=7).  Pad 2 at local (0, 0)
    stays at (20, 20).
    """
    data = sexpdata.loads(_rotation_board_text())
    baseline = ObjectiveBaseline.from_board(data)

    result = refine_placement(
        data,
        {"U1": (20.0, 16.0), "R1": (20.0, 20.0)},
        {"R1"},
        weights=HPWL_ONLY,
        baseline=baseline,
        config=RefinementConfig(
            move_steps_mm=(100.0,),
            max_passes=1,
            allow_rotations=True,
        ),
    )

    assert result.accepted_rotations >= 1
    assert result.rotations["R1"] == 90.0
    assert result.positions["R1"] == (20.0, 20.0)
    assert result.objective_after < result.objective_before

    placed = copy.deepcopy(data)
    apply_positions(placed, result.positions, rotations=result.rotations)
    node = _footprint_node(placed, "R1")
    assert get_fp_at(node) == (20.0, 20.0, 90.0)
    bbox = get_fp_courtyard_bbox(node, *get_fp_at(node))
    assert bbox is not None
    assert bbox["min_x"] == pytest.approx(19.0)
    assert bbox["min_y"] == pytest.approx(17.0)
    assert bbox["max_x"] == pytest.approx(21.0)
    assert bbox["max_y"] == pytest.approx(21.0)
    assert bbox["width"] == pytest.approx(2.0)
    assert bbox["height"] == pytest.approx(4.0)
    assert _get_fp_pads_world(node) == [
        {"x": 20.0, "y": 17.0, "net": "N1"},
        {"x": 20.0, "y": 20.0, "net": ""},
    ]


def test_measure_violations_rotation_override_uses_overridden_angle() -> None:
    """The optional rotations mapping changes the evaluated courtyard angle."""
    text = _board(
        [
            _fp(
                "U1",
                20,
                17,
                [_pad("1", net="N1", at=(0, 0)), _pad("2", at=(1, 0))],
                courtyard=(-0.5, -0.5, 0.5, 0.5),
            ),
            _fp(
                "R1",
                20,
                20,
                [_pad("1", net="N1", at=(3, 0)), _pad("2", at=(0, 0))],
                courtyard=(-1.0, -1.0, 3.0, 1.0),
            ),
        ],
        nets=("N1",),
    )
    data = sexpdata.loads(text)

    no_override = measure_violations(data, {}, edge_clearance_mm=0.5, movable={"R1"})
    with_override = measure_violations(
        data, {}, edge_clearance_mm=0.5, movable={"R1"}, rotations={"R1": 90.0}
    )

    assert hard_gate(no_override, {"R1"}) == []
    blocking = hard_gate(with_override, {"R1"})
    assert [violation.rule for violation in blocking] == ["courtyard_overlap"]


# ---------------------------------------------------------------------------
# 5. Monotonicity, rejection, and input immutability
# ---------------------------------------------------------------------------


def test_refinement_is_monotone_and_does_not_mutate_input() -> None:
    """Accepted runs lower J, no-op runs keep it equal, and input bytes stay."""
    data = sexpdata.loads(_degraded_board_text())
    baseline = ObjectiveBaseline.from_board(data)
    before_dump = sexpdata.dumps(data)
    positions: dict[str, tuple[float, float]] = {"U1": (10.0, 10.0), "R1": (14.54, 10.0)}

    for _ in range(3):
        result = refine_placement(
            data,
            positions,
            {"R1"},
            weights=HPWL_ONLY,
            baseline=baseline,
        )
        if result.actions_accepted > 0:
            assert result.objective_after <= result.objective_before - DEFAULT_ACCEPT_EPS
        else:
            assert result.objective_after == result.objective_before
        positions = dict(result.positions)

    assert sexpdata.dumps(data) == before_dump


def test_no_improvement_board_is_byte_identical_and_rejected(tmp_path: Path) -> None:
    """A board with no legal improvement leaves bytes and objective unchanged."""
    data = sexpdata.loads(_optimal_board_text())
    baseline = ObjectiveBaseline.from_board(data)
    positions = {"U1": (10.0, 10.0), "R1": (12.0, 10.0)}
    before_dump = sexpdata.dumps(data)

    result = refine_placement(
        data,
        positions,
        {"R1"},
        weights=HPWL_ONLY,
        baseline=baseline,
    )

    assert result.actions_accepted == 0
    assert result.actions_rejected > 0
    assert result.objective_after == result.objective_before
    assert result.positions["R1"] == positions["R1"]
    assert sexpdata.dumps(data) == before_dump

    # Applying the unchanged result and saving through the shared writer
    # produces the same bytes as a fresh save of the untouched board.
    untouched = tmp_path / "untouched.kicad_pcb"
    untouched.write_text(_optimal_board_text(), encoding="utf-8")
    untouched_data = load_pcb(str(untouched))
    save_pcb(str(untouched), untouched_data)

    applied_path = tmp_path / "applied.kicad_pcb"
    applied_path.write_text(_optimal_board_text(), encoding="utf-8")
    applied = load_pcb(str(applied_path))
    apply_positions(applied, result.positions, rotations=result.rotations)
    save_pcb(str(applied_path), applied)

    assert applied_path.read_bytes() == untouched.read_bytes()


def test_apply_positions_leaves_unchanged_footprints_byte_identical() -> None:
    """Unchanged footprints are not rewritten; absent rotation stays absent."""
    text = _board(
        [
            _fp("R1", 10, 10, [_pad("1", net="N1"), _pad("2", at=(0.5, 0))]),
            _fp("R2", 20, 10, [_pad("1", net="N1"), _pad("2", at=(0.5, 0))]),
        ],
        nets=("N1",),
    )
    data = sexpdata.loads(text)
    r1_before = sexpdata.dumps(_footprint_node(data, "R1"))

    apply_positions(
        data,
        {"R1": (10.0, 10.0), "R2": (22.54, 10.0)},
        rotations={"R1": 0.0, "R2": 0.0},
    )

    assert sexpdata.dumps(_footprint_node(data, "R1")) == r1_before
    r2_at = next(
        sub
        for sub in _footprint_node(data, "R2")
        if isinstance(sub, list) and sub and str(sub[0]) == "at"
    )
    assert len(r2_at) == 3
    assert r2_at[1] == pytest.approx(22.54)
    assert r2_at[2] == pytest.approx(10.0)

    apply_positions(data, {"R1": (10.0, 10.0)}, rotations={"R1": 90.0})
    r1_at = next(
        sub
        for sub in _footprint_node(data, "R1")
        if isinstance(sub, list) and sub and str(sub[0]) == "at"
    )
    assert len(r1_at) == 4
    assert r1_at[3] == pytest.approx(90.0)


# ---------------------------------------------------------------------------
# 6. Cross-check with the A4 hard legality gate
# ---------------------------------------------------------------------------


def _assert_illegal_candidate_rejected(rule: str) -> None:
    data, positions, candidate, expected_rule = _blocked_board(rule)
    baseline = ObjectiveBaseline.from_board(data)
    objective = PlacementObjective(HPWL_ONLY, baseline)

    result = refine_placement(
        data,
        positions,
        {"R1"},
        weights=HPWL_ONLY,
        baseline=baseline,
    )

    assert result.actions_accepted == 0
    assert result.accepted_moves == 0
    assert result.accepted_rotations == 0
    assert result.actions_rejected > 0
    assert result.objective_after == result.objective_before
    assert result.positions["R1"] == positions["R1"]
    assert result.legality_after["gate_passed"] is True

    final_violations = measure_violations(
        data,
        result.positions,
        edge_clearance_mm=0.5,
        movable={"R1"},
    )
    assert hard_gate(final_violations, {"R1"}) == []

    candidate_positions = dict(positions)
    candidate_positions["R1"] = candidate
    candidate_data = copy.deepcopy(data)
    apply_positions(candidate_data, candidate_positions)
    j_candidate = objective.evaluate(candidate_data).j
    assert j_candidate is not None
    assert result.objective_before is not None
    assert j_candidate < result.objective_before

    candidate_violations = measure_violations(
        data,
        candidate_positions,
        edge_clearance_mm=0.5,
        movable={"R1"},
    )
    assert [violation.rule for violation in hard_gate(candidate_violations, {"R1"})] == [
        expected_rule
    ]


def test_overlap_candidate_rejected_by_hard_gate() -> None:
    _assert_illegal_candidate_rejected("overlap")


def test_outline_candidate_rejected_by_hard_gate() -> None:
    _assert_illegal_candidate_rejected("outline")


def test_keepout_candidate_rejected_by_hard_gate() -> None:
    _assert_illegal_candidate_rejected("keepout")


# ---------------------------------------------------------------------------
# 7. Locked footprints and tier-1 anchors stay fixed
# ---------------------------------------------------------------------------


def test_locked_and_tier1_anchor_footprints_never_change() -> None:
    """KiCad locked, locked_refs, and a J-prefixed connector all stay put."""
    u_pads = "".join(_pad(str(index), net=f"N{index}", at=(0, 0)) for index in range(1, 5))
    text = _board(
        [
            _fp("U1", 50, 20, u_pads),
            _fp("R1", 20, 20, [_pad("1", net="N1"), _pad("2", at=(0.5, 0))]),
            _fp(
                "R2",
                15,
                20,
                [_pad("1", net="N2"), _pad("2", at=(0.5, 0))],
                locked=True,
            ),
            _fp("R3", 10, 20, [_pad("1", net="N3"), _pad("2", at=(0.5, 0))]),
            _fp("J1", 5, 20, [_pad("1", net="N4"), _pad("2", at=(0.5, 0))]),
        ],
        width=80,
        nets=("N1", "N2", "N3", "N4"),
    )
    data = sexpdata.loads(text)
    original = _positions_from_data(data)
    baseline = ObjectiveBaseline.from_board(data)
    movable = {"R1", "R2", "R3", "J1"}
    assert _classify_footprint("J1", 2, "X") == 1

    result = refine_placement(
        data,
        original,
        movable,
        weights=HPWL_ONLY,
        baseline=baseline,
        locked_refs=["R3"],
    )

    assert result.positions["R1"] != original["R1"]
    for reference in ("R2", "R3", "J1"):
        assert result.positions[reference] == original[reference]
        assert result.rotations[reference] == 0.0
        original_rot = get_fp_at(_footprint_node(data, reference))[2]
        assert result.rotations[reference] == original_rot

    placed = copy.deepcopy(data)
    apply_positions(placed, result.positions, rotations=result.rotations)
    for reference in ("R2", "R3", "J1"):
        assert get_fp_at(_footprint_node(placed, reference)) == get_fp_at(
            _footprint_node(data, reference)
        )

    with pytest.raises(ValueError, match="locked_refs names unknown footprint"):
        refine_placement(
            data,
            original,
            {"R1"},
            weights=HPWL_ONLY,
            baseline=baseline,
            locked_refs=["NO_SUCH_REF"],
        )


# ---------------------------------------------------------------------------
# 8. Determinism
# ---------------------------------------------------------------------------


def test_refine_placement_is_deterministic() -> None:
    data = sexpdata.loads(_degraded_board_text())
    baseline = ObjectiveBaseline.from_board(data)
    positions = {"U1": (10.0, 10.0), "R1": (14.54, 10.0)}

    first = refine_placement(data, positions, {"R1"}, weights=HPWL_ONLY, baseline=baseline)
    second = refine_placement(data, positions, {"R1"}, weights=HPWL_ONLY, baseline=baseline)

    assert first.positions == second.positions
    assert first.rotations == second.rotations
    assert first.objective_before == second.objective_before
    assert first.objective_after == second.objective_after
    assert first.actions_attempted == second.actions_attempted
    assert first.actions_accepted == second.actions_accepted
    assert first.actions_rejected == second.actions_rejected
    assert first.accepted_moves == second.accepted_moves
    assert first.accepted_swaps == second.accepted_swaps
    assert first.accepted_rotations == second.accepted_rotations
    assert first.passes_completed == second.passes_completed
    assert first.stopped_reason == second.stopped_reason
    assert first.legality_before == second.legality_before
    assert first.legality_after == second.legality_after
    assert first.config == second.config


def test_plan_placement_refine_is_deterministic() -> None:
    data = sexpdata.loads(_degraded_board_text())

    first = plan_placement(data, iterations=5, weights=HPWL_ONLY, refine=True)
    second = plan_placement(data, iterations=5, weights=HPWL_ONLY, refine=True)

    assert first.refinement is not None
    assert second.refinement is not None
    assert first.positions == second.positions
    assert first.refinement.rotations == second.refinement.rotations
    assert first.refinement.actions_attempted == second.refinement.actions_attempted
    assert first.refinement.actions_accepted == second.refinement.actions_accepted
    assert first.refinement.actions_rejected == second.refinement.actions_rejected
    assert first.refinement.stopped_reason == second.refinement.stopped_reason


# ---------------------------------------------------------------------------
# 9. Budgets, stop reasons, config validation, defaults
# ---------------------------------------------------------------------------


def test_refinement_stops_at_max_actions() -> None:
    data = sexpdata.loads(_degraded_board_text())
    baseline = ObjectiveBaseline.from_board(data)

    result = refine_placement(
        data,
        {"U1": (10.0, 10.0), "R1": (14.54, 10.0)},
        {"R1"},
        weights=HPWL_ONLY,
        baseline=baseline,
        config=RefinementConfig(max_actions=1),
    )

    assert result.actions_attempted == 1
    assert result.actions_attempted == result.actions_accepted + result.actions_rejected
    assert result.stopped_reason == "max_actions"
    assert result.passes_completed == 0


def test_refinement_stops_at_time_limit() -> None:
    data = sexpdata.loads(_degraded_board_text())
    baseline = ObjectiveBaseline.from_board(data)
    ticks = iter((0.0, 100.0))

    result = refine_placement(
        data,
        {"U1": (10.0, 10.0), "R1": (14.54, 10.0)},
        {"R1"},
        weights=HPWL_ONLY,
        baseline=baseline,
        clock=lambda: next(ticks, 100.0),
    )

    assert result.stopped_reason == "time_limit"
    assert result.actions_attempted == 0
    assert result.passes_completed == 0


def test_refinement_reports_max_passes_and_converged() -> None:
    data = sexpdata.loads(_degraded_board_text())
    baseline = ObjectiveBaseline.from_board(data)
    start = {"U1": (10.0, 10.0), "R1": (14.54, 10.0)}

    max_passes = refine_placement(
        data,
        start,
        {"R1"},
        weights=HPWL_ONLY,
        baseline=baseline,
        config=RefinementConfig(max_passes=1, allow_rotations=False),
    )
    assert max_passes.passes_completed == 1
    assert max_passes.stopped_reason == "max_passes"
    assert max_passes.accepted_moves == 1

    converged = refine_placement(
        data,
        start,
        {"R1"},
        weights=HPWL_ONLY,
        baseline=baseline,
        config=RefinementConfig(max_passes=10),
    )
    assert converged.stopped_reason == "converged"
    assert converged.passes_completed == 2


@pytest.mark.parametrize(
    "kwargs",
    [
        {"move_steps_mm": ()},
        {"move_steps_mm": (0.0,)},
        {"move_steps_mm": (-1.0,)},
        {"move_steps_mm": (float("nan"),)},
        {"move_steps_mm": (float("inf"),)},
        {"max_passes": 0},
        {"max_actions": 0},
        {"time_limit_s": 0.0},
        {"time_limit_s": -1.0},
        {"time_limit_s": float("inf")},
        {"time_limit_s": float("nan")},
        {"eps": -1e-9},
        {"eps": float("inf")},
        {"eps": float("nan")},
    ],
)
def test_refinement_config_rejects_invalid_values(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        RefinementConfig(**kwargs)


def test_refinement_default_constants() -> None:
    assert DEFAULT_MOVE_STEPS_MM == (2.54, 1.27)
    assert DEFAULT_MAX_PASSES == 4
    assert DEFAULT_MAX_ACTIONS == 120
    assert DEFAULT_TIME_LIMIT_S == 15.0
    assert DEFAULT_ACCEPT_EPS == 1e-9
    config = RefinementConfig()
    assert config.as_dict() == {
        "move_steps_mm": [2.54, 1.27],
        "max_passes": 4,
        "max_actions": 120,
        "time_limit_s": 15.0,
        "eps": 1e-9,
        "allow_anchor_actions": False,
        "allow_rotations": True,
    }


# ---------------------------------------------------------------------------
# 10. Planner default is off; opt-in returns the refinement result
# ---------------------------------------------------------------------------


def test_plan_placement_default_refine_is_off_and_opt_in_returns_refinement() -> None:
    data = sexpdata.loads(_degraded_board_text())

    default_plan = plan_placement(data, iterations=5, weights=HPWL_ONLY)
    refined_plan = plan_placement(data, iterations=5, weights=HPWL_ONLY, refine=True)

    assert default_plan.refinement is None
    assert default_plan.positions == default_plan.legalization.positions
    assert refined_plan.refinement is not None
    assert refined_plan.positions == refined_plan.refinement.positions


# ---------------------------------------------------------------------------
# 11. Real board comparison
# ---------------------------------------------------------------------------


def test_real_board_refinement_is_monotone_legal_and_keeps_fixed_parts() -> None:
    """``board_mozc_dial`` legalized plan vs refined plan under default caps."""
    data = load_pcb(str(MOZC_DIAL))
    weights = ObjectiveWeights()
    baseline = ObjectiveBaseline.from_board(data)
    objective = PlacementObjective(weights, baseline)

    legalized_plan = plan_placement(data, iterations=30, weights=weights)
    refined_plan = plan_placement(data, iterations=30, weights=weights, refine=True)
    refinement = refined_plan.refinement
    assert refinement is not None
    assert legalized_plan.refinement is None

    legalized_board = copy.deepcopy(data)
    apply_positions(legalized_board, legalized_plan.positions)
    j_before = objective.evaluate(legalized_board).j
    assert j_before is not None
    assert refinement.objective_before == pytest.approx(j_before, abs=1e-9)

    if refinement.actions_accepted > 0:
        assert refinement.objective_after is not None
        assert refinement.objective_after <= refinement.objective_before - DEFAULT_ACCEPT_EPS
    else:
        assert refinement.objective_after == refinement.objective_before

    assert refinement.legality_after["gate_passed"] is True
    final_violations = measure_violations(
        data,
        refinement.positions,
        edge_clearance_mm=0.5,
        movable=set(refined_plan.movable),
        rotations=refinement.rotations,
    )
    assert hard_gate(final_violations, set(refined_plan.movable)) == []

    for node in data:
        if not (isinstance(node, list) and node and str(node[0]) == "footprint"):
            continue
        reference = get_fp_property(node, "Reference") or ""
        if reference in refined_plan.movable:
            continue
        assert refined_plan.positions[reference] == legalized_plan.positions[reference]
        assert refinement.rotations[reference] == pytest.approx(get_fp_at(node)[2])


# ---------------------------------------------------------------------------
# 12. MCP placement job
# ---------------------------------------------------------------------------


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def placement_tools():
    from kcaa.tools.pcb_placement_tools import register_pcb_placement_tools

    mock = _MockMCP()
    register_pcb_placement_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def score_tool():
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools["score_placement"]


async def _wait_terminal(tools: dict, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = await tools["get_placement_job_status"](job_id)
        if last.get("state") in {"done", "cancelled", "failed", "conflict"}:
            return last
        await asyncio.sleep(0.01)
    raise AssertionError(f"placement job {job_id} did not finish; last status {last}")


async def _run_job(tools: dict, path: Path, **kwargs) -> tuple[dict, dict]:
    start = await tools["start_placement_job"](str(path), **kwargs)
    status = await _wait_terminal(tools, start["job_id"])
    return start, status


def test_mcp_job_reports_refinement_and_matches_score_tool(
    placement_tools, score_tool, tmp_path: Path
) -> None:
    board = tmp_path / "job_refine.kicad_pcb"
    board.write_text(_degraded_board_text(), encoding="utf-8")
    before_data = load_pcb(str(board))
    baseline_dict = ObjectiveBaseline.from_board(before_data).as_dict()

    start, status = asyncio.run(_run_job(placement_tools, board, iterations=5, dry_run=False))

    assert status["state"] == "done", status
    assert start["refine"] is True
    result = status["result"]
    refinement = result["placement"]["refinement"]
    assert refinement is not None
    assert {
        "objective_before",
        "objective_after",
        "legality_before",
        "legality_after",
        "actions_attempted",
        "actions_accepted",
        "actions_rejected",
        "accepted_moves",
        "accepted_swaps",
        "accepted_rotations",
        "passes_completed",
        "stopped_reason",
        "config",
    } <= set(refinement)
    assert "positions" not in refinement
    assert "rotations" not in refinement
    assert refinement["objective_after"] is not None
    assert result["objective_after"] == round(refinement["objective_after"], 6)

    score = asyncio.run(score_tool(str(board), baseline=baseline_dict, weights=None))
    assert round(refinement["objective_after"], 6) == score["objective"]

    board_without = tmp_path / "job_no_refine.kicad_pcb"
    board_without.write_text(_degraded_board_text(), encoding="utf-8")
    start_without, status_without = asyncio.run(
        _run_job(placement_tools, board_without, iterations=5, refine=False)
    )
    assert status_without["state"] == "done", status_without
    assert start_without["refine"] is False
    assert status_without["result"]["placement"]["refinement"] is None
