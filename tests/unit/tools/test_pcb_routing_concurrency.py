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

from kcaa.router.path_postprocess import OutputSegment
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
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, tuple):
        raw = raw[0]
    return json.loads(raw)


async def _tick() -> None:
    await asyncio.sleep(0.01)


async def _call(tools, board, ref_a="R1", dry_run=True, **kwargs):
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
        **kwargs,
    )


def _connected_result() -> RouteResult:
    """A fake route that actually joins R1.1 (9.5, 20) to C1.1 (20, 30.5)."""
    return RouteResult(
        segments=[
            OutputSegment(
                x1=9.5,
                y1=20.0,
                x2=20.0,
                y2=30.5,
                width=0.25,
                layer="F.Cu",
                net="VCC",
            )
        ],
        start=(9.5, 20.0),
        end=(20.0, 30.5),
        layers_used=["F.Cu"],
        algorithm="pns",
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
        with pytest.raises(asyncio.CancelledError):
            await second
        third = await asyncio.wait_for(_call(tools, board_copy, ref_a="third"), 1.0)
        await first
        return third

    assert "error" not in _payload(asyncio.run(scenario()))


def _run_with_deadline(coro, seconds: float = 4.0):
    """Run ``coro`` in a daemon thread; fail fast if a regression hangs."""
    box: dict = {}

    def runner():
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            box["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"scenario hung for {seconds}s (blocking lock wait?)"
    if "error" in box:
        raise box["error"]
    return box["value"]


def test_lock_wait_keeps_event_loop_live(monkeypatch, tools, board_copy):
    """Waiting for the per-board lock must not stall the event loop.

    A holds the lock for ~0.3 s; B waits on it while a ticker coroutine
    keeps running.  B must not start routing before A finishes, but the
    ticker must stay healthy throughout B's wait (max gap, not total time).
    """
    entered = threading.Event()
    events: list[tuple[str, str]] = []
    events_lock = threading.Lock()

    def sleeper(req, *, cancel=None):
        with events_lock:
            events.append(("enter", req.ref_a))
        if req.ref_a == "holder":
            entered.set()
            time.sleep(0.3)
        else:
            time.sleep(0.01)
        with events_lock:
            events.append(("exit", req.ref_a))
        return RouteResult()

    _patch(monkeypatch, sleeper)

    async def scenario():
        holder = asyncio.create_task(_call(tools, board_copy, ref_a="holder"))
        assert await asyncio.to_thread(entered.wait, 1.0), "holder never started"
        waiter = asyncio.create_task(_call(tools, board_copy, ref_a="waiter"))

        stop = asyncio.Event()
        gaps: list[float] = []
        ticks = 0

        async def ticker():
            nonlocal ticks
            last = asyncio.get_running_loop().time()
            while not stop.is_set():
                await asyncio.sleep(0.002)
                now = asyncio.get_running_loop().time()
                gaps.append(now - last)
                last = now
                ticks += 1

        tick = asyncio.create_task(ticker())
        await asyncio.sleep(0.2)
        assert not waiter.done(), "waiter should still be blocked on the lock"
        stop.set()
        await asyncio.wait_for(tick, 2.0)
        await asyncio.wait_for(waiter, 3.0)
        await asyncio.wait_for(holder, 3.0)
        return ticks, gaps

    ticks, gaps = _run_with_deadline(scenario())
    max_gap = max(gaps)
    assert ticks >= 20, f"event loop starved during lock wait: {ticks} ticks"
    assert max_gap < 0.030, f"event loop stalled during lock wait: {max_gap * 1000:.1f} ms"
    assert [(kind, name) for kind, name in events] == [
        ("enter", "holder"),
        ("exit", "holder"),
        ("enter", "waiter"),
        ("exit", "waiter"),
    ]


def test_cancelled_worker_keeps_lock_until_it_exits(monkeypatch, tools, board_copy):
    entered = threading.Event()
    events: list[tuple[str, str]] = []
    events_lock = threading.Lock()

    def slow_cancel(req, *, cancel=None):
        with events_lock:
            events.append(("enter", req.ref_a))
        if req.ref_a == "slow":
            entered.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not (cancel is not None and cancel.is_set()):
                time.sleep(0.01)
            time.sleep(0.2)  # still inside the route after observing cancel
        else:
            time.sleep(0.01)
        with events_lock:
            events.append(("exit", req.ref_a))
        if req.ref_a == "slow" and cancel is not None and cancel.is_set():
            from kcaa.utils.cancellation import RouteCancelled

            raise RouteCancelled("test")
        return RouteResult()

    _patch(monkeypatch, slow_cancel)

    async def scenario():
        first = asyncio.create_task(_call(tools, board_copy, ref_a="slow", dry_run=False))
        assert await asyncio.to_thread(entered.wait, 1.0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 2.0)
        second = await asyncio.wait_for(_call(tools, board_copy, ref_a="second"), 3.0)
        return second

    assert "error" not in _payload(asyncio.run(scenario()))
    assert events == [
        ("enter", "slow"),
        ("exit", "slow"),
        ("enter", "second"),
        ("exit", "second"),
    ]


def test_board_change_during_route_refuses_write(monkeypatch, tools, board_copy):
    def mutate(req, *, cancel=None):
        with open(board_copy, "ab") as fh:
            fh.write(b"\n")
        return RouteResult()

    _patch(monkeypatch, mutate)
    backups_before = set(glob.glob(board_copy + "*.bak"))
    result = _payload(asyncio.run(_call(tools, board_copy, dry_run=False)))
    assert result.get("error", "").startswith("board changed during routing")
    assert open(board_copy, "rb").read().endswith(b"\n")
    assert set(glob.glob(board_copy + "*.bak")) == backups_before


def test_apply_shoved_tracks_skips_missing_original(board_copy):
    from kcaa.router.pns.shove import TrackObstacle
    from kcaa.tools.pcb_routing_tools import _apply_shoved_tracks, _segment_fields
    from kcaa.utils.pcb_sexp_utils import load_pcb

    data = load_pcb(board_copy)
    count = sum(1 for node in data if _segment_fields(node) is not None)
    orig = TrackObstacle(points=((1.0, 1.0), (2.0, 2.0)), width=0.25, net="X", layer="F.Cu")
    disp = TrackObstacle(points=((3.0, 3.0), (4.0, 4.0)), width=0.25, net="X", layer="F.Cu")
    _apply_shoved_tracks(data, [(orig, disp)])
    assert sum(1 for node in data if _segment_fields(node) is not None) == count


def test_second_same_board_route_after_write_is_not_stale(monkeypatch, tools, board_copy):
    """The stale-snapshot token is captured after acquiring the lock: the
    first route's write must not make the queued second route look stale."""

    calls: list[int] = []

    def writer(req, *, cancel=None):
        time.sleep(0.15 if not calls else 0.01)
        calls.append(1)
        return _connected_result()

    _patch(monkeypatch, writer)

    async def scenario():
        first = asyncio.create_task(
            _call(
                tools,
                board_copy,
                dry_run=False,
                allow_redundant=True,
                allow_same_net_contact=True,
            )
        )
        await asyncio.sleep(0.02)
        second = asyncio.create_task(
            _call(
                tools,
                board_copy,
                dry_run=False,
                allow_redundant=True,
                allow_same_net_contact=True,
            )
        )
        return await asyncio.gather(first, second)

    first, second = (_payload(raw) for raw in asyncio.run(scenario()))
    assert "error" not in first
    assert "error" not in second


def test_concurrent_route_second_call_rechecks_connectivity_under_lock(
    monkeypatch, tools, board_copy
):
    """The connectivity pre-check runs after the per-board lock is held:
    a call queued behind a write must see the new copper and reject as
    already_connected instead of routing and writing a duplicate."""
    from kcaa.tools.pcb_routing_tools import _segment_fields
    from kcaa.utils.pcb_sexp_utils import load_pcb

    calls = 0
    calls_lock = threading.Lock()

    def writer(req, *, cancel=None):
        nonlocal calls
        with calls_lock:
            calls += 1
        if calls == 1:
            time.sleep(0.15)
        return _connected_result()

    _patch(monkeypatch, writer)

    async def scenario():
        first = asyncio.create_task(_call(tools, board_copy, dry_run=False))
        await asyncio.sleep(0.02)
        second = asyncio.create_task(_call(tools, board_copy, dry_run=False))
        return await asyncio.gather(first, second)

    first, second = (_payload(raw) for raw in asyncio.run(scenario()))
    results = [first, second]
    successes = [r for r in results if "error" not in r]
    rejected = [r for r in results if r.get("reason") == "already_connected"]
    assert len(successes) == 1, results
    assert len(rejected) == 1, results
    assert rejected[0]["written"] is False
    assert rejected[0]["backup_path"] is None
    assert calls == 1

    before = load_pcb(_FIXTURE)
    after = load_pcb(board_copy)
    before_segments = sum(1 for node in before if _segment_fields(node) is not None)
    after_segments = sum(1 for node in after if _segment_fields(node) is not None)
    assert after_segments == before_segments + 1


def test_cancelled_queued_worker_releases_lock(monkeypatch, tools, tmp_path):
    """A route cancelled while its worker is still queued must not leak the
    per-board lock, and the queued worker must stop at its first checkpoint."""
    import concurrent.futures

    import kcaa.tools.pcb_routing_tools as routing_tools

    # Keep the identity step off the executor so this test exercises the
    # queued *route worker* (the shield path), not a queued identity hash.
    async def fast_identity(path):
        return routing_tools._board_identity(path)

    monkeypatch.setattr(routing_tools, "_identify_board", fast_identity)

    board_a = str(tmp_path / "a.kicad_pcb")
    board_b = str(tmp_path / "b.kicad_pcb")
    shutil.copy(_FIXTURE, board_a)
    shutil.copy(_FIXTURE, board_b)

    entered = threading.Event()
    events: list[tuple[str, str]] = []
    events_lock = threading.Lock()

    def queued_router(req, *, cancel=None):
        with events_lock:
            events.append(("enter", req.ref_a))
        if req.ref_a == "A":
            entered.set()
            time.sleep(0.25)
        elif req.ref_a == "B":
            if cancel is not None and cancel.is_set():
                with events_lock:
                    events.append(("cancelled-first-checkpoint", req.ref_a))
                raise RouteCancelled("queued")
            time.sleep(0.05)
        else:
            time.sleep(0.01)
        with events_lock:
            events.append(("exit", req.ref_a))
        return RouteResult()

    _patch(monkeypatch, queued_router)

    async def scenario():
        asyncio.get_running_loop().set_default_executor(
            concurrent.futures.ThreadPoolExecutor(max_workers=1)
        )
        first = asyncio.create_task(_call(tools, board_a, ref_a="A"))
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.005)
        assert entered.is_set()
        queued = asyncio.create_task(_call(tools, board_b, ref_a="B"))
        await asyncio.sleep(0.05)  # B holds its lock; its worker is queued
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(queued, 2.0)
        third = await asyncio.wait_for(_call(tools, board_b, ref_a="C"), 3.0)
        await asyncio.wait_for(first, 3.0)
        return third

    assert "error" not in _payload(asyncio.run(scenario()))
    assert events == [
        ("enter", "A"),
        ("exit", "A"),
        ("enter", "B"),
        ("cancelled-first-checkpoint", "B"),
        ("enter", "C"),
        ("exit", "C"),
    ]


def test_same_tick_same_size_edit_is_detected(monkeypatch, tools, board_copy):
    """Content fingerprint catches same-size edits that mtime can miss.

    The edit happens in the worker immediately (no sleep) and its mtime is
    then pinned back to the pre-edit value: this emulates a filesystem whose
    mtime tick did not advance (ZFS granularity can be milliseconds).  Size
    is unchanged too, so only a content fingerprint can detect it.
    """

    def same_size_edit(req, *, cancel=None):
        st = os.stat(board_copy)
        with open(board_copy, "rb") as fh:
            data = fh.read()
        assert b"(end 20 20)" in data
        edited = data.replace(b"(end 20 20)", b"(end 21 20)", 1)
        assert len(edited) == len(data)
        with open(board_copy, "wb") as fh:
            fh.write(edited)
        os.utime(board_copy, ns=(st.st_atime_ns, st.st_mtime_ns))
        return RouteResult()

    _patch(monkeypatch, same_size_edit)
    backups_before = set(glob.glob(board_copy + "*.bak"))
    result = _payload(asyncio.run(_call(tools, board_copy, dry_run=False)))
    assert result.get("error") == "board changed during routing; nothing written"
    assert open(board_copy, "rb").read().count(b"(end 21 20)") == 1
    assert set(glob.glob(board_copy + "*.bak")) == backups_before


def test_identity_hash_runs_off_event_loop(monkeypatch, tools, tmp_path):
    """The stale-snapshot SHA-256 must execute off the event-loop thread.

    Thread identity is the deterministic proof (no timing threshold): the
    early checks must run on a worker.  The final check is deliberately
    synchronous on the loop (see the write-race tests), so it is expected to
    appear as a loop-thread call.
    """
    import kcaa.tools.pcb_routing_tools as routing_tools

    board = str(tmp_path / "big.kicad_pcb")
    with open(board, "wb") as fh:
        fh.write(b"x" * (8 * 1024 * 1024))

    real_identity = routing_tools._board_identity
    seen_threads: list[int] = []

    def recording_identity(path):
        seen_threads.append(threading.get_ident())
        return real_identity(path)

    monkeypatch.setattr(routing_tools, "_board_identity", recording_identity)

    def fake(req, *, cancel=None):
        return RouteResult()

    _patch(monkeypatch, fake)
    # The huge file is only there to make hashing expensive; parsing is
    # irrelevant to this test, so keep the write path cheap.
    monkeypatch.setattr(routing_tools, "load_pcb", lambda path: [])
    # ``save_pcb`` copies the (large) file for its .bak and fsyncs; that is
    # already documented as a write-path stall and is not under test here.
    monkeypatch.setattr(routing_tools, "save_pcb", lambda path, data: None)
    # The board bytes are deliberately not a real PCB: skip the connectivity
    # checks whose job is to parse them (this test is about fingerprinting).
    monkeypatch.setattr(
        routing_tools,
        "copper_components",
        lambda path, net, data=None: [frozenset({("F.Cu", 0.0, 0.0)})],
    )
    monkeypatch.setattr(routing_tools, "pads_connected", lambda *args, **kwargs: True)

    async def scenario():
        loop_ident = threading.get_ident()
        gaps: list[float] = []
        stop = asyncio.Event()

        async def ticker():
            last = asyncio.get_running_loop().time()
            while not stop.is_set():
                await asyncio.sleep(0.001)
                now = asyncio.get_running_loop().time()
                gaps.append(now - last)
                last = now

        tick = asyncio.create_task(ticker())
        raw = await asyncio.wait_for(_call(tools, board, dry_run=False, allow_redundant=True), 5.0)
        stop.set()
        await asyncio.wait_for(tick, 1.0)
        return loop_ident, raw, gaps

    loop_ident, raw, gaps = asyncio.run(scenario())
    assert "error" not in _payload(raw)
    assert seen_threads, "identity was never computed"
    assert all(ident != loop_ident for ident in seen_threads[:-1]), (
        "early identity checks ran on the event-loop thread"
    )
    assert seen_threads[-1] == loop_ident, "final check should be synchronous on the loop"
    # Loose sanity bound only; thread identity above is the real assertion.
    assert max(gaps) < 0.250


def test_cancel_during_identity_hash_releases_lock(monkeypatch, tools, board_copy):
    """Cancellation at a write-phase identity await must release the lock."""
    import kcaa.tools.pcb_routing_tools as routing_tools

    real_identity = routing_tools._board_identity
    started = threading.Event()
    calls = {"n": 0}

    def slow_first_identity(path):
        calls["n"] += 1
        if calls["n"] == 1:
            started.set()
            time.sleep(0.3)
        return real_identity(path)

    monkeypatch.setattr(routing_tools, "_board_identity", slow_first_identity)

    def fake(req, *, cancel=None):
        return RouteResult()

    _patch(monkeypatch, fake)
    before = open(board_copy, "rb").read()
    backups_before = set(glob.glob(board_copy + "*.bak"))

    async def scenario():
        task = asyncio.create_task(_call(tools, board_copy, dry_run=False))
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.005)
        assert started.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2.0)
        # The lock must be free now; a second same-board call may hash fast.
        return await asyncio.wait_for(_call(tools, board_copy, dry_run=True), 2.0)

    assert "error" not in _payload(asyncio.run(scenario()))
    assert open(board_copy, "rb").read() == before
    assert set(glob.glob(board_copy + "*.bak")) == backups_before


