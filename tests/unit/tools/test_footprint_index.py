"""
Unit tests for:
  - kcaa/utils/pcb_library_utils.py  (Table-type fix + attr/has_3d_model)
  - kcaa/utils/footprint_database.py
  - kcaa/utils/footprint_index_manager.py
"""

import os

from kcaa.utils import pcb_library_utils
from kcaa.utils.footprint_database import (
    FootprintDatabase,
    FootprintRecord,
)
from kcaa.utils.footprint_index_manager import FootprintIndexManager
from kcaa.utils.pcb_library_utils import (
    _build_env_map,
    _parse_fp_lib_table_recursive,
    _parse_pad,
    build_effective_library_list,
    parse_fp_lib_table,
    parse_kicad_mod,
)

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
FP_LIB_TABLE = os.path.join(FIXTURE_DIR, "fp-lib-table")
TEST_MOD = os.path.join(FIXTURE_DIR, "TestRes.kicad_mod")


def _compute_dir_checksum(path: str) -> str:
    return FootprintIndexManager._compute_dir_checksum(path)


# ---------------------------------------------------------------------------
# Helpers — build temporary .pretty and fp-lib-table fixtures
# ---------------------------------------------------------------------------


def _make_pretty(tmp_path, name: str, mods: list[str]) -> str:
    """Create a .pretty directory with given .kicad_mod filenames (empty)."""
    lib_dir = tmp_path / f"{name}.pretty"
    lib_dir.mkdir()
    for mod in mods:
        (lib_dir / f"{mod}.kicad_mod").write_text(
            f'(footprint "{mod}" (layer "F.Cu") (descr "{mod} desc") (tags "tag") (attr smd))'
        )
    return str(lib_dir)


def _make_fp_lib_table(path: str, entries: list[tuple[str, str]]) -> str:
    """Write a minimal fp-lib-table with given (nickname, uri) entries."""
    lines = ["(fp_lib_table\n  (version 7)"]
    for nick, uri in entries:
        lines.append(
            f'  (lib (name "{nick}") (type "KiCad") (uri "{uri}") (options "") (descr ""))'
        )
    lines.append(")")
    with open(path, "w") as f:
        f.write("\n".join(lines))
    return path


def _make_table_entry_fp_lib_table(outer_path: str, inner_path: str) -> None:
    """Write an fp-lib-table where one entry has type="Table"."""
    content = (
        "(fp_lib_table\n  (version 7)\n"
        f'  (lib (name "System") (type "Table") (uri "{inner_path}") (options "") (descr ""))\n'
        ")"
    )
    with open(outer_path, "w") as f:
        f.write(content)


# ---------------------------------------------------------------------------
# parse_kicad_mod — attr and has_3d_model
# ---------------------------------------------------------------------------


class TestParseKicadModAttr:
    def test_attr_smd(self):
        info = parse_kicad_mod(TEST_MOD)
        assert info["attr"] == "smd"

    def test_has_3d_model_false(self):
        info = parse_kicad_mod(TEST_MOD)
        assert info["has_3d_model"] is False

    def test_has_3d_model_true(self, tmp_path):
        mod = tmp_path / "W3D.kicad_mod"
        mod.write_text(
            '(footprint "W3D" (layer "F.Cu") (descr "with 3d") (attr smd)'
            '  (model "foo.step" (offset (xyz 0 0 0)))'
            ")"
        )
        info = parse_kicad_mod(str(mod))
        assert info["has_3d_model"] is True
        assert info["attr"] == "smd"

    def test_no_attr_defaults_to_empty(self, tmp_path):
        mod = tmp_path / "NoAttr.kicad_mod"
        mod.write_text('(footprint "NoAttr" (layer "F.Cu") (descr "no attr"))')
        info = parse_kicad_mod(str(mod))
        assert info["attr"] == ""

    def test_through_hole_attr(self, tmp_path):
        mod = tmp_path / "TH.kicad_mod"
        mod.write_text('(footprint "TH" (layer "F.Cu") (descr "through hole") (attr through_hole))')
        info = parse_kicad_mod(str(mod))
        assert info["attr"] == "through_hole"


# ---------------------------------------------------------------------------
# parse_kicad_mod — edge_cuts
# ---------------------------------------------------------------------------


class TestParseKicadModEdgeCuts:
    def test_empty_by_default(self):
        info = parse_kicad_mod(TEST_MOD)
        assert info["edge_cuts"] == []

    def test_parses_edge_cuts_lines(self, tmp_path):
        mod = tmp_path / "EC.kicad_mod"
        mod.write_text(
            '(footprint "EC" (layer "F.Cu")'
            "  (fp_line (start -1 0.5) (end 1.5 -0.5)"
            '    (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))'
            ")"
        )
        info = parse_kicad_mod(str(mod))
        assert info["edge_cuts"] == [
            {
                "type": "fp_line",
                "layer": "Edge.Cuts",
                "x1": -1.0,
                "y1": 0.5,
                "x2": 1.5,
                "y2": -0.5,
                "width": 0.1,
            }
        ]

    def test_ignores_non_edge_cuts_layers(self, tmp_path):
        mod = tmp_path / "Mixed.kicad_mod"
        mod.write_text(
            '(footprint "Mixed" (layer "F.Cu")'
            '  (fp_line (start 0 0) (end 1 1) (stroke (width 0.1)) (layer "F.CrtYd"))'
            '  (fp_line (start 0 0) (end 2 2) (stroke (width 0.1)) (layer "Edge.Cuts"))'
            ")"
        )
        info = parse_kicad_mod(str(mod))
        assert len(info["edge_cuts"]) == 1
        assert info["edge_cuts"][0]["x2"] == 2.0
        assert info["edge_cuts"][0]["x1"] == 0.0


# ---------------------------------------------------------------------------
# parse_fp_lib_table — Table-type indirection
# ---------------------------------------------------------------------------


class TestParseFpLibTableTableType:
    def test_direct_kicad_entries(self, tmp_path):
        lib_dir = _make_pretty(tmp_path, "Foo", ["R_0402"])
        table = tmp_path / "fp-lib-table"
        _make_fp_lib_table(str(table), [("Foo", str(lib_dir))])
        entries = parse_fp_lib_table(str(table))
        assert len(entries) == 1
        assert entries[0]["nickname"] == "Foo"
        assert entries[0]["type"] == "KiCad"

    def test_table_type_indirection(self, tmp_path):
        lib_dir = _make_pretty(tmp_path, "Inner", ["C_0402"])
        inner_table = tmp_path / "inner-fp-lib-table"
        _make_fp_lib_table(str(inner_table), [("Inner", str(lib_dir))])

        outer_table = tmp_path / "outer-fp-lib-table"
        _make_table_entry_fp_lib_table(str(outer_table), str(inner_table))

        entries = parse_fp_lib_table(str(outer_table))
        names = [e["nickname"] for e in entries]
        assert "Inner" in names
        # System entry itself should NOT appear (it was the Table pointer)
        assert "System" not in names

    def test_cycle_protection(self, tmp_path):
        # Outer table points to itself
        outer = tmp_path / "self-ref.fp-lib-table"
        _make_table_entry_fp_lib_table(str(outer), str(outer))
        # Should not infinite-loop; returns empty or partial result
        entries = parse_fp_lib_table(str(outer))
        assert isinstance(entries, list)

    def test_raw_uri_preserved(self, tmp_path):
        lib_dir = _make_pretty(tmp_path, "Bar", ["L_0603"])
        table = tmp_path / "fp-lib-table"
        _make_fp_lib_table(str(table), [("Bar", str(lib_dir))])
        entries = parse_fp_lib_table(str(table))
        assert entries[0]["raw_uri"] == str(lib_dir)


class TestBuildEffectiveLibraryList:
    def test_deduplication_project_wins(self, tmp_path):
        proj_dir = _make_pretty(tmp_path, "Proj", ["R_Proj"])
        sys_dir = _make_pretty(tmp_path, "Sys", ["C_Sys"])

        global_table = tmp_path / "global-fp-lib-table"
        global_table.write_text(
            "(fp_lib_table\n  (version 7)\n"
            f'  (lib (name "Shared") (type "KiCad") (uri "{sys_dir}") (options "") (descr "global"))\n'
            ")"
        )

        project_table = tmp_path / "project-fp-lib-table"
        project_table.write_text(
            "(fp_lib_table\n  (version 7)\n"
            f'  (lib (name "Shared") (type "KiCad") (uri "{proj_dir}") (options "") (descr "project"))\n'
            ")"
        )

        env = _build_env_map()
        visited: set = set()
        seen: set = set()
        result = []
        for tpath in [str(project_table), str(global_table)]:
            for lib in _parse_fp_lib_table_recursive(tpath, env, visited):
                if lib["nickname"] not in seen:
                    seen.add(lib["nickname"])
                    result.append(lib)

        assert len(result) == 1
        assert result[0]["description"] == "project"

    def test_returns_list(self):
        entries = build_effective_library_list()
        assert isinstance(entries, list)

    def test_project_dir_accepted_directly(self, tmp_path, monkeypatch):
        """A project *directory* (not a .kicad_pro file) must resolve the
        project-local fp-lib-table too — delete/remove library tools pass
        project_dir straight through."""
        lib_dir = _make_pretty(tmp_path, "Proj", ["R_Proj"])
        table = tmp_path / "fp-lib-table"
        table.write_text(
            "(fp_lib_table\n  (version 7)\n"
            f'  (lib (name "Proj") (type "KiCad") (uri "{lib_dir}") (options "") (descr "project"))\n'
            ")"
        )
        # No global tables: isolate config dirs so only the project table counts.
        monkeypatch.setattr(
            pcb_library_utils,
            "_default_kicad_config_dirs",
            lambda: [str(tmp_path / "no-such-config")],
        )
        entries = build_effective_library_list(str(tmp_path))
        nicknames = [e["nickname"] for e in entries]
        assert "Proj" in nicknames


