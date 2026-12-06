"""End-to-end MCP cancellation via the FastMCP in-memory transport.

fastmcp's client does not send ``notifications/cancelled`` when the caller
simply cancels its own task; the documented trigger that reaches the
server is a transport/session close (the streamable-HTTP disconnect path).
This test closes the client session while the tool call is in flight and
asserts the worker observed cancellation and wrote nothing.
"""

from __future__ import annotations

import asyncio
import glob
import os
import shutil
import threading
import time

import pytest

from kcaa.router.router import RouteResult
from kcaa.utils.cancellation import RouteCancelled

_BOARD = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "fixtures", "test_board.kicad_pcb")
)


@pytest.fixture
def board_copy(tmp_path):
    dst = tmp_path / "board.kicad_pcb"
    shutil.copy(_BOARD, dst)
    return str(dst)


def test_client_session_close_cancels_server_worker(monkeypatch, board_copy):
    from fastmcp import Client, FastMCP

    from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools

    entered = threading.Event()
    observed: list[str] = []

    def blocking_router(req, *, cancel=None):
        entered.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                observed.append("cancel")
                raise RouteCancelled("mcp-cancel")
            time.sleep(0.01)
        observed.append("timeout")
        return RouteResult()

    monkeypatch.setattr("kcaa.tools.pcb_routing_tools.auto_route_pair", blocking_router)

    mcp = FastMCP("cancel-integration")
    register_pcb_routing_tools(mcp)
    before = open(board_copy, "rb").read()
    backups_before = set(glob.glob(board_copy + "*.bak"))

    async def scenario() -> None:
        client = Client(mcp)
        await client.__aenter__()
        args = {
            "pcb_path": board_copy,
            "ref_a": "R1",
            "pad_a": "1",
            "ref_b": "C1",
            "pad_b": "1",
            "net": "VCC",
            "algorithm": "astar",
            "dry_run": False,
        }
        task = asyncio.create_task(client.call_tool_mcp("pcb_route_pad_to_pad", args))
        assert await asyncio.to_thread(entered.wait, 2.0), "tool handler never started"

        # Closing the session is the in-memory analogue of an HTTP disconnect.
        await client.__aexit__(None, None, None)
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await asyncio.wait_for(task, 3.0)

        for _ in range(100):
            if observed:
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())

    assert observed == ["cancel"]
    assert open(board_copy, "rb").read() == before
    assert set(glob.glob(board_copy + "*.bak")) == backups_before