def test_identity_hash_does_not_wait_for_saturated_default_executor(monkeypatch, tools, board_copy):
    """Fingerprints have their own pool; saturating the router pool must not
    delay the write path (``to_thread`` for identity would queue and time out).
    """
    import kcaa.tools.pcb_routing_tools as routing_tools

    real_to_thread = asyncio.to_thread

    async def selective_to_thread(fn, *args, **kwargs):
        # Run only the route worker inline so the write path (load +
        # fingerprints) must use its dedicated pool while the default
        # executor stays saturated.
        if fn is routing_tools._route_with_lock:
            return fn(*args, **kwargs)
        return await real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(routing_tools, "_to_thread", selective_to_thread)

    def fake(req, *, cancel=None):
        return _connected_result()

    _patch(monkeypatch, fake)

    workers = min(32, (os.cpu_count() or 1) + 4)

    async def scenario():
        gate = threading.Event()
        loop = asyncio.get_running_loop()
        blockers = [loop.run_in_executor(None, gate.wait, 10.0) for _ in range(workers)]
        await asyncio.sleep(0.05)  # let the default executor saturate
        try:
            started = time.monotonic()
            raw = await asyncio.wait_for(_call(tools, board_copy, dry_run=False), 1.0)
            return raw, time.monotonic() - started
        finally:
            gate.set()
            await asyncio.wait_for(asyncio.gather(*blockers), 5.0)

    raw, elapsed = asyncio.run(scenario())
    assert "error" not in _payload(raw)
    assert elapsed < 1.0