# ---------------------------------------------------------------------------
# FootprintDatabase
# ---------------------------------------------------------------------------


def _make_db(tmp_path) -> FootprintDatabase:
    return FootprintDatabase(str(tmp_path / "fp.db"))


def _make_record(lib_name: str, fp_name: str, **kwargs) -> FootprintRecord:
    defaults = {
        "library_id": 0,
        "description": f"{fp_name} desc",
        "tags": "resistor smd",
        "attr": "smd",
        "pad_count": 2,
        "has_3d_model": False,
    }
    defaults.update(kwargs)
    return FootprintRecord(library_name=lib_name, footprint_name=fp_name, **defaults)


class TestFootprintDatabase:
    def test_save_and_retrieve(self, tmp_path):
        db = _make_db(tmp_path)
        recs = [_make_record("Res_SMD", "R_0402"), _make_record("Res_SMD", "R_0603")]
        n = db.save_library(
            "Res_SMD", "${FP}/Res.pretty", "/tmp/Res.pretty", "SMD Res", "abc123", recs
        )
        assert n == 2
        fps = db.get_library_footprints("Res_SMD")
        assert len(fps) == 2
        names = {r.footprint_name for r in fps}
        assert names == {"R_0402", "R_0603"}

    def test_get_footprint(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_library(
            "Res_SMD",
            "${FP}/Res.pretty",
            "/tmp/Res.pretty",
            "SMD Res",
            "abc",
            [_make_record("Res_SMD", "R_0402", description="0402 res", tags="resistor")],
        )
        fp = db.get_footprint("Res_SMD", "R_0402")
        assert fp is not None
        assert fp.description == "0402 res"
        assert fp.tags == "resistor"

    def test_get_footprint_not_found(self, tmp_path):
        db = _make_db(tmp_path)
        assert db.get_footprint("NoLib", "NoFP") is None

    def test_save_replaces_existing(self, tmp_path):
        db = _make_db(tmp_path)
        recs1 = [_make_record("Lib", "FP1")]
        db.save_library("Lib", "uri", "/path", "desc", "csum1", recs1)
        recs2 = [_make_record("Lib", "FP2")]
        db.save_library("Lib", "uri", "/path", "desc", "csum2", recs2)
        fps = db.get_library_footprints("Lib")
        assert len(fps) == 1
        assert fps[0].footprint_name == "FP2"

    def test_delete_library(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_library("L", "u", "/p", "d", "c", [_make_record("L", "F1")])
        states = db.get_library_states()
        lib_id = states[("", "L")][0]
        db.delete_library(lib_id)
        assert db.get_library_footprints("L") == []
        assert "L" not in db.get_library_states()

    def test_touch_library(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_library("L", "u", "/old_path", "d", "csum1", [_make_record("L", "F1")])
        lib_id = db.get_library_states()[("", "L")][0]
        db.touch_library(lib_id, "csum2", "/new_path")
        states = db.get_library_states()
        assert states[("", "L")][1] == "csum2"
        assert states[("", "L")][2] == "/new_path"

    def test_search_by_name(self, tmp_path):
        db = _make_db(tmp_path)
        recs = [
            _make_record("Res_SMD", "R_0402"),
            _make_record("Res_SMD", "R_0603"),
            _make_record("Cap_SMD", "C_0402"),
        ]
        db.save_library("Res_SMD", "u", "/p", "d", "c1", recs[:2])
        db.save_library("Cap_SMD", "u2", "/p2", "d2", "c2", [recs[2]])
        results = db.search_by_name("0402")
        names = {r.footprint_name for r in results}
        assert "R_0402" in names
        assert "C_0402" in names
        assert "R_0603" not in names

    def test_get_library_states(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_library("LibA", "rawA", "/dirA", "d", "csumA", [_make_record("LibA", "F")])
        states = db.get_library_states()
        assert ("", "LibA") in states
        lib_id, checksum, dir_path = states[("", "LibA")]
        assert isinstance(lib_id, int)
        assert checksum == "csumA"
        assert dir_path == "/dirA"

    def test_get_all_libraries(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_library("Zzz", "u", "/p", "d", "c", [])
        db.save_library("Aaa", "u2", "/p2", "d2", "c2", [])
        libs = db.get_all_libraries()
        assert len(libs) == 2
        assert libs[0].library_name == "Aaa"

    def test_stats(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_library(
            "L", "u", "/p", "d", "c", [_make_record("L", "F1"), _make_record("L", "F2")]
        )
        stats = db.get_stats()
        assert stats.library_count == 1
        assert stats.footprint_count == 2
        assert stats.last_sync > 0

    def test_has_3d_model_round_trip(self, tmp_path):
        db = _make_db(tmp_path)
        rec = _make_record("Lib", "FP3D", has_3d_model=True)
        db.save_library("Lib", "u", "/p", "d", "c", [rec])
        fp = db.get_footprint("Lib", "FP3D")
        assert fp.has_3d_model is True


# Schema v2: project column (B scheme)
# ---------------------------------------------------------------------------


class TestSchemaV2ProjectColumn:
    def test_v1_db_auto_migrates_on_open(self, tmp_path):
        """A v1 database (no project column) gains it via ALTER, data kept."""
        import sqlite3

        db_path = tmp_path / "v1.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE fp_libraries ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "library_name VARCHAR NOT NULL UNIQUE, "
            "raw_uri VARCHAR NOT NULL DEFAULT '', "
            "dir_path VARCHAR NOT NULL DEFAULT '', "
            "description VARCHAR NOT NULL DEFAULT '', "
            "checksum VARCHAR NOT NULL DEFAULT '', "
            "footprint_count INTEGER NOT NULL DEFAULT 0, "
            "last_indexed FLOAT NOT NULL DEFAULT 0.0)"
        )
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
        conn.execute(
            "INSERT INTO fp_libraries (library_name, raw_uri, dir_path) "
            "VALUES ('OldLib', 'u', '/p')"
        )
        conn.commit()
        conn.close()

        # Opening through the ORM must add the column, keep the row, and
        # default existing rows to the global scope (project='').
        db = FootprintDatabase(str(db_path))
        libs = db.get_all_libraries()
        assert [lib.library_name for lib in libs] == ["OldLib"]
        assert libs[0].project == ""
        assert libs[0].origin == "table"

        # v2 rows can be stored and project-scoped queries work.
        db.save_library(
            "ProjLib",
            "u2",
            "/p2",
            "d2",
            "c2",
            [_make_record("ProjLib", "F1")],
            project="/proj",
        )
        assert db.get_all_libraries(project="/proj")[0].library_name == "OldLib"
        assert db.library_name_exists("ProjLib") is True

    def test_project_scope_filters_queries(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_library("Global", "u", "/g", "d", "c", [_make_record("Global", "GF1")])
        db.save_library("ProjA", "u", "/a", "d", "c", [_make_record("ProjA", "AF1")], project="/a")
        db.save_library("ProjB", "u", "/b", "d", "c", [_make_record("ProjB", "BF1")], project="/b")

        # No scope → everything.
        assert {l.library_name for l in db.get_all_libraries(None)} == {
            "Global",
            "ProjA",
            "ProjB",
        }
        # Project scope → global + that project only.
        assert {l.library_name for l in db.get_all_libraries("/a")} == {"Global", "ProjA"}
        assert {l.library_name for l in db.get_all_libraries("/b")} == {"Global", "ProjB"}
        # Empty scope → global only.
        assert [l.library_name for l in db.get_all_libraries("")] == ["Global"]

        # Footnote queries follow the same scope.
        assert {f.footprint_name for f in db.get_library_footprints("ProjA", "/a")} == {"AF1"}
        assert db.get_library_footprints("ProjB", "/a") == []
        assert db.get_footprint("ProjB", "BF1", "/a") is None
        assert db.get_footprint("Global", "GF1", "/a") is not None

    def test_project_scope_stats(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_library("Global", "u", "/g", "d", "c", [_make_record("Global", "GF1")])
        db.save_library("ProjA", "u", "/a", "d", "c", [_make_record("ProjA", "AF1")], project="/a")
        stats_a = db.get_stats("/a")
        assert stats_a.library_count == 2  # Global + ProjA
        assert stats_a.footprint_count == 2
        stats_g = db.get_stats("")
        assert stats_g.library_count == 1  # global only
        assert stats_g.footprint_count == 1

    def test_project_scope_search_by_name(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_library(
            "ProjA", "u", "/a", "d", "c", [_make_record("ProjA", "Common_FP")], project="/a"
        )
        db.save_library(
            "ProjB", "u", "/b", "d", "c", [_make_record("ProjB", "Common_FP")], project="/b"
        )
        names_a = {r.footprint_name for r in db.search_by_name("Common", project="/a")}
        assert names_a == {"Common_FP"}
        names_b = {r.footprint_name for r in db.search_by_name("Common", project="/b")}
        assert names_b == {"Common_FP"}

    def test_library_name_exists_ignores_project(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_library("ProjLib", "u", "/p", "d", "c", [], project="/some/project")
        assert db.library_name_exists("ProjLib") is True
        assert db.library_name_exists("NeverSeen") is False

    def test_get_all_footprint_names_scoped(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_library("Global", "u", "/g", "d", "c", [_make_record("Global", "GF1")])
        db.save_library("ProjA", "u", "/a", "d", "c", [_make_record("ProjA", "AF1")], project="/a")
        assert db.get_all_footprint_names("/a") == {"GF1", "AF1"}
        assert db.get_all_footprint_names("/b") == {"GF1"}
        assert db.get_all_footprint_names("") == {"GF1"}


# ---------------------------------------------------------------------------
# FootprintIndexManager._compute_dir_checksum
# ---------------------------------------------------------------------------


class TestComputeDirChecksum:
    def test_empty_dir(self, tmp_path):
        d = tmp_path / "Empty.pretty"
        d.mkdir()
        csum = _compute_dir_checksum(str(d))
        assert isinstance(csum, str) and len(csum) == 64

    def test_same_content_same_checksum(self, tmp_path):
        d = tmp_path / "Lib.pretty"
        d.mkdir()
        (d / "R.kicad_mod").write_text("content")
        c1 = _compute_dir_checksum(str(d))
        c2 = _compute_dir_checksum(str(d))
        assert c1 == c2

    def test_different_checksum_after_add(self, tmp_path):
        d = tmp_path / "Lib.pretty"
        d.mkdir()
        (d / "R.kicad_mod").write_text("content")
        c1 = _compute_dir_checksum(str(d))
        (d / "C.kicad_mod").write_text("content2")
        c2 = _compute_dir_checksum(str(d))
        assert c1 != c2

    def test_different_checksum_after_modify(self, tmp_path):
        import time as _time

        d = tmp_path / "Lib.pretty"
        d.mkdir()
        f = d / "R.kicad_mod"
        f.write_text("original")
        c1 = _compute_dir_checksum(str(d))
        _time.sleep(0.01)
        f.write_text("modified")
        c2 = _compute_dir_checksum(str(d))
        assert c1 != c2

    def test_ignores_non_kicad_mod_files(self, tmp_path):
        d = tmp_path / "Lib.pretty"
        d.mkdir()
        (d / "R.kicad_mod").write_text("mod")
        c1 = _compute_dir_checksum(str(d))
        (d / "README.txt").write_text("ignore me")
        c2 = _compute_dir_checksum(str(d))
        assert c1 == c2


# ---------------------------------------------------------------------------
# FootprintIndexManager.sync
# ---------------------------------------------------------------------------


class TestFootprintIndexManagerSync:
    def _mgr(self, tmp_path, project_path=None) -> FootprintIndexManager:
        db_path = tmp_path / "test_fp.db"
        return FootprintIndexManager(db_path=str(db_path), project_path=project_path)

    def _make_lib_table_for(self, tmp_path, *pretty_dirs) -> str:
        table = tmp_path / "fp-lib-table"
        entries = [(os.path.basename(d).replace(".pretty", ""), d) for d in pretty_dirs]
        _make_fp_lib_table(str(table), entries)
        return str(table)

    def test_sync_adds_new_libraries(self, tmp_path, monkeypatch):
        lib_dir = _make_pretty(tmp_path, "Res", ["R_0402", "R_0603"])
        self._make_lib_table_for(tmp_path, lib_dir)

        mgr = self._mgr(tmp_path)
        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            lambda project_path=None: [
                {"nickname": "Res", "uri": lib_dir, "raw_uri": lib_dir, "description": ""},
            ],
        )
        stats = mgr.sync()
        assert stats.added == 1
        assert stats.total_footprints == 2
        assert mgr.get_stats().footprint_count == 2

    def test_sync_skips_unchanged(self, tmp_path, monkeypatch):
        lib_dir = _make_pretty(tmp_path, "Res", ["R_0402"])
        entry = {"nickname": "Res", "uri": lib_dir, "raw_uri": lib_dir, "description": ""}

        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            lambda project_path=None: [entry],
        )
        mgr = self._mgr(tmp_path)
        s1 = mgr.sync()
        assert s1.added == 1
        s2 = mgr.sync()
        assert s2.skipped == 1
        assert s2.updated == 0
        assert s2.added == 0

    def test_sync_updates_on_file_change(self, tmp_path, monkeypatch):
        import time as _time

        lib_dir = _make_pretty(tmp_path, "Res", ["R_0402"])
        entry = {"nickname": "Res", "uri": lib_dir, "raw_uri": lib_dir, "description": ""}

        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            lambda project_path=None: [entry],
        )
        mgr = self._mgr(tmp_path)
        mgr.sync()

        _time.sleep(0.01)
        (os.path.join(lib_dir, "R_0402.kicad_mod")).__class__  # noop
        # Add a new file to change the checksum
        with open(os.path.join(lib_dir, "R_0805.kicad_mod"), "w") as f:
            f.write('(footprint "R_0805" (layer "F.Cu") (descr "new fp"))')

        s2 = mgr.sync()
        assert s2.updated == 1

    def test_sync_removes_deleted_library(self, tmp_path, monkeypatch):
        lib_dir = _make_pretty(tmp_path, "Res", ["R_0402"])
        entry = {"nickname": "Res", "uri": lib_dir, "raw_uri": lib_dir, "description": ""}

        call_count = 0

        def _effective(project_path=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return [entry]
            return []  # library removed from table

        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            _effective,
        )
        mgr = self._mgr(tmp_path)
        mgr.sync()
        s2 = mgr.sync()
        assert s2.removed == 1
        assert mgr.get_stats().library_count == 0

    def test_sync_force_reparses(self, tmp_path, monkeypatch):
        lib_dir = _make_pretty(tmp_path, "Res", ["R_0402"])
        entry = {"nickname": "Res", "uri": lib_dir, "raw_uri": lib_dir, "description": ""}

        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            lambda project_path=None: [entry],
        )
        mgr = self._mgr(tmp_path)
        mgr.sync()
        s2 = mgr.sync(force=True)
        assert s2.updated == 1  # force=True causes reparse even if unchanged

    def test_sync_handles_missing_dir(self, tmp_path, monkeypatch):
        entry = {
            "nickname": "Ghost",
            "uri": "/nonexistent/.pretty",
            "raw_uri": "u",
            "description": "",
        }
        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            lambda project_path=None: [entry],
        )
        mgr = self._mgr(tmp_path)
        stats = mgr.sync()
        assert stats.failed == 1
        assert stats.added == 0

    def test_search_footprints_returns_results(self, tmp_path, monkeypatch):
        lib_dir = _make_pretty(tmp_path, "Res_SMD", ["R_0402_1005Metric"])
        entry = {"nickname": "Res_SMD", "uri": lib_dir, "raw_uri": lib_dir, "description": ""}
        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            lambda project_path=None: [entry],
        )
        mgr = self._mgr(tmp_path)
        mgr.sync()
        results = mgr.search_footprints("0402")
        assert any("0402" in r.footprint_name for r in results)

    def test_touch_updates_dir_path_on_path_change(self, tmp_path, monkeypatch):
        lib_dir = _make_pretty(tmp_path, "Res", ["R_0402"])
        entry_old = {
            "nickname": "Res",
            "uri": lib_dir,
            "raw_uri": "${FP}/Res.pretty",
            "description": "",
        }

        call_count = 0

        def _effective(project_path=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return [entry_old]
            # Simulate AppImage re-mount: same content, different path
            new_dir = str(tmp_path / "new_mount" / "Res.pretty")
            os.makedirs(new_dir, exist_ok=True)
            import shutil

            for f in os.listdir(lib_dir):
                shutil.copy2(os.path.join(lib_dir, f), os.path.join(new_dir, f))
            return [
                {
                    "nickname": "Res",
                    "uri": new_dir,
                    "raw_uri": "${FP}/Res.pretty",
                    "description": "",
                }
            ]

        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            _effective,
        )
        mgr = self._mgr(tmp_path)
        mgr.sync()

    def test_index_library_single_library(self, tmp_path):
        """index_library indexes exactly one dir — no table traversal."""
        lib_dir = _make_pretty(tmp_path, "Res", ["R_0402", "R_0603"])
        mgr = self._mgr(tmp_path)
        n = mgr.index_library("Res", lib_dir)
        assert n == 2
        assert mgr.get_stats().footprint_count == 2
        assert [r.footprint_name for r in mgr.get_library_footprints("Res")] == [
            "R_0402",
            "R_0603",
        ]

    def test_sync_tags_project_table_entries(self, tmp_path, monkeypatch):
        """Entries whose table_path is the project fp-lib-table are stored
        with the project id; others are stored as global (project="")."""
        proj_dir = tmp_path / "proj"
        proj_dir.mkdir()
        proj_table = str(proj_dir / "fp-lib-table")
        proj_lib = _make_pretty(proj_dir, "ProjLib", ["P_FP"])
        _make_fp_lib_table(proj_table, [("ProjLib", proj_lib)])
        global_table = str(tmp_path / "global-fp-lib-table")
        global_lib = _make_pretty(tmp_path, "GlobalLib", ["G_FP"])
        _make_fp_lib_table(global_table, [("GlobalLib", global_lib), ("GlobalLib", global_lib)])

        def _effective(project_path=None):
            return [
                {
                    "nickname": "ProjLib",
                    "uri": proj_lib,
                    "raw_uri": proj_lib,
                    "description": "",
                    "table_path": proj_table,
                },
                # A genuinely different table (global) — even inside the same
                # synced list it stays global.
                {
                    "nickname": "GlobalLib",
                    "uri": global_lib,
                    "raw_uri": global_lib,
                    "description": "",
                    "table_path": global_table,
                },
            ]

        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            _effective,
        )
        mgr = self._mgr(tmp_path, project_path=str(proj_dir / "proj.kicad_pro"))
        stats = mgr.sync()
        assert stats.added == 2

        libs = mgr.get_all_libraries()
        by_name = {lib.library_name: lib.project for lib in libs}
        assert by_name["ProjLib"] == os.path.realpath(str(proj_dir))
        assert by_name["GlobalLib"] == ""

    def test_sync_does_not_delete_other_project_rows(self, tmp_path, monkeypatch):
        """Syncing project B must never remove project A's indexed rows."""
        # Real on-disk libraries so sync treats them as healthy.
        proj_a_lib = _make_pretty(tmp_path, "ProjALib", ["A_FP"])
        global_lib = _make_pretty(tmp_path, "GlobalLib", ["G_FP"])

        # Pre-seed the DB directly to simulate a previously-synced project A
        # plus a global library.
        mgr = self._mgr(tmp_path, project_path=None)
        mgr._db.save_library(
            "ProjALib",
            "u",
            proj_a_lib,
            "d",
            "c",
            [_make_record("ProjALib", "A_FP")],
            project="/projA",
        )
        mgr._db.save_library(
            "GlobalLib", "u", global_lib, "d", "c", [_make_record("GlobalLib", "G_FP")]
        )

        # Sync project B: effective list contains only B + global.
        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            lambda project_path=None: [
                {
                    "nickname": "GlobalLib",
                    "uri": global_lib,
                    "raw_uri": global_lib,
                    "description": "",
                }
            ],
        )
        mgr_b = self._mgr(tmp_path, project_path="/projB/proj.kicad_pro")
        stats = mgr_b.sync()
        # Global kept (still in table); ProjALib untouched by B's sync.
        assert stats.removed == 0
        names = {lib.library_name for lib in mgr_b._db.get_all_libraries(None)}
        assert "ProjALib" in names
        assert "GlobalLib" in names


class TestSyncScopeCapture:
    """BLOCKER 1: sync must work from a captured scope, not live re-reads.

    sync runs in a background thread while other tool calls re-scope the
    shared singleton manager.  Once the loop starts, a scope flip must not
    change which rows the remaining iterations read or write.
    """

    def _mgr(self, tmp_path) -> FootprintIndexManager:
        return FootprintIndexManager(db_path=str(tmp_path / "cap.db"))

    def test_sync_keeps_captured_scope_when_singleton_rescoped(self, tmp_path, monkeypatch):
        """A concurrent re-scope mid-sync must not change what sync writes.

        sync captures the project scope into locals at entry; a tool call
        re-scoping the shared singleton during the loop (here: from the
        progress callback, which runs mid-iteration) must not make the loop
        store rows under the new id.
        """
        lib_dir = _make_pretty(tmp_path, "ProjLib", ["P_FP"])
        _make_fp_lib_table(str(tmp_path / "fp-lib-table"), [("ProjLib", lib_dir)])

        mgr = self._mgr(tmp_path)
        mgr._project_path = "/projA/proj.kicad_pro"
        mgr._project_id = "/projA"

        def _effective(project_path=None):
            return [
                {
                    "nickname": "ProjLib",
                    "uri": lib_dir,
                    "raw_uri": "${KIPRJMOD}/ProjLib.pretty",
                    "description": "",
                    # Belongs to the captured project's own table: a sync
                    # scoped to /projA must store it under project /projA.
                    "table_path": "/projA/fp-lib-table",
                }
            ]

        def _flip_scope(current, total, library_name):
            # Simulate a concurrent tool call re-scoping the shared singleton
            # mid-sync: the loop has captured /projA and must keep it.
            mgr._project_id = "/projB"

        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list", _effective
        )

        stats = mgr.sync(progress_callback=_flip_scope)
        # The library was stored under the captured /projA — the flip during
        # the loop changed nothing.
        assert stats.added == 1
        rows = mgr._db.get_all_libraries(None)
        assert [r.library_name for r in rows] == ["ProjLib"]
        assert rows[0].project == "/projA"

    def test_factory_rescope_is_locked(self, tmp_path, monkeypatch):
        """The factory re-scope path runs under the singleton lock.

        A re-scoping call on another thread must block until the lock is
        released, so a background sync never observes a torn scope.
        """
        import threading

        import kcaa.utils.footprint_index_manager as fim

        mgr = fim.get_footprint_index_manager(project_path="/p1/proj.kicad_pro")

        results: list[FootprintIndexManager] = []
        errors: list[BaseException] = []

        def _rescope():
            try:
                results.append(fim.get_footprint_index_manager(project_path="/p2/other.kicad_pro"))
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        with fim._singleton_lock:
            t = threading.Thread(target=_rescope)
            t.start()
            t.join(timeout=0.5)
            # Still blocked: the caller holds the lock.
            assert t.is_alive()
            assert results == []
        # Lock released: the re-scope completes and takes effect.
        t.join(timeout=2.0)
        assert errors == []
        assert results == [mgr]
        assert mgr._project_id == "/p2"


# ---------------------------------------------------------------------------
# Tests for async sync_footprint_index + get_footprint_sync_status tools
# ---------------------------------------------------------------------------

import kcaa.tools.pcb_library_tools as _tool_module


class TestFpSyncTools:
    """Tests for the background sync tool pair."""

    def setup_method(self):
        """Reset module-level sync state before each test."""
        with _tool_module._fp_sync_lock:
            _tool_module._fp_sync_state.running = False
            _tool_module._fp_sync_state.current = 0
            _tool_module._fp_sync_state.total = 0
            _tool_module._fp_sync_state.current_library = ""
            _tool_module._fp_sync_state.last_result = None
            _tool_module._fp_sync_state.error = None
            _tool_module._fp_sync_state.last_project_path = None

    def test_background_sync_completes(self, tmp_path, monkeypatch):
        """_run_fp_sync_in_background updates state to done with last_result."""
        lib_dir = _make_pretty(tmp_path, "Res", ["R_0402"])

        def _effective(project_path=None):
            return [
                {
                    "nickname": "Res",
                    "uri": lib_dir,
                    "raw_uri": "${FP}/Res.pretty",
                    "description": "",
                }
            ]

        from kcaa.utils.footprint_index_manager import FootprintIndexManager

        db_path = str(tmp_path / "fp.db")
        mgr = FootprintIndexManager(db_path=db_path)

        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            _effective,
        )
        monkeypatch.setattr(
            "kcaa.tools.pcb_library_tools.get_footprint_index_manager",
            lambda project_path=None: mgr,
        )

        with _tool_module._fp_sync_lock:
            _tool_module._fp_sync_state.running = True

        _tool_module._run_fp_sync_in_background(False, None)

        with _tool_module._fp_sync_lock:
            assert _tool_module._fp_sync_state.running is False
            assert _tool_module._fp_sync_state.last_result is not None
            assert _tool_module._fp_sync_state.last_result["success"] is True
            assert _tool_module._fp_sync_state.error is None

    def test_state_reflects_progress(self, tmp_path, monkeypatch):
        """_run_fp_sync_in_background updates _fp_sync_state correctly."""
        lib_dir = _make_pretty(tmp_path, "Cap", ["C_0402"])

        def _effective(project_path=None):
            return [
                {
                    "nickname": "Cap",
                    "uri": lib_dir,
                    "raw_uri": "${FP}/Cap.pretty",
                    "description": "",
                }
            ]

        from kcaa.utils.footprint_index_manager import FootprintIndexManager

        db_path = str(tmp_path / "fp2.db")
        mgr = FootprintIndexManager(db_path=db_path)

        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            _effective,
        )
        monkeypatch.setattr(
            "kcaa.tools.pcb_library_tools.get_footprint_index_manager",
            lambda project_path=None: mgr,
        )

        with _tool_module._fp_sync_lock:
            _tool_module._fp_sync_state.running = True

        _tool_module._run_fp_sync_in_background(False, None)

        # After thread function completes: running=False, last_result populated
        with _tool_module._fp_sync_lock:
            assert _tool_module._fp_sync_state.running is False
            assert _tool_module._fp_sync_state.last_result is not None
            assert _tool_module._fp_sync_state.last_result["success"] is True
            assert _tool_module._fp_sync_state.error is None

    def test_already_running_guard(self):
        """sync_footprint_index returns already_running when sync is in progress."""
        import asyncio

        async def _call():
            with _tool_module._fp_sync_lock:
                _tool_module._fp_sync_state.running = True
                _tool_module._fp_sync_state.current = 5
                _tool_module._fp_sync_state.total = 20
                _tool_module._fp_sync_state.current_library = "SomeLib"

            from fastmcp import FastMCP

            mcp = FastMCP("test")
            _tool_module.register_pcb_library_tools(mcp)
            tool = await mcp.get_tool("sync_footprint_index")
            assert tool is not None
            result = await tool.fn(project_path="/tmp/proj.kicad_pro")
            return result

        result = asyncio.run(_call())
        assert result["status"] == "already_running"
        assert result["current"] == 5
        assert result["total"] == 20
        assert result["message"].startswith("A sync is already in progress for ")
        assert result["scope"] == "global footprint libraries plus the project libraries of /tmp"

    def test_started_message_reports_scope(self):
        """The background-start response says which scope will be indexed."""
        import asyncio
        from unittest.mock import MagicMock, patch

        async def _call():
            from fastmcp import FastMCP

            mcp = FastMCP("test")
            _tool_module.register_pcb_library_tools(mcp)
            tool = await mcp.get_tool("sync_footprint_index")
            assert tool is not None
            with patch.object(_tool_module.threading, "Thread") as thread_cls:
                thread_cls.return_value = MagicMock()
                result = await tool.fn(project_path="/tmp/proj/proj.kicad_pro")
            return result

        with _tool_module._fp_sync_lock:
            _tool_module._fp_sync_state.running = False

        result = asyncio.run(_call())
        assert result["status"] == "started"
        assert result["scope"] == (
            "global footprint libraries plus the project libraries of /tmp/proj"
        )
        assert result["message"].startswith("Footprint index sync started in the background for ")

    def test_sync_status_reports_last_scope(self):
        """get_footprint_sync_status says which scope the last sync covered."""
        import asyncio

        async def _call():
            with _tool_module._fp_sync_lock:
                _tool_module._fp_sync_state.running = False
                _tool_module._fp_sync_state.last_project_path = "/p/proj"
                _tool_module._fp_sync_state.last_result = {"success": True}

            from fastmcp import FastMCP

            mcp = FastMCP("test")
            _tool_module.register_pcb_library_tools(mcp)
            tool = await mcp.get_tool("get_footprint_sync_status")
            assert tool is not None
            return await tool.fn()

        result = asyncio.run(_call())
        assert result["scope"] == (
            "global footprint libraries plus the project libraries of /p/proj"
        )
        assert "hint" not in result

    def test_status_percent_complete(self):
        """get_footprint_sync_status computes percent_complete correctly."""
        import asyncio

        async def _call():
            with _tool_module._fp_sync_lock:
                _tool_module._fp_sync_state.running = True
                _tool_module._fp_sync_state.current = 50
                _tool_module._fp_sync_state.total = 100
                _tool_module._fp_sync_state.current_library = "Lib50"

            from fastmcp import FastMCP

            mcp = FastMCP("test")
            _tool_module.register_pcb_library_tools(mcp)
            tool = await mcp.get_tool("get_footprint_sync_status")
            assert tool is not None
            return await tool.fn()

        result = asyncio.run(_call())
        assert result["percent_complete"] == 50
        assert result["running"] is True
        assert result["current_library"] == "Lib50"


