"""Tool-level tests for the async global-routing job and its three MCP tools."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import shutil
import threading
import time

import pytest

import kcaa.tools.pcb_routing_tools as routing_tools
from kcaa.utils.cancellation import RouteCancelled
from tests.unit.router.test_global_route import _RESIDUAL_NETS, _write_oversubscribed

_TESTS_DIR = Path(__file__).resolve().parents[2]
_INTEGRATION_FIXTURE = _TESTS_DIR / "integration" / "fixtures" / "test_routing_board.kicad_pcb"


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def tools():
    from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools

    mock = _MockMCP()
    register_pcb_routing_tools(mock)
    return mock.tools


@pytest.fixture
def board_copy(tmp_path) -> str:
    dst = tmp_path / "board.kicad_pcb"
    shutil.copy(_INTEGRATION_FIXTURE, dst)
    return str(dst)


@pytest.fixture
def residual_board(tmp_path) -> str:
    return str(_write_oversubscribed(tmp_path, wide_gap=False))


def _options(**overrides) -> dict:
    options = {"track_width_mm": 0.25, "clearance_mm": 0.2}
    options.update(overrides)
    return options


def _fake_result() -> dict:
    return {
        "congestion_map": {},
        "iterations": 1,
        "converged": True,
        "total_overflow": 0.0,
        "overflow_edges": [],
        "subnets": [],
        "unrouted": [],
        "pres_fac_final": 1.0,
        "net_selection": "explicit",
    }


def _sha256(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _mtime_ns(path: str) -> int:
    return Path(path).stat().st_mtime_ns


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not met before timeout")


async def _wait_terminal(tools, job_id: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = await tools["get_global_route_status"](job_id)
        if last.get("state") in {"done", "cancelled", "failed"}:
            return last
        await asyncio.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish; last status {last}")


def test_second_call_is_non_blocking_while_assignment_runs(monkeypatch, tools, board_copy):
    entered = threading.Event()
    release = threading.Event()

    def fake_assign(pcb_path, *, cancel=None, **kwargs):
        entered.set()
        deadline = time.monotonic() + 5.0
        while not release.is_set() and time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise RouteCancelled("fake")
            time.sleep(0.005)
        return _fake_result()

    monkeypatch.setattr(routing_tools, "build_congestion_map", lambda *a, **k: {})
    monkeypatch.setattr(routing_tools, "assign_subnets", fake_assign)

    async def scenario():
        try:
            start = await asyncio.wait_for(
                tools["pcb_route_global"](
                    pcb_path=board_copy,
                    nets=["VCC"],
                    dry_run=True,
                    options=_options(),
                ),
                timeout=1.0,
            )
        except asyncio.TimeoutError:
            pytest.fail("pcb_route_global did not return within 1.0 s")
        assert "job_id" in start
        assert start["state"] == "queued"
        await _wait_until(entered.is_set)
        status = await tools["get_global_route_status"](start["job_id"])
        assert status["state"] == "running"
        assert status["phase"] in {"map", "assign"}

        t0 = time.monotonic()
        try:
            status = await asyncio.wait_for(
                tools["get_global_route_status"](start["job_id"]), timeout=1.0
            )
        except asyncio.TimeoutError:
            elapsed = time.monotonic() - t0
            pytest.fail(f"status call blocked for {elapsed:.3f} s while a job ran")
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"status call took {elapsed:.3f} s"

        t0 = time.monotonic()
        try:
            second = await asyncio.wait_for(
                tools["pcb_route_global"](
                    pcb_path=board_copy,
                    nets=["GND"],
                    dry_run=True,
                    options=_options(),
                ),
                timeout=1.0,
            )
        except asyncio.TimeoutError:
            elapsed = time.monotonic() - t0
            pytest.fail(f"second start call blocked for {elapsed:.3f} s")
        elapsed2 = time.monotonic() - t0
        assert elapsed2 < 1.0, f"second start call took {elapsed2:.3f} s"
        assert second["state"] == "queued"

        release.set()
        first_done = await _wait_terminal(tools, start["job_id"])
        second_done = await _wait_terminal(tools, second["job_id"])
        assert first_done["state"] == "done"
        assert second_done["state"] == "done"
        assert first_done["phase"] == "assign"
        assert second_done["phase"] == "assign"
        assert first_done["phase"] != "refine"
        assert second_done["phase"] != "refine"
        return elapsed, elapsed2

    first_elapsed, second_elapsed = asyncio.run(scenario())
    print(
        f"non-blocking: status call {first_elapsed:.3f} s, second start call {second_elapsed:.3f} s"
    )
    assert first_elapsed < 1.0
    assert second_elapsed < 1.0


def test_dry_run_writes_nothing_and_net_selection(tools, board_copy):
    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)
    before_names = {path.name for path in Path(board_copy).parent.iterdir()}

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=None,
            dry_run=True,
            options=_options(max_iterations=1),
        )
        done = await _wait_terminal(tools, start["job_id"])
        assert done["state"] == "done"
        assert done["phase"] == "assign"
        assert done["dry_run"] is True
        assert done["net_selection"] == "all_multi_pad_nets"
        result = done["result"]
        assert result["net_selection"] == "all_multi_pad_nets"
        selected = {entry["net"] for entry in result["subnets"]} | {
            entry["net"] for entry in result["unrouted"]
        }
        assert selected == {"VCC", "GND"}
        assert done["subnets_done"] == len(result["subnets"]) + len(result["unrouted"])
        assert done["subnets_done"] == done["subnets_total"]
        assert done["iteration"] == result["iterations"]
        assert done["total_overflow"] == result["total_overflow"]
        assert len(done["per_subnet"]) == done["subnets_total"]

        explicit = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["VCC"],
            dry_run=True,
            options=_options(max_iterations=1),
        )
        explicit_done = await _wait_terminal(tools, explicit["job_id"])
        assert explicit_done["state"] == "done"
        assert explicit_done["net_selection"] == "explicit"
        assert explicit_done["result"]["net_selection"] == "explicit"

    asyncio.run(scenario())

    assert _sha256(board_copy) == before_hash
    assert _mtime_ns(board_copy) == before_mtime
    assert {path.name for path in Path(board_copy).parent.iterdir()} == before_names
    assert not list(Path(board_copy).parent.glob(Path(board_copy).name + ".*"))


def test_cancel_during_assignment_returns_promptly(monkeypatch, tools, board_copy):
    entered = threading.Event()

    def fake_assign(pcb_path, *, cancel=None, **kwargs):
        entered.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise RouteCancelled("fake")
            time.sleep(0.005)
        return _fake_result()

    monkeypatch.setattr(routing_tools, "build_congestion_map", lambda *a, **k: {})
    monkeypatch.setattr(routing_tools, "assign_subnets", fake_assign)

    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["VCC"],
            dry_run=True,
            options=_options(),
        )
        await _wait_until(entered.is_set)
        cancel_reply = await tools["cancel_global_route"](start["job_id"])
        assert cancel_reply["cancel_requested"] is True
        t0 = time.monotonic()
        done = await _wait_terminal(tools, start["job_id"], timeout=2.0)
        elapsed = time.monotonic() - t0
        assert done["state"] == "cancelled", f"terminal state {done['state']}"
        assert elapsed < 2.0, f"cancellation took {elapsed:.3f} s"
        assert done["phase"] in {"map", "assign"}
        assert done["phase"] != "refine"
        assert "result" not in done
        return elapsed

    elapsed = asyncio.run(scenario())
    assert _sha256(board_copy) == before_hash
    assert _mtime_ns(board_copy) == before_mtime
    assert elapsed < 2.0


def test_same_board_jobs_serialize(monkeypatch, tools, board_copy):
    calls: list[list] = []
    calls_lock = threading.Lock()
    release = threading.Event()

    def fake_assign(pcb_path, *, cancel=None, **kwargs):
        with calls_lock:
            calls.append([pcb_path, time.monotonic(), None])
        release.wait(5.0)
        with calls_lock:
            calls[-1][2] = time.monotonic()
        return _fake_result()

    monkeypatch.setattr(routing_tools, "build_congestion_map", lambda *a, **k: {})
    monkeypatch.setattr(routing_tools, "assign_subnets", fake_assign)

    async def scenario():
        first = await tools["pcb_route_global"](
            pcb_path=board_copy, nets=["VCC"], dry_run=True, options=_options()
        )
        await _wait_until(lambda: len(calls) == 1)
        second = await tools["pcb_route_global"](
            pcb_path=board_copy, nets=["GND"], dry_run=True, options=_options()
        )
        await asyncio.sleep(0.2)
        assert len(calls) == 1, "second same-board job entered assignment early"
        release.set()
        first_done = await _wait_terminal(tools, first["job_id"])
        second_done = await _wait_terminal(tools, second["job_id"])
        assert first_done["state"] == "done"
        assert second_done["state"] == "done"

    asyncio.run(scenario())
    assert len(calls) == 2
    assert calls[1][1] >= calls[0][2] - 1e-6, f"same-board intervals overlap: {calls}"


def test_different_board_jobs_overlap(monkeypatch, tools, tmp_path):
    first_board = tmp_path / "first.kicad_pcb"
    second_board = tmp_path / "second.kicad_pcb"
    shutil.copy(_INTEGRATION_FIXTURE, first_board)
    shutil.copy(_INTEGRATION_FIXTURE, second_board)
    first_path, second_path = str(first_board), str(second_board)

    calls: list[list] = []
    calls_lock = threading.Lock()
    gates = {first_path: threading.Event(), second_path: threading.Event()}

    def fake_assign(pcb_path, *, cancel=None, **kwargs):
        with calls_lock:
            calls.append([pcb_path, time.monotonic(), None])
        gates[pcb_path].wait(5.0)
        with calls_lock:
            calls[-1][2] = time.monotonic()
        return _fake_result()

    monkeypatch.setattr(routing_tools, "build_congestion_map", lambda *a, **k: {})
    monkeypatch.setattr(routing_tools, "assign_subnets", fake_assign)

    async def scenario():
        first = await tools["pcb_route_global"](
            pcb_path=first_path, nets=["VCC"], dry_run=True, options=_options()
        )
        second = await tools["pcb_route_global"](
            pcb_path=second_path, nets=["VCC"], dry_run=True, options=_options()
        )
        await _wait_until(lambda: len(calls) == 2)
        gates[first_path].set()
        gates[second_path].set()
        first_done = await _wait_terminal(tools, first["job_id"])
        second_done = await _wait_terminal(tools, second["job_id"])
        assert first_done["state"] == "done"
        assert second_done["state"] == "done"

    asyncio.run(scenario())
    assert len(calls) == 2
    first_call, second_call, *_ = calls
    assert first_call[1] < (second_call[2] or time.monotonic())
    assert second_call[1] < (first_call[2] or time.monotonic())


def test_live_progress_is_observable_mid_job(tools, residual_board):
    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=residual_board,
            nets=_RESIDUAL_NETS,
            dry_run=True,
            options=_options(max_iterations=6),
        )
        snapshots: list[dict] = []
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            status = await tools["get_global_route_status"](start["job_id"])
            snapshots.append(
                {
                    "state": status["state"],
                    "phase": status["phase"],
                    "iteration": status["iteration"],
                    "total_overflow": status["total_overflow"],
                    "subnets_done": status["subnets_done"],
                    "subnets_total": status["subnets_total"],
                }
            )
            if status["state"] in {"done", "cancelled", "failed"}:
                break
            await asyncio.sleep(0.01)
        return snapshots

    snapshots = asyncio.run(scenario())
    assert snapshots[-1]["state"] == "done", snapshots[-1]
    assign_running = [
        snapshot
        for snapshot in snapshots
        if snapshot["state"] == "running" and snapshot["phase"] == "assign"
    ]
    assert assign_running, f"no assign snapshots: {snapshots[:10]}"
    # Six residual nets: CH1, CH2, CH3, CH5, CH6 are two-pin; CH4 is a
    # three-pad net and contributes two subnets -> seven subnets total.
    assert all(snapshot["subnets_total"] == 7 for snapshot in assign_running), (
        f"subnets_total sequence: {assign_running}"
    )
    assert any(snapshot["iteration"] > 0 for snapshot in assign_running), (
        f"iteration never advanced: {assign_running}"
    )
    distinct = {(snapshot["iteration"], snapshot["total_overflow"]) for snapshot in assign_running}
    assert len(distinct) > 1, f"poll sequence did not change: {assign_running}"
    transitions: list[tuple[int, float, int, int]] = []
    for snapshot in assign_running:
        key = (
            snapshot["iteration"],
            snapshot["total_overflow"],
            snapshot["subnets_done"],
            snapshot["subnets_total"],
        )
        if not transitions or key != transitions[-1]:
            transitions.append(key)
    print(f"mid-job poll transitions: {transitions}")
    assert snapshots[-1]["iteration"] == 6
    assert snapshots[-1]["subnets_total"] == 7
    assert snapshots[-1]["subnets_done"] == 7


def test_real_pipeline_non_blocking(tools, residual_board):
    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=residual_board,
            nets=_RESIDUAL_NETS,
            dry_run=True,
            options=_options(max_iterations=10),
        )
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            status = await tools["get_global_route_status"](start["job_id"])
            if status["state"] == "running" and status["phase"] == "assign":
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("job never reached a running assignment phase")

        t0 = time.monotonic()
        try:
            status = await asyncio.wait_for(
                tools["get_global_route_status"](start["job_id"]), timeout=1.0
            )
        except asyncio.TimeoutError:
            elapsed = time.monotonic() - t0
            pytest.fail(f"real status call blocked for {elapsed:.3f} s")
        elapsed = time.monotonic() - t0
        assert status["state"] == "running"
        assert status["phase"] == "assign"
        assert elapsed < 1.0, f"real status call took {elapsed:.6f} s"

        await tools["cancel_global_route"](start["job_id"])
        done = await _wait_terminal(tools, start["job_id"], timeout=5.0)
        assert done["state"] == "cancelled"
        return elapsed

    elapsed = asyncio.run(scenario())
    print(f"real-pipeline non-blocking status call: {elapsed:.6f} s")
    assert elapsed < 1.0


def test_real_pipeline_cancel_leaves_board_untouched(tools, residual_board):
    before_hash = _sha256(residual_board)
    before_mtime = _mtime_ns(residual_board)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=residual_board,
            nets=_RESIDUAL_NETS,
            dry_run=True,
            options=_options(max_iterations=30),
        )
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            status = await tools["get_global_route_status"](start["job_id"])
            if status["state"] == "running" and status["phase"] == "assign":
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("job never reached a running assignment phase")

        t0 = time.monotonic()
        await tools["cancel_global_route"](start["job_id"])
        done = await _wait_terminal(tools, start["job_id"], timeout=5.0)
        elapsed = time.monotonic() - t0
        assert done["state"] == "cancelled", f"terminal state {done['state']}"
        assert elapsed < 5.0, f"real cancellation took {elapsed:.3f} s"
        return elapsed

    elapsed = asyncio.run(scenario())
    assert _sha256(residual_board) == before_hash
    assert _mtime_ns(residual_board) == before_mtime
    print(f"real-pipeline cancellation time: {elapsed:.3f} s")
    assert elapsed < 5.0


def test_congestion_map_is_built_once(monkeypatch, tools, board_copy):
    import kcaa.router.global_route as global_route

    real_build = routing_tools.build_congestion_map
    calls: list[int] = []

    def counting_build(*args, **kwargs):
        calls.append(1)
        return real_build(*args, **kwargs)

    def forbidden_build(*args, **kwargs):
        raise AssertionError("assign_subnets rebuilt the congestion map")

    monkeypatch.setattr(routing_tools, "build_congestion_map", counting_build)
    monkeypatch.setattr(global_route, "build_congestion_map", forbidden_build)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["VCC"],
            dry_run=True,
            options=_options(max_iterations=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=30.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    assert len(calls) == 1


def test_options_validation(tools):
    async def scenario():
        unknown = await tools["pcb_route_global"](
            pcb_path="unused",
            nets=["VCC"],
            dry_run=True,
            options={**_options(), "bogus": 1},
        )
        assert "bogus" in unknown["error"]
        assert "job_id" not in unknown

        missing_width = await tools["pcb_route_global"](
            pcb_path="unused",
            nets=["VCC"],
            dry_run=True,
            options={"clearance_mm": 0.2},
        )
        assert "track_width_mm" in missing_width["error"]

        missing_clearance = await tools["pcb_route_global"](
            pcb_path="unused",
            nets=["VCC"],
            dry_run=True,
            options={"track_width_mm": 0.25},
        )
        assert "clearance_mm" in missing_clearance["error"]

        bad_mult = await tools["pcb_route_global"](
            pcb_path="unused",
            nets=["VCC"],
            dry_run=True,
            options=_options(pres_fac_mult=0.5),
        )
        assert "pres_fac_mult" in bad_mult["error"]

    asyncio.run(scenario())

    validated = routing_tools._validate_global_route_options(_options(pres_fac_mult=1.0))
    assert validated["pres_fac_mult"] == 1.0


def test_dry_run_false_is_rejected_this_round(tools):
    async def scenario():
        reply = await tools["pcb_route_global"](
            pcb_path="unused",
            nets=["VCC"],
            dry_run=False,
            options=_options(),
        )
        assert "error" in reply
        assert "dry_run" in reply["error"]
        assert "job_id" not in reply

    asyncio.run(scenario())


def test_failed_job_reports_error(monkeypatch, tools, board_copy):
    def fake_assign(pcb_path, *, cancel=None, **kwargs):
        raise ValueError("unknown net 'NOPE'")

    monkeypatch.setattr(routing_tools, "build_congestion_map", lambda *a, **k: {})
    monkeypatch.setattr(routing_tools, "assign_subnets", fake_assign)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["NOPE"],
            dry_run=True,
            options=_options(),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=5.0)

    done = asyncio.run(scenario())
    assert done["state"] == "failed"
    assert "unknown net" in done["error"]
    assert done["phase"] in {"map", "assign"}
    assert "result" not in done


def test_unknown_job_id_is_structured(tools):
    async def scenario():
        status = await tools["get_global_route_status"]("does-not-exist")
        cancel = await tools["cancel_global_route"]("does-not-exist")
        return status, cancel

    status, cancel = asyncio.run(scenario())
    assert "error" in status and "unknown job_id" in status["error"]
    assert "error" in cancel and "unknown job_id" in cancel["error"]
