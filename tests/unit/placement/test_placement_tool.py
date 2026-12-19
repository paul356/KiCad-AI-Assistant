"""Tests for the ``start_placement_job`` job and its status/cancel tools.

The job must report the shared objective from :mod:`kcaa.placement.objective`
— the same numbers ``score_placement`` produces — and it must be cancellable
without touching the board file.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import shutil
import threading
import time

import pytest
import sexpdata

from kcaa.placement.objective import (
    ObjectiveBaseline,
    ObjectiveWeights,
    PlacementObjective,
)
import kcaa.tools.pcb_placement_tools as placement_module
from kcaa.utils.pcb_footprint_utils import get_fp_at, get_fp_property
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

FIXTURE = Path(__file__).parent / "fixtures" / "board_mozc_dial.kicad_pcb"
EMPTY_FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "tools"
    / "fixtures"
    / "test_board_four_layers.kicad_pcb"
)
ITERATIONS = 30
DEFAULT_WEIGHTS = {"hpwl": 1.0, "density": 0.3, "decap": 0.2}
TERMINAL = frozenset({"done", "cancelled", "failed", "conflict"})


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


@pytest.fixture()
def board_path(tmp_path: Path) -> Path:
    target = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, target)
    return target


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def _wait_terminal(tools: dict, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = await tools["get_placement_job_status"](job_id)
        if last.get("state") in TERMINAL:
            return last
        await asyncio.sleep(0.01)
    raise AssertionError(f"placement job {job_id} did not finish; last status {last}")


async def _wait_iteration(tools: dict, job_id: str, minimum: int, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = await tools["get_placement_job_status"](job_id)
        if last.get("state") in TERMINAL or last.get("iteration", 0) >= minimum:
            return last
        await asyncio.sleep(0.005)
    raise AssertionError(f"placement job {job_id} never reached iteration {minimum}: {last}")


def _run_placement(tools: dict, path: Path, **kwargs) -> tuple[dict, dict]:
    async def scenario() -> tuple[dict, dict]:
        start = await tools["start_placement_job"](str(path), **kwargs)
        status = await _wait_terminal(tools, start["job_id"])
        return start, status

    return asyncio.run(scenario())


def _footprint_node(data: list, reference: str) -> list:
    for node in data:
        if isinstance(node, list) and node and _sym(node[0]) == "footprint":
            if (get_fp_property(node, "Reference") or "") == reference:
                return node
    raise AssertionError(f"fixture has no footprint {reference!r}")


def _movable_reference(data: list) -> str:
    from kcaa.placement.analytic import _build_cells

    return next(cell.reference for cell in _build_cells(data) if cell.movable)


def _round_metric(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


def test_tool_reports_shared_objective(placement_tools, board_path: Path) -> None:
    """Reported before/after values are exactly ``PlacementObjective.evaluate``."""
    before_data = load_pcb(str(board_path))
    baseline = ObjectiveBaseline.from_board(before_data)
    objective = PlacementObjective(ObjectiveWeights(), baseline)

    start, status = _run_placement(placement_tools, board_path, iterations=ITERATIONS)

    assert start["state"] == "queued"
    assert status["state"] == "done", status
    result = status["result"]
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
        "hpwl_weighted_mm": _round_metric(after.hpwl_weighted_mm),
        "peak_density": round(after.peak_density, 6),
        "mean_density": round(after.mean_density, 6),
        "peak_component_count": after.peak_component_count,
        "decap_proximity_mm": _round_metric(after.decap_proximity_mm),
    }
    assert result["effective_weight_sum"] == after.effective_weight_sum


def test_job_reports_weighted_hpwl_and_netclass_report(placement_tools, board_path: Path) -> None:
    """Done-job payload carries both HPWL calibers and the weight audit.

    ``board_path`` copies a fixture with no readable project, so every net
    weighs 1.0 and the two values must be identical at the reported precision.
    """
    _, status = _run_placement(placement_tools, board_path, iterations=5, dry_run=True)

    assert status["state"] == "done", status
    result = status["result"]
    for metrics in (result["metrics_before"], result["metrics_after"]):
        assert "hpwl_weighted_mm" in metrics
        assert metrics["hpwl_weighted_mm"] == metrics["hpwl_mm"]
    report = result["netclass_hpwl"]
    assert report["category_weights"] == {
        "power": 2.0,
        "high_speed": 3.0,
        "differential": 2.0,
        "default": 1.0,
    }
    assert report["classes"] == []
    assert report["unassigned"]["weight"] == 1.0
    assert all(weight == 1.0 for weight in report["net_weights"].values())


def test_placement_tool_and_score_tool_agree(placement_tools, score_tool, board_path: Path) -> None:
    """The placer's after-report and the score tool report the same J and terms."""
    before_data = load_pcb(str(board_path))
    baseline = ObjectiveBaseline.from_board(before_data).as_dict()

    _, status = _run_placement(placement_tools, board_path, iterations=ITERATIONS)
    result = status["result"]
    score = asyncio.run(score_tool(str(board_path), baseline=baseline, weights=DEFAULT_WEIGHTS))

    assert result["objective_after"] == score["objective"]
    assert result["terms_after"] == score["objective_terms"]
    assert result["effective_weight_sum"] == score["objective_basis"]["effective_weight_sum"]