class TestFootprintScopeMessaging:
    """Missing/empty footprint responses name the fp-lib-table scope, and an
    omitted ``project_path`` is never defaulted (issue #255)."""

    @staticmethod
    def _register():
        from fastmcp import FastMCP

        mcp = FastMCP("footprint-scope")
        _tool_module.register_pcb_library_tools(mcp)
        return mcp

    @staticmethod
    async def _call(mcp, name, **kwargs):
        tool = await mcp.get_tool(name)
        assert tool is not None
        return await tool.fn(**kwargs)

    def _project_index(self, tmp_path, monkeypatch):
        """Build a hermetic project-scoped footprint index in a temp DB."""
        import kcaa.utils.footprint_index_manager as fim

        project_dir = tmp_path / "proj"
        project_dir.mkdir()
        lib_dir = _make_pretty(project_dir, "ProjFp", ["ProjFp_0402"])
        project_file = str(project_dir / "proj.kicad_pro")
        entry = {
            "nickname": "ProjFp",
            "uri": lib_dir,
            "raw_uri": "${KIPRJMOD}/ProjFp.pretty",
            "description": "",
            "table_path": os.path.realpath(str(project_dir / "fp-lib-table")),
        }

        monkeypatch.setattr(fim, "_DEFAULT_DB_PATH", tmp_path / "fp.db")
        monkeypatch.setattr(fim, "_singleton", None)
        monkeypatch.setattr(fim, "build_effective_library_list", lambda project_path=None: [entry])
        mgr = fim.get_footprint_index_manager(project_path=project_file)
        stats = mgr.sync()
        assert stats.added == 1
        assert mgr._db.get_all_libraries(project=os.path.realpath(str(project_dir)))[
            0
        ].project == os.path.realpath(str(project_dir))

        # The tools' live resolution must not read the host's fp-lib-tables:
        # return the seeded project entry only for this project's scope.
        proj_real = os.path.realpath(str(project_dir))

        def _live_effective(project_path=None):
            if project_path and fim.normalize_project_id(project_path) == proj_real:
                return [entry]
            return []

        monkeypatch.setattr(_tool_module, "build_effective_library_list", _live_effective)
        monkeypatch.setattr(_tool_module, "find_fp_lib_tables", lambda project_path=None: [])
        return project_dir, project_file

    def test_search_never_defaults_project_scope(self, tmp_path, monkeypatch):
        project_dir, project_file = self._project_index(tmp_path, monkeypatch)
        project_scope = f"global footprint libraries plus the project libraries of {project_dir}"
        mcp = self._register()

        import asyncio

        global_result = asyncio.run(
            self._call(mcp, "search_library_footprints", query="ProjFp_0402")
        )
        assert global_result["total_matches"] == 0
        assert global_result["scope"] == "global footprint libraries only"
        assert "project_path" in global_result["hint"]

        project_result = asyncio.run(
            self._call(
                mcp,
                "search_library_footprints",
                query="ProjFp_0402",
                project_path=project_file,
            )
        )
        assert project_result["total_matches"] == 1
        assert project_result["scope"] == project_scope
        assert "hint" not in project_result

        # A project *directory* is equally valid and resolves to the same id.
        dir_result = asyncio.run(
            self._call(
                mcp,
                "search_library_footprints",
                query="ProjFp_0402",
                project_path=str(project_dir),
            )
        )
        assert dir_result["total_matches"] == 1
        assert dir_result["scope"] == project_scope

    def test_get_library_footprint_reports_scope(self, tmp_path, monkeypatch):
        project_dir, project_file = self._project_index(tmp_path, monkeypatch)
        mcp = self._register()

        import asyncio

        global_result = asyncio.run(
            self._call(
                mcp,
                "get_library_footprint",
                library_name="ProjFp",
                footprint_name="ProjFp_0402",
            )
        )
        assert "global footprint libraries only" in global_result["error"]
        assert global_result["scope"] == "global footprint libraries only"
        assert "project_path" in global_result["hint"]

        project_result = asyncio.run(
            self._call(
                mcp,
                "get_library_footprint",
                library_name="ProjFp",
                footprint_name="ProjFp_0402",
                project_path=project_file,
            )
        )
        assert project_result["name"] == "ProjFp_0402"
        assert project_result["scope"] == (
            f"global footprint libraries plus the project libraries of {project_dir}"
        )

        missing_lib = asyncio.run(
            self._call(
                mcp,
                "get_library_footprint",
                library_name="NOPE",
                footprint_name="X",
                project_path=project_file,
            )
        )
        assert "global footprint libraries plus the project libraries" in missing_lib["error"]
        assert "project_path" not in missing_lib

    def test_list_library_footprints_reports_scope(self, tmp_path, monkeypatch):
        project_dir, project_file = self._project_index(tmp_path, monkeypatch)
        mcp = self._register()

        import asyncio

        global_result = asyncio.run(
            self._call(mcp, "list_library_footprints", library_name="ProjFp")
        )
        assert "global footprint libraries only" in global_result["error"]
        assert "project_path" in global_result["hint"]

        project_result = asyncio.run(
            self._call(
                mcp,
                "list_library_footprints",
                library_name="ProjFp",
                project_path=project_file,
            )
        )
        assert project_result["total"] == 1
        assert project_result["scope"] == (
            f"global footprint libraries plus the project libraries of {project_dir}"
        )

        missing = asyncio.run(
            self._call(
                mcp,
                "list_library_footprints",
                library_name="NOPE",
                project_path=project_file,
            )
        )
        assert f"project libraries of {project_dir}" in missing["error"]
        assert "project_path" not in missing.get("hint", "")

    def test_list_footprint_libraries_reports_scope(self, tmp_path, monkeypatch):
        project_dir, project_file = self._project_index(tmp_path, monkeypatch)
        mcp = self._register()

        import asyncio

        global_result = asyncio.run(self._call(mcp, "list_footprint_libraries"))
        assert global_result["count"] == 0
        assert global_result["scope"] == "global footprint libraries only"
        assert "project_path" in global_result["hint"]

        project_result = asyncio.run(
            self._call(mcp, "list_footprint_libraries", project_path=project_file)
        )
        assert project_result["count"] == 1
        assert project_result["scope"] == (
            f"global footprint libraries plus the project libraries of {project_dir}"
        )


