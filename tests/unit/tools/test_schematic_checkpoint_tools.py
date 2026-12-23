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
    assert pcb_record["format_version"] == 1
    assert sch_record["format_version"] == 2
    assert sch_record["files"] and len(sch_record["files"]) == 1
    assert sch_record["file_count"] == 1
    assert sch_record["root_file"] == "design.kicad_sch"
    assert sch_record["content_b64"] == base64.b64encode(schematic_path.read_bytes()).decode(
        "ascii"
    )
    assert sch_record["sha256"] == hashlib.sha256(schematic_path.read_bytes()).hexdigest()
    assert sch_record["size_bytes"] == schematic_path.stat().st_size
    assert sch_record["files"][0]["sha256"] == sch_record["sha256"]
    assert sch_record["files"][0]["sheet_file"] == "design.kicad_sch"
    # Legacy v1 fields remain readable by old tools while format v2 adds files.
    assert {
        "format_version",
        "checkpoint_id",
        "board_key",
        "pcb_name",
        "created_at",
        "label",
        "note",
        "iteration",
        "sha256",
        "size_bytes",
        "content_b64",
    } <= set(sch_record)


def _make_hierarchy(tmp_path: Path) -> dict:
    """Root + one child schematic with distinct bytes for hierarchy checkpoint tests."""
    from tests.unit.tools.test_schematic_review_tools import (
        _add_sheet_symbol,
        _make_schematic,
    )

    root_dir = tmp_path / "hierarchy"
    root_dir.mkdir()
    child = _make_schematic(
        root_dir,
        name="child.kicad_sch",
        placements=[("R2", 50.8, 50.8, 0)],
    )
    root = _make_schematic(
        root_dir,
        name="root.kicad_sch",
        placements=[("R1", 50.8, 50.8, 0)],
    )
    sheet = _add_sheet_symbol(
        root,
        "Child",
        "child.kicad_sch",
        100.33,
        49.53,
        39.37,
        30.48,
        [("IN", "left", 12.7)],
    )
    return {"root": Path(root), "child": Path(child), "sheet_uuid": sheet["sheet_uuid"]}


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


def test_save_list_restore_whole_hierarchy_from_root_and_child(tmp_path):
    fx = _make_hierarchy(tmp_path)
    root, child = fx["root"], fx["child"]
    original = {p: p.read_bytes() for p in (root, child)}
    storage = tmp_path / "store"
    tools = _tools()
    saved = _run(
        tools["save_schematic_checkpoint"](
            schematic_path=str(root),
            label="whole",
            storage_dir=str(storage),
        )
    )
    assert saved["success"] is True
    assert saved["file_count"] == 2
    assert saved["root_file"] == "root.kicad_sch"
    assert {f["sheet_file"] for f in saved["files"]} == {"root.kicad_sch", "child.kicad_sch"}
    assert saved["root_schematic_path"] == str(root.resolve())
    assert saved["sha256"] == hashlib.sha256(original[root]).hexdigest()
    assert {p: p.read_bytes() for p in (root, child)} == original
    assert not _backup(root).exists() and not _backup(child).exists()

    for query in (root, child):
        listed = _run(
            tools["list_schematic_checkpoints"](schematic_path=str(query), storage_dir=str(storage))
        )
        assert listed["success"] is True
        assert listed["count"] == 1
        entry = listed["checkpoints"][0]
        assert entry["checkpoint_id"] == saved["checkpoint_id"]
        assert entry["file_count"] == 2
        assert entry["root_file"] == "root.kicad_sch"
        assert set(entry["sheet_files"]) == {"root.kicad_sch", "child.kicad_sch"}

    edited = {p: original[p] + b"; edited" for p in (root, child)}
    for p, data in edited.items():
        p.write_bytes(data)
    # Restore by child path still resolves and rewrites the full hierarchy group.
    restored = _run(
        tools["restore_schematic_checkpoint"](
            schematic_path=str(child),
            checkpoint_id=saved["checkpoint_id"],
            storage_dir=str(storage),
        )
    )
    assert restored["success"] is True
    assert restored["written"] is True
    assert restored["file_count"] == 2
    assert restored["sha256"] == saved["sha256"]
    assert restored["backup_path"] == str(_backup(root))
    assert set(restored["backup_paths"]) == {str(_backup(root)), str(_backup(child))}
    assert {p: p.read_bytes() for p in (root, child)} == original
    assert _backup(root).read_bytes() == edited[root]
    assert _backup(child).read_bytes() == edited[child]


