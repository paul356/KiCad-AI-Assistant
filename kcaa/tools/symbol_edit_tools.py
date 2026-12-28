"""Schematic editing tools for KiCad MCP server.

Provides tools to add symbols to KiCad schematics by combining
the symbol index DB, the streaming extractor, and the skip library.
"""

import asyncio
from collections import Counter
import contextlib
import copy
import logging
import math
import os
from pathlib import Path
import re
import threading
from typing import Any, NamedTuple
import uuid

from fastmcp import Context, FastMCP
import sexpdata

from kcaa.tools.sheet_tools import _normalize_collection, _sheet_dict_from_wrapper
from kcaa.tools.symbol_tools import _not_found_scope, _scope_text
from kcaa.utils.cache_paths import canonical_path
from kcaa.utils.config import (
    config,
)
from kcaa.utils.project_resolution import find_project_file, project_name
from kcaa.utils.schematic_sexp_utils import save_schematic
from kcaa.utils.skip_compat import safe_schematic
from kcaa.utils.sym_lib_table_utils import (
    get_user_sym_lib_table_path,
    register_library_in_table,
    unregister_library_in_table,
)
from kcaa.utils.symbol_extractor import extract_lib_symbol_raw
from kcaa.utils.symbol_geometry import (
    BBox,
    compute_unit_bboxes,
    lib_bbox_to_world,
    lib_point_to_world,
    union_bboxes,
)
from kcaa.utils.symbol_index_manager import SymbolIndexManager, _project_dir_of
from kcaa.utils.symbol_index_reader import SymbolIndexReader
from kcaa.utils.symbol_library_utils import (
    SymbolNameExistsError,
    SymbolNotFoundError,
    _plan_pin_edit_batch,
    _split_sub_symbol_name,
    _validate_pin_edit_requests,
    append_symbol_to_library,
    build_effective_symbol_library_list,
    create_empty_library_file,
    find_pin_collisions,
    is_safe_symbol_name,
    list_library_symbols,
    remove_symbol_from_library_file,
    resolve_symbol_library,
    sanitize_lib_nickname,
    set_symbol_pin,
)

log = logging.getLogger(__name__)

VALID_LABEL_TYPES = ("local", "global", "hierarchical")
VALID_SHAPES = ("input", "output", "bidirectional", "tri_state", "passive")

# Vocabulary for create_symbol-generated library definitions.
VALID_PIN_TYPES = (
    "input",
    "output",
    "bidirectional",
    "tri_state",
    "passive",
    "free",
    "no_connect",
    "power_in",
    "power_out",
    "open_collector",
    "open_emitter",
    "unspecified",
)
VALID_PIN_DIRECTIONS = ("left", "right", "up", "down")
# KiCad pin angle convention (lib coordinates, +Y up): the angle is the
# direction from the electrical (connection) tip back toward the body, so a
# pin facing left is angle 0 (extends toward +X) and a pin facing up is
# angle 270 (extends toward -Y).  Matches the R_Small fixture in
# tests/unit/tools/fixtures/tools_test.kicad_sch (top pin (at 0 2.54 270),
# bottom pin (at 0 -2.54 90)).
_PIN_DIRECTION_ANGLE = {"left": 0, "right": 180, "up": 270, "down": 90}
# Valid symbol names: alphanumerics/underscore, must not start with a digit.
_SYMBOL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_DEFAULT_BODY_WIDTH_MM = 6.35  # KiCad standard body width (250 mil)
_DEFAULT_PIN_LENGTH_MM = 2.54  # 100 mil, KiCad default pin length
_PIN_PITCH_MM = 2.54  # 100 mil centre spacing between pins on one side
_BODY_HEIGHT_PADDING_MM = 2.54  # auto-height margin above/below the pin span


def _angle_to_direction(angle_deg: int | float) -> str:
    """Convert a label/pin at-angle to a human-readable direction string.

    Angles use the KiCad file-angle convention (CCW on screen, 0=right,
    90=up, 180=left, 270=down).
    """
    a = int(round(float(angle_deg))) % 360
    return {0: "right", 90: "up", 180: "left", 270: "down"}.get(a, f"{a}deg")


def _iter_schematic_labels(sch: Any, attr_name: str) -> list[Any]:
    """Safely iterate label-like elements from a schematic attribute."""
    try:
        coll = getattr(sch, attr_name)
    except AttributeError:
        return []

    elements = getattr(coll, "_elements", None)
    if elements is not None:
        return list(elements)

    return [coll]


# ---------------------------------------------------------------------------
# Symbol index manager singleton
# ---------------------------------------------------------------------------

_index_manager: SymbolIndexManager | None = None
_index_lock = threading.Lock()


def _get_index_manager(project_path: str | None = None) -> SymbolIndexManager:
    """Return the module-level SymbolIndexManager singleton, scoped to
    *project_path* (a project directory, or a file inside one).

    Re-scoping calls switch the singleton to the given project before
    querying; ``None`` switches to the global scope (``""`` — global
    libraries only).  The lock covers the scope swap only: the subsequent
    queries on the returned manager run outside the lock, so a concurrent
    re-scope in another thread (e.g. a background sync) can shift the
    manager's project between a swap and its query.  The async tool paths
    that call this never yield between the two, so in-process requests do
    not interleave; thread-based callers should not rely on a stable scope.

    The project id and the library reader are swapped together under the
    lock so a background sync never observes a half-switched scope.
    """
    global _index_manager
    if _index_manager is None:
        with _index_lock:
            if _index_manager is None:
                _index_manager = SymbolIndexManager(
                    project_path=project_path,
                )
                _index_manager._library_manager = SymbolIndexReader(
                    project_dir=_project_dir_of(project_path)
                )
    else:
        with _index_lock:
            _index_manager._project_path = project_path
            _index_manager._project_id = _project_dir_of(project_path) or ""
            _index_manager._library_manager = SymbolIndexReader(
                project_dir=_project_dir_of(project_path)
            )
    return _index_manager


# ---------------------------------------------------------------------------
# Symbol library tools (create library / add to library / find missing)
# ---------------------------------------------------------------------------


def _3rd_party_symbols_dir() -> str:
    """Return ``${KICAD{ver}_3RD_PARTY}/symbols`` (resolved, absolute)."""
    return os.path.join(config.kicad_3rd_party, "symbols")


def _is_user_library_location(path: str, project_dir: str | None) -> bool:
    """True when *path* is a location the library create tool actually
    writes to: the global 3rd-party symbols dir, or the project dir.

    Keeps delete symmetric with create — delete only what create could
    have produced — without relying on any descriptive metadata.
    """
    candidates = [os.path.realpath(_3rd_party_symbols_dir())]
    if project_dir:
        candidates.append(os.path.realpath(project_dir))
    real = os.path.realpath(path)
    return any(real == cand or real.startswith(cand + os.sep) for cand in candidates)


def _target_project_of(table_path: str, project_dir: str | None) -> str:
    """Ownership of a library declared in *table_path*.

    Mirrors the footprint derivation (``pcb_library_tools``): a library
    declared in the project's own ``sym-lib-table`` belongs to the project
    (its project id), anything else (global user/system table) belongs to
    the global scope (``""``).
    """
    proj_real = _project_dir_of(project_dir) if project_dir else None
    if proj_real and table_path:
        project_table = canonical_path(os.path.join(proj_real, "sym-lib-table"))
        if canonical_path(table_path) == project_table:
            return proj_real
    return ""


def _index_symbol_library(
    library: str,
    file_path: str,
    project_dir: str | None = None,
    project: str | None = None,
) -> int:
    """Index exactly one symbol library file; returns symbol count or -1.

    *project* is the exact row ownership (``""`` = global, project id = that
    project), derived from the library's declaring sym-lib-table so a
    reindex never re-attributes a library to the caller's project.  When
    None, the manager's own scope is used (kept for callers that do not
    derive ownership).  *project_dir* selects the manager scope for the
    lookup.
    """
    try:
        return _get_index_manager(project_dir).index_library(library, file_path, project=project)
    except Exception as exc:
        log.error("Symbol index update failed for %s: %s", library, exc, exc_info=True)
        return -1


