"""Unit tests for the shared placement objective and its score-tool report.

HPWL and decap expectations are pinned to the values the old inline
implementation in ``score_placement`` produced, so the extraction is verified
as behaviour preserving rather than merely self-consistent.  Density is pinned
to the issue #433 courtyard-area-fraction caliber; the legacy count is kept as
the ``peak_component_count`` diagnostic.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from kcaa.placement.objective import (
    DENSITY_GRID_MM,
    ObjectiveBaseline,
    ObjectiveWeights,
    PlacementObjective,
    decap_proximity_mm,
    hpwl_mm,
    peak_density,
    worst_contributors,
)
from kcaa.utils.pcb_sexp_utils import load_pcb

_FIXTURE_DIR = Path(__file__).resolve().parent.parent / "tools" / "fixtures"

# Real fixture with non-zero HPWL, courtyard geometry and five footprints.
# The old inline score_placement loop produced HPWL 82.61 here.
BOARD_FIXTURE = _FIXTURE_DIR / "test_group_placement.kicad_pcb"

# Synthetic two-footprint boards are used only where no repository fixture has
# the required topology (an IC power pad sharing a supply net with a decap).
_BOARD_TEMPLATE = """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (layers
        (0 "F.Cu" signal)
        (2 "B.Cu" signal)
    )
    (net "GND")
    (net "VCC")
    (footprint "Test:U1"
        (layer "F.Cu")
        (at {u1_x} 10)
        (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect
            (start -2 -2)
            (end 2 2)
            (stroke (width 0.05) (type solid))
            (fill none)
            (layer "F.CrtYd")
        )
        (pad "1" smd rect
            (at 0 0)
            (size 0.5 0.5)
            (layers "F.Cu" "F.Mask" "F.Paste")
            (net "VCC")
        )
        (pad "2" smd rect
            (at 2 0)
            (size 0.5 0.5)
            (layers "F.Cu" "F.Mask" "F.Paste")
            (net "GND")
        )
    )
{decap}
)
"""

_DECAP = """    (footprint "Test:C1"
        (layer "F.Cu")
        (at {c1_x} 10)
        (property "Reference" "C1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect
            (start -1 -1)
            (end 1 1)
            (stroke (width 0.05) (type solid))
            (fill none)
            (layer "F.CrtYd")
        )
        (pad "1" smd rect
            (at 0 0)
            (size 0.5 0.5)
            (layers "F.Cu" "F.Mask" "F.Paste")
            (net "GND")
        )
        (pad "2" smd rect
            (at 0.5 0)
            (size 0.5 0.5)
            (layers "F.Cu" "F.Mask" "F.Paste")
            (net "VCC")
        )
    )"""


def _write_board(
    tmp_path: Path,
    *,
    c1_x: float = 12.0,
    include_decap: bool = True,
) -> str:
    """Write a two-footprint board: U1 (VCC/GND pads) plus an optional decap C1.

    C1's first pad is GND and its second pad is VCC, so recording the ground
    pad instead of the supply pad changes the decap metric observably.
    """
    decap = _DECAP.format(c1_x=c1_x) if include_decap else ""
    path = tmp_path / "synthetic.kicad_pcb"
    path.write_text(_BOARD_TEMPLATE.format(u1_x=10.0, decap=decap), encoding="utf-8")
    return str(path)


class _MockMCP:
    """Minimal FastMCP stand-in that captures ``@mcp.tool()`` functions."""

    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def score_placement():
    """The score tool coroutine, captured without a running MCP server."""
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools["score_placement"]


def test_hpwl_matches_previous_inline_implementation() -> None:
    """HPWL on test_group_placement.kicad_pcb equals the old score-tool value.

    The pre-extraction inline loop produced 82.61 (unrounded
    82.61000000000003) for this board.
    """
    data = load_pcb(str(BOARD_FIXTURE))

    assert hpwl_mm(data) == pytest.approx(82.61, abs=1e-9)
    assert round(hpwl_mm(data), 2) == 82.61


def test_peak_density_is_courtyard_area_fraction() -> None:
    """Density on test_group_placement.kicad_pcb is courtyard area fraction.

    Board bounds 0..200 x 0..120 mm -> a 40 x 24 grid of 5 mm cells
    (24 000 mm^2 total).  Courtyard boxes and areas:

        J3  9.42 x 10.64 = 100.2288
        C1  2.96 x  1.46 =   4.3216
        D1  4.70 x  2.30 =  10.8100
        R2  2.96 x  1.46 =   4.3216
        R1  2.96 x  1.46 =   4.3216
        total               124.0036 mm^2 -> mean 124.0036 / 24000

    J3 spans x 92.37..101.79, y 74.69..85.33, so it covers the cells
    (95..100) x (75..80) and (95..100) x (80..85) completely: 25 mm^2 of
    courtyard in a 25 mm^2 cell -> fraction 1.0.  Those are the only peak
    cells; the lexicographically smallest is (ix, iy) = (19, 15), whose
    centre is (97.5, 77.5).  The legacy count caliber still reports one
    courtyard centre per cell; its first peak cell was (19, 16) = (97.5,
    82.5), which the area peak legitimately outranks.
    """
    data = load_pcb(str(BOARD_FIXTURE))

    density = peak_density(data)

    assert density.peak == pytest.approx(25.0 / 25.0, abs=1e-12)
    assert density.mean == pytest.approx(124.0036 / 24000.0, abs=1e-12)
    assert density.peak_component_count == 1
    assert density.hotspot_x == pytest.approx(97.5)
    assert density.hotspot_y == pytest.approx(77.5)
    assert density.grid_size_mm == DENSITY_GRID_MM == 5.0


def test_decap_proximity_matches_previous_behaviour(tmp_path: Path) -> None:
    """Decap proximity uses the supply pad, never the ground-return pad.

    U1's VCC pad is at (10, 10).  C1 sits at (12, 10): pad 1 is GND at
    (12, 10), pad 2 is VCC at (12.5, 10).  The supply pad is therefore
    2.5 mm from the IC power pad.  If the ground exclusion were dropped, C1
    would record its GND pad, no IC power pad shares that net, and the result
    would be ``None`` instead of 2.5.
    """
    data = load_pcb(_write_board(tmp_path))

    assert decap_proximity_mm(data) == pytest.approx(2.5)


def test_board_without_decaps_omits_decap_term(tmp_path: Path) -> None:
    """No decaps -> ``None`` metric and the decap weight leaves ``J``'s basis."""
    data = load_pcb(_write_board(tmp_path, include_decap=False))

    weights = ObjectiveWeights(hpwl=1.0, density=0.3, decap=0.2)
    baseline = ObjectiveBaseline(hpwl_mm=2.5, peak_density=1.0, decap_proximity_mm=2.5)
    result = PlacementObjective(weights, baseline).evaluate(data)

    assert result.decap_proximity_mm is None
    assert result.decap_term is None
    # HPWL is 0.0 (U1 is the only footprint, so no net has two pads) and the
    # density peak is 16/25 = 0.64 (U1's 4x4 courtyard fills the 5 mm cell).
    # Under the count caliber this was 1/1; the baseline 1.0 is an arbitrary
    # fraction here, so the term is 0.64/1.0.
    # J = 1.0 * 0.0 + 0.3 * 0.64 = 0.192.
    assert result.effective_weight_sum == pytest.approx(1.3)
    assert result.j == pytest.approx(0.192)


