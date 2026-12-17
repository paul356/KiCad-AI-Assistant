"""Tool-level tests for the async global-routing job and its three MCP tools."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import shutil
import threading
import time

import pytest

from kcaa.router.global_route import guide_to_waypoints
from kcaa.router.path_postprocess import OutputArc, OutputSegment
from kcaa.router.router import RouteFailure, RouteResult
from kcaa.router.via_check import Violation
import kcaa.tools.pcb_routing_tools as routing_tools
from kcaa.utils.cancellation import CancelToken, RouteCancelled
from kcaa.utils.pcb_sexp_utils import load_pcb
from tests.unit.router.test_global_route import (
    _RESIDUAL_NETS,
    _write_oversubscribed,
    _zone,
)
from tests.unit.router.test_steiner_rsmt import _write_steiner_board

_TESTS_DIR = Path(__file__).resolve().parents[2]
_TOOL_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
_COLLISION_FIXTURE = _TOOL_FIXTURE_DIR / "global_route_collision.kicad_pcb"
_ADJACENT_FIXTURE = _TOOL_FIXTURE_DIR / "global_route_adjacent.kicad_pcb"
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
    shutil.copy(_INTEGRATION_FIXTURE.with_suffix(".kicad_pro"), dst.with_suffix(".kicad_pro"))
    return str(dst)


@pytest.fixture
def residual_board(tmp_path) -> str:
    return str(_write_oversubscribed(tmp_path, wide_gap=False))


def _copy_board_fixture(source: Path, tmp_path, name: str) -> str:
    board = tmp_path / name
    shutil.copy(source, board)
    shutil.copy(
        _INTEGRATION_FIXTURE.with_suffix(".kicad_pro"),
        board.with_suffix(".kicad_pro"),
    )
    return str(board)


def _adjacent_board(tmp_path) -> str:
    return _copy_board_fixture(_ADJACENT_FIXTURE, tmp_path, "adjacent.kicad_pcb")


def _collision_board(tmp_path) -> str:
    return _copy_board_fixture(_COLLISION_FIXTURE, tmp_path, "collision.kicad_pcb")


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


def _fake_route(req, *, violate: bool = False) -> RouteResult:
    if violate:
        waypoint = req.waypoints[0]["pos"] if req.waypoints else [30.0, 30.0]
        return RouteResult(
            waypoint_violated=True,
            violated_waypoints=[tuple(waypoint)],
        )
    anchor = tuple(req.waypoints[0]["pos"]) if req.waypoints else (30.0, 30.0)
    end = (anchor[0] + 0.25, anchor[1])
    return RouteResult(
        segments=[
            OutputSegment(
                x1=anchor[0],
                y1=anchor[1],
                x2=end[0],
                y2=end[1],
                width=0.25,
                layer=req.layer_hint or "F.Cu",
                net=req.net,
            )
        ],
        start=anchor,
        end=end,
        layers_used=[req.layer_hint or "F.Cu"],
        algorithm="pns",
    )


def _fake_route_at_y(req, y: float) -> RouteResult:
    # x lies inside the VCC guide's row-9 x range, so this probes only the
    # band's y offset.
    return RouteResult(
        segments=[
            OutputSegment(
                x1=32.0,
                y1=y,
                x2=39.0,
                y2=y,
                width=0.25,
                layer=req.layer_hint or "F.Cu",
                net=req.net,
            )
        ],
        start=(32.0, y),
        end=(39.0, y),
        layers_used=[req.layer_hint or "F.Cu"],
        algorithm="pns",
    )


def _assert_dense_anchors(entry: dict, map_payload: dict) -> None:
    """Dense anchors are the first corridor layer; the region check is the second."""
    path = entry["path"]
    layer_changes = sum(
        1 for before, after in zip(path, path[1:]) if before["layer"] != after["layer"]
    )
    waypoints = guide_to_waypoints(entry, map_payload)
    if len(path) == 2:
        # Two-node guide: only a layer change can anchor (the via); a
        # same-layer guide must yield exactly zero waypoints.  The multi-node
        # bound below is vacuous here (`0 >= 0`), so assert the exact contract.
        assert len(waypoints) == layer_changes
    else:
        assert len(waypoints) >= len(path) - 2 - layer_changes


def _segments_for_net(data: list, net: str) -> list[dict]:
    segments = []
    for node in data:
        fields = routing_tools._segment_fields(node)
        if fields is not None and fields.get("net") == net:
            segments.append(fields)
    return segments


def _vias_for_net(data: list, net: str) -> list[tuple[float, float]]:
    vias = []
    for node in data:
        if not (isinstance(node, list) and node and str(node[0]) == "via"):
            continue
        net_node = routing_tools._find_sub(node, "net")
        at_node = routing_tools._find_sub(node, "at")
        if net_node is None or at_node is None or len(at_node) < 3:
            continue
        if str(net_node[1]) != net:
            continue
        vias.append((float(at_node[1]), float(at_node[2])))
    return vias


def _emit_pre_assignment_progress(kwargs: dict) -> None:
    progress = kwargs.get("progress")
    if progress is not None:
        progress(
            {
                "iteration": -1,
                "total_overflow": 0.0,
                "subnets_done": 0,
                "subnets_total": 0,
            }
        )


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
        _emit_pre_assignment_progress(kwargs)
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
        _emit_pre_assignment_progress(kwargs)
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
        _emit_pre_assignment_progress(kwargs)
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
    for board in (first_board, second_board):
        shutil.copy(
            _INTEGRATION_FIXTURE.with_suffix(".kicad_pro"),
            board.with_suffix(".kicad_pro"),
        )
    first_path, second_path = str(first_board), str(second_board)

    calls: list[list] = []
    calls_lock = threading.Lock()
    gates = {first_path: threading.Event(), second_path: threading.Event()}

    def fake_assign(pcb_path, *, cancel=None, **kwargs):
        _emit_pre_assignment_progress(kwargs)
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
    # The 0 -> total transition is pinned separately by the gated-assignment
    # test; the early 0 snapshot here is timing-dependent.
    totals = {snapshot["subnets_total"] for snapshot in assign_running}
    assert 7 in totals, f"subnets_total sequence: {assign_running}"
    assign_known = [snapshot for snapshot in assign_running if snapshot["subnets_total"] == 7]
    assert assign_known
    assert any(snapshot["iteration"] > 0 for snapshot in assign_known), (
        f"iteration never advanced: {assign_known}"
    )
    distinct = {(snapshot["iteration"], snapshot["total_overflow"]) for snapshot in assign_known}
    assert len(distinct) > 1, f"poll sequence did not change: {assign_known}"
    transitions: list[tuple[int, float, int, int]] = []
    for snapshot in assign_known:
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


def test_successful_refine_writes_copper(tools, board_copy):
    before = load_pcb(board_copy)
    before_vcc = len(_segments_for_net(before, "VCC"))

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["VCC"],
            dry_run=False,
            options=_options(max_iterations=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=60.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    assert done["phase"] == "refine"
    vcc = [entry for entry in done["per_subnet"] if entry["net"] == "VCC"]
    assert vcc and vcc[0]["status"] == "refined", vcc

    after = load_pcb(board_copy)
    after_vcc = _segments_for_net(after, "VCC")
    assert len(after_vcc) > before_vcc
    assert any(
        abs(segment["width"] - 0.25) < 1e-9 and segment["layer"] == "F.Cu" for segment in after_vcc
    )


def _copper_connections_for_net(data: list, net: str) -> list[tuple[tuple[float, float, str], ...]]:
    """Layer-aware copper connection chains for ``net``.

    Segments connect their endpoints on one layer, arcs connect
    start -> mid -> end on one layer, and a via connects the same (x, y)
    across its two layers.  Keys include the layer, so a route that ends
    on different layers at one coordinate is not mistaken for a junction.
    """
    edges: list[tuple[tuple[float, float, str], ...]] = []
    for node in data:
        if not (isinstance(node, list) and node):
            continue
        kind = str(node[0])
        if kind not in ("segment", "arc", "via"):
            continue
        fields: dict[str, object] = {}
        for sub in node[1:]:
            if not (isinstance(sub, list) and sub):
                continue
            key = str(sub[0])
            if key in ("start", "mid", "end", "at") and len(sub) >= 3:
                fields[key] = (float(sub[1]), float(sub[2]))
            elif key == "layers" and len(sub) >= 3:
                fields["layers"] = (str(sub[1]), str(sub[2]))
            elif key == "layer" and len(sub) >= 2:
                fields["layer"] = str(sub[1])
            elif key == "net" and len(sub) >= 2:
                fields["net"] = str(sub[1])
        if fields.get("net") != net:
            continue
        if kind == "segment":
            layer = str(fields["layer"])
            start = fields["start"]
            end = fields["end"]
            edges.append(((start[0], start[1], layer), (end[0], end[1], layer)))
        elif kind == "arc":
            layer = str(fields["layer"])
            points = [fields["start"], fields["mid"], fields["end"]]
            edges.append(tuple((x, y, layer) for x, y in points))
        else:
            at = fields["at"]
            first, second = fields["layers"]
            edges.append(((at[0], at[1], first), (at[0], at[1], second)))
    return edges


def _connected_groups(
    edges: list[tuple[tuple[float, float, str], ...]],
) -> list[set[tuple[float, float, str]]]:
    """Connected components of the (x, y, layer) endpoint graph."""
    parent: dict[tuple[float, float, str], tuple[float, float, str]] = {}

    def find(node: tuple[float, float, str]) -> tuple[float, float, str]:
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for edge in edges:
        for left, right in zip(edge, edge[1:]):
            root_left, root_right = find(left), find(right)
            if root_left != root_right:
                parent[root_right] = root_left
    groups: dict[tuple[float, float, str], set[tuple[float, float, str]]] = {}
    for node in parent:
        groups.setdefault(find(node), set()).add(node)
    return list(groups.values())


def test_steiner_virtual_endpoint_refines_end_to_end(tools, tmp_path):
    """Stage C routes the ``#steiner`` branch point as a real copper junction."""
    board = str(_write_steiner_board(tmp_path))

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board,
            nets=["ST"],
            dry_run=False,
            options=_options(max_iterations=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=120.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    assert done["phase"] == "refine"

    records = [entry for entry in done["per_subnet"] if entry["net"] == "ST"]
    assert len(records) == 3, records
    assert [entry["status"] for entry in records] == ["refined"] * 3, records
    for entry in records:
        assert "not found" not in str(entry.get("reason") or ""), entry

    # The dry-run payload carries the branch coordinate explicitly.
    guides = done["result"]["subnets"]
    steiner_ends = [guide["from"] for guide in guides if guide["from"]["ref"] == "#steiner"]
    assert len(steiner_ends) == 3
    assert all(end["xy"] == [40.0, 45.0] for end in steiner_ends)

    data = load_pcb(board)
    edges = _copper_connections_for_net(data, "ST")
    assert edges
    groups = _connected_groups(edges)
    assert len(groups) == 1, groups
    # All three real pad centres and the synthetic branch meet as one net.
    for point in (
        (40.0, 45.0, "F.Cu"),
        (65.0, 45.0, "F.Cu"),
        (40.0, 50.0, "F.Cu"),
        (40.0, 40.5, "F.Cu"),
    ):
        assert point in groups[0]
    # Single-layer branch: every copper node at the branch is on one layer.
    assert {node[2] for node in groups[0] if node[:2] == (40.0, 45.0)} == {"F.Cu"}
    # Three legs terminate on the branch point: it is a real junction.
    assert (
        sum(1 for edge in edges for point in (edge[0], edge[-1]) if point == (40.0, 45.0, "F.Cu"))
        >= 3
    )
    assert _vias_for_net(data, "ST") == []


def test_multilayer_steiner_branch_is_one_layer_with_vias(tools, tmp_path):
    """A B.Cu pad routes to the single-layer branch through a via, not an island."""
    board = str(_write_steiner_board(tmp_path, pad3_layer="B.Cu"))

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board,
            nets=["ST"],
            dry_run=False,
            options=_options(max_iterations=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=120.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    records = [entry for entry in done["per_subnet"] if entry["net"] == "ST"]
    assert len(records) == 3, records
    assert [entry["status"] for entry in records] == ["refined"] * 3, records
    for entry in records:
        assert "not found" not in str(entry.get("reason") or ""), entry

    data = load_pcb(board)
    edges = _copper_connections_for_net(data, "ST")
    assert edges
    groups = _connected_groups(edges)
    # Layer-aware connectivity: one component, so the B.Cu pad is not an island.
    assert len(groups) == 1, groups
    assert (40.0, 40.5, "B.Cu") in groups[0]
    assert (65.0, 45.0, "F.Cu") in groups[0]
    assert (40.0, 50.0, "F.Cu") in groups[0]

    # The branch is a single-layer object: all its copper nodes share one layer.
    branch_nodes = {node for node in groups[0] if node[:2] == (40.0, 45.0)}
    assert len(branch_nodes) == 1, branch_nodes
    assert sum(1 for edge in edges for point in (edge[0], edge[-1]) if point in branch_nodes) >= 3
    assert _vias_for_net(data, "ST")


def test_stage_c_route_request_carries_virtual_endpoints():
    from types import SimpleNamespace

    job = SimpleNamespace(
        pcb_path="/unused/board.kicad_pcb",
        options={"track_width_mm": 0.25},
    )
    subm = {
        "net": "ST",
        "from": {"ref": "#steiner", "pad": "40.0,45.0", "xy": [40.0, 45.0]},
        "to": {"ref": "XA", "pad": "1"},
        "path": [
            {"layer": "F.Cu", "col": 20, "row": 25},
            {"layer": "F.Cu", "col": 45, "row": 25},
        ],
    }
    request = routing_tools._stage_c_route_request(
        job, subm, {"layers": {"F.Cu": {}, "B.Cu": {}}, "pitch_mm": 1.0, "origin": [20.0, 20.0]}
    )
    assert request.start_xy == (40.0, 45.0)
    assert request.end_xy is None
    assert request.start_layer == "F.Cu"
    assert request.end_layer is None
    # A virtual start paired with a real end hints the real pad's layer.
    assert request.layer_hint == "F.Cu"

    reversed_request = routing_tools._stage_c_route_request(
        job,
        {
            "net": "ST",
            "from": {"ref": "XA", "pad": "1"},
            "to": {"ref": "#steiner", "pad": "40.0,45.0", "xy": [40.0, 45.0]},
            "path": list(reversed(subm["path"])),
        },
        {"layers": {"F.Cu": {}, "B.Cu": {}}, "pitch_mm": 1.0, "origin": [20.0, 20.0]},
    )
    assert reversed_request.start_xy is None
    assert reversed_request.end_xy == (40.0, 45.0)
    assert reversed_request.end_layer == "F.Cu"


def test_forced_violation_reassigns_and_succeeds(monkeypatch, tools, board_copy):
    calls: list[RouteResult] = []
    reassign_calls: list[dict] = []
    real_assign = routing_tools.assign_subnets

    def fake_route(req, data=None, *, cancel=None):
        if not calls:
            result = _fake_route(req, violate=True)
        else:
            result = _fake_route(req)
        calls.append(result)
        return result

    def spy_assign(*args, **kwargs):
        if kwargs.get("subnet_filter"):
            reassign_calls.append(kwargs)
        return real_assign(*args, **kwargs)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    monkeypatch.setattr(routing_tools, "assign_subnets", spy_assign)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["VCC"],
            dry_run=False,
            options=_options(max_iterations=1, guide_retry_limit=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=60.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    vcc = [entry for entry in done["per_subnet"] if entry["net"] == "VCC"]
    assert vcc and vcc[0]["status"] == "refined", vcc
    assert vcc[0]["retries"] == 1
    assert reassign_calls
    assert reassign_calls[0]["region_penalty"]
    assert reassign_calls[0]["history"]
    assert len(calls) >= 2


def test_forced_violation_budget_exhausted_keeps_other_subnets(monkeypatch, tools, board_copy):
    before = load_pcb(board_copy)
    before_gnd = len(_segments_for_net(before, "GND"))
    before_vcc = len(_segments_for_net(before, "VCC"))

    def fake_route(req, data=None, *, cancel=None):
        if req.net == "GND":
            return _fake_route(req)
        return _fake_route(req, violate=True)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=None,
            dry_run=False,
            options=_options(max_iterations=1, guide_retry_limit=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=60.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    gnd = [entry for entry in done["per_subnet"] if entry["net"] == "GND"]
    vcc = [entry for entry in done["per_subnet"] if entry["net"] == "VCC"]
    assert gnd and gnd[0]["status"] == "refined", gnd
    assert vcc and vcc[0]["status"] == "unrouted-in-guide", vcc
    assert vcc[0]["retries"] == 1
    assert vcc[0]["violated_waypoints"]
    assert done["result"]["unrouted"]
    assert {entry["net"] for entry in done["result"]["subnets"]} == {"GND"}
    assert {entry["net"] for entry in done["result"]["unrouted"]} == {"VCC"}

    after = load_pcb(board_copy)
    assert len(_segments_for_net(after, "GND")) > before_gnd
    assert len(_segments_for_net(after, "VCC")) == before_vcc


def test_cancel_during_refine_rolls_back_exact_bytes(monkeypatch, tools, board_copy):
    calls: list[int] = []
    before = Path(board_copy).read_bytes()
    bak_path = Path(board_copy + ".bak")
    if bak_path.exists():
        bak_path.unlink()

    def fake_route(req, data=None, *, cancel=None):
        calls.append(1)
        if len(calls) == 1:
            return _fake_route(req)
        while not cancel.is_set():
            time.sleep(0.005)
        raise RouteCancelled("refine cancel")

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=None,
            dry_run=False,
            options=_options(max_iterations=1),
        )
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            status = await tools["get_global_route_status"](start["job_id"])
            if status["phase"] == "refine" and status["subnets_done"] >= 1:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("refinement never committed a subnet")
        t0 = time.monotonic()
        await tools["cancel_global_route"](start["job_id"])
        done = await _wait_terminal(tools, start["job_id"], timeout=10.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 5.0, f"refine cancellation took {elapsed:.3f} s"
        return done

    done = asyncio.run(scenario())
    assert done["state"] == "cancelled", done
    assert Path(board_copy).read_bytes() == before
    assert not bak_path.exists()


def test_real_refine_via_sites_pass_check_vias(monkeypatch, tools, board_copy):
    real_check = routing_tools.check_vias
    checked: list = []

    def spy_check(pcb_path, vias, *, cancel=None):
        checked.extend(vias)
        return real_check(pcb_path, vias, cancel=cancel)

    monkeypatch.setattr(routing_tools, "check_vias", spy_check)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["GND"],
            dry_run=False,
            options=_options(max_iterations=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=60.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    gnd = [entry for entry in done["per_subnet"] if entry["net"] == "GND"]
    assert gnd and gnd[0]["status"] == "refined", gnd
    assert checked
    assert all(via.net == "GND" for via in checked)
    # The fixture's own project puts GND in netclass Power: via 0.8/0.4.
    assert any(abs(via.diameter - 0.8) < 1e-9 and abs(via.drill - 0.4) < 1e-9 for via in checked)
    file_vias = _vias_for_net(load_pcb(board_copy), "GND")
    assert file_vias
    assert any(
        any(abs(x - via.x) < 1e-9 and abs(y - via.y) < 1e-9 for x, y in file_vias)
        for via in checked
    )


def test_via_check_violation_does_not_commit(monkeypatch, tools, board_copy):
    before = Path(board_copy).read_bytes()
    bak_path = Path(board_copy + ".bak")

    def rejecting_check(pcb_path, vias, *, cancel=None):
        if not vias:
            return []
        return [Violation(0, "via", "blocked by test", {})]

    monkeypatch.setattr(routing_tools, "check_vias", rejecting_check)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["GND"],
            dry_run=False,
            options=_options(max_iterations=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=60.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    gnd = [entry for entry in done["per_subnet"] if entry["net"] == "GND"]
    assert gnd and gnd[0]["status"] == "via-violation", gnd
    assert gnd[0]["via_violations"]
    assert Path(board_copy).read_bytes() == before
    assert not bak_path.exists()


def test_real_refine_non_blocking(tools, residual_board):
    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=residual_board,
            nets=None,
            dry_run=False,
            options=_options(max_iterations=10, guide_retry_limit=2),
        )
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            status = await tools["get_global_route_status"](start["job_id"])
            if status["state"] == "running" and status["phase"] == "refine":
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("job never reached a running refinement phase")

        t0 = time.monotonic()
        try:
            status = await asyncio.wait_for(
                tools["get_global_route_status"](start["job_id"]), timeout=1.0
            )
        except asyncio.TimeoutError:
            elapsed = time.monotonic() - t0
            pytest.fail(f"real refinement status call blocked for {elapsed:.6f} s")
        elapsed = time.monotonic() - t0
        assert status["state"] == "running"
        assert status["phase"] == "refine"
        assert elapsed < 1.0, f"real refinement status call took {elapsed:.6f} s"

        await tools["cancel_global_route"](start["job_id"])
        done = await _wait_terminal(tools, start["job_id"], timeout=10.0)
        assert done["state"] == "cancelled"
        return elapsed

    elapsed = asyncio.run(scenario())
    print(f"real-refinement non-blocking status call: {elapsed:.6f} s")
    assert elapsed < 1.0


def test_each_subnet_routes_against_the_previous_commits(monkeypatch, tools, board_copy):
    calls: list[str] = []
    first_segment: list[tuple[float, float]] = []

    def fake_route(req, data=None, *, cancel=None):
        if not calls:
            first_segment.append(tuple(req.waypoints[0]["pos"]))
            calls.append(req.net)
            return _fake_route(req)
        gnd_segments = _segments_for_net(data or [], "GND")
        assert any(
            abs(segment["start"][0] - first_segment[0][0]) < 1e-9
            and abs(segment["start"][1] - first_segment[0][1]) < 1e-9
            for segment in gnd_segments
        ), "second subnet did not see the first subnet's committed copper"
        calls.append(req.net)
        return _fake_route(req)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=None,
            dry_run=False,
            options=_options(max_iterations=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=60.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    assert len(calls) == 2


def test_cancel_after_final_commit_rolls_back(monkeypatch, tools, board_copy):
    go = threading.Event()
    job_id_holder: dict[str, str] = {}
    before = Path(board_copy).read_bytes()
    bak_path = Path(board_copy + ".bak")
    if bak_path.exists():
        bak_path.unlink()

    def fake_route(req, data=None, *, cancel=None):
        go.wait(5.0)
        return _fake_route(req)

    real_save = routing_tools.save_pcb

    def save_then_cancel(path, data):
        result = real_save(path, data)
        token = routing_tools._GLOBAL_ROUTE_JOBS[job_id_holder["job_id"]].cancel
        token.cancel()
        return result

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    monkeypatch.setattr(routing_tools, "save_pcb", save_then_cancel)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["VCC"],
            dry_run=False,
            options=_options(max_iterations=1),
        )
        job_id_holder["job_id"] = start["job_id"]
        go.set()
        return await _wait_terminal(tools, start["job_id"], timeout=10.0)

    done = asyncio.run(scenario())
    assert done["state"] == "cancelled", done
    assert Path(board_copy).read_bytes() == before
    assert not bak_path.exists()


def test_external_save_during_refinement_is_not_overwritten(monkeypatch, tools, board_copy):
    real_load = routing_tools._load_with_identity_sync
    real_commit = routing_tools._commit_stage_c_route
    state = {"inject": False, "done": False}
    external: list[bytes] = []

    def commit_then_mark(*args, **kwargs):
        result = real_commit(*args, **kwargs)
        state["inject"] = True
        return result

    def load_with_external_save(path):
        if state["inject"] and not state["done"]:
            current = Path(path).read_bytes()
            external.append(current + b" ")
            Path(path).write_bytes(external[0])
            state["done"] = True
        return real_load(path)

    monkeypatch.setattr(routing_tools, "_commit_stage_c_route", commit_then_mark)
    monkeypatch.setattr(routing_tools, "_load_with_identity_sync", load_with_external_save)
    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route(req),
    )

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=None,
            dry_run=False,
            options=_options(max_iterations=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=30.0)

    done = asyncio.run(scenario())
    assert done["state"] == "failed", done
    assert "board changed externally" in done["error"]
    assert external
    assert Path(board_copy).read_bytes() == external[0]
    assert Path(board_copy + ".bak").exists()


def test_real_mid_span_block_reassigns_and_never_commits(tmp_path):
    clean = tmp_path / "clean.kicad_pcb"
    shutil.copy(_INTEGRATION_FIXTURE, clean)
    shutil.copy(_INTEGRATION_FIXTURE.with_suffix(".kicad_pro"), clean.with_suffix(".kicad_pro"))
    assignment = routing_tools.assign_subnets(
        str(clean),
        nets=["GND"],
        track_width_mm=0.25,
        clearance_mm=0.2,
        max_iterations=1,
    )

    blocked = tmp_path / "blocked.kicad_pcb"
    shutil.copy(clean, blocked)
    shutil.copy(clean.with_suffix(".kicad_pro"), blocked.with_suffix(".kicad_pro"))
    text = blocked.read_text(encoding="utf-8").rstrip()
    blocked.write_text(text[:-1] + "\n" + _zone("In1.Cu", 44, 47, 45, 53) + ")\n")
    before = blocked.read_bytes()

    for entry in assignment["subnets"]:
        _assert_dense_anchors(entry, assignment["congestion_map"])

    tree = load_pcb(str(blocked))
    identity = routing_tools._board_identity(str(blocked))
    assert identity is not None
    job = routing_tools._GlobalRouteJob(
        job_id="real-mid-span",
        pcb_path=str(blocked),
        nets=["GND"],
        dry_run=False,
        options=_options(max_iterations=1, guide_retry_limit=1),
        net_selection="explicit",
    )
    result, records = routing_tools._refine_global_route(
        "real-mid-span",
        job,
        pre_job_tree=tree,
        pre_job_identity=identity,
        map_payload=assignment["congestion_map"],
        assignment=assignment,
        guide_retry_limit=1,
        assign_options={"track_width_mm": 0.25, "clearance_mm": 0.2, "max_iterations": 1},
        cancel=CancelToken(),
    )
    assert records[0]["status"] == "unrouted-in-guide", records
    assert records[0]["retries"] > 0
    assert records[0]["violated_waypoints"]
    assert result["subnets"] == []
    assert blocked.read_bytes() == before


def test_external_save_between_assignment_and_refinement_is_preserved(
    monkeypatch, tools, board_copy
):
    before = Path(board_copy).read_bytes()
    external = before + b" "

    def fake_assign(pcb_path, *, cancel=None, **kwargs):
        Path(board_copy).write_bytes(external)
        return _fake_result()

    monkeypatch.setattr(routing_tools, "assign_subnets", fake_assign)
    monkeypatch.setattr(routing_tools, "build_congestion_map", lambda *a, **k: {})

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["VCC"],
            dry_run=False,
            options=_options(),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=10.0)

    done = asyncio.run(scenario())
    assert done["state"] == "failed", done
    assert "between assignment and refinement" in done["error"]
    assert Path(board_copy).read_bytes() == external


def test_job_registry_is_bounded(monkeypatch, tools, board_copy):
    monkeypatch.setattr(routing_tools, "_GLOBAL_ROUTE_JOB_LIMIT", 2)
    monkeypatch.setattr(routing_tools, "_GLOBAL_ROUTE_JOB_TTL_SECONDS", 0.0)
    monkeypatch.setattr(routing_tools, "build_congestion_map", lambda *a, **k: {})

    def fake_assign(pcb_path, *, cancel=None, **kwargs):
        _emit_pre_assignment_progress(kwargs)
        return _fake_result()

    monkeypatch.setattr(routing_tools, "assign_subnets", fake_assign)

    async def scenario():
        job_ids = []
        for _ in range(3):
            start = await tools["pcb_route_global"](
                pcb_path=board_copy,
                nets=["VCC"],
                dry_run=True,
                options=_options(),
            )
            job_ids.append(start["job_id"])
        for job_id in job_ids:
            done = await _wait_terminal(tools, job_id, timeout=10.0)
            assert done["state"] == "done"
        routing_tools._prune_global_route_jobs()
        return job_ids

    asyncio.run(scenario())
    assert len(routing_tools._GLOBAL_ROUTE_JOBS) <= 2


def test_route_region_check_rejects_outside_segment():
    guide = {
        "path": [
            {"layer": "F.Cu", "col": 0, "row": 0},
            {"layer": "F.Cu", "col": 1, "row": 0},
        ]
    }
    map_payload = {"origin": [0.0, 0.0], "pitch_mm": 1.0}
    inside = RouteResult(
        segments=[
            OutputSegment(
                x1=0.5,
                y1=0.5,
                x2=1.0,
                y2=0.5,
                width=0.25,
                layer="F.Cu",
                net="N",
            )
        ]
    )
    outside = RouteResult(
        segments=[
            OutputSegment(
                x1=0.5,
                y1=0.5,
                x2=5.0,
                y2=5.0,
                width=0.25,
                layer="F.Cu",
                net="N",
            )
        ]
    )
    spike = RouteResult(
        segments=[
            OutputSegment(
                x1=0.5,
                y1=0.5,
                x2=0.5,
                y2=-0.5,
                width=0.25,
                layer="F.Cu",
                net="N",
            ),
            OutputSegment(
                x1=0.5,
                y1=-0.5,
                x2=0.5,
                y2=0.5,
                width=0.25,
                layer="F.Cu",
                net="N",
            ),
        ]
    )
    assert routing_tools._route_outside_guide(inside, guide, map_payload) is None
    assert routing_tools._route_outside_guide(outside, guide, map_payload) is not None
    assert routing_tools._route_outside_guide(spike, guide, map_payload) is not None


@pytest.mark.parametrize(
    ("pitch", "inside_y", "outside_y"),
    [(1.0, -0.24, -0.26), (0.5, -0.12, -0.14)],
)
def test_route_region_check_band_boundary(pitch, inside_y, outside_y):
    guide = {"path": [{"layer": "F.Cu", "col": 0, "row": 0}]}
    map_payload = {"origin": [0.0, 0.0], "pitch_mm": pitch}
    inside = RouteResult(
        segments=[
            OutputSegment(
                x1=0.05,
                y1=inside_y,
                x2=0.45,
                y2=inside_y,
                width=0.25,
                layer="F.Cu",
                net="N",
            )
        ]
    )
    outside = RouteResult(
        segments=[
            OutputSegment(
                x1=0.05,
                y1=outside_y,
                x2=0.45,
                y2=outside_y,
                width=0.25,
                layer="F.Cu",
                net="N",
            )
        ]
    )
    assert routing_tools._route_outside_guide(inside, guide, map_payload) is None
    assert routing_tools._route_outside_guide(outside, guide, map_payload) is not None


def test_failure_violation_maps_final_leg_and_via_site():
    guide = {
        "path": [
            {"layer": "F.Cu", "col": 30, "row": 24},
            {"layer": "F.Cu", "col": 31, "row": 24},
            {"layer": "B.Cu", "col": 31, "row": 24},
        ]
    }
    map_payload = {"origin": [20.0, 20.0], "pitch_mm": 1.0}
    request = routing_tools.RouteRequest(
        pcb_path="unused",
        ref_a="A",
        pad_a="1",
        ref_b="B",
        pad_b="1",
        net="N",
        waypoints=[
            {"kind": "waypoint", "pos": [51.5, 44.5], "tol_mm": 0.25},
            {"kind": "via", "pos": [51.5, 44.5], "to_layer": "B.Cu", "tol_mm": 0.25},
        ],
    )
    violated, reason = routing_tools._failure_violation(
        RouteFailure("PNS leg 3/3 on F.Cu is too deep"), request, guide, map_payload
    )
    assert violated == [(51.5, 44.5)]
    assert reason == "final-leg failure"

    violated, reason = routing_tools._failure_violation(
        RouteFailure("no DRC-clean via spot near requested (50.5, 44.5) within tolerance 0.25mm"),
        request,
        guide,
        map_payload,
    )
    assert violated == [(50.5, 44.5)]
    assert reason == "via-site failure"


def test_job_region_check_rejects_outside_route_without_waypoint(monkeypatch, tools, board_copy):
    before = len(_segments_for_net(load_pcb(board_copy), "VCC"))

    def fake_route(req, data=None, *, cancel=None):
        return _fake_route_at_y(req, 28.3)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["VCC"],
            dry_run=False,
            options=_options(max_iterations=1, guide_retry_limit=0),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=30.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    assert done["result"]["all_routed"] is False
    vcc = [entry for entry in done["per_subnet"] if entry["net"] == "VCC"]
    assert vcc and vcc[0]["status"] == "unrouted-in-guide", vcc
    assert vcc[0]["retries"] == 0
    assert {entry["net"] for entry in done["result"]["unrouted"]} == {"VCC"}
    assert not _segments_for_net(load_pcb(board_copy), "VCC")[before:]


def test_assign_phase_total_transitions_from_zero(monkeypatch, tools, board_copy):
    real_assign = routing_tools.assign_subnets
    started = threading.Event()
    release = threading.Event()

    def gated_assign(*args, **kwargs):
        started.set()
        release.wait(5.0)
        return real_assign(*args, **kwargs)

    monkeypatch.setattr(routing_tools, "assign_subnets", gated_assign)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=None,
            dry_run=True,
            options=_options(max_iterations=1),
        )
        await _wait_until(started.is_set)
        before = await tools["get_global_route_status"](start["job_id"])
        assert before["state"] == "running"
        assert before["phase"] == "assign"
        assert before["subnets_total"] == 0
        release.set()
        done = await _wait_terminal(tools, start["job_id"], timeout=30.0)
        return before, done

    before, done = asyncio.run(scenario())
    assert before["subnets_total"] == 0
    assert done["state"] == "done", done
    assert done["subnets_total"] == 2
    assert done["subnets_done"] == 2


def test_job_band_sensitivity_rejects_route_inside_old_half_pitch_band(
    monkeypatch, tools, board_copy
):
    before = len(_segments_for_net(load_pcb(board_copy), "VCC"))

    def fake_route(req, data=None, *, cancel=None):
        # Offset 0.4 mm: outside the current pitch/4 band, inside the old
        # pitch/2 band.  This test must catch a widened band.
        return _fake_route_at_y(req, 28.6)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["VCC"],
            dry_run=False,
            options=_options(max_iterations=1, guide_retry_limit=0),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=30.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    vcc = [entry for entry in done["per_subnet"] if entry["net"] == "VCC"]
    assert vcc and vcc[0]["status"] == "unrouted-in-guide", vcc
    assert vcc[0]["retries"] == 0
    assert not _segments_for_net(load_pcb(board_copy), "VCC")[before:]


def test_route_region_check_detects_arc_excursion(monkeypatch):
    guide = {"path": [{"layer": "F.Cu", "col": 0, "row": 0}]}
    map_payload = {"origin": [0.0, 0.0], "pitch_mm": 1.0}

    # Sampling contract: this deliberately pins the production grid, an
    # inclusive 33-point sweep t = k/32 with step 1/32, rather than a weaker
    # density bound.  A coarser grid can step over a narrow off-grid excursion
    # that never lands inside the pitch/4 band.
    sampled_x: list[float] = []
    real_point = routing_tools.Point

    def spy_point(x, y):
        sampled_x.append(x)
        return real_point(x, y)

    monkeypatch.setattr(routing_tools, "Point", spy_point)

    # A straight same-layer arc fully inside the buffered cell.  ``mid`` is the
    # chord midpoint, so x(t) = 0.1 + 0.8 t and t is recoverable from x.
    inside = OutputArc(
        start=(0.1, 0.5),
        mid=(0.5, 0.5),
        end=(0.9, 0.5),
        width=0.25,
        layer="F.Cu",
        net="N",
    )
    assert (
        routing_tools._route_outside_guide(RouteResult(arcs=[inside]), guide, map_payload) is None
    )
    ts = [(x - 0.1) / 0.8 for x in sampled_x]
    assert ts[0] == pytest.approx(0.0), ts
    assert ts[-1] == pytest.approx(1.0), ts
    assert len(ts) == 33, f"arc sampled {len(ts)} points, expected 33"
    assert max(b - a for a, b in zip(ts, ts[1:])) <= 1.0 / 32.0 + 1e-9, ts

    # Geometric guard with a comfortable margin: the true minimum y is
    # -0.4375 at t = 3/8, i.e. 0.1875 mm beyond the pitch/4 band edge (-0.25)
    # at pitch 1.0, while both endpoints stay inside the cell (y >= -0.25).
    arc = OutputArc(
        start=(0.5, -0.1),
        mid=(0.5, -1.0),
        end=(0.5, 0.5),
        width=0.25,
        layer="F.Cu",
        net="N",
    )
    route = RouteResult(arcs=[arc])
    assert routing_tools._route_outside_guide(route, guide, map_payload) is not None


def test_adjacent_pads_two_node_guide_routes(tmp_path, tools):
    board = _adjacent_board(tmp_path)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board,
            nets=["ADJ"],
            dry_run=False,
            options=_options(max_iterations=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=30.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    statuses = {entry["net"]: entry for entry in done["per_subnet"]}
    assert statuses["ADJ"]["status"] == "refined"
    for entry in done["result"]["subnets"]:
        _assert_dense_anchors(entry, done["result"]["congestion_map"])
    assert _segments_for_net(load_pcb(board), "ADJ")


def test_full_integration_batch_routes_both_nets(tools, board_copy):
    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=None,
            dry_run=False,
            options=_options(max_iterations=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=60.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    assert done["result"]["all_routed"] is True
    entries = {entry["net"]: entry for entry in done["per_subnet"]}
    assert entries["GND"]["status"] == "refined"
    assert entries["VCC"]["status"] == "refined"
    # The exact VCC retry count is not contractual; it must re-assign at
    # least once.  The default budget is 2 and the measured count is 2.
    assert entries["GND"]["retries"] == 0
    assert entries["VCC"]["retries"] >= 1
    for entry in list(done["result"]["subnets"]) + list(done["result"]["unrouted"]):
        if "path" in entry:
            _assert_dense_anchors(entry, done["result"]["congestion_map"])


def test_full_batch_budget_one_is_honestly_unrouted(tools, board_copy):
    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=None,
            dry_run=False,
            options=_options(max_iterations=1, guide_retry_limit=1),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=60.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    assert done["result"]["all_routed"] is False
    entries = {entry["net"]: entry for entry in done["per_subnet"]}
    assert entries["GND"]["status"] == "refined"
    assert entries["VCC"]["status"] == "unrouted-in-guide"
    # At budget 1, exhaustion is contractual: the retry count equals the budget.
    assert entries["VCC"]["retries"] == 1


def test_job_level_collision_reassigns_and_never_commits(tmp_path, tools):
    board = _collision_board(tmp_path)

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board,
            nets=["AAA", "ZZZ"],
            dry_run=False,
            options=_options(max_iterations=1, guide_retry_limit=2),
        )
        return await _wait_terminal(tools, start["job_id"], timeout=60.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    assert done["result"]["all_routed"] is False
    statuses = {entry["net"]: entry for entry in done["per_subnet"]}
    assert statuses["AAA"]["status"] == "refined"
    assert statuses["ZZZ"]["status"] == "unrouted-in-guide"
    assert statuses["ZZZ"]["retries"] > 0
    assert statuses["ZZZ"]["violated_waypoints"]
    assert {entry["net"] for entry in done["result"]["subnets"]} == {"AAA"}
    assert {entry["net"] for entry in done["result"]["unrouted"]} == {"ZZZ"}

    for entry in list(done["result"]["subnets"]) + list(done["result"]["unrouted"]):
        if "path" in entry:
            _assert_dense_anchors(entry, done["result"]["congestion_map"])

    data = load_pcb(board)
    assert _segments_for_net(data, "AAA")
    assert not _segments_for_net(data, "ZZZ")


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

        for bad_pitch in (0.4, 1.1):
            pitch_reply = await tools["pcb_route_global"](
                pcb_path="unused",
                nets=["VCC"],
                dry_run=True,
                options=_options(pitch_mm=bad_pitch),
            )
            assert "pitch_mm" in pitch_reply["error"]

    asyncio.run(scenario())

    validated = routing_tools._validate_global_route_options(
        _options(pres_fac_mult=1.0, guide_retry_limit=0, pitch_mm=0.5)
    )
    assert validated["pres_fac_mult"] == 1.0
    assert validated["guide_retry_limit"] == 0
    assert validated["pitch_mm"] == 0.5


def test_dry_run_false_runs_stage_c(monkeypatch, tools, board_copy):
    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route(req),
    )

    async def scenario():
        start = await tools["pcb_route_global"](
            pcb_path=board_copy,
            nets=["VCC"],
            dry_run=False,
            options=_options(max_iterations=1),
        )
        assert "job_id" in start
        assert start["dry_run"] is False
        return await _wait_terminal(tools, start["job_id"], timeout=60.0)

    done = asyncio.run(scenario())
    assert done["state"] == "done", done
    assert done["phase"] == "refine"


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
    assert done["phase"] == "assign"
    assert "result" not in done


def test_unknown_job_id_is_structured(tools):
    async def scenario():
        status = await tools["get_global_route_status"]("does-not-exist")
        cancel = await tools["cancel_global_route"]("does-not-exist")
        return status, cancel

    status, cancel = asyncio.run(scenario())
    assert "error" in status and "unknown job_id" in status["error"]
    assert "error" in cancel and "unknown job_id" in cancel["error"]