def test_dispatch_returns_in_under_one_second(placement_tools, board_path: Path) -> None:
    """Starting the benchmark job must not block on the solve."""

    async def scenario() -> float:
        started = time.monotonic()
        start = await asyncio.wait_for(
            placement_tools["start_placement_job"](str(board_path), iterations=100),
            timeout=1.0,
        )
        elapsed = time.monotonic() - started
        await placement_tools["cancel_placement_job"](start["job_id"])
        await _wait_terminal(placement_tools, start["job_id"], timeout=30.0)
        return elapsed

    elapsed = asyncio.run(scenario())

    assert elapsed < 1.0, f"dispatch blocked for {elapsed:.3f} s"


def test_dry_run_leaves_board_mtime_and_bytes_unchanged(placement_tools, board_path: Path) -> None:
    """``dry_run`` computes and reports without touching the board at all."""
    original = board_path.read_bytes()
    mtime_ns = board_path.stat().st_mtime_ns

    _, status = _run_placement(placement_tools, board_path, iterations=10, dry_run=True)

    assert status["state"] == "done"
    assert status["result"]["dry_run"] is True
    assert status["result"]["backup_path"] is None
    assert board_path.read_bytes() == original
    assert board_path.stat().st_mtime_ns == mtime_ns
    assert not board_path.with_suffix(".kicad_pcb.bak").exists()


def test_cancel_mid_run_leaves_board_byte_identical(placement_tools, board_path: Path) -> None:
    """A cancellation observed at an iteration boundary never writes the board."""
    before_hash = _sha256(board_path)
    before_mtime = board_path.stat().st_mtime_ns

    async def scenario() -> tuple[dict, int]:
        start = await placement_tools["start_placement_job"](str(board_path), iterations=500)
        running = await _wait_iteration(placement_tools, start["job_id"], 1)
        assert running["state"] == "running", running
        iteration_at_cancel = running["iteration"]
        reply = await placement_tools["cancel_placement_job"](start["job_id"])
        assert reply["cancel_requested"] is True
        status = await _wait_terminal(placement_tools, start["job_id"], timeout=30.0)
        return status, iteration_at_cancel

    status, iteration_at_cancel = asyncio.run(scenario())

    assert status["state"] == "cancelled", status
    assert status["cancel_requested"] is True
    # The token is observed at an iteration boundary: the solver must not run
    # on to convergence (or only stop at the legalization checkpoint) after a
    # cancel.  A few iterations may race with the cancel request.
    assert status["iteration"] - iteration_at_cancel <= 5, status
    assert _sha256(board_path) == before_hash
    assert board_path.stat().st_mtime_ns == before_mtime
    assert not board_path.with_suffix(".kicad_pcb.bak").exists()


def test_tool_never_moves_a_locked_footprint(placement_tools, board_path: Path) -> None:
    """A KiCad-flagged locked footprint is bit-identical after a full job run."""
    data = load_pcb(str(board_path))
    reference = _movable_reference(data)
    node = _footprint_node(data, reference)
    before = get_fp_at(node)
    node.append([sexpdata.Symbol("locked"), sexpdata.Symbol("yes")])
    save_pcb(str(board_path), data)

    _, status = _run_placement(placement_tools, board_path, iterations=10)

    assert status["state"] == "done"
    saved = load_pcb(str(board_path))
    assert get_fp_at(_footprint_node(saved, reference)) == before