def test_objective_matches_hand_computed_value(tmp_path: Path) -> None:
    """J equals the arithmetic below for the two-footprint board.

    Board metrics: HPWL = (12.5 - 10) + 0 = 2.5 mm (VCC pads; the GND pads
    coincide); decap proximity 2.5 mm.  Courtyard area fraction: the fallback
    board bounds are the footprint union + 5 mm -> (3, 3)..(18, 16), a
    3 x 3 grid of 5 mm cells.  U1's 4x4 courtyard sits wholly in cell
    (1, 1) = 16 mm^2 and C1's 2x2 courtyard adds 4 mm^2 to the same cell,
    so the peak fraction is 20/25 = 0.8 (the count caliber reported 2 here).

    Baseline: HPWL_0 = 5.0, peak_0 = 4.0, decap_0 = 5.0.
    Weights: 1.0 / 0.3 / 0.2.

      hpwl term    = 2.5 / 5.0 = 0.5    -> 1.0 * 0.5 = 0.5
      density term = 0.8 / 4.0 = 0.2    -> 0.3 * 0.2 = 0.06
      decap term   = 2.5 / 5.0 = 0.5    -> 0.2 * 0.5 = 0.1
      J = 0.5 + 0.06 + 0.1 = 0.66; effective weight sum = 1.0 + 0.3 + 0.2 = 1.5
    """
    data = load_pcb(_write_board(tmp_path))
    objective = PlacementObjective(
        ObjectiveWeights(),
        ObjectiveBaseline(hpwl_mm=5.0, peak_density=4.0, decap_proximity_mm=5.0),
    )

    result = objective.evaluate(data)

    assert result.hpwl_mm == pytest.approx(2.5)
    assert result.peak_density == pytest.approx(0.8)
    assert result.peak_component_count == 2
    assert result.decap_proximity_mm == pytest.approx(2.5)
    assert result.hpwl_term == pytest.approx(0.5)
    assert result.density_term == pytest.approx(0.2)
    assert result.decap_term == pytest.approx(0.5)
    assert result.j == pytest.approx(0.66)
    assert result.effective_weight_sum == pytest.approx(1.5)


