"""Tests for schematic checkpoint save/list/restore (shared checkpoint system)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import time

import pytest

from kcaa.tools.schematic_checkpoint_tools import register_schematic_checkpoint_tools
from kcaa.utils import checkpoint_manager

TOOLS_FIXTURE = Path(__file__).parent / "fixtures" / "tools_test.kicad_sch"


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _tools() -> dict:
    mock = _MockMCP()
    register_schematic_checkpoint_tools(mock)
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


def _snapshot(path: Path) -> tuple[bytes, int]:
    return path.read_bytes(), path.stat().st_mtime_ns


@pytest.fixture
def schematic_path(tmp_path: Path) -> Path:
    path = tmp_path / "design.kicad_sch"
    shutil.copy(TOOLS_FIXTURE, path)
    return path


def _backup(path: Path) -> Path:
    return Path(str(path) + ".bak")


def _record_path(saved: dict) -> Path:
    return Path(saved["checkpoint_path"])


# ---------------------------------------------------------------------------
# Storage roots and same record format
# ---------------------------------------------------------------------------


def test_default_roots_are_siblings_and_env_overrides_are_separate(tmp_path, monkeypatch):
    data_home = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    monkeypatch.delenv("KCAA_PCB_CHECKPOINT_DIR", raising=False)
    monkeypatch.delenv("KCAA_SCHEMATIC_CHECKPOINT_DIR", raising=False)
    if os.name == "nt" or os.sys.platform == "darwin":
        # The sibling subdirectory names are platform independent.
        assert checkpoint_manager.resolve_storage_root(kind="schematic").endswith(
            os.path.join("kcaa", "schematic_checkpoints")
        )
        assert checkpoint_manager.resolve_storage_root(kind="pcb").endswith(
            os.path.join("kcaa", "pcb_checkpoints")
        )
    else:
        assert checkpoint_manager.resolve_storage_root(kind="schematic") == str(
            data_home / "kcaa" / "schematic_checkpoints"
        )
        assert checkpoint_manager.resolve_storage_root(kind="pcb") == str(
            data_home / "kcaa" / "pcb_checkpoints"
        )

    pcb_env = tmp_path / "pcb-env"
    sch_env = tmp_path / "sch-env"
    monkeypatch.setenv("KCAA_SCHEMATIC_CHECKPOINT_DIR", str(sch_env))
    assert checkpoint_manager.resolve_storage_root(kind="schematic") == str(sch_env)
    assert not checkpoint_manager.resolve_storage_root(kind="pcb").startswith(str(sch_env))
    monkeypatch.setenv("KCAA_PCB_CHECKPOINT_DIR", str(pcb_env))
    assert checkpoint_manager.resolve_storage_root(kind="pcb") == str(pcb_env)
    assert checkpoint_manager.resolve_storage_root(kind="schematic") == str(sch_env)


def test_record_format_matches_existing_pcb_records(tmp_path, schematic_path):
    storage = tmp_path / "store"
    tools = _tools()
    saved_sch = _run(
        tools["save_schematic_checkpoint"](
            schematic_path=str(schematic_path), storage_dir=str(storage)
        )
    )
    assert saved_sch["success"] is True
    pcb_path = tmp_path / "board.kicad_pcb"
    pcb_path.write_text("(kicad_pcb (version 20241229))\n", encoding="utf-8")
    pcb_meta = checkpoint_manager.save_checkpoint(str(pcb_path), storage_dir=str(storage))
    sch_record = json.loads(_record_path(saved_sch).read_text(encoding="utf-8"))
    pcb_record = json.loads(Path(pcb_meta["checkpoint_path"]).read_text(encoding="utf-8"))
    assert set(sch_record) == set(pcb_record)
    assert sch_record["format_version"] == 1
    assert sch_record["content_b64"] == base64.b64encode(schematic_path.read_bytes()).decode(
        "ascii"
    )
    assert sch_record["sha256"] == hashlib.sha256(schematic_path.read_bytes()).hexdigest()
    assert sch_record["size_bytes"] == schematic_path.stat().st_size


# ---------------------------------------------------------------------------
# Save / list / restore behavior
# ---------------------------------------------------------------------------


def test_save_list_read_only_and_env_override(tmp_path, schematic_path, monkeypatch):
    storage = tmp_path / "store"
    monkeypatch.setenv("KCAA_SCHEMATIC_CHECKPOINT_DIR", str(storage))
    before = _snapshot(schematic_path)
    tools = _tools()
    saved = _run(
        tools["save_schematic_checkpoint"](
            schematic_path=str(schematic_path),
            label="round-1",
            note="plan p; review clean",
            iteration=2,
        )
    )
    assert saved["success"] is True
    assert saved["checkpoint_id"]
    assert saved["schematic_path"] == str(schematic_path.resolve())
    assert saved["sha256"] == hashlib.sha256(before[0]).hexdigest()
    assert saved["size_bytes"] == len(before[0])
    assert saved["label"] == "round-1"
    assert saved["note"] == "plan p; review clean"
    assert saved["iteration"] == 2
    assert saved["keep"] == 20
    assert saved["retained_count"] == 1
    assert _record_path(saved).is_file()
    assert storage in _record_path(saved).parents
    assert _snapshot(schematic_path) == before
    assert not _backup(schematic_path).exists()

    listed = _run(tools["list_schematic_checkpoints"](schematic_path=str(schematic_path)))
    assert listed["success"] is True
    assert listed["count"] == 1
    entry = listed["checkpoints"][0]
    assert entry["checkpoint_id"] == saved["checkpoint_id"]
    assert entry["sha256"] == saved["sha256"]
    assert entry["label"] == "round-1"
    assert entry["note"] == "plan p; review clean"
    assert entry["iteration"] == 2
    assert entry["created_at"] == saved["created_at"]
    assert _snapshot(schematic_path) == before
    assert not _backup(schematic_path).exists()


def test_restore_is_byte_exact_with_pre_restore_backup(tmp_path, schematic_path):
    storage = tmp_path / "store"
    original = schematic_path.read_bytes()
    tools = _tools()
    saved = _run(
        tools["save_schematic_checkpoint"](
            schematic_path=str(schematic_path), label="good", storage_dir=str(storage)
        )
    )
    assert saved["success"] is True

    modified = original + b"; external edit\n"
    schematic_path.write_bytes(modified)
    restored = _run(
        tools["restore_schematic_checkpoint"](
            schematic_path=str(schematic_path),
            checkpoint_id=saved["checkpoint_id"],
            storage_dir=str(storage),
        )
    )
    assert restored["success"] is True
    assert restored["written"] is True
    assert restored["checkpoint_id"] == saved["checkpoint_id"]
    assert restored["schematic_path"] == str(schematic_path.resolve())
    assert restored["sha256"] == saved["sha256"]
    assert restored["label"] == "good"
    assert restored["backup_path"] == str(_backup(schematic_path))
    assert schematic_path.read_bytes() == original
    assert _backup(schematic_path).read_bytes() == modified
    assert not list(tmp_path.glob("*.tmp"))


def test_retention_keeps_newest_checkpoints(tmp_path, schematic_path):
    storage = tmp_path / "store"
    tools = _tools()
    ids = []
    for index in range(4):
        result = _run(
            tools["save_schematic_checkpoint"](
                schematic_path=str(schematic_path),
                label=f"round-{index}",
                keep=2,
                storage_dir=str(storage),
            )
        )
        assert result["success"] is True
        ids.append(result["checkpoint_id"])
        time.sleep(0.001)
    listed = _run(
        tools["list_schematic_checkpoints"](
            schematic_path=str(schematic_path), storage_dir=str(storage)
        )
    )
    assert listed["count"] == 2
    assert [entry["checkpoint_id"] for entry in listed["checkpoints"]] == [ids[3], ids[2]]


# ---------------------------------------------------------------------------
# Validation failures write nothing and leave no .bak
# ---------------------------------------------------------------------------


def test_restore_unknown_id_writes_nothing(tmp_path, schematic_path):
    storage = tmp_path / "store"
    tools = _tools()
    _run(
        tools["save_schematic_checkpoint"](
            schematic_path=str(schematic_path), storage_dir=str(storage)
        )
    )
    before = _snapshot(schematic_path)
    result = _run(
        tools["restore_schematic_checkpoint"](
            schematic_path=str(schematic_path),
            checkpoint_id="missing-checkpoint",
            storage_dir=str(storage),
        )
    )
    assert result["success"] is False
    assert result["reason"] == "checkpoint_not_found"
    assert result["written"] is False
    assert result["backup_path"] is None
    assert _snapshot(schematic_path) == before
    assert not _backup(schematic_path).exists()


def test_restore_rejects_unsafe_id_writes_nothing(tmp_path, schematic_path):
    storage = tmp_path / "store"
    tools = _tools()
    saved = _run(
        tools["save_schematic_checkpoint"](
            schematic_path=str(schematic_path), storage_dir=str(storage)
        )
    )
    before = _snapshot(schematic_path)
    result = _run(
        tools["restore_schematic_checkpoint"](
            schematic_path=str(schematic_path),
            checkpoint_id="../escape",
            storage_dir=str(storage),
        )
    )
    assert result["success"] is False
    assert result["reason"] == "invalid_checkpoint_id"
    assert result["written"] is False
    assert _snapshot(schematic_path) == before
    assert not _backup(schematic_path).exists()
    assert saved["success"] is True


def test_restore_record_id_and_binding_mismatch_write_nothing(tmp_path, schematic_path):
    storage = tmp_path / "store"
    tools = _tools()
    saved = _run(
        tools["save_schematic_checkpoint"](
            schematic_path=str(schematic_path), storage_dir=str(storage)
        )
    )
    record_path = _record_path(saved)
    original_record = json.loads(record_path.read_text(encoding="utf-8"))
    before = _snapshot(schematic_path)

    record = dict(original_record)
    record["checkpoint_id"] = "different-checkpoint-id"
    record_path.write_text(json.dumps(record), encoding="utf-8")
    mismatch = _run(
        tools["restore_schematic_checkpoint"](
            schematic_path=str(schematic_path),
            checkpoint_id=saved["checkpoint_id"],
            storage_dir=str(storage),
        )
    )
    assert mismatch["success"] is False
    assert mismatch["reason"] == "checkpoint_id_mismatch"
    assert mismatch["written"] is False
    assert _snapshot(schematic_path) == before
    assert not _backup(schematic_path).exists()

    record = dict(original_record)
    record["board_key"] = "0" * 64
    record_path.write_text(json.dumps(record), encoding="utf-8")
    wrong_file = _run(
        tools["restore_schematic_checkpoint"](
            schematic_path=str(schematic_path),
            checkpoint_id=saved["checkpoint_id"],
            storage_dir=str(storage),
        )
    )
    assert wrong_file["success"] is False
    assert wrong_file["reason"] == "checkpoint_board_mismatch"
    assert wrong_file["written"] is False
    assert _snapshot(schematic_path) == before
    assert not _backup(schematic_path).exists()


def test_restore_corrupted_archive_writes_nothing(tmp_path, schematic_path):
    storage = tmp_path / "store"
    tools = _tools()
    saved = _run(
        tools["save_schematic_checkpoint"](
            schematic_path=str(schematic_path), storage_dir=str(storage)
        )
    )
    _record_path(saved).write_text("{not valid json", encoding="utf-8")
    before = _snapshot(schematic_path)
    result = _run(
        tools["restore_schematic_checkpoint"](
            schematic_path=str(schematic_path),
            checkpoint_id=saved["checkpoint_id"],
            storage_dir=str(storage),
        )
    )
    assert result["success"] is False
    assert result["reason"] == "corrupted_checkpoint"
    assert result["written"] is False
    assert _snapshot(schematic_path) == before
    assert not _backup(schematic_path).exists()


def test_restore_same_length_hash_mismatch_writes_nothing(tmp_path, schematic_path):
    storage = tmp_path / "store"
    tools = _tools()
    saved = _run(
        tools["save_schematic_checkpoint"](
            schematic_path=str(schematic_path), storage_dir=str(storage)
        )
    )
    record_path = _record_path(saved)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    payload = base64.b64decode(record["content_b64"])
    tampered = bytes([payload[0] ^ 0x01]) + payload[1:]
    assert len(tampered) == len(payload) and tampered != payload
    record["content_b64"] = base64.b64encode(tampered).decode("ascii")
    record_path.write_text(json.dumps(record), encoding="utf-8")
    before = _snapshot(schematic_path)

    result = _run(
        tools["restore_schematic_checkpoint"](
            schematic_path=str(schematic_path),
            checkpoint_id=saved["checkpoint_id"],
            storage_dir=str(storage),
        )
    )
    assert result["success"] is False
    assert result["reason"] == "hash_mismatch"
    assert result["written"] is False
    assert _snapshot(schematic_path) == before
    assert not _backup(schematic_path).exists()


def test_save_validation_errors(tmp_path):
    tools = _tools()
    missing = _run(
        tools["save_schematic_checkpoint"](schematic_path=str(tmp_path / "missing.kicad_sch"))
    )
    assert missing["success"] is False
    assert missing["reason"] == "schematic_not_found"
    schematic_path = tmp_path / "design.kicad_sch"
    schematic_path.write_text("(kicad_sch)", encoding="utf-8")
    bad_keep = _run(
        tools["save_schematic_checkpoint"](
            schematic_path=str(schematic_path), keep=0, storage_dir=str(tmp_path / "store")
        )
    )
    assert bad_keep["success"] is False
    assert bad_keep["reason"] == "invalid_argument"
    bad_iteration = _run(
        tools["save_schematic_checkpoint"](
            schematic_path=str(schematic_path),
            iteration=-1,
            storage_dir=str(tmp_path / "store"),
        )
    )
    assert bad_iteration["success"] is False
    assert bad_iteration["reason"] == "invalid_argument"
    assert not _backup(schematic_path).exists()


def test_schematic_checkpoint_tools_policies():
    from kicad_plugin.tool_registry import get_tool_policy

    assert set(_tools()) == {
        "save_schematic_checkpoint",
        "list_schematic_checkpoints",
        "restore_schematic_checkpoint",
    }
    save_policy = get_tool_policy("save_schematic_checkpoint")
    assert save_policy.kind == "versioning"
    assert save_policy.path_arg == "schematic_path"
    assert get_tool_policy("list_schematic_checkpoints").kind == "query"
    restore_policy = get_tool_policy("restore_schematic_checkpoint")
    assert restore_policy.kind == "versioning"
    assert restore_policy.path_arg == "schematic_path"
    assert restore_policy.mark_dirty is True
