"""
SQLite-backed footprint index database for KiCad footprint libraries.

Uses SQLAlchemy 2.x for all database operations.

Tables
------
fp_libraries  -- one row per .pretty directory (id, library_name, ...)
footprints    -- one row per .kicad_mod file (library_name, footprint_name, ...)
footprints_fts -- FTS5 virtual table mirroring footprints for full-text search

Cache invalidation
------------------
Each fp_libraries row stores a SHA-256 checksum of the directory's content
fingerprint: SHA-256 of the sorted "filename:mtime:size\\n" manifest for all
.kicad_mod files in the .pretty directory.  This detects additions, deletions,
and in-place modifications without reading any file content.

Note on FTS5
------------
SQLAlchemy has no native support for SQLite FTS5 virtual tables or their
associated triggers.  The FTS5 DDL and MATCH queries use ``text()`` executed
directly against the connection, while all standard CRUD goes through the
ORM session.
"""

from dataclasses import dataclass
import logging
import os
import re
import time

from sqlalchemy import (
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    create_engine,
    delete,
    event,
    func,
    insert,
    inspect,
    or_,
    select,
    text,
)
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from kcaa.utils.cache_paths import canonical_path, canonical_path_key

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public dataclasses  (the external API — never expose ORM rows directly)
# ---------------------------------------------------------------------------


@dataclass
class FpLibraryRecord:
    id: int
    library_name: str  # nickname (stable key, API identifier)
    raw_uri: str  # unexpanded URI e.g. "${KICAD10_FOOTPRINT_DIR}/Foo.pretty"
    dir_path: str  # resolved runtime path to .pretty directory
    description: str
    checksum: str  # SHA-256 of sorted "filename:mtime:size\n" manifest
    footprint_count: int
    last_indexed: float
    project: str = ""  # "" = global library; otherwise project identifier
    origin: str = "table"  # "table" = from fp-lib-table sync; "export" = index-only export


@dataclass
class FootprintRecord:
    library_name: str
    footprint_name: str
    library_id: int
    description: str
    tags: str
    attr: str  # "smd", "through_hole", or ""
    pad_count: int
    has_3d_model: bool


@dataclass
class DbStats:
    library_count: int
    footprint_count: int
    last_sync: float  # Unix timestamp; 0.0 if never synced
    db_path: str


# ---------------------------------------------------------------------------
# ORM models  (internal — prefixed with _ to signal non-public)
# ---------------------------------------------------------------------------


class _Base(DeclarativeBase):
    pass


class _FpLibraryRow(_Base):
    __tablename__ = "fp_libraries"

    id = Column(Integer, primary_key=True, autoincrement=True)
    library_name = Column(String, nullable=False)
    project = Column(String, nullable=False, default="", server_default="''")
    raw_uri = Column(String, nullable=False, default="")
    dir_path = Column(String, nullable=False, default="")
    description = Column(String, nullable=False, default="")
    checksum = Column(String, nullable=False, default="")
    footprint_count = Column(Integer, nullable=False, default=0)
    last_indexed = Column(Float, nullable=False, default=0.0)
    origin = Column(String, nullable=False, default="table", server_default="'table'")

    __table_args__ = (Index("uq_fp_library_project_name", "project", "library_name", unique=True),)


class _FootprintRow(_Base):
    __tablename__ = "footprints"

    library_name = Column(String, nullable=False)
    footprint_name = Column(String, nullable=False)
    library_id = Column(Integer, ForeignKey("fp_libraries.id", ondelete="CASCADE"), nullable=False)
    description = Column(String, nullable=False, default="")
    tags = Column(String, nullable=False, default="")
    attr = Column(String, nullable=False, default="")
    pad_count = Column(Integer, nullable=False, default=0)
    has_3d_model = Column(Integer, nullable=False, default=0)  # 0/1 boolean

    __table_args__ = (
        PrimaryKeyConstraint("library_id", "footprint_name"),
        Index("idx_fp_library_id", "library_id"),
        Index("idx_fp_name", "footprint_name"),
    )