def test_restore_hierarchy_write_failure_rolls_back_every_file(tmp_path, monkeypatch):
    fx = _make_hierarchy(tmp_path)
    root, child = fx["root"], fx["child"]
    original = {p: p.read_bytes() for p in (root, child)}
    storage = tmp_path / "store"
    tools = _tools()
    saved = _run(
        tools["save_schematic_checkpoint"](schematic_path=str(root), storage_dir=str(storage))
    )
    edited = {p: original[p] + b"; changed" for p in (root, child)}
    for p, data in edited.items():
        p.write_bytes(data)

    pre_existing_root_backup = b"pre-existing root backup bytes"
    _backup(root).write_bytes(pre_existing_root_backup)
    real_write = checkpoint_manager.atomic_write_with
    write_calls: list[str] = []

    def _flaky_atomic(path, writer, *, create_backup=False):
        if create_backup:
            write_calls.append(str(path))
            if len(write_calls) == 2:
                # The first sorted target (child) has already been overwritten
                # and backed up; fail on the second write (root) to exercise
                # real rollback of a completed write.
                assert Path(str(path)).name == "root.kicad_sch"
                assert Path(child).read_bytes() == original[child]
                assert _backup(child).read_bytes() == edited[child]
                raise OSError("simulated disk full on second file")
        return real_write(path, writer, create_backup=create_backup)

    monkeypatch.setattr(checkpoint_manager, "atomic_write_with", _flaky_atomic)
    result = _run(
        tools["restore_schematic_checkpoint"](
            schematic_path=str(root),
            checkpoint_id=saved["checkpoint_id"],
            storage_dir=str(storage),
        )
    )
    assert result["success"] is False
    assert result["reason"] == "write_failed"
    assert result["written"] is False
    assert len(write_calls) == 2
    assert Path(write_calls[0]).name == "child.kicad_sch"
    assert {p: p.read_bytes() for p in (root, child)} == edited
    # The first write's new backup is removed and the pre-existing backup is restored.
    assert not _backup(child).exists()
    assert _backup(root).read_bytes() == pre_existing_root_backup
    assert not list(root.parent.glob("*.tmp"))


def test_restore_format_version_mismatch_rejected_for_schematic_and_pcb(tmp_path):
    fx = _make_hierarchy(tmp_path)
    root = fx["root"]
    storage = tmp_path / "store"
    tools = _tools()
    saved = _run(
        tools["save_schematic_checkpoint"](schematic_path=str(root), storage_dir=str(storage))
    )
    record_path = _record_path(saved)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["format_version"] = 99
    record_path.write_text(json.dumps(record), encoding="utf-8")
    before = {p: p.read_bytes() for p in (fx["root"], fx["child"])}
    result = _run(
        tools["restore_schematic_checkpoint"](
            schematic_path=str(root),
            checkpoint_id=saved["checkpoint_id"],
            storage_dir=str(storage),
        )
    )
    assert result["success"] is False
    assert result["reason"] == "format_mismatch"
    assert result["written"] is False
    assert {p: p.read_bytes() for p in (fx["root"], fx["child"])} == before
    assert not _backup(fx["root"]).exists() and not _backup(fx["child"]).exists()

    pcb_storage = tmp_path / "pcb-store"
    pcb_path = tmp_path / "board.kicad_pcb"
    pcb_path.write_bytes(b"(kicad_pcb (version 20241229))\n")
    pcb_saved = checkpoint_manager.save_checkpoint(str(pcb_path), storage_dir=str(pcb_storage))
    pcb_record_path = Path(pcb_saved["checkpoint_path"])
    pcb_record = json.loads(pcb_record_path.read_text(encoding="utf-8"))
    pcb_record["format_version"] = 2
    pcb_record_path.write_text(json.dumps(pcb_record), encoding="utf-8")
    pcb_before = _snapshot(pcb_path)
    with pytest.raises(checkpoint_manager.CheckpointError) as excinfo:
        checkpoint_manager.restore_checkpoint(
            str(pcb_path), pcb_saved["checkpoint_id"], storage_dir=str(pcb_storage)
        )
    assert excinfo.value.reason == "format_mismatch"
    assert _snapshot(pcb_path) == pcb_before
    assert not _backup(pcb_path).exists()