class TestGetFootprintIndexManager:
    """The factory derives the project id from ``project_path``."""

    def _factory_module(self):
        return __import__(
            "kcaa.utils.footprint_index_manager", fromlist=["get_footprint_index_manager"]
        )

    def test_project_path_derives_project_id(self, tmp_path, monkeypatch):
        """project_path → id = realpath(parent dir); None → global scope."""
        mod = self._factory_module()
        monkeypatch.setattr(mod, "_singleton", None)
        mgr = mod.get_footprint_index_manager(project_path="/tmp/SomeProject/proj.kicad_pro")
        assert mgr._project_id == "/tmp/SomeProject"
        assert mgr._project_path == "/tmp/SomeProject/proj.kicad_pro"
        global_mgr = mod.get_footprint_index_manager()
        assert global_mgr._project_id == ""
        assert global_mgr._project_path is None

    def test_directory_and_file_derive_same_id(self, tmp_path, monkeypatch):
        """A project directory is its own id; a file inside it resolves to it."""
        mod = self._factory_module()
        monkeypatch.setattr(mod, "_singleton", None)
        project_dir = tmp_path / "proj"
        project_dir.mkdir()

        expected = os.path.realpath(str(project_dir))
        assert mod.normalize_project_id(str(project_dir)) == expected
        assert mod.normalize_project_id(str(project_dir / "proj.kicad_pro")) == expected
        assert mod.normalize_project_id(str(project_dir / "proj.kicad_pcb")) == expected

    def test_sync_with_directory_stamps_project_rows(self, tmp_path, monkeypatch):
        """Passing the project directory must not downgrade its rows to global."""
        import kcaa.utils.footprint_index_manager as fim

        project_dir = tmp_path / "proj"
        project_dir.mkdir()
        lib_dir = _make_pretty(project_dir, "ProjFp", ["ProjFp_0402"])
        entry = {
            "nickname": "ProjFp",
            "uri": lib_dir,
            "raw_uri": "${KIPRJMOD}/ProjFp.pretty",
            "description": "",
            "table_path": os.path.realpath(str(project_dir / "fp-lib-table")),
        }
        monkeypatch.setattr(fim, "build_effective_library_list", lambda project_path=None: [entry])

        mgr = FootprintIndexManager(db_path=str(tmp_path / "fp.db"), project_path=str(project_dir))
        stats = mgr.sync()

        assert stats.added == 1
        project_id = os.path.realpath(str(project_dir))
        assert [lib.project for lib in mgr._db.get_all_libraries(project=project_id)] == [
            project_id
        ]
        # A global-scoped lookup must not see the project's library.
        assert mgr._db.get_all_libraries(project="") == []

    def test_factory_rescope_derives_id(self, tmp_path, monkeypatch):
        """Re-scoping the singleton also re-derives the project id."""
        mod = self._factory_module()
        monkeypatch.setattr(mod, "_singleton", None)
        mgr = mod.get_footprint_index_manager(project_path="/p1/proj.kicad_pro")
        assert mgr._project_id == "/p1"
        mod.get_footprint_index_manager(project_path="/p2/other.kicad_pro")
        assert mgr._project_id == "/p2"
        assert mgr._project_path == "/p2/other.kicad_pro"