def test_weight_change_shifts_j_by_predicted_amount(tmp_path: Path) -> None:
    """Raising w_hpwl from 1.0 to 2.0 adds (2.0 - 1.0) * 0.5 = 0.5 to J."""
    data = load_pcb(_write_board(tmp_path))
    baseline = ObjectiveBaseline(hpwl_mm=5.0, peak_density=4.0, decap_proximity_mm=5.0)

    default_j = PlacementObjective(ObjectiveWeights(), baseline).evaluate(data).j
    heavier_j = (
        PlacementObjective(
            ObjectiveWeights(hpwl=2.0, density=0.3, decap=0.2),
            baseline,
        )
        .evaluate(data)
        .j
    )

    assert heavier_j - default_j == pytest.approx(0.5)


def test_moving_footprint_farther_increases_hpwl_term(tmp_path: Path) -> None:
    """HPWL and its normalized term grow when a decap moves away from the IC."""
    near = load_pcb(_write_board(tmp_path))
    far = load_pcb(_write_board(tmp_path, c1_x=20.0))
    baseline = ObjectiveBaseline(hpwl_mm=5.0, peak_density=4.0, decap_proximity_mm=5.0)
    objective = PlacementObjective(ObjectiveWeights(), baseline)

    near_result = objective.evaluate(near)
    far_result = objective.evaluate(far)

    assert far_result.hpwl_mm > near_result.hpwl_mm
    assert far_result.hpwl_term is not None
    assert near_result.hpwl_term is not None
    assert far_result.hpwl_term > near_result.hpwl_term
    assert far_result.j > near_result.j


def test_zero_baseline_omits_term_instead_of_raising(tmp_path: Path) -> None:
    """A zero HPWL baseline drops that term; the other terms still evaluate."""
    data = load_pcb(_write_board(tmp_path))
    result = PlacementObjective(
        ObjectiveWeights(),
        ObjectiveBaseline(hpwl_mm=0.0, peak_density=4.0, decap_proximity_mm=5.0),
    ).evaluate(data)

    assert result.hpwl_term is None
    # Same board as above: peak fraction 0.8 / baseline 4.0 = 0.2, decap 0.5.
    # J = 0.3 * 0.2 + 0.2 * 0.5 = 0.16 (HPWL omitted).
    assert result.density_term == pytest.approx(0.2)
    assert result.decap_term == pytest.approx(0.5)
    assert result.j == pytest.approx(0.16)
    assert result.effective_weight_sum == pytest.approx(0.5)