def _do_create_symbol_library(
    name: str,
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Create and register a new symbol library (``.kicad_sym``).

    Global 3rdparty form (default): creates ``<name>.kicad_sym`` under
    ``${KICAD{ver}_3RD_PARTY}/symbols`` and registers it in the global user
    sym-lib-table.  Project form (``project_dir`` given): creates
    ``<project_dir>/<name>.kicad_sym`` and registers it in the project's
    ``sym-lib-table`` (created if absent).  Either way the library file is
    created empty and indexed immediately.

    All failures return ``{"error": ...}`` without a success key.
    """
    nickname = sanitize_lib_nickname(name)
    if not nickname:
        return {"error": f"Invalid library name: {name!r}"}

    effective = build_effective_symbol_library_list(project_dir)
    if any(lib["nickname"] == nickname for lib in effective):
        return {
            "error": (
                f"Library '{nickname}' already exists; use add_symbols_to_library to export into it."
            )
        }

    library_file: str | None = None
    try:
        if project_dir:
            if not os.path.isdir(project_dir):
                return {"error": f"Project directory not found: {project_dir}"}
            library_file = os.path.join(project_dir, f"{nickname}.kicad_sym")
            uri = f"${{KIPRJMOD}}/{nickname}.kicad_sym"
            table_path = canonical_path(os.path.join(project_dir, "sym-lib-table"))
        else:
            library_file = os.path.join(_3rd_party_symbols_dir(), f"{nickname}.kicad_sym")
            ver_tag = config.kicad_version.split(".")[0]
            uri = f"${{KICAD{ver_tag}_3RD_PARTY}}/symbols/{nickname}.kicad_sym"
            table_path = get_user_sym_lib_table_path()

        if os.path.exists(library_file):
            return {
                "error": (
                    f"Library file already exists, refusing to recreate: {library_file}. "
                    "Use add_symbols_to_library to export into it."
                )
            }
        create_empty_library_file(library_file)
        registered = register_library_in_table(
            table_path,
            nickname,
            uri,
            description=f"Created by KiCad MCP symbol export ({nickname})",
        )
        indexed = _index_symbol_library(nickname, library_file, project_dir=project_dir)
        return {
            "library": nickname,
            "path": library_file,
            "table_path": table_path,
            "registered": bool(registered.get("registered")),
            "indexed": indexed,
        }
    except Exception as exc:
        log.error("create_symbol_library failed: %s", exc, exc_info=True)
        if library_file and os.path.exists(library_file):
            try:
                os.unlink(library_file)
                if os.path.exists(library_file + ".bak"):
                    os.unlink(library_file + ".bak")
            except OSError:
                pass
        return {"error": str(exc)}


def _cached_lib_symbol_raw(sch: Any, lib_id: str):
    """Return the raw ``(symbol ...)`` sexpdata list for *lib_id* from the
    schematic's lib_symbols cache, or None when absent.

    Handles both native skip ``LibSymbol`` wrappers and raw lists injected
    via :func:`_add_lib_symbol` (before a write+reload round trip).
    """
    try:
        wrapper = sch.lib_symbols._libsyms_by_id.get(lib_id)
    except AttributeError:
        return None
    if isinstance(wrapper, list):
        return wrapper
    pv = getattr(wrapper, "_pv", None) if wrapper is not None else None
    return getattr(pv, "_tree", None) if pv is not None else None


def _extract_cached_raw_entries(sch: Any) -> list[tuple[str, list]]:
    """Return ``(lib_id, raw)`` pairs for every entry in the schematic's
    lib_symbols cache (id = fully-qualified stored name, e.g. ``"Device:R"``
    or ``"自定义:MYOP"``)."""
    entries: list[tuple[str, list]] = []
    try:
        tree = sch.lib_symbols._pv._tree
    except AttributeError:
        tree = []
    for entry in tree:
        if not (isinstance(entry, list) and len(entry) >= 2 and isinstance(entry[1], str)):
            continue
        # entry itself is the raw list when injected, or a LibSymbol wrapper
        # when loaded by skip — unwrap to the raw list.
        raw = (
            entry
            if isinstance(entry[0], sexpdata.Symbol)
            else _cached_lib_symbol_raw(sch, entry[1])
        )
        if raw is not None:
            entries.append((entry[1], raw))
    return entries


def _do_add_symbol_to_library(
    schematic_path: str,
    symbols: list[str],
    library: str,
) -> dict[str, Any]:
    """Copy selected cached symbols from a schematic into an existing symbol
    library (``.kicad_sym``).

    Read-only with respect to the schematic: the source file is never
    modified.  ``symbols`` entries must be fully-qualified lib_ids
    (``自定义:MYOP`` / ``Device:R``) — plain names are rejected, matching is
    exact on the full lib_id.  Entries already present in the target library
    are reported in ``skipped`` (never overwritten); entries not present in
    the schematic are reported in ``failed``.  The target library is
    re-indexed afterwards.
    """
    if not symbols:
        return {"error": "symbols list must not be empty"}
    if not isinstance(symbols, list) or not all(isinstance(s, str) and s for s in symbols):
        return {"error": "symbols must be a non-empty list of non-empty strings"}

    try:
        lib = resolve_symbol_library(library, project_path=schematic_path)
    except ValueError as exc:
        return {"error": str(exc)}
    lib_file = lib["path"]
    if config.is_system_library_path(lib_file):
        return {
            "error": (
                f"Refusing to write to system library '{library}' "
                f"(resolves to {lib_file}, inside the KiCad installation): "
                "symbol library tools operate on user libraries only."
            )
        }

    try:
        sch = safe_schematic(schematic_path)
    except Exception as exc:
        return {"error": f"Failed to open schematic: {exc}"}

    cached = _extract_cached_raw_entries(sch)
    cached_by_id = dict(cached)

    exported: list[str] = []
    failed: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []

    for requested in symbols:
        if ":" not in requested:
            failed.append(
                {
                    "symbol": requested,
                    "reason": "must_be_lib_id (plain names are not matched; use 'Library:Name')",
                }
            )
            continue
        raw = cached_by_id.get(requested)
        if raw is None:
            failed.append({"symbol": requested, "reason": "not_in_schematic"})
            continue
        local_name = requested.split(":")[-1]
        if not is_safe_symbol_name(local_name):
            failed.append({"symbol": requested, "reason": "unsafe_symbol_name"})
            continue
        try:
            append_symbol_to_library(lib_file, raw, local_name)
            exported.append(f"{library}:{local_name}")
        except SymbolNameExistsError:
            skipped.append({"symbol": requested, "reason": "already_in_library"})
            continue

    # Refresh the index so search_library_symbols/list_symbol_libraries see the new
    # file — reindexed under the library's OWN ownership (a global library
    # edited from a project schematic must stay global).
    proj_dir = _find_project_dir(schematic_path)
    proj_dir_str = str(proj_dir) if proj_dir else None
    target_project = _target_project_of(lib["table_path"], proj_dir_str)
    indexed = _index_symbol_library(
        library, lib_file, project_dir=proj_dir_str, project=target_project
    )
    return {
        "library": library,
        "library_path": lib_file,
        "exported": exported,
        "exported_count": len(exported),
        "failed": failed,
        "failed_count": len(failed),
        "skipped": skipped,
        "skipped_count": len(skipped),
        "indexed": indexed,
    }


def _do_remove_symbol_from_library(
    library: str,
    symbols: list[str],
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Remove named symbol definitions from an existing symbol library.

    Only the library ``.kicad_sym`` file is modified — no schematic is ever
    touched.  Each requested plain symbol name must exist as a top-level
    definition of the library; missing or unsafe names are reported in
    ``failed`` (no partial state: every valid name is removed, the rest are
    reported).  The library is re-indexed afterwards.

    Removing the *last* symbol of a library leaves a valid empty library
    file; deleting the library itself is a separate tool
    (``delete_symbol_library``).
    """
    if not symbols:
        return {"error": "symbols list must not be empty"}
    if not isinstance(symbols, list) or not all(isinstance(s, str) and s for s in symbols):
        return {"error": "symbols must be a non-empty list of non-empty strings"}

    try:
        lib = resolve_symbol_library(library, project_path=project_dir)
    except ValueError as exc:
        return {"error": str(exc)}
    lib_file = lib["path"]

    if config.is_system_library_path(lib_file):
        return {
            "error": (
                f"Refusing to modify system library '{library}' "
                f"(resolves to {lib_file}, inside the KiCad installation): "
                "symbol library tools operate on user libraries only."
            )
        }

    available = set(list_library_symbols(lib_file))
    removed: list[str] = []
    failed: list[dict[str, str]] = []

    for name in dict.fromkeys(symbols):  # dedupe, keep order
        if not is_safe_symbol_name(name):
            failed.append({"symbol": name, "reason": "unsafe_symbol_name"})
            continue
        if name not in available:
            failed.append(
                {"symbol": name, "reason": f"not_in_library ({name!r} not a top-level symbol)"}
            )
            continue
        try:
            remove_symbol_from_library_file(lib_file, name)
        except SymbolNotFoundError:
            failed.append({"symbol": name, "reason": "not_in_library"})
            continue
        except Exception as exc:
            log.error("remove_symbol_from_library_file failed for %s: %s", name, exc, exc_info=True)
            failed.append({"symbol": name, "reason": f"remove_failed: {exc}"})
            continue
        removed.append(f"{library}:{name}")
        available.discard(name)

    # Refresh the index so removed symbols disappear from search —
    # reindexed under the library's OWN ownership (a global library edited
    # through a project path must stay global).
    target_project = _target_project_of(lib["table_path"], project_dir)
    indexed = _index_symbol_library(
        library, lib_file, project_dir=project_dir, project=target_project
    )
    return {
        "library": library,
        "library_path": lib_file,
        "removed": removed,
        "removed_count": len(removed),
        "failed": failed,
        "failed_count": len(failed),
        "indexed": indexed,
    }


def _do_delete_symbol_library(
    library: str,
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Delete an **empty** symbol library: file, table entry, and index.

    Refuses (``error``) when the library still contains any top-level
    symbol — delete_symbol_library only ever removes empty libraries; use
    ``remove_symbols_from_library`` first to empty it.  A ``.bak`` copy of
    the sym-lib-table is written when the table entry is dropped.
    """
    try:
        lib = resolve_symbol_library(library, project_path=project_dir)
    except ValueError as exc:
        return {"error": str(exc)}
    lib_file = lib["path"]
    table_path = lib["table_path"]

    if config.is_system_library_path(lib_file):
        return {
            "error": (
                f"Refusing to delete system library '{library}' "
                f"(resolves to {lib_file}, inside the KiCad installation): "
                "delete_symbol_library operates on user libraries only."
            )
        }
    if not _is_user_library_location(lib_file, project_dir):
        return {
            "error": (
                f"Refusing to delete library '{library}': it does not live in "
                "a user library location (delete_symbol_library only deletes "
                "libraries it created — in the 3rd-party symbols dir or the "
                "project dir)."
            )
        }

    remaining = list_library_symbols(lib_file)
    if remaining:
        return {
            "error": (
                f"Library '{library}' is not empty "
                f"({len(remaining)} symbol(s): {', '.join(sorted(remaining))}); "
                "refusing to delete. Use remove_symbols_from_library first."
            )
        }

    unregistered = False
    backup_path: str | None = None

    def _cleanup_index() -> bool:
        """Best-effort index removal; never raises."""
        try:
            # Ownership-scoped: remove exactly the row owned by the library's
            # declaring table (project row for a project library, global row
            # otherwise).  A same-nickname row of another project is never
            # touched.
            target_project = _target_project_of(table_path, project_dir)
            return _get_index_manager(project_dir).remove_library(library, project=target_project)
        except Exception as exc:
            log.error("delete_symbol_library: index cleanup failed for %s: %s", library, exc)
            return False

    # Remove the file before touching sym-lib-table: if removal fails, the
    # table entry is still intact (no partially-deleted state).
    try:
        os.remove(lib_file)
        with contextlib.suppress(OSError):
            os.remove(lib_file + ".bak")
    except OSError as exc:
        log.error("delete_symbol_library: cannot remove %s: %s", lib_file, exc, exc_info=True)
        return {
            "error": f"Failed to remove library file: {lib_file} ({exc})",
            "file_removed": False,
            "table_unregistered": unregistered,
            "table_backup": backup_path,
        }

    if table_path and os.path.isfile(table_path):
        try:
            result = unregister_library_in_table(table_path, library)
            unregistered = bool(result.get("unregistered"))
            backup_path = result.get("backup_path")
        except Exception as exc:
            # The file is already gone: never report success.  Still attempt
            # index cleanup, then say exactly what was removed vs left.
            log.error(
                "delete_symbol_library: unregister failed for %s: %s",
                library,
                exc,
                exc_info=True,
            )
            return {
                "error": (
                    f"Library file removed but its sym-lib-table entry could not "
                    f"be unregistered ({exc}); the table entry (+ backup) remains."
                ),
                "library": library,
                "path": lib_file,
                "table_path": table_path,
                "file_removed": True,
                "table_unregistered": False,
                "table_backup": backup_path,
                "index_removed": _cleanup_index(),
                "deleted": False,
            }

    index_removed = _cleanup_index()

    return {
        "library": library,
        "path": lib_file,
        "table_path": table_path,
        "file_removed": True,
        "unregistered": unregistered,
        "table_backup": backup_path,
        "index_removed": index_removed,
        "deleted": True,
    }


def _parse_available_symbols(uri: str) -> set[str]:
    """Return the symbol names available at *uri* (a .kicad_sym file or a
    KiCad 10 symdir directory of .kicad_sym files).

    Directory-type libraries aggregate every ``.kicad_sym`` file under the
    bare nickname so lookup by lib_id's library part (always "Nickname", see
    lib_id assembly below) hits correctly.
    """
    names: set[str] = set()
    if os.path.isdir(uri):
        for fname in sorted(os.listdir(uri)):
            if fname.endswith(".kicad_sym"):
                names.update(list_library_symbols(os.path.join(uri, fname)))
    elif os.path.isfile(uri):
        names.update(list_library_symbols(uri))
    return names


def _do_find_symbols_not_in_libraries(schematic_path: str) -> dict[str, Any]:
    """List schematic symbols whose library definition exists in no indexed
    symbol library.

    Read-only: compares the lib_id of every symbol instance referenced by
    the schematic (``Library:Name`` pairs) against the libraries actually
    available — project-local sym-lib-table, global user table, and the
    indexed library database.  Output is consolidated per ``(library,
    name)``, listing the references using it.
    """
    try:
        sch = safe_schematic(schematic_path)
    except Exception as exc:
        return {"error": f"Failed to open schematic: {exc}"}

    # Instances plus their reference designators.
    instances: list[tuple[str, str]] = []  # (lib_id, reference)
    try:
        for sym in sch.symbol:
            ref = ""
            try:
                ref = sym.property.Reference.value or ""
            except AttributeError:
                pass
            try:
                lib_id = sym.lib_id.value
            except AttributeError:
                continue
            if not lib_id:
                continue
            instances.append((lib_id, ref))
    except AttributeError:
        pass

    if not instances:
        return {"missing": [], "missing_count": 0, "scope": _scope_text(schematic_path)}

    # Preferred source of truth: the symbol index database — but only when
    # the current project's sync has actually completed.  Trusting a sync
    # that is still running, failed, or finished for a different project
    # would wrongly report symbols missing; when in doubt, live-scan instead.
    # Mirrors ``pcb_library_tools._collect_existing_footprints``.
    from kcaa.tools.symbol_tools import _sync_lock, _sync_state

    pairs: set[tuple[str, str]] | None = None
    try:
        with _sync_lock:
            running = _sync_state.running
            last_result = _sync_state.last_result
            last_project = _sync_state.last_project_path
        if not (
            running
            or not last_result
            or not last_result.get("success")
            or last_project != _project_dir_of(schematic_path)
        ):
            pairs = _get_index_manager(schematic_path).get_all_symbol_pairs()
    except Exception as exc:
        log.warning("Symbol index read failed (%s) — falling back to live scan", exc)
        pairs = None

    missing: list[dict[str, Any]] = []
    merged: dict[tuple[str, str], dict[str, Any]] = {}

    if pairs is not None:
        # Index DB is authoritative.  A lib_id ``X:Y`` resolves when either
        # the file-type row ``(X, Y)`` exists, or the KiCad 10 symdir row
        # ``(X/Y, Y)`` exists (nickname directory contains ``Y.kicad_sym``).
        # Union scope — same-nickname global and project rows both match,
        # deliberately NOT applying shadow semantics (footprint side does the
        # same).  Each query is microsecond-fast versus the old live parse of
        # every registered library (~60s, which stalled the whole MCP server).
        for lib_id, ref in instances:
            library, _, name = lib_id.partition(":")
            if not library or not name:
                continue
            if (library, name) in pairs or (f"{library}/{name}", name) in pairs:
                continue
            key = (library, name)
            entry = merged.get(key)
            if entry is None:
                entry = {"name": name, "library": library, "references": []}
                merged[key] = entry
            entry["references"].append(ref)
    else:
        # Live fallback: parse ONLY the libraries the schematic actually
        # references.  Parsing every registered library (system +
        # 3rd-party) means reading tens of thousands of .kicad_sym files
        # per call (~60s on a stock KiCad install), which stalls the MCP
        # server far past the client's request timeout.  A symbol can only
        # be "found" in a library its lib_id names, so the referenced
        # subset yields exactly the same missing set.
        libs = build_effective_symbol_library_list(project_path=schematic_path)
        lib_lookup = {lib["nickname"]: lib.get("uri", "") for lib in libs}
        available: dict[str, set[str]] = {}
        for library in {lib_id.partition(":")[0] for lib_id, _ in instances}:
            if not library:
                continue
            uri = lib_lookup.get(library, "")
            if not uri:
                # Library not registered anywhere -> every symbol from it is
                # missing; nothing to parse.
                continue
            if library not in available:
                available[library] = _parse_available_symbols(uri)
        for lib_id, ref in instances:
            library, _, name = lib_id.partition(":")
            if not library or not name:
                continue
            if library in available and name in available[library]:
                continue
            key = (library, name)
            entry = merged.get(key)
            if entry is None:
                entry = {"name": name, "library": library, "references": []}
                merged[key] = entry
            entry["references"].append(ref)

    for entry in merged.values():
        entry["reference_count"] = len(entry["references"])
        missing.append(entry)

    return {
        "missing": missing,
        "missing_count": len(missing),
        "scope": _scope_text(schematic_path),
    }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _align_to_grid(value: float, grid_size: float = 1.27) -> float:
    """Align a coordinate to the nearest grid point.

    Args:
        value: The coordinate value in mm.
        grid_size: The grid size in mm (default 1.27 mm = 50 mils, the
            standard KiCad schematic grid on which all symbol pins are placed).

    Returns:
        The coordinate rounded to the nearest grid point.
    """
    return round(value / grid_size) * grid_size


# ---------------------------------------------------------------------------
# Pin-on-wire conflict detection for safe symbol placement
# ---------------------------------------------------------------------------

_PLACE_GRID: float = 2.54  # mm — standard KiCad schematic grid
_PLACE_TOL: float = 0.5  # mm — tolerance for pin-on-wire detection


def _extract_lib_pin_positions(lib_sym_raw: list) -> list[tuple[float, float]]:
    """Return the (x, y) connection-point of every pin in library coordinates (Y-up).

    Reads every ``(pin ...)`` node from all sub-symbol unit nodes in
    *lib_sym_raw* and extracts the ``(at x y ...)`` coordinate.
    """
    positions: list[tuple[float, float]] = []
    for entry in lib_sym_raw[2:]:
        if not (
            isinstance(entry, list)
            and len(entry) >= 2
            and isinstance(entry[0], sexpdata.Symbol)
            and entry[0].value() == "symbol"
        ):
            continue
        for child in entry[2:]:
            if not (
                isinstance(child, list)
                and len(child) >= 1
                and isinstance(child[0], sexpdata.Symbol)
                and child[0].value() == "pin"
            ):
                continue
            for sub in child[1:]:
                if (
                    isinstance(sub, list)
                    and len(sub) >= 3
                    and isinstance(sub[0], sexpdata.Symbol)
                    and sub[0].value() == "at"
                ):
                    with contextlib.suppress(TypeError, ValueError):
                        positions.append((float(sub[1]), float(sub[2])))
                    break
    return positions


def _lib_pins_world(
    lib_sym_raw: list,
    sym_x: float,
    sym_y: float,
    rotation: int,
) -> list[tuple[float, float]]:
    """Return world-space (x, y) for every pin of *lib_sym_raw* placed at
    (sym_x, sym_y) with the given rotation.

    Uses the canonical lib→world transform: CCW rotation in lib Y-up space
    (``kcaa.utils.symbol_geometry._rotate_lib_point``), then
    ``world_x = sym_x + rx``, ``world_y = sym_y − ry`` (lib Y axis is
    flipped).  Do NOT use skip's ``rotate90degrees`` here: it rotates CW and
    misplaces pins of 90°/270°-rotated symbols (see
    docs/skip_library_notes.md §6).
    """
    from kcaa.utils.symbol_geometry import _rotate_lib_point

    rot = int(rotation) % 360
    world: list[tuple[float, float]] = []
    for lx, ly in _extract_lib_pin_positions(lib_sym_raw):
        rx, ry = _rotate_lib_point(lx, ly, rot)
        world.append((round(sym_x + rx, 4), round(sym_y - ry, 4)))
    return world


def _pin_on_wire(
    px: float,
    py: float,
    wires: list[tuple[float, float, float, float]],
    tol: float,
) -> bool:
    """Return True if (px, py) coincides with the interior or an endpoint of
    any wire segment.

    Both wire endpoints and axis-aligned interiors are treated as conflicts so
    that newly placed symbol pins are fully isolated from all existing wiring.
    """
    for ax, ay, bx, by in wires:
        if abs(px - ax) <= tol and abs(py - ay) <= tol:
            return True
        if abs(px - bx) <= tol and abs(py - by) <= tol:
            return True
        # Interior of an axis-aligned segment
        if abs(ay - by) < 1e-9:  # horizontal
            if abs(py - ay) <= tol:
                lo = min(ax, bx) + tol
                hi = max(ax, bx) - tol
                if lo <= px <= hi:
                    return True
        elif abs(ax - bx) < 1e-9:  # vertical
            if abs(px - ax) <= tol:
                lo = min(ay, by) + tol
                hi = max(ay, by) - tol
                if lo <= py <= hi:
                    return True
    return False


def _find_safe_placement(
    lib_sym_raw: list,
    x: float,
    y: float,
    rotation: int,
    wires: list[tuple[float, float, float, float]],
) -> tuple[float, float]:
    """Return the nearest 2.54 mm grid position to (x, y) where no pin of the
    placed symbol lands on any existing wire (interior or endpoint).

    Expands outward in Chebyshev shells of 1–5 grid steps (up to 12.7 mm).
    Returns the original coordinates unchanged if no conflict exists or if no
    conflict-free position is found within the search radius.
    """

    def _conflicts(cx: float, cy: float) -> bool:
        return any(
            _pin_on_wire(px, py, wires, _PLACE_TOL)
            for px, py in _lib_pins_world(lib_sym_raw, cx, cy, rotation)
        )

    if not _conflicts(x, y):
        return x, y

    for shell in range(1, 6):
        candidates: list[tuple[float, float]] = [
            (x + dx * _PLACE_GRID, y + dy * _PLACE_GRID)
            for dx in range(-shell, shell + 1)
            for dy in range(-shell, shell + 1)
            if max(abs(dx), abs(dy)) == shell
        ]
        candidates.sort(key=lambda p: (p[0] - x) ** 2 + (p[1] - y) ** 2)
        for cx, cy in candidates:
            if not _conflicts(cx, cy):
                return cx, cy

    return x, y


def _do_add_symbol(
    schematic_path: str,
    library_name: str,
    symbol_name: str,
    x: float,
    y: float,
    rotation: int,
    value: str | None,
    fields_autoplaced: bool,
) -> dict[str, Any]:
    """Core implementation of ``add_symbol_to_schematic``.

    Validates inputs, opens the schematic, injects the lib symbol if needed,
    inserts one placed instance per electrical unit, writes the file (with a
    .bak backup) and returns a result dict including the world-space
    ``body_bbox``.
    """
    if not schematic_path.endswith(".kicad_sch"):
        return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
    if not os.path.isfile(schematic_path):
        return {"error": f"Schematic file not found: {schematic_path!r}"}
    if not math.isfinite(x) or not math.isfinite(y):
        return {"error": f"Coordinates must be finite numbers (got x={x}, y={y})"}
    if rotation not in (0, 90, 180, 270):
        return {"error": f"rotation must be 0, 90, 180, or 270 (got {rotation})"}

    x = _align_to_grid(x)
    y = _align_to_grid(y)
    try:
        table_name = library_name.split("/")[0]
        lib_id_str = f"{table_name}:{symbol_name}"
        effective_value = value or symbol_name

        mgr = _get_index_manager(schematic_path)
        lib_rec = mgr.get_library_by_name(library_name)
        if lib_rec is None:
            return {
                "error": (
                    f"Library '{library_name}' not found in the index"
                    f"{_not_found_scope(schematic_path, hint=False)} "
                    "Verify the library name is correct."
                )
            }

        sym_rec = mgr.get_symbol(library_name, symbol_name)
        if sym_rec is None:
            return {
                "error": (
                    f"Symbol '{symbol_name}' not found in library "
                    f"'{library_name}'{_not_found_scope(schematic_path, hint=False)} "
                    "Verify the symbol name."
                )
            }

        try:
            lib_sym_raw = extract_lib_symbol_raw(
                lib_rec.file_path,
                sym_rec.file_index,
                symbol_name,
                lib_rec.mtime,
                lib_rec.file_size,
            )
        except Exception as exc:
            return {"error": f"Failed to extract lib symbol: {exc}"}

        # Expand (extends ...) symbols into self-contained definitions so that
        # the injected lib_symbol has full geometry and pin sub-symbols.
        # Fields the merge has to drop are reported in the tool response.
        warnings: list[str] = []
        lib_sym_raw = _resolve_extends_symbol(
            lib_sym_raw,
            library_name,
            project_path=schematic_path,
            warnings=warnings,
        )

        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        sch_uuid_obj = getattr(sch, "uuid", None)
        if sch_uuid_obj is not None:
            sch_uuid = str(sch_uuid_obj.value).lstrip("/")
        else:
            sch_uuid = str(uuid.uuid4())

        try:
            if lib_id_str not in sch.lib_symbols:
                _add_lib_symbol(sch.lib_symbols, lib_sym_raw, table_name)
        except Exception as exc:
            return {"error": f"Failed to inject lib symbol: {exc}"}

        unit_count = _get_unit_count(lib_sym_raw)
        prefix = "U"
        for child in lib_sym_raw[2:]:
            if (
                isinstance(child, list)
                and len(child) >= 3
                and isinstance(child[0], sexpdata.Symbol)
                and child[0].value() == "property"
                and child[1] == "Reference"
            ):
                prefix = child[2] if isinstance(child[2], str) else "U"
                break
        reference = _next_reference(sch, prefix, schematic_path=schematic_path)

        project = (
            project_name(schematic_path) or os.path.splitext(os.path.basename(schematic_path))[0]
        )

        # Collect existing wires and adjust placement if any pin would land
        # on a wire interior or endpoint.
        existing_wires: list[tuple[float, float, float, float]] = []
        try:
            for w in sch.wire:
                existing_wires.append(
                    (
                        float(w.start.value[0]),
                        float(w.start.value[1]),
                        float(w.end.value[0]),
                        float(w.end.value[1]),
                    )
                )
        except AttributeError:
            pass
        original_x, original_y = x, y
        x, y = _find_safe_placement(lib_sym_raw, x, y, rotation, existing_wires)

        placements: list[tuple[int, float, float, int, str | None]] = []
        for unit in range(1, unit_count + 1):
            unit_y = y + (unit - 1) * 10.0
            placed_raw = _build_placed_symbol(
                lib_id_str,
                x,
                unit_y,
                rotation,
                unit,
                reference,
                effective_value,
                sch_uuid,
                project,
                lib_sym_raw,
                fields_autoplaced=fields_autoplaced,
            )
            sch.new_from_list(placed_raw)
            placements.append((unit, x, unit_y, rotation, None))

        try:
            save_schematic(schematic_path, sch)
        except Exception as exc:
            return {"error": f"Failed to save schematic: {exc}"}

        body_bbox = _placed_world_bbox(lib_sym_raw, placements)

        result: dict[str, Any] = {
            "success": True,
            "reference_assigned": reference,
            "lib_id": lib_id_str,
            "units_added": unit_count,
            "position": {"x": x, "y": y},
            "position_adjusted": x != original_x or y != original_y,
            "body_bbox": body_bbox,
            "warnings": warnings,
            "file_modified": schematic_path,
            "backup_path": schematic_path + ".bak",
        }
        return result
    except Exception as exc:
        log.exception("Unexpected error in _do_add_symbol")
        return {"error": str(exc), "success": False}


def _placed_world_bbox(
    lib_sym_raw: list,
    placements: list[tuple[int, float, float, int, str | None]],
    style: int = 1,
) -> dict | None:
    """Compute the world-space body bbox covering one or more placed units.

    Each placement is ``(unit, x, y, rotation_deg, mirror)`` where mirror is
    ``"x"``, ``"y"`` or ``None``. *style* selects the library body style
    (``1`` = normal, ``2`` = De Morgan). Returns a
    ``{min_x, min_y, max_x, max_y, width, height}`` dict in mm with +Y down,
    or ``None`` if the lib symbol has no drawable geometry.
    """
    try:
        unit_bbs = compute_unit_bboxes(lib_sym_raw, style=style)
    except Exception:
        return None
    if not unit_bbs:
        return None
    world_bbs: list[BBox] = []
    for unit, sx, sy, rot, mirror in placements:
        lib_bb = unit_bbs.get(unit) or unit_bbs.get(1)
        if lib_bb is None:
            continue
        world_bbs.append(lib_bbox_to_world(lib_bb, sx, sy, int(rot), mirror))
    merged = union_bboxes(world_bbs)
    return merged.to_dict() if merged is not None else None


def _find_project_dir(schematic_path: str) -> Path | None:
    """Find the KiCad project directory containing the owning .kicad_pro.

    Uses the canonical upward search, so a schematic in a subdirectory
    resolves to the project root.  Returns the directory Path, or None if
    no .kicad_pro is found.
    """
    project_file = find_project_file(schematic_path)
    return Path(project_file).parent if project_file is not None else None


def _find_root_schematic(schematic_path: str) -> str | None:
    """Return the root .kicad_sch path for the project containing *schematic_path*.

    Resolves the owning .kicad_pro, then looks for a .kicad_sch with the
    same stem in the project directory.  Returns None if no project or
    matching root schematic is found.
    """
    project_file = find_project_file(schematic_path)
    if project_file is None:
        return None
    root_sch = Path(project_file).with_suffix(".kicad_sch")
    return str(root_sch) if root_sch.is_file() else None


def _read_instance_reference(sym: Any) -> str | None:
    """Extract the reference from ``sym.instances``, which is KiCad's authoritative
    reference for placed symbols.  Returns ``None`` when the instances block is
    missing or unparseable.
    """
    try:
        for item in sym.instances:
            return item.path.reference.value
    except (AttributeError, TypeError, StopIteration):
        return None
    return None


def _update_instance_reference(sym: Any, new_ref: str) -> None:
    """Update ``sym.instances.path.reference`` if it exists.  This keeps the
    instances block in sync after a rename so KiCad displays the correct value.
    """
    try:
        for item in sym.instances:
            item.path.reference.value = new_ref
    except (AttributeError, TypeError):
        pass


def _collect_hierarchy_references(schematic_path: str) -> dict[str, dict[str, str]]:
    """Collect symbol references with anchor UUIDs by following the sheet hierarchy.

    Uses the ``skip`` library to parse each schematic.  ``sch.symbol``
    provides only placed symbol instances — ``lib_symbols`` template
    definitions are automatically excluded.

    For multi-unit symbols (e.g. ``U1A`` / ``U1B``) only the UUID of unit 1
    (the anchor unit) is recorded.

    Returns:
        ``{absolute_file_path: {reference_designator: anchor_uuid}}``.
    """
    root = os.path.realpath(schematic_path)
    refs_by_file: dict[str, dict[str, str]] = {}
    visited: set[str] = set()
    queue: list[str] = [root]

    while queue:
        current = queue.pop()
        if current in visited:
            continue
        visited.add(current)

        if not os.path.isfile(current):
            continue

        try:
            sch = safe_schematic(current)
        except (OSError, ValueError, RuntimeError) as e:
            log.warning("Failed to parse schematic %s: %s", current, e)
            continue

        # Collect refs from placed symbols — sch.symbol excludes lib_symbols.
        ref_to_uuid: dict[str, str] = {}
        for sym in sch.symbol:
            try:
                # Prefer instances.path.reference (KiCad's authoritative reference)
                # over property.Reference which can be stale after manual edits.
                ref = _read_instance_reference(sym)
                if ref is None:
                    ref = sym.property.Reference.value
                sym_uuid = sym.uuid.value
            except AttributeError:
                continue
            unit = getattr(getattr(sym, "unit", None), "value", 1)
            # For multi-unit symbols, keep only the anchor unit's UUID.
            if ref not in ref_to_uuid or unit == 1:
                ref_to_uuid[ref] = sym_uuid
        refs_by_file[current] = ref_to_uuid

        # Follow sheet hierarchy via skip's sheet wrapper.
        parent_dir = os.path.dirname(current)
        raw_sheets = getattr(sch, "sheet", None)
        for s in _normalize_collection(raw_sheets):
            info = _sheet_dict_from_wrapper(s)
            sheet_file = info.get("sheet_file")
            if sheet_file:
                if not os.path.isabs(sheet_file):
                    sheet_file = os.path.join(parent_dir, sheet_file)
                child_real = os.path.realpath(sheet_file)
                if child_real not in visited:
                    queue.append(child_real)

    return refs_by_file


def _next_reference(sch: Any, prefix: str, schematic_path: str | None = None) -> str:
    """Auto-assign the next available reference designator for a given prefix.

    Scans ``sch.symbol`` for references that start with *prefix* followed by
    digits, finds the maximum integer suffix, and returns ``prefix + (max+1)``.
    When *schematic_path* is provided, also scans all ``*.kicad_sch`` files
    under the project directory to avoid conflicts across sub-sheets.

    Returns ``prefix + "1"`` if no existing references match.
    """
    suffix_re = re.compile(r"^" + re.escape(prefix) + r"(\d+)$")
    max_n = 0

    # Scan the current schematic's symbols first.
    try:
        for sym in sch.symbol:
            try:
                ref_val = _read_instance_reference(sym) or sym.property.Reference.value
                m = suffix_re.match(ref_val)
                if m:
                    max_n = max(max_n, int(m.group(1)))
            except AttributeError:
                continue
    except AttributeError:
        pass

    # Also scan all schematics reachable from the project root hierarchy.
    if schematic_path is not None:
        root_sch = _find_root_schematic(schematic_path)
        if root_sch is not None:
            hierarchy = _collect_hierarchy_references(root_sch)
        else:
            hierarchy = {}
        for file_path, ref_set in hierarchy.items():
            # Skip the current file — we already scanned its refs above.
            if os.path.normpath(file_path) == os.path.normpath(schematic_path):
                continue
            for ref_str in ref_set.keys():
                m = suffix_re.match(ref_str)
                if m:
                    max_n = max(max_n, int(m.group(1)))

    return f"{prefix}{max_n + 1}"


def _get_unit_count(lib_sym_raw: list) -> int:
    """
    Count the number of electrical units in a lib symbol raw S-expression.

    Sub-symbol names follow the pattern "SYMNAME_N_M" where N is the unit
    number (1-based) and M is the body style.  Unit 0 is decorative/shared
    and is excluded from the count.

    Returns at least 1.
    """
    sym_name = lib_sym_raw[1]  # e.g. "R" or "TL072"
    prefix = sym_name + "_"
    units: set[int] = set()

    for child in lib_sym_raw[2:]:
        if not (
            isinstance(child, list)
            and len(child) >= 2
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "symbol"
        ):
            continue
        sub_name = child[1]
        if not sub_name.startswith(prefix):
            continue
        rest = sub_name[len(prefix) :]  # e.g. "1_1" or "0_1"
        parts = rest.split("_")
        if len(parts) >= 2:
            try:
                unit_n = int(parts[0])
                if unit_n >= 1:
                    units.add(unit_n)
            except ValueError:
                pass

    return max(len(units), 1)


def _collect_lib_properties(lib_sym_raw: list) -> list[list]:
    """
    Return the direct (property ...) children of a lib symbol raw list.
    Each entry is the raw sexpdata list for that property.
    """
    props = []
    for child in lib_sym_raw[2:]:
        if (
            isinstance(child, list)
            and len(child) >= 2
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "property"
        ):
            props.append(child)
    return props


def _collect_unit_pin_numbers(lib_sym_raw: list, unit: int) -> list[str]:
    """
    Collect pin number strings for the given unit from a lib symbol raw list.

    Pins live under sub-symbols named "SYMNAME_UNIT_STYLE" or "SYMNAME_0_STYLE"
    (shared decorative unit).  Only pins from the requested unit are returned.
    """
    sym_name = lib_sym_raw[1]
    prefix = sym_name + "_"
    pin_numbers: list[str] = []

    for child in lib_sym_raw[2:]:
        if not (
            isinstance(child, list)
            and len(child) >= 2
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "symbol"
        ):
            continue
        sub_name = child[1]
        if not sub_name.startswith(prefix):
            continue
        rest = sub_name[len(prefix) :]
        parts = rest.split("_")
        if len(parts) < 2:
            continue
        try:
            sub_unit = int(parts[0])
        except ValueError:
            continue
        # Include pins from the requested unit AND the shared unit (0).
        if sub_unit != unit and sub_unit != 0:
            continue

        # Crawl sub-symbol children for (pin ...) entries.
        for pin_entry in child[2:]:
            if not (
                isinstance(pin_entry, list)
                and len(pin_entry) >= 1
                and isinstance(pin_entry[0], sexpdata.Symbol)
                and pin_entry[0].value() == "pin"
            ):
                continue
            # Find (number "N" ...) child.
            for pin_child in pin_entry[1:]:
                if (
                    isinstance(pin_child, list)
                    and len(pin_child) >= 2
                    and isinstance(pin_child[0], sexpdata.Symbol)
                    and pin_child[0].value() == "number"
                ):
                    pin_numbers.append(str(pin_child[1]))
                    break

    return pin_numbers


class _ParsedLibProperty(NamedTuple):
    """Content of a library ``(property ...)`` node."""

    is_private: bool
    name: str
    value: str
    tail: list


def _property_atom_text(atom: object) -> str | None:
    """Return the text of a property name/value atom, or ``None`` if not an atom."""
    if isinstance(atom, sexpdata.Symbol):
        return atom.value()
    if isinstance(atom, str):
        return atom
    if isinstance(atom, (int, float)):
        return str(atom)
    return None


# Diagnostic size budgets.  A malformed node can embed an arbitrarily large
# atom, and the rendered text is copied into both the server log and the tool
# response, so every part is bounded.  The three caps keep the longest merged
# warning well under the 400-character bound the tests assert.
_MAX_PROPERTY_NODE_REPR = 200  # whole node rendering
_MAX_PROPERTY_ATOM_TEXT = 120  # one atom inside that rendering
_MAX_PROPERTY_NAME_TEXT = 64  # property-name label prefixed to the message


def _bound_text(text: str, limit: int) -> str:
    """Cap *text* at *limit* characters, marking the cut explicitly.

    The marker records the original length, so a truncated diagnostic stays
    distinguishable from a genuinely short one.
    """
    if len(text) <= limit:
        return text
    suffix = f"... ({len(text)} chars)"
    return text[: limit - len(suffix)] + suffix


def _bounded_node_view(value: object) -> object:
    """Return a display view of a property node with oversized atoms cut short.

    Atoms are shortened *before* the node is repr-ed: repr-ing a 200 KB string
    only to slice the result copies the whole string for nothing.  Lists and
    symbols are rebuilt around the shortened leaves, so the node keeps its
    shape while its ``repr`` stays cheap.
    """
    if isinstance(value, str):
        return _bound_text(value, _MAX_PROPERTY_ATOM_TEXT)
    if isinstance(value, sexpdata.Symbol):
        text = value.value()
        if isinstance(text, str):
            return sexpdata.Symbol(_bound_text(text, _MAX_PROPERTY_ATOM_TEXT))
        return value
    if isinstance(value, list):
        return [_bounded_node_view(child) for child in value]
    return value


def _format_property_node(node: object) -> str:
    """Render a malformed property node for an error message, bounded in size.

    The message is copied into both the server log and the tool response, and
    a malformed node can embed an arbitrarily large atom (e.g. a multi-megabyte
    value in a hand-edited library), so the node is rendered through
    ``_bounded_node_view`` and capped again for nested-node safety.  Identifying
    fields such as the property name are kept outside this rendering.
    """
    return _bound_text(repr(_bounded_node_view(node)), _MAX_PROPERTY_NODE_REPR)


def _parse_lib_property(prop_raw: list) -> _ParsedLibProperty:
    """Parse a library ``(property ...)`` node using KiCad's field grammar.

    KiCad's grammar is ``(property [private] <name> <value> <child>*)``:
    ``private`` is the optional literal marker token, the name and value are
    atoms (quoted strings or bare symbols), and the remaining children are
    positional/effects nodes.  Raises ``ValueError`` for shapes that do not
    match (including an empty name or a non-list atom after the value), so a
    malformed node cannot silently shift name/value extraction.
    """
    if (
        not isinstance(prop_raw, list)
        or not prop_raw
        or not isinstance(prop_raw[0], sexpdata.Symbol)
        or prop_raw[0].value() != "property"
    ):
        raise ValueError(
            f"Malformed property node (not a property): {_format_property_node(prop_raw)}"
        )
    if len(prop_raw) < 2:
        raise ValueError(
            f"Malformed property node (missing name/value): {_format_property_node(prop_raw)}"
        )

    index = 1
    is_private = False
    marker = prop_raw[index]
    if isinstance(marker, sexpdata.Symbol) and marker.value() == "private":
        is_private = True
        index += 1

    if len(prop_raw) < index + 2:
        raise ValueError(
            f"Malformed property node (missing name/value): {_format_property_node(prop_raw)}"
        )

    name = _property_atom_text(prop_raw[index])
    value = _property_atom_text(prop_raw[index + 1])
    if name is None or value is None:
        raise ValueError(
            f"Malformed property node (name/value not atoms): {_format_property_node(prop_raw)}"
        )
    if not name:
        raise ValueError(f"Malformed property node (empty name): {_format_property_node(prop_raw)}")

    tail = list(prop_raw[index + 2 :])
    for child in tail:
        if not isinstance(child, list):
            raise ValueError(
                "Malformed property node (unexpected atom after value): "
                f"{_format_property_node(prop_raw)}"
            )

    return _ParsedLibProperty(is_private, name, value, tail)


def _get_property_at(prop_children: list) -> tuple[float, float, int]:
    """
    Extract the (at x y rot) from a property's tail child nodes.
    Returns (0.0, 0.0, 0) if not found.
    """
    for child in prop_children:
        if (
            isinstance(child, list)
            and len(child) >= 3
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "at"
        ):
            try:
                px = float(child[1])
                py = float(child[2])
                rot = int(child[3]) if len(child) >= 4 else 0
                return px, py, rot
            except (ValueError, TypeError):
                pass
    return 0.0, 0.0, 0


# KiCad keeps Reference/Value horizontal and places them above the symbol
# body at every placement rotation.  FIELD_GAP is calibrated against KiCad 10's
# field auto-placer on a real 78-symbol project: Reference sits 2.6 mm above
# the top edge of the pin-inclusive world bbox, and Value sits 2.4 mm below
# Reference.  Both constants live here so future calibration stays in one place.
FIELD_GAP: float = 2.6
_FIELD_VALUE_PITCH: float = 2.4

# Properties that are conventionally visible on the schematic canvas.
# Footprint, Datasheet, Description, and all custom properties (MPN,
# Manufacturer, LCSC, etc.) are hidden by KiCad convention on placed
# symbols and should have (hide yes) injected when added as new properties.
_STANDARD_VISIBLE_PROPERTIES: frozenset[str] = frozenset({"Reference", "Value"})


def _rotate_offset(dx: float, dy: float, angle_deg: int) -> tuple[float, float]:
    """Rotate a 2-D offset in the lib/mathematical frame (Y-up, CCW positive).

    This is *not* the schematic world frame: world coordinates are Y-down, so
    callers rotating a world-space offset must use :func:`_rotate_world_offset`.
    """
    rad = math.radians(angle_deg)
    c, s = math.cos(rad), math.sin(rad)
    return round(dx * c - dy * s, 4), round(dx * s + dy * c, 4)


def _rotate_world_offset(dx: float, dy: float, angle_deg: int) -> tuple[float, float]:
    """Rotate a world/schematic offset (Y-down) CCW on screen by *angle_deg*."""
    return _rotate_offset(dx, dy, -angle_deg)


def _placement_at_value(old_at: list, new_x: float, new_y: float, new_rot: float) -> list:
    """Build a placed symbol's ``at`` value, preserving an unchanged angle atom.

    Keeping ``old_at[2]`` verbatim avoids rewriting ``90`` as ``90.0`` (or
    re-adding an omitted zero angle) when the rotation did not change.
    """
    old_rot = float(old_at[2]) if len(old_at) > 2 else 0.0
    if float(new_rot) == old_rot:
        return [new_x, new_y, *old_at[2:]]
    return [new_x, new_y, new_rot]


def _build_property(
    name: str,
    value: str,
    abs_x: float,
    abs_y: float,
    rot: int,
    hide: bool = False,
    justify: str | None = None,
    *,
    private: bool,
) -> list:
    """Build a (property "name" "value" (at x y rot) (effects ...)) raw list.

    When *private* is True, the ``private`` marker is inserted between
    ``property`` and the name, matching KiCad's library-field grammar.  The
    ``(do_not_autoplace yes)`` opt-out is applied afterwards with
    :func:`_mark_property_do_not_autoplace`, which keeps KiCad's canonical
    child order (before ``effects``) for every property.
    """
    effects: list = [
        sexpdata.Symbol("effects"),
        [
            sexpdata.Symbol("font"),
            [sexpdata.Symbol("size"), 1.27, 1.27],
        ],
    ]
    if justify:
        effects.append([sexpdata.Symbol("justify"), sexpdata.Symbol(justify)])
    if hide:
        effects.append([sexpdata.Symbol("hide"), sexpdata.Symbol("yes")])
    node = [
        sexpdata.Symbol("property"),
    ]
    if private:
        node.append(sexpdata.Symbol("private"))
    node.extend(
        [
            name,
            value,
            [
                sexpdata.Symbol("at"),
                abs_x,
                abs_y,
                rot,
            ],
            effects,
        ]
    )
    return node


def _property_name(prop_node: list) -> str | None:
    """Return a property node's name atom as text (handles ``private``)."""
    index = 1
    if (
        len(prop_node) > 1
        and isinstance(prop_node[1], sexpdata.Symbol)
        and prop_node[1].value() == "private"
    ):
        index = 2
    if index >= len(prop_node):
        return None
    atom = prop_node[index]
    return atom.value() if isinstance(atom, sexpdata.Symbol) else str(atom)


def _property_node_by_name(sym_raw: list, name: str) -> list | None:
    """Return the direct ``(property ...)`` child of *sym_raw* named *name*.

    Placed symbols always store the name as the first atom after the tag;
    library properties may carry a literal ``private`` marker before it.
    """
    for child in sym_raw:
        if not (
            isinstance(child, list)
            and len(child) >= 2
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "property"
        ):
            continue
        if _property_name(child) == name:
            return child
    return None


def _set_property_at(prop_node: list, x: float, y: float, rotation: int = 0) -> None:
    """Set a property node's ``(at x y rotation)`` child in place."""
    for sub in prop_node[2:]:
        if (
            isinstance(sub, list)
            and len(sub) >= 3
            and isinstance(sub[0], sexpdata.Symbol)
            and sub[0].value() == "at"
        ):
            sub[1] = round(float(x), 4)
            sub[2] = round(float(y), 4)
            if len(sub) > 3:
                sub[3] = rotation
            else:
                sub.append(rotation)
            return
    # No `(at ...)` node: field grammar puts it after the name and value atoms
    # (and the optional `private` marker).
    prefix = 3
    if isinstance(prop_node[1], sexpdata.Symbol) and prop_node[1].value() == "private":
        prefix = 4
    prop_node.insert(
        prefix, [sexpdata.Symbol("at"), round(float(x), 4), round(float(y), 4), rotation]
    )


def _clear_property_horizontal_justify(prop_node: list) -> None:
    """Drop ``left``/``right`` from a property's ``(justify ...)`` flags.

    KiCad's auto-placed Reference/Value are horizontally centred, which the
    file expresses by omitting the horizontal flag.  Vertical flags (and
    ``mirror``) are preserved.
    """
    for sub in prop_node:
        if not (
            isinstance(sub, list)
            and len(sub) >= 2
            and isinstance(sub[0], sexpdata.Symbol)
            and sub[0].value() == "effects"
        ):
            continue
        for index, effect in enumerate(sub):
            if not (
                isinstance(effect, list)
                and len(effect) >= 1
                and isinstance(effect[0], sexpdata.Symbol)
                and effect[0].value() == "justify"
            ):
                continue
            kept = [
                token
                for token in effect[1:]
                if not (isinstance(token, sexpdata.Symbol) and token.value() in ("left", "right"))
            ]
            if kept:
                effect[:] = [effect[0], *kept]
            else:
                del sub[index]
            return


# Flags KiCad accepts inside a property's ``(justify ...)`` node.  A missing
# horizontal (left/right) or vertical (top/bottom) flag means "centred" on
# that axis, so ``(justify ...)`` absent is fully centred.
_PROPERTY_JUSTIFY_FLAGS: frozenset[str] = frozenset({"left", "right", "top", "bottom"})
# Non-alignment tokens KiCad stores in the same node (``mirror`` is the only
# current spelling).  They are preserved verbatim across a write and may be
# passed through unchanged by callers replaying ``get_symbol_text`` output.
_PROPERTY_JUSTIFY_PASSTHROUGH: frozenset[str] = frozenset({"mirror"})
_PROPERTY_JUSTIFY_ALLOWED: frozenset[str] = _PROPERTY_JUSTIFY_FLAGS | _PROPERTY_JUSTIFY_PASSTHROUGH

# set_symbol_text item grammar.  ``property_name`` is mandatory (no default):
# the tool edits an existing property's text-field geometry by name.
_SYMBOL_TEXT_ITEM_KEYS: frozenset[str] = frozenset(
    {
        "reference",
        "property_name",
        "x",
        "y",
        "relative_x",
        "relative_y",
        "rotation_deg",
        "justify",
        "visible",
    }
)
_SYMBOL_TEXT_GEOMETRY_KEYS: frozenset[str] = _SYMBOL_TEXT_ITEM_KEYS - {
    "reference",
    "property_name",
}
_SYMBOL_TEXT_COORDINATE_KEYS: frozenset[str] = frozenset({"x", "y", "relative_x", "relative_y"})


def _property_child(prop_node: list, tag: str) -> list | None:
    """Return the first direct ``(tag ...)`` child of a property node."""
    for child in prop_node:
        if (
            isinstance(child, list)
            and len(child) >= 1
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == tag
        ):
            return child
    return None


# The order KiCad emits a property's list children.  ``effects`` always comes
# last; a property-level ``hide`` sits directly after ``at``.
_PROPERTY_CHILD_ORDER: tuple[str, ...] = (
    "at",
    "hide",
    "show_name",
    "do_not_autoplace",
    "effects",
)


def _property_child_rank(child: object) -> int | None:
    """Return a property child's rank in ``_PROPERTY_CHILD_ORDER``, if known."""
    if not (isinstance(child, list) and child and isinstance(child[0], sexpdata.Symbol)):
        return None
    try:
        return _PROPERTY_CHILD_ORDER.index(child[0].value())
    except ValueError:
        return None


def _insert_property_child(prop_node: list, node: list, tag: str) -> None:
    """Insert *node* into *prop_node* keeping KiCad's child order.

    The new child is placed before the first known child with a later rank
    (``at``, ``hide``, ``show_name``, ``do_not_autoplace``, ``effects``) and
    appended when no such child exists.  Unknown children are skipped and
    never reordered.
    """
    rank = _PROPERTY_CHILD_ORDER.index(tag)
    for index, child in enumerate(prop_node):
        child_rank = _property_child_rank(child)
        if child_rank is not None and child_rank > rank:
            prop_node.insert(index, node)
            return
    prop_node.append(node)


def _ensure_property_effects(prop_node: list) -> list:
    """Return the property's ``(effects ...)`` child, creating a minimal one.

    KiCad's field grammar order is name, value, ``at``, ``hide``,
    ``show_name``, ``do_not_autoplace``, ``effects``; a missing effects node
    is therefore appended last, with the default 1.27 mm font so justify
    flags have a home.
    """
    effects = _property_child(prop_node, "effects")
    if effects is not None:
        return effects
    effects = [
        sexpdata.Symbol("effects"),
        [sexpdata.Symbol("font"), [sexpdata.Symbol("size"), 1.27, 1.27]],
    ]
    _insert_property_child(prop_node, effects, "effects")
    return effects


def _set_property_justify(prop_node: list, flags: list[str]) -> None:
    """Write a property's ``(justify ...)`` atoms; ``[]`` removes alignment.

    Flags are stored as bare sexpdata symbols (``(justify left)``), never as
    strings or nested lists.  An empty list means "fully centred" for the
    alignment axes, which the file expresses by omitting the node.  Tokens
    outside ``left``/``right``/``top``/``bottom`` (e.g. ``mirror``) already
    present are preserved after the requested flags, so a justify write never
    drops a mirrored field's ``mirror`` token.
    """
    effects = _property_child(prop_node, "effects")
    if effects is None:
        if not flags:
            return
        effects = _ensure_property_effects(prop_node)
    for index, child in enumerate(effects):
        if (
            isinstance(child, list)
            and len(child) >= 1
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "justify"
        ):
            preserved = [
                token
                for token in child[1:]
                if not (
                    isinstance(token, sexpdata.Symbol) and token.value() in _PROPERTY_JUSTIFY_FLAGS
                )
            ]
            requested = set(flags)
            preserved = [
                token
                for token in preserved
                if not (isinstance(token, sexpdata.Symbol) and token.value() in requested)
            ]
            if flags or preserved:
                child[:] = [
                    sexpdata.Symbol("justify"),
                    *(sexpdata.Symbol(flag) for flag in flags),
                    *preserved,
                ]
            else:
                del effects[index]
            return
    if not flags:
        return
    justify = [sexpdata.Symbol("justify"), *(sexpdata.Symbol(flag) for flag in flags)]
    font_index = next(
        (
            index
            for index, child in enumerate(effects)
            if isinstance(child, list)
            and len(child) >= 1
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "font"
        ),
        None,
    )
    if font_index is None:
        effects.insert(1, justify)
    else:
        effects.insert(font_index + 1, justify)


def _property_justify_flags(prop_node: list) -> list[str]:
    """Return a property's ``(justify ...)`` flag texts (``[]`` when absent)."""
    effects = _property_child(prop_node, "effects")
    if effects is None:
        return []
    justify = _property_child(effects, "justify")
    if justify is None:
        return []
    return [atom.value() for atom in justify[1:] if isinstance(atom, sexpdata.Symbol)]


def _clear_property_hide(prop_node: list) -> None:
    """Remove every ``(hide ...)`` marker from a property node.

    KiCad 10 writes the marker as a direct property child, KiCad 8/9 put it
    inside ``(effects ...)``; both spellings are cleared so the property has
    exactly one visibility state.
    """
    for parent in (prop_node, _property_child(prop_node, "effects")):
        if parent is None:
            continue
        for index in range(len(parent) - 1, 0, -1):
            child = parent[index]
            if (
                isinstance(child, list)
                and len(child) >= 1
                and isinstance(child[0], sexpdata.Symbol)
                and child[0].value() == "hide"
            ):
                del parent[index]


def _set_property_visible(prop_node: list, visible: bool) -> None:
    """Write property-level ``(hide yes)``; remove hide for ``visible=True``.

    KiCad 10 emits the marker directly on the property, immediately after
    ``(at ...)`` and before ``(show_name ...)``/``(do_not_autoplace ...)``/
    ``(effects ...)``.  Older files spell it inside ``(effects ...)``; either
    spelling is removed first so both can be cleared by ``visible=True``.
    """
    _clear_property_hide(prop_node)
    if visible:
        return
    _insert_property_child(prop_node, [sexpdata.Symbol("hide"), sexpdata.Symbol("yes")], "hide")


def _property_visible(prop_node: list) -> bool:
    """Return a property's visibility (a missing hide marker means visible)."""
    if _flag_is_set(_property_child(prop_node, "hide")):
        return False
    effects = _property_child(prop_node, "effects")
    if effects is not None and _flag_is_set(_property_child(effects, "hide")):
        return False
    return True


def _property_do_not_autoplace(prop_node: list) -> bool:
    """True when the field opted out of KiCad's auto-placer."""
    return _flag_is_set(_property_child(prop_node, "do_not_autoplace"))


def _mark_property_do_not_autoplace(prop_node: list) -> None:
    """Set ``(do_not_autoplace yes)`` on a property, updating an existing node.

    An absent node is inserted before ``(effects ...)`` (KiCad's field order)
    rather than appended after it; an existing ``(do_not_autoplace no)`` is
    flipped in place rather than duplicated, and moved before ``effects`` if
    it was emitted after it.
    """
    node = _property_child(prop_node, "do_not_autoplace")
    if node is None:
        _insert_property_child(
            prop_node,
            [sexpdata.Symbol("do_not_autoplace"), sexpdata.Symbol("yes")],
            "do_not_autoplace",
        )
        return
    if len(node) > 1:
        node[1] = sexpdata.Symbol("yes")
    else:
        node.append(sexpdata.Symbol("yes"))
    effects = _property_child(prop_node, "effects")
    if effects is not None and prop_node.index(node) > prop_node.index(effects):
        prop_node.remove(node)
        _insert_property_child(prop_node, node, "do_not_autoplace")


def _write_property_geometry(
    prop_node: list,
    geometry: dict[str, Any],
    anchor: tuple[float, float],
) -> None:
    """Apply a ``set_symbol_text`` item's geometry keys to one property.

    *anchor* is the placed unit's own ``(at x y)``; ``relative_x`` /
    ``relative_y`` are resolved against it (``world = anchor + offset``), so
    every unit of a multi-unit symbol keeps its own world position.  Axes not
    named in *geometry* (and ``rotation_deg`` when omitted) keep their current
    values.  ``rotation_deg`` is rounded to an int and normalized to
    ``[0, 360)``.  A coordinate write (``x``/``y``/``relative_x``/
    ``relative_y``/``rotation_deg``) marks the property
    ``(do_not_autoplace yes)`` so KiCad's field auto-placer and this module's
    ``_place_symbol_fields`` leave the hand-placed field alone; a
    ``justify``-only or ``visible``-only write does not pin the field.
    """
    coordinate_write = any(
        key in geometry for key in ("x", "y", "relative_x", "relative_y", "rotation_deg")
    )
    if coordinate_write:
        if _property_child(prop_node, "at") is None:
            x, y, rot = float(anchor[0]), float(anchor[1]), 0
        else:
            x, y, rot = _get_property_at(prop_node)
        if "x" in geometry:
            x = float(geometry["x"])
        elif "relative_x" in geometry:
            x = float(anchor[0]) + float(geometry["relative_x"])
        if "y" in geometry:
            y = float(geometry["y"])
        elif "relative_y" in geometry:
            y = float(anchor[1]) + float(geometry["relative_y"])
        if "rotation_deg" in geometry:
            rot = int(round(float(geometry["rotation_deg"]))) % 360
        _set_property_at(prop_node, x, y, rot)
    if "justify" in geometry:
        _set_property_justify(prop_node, list(geometry["justify"]))
    if "visible" in geometry:
        _set_property_visible(prop_node, bool(geometry["visible"]))
    if coordinate_write:
        _mark_property_do_not_autoplace(prop_node)


def _property_value_text(prop_node: list) -> str:
    """Return a property node's value atom as text (handles ``private``)."""
    index = 1
    if (
        len(prop_node) > 1
        and isinstance(prop_node[1], sexpdata.Symbol)
        and prop_node[1].value() == "private"
    ):
        index = 2
    index += 1
    if index >= len(prop_node):
        return ""
    atom = prop_node[index]
    return atom.value() if isinstance(atom, sexpdata.Symbol) else str(atom)


def _property_node_by_name_casefold(sym_raw: list, name: str) -> list | None:
    """Return the first property whose name matches *name* case-insensitively."""
    target = name.casefold()
    for child in sym_raw:
        if not (
            isinstance(child, list)
            and len(child) >= 2
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "property"
        ):
            continue
        child_name = _property_name(child)
        if child_name is not None and child_name.casefold() == target:
            return child
    return None


def _available_property_names(sym_raw: list) -> list[str]:
    """Return a placed symbol's property names in file order, deduplicated."""
    names: list[str] = []
    seen: set[str] = set()
    for child in sym_raw:
        if not (
            isinstance(child, list)
            and len(child) >= 2
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "property"
        ):
            continue
        name = _property_name(child)
        if name is not None and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _try_symbol_anchor(symbol: Any) -> tuple[float, float] | None:
    """Return a placed symbol's ``(at x y)`` anchor, or ``None`` when absent."""
    try:
        at_value = symbol.at.value
        return float(at_value[0]), float(at_value[1])
    except (AttributeError, IndexError, TypeError, ValueError):
        return None


def _symbol_anchor(symbol: Any) -> tuple[float, float]:
    """Return a placed symbol's ``(at x y)`` anchor, defaulting to the origin.

    This fallback is for the read side (``get_symbol_text``): a symbol
    without ``(at ...)`` is reported at the drawing origin.  Writers that
    resolve ``relative_x``/``relative_y`` must use ``_try_symbol_anchor`` and
    reject the write instead of placing near the origin.
    """
    anchor = _try_symbol_anchor(symbol)
    return anchor if anchor is not None else (0.0, 0.0)


def _symbol_unit(symbol: Any) -> int:
    """Return a placed symbol's unit number (1 when absent or unparseable)."""
    try:
        return int(symbol.unit.value)
    except (AttributeError, TypeError, ValueError):
        return 1


def _place_symbol_fields(
    sym_node: list,
    lib_sym_raw: list,
    rotation: int,
    anchor: tuple[float, float],
    unit: int = 1,
    mirror: str | None = None,
    body_style: int = 1,
) -> None:
    """Reposition Reference/Value above the rotated body.

    The fields stay horizontal (angle ``0``) at every rotation.  Reference is
    centred on the body's world-space X centre and sits ``FIELD_GAP`` above
    the body's top edge; Value is ``_FIELD_VALUE_PITCH`` below Reference.
    Both lose any horizontal ``justify`` flag so KiCad renders them centred.

    Fields carrying ``(do_not_autoplace yes)`` are left untouched: the marker
    only stops this function (and KiCad's field auto-placer) from re-deriving
    their position from the body bbox, so a hand-placed field written by
    ``set_symbol_text`` is not undone by a later autoplace pass.  It does not
    freeze such a field in absolute sheet coordinates:
    ``_reposition_symbol_fields`` translates its offset with the symbol and
    rotates that offset when the symbol rotates, preserving its position
    relative to the body.  This deliberately differs from KiCad 10.0, whose
    rotate path applies only the symbol-position delta to a suppressed field
    and therefore keeps its absolute position through a rotation; a schematic
    written here and then rotated in KiCad can place a marked field
    differently than KiCad would, and vice versa.

    *lib_sym_raw* is the library ``(symbol ...)`` node for *sym_node*'s
    ``lib_id``; *anchor* is the member's world position, *unit* selects the
    body to measure (multi-unit symbols place one body per unit), and
    *body_style* selects the normal (1) or De Morgan (2) body.
    """
    anchor_x, anchor_y = float(anchor[0]), float(anchor[1])
    bbox = _placed_world_bbox(
        lib_sym_raw,
        [(int(unit), anchor_x, anchor_y, int(round(rotation)), mirror)],
        style=body_style,
    )
    if bbox is not None:
        center_x = (float(bbox["min_x"]) + float(bbox["max_x"])) / 2.0
        body_top = float(bbox["min_y"])
    else:
        # No drawable geometry: fall back to the anchor so the labels still
        # sit above rather than at the old stale offset.
        center_x = anchor_x
        body_top = anchor_y
    ref_y = body_top - FIELD_GAP
    val_y = ref_y + _FIELD_VALUE_PITCH
    for name, field_y in (("Reference", ref_y), ("Value", val_y)):
        node = _property_node_by_name(sym_node, name)
        if node is None or _property_do_not_autoplace(node):
            continue
        _set_property_at(node, center_x, field_y, 0)
        _clear_property_horizontal_justify(node)


def _reposition_symbol_fields(
    raw_tree: list,
    *,
    old_x: float,
    old_y: float,
    old_rot: float,
    new_x: float,
    new_y: float,
    new_rot: float,
    lib_sym_raw: list,
    unit: int,
    body_style: int,
    mirror: str | None = None,
    reflow_fields: bool = True,
) -> None:
    """Move a placed symbol's fields to its new anchor and rotation.

    Every field keeps its offset from the anchor: it is translated by
    ``(new - old)`` and, when the rotation changes, rotated in the world frame
    by ``(new_rot - old_rot)``.  This is a deliberate divergence from KiCad
    10.0, whose rotate path applies only the symbol-position delta to a field
    with autoplace suppressed (``(do_not_autoplace yes)``) and therefore
    keeps that field's absolute position through a rotation; here the marker
    stops only the auto-placer, not this translate/rotate pass.  Consequently
    a schematic written here and then rotated in KiCad can place a marked
    field differently than KiCad would, and vice versa.

    Reference/Value without ``(do_not_autoplace yes)`` are instead re-placed
    from the new body bbox when *reflow_fields* is true (the default).  A
    marked Reference/Value is hand-placed, so it participates in the
    translate/rotate pass like every other marked property; the marker only
    keeps ``_place_symbol_fields`` from re-deriving its position.  With
    *reflow_fields* false every field, Reference/Value included, is
    translated by the delta.
    """
    rotation_delta = (float(new_rot) - float(old_rot)) % 360.0
    for child in raw_tree:
        if not (
            isinstance(child, list)
            and len(child) >= 2
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "property"
        ):
            continue
        prop_name = _property_name(child)
        if (
            reflow_fields
            and prop_name in ("Reference", "Value")
            and not _property_do_not_autoplace(child)
        ):
            continue
        for sub in child[2:]:
            if (
                isinstance(sub, list)
                and len(sub) >= 3
                and isinstance(sub[0], sexpdata.Symbol)
                and sub[0].value() == "at"
            ):
                rel_x = float(sub[1]) - float(old_x)
                rel_y = float(sub[2]) - float(old_y)
                if rotation_delta:
                    rx, ry = _rotate_world_offset(rel_x, rel_y, rotation_delta)
                else:
                    rx, ry = rel_x, rel_y
                sub[1] = round(float(new_x) + rx, 4)
                sub[2] = round(float(new_y) + ry, 4)
                break
    if reflow_fields:
        _place_symbol_fields(
            raw_tree,
            lib_sym_raw,
            int(round(float(new_rot))),
            (float(new_x), float(new_y)),
            unit,
            mirror,
            body_style,
        )


def _build_placed_symbol(
    lib_id_str: str,
    x: float,
    y: float,
    rotation: int,
    unit: int,
    reference: str,
    value: str,
    sch_uuid: str,
    project_name: str,
    lib_sym_raw: list,
    fields_autoplaced: bool = True,
    body_style: int = 1,
) -> list:
    """
    Build the raw sexpdata list for one placed (symbol ...) entry.

    Parameters
    ----------
    lib_id_str   : qualified lib_id e.g. "Device:R"
    x, y         : placement position in mm
    rotation     : rotation in degrees (0/90/180/270)
    unit         : unit number (1-based)
    reference    : reference designator string e.g. "R5"
    value        : value string e.g. "10k"
    sch_uuid     : schematic top-level UUID (without leading "/")
    project_name : project name from .kicad_pro stem
    lib_sym_raw  : raw lib symbol list from extract_lib_symbol_raw()
    body_style   : library body style (1 = normal, 2 = De Morgan)
    """
    sym_uuid = str(uuid.uuid4())

    # Collect library properties and build the Reference / Value entries first,
    # then the remaining properties.
    lib_props = _collect_lib_properties(lib_sym_raw)

    # Collect extra properties (Footprint, Datasheet, Description …),
    # rotating their library-relative offsets by the placement rotation.
    extra_props: list[list] = []
    for prop in lib_props:
        parsed = _parse_lib_property(prop)
        pname = parsed.name
        if pname in (
            "Reference",
            "Value",
            "ki_keywords",
            "ki_fp_filters",
            "ki_description",
        ):
            continue
        prop_x, prop_y, prop_rot = _get_property_at(parsed.tail)
        world_x, world_y = lib_point_to_world(prop_x, prop_y, x, y, rotation)
        extra_props.append(
            _build_property(
                pname,
                parsed.value,
                world_x,
                world_y,
                prop_rot,
                hide=parsed.is_private or (pname not in _STANDARD_VISIBLE_PROPERTIES),
                private=parsed.is_private,
            )
        )

    # Collect pin numbers for this unit.
    pin_numbers = _collect_unit_pin_numbers(lib_sym_raw, unit)

    # Build the placed symbol list.
    entry: list = [
        sexpdata.Symbol("symbol"),
        [sexpdata.Symbol("lib_id"), lib_id_str],
        [sexpdata.Symbol("at"), x, y, rotation],
        [sexpdata.Symbol("unit"), unit],
        *([[sexpdata.Symbol("body_style"), body_style]] if body_style != 1 else []),
        [sexpdata.Symbol("exclude_from_sim"), sexpdata.Symbol("no")],
        [sexpdata.Symbol("in_bom"), sexpdata.Symbol("yes")],
        [sexpdata.Symbol("on_board"), sexpdata.Symbol("yes")],
        [sexpdata.Symbol("dnp"), sexpdata.Symbol("no")],
        *(
            [[sexpdata.Symbol("fields_autoplaced"), sexpdata.Symbol("yes")]]
            if fields_autoplaced
            else []
        ),
        [sexpdata.Symbol("uuid"), sym_uuid],
        _build_property(
            "Reference",
            reference,
            x,
            y,
            0,
            hide=reference.startswith("#"),
            private=False,
        ),
        _build_property(
            "Value",
            value,
            x,
            y,
            0,
            private=False,
        ),
    ]

    for prop in extra_props:
        entry.append(prop)

    for pin_num in pin_numbers:
        entry.append(
            [
                sexpdata.Symbol("pin"),
                pin_num,
                [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
            ]
        )

    # instances block.
    entry.append(
        [
            sexpdata.Symbol("instances"),
            [
                sexpdata.Symbol("project"),
                project_name,
                [
                    sexpdata.Symbol("path"),
                    f"/{sch_uuid}",
                    [sexpdata.Symbol("reference"), reference],
                    [sexpdata.Symbol("unit"), unit],
                ],
            ],
        ]
    )

    # Position Reference/Value from the rotated body bbox rather than a
    # constant offset; KiCad keeps the text horizontal and centred above the
    # body at every placement rotation.  The (do_not_autoplace yes) opt-out is
    # attached *after* this pass: it tells later autoplace passes to leave the
    # fields alone, and must not suppress their initial placement.  Applying it
    # to every property (not just Reference/Value) keeps KiCad's canonical
    # child order -- (at ...) (do_not_autoplace ...) (effects ...) -- for all
    # of them, including library-supplied fields.
    _place_symbol_fields(entry, lib_sym_raw, rotation, (x, y), unit, body_style=body_style)
    if not fields_autoplaced:
        for child in entry:
            if (
                isinstance(child, list)
                and len(child) >= 2
                and isinstance(child[0], sexpdata.Symbol)
                and child[0].value() == "property"
            ):
                _mark_property_do_not_autoplace(child)

    return entry


def _find_property_by_name(sym: Any, name: str) -> Any | None:
    """Return the first property on *sym* whose raw name matches *name*.

    Uses ``prop.children[0]`` (the original, un-sanitised name as it appears
    in the S-expression) rather than skip's cleansed attribute key so that
    names containing spaces, hyphens, etc. are matched correctly.
    Returns ``None`` if no matching property exists.
    """
    try:
        for prop in sym.property:
            try:
                if prop.children[0] == name:
                    return prop
            except (AttributeError, IndexError):
                continue
    except AttributeError:
        pass
    return None


# Boolean flags KiCad stores as direct ``(flag yes|no)`` children of a placed
# ``(symbol ...)``.  kicad-skip does not model them as properties, so they are
# read and written through the raw s-expression tree.  ``_SYMBOL_FLAG_ORDER``
# is the order KiCad itself emits (``in_pos_files`` is a position-only
# neighbour used to place new flags, never inserted or rewritten).
_SYMBOL_FLAG_NAMES: tuple[str, ...] = ("exclude_from_sim", "in_bom", "on_board", "dnp")
_SYMBOL_FLAG_NAME_SET: frozenset[str] = frozenset(_SYMBOL_FLAG_NAMES)
_SYMBOL_FLAG_ORDER: tuple[str, ...] = (
    "exclude_from_sim",
    "in_bom",
    "on_board",
    "in_pos_files",
    "dnp",
)
_FLAG_TRUE_VALUES: frozenset[str] = frozenset({"yes", "true", "1"})
_FLAG_FALSE_VALUES: frozenset[str] = frozenset({"no", "false", "0"})


def _find_symbol_flag_nodes(raw_tree: list, name: str) -> list[list]:
    """Return every direct ``(name ...)`` child of *raw_tree*."""
    return [
        child
        for child in raw_tree
        if (
            isinstance(child, list)
            and child
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == name
        )
    ]


def _find_symbol_flag_node(raw_tree: list, name: str) -> list | None:
    """Return the first direct ``(name ...)`` child of *raw_tree*, if present."""
    nodes = _find_symbol_flag_nodes(raw_tree, name)
    return nodes[0] if nodes else None


def _read_symbol_flag(sym: Any, name: str) -> bool | None:
    """Read a placed symbol's boolean flag from its raw tree.

    Returns ``None`` when the node is absent or its value is not one of
    KiCad's recognised true/false atoms.
    """
    try:
        raw_tree = sym._pv._tree
    except AttributeError:
        return None
    node = _find_symbol_flag_node(raw_tree, name)
    if node is None or len(node) < 2:
        return None
    atom = node[1]
    text = atom.value() if isinstance(atom, sexpdata.Symbol) else str(atom)
    text = text.strip().lower()
    if text in _FLAG_TRUE_VALUES:
        return True
    if text in _FLAG_FALSE_VALUES:
        return False
    return None


def _flag_anchor_index(raw_tree: list) -> int:
    """Fallback index for a new flag with no flag neighbour to order against.

    Prefers directly before ``fields_autoplaced`` / ``uuid``, then before the
    first ``property`` / ``pin`` / ``instances`` child, and finally appends.
    """
    for anchors in (("fields_autoplaced", "uuid"), ("property", "pin", "instances")):
        for index, child in enumerate(raw_tree):
            if (
                isinstance(child, list)
                and child
                and isinstance(child[0], sexpdata.Symbol)
                and child[0].value() in anchors
            ):
                return index
    return len(raw_tree)


def _flag_insert_index(raw_tree: list, name: str) -> int:
    """Return the index at which a missing *name* flag belongs.

    Uses the canonical flag order so a new flag lands before the first flag
    that sorts after it (or directly after the last flag that sorts before
    it), regardless of where the other flags currently sit.
    """
    rank = _SYMBOL_FLAG_ORDER.index(name)
    ranks: list[tuple[int, int]] = []
    for index, child in enumerate(raw_tree):
        if isinstance(child, list) and child and isinstance(child[0], sexpdata.Symbol):
            tag = child[0].value()
            if tag in _SYMBOL_FLAG_ORDER:
                ranks.append((index, _SYMBOL_FLAG_ORDER.index(tag)))
    for index, child_rank in ranks:
        if child_rank > rank:
            return index
    for index, child_rank in reversed(ranks):
        if child_rank <= rank:
            return index + 1
    return _flag_anchor_index(raw_tree)


def _apply_symbol_flags(sym: Any, attributes: dict[str, bool]) -> None:
    """Set boolean flags on *sym*'s raw tree, updating or inserting nodes.

    Duplicate nodes with the same flag name are collapsed before anything is
    written, regardless of whether that flag is requested here.  The last
    node is kept (and its value left untouched) because KiCad resolves
    duplicates last-wins: keeping the last one preserves the value that was
    effective before this tool touched the file.  Requested flags are then
    normalised to exactly ``(name yes|no)`` and missing flags are inserted in
    canonical order.
    """
    raw_tree = sym._pv._tree
    for name in _SYMBOL_FLAG_NAMES:
        nodes = _find_symbol_flag_nodes(raw_tree, name)
        if len(nodes) > 1:
            removed = nodes[:-1]
            raw_tree[:] = [
                child for child in raw_tree if not any(child is extra for extra in removed)
            ]
    missing: list[str] = []
    for name in _SYMBOL_FLAG_NAMES:
        if name not in attributes:
            continue
        nodes = _find_symbol_flag_nodes(raw_tree, name)
        if not nodes:
            missing.append(name)
            continue
        atom = sexpdata.Symbol("yes" if attributes[name] else "no")
        nodes[0][:] = [sexpdata.Symbol(name), atom]
    for name in missing:
        raw_tree.insert(
            _flag_insert_index(raw_tree, name),
            [sexpdata.Symbol(name), sexpdata.Symbol("yes" if attributes[name] else "no")],
        )


def _get_extends_base_name(lib_sym_raw: list) -> str | None:
    """Return the base symbol name from an ``(extends ...)`` clause, or ``None``."""
    for child in lib_sym_raw[2:]:
        if (
            isinstance(child, list)
            and len(child) >= 2
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "extends"
        ):
            return str(child[1])
    return None


def _lib_property_merge_key(prop_raw: list) -> str:
    """Return the identity a property keeps when base and variant are merged.

    KiCad identifies a library field by its name; ``private`` is an attribute
    of that field, not part of its identity.  The raw node's second element is
    the literal ``private`` marker for a private field and the name otherwise,
    so parse the node and key on the name.  The winning node keeps its own
    marker: a variant property replaces a base property of the same name even
    when their ``private`` flags differ.
    """
    # Identity is the parsed field name verbatim (exact case).  KiCad writes
    # canonical capitalisation, so mixed-case duplicates are out of scope and
    # normalising names here is deliberately not done.
    return _parse_lib_property(prop_raw).name


def _property_node_label(prop_raw: list) -> str:
    """Return a `` <name>`` suffix naming a property node that failed to parse.

    The second element is the field name, or the literal ``private`` marker.
    The name is truncated before it is repr-ed and capped like the node
    rendering, so a huge name cannot blow the message budget either.  Returns
    an empty string when the node carries no name (e.g. a bare
    ``(property)``), so the message can still name the base symbol.
    """
    if len(prop_raw) < 2:
        return ""
    text = _property_atom_text(prop_raw[1])
    if text is None:
        return ""
    return f" {_bound_text(text, _MAX_PROPERTY_NAME_TEXT)!r}"


def _resolve_extends_symbol(
    lib_sym_raw: list,
    library_name: str,
    project_path: str | None = None,
    warnings: list[str] | None = None,
) -> list:
    """Resolve an ``(extends ...)`` lib symbol into a fully self-contained definition.

    KiCad's ``.kicad_symdir`` format stores variant symbols (e.g.
    ``AP2112K-3.3``) as thin wrappers that reference a base symbol
    (e.g. ``AP2204K-1.5``) for all geometry and pin definitions via an
    ``(extends ...)`` clause.  When such a symbol is injected into a
    schematic's ``lib_symbols`` block it must be self-contained — there is no
    external library present at parse time — otherwise tools like ``skip`` that
    parse the schematic will crash with ``AttributeError`` on the missing
    sub-symbol children.

    This function:

    1. Detects the ``(extends "BaseName")`` child of *lib_sym_raw*.
    2. Looks the base symbol up in the index DB (same library table).
    3. Builds a merged raw list:
       - Structural attributes (``pin_numbers``, ``pin_names``, etc.) from the
         base, overridden by any that appear in the extending symbol.
       - Properties: base as default, extending symbol overrides.
       - Sub-symbols (``_N_M`` geometry/pin blocks) from the base, with their
         names re-prefixed to match the extending symbol.

    Returns *lib_sym_raw* unchanged if no ``(extends ...)`` clause is present
    or if the base symbol cannot be resolved (a warning is logged and appended
    to *warnings* when given).

    Args:
        project_path: Optional project directory or file inside one, used to
            scope the index lookup so base symbols in project-local
            libraries resolve.
        warnings: Optional sink.  Messages are appended for every degradation
            of the merge — an unresolvable or unextractable base symbol and an
            unparseable base property — so tool callers see what was lost
            instead of relying on the server log alone.
    """
    base_name = _get_extends_base_name(lib_sym_raw)
    if base_name is None:
        return lib_sym_raw

    extending_name = lib_sym_raw[1]  # e.g. "AP2112K-3.3"

    # For symdir libraries the DB key is "TableName/SymbolFileName".  The base
    # symbol lives in a sibling file, so replace just the file stem.
    parts = library_name.split("/", 1)
    base_lib_name = f"{parts[0]}/{base_name}" if len(parts) >= 2 else library_name

    mgr = _get_index_manager(project_path)
    base_sym_rec = mgr.get_symbol(base_lib_name, base_name)
    base_lib_rec = mgr.get_library_by_name(base_lib_name)

    # Diagnostics-only rendering.  The lookup above keeps the exact names: a
    # long (but valid) symbol id must still resolve, so nothing here feeds
    # back into resolution.
    display_base_id = (
        f"{_bound_text(base_lib_name, _MAX_PROPERTY_NAME_TEXT)}:"
        f"{_bound_text(base_name, _MAX_PROPERTY_NAME_TEXT)}"
    )
    display_base_name = _bound_text(base_name, _MAX_PROPERTY_NAME_TEXT)

    if base_sym_rec is None or base_lib_rec is None:
        message = (
            f"extends base symbol {display_base_id!r} not found; "
            "injecting the symbol as-is (schematic may be incomplete)"
        )
        log.warning(message)
        if warnings is not None:
            warnings.append(message)
        return lib_sym_raw

    try:
        base_raw = extract_lib_symbol_raw(
            base_lib_rec.file_path,
            base_sym_rec.file_index,
            base_name,
            base_lib_rec.mtime,
            base_lib_rec.file_size,
        )
    except Exception as exc:
        message = (
            f"Could not extract extends base symbol {display_base_id!r}: {exc}; "
            "injecting the symbol as-is (schematic may be incomplete)"
        )
        log.warning(message)
        if warnings is not None:
            warnings.append(message)
        return lib_sym_raw

    base_raw = copy.deepcopy(base_raw)

    # Tags that are not structural config attributes.
    _META_TAGS = frozenset({"symbol", "property", "extends"})

    # Collect structural attributes and properties from the *extending* symbol.
    ext_structural: dict[str, list] = {}
    ext_props: dict[str, list] = {}
    for child in lib_sym_raw[2:]:
        if not (
            isinstance(child, list) and len(child) >= 1 and isinstance(child[0], sexpdata.Symbol)
        ):
            continue
        tag = child[0].value()
        if tag == "extends":
            continue
        if tag == "property":
            ext_props[_lib_property_merge_key(child)] = child
        elif tag not in _META_TAGS:
            ext_structural[tag] = child

    # Build merged symbol.
    merged: list = [sexpdata.Symbol("symbol"), extending_name]

    # 1. Structural attributes: base as default, extending overrides.
    seen_structural: set[str] = set()
    for child in base_raw[2:]:
        if not (
            isinstance(child, list) and len(child) >= 1 and isinstance(child[0], sexpdata.Symbol)
        ):
            continue
        tag = child[0].value()
        if tag in _META_TAGS or tag in seen_structural:
            continue
        merged.append(copy.deepcopy(ext_structural.get(tag, child)))
        seen_structural.add(tag)
    for tag, child in ext_structural.items():
        if tag not in seen_structural:
            merged.append(copy.deepcopy(child))

    # 2. Properties: base as default, extending overrides.
    seen_props: set[str] = set()
    for child in base_raw[2:]:
        if not (
            isinstance(child, list)
            and len(child) >= 1
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "property"
        ):
            continue
        try:
            pkey = _lib_property_merge_key(child)
        except ValueError as exc:
            message = (
                f"Skipping unparseable property{_property_node_label(child)} "
                f"in extends base symbol {display_base_name!r}: {exc}"
            )
            log.warning(message)
            if warnings is not None:
                warnings.append(message)
            continue
        if pkey in seen_props:
            continue
        merged.append(copy.deepcopy(ext_props.get(pkey, child)))
        seen_props.add(pkey)
    for pkey, child in ext_props.items():
        if pkey not in seen_props:
            merged.append(copy.deepcopy(child))

    # 3. Sub-symbols: from base, with names re-prefixed to the extending name.
    base_prefix = base_name + "_"
    ext_prefix = extending_name + "_"
    for child in base_raw[2:]:
        if not (
            isinstance(child, list)
            and len(child) >= 2
            and isinstance(child[0], sexpdata.Symbol)
            and child[0].value() == "symbol"
        ):
            continue
        sub_name = child[1]
        if isinstance(sub_name, str) and sub_name.startswith(base_prefix):
            sub_copy = copy.deepcopy(child)
            sub_copy[1] = ext_prefix + sub_name[len(base_prefix) :]
            merged.append(sub_copy)

    return merged


def _add_lib_symbol(lib_symbols_wrapper: Any, lib_sym_raw: list, table_name: str) -> None:
    """Inject a lib symbol raw S-expression into a schematic's lib_symbols block.

    The skip library's ``LibSymbolsListWrapper`` does not provide a method for
    adding new symbols at runtime, so this function manipulates the underlying
    ``ParsedValue`` tree directly.

    The top-level symbol name in *lib_sym_raw* (e.g. ``"R"``) is prefixed with
    *table_name* to produce the qualified lib-id stored in the schematic
    (e.g. ``"Device:R"``).  Sub-symbols (e.g. ``"R_0_1"``) are left as-is,
    matching the format KiCad uses natively.

    Args:
        lib_symbols_wrapper: ``sch.lib_symbols`` (a ``LibSymbolsListWrapper``).
        lib_sym_raw: Raw S-expression list as returned by
            ``extract_lib_symbol_raw()``.
        table_name: Library table name, e.g. ``"Device"``.
    """
    sym_name = lib_sym_raw[1]  # e.g. "R"
    lib_id_str = f"{table_name}:{sym_name}"  # e.g. "Device:R"

    # Deep-copy to avoid mutating the caller's original list.
    raw_copy = copy.deepcopy(lib_sym_raw)
    # Only the top-level name needs the qualifier; sub-symbol names stay plain.
    raw_copy[1] = lib_id_str

    # lib_symbols_wrapper._pv._tree IS the same list object that lives in the
    # source tree (verified: _pv._tree is sourceTree[_pv._base_coords[0]]).
    # Appending here is therefore sufficient for sch.write() to serialise it.
    pv = lib_symbols_wrapper._pv
    pv._tree.append(raw_copy)

    # Keep the wrapper's internal lookup table consistent so that subsequent
    # `lib_id_str in sch.lib_symbols` checks return True immediately.
    lib_symbols_wrapper._libsyms_by_id[lib_id_str] = raw_copy


# ---------------------------------------------------------------------------
# create_symbol: build a new lib symbol definition from scratch
# ---------------------------------------------------------------------------


def _lib_effects(font_size: float = 1.27) -> list:
    """Return a ``(effects (font (size s s)))`` node for pins/properties."""
    return [
        sexpdata.Symbol("effects"),
        [sexpdata.Symbol("font"), [sexpdata.Symbol("size"), font_size, font_size]],
    ]


def _build_lib_symbol_raw(
    symbol_name: str,
    pins: list[dict],
    reference_prefix: str,
    value: str,
    body_width: float | None = None,
    body_height: float | None = None,
) -> tuple[list, list[str]]:
    """Build a self-contained KiCad 10 ``(symbol ...)`` lib definition.

    The returned raw list lives in the KiCad library coordinate system
    (origin at the body centre, **+Y up**), matches the on-disk format KiCad
    writes for ``.kicad_sch`` lib_symbols blocks, and carries a single
    electrical unit (``NAME_1_1``) holding every pin plus a shared graphics
    unit (``NAME_0_1``) with the body rectangle.

    Pin auto-layout (all offsets stay on the 1.27 mm / 50-mil grid):

    * ``direction=left``  → pins face the body's left edge, angle 0
    * ``direction=right`` → pins face the body's right edge, angle 180
    * ``direction=up``    → pins face the body's top edge, angle 270
    * ``direction=down``  → pins face the body's bottom edge, angle 90

    Pins on the same side are spaced 2.54 mm (100 mil) apart, centred on the
    body, in counter-clockwise order: reading the side from the top (left
    side) or the right (up side) downward/leftward — first pin topmost on
    ``left``, bottommost on ``right``, rightmost on ``up``, leftmost on
    ``down`` (KiCad DIP convention).  Each pin is 2.54 mm long with
    its inner end exactly on the body edge and the electrical (connection)
    end pointing outward.  Body size defaults to 6.35 mm wide with the height
    derived from the pin span; explicit *body_width* / *body_height* are used
    when given but are enlarged if they would not contain every pin's inner
    end (a warning is appended in that case).

    Returns the raw list and a warnings list.
    """
    warnings: list[str] = []

    # Partition pins per side, preserving the caller's ordering within each
    # side so pin 1 sits at the top of a vertical side and ordering follows
    # the `pins` array.
    per_side: dict[str, list[dict]] = {d: [] for d in VALID_PIN_DIRECTIONS}
    for pin in pins:
        per_side[pin["direction"]].append(pin)

    def _side_offsets(count: int) -> list[float]:
        """Centred 2.54 mm-spaced offsets, every value on the 1.27 mm grid."""
        return [
            round((count - 1) * _PIN_PITCH_MM / 2.0 - i * _PIN_PITCH_MM, 4) for i in range(count)
        ]

    # Horizontal pins (left/right) stick out along X, so the body height must
    # cover their Y span; vertical pins (up/down) stick out along Y, so the
    # body width must cover their X span.  Per-side arrays preserve the
    # caller's pin order in counter-clockwise direction: the first pin sits
    # topmost on the left side, bottommost on the right side, rightmost on
    # the up side, and leftmost on the down side (KiCad DIP convention).
    left_y = _side_offsets(len(per_side["left"]))
    right_y = _side_offsets(len(per_side["right"]))[::-1]
    up_x = _side_offsets(len(per_side["up"]))
    down_x = _side_offsets(len(per_side["down"]))[::-1]
    req_h_span = 0.0
    for side_offsets in (left_y, right_y):
        req_h_span = max(req_h_span, max((abs(v) for v in side_offsets), default=0.0))
    req_w_span = 0.0
    for side_offsets in (up_x, down_x):
        req_w_span = max(req_w_span, max((abs(v) for v in side_offsets), default=0.0))

    required_w = 2.0 * req_w_span
    required_h = 2.0 * req_h_span

    if body_width is not None:
        width = body_width
        if width < required_w:
            warnings.append(
                f"body_width {width} too small to contain vertical pins; using {required_w}"
            )
            width = required_w
    else:
        width = max(_DEFAULT_BODY_WIDTH_MM, required_w)

    if body_height is not None:
        height = body_height
        if height < required_h:
            warnings.append(
                f"body_height {height} too small to contain horizontal pins; using {required_h}"
            )
            height = required_h
    else:
        height = max(required_h + _BODY_HEIGHT_PADDING_MM, _PIN_PITCH_MM)

    half_w = round(width / 2.0, 4)
    half_h = round(height / 2.0, 4)

    # Pin electrical (connection) ends in lib coordinates, inner end on edge.
    pin_nodes: list[list] = []
    for direction, side_offsets in (("left", left_y), ("right", right_y)):
        angle = _PIN_DIRECTION_ANGLE[direction]
        sign_x = -1.0 if direction == "left" else 1.0
        base_x = sign_x * (half_w + _DEFAULT_PIN_LENGTH_MM)
        for pin, off in zip(per_side[direction], side_offsets):
            pin_nodes.append(_build_pin_node(pin, base_x, off, angle))
    for direction, sign_y, side_offsets in (
        ("up", 1.0, up_x),
        ("down", -1.0, down_x),
    ):
        angle = _PIN_DIRECTION_ANGLE[direction]
        base_y = sign_y * (half_h + _DEFAULT_PIN_LENGTH_MM)
        for pin, off in zip(per_side[direction], side_offsets):
            pin_nodes.append(_build_pin_node(pin, off, base_y, angle))

    # Reference/Value sit just outside the body on the right, like KiCad's
    # own auto-placed fields; Footprint/Datasheet carry empty defaults.
    top: list = [
        sexpdata.Symbol("symbol"),
        symbol_name,
        [
            sexpdata.Symbol("pin_names"),
            [sexpdata.Symbol("offset"), 0.254],
            [sexpdata.Symbol("hide"), sexpdata.Symbol("yes")],
        ],
        [sexpdata.Symbol("exclude_from_sim"), sexpdata.Symbol("no")],
        [sexpdata.Symbol("in_bom"), sexpdata.Symbol("yes")],
        [sexpdata.Symbol("on_board"), sexpdata.Symbol("yes")],
        [sexpdata.Symbol("in_pos_files"), sexpdata.Symbol("yes")],
        [sexpdata.Symbol("duplicate_pin_numbers_are_jumpers"), sexpdata.Symbol("no")],
    ]

    for prop_name, prop_value, prop_x, prop_y, prop_hidden in (
        ("Reference", reference_prefix, 0.635, 2.54, False),
        ("Value", value, 0.635, -2.54, False),
        ("Footprint", "", 0.0, 0.0, True),
        ("Datasheet", "", 0.0, 0.0, True),
    ):
        prop_node: list = [
            sexpdata.Symbol("property"),
            prop_name,
            prop_value,
            [sexpdata.Symbol("at"), prop_x, prop_y, 0],
            [sexpdata.Symbol("show_name"), sexpdata.Symbol("no")],
            [sexpdata.Symbol("do_not_autoplace"), sexpdata.Symbol("no")],
        ]
        if prop_hidden:
            # KiCad convention (see e.g. Device:R_Small in the test
            # fixtures): Footprint/Datasheet are hidden on the canvas.
            prop_node.append([sexpdata.Symbol("hide"), sexpdata.Symbol("yes")])
        prop_node.append(_lib_effects())
        top.append(prop_node)

    top.append(
        [
            sexpdata.Symbol("symbol"),
            f"{symbol_name}_0_1",
            [
                sexpdata.Symbol("rectangle"),
                [sexpdata.Symbol("start"), -half_w, half_h],
                [sexpdata.Symbol("end"), half_w, -half_h],
                [
                    sexpdata.Symbol("stroke"),
                    [sexpdata.Symbol("width"), 0.254],
                    [sexpdata.Symbol("type"), sexpdata.Symbol("default")],
                ],
                [
                    sexpdata.Symbol("fill"),
                    [sexpdata.Symbol("type"), sexpdata.Symbol("background")],
                ],
            ],
        ]
    )
    top.append([sexpdata.Symbol("symbol"), f"{symbol_name}_1_1", *pin_nodes])
    top.append([sexpdata.Symbol("embedded_fonts"), sexpdata.Symbol("no")])

    return top, warnings


def _build_pin_node(pin: dict, pin_x: float, pin_y: float, angle: int) -> list:
    """Build one ``(pin <type> line (at x y angle) (length L) ...)`` node.

    *pin_x* / *pin_y* are the electrical (connection) end, which is the outer
    end; the 2.54 mm pin line runs from there back onto the body edge.
    """
    return [
        sexpdata.Symbol("pin"),
        sexpdata.Symbol(pin["type"]),
        sexpdata.Symbol("line"),
        [sexpdata.Symbol("at"), pin_x, pin_y, angle],
        [sexpdata.Symbol("length"), _DEFAULT_PIN_LENGTH_MM],
        [
            sexpdata.Symbol("name"),
            pin.get("name", ""),
            _lib_effects(),
        ],
        [sexpdata.Symbol("number"), pin["number"], _lib_effects()],
    ]


def _do_create_symbol(
    library: str,
    symbol_name: str,
    pins: list[dict],
    reference_prefix: str = "U",
    value: str | None = None,
    body_width: float | None = None,
    body_height: float | None = None,
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Core implementation of ``create_symbol``.

    Validates inputs, builds a fresh lib symbol definition, and writes it
    into an existing user symbol library (``<library>.kicad_sym``, resolved
    via sym-lib-table — through the *project_dir* scope when given, so a
    project-local library can be targeted).  Creating a definition only —
    placing instances is done separately with ``add_symbol_to_schematic``.
    All failures return ``{"error": ...}`` without a success key (matching
    the create_symbol contract).  The library must already exist — create
    it first with ``create_symbol_library``.  System libraries (inside the
    KiCad installation) are refused.
    """
    if not isinstance(library, str) or not library:
        return {"error": "library is required: create it first with create_symbol_library"}
    if isinstance(symbol_name, str) and not _SYMBOL_NAME_RE.match(symbol_name):
        return {
            "error": (
                f"Invalid symbol_name {symbol_name!r}: must match "
                r"^[A-Za-z][A-Za-z0-9_]*$ (no leading digit)"
            )
        }
    if not isinstance(symbol_name, str):
        return {"error": "symbol_name must be a string"}
    if not pins:
        return {"error": "pins list must not be empty"}
    if not isinstance(reference_prefix, str) or not _SYMBOL_NAME_RE.match(reference_prefix):
        return {
            "error": (
                f"Invalid reference_prefix {reference_prefix!r}: must match "
                r"^[A-Za-z][A-Za-z0-9_]*$ (must start with a letter)"
            )
        }

    seen_numbers: set[str] = set()
    for i, pin in enumerate(pins):
        if not isinstance(pin, dict):
            return {"error": f"pins[{i}] must be a dict with number/name/type/direction"}
        number = pin.get("number")
        if not isinstance(number, str) or not number:
            return {"error": f"pins[{i}]: number must be a non-empty string"}
        if number in seen_numbers:
            return {"error": f"Duplicate pin number {number!r}"}
        seen_numbers.add(number)
        pin_type = pin.get("type")
        if pin_type not in VALID_PIN_TYPES:
            return {
                "error": (
                    f"pins[{i}]: invalid type {pin_type!r}; valid types: "
                    f"{', '.join(VALID_PIN_TYPES)}"
                )
            }
        direction = pin.get("direction")
        if direction not in VALID_PIN_DIRECTIONS:
            return {
                "error": (
                    f"pins[{i}]: invalid direction {direction!r}; valid "
                    f"directions: {', '.join(VALID_PIN_DIRECTIONS)}"
                )
            }
        name = pin.get("name")
        if name is not None and not isinstance(name, str):
            return {"error": f"pins[{i}]: name must be a string"}
        # Normalize an explicit None to "" so sexpdata never serializes nil
        # (pin.get("name", "") only covers a *missing* key).
        if name is None:
            pin["name"] = ""

    for label, v in (("body_width", body_width), ("body_height", body_height)):
        if v is not None and not math.isfinite(v):
            return {"error": f"{label} must be a finite number (got {v})"}
        if v is not None and v <= 0:
            return {"error": f"{label} must be positive (got {v})"}
    if value is not None and not isinstance(value, str):
        return {"error": "value must be a string or None"}

    # Resolve the target library through sym-lib-table; it must already
    # exist (create_symbol_library is the prerequisite).  With project_dir
    # the lookup is scoped to global + that project's libraries.
    try:
        lib = resolve_symbol_library(library, project_path=project_dir)
    except ValueError as exc:
        return {"error": str(exc)}
    lib_file = lib["path"]
    if config.is_system_library_path(lib_file):
        return {
            "error": (
                f"Refusing to write to system library '{library}' "
                f"(resolves to {lib_file}, inside the KiCad installation): "
                "symbol library tools operate on user libraries only."
            )
        }
    if not is_safe_symbol_name(symbol_name):
        return {"error": f"Unsafe symbol name {symbol_name!r} (refusing to write)"}

    effective_value = value if value not in (None, "") else symbol_name
    lib_id_str = f"{library}:{symbol_name}"

    try:
        lib_sym_raw, warnings = _build_lib_symbol_raw(
            symbol_name=symbol_name,
            pins=pins,
            reference_prefix=reference_prefix,
            value=effective_value,
            body_width=body_width,
            body_height=body_height,
        )
    except Exception as exc:
        log.exception("Failed to build lib symbol definition")
        return {"error": f"Failed to build lib symbol definition: {exc}"}

    # Library-level no-overwrite: a symbol with the same name in the target
    # library is a hard error (never overwrite, matching add_symbol contract).
    if symbol_name in list_library_symbols(lib_file):
        return {
            "error": (
                f"Symbol '{symbol_name}' already exists in library '{library}' "
                "(refusing to overwrite)"
            )
        }

    try:
        append_symbol_to_library(lib_file, lib_sym_raw, symbol_name)
    except SymbolNameExistsError as exc:
        return {"error": str(exc)}
    except Exception as exc:
        log.error("Failed to append symbol to library %s: %s", library, exc)
        return {"error": f"Failed to write symbol to library: {exc}"}

    result: dict[str, Any] = {
        "success": True,
        "lib_id": lib_id_str,
        "library": library,
        "library_path": lib_file,
        "units_added": _get_unit_count(lib_sym_raw),
        "pin_count": len(pins),
        "warnings": warnings,
    }

    # Refresh the index so search_library_symbols sees the new symbol — reindexed
    # under the library's OWN ownership (a global library stays global).
    target_project = _target_project_of(lib["table_path"], project_dir)
    _index_symbol_library(library, lib_file, project_dir=project_dir, project=target_project)

    return result


# ---------------------------------------------------------------------------
# Pin number / pin name editing
# ---------------------------------------------------------------------------


def _raw_node_keyword(node: Any) -> str | None:
    """Return a raw s-expression node's head keyword, or None."""
    if not isinstance(node, list) or not node:
        return None
    head = node[0]
    if isinstance(head, sexpdata.Symbol):
        return head.value()
    if isinstance(head, str):
        return head
    return None


def _raw_child_node(node: list, keyword: str) -> list | None:
    """Return the first direct child of *node* whose keyword matches."""
    for child in node[1:]:
        if _raw_node_keyword(child) == keyword:
            return child
    return None


def _edit_cached_symbol_pins(
    raw: list,
    symbol_name: str,
    pins: list[dict[str, Any]],
) -> dict[str, Any]:
    """Edit pins in a cached lib_symbols raw tree in place.

    Mirrors :func:`kcaa.utils.symbol_library_utils.set_symbol_pin` — same batch
    selector, final-state collision rules and return shape — but writes into
    the parsed S-expression tree the schematic serialises on save.  Every
    matching occurrence in every unit and body style is edited; duplicate
    numbers that already existed stay legal.
    """
    requests = _validate_pin_edit_requests(pins)

    extends_base: str | None = None
    sub_symbols: list[tuple[int, int, list]] = []
    for child in raw[2:]:
        keyword = _raw_node_keyword(child)
        if keyword == "extends" and len(child) > 1:
            extends_base = str(child[1])
        elif keyword == "symbol" and len(child) > 1:
            parsed = _split_sub_symbol_name(str(child[1]), symbol_name)
            if parsed is not None:
                sub_symbols.append((parsed[0], parsed[1], child))

    pin_nodes: list[dict[str, Any]] = []
    for pin_unit, pin_style, sub_symbol in sub_symbols:
        for child in sub_symbol[1:]:
            if _raw_node_keyword(child) != "pin":
                continue
            number_node = _raw_child_node(child, "number")
            name_node = _raw_child_node(child, "name")
            pin_nodes.append(
                {
                    "unit": pin_unit,
                    "style": pin_style,
                    "number": str(number_node[1])
                    if number_node is not None and len(number_node) > 1
                    else "",
                    "name": str(name_node[1])
                    if name_node is not None and len(name_node) > 1
                    else "",
                    "number_node": number_node,
                    "name_node": name_node,
                }
            )

    if extends_base is not None and not pin_nodes:
        raise ValueError(
            f"symbol '{symbol_name}' extends '{extends_base}' and defines no pins; "
            f"update the base symbol '{extends_base}' instead"
        )

    # The tool has no unit selector: every matching pin is edited.
    plan = _plan_pin_edit_batch(pin_nodes, symbol_name, requests, None)
    find_pin_collisions(pin_nodes, plan["final_numbers"], plan["pre_existing_pairs"])
    for pin, change in zip(plan["changed_pins"], plan["changes"], strict=True):
        if change["new_number"] != pin["number"]:
            if pin["number_node"] is None:
                raise ValueError(f"pin '{change['pin_number']}' has no (number ...) node to edit")
            pin["number_node"][1] = change["new_number"]
        if change["new_name"] != pin["name"]:
            if pin["name_node"] is None:
                raise ValueError(f"pin '{change['pin_number']}' has no (name ...) node to edit")
            pin["name_node"][1] = change["new_name"]
    return plan


def _references_using_lib_id(sch: Any, lib_id: str) -> list[str]:
    """Return the unique reference designators of placed units using *lib_id*."""
    references: list[str] = []
    try:
        symbols = sch.symbol
    except AttributeError:
        return references
    for symbol in symbols:
        try:
            if symbol.lib_id.value != lib_id:
                continue
            reference = symbol.property.Reference.value
        except AttributeError:
            continue
        if reference not in references:
            references.append(reference)
    return references


def _symbol_raw_tree(symbol: Any) -> list | None:
    """Return a placed symbol's live raw S-expression tree, or None."""
    pv = getattr(symbol, "_pv", None)
    tree = getattr(pv, "_tree", None)
    return tree if isinstance(tree, list) else None


def _rewrite_placement_pin_keys(
    sch: Any,
    lib_id: str,
    number_mapping: dict[str, str],
) -> int:
    """Rewrite instance pin keys in placements of *lib_id*; return placements changed.

    skip resolves a placement's pins by intersecting the cached lib-symbol
    numbers with the placement's own ``(pin "<number>" (uuid …))`` keys, so
    renumbering only the cache would make the pin disappear.  The instance key
    *is* the pin number (skip ignores the uuid child), and the mapping is built
    from the pre-edit snapshot and applied in one pass, so chains never rewrite
    twice.  Only the key token changes; the ``(uuid …)`` child is preserved.
    """
    if not number_mapping:
        return 0
    updated = 0
    try:
        symbols = sch.symbol
    except AttributeError:
        return 0
    for symbol in symbols:
        try:
            if symbol.lib_id.value != lib_id:
                continue
        except AttributeError:
            continue
        raw = _symbol_raw_tree(symbol)
        if raw is None:
            continue
        rewrote = False
        for child in raw:
            if _raw_node_keyword(child) != "pin":
                continue
            if len(child) < 2:
                continue
            key_number = str(child[1])
            new_number = number_mapping.get(key_number)
            if new_number is not None and new_number != key_number:
                child[1] = new_number
                rewrote = True
        if rewrote:
            updated += 1
    return updated


def _raw_placement_unit_style(raw: list) -> tuple[int, int]:
    """Return ``(unit, body_style)`` from a placement's raw tree."""
    unit = 1
    style = 1
    for child in raw[1:]:
        keyword = _raw_node_keyword(child)
        if keyword == "unit" and len(child) > 1:
            unit = int(_atom_number(child[1]))
        elif keyword == "body_style" and len(child) > 1:
            style = int(_atom_number(child[1]))
    return unit, style


def _rewrite_placement_pin_keys_per_unit(
    sch: Any,
    lib_id: str,
    mapping_by_unit: dict[tuple[int, int], dict[str, str]],
    present_by_scope: dict[tuple[int, int], set[str]],
) -> tuple[int, list[tuple[str, int, int, str]], set[tuple[int, int]]]:
    """Rewrite placement pin keys using only each placement's own unit maps.

    A pin number is unique per unit/style, so a map inferred for unit 2 must
    never touch a unit-1 placement.  The map for the placement's own
    ``(unit, body_style)`` and for the common unit ``(0, body_style)`` are
    merged.  If they disagree about the same old number, or a number is mapped
    in one scope while the other scope retains it (or retains the target), the
    placement is left untouched and reported instead of being partially
    rewritten.

    Returns ``(updated_placements, conflicts, scopes_seen)`` where each
    conflict is ``(reference, unit, style, pin_number)`` and *scopes_seen*
    holds every placement's ``(unit, style)``.
    """
    if not mapping_by_unit:
        return 0, [], set()
    updated = 0
    conflicts: list[tuple[str, int, int, str]] = []
    scopes_seen: set[tuple[int, int]] = set()
    try:
        symbols = sch.symbol
    except AttributeError:
        return 0, [], set()
    for symbol in symbols:
        try:
            if symbol.lib_id.value != lib_id:
                continue
        except AttributeError:
            continue
        raw = _symbol_raw_tree(symbol)
        if raw is None:
            continue
        unit, style = _raw_placement_unit_style(raw)
        scopes_seen.add((unit, style))
        placement_scopes = ((unit, style), (0, style))
        merged: dict[str, str] = {}
        conflict_number: str | None = None
        for scope in placement_scopes:
            for old_number, new_number in mapping_by_unit.get(scope, {}).items():
                if old_number in merged and merged[old_number] != new_number:
                    conflict_number = old_number
                    break
                merged[old_number] = new_number
            if conflict_number is not None:
                break
        if conflict_number is None:
            for old_number, new_number in merged.items():
                for scope in placement_scopes:
                    scope_map = mapping_by_unit.get(scope, {})
                    scope_numbers = present_by_scope.get(scope, set())
                    if old_number in scope_numbers and scope_map.get(old_number) != new_number:
                        conflict_number = old_number
                        break
                    if new_number in scope_numbers and new_number not in scope_map:
                        conflict_number = new_number
                        break
                if conflict_number is not None:
                    break
        if conflict_number is not None:
            reference = _read_instance_reference(symbol)
            if reference is None:
                reference = ""
                for child in raw[1:]:
                    if _raw_node_keyword(child) == "property" and len(child) > 2:
                        if _property_atom_text(child[1]) == "Reference":
                            reference = _property_atom_text(child[2]) or ""
                            break
            conflicts.append((reference, unit, style, conflict_number))
            continue
        rewrote = False
        for child in raw:
            if _raw_node_keyword(child) != "pin" or len(child) < 2:
                continue
            key_number = str(child[1])
            new_number = merged.get(key_number)
            if new_number is not None and new_number != key_number:
                child[1] = new_number
                rewrote = True
        if rewrote:
            updated += 1
    return updated, conflicts, scopes_seen


def _do_update_library_symbol_pin(
    project_dir: str,
    lib_id: str,
    pins: list[dict[str, Any]],
) -> dict[str, Any]:
    """Core implementation of ``update_library_symbol_pin``.

    Splits *lib_id* on its first colon into nickname and symbol name,
    resolves the nickname through *project_dir*'s ``sym-lib-table`` first and
    the global table second (nothing else), applies the whole pin batch to the
    ``.kicad_sym`` definition in place (format-preserving), and re-indexes the
    library once under its own ownership.  A pin number is KiCad's identity for
    a physical connection, so every occurrence in every unit and body style is
    edited together.  System libraries are refused, exactly like
    ``remove_symbols_from_library``.
    """
    library_name, sep, symbol_name = lib_id.partition(":")
    if not sep or not library_name or not symbol_name:
        return {"error": f"lib_id must be 'Library:Symbol' (got {lib_id!r})"}

    try:
        _validate_pin_edit_requests(pins)
    except ValueError as exc:
        return {"error": str(exc)}

    try:
        lib = resolve_symbol_library(library_name, project_path=project_dir)
    except ValueError as exc:
        return {"error": str(exc)}
    lib_file = lib["path"]

    if config.is_system_library_path(lib_file):
        return {
            "error": (
                f"Refusing to modify system library '{library_name}' "
                f"(resolves to {lib_file}, inside the KiCad installation): "
                "symbol library tools operate on user libraries only."
            )
        }

    try:
        result = set_symbol_pin(lib_file, symbol_name, pins)
    except Exception as exc:
        log.warning("update_library_symbol_pin failed for %s: %s", symbol_name, exc)
        return {"error": str(exc)}

    indexed = False
    if result["changed"]:
        target_project = _target_project_of(lib["table_path"], project_dir)
        indexed = (
            _index_symbol_library(
                library_name, lib_file, project_dir=project_dir, project=target_project
            )
            >= 0
        )

    return {
        "success": True,
        "library_name": library_name,
        "symbol_name": symbol_name,
        "library_path": lib_file,
        "pins_requested": result["pins_requested"],
        "pins_changed": result["pins_changed"],
        "occurrences": result["occurrences"],
        "changes": result["changes"],
        "changed": result["changed"],
        "backup_path": result["backup_path"],
        "indexed": indexed,
        "warnings": result["warnings"],
    }


def _do_update_schematic_symbol_pin(
    schematic_path: str,
    lib_id: str,
    pins: list[dict[str, Any]],
) -> dict[str, Any]:
    """Core implementation of ``update_schematic_symbol_pin``.

    Edits the schematic's cached ``lib_symbols`` copy of *lib_id* and rewrites
    the matching ``(pin "…" (uuid …))`` keys on affected placements so skip can
    still resolve the renamed pins.  Renumbering uses one simultaneous
    pre-edit mapping, so chain/cycle renames never rewrite a key twice.
    Wires, junctions, labels, instances, properties and every other cached
    symbol are left untouched.  The file is rewritten through the project's
    normal schematic save path (not preserved byte-for-byte); it is saved only
    when something actually changed.
    """
    if not schematic_path.endswith(".kicad_sch"):
        return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
    if not os.path.isfile(schematic_path):
        return {"error": f"Schematic file not found: {schematic_path!r}"}

    try:
        _validate_pin_edit_requests(pins)
    except ValueError as exc:
        return {"error": str(exc)}

    try:
        sch = safe_schematic(schematic_path)
    except Exception as exc:
        return {"error": f"Failed to open schematic: {exc}"}

    raw = _cached_lib_symbol_raw(sch, lib_id)
    if raw is None:
        available = [stored_id for stored_id, _ in _extract_cached_raw_entries(sch)][:5]
        hint = f" (available: {', '.join(map(repr, available))})" if available else ""
        return {"error": f"lib_id '{lib_id}' not found in the schematic's lib_symbols cache{hint}"}

    # The cache key is *lib_id* exactly as stored (no split, no fallback); the
    # bare part after the colon only names ``<symbol>_<unit>_<style>`` children.
    symbol_name = lib_id.split(":", 1)[-1]
    try:
        result = _edit_cached_symbol_pins(raw, symbol_name, pins)
    except ValueError as exc:
        return {"error": str(exc)}

    affected_references = _references_using_lib_id(sch, lib_id)

    number_mapping: dict[str, str] = {}
    for change in result["changes"]:
        if change["old_number"] != change["new_number"]:
            number_mapping[change["old_number"]] = change["new_number"]

    placements_updated = 0
    if result["changed"] and number_mapping:
        placements_updated = _rewrite_placement_pin_keys(sch, lib_id, number_mapping)

    backup_path: str | None = None
    if result["changed"]:
        try:
            backup_path = save_schematic(schematic_path, sch)
        except Exception as exc:
            return {"error": f"Failed to save schematic: {exc}"}

    return {
        "success": True,
        "lib_id": lib_id,
        "symbol_name": symbol_name,
        "pins_requested": len(pins),
        "pins_changed": result["pins_changed"],
        "occurrences": result["occurrences"],
        "changes": result["changes"],
        "changed": result["changed"],
        "backup_path": backup_path,
        "affected_references": affected_references,
        "affected_count": len(affected_references),
        "placements_updated": placements_updated,
        "warnings": result["warnings"],
    }


# ---------------------------------------------------------------------------
# Definition refresh from the library
# ---------------------------------------------------------------------------


class _LibPinRecord(NamedTuple):
    """One pin occurrence of a symbol definition.

    Records are kept per *occurrence* (a symbol may legally carry duplicate
    numbers, e.g. stacked pins), so renumber inference can see collisions that
    a number-keyed map would hide.
    """

    unit: int
    style: int
    number: str
    name: str
    x: float
    y: float
    angle: float
    pin_type: str
    shape: str
    length: float
    hidden: bool
    node: list


def _atom_number(atom: object) -> float:
    """Return a numeric atom as ``float`` (0.0 for anything unparseable)."""
    if isinstance(atom, (int, float)):
        return float(atom)
    try:
        return float(str(atom))
    except (TypeError, ValueError):
        return 0.0


def _flag_is_set(node: list | None) -> bool:
    """Return True for a flag node such as ``(hide yes)`` or bare ``(hide)``."""
    if node is None:
        return False
    if len(node) < 2:
        return True
    text = _property_atom_text(node[1])
    return str(text).lower() not in ("no", "false", "0")


def _canonical_sexp(value: object) -> object:
    """Return a formatting-insensitive view of an s-expression tree.

    Used for structural comparison: quoted strings and bare symbols stay
    distinct, and integers compare equal to their float spelling (``0`` and
    ``0.0``), so a round trip through another KiCad writer does not look like
    a definition change.
    """
    if isinstance(value, list):
        return tuple(_canonical_sexp(item) for item in value)
    if isinstance(value, sexpdata.Symbol):
        return ("sym", value.value())
    if isinstance(value, str):
        return ("str", value)
    if isinstance(value, bool):
        return ("num", float(value))
    if isinstance(value, (int, float)):
        return ("num", float(value))
    return value


def _definition_pin_occurrences(raw: list, symbol_name: str) -> list[_LibPinRecord]:
    """Return every pin occurrence of *raw* in unit/style sub-symbols.

    Only sub-symbols named ``<symbol_name>_<unit>_<style>`` carry pins.
    Duplicate numbers are preserved here (one record per pin node) because
    renumber inference must reject ambiguous duplicate-number rewrites.
    """
    pins: list[_LibPinRecord] = []
    for child in raw[2:]:
        if _raw_node_keyword(child) != "symbol" or len(child) < 2:
            continue
        parsed = _split_sub_symbol_name(str(child[1]), symbol_name)
        if parsed is None:
            continue
        unit, style = parsed
        for pin in child[1:]:
            if _raw_node_keyword(pin) != "pin":
                continue
            number_node = _raw_child_node(pin, "number")
            number = (
                _property_atom_text(number_node[1])
                if number_node is not None and len(number_node) > 1
                else None
            )
            if not number:
                continue
            name_node = _raw_child_node(pin, "name")
            name = (
                _property_atom_text(name_node[1])
                if name_node is not None and len(name_node) > 1
                else ""
            )
            at_node = _raw_child_node(pin, "at")
            x = y = angle = 0.0
            if at_node is not None:
                if len(at_node) > 1:
                    x = _atom_number(at_node[1])
                if len(at_node) > 2:
                    y = _atom_number(at_node[2])
                if len(at_node) > 3:
                    angle = _atom_number(at_node[3])
            length_node = _raw_child_node(pin, "length")
            pin_type = str(pin[1]) if len(pin) > 1 else ""
            shape = str(pin[2]) if len(pin) > 2 else ""
            pins.append(
                _LibPinRecord(
                    unit=unit,
                    style=style,
                    number=number,
                    name=name or "",
                    x=x,
                    y=y,
                    angle=angle,
                    pin_type=pin_type,
                    shape=shape,
                    length=_atom_number(length_node[1])
                    if length_node is not None and len(length_node) > 1
                    else 0.0,
                    hidden=_flag_is_set(_raw_child_node(pin, "hide")),
                    node=pin,
                )
            )
    return pins


def _definition_pins(raw: list, symbol_name: str) -> dict[tuple[int, int, str], _LibPinRecord]:
    """Return ``{(unit, style, number): _LibPinRecord}`` for *raw*.

    This number-keyed view is what the per-key diff uses; duplicate numbers
    collapse to the last occurrence.  Renumber inference uses
    :func:`_definition_pin_occurrences` instead so duplicates stay visible.
    """
    pins: dict[tuple[int, int, str], _LibPinRecord] = {}
    for record in _definition_pin_occurrences(raw, symbol_name):
        pins[(record.unit, record.style, record.number)] = record
    return pins


def _pin_occurrence_summary(record: _LibPinRecord) -> dict[str, Any]:
    """Return a compact JSON-friendly summary of one pin occurrence."""
    return {
        "name": record.name,
        "at": [record.x, record.y, record.angle],
        "type": record.pin_type,
        "shape": record.shape,
        "length": record.length,
        "hide": record.hidden,
    }


def _definition_properties(raw: list) -> dict[str, list]:
    """Return ``{property_name: raw_node}`` for the symbol-level *raw* body."""
    properties: dict[str, list] = {}
    for child in raw[2:]:
        if _raw_node_keyword(child) != "property":
            continue
        try:
            name = _parse_lib_property(child).name
        except ValueError:
            continue
        properties.setdefault(name, child)
    return properties


def _definition_graphics(raw: list, symbol_name: str) -> tuple:
    """Return a canonical view of everything that is neither pin nor property.

    Covers symbol-level children (flags such as ``pin_numbers``, ``in_bom``,
    ``embedded_fonts``, …) and each unit/style sub-symbol's graphic nodes.
    Sub-symbols are keyed by ``(unit, style)`` so ordering between units does
    not count, but ordering inside one unit does.
    """
    body: list = []
    units: dict[tuple[int, int], list] = {}
    for child in raw[2:]:
        keyword = _raw_node_keyword(child)
        if keyword in ("property", "pin"):
            continue
        if keyword == "symbol" and len(child) > 1:
            parsed = _split_sub_symbol_name(str(child[1]), symbol_name)
            if parsed is not None:
                units[parsed] = [
                    node for node in child[1:] if _raw_node_keyword(node) not in ("pin", "property")
                ]
                continue
        body.append(child)
    return _canonical_sexp([body, sorted(units.items())])


def _infer_pin_renumbering(
    old_pins: list[_LibPinRecord],
    new_pins: list[_LibPinRecord],
) -> tuple[
    dict[tuple[int, int], dict[str, str]],
    dict[tuple[int, int], set[str]],
    list[dict[str, Any]],
    bool,
    dict[tuple[int, int], set[str]],
]:
    """Infer ``(unit, style) -> {old_number: new_number}`` from pin positions.

    Identity is positional because the library no longer carries the old
    numbers.  Maps are kept per unit/style: the same number in another unit is
    a different physical pin, so applying one unit's mapping to another would
    corrupt its placement keys.

    A positional group maps when every old occurrence there shares one number
    and every new occurrence there shares one different number, with equal
    occurrence counts.  That covers both a single pin and fully renumbered
    stacked pins (``1,1 -> 9,9``).  Partially changed or heterogeneous groups
    are refused visibly as ambiguous.

    The returned second value is the set of pin numbers present per unit/style
    in the *old* definition.  Callers use it to prevent one scope's map from
    rewriting a key that another scope retains.  The fifth value lists the old
    numbers involved in rejected renumber groups, so diagnostics do not claim
    they were simply removed.
    """
    present_by_scope: dict[tuple[int, int], set[str]] = {}
    for record in old_pins:
        present_by_scope.setdefault((record.unit, record.style), set()).add(record.number)

    keys = sorted(
        {(record.unit, record.style) for record in old_pins}
        | {(record.unit, record.style) for record in new_pins}
    )
    mapping_by_unit: dict[tuple[int, int], dict[str, str]] = {}
    renumbered: list[dict[str, Any]] = []
    rejected_by_scope: dict[tuple[int, int], set[str]] = {}
    ambiguous_any = False

    for unit, style in keys:
        scope = (unit, style)
        old_records = [record for record in old_pins if (record.unit, record.style) == scope]
        new_records = [record for record in new_pins if (record.unit, record.style) == scope]
        old_by_position: dict[tuple[float, float], list[_LibPinRecord]] = {}
        new_by_position: dict[tuple[float, float], list[_LibPinRecord]] = {}
        for record in old_records:
            old_by_position.setdefault((record.x, record.y), []).append(record)
        for record in new_records:
            new_by_position.setdefault((record.x, record.y), []).append(record)

        mapping: dict[str, str] = {}
        old_mapped_counts: Counter = Counter()
        new_mapped_counts: Counter = Counter()
        candidates: set[str] = set()
        scope_ambiguous = False

        for position, old_entries in old_by_position.items():
            new_entries = new_by_position.get(position, [])
            if not new_entries:
                continue
            old_multiset = Counter(record.number for record in old_entries)
            new_multiset = Counter(record.number for record in new_entries)
            if old_multiset != new_multiset:
                candidates.update(record.number for record in old_entries)
                candidates.update(record.number for record in new_entries)
            old_numbers = set(old_multiset)
            new_numbers = set(new_multiset)
            if len(old_numbers) != 1 or len(new_numbers) != 1:
                # Heterogeneous numbers share a position: no single key
                # mapping can describe the change.
                scope_ambiguous = True
                continue
            old_number = next(iter(old_numbers))
            new_number = next(iter(new_numbers))
            if old_number == new_number:
                continue
            if len(old_entries) != len(new_entries):
                scope_ambiguous = True
                continue
            if old_number in mapping and mapping[old_number] != new_number:
                scope_ambiguous = True
                continue
            mapping[old_number] = new_number
            old_mapped_counts[old_number] += len(old_entries)
            new_mapped_counts[new_number] += len(new_entries)

        old_numbers = [record.number for record in old_records]
        new_numbers = [record.number for record in new_records]
        old_counts = Counter(old_numbers)
        new_counts = Counter(new_numbers)
        retained_numbers = set(old_numbers) - set(mapping)

        if len(set(mapping.values())) != len(mapping) or set(mapping.values()) & retained_numbers:
            scope_ambiguous = True
        for old_number, new_number in mapping.items():
            if old_counts[old_number] != old_mapped_counts[old_number]:
                scope_ambiguous = True
            if new_counts.get(new_number, 0) != new_mapped_counts[new_number]:
                scope_ambiguous = True

        rejected_by_scope[scope] = candidates
        if scope_ambiguous:
            ambiguous_any = True
            continue
        if not mapping:
            continue
        mapping_by_unit[scope] = mapping
        for old_number, new_number in mapping.items():
            new_record = next(record for record in new_records if record.number == new_number)
            renumbered.append(
                {
                    "old_number": old_number,
                    "new_number": new_number,
                    "name": new_record.name,
                    "unit": unit,
                    "style": style,
                }
            )

    if ambiguous_any:
        return {}, present_by_scope, [], True, rejected_by_scope

    renumbered.sort(key=lambda entry: (entry["unit"], entry["style"], entry["old_number"]))
    return mapping_by_unit, present_by_scope, renumbered, False, {}


def _replace_cached_lib_symbol(sch: Any, lib_id: str, raw: list) -> None:
    """Replace the cached ``lib_symbols`` entry for *lib_id* in memory.

    Mirrors :func:`_add_lib_symbol`: the parsed tree's element is swapped and
    the wrapper's lookup table is pointed at the same raw list, so both a
    subsequent read through :func:`_cached_lib_symbol_raw` and the final
    ``sch.write()`` see the new definition.
    """
    wrapper = sch.lib_symbols
    tree = wrapper._pv._tree
    for entry in tree:
        if isinstance(entry, list) and len(entry) > 1 and entry[1] == lib_id:
            # Slice assignment keeps the list object that the source tree (and
            # therefore sch.write()) holds, whether the entry is a raw list or
            # the tree behind a skip LibSymbol wrapper.
            entry[:] = raw
            wrapper._libsyms_by_id[lib_id] = entry
            return
    raise ValueError(f"lib_symbols cache entry for {lib_id!r} could not be replaced")


def _resolve_refresh_source(
    project_dir: str,
    nickname: str,
    symbol_name: str,
) -> tuple[Any, Any] | None:
    """Resolve the library record and symbol record for a refresh.

    Tries the nickname as registered, then the symbol-directory form
    ``<nickname>/<symbol>`` used by ``.kicad_symdir`` libraries.  The index
    manager itself is scoped to *project_dir*; no other scope is consulted.
    """
    mgr = _get_index_manager(project_dir)
    for library_name in (nickname, f"{nickname}/{symbol_name}"):
        lib_rec = mgr.get_library_by_name(library_name)
        if lib_rec is None:
            continue
        sym_rec = mgr.get_symbol(library_name, symbol_name)
        if sym_rec is not None:
            return lib_rec, sym_rec
    return None


def _refresh_diff(
    old_raw: list,
    new_raw: list,
    symbol_name: str,
) -> dict[str, Any]:
    """Return the structural diff between two symbol definitions.

    The top-level name is ignored (the cache stores ``"Library:Symbol"`` while
    the library stores the plain name); everything below it is compared
    structurally, so formatting, line endings and number spelling do not
    count as changes.
    """
    old_pins = _definition_pins(old_raw, symbol_name)
    new_pins = _definition_pins(new_raw, symbol_name)
    old_occurrences = _definition_pin_occurrences(old_raw, symbol_name)
    new_occurrences = _definition_pin_occurrences(new_raw, symbol_name)
    old_props = _definition_properties(old_raw)
    new_props = _definition_properties(new_raw)

    old_keys = set(old_pins)
    new_keys = set(new_pins)

    pins_added = [
        {
            "number": number,
            "name": new_pins[(unit, style, number)].name,
            "unit": unit,
            "style": style,
        }
        for unit, style, number in sorted(new_keys - old_keys)
    ]
    pins_removed = [
        {
            "number": number,
            "name": old_pins[(unit, style, number)].name,
            "unit": unit,
            "style": style,
        }
        for unit, style, number in sorted(old_keys - new_keys)
    ]

    pins_renamed: list[dict[str, Any]] = []
    pins_moved: list[dict[str, Any]] = []
    pins_modified: list[dict[str, Any]] = []
    for key in sorted(old_keys & new_keys):
        unit, style, number = key
        old_pin = old_pins[key]
        new_pin = new_pins[key]
        if old_pin.name != new_pin.name:
            pins_renamed.append(
                {
                    "number": number,
                    "old_name": old_pin.name,
                    "new_name": new_pin.name,
                    "unit": unit,
                    "style": style,
                }
            )
        old_at = [old_pin.x, old_pin.y, old_pin.angle]
        new_at = [new_pin.x, new_pin.y, new_pin.angle]
        if old_at != new_at:
            pins_moved.append(
                {
                    "number": number,
                    "name": new_pin.name,
                    "old_at": old_at,
                    "new_at": new_at,
                    "unit": unit,
                    "style": style,
                }
            )
        field_changes = [
            ("type", old_pin.pin_type, new_pin.pin_type),
            ("shape", old_pin.shape, new_pin.shape),
            ("length", old_pin.length, new_pin.length),
            ("hide", old_pin.hidden, new_pin.hidden),
        ]
        changed_fields = 0
        for field, old_value, new_value in field_changes:
            if old_value == new_value:
                continue
            changed_fields += 1
            pins_modified.append(
                {
                    "number": number,
                    "unit": unit,
                    "style": style,
                    "field": field,
                    "old": old_value,
                    "new": new_value,
                }
            )
        if (
            not changed_fields
            and old_pin.name == new_pin.name
            and old_at == new_at
            and _canonical_sexp(old_pin.node) != _canonical_sexp(new_pin.node)
        ):
            pins_modified.append(
                {
                    "number": number,
                    "unit": unit,
                    "style": style,
                    "field": "node",
                    "old": sexpdata.dumps(old_pin.node),
                    "new": sexpdata.dumps(new_pin.node),
                }
            )

    mapping, present_by_scope, pins_renumbered, renumber_ambiguous, rejected_numbers = (
        _infer_pin_renumbering(old_occurrences, new_occurrences)
    )

    pins_unclassified: list[dict[str, Any]] = []
    old_by_scope: dict[tuple[int, int], list[_LibPinRecord]] = {}
    new_by_scope: dict[tuple[int, int], list[_LibPinRecord]] = {}
    for record in old_occurrences:
        old_by_scope.setdefault((record.unit, record.style), []).append(record)
    for record in new_occurrences:
        new_by_scope.setdefault((record.unit, record.style), []).append(record)

    classified_entries = pins_renamed + pins_moved + pins_modified
    classified_keys: dict[tuple[int, int], set[tuple[int, int, str]]] = {}
    for entry in classified_entries:
        scope = (entry["unit"], entry["style"])
        classified_keys.setdefault(scope, set()).add(
            (entry["unit"], entry["style"], entry["number"])
        )
    added_keys: dict[tuple[int, int], set[tuple[int, int, str]]] = {}
    for entry in pins_added:
        scope = (entry["unit"], entry["style"])
        added_keys.setdefault(scope, set()).add((entry["unit"], entry["style"], entry["number"]))
    removed_keys: dict[tuple[int, int], set[tuple[int, int, str]]] = {}
    for entry in pins_removed:
        scope = (entry["unit"], entry["style"])
        removed_keys.setdefault(scope, set()).add((entry["unit"], entry["style"], entry["number"]))

    def _subtract_key(
        counter: Counter,
        record_by_key: dict[tuple[int, int, str], _LibPinRecord],
        key: tuple[int, int, str],
    ) -> None:
        record = record_by_key.get(key)
        if record is None:
            return
        canonical = _canonical_sexp(record.node)
        if counter.get(canonical, 0) > 0:
            counter[canonical] -= 1
            if counter[canonical] <= 0:
                del counter[canonical]

    def _subtract_number(
        counter: Counter,
        records: list[_LibPinRecord],
        number: str,
    ) -> None:
        # Inference only accepts a mapping when every occurrence of the number
        # belongs to it, so removing all occurrences cannot over-subtract.
        # Counter guards make this idempotent with the added/removed pass.
        for record in records:
            if record.number != number:
                continue
            canonical = _canonical_sexp(record.node)
            if counter.get(canonical, 0) > 0:
                counter[canonical] -= 1
                if counter[canonical] <= 0:
                    del counter[canonical]

    for scope in sorted(set(old_by_scope) | set(new_by_scope)):
        unit, style = scope
        old_records = old_by_scope.get(scope, [])
        new_records = new_by_scope.get(scope, [])
        old_counter = Counter(_canonical_sexp(record.node) for record in old_records)
        new_counter = Counter(_canonical_sexp(record.node) for record in new_records)
        if old_counter == new_counter:
            continue

        # Subtract exactly the occurrence nodes already described by the
        # number-keyed entries for this scope.  Whatever multiset difference
        # remains is a real change those entries did not account for.
        for key in classified_keys.get(scope, set()):
            _subtract_key(old_counter, old_pins, key)
            _subtract_key(new_counter, new_pins, key)
        for key in added_keys.get(scope, set()):
            _subtract_key(new_counter, new_pins, key)
        for key in removed_keys.get(scope, set()):
            _subtract_key(old_counter, old_pins, key)
        for entry in pins_renumbered:
            if (entry["unit"], entry["style"]) != scope:
                continue
            _subtract_number(old_counter, old_records, entry["old_number"])
            _subtract_number(new_counter, new_records, entry["new_number"])

        old_by_key = {_canonical_sexp(record.node): record for record in old_records}
        new_by_key = {_canonical_sexp(record.node): record for record in new_records}
        additions: list[dict[str, Any]] = []
        for key, count in (old_counter - new_counter).items():
            record = old_by_key[key]
            for _ in range(count):
                additions.append(
                    {
                        "number": record.number,
                        "unit": unit,
                        "style": style,
                        "old": _pin_occurrence_summary(record),
                        "new": None,
                    }
                )
        for key, count in (new_counter - old_counter).items():
            record = new_by_key[key]
            for _ in range(count):
                additions.append(
                    {
                        "number": record.number,
                        "unit": unit,
                        "style": style,
                        "old": None,
                        "new": _pin_occurrence_summary(record),
                    }
                )
        additions.sort(
            key=lambda entry: (
                entry["number"],
                str(entry["old"]),
                str(entry["new"]),
            )
        )
        pins_unclassified.extend(additions)

    properties_added = sorted(set(new_props) - set(old_props))
    properties_removed = sorted(set(old_props) - set(new_props))
    properties_changed = sorted(
        name
        for name in set(old_props) & set(new_props)
        if _canonical_sexp(old_props[name]) != _canonical_sexp(new_props[name])
    )
    old_property_order = list(old_props)
    new_property_order = list(new_props)
    properties_reordered = (
        sorted(old_property_order) == sorted(new_property_order)
        and old_property_order != new_property_order
    )

    graphics_changed = _definition_graphics(old_raw, symbol_name) != _definition_graphics(
        new_raw, symbol_name
    )
    changed = bool(
        pins_added
        or pins_removed
        or pins_renamed
        or pins_renumbered
        or pins_moved
        or pins_modified
        or pins_unclassified
        or properties_added
        or properties_removed
        or properties_changed
        or properties_reordered
        or graphics_changed
    )

    # A rejected renumber makes the per-key view describe changes that were
    # not applied (a shadowed rename, a spurious move/field change).  Keep
    # those facts out of the number-keyed lists; the ambiguity warning and
    # `pins_unclassified` carry the real signal.  `changed` was computed from
    # the unedited classification above, so the definition change is not lost.
    if rejected_numbers:

        def _not_rejected(entry: dict[str, Any]) -> bool:
            scope = (entry["unit"], entry["style"])
            return entry["number"] not in rejected_numbers.get(scope, set())

        pins_renamed = [entry for entry in pins_renamed if _not_rejected(entry)]
        pins_moved = [entry for entry in pins_moved if _not_rejected(entry)]
        pins_modified = [entry for entry in pins_modified if _not_rejected(entry)]

    return {
        "changed": changed,
        "pins_added": pins_added,
        "pins_removed": pins_removed,
        "pins_renamed": pins_renamed,
        "pins_renumbered": pins_renumbered,
        "pins_moved": pins_moved,
        "pins_modified": pins_modified,
        "pins_unclassified": pins_unclassified,
        "properties_added": properties_added,
        "properties_removed": properties_removed,
        "properties_changed": properties_changed,
        "properties_reordered": properties_reordered,
        "graphics_changed": graphics_changed,
        "renumber_mapping": mapping,
        "renumber_present": present_by_scope,
        "renumber_rejected": rejected_numbers,
        "renumber_ambiguous": renumber_ambiguous,
    }


def _do_update_schematic_symbol_from_library(
    schematic_path: str,
    project_dir: str,
    lib_id: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Core implementation of ``update_schematic_symbol_from_library``.

    Refreshes only the schematic's cached definition of *lib_id*.  Placements
    keep their position, rotation, unit, uuid, instances and every property;
    the one mechanical fix-up is rewriting ``(pin "<number>" …)`` keys when a
    pin number changed at the same position.  Wires, junctions, labels and
    other cached symbols are untouched.
    """
    if not schematic_path.endswith(".kicad_sch"):
        return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
    if not os.path.isfile(schematic_path):
        return {"error": f"Schematic file not found: {schematic_path!r}"}

    try:
        sch = safe_schematic(schematic_path)
    except Exception as exc:
        return {"error": f"Failed to open schematic: {exc}"}

    old_raw = _cached_lib_symbol_raw(sch, lib_id)
    if old_raw is None:
        available = [stored_id for stored_id, _ in _extract_cached_raw_entries(sch)][:5]
        hint = f" (available: {', '.join(map(repr, available))})" if available else ""
        return {"error": f"lib_id '{lib_id}' not found in the schematic's lib_symbols cache{hint}"}

    nickname, sep, symbol_name = lib_id.partition(":")
    if not sep or not nickname or not symbol_name:
        return {
            "error": (
                f"lib_id {lib_id!r} has no library nickname; "
                "pass a 'Library:Symbol' id so the definition can be resolved "
                "from a symbol library"
            )
        }

    try:
        resolved = _resolve_refresh_source(project_dir, nickname, symbol_name)
    except Exception as exc:
        return {"error": f"Failed to query the symbol index: {exc}"}
    if resolved is None:
        return {
            "error": (
                f"Library '{nickname}' / symbol '{symbol_name}' not found in the symbol index"
                f"{_not_found_scope(project_dir, hint=False)}"
            )
        }
    lib_rec, sym_rec = resolved

    try:
        new_raw = extract_lib_symbol_raw(
            lib_rec.file_path,
            sym_rec.file_index,
            symbol_name,
            lib_rec.mtime,
            lib_rec.file_size,
        )
    except Exception as exc:
        return {"error": f"Failed to extract lib symbol: {exc}"}

    warnings: list[str] = []
    try:
        new_raw = _resolve_extends_symbol(
            new_raw,
            lib_rec.library_name,
            project_path=project_dir,
            warnings=warnings,
        )
    except Exception as exc:
        return {"error": f"Failed to resolve extends chain: {exc}"}

    # Unit sub-symbols keep the plain name; only the top-level key is the
    # stored (qualified) lib id, exactly like _add_lib_symbol.
    new_raw = copy.deepcopy(new_raw)
    new_raw[1] = lib_id

    diff = _refresh_diff(old_raw, new_raw, symbol_name)

    affected_references = _references_using_lib_id(sch, lib_id)

    number_mapping: dict[tuple[int, int], dict[str, str]] = diff["renumber_mapping"]
    renumber_ambiguous = diff["renumber_ambiguous"]
    rejected_numbers: dict[tuple[int, int], set[str]] = diff["renumber_rejected"]
    if renumber_ambiguous:
        warnings.append(
            "could not infer a unique pin renumbering mapping; "
            "placement pin keys were left unchanged"
        )

    for entry in diff["pins_removed"]:
        scope = (entry["unit"], entry["style"])
        scoped_mapping = number_mapping.get(scope, {})
        if entry["number"] in scoped_mapping:
            # Renumbered at the same position and in the same unit/style: the
            # placement key was rewritten, not lost.
            continue
        if entry["number"] in rejected_numbers.get(scope, set()):
            warnings.append(
                f"pin number {entry['number']!r} (unit {entry['unit']}, "
                f"style {entry['style']}) no longer exists in the library; "
                "it may have been renumbered and the mapping was rejected - "
                "see the ambiguity warning"
            )
            continue
        warnings.append(
            f"pin {entry['number']!r} (name {entry['name']!r}, unit {entry['unit']}, "
            f"style {entry['style']}) was removed from the library; "
            "placement pin keys were kept"
        )
    for entry in diff["pins_moved"]:
        scope = (entry["unit"], entry["style"])
        if renumber_ambiguous and entry["number"] in rejected_numbers.get(scope, set()):
            # The per-key view sees a rejected renumber as a move; the
            # ambiguity warning is the truthful diagnostic.
            continue
        old_at = ", ".join(str(value) for value in entry["old_at"])
        new_at = ", ".join(str(value) for value in entry["new_at"])
        warnings.append(
            f"pin {entry['number']!r} (unit {entry['unit']}, style {entry['style']}) "
            f"moved from ({old_at}) to ({new_at}); attached wires were not moved"
        )

    placements_updated = 0
    if diff["changed"] and number_mapping:
        # Applied in memory even for dry_run: it only affects the parsed tree
        # (the file is never written), so the preview reports exactly what a
        # real run would rewrite.
        placements_updated, conflicts, scopes_seen = _rewrite_placement_pin_keys_per_unit(
            sch, lib_id, number_mapping, diff["renumber_present"]
        )
        for reference, unit, style, number in conflicts:
            renumber_ambiguous = True
            warnings.append(
                f"placement {reference or '<unknown>'!r} (unit {unit}, style {style}) "
                f"has conflicting renumber targets for pin {number!r}; "
                "its pin keys were left unchanged"
            )
        for unit, style in sorted(number_mapping):
            if unit == 0 or (unit, style) in scopes_seen:
                continue
            warnings.append(
                f"pin renumbering for unit {unit}, style {style} was not applied: "
                "no placement uses that unit/style and no pin keys needed rewriting"
            )

    backup_path: str | None = None
    if diff["changed"] and not dry_run:
        try:
            _replace_cached_lib_symbol(sch, lib_id, new_raw)
        except Exception as exc:
            return {"error": f"Failed to apply symbol definition: {exc}"}
        try:
            backup_path = save_schematic(schematic_path, sch)
        except Exception as exc:
            return {
                "error": (
                    "Failed to save schematic (the target file was not replaced; "
                    f"a backup or temporary file may remain): {exc}"
                )
            }

    return {
        "success": True,
        "lib_id": lib_id,
        "symbol_name": symbol_name,
        "library_name": nickname,
        "library_path": lib_rec.file_path,
        "changed": diff["changed"],
        "dry_run": dry_run,
        "backup_path": backup_path,
        "pins_added": diff["pins_added"],
        "pins_removed": diff["pins_removed"],
        "pins_renamed": diff["pins_renamed"],
        "pins_renumbered": diff["pins_renumbered"],
        "pins_moved": diff["pins_moved"],
        "pins_modified": diff["pins_modified"],
        "pins_unclassified": diff["pins_unclassified"],
        "properties_added": diff["properties_added"],
        "properties_removed": diff["properties_removed"],
        "properties_changed": diff["properties_changed"],
        "properties_reordered": diff["properties_reordered"],
        "graphics_changed": diff["graphics_changed"],
        "renumber_ambiguous": renumber_ambiguous,
        "affected_references": affected_references,
        "affected_count": len(affected_references),
        "placements_updated": placements_updated,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# MCP tool registration
# ---------------------------------------------------------------------------


def register_symbol_edit_tools(mcp: FastMCP) -> None:
    """Register all component editing tools with the MCP server."""

    @mcp.tool()
    async def add_symbol_to_schematic(
        schematic_path: str,
        library_name: str,
        symbol_name: str,
        x: float,
        y: float,
        rotation: int = 0,
        value: str | None = None,
        fields_autoplaced: bool = True,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Add a symbol from a KiCad library to a schematic.

        Looks up the symbol in the index database, extracts its definition
        from the library file, injects it into the schematic's lib_symbols
        block, and inserts a placed instance for every unit of the symbol.
        The library is resolved scoped to the target schematic's project
        (project sym-lib-table libraries included), matching how
        ``search_library_symbols`` reports them.
        Coordinates are mm in KiCad screen convention (**+Y is down**) and
        are auto-snapped to the 1.27 mm (50-mil) grid so pins land on KiCad's
        standard schematic grid and wires can connect to them. A backup
        (.kicad_sch.bak) is written before saving.

        For multi-unit symbols, additional units are auto-stacked below the
        anchor at +10 mm Y intervals.

        Args:
            schematic_path: Absolute path to the target .kicad_sch file.
            library_name: Library name as returned by ``search_library_symbols`` in
                the ``library_name`` field.  For KiCad 10 symdir-style
                libraries this is ``"TableName/FileBaseName"``
                (e.g. ``"Device/R_Small"``), not just the table name
                (e.g. not ``"Device"``).
            symbol_name: Symbol name within the library (e.g. "R").
            x: X placement coordinate in mm (will be aligned to 1.27 mm / 50-mil grid).
            y: Y placement coordinate in mm (will be aligned to 1.27 mm / 50-mil grid).
            rotation: Rotation in degrees; must be 0, 90, 180, or 270.
            value: Override for the Value property. Defaults to symbol_name.
            fields_autoplaced: When True (default) the placed symbol node is
                written with ``(fields_autoplaced yes)``, recording that the
                Reference/Value positions came from an autoplace pass.  When
                False the node is omitted and every property of the placed
                symbol carries ``(do_not_autoplace yes)``.  Either way the
                field coordinates are computed and written here (Reference
                ``FIELD_GAP`` = 2.6 mm above the pin-inclusive world bbox,
                Value a further 2.4 mm below the Reference, i.e. 0.2 mm
                above the bbox top); opening the schematic in KiCad does
                not reposition them — positions are recomputed only when the
                symbol is moved/rotated or autoplace is triggered again, and
                ``do_not_autoplace`` opts a field out of that pass.

        Returns:
            dict with keys: success (bool), reference_assigned, lib_id,
            units_added, position (with 50-mil grid-aligned coords),
            body_bbox (world-space union of all placed unit bboxes — ``None``
            for graphics-less symbols), warnings.
        """
        return _do_add_symbol(
            schematic_path=schematic_path,
            library_name=library_name,
            symbol_name=symbol_name,
            x=x,
            y=y,
            rotation=rotation,
            value=value,
            fields_autoplaced=fields_autoplaced,
        )

    @mcp.tool()
    async def create_symbol(
        library: str,
        symbol_name: str,
        pins: list[dict],
        reference_prefix: str = "U",
        value: str | None = None,
        body_width: float | None = None,
        body_height: float | None = None,
        project_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Create a brand-new symbol definition in a user symbol library.

        Unlike ``add_symbol_to_schematic`` (which pulls an *existing*
        definition from the indexed libraries), this tool generates a fresh
        single-unit symbol from the ``pins`` description: a rectangular body
        of 6.35 mm default width (or explicit ``body_width`` / ``body_height``)
        with one pin per entry, laid out automatically.

        The definition is written into the ``.kicad_sym`` library named by
        ``library``, which must already exist — call ``create_symbol_library``
        first.  The library is resolved through sym-lib-table, scoped to the
        project when *project_dir* is given (so a project-local library can
        be targeted); system libraries are refused.

        This tool is definition-only: it never touches a schematic.  To place
        an instance of the new symbol, call ``add_symbol_to_schematic``
        afterwards.

        Pin ``direction`` picks the body side the pin faces on:
        ``left`` / ``right`` / ``up`` / ``down``; pins on one side are spaced
        2.54 mm (100 mil) apart in counter-clockwise order (KiCad DIP
        convention).  Pin ``type`` must be one of: ``input``, ``output``,
        ``bidirectional``, ``tri_state``, ``passive``, ``free``,
        ``no_connect``, ``power_in``, ``power_out``, ``open_collector``,
        ``open_emitter``, ``unspecified``.

        The definition is registered under lib_id ``<library>:NAME``.

        Args:
            library: Name of the target symbol library (must already exist,
                create it with ``create_symbol_library`` first).
            symbol_name: Name for the new symbol. Must match
                ``^[A-Za-z][A-Za-z0-9_]*$`` (no leading digit).  Must not
                already exist in the library (no overwrite).
            pins: List of pin dicts, each ``{"number": str, "name": str,
                "type": str, "direction": str}``.  ``number`` must be unique.
                ``name`` is optional (defaults to "").  ``type`` and
                ``direction`` take the values listed above.
            reference_prefix: Reference prefix for the symbol's default
                reference property (e.g. "U" → U?). Defaults to "U".
            value: Value property text. Defaults to ``symbol_name``.
            body_width: Body width in mm (default 6.35). Enlarged if too
                small for the pins.
            body_height: Body height in mm (default derived from the pin
                span). Enlarged if too small for the pins.
            project_dir: Optional path to the project directory when the
                target library is project-local (``${KIPRJMOD}`` URI).
                Omit for global libraries.

        Returns:
            dict with keys: success (bool), lib_id, library, library_path,
            units_added, pin_count, warnings.  On failure returns
            ``{"error": ...}`` without a success key.
        """
        return _do_create_symbol(
            library=library,
            symbol_name=symbol_name,
            pins=pins,
            reference_prefix=reference_prefix,
            value=value,
            body_width=body_width,
            body_height=body_height,
            project_dir=project_dir,
        )

    @mcp.tool()
    async def create_symbol_library(
        name: str,
        project_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Create a new symbol library (``.kicad_sym``) and register it.

        Global form (default): creates ``<name>.kicad_sym`` under
        ``${KICAD..3RD_PARTY}/symbols`` and registers it in the global user
        sym-lib-table.  Project form (``project_dir`` given): creates
        ``<project_dir>/<name>.kicad_sym`` and registers it in the project's
        ``sym-lib-table`` (created if absent) with a ``${KIPRJMOD}`` URI.

        The library is created empty and indexed immediately, so
        ``search_library_symbols`` / ``list_symbol_libraries`` see it.  Call this
        **before** ``create_symbol`` — the latter requires an existing
        library.

        Fails (``{"error": ...}``) if the name is invalid, the library or
        file already exists (no silent overwrite), or the project directory
        does not exist.

        Args:
            name: Library nickname (sanitised to sym-lib-table-safe chars).
            project_dir: Optional project directory; when given the library
                is created project-local instead of in the global 3rd-party
                symbols directory.

        Returns:
            dict with keys: library (nickname), path (library file),
            table_path (sym-lib-table file written), registered (bool),
            indexed (symbol count in the index).
        """
        return _do_create_symbol_library(name=name, project_dir=project_dir)

    @mcp.tool()
    async def add_symbols_to_library(
        schematic_path: str,
        symbols: list[str],
        library: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Copy symbols from a schematic's lib_symbols cache into a library.

        Reads the target schematic (read-only — the schematic is never
        modified) and appends the raw definition of each requested symbol to
        the ``.kicad_sym`` file of *library*.

        ``symbols`` entries must be fully-qualified lib_ids (``"自定义:MYOP"``,
        ``"Device:R"``) — matching is exact on the full lib_id; plain names
        are rejected.  Entries already present in the target library
        are reported in ``skipped`` (never overwritten); entries not present
        in the schematic are reported in ``failed``.  The library is
        re-indexed afterwards.

        Args:
            schematic_path: Absolute path to the source .kicad_sch file.
            symbols: Non-empty list of fully-qualified lib_ids (``Library:Name``)
                to export.
            library: Target library nickname (must already exist, e.g. via
                ``create_symbol_library``).

        Returns:
            dict with keys: library, library_path, exported (list of
            ``<library>:<name>``), exported_count, failed (list of
            dicts with symbol/reason), failed_count, skipped, skipped_count,
            indexed.
        """
        return _do_add_symbol_to_library(
            schematic_path=schematic_path,
            symbols=symbols,
            library=library,
        )

    @mcp.tool()
    async def find_symbols_not_in_libraries(
        schematic_path: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List schematic symbols missing from all available symbol libraries.

        Read-only discovery: compares the lib_id of every symbol instance
        referenced by the schematic against the libraries actually available
        (project sym-lib-table, global user table, plus system libraries).
        Symbols whose ``(library, name)`` resolves to nothing are returned,
        consolidated per symbol with the reference designators that use it.

        Use this before ``add_symbols_to_library`` to see which cached custom
        symbols still need exporting.  ``create_symbol``-generated symbols
        only exist in the schematic cache until exported; placing them into
        a library makes them reusable and index-searchable.

        Args:
            schematic_path: Absolute path to the .kicad_sch file to inspect.

        Returns:
            dict with keys: missing (list of dicts with name, library,
            references, reference_count), missing_count, scope
            (the global/project library scope actually searched).
        """
        return await asyncio.to_thread(
            _do_find_symbols_not_in_libraries, schematic_path=schematic_path
        )

    @mcp.tool()
    async def remove_symbols_from_library(
        library: str,
        symbols: list[str],
        project_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Remove named symbol definitions from an existing symbol library.

        Modifies only the library ``.kicad_sym`` file — no schematic is
        ever touched.  Each requested plain symbol name must exist as a
        top-level definition of *library*; missing or unsafe names are
        reported in ``failed`` (valid names are still removed).  The
        library is re-indexed so removed symbols disappear from search.

        Removing the *last* symbol leaves a valid empty library file; use
        ``delete_symbol_library`` (empty-library-only) to remove the
        library itself.

        Args:
            library: Nickname of the target library as registered in
                sym-lib-table.
            symbols: Plain symbol names to remove (e.g. ["NINJA_IO"]).
                Must contain at least one entry.
            project_dir: Optional project directory used to resolve
                project-local libraries (``${KIPRJMOD}``).  Omit for
                global libraries.

        Returns:
            dict with keys: library, library_path, removed (list of
            ``Library:Name``), removed_count, failed (list of {symbol,
            reason}), failed_count, indexed; plus ``error`` on failure.
        """
        return _do_remove_symbol_from_library(
            library=library, symbols=symbols, project_dir=project_dir
        )

    @mcp.tool()
    async def update_library_symbol_pin(
        project_dir: str,
        lib_id: str,
        pins: list[dict[str, Any]],
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Rename pin numbers and/or names in a symbol library definition.

        Applies a batch of pin edits to the ``.kicad_sym`` definition in one
        atomic write, preserving every other byte of the file (formatting,
        line endings, other symbols).  Use this to fix symbol pins (e.g.
        ``P$1`` → ``1``) so they match the footprint pads.  Already-placed
        symbols keep their cached copy — call ``update_schematic_symbol_pin``
        as well to fix those schematics.

        The whole batch is validated against its final state before anything
        is written.  Selectors always match the pre-edit snapshot, so chains
        and cycles that form a valid permutation (``P$1 → 1``, ``1 → 2``)
        are accepted; only a newly introduced duplicate number is rejected.  Exactly
        one ``.bak`` and one write are produced, and the library is re-indexed
        once when something changed.

        A pin number is KiCad's identity for a physical connection, so every
        definition carrying it is edited together.  Numbers keep their
        uniqueness: a number already used inside the same part is rejected,
        while duplicates that already existed (KiCad's duplicate-pin jumpers)
        stay legal.  A new number that duplicates a pin KiCad resolves
        separately (another part of a multi-part symbol) is allowed and
        reported in ``warnings``.  Pin names are not required to be unique and
        may be empty.

        Args:
            project_dir: Project directory (or a file inside it). Its
                ``sym-lib-table`` is searched first, then the global table,
                and the re-index is scoped to it. Required: the project can
                hold project-local libraries (``${KIPRJMOD}``), so there is
                no global-only mode.
            lib_id: Target as ``"Library:Symbol"`` — nickname registered in
                sym-lib-table plus the plain symbol name inside that library.
            pins: Non-empty list (max 256) of edit dicts.  Each entry has
                ``pin_number`` (str, required selector), ``new_number``
                (str, optional) and ``new_name`` (str, optional); at least one
                of the two replacements is required.

        Returns:
            dict with keys: success, library_name, symbol_name, library_path,
            pins_requested, pins_changed, occurrences, changes, changed,
            backup_path, indexed, warnings; plus ``error`` on failure (no
            ``success``).  ``library_name`` and ``symbol_name`` are the two
            halves of *lib_id*.  Each ``changes`` entry reports ``pin_number``,
            ``old_number``/``old_name``, ``new_number``/``new_name`` and
            ``changed``.  ``pins_requested`` counts entries while
            ``pins_changed`` counts changed pin occurrences (one selector
            matching two pins yields 1 requested, 2 changed).
        """
        return await asyncio.to_thread(
            _do_update_library_symbol_pin,
            lib_id=lib_id,
            pins=pins,
            project_dir=project_dir,
        )

    @mcp.tool()
    async def update_schematic_symbol_pin(
        schematic_path: str,
        lib_id: str,
        pins: list[dict[str, Any]],
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Rename pin numbers and/or names in a schematic's cached symbol.

        KiCad renders the schematic's embedded ``lib_symbols`` copy, not the
        library file.  This tool applies a batch of pin edits to that cached
        entry for *lib_id* and rewrites the matching ``(pin "…" (uuid …))``
        keys of the affected placements, so skip still resolves the renamed
        pins after the change.  Renumbering uses one simultaneous pre-edit
        mapping, so chain/cycle renames never rewrite a key twice.  Wires,
        junctions, labels, ``instances``, properties and every other cached
        symbol are untouched.  All placed copies sharing *lib_id* pick up the
        change; every affected reference designator is reported.

        A pin number is KiCad's identity for a physical connection, so every
        definition carrying it is edited together and the instance pin keys of
        every placement of *lib_id* are rewritten.  Numbers keep their
        uniqueness: a number already used inside the same part is rejected,
        while duplicates that already existed (KiCad's duplicate-pin jumpers)
        stay legal.  A new number that duplicates a pin KiCad resolves
        separately (another part of a multi-part symbol) is allowed and
        reported in ``warnings``.  Pin names are not required to be unique and
        may be empty.

        The batch is validated against its final state before writing, with
        exactly one ``.kicad_sch.bak`` and one save.  The file is rewritten
        through the project's normal schematic save path (formatting is not
        preserved byte-for-byte).  To also fix future placements, call
        ``update_library_symbol_pin``.

        Args:
            schematic_path: Absolute path to the target ``.kicad_sch`` file.
            lib_id: The id exactly as stored as the key in the schematic's
                ``lib_symbols`` cache (``"Library:Symbol"`` for library
                symbols; a bare ``"R"`` when that is what the file stores).
                Lookup is an exact, case-sensitive match on that stored key:
                no format check, no nickname prefixing or stripping, and no
                fallback between ``"R"`` and ``"Device:R"``.  An unknown id
                returns the not-found error with up to five available ids.
            pins: Non-empty list (max 256) of edit dicts.  Each entry has
                ``pin_number`` (str, required selector), ``new_number``
                (str, optional) and ``new_name`` (str, optional); at least one
                of the two replacements is required.

        Returns:
            dict with keys: success, lib_id, symbol_name, pins_requested,
            pins_changed, occurrences, changes, changed, backup_path,
            affected_references, affected_count, placements_updated, warnings;
            plus ``error`` on failure (no ``success``).  Each ``changes`` entry
            reports ``pin_number``, ``old_number``/``old_name``,
            ``new_number``/``new_name`` and ``changed``.  ``pins_requested``
            counts entries while ``pins_changed`` counts changed pin
            occurrences (one selector matching two pins yields 1 requested, 2
            changed).
        """
        return await asyncio.to_thread(
            _do_update_schematic_symbol_pin,
            schematic_path=schematic_path,
            lib_id=lib_id,
            pins=pins,
        )

    @mcp.tool()
    async def update_schematic_symbol_from_library(
        schematic_path: str,
        project_dir: str,
        lib_id: str,
        dry_run: bool = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Replace a schematic's cached symbol definition with its library copy.

                KiCad renders the ``lib_symbols`` copy embedded in the schematic, not
                the ``.kicad_sym`` file, so editing a library never changes parts that
                are already placed.  This tool fetches the current definition of
                *lib_id* from the indexed library (expanding ``(extends …)`` variants
                into a self-contained entry) and replaces the cached definition:
                graphics, pins (number, name, electrical type, shape, position,
                length), unit/style sub-symbols, symbol-level flags and the
                definition's property nodes.  This is the fix for "Update Symbols from
                Library" after a library change (e.g. renamed pins).  To edit only pin
                numbers/names without touching anything else, use
                ``update_schematic_symbol_pin`` instead.

                **Definition-only scope.**  Placements are deliberately *not*
                refreshed: their position, rotation, mirror, unit, uuid, ``instances``
                and every property (Reference, Value, Footprint, Datasheet, custom
                fields and their positions) stay exactly as they are.  The only
                mechanical fix-up is that, when a pin number changed, each placement's
                ``(pin "<number>" (uuid …))`` keys are rewritten so skip can still
                resolve its pins — the same identity rule as
        ``update_schematic_symbol_pin`` instead.  Renumbering is inferred positionally
                and kept per unit/style; a placement only receives the maps for its own
                unit plus unit 0 (common pins), so a renumber in one unit can never
                touch another.  A placement is skipped (and reported) when its own-unit
                and unit-0 scopes disagree, or when one scope maps a number that the
                other scope retains.  Fully renumbered stacked pins (``1,1 -> 9,9`` at
                one position) map together; partial or heterogeneous stacked changes
                are rejected.  The mapping is rejected wholesale when it is not
                one-to-one or a target collides with a pin number that is deliberately
                retained; then keys are kept, ``renumber_ambiguous`` is true and a
                warning explains why.  Removed/moved diagnostics are qualified or
                suppressed when a rejected renumber would otherwise make them lie.  A
                pin removed from the library keeps its placement key (removing it would
                silently change netlist identity) and is warned about.  A pin that kept
                its number but moved is warned about; attached wires are not moved.
                Wires, junctions, labels, sheets and every other cached symbol are
                untouched.  The response always carries the structural diff, so a
                no-op is visible.

                ``changed`` is true iff at least one reported diff component differs
                (pin adds/removals/renames/renumbers/moves/field changes/unclassified
                occurrence changes, property adds/removals/changes/reordering, or
                graphics).  Formatting and the top-level name prefix are ignored; when
                nothing differs nothing is written and ``backup_path`` is null.  With
                ``dry_run`` the diff and ``changed`` are returned without writing
                anything (no ``.bak``, no ``.tmp``).  Otherwise the parsed tree is
                saved exactly once through the project's normal schematic save path,
                which creates a ``.kicad_sch.bak``; formatting is not preserved
                byte-for-byte.

                Args:
                    schematic_path: Absolute path to the target ``.kicad_sch`` file.
                    project_dir: Project directory (or a file inside it) scoping the
                        symbol index.  Only libraries visible in that scope are
                        consulted: project libraries plus the global libraries.
                    lib_id: The id exactly as stored as the key in the schematic's
                        ``lib_symbols`` cache, as ``"Library:Symbol"``.  The key must
                        contain a colon with both halves non-empty; a bare cached id
                        such as ``"R"`` cannot be resolved to a library and returns an
                        actionable error rather than guessing.  Unknown ids return the
                        not-found error with up to five available ids.
                    dry_run: Preview only.  The full diff and ``changed`` value are
                        returned, but the file is left byte-identical.

                Returns:
                    dict with keys: success, lib_id, symbol_name, library_name,
                    library_path, changed, dry_run, backup_path, pins_added,
                    pins_removed, pins_renamed, pins_renumbered, pins_moved,
                    pins_modified, pins_unclassified, properties_added, properties_removed,
                    properties_changed, properties_reordered, graphics_changed,
                    renumber_ambiguous, affected_references, affected_count,
                    placements_updated, warnings; plus ``error`` on failure (no
                    ``success``).  Each pin entry carries ``number`` and ``unit`` /
                    ``style``; ``pins_renamed`` adds ``old_name``/``new_name``,
                    ``pins_renumbered`` adds ``old_number``/``new_number``,
                    ``pins_moved`` reports ``old_at``/``new_at`` and ``pins_modified``
                    reports one ``field``/``old``/``new`` entry per changed pin field
                    (electrical type, shape, length, hide, or ``node`` for any other
                    pin-node difference).  ``pins_unclassified`` reports occurrence
                    changes that the number-keyed diff cannot attribute (for example a
                    stacked pin shadowed by an identical number) with ``old``/``new``
                    summaries.  Property lists carry property names;
                    ``properties_reordered`` reports a pure order change.
                    ``renumber_ambiguous`` is true when a mapping was rejected or a
                    placement had conflicting targets.  ``placements_updated`` counts
                    placements whose pin keys were rewritten;
                    ``affected_references`` lists every reference using *lib_id*.
        """
        return await asyncio.to_thread(
            _do_update_schematic_symbol_from_library,
            schematic_path=schematic_path,
            project_dir=project_dir,
            lib_id=lib_id,
            dry_run=dry_run,
        )

    @mcp.tool()
    async def delete_symbol_library(
        library: str,
        project_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Delete an **empty** symbol library (file, table entry, index).

        Refuses with an ``error`` when the library still contains any
        top-level symbol — only empty libraries can be deleted.  Empty it
        first with ``remove_symbols_from_library``.

        Args:
            library: Nickname of the library as registered in sym-lib-table.
            project_dir: Project directory when *library* is a project-local
                library (``${KIPRJMOD}`` URI).  Omit for global libraries.

        Returns:
            dict with keys: library, path, table_path, unregistered,
            table_backup, index_removed, deleted; plus ``error`` on
            failure.
        """
        return _do_delete_symbol_library(library=library, project_dir=project_dir)

    @mcp.tool()
    async def remove_symbol_from_schematic(
        schematic_path: str,
        references: list[str],
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Remove placed symbol units for one or more reference designators.

        Removes every ``(symbol ...)`` entry whose Reference property matches
        any entry in *references* (case-sensitive).  Also removes the
        corresponding ``(lib_symbols ...)`` entry when no other placed symbol
        still uses that lib_id.  A backup (.kicad_sch.bak) is written before
        saving.

        Pass a single-element list to remove just one component, or multiple
        elements to remove several in one operation.

        Args:
            schematic_path: Absolute path to the target .kicad_sch file.
            references: List of reference designators to remove (e.g. ["C1",
                "R3"]).  Must contain at least one entry.

        Returns:
            dict with keys: success (bool), total_removed_units (int),
            results (dict mapping each reference to its outcome), warnings.
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        if not os.path.isfile(schematic_path):
            return {"error": f"Schematic file not found: {schematic_path!r}"}
        if not references:
            return {"error": "references list must not be empty"}

        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        try:
            ref_set = set(references)

            # Collect units to remove grouped by reference.
            per_ref: dict[str, list] = {r: [] for r in references}
            removed_lib_ids: set[str] = set()
            try:
                for sym in sch.symbol:
                    try:
                        ref_val = sym.property.Reference.value
                    except AttributeError:
                        continue
                    if ref_val in ref_set:
                        per_ref[ref_val].append(sym)
                        with contextlib.suppress(AttributeError):
                            removed_lib_ids.add(sym.lib_id.value)
            except AttributeError:
                pass  # empty schematic

            # Delete collected units.
            results: dict[str, Any] = {}
            total_removed = 0
            for ref, units in per_ref.items():
                if not units:
                    results[ref] = {"error": f"No symbol with reference {ref!r} found"}
                else:
                    for sym in units:
                        sym.delete()
                    results[ref] = {"removed_units": len(units)}
                    total_removed += len(units)

            if total_removed == 0:
                return {
                    "error": "None of the specified references were found",
                    "results": results,
                    "success": False,
                }

            # Remove orphaned lib_symbols entries.
            warnings: list[str] = []
            remaining_lib_ids: set[str] = set()
            try:
                for sym in sch.symbol:
                    with contextlib.suppress(AttributeError):
                        remaining_lib_ids.add(sym.lib_id.value)
            except AttributeError:
                pass

            for lib_id in removed_lib_ids:
                if lib_id not in remaining_lib_ids:
                    try:
                        del sch.lib_symbols[lib_id]
                    except Exception as exc:
                        warnings.append(f"Could not remove lib_symbol {lib_id!r}: {exc}")

            try:
                save_schematic(schematic_path, sch)
            except Exception as exc:
                return {"error": f"Failed to save schematic: {exc}"}

            return {
                "success": True,
                "total_removed_units": total_removed,
                "results": results,
                "warnings": warnings,
                "file_modified": schematic_path,
                "backup_path": schematic_path + ".bak",
            }

        except Exception as exc:
            log.exception("Unexpected error in remove_symbol_from_schematic")
            return {"error": str(exc), "success": False}

    @mcp.tool()
    async def set_symbol_property(
        schematic_path: str,
        items: list[dict[str, Any]],
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Set or add a property and/or the KiCad boolean flags on placed
        schematic components.

        Each *items* entry carries either a ``(property_name,
        property_value)`` pair, an ``attributes`` mapping, or both; all
        entries are applied in one parse + one save (single ``.bak``).  If
        the property already exists on a component it is updated in-place;
        otherwise a new property is created by cloning the existing
        ``Value`` property entry and renaming it.  ``attributes`` sets the
        placed symbol's ``exclude_from_sim``, ``in_bom``, ``on_board`` and
        ``dnp`` flags, updating an existing flag node or inserting a missing
        one (flags not named in ``attributes`` are left untouched).  The
        operation is applied to every unit that shares the given reference
        designator.

        Partial-apply: an item whose reference cannot be found keeps its
        own error in ``results`` while the remaining items are still
        applied and saved.  Duplicate references, empty items, or unknown
        item fields are rejected up front.  ``attributes`` must be a
        non-empty dict whose keys come from the four flag names and whose
        values are real Python bools; a ``property_name`` equal to a flag
        name is rejected (flags are not properties).

        Args:
            schematic_path: Absolute path to the target .kicad_sch file.
            items: List of per-component specs, e.g. ``[{"reference":
                "R1", "property_name": "Value", "property_value": "22k"},
                {"reference": "U3", "property_name": "MPN",
                "property_value": "RC0402FR-0710KL"},
                {"reference": "R2", "attributes": {"dnp": True,
                "in_bom": False}}]``.  Keys:
                ``reference`` (str, required, unique), ``property_name``
                (str, required with ``property_value``), ``property_value``
                (str, required with ``property_name``; an empty string is a
                valid value), ``attributes`` (optional non-empty dict with
                any subset of the four flag names as keys and bools as
                values).  An entry must carry at least one of the property
                pair or ``attributes``.

        Returns:
            dict with keys: success (bool — every target applied),
            results (list of per-reference dicts: {reference, success,
            units_updated, units_where_updated, units_where_added,
            attributes_applied, action} or {reference, error}), count,
            applied_count, failure_count, file_modified, backup_path.
            ``units_where_updated`` / ``units_where_added`` count property
            writes only; ``attributes_applied`` lists the flags written
            (sorted) and ``action`` is ``"attributes"`` when only flags were
            requested.
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        if not os.path.isfile(schematic_path):
            return {"error": f"Schematic file not found: {schematic_path!r}"}
        _ITEM_KEYS = {"reference", "property_name", "property_value", "attributes"}
        if not items:
            return {"error": "items must not be empty"}
        for item in items:
            if not isinstance(item, dict):
                return {
                    "error": (
                        "each item must be a dict with reference and either "
                        "property_name/property_value or attributes"
                    )
                }
            unknown = set(item) - _ITEM_KEYS
            if unknown:
                return {
                    "error": f"Unknown item fields: {sorted(unknown)}. Valid: {sorted(_ITEM_KEYS)}"
                }
            ref = item.get("reference")
            if not isinstance(ref, str) or not ref:
                return {"error": "items must not contain empty or missing references"}

            has_name = "property_name" in item
            has_value = "property_value" in item
            if has_name != has_value:
                return {"error": "items must provide property_name and property_value together"}
            has_property = has_name and has_value
            if has_property:
                if not isinstance(item["property_name"], str) or not item["property_name"]:
                    return {"error": "items must contain a non-empty property_name"}
                if not isinstance(item["property_value"], str):
                    return {"error": "items must contain a string property_value"}
                if item["property_name"] in _SYMBOL_FLAG_NAME_SET:
                    return {
                        "error": (
                            f"property_name {item['property_name']!r} is a symbol flag, "
                            "not a property; use the attributes field instead"
                        )
                    }

            has_attributes = "attributes" in item
            if has_attributes:
                attributes = item["attributes"]
                if not isinstance(attributes, dict):
                    return {"error": "attributes must be a dict"}
                if not attributes:
                    return {"error": "attributes must not be empty"}
                unknown_attributes = set(attributes) - _SYMBOL_FLAG_NAME_SET
                if unknown_attributes:
                    return {
                        "error": (
                            f"Unknown attributes: {sorted(unknown_attributes)}. "
                            f"Valid: {sorted(_SYMBOL_FLAG_NAME_SET)}"
                        )
                    }
                for attr_name, attr_value in attributes.items():
                    if not isinstance(attr_value, bool):
                        return {
                            "error": (
                                f"attributes[{attr_name!r}] must be a bool, "
                                f"got {type(attr_value).__name__}"
                            )
                        }

            if not has_property and not has_attributes:
                return {
                    "error": "each item must contain property_name/property_value or attributes"
                }
        refs = [item["reference"] for item in items]
        if len(set(refs)) != len(refs):
            return {"error": "items must not contain duplicate references"}

        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        try:

            def apply_one(
                ref: str,
                name: str | None,
                value: str | None,
                attributes: dict[str, bool] | None,
            ) -> dict[str, Any]:
                """Apply the property and/or flags to every unit sharing *ref*."""
                units: list[Any] = []
                try:
                    for sym in sch.symbol:
                        try:
                            if sym.property.Reference.value == ref:
                                units.append(sym)
                        except AttributeError:
                            continue
                except AttributeError:
                    pass

                if not units:
                    return {"error": f"No symbol with reference {ref!r} found", "reference": ref}

                updated_count = 0
                added_count = 0
                for sym in units:
                    if name is not None:
                        existing = _find_property_by_name(sym, name)
                        if existing is not None:
                            existing.value = value
                            updated_count += 1
                        else:
                            # Clone the Value property to create a new entry with
                            # the correct structure (at, effects), then rename
                            # and set it.
                            new_prop = sym.property.Value.clone()
                            new_prop.name = name
                            new_prop.value = value
                            # Non-standard properties are hidden by default in
                            # KiCad (only Reference and Value are visible on the
                            # canvas).  Inject (hide yes) into the effects node of
                            # the cloned property when needed.
                            if name not in _STANDARD_VISIBLE_PROPERTIES:
                                raw_tree = new_prop._pv._tree
                                for child in raw_tree:
                                    if (
                                        isinstance(child, list)
                                        and len(child) >= 1
                                        and isinstance(child[0], sexpdata.Symbol)
                                        and child[0].value() == "effects"
                                    ):
                                        child.append(
                                            [sexpdata.Symbol("hide"), sexpdata.Symbol("yes")]
                                        )
                                        break
                            added_count += 1
                    if attributes:
                        _apply_symbol_flags(sym, attributes)

                if name is not None:
                    if added_count > 0 and updated_count > 0:
                        action = "mixed"
                    elif added_count > 0:
                        action = "added"
                    else:
                        action = "updated"
                else:
                    action = "attributes"

                return {
                    "success": True,
                    "reference": ref,
                    "units_updated": len(units),
                    "units_where_updated": updated_count,
                    "units_where_added": added_count,
                    "attributes_applied": sorted(attributes) if attributes else [],
                    "action": action,
                }

            results: list[dict[str, Any]] = []
            for item in items:
                ref = item["reference"]
                try:
                    results.append(
                        apply_one(
                            ref,
                            item.get("property_name"),
                            item.get("property_value"),
                            item.get("attributes"),
                        )
                    )
                except Exception as exc:
                    log.warning("set_symbol_property: reference %r failed: %s", ref, exc)
                    results.append({"error": f"{ref}: {exc}", "reference": ref})

            applied_count = sum(1 for r in results if r.get("success"))

            if applied_count < len(results):
                # A failed item may have partially mutated the in-memory tree
                # before raising (clone() attaches the new property, then the
                # rename/hide steps could fail).  Rebuild from the pristine
                # file and re-apply only the successful items so a reported
                # failure never persists (partial-apply contract).
                sch = safe_schematic(schematic_path)
                for r, item in zip(results, items):
                    if r.get("success"):
                        apply_one(
                            item["reference"],
                            item.get("property_name"),
                            item.get("property_value"),
                            item.get("attributes"),
                        )

            if applied_count > 0:
                try:
                    save_schematic(schematic_path, sch)
                except Exception as exc:
                    return {"error": f"Failed to save schematic: {exc}"}

            return {
                "success": applied_count == len(results) and len(results) > 0,
                "results": results,
                "count": len(results),
                "applied_count": applied_count,
                "failure_count": len(results) - applied_count,
                "file_modified": schematic_path if applied_count > 0 else None,
                "backup_path": schematic_path + ".bak" if applied_count > 0 else None,
            }

        except Exception as exc:
            log.exception("Unexpected error in set_symbol_property")
            return {"error": str(exc), "success": False}

    @mcp.tool()
    async def rename_symbol(
        schematic_path: str,
        symbol_uuid: str,
        target_reference: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Rename a symbol's reference designator in a schematic.

        Identifies the symbol by *symbol_uuid* (the ``uuid`` field from the
        ``.kicad_sch`` s-expression, returned by ``extract_schematic_netlist``
        in the ``uuid`` field of each component entry).  Once the anchor unit
        is located its current ``Reference`` property is read, and then every
        unit sharing that reference designator is updated together.

        A backup (.kicad_sch.bak) is written before saving.

        If *target_reference* is omitted, the next available reference for the
        same prefix is auto-assigned (scanning all project ``*.kicad_sch``
        files to avoid cross-sheet conflicts).

        Args:
            schematic_path: Absolute path to the target .kicad_sch file.
            symbol_uuid: UUID of any placed unit of the symbol to rename
                (e.g. ``"a27313ed-36db-4154-9e69-a66c07529185"``).  Obtain
                this from ``extract_schematic_netlist`` → component ``uuid``.
            target_reference: New reference designator (e.g. ``"R10"``).
                When ``None`` (default), the next free reference for the same
                prefix is assigned automatically.

        Returns:
            dict with keys: success (bool), current_reference (the reference
            before the rename), target_reference (the final reference used),
            units_updated (int), file_modified, backup_path, and
            auto_assigned (bool, ``True`` when *target_reference* was
            auto-generated).
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        if not os.path.isfile(schematic_path):
            return {"error": f"Schematic file not found: {schematic_path!r}"}
        if not symbol_uuid:
            return {"error": "symbol_uuid must not be empty"}

        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        try:
            # Find the anchor unit by UUID to determine current_reference.
            anchor: Any | None = None
            try:
                for sym in sch.symbol:
                    try:
                        if sym.uuid.value == symbol_uuid:
                            anchor = sym
                            break
                    except AttributeError:
                        continue
            except AttributeError:
                pass

            if anchor is None:
                return {"error": f"No symbol with UUID {symbol_uuid!r} found"}

            try:
                current_reference = anchor.property.Reference.value
            except AttributeError:
                return {"error": f"Symbol with UUID {symbol_uuid!r} has no Reference property"}

            if target_reference is not None and current_reference == target_reference:
                return {"error": "current_reference and target_reference are the same"}

            # Collect all units sharing current_reference (the full component).
            units: list[Any] = []
            try:
                for sym in sch.symbol:
                    try:
                        if sym.property.Reference.value == current_reference:
                            units.append(sym)
                    except AttributeError:
                        continue
            except AttributeError:
                pass

            # Auto-assign target_reference if not provided.
            auto_assigned = False
            if target_reference is None:
                prefix_match = re.match(r"^([A-Za-z]+)", current_reference)
                prefix = prefix_match.group(1) if prefix_match else "U"
                target_reference = _next_reference(sch, prefix, schematic_path=schematic_path)
                auto_assigned = True

            # Check that target_reference does not already exist (skip the
            # symbol being renamed itself).
            for sym in sch.symbol:
                try:
                    if sym not in units and sym.property.Reference.value == target_reference:
                        return {
                            "error": f"Target reference {target_reference!r} already exists in this schematic"
                        }
                except AttributeError:
                    continue

            # Update the Reference property on every unit.
            for sym in units:
                ref_prop = _find_property_by_name(sym, "Reference")
                if ref_prop is not None:
                    ref_prop.value = target_reference
                else:
                    return {"error": f"Symbol {current_reference!r} has no Reference property"}
                # Also update instances.path.reference — KiCad uses this as the
                # authoritative display reference.
                _update_instance_reference(sym, target_reference)

            try:
                save_schematic(schematic_path, sch)
            except Exception as exc:
                return {"error": f"Failed to save schematic: {exc}"}

            return {
                "success": True,
                "current_reference": current_reference,
                "target_reference": target_reference,
                "auto_assigned": auto_assigned,
                "units_updated": len(units),
                "file_modified": schematic_path,
                "backup_path": schematic_path + ".bak",
            }

        except Exception as exc:
            log.exception("Unexpected error in rename_symbol")
            return {"error": str(exc), "success": False}

    @mcp.tool()
    async def list_symbol_properties(
        schematic_path: str,
        references: list[str],
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List properties of one or more **placed schematic symbols** (.kicad_sch).

        Object: components placed in a schematic — not library symbol
        definitions and not PCB footprints.
        Key: a single ``schematic_path`` plus a non-empty ``references`` list;
        one payload is returned per reference.
        Returns: per-reference ``properties`` list of {name, value}; no
        geometry, position, or nets.
        Use instead: ``get_library_symbol`` / ``get_library_symbol_pins`` for the library
        definition and pin data, and ``get_footprint`` for PCB placement geometry.
        For the library footprint definition use ``get_library_footprint``.

        Returns every ``(property ...)`` entry found on the first unit of the
        component identified by *reference*.  All units of a multi-unit
        symbol share the same property list, so reading from the first unit
        is sufficient.  The placed symbol's boolean flags are reported
        separately in ``attributes`` (``exclude_from_sim``, ``in_bom``,
        ``on_board``, ``dnp``; ``true``/``false``, or ``null`` when the node
        is missing or its value is not recognised).  They are not
        ``(property ...)`` entries, so they never appear in ``properties``;
        like the property list they are read from the first unit, and all
        units of a multi-unit symbol should agree on them.

        Args:
            schematic_path: Absolute path to the target .kicad_sch file.
            references: Reference designators of the components to inspect
                (e.g. ["R1", "U3"]).  Must be non-empty and unique.

        Returns:
            dict with keys: success (bool — every component found),
            results (list of per-component dicts: {success, reference,
            properties (list of {name (str), value (str)}), attributes
            (dict of the four flag names → bool or None)}, or
            {reference, error} for components not found), count,
            failure_count.
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        if not os.path.isfile(schematic_path):
            return {"error": f"Schematic file not found: {schematic_path!r}"}
        if not references:
            return {"error": "references must not be empty"}
        if any(not isinstance(r, str) or not r for r in references):
            return {"error": "references must not contain empty designators"}
        if len(set(references)) != len(references):
            return {"error": "references must not contain duplicates"}

        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        def props_one(ref: str) -> dict[str, Any]:
            # Find the first unit with the given reference.
            first_unit: Any | None = None
            try:
                for sym in sch.symbol:
                    try:
                        if sym.property.Reference.value == ref:
                            first_unit = sym
                            break
                    except AttributeError:
                        continue
            except AttributeError:
                pass

            if first_unit is None:
                return {
                    "reference": ref,
                    "error": f"No symbol with reference {ref!r} found",
                }

            properties: list[dict[str, str]] = []
            try:
                for prop in first_unit.property:
                    try:
                        name = prop.children[0]
                        value = prop.value
                        properties.append({"name": str(name), "value": str(value)})
                    except (AttributeError, IndexError):
                        continue
            except AttributeError:
                pass

            return {
                "success": True,
                "reference": ref,
                "properties": properties,
                "attributes": {
                    flag_name: _read_symbol_flag(first_unit, flag_name)
                    for flag_name in _SYMBOL_FLAG_NAMES
                },
            }

        try:
            results = [props_one(ref) for ref in references]
        except Exception as exc:
            log.exception("Unexpected error in list_symbol_properties")
            return {"error": str(exc), "success": False}

        failure_count = sum(1 for r in results if "error" in r)
        return {
            "success": failure_count == 0,
            "results": results,
            "count": len(results),
            "failure_count": failure_count,
        }

    @mcp.tool()
    async def set_symbol_text(
        schematic_path: str,
        items: list[dict[str, Any]],
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Set geometry and visibility of a placed symbol's text field.

        Use this to fix overlapping or misplaced schematic fields: move a
        property's text, rotate it, align it, or hide/show it.  It never
        changes the property's value (use ``set_symbol_property``) and never
        moves the symbol body (use ``schematic_apply_placement_plan``).

        Coordinates are mm, **+Y down**.  ``x``/``y`` are the **field text's
        own absolute schematic coordinates** — KiCad 10 stores a placed
        symbol's ``(property ... (at 163.83 104.1399 0))`` in drawing
        coordinates, not as an offset from the symbol.  ``relative_x`` /
        ``relative_y`` are offsets from the unit's own ``(at x y)`` anchor
        (``world = anchor + offset``); on a symbol with more than one unit
        placed in this file each unit resolves them against its own anchor.
        Absolute ``x``/``y`` is rejected when the reference has more than one
        unit placed in this file because one absolute point cannot describe
        every unit — use ``relative_*`` there (a multi-unit part with a single
        unit placed here is accepted).  A ``relative_*`` item for a unit whose
        ``(at ...)`` node is missing is a per-item error rather than being
        written near the drawing origin.  The absolute (``x``/``y``) and
        relative (``relative_x``/``relative_y``) families are mutually
        exclusive per item.

        ``property_name`` is required and must match an **existing** property
        case-insensitively; the matched node's original spelling is kept.
        Symbol flags (``dnp``/``in_bom``/``on_board``/``exclude_from_sim``)
        are not properties and are rejected — use ``set_symbol_property``'s
        ``attributes``.  ``rotation_deg`` accepts an int or a float (``90.0``
        is valid), is rounded to an int, and is normalized to ``[0, 360)``.
        ``justify`` is a list drawn from ``left``/``right``/``top``/``bottom``
        (case-insensitive, stored lowercase); ``[]`` clears alignment to
        centred, and opposing flags (``left``+``right`` or
        ``top``+``bottom``) are rejected.  Non-alignment tokens already in
        the node (``mirror``) are preserved across a justify write and may be
        passed through unchanged.  ``visible=False`` writes a
        **property-level** ``(hide yes)`` immediately after ``(at ...)``
        (before ``(show_name ...)``/``(do_not_autoplace ...)``/
        ``(effects ...)``); ``visible=True`` removes both property-level and
        effects-level hide markers.  Emitted property children follow KiCad's
        order: ``at``, ``hide``, ``show_name``, ``do_not_autoplace``,
        ``effects``.

        A coordinate write (``x``/``y``/``relative_x``/``relative_y``/
        ``rotation_deg``) marks the field ``(do_not_autoplace yes)``: the
        auto-placer then leaves that field alone instead of re-deriving its
        position from the body bounding box.  The field is still translated
        with the symbol and, when the symbol rotates, its offset is rotated
        around the anchor, preserving its position relative to the body — it
        is not frozen at fixed absolute sheet coordinates.  This deliberately
        differs from KiCad 10.0, where a field with autoplace suppressed keeps
        its absolute position through a rotation because only the
        symbol-position delta is applied; a schematic written here and then
        rotated in KiCad can place a marked field differently than KiCad
        would, and vice versa.  An **unmarked** Reference/Value is re-derived
        from the new body bounding box when the symbol rotates.  A
        ``justify``-only or ``visible``-only write does not mark the field.

        All items are processed in one parse + one save (single ``.bak``).
        Partial-apply: because property presence and multi-unit checks need
        the parsed file, an item that fails them keeps its own error in
        ``results`` while the remaining items are still applied and saved.
        Unknown item keys, missing/empty ``property_name``, duplicate
        ``(reference, property_name)`` pairs, invalid numbers/rotations/
        justify flags, and absolute+relative mixing are rejected up front
        without touching disk.

        Args:
            schematic_path: Absolute path to the target .kicad_sch file.
            items: List of per-field specs.  Keys: ``reference`` (str,
                required), ``property_name`` (str, required, no default),
                ``x``/``y`` (absolute drawing mm), ``relative_x``/
                ``relative_y`` (mm offset from the unit anchor),
                ``rotation_deg`` (int or float), ``justify`` (list of
                ``left``/``right``/``top``/``bottom`` plus pass-through
                tokens such as ``mirror``), ``visible`` (bool).
                Each item must set at least one geometry key.
            ctx: MCP context (unused).

        Returns:
            dict with keys: success (bool — every item applied and count >
            0), results (list in item order: {success, reference,
            property_name, previous} where ``previous`` holds the original
            values of only the keys that item changed, read from the first
            unit placed in this file, or {error, reference, property_name}),
            count, applied_count, failure_count,
            backup_path (str or None), schematic_path.
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        if not os.path.isfile(schematic_path):
            return {"error": f"Schematic file not found: {schematic_path!r}"}
        if not isinstance(items, list) or not items:
            return {"error": "items must not be empty"}
        flag_names = {flag.casefold() for flag in _SYMBOL_FLAG_NAME_SET}
        for item in items:
            if not isinstance(item, dict):
                return {"error": "each item must be a dict"}
            unknown = set(item) - _SYMBOL_TEXT_ITEM_KEYS
            if unknown:
                return {
                    "error": (
                        f"Unknown item fields: {sorted(unknown)}. "
                        f"Valid: {sorted(_SYMBOL_TEXT_ITEM_KEYS)}"
                    )
                }
            ref = item.get("reference")
            if not isinstance(ref, str) or not ref:
                return {"error": "items must not contain empty or missing references"}
            name = item.get("property_name")
            if not isinstance(name, str) or not name:
                return {"error": "each item must contain a non-empty property_name"}
            if name.casefold() in flag_names:
                return {
                    "error": (
                        f"property_name {name!r} is a symbol flag, not a property; "
                        "use set_symbol_property's attributes field instead"
                    )
                }
            if not (_SYMBOL_TEXT_GEOMETRY_KEYS & set(item)):
                return {
                    "error": (
                        f"item for {ref!r} ({name!r}) must set at least one geometry "
                        f"field: {sorted(_SYMBOL_TEXT_GEOMETRY_KEYS)}"
                    )
                }
            has_absolute = bool({"x", "y"} & set(item))
            has_relative = bool({"relative_x", "relative_y"} & set(item))
            if has_absolute and has_relative:
                return {
                    "error": (
                        f"item for {ref!r} ({name!r}) must not mix absolute (x/y) "
                        "and relative (relative_x/relative_y) coordinates"
                    )
                }
            for key in _SYMBOL_TEXT_COORDINATE_KEYS:
                if key not in item:
                    continue
                value = item[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return {"error": (f"{key} must be a number in mm, got {type(value).__name__}")}
                try:
                    numeric = float(value)
                except (OverflowError, ValueError):
                    return {"error": f"{key} must be a finite number"}
                if not math.isfinite(numeric):
                    return {"error": f"{key} must be a finite number"}
            if "rotation_deg" in item:
                rotation = item["rotation_deg"]
                if isinstance(rotation, bool) or not isinstance(rotation, (int, float)):
                    return {
                        "error": (
                            "rotation_deg must be a number (int or float), got "
                            f"{type(rotation).__name__}"
                        )
                    }
                try:
                    numeric_rotation = float(rotation)
                except (OverflowError, ValueError):
                    return {"error": "rotation_deg must be a finite number"}
                if not math.isfinite(numeric_rotation):
                    return {"error": "rotation_deg must be a finite number"}
            if "justify" in item:
                justify = item["justify"]
                if not isinstance(justify, list) or any(
                    not isinstance(flag, str) for flag in justify
                ):
                    return {"error": "justify must be a list of flag strings"}
                flags = [flag.lower() for flag in justify]
                invalid = set(flags) - _PROPERTY_JUSTIFY_ALLOWED
                if invalid:
                    return {
                        "error": (
                            f"invalid justify flags: {sorted(invalid)}. "
                            f"Valid: {sorted(_PROPERTY_JUSTIFY_ALLOWED)}"
                        )
                    }
                if "left" in flags and "right" in flags:
                    return {"error": "justify must not contain both 'left' and 'right'"}
                if "top" in flags and "bottom" in flags:
                    return {"error": "justify must not contain both 'top' and 'bottom'"}
            if "visible" in item and not isinstance(item["visible"], bool):
                return {"error": "visible must be a boolean"}

        pairs = [(item["reference"], item["property_name"].casefold()) for item in items]
        if len(set(pairs)) != len(pairs):
            return {"error": "items must not contain duplicate (reference, property_name) pairs"}

        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        def apply_one(item: dict[str, Any]) -> dict[str, Any]:
            ref: str = item["reference"]
            requested_name: str = item["property_name"]
            units: list[Any] = []
            try:
                for sym in sch.symbol:
                    try:
                        if sym.property.Reference.value == ref:
                            units.append(sym)
                    except AttributeError:
                        continue
            except AttributeError:
                pass
            if not units:
                return {
                    "error": f"No symbol with reference {ref!r} found",
                    "reference": ref,
                    "property_name": requested_name,
                }
            if len(units) > 1 and ({"x", "y"} & set(item)):
                return {
                    "error": (
                        f"{ref}: absolute x/y is rejected because {len(units)} units "
                        "of this reference are placed in this file — each unit has "
                        "its own anchor; use relative_x/relative_y instead"
                    ),
                    "reference": ref,
                    "property_name": requested_name,
                }
            if {"relative_x", "relative_y"} & set(item):
                for sym in units:
                    if _try_symbol_anchor(sym) is None:
                        return {
                            "error": (
                                f"{ref}: unit {_symbol_unit(sym)} has no (at ...) "
                                "anchor; relative_x/relative_y cannot be resolved "
                                "— use absolute x/y or repair the symbol first"
                            ),
                            "reference": ref,
                            "property_name": requested_name,
                        }

            property_nodes: list[list] = []
            canonical_name: str | None = None
            for sym in units:
                raw_tree = _symbol_raw_tree(sym)
                node = (
                    _property_node_by_name_casefold(raw_tree, requested_name)
                    if raw_tree is not None
                    else None
                )
                if node is None:
                    available = _available_property_names(raw_tree or [])
                    return {
                        "error": (
                            f"{ref}: property {requested_name!r} not found; "
                            f"available properties: {available}"
                        ),
                        "reference": ref,
                        "property_name": requested_name,
                    }
                property_nodes.append(node)
                if canonical_name is None:
                    canonical_name = _property_name(node) or requested_name

            first_node = property_nodes[0]
            first_anchor = _symbol_anchor(units[0])
            if _property_child(first_node, "at") is None:
                first_x, first_y, first_rot = first_anchor[0], first_anchor[1], 0
            else:
                first_x, first_y, first_rot = _get_property_at(first_node)

            # ``previous`` reports the first unit placed in this file; the
            # geometry is then applied to every placed unit of the reference.
            previous: dict[str, Any] = {}
            geometry: dict[str, Any] = {}
            if "x" in item:
                previous["x"] = round(first_x, 4)
                geometry["x"] = float(item["x"])
            if "y" in item:
                previous["y"] = round(first_y, 4)
                geometry["y"] = float(item["y"])
            if "relative_x" in item:
                previous["relative_x"] = round(first_x - first_anchor[0], 4)
                geometry["relative_x"] = float(item["relative_x"])
            if "relative_y" in item:
                previous["relative_y"] = round(first_y - first_anchor[1], 4)
                geometry["relative_y"] = float(item["relative_y"])
            if "rotation_deg" in item:
                previous["rotation_deg"] = int(first_rot)
                geometry["rotation_deg"] = float(item["rotation_deg"])
            if "justify" in item:
                previous["justify"] = _property_justify_flags(first_node)
                geometry["justify"] = list(dict.fromkeys(flag.lower() for flag in item["justify"]))
            if "visible" in item:
                previous["visible"] = _property_visible(first_node)
                geometry["visible"] = item["visible"]

            for sym, node in zip(units, property_nodes):
                _write_property_geometry(node, geometry, _symbol_anchor(sym))
            return {
                "success": True,
                "reference": ref,
                "property_name": canonical_name,
                "previous": previous,
            }

        results: list[dict[str, Any]] = []
        for item in items:
            try:
                results.append(apply_one(item))
            except Exception as exc:
                log.warning(
                    "set_symbol_text: reference %r property %r failed: %s",
                    item.get("reference"),
                    item.get("property_name"),
                    exc,
                )
                results.append(
                    {
                        "error": f"{item.get('reference')}: {exc}",
                        "reference": item.get("reference"),
                        "property_name": item.get("property_name"),
                    }
                )

        applied_count = sum(1 for result in results if result.get("success"))
        backup_path: str | None = None
        if applied_count > 0:
            try:
                backup_path = save_schematic(schematic_path, sch)
            except OSError as exc:
                return {"error": f"Failed to write schematic file: {exc}"}
        return {
            "success": applied_count == len(results) and len(results) > 0,
            "results": results,
            "count": len(results),
            "applied_count": applied_count,
            "failure_count": len(results) - applied_count,
            "backup_path": backup_path,
            "schematic_path": schematic_path,
        }

    @mcp.tool()
    async def get_symbol_text(
        schematic_path: str,
        references: list[str] | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Read text-field geometry for properties of placed schematic symbols.

        Covers ``Reference``/``Value`` and every user property stored on a
        placed ``(symbol ...)``.  Each item reports both the absolute drawing
        position and the offset from its own unit's anchor, so callers can
        detect overlapping fields and fix them with ``set_symbol_text``.

        Schematic coordinates: mm, **+Y down**.  ``x``/``y`` are the field
        text's own absolute coordinates as stored in the property's
        ``(at x y rot)`` node — not an offset from the symbol.
        ``relative_x``/``relative_y`` are that position minus the unit's own
        ``(at x y)`` anchor (``relative = world - anchor``).
        ``rotation_deg`` is the raw file angle as an int, ``justify`` is the
        raw ``(justify ...)`` flag order (empty when centred), ``visible``
        reflects a property-level or effects-level ``(hide yes)``, and
        ``do_not_autoplace`` reflects ``(do_not_autoplace yes)``.

        A property without an ``(at ...)`` node is reported at its unit's
        anchor with rotation ``0`` rather than inventing a missing node.
        Every unit of a multi-unit symbol is returned separately with its own
        ``unit`` number; results follow file order.

        Args:
            schematic_path: Absolute path to the target .kicad_sch file.
            references: Reference designators to inspect, e.g. ``["R1"]``.
                ``None`` (default) returns every placed symbol.  Unknown
                references are listed in ``not_found`` without aborting the
                rest of the query.
            ctx: MCP context (unused).

        Returns:
            dict with keys: items (list of per-property dicts:
            {reference, unit, property_name, text, x, y, relative_x,
            relative_y, rotation_deg, justify, visible, do_not_autoplace}),
            count, not_found (unknown requested references).
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        if not os.path.isfile(schematic_path):
            return {"error": f"Schematic file not found: {schematic_path!r}"}
        if references is not None and (
            not isinstance(references, list)
            or any(not isinstance(ref, str) or not ref for ref in references)
        ):
            return {"error": "references must be a list of non-empty strings"}

        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        wanted = set(references) if references is not None else None
        matched: set[str] = set()
        items: list[dict[str, Any]] = []
        try:
            for sym in sch.symbol:
                try:
                    ref = sym.property.Reference.value
                except AttributeError:
                    continue
                if wanted is not None and ref not in wanted:
                    continue
                matched.add(ref)
                raw_tree = _symbol_raw_tree(sym)
                if raw_tree is None:
                    continue
                anchor_x, anchor_y = _symbol_anchor(sym)
                unit = _symbol_unit(sym)
                for prop_node in raw_tree:
                    if not (
                        isinstance(prop_node, list)
                        and len(prop_node) >= 2
                        and isinstance(prop_node[0], sexpdata.Symbol)
                        and prop_node[0].value() == "property"
                    ):
                        continue
                    name = _property_name(prop_node)
                    if name is None:
                        continue
                    if _property_child(prop_node, "at") is None:
                        x, y, rotation = anchor_x, anchor_y, 0
                    else:
                        x, y, rotation = _get_property_at(prop_node)
                    items.append(
                        {
                            "reference": ref,
                            "unit": unit,
                            "property_name": name,
                            "text": _property_value_text(prop_node),
                            "x": x,
                            "y": y,
                            "relative_x": round(x - anchor_x, 4),
                            "relative_y": round(y - anchor_y, 4),
                            "rotation_deg": int(rotation),
                            "justify": _property_justify_flags(prop_node),
                            "visible": _property_visible(prop_node),
                            "do_not_autoplace": _property_do_not_autoplace(prop_node),
                        }
                    )
        except AttributeError:
            pass

        not_found: list[str] = []
        if references is not None:
            not_found = list(dict.fromkeys(ref for ref in references if ref not in matched))
        return {"items": items, "count": len(items), "not_found": not_found}

    @mcp.tool()
    async def delete_symbol_property(
        schematic_path: str,
        reference: str,
        property_name: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Delete a property from a placed schematic component.

        Removes the named property from every unit that shares the given
        reference designator.  ``Reference`` and ``Value`` are required KiCad
        fields and cannot be deleted; attempting to do so returns an error
        without modifying the file.  A backup (.kicad_sch.bak) is written
        before saving.

        Args:
            schematic_path: Absolute path to the target .kicad_sch file.
            reference: Reference designator of the component to modify
                (e.g. "R1", "U3").
            property_name: Name of the property to delete
                (e.g. "MPN", "Manufacturer").  ``Reference`` and ``Value``
                are protected and cannot be deleted.

        Returns:
            dict with keys: success (bool), reference, property_name,
            units_updated (int).
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        if not os.path.isfile(schematic_path):
            return {"error": f"Schematic file not found: {schematic_path!r}"}
        if not reference:
            return {"error": "reference must not be empty"}
        if not property_name:
            return {"error": "property_name must not be empty"}
        if property_name in ("Reference", "Value"):
            return {
                "error": (f"Property {property_name!r} is required by KiCad and cannot be deleted")
            }

        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        try:
            # Collect all units with the given reference.
            units: list[Any] = []
            try:
                for sym in sch.symbol:
                    try:
                        if sym.property.Reference.value == reference:
                            units.append(sym)
                    except AttributeError:
                        continue
            except AttributeError:
                pass

            if not units:
                return {"error": f"No symbol with reference {reference!r} found"}

            updated_count = 0
            for sym in units:
                prop = _find_property_by_name(sym, property_name)
                if prop is not None:
                    prop._pv.delete()
                    updated_count += 1

            if updated_count == 0:
                return {
                    "error": (f"Property {property_name!r} not found on component {reference!r}")
                }

            try:
                save_schematic(schematic_path, sch)
            except Exception as exc:
                return {"error": f"Failed to save schematic: {exc}"}

            return {
                "success": True,
                "reference": reference,
                "property_name": property_name,
                "units_updated": updated_count,
                "file_modified": schematic_path,
                "backup_path": schematic_path + ".bak",
            }

        except Exception as exc:
            log.exception("Unexpected error in delete_symbol_property")
            return {"error": str(exc), "success": False}

    @mcp.tool()
    async def add_label_to_schematic(
        schematic_path: str,
        text: str,
        x: float,
        y: float,
        angle: int = 0,
        label_type: str = "local",
        shape: str = "input",
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Add a local, global, or hierarchical net label to a KiCad schematic.

        Labels create named net connections at the given coordinate. The label
        must sit **exactly on a wire or pin endpoint** to actually attach —
        coordinates are mm in screen convention (**+Y is down**) and **must be
        aligned to the 1.27 mm (50-mil) grid**. This tool does NOT auto-snap;
        pass coordinates from ``extract_schematic_netlist`` (pin x/y) or wire
        endpoints (wires returned by ``include_wire_topology=True``).

        A backup (.kicad_sch.bak) is written before saving.

        Args:
            schematic_path: Absolute path to the target .kicad_sch file.
            text: Net label text (e.g. "VCC", "NET_A"). Must not be empty.
            x: X coordinate of the label connection point in mm.
            y: Y coordinate of the label connection point in mm.
            angle: Label text rotation in degrees; must be 0, 90, 180, or
                270. 0 = text reads left-to-right; 90 = bottom-to-top.
            label_type: Label kind: "local", "global", or "hierarchical".
            shape: Shape for global or hierarchical labels.

        Returns:
            dict with keys: success (bool), label (text, x, y, direction,
            label_type, shape). direction is one of "right", "down", "left",
            "up".
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        if not os.path.isfile(schematic_path):
            return {"error": f"Schematic file not found: {schematic_path!r}"}
        if not text:
            return {"error": "text must not be empty"}
        if not math.isfinite(x) or not math.isfinite(y):
            return {"error": f"Coordinates must be finite numbers (got x={x}, y={y})"}
        if angle not in (0, 90, 180, 270):
            return {"error": f"angle must be 0, 90, 180, or 270 (got {angle})"}
        if label_type not in VALID_LABEL_TYPES:
            return {"error": f"label_type must be one of {VALID_LABEL_TYPES}"}
        if label_type in ("global", "hierarchical") and shape not in VALID_SHAPES:
            return {"error": f"shape must be one of {VALID_SHAPES}"}

        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        # KiCad draws label text to the right of the anchor at 0/90 and to the
        # left at 180/270; local labels additionally carry "bottom".
        justify = "right" if angle in (180, 270) else "left"
        shape_value: str | None = None
        try:
            if label_type == "local":
                lbl = sch.label.new()
                lbl.value = text
                lbl.at.value = [x, y, angle]
                lbl.effects.justify.value = [
                    sexpdata.Symbol(justify),
                    sexpdata.Symbol("bottom"),
                ]
            elif label_type == "global":
                try:
                    lbl = sch.global_label.new()
                except AttributeError:
                    from skip.element_template import ElementTemplate

                    lbl = sch.new_from_list(list(ElementTemplate["global_label"]))
                lbl.value = text
                lbl.at.value = [x, y, angle]
                lbl.shape.value = shape
                lbl.effects.justify.value = sexpdata.Symbol(justify)
                shape_value = shape
            else:
                hier_tmpl = [
                    sexpdata.Symbol("hierarchical_label"),
                    text,
                    [sexpdata.Symbol("shape"), sexpdata.Symbol(shape)],
                    [sexpdata.Symbol("at"), x, y, angle],
                    [
                        sexpdata.Symbol("effects"),
                        [sexpdata.Symbol("font"), [sexpdata.Symbol("size"), 1.27, 1.27]],
                        [sexpdata.Symbol("justify"), sexpdata.Symbol(justify)],
                    ],
                    [sexpdata.Symbol("uuid"), sexpdata.Symbol(str(uuid.uuid4()))],
                ]
                lbl = sch.new_from_list(hier_tmpl)
                shape_value = shape

            save_schematic(schematic_path, sch)
        except Exception as exc:
            return {"error": f"Failed to add label: {exc}"}

        return {
            "success": True,
            "label": {
                "text": text,
                "x": x,
                "y": y,
                "direction": _angle_to_direction(angle),
                "label_type": label_type,
                "shape": shape_value,
            },
            "file_modified": schematic_path,
            "backup_path": schematic_path + ".bak",
        }

    @mcp.tool()
    async def list_labels_in_schematic(
        schematic_path: str,
        label_type: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List local, global, and hierarchical labels in a KiCad schematic.

        Returns every matching label's text, position, type, and shape. Use the
        returned coordinates with delete_label_from_schematic to remove a
        specific label.

        Args:
            schematic_path: Absolute path to the target .kicad_sch file.
            label_type: Optional filter: "local", "global", or "hierarchical".

        Returns:
            dict with keys: success (bool), labels (list of {text, x, y,
            direction, label_type, shape}), count (int). direction is one of
            "right", "down", "left", "up".
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        if not os.path.isfile(schematic_path):
            return {"error": f"Schematic file not found: {schematic_path!r}"}
        if label_type is not None and label_type not in VALID_LABEL_TYPES:
            return {"error": f"label_type must be one of {VALID_LABEL_TYPES}"}

        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        labels = []
        for current_type, attr_name in (
            ("local", "label"),
            ("global", "global_label"),
            ("hierarchical", "hierarchical_label"),
        ):
            if label_type is not None and current_type != label_type:
                continue
            for lbl in _iter_schematic_labels(sch, attr_name):
                try:
                    at_val = lbl.at.value
                    labels.append(
                        {
                            "text": str(lbl.value),
                            "x": float(at_val[0]),
                            "y": float(at_val[1]),
                            "direction": _angle_to_direction(at_val[2] if len(at_val) > 2 else 0),
                            "label_type": current_type,
                            "shape": (
                                str(lbl.shape.value)
                                if current_type in ("global", "hierarchical")
                                else None
                            ),
                        }
                    )
                except (AttributeError, IndexError, TypeError, ValueError):
                    continue

        return {"success": True, "labels": labels, "count": len(labels)}

    @mcp.tool()
    async def check_reference_conflicts(
        schematic_path: str,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Check for duplicate reference designators across a KiCad project.

        Follows the sheet hierarchy from the given schematic and reports any
        reference designators that appear in more than one schematic file.
        Only schematics referenced (directly or transitively) from
        *schematic_path* are scanned — backup or history folders are not
        included.

        Args:
            schematic_path: Absolute path to the root .kicad_sch file.

        Returns:
            dict with keys: success (bool), root_schematic (str or null),
            schematics_scanned (int), conflicts (list of
            ``{reference, instances: [{sheet, uuid}]}``).
            For multi-unit symbols only the anchor unit's UUID is reported.
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        if not os.path.isfile(schematic_path):
            return {"error": f"Schematic file not found: {schematic_path!r}"}

        project_dir = _find_project_dir(schematic_path)
        if project_dir is None:
            return {
                "success": True,
                "root_schematic": None,
                "schematics_scanned": 0,
                "conflicts": [],
                "message": "No .kicad_pro found — cannot determine project scope",
            }

        root_sch = _find_root_schematic(schematic_path) or schematic_path
        refs_by_file = _collect_hierarchy_references(root_sch)

        # Invert: reference → list of {sheet, uuid} dicts.
        ref_to_instances: dict[str, list[dict[str, str]]] = {}
        for file_path, ref_dict in refs_by_file.items():
            for ref_str, ref_uuid in ref_dict.items():
                ref_to_instances.setdefault(ref_str, []).append(
                    {"sheet": file_path, "uuid": ref_uuid}
                )

        conflicts = [
            {
                "reference": ref_str,
                "instances": sorted(info_list, key=lambda x: x["sheet"]),
            }
            for ref_str, info_list in ref_to_instances.items()
            if len(info_list) > 1
        ]
        conflicts.sort(key=lambda c: c["reference"])

        return {
            "success": True,
            "root_schematic": root_sch,
            "schematics_scanned": len(refs_by_file),
            "conflicts": conflicts,
        }

    @mcp.tool()
    async def delete_label_from_schematic(
        schematic_path: str,
        x: float = 0.0,
        y: float = 0.0,
        text: str | None = None,
        tolerance: float = 0.01,
        positions: list[dict] | None = None,
        label_type: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Delete one or more local, global, or hierarchical labels.

        **Single mode** (default): removes all matching labels whose position
        matches (x, y) within *tolerance*. When *text* is provided, only labels
        with that exact text are removed. When *label_type* is provided, only
        that label type is considered.

        **Batch mode**: when *positions* is provided, the *x*/*y*/*text*
        parameters are ignored and each entry in *positions* is processed
        independently. Each entry is a dict with keys ``x`` (float), ``y``
        (float), and optionally ``text`` (str). *label_type* still applies.

        Use list_labels_in_schematic first to obtain exact coordinates.
        A backup (.kicad_sch.bak) is written before saving.

        Args:
            schematic_path: Absolute path to the target .kicad_sch file.
            x: X coordinate of the label in mm (single mode).
            y: Y coordinate of the label in mm (single mode).
            text: Optional label text to match (single mode).
            tolerance: Maximum coordinate difference considered a match
                (default 0.01 mm). Applied in both modes.
            positions: Batch mode — list of dicts, each with ``x``, ``y``,
                and optional ``text`` keys.
            label_type: Optional filter: "local", "global", or "hierarchical".

        Returns:
            Single mode: dict with keys success (bool), deleted_count (int).
            Batch mode: dict with keys success (bool), total_deleted (int),
            results (list with per-entry outcome).
        """
        if not schematic_path.endswith(".kicad_sch"):
            return {"error": f"Not a .kicad_sch file: {schematic_path!r}"}
        if not os.path.isfile(schematic_path):
            return {"error": f"Schematic file not found: {schematic_path!r}"}
        if label_type is not None and label_type not in VALID_LABEL_TYPES:
            return {"error": f"label_type must be one of {VALID_LABEL_TYPES}"}

        label_sources = (
            ("local", "label"),
            ("global", "global_label"),
            ("hierarchical", "hierarchical_label"),
        )

        # ---- batch mode ------------------------------------------------
        if positions is not None:
            if not positions:
                return {"error": "positions list must not be empty"}

            try:
                sch = safe_schematic(schematic_path)
            except Exception as exc:
                return {"error": f"Failed to open schematic: {exc}"}

            try:
                all_labels: list[tuple[str, Any]] = []
                for current_type, attr_name in label_sources:
                    if label_type is not None and current_type != label_type:
                        continue
                    all_labels.extend(
                        (current_type, lbl) for lbl in _iter_schematic_labels(sch, attr_name)
                    )

                results = []
                total_deleted = 0
                global_to_delete: list[Any] = []
                queued_ids: set[int] = set()

                for entry in positions:
                    ex = float(entry.get("x", 0.0))
                    ey = float(entry.get("y", 0.0))
                    etxt = entry.get("text")
                    if not math.isfinite(ex) or not math.isfinite(ey):
                        results.append({"x": ex, "y": ey, "error": "Non-finite coordinates"})
                        continue

                    matched = []
                    for _current_type, lbl in all_labels:
                        if id(lbl) in queued_ids:
                            continue
                        try:
                            at_val = lbl.at.value
                            lx, ly = float(at_val[0]), float(at_val[1])
                            if abs(lx - ex) <= tolerance and abs(ly - ey) <= tolerance:
                                if etxt is None or str(lbl.value) == etxt:
                                    matched.append(lbl)
                        except (AttributeError, IndexError, TypeError, ValueError):
                            continue

                    if not matched:
                        kind = f" {label_type}" if label_type is not None else ""
                        msg = f"No{kind} label found at ({ex}, {ey}) within tolerance {tolerance}"
                        if etxt is not None:
                            msg += f" with text {etxt!r}"
                        entry_result: dict[str, Any] = {"x": ex, "y": ey, "error": msg}
                        if etxt is not None:
                            entry_result["text"] = etxt
                        results.append(entry_result)
                    else:
                        for lbl in matched:
                            queued_ids.add(id(lbl))
                        global_to_delete.extend(matched)
                        total_deleted += len(matched)
                        entry_result = {"x": ex, "y": ey, "deleted_count": len(matched)}
                        if etxt is not None:
                            entry_result["text"] = etxt
                        results.append(entry_result)

                for lbl in global_to_delete:
                    lbl.delete()

                if total_deleted > 0:
                    try:
                        save_schematic(schematic_path, sch)
                    except Exception as exc:
                        return {"error": f"Failed to save schematic: {exc}"}

                result: dict[str, Any] = {
                    "success": total_deleted > 0,
                    "total_deleted": total_deleted,
                    "results": results,
                }
                if total_deleted > 0:
                    result["file_modified"] = schematic_path
                    result["backup_path"] = schematic_path + ".bak"
                return result

            except Exception as exc:
                log.exception("Unexpected error in delete_label_from_schematic (batch)")
                return {"error": str(exc), "success": False}

        # ---- single mode -----------------------------------------------
        if not math.isfinite(x) or not math.isfinite(y):
            return {"error": f"Coordinates must be finite numbers (got x={x}, y={y})"}

        try:
            sch = safe_schematic(schematic_path)
        except Exception as exc:
            return {"error": f"Failed to open schematic: {exc}"}

        try:
            to_delete = []
            for current_type, attr_name in label_sources:
                if label_type is not None and current_type != label_type:
                    continue
                for lbl in _iter_schematic_labels(sch, attr_name):
                    try:
                        at_val = lbl.at.value
                        lx, ly = float(at_val[0]), float(at_val[1])
                        if abs(lx - x) <= tolerance and abs(ly - y) <= tolerance:
                            if text is None or str(lbl.value) == text:
                                to_delete.append(lbl)
                    except (AttributeError, IndexError, TypeError, ValueError):
                        continue

            if not to_delete:
                kind = f" {label_type}" if label_type is not None else ""
                msg = f"No{kind} label found at ({x}, {y}) within tolerance {tolerance}"
                if text is not None:
                    msg += f" with text {text!r}"
                return {"error": msg}

            for lbl in to_delete:
                lbl.delete()

            save_schematic(schematic_path, sch)
        except Exception as exc:
            return {"error": f"Failed to delete label: {exc}"}

        return {
            "success": True,
            "deleted_count": len(to_delete),
            "file_modified": schematic_path,
            "backup_path": schematic_path + ".bak",
        }