class TestCollectExistingNames:
    """find's _collect_existing_footprints trusts the index only after a sync
    of the *same* project completed; anything else (never ran, running,
    failed, different project) falls back to the live fp-lib-table scan."""

    def setup_method(self):
        with _tool_module._fp_sync_lock:
            _tool_module._fp_sync_state.running = False
            _tool_module._fp_sync_state.last_result = None
            _tool_module._fp_sync_state.error = None
            _tool_module._fp_sync_state.last_project_path = None

    def _call(
        self,
        monkeypatch,
        pcb_path="/tmp/A/proj.kicad_pcb",
        indexed=None,
        live=None,
    ):
        """Run _collect_existing_footprints with a fake manager + fake live scan."""
        indexed = indexed or {("LibA", "indexed_a"), ("LibA", "indexed_b")}
        live = live or {("LibX", "live_a")}

        class _FakeMgr:
            def get_all_library_footprints(self, project=None):
                return set(indexed)

            def get_stats(self, project=None):
                return type("S", (), {"footprint_count": len(indexed)})()

        monkeypatch.setattr(
            "kcaa.tools.pcb_library_tools.get_footprint_index_manager",
            lambda project_path=None: _FakeMgr(),
        )
        monkeypatch.setattr(
            "kcaa.tools.pcb_library_tools._live_scan_existing_footprints",
            lambda pcb_path=None: set(live),
        )
        return _tool_module._collect_existing_footprints(pcb_path)

    def test_never_synced_falls_back_to_live_scan(self, monkeypatch):
        """No sync record yet (fresh process) -> live scan, not the partial DB."""
        assert self._call(monkeypatch) == {("LibX", "live_a")}

    def test_running_sync_falls_back_to_live_scan(self, monkeypatch):
        with _tool_module._fp_sync_lock:
            _tool_module._fp_sync_state.running = True
        assert self._call(monkeypatch) == {("LibX", "live_a")}

    def test_failed_sync_falls_back_to_live_scan(self, monkeypatch):
        with _tool_module._fp_sync_lock:
            _tool_module._fp_sync_state.last_result = None
            _tool_module._fp_sync_state.error = "boom"
            _tool_module._fp_sync_state.last_project_path = "/tmp/A"
        assert self._call(monkeypatch) == {("LibX", "live_a")}

    def test_sync_for_different_project_falls_back(self, monkeypatch):
        """Index synced for project B cannot answer find for project A."""
        with _tool_module._fp_sync_lock:
            _tool_module._fp_sync_state.last_result = {"success": True}
            _tool_module._fp_sync_state.last_project_path = "/tmp/B"
        assert self._call(monkeypatch) == {("LibX", "live_a")}

    def test_completed_sync_for_same_project_uses_index(self, monkeypatch):
        with _tool_module._fp_sync_lock:
            _tool_module._fp_sync_state.last_result = {"success": True}
            _tool_module._fp_sync_state.last_project_path = "/tmp/A"
        assert self._call(monkeypatch) == {("LibA", "indexed_a"), ("LibA", "indexed_b")}

    def test_global_sync_serves_global_find(self, monkeypatch):
        """sync without project (""), find without project ("") -> index OK."""
        with _tool_module._fp_sync_lock:
            _tool_module._fp_sync_state.last_result = {"success": True}
            _tool_module._fp_sync_state.last_project_path = ""
        assert self._call(monkeypatch, pcb_path=None) == {
            ("LibA", "indexed_a"),
            ("LibA", "indexed_b"),
        }


