"""Schematic-level byte-exact checkpoints (save / list / restore).

Schematic checkpoints share the storage, record format and safety rules of
the PCB checkpoints in :mod:`kcaa.utils.checkpoint_manager` (bounded
user-data storage, path-hash subdirectory, atomic writes, id/hash validation
and pre-restore ``.bak``), with a sibling default root
``kcaa/schematic_checkpoints`` and the ``KCAA_SCHEMATIC_CHECKPOINT_DIR``
override.  Nothing selects or restores a checkpoint automatically.
"""

from __future__ import annotations

import os
from typing import Any

from fastmcp import Context, FastMCP

from kcaa.utils import checkpoint_manager as _ckpt
from kcaa.utils.schematic_hierarchy import find_hierarchy_root


def register_schematic_checkpoint_tools(mcp: FastMCP) -> None:
    """Register schematic checkpoint tools."""

    @mcp.tool()
    async def save_schematic_checkpoint(
        schematic_path: str,
        label: str | None = None,
        note: str | None = None,
        iteration: int | None = None,
        keep: int | None = None,
        storage_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Save a byte-exact checkpoint covering the whole schematic hierarchy.

        The hierarchy is enumerated from the root (or the discovered root
        when a child ``.kicad_sch`` is supplied): every reachable ``.kicad_sch``
        file is stored in one JSON record with its relative path, exact bytes
        and SHA-256.  The record is written atomically under the user-data
        checkpoint root (``KCAA_SCHEMATIC_CHECKPOINT_DIR`` or
        ``kcaa/schematic_checkpoints``; never in the project), keyed by the
        hierarchy root's canonical path hash.  Only the newest 20 checkpoints
        per hierarchy are retained by default; the schematic files themselves
        are never modified and no ``.bak`` is created.

        Args:
            schematic_path: Path to the root or any child .kicad_sch file.
            label: Optional short label (for example the round or plan id).
            note: Optional note (plan id, review summary, decision reason).
            iteration: Optional non-negative round/iteration number.
            keep: Optional retention count for this hierarchy (default 20).
            storage_dir: Optional explicit checkpoint root override.
            ctx: MCP context (unused).

        Returns:
            Dict with ``success``, ``checkpoint_id``, ``sha256`` (root file),
            ``manifest_sha256``, ``file_count``, ``root_file``, ``files``
            (per-sheet metadata), ``size_bytes``, ``created_at``,
            ``schematic_path``, ``root_schematic_path``, ``label``, ``note``,
            ``iteration``, ``storage_dir``, ``retained_count`` and ``keep``.
        """
        del ctx
        try:
            meta = _ckpt.save_schematic_checkpoint(
                schematic_path,
                label=label,
                note=note,
                iteration=iteration,
                keep=keep,
                storage_dir=storage_dir,
            )
        except _ckpt.CheckpointError as exc:
            return {"success": False, "error": str(exc), "reason": exc.reason}
        except (OSError, ValueError) as exc:
            return {"success": False, "error": str(exc), "reason": "error"}
        return {"success": True, **meta}

    @mcp.tool()
    async def list_schematic_checkpoints(
        schematic_path: str,
        storage_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List saved schematic hierarchy checkpoints newest-first.

        Read-only for the schematic: the ``.kicad_sch`` bytes and mtime are
        unchanged and no ``.bak`` is created.  Each entry shows the root file,
        ``file_count``, ``sheet_files`` and per-file hashes.  Storage is the
        same bounded user-data checkpoint root used by
        ``save_schematic_checkpoint`` (overridable with
        ``KCAA_SCHEMATIC_CHECKPOINT_DIR`` or ``storage_dir``).

        Args:
            schematic_path: Path to the .kicad_sch file.
            storage_dir: Optional explicit checkpoint root override.
            ctx: MCP context (unused).

        Returns:
            Dict with ``success``, ``schematic_path``, ``checkpoints`` (list
            of metadata dicts) and ``count``.
        """
        del ctx
        try:
            entries = _ckpt.list_schematic_checkpoints(schematic_path, storage_dir=storage_dir)
        except _ckpt.CheckpointError as exc:
            return {"success": False, "error": str(exc), "reason": exc.reason}
        except (OSError, ValueError) as exc:
            return {"success": False, "error": str(exc), "reason": "error"}
        abs_path = os.path.abspath(schematic_path)
        root_path = find_hierarchy_root(abs_path) if os.path.isfile(abs_path) else abs_path
        return {
            "success": True,
            "schematic_path": abs_path,
            "root_schematic_path": root_path,
            "checkpoints": entries,
            "count": len(entries),
            "file_count": entries[0].get("file_count") if entries else 0,
        }

    @mcp.tool()
    async def restore_schematic_checkpoint(
        schematic_path: str,
        checkpoint_id: str,
        storage_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Restore one schematic hierarchy checkpoint atomically with backups.

        The format version, checkpoint id, hierarchy binding, JSON archive and
        every file's relative path, size and SHA-256 are validated before any
        write.  An unknown id, invalid id, corrupted archive, format mismatch
        or any file hash mismatch returns a structured error and writes
        nothing (no ``.bak``).  A valid restore acquires per-file locks,
        snapshots all files, writes every sheet atomically with a
        ``<file>.bak`` pre-restore backup and rolls back every file if any
        write fails (never half-restores).  Old format_version 1 single-file
        schematic records remain readable/restorable.  Restore is always
        explicit; nothing picks a "best" round automatically.

        Args:
            schematic_path: Path to the .kicad_sch file.
            checkpoint_id: The ``checkpoint_id`` from
                ``list_schematic_checkpoints``.
            storage_dir: Optional explicit checkpoint root override.
            ctx: MCP context (unused).

        Returns:
            Dict with ``success``, ``written``, ``checkpoint_id``,
            ``schematic_path``, ``sha256``, ``size_bytes``, ``restored_at``,
            ``backup_path`` and recorded metadata.
        """
        del ctx
        try:
            result = _ckpt.restore_schematic_checkpoint(
                schematic_path, checkpoint_id, storage_dir=storage_dir
            )
        except _ckpt.CheckpointError as exc:
            return {
                "success": False,
                "error": str(exc),
                "reason": exc.reason,
                "written": False,
                "backup_path": None,
            }
        except (OSError, ValueError) as exc:
            return {
                "success": False,
                "error": str(exc),
                "reason": "error",
                "written": False,
                "backup_path": None,
            }
        return {"success": True, "written": True, **result}
