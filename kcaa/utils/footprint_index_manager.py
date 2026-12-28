"""
Orchestrator that keeps the FootprintDatabase in sync with the on-disk
footprint libraries.

Architecture overview
---------------------
FootprintIndexManager reads every fp-lib-table reachable from the user's
KiCad config (including ``type="Table"`` indirections), resolves the effective
library list (project-overrides-global, deduped by nickname), then for each
``.pretty`` directory computes a content fingerprint (SHA-256 of a sorted
"filename:mtime:size" manifest) and decides whether to:

  1. Skip  — fingerprint identical to stored value (content unchanged).
  2. Touch-only — fingerprint changed but dir_path changed too (AppImage
     remount); update dir_path in DB without reparsing the footprints.
  3. Full reparse — fingerprint differs; re-read all .kicad_mod files and
     persist the updated index.

Using the library nickname as the stable DB key means AppImage re-mounts
(which change the resolved dir_path) do not cause spurious cache invalidation.

Example
-------
    mgr = FootprintIndexManager()
    stats = mgr.sync()
    results = mgr.search_footprints('0402')
"""

from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import threading
import time

from kcaa.utils.cache_paths import canonical_path, canonical_path_key
from kcaa.utils.footprint_database import (
    DbStats,
    FootprintDatabase,
    FootprintRecord,
    FpLibraryRecord,
)
from kcaa.utils.pcb_library_utils import (
    build_effective_library_list,
    parse_kicad_mod,
    scan_footprint_library,
)

log = logging.getLogger(__name__)

from kcaa.utils.config import config

_DEFAULT_DB_PATH = Path(config.get_kcaa_data_dir()) / "kicad_footprints.db"


def normalize_project_id(input: str | None) -> str:
    """Canonical project identifier for a project directory or a file in it.

    An existing directory is used as-is (realpath); any other path is reduced
    to its parent directory.  Sync (``.kicad_pro``), find/add
    (``.kicad_pcb``), and callers that pass the project directory itself
    therefore produce identical strings and project-scoped lookups match.
    Empty string means "no project" (globals only).
    """
    if not input:
        return ""
    if os.path.isdir(input):
        return os.path.realpath(input)
    return os.path.realpath(os.path.dirname(input))


@dataclass
class SyncStats:
    added: int
    updated: int
    removed: int
    skipped: int
    failed: int
    total_footprints: int
    elapsed_seconds: float