class TestFootprintIndexManagerRemoveLibrary:
    """remove_library must find rows across project scopes (nicknames are
    globally unique) — regression for delete_footprint_library leaving
    project-scoped rows behind when the manager is global-scoped."""

    def test_removes_project_scoped_row_from_global_manager(self, tmp_path):
        db_path = tmp_path / "fp.db"
        # create a library row under a project scope
        proj_mgr = FootprintIndexManager(db_path=str(db_path), project_path="/tmp/someproj")
        proj_mgr._db.save_library(
            "ProjLib",
            "${KIPRJMOD}/ProjLib.pretty",
            "/tmp/someproj/ProjLib.pretty",
            "desc",
            "csum",
            [_make_record("ProjLib", "FP1")],
        )
        assert proj_mgr._db.get_library_states(project=None)[("", "ProjLib")]

        # a *global-scoped* manager must still be able to drop it
        global_mgr = FootprintIndexManager(db_path=str(db_path))
        assert global_mgr.remove_library("ProjLib") is True
        assert "ProjLib" not in global_mgr._db.get_library_states(project=None)

    def test_remove_missing_returns_false(self, tmp_path):
        mgr = FootprintIndexManager(db_path=str(tmp_path / "fp.db"))
        assert mgr.remove_library("NoSuchLib") is False


class TestBareSymbolAtoms:
    def test_parse_pad_bare_layer_token_is_plain_str(self):
        """Reproduces #295: a bare (layers F.Cu) token must not leak a Symbol."""
        import sexpdata

        node = [
            sexpdata.Symbol("pad"),
            "1",
            sexpdata.Symbol("smd"),
            sexpdata.Symbol("rect"),
            [sexpdata.Symbol("layers"), sexpdata.Symbol("F.Cu")],
        ]
        result = _parse_pad(node, str)
        assert result["layer"] == "F.Cu"
        assert type(result["layer"]) is str