def test_invalid_weights_are_rejected() -> None:
    """Negative and all-zero weights raise ``ValueError``."""
    with pytest.raises(ValueError, match="must be >= 0"):
        ObjectiveWeights(hpwl=1.0, density=-0.3, decap=0.2)
    with pytest.raises(ValueError, match="must be >= 0"):
        ObjectiveWeights.from_mapping({"hpwl": -0.5})
    with pytest.raises(ValueError, match="At least one objective weight"):
        ObjectiveWeights(hpwl=0.0, density=0.0, decap=0.0)
    with pytest.raises(ValueError, match="Unknown objective weight"):
        ObjectiveWeights.from_mapping({"hpwl_mm": 1.0})


def test_score_placement_without_baseline_reports_legacy_keys(score_placement) -> None:
    """No baseline -> ``objective`` is None and the legacy report is unchanged.

    The pinned values are those the pre-extraction tool returned for
    test_group_placement.kicad_pcb.
    """
    result = asyncio.run(score_placement(str(BOARD_FIXTURE)))

    assert result["objective"] is None
    assert result["objective_terms"] == {"hpwl": None, "density": None, "decap": None}
    assert result["hpwl_mm"] == 82.61
    assert result["congestion"] == {
        # Area fraction (J3 fills two 5 mm cells completely) plus the legacy
        # count diagnostic; the old ``peak_density`` was the count 1.
        "peak_density": 1.0,
        "mean_density": 0.005167,
        "peak_component_count": 1,
        "hotspot_x": 97.5,
        "hotspot_y": 77.5,
        "grid_size_mm": 5.0,
    }
    assert result["decap_proximity_mm"] is None
    assert result["worst_contributors"] == [
        {"reference": "C1", "avg_displacement_mm": 11.5},
        {"reference": "R2", "avg_displacement_mm": 7.15},
        {"reference": "R1", "avg_displacement_mm": 5.91},
        {"reference": "D1", "avg_displacement_mm": 5.07},
        {"reference": "J3", "avg_displacement_mm": 4.2},
    ]
    assert result["objective_basis"] == {
        "baseline": None,
        "weights": {
            "hpwl": 1.0,
            "density": 0.3,
            "decap": 0.2,
            "netclass_power": None,
            "netclass_high_speed": None,
            "netclass_differential": None,
            "netclass_default": None,
        },
        "effective_weight_sum": None,
        "baseline_supplied": False,
        "netclass_hpwl": result["netclass_hpwl"],
    }


def test_score_objective_equals_placement_objective(tmp_path: Path, score_placement) -> None:
    """The tool's ``objective`` is the objective module's J rounded to 6 decimals."""
    path = _write_board(tmp_path)
    baseline = {"hpwl_mm": 5.0, "peak_density": 4.0, "decap_proximity_mm": 5.0}
    weights = {"hpwl": 1.0, "density": 0.3, "decap": 0.2}

    reported = asyncio.run(score_placement(path, baseline=baseline, weights=weights))
    expected = PlacementObjective(
        ObjectiveWeights.from_mapping(weights),
        ObjectiveBaseline.from_mapping(baseline),
    ).evaluate(load_pcb(path))

    assert reported["objective"] == round(expected.j, 6) == 0.66
    assert reported["objective_basis"] == {
        "baseline": baseline,
        "weights": {
            "hpwl": 1.0,
            "density": 0.3,
            "decap": 0.2,
            "netclass_power": None,
            "netclass_high_speed": None,
            "netclass_differential": None,
            "netclass_default": None,
        },
        "effective_weight_sum": expected.effective_weight_sum,
        "baseline_supplied": True,
        "netclass_hpwl": reported["netclass_hpwl"],
    }


