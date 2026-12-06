"""Concurrency, cancellation, and per-board serialization of the routing tool.

The real router is replaced with deterministic stand-ins: these tests
cover the handler's event-loop hygiene and locking, not route geometry.
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import shutil
import threading
import time

import pytest

from kcaa.router.router import RouteResult
from kcaa.utils.cancellation import RouteCancelled

_FIXTURE = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "fixtures", "test_board.kicad_pcb")
)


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
def board_copy(tmp_path):
    dst = tmp_path / "board.kicad_pcb"
    shutil.copy(_FIXTURE, dst)
    return str(dst)


def _payload(raw):
    if isinstance(raw, tuple):
        raw = raw[0]
    return json.loads(raw)


async def _tick() -> None:
    await asyncio.sleep(0.01)


async def _call(tools, board, ref_a="R1", dry_run=True):
    return await tools["pcb_route_pad_to_pad"](
        pcb_path=board,
        ref_a=ref_a,
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        ctx=None,
        algorithm="astar",
        dry_run=dry_run,
    )


def _patch(monkeypatch, fake):
    monkeypatch.setattr("kcaa.tools.pcb_routing_tools.auto_route_pair", fake)


def test_route_runs_off_event_loop(monkeypatch, tools, board_copy):
    gate = threading.Event()

    def blocking(req, *, cancel=None):
        gate.wait(2.0)
        return RouteResult()

    _patch(monkeypatch, blocking)

    async def scenario():
        started = time.monotonic()
        task = asyncio.create_task(_call(tools, board_copy))
        await asyncio.sleep(0.05)
        # The event loop must stay responsive while the route blocks.
        await asyncio.wait_for(_tick(), 0.3)
        gate.set()
        payload = await asyncio.wait_for(task, 2.0)
        # A handler that ran the route inline would block the loop until the
        # stub's 2 s gate timeout, far past this budget.
        assert time.monotonic() - started < 0.5
        return payload

    payload = _payload(asyncio.run(scenario()))
    assert "error" not in payload


def test_cancel_stops_worker_before_write(monkeypatch, tools, board_copy):
    observed: list[bool] = []

    def cancellable(req, *, cancel=None):
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                observed.append(True)
                raise RouteCancelled("test")
            time.sleep(0.01)
        return RouteResult()

    _patch(monkeypatch, cancellable)
    before = open(board_copy, "rb").read()
    backups_before = set(glob.glob(board_copy + "*.bak"))

    async def scenario():
        task = asyncio.create_task(_call(tools, board_copy, dry_run=False))
        await asyncio.sleep(0.15)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    deadline = time.monotonic() + 0.5
    while not observed and time.monotonic() < deadline:
        time.sleep(0.01)
    assert observed, "worker never observed the cancel token"
    assert open(board_copy, "rb").read() == before
    assert set(glob.glob(board_copy + "*.bak")) == backups_before


def test_same_board_routes_are_serialized(monkeypatch, tools, board_copy):
    events: list[tuple[str, str, float]] = []
    events_lock = threading.Lock()

    def serial(req, *, cancel=None):
        with events_lock:
            events.append(("enter", req.ref_a, time.monotonic()))
        time.sleep(0.2)
        with events_lock:
            events.append(("exit", req.ref_a, time.monotonic()))
        return RouteResult()

    _patch(monkeypatch, serial)

    async def scenario():
        first = asyncio.create_task(_call(tools, board_copy, ref_a="first"))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(_call(tools, board_copy, ref_a="second"))
        await asyncio.gather(first, second)

    asyncio.run(scenario())

    order = [(kind, name) for kind, name, _ in events]
    assert order == [
        ("enter", "first"),
        ("exit", "first"),
        ("enter", "second"),
        ("exit", "second"),
    ]
    first_exit = next(t for kind, name, t in events if kind == "exit" and name == "first")
    second_enter = next(t for kind, name, t in events if kind == "enter" and name == "second")
    assert second_enter >= first_exit


def test_different_boards_run_concurrently(monkeypatch, tools, tmp_path):
    board_a = str(tmp_path / "a.kicad_pcb")
    board_b = str(tmp_path / "b.kicad_pcb")
    shutil.copy(_FIXTURE, board_a)
    shutil.copy(_FIXTURE, board_b)

    intervals: dict[str, list[float]] = {}
    intervals_lock = threading.Lock()

    def overlapping(req, *, cancel=None):
        start = time.monotonic()
        time.sleep(0.3)
        end = time.monotonic()
        with intervals_lock:
            intervals[req.pcb_path] = [start, end]
        return RouteResult()

    _patch(monkeypatch, overlapping)

    async def scenario():
        await asyncio.gather(
            _call(tools, board_a),
            _call(tools, board_b),
        )

    asyncio.run(scenario())

    a_start, a_end = intervals[board_a]
    b_start, b_end = intervals[board_b]
    assert a_start < b_end and b_start < a_end, "different boards did not overlap"


def test_cancelled_lock_wait_does_not_leak_lock(monkeypatch, tools, board_copy):
    def timed(req, *, cancel=None):
        time.sleep(0.3 if req.ref_a == "slow" else 0.01)
        return RouteResult()

    _patch(monkeypatch, timed)

    async def scenario():
        first = asyncio.create_task(_call(tools, board_copy, ref_a="slow"))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(_call(tools, board_copy, ref_a="second"))
        await asyncio.sleep(0.1)
        second.cancel()
        try:
            await second
        except asyncio.CancelledError:
            pass
        third = await asyncio.wait_for(_call(tools, board_copy, ref_a="third"), 1.0)
        await first
        return third

    assert "error" not in _payload(asyncio.run(scenario()))