def _configure_temp_kicad(monkeypatch, tmp_path):
    """Isolate KICAD* env and provide a fake AppDir (CLI + data root)."""
    for key in list(os.environ):
        if key.startswith("KICAD"):
            monkeypatch.delenv(key, raising=False)
    app = tmp_path / "AppDir"
    cli = app / "bin" / "kicad-cli"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\necho 10.0.6\n")
    cli.chmod(0o755)
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("KICAD_VERSION", "10")
    monkeypatch.setenv("PATH", str(app / "bin"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    return app, xdg


class TestFootprintResolutionConsistency:
    """Issue #519: listing, indexing and sync resolution share one live
    effective fp-lib-table resolution source."""

    def test_list_and_resolver_use_live_uri_not_stale_index(self, tmp_path, monkeypatch):
        import asyncio

        from fastmcp import FastMCP

        import kcaa.utils.footprint_index_manager as fim

        app, xdg = _configure_temp_kicad(monkeypatch, tmp_path)
        fp_root = app / "share" / "kicad" / "footprints"
        new_dir = fp_root / "Shared.pretty"
        new_dir.mkdir(parents=True)
        (new_dir / "NewOnly.kicad_mod").write_text('(footprint "NewOnly")')
        old_dir = tmp_path / "stale" / "Shared.pretty"
        old_dir.mkdir(parents=True)
        (old_dir / "OldOnly.kicad_mod").write_text('(footprint "OldOnly")')

        cfg_dir = xdg / "kicad" / "10.0"
        cfg_dir.mkdir(parents=True)
        _make_fp_lib_table(
            str(cfg_dir / "fp-lib-table"),
            [("Shared", "${KICAD10_FOOTPRINT_DIR}/Shared.pretty")],
        )
        proj = tmp_path / "proj"
        proj.mkdir()
        board = proj / "board.kicad_pcb"
        board.write_text("(kicad_pcb)\n")

        db_path = tmp_path / "fp.db"
        monkeypatch.setattr(fim, "_DEFAULT_DB_PATH", db_path)
        monkeypatch.setattr(fim, "_singleton", None)
        seed = FootprintIndexManager(db_path=str(db_path))
        seed._db.save_library(
            "Shared",
            "${KICAD10_FOOTPRINT_DIR}/Shared.pretty",
            str(old_dir),
            "",
            "stale-checksum",
            [_make_record("Shared", "OldOnly")],
        )

        mcp = FastMCP("test")
        _tool_module.register_pcb_library_tools(mcp)

        async def _list():
            tool = await mcp.get_tool("list_footprint_libraries")
            return await tool.fn(project_path=str(proj))

        listed = asyncio.run(_list())
        assert listed["source"] == "live_scan"
        entry = next(lib for lib in listed["libraries"] if lib["nickname"] == "Shared")
        assert entry["uri"] == str(new_dir)
        assert entry["exists"] is True
        assert entry["footprint_count"] == 1
        assert entry["indexed"] is False

        _header, mod_path, _scanned = _tool_module._find_footprint_mod_path(
            "Shared:NewOnly", None, str(board)
        )
        assert mod_path == str(new_dir / "NewOnly.kicad_mod")
        try:
            _tool_module._find_footprint_mod_path("Shared:OldOnly", None, str(board))
            raise AssertionError("stale index footprint must not resolve")
        except ValueError as exc:
            assert str(new_dir) in str(exc)

        (new_dir / "NewOnly.kicad_mod").unlink()
        new_dir.rmdir()
        listed_missing = asyncio.run(_list())
        missing = next(lib for lib in listed_missing["libraries"] if lib["nickname"] == "Shared")
        assert missing["uri"] == str(new_dir)
        assert missing["exists"] is False
        assert missing["footprint_count"] == 0
        try:
            _tool_module._find_footprint_mod_path("Shared:NewOnly", None, str(board))
            raise AssertionError("missing live directory must not resolve")
        except ValueError as exc:
            assert str(new_dir) in str(exc)

    def test_project_local_overrides_global_and_other_projects_isolated(
        self, tmp_path, monkeypatch
    ):
        import asyncio

        from fastmcp import FastMCP

        import kcaa.utils.footprint_index_manager as fim

        _app, xdg = _configure_temp_kicad(monkeypatch, tmp_path)
        global_dir = tmp_path / "global" / "Shared.pretty"
        global_dir.mkdir(parents=True)
        (global_dir / "GlobalOnly.kicad_mod").write_text('(footprint "GlobalOnly")')
        cfg_dir = xdg / "kicad" / "10.0"
        cfg_dir.mkdir(parents=True)
        _make_fp_lib_table(
            str(cfg_dir / "fp-lib-table"),
            [("Shared", str(global_dir))],
        )

        proj = tmp_path / "proj"
        proj.mkdir()
        proj_lib = proj / "Shared.pretty"
        proj_lib.mkdir()
        (proj_lib / "LocalOnly.kicad_mod").write_text('(footprint "LocalOnly")')
        _make_fp_lib_table(
            str(proj / "fp-lib-table"),
            [("Shared", "${KIPRJMOD}/Shared.pretty")],
        )
        other = tmp_path / "other"
        other.mkdir()
        other_lib = other / "Other.pretty"
        other_lib.mkdir()
        (other_lib / "OtherFoot.kicad_mod").write_text('(footprint "OtherFoot")')
        _make_fp_lib_table(
            str(other / "fp-lib-table"),
            [("Other", "${KIPRJMOD}/Other.pretty")],
        )
        board = proj / "board.kicad_pcb"
        board.write_text("(kicad_pcb)\n")

        live = build_effective_library_list(str(proj))
        by_nick = {lib["nickname"]: lib for lib in live}
        assert by_nick["Shared"]["uri"] == str(proj_lib)
        assert "Other" not in by_nick

        _header, mod_path, _scanned = _tool_module._find_footprint_mod_path(
            "Shared:LocalOnly", None, str(board)
        )
        assert mod_path == str(proj_lib / "LocalOnly.kicad_mod")
        for footprint in ("Shared:GlobalOnly", "Other:OtherFoot"):
            try:
                _tool_module._find_footprint_mod_path(footprint, None, str(board))
                raise AssertionError(f"{footprint} must not resolve")
            except ValueError:
                pass

        monkeypatch.setattr(fim, "_DEFAULT_DB_PATH", tmp_path / "fp.db")
        monkeypatch.setattr(fim, "_singleton", None)
        mcp = FastMCP("test")
        _tool_module.register_pcb_library_tools(mcp)

        async def _list():
            tool = await mcp.get_tool("list_footprint_libraries")
            return await tool.fn(project_path=str(proj))

        listed = asyncio.run(_list())
        listed_nicks = {lib["nickname"]: lib for lib in listed["libraries"]}
        assert listed_nicks["Shared"]["uri"] == str(proj_lib)
        assert "Other" not in listed_nicks

    def test_find_fp_lib_tables_falls_back_to_template_table(self, tmp_path, monkeypatch):
        from kcaa.utils.pcb_library_utils import find_fp_lib_tables

        app, _xdg = _configure_temp_kicad(monkeypatch, tmp_path)
        template = app / "share" / "kicad" / "template"
        template.mkdir(parents=True)
        table = template / "fp-lib-table"
        table.write_text("(fp_lib_table\n\t(version 7)\n)\n")

        assert find_fp_lib_tables() == [str(table)]


class TestLookupIndexFallbackPolicy:
    """Lookup tools only fall back to index-only export rows; a nickname
    removed from fp-lib-table must not be resurrected from a stale index."""

    @staticmethod
    def _register():
        import asyncio

        from fastmcp import FastMCP

        import kcaa.tools.pcb_library_tools as mod

        mcp = FastMCP("lookup-index-policy")
        mod.register_pcb_library_tools(mcp)

        async def _call(name, **kwargs):
            tool = await mcp.get_tool(name)
            return await tool.fn(**kwargs)

        return lambda name, **kwargs: asyncio.run(_call(name, **kwargs))

    def test_removed_table_nickname_not_served_by_lookup_tools(self, tmp_path, monkeypatch):
        import kcaa.utils.footprint_index_manager as fim

        app, xdg = _configure_temp_kicad(monkeypatch, tmp_path)
        fp_root = app / "share" / "kicad" / "footprints"
        lib_dir = fp_root / "Removed.pretty"
        lib_dir.mkdir(parents=True)
        (lib_dir / "RemovedFp.kicad_mod").write_text('(footprint "RemovedFp")')
        cfg_dir = xdg / "kicad" / "10.0"
        cfg_dir.mkdir(parents=True)
        table = cfg_dir / "fp-lib-table"
        _make_fp_lib_table(str(table), [("Removed", "${KICAD10_FOOTPRINT_DIR}/Removed.pretty")])
        monkeypatch.setattr(fim, "_DEFAULT_DB_PATH", tmp_path / "fp.db")
        monkeypatch.setattr(fim, "_singleton", None)
        mgr = fim.get_footprint_index_manager()
        stats = mgr.sync()
        assert stats.added == 1
        assert mgr.get_all_libraries()[0].origin == "table"

        _make_fp_lib_table(str(table), [])
        table_before = table.read_text(encoding="utf-8")
        db_count = mgr.get_stats().footprint_count
        call = self._register()

        listed = call("list_library_footprints", library_name="Removed")
        assert "error" in listed
        assert "not found" in listed["error"]
        got = call(
            "get_library_footprint",
            library_name="Removed",
            footprint_name="RemovedFp",
        )
        assert "error" in got
        assert "not found" in got["error"]
        assert table.read_text(encoding="utf-8") == table_before
        assert mgr.get_stats().footprint_count == db_count

    def test_export_only_index_entry_remains_lookup_able_and_read_only(self, tmp_path, monkeypatch):
        import kcaa.utils.footprint_index_manager as fim

        _app, xdg = _configure_temp_kicad(monkeypatch, tmp_path)
        cfg_dir = xdg / "kicad" / "10.0"
        cfg_dir.mkdir(parents=True)
        table = cfg_dir / "fp-lib-table"
        _make_fp_lib_table(str(table), [])
        lib_dir = tmp_path / "ExportOnly.pretty"
        lib_dir.mkdir()
        (lib_dir / "ExportFp.kicad_mod").write_text('(footprint "ExportFp")')
        monkeypatch.setattr(fim, "_DEFAULT_DB_PATH", tmp_path / "fp.db")
        monkeypatch.setattr(fim, "_singleton", None)
        mgr = fim.get_footprint_index_manager()
        assert mgr.index_library("ExportOnly", str(lib_dir)) == 1
        assert mgr.get_all_libraries()[0].origin == "export"

        table_before = table.read_text(encoding="utf-8")
        stats_before = mgr.get_stats()
        call = self._register()

        listed = call("list_library_footprints", library_name="ExportOnly")
        assert listed["source"] == "index"
        assert listed["library_resolution"] == "export_index"
        assert [fp["name"] for fp in listed["footprints"]] == ["ExportFp"]
        got = call(
            "get_library_footprint",
            library_name="ExportOnly",
            footprint_name="ExportFp",
        )
        assert got["name"] == "ExportFp"
        assert got["library_resolution"] == "export_index"
        assert table.read_text(encoding="utf-8") == table_before
        stats_after = mgr.get_stats()
        assert stats_after.library_count == stats_before.library_count
        assert stats_after.footprint_count == stats_before.footprint_count


# ---------------------------------------------------------------------------
# Canonical footprint cache paths, alias cleanup and project-owned removal
# ---------------------------------------------------------------------------


class TestFootprintCanonicalSync:
    def _mgr(self, tmp_path, project_path=None):
        return FootprintIndexManager(
            db_path=str(tmp_path / "canonical_fp.db"), project_path=project_path
        )

    def test_sync_canonicalizes_symlink_alias_and_lookups_work(self, tmp_path, monkeypatch):
        real_dir = _make_pretty(tmp_path, "RealLib", ["FP1"])
        alias_dir = tmp_path / "AliasLib.pretty"
        os.symlink(real_dir, alias_dir)
        entries = [
            {
                "nickname": "RealLib",
                "uri": str(alias_dir),
                "raw_uri": "${KICAD10_FOOTPRINT_DIR}/RealLib.pretty",
                "description": "",
            }
        ]
        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            lambda project_path=None: entries,
        )
        mgr = self._mgr(tmp_path)
        stats = mgr.sync()
        assert stats.added == 1
        libs = mgr.get_all_libraries()
        assert len(libs) == 1
        assert libs[0].dir_path == os.path.realpath(real_dir)
        assert libs[0].raw_uri == "${KICAD10_FOOTPRINT_DIR}/RealLib.pretty"
        assert mgr.get_footprint("RealLib", "FP1") is not None
        assert [r.footprint_name for r in mgr.get_library_footprints("RealLib")] == ["FP1"]
        assert any(r.footprint_name == "FP1" for r in mgr.search_footprints("FP1"))

    def test_failed_sync_cleans_alias_rows_idempotently(self, tmp_path, monkeypatch):
        from sqlalchemy import text

        real_dir = _make_pretty(tmp_path, "RealLib", ["FP1"])
        alias_dir = tmp_path / "AliasLib.pretty"
        os.symlink(real_dir, alias_dir)
        entries = [
            {
                "nickname": "AliasA",
                "uri": str(real_dir),
                "raw_uri": "${FP}/RealLib.pretty",
                "description": "",
            }
        ]
        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list",
            lambda project_path=None: entries,
        )
        mgr = self._mgr(tmp_path)
        with mgr._db._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO fp_libraries "
                    "(id, library_name, project, raw_uri, dir_path, description, "
                    " checksum, footprint_count, last_indexed, origin) VALUES "
                    "(1, 'AliasA', '', 'u', :alias, 'd', 'old', 1, 1.0, 'table'), "
                    "(2, 'AliasB', '', 'u', :real, 'd', 'old', 1, 2.0, 'table')"
                ),
                {"alias": str(alias_dir), "real": str(real_dir)},
            )
            conn.execute(
                text(
                    "INSERT INTO footprints "
                    "(library_name, footprint_name, library_id, description, tags, attr, "
                    " pad_count, has_3d_model) "
                    "VALUES ('AliasA', 'FP1', 1, '', '', '', 0, 0), "
                    "       ('AliasB', 'FP1', 2, '', '', '', 0, 0)"
                )
            )

        orig_parse = mgr._parse_library

        def _boom(*_args, **_kwargs):
            raise RuntimeError("parse failure")

        monkeypatch.setattr(mgr, "_parse_library", _boom)
        stats = mgr.sync()
        assert stats.failed == 1
        rows = mgr._db.get_all_libraries(None)
        assert len(rows) == 1
        assert rows[0].library_name == "AliasA"
        assert rows[0].dir_path == os.path.realpath(real_dir)

        # Second failed run is idempotent (still one canonical row).
        mgr.sync()
        assert len(mgr._db.get_all_libraries(None)) == 1

        monkeypatch.setattr(mgr, "_parse_library", orig_parse)
        stats2 = mgr.sync()
        assert stats2.failed == 0
        assert len(mgr._db.get_all_libraries(None)) == 1
        assert mgr.get_footprint("AliasA", "FP1") is not None
        assert any(r.footprint_name == "FP1" for r in mgr.search_footprints("FP1"))

    def test_sibling_project_local_parts_sync_independently(self, tmp_path, monkeypatch):
        proj_a = tmp_path / "projA"
        proj_b = tmp_path / "projB"
        proj_a.mkdir()
        proj_b.mkdir()
        lib_a = _make_pretty(proj_a, "parts", ["A_FP"])
        lib_b = _make_pretty(proj_b, "parts", ["B_FP"])
        table_a = os.path.realpath(str(proj_a / "fp-lib-table"))
        table_b = os.path.realpath(str(proj_b / "fp-lib-table"))

        def _effective(project_path=None):
            if project_path and str(proj_a) in str(project_path):
                return [
                    {
                        "nickname": "parts",
                        "uri": lib_a,
                        "raw_uri": "${KIPRJMOD}/parts.pretty",
                        "description": "",
                        "table_path": table_a,
                    }
                ]
            return [
                {
                    "nickname": "parts",
                    "uri": lib_b,
                    "raw_uri": "${KIPRJMOD}/parts.pretty",
                    "description": "",
                    "table_path": table_b,
                }
            ]

        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list", _effective
        )
        db_path = tmp_path / "shared_fp.db"
        mgr_a = FootprintIndexManager(db_path=str(db_path), project_path=str(proj_a))
        mgr_b = FootprintIndexManager(db_path=str(db_path), project_path=str(proj_b))
        assert mgr_a.sync().added == 1
        assert mgr_b.sync().added == 1

        rows = mgr_b._db.get_all_libraries(None)
        by_project = {row.project: row for row in rows if row.library_name == "parts"}
        assert set(by_project) == {os.path.realpath(str(proj_a)), os.path.realpath(str(proj_b))}
        assert [r.footprint_name for r in mgr_a.get_library_footprints("parts")] == ["A_FP"]
        assert [r.footprint_name for r in mgr_b.get_library_footprints("parts")] == ["B_FP"]
        assert mgr_a.get_footprint("parts", "A_FP") is not None
        assert mgr_a.get_footprint("parts", "B_FP") is None

    def test_missing_project_shadow_does_not_evict_live_global_row(self, tmp_path, monkeypatch):
        """A broken/missing project shadow entry must not delete the live
        global row it shadows; restoring the directory lets the project row
        be indexed and shadow it normally."""
        proj_dir = tmp_path / "proj"
        proj_dir.mkdir()
        proj_real = os.path.realpath(str(proj_dir))
        project_table = os.path.realpath(str(proj_dir / "fp-lib-table"))
        global_dir = _make_pretty(tmp_path, "GlobalLib", ["G_FP"])
        missing_dir = proj_dir / "Missing.pretty"

        entries: list[dict] = [
            {
                "nickname": "Shared",
                "uri": global_dir,
                "raw_uri": "${FP}/GlobalLib.pretty",
                "description": "",
                "table_path": "",
            }
        ]

        def _effective(project_path=None):
            return list(entries)

        monkeypatch.setattr(
            "kcaa.utils.footprint_index_manager.build_effective_library_list", _effective
        )
        db_path = tmp_path / "shared_fp.db"
        global_mgr = FootprintIndexManager(db_path=str(db_path))
        assert global_mgr.sync().added == 1

        # Project table now shadows the nickname with a missing directory; the
        # effective list contains only that project entry.
        entries[:] = [
            {
                "nickname": "Shared",
                "uri": str(missing_dir),
                "raw_uri": "${KIPRJMOD}/Missing.pretty",
                "description": "",
                "table_path": project_table,
            }
        ]
        proj_mgr = FootprintIndexManager(db_path=str(db_path), project_path=str(proj_dir))
        stats = proj_mgr.sync()
        assert stats.failed == 1
        assert stats.removed == 0

        rows = [r for r in proj_mgr._db.get_all_libraries(None) if r.library_name == "Shared"]
        assert [(r.project, r.dir_path) for r in rows] == [("", os.path.realpath(global_dir))]
        # With no indexed project shadow yet, the live global row is still
        # the effective DB resolution in project scope.
        assert proj_mgr.get_footprint("Shared", "G_FP") is not None

        # Restoring the project shadow directory lets it be indexed; the
        # project row then shadows the global row for project lookups.
        missing_dir.mkdir()
        (missing_dir / "P_FP.kicad_mod").write_text(
            '(footprint "P_FP" (layer "F.Cu") (descr "project shadow"))', encoding="utf-8"
        )
        entries[:] = [
            {
                "nickname": "Shared",
                "uri": str(missing_dir),
                "raw_uri": "${KIPRJMOD}/Missing.pretty",
                "description": "",
                "table_path": project_table,
            }
        ]
        stats2 = proj_mgr.sync()
        assert stats2.failed == 0
        assert stats2.added == 1
        rows2 = [r for r in proj_mgr._db.get_all_libraries(None) if r.library_name == "Shared"]
        assert {r.project for r in rows2} == {"", proj_real}
        assert proj_mgr.get_footprint("Shared", "P_FP") is not None
        assert proj_mgr.get_footprint("Shared", "G_FP") is None
        assert proj_mgr._db.get_footprint("Shared", "G_FP", project="") is not None