def test_score_exposes_shared_normalized_terms(tmp_path: Path, score_placement) -> None:
    """``objective_terms`` are the objective module's exact normalized components."""
    path = _write_board(tmp_path)
    baseline = {"hpwl_mm": 5.0, "peak_density": 4.0, "decap_proximity_mm": 5.0}
    weights = {"hpwl": 1.0, "density": 0.3, "decap": 0.2}

    reported = asyncio.run(score_placement(path, baseline=baseline, weights=weights))
    expected = PlacementObjective(
        ObjectiveWeights.from_mapping(weights),
        ObjectiveBaseline.from_mapping(baseline),
    ).evaluate(load_pcb(path))

    assert reported["objective_terms"] == {
        "hpwl": expected.hpwl_term,
        "density": expected.density_term,
        "decap": expected.decap_term,
    }
    assert reported["objective_terms"]["hpwl"] == pytest.approx(0.5)
    assert reported["objective_terms"]["density"] == pytest.approx(0.2)
    assert reported["objective_terms"]["decap"] == pytest.approx(0.5)


def test_omitted_term_is_reported_as_none_not_zero(tmp_path: Path, score_placement) -> None:
    """A term omitted for lack of a decap metric stays ``None``, never ``0.0``."""
    path = _write_board(tmp_path, include_decap=False)
    baseline = {"hpwl_mm": 2.5, "peak_density": 1.0, "decap_proximity_mm": 2.5}

    reported = asyncio.run(score_placement(path, baseline=baseline))

    assert reported["objective_terms"]["decap"] is None
    assert reported["objective_terms"]["hpwl"] is not None
    assert reported["objective_terms"]["density"] is not None


def test_score_placement_is_deterministic(tmp_path: Path, score_placement) -> None:
    """Two identical calls on the same board return identical output."""
    path = _write_board(tmp_path)
    baseline = {"hpwl_mm": 5.0, "peak_density": 4.0, "decap_proximity_mm": 5.0}

    first = asyncio.run(score_placement(path, baseline=baseline))
    second = asyncio.run(score_placement(path, baseline=baseline))

    assert first == second


def test_worst_contributors_is_diagnostic_order() -> None:
    """Worst contributors rank footprints by mean net-centroid displacement."""
    data = load_pcb(str(BOARD_FIXTURE))

    ranked = worst_contributors(data)

    assert [c.reference for c in ranked] == ["C1", "R2", "R1", "D1", "J3"]
    assert ranked[0].avg_displacement_mm == pytest.approx(11.5032, abs=1e-4)


@pytest.mark.parametrize(
    "baseline",
    [
        ObjectiveBaseline(hpwl_mm=None, peak_density=None, decap_proximity_mm=None),
        ObjectiveBaseline(hpwl_mm=0.0, peak_density=0.0, decap_proximity_mm=0.0),
    ],
)
def test_all_terms_omitted_yields_none_j(baseline: ObjectiveBaseline) -> None:
    """An undefined objective is None, never 0.0 (which would read as perfect)."""
    data = load_pcb(str(BOARD_FIXTURE))

    result = PlacementObjective(ObjectiveWeights(), baseline).evaluate(data)

    assert result.hpwl_term is None
    assert result.density_term is None
    assert result.decap_term is None
    assert result.effective_weight_sum == 0.0
    assert result.j is None


def test_score_with_no_contributing_terms_reports_none(score_placement) -> None:
    """``score_placement`` reports objective None when no term contributes."""
    reported = asyncio.run(score_placement(str(BOARD_FIXTURE), baseline={}))

    assert reported["objective"] is None
    assert reported["objective_terms"] == {"hpwl": None, "density": None, "decap": None}
    assert reported["objective_basis"]["effective_weight_sum"] == 0.0
    assert reported["objective_basis"]["baseline_supplied"] is True