# FTS5 virtual table + trigger DDL — executed once at schema setup time.
_DDL_FTS = """\
CREATE VIRTUAL TABLE IF NOT EXISTS footprints_fts USING fts5(
    library_name,
    footprint_name,
    description,
    tags,
    content='footprints',
    content_rowid='rowid',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS footprints_ai AFTER INSERT ON footprints BEGIN
    INSERT INTO footprints_fts(rowid, library_name, footprint_name, description, tags)
    VALUES (new.rowid, new.library_name, new.footprint_name, new.description, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS footprints_ad AFTER DELETE ON footprints BEGIN
    INSERT INTO footprints_fts(footprints_fts, rowid, library_name, footprint_name, description, tags)
    VALUES ('delete', old.rowid, old.library_name, old.footprint_name, old.description, old.tags);
END;

CREATE TRIGGER IF NOT EXISTS footprints_au AFTER UPDATE ON footprints BEGIN
    INSERT INTO footprints_fts(footprints_fts, rowid, library_name, footprint_name, description, tags)
    VALUES ('delete', old.rowid, old.library_name, old.footprint_name, old.description, old.tags);
    INSERT INTO footprints_fts(rowid, library_name, footprint_name, description, tags)
    VALUES (new.rowid, new.library_name, new.footprint_name, new.description, new.tags);
END;

"""


# ---------------------------------------------------------------------------
# FootprintDatabase
# ---------------------------------------------------------------------------


