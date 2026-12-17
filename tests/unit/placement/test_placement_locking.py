"""Concurrency tests for the synchronous placement mutators.

Every one of the five read-modify-write placement tools takes the same
per-board lock as the analytic-placement job, for the whole read → modify →
write critical section.  These tests exercise the resulting contract:

* a busy board is refused with an error naming the file, without a partial
  write or a stray backup;
* the lock is released after an error return, so the next call is not stuck;
* a concurrent writer that lands after the tool's read is not clobbered;
* a manual edit attempted while a real placement job is in flight is either
  refused or serialized after the job — never silently overwritten.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import shutil
import threading
import time

import pytest

from kcaa.placement.analytic import _build_cells
import kcaa.tools.pcb_placement_tools as placement_module
from kcaa.utils.board_locks import route_lock_for
from kcaa.utils.pcb_footprint_utils import find_footprint, get_fp_at, set_fp_at
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

SMALL_FIXTURE = (
    Path(__file__).resolve().parent.parent / "tools" / "fixtures" / "test_board.kicad_pcb"
)
BENCH_FIXTURE = Path(__file__).parent / "fixtures" / "board_mozc_dial.kicad_pcb"

MUTATORS = (
    "set_footprint_position",
    "flip_footprint",
    "align_footprints",
    "distribute_footprints",
    "move_footprints_by_delta",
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
def tools() -> dict:
    mock = _MockMCP()
    placement_module.register_pcb_placement_tools(mock)
    return mock.tools


@pytest.fixture()
def board_path(tmp_path: Path) -> Path:
    target = tmp_path / "board.kicad_pcb"
    shutil.copy(SMALL_FIXTURE, target)
    return target


@pytest.fixture()
def bench_path(tmp_path: Path) -> Path:
    target = tmp_path / "bench.kicad_pcb"
    shutil.copy(BENCH_FIXTURE, target)
    return target


def _mutator(tools: dict, name: str, path: Path):
    """Build a valid call for each of the five placement mutators."""
    if name == "set_footprint_position":
        return tools[name](
            str(path),
            items=[{"reference": "R1", "x": 10.0, "y": 20.0}],
            ctx=None,
            force=True,
        )
    if name == "flip_footprint":
        return tools[name](str(path), reference="R1", ctx=None)
    if name == "align_footprints":
        return tools[name](str(path), references=["R1", "C1"], axis="x", coordinate=None, ctx=None)
    if name == "distribute_footprints":
        return tools[name](str(path), references=["R1", "C1", "J1"], axis="x", ctx=None)
    return tools[name](str(path), references=["R1"], dx=0.1, dy=0.1, ctx=None)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(path.name + ".bak*"))


@pytest.mark.parametrize("name", MUTATORS)
def test_busy_board_is_refused_without_writing(
    tools, board_path: Path, monkeypatch, name: str
) -> None:
    """A held board yields a clear busy error, no write, no backup, then works."""
    monkeypatch.setattr(placement_module, "BOARD_LOCK_TIMEOUT_S", 0.2)
    lock = route_lock_for(str(board_path))
    assert lock.acquire(timeout=1.0)
    before_hash = _sha256(board_path)
    before_mtime = board_path.stat().st_mtime_ns
    try:
        result = asyncio.run(_mutator(tools, name, board_path))
    finally:
        lock.release()

    assert "error" in result, result
    assert "busy" in result["error"]
    assert str(board_path) in result["error"]
    assert _sha256(board_path) == before_hash
    assert board_path.stat().st_mtime_ns == before_mtime
    assert _backups(board_path) == []

    # The failed acquire released nothing it held; a subsequent call works.
    retry = asyncio.run(_mutator(tools, name, board_path))
    assert "error" not in retry, retry


@pytest.mark.parametrize("name", MUTATORS)
def test_lock_is_released_after_a_save_error(
    tools, board_path: Path, monkeypatch, name: str
) -> None:
    """An OSError from save_pcb releases the lock so the next call succeeds."""
    monkeypatch.setattr(placement_module, "BOARD_LOCK_TIMEOUT_S", 0.2)
    real_save = placement_module.save_pcb
    calls = {"count": 0}

    def flaky_save(path: str, data: list) -> str | None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("simulated disk failure")
        return real_save(path, data)

    monkeypatch.setattr(placement_module, "save_pcb", flaky_save)

    first = asyncio.run(_mutator(tools, name, board_path))
    assert "error" in first, first
    assert "Failed to write PCB file" in first["error"]

    second = asyncio.run(_mutator(tools, name, board_path))
    assert "error" not in second, second


def test_lock_is_released_after_an_uncaught_exception(tools, board_path: Path, monkeypatch) -> None:
    """An exception escaping the critical section still releases the lock."""
    monkeypatch.setattr(placement_module, "BOARD_LOCK_TIMEOUT_S", 0.2)
    real_load = placement_module.load_pcb
    state = {"first": True}

    def flaky_load(path: str) -> list:
        if state["first"]:
            state["first"] = False
            raise RuntimeError("simulated parse failure")
        return real_load(path)

    monkeypatch.setattr(placement_module, "load_pcb", flaky_load)

    with pytest.raises(RuntimeError, match="simulated parse failure"):
        asyncio.run(_mutator(tools, "set_footprint_position", board_path))

    retry = asyncio.run(_mutator(tools, "set_footprint_position", board_path))
    assert "error" not in retry, retry


def test_lock_covers_the_read_modify_write_window(tools, board_path: Path, monkeypatch) -> None:
    """A writer between the tool's read and write is not clobbered.

    The tool's ``load_pcb`` is paused inside the critical section.  A second
    writer changes ``C1`` using the same board lock.  With the lock spanning
    the read, the writer can only run after the tool releases; both edits
    survive.  If the lock wrapped only ``save_pcb``, the tool would overwrite
    the writer's change with its older tree.
    """
    real_load = placement_module.load_pcb
    loaded = threading.Event()
    proceed = threading.Event()

    def paused_load(path: str) -> list:
        data = real_load(path)
        loaded.set()
        assert proceed.wait(15.0)
        return data

    monkeypatch.setattr(placement_module, "load_pcb", paused_load)

    tool_result: dict = {}

    def run_tool() -> None:
        tool_result["value"] = asyncio.run(
            tools["set_footprint_position"](
                str(board_path),
                items=[{"reference": "R1", "x": 10.5, "y": 20.5}],
                ctx=None,
                force=True,
            )
        )

    tool_thread = threading.Thread(target=run_tool)
    tool_thread.start()
    assert loaded.wait(15.0)

    writer_attempted = threading.Event()
    writer_saved = threading.Event()

    def run_writer() -> None:
        lock = route_lock_for(str(board_path))
        writer_attempted.set()
        assert lock.acquire(timeout=15.0)
        try:
            data = load_pcb(str(board_path))
            set_fp_at(find_footprint(data, "C1"), 20.0, 31.0, 90.0)
            save_pcb(str(board_path), data)
        finally:
            lock.release()
        writer_saved.set()

    writer_thread = threading.Thread(target=run_writer)
    writer_thread.start()
    assert writer_attempted.wait(15.0)

    # Bounded poll of a real observable: with the read inside the lock the
    # writer cannot save yet; without it the writer saves almost immediately.
    # The 0.5 s window only distinguishes those two schedules.
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline and not writer_saved.is_set():
        time.sleep(0.01)

    proceed.set()
    tool_thread.join(15.0)
    writer_thread.join(15.0)

    assert not tool_thread.is_alive()
    assert not writer_thread.is_alive()
    assert "error" not in tool_result["value"], tool_result["value"]

    data = load_pcb(str(board_path))
    assert get_fp_at(find_footprint(data, "R1")) == (10.5, 20.5, 0.0)
    assert get_fp_at(find_footprint(data, "C1")) == (20.0, 31.0, 90.0)


async def _await_terminal(tools: dict, job_id: str, timeout: float = 120.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = await tools["get_placement_job_status"](job_id)
        if last["state"] in {"done", "cancelled", "failed", "conflict"}:
            return last
        await asyncio.sleep(0.02)
    raise AssertionError(f"placement job {job_id} did not finish; last {last}")


def test_manual_edit_during_job_is_refused_not_lost(tools, bench_path: Path) -> None:
    """Reproduce the original data-loss race against a real placement job.

    A fixed anchor is edited while the job is solving.  The outcome must be
    either a busy refusal (anchor unchanged) or a serialized edit that the
    job's final write preserves.  A silent overwrite — the pre-fix bug — is
    rejected by comparing the tool's reported position with the on-disk one.
    """
    cells = _build_cells(load_pcb(str(bench_path)))
    anchor = next(cell for cell in cells if not cell.movable and cell.bbox_off is not None)
    original = (anchor.x, anchor.y, anchor.rotation)
    edited_x = round((anchor.x + 2.0) / 1.27) * 1.27
    edited_y = round((anchor.y + 2.0) / 1.27) * 1.27

    async def scenario() -> tuple[dict, dict, dict]:
        start = await tools["start_placement_job"](str(bench_path), iterations=500)
        # Wait for a real observable: the solver has completed an iteration.
        deadline = time.monotonic() + 60.0
        status: dict = {}
        while time.monotonic() < deadline:
            status = await tools["get_placement_job_status"](start["job_id"])
            if status["state"] in {"done", "cancelled", "failed", "conflict"}:
                break
            if status["iteration"] >= 1:
                break
            await asyncio.sleep(0.01)
        assert status.get("state") == "running", status
        assert status.get("iteration", 0) >= 1, status

        edit = await tools["set_footprint_position"](
            str(bench_path),
            items=[{"reference": anchor.reference, "x": edited_x, "y": edited_y}],
            ctx=None,
            force=True,
        )
        terminal = await _await_terminal(tools, start["job_id"])
        return start, edit, terminal

    _, edit, terminal = asyncio.run(scenario())
    assert terminal["state"] == "done", terminal

    assert "error" not in edit or "busy" in edit["error"], edit
    placed = get_fp_at(find_footprint(load_pcb(str(bench_path)), anchor.reference))
    if "error" in edit:
        # Refused: the job's final write is the only write, the anchor is fixed,
        # and the manual edit never reached disk.
        assert placed == original, (placed, original)
    else:
        # Serialized after the job: the reported edit must be the on-disk one.
        assert placed == (edited_x, edited_y, anchor.rotation), (placed, edit)
