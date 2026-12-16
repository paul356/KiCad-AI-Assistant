"""Tests for the ``place_components_analytic`` MCP tool.

The tool must report the shared objective from
:mod:`kcaa.placement.objective` — the same numbers ``score_placement``
produces — before and after placement.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil

import pytest
import sexpdata

from kcaa.placement.objective import (
    ObjectiveBaseline,
    ObjectiveWeights,
    PlacementObjective,
)
from kcaa.utils.pcb_footprint_utils import get_fp_at, get_fp_property
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

FIXTURE = Path(__file__).parent / "fixtures" / "board_mozc_dial.kicad_pcb"
ITERATIONS = 30
DEFAULT_WEIGHTS = {"hpwl": 1.0, "density": 0.3, "decap": 0.2}


class _MockMCP:
    """Minimal FastMCP stand-in that captures ``@mcp.tool()`` functions."""

    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def placement_tool():
    from kcaa.tools.pcb_placement_tools import register_pcb_placement_tools

    mock = _MockMCP()
    register_pcb_placement_tools(mock)
    return mock.tools["place_components_analytic"]


@pytest.fixture(scope="module")
def score_tool():
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools["score_placement"]


@pytest.fixture()
def board_path(tmp_path: Path) -> Path:
    target = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, target)
    return target


def _footprint_node(data: list, reference: str) -> list:
    for node in data:
        if isinstance(node, list) and node and _sym(node[0]) == "footprint":
            if (get_fp_property(node, "Reference") or "") == reference:
                return node
    raise AssertionError(f"fixture has no footprint {reference!r}")


def _round_metric(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


def test_tool_reports_shared_objective(placement_tool, board_path: Path) -> None:
    """Reported before/after values are exactly ``PlacementObjective.evaluate``."""
    before_data = load_pcb(str(board_path))
    baseline = ObjectiveBaseline.from_board(before_data)
    objective = PlacementObjective(ObjectiveWeights(), baseline)

    result = asyncio.run(placement_tool(str(board_path), iterations=ITERATIONS))

    assert result["success"] is True
    assert result["improved"] is True
    assert result["objective_before"] == round(objective.evaluate(before_data).j, 6)

    saved = load_pcb(str(board_path))
    after = objective.evaluate(saved)
    assert result["objective_after"] == round(after.j, 6)
    assert result["objective_after"] < result["objective_before"]
    assert result["terms_before"] == {"hpwl": 1.0, "density": 1.0, "decap": 1.0}
    assert result["terms_after"] == {
        "hpwl": after.hpwl_term,
        "density": after.density_term,
        "decap": after.decap_term,
    }
    assert result["metrics_after"] == {
        "hpwl_mm": _round_metric(after.hpwl_mm),
        "peak_density": after.peak_density,
        "decap_proximity_mm": _round_metric(after.decap_proximity_mm),
    }
    assert result["effective_weight_sum"] == after.effective_weight_sum


def test_placement_tool_and_score_tool_agree(placement_tool, score_tool, board_path: Path) -> None:
    """The placer's after-report and the score tool report the same J and terms."""
    before_data = load_pcb(str(board_path))
    baseline = ObjectiveBaseline.from_board(before_data).as_dict()

    placement = asyncio.run(placement_tool(str(board_path), iterations=ITERATIONS))
    score = asyncio.run(score_tool(str(board_path), baseline=baseline, weights=DEFAULT_WEIGHTS))

    assert placement["objective_after"] == score["objective"]
    assert placement["terms_after"] == score["objective_terms"]
    assert placement["effective_weight_sum"] == score["objective_basis"]["effective_weight_sum"]


def test_dry_run_does_not_modify_the_board(placement_tool, board_path: Path) -> None:
    """``dry_run=True`` computes and reports without writing or backing up."""
    original = board_path.read_bytes()

    result = asyncio.run(placement_tool(str(board_path), iterations=10, dry_run=True))

    assert result["success"] is True
    assert result["dry_run"] is True
    assert result["backup_path"] is None
    assert board_path.read_bytes() == original
    assert not board_path.with_suffix(".kicad_pcb.bak").exists()


def test_tool_never_moves_a_locked_footprint(placement_tool, board_path: Path) -> None:
    """A locked footprint is bit-identical after a full placement run."""
    data = load_pcb(str(board_path))
    from kcaa.placement.analytic import _build_cells

    reference = next(cell.reference for cell in _build_cells(data) if cell.movable)
    node = _footprint_node(data, reference)
    before = get_fp_at(node)
    node.append([sexpdata.Symbol("locked"), sexpdata.Symbol("yes")])
    save_pcb(str(board_path), data)

    result = asyncio.run(placement_tool(str(board_path), iterations=10))

    assert result["success"] is True
    saved = load_pcb(str(board_path))
    assert get_fp_at(_footprint_node(saved, reference)) == before


def test_tool_rejects_invalid_arguments(placement_tool, board_path: Path) -> None:
    """Invalid weights and iteration counts are errors, not silent defaults."""
    negative = asyncio.run(placement_tool(str(board_path), weights={"hpwl": -1.0}))
    zero = asyncio.run(
        placement_tool(str(board_path), weights={"hpwl": 0.0, "density": 0.0, "decap": 0.0})
    )
    iterations = asyncio.run(placement_tool(str(board_path), iterations=0))

    assert "error" in negative
    assert "error" in zero
    assert "error" in iterations