def test_locked_refs_pin_position_and_rotation(placement_tools, board_path: Path) -> None:
    """A reference named only in ``locked_refs`` keeps position AND rotation."""
    data = load_pcb(str(board_path))
    reference = _movable_reference(data)
    before = get_fp_at(_footprint_node(data, reference))

    _, status = _run_placement(
        placement_tools,
        board_path,
        iterations=ITERATIONS,
        locked_refs=[reference],
    )

    assert status["state"] == "done", status
    result = status["result"]
    assert result["locked_refs"] == [reference]
    saved = load_pcb(str(board_path))
    assert get_fp_at(_footprint_node(saved, reference)) == before


def test_unknown_locked_ref_fails_the_job(placement_tools, board_path: Path) -> None:
    """An unknown ``locked_refs`` entry fails with a clear error, like other tools."""
    _, status = _run_placement(
        placement_tools, board_path, iterations=5, locked_refs=["NO_SUCH_REF"]
    )

    assert status["state"] == "failed", status
    assert "locked_refs names unknown footprint" in status["error"]


def test_tool_rejects_invalid_arguments(placement_tools, board_path: Path) -> None:
    """Invalid weights, iteration counts and argument types are errors."""
    negative = asyncio.run(
        placement_tools["start_placement_job"](str(board_path), weights={"hpwl": -1.0})
    )
    zero = asyncio.run(
        placement_tools["start_placement_job"](
            str(board_path), weights={"hpwl": 0.0, "density": 0.0, "decap": 0.0}
        )
    )
    iterations = asyncio.run(placement_tools["start_placement_job"](str(board_path), iterations=0))
    locks = asyncio.run(placement_tools["start_placement_job"](str(board_path), locked_refs=[1]))
    unknown_job = asyncio.run(placement_tools["get_placement_job_status"]("missing"))

    assert "error" in negative
    assert "error" in zero
    assert "error" in iterations
    assert "error" in locks
    assert "error" in unknown_job


def _cancel_after(
    placement_tools: dict,
    board_path: Path,
    monkeypatch,
    *,
    after: str,
) -> tuple[dict, bytes, bool, bool]:
    """Run a job and cancel it right after ``plan_placement`` or ``apply_positions``.

    Returns ``(terminal_status, original_bytes, apply_called, save_called)``.
    The hooks run in the worker thread and wait for the job id, so the cancel
    is deterministic rather than a sleep-based race.
    """
    holder: dict[str, str] = {}
    ready = threading.Event()
    applied = {"called": False}
    saved = {"called": False}

    real_plan = placement_module.plan_placement
    real_apply = placement_module.apply_positions
    real_save = placement_module.save_pcb

    def cancel_job() -> None:
        assert ready.wait(15.0)
        with placement_module._PLACEMENT_JOBS_LOCK:
            job = placement_module._PLACEMENT_JOBS[holder["job_id"]]
            job.cancel.cancel()

    def plan_hook(*args, **kwargs):
        result = real_plan(*args, **kwargs)
        if after == "plan":
            cancel_job()
        return result

    def apply_hook(data, positions):
        applied["called"] = True
        real_apply(data, positions)
        if after == "apply":
            cancel_job()

    def save_hook(path, data):
        saved["called"] = True
        return real_save(path, data)

    monkeypatch.setattr(placement_module, "plan_placement", plan_hook)
    monkeypatch.setattr(placement_module, "apply_positions", apply_hook)
    monkeypatch.setattr(placement_module, "save_pcb", save_hook)

    before = board_path.read_bytes()

    async def scenario() -> dict:
        start = await placement_tools["start_placement_job"](str(board_path), iterations=5)
        holder["job_id"] = start["job_id"]
        ready.set()
        return await _wait_terminal(placement_tools, start["job_id"], timeout=30.0)

    status = asyncio.run(scenario())
    return status, before, applied["called"], saved["called"]


def test_cancel_after_planning_skips_legalization_and_write(
    placement_tools, board_path: Path, monkeypatch
) -> None:
    """The legalize checkpoint runs before apply_positions and before any write."""
    status, before, applied, saved = _cancel_after(
        placement_tools, board_path, monkeypatch, after="plan"
    )

    assert status["state"] == "cancelled", status
    assert applied is False
    assert saved is False
    assert board_path.read_bytes() == before
    assert not board_path.with_suffix(".kicad_pcb.bak").exists()