class TestFootprintRemoveLibraryOwnership:
    def test_remove_library_scopes_to_exact_project(self, tmp_path):
        mgr = FootprintIndexManager(db_path=str(tmp_path / "fp.db"))
        for scope, dir_path, fp in [
            ("", "/g/parts.pretty", "G_FP"),
            ("/pA", "/a/parts.pretty", "A_FP"),
            ("/pB", "/b/parts.pretty", "B_FP"),
        ]:
            mgr._db.save_library(
                "parts",
                "u",
                dir_path,
                "d",
                "c",
                [_make_record("parts", fp)],
                project=scope,
            )

        assert mgr.remove_library("parts", project="/pA") is True
        assert mgr._db.get_library_by_name_exact("parts", "/pA") is None
        assert mgr._db.get_library_by_name_exact("parts", "/pB") is not None
        assert mgr._db.get_library_by_name_exact("parts", "") is not None

        assert mgr.remove_library("parts", project="/nope") is False
        assert mgr.remove_library("parts", project="") is True
        assert mgr._db.get_library_by_name_exact("parts", "") is None
        assert mgr._db.get_library_by_name_exact("parts", "/pB") is not None

        assert mgr.remove_library("parts") is True  # legacy any-scope
        assert mgr._db.get_library_by_name_exact("parts", "/pB") is None
