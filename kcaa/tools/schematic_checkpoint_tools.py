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
        """Save a byte-exact schematic checkpoint bound to the current sha256.

        One JSON checkpoint is written atomically under the user-data
        checkpoint root (``KCAA_SCHEMATIC_CHECKPOINT_DIR`` or the platform
        user data directory's ``kcaa/schematic_checkpoints``; never inside
        the project or repository), in a per-file subdirectory keyed by a
        hash of the canonical schematic path.  Only the newest 20 checkpoints
        per schematic are retained by default (override with ``keep``); older
        ones are pruned on save.  The schematic file itself is never modified
        and no ``.bak`` is created.  No checkpoint is selected or restored
        automatically.

        Args:
            schematic_path: Path to the .kicad_sch file.
            label: Optional short label (for example the round or plan id).
            note: Optional note (plan id, review summary, decision reason).
            iteration: Optional non-negative round/iteration number.
            keep: Optional retention count for this schematic (default 20).
            storage_dir: Optional explicit checkpoint root override.
            ctx: MCP context (unused).

        Returns:
            Dict with ``success``, ``checkpoint_id``, ``sha256``,
            ``size_bytes``, ``created_at``, ``schematic_path``, ``label``,
            ``note``, ``iteration``, ``storage_dir``, ``retained_count`` and
            ``keep``.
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
        """List saved schematic checkpoints newest-first with id, time, label, note and hash.

        Read-only for the schematic: the ``.kicad_sch`` bytes and mtime are
        unchanged and no ``.bak`` is created.  Storage is the same bounded
        user-data checkpoint root used by ``save_schematic_checkpoint``
        (overridable with ``KCAA_SCHEMATIC_CHECKPOINT_DIR`` or
        ``storage_dir``).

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
        return {
            "success": True,
            "schematic_path": os.path.abspath(schematic_path),
            "checkpoints": entries,
            "count": len(entries),
        }

    @mcp.tool()
    async def restore_schematic_checkpoint(
        schematic_path: str,
        checkpoint_id: str,
        storage_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Restore one saved schematic checkpoint's exact bytes with a pre-restore backup.

        The checkpoint id, file binding, JSON archive and content sha256 are
        validated before writing; an unknown id, invalid id, corrupted
        archive or hash mismatch returns a structured error and writes
        nothing.  A valid restore serializes on the per-file lock, keeps the
        current schematic state in ``<schematic_path>.bak`` (returned as
        ``backup_path``) and replaces the schematic atomically with the saved
        bytes.  Restore is always explicit; nothing picks a "best" round
        automatically.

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