def test_cancel_after_applying_positions_skips_write(
    placement_tools, board_path: Path, monkeypatch
) -> None:
    """The final checkpoint runs after legalization and before save_pcb."""
    status, before, applied, saved = _cancel_after(
        placement_tools, board_path, monkeypatch, after="apply"
    )

    assert status["state"] == "cancelled", status
    assert applied is True
    assert saved is False
    assert board_path.read_bytes() == before
    assert not board_path.with_suffix(".kicad_pcb.bak").exists()


def test_job_with_no_contributing_terms_reports_none(placement_tools, tmp_path: Path) -> None:
    """A board where no term contributes reports objective None, not 0.0."""
    target = tmp_path / "empty.kicad_pcb"
    shutil.copy(EMPTY_FIXTURE, target)

    _, status = _run_placement(placement_tools, target, iterations=1, dry_run=True)

    assert status["state"] == "done", status
    result = status["result"]
    assert result["objective_before"] is None
    assert result["objective_after"] is None
    assert result["improved"] is False
    assert result["effective_weight_sum"] == 0.0
    assert result["terms_before"] == {"hpwl": None, "density": None, "decap": None}


def test_reporter_failure_after_write_reports_done(
    placement_tools, board_path: Path, monkeypatch
) -> None:
    """A reporter exception cannot turn a committed board into ``failed``."""
    original = board_path.read_bytes()

    def boom(*args, **kwargs):
        raise RuntimeError("report failed")

    monkeypatch.setattr(placement_module, "_placement_payload", boom)

    _, status = _run_placement(placement_tools, board_path, iterations=5)

    assert status["state"] == "done", status
    assert "result" not in status
    assert "report_error" in status
    assert "report failed" in status["report_error"]
    assert "error" not in status
    assert board_path.read_bytes() != original
    assert board_path.with_suffix(".kicad_pcb.bak").exists()


def test_done_job_is_never_observable_without_report(
    placement_tools, board_path: Path, monkeypatch
) -> None:
    """While the report is being built the job is still ``running``.

    Freezing ``_placement_payload`` before it returns and polling status must
    never show ``done`` without either ``result`` or ``report_error``; the
    transition publishes both together.
    """
    real_payload = placement_module._placement_payload
    frozen = threading.Event()
    release = threading.Event()

    def slow_payload(*args, **kwargs):
        frozen.set()
        assert release.wait(15.0)
        return real_payload(*args, **kwargs)

    monkeypatch.setattr(placement_module, "_placement_payload", slow_payload)

    async def scenario() -> dict:
        start = await placement_tools["start_placement_job"](str(board_path), iterations=5)
        deadline = time.monotonic() + 60.0
        while not frozen.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert frozen.is_set()

        for _ in range(5):
            status = await placement_tools["get_placement_job_status"](start["job_id"])
            has_report = "result" in status or "report_error" in status
            assert not (status["state"] == "done" and not has_report), status
            assert status["state"] == "running", status
            await asyncio.sleep(0.01)

        release.set()
        return await _wait_terminal(placement_tools, start["job_id"])

    status = asyncio.run(scenario())

    assert status["state"] == "done", status
    assert "result" in status


def test_end_to_end_job_is_deterministic(placement_tools, tmp_path: Path) -> None:
    """Two full jobs on copies produce identical reports and identical bytes."""
    first = tmp_path / "first.kicad_pcb"
    second = tmp_path / "second.kicad_pcb"
    shutil.copy(FIXTURE, first)
    shutil.copy(FIXTURE, second)

    async def scenario() -> tuple[dict, dict]:
        start_first = await placement_tools["start_placement_job"](str(first), iterations=10)
        status_first = await _wait_terminal(placement_tools, start_first["job_id"])
        start_second = await placement_tools["start_placement_job"](str(second), iterations=10)
        status_second = await _wait_terminal(placement_tools, start_second["job_id"])
        return status_first, status_second

    status_first, status_second = asyncio.run(scenario())

    assert status_first["state"] == "done", status_first
    assert status_second["state"] == "done", status_second
    assert first.read_bytes() == second.read_bytes()
    first_result = status_first["result"]
    second_result = status_second["result"]
    assert first_result["objective_after"] == second_result["objective_after"]
    assert first_result["terms_after"] == second_result["terms_after"]
    assert first_result["metrics_after"] == second_result["metrics_after"]
