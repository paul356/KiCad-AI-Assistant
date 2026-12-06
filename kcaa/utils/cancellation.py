"""Cooperative cancellation for CPU-bound routing work.

Routing runs on a worker thread (``asyncio.to_thread``) so a long route
cannot stall the MCP event loop.  A worker thread cannot be killed from
outside, so a client disconnect / ``CancelledNotification`` sets a
:class:`CancelToken` that the router checks at well-placed checkpoints;
the route then raises :class:`RouteCancelled` and unwinds.

The token carries only a ``threading.Event`` and a checkpoint counter —
no board or path state, so it is safe to share across threads.
"""

from __future__ import annotations

import threading

__all__ = ["CancelToken", "RouteCancelled", "check_cancel"]


class RouteCancelled(Exception):
    """Cooperative cancellation: a routing checkpoint observed the signal.

    Deliberately *not* a :class:`~kcaa.router.router.RouteFailure`
    subclass: a cancelled route is not a routing failure, so it must not
    trigger failure-evidence rendering or a ``failed_path`` payload.
    """

    def __init__(self, where: str = "") -> None:
        self.where = where
        super().__init__(f"routing cancelled at {where}" if where else "routing cancelled")


class CancelToken:
    """Thread-safe cancellation flag with a checkpoint counter."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._checks = 0

    def cancel(self) -> None:
        """Raise the flag; a checkpoint in the worker thread will observe it."""
        self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    def check(self, where: str = "") -> None:
        """Cheap no-op until cancelled, then raise :class:`RouteCancelled`."""
        self._checks += 1
        if self._event.is_set():
            raise RouteCancelled(where)

    @property
    def checks(self) -> int:
        """Number of checkpoints executed so far (tests/diagnostics)."""
        return self._checks


def check_cancel(cancel: CancelToken | None, where: str) -> None:
    """Check ``cancel`` when given; a ``None`` token costs one comparison."""
    if cancel is not None:
        cancel.check(where)