def test_edit_during_load_is_rejected_and_preserved(monkeypatch, tools, board_copy):
    """A write between load and the final fingerprint must reject the route.

    ``_load_with_identity`` loads first and hashes afterwards in one worker
    call; an edit made inside ``load_pcb`` changes the digest, and because
    the handler never reaches ``save_pcb`` the concurrent marker survives.
    """
    import kcaa.tools.pcb_routing_tools as routing_tools

    real_load = routing_tools.load_pcb

    def load_then_edit(path):
        data = real_load(path)
        with open(path, "ab") as fh:
            fh.write(b"\n; concurrent marker\n")
        return data

    monkeypatch.setattr(routing_tools, "load_pcb", load_then_edit)

    def fake(req, *, cancel=None):
        return RouteResult()

    _patch(monkeypatch, fake)
    backups_before = set(glob.glob(board_copy + "*.bak"))
    result = _payload(asyncio.run(_call(tools, board_copy, dry_run=False)))
    assert result.get("error") == "board changed during routing; nothing written"
    assert b"; concurrent marker" in open(board_copy, "rb").read()
    assert set(glob.glob(board_copy + "*.bak")) == backups_before


def test_final_sync_check_catches_write_during_load_await(monkeypatch, tools, board_copy):
    """A same-loop write during the load/pre-check await must not be lost.

    The racing load wrapper returns the *old* data+digest (so the early
    digest check passes); only the synchronous final check before save_pcb
    can reject the marker edit.  Deleting that check loses the marker.
    """
    import kcaa.tools.pcb_routing_tools as routing_tools

    real_load_with_identity = routing_tools._load_with_identity
    marker = b"\n; race marker\n"
    state: dict = {}

    async def racing_load(path):
        result = await real_load_with_identity(path)
        state["ready"].set()
        await state["resume"].wait()
        return result

    monkeypatch.setattr(routing_tools, "_load_with_identity", racing_load)

    def fake(req, *, cancel=None):
        return RouteResult()

    _patch(monkeypatch, fake)
    backups_before = set(glob.glob(board_copy + "*.bak"))

    async def scenario():
        state["ready"] = asyncio.Event()
        state["resume"] = asyncio.Event()

        async def writer():
            await state["ready"].wait()
            with open(board_copy, "ab") as fh:
                fh.write(marker)
            state["resume"].set()

        writer_task = asyncio.create_task(writer())
        raw = await asyncio.wait_for(_call(tools, board_copy, dry_run=False), 3.0)
        await asyncio.wait_for(writer_task, 1.0)
        return raw

    result = _payload(asyncio.run(scenario()))
    assert result.get("error") == "board changed during routing; nothing written"
    assert marker in open(board_copy, "rb").read()
    assert set(glob.glob(board_copy + "*.bak")) == backups_before


