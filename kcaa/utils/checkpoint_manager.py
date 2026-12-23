"""Bounded, byte-exact iteration checkpoints for boards and schematic hierarchies.

Checkpoints are a lightweight per-file history, separate from the whole
project version archives in :mod:`kcaa.utils.version_manager`.  Each
checkpoint is one JSON file containing exact file bytes (base64) and metadata
(checkpoint id, creation time, label, note, iteration, sizes and SHA-256
digests).  Schematic checkpoints cover the whole sheet hierarchy (root + every
reachable child ``.kicad_sch``) in one record and restore atomically: every
file is validated before anything is touched; a write/validation failure rolls
back so the hierarchy is never half-restored.

Storage is bounded and outside the project tree:

* By default the root is ``kcaa/pcb_checkpoints`` for boards and
  ``kcaa/schematic_checkpoints`` for schematics under the platform user-data
  directory (``XDG_DATA_HOME`` on Linux, the Application Support directory on
  macOS, ``LOCALAPPDATA`` on Windows).
* ``KCAA_PCB_CHECKPOINT_DIR`` / ``KCAA_SCHEMATIC_CHECKPOINT_DIR`` override the
  respective root; callers and tests can also pass an explicit ``storage_dir``.
* Each file/hierarchy gets a sub-directory named by the SHA-256 of its
  canonical binding path, and each checkpoint is ``<checkpoint_id>.json``
  written atomically.
* Only the newest ``keep`` checkpoints per binding are retained (default 20);
  older files are pruned when a new checkpoint is saved.

Record formats share one storage/lock/atomic-write system:

* ``format_version`` 1 is the pinned PCB format and the legacy single-file
  schematic format (``content_b64`` + ``sha256`` + ``size_bytes``); old
  schematic v1 records remain readable and restorable.
* ``format_version`` 2 adds a ``files`` array (one entry per hierarchy file)
  while keeping the root file's legacy top-level fields for compatibility.
  Restore validates the format version, checkpoint id, binding key, every
  file's relative path, base64 payload, size and SHA-256 before writing.
  Nothing here chooses or restores a checkpoint automatically.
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
from kcaa.utils.schematic_hierarchy import (
    enumerate_schematic_hierarchy,
    find_hierarchy_root,
)

log = logging.getLogger(__name__)

CHECKPOINT_DIR_ENV = "KCAA_PCB_CHECKPOINT_DIR"
PCB_CHECKPOINT_DIR_ENV = CHECKPOINT_DIR_ENV
SCHEMATIC_CHECKPOINT_DIR_ENV = "KCAA_SCHEMATIC_CHECKPOINT_DIR"
DEFAULT_KEEP_CHECKPOINTS = 20
BOARD_LOCK_TIMEOUT_S = 3.0
_FORMAT_VERSION = 1  # pinned PCB format
_PCB_FORMAT_VERSION = 1
_SCHEMATIC_FORMAT_VERSION = 2
_SCHEMATIC_SUPPORTED_FORMATS = (1, 2)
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


def _priv_dir(root: str, key: str) -> str:
    return os.path.join(root, key)


def _binding_path(path_arg: str, kind: str) -> str:
    resolved = os.path.abspath(path_arg)
    if kind == "schematic" and os.path.isfile(resolved):
        return find_hierarchy_root(resolved)
    return resolved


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


def _prune_dir(bdir: str, keep: int, current_name: str) -> int:
    try:
        names = sorted(
            name
            for name in os.listdir(bdir)
            if name.endswith(".json") and os.path.isfile(os.path.join(bdir, name))
        )
    except OSError:
        return 0
    limit = max(keep, 1)
    remove_count = max(0, len(names) - limit)
    victims = [name for name in names if name != current_name][:remove_count]
    for name in victims:
        try:
            os.remove(os.path.join(bdir, name))
        except OSError:
            log.debug("Could not prune old checkpoint %s", name)
    return len(names) - len(victims)


def _validate_path_argument(path: str, kind: str) -> str:
    kind = _validate_kind(kind)
    field = _PATH_ARG_BY_KIND[kind]
    if not isinstance(path, str) or not path:
        raise CheckpointError(f"{field} must be a non-empty path string", "invalid_argument")
    return path


def _safe_relative_path(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CheckpointError(
            "Checkpoint file entry is missing relative_path", "corrupted_checkpoint"
        )
    normalized = value.replace("\\", "/")
    if normalized.startswith("/") or os.path.isabs(value) or ":" in normalized.split("/")[0]:
        raise CheckpointError(
            f"Checkpoint contains an absolute path: {value!r}", "corrupted_checkpoint"
        )
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise CheckpointError(
            f"Checkpoint contains an unsafe relative path: {value!r}", "corrupted_checkpoint"
        )
    return "/".join(parts)


def _decode_payload(encoded: Any, expected_hash: Any, recorded_size: Any, label: str) -> bytes:
    if not isinstance(encoded, str) or not isinstance(expected_hash, str):
        raise CheckpointError(
            f"{label} is corrupted: missing content or hash", "corrupted_checkpoint"
        )
    try:
        payload = base64.b64decode(encoded.encode("ascii"), validate=True)
    except Exception as exc:  # noqa: BLE001 - any decode failure is corruption
        raise CheckpointError(
            f"{label} is corrupted: invalid base64 content", "corrupted_checkpoint"
        ) from exc
    actual_hash = _sha256_bytes(payload)
    if actual_hash.lower() != expected_hash.lower():
        raise CheckpointError(
            f"{label} content hash mismatch (recorded {expected_hash}, actual {actual_hash})",
            "hash_mismatch",
        )
    if isinstance(recorded_size, int) and recorded_size != len(payload):
        raise CheckpointError(
            f"{label} size mismatch (recorded {recorded_size}, actual {len(payload)})",
            "hash_mismatch",
        )
    return payload


def _save_pcb_record(
    file_path: str,
    *,
    label: str | None,
    note: str | None,
    iteration: int | None,
    keep_value: int,
    storage_dir: str | None,
    root_path: str | None,
) -> dict[str, Any]:
    try:
        with open(file_path, "rb") as fh:
            payload = fh.read()
    except OSError as exc:
        raise CheckpointError(f"Cannot read PCB: {exc}", "read_failed") from exc
    digest = _sha256_bytes(payload)
    root = resolve_storage_root(storage_dir, kind="pcb")
    bdir = _priv_dir(root, board_key(file_path))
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
        "format_version": _PCB_FORMAT_VERSION,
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
    retained = _prune_dir(bdir, keep_value, os.path.basename(checkpoint_path))
    return {
        "checkpoint_id": checkpoint_id,
        "sha256": digest,
        "size_bytes": len(payload),
        "created_at": created_at,
        "pcb_path": file_path,
        "label": label,
        "note": note,
        "iteration": iteration,
        "storage_dir": root,
        "checkpoint_path": checkpoint_path,
        "retained_count": retained,
        "keep": keep_value,
    }


def _collect_schematic_files(
    path_arg: str,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    try:
        hierarchy = enumerate_schematic_hierarchy(path_arg)
    except FileNotFoundError as exc:
        raise CheckpointError(str(exc), "schematic_not_found") from exc
    except Exception as exc:  # noqa: BLE001
        raise CheckpointError(
            f"Failed to enumerate schematic hierarchy: {exc}", "invalid_argument"
        ) from exc
    files_by_rel: dict[str, dict[str, Any]] = {}
    sheet_instances: list[dict[str, Any]] = []
    root_dir = os.path.realpath(hierarchy.root_dir)
    for entry in hierarchy.sheets:
        if not entry.readable:
            raise CheckpointError(
                f"Cannot read schematic sheet {entry.sheet_path}: {entry.error}",
                "schematic_not_found",
            )
        rel = _safe_relative_path(entry.sheet_file)
        target = os.path.realpath(os.path.join(root_dir, rel))
        if os.path.commonpath([root_dir, target]) != root_dir:
            raise CheckpointError(
                f"Schematic sheet lies outside the hierarchy root: {rel!r}",
                "hierarchy_outside_root",
            )
        instance = entry.public_dict()
        sheet_instances.append(instance)
        if rel in files_by_rel:
            # Reused child referenced by multiple sheet-symbol instances: one
            # byte payload, with every sheet_path instance recorded.
            files_by_rel[rel]["sheet_paths"].append(entry.sheet_path)
            continue
        try:
            with open(target, "rb") as fh:
                payload = fh.read()
        except OSError as exc:
            raise CheckpointError(
                f"Cannot read schematic sheet {rel}: {exc}", "schematic_not_found"
            ) from exc
        files_by_rel[rel] = {
            "sheet_path": entry.sheet_path,
            "sheet_paths": [entry.sheet_path],
            "sheet_file": rel,
            "relative_path": rel,
            "sha256": _sha256_bytes(payload),
            "size_bytes": len(payload),
            "payload": payload,
            "abs_path": target,
            "is_root": entry.is_root,
        }
    files = sorted(files_by_rel.values(), key=lambda item: item["relative_path"])
    return hierarchy.root_path, files, sheet_instances


def _save_schematic_record(
    path_arg: str,
    *,
    label: str | None,
    note: str | None,
    iteration: int | None,
    keep_value: int,
    storage_dir: str | None,
) -> dict[str, Any]:
    root_path, file_records, sheet_instances = _collect_schematic_files(path_arg)
    root_record = next((r for r in file_records if r["is_root"]), file_records[0])
    root_sha = root_record["sha256"]
    manifest_parts = [
        f"{r['relative_path']}:{r['sha256']}"
        for r in sorted(file_records, key=lambda x: x["relative_path"])
    ]
    manifest_sha = _sha256_bytes("\n".join(manifest_parts).encode("utf-8"))
    root = resolve_storage_root(storage_dir, kind="schematic")
    bdir = _priv_dir(root, board_key(root_path))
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
        "format_version": _SCHEMATIC_FORMAT_VERSION,
        "checkpoint_id": checkpoint_id,
        "board_key": board_key(root_path),
        "pcb_name": os.path.basename(root_path),
        "root_file": root_record["relative_path"],
        "file_count": len(file_records),
        "manifest_sha256": manifest_sha,
        "created_at": created_at,
        "label": label,
        "note": note,
        "iteration": iteration,
        "sha256": root_sha,
        "size_bytes": root_record["size_bytes"],
        "content_b64": base64.b64encode(root_record["payload"]).decode("ascii"),
        "files": [
            {
                "sheet_path": r["sheet_path"],
                "sheet_paths": r.get("sheet_paths") or [r["sheet_path"]],
                "sheet_file": r["sheet_file"],
                "relative_path": r["relative_path"],
                "sha256": r["sha256"],
                "size_bytes": r["size_bytes"],
                "content_b64": base64.b64encode(r["payload"]).decode("ascii"),
            }
            for r in file_records
        ],
        "sheets": sheet_instances,
    }
    checkpoint_path = os.path.join(bdir, f"{checkpoint_id}.json")
    try:
        atomic_write_text(checkpoint_path, json.dumps(record, sort_keys=True))
    except OSError as exc:
        raise CheckpointError(f"Cannot write checkpoint: {exc}", "write_failed") from exc
    retained = _prune_dir(bdir, keep_value, os.path.basename(checkpoint_path))
    return {
        "checkpoint_id": checkpoint_id,
        "sha256": root_sha,
        "size_bytes": root_record["size_bytes"],
        "manifest_sha256": manifest_sha,
        "file_count": len(file_records),
        "root_file": root_record["relative_path"],
        "files": [
            {
                "sheet_path": r["sheet_path"],
                "sheet_paths": r.get("sheet_paths") or [r["sheet_path"]],
                "sheet_file": r["sheet_file"],
                "relative_path": r["relative_path"],
                "sha256": r["sha256"],
                "size_bytes": r["size_bytes"],
            }
            for r in file_records
        ],
        "sheets": sheet_instances,
        "created_at": created_at,
        "schematic_path": os.path.abspath(path_arg),
        "root_schematic_path": root_path,
        "label": label,
        "note": note,
        "iteration": iteration,
        "storage_dir": root,
        "checkpoint_path": checkpoint_path,
        "retained_count": retained,
        "keep": keep_value,
    }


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
    label_word = _FILE_LABEL_BY_KIND[kind]
    if not os.path.isfile(path_arg):
        raise CheckpointError(
            f"{label_word} not found: {path_arg}", _NOT_FOUND_REASON_BY_KIND[kind]
        )
    label, note, iteration = _validate_metadata(label, note, iteration)
    keep_value = _validate_keep(keep)
    if kind == "pcb":
        return _save_pcb_record(
            os.path.abspath(path_arg),
            label=label,
            note=note,
            iteration=iteration,
            keep_value=keep_value,
            storage_dir=storage_dir,
            root_path=None,
        )
    return _save_schematic_record(
        path_arg,
        label=label,
        note=note,
        iteration=iteration,
        keep_value=keep_value,
        storage_dir=storage_dir,
    )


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
    """Save all hierarchy schematic bytes as one checkpoint."""
    return _save_checkpoint(
        schematic_path,
        kind="schematic",
        label=label,
        note=note,
        iteration=iteration,
        keep=keep,
        storage_dir=storage_dir,
    )


def _metadata_from_record(record: dict[str, Any], kind: str) -> dict[str, Any]:
    metadata = {
        "checkpoint_id": record.get("checkpoint_id"),
        "created_at": record.get("created_at"),
        "label": record.get("label"),
        "note": record.get("note"),
        "iteration": record.get("iteration"),
        "sha256": record.get("sha256"),
        "size_bytes": record.get("size_bytes"),
        "format_version": record.get("format_version"),
    }
    if kind == "schematic":
        files = record.get("files")
        if isinstance(files, list):
            clean_files = [
                {
                    "sheet_path": f.get("sheet_path"),
                    "sheet_paths": f.get("sheet_paths") or [f.get("sheet_path")],
                    "sheet_file": f.get("sheet_file"),
                    "relative_path": f.get("relative_path"),
                    "sha256": f.get("sha256"),
                    "size_bytes": f.get("size_bytes"),
                }
                for f in files
                if isinstance(f, dict)
            ]
            metadata["files"] = clean_files
            metadata["file_count"] = len(clean_files)
            metadata["sheet_files"] = [f.get("relative_path") for f in clean_files]
        else:
            metadata["file_count"] = 1
            metadata["sheet_files"] = [record.get("pcb_name")]
        metadata["root_file"] = record.get("root_file") or record.get("pcb_name")
        metadata["manifest_sha256"] = record.get("manifest_sha256")
        metadata["sheets"] = record.get("sheets") or []
    return metadata


def _list_checkpoints(
    path_arg: str, *, kind: str, storage_dir: str | None = None
) -> list[dict[str, Any]]:
    kind = _validate_kind(kind)
    _validate_path_argument(path_arg, kind)
    binding = _binding_path(path_arg, kind)
    root = resolve_storage_root(storage_dir, kind=kind)
    keys = [board_key(binding)]
    original_abs = os.path.abspath(path_arg)
    if kind == "schematic" and board_key(original_abs) not in keys:
        # Legacy single-file records written before hierarchy support used the
        # supplied child path as their key; keep them discoverable.
        keys.append(board_key(original_abs))
    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for key in keys:
        bdir = _priv_dir(root, key)
        if not os.path.isdir(bdir):
            continue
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
            checkpoint_id = record.get("checkpoint_id")
            if not isinstance(checkpoint_id, str) or checkpoint_id in seen_ids:
                continue
            seen_ids.add(checkpoint_id)
            entries.append(_metadata_from_record(record, kind))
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


def _parse_record_targets(
    record: dict[str, Any],
    checkpoint_id: str,
    binding_path: str,
    kind: str,
) -> tuple[list[tuple[str, bytes, str]], str]:
    """Validate *record* and return ``(targets, root_sha)`` before any write."""
    label = f"Checkpoint {checkpoint_id!r}"
    version = record.get("format_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise CheckpointError(
            f"{label} has an invalid format_version: {version!r}", "format_mismatch"
        )
    supported = (_PCB_FORMAT_VERSION,) if kind == "pcb" else _SCHEMATIC_SUPPORTED_FORMATS
    if version not in supported:
        raise CheckpointError(
            f"{label} has unsupported format_version {version} (expected one of {supported})",
            "format_mismatch",
        )
    current_key = board_key(binding_path)
    if record.get("board_key") != current_key:
        raise CheckpointError(label + " belongs to a different file", "checkpoint_board_mismatch")

    if kind == "pcb" or version == 1:
        payload = _decode_payload(
            record.get("content_b64"), record.get("sha256"), record.get("size_bytes"), label
        )
        sha = _sha256_bytes(payload)
        return [(binding_path, payload, sha)], sha

    # Schematic format_version 2: validate legacy top-level + every file entry.
    files = record.get("files")
    if not isinstance(files, list) or not files:
        raise CheckpointError(
            f"{label} is corrupted: format_version 2 requires a non-empty files list",
            "corrupted_checkpoint",
        )
    declared_count = record.get("file_count")
    if isinstance(declared_count, int) and declared_count != len(files):
        raise CheckpointError(
            f"{label} file_count mismatch (recorded {declared_count}, actual {len(files)})",
            "corrupted_checkpoint",
        )
    root_dir = os.path.realpath(os.path.dirname(binding_path))
    targets: list[tuple[str, bytes, str]] = []
    root_entry_payload: bytes | None = None
    root_filename = os.path.basename(binding_path)
    record_root_file = record.get("root_file")
    seen_rel: set[str] = set()
    for index, entry in enumerate(files):
        if not isinstance(entry, dict):
            raise CheckpointError(
                f"{label} is corrupted: files[{index}] is not an object", "corrupted_checkpoint"
            )
        rel = _safe_relative_path(entry.get("relative_path", entry.get("sheet_file")))
        if rel in seen_rel:
            raise CheckpointError(
                f"{label} is corrupted: duplicate relative_path {rel!r}", "corrupted_checkpoint"
            )
        seen_rel.add(rel)
        payload = _decode_payload(
            entry.get("content_b64"),
            entry.get("sha256"),
            entry.get("size_bytes"),
            f"{label} file {rel!r}",
        )
        sha = _sha256_bytes(payload)
        target = os.path.realpath(os.path.join(root_dir, rel.replace("/", os.sep)))
        if os.path.commonpath([root_dir, target]) != root_dir:
            raise CheckpointError(
                f"{label} file path escapes the hierarchy root: {rel!r}", "corrupted_checkpoint"
            )
        targets.append((target, payload, sha))
        if rel == record_root_file or (record_root_file is None and rel == root_filename):
            root_entry_payload = payload
    # Legacy top-level fields mirror the root file and must stay consistent.
    top_payload = _decode_payload(
        record.get("content_b64"), record.get("sha256"), record.get("size_bytes"), label
    )
    top_sha = _sha256_bytes(top_payload)
    if root_entry_payload is None:
        # Single-file record saved before root_file was always present: match by name.
        for target, payload, sha in targets:
            if os.path.basename(target) == root_filename:
                root_entry_payload = payload
                break
    if root_entry_payload is None:
        raise CheckpointError(
            f"{label} is corrupted: root file {root_filename!r} is absent from files",
            "corrupted_checkpoint",
        )
    if (
        top_sha.lower() != str(record.get("sha256", "")).lower()
        or top_payload != root_entry_payload
    ):
        raise CheckpointError(
            f"{label} root content does not match the recorded files entry", "hash_mismatch"
        )
    return targets, top_sha


def _snapshot_file(path: str) -> tuple[bytes, int] | None:
    try:
        data = open(path, "rb").read()
        return data, os.stat(path).st_mtime_ns
    except OSError:
        return None


def _rollback_targets(
    originals: dict[str, tuple[bytes, int] | None],
    backups_before: dict[str, bytes | None],
) -> None:
    for target, original in originals.items():
        backup_path = target + ".bak"
        try:
            before_backup = backups_before.get(backup_path)
            if before_backup is None:
                if os.path.exists(backup_path):
                    os.remove(backup_path)
            else:
                with open(backup_path, "wb") as fh:
                    fh.write(before_backup)
            if original is None:
                if os.path.exists(target):
                    os.remove(target)
            else:

                def _write_original(tmp_path: str, payload: bytes = original[0]) -> None:
                    with open(tmp_path, "wb") as fh:
                        fh.write(payload)

                atomic_write_with(target, _write_original, create_backup=False)
        except OSError:
            log.exception("Rollback failed for %s", target)


def _restore_targets_transactionally(
    targets: list[tuple[str, bytes, str]],
    binding_path: str,
    initial_identities: dict[str, tuple[int, str] | None],
) -> tuple[str | None, list[str]]:
    backup_paths: list[str] = []
    lock_paths = sorted({target for target, _payload, _sha in targets} | {binding_path})
    locks = [route_lock_for(path) for path in lock_paths]
    acquired: list[Any] = []
    try:
        for lock in locks:
            if not lock.acquire(timeout=BOARD_LOCK_TIMEOUT_S):
                raise CheckpointError(
                    f"File {binding_path!r} is busy; retry after the current operation finishes",
                    "board_busy",
                )
            acquired.append(lock)
        for target, _payload, _sha in targets:
            if _file_identity(target) != initial_identities.get(target):
                raise CheckpointError(
                    f"File {target!r} changed externally during checkpoint restore; "
                    "nothing written",
                    "external_conflict",
                )
        originals: dict[str, tuple[bytes, int] | None] = {
            target: _snapshot_file(target) for target, _p, _s in targets
        }
        backups_before: dict[str, bytes | None] = {}
        for target, _payload, _sha in targets:
            backup_path = target + ".bak"
            try:
                backups_before[backup_path] = (
                    open(backup_path, "rb").read() if os.path.isfile(backup_path) else None
                )
            except OSError:
                backups_before[backup_path] = None
        try:
            for target, payload, _sha in targets:

                def _write(tmp_path: str, data: bytes = payload) -> None:
                    with open(tmp_path, "wb") as fh:
                        fh.write(data)

                backup_path = atomic_write_with(target, _write, create_backup=True)
                if backup_path:
                    backup_paths.append(backup_path)
            for target, payload, sha in targets:
                if _file_identity(target) != (len(payload), sha):
                    raise CheckpointError(
                        f"Restored file {target!r} could not be verified", "write_failed"
                    )
        except Exception as exc:  # noqa: BLE001 - rollback every write attempt
            _rollback_targets(originals, backups_before)
            if isinstance(exc, CheckpointError):
                raise
            raise CheckpointError(
                f"Cannot restore checkpoint: {exc}; all files were rolled back", "write_failed"
            ) from exc
    finally:
        for lock in reversed(acquired):
            lock.release()
    root_backup = next(
        (p for p in backup_paths if os.path.realpath(p[:-4]) == os.path.realpath(binding_path)),
        backup_paths[0] if backup_paths else None,
    )
    return root_backup, backup_paths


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

    binding_path = _binding_path(file_path, kind)
    root = resolve_storage_root(storage_dir, kind=kind)
    checkpoint_path = os.path.join(
        _priv_dir(root, board_key(binding_path)), f"{checkpoint_id}.json"
    )
    if not os.path.isfile(checkpoint_path) and kind == "schematic":
        legacy_path = os.path.join(_priv_dir(root, board_key(file_path)), f"{checkpoint_id}.json")
        if os.path.isfile(legacy_path):
            checkpoint_path = legacy_path
            binding_path = file_path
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
    targets, root_sha = _parse_record_targets(record, checkpoint_id, binding_path, kind)

    initial_identities = {target: _file_identity(target) for target, _p, _s in targets}
    # Also require the requested/binding file to be readable before any write.
    if _file_identity(binding_path) is None:
        raise CheckpointError(f"Cannot read {label_word}: {binding_path}", "read_failed")
    root_backup, backup_paths = _restore_targets_transactionally(
        targets, binding_path, initial_identities
    )
    restored_at = (
        datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )
    field = _PATH_ARG_BY_KIND[kind]
    result: dict[str, Any] = {
        "checkpoint_id": checkpoint_id,
        field: binding_path if kind == "schematic" else os.path.abspath(path_arg),
        "sha256": root_sha,
        "size_bytes": next((len(p) for target, p, _s in targets if target == binding_path), 0),
        "label": record.get("label"),
        "note": record.get("note"),
        "iteration": record.get("iteration"),
        "restored_at": restored_at,
        "backup_path": root_backup,
        "backup_paths": backup_paths,
        "file_count": len(targets),
        "files": [
            {
                "sheet_path": entry.get("sheet_path"),
                "sheet_paths": entry.get("sheet_paths") or [entry.get("sheet_path")],
                "sheet_file": entry.get("sheet_file"),
                "relative_path": entry.get("relative_path"),
                "sha256": entry.get("sha256"),
                "size_bytes": entry.get("size_bytes"),
            }
            for entry in (record.get("files") or [])
            if isinstance(entry, dict)
        ],
    }
    if kind == "schematic" and not isinstance(record.get("files"), list):
        result["files"] = [
            {
                "sheet_path": None,
                "sheet_file": os.path.basename(binding_path),
                "relative_path": os.path.basename(binding_path),
                "sha256": root_sha,
                "size_bytes": result["size_bytes"],
            }
        ]
    return result


def restore_checkpoint(
    pcb_path: str, checkpoint_id: str, *, storage_dir: str | None = None
) -> dict[str, Any]:
    """Restore one checkpoint's exact board bytes, keeping a pre-restore ``.bak``."""
    return _restore_checkpoint(pcb_path, checkpoint_id, kind="pcb", storage_dir=storage_dir)


def restore_schematic_checkpoint(
    schematic_path: str, checkpoint_id: str, *, storage_dir: str | None = None
) -> dict[str, Any]:
    """Restore one checkpoint's exact hierarchy schematic bytes with backups."""
    return _restore_checkpoint(
        schematic_path, checkpoint_id, kind="schematic", storage_dir=storage_dir
    )
