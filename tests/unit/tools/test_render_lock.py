"""matplotlib renders are serialized process-wide.

pyplot figure management is global; a failure-evidence render on a routing
worker thread must not race a board render on the event loop.
"""

from __future__ import annotations

import concurrent.futures
import os
import threading
import time

import kcaa.tools.render_board_tools as render_board_tools
import kcaa.tools.render_route_state as render_route_state

_BOARD = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "fixtures", "test_board.kicad_pcb")
)


def _install_slow_figure(monkeypatch, log, log_lock, local):
    """Make figure creation sleep and record (label, enter, exit) intervals."""
    original = render_board_tools._new_board_figure

    def slow_figure(*args, **kwargs):
        label = local.label
        start = time.monotonic()
        time.sleep(0.1)
        fig = original(*args, **kwargs)
        end = time.monotonic()
        with log_lock:
            log.append((label, start, end))
        return fig

    monkeypatch.setattr(render_board_tools, "_new_board_figure", slow_figure)
    monkeypatch.setattr(render_route_state, "_new_board_figure", slow_figure)


def _assert_disjoint(intervals):
    ordered = sorted(intervals, key=lambda row: row[1])
    assert len(ordered) == 2
    first, second = ordered
    assert first[2] <= second[1], f"render intervals overlapped: {intervals}"


def test_two_route_attempt_renders_are_serialized(monkeypatch):
    log: list[tuple[str, float, float]] = []
    log_lock = threading.Lock()
    local = threading.local()
    _install_slow_figure(monkeypatch, log, log_lock, local)

    def render(label: str) -> None:
        local.label = label
        render_route_state.render_route_attempt(_BOARD, dpi=20, min_width_px=64)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(render, "a"), pool.submit(render, "b")]
        for future in futures:
            future.result()

    _assert_disjoint(log)


def test_board_render_and_route_attempt_are_serialized(monkeypatch):
    log: list[tuple[str, float, float]] = []
    log_lock = threading.Lock()
    local = threading.local()
    _install_slow_figure(monkeypatch, log, log_lock, local)

    def board_render() -> None:
        local.label = "board"
        render_board_tools.render_board(_BOARD, dpi=20, min_width_px=64)

    def route_render() -> None:
        local.label = "route"
        render_route_state.render_route_attempt(_BOARD, dpi=20, min_width_px=64)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(board_render), pool.submit(route_render)]
        for future in futures:
            future.result()

    _assert_disjoint(log)