class FootprintIndexManager:
    """Keeps a FootprintDatabase in sync with on-disk footprint libraries.

    Parameters
    ----------
    db_path:
        Path to the SQLite database file.  Defaults to the package-local
        ``footprint_db/kicad_footprints.db``.
    project_path:
        Optional path to a ``.kicad_pro`` or ``.kicad_pcb`` project file;
        used to locate the project-local fp-lib-table and to derive the
        project identifier (the realpath of the project directory) that
        scopes index reads and writes.  Omit (or pass ``None``) for the
        global scope (``""`` — global libraries only).
    """

    def __init__(
        self,
        db_path: "str | Path | None" = None,
        project_path: str | None = None,
    ):
        resolved = Path(db_path) if db_path else _DEFAULT_DB_PATH
        self._db = FootprintDatabase(str(resolved))
        self._project_path = project_path
        self._project_id = normalize_project_id(project_path)

    # ------------------------------------------------------------------
    # Sync
    # ------------------------------------------------------------------

    def sync(
        self,
        force: bool = False,
        progress_callback=None,
    ) -> SyncStats:
        """Sync the database with the current library table.

        Change detection uses a content-fingerprint strategy:
        * Compute SHA-256 of a sorted "filename:mtime:size\\n" manifest for
          all .kicad_mod files in the .pretty directory.
        * Identical fingerprint → skip (no disk reads beyond stat()).
        * Different fingerprint but dir_path changed only → touch-only update
          (AppImage re-mount, same files).
        * Different fingerprint → full reparse.

        Library directory paths are canonicalized (symlinks/AppImage mounts
        resolve to one canonical path) and duplicate aliases collapse to one
        library identity per project scope.

        Pass ``force=True`` to bypass all change detection and reparse every
        library.
        Pass ``progress_callback(current, total, library_name)`` to receive
        per-library progress notifications.
        """
        t0 = time.time()
        stats = SyncStats(
            added=0,
            updated=0,
            removed=0,
            skipped=0,
            failed=0,
            total_footprints=0,
            elapsed_seconds=0.0,
        )

        # Capture the scope once into locals: sync runs in a background thread
        # while other tool calls can re-scope the shared singleton manager, and
        # this loop must not observe a mid-flight scope flip.
        project_id = self._project_id
        project_path = self._project_path
        entries = build_effective_library_list(project_path)
        project_table = (
            canonical_path(os.path.join(project_id, "fp-lib-table")) if project_id else None
        )

        current_entries: list[dict[str, str]] = []
        seen_keys: set[str] = set()
        for entry in entries:
            lib_name = entry["nickname"]
            raw_uri = entry.get("raw_uri", entry["uri"])
            raw_dir = entry.get("uri", "")
            dir_path = canonical_path(raw_dir) if raw_dir else ""
            key = canonical_path_key(dir_path) if dir_path else ""
            if key and key in seen_keys:
                log.debug("Skipping duplicate path alias for %s: %s", lib_name, dir_path)
                continue
            if key:
                seen_keys.add(key)
            # Libraries listed in the project's own fp-lib-table belong to the
            # project; everything else (global user/system tables) is global.
            entry_project = project_id if entry.get("table_path") == project_table else ""
            current_entries.append(
                {
                    "nickname": lib_name,
                    "raw_uri": raw_uri,
                    "dir_path": dir_path,
                    "key": key,
                    "description": entry.get("description", ""),
                    "project": entry_project,
                }
            )

        # Self-heal duplicate rows (alias paths / repeated relocation) in this
        # scope before reconciling table entries.  Independent of per-library
        # parse/stat/checksum failures.
        self._db.heal_duplicates(project_id)

        def _load_states():
            states = self._db.get_library_states(project_id)
            by_scope_name: dict[tuple[str, str], dict] = {}
            by_canonical: dict[tuple[str, str], dict] = {}
            for (row_project, name), (lib_id, checksum, db_dir) in states.items():
                canonical = canonical_path(db_dir)
                info = {
                    "id": lib_id,
                    "checksum": checksum,
                    "dir_path": canonical,
                    "name": name,
                    "project": row_project,
                }
                by_scope_name[(row_project, name)] = info
                by_canonical[(row_project, canonical_path_key(canonical))] = info
            return states, by_scope_name, by_canonical

        db_known, by_scope_name, by_canonical = _load_states()
        current_by_key = {
            (entry["project"], entry["key"]): entry for entry in current_entries if entry["key"]
        }

        # Pre-pass reconcile: canonicalize relocated row paths and drop extra
        # alias rows for the same project+canonical-path identity.
        chosen_for_key: dict[tuple[str, str], int | None] = {}
        for entry in current_entries:
            if not entry["key"]:
                continue
            key = (entry["project"], entry["key"])
            candidate = by_scope_name.get((entry["project"], entry["nickname"])) or (
                by_canonical.get(key)
            )
            if candidate is None:
                chosen_for_key[key] = None
                continue
            chosen_for_key[key] = candidate["id"]
            if os.path.isdir(entry["dir_path"]) and candidate["dir_path"] != entry["dir_path"]:
                try:
                    self._db.touch_library(
                        candidate["id"],
                        candidate["checksum"],
                        entry["dir_path"],
                        raw_uri=entry["raw_uri"],
                    )
                    candidate["dir_path"] = entry["dir_path"]
                except Exception as exc:
                    log.warning(
                        "Could not update footprint library path %s → %s: %s",
                        candidate["dir_path"],
                        entry["dir_path"],
                        exc,
                    )

        for (row_project, name), (lib_id, _checksum, db_dir) in db_known.items():
            key = (row_project, canonical_path_key(db_dir))
            if key not in current_by_key:
                continue
            target_id = chosen_for_key.get(key)
            if target_id is None or lib_id == target_id:
                continue
            log.info("Removing stale alias footprint library row: %s (%s)", name, db_dir)
            self._db.delete_library(lib_id)
            stats.removed += 1

        db_known, by_scope_name, by_canonical = _load_states()

        current_names: set[str] = set()
        current_owned: set[tuple[str, str]] = set()
        total = len(current_entries)

        for i, entry in enumerate(current_entries):
            lib_name = entry["nickname"]
            raw_uri = entry["raw_uri"]
            dir_path = entry["dir_path"]
            description = entry["description"]
            entry_project = entry["project"]

            if progress_callback is not None:
                try:
                    progress_callback(i, total, lib_name)
                except Exception as exc:
                    log.warning("progress_callback raised: %s", exc)

            # Record the table name before directory validation: a broken or
            # missing project entry still shadows a same-nickname global table
            # entry (project-over-global precedence), so it must protect the
            # shared live global row from cleanup.  Effective lookups only see
            # indexed rows — if the project shadow cannot be indexed, the DB
            # continues to resolve the live global row until it is repaired.
            current_names.add(lib_name)
            if not os.path.isdir(dir_path):
                log.debug(f"[{i + 1}/{total}] Missing or not a dir: {lib_name} → {dir_path}")
                stats.failed += 1
                continue

            current_owned.add((entry_project, lib_name))

            try:
                new_checksum = self._compute_dir_checksum(dir_path)
            except OSError as exc:
                log.warning(f"[{i + 1}/{total}] Cannot fingerprint {dir_path}: {exc}")
                stats.failed += 1
                continue

            candidate = by_scope_name.get((entry_project, lib_name)) or by_canonical.get(
                (entry_project, entry["key"])
            )
            if candidate is not None:
                lib_id = candidate["id"]
                identity_changed = candidate["name"] != lib_name
                if (
                    not force
                    and not identity_changed
                    and new_checksum == candidate["checksum"]
                    and candidate["checksum"] != ""
                ):
                    # Content unchanged — just refresh dir_path if it moved
                    # (e.g. AppImage re-mounted at a new temp path).
                    if candidate["dir_path"] != dir_path or candidate["checksum"] != new_checksum:
                        log.debug(
                            f"[{i + 1}/{total}] Path relocated, content unchanged: {lib_name}"
                        )
                        self._db.touch_library(lib_id, new_checksum, dir_path, raw_uri=raw_uri)
                    else:
                        log.debug(f"[{i + 1}/{total}] Unchanged: {lib_name}")
                    stats.skipped += 1
                    continue

                log.info(f"[{i + 1}/{total}] Updating: {lib_name}")
                n = self._index_library(
                    lib_name, raw_uri, dir_path, description, new_checksum, entry_project
                )
                if n >= 0:
                    stats.updated += 1
                    stats.total_footprints += n
                else:
                    stats.failed += 1
            else:
                log.info(f"[{i + 1}/{total}] Adding: {lib_name}")
                n = self._index_library(
                    lib_name, raw_uri, dir_path, description, new_checksum, entry_project
                )
                if n >= 0:
                    stats.added += 1
                    stats.total_footprints += n
                else:
                    stats.failed += 1

        if progress_callback is not None:
            try:
                progress_callback(total, total, "")
            except Exception as exc:
                log.warning("progress_callback raised on completion: %s", exc)

        # Remove rows no longer represented by an effective table entry.
        # Scope is global + current project; a same-nickname entry in the
        # current table (including a broken/missing project shadow) keeps
        # any shadowed global row (it is shared state), while other projects'
        # rows never enter this scope.
        post_states, _, _ = _load_states()
        for (row_project, name), (lib_id, _checksum, _dir_path) in post_states.items():
            if (row_project, name) in current_owned:
                continue
            if row_project == "" and name in current_names:
                continue
            log.info(f"Removing: {name}")
            self._db.delete_library(lib_id)
            stats.removed += 1

        stats.elapsed_seconds = time.time() - t0
        log.info(
            f"Footprint sync complete in {stats.elapsed_seconds:.2f}s — "
            f"+{stats.added} added, ~{stats.updated} updated, "
            f"-{stats.removed} removed, ={stats.skipped} unchanged, "
            f"!{stats.failed} failed. "
            f"Footprints indexed this run: {stats.total_footprints}"
        )
        return stats

    def index_library(
        self,
        library_name: str,
        dir_path: str,
        description: str = "",
        raw_uri: str = "",
        project: str = "",
        origin: str | None = None,
    ) -> int:
        """Index exactly one ``.pretty`` directory into the database.

        Narrow update for the PCB → library export tools: indexes a single
        library directory without traversing the effective library list.
        Change detection (checksum) is shared with ``sync``.

        :param project: Project identifier for the row ("" = global 3rdparty
            library).  Project-local fp-lib-table libraries are never pulled
            into the database by this path.
        :param origin: ``"table"`` (registered in an fp-lib-table) or
            ``"export"`` (index-only).  When omitted, a nickname currently
            present in the effective tables is recorded as table-backed;
            otherwise it is an export-only row.
        :returns: Number of footprints stored, or -1 on failure.
        """
        if origin is None:
            try:
                effective_names = {
                    lib["nickname"]
                    for lib in build_effective_library_list(project or self._project_path)
                }
            except Exception:
                effective_names = set()
            origin = "table" if library_name in effective_names else "export"
        canonical_dir = canonical_path(dir_path)
        if not os.path.isdir(canonical_dir):
            log.warning("index_library: not a directory: %s", dir_path)
            return -1
        try:
            new_checksum = self._compute_dir_checksum(canonical_dir)
        except OSError as exc:
            log.warning("index_library: cannot fingerprint %s: %s", dir_path, exc)
            return -1
        return self._index_library(
            library_name,
            raw_uri or dir_path,
            canonical_dir,
            description,
            new_checksum,
            project,
            origin=origin,
        )

    # ------------------------------------------------------------------
    # Search / lookup passthrough
    # ------------------------------------------------------------------

    def search_footprints(self, query: str, limit: int = 50) -> list[FootprintRecord]:
        """Full-text search across footprint names, descriptions, and tags.

        Scoped to the manager's project (global + project libraries).
        """
        return self._db.search(query, limit=limit, project=self._project_id)

    def search_by_name(
        self, name: str, exact: bool = False, limit: int = 50
    ) -> list[FootprintRecord]:
        """Search footprints by name substring or exact match, scoped to the
        manager's project (global + project libraries)."""
        return self._db.search_by_name(name, exact=exact, limit=limit, project=self._project_id)

    def get_footprint(self, library_name: str, footprint_name: str) -> FootprintRecord | None:
        """Look up a single footprint by library nickname and name, scoped to
        the manager's project (global + project libraries)."""
        return self._db.get_footprint(library_name, footprint_name, project=self._project_id)

    def get_library_footprints(self, library_name: str) -> list[FootprintRecord]:
        """Return all indexed footprints for a library, ordered by name,
        scoped to the manager's project (global + project libraries)."""
        return self._db.get_library_footprints(library_name, project=self._project_id)

    def get_all_libraries(self) -> list[FpLibraryRecord]:
        """Return all indexed library records, ordered by name, scoped to the
        manager's project (global + project libraries)."""
        return self._db.get_all_libraries(project=self._project_id)

    def library_name_exists(self, library_name: str, project: str | None = None) -> bool:
        """True if an indexed library row exists for *project* scope.

        ``project`` omitted uses the manager's own project scope (``""`` for
        the global manager).  Passing ``""`` checks only global rows; a
        project id checks only that project's own rows, so sibling projects
        may reuse a local nickname.
        """
        scope = self._project_id if project is None else project
        return self._db.library_name_exists(library_name, project=scope)

    def remove_library(self, library_name: str, project: str | None = None) -> bool:
        """Drop one library (and its footprints) from the index database.

        Only the index entry is removed — the ``.pretty`` directory and the
        fp-lib-table entry are left untouched (callers own those).

        **Ownership-scoped by default**: with *project* given (``""`` for a
        global library, a project id for a project library), only the row
        whose ``project`` matches **exactly** is removed — a same-nickname
        row owned by another project is NEVER touched.  With ``project=None``
        the historic first-match-any-scope behavior is kept for callers that
        do not know ownership (e.g. tests).

        :param library_name: Library nickname to remove.
        :param project: Exact owning project (``""`` = global); ``None`` for
            the legacy any-scope match.
        :returns: True when a matching row was deleted.
        """
        if project is not None:
            rec = self._db.get_library_by_name_exact(library_name, project)
        else:
            rec = self._db.get_library_by_name(library_name, project=None)
        if rec is None:
            return False
        self._db.delete_library(rec.id)
        return True

    def get_all_footprint_names(self) -> set[str]:
        """Return every footprint name indexed in the manager's project scope
        (global + project libraries)."""
        return self._db.get_all_footprint_names(project=self._project_id)

    def get_all_library_footprints(self) -> set[tuple[str, str]]:
        """Return every ``(library_name, footprint_name)`` pair indexed in the
        manager's project scope (global + project libraries)."""
        return self._db.get_all_library_footprints(project=self._project_id)

    def get_stats(self) -> DbStats:
        """Return summary statistics about the footprint database, scoped to
        the manager's project (global + project libraries)."""
        return self._db.get_stats(project=self._project_id)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_dir_checksum(dir_path: str) -> str:
        """Compute a SHA-256 fingerprint for a .pretty directory.

        Hashes a sorted manifest of "filename:mtime:size\\n" lines for every
        .kicad_mod file in the directory.  This detects file additions,
        deletions, and in-place modifications with only stat() calls —
        no file content is read.
        """
        lines: list[str] = []
        for fname in os.listdir(dir_path):
            if not fname.endswith(".kicad_mod"):
                continue
            fpath = os.path.join(dir_path, fname)
            try:
                st = os.stat(fpath)
                lines.append(f"{fname}:{st.st_mtime}:{st.st_size}\n")
            except OSError:
                continue
        lines.sort()
        h = hashlib.sha256()
        for line in lines:
            h.update(line.encode())
        return h.hexdigest()

    def _index_library(
        self,
        library_name: str,
        raw_uri: str,
        dir_path: str,
        description: str,
        checksum: str,
        project: str = "",
        origin: str = "table",
    ) -> int:
        """Parse all .kicad_mod files in dir_path and persist to the database.
        Returns the number of footprints stored, or -1 on error.
        """
        canonical_dir = canonical_path(dir_path)
        try:
            footprints = self._parse_library(library_name, canonical_dir)
        except Exception as exc:
            log.error(f"Parse failed for {canonical_dir}: {exc}")
            # Clear any stale checksum so the next sync retries this library
            self._db.save_library(
                library_name=library_name,
                raw_uri=raw_uri,
                dir_path=canonical_dir,
                description=description,
                checksum="",
                footprints=[],
                project=project,
                origin=origin,
            )
            return -1

        n = self._db.save_library(
            library_name=library_name,
            raw_uri=raw_uri,
            dir_path=canonical_dir,
            description=description,
            checksum=checksum,
            footprints=footprints,
            project=project,
            origin=origin,
        )
        log.debug(f"  Indexed {n} footprints from {os.path.basename(dir_path)}")
        return n

    @staticmethod
    def _parse_library(library_name: str, dir_path: str) -> list[FootprintRecord]:
        """Read every .kicad_mod in dir_path and return FootprintRecord list."""
        records: list[FootprintRecord] = []
        for fp_name in scan_footprint_library(dir_path):
            mod_path = os.path.join(dir_path, fp_name + ".kicad_mod")
            try:
                info = parse_kicad_mod(mod_path)
                records.append(
                    FootprintRecord(
                        library_name=library_name,
                        footprint_name=fp_name,
                        library_id=0,  # filled in by FootprintDatabase.save_library
                        description=info.get("description", ""),
                        tags=info.get("tags", ""),
                        attr=info.get("attr", ""),
                        pad_count=len(info.get("pads", [])),
                        has_3d_model=bool(info.get("has_3d_model", False)),
                    )
                )
            except Exception as exc:
                log.warning(f"Skipped {mod_path}: {exc}")
        return records


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_singleton: FootprintIndexManager | None = None
_singleton_lock = threading.Lock()


def get_footprint_index_manager(
    project_path: str | None = None,
) -> FootprintIndexManager:
    """Return the module-level FootprintIndexManager singleton.

    The manager's project scope is derived from *project_path*: the realpath
    of the project directory (``""`` for the global scope when omitted).
    Re-scoping calls are used by tools to switch the singleton to the current
    project before querying.

    Thread-safe (double-checked locking).
    """
    global _singleton
    if _singleton is None:
        with _singleton_lock:
            if _singleton is None:
                _singleton = FootprintIndexManager(project_path=project_path)
    else:
        # Re-scoping mutates the shared singleton's project attributes; the
        # background sync thread reads them at launch and works for minutes.
        # Take the lock so a re-scope is never observed mid-flight and the
        # two attribute writes stay atomic as a pair.
        with _singleton_lock:
            _singleton._project_path = project_path
            _singleton._project_id = normalize_project_id(project_path)
    return _singleton
