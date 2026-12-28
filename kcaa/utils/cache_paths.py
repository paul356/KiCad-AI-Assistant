"""Canonical path helpers shared by the derived library index caches.

The symbol and footprint index databases cache on-disk libraries.  A library
may be reachable through several path aliases (symlinks, AppImage mount
points, relative or ``~``-prefixed paths).  Cache identity must be based on
the canonical filesystem path, not the spelling used to reach it.
"""

from __future__ import annotations

import os


def canonical_path(path: str | os.PathLike[str]) -> str:
    """Return the canonical absolute form of *path*.

    Expands ``~``, makes the path absolute and resolves symlinks and ``..``
    segments via :func:`os.path.realpath`.  A missing tail is preserved, so
    paths whose file/directory does not currently exist still resolve
    deterministically relative to their canonical existing prefix.
    """
    raw = os.fspath(path)
    if not raw:
        return ""
    return os.path.realpath(os.path.abspath(os.path.expanduser(raw)))


def canonical_path_key(path: str | os.PathLike[str]) -> str:
    """Return the identity key for *path*.

    The key is :func:`canonical_path` passed through :func:`os.path.normcase`
    so case-insensitive platforms treat casing aliases as the same library
    while the stored/display path keeps its real canonical spelling.
    """
    canonical = canonical_path(path)
    return os.path.normcase(canonical) if canonical else ""
