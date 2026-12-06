"""Per-board serialization primitives for routing.

Two routes on the same ``.kicad_pcb`` must not compute concurrently: the
second route has to see the copper written by the first.  Different
boards may route in parallel.  ``route_lock_for`` hands out one
``threading.Lock`` per canonical board path, created on demand.
"""

from __future__ import annotations

import os
import threading

__all__ = ["route_lock_for"]

# Trade-off: the registry never evicts (one lock per canonical board
# path for the process lifetime) and polling is not FIFO-fair.  Both are
# deliberate — eviction would let two handlers hold different locks for
# the same board, and fairness buys nothing for a per-board route lock.
_registry_lock = threading.Lock()
_locks: dict[str, threading.Lock] = {}


def route_lock_for(pcb_path: str) -> threading.Lock:
    """Return the process-wide lock identifying ``pcb_path``.

    The registry key is the canonical real path, so symlinks / relative
    spellings of the same board share one lock.
    """
    key = os.path.realpath(os.path.abspath(pcb_path))
    with _registry_lock:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock
