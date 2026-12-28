"""Tests for FootprintDatabase — SQLAlchemy/SQLite storage layer for the
indexed footprint libraries (full-text index sync in particular)."""

import os
import sqlite3

import pytest
from sqlalchemy import text

from kcaa.utils.footprint_database import FootprintDatabase, FootprintRecord


def _make_record(lib_name: str, fp_name: str, **kwargs) -> FootprintRecord:
    defaults = {
        "library_name": lib_name,
        "footprint_name": fp_name,
        "library_id": 0,
        "description": "sensor",
        "tags": "passive",
        "attr": "smd",
        "pad_count": 2,
        "has_3d_model": False,
    }
    defaults.update(kwargs)
    return FootprintRecord(**defaults)


@pytest.fixture
def db():
    d = FootprintDatabase(":memory:")
    yield d
    d.close()


class TestFTSUpdateTrigger:
    """A raw UPDATE on the footprints table (no save_library round trip) must
    keep footprints_fts in sync: stale tokens disappear, new tokens appear."""

    @pytest.fixture(autouse=True)
    def _populate(self, db):
        self.db = db
        db.save_library(
            "Lib",
            "${KICAD10_FOOTPRINT_DIR}/Lib.pretty",
            "/tmp/Lib.pretty",
            "desc",
            "checksum",
            [
                _make_record("Lib", "R_0402", description="resistor smd"),
                _make_record("Lib", "C_0402", description="capacitor smd", tags="capacitor"),
            ],
        )

    def test_update_refreshes_fts_description(self):
        from sqlalchemy import text as sql_text

        with self.db._engine.connect() as conn:
            conn.execute(
                sql_text(
                    "UPDATE footprints SET description = 'new token XYZ' "
                    "WHERE footprint_name = 'R_0402'"
                )
            )
            conn.commit()

        # The new description token is searchable with the full new row.
        found = self.db.search("XYZ")
        assert any(f.footprint_name == "R_0402" and f.description == "new token XYZ" for f in found)

        # A second in-place update removes the previous description token.
        with self.db._engine.connect() as conn:
            conn.execute(
                sql_text(
                    "UPDATE footprints SET description = 'scrubbed clean' "
                    "WHERE footprint_name = 'R_0402'"
                )
            )
            conn.commit()
        assert self.db.search("XYZ") == []
        assert any(f.footprint_name == "R_0402" for f in self.db.search("scrubbed"))

    def test_update_refreshes_fts_tags(self):
        from sqlalchemy import text as sql_text

        # 'KWX' appears in no other column — only the tags column is indexed
        # with it, so it isolates the tags-update path.
        with self.db._engine.connect() as conn:
            conn.execute(
                sql_text(
                    "UPDATE footprints SET tags = 'special KWX' WHERE footprint_name = 'C_0402'"
                )
            )
            conn.commit()

        assert any(f.footprint_name == "C_0402" for f in self.db.search("KWX"))

        with self.db._engine.connect() as conn:
            conn.execute(
                sql_text("UPDATE footprints SET tags = 'gone' WHERE footprint_name = 'C_0402'")
            )
            conn.commit()
        assert self.db.search("KWX") == []


def _create_legacy_fp_db(db_path, version: int, libraries, footprints) -> None:
    """Create a v1/v2/v3 footprint DB with legacy global nickname uniqueness."""
    conn = sqlite3.connect(str(db_path))
    lib_cols = [
        "id INTEGER PRIMARY KEY AUTOINCREMENT",
        "library_name VARCHAR NOT NULL UNIQUE",
        "raw_uri VARCHAR NOT NULL DEFAULT ''",
        "dir_path VARCHAR NOT NULL DEFAULT ''",
        "description VARCHAR NOT NULL DEFAULT ''",
        "checksum VARCHAR NOT NULL DEFAULT ''",
        "footprint_count INTEGER NOT NULL DEFAULT 0",
        "last_indexed FLOAT NOT NULL DEFAULT 0.0",
    ]
    if version >= 2:
        lib_cols.append("project VARCHAR NOT NULL DEFAULT ''")
    if version >= 3:
        lib_cols.append("origin VARCHAR NOT NULL DEFAULT 'table'")
    conn.execute(f"CREATE TABLE fp_libraries ({', '.join(lib_cols)})")
    conn.execute(
        "CREATE TABLE footprints ("
        "library_name VARCHAR NOT NULL, "
        "footprint_name VARCHAR NOT NULL, "
        "library_id INTEGER NOT NULL, "
        "description VARCHAR NOT NULL DEFAULT '', "
        "tags VARCHAR NOT NULL DEFAULT '', "
        "attr VARCHAR NOT NULL DEFAULT '', "
        "pad_count INTEGER NOT NULL DEFAULT 0, "
        "has_3d_model INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (library_name, footprint_name))"
    )
    for lib in libraries:
        cols = ["library_name", "raw_uri", "dir_path", "description", "footprint_count"]
        vals = [
            lib["library_name"],
            lib.get("raw_uri", "u"),
            lib.get("dir_path", "/p"),
            lib.get("description", ""),
            lib.get("footprint_count", 0),
        ]
        if version >= 2:
            cols.append("project")
            vals.append(lib.get("project", ""))
        if version >= 3:
            cols.append("origin")
            vals.append(lib.get("origin", "table"))
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(f"INSERT INTO fp_libraries ({', '.join(cols)}) VALUES ({placeholders})", vals)
    for fp in footprints:
        conn.execute(
            "INSERT INTO footprints "
            "(library_name, footprint_name, library_id, description, tags, attr, "
            " pad_count, has_3d_model) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                fp["library_name"],
                fp["footprint_name"],
                fp.get("library_id", 1),
                fp.get("description", ""),
                fp.get("tags", ""),
                fp.get("attr", ""),
                fp.get("pad_count", 0),
                int(fp.get("has_3d_model", False)),
            ),
        )
    conn.commit()
    conn.close()


class TestLegacyMigrationV4:
    @pytest.mark.parametrize("version", [1, 2, 3])
    def test_legacy_db_migrates_preserving_data_and_enabling_sibling_scope(self, tmp_path, version):
        db_path = tmp_path / f"legacy_v{version}.db"
        _create_legacy_fp_db(
            db_path,
            version,
            [
                {
                    "library_name": "LegacyLib",
                    "dir_path": "/legacy/LegacyLib.pretty",
                    "description": "legacy lib",
                    "footprint_count": 1,
                }
            ],
            [
                {
                    "library_name": "LegacyLib",
                    "footprint_name": "FP1",
                    "description": "legacy token",
                    "tags": "legacy tag",
                }
            ],
        )
        db = FootprintDatabase(str(db_path))
        try:
            libs = db.get_all_libraries(None)
            assert [lib.library_name for lib in libs] == ["LegacyLib"]
            assert libs[0].project == ""
            assert libs[0].origin == "table"
            assert db.get_footprint("LegacyLib", "FP1", project="").description == "legacy token"
            assert [r.footprint_name for r in db.search("legacy")] == ["FP1"]

            # The migrated DB no longer enforces global nickname uniqueness and
            # footprints are keyed per library_id: a same-nickname project
            # library can reuse both nickname and footprint name.
            db.save_library(
                "LegacyLib",
                "u2",
                "/proj/LegacyLib.pretty",
                "project lib",
                "c2",
                [_make_record("LegacyLib", "FP1", description="project token", tags="project tag")],
                project="/proj",
            )
            assert db.get_footprint("LegacyLib", "FP1", project="/proj").description == (
                "project token"
            )
            assert db.get_footprint("LegacyLib", "FP1", project="").description == "legacy token"
            # Project scope shadows the same-nickname global library.
            assert [r.footprint_name for r in db.search("legacy", project="/proj")] == []
            assert [r.footprint_name for r in db.search("legacy", project="")] == ["FP1"]
            assert [r.footprint_name for r in db.search("project", project="/proj")] == ["FP1"]
        finally:
            db.close()

        # Reopening a migrated DB is a no-op migration and keeps data + FTS.
        db2 = FootprintDatabase(str(db_path))
        try:
            assert len(db2.get_all_libraries(None)) == 2
            assert [r.footprint_name for r in db2.search("project")] == ["FP1"]
        finally:
            db2.close()

    def test_v3_migration_canonicalizes_dir_path(self, tmp_path):
        real_dir = tmp_path / "real" / "Parts.pretty"
        real_dir.mkdir(parents=True)
        (real_dir / "FP1.kicad_mod").write_text(
            '(footprint "FP1" (layer "F.Cu") (descr "aliased"))', encoding="utf-8"
        )
        alias_dir = tmp_path / "alias.pretty"
        os.symlink(real_dir, alias_dir)
        db_path = tmp_path / "legacy_v3_alias.db"
        _create_legacy_fp_db(
            db_path,
            3,
            [
                {
                    "library_name": "Parts",
                    "dir_path": str(alias_dir),
                    "footprint_count": 1,
                }
            ],
            [{"library_name": "Parts", "footprint_name": "FP1", "description": "aliased"}],
        )
        db = FootprintDatabase(str(db_path))
        try:
            lib = db.get_library_by_name("Parts", project="")
            assert lib.dir_path == os.path.realpath(str(real_dir))
            assert db.get_footprint("Parts", "FP1", project="") is not None
            assert [r.footprint_name for r in db.search("aliased")] == ["FP1"]
        finally:
            db.close()

    def test_v3_migration_collapses_same_project_canonical_alias_nicknames(self, tmp_path):
        """Different nicknames in one project pointing through symlink aliases
        at the same .pretty collapse during migration, preserving the winner
        and its FTS row while global/sibling rows for the same path survive."""
        real_dir = tmp_path / "real" / "Parts.pretty"
        real_dir.mkdir(parents=True)
        alias_dir = tmp_path / "alias.pretty"
        os.symlink(real_dir, alias_dir)
        db_path = tmp_path / "legacy_v3_alias_nicknames.db"
        _create_legacy_fp_db(
            db_path,
            3,
            [
                {
                    "library_name": "GlobalParts",
                    "dir_path": str(real_dir),
                    "project": "",
                    "footprint_count": 1,
                },
                {
                    "library_name": "AliasOne",
                    "dir_path": str(alias_dir),
                    "project": "/proj",
                    "footprint_count": 1,
                    "last_indexed": 5.0,
                },
                {
                    "library_name": "SiblingParts",
                    "dir_path": str(real_dir),
                    "project": "/sibling",
                    "footprint_count": 1,
                },
                {
                    "library_name": "CanonicalParts",
                    "dir_path": str(real_dir),
                    "project": "/proj",
                    "footprint_count": 1,
                    "last_indexed": 1.0,
                },
            ],
            [
                {
                    "library_name": "GlobalParts",
                    "footprint_name": "GLOBAL_FP",
                    "library_id": 1,
                    "description": "global token",
                },
                {
                    "library_name": "AliasOne",
                    "footprint_name": "ALIAS_FP",
                    "library_id": 2,
                    "description": "alias token",
                },
                {
                    "library_name": "SiblingParts",
                    "footprint_name": "SIBLING_FP",
                    "library_id": 3,
                    "description": "sibling token",
                },
                {
                    "library_name": "CanonicalParts",
                    "footprint_name": "WIN_FP",
                    "library_id": 4,
                    "description": "canonical token",
                },
            ],
        )
        db = FootprintDatabase(str(db_path))
        try:
            rows = db.get_all_libraries(None)
            assert sorted((r.project, r.library_name) for r in rows) == [
                ("", "GlobalParts"),
                ("/proj", "CanonicalParts"),
                ("/sibling", "SiblingParts"),
            ]
            assert db.get_footprint("CanonicalParts", "WIN_FP", project="/proj") is not None
            assert db.get_footprint("AliasOne", "ALIAS_FP", project="/proj") is None
            assert [r.footprint_name for r in db.search("canonical", project="/proj")] == ["WIN_FP"]
            assert db.search("alias") == []
            assert [r.footprint_name for r in db.search("global", project="")] == ["GLOBAL_FP"]
            assert [r.footprint_name for r in db.search("sibling", project="/sibling")] == [
                "SIBLING_FP"
            ]
        finally:
            db.close()

        # Reopening is idempotent and FTS remains consistent.
        db2 = FootprintDatabase(str(db_path))
        try:
            assert len(db2.get_all_libraries(None)) == 3
            assert [r.footprint_name for r in db2.search("canonical", project="/proj")] == [
                "WIN_FP"
            ]
        finally:
            db2.close()


class TestFootprintScopeAndShadow:
    def test_project_local_shadows_global_same_nickname(self, tmp_path):
        db = FootprintDatabase(str(tmp_path / "fp.db"))
        try:
            db.save_library(
                "parts",
                "g",
                "/global/parts.pretty",
                "global lib",
                "c-g",
                [_make_record("parts", "Shared", description="global token")],
            )
            db.save_library(
                "parts",
                "p",
                "/proj/parts.pretty",
                "project lib",
                "c-p",
                [
                    _make_record("parts", "Shared", description="project token"),
                    _make_record("parts", "OnlyProj", description="only project"),
                ],
                project="/proj",
            )
            db.save_library(
                "other",
                "o",
                "/global/other.pretty",
                "other lib",
                "c-o",
                [_make_record("other", "OtherFP", description="other global")],
            )

            assert db.get_footprint("parts", "Shared", project="/proj").description == (
                "project token"
            )
            assert db.get_footprint("parts", "Shared", project="").description == "global token"
            assert db.get_footprint("parts", "Shared", project="/sibling").description == (
                "global token"
            )
            assert [
                r.footprint_name for r in db.get_library_footprints("parts", project="/proj")
            ] == ["OnlyProj", "Shared"]
            assert [r.footprint_name for r in db.get_library_footprints("parts", project="")] == [
                "Shared"
            ]

            # Search follows shadow semantics.
            assert [r.library_name for r in db.search("token", project="/proj")] == ["parts"]
            assert [
                r.footprint_name
                for r in db.search("token", project="/proj")
                if r.description == "project token"
            ] == ["Shared"]
            assert [r.library_name for r in db.search("global", project="/proj")] == ["other"]
            assert [r.footprint_name for r in db.search("global", project="")] == [
                "Shared",
                "OtherFP",
            ]

            assert db.get_all_library_footprints("/proj") == {
                ("parts", "Shared"),
                ("parts", "OnlyProj"),
                ("other", "OtherFP"),
            }
            assert db.get_all_library_footprints("") == {
                ("parts", "Shared"),
                ("other", "OtherFP"),
            }
            assert db.get_all_footprint_names("/proj") == {"Shared", "OnlyProj", "OtherFP"}
            proj_libs = db.get_all_libraries("/proj")
            assert {lib.library_name for lib in proj_libs} == {"parts", "other"}
            assert next(l for l in proj_libs if l.library_name == "parts").project == "/proj"
            assert {lib.library_name for lib in db.get_all_libraries(None)} == {"parts", "other"}
            assert db.get_stats("/proj").library_count == 2
            assert db.get_stats("/proj").footprint_count == 3
            assert db.get_stats("").library_count == 2
            assert db.get_stats("").footprint_count == 2
        finally:
            db.close()

    def test_library_name_exists_is_scoped_by_project(self, tmp_path):
        db = FootprintDatabase(str(tmp_path / "fp.db"))
        try:
            db.save_library("parts", "u", "/pA/parts.pretty", "d", "c", [], project="/pA")
            assert db.library_name_exists("parts") is True
            assert db.library_name_exists("parts", project="/pA") is True
            assert db.library_name_exists("parts", project="/pB") is False
            assert db.library_name_exists("parts", project="") is False
            db.save_library("parts", "u", "/g/parts.pretty", "d", "c", [], project="")
            assert db.library_name_exists("parts", project="") is True
            assert db.library_name_exists("parts", project="/pB") is False
        finally:
            db.close()

    def test_manual_duplicate_rows_accessors_tolerate_and_save_heals(self, tmp_path):
        db = FootprintDatabase(str(tmp_path / "fp.db"))
        try:
            db.save_library(
                "Dup",
                "u",
                "/p1/Dup.pretty",
                "d",
                "c1",
                [_make_record("Dup", "F1")],
                project="/p",
            )
            with db._engine.begin() as conn:
                conn.execute(text("DROP INDEX uq_fp_library_project_name"))
                conn.execute(
                    text(
                        "INSERT INTO fp_libraries "
                        "(id, library_name, project, raw_uri, dir_path, description, "
                        " checksum, footprint_count, last_indexed, origin) "
                        "VALUES (2, 'Dup', '/p', 'u2', '/p2/Dup.pretty', 'd2', 'c2', 1, 0.0, 'table')"
                    )
                )
                conn.execute(
                    text(
                        "INSERT INTO footprints "
                        "(library_name, footprint_name, library_id, description, tags, attr, "
                        " pad_count, has_3d_model) "
                        "VALUES ('Dup', 'F2', 2, '', '', '', 0, 0)"
                    )
                )

            # Legacy duplicates must not raise SQLAlchemy MultipleResultsFound.
            assert db.get_library_by_name_exact("Dup", "/p").id == 1
            assert db.get_library_by_name("Dup", "/p").id == 1
            assert db.get_footprint("Dup", "F1", project="/p") is not None
            assert db.get_footprint("Dup", "F2", project="/p") is None
            assert [r.footprint_name for r in db.get_library_footprints("Dup", project="/p")] == [
                "F1"
            ]
            assert db.get_library_states("/p")[("/p", "Dup")][0] == 1

            # save_library replaces all duplicate rows for the identity.
            db.save_library(
                "Dup",
                "u3",
                "/p3/Dup.pretty",
                "d3",
                "c3",
                [_make_record("Dup", "F3")],
                project="/p",
            )
            rows = [l for l in db.get_all_libraries(None) if l.library_name == "Dup"]
            assert len(rows) == 1
            assert rows[0].dir_path == "/p3/Dup.pretty"
            assert db.get_footprint("Dup", "F3", project="/p") is not None
            assert db.get_footprint("Dup", "F1", project="/p") is None
        finally:
            db.close()

    def test_save_replaces_same_project_alias_nickname_and_preserves_other_scopes(self, tmp_path):
        """save_library deletes same-project canonical alias rows even under a
        different nickname, while preserving global/sibling rows that share
        the same canonical directory path."""
        real_dir = tmp_path / "real" / "parts.pretty"
        real_dir.mkdir(parents=True)
        alias_dir = tmp_path / "alias.pretty"
        os.symlink(real_dir, alias_dir)
        db = FootprintDatabase(str(tmp_path / "fp.db"))
        try:
            db.save_library(
                "GlobalParts",
                "u",
                str(real_dir),
                "global",
                "g",
                [_make_record("GlobalParts", "G_FP")],
                project="",
            )
            db.save_library(
                "SiblingParts",
                "u",
                str(real_dir),
                "sibling",
                "s",
                [_make_record("SiblingParts", "S_FP")],
                project="/sibling",
            )
            db.save_library(
                "AliasParts",
                "u",
                str(alias_dir),
                "alias",
                "a",
                [_make_record("AliasParts", "A_FP")],
                project="/p",
            )

            db.save_library(
                "CanonicalParts",
                "u",
                str(real_dir),
                "canonical",
                "c",
                [_make_record("CanonicalParts", "C_FP")],
                project="/p",
            )

            rows = {(r.project, r.library_name): r.dir_path for r in db.get_all_libraries(None)}
            assert rows == {
                ("", "GlobalParts"): os.path.realpath(str(real_dir)),
                ("/sibling", "SiblingParts"): os.path.realpath(str(real_dir)),
                ("/p", "CanonicalParts"): os.path.realpath(str(real_dir)),
            }
            assert db.get_footprint("AliasParts", "A_FP", project="/p") is None
            assert db.get_footprint("CanonicalParts", "C_FP", project="/p") is not None
            assert db.get_footprint("GlobalParts", "G_FP", project="") is not None
            assert db.get_footprint("SiblingParts", "S_FP", project="/sibling") is not None
        finally:
            db.close()
