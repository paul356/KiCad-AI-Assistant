"""Bounded, byte-exact iteration checkpoints for one ``.kicad_pcb`` board or
one ``.kicad_sch`` schematic.

Checkpoints are a lightweight per-file history, separate from the whole
project version archives in :mod:`kcaa.utils.version_manager`.  Each
checkpoint is one JSON file containing the file's exact bytes (base64) and
metadata (checkpoint id, creation time, label, note, iteration, size and the
SHA-256 digest of the stored bytes).

Storage is bounded and outside the project tree:

* By default the root is ``kcaa/pcb_checkpoints`` for boards and
  ``kcaa/schematic_checkpoints`` for schematics under the platform user-data
  directory (``XDG_DATA_HOME`` on Linux, the Application Support directory on
  macOS, ``LOCALAPPDATA`` on Windows).
* ``KCAA_PCB_CHECKPOINT_DIR`` / ``KCAA_SCHEMATIC_CHECKPOINT_DIR`` override the
  respective root; callers and tests can also pass an explicit
  ``storage_dir``.
* Each file gets a sub-directory named by the SHA-256 of its canonical path,
  and each checkpoint is ``<checkpoint_id>.json`` written atomically.
* Only the newest ``keep`` checkpoints per file are retained (default 20);
  older files are pruned when a new checkpoint is saved.

Both kinds share one record format (``format_version`` 1): the historical
``board_key``/``pcb_name`` binding fields hold the canonical path hash and
basename for either file kind so existing PCB records stay readable.

Restore validates the checkpoint id, file binding, archive JSON and content
SHA-256 before touching the target, keeps the current state in
``<path>.bak`` via the atomic write helper, and writes the restored bytes
atomically.  Nothing here chooses or restores a checkpoint automatically.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import re
import sys
import time
from typing import Any
import uuid

from kcaa.utils.atomic_io import atomic_write_text, atomic_write_with
from kcaa.utils.board_locks import route_lock_for

log = logging.getLogger(__name__)

CHECKPOINT_DIR_ENV = "KCAA_PCB_CHECKPOINT_DIR"
PCB_CHECKPOINT_DIR_ENV = CHECKPOINT_DIR_ENV
SCHEMATIC_CHECKPOINT_DIR_ENV = "KCAA_SCHEMATIC_CHECKPOINT_DIR"
DEFAULT_KEEP_CHECKPOINTS = 20
BOARD_LOCK_TIMEOUT_S = 3.0
_FORMAT_VERSION = 1
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_CHECKPOINT_KINDS = ("pcb", "schematic")
_ENV_BY_KIND = {
    "pcb": PCB_CHECKPOINT_DIR_ENV,
    "schematic": SCHEMATIC_CHECKPOINT_DIR_ENV,
}
_SUBDIR_BY_KIND = {
    "pcb": "pcb_checkpoints",
    "schematic": "schematic_checkpoints",
}
_PATH_ARG_BY_KIND = {"pcb": "pcb_path", "schematic": "schematic_path"}
_NOT_FOUND_REASON_BY_KIND = {
    "pcb": "pcb_not_found",
    "schematic": "schematic_not_found",
}
_FILE_LABEL_BY_KIND = {"pcb": "PCB", "schematic": "Schematic"}


class CheckpointError(RuntimeError):
    """Structured checkpoint failure carrying a stable ``reason``."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _validate_kind(kind: str) -> str:
    if kind not in _CHECKPOINT_KINDS:
        raise CheckpointError(
            f"checkpoint kind must be one of {list(_CHECKPOINT_KINDS)} (got {kind!r})",
            "invalid_argument",
        )
    return kind


def _default_storage_root(kind: str = "pcb") -> str:
    """Return the platform user-data root for *kind* checkpoints."""
    kind = _validate_kind(kind)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    elif sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(
            os.path.expanduser("~"), ".local", "share"
        )
    return os.path.join(base, "kcaa", _SUBDIR_BY_KIND[kind])


def resolve_storage_root(storage_dir: str | None = None, *, kind: str = "pcb") -> str:
    """Resolve the checkpoint storage root (explicit, env override, or default)."""
    kind = _validate_kind(kind)
    explicit = storage_dir or os.environ.get(_ENV_BY_KIND[kind])
    if explicit:
        if not isinstance(explicit, str) or not explicit.strip():
            raise CheckpointError("storage_dir must be a non-empty path", "invalid_argument")
        return os.path.abspath(os.path.expanduser(explicit))
    return _default_storage_root(kind)


