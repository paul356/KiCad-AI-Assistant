"""Board-identity conflict detection for the placement job.

The job holds the per-board lock, but other write sites (zone/text/edit/
library/group tools) do not take it.  Like the routing job, the placement job
therefore fingerprints the board when it reads it and re-checks the fingerprint
immediately before its single write; a changed board is a distinct
``conflict`` terminal state, never a silent overwrite.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
import time

import pytest

import kcaa.tools.pcb_placement_tools as placement_module
from kcaa.utils.pcb_sexp_utils import load_pcb

FIXTURE = Path(__file__).parent / "fixtures" / "board_mozc_dial.kicad_pcb"
TERMINAL = frozenset({"done", "cancelled", "failed", "conflict"})


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def placement_tools() -> dict:
    mock = _MockMCP()
    placement_module.register_pcb_placement_tools(mock)
    return mock.tools


@pytest.fixture()
def board_path(tmp_path: Path) -> Path:
    target = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, target)
    return target


def _backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(path.name + ".bak*"))


def test_board_changed_before_write_fails_with_conflict(placement_tools, board_path: Path) -> None:
    """A non-locking writer between load and write makes the job refuse."""

    async def scenario() -> tuple[dict, bytes]:
        start = await placement_tools["start_placement_job"](
            str(board_path), iterations=30, dry_run=False
        )
        deadline = time.monotonic() + 60.0
        status: dict = {}
        while time.monotonic() < deadline:
            status = await placement_tools["get_placement_job_status"](start["job_id"])
            if status["state"] in TERMINAL or status.get("iteration", 0) >= 1:
                break
            await asyncio.sleep(0.01)
        assert status["state"] == "running", status
        assert status["iteration"] >= 1, status

        # An out-of-scope writer that does not take the board lock.  Appending
        # whitespace keeps the file valid while changing size and hash.
        modified = board_path.read_bytes() + b"\n"
        board_path.write_bytes(modified)

        final: dict = {}
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            final = await placement_tools["get_placement_job_status"](start["job_id"])
            if final["state"] in TERMINAL:
                return final, modified
            await asyncio.sleep(0.02)
        raise AssertionError(f"job did not finish: {final}")

    status, modified = asyncio.run(scenario())

    assert status["state"] == "conflict", status
    assert "changed externally" in status["error"]
    assert str(board_path) in status["error"]
    assert "result" not in status
    assert board_path.read_bytes() == modified
    assert _backups(board_path) == []


def test_success_path_checks_identity(placement_tools, board_path: Path, monkeypatch) -> None:
    """A successful job fingerprints the board on read and again before writing."""
    real_identity = placement_module._board_identity
    calls = {"count": 0}

    def counting_identity(path: str):
        calls["count"] += 1
        return real_identity(path)

    monkeypatch.setattr(placement_module, "_board_identity", counting_identity)

    async def scenario() -> dict:
        start = await placement_tools["start_placement_job"](
            str(board_path), iterations=5, dry_run=False
        )
        deadline = time.monotonic() + 60.0
        status: dict = {}
        while time.monotonic() < deadline:
            status = await placement_tools["get_placement_job_status"](start["job_id"])
            if status["state"] in TERMINAL:
                return status
            await asyncio.sleep(0.02)
        raise AssertionError(f"job did not finish: {status}")

    status = asyncio.run(scenario())

    assert status["state"] == "done", status
    assert "result" in status
    # Capture before load, one guard after load, one immediately before save.
    assert calls["count"] >= 3
    assert _backups(board_path), "a successful job creates its .bak on write"
    # And the written board is a valid parse.
    assert load_pcb(str(board_path))