def test_final_check_catches_write_after_assembly(monkeypatch, tools, board_copy):
    """A marker written at the post-assembly stage must be rejected.

    Production has no await between assembly and save, so the test hook
    writes the marker synchronously at exactly that point (the strongest
    same-loop interleaving possible there); only the final check sees it.
    """
    import kcaa.tools.pcb_routing_tools as routing_tools

    real_apply = routing_tools._apply_shoved_tracks
    marker = b"\n; assembly marker\n"

    def apply_then_write(data, moved_pairs):
        real_apply(data, moved_pairs)
        with open(board_copy, "ab") as fh:
            fh.write(marker)

    monkeypatch.setattr(routing_tools, "_apply_shoved_tracks", apply_then_write)

    def fake(req, *, cancel=None):
        return RouteResult()

    _patch(monkeypatch, fake)
    backups_before = set(glob.glob(board_copy + "*.bak"))
    result = _payload(asyncio.run(_call(tools, board_copy, dry_run=False)))
    assert result.get("error") == "board changed during routing; nothing written"
    assert marker in open(board_copy, "rb").read()
    assert set(glob.glob(board_copy + "*.bak")) == backups_before


def test_no_await_between_final_check_and_save(monkeypatch, tools, board_copy):
    """The final check and save_pcb must stay in one synchronous segment.

    A writer coroutine is made runnable from inside the final check (the
    event is set on the loop thread).  With no await it runs only after
    save_pcb, so its marker survives; inserting an await before save lets
    it write first and the save overwrites it.
    """
    import kcaa.tools.pcb_routing_tools as routing_tools

    real_identity = routing_tools._board_identity
    marker = b"\n; post-final-check marker\n"
    state: dict = {}

    def hooked_identity(path):
        digest = real_identity(path)
        if threading.get_ident() == state["loop_ident"]:
            state["final_ready"].set()
        return digest

    monkeypatch.setattr(routing_tools, "_board_identity", hooked_identity)

    def fake(req, *, cancel=None):
        return _connected_result()

    _patch(monkeypatch, fake)

    async def scenario():
        state["loop_ident"] = threading.get_ident()
        state["final_ready"] = asyncio.Event()

        async def writer():
            await state["final_ready"].wait()
            with open(board_copy, "ab") as fh:
                fh.write(marker)

        writer_task = asyncio.create_task(writer())
        raw = await asyncio.wait_for(_call(tools, board_copy, dry_run=False), 3.0)
        await asyncio.wait_for(writer_task, 1.0)
        return raw

    result = _payload(asyncio.run(scenario()))
    assert "error" not in result
    assert marker in open(board_copy, "rb").read(), (
        "writer ran between the final check and save_pcb"
    )
