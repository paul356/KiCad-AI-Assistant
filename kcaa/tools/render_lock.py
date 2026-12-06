"""Process-wide serialization for matplotlib-backed renders.

pyplot's figure manager and rcParams are global, so concurrent renders
from a worker thread (failure evidence) and the event loop (``render_board``)
would race.  Every entry point that creates/closes a figure takes this one
re-entrant lock for the whole render.
"""

from __future__ import annotations

from collections.abc import Callable
import functools
import threading
from typing import Any, TypeVar

__all__ = ["RENDER_LOCK", "render_locked"]

RENDER_LOCK = threading.RLock()

_F = TypeVar("_F", bound=Callable[..., Any])


def render_locked(fn: _F) -> _F:
    """Run ``fn`` while holding :data:`RENDER_LOCK` for its full duration."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with RENDER_LOCK:
            return fn(*args, **kwargs)

    return wrapper  # type: ignore[return-value]