def board_key(pcb_path: str) -> str:
    """Return the stable storage key for a file (canonical path SHA-256)."""
    canonical = os.path.realpath(os.path.abspath(pcb_path))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def file_key(path: str) -> str:
    """Alias of :func:`board_key` for either checkpoint kind."""
    return board_key(path)


def _board_dir(root: str, pcb_path: str) -> str:
    return os.path.join(root, board_key(pcb_path))


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _file_identity(path: str) -> tuple[int, str] | None:
    digest = hashlib.sha256()
    size = 0
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(256 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
    except OSError:
        return None
    return (size, digest.hexdigest())


def _validate_keep(keep: int | None) -> int:
    if keep is None:
        return DEFAULT_KEEP_CHECKPOINTS
    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
        raise CheckpointError("keep must be a positive integer", "invalid_argument")
    return keep


def _validate_metadata(
    label: str | None, note: str | None, iteration: int | None
) -> tuple[str | None, str | None, int | None]:
    if label is not None and not isinstance(label, str):
        raise CheckpointError("label must be a string or null", "invalid_argument")
    if note is not None and not isinstance(note, str):
        raise CheckpointError("note must be a string or null", "invalid_argument")
    if iteration is not None and (
        isinstance(iteration, bool) or not isinstance(iteration, int) or iteration < 0
    ):
        raise CheckpointError(
            "iteration must be a non-negative integer or null", "invalid_argument"
        )
    return label, note, iteration


def _prune_board_dir(board_dir: str, keep: int, current_name: str) -> int:
    try:
        names = sorted(
            name
            for name in os.listdir(board_dir)
            if name.endswith(".json") and os.path.isfile(os.path.join(board_dir, name))
        )
    except OSError:
        return 0
    limit = max(keep, 1)
    remove_count = max(0, len(names) - limit)
    victims = [name for name in names if name != current_name][:remove_count]
    for name in victims:
        try:
            os.remove(os.path.join(board_dir, name))
        except OSError:
            log.debug("Could not prune old checkpoint %s", name)
    return len(names) - len(victims)


def _validate_path_argument(path: str, kind: str) -> str:
    kind = _validate_kind(kind)
    field = _PATH_ARG_BY_KIND[kind]
    if not isinstance(path, str) or not path:
        raise CheckpointError(f"{field} must be a non-empty path string", "invalid_argument")
    return path


def _save_checkpoint(
    path_arg: str,
    *,
    kind: str,
    label: str | None = None,
    note: str | None = None,
    iteration: int | None = None,
    keep: int | None = None,
    storage_dir: str | None = None,
) -> dict[str, Any]:
    kind = _validate_kind(kind)
    _validate_path_argument(path_arg, kind)
    file_path = os.path.abspath(path_arg)
    label_word = _FILE_LABEL_BY_KIND[kind]
    if not os.path.isfile(file_path):
        raise CheckpointError(
            f"{label_word} not found: {path_arg}", _NOT_FOUND_REASON_BY_KIND[kind]
        )
    label, note, iteration = _validate_metadata(label, note, iteration)
    keep_value = _validate_keep(keep)

    try:
        with open(file_path, "rb") as fh:
            payload = fh.read()
    except OSError as exc:
        raise CheckpointError(f"Cannot read {label_word}: {exc}", "read_failed") from exc

    digest = _sha256_bytes(payload)
    root = resolve_storage_root(storage_dir, kind=kind)
    bdir = _board_dir(root, file_path)
    try:
        os.makedirs(bdir, exist_ok=True)
    except OSError as exc:
        raise CheckpointError(
            f"Cannot create checkpoint directory: {exc}", "storage_error"
        ) from exc

    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%S%fZ")
    checkpoint_id = f"{stamp}-{time.time_ns():020d}-{uuid.uuid4().hex[:8]}"
    while os.path.exists(os.path.join(bdir, f"{checkpoint_id}.json")):
        checkpoint_id = f"{stamp}-{time.time_ns():020d}-{uuid.uuid4().hex[:8]}"
    created_at = now.isoformat(timespec="microseconds").replace("+00:00", "Z")
    record = {
        "format_version": _FORMAT_VERSION,
        "checkpoint_id": checkpoint_id,
        "board_key": board_key(file_path),
        "pcb_name": os.path.basename(file_path),
        "created_at": created_at,
        "label": label,
        "note": note,
        "iteration": iteration,
        "sha256": digest,
        "size_bytes": len(payload),
        "content_b64": base64.b64encode(payload).decode("ascii"),
    }
    checkpoint_path = os.path.join(bdir, f"{checkpoint_id}.json")
    try:
        atomic_write_text(checkpoint_path, json.dumps(record, sort_keys=True))
    except OSError as exc:
        raise CheckpointError(f"Cannot write checkpoint: {exc}", "write_failed") from exc

    retained = _prune_board_dir(bdir, keep_value, os.path.basename(checkpoint_path))
    field = _PATH_ARG_BY_KIND[kind]
    return {
        "checkpoint_id": checkpoint_id,
        "sha256": digest,
        "size_bytes": len(payload),
        "created_at": created_at,
        field: file_path,
        "label": label,
        "note": note,
        "iteration": iteration,
        "storage_dir": root,
        "checkpoint_path": checkpoint_path,
        "retained_count": retained,
        "keep": keep_value,
    }


def save_checkpoint(
    pcb_path: str,
    *,
    label: str | None = None,
    note: str | None = None,
    iteration: int | None = None,
    keep: int | None = None,
    storage_dir: str | None = None,
) -> dict[str, Any]:
    """Save the current board bytes as a checkpoint and return its metadata."""
    return _save_checkpoint(
        pcb_path,
        kind="pcb",
        label=label,
        note=note,
        iteration=iteration,
        keep=keep,
        storage_dir=storage_dir,
    )


def save_schematic_checkpoint(
    schematic_path: str,
    *,
    label: str | None = None,
    note: str | None = None,
    iteration: int | None = None,
    keep: int | None = None,
    storage_dir: str | None = None,
) -> dict[str, Any]:
    """Save the current schematic bytes as a checkpoint and return its metadata."""
    return _save_checkpoint(
        schematic_path,
        kind="schematic",
        label=label,
        note=note,
        iteration=iteration,
        keep=keep,
        storage_dir=storage_dir,
    )


def _metadata_from_record(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "checkpoint_id": record.get("checkpoint_id"),
        "created_at": record.get("created_at"),
        "label": record.get("label"),
        "note": record.get("note"),
        "iteration": record.get("iteration"),
        "sha256": record.get("sha256"),
        "size_bytes": record.get("size_bytes"),
    }


def _list_checkpoints(
    path_arg: str, *, kind: str, storage_dir: str | None = None
) -> list[dict[str, Any]]:
    kind = _validate_kind(kind)
    _validate_path_argument(path_arg, kind)
    file_path = os.path.abspath(path_arg)
    root = resolve_storage_root(storage_dir, kind=kind)
    bdir = _board_dir(root, file_path)
    if not os.path.isdir(bdir):
        return []
    entries: list[dict[str, Any]] = []
    try:
        names = sorted(name for name in os.listdir(bdir) if name.endswith(".json"))
    except OSError as exc:
        raise CheckpointError(f"Cannot list checkpoints: {exc}", "read_failed") from exc
    for name in names:
        path = os.path.join(bdir, name)
        try:
            with open(path, encoding="utf-8") as fh:
                record = json.load(fh)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        if not isinstance(record.get("checkpoint_id"), str):
            continue
        entries.append(_metadata_from_record(record))
    entries.sort(key=lambda item: (item.get("created_at") or "", item.get("checkpoint_id") or ""))
    entries.reverse()
    return entries


def list_checkpoints(pcb_path: str, *, storage_dir: str | None = None) -> list[dict[str, Any]]:
    """Return checkpoint metadata for *pcb_path*, newest first."""
    return _list_checkpoints(pcb_path, kind="pcb", storage_dir=storage_dir)


def list_schematic_checkpoints(
    schematic_path: str, *, storage_dir: str | None = None
) -> list[dict[str, Any]]:
    """Return checkpoint metadata for *schematic_path*, newest first."""
    return _list_checkpoints(schematic_path, kind="schematic", storage_dir=storage_dir)


def _restore_checkpoint(
    path_arg: str,
    checkpoint_id: str,
    *,
    kind: str,
    storage_dir: str | None = None,
) -> dict[str, Any]:
    kind = _validate_kind(kind)
    _validate_path_argument(path_arg, kind)
    file_path = os.path.abspath(path_arg)
    label_word = _FILE_LABEL_BY_KIND[kind]
    if not os.path.isfile(file_path):
        raise CheckpointError(
            f"{label_word} not found: {path_arg}", _NOT_FOUND_REASON_BY_KIND[kind]
        )
    if (
        not isinstance(checkpoint_id, str)
        or not checkpoint_id
        or os.path.basename(checkpoint_id) != checkpoint_id
        or not _ID_RE.fullmatch(checkpoint_id)
    ):
        raise CheckpointError(f"Invalid checkpoint id: {checkpoint_id!r}", "invalid_checkpoint_id")

    initial_identity = _file_identity(file_path)
    if initial_identity is None:
        raise CheckpointError(f"Cannot read {label_word}: {file_path}", "read_failed")

    root = resolve_storage_root(storage_dir, kind=kind)
    bdir = _board_dir(root, file_path)
    checkpoint_path = os.path.join(bdir, f"{checkpoint_id}.json")
    if not os.path.isfile(checkpoint_path):
        raise CheckpointError(
            f"Unknown checkpoint {checkpoint_id!r} for this file", "checkpoint_not_found"
        )
    try:
        with open(checkpoint_path, encoding="utf-8") as fh:
            record = json.load(fh)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CheckpointError(
            f"Checkpoint {checkpoint_id!r} is corrupted: {exc}", "corrupted_checkpoint"
        ) from exc
    if not isinstance(record, dict):
        raise CheckpointError(
            f"Checkpoint {checkpoint_id!r} is corrupted: invalid record", "corrupted_checkpoint"
        )
    if record.get("checkpoint_id") != checkpoint_id:
        raise CheckpointError(
            f"Checkpoint record id mismatch for {checkpoint_id!r}", "checkpoint_id_mismatch"
        )
    current_key = board_key(file_path)
    if record.get("board_key") != current_key:
        raise CheckpointError("Checkpoint belongs to a different file", "checkpoint_board_mismatch")
    encoded = record.get("content_b64")
    expected_hash = record.get("sha256")
    if not isinstance(encoded, str) or not isinstance(expected_hash, str):
        raise CheckpointError(
            f"Checkpoint {checkpoint_id!r} is corrupted: missing content or hash",
            "corrupted_checkpoint",
        )
    try:
        payload = base64.b64decode(encoded.encode("ascii"), validate=True)
    except Exception as exc:  # noqa: BLE001 - any decode failure is corruption
        raise CheckpointError(
            f"Checkpoint {checkpoint_id!r} is corrupted: invalid base64 content",
            "corrupted_checkpoint",
        ) from exc
    actual_hash = _sha256_bytes(payload)
    if actual_hash.lower() != expected_hash.lower():
        raise CheckpointError(
            f"Checkpoint {checkpoint_id!r} content hash mismatch "
            f"(recorded {expected_hash}, actual {actual_hash})",
            "hash_mismatch",
        )
    recorded_size = record.get("size_bytes")
    if isinstance(recorded_size, int) and recorded_size != len(payload):
        raise CheckpointError(
            f"Checkpoint {checkpoint_id!r} size mismatch "
            f"(recorded {recorded_size}, actual {len(payload)})",
            "hash_mismatch",
        )

    lock = route_lock_for(file_path)
    if not lock.acquire(timeout=BOARD_LOCK_TIMEOUT_S):
        raise CheckpointError(
            f"File {file_path!r} is busy; retry after the current operation finishes",
            "board_busy",
        )
    try:
        if _file_identity(file_path) != initial_identity:
            raise CheckpointError(
                "File changed externally during checkpoint restore; nothing written",
                "external_conflict",
            )

        def _write(tmp_path: str) -> None:
            with open(tmp_path, "wb") as fh:
                fh.write(payload)

        try:
            backup_path = atomic_write_with(file_path, _write, create_backup=True)
        except OSError as exc:
            raise CheckpointError(f"Cannot restore checkpoint: {exc}", "write_failed") from exc

        if _file_identity(file_path) != (len(payload), actual_hash):
            raise CheckpointError("Restored file bytes could not be verified", "write_failed")
    finally:
        lock.release()

    restored_at = (
        datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )
    field = _PATH_ARG_BY_KIND[kind]
    return {
        "checkpoint_id": checkpoint_id,
        field: file_path,
        "sha256": actual_hash,
        "size_bytes": len(payload),
        "label": record.get("label"),
        "note": record.get("note"),
        "iteration": record.get("iteration"),
        "restored_at": restored_at,
        "backup_path": backup_path,
    }


def restore_checkpoint(
    pcb_path: str, checkpoint_id: str, *, storage_dir: str | None = None
) -> dict[str, Any]:
    """Restore one checkpoint's exact board bytes, keeping a pre-restore ``.bak``."""
    return _restore_checkpoint(pcb_path, checkpoint_id, kind="pcb", storage_dir=storage_dir)


def restore_schematic_checkpoint(
    schematic_path: str, checkpoint_id: str, *, storage_dir: str | None = None
) -> dict[str, Any]:
    """Restore one checkpoint's exact schematic bytes, keeping a pre-restore ``.bak``."""
    return _restore_checkpoint(
        schematic_path, checkpoint_id, kind="schematic", storage_dir=storage_dir
    )