def test_restore_legacy_format_version_1_schematic_record(tmp_path):
    schematic_path = tmp_path / "legacy.kicad_sch"
    schematic_path.write_bytes(TOOLS_FIXTURE.read_bytes())
    original = schematic_path.read_bytes()
    storage = tmp_path / "store"
    binding = os.path.realpath(str(schematic_path))
    key = hashlib.sha256(binding.encode("utf-8")).hexdigest()
    checkpoint_id = "legacy-v1-checkpoint"
    record = {
        "format_version": 1,
        "checkpoint_id": checkpoint_id,
        "board_key": key,
        "pcb_name": schematic_path.name,
        "created_at": "2026-01-01T00:00:00.000000Z",
        "label": "legacy",
        "note": "single file",
        "iteration": 1,
        "sha256": hashlib.sha256(original).hexdigest(),
        "size_bytes": len(original),
        "content_b64": base64.b64encode(original).decode("ascii"),
    }
    bdir = storage / key
    bdir.mkdir(parents=True)
    (bdir / f"{checkpoint_id}.json").write_text(json.dumps(record), encoding="utf-8")
    schematic_path.write_bytes(original + b"; edited")
    edited = schematic_path.read_bytes()

    listed = _run(
        _tools()["list_schematic_checkpoints"](
            schematic_path=str(schematic_path), storage_dir=str(storage)
        )
    )
    assert listed["count"] == 1
    assert listed["checkpoints"][0]["format_version"] == 1
    assert listed["checkpoints"][0]["file_count"] == 1
    assert listed["checkpoints"][0]["root_file"] == "legacy.kicad_sch"

    restored = _run(
        _tools()["restore_schematic_checkpoint"](
            schematic_path=str(schematic_path),
            checkpoint_id=checkpoint_id,
            storage_dir=str(storage),
        )
    )
    assert restored["success"] is True
    assert schematic_path.read_bytes() == original
    assert _backup(schematic_path).read_bytes() == edited
    assert restored["file_count"] == 1


def test_reused_child_instances_dedup_checkpoint_files(tmp_path):
    from tests.unit.tools.test_schematic_review_tools import (
        _add_sheet_symbol,
        _make_clean,
        _make_schematic,
    )

    shared = _make_clean(tmp_path, "shared.kicad_sch")
    root = _make_schematic(tmp_path, name="reused_root.kicad_sch", placements=[])
    s1 = _add_sheet_symbol(root, "S1", "shared.kicad_sch", 100.33, 49.53, 39.37, 30.48, [])
    s2 = _add_sheet_symbol(root, "S2", "shared.kicad_sch", 199.39, 49.53, 39.37, 30.48, [])
    assert s1["sheet_uuid"] != s2["sheet_uuid"]
    root_path, shared_path = Path(root), Path(shared)
    original = {p: p.read_bytes() for p in (root_path, shared_path)}
    storage = tmp_path / "store"
    tools = _tools()
    saved = _run(tools["save_schematic_checkpoint"](schematic_path=root, storage_dir=str(storage)))
    assert saved["success"] is True
    assert saved["file_count"] == 2
    assert len(saved["files"]) == 2
    assert [f["relative_path"] for f in saved["files"]] == [
        "reused_root.kicad_sch",
        "shared.kicad_sch",
    ]
    assert len(saved["sheets"]) == 3
    shared_file = next(f for f in saved["files"] if f["relative_path"] == "shared.kicad_sch")
    assert len(set(shared_file["sheet_paths"])) == 2
    shared_instances = [s for s in saved["sheets"] if s["sheet_file"] == "shared.kicad_sch"]
    assert len(shared_instances) == 2
    assert len({s["sheet_path"] for s in shared_instances}) == 2
    assert saved["manifest_sha256"]

    listed = _run(
        tools["list_schematic_checkpoints"](schematic_path=root, storage_dir=str(storage))
    )
    entry = listed["checkpoints"][0]
    assert entry["file_count"] == 2
    assert len(entry["sheets"]) == 3
    assert len(entry["files"]) == 2

    for path, payload in original.items():
        path.write_bytes(payload + b"; edited")
    changed = {p: p.read_bytes() for p in (root_path, shared_path)}
    restored = _run(
        tools["restore_schematic_checkpoint"](
            schematic_path=root,
            checkpoint_id=saved["checkpoint_id"],
            storage_dir=str(storage),
        )
    )
    assert restored["success"] is True
    assert restored["file_count"] == 2
    assert {p: p.read_bytes() for p in (root_path, shared_path)} == original
    assert _backup(root_path).read_bytes() == changed[root_path]
    assert _backup(shared_path).read_bytes() == changed[shared_path]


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