class FootprintDatabase:
    """SQLAlchemy-backed store for KiCad footprint library index data."""

    def __init__(self, db_path: str):
        """Open (or create) the database at db_path."""
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._db_path = db_path

        self._engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(self._engine, "connect")
        def _set_pragmas(conn, _record):
            cursor = conn.execute("PRAGMA journal_mode = WAL")
            result = cursor.fetchone()
            if result and result[0].lower() not in ("wal", "memory"):
                import logging as _logging

                _logging.getLogger(__name__).warning(
                    "PRAGMA journal_mode=WAL not applied; got %r", result[0]
                )
            conn.execute("PRAGMA foreign_keys = ON")
            fk_result = conn.execute("PRAGMA foreign_keys").fetchone()
            if not fk_result or fk_result[0] != 1:
                import logging as _logging

                _logging.getLogger(__name__).warning(
                    "PRAGMA foreign_keys=ON not applied; got %r", fk_result
                )
            # Let narrow reindex writes wait out a concurrent background
            # sync instead of failing immediately with SQLITE_BUSY.
            conn.execute("PRAGMA busy_timeout = 5000")

        self._Session = sessionmaker(bind=self._engine)
        self._apply_schema()

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    @staticmethod
    def _has_single_column_unique(conn, table: str, column: str) -> bool:
        """True when *table* has a UNIQUE index/constraint on *column* alone."""
        inspector = inspect(conn)
        for index in inspector.get_indexes(table):
            if index.get("unique") and index.get("column_names") == [column]:
                return True
        for constraint in inspector.get_unique_constraints(table):
            if constraint.get("column_names") == [column]:
                return True
        return False

    def _apply_schema(self) -> None:
        """Create ORM tables and FTS5 virtual table / triggers."""
        _Base.metadata.create_all(self._engine)
        with self._engine.connect() as conn:
            # Schema v2: fp_libraries gains a `project` column.  Old databases
            # are upgraded in place (ALTER) — data is preserved.  v1 databases
            # have no project column; anything newer already matches the ORM.
            columns = conn.execute(text("PRAGMA table_info(fp_libraries)")).all()
            col_names = {row[1] for row in columns}
            if "project" not in col_names and columns:
                log.info("footprint DB schema v1 → v2: adding fp_libraries.project column")
                conn.execute(
                    text("ALTER TABLE fp_libraries ADD COLUMN project VARCHAR NOT NULL DEFAULT ''")
                )
                conn.commit()
                col_names.add("project")
            # Schema v3: remember whether a row came from an fp-lib-table sync
            # (must be removed from lookups when its table entry disappears)
            # or from an explicit export-only index update.  Old rows default
            # to table-backed so stale removed nicknames are not served.
            if "origin" not in col_names and columns:
                log.info("footprint DB schema v2 → v3: adding fp_libraries.origin column")
                conn.execute(
                    text(
                        "ALTER TABLE fp_libraries ADD COLUMN origin VARCHAR NOT NULL DEFAULT 'table'"
                    )
                )
                conn.commit()
                col_names.add("origin")

            # Schema v4: remove the GLOBAL fp_libraries.library_name unique
            # constraint (nicknames are per-project, with project-local rows
            # shadowing same-nickname global rows) and move footprints to a
            # library_id-based primary key so the same footprint name can
            # exist in libraries of different projects.  SQLite cannot drop
            # a column constraint or alter a PK — rebuild both tables,
            # preserving ids and implicit rowids (FTS content table).
            fp_columns = conn.execute(text("PRAGMA table_info(footprints)")).all()
            fp_pk = [row[1] for row in fp_columns if row[5] > 0]
            legacy_lib_unique = col_names and self._has_single_column_unique(
                conn, "fp_libraries", "library_name"
            )
            legacy_fp_pk = "library_name" in fp_pk
            migrated = False
            if legacy_lib_unique or legacy_fp_pk:
                conn.commit()
                conn.execute(text("PRAGMA foreign_keys = OFF"))
                try:
                    if legacy_lib_unique:
                        log.info(
                            "footprint DB schema v3 → v4: fp_libraries per-project "
                            "nickname uniqueness (rebuilding table)"
                        )
                        conn.execute(
                            text(
                                "CREATE TABLE fp_libraries_new ("
                                "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
                                "  library_name VARCHAR NOT NULL,"
                                "  project VARCHAR NOT NULL DEFAULT '',"
                                "  raw_uri VARCHAR NOT NULL DEFAULT '',"
                                "  dir_path VARCHAR NOT NULL DEFAULT '',"
                                "  description VARCHAR NOT NULL DEFAULT '',"
                                "  checksum VARCHAR NOT NULL DEFAULT '',"
                                "  footprint_count INTEGER NOT NULL DEFAULT 0,"
                                "  last_indexed FLOAT NOT NULL DEFAULT 0.0,"
                                "  origin VARCHAR NOT NULL DEFAULT 'table'"
                                ")"
                            )
                        )
                        conn.execute(
                            text(
                                "INSERT INTO fp_libraries_new "
                                "(id, library_name, project, raw_uri, dir_path, "
                                " description, checksum, footprint_count, last_indexed, origin) "
                                "SELECT id, library_name, project, raw_uri, dir_path, "
                                "       description, checksum, footprint_count, last_indexed, "
                                "       origin "
                                "FROM fp_libraries"
                            )
                        )
                        conn.execute(text("DROP TABLE fp_libraries"))
                        conn.execute(text("ALTER TABLE fp_libraries_new RENAME TO fp_libraries"))
                    if legacy_fp_pk:
                        log.info(
                            "footprint DB schema v3 → v4: footprints PK "
                            "(library_name, footprint_name) → "
                            "(library_id, footprint_name) (rebuilding table)"
                        )
                        conn.execute(
                            text(
                                "CREATE TABLE footprints_new ("
                                "  library_name VARCHAR NOT NULL,"
                                "  footprint_name VARCHAR NOT NULL,"
                                "  library_id INTEGER NOT NULL "
                                "REFERENCES fp_libraries (id) ON DELETE CASCADE,"
                                "  description VARCHAR NOT NULL,"
                                "  tags VARCHAR NOT NULL,"
                                "  attr VARCHAR NOT NULL,"
                                "  pad_count INTEGER NOT NULL,"
                                "  has_3d_model INTEGER NOT NULL,"
                                "  PRIMARY KEY (library_id, footprint_name)"
                                ")"
                            )
                        )
                        conn.execute(
                            text(
                                "INSERT INTO footprints_new "
                                "(rowid, library_name, footprint_name, library_id, "
                                " description, tags, attr, pad_count, has_3d_model) "
                                "SELECT rowid, library_name, footprint_name, library_id, "
                                "       description, tags, attr, pad_count, has_3d_model "
                                "FROM footprints"
                            )
                        )
                        conn.execute(text("DROP TABLE footprints"))
                        conn.execute(text("ALTER TABLE footprints_new RENAME TO footprints"))
                        conn.execute(
                            text("CREATE INDEX idx_fp_library_id ON footprints (library_id)")
                        )
                        conn.execute(
                            text("CREATE INDEX idx_fp_name ON footprints (footprint_name)")
                        )
                    conn.commit()
                finally:
                    conn.execute(text("PRAGMA foreign_keys = ON"))
                migrated = True

            # Canonicalize dir_path and collapse duplicate (project, nickname)
            # rows before enforcing the per-project uniqueness index.
            healed = self._heal_duplicates_in_connection(conn)
            if healed:
                conn.commit()

            try:
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_fp_library_project_name "
                        "ON fp_libraries (project, library_name)"
                    )
                )
                conn.commit()
            except Exception as exc:
                log.warning(f"footprint DB unique project/library index creation failed: {exc}")

            try:
                for statement in _DDL_FTS.split(";\n\n"):
                    stmt = statement.strip()
                    if stmt:
                        conn.execute(text(stmt))
                conn.commit()
            except Exception as exc:
                log.warning(
                    f"FTS5 not available in this SQLite build — full-text search disabled. ({exc})"
                )

            if migrated or healed:
                try:
                    conn.execute(
                        text("INSERT INTO footprints_fts(footprints_fts) VALUES ('rebuild')")
                    )
                    conn.commit()
                except Exception as exc:
                    log.warning(f"footprints_fts rebuild failed after migration: {exc}")

            try:
                fts_docs = conn.execute(
                    text("SELECT COUNT(*) FROM footprints_fts_docsize")
                ).scalar()
                fp_count = conn.execute(text("SELECT COUNT(*) FROM footprints")).scalar()
                if fts_docs == 0 and fp_count > 0:
                    log.info(
                        f"footprint DB heal: rebuilding empty footprints_fts ({fp_count} rows)"
                    )
                    conn.execute(
                        text("INSERT INTO footprints_fts(footprints_fts) VALUES ('rebuild')")
                    )
                    conn.commit()
            except Exception as exc:
                log.warning(f"footprints_fts heal failed: {exc}")

    def _heal_duplicates_in_connection(self, conn, project: str | None = None) -> bool:
        """Canonicalize dir paths and collapse duplicate library rows in scope.

        Scope: ``None`` = every row, ``""`` = global rows only, a project id =
        global + that project.  Duplicates are keyed first by canonical
        ``(project, dir_path)`` aliases (even under different nicknames),
        then by ``(project, library_name)``; canonical paths are stored in
        place and winners keep their footprints.
        """
        q = select(
            _FpLibraryRow.id,
            _FpLibraryRow.library_name,
            _FpLibraryRow.project,
            _FpLibraryRow.dir_path,
            _FpLibraryRow.footprint_count,
            _FpLibraryRow.last_indexed,
        )
        if project == "":
            q = q.where(_FpLibraryRow.project == "")
        elif project:
            q = q.where(or_(_FpLibraryRow.project == "", _FpLibraryRow.project == project))
        rows = conn.execute(q).all()
        if not rows:
            return False

        items = [
            {
                "id": row[0],
                "library_name": row[1],
                "project": row[2],
                "dir_path": row[3],
                "footprint_count": row[4],
                "last_indexed": row[5],
                "canonical": canonical_path(row[3]),
            }
            for row in rows
        ]

        def _rank(item: dict) -> tuple:
            return (
                item["dir_path"] == item["canonical"],
                bool(item["footprint_count"]),
                item["last_indexed"] or 0.0,
                -item["id"],
            )

        delete_ids: set[int] = set()

        def _collapse(key_fn) -> list[dict]:
            groups: dict[object, list[dict]] = {}
            for item in items:
                if item["id"] in delete_ids:
                    continue
                groups.setdefault(key_fn(item), []).append(item)
            kept: list[dict] = []
            for group in groups.values():
                if len(group) > 1:
                    group.sort(key=_rank, reverse=True)
                    for loser in group[1:]:
                        delete_ids.add(loser["id"])
                    kept.append(group[0])
                else:
                    kept.append(group[0])
            return kept

        items = _collapse(lambda item: (item["project"], canonical_path_key(item["canonical"])))
        items = _collapse(lambda item: (item["project"], item["library_name"]))

        changed = bool(delete_ids)
        if delete_ids:
            ids = sorted(delete_ids)
            conn.execute(delete(_FootprintRow).where(_FootprintRow.library_id.in_(ids)))
            conn.execute(delete(_FpLibraryRow).where(_FpLibraryRow.id.in_(ids)))
        for item in items:
            if item["dir_path"] != item["canonical"]:
                conn.execute(
                    text("UPDATE fp_libraries SET dir_path = :path WHERE id = :id"),
                    {"path": item["canonical"], "id": item["id"]},
                )
                changed = True
        return changed

    def heal_duplicates(self, project: str | None = None) -> bool:
        """Canonicalize paths and collapse duplicate rows in *project* scope."""
        with self._engine.connect() as conn:
            changed = self._heal_duplicates_in_connection(conn, project)
            if changed:
                conn.commit()
        return changed

    # ------------------------------------------------------------------
    # Public API — state query (used by FootprintIndexManager for sync)
    # ------------------------------------------------------------------

    def get_library_states(
        self, project: str | None = None
    ) -> dict[tuple[str, str], tuple[int, str, str]]:
        """Return indexed libraries visible in *project* scope as
        ``{(project, library_name): (id, checksum, canonical_dir_path)}``.

        Keying by ``(project, library_name)`` keeps a project-local row and a
        same-nickname global row distinct for sync reconciliation (the project
        row shadows the global row for reads, not in the state map).
        Scope = global libraries (``project=''``) plus the current project's
        libraries when *project* is given; ``None`` returns everything.
        """
        q = select(
            _FpLibraryRow.id,
            _FpLibraryRow.library_name,
            _FpLibraryRow.project,
            _FpLibraryRow.checksum,
            _FpLibraryRow.dir_path,
            _FpLibraryRow.footprint_count,
            _FpLibraryRow.last_indexed,
        )
        clause = self._project_scope_clause(project)
        if clause is not None:
            q = q.where(clause)
        with self._Session() as session:
            rows = session.execute(q).all()
        best: dict[tuple[str, str], tuple[tuple, tuple[int, str, str]]] = {}
        for row in rows:
            canonical = canonical_path(row.dir_path)
            rank = (
                row.dir_path == canonical,
                bool(row.footprint_count),
                row.last_indexed or 0.0,
                -row.id,
            )
            key = (row.project, row.library_name)
            value = (row.id, row.checksum, canonical)
            current = best.get(key)
            if current is None or rank > current[0]:
                best[key] = (rank, value)
        return {key: entry[1] for key, entry in best.items()}

    # ------------------------------------------------------------------
    # Public API — write (used by FootprintIndexManager)
    # ------------------------------------------------------------------

    def save_library(
        self,
        library_name: str,
        raw_uri: str,
        dir_path: str,
        description: str,
        checksum: str,
        footprints: list["FootprintRecord"],
        project: str = "",
        origin: str = "table",
    ) -> int:
        """Insert or fully replace a library and its footprints.
        Returns the number of footprints stored.

        Replaces only rows for the same ``(project, library_name)`` identity
        or canonical ``dir_path`` aliases **within the same project scope**;
        other projects' same-nickname rows are never deleted.
        """
        now = time.time()
        canonical_dir = canonical_path(dir_path)
        canonical_key = canonical_path_key(canonical_dir)
        with self._Session() as session:
            existing = session.execute(
                select(
                    _FpLibraryRow.id,
                    _FpLibraryRow.library_name,
                    _FpLibraryRow.project,
                    _FpLibraryRow.dir_path,
                )
            ).all()
            delete_ids = {
                row.id
                for row in existing
                if (row.project == project and row.library_name == library_name)
                or (row.project == project and canonical_path_key(row.dir_path) == canonical_key)
            }
            if delete_ids:
                session.execute(
                    delete(_FootprintRow).where(_FootprintRow.library_id.in_(delete_ids))
                )
                session.execute(
                    _FpLibraryRow.__table__.delete().where(_FpLibraryRow.id.in_(delete_ids))
                )

            lib_row = _FpLibraryRow(
                library_name=library_name,
                project=project,
                raw_uri=raw_uri,
                dir_path=canonical_dir,
                description=description,
                checksum=checksum,
                footprint_count=len(footprints),
                last_indexed=now,
                origin=origin,
            )
            session.add(lib_row)
            session.flush()
            lib_id: int = lib_row.id

            if footprints:
                session.execute(
                    insert(_FootprintRow),
                    [
                        {
                            "library_name": library_name,
                            "footprint_name": fp.footprint_name,
                            "library_id": lib_id,
                            "description": fp.description,
                            "tags": fp.tags,
                            "attr": fp.attr,
                            "pad_count": fp.pad_count,
                            "has_3d_model": int(fp.has_3d_model),
                        }
                        for fp in footprints
                    ],
                )
            session.commit()

        return len(footprints)

    def touch_library(
        self,
        lib_id: int,
        checksum: str,
        dir_path: str,
        raw_uri: str | None = None,
    ) -> None:
        """Update only checksum and canonical dir_path (and raw_uri if given)."""
        values: dict[str, object] = {
            "checksum": checksum,
            "dir_path": canonical_path(dir_path),
        }
        if raw_uri is not None:
            values["raw_uri"] = raw_uri
        with self._Session() as session:
            session.execute(
                _FpLibraryRow.__table__.update().where(_FpLibraryRow.id == lib_id).values(**values)
            )
            session.commit()

    def delete_library(self, lib_id: int) -> None:
        """Delete a library row (footprints removed via ON DELETE CASCADE)."""
        with self._Session() as session:
            session.execute(_FpLibraryRow.__table__.delete().where(_FpLibraryRow.id == lib_id))
            session.commit()

    # ------------------------------------------------------------------
    # Public API — search
    # ------------------------------------------------------------------

    def search(
        self, query: str, limit: int = 50, project: str | None = None
    ) -> list["FootprintRecord"]:
        """Full-text search across footprint_name, description, and tags.
        Falls back to LIKE search if FTS5 is unavailable.

        *project* scope = global libraries (``project=''``) plus that
        project's libraries; ``None`` searches everything.
        """
        safe_query = self._fts_escape(query)
        params: dict[str, object] = {"q": safe_query, "lim": limit}
        if project == "":
            # Project scope: global libraries only.
            sql = text(
                """
                SELECT f.library_name, f.footprint_name, f.library_id,
                       f.description, f.tags, f.attr, f.pad_count, f.has_3d_model
                FROM footprints_fts fts
                JOIN footprints f ON f.rowid = fts.rowid
                JOIN fp_libraries lib ON f.library_id = lib.id
                WHERE footprints_fts MATCH :q AND lib.project = ''
                ORDER BY rank
                LIMIT :lim
                """
            )
        elif project:
            # Project scope: global plus the given project's libraries.
            params["proj"] = project
            sql = text(
                """
                SELECT f.library_name, f.footprint_name, f.library_id,
                       f.description, f.tags, f.attr, f.pad_count, f.has_3d_model
                FROM footprints_fts fts
                JOIN footprints f ON f.rowid = fts.rowid
                JOIN fp_libraries lib ON f.library_id = lib.id
                WHERE footprints_fts MATCH :q
                  AND (
                    lib.project = :proj
                    OR (
                      lib.project = ''
                      AND NOT EXISTS (
                        SELECT 1 FROM fp_libraries p
                        WHERE p.project = :proj AND p.library_name = lib.library_name
                      )
                    )
                  )
                ORDER BY rank
                LIMIT :lim
                """
            )
        else:
            # No scope: search everything.
            sql = text(
                """
                SELECT f.library_name, f.footprint_name, f.library_id,
                       f.description, f.tags, f.attr, f.pad_count, f.has_3d_model
                FROM footprints_fts fts
                JOIN footprints f ON f.rowid = fts.rowid
                JOIN fp_libraries lib ON f.library_id = lib.id
                WHERE footprints_fts MATCH :q
                ORDER BY rank
                LIMIT :lim
                """
            )
        try:
            with self._engine.connect() as conn:
                rows = conn.execute(sql, params).all()
            return [self._row_to_footprint(r) for r in rows]
        except Exception:
            log.debug("FTS5 unavailable, falling back to LIKE search")
            return self.search_by_name(query, limit=limit, project=project)

    def search_by_name(
        self,
        name: str,
        exact: bool = False,
        limit: int = 50,
        project: str | None = None,
    ) -> list["FootprintRecord"]:
        """Search footprints by name substring or exact match.

        *project* scope = global libraries (``project=''``) plus that
        project's libraries, with project rows shadowing same-nickname global
        rows; ``None`` searches everything.
        """
        with self._Session() as session:
            ids = self._effective_all_library_ids(session, project)
            if not ids:
                return []
            q = select(_FootprintRow).where(_FootprintRow.library_id.in_(ids))
            if exact:
                q = q.where(func.lower(_FootprintRow.footprint_name) == name.lower())
            else:
                q = q.where(
                    _FootprintRow.footprint_name.ilike(f"%{self._like_escape(name)}%", escape="\\")
                )
            rows = session.execute(q.limit(limit)).scalars().all()
        return [self._orm_to_footprint(r) for r in rows]

    # ------------------------------------------------------------------
    # Public API — lookup
    # ------------------------------------------------------------------

    @staticmethod
    def _fp_library_row_rank(row: _FpLibraryRow) -> tuple:
        canonical = canonical_path(row.dir_path)
        return (
            row.dir_path == canonical,
            bool(row.footprint_count),
            row.last_indexed or 0.0,
            -row.id,
        )

    def _select_fp_library_row(
        self,
        session,
        name: str,
        project: str | None,
        exact: bool = False,
    ) -> _FpLibraryRow | None:
        """Deterministically pick one library row for *name* and *project*.

        A project row shadows a same-nickname global row in project scope.
        Legacy duplicate rows are ranked deterministically instead of using
        ``scalar_one`` (which would raise MultipleResultsFound).
        """
        q = select(_FpLibraryRow).where(_FpLibraryRow.library_name == name)
        if exact:
            q = q.where(_FpLibraryRow.project == project)
            rows = session.execute(q).scalars().all()
            return max(rows, key=self._fp_library_row_rank) if rows else None
        if project == "":
            q = q.where(_FpLibraryRow.project == "")
        elif project is not None:
            q = q.where(or_(_FpLibraryRow.project == "", _FpLibraryRow.project == project))
        rows = session.execute(q).scalars().all()
        if not rows:
            return None
        if project:
            project_rows = [r for r in rows if r.project == project]
            if project_rows:
                rows = project_rows
            else:
                rows = [r for r in rows if r.project == ""]
        return max(rows, key=self._fp_library_row_rank) if rows else None

    def _effective_library_ids(self, library_name: str, project: str | None) -> list[int]:
        """Ids of the *library_name* row(s) visible in *project* scope.

        Project scope applies shadow semantics (project row overrides global
        same-nickname row).  ``None`` (unscoped) returns every matching row.
        """
        with self._Session() as session:
            q = select(_FpLibraryRow).where(_FpLibraryRow.library_name == library_name)
            clause = self._project_scope_clause(project)
            if clause is not None:
                q = q.where(clause)
            rows = session.execute(q).scalars().all()
            if not rows:
                return []
            if project is None:
                return [r.id for r in rows]
            if project:
                project_rows = [r for r in rows if r.project == project]
                if project_rows:
                    return [max(project_rows, key=self._fp_library_row_rank).id]
            global_rows = [r for r in rows if r.project == ""]
            return [max(global_rows, key=self._fp_library_row_rank).id] if global_rows else []

    def _effective_library_rows(self, session, project: str | None) -> list[_FpLibraryRow]:
        """All library rows visible in *project* scope with shadow applied."""
        q = select(_FpLibraryRow)
        clause = self._project_scope_clause(project)
        if clause is not None:
            q = q.where(clause)
        rows = session.execute(q).scalars().all()
        if project is None:
            return sorted(rows, key=lambda r: (r.library_name, r.id))
        by_name: dict[str, list[_FpLibraryRow]] = {}
        for row in rows:
            by_name.setdefault(row.library_name, []).append(row)
        chosen: list[_FpLibraryRow] = []
        for name, group in by_name.items():
            if project:
                project_rows = [r for r in group if r.project == project]
                if project_rows:
                    chosen.append(max(project_rows, key=self._fp_library_row_rank))
                    continue
            global_rows = [r for r in group if r.project == ""]
            if global_rows:
                chosen.append(max(global_rows, key=self._fp_library_row_rank))
        return sorted(chosen, key=lambda r: (r.library_name, r.id))

    def _effective_all_library_ids(self, session, project: str | None) -> list[int]:
        return [r.id for r in self._effective_library_rows(session, project)]

    def get_footprint(
        self,
        library_name: str,
        footprint_name: str,
        project: str | None = None,
    ) -> "FootprintRecord | None":
        """Look up a single footprint by (library_name, footprint_name),
        scoped to *project* with project-over-global shadow semantics."""
        ids = self._effective_library_ids(library_name, project)
        if not ids:
            return None
        with self._Session() as session:
            rows = (
                session.execute(
                    select(_FootprintRow).where(
                        _FootprintRow.library_id.in_(ids),
                        _FootprintRow.footprint_name == footprint_name,
                    )
                )
                .scalars()
                .all()
            )
        if not rows:
            return None
        # Unscoped legacy lookup across multiple rows: deterministic winner.
        row = max(rows, key=lambda r: (-r.library_id, r.footprint_name))
        return self._orm_to_footprint(row)

    def get_library_footprints(
        self, library_name: str, project: str | None = None
    ) -> list["FootprintRecord"]:
        """Return all footprints in a library, ordered by name, scoped to
        *project* with project-over-global shadow semantics."""
        ids = self._effective_library_ids(library_name, project)
        if not ids:
            return []
        with self._Session() as session:
            rows = (
                session.execute(
                    select(_FootprintRow)
                    .where(_FootprintRow.library_id.in_(ids))
                    .order_by(_FootprintRow.footprint_name)
                )
                .scalars()
                .all()
            )
        return [self._orm_to_footprint(r) for r in rows]

    def get_all_libraries(self, project: str | None = None) -> list["FpLibraryRecord"]:
        """Return effective library records scoped to *project* (global plus
        project libraries; project shadows global; everything when ``None``),
        ordered alphabetically."""
        with self._Session() as session:
            rows = self._effective_library_rows(session, project)
        return [self._orm_to_library(r) for r in rows]

    def get_library_by_name(
        self, name: str, project: str | None = None
    ) -> "FpLibraryRecord | None":
        """Look up one library record by nickname in *project* scope."""
        with self._Session() as session:
            row = self._select_fp_library_row(session, name, project)
        return self._orm_to_library(row) if row else None

    def get_library_by_name_exact(self, name: str, project: str) -> "FpLibraryRecord | None":
        """Look up a library row by nickname and exact owning project."""
        with self._Session() as session:
            row = self._select_fp_library_row(session, name, project, exact=True)
        return self._orm_to_library(row) if row else None

    def library_name_exists(self, library_name: str, project: str | None = None) -> bool:
        """True if a library row with this nickname exists.

        ``project is None`` checks any scope; ``project == ""`` checks only
        the global rows; a non-empty project checks only rows owned by that
        project (sibling projects' local rows do not collide).
        """
        with self._Session() as session:
            q = select(_FpLibraryRow.id).where(_FpLibraryRow.library_name == library_name)
            if project is not None:
                q = q.where(_FpLibraryRow.project == project)
            row = session.execute(q).first()
        return row is not None

    def get_all_footprint_names(self, project: str | None = None) -> set[str]:
        """Return every footprint name visible in *project* scope (global plus
        project libraries with shadowing; everything when ``None``)."""
        with self._Session() as session:
            ids = self._effective_all_library_ids(session, project)
            if not ids:
                return set()
            rows = (
                session.execute(
                    select(_FootprintRow.footprint_name).where(_FootprintRow.library_id.in_(ids))
                )
                .scalars()
                .all()
            )
        return set(rows)

    def get_all_library_footprints(self, project: str | None = None) -> set[tuple[str, str]]:
        """Return every ``(library_name, footprint_name)`` pair visible in
        *project* scope (global plus project libraries with shadowing;
        everything when ``None``)."""
        with self._Session() as session:
            ids = self._effective_all_library_ids(session, project)
            if not ids:
                return set()
            rows = session.execute(
                select(_FootprintRow.library_name, _FootprintRow.footprint_name).where(
                    _FootprintRow.library_id.in_(ids)
                )
            ).all()
        return set(rows)

    def get_stats(self, project: str | None = None) -> "DbStats":
        """Return summary statistics about the database, scoped to *project*
        (global plus project libraries with shadowing; everything when
        ``None``)."""
        with self._Session() as session:
            libs = self._effective_library_rows(session, project)
            ids = [row.id for row in libs]
            if ids:
                fp_count: int = session.execute(
                    select(func.count())
                    .select_from(_FootprintRow)
                    .where(_FootprintRow.library_id.in_(ids))
                ).scalar_one()
            else:
                fp_count = 0
            last_sync = session.execute(select(func.max(_FpLibraryRow.last_indexed))).scalar_one()
        return DbStats(
            library_count=len(libs),
            footprint_count=fp_count,
            last_sync=float(last_sync) if last_sync else 0.0,
            db_path=self._db_path,
        )

    def close(self) -> None:
        """Dispose the engine (closes all pooled connections)."""
        self._engine.dispose()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _fts_escape(query: str) -> str:
        """Convert a plain user query into a safe FTS5 MATCH expression."""
        tokens = re.split(r"\s+", query.strip())
        # Strip double-quotes from each token to avoid malformed FTS5 MATCH syntax
        cleaned = [t.replace('"', "") for t in tokens if t]
        escaped = " ".join(f'"{t}"' for t in cleaned if t)
        return escaped if escaped else '""'

    @staticmethod
    def _like_escape(s: str) -> str:
        """Escape LIKE special characters in a user-supplied substring."""
        return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _project_scope_clause(project: str | None = None):
        """A WHERE clause fragment limiting rows to *project* scope.

        Scope = global libraries (``project=''``) plus the given project's
        libraries.  An empty string means global-only scope (filters out all
        project-local rows); ``None`` (no project context) returns ``None``,
        meaning the caller should not filter at all.
        """
        if project is None:
            return None
        if project == "":
            return _FpLibraryRow.project == ""
        return or_(_FpLibraryRow.project == "", _FpLibraryRow.project == project)

    @staticmethod
    def _orm_to_footprint(row: _FootprintRow) -> "FootprintRecord":
        return FootprintRecord(
            library_name=row.library_name,
            footprint_name=row.footprint_name,
            library_id=row.library_id,
            description=row.description,
            tags=row.tags,
            attr=row.attr,
            pad_count=row.pad_count,
            has_3d_model=bool(row.has_3d_model),
        )

    @staticmethod
    def _orm_to_library(row: _FpLibraryRow) -> "FpLibraryRecord":
        return FpLibraryRecord(
            id=row.id,
            library_name=row.library_name,
            project=row.project,
            raw_uri=row.raw_uri,
            dir_path=row.dir_path,
            description=row.description,
            checksum=row.checksum,
            footprint_count=row.footprint_count,
            last_indexed=row.last_indexed,
            origin=row.origin,
        )

    @staticmethod
    def _row_to_footprint(row) -> "FootprintRecord":
        """Convert a raw DB row (from FTS query) to FootprintRecord."""
        return FootprintRecord(
            library_name=row.library_name,
            footprint_name=row.footprint_name,
            library_id=row.library_id,
            description=row.description,
            tags=row.tags,
            attr=row.attr,
            pad_count=row.pad_count,
            has_3d_model=bool(row.has_3d_model),
        )
