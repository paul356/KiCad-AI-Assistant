"""Tests for the ``create_project`` skeleton tool (kcaa.tools.project_tools).

The tool under test writes a real project trio into a tmp directory; the
tests read it back with the repo's own parsers (``load_pcb``,
``SchematicParser``, ``load_project_json``, ``validate_project``,
``get_effective_design_rules``) and then consume it with the downstream
editing tools (``set_board_outline_rect``, ``add_footprints_to_pcb``,
``add_symbol_to_schematic``), which is the acceptance criterion for the
end-to-end gap this tool closes.

Path validation is exercised through the real
``kcaa.utils.path_validator.PathValidator``; each test installs a fresh
default validator whose trust root is the test's ``tmp_path``.
"""

import asyncio
import inspect
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch
import uuid

import pytest
import sexpdata

from kcaa.utils.pcb_design_rules import _KICAD_DEFAULT_DESIGN_RULES
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

FIXTURE_DIR = Path(__file__).parent / "fixtures"
SYM_FIXTURE = FIXTURE_DIR / "test_symbols.kicad_sym"

SYMBOL_LIBRARY = "Device"
SYMBOL_NAME = "R_Small"

# Minimal KiCad 10 footprint: 2 SMD pads, so ``add_footprints_to_pcb`` has
# every pad covered by its required per-pad ``nets`` mapping.
FOOTPRINT_MOD = """(footprint "R_0402_1005Metric"
\t(layer "F.Cu")
\t(attr smd)
\t(fp_text reference "R" (at 0 -1.5) (layer "F.SilkS") hide)
\t(fp_text value "R_0402_1005Metric" (at 0 1.5) (layer "F.Fab"))
\t(fp_line (start -1.05 -0.6) (end 1.05 -0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start 1.05 -0.6) (end 1.05 0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start 1.05 0.6) (end -1.05 0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start -1.05 0.6) (end -1.05 -0.6) (layer "F.CrtYd") (width 0.05))
\t(pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
)
"""

FP_TABLE = """(fp_lib_table
\t(lib (name "TestLib") (type "KiCad") (uri "${KIPRJMOD}/TestLib.pretty") (options "") (descr ""))
)
"""

EXPECTED_LAYERS = [
    (0, "F.Cu", "signal", None),
    (2, "B.Cu", "signal", None),
    (5, "F.SilkS", "user", "F.Silkscreen"),
    (7, "B.SilkS", "user", "B.Silkscreen"),
    (25, "Edge.Cuts", "user", None),
    (27, "Margin", "user", None),
    (31, "F.CrtYd", "user", "F.Courtyard"),
    (29, "B.CrtYd", "user", "B.Courtyard"),
    (35, "F.Fab", "user", None),
    (33, "B.Fab", "user", None),
]


class _MockMCP:
    """Minimal FastMCP stand-in that captures @mcp.tool()-decorated functions."""

    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _registered(registrar) -> dict:
    mock = _MockMCP()
    registrar(mock)
    return mock.tools


def _project_tools() -> dict:
    from kcaa.tools.project_tools import register_project_tools

    return _registered(register_project_tools)


@pytest.fixture(scope="module")
def tools():
    return _project_tools()


@pytest.fixture
def trusted_tmp(tmp_path, monkeypatch):
    """Install a default validator that trusts *tmp_path* only."""
    import kcaa.utils.path_validator as path_validator_mod

    monkeypatch.delenv("KCAA_PROJECT_STATE_FILE", raising=False)
    validator = path_validator_mod.PathValidator(trusted_roots={str(tmp_path)})
    monkeypatch.setattr(path_validator_mod, "_default_validator", validator)
    return tmp_path


def _create(tools, project_dir, name="demo", **kwargs):
    return tools["create_project"](project_dir=str(project_dir), name=name, **kwargs)


def _child(node, tag):
    for item in node[1:]:
        if isinstance(item, list) and item and _sym(item[0]) == tag:
            return item
    return None


def _board_nodes(data, tag):
    return [item for item in data if isinstance(item, list) and item and _sym(item[0]) == tag]


def _schematic_root(path):
    return sexpdata.loads(Path(path).read_text(encoding="utf-8"))


def _mock_index_manager() -> MagicMock:
    """Index manager records pointing at the real symbol fixture file."""
    mgr = MagicMock()
    lib_record = MagicMock()
    lib_record.file_path = str(SYM_FIXTURE)
    lib_record.mtime = 0.0
    lib_record.file_size = 0
    sym_record = MagicMock()
    sym_record.file_index = 0
    mgr.get_library_by_name.return_value = lib_record
    mgr.get_symbol.return_value = sym_record
    return mgr


class TestSkeletonContent:
    def test_creates_project_trio(self, tools, trusted_tmp):
        proj = trusted_tmp / "demo"
        res = _create(tools, proj, name="board")

        assert res["success"] is True, res
        project = proj / "board.kicad_pro"
        schematic = proj / "board.kicad_sch"
        board = proj / "board.kicad_pcb"
        assert res["project_path"] == str(project)
        assert res["files"] == {
            "project": str(project),
            "schematic": str(schematic),
            "board": str(board),
        }
        assert res["created"] == [str(project), str(schematic), str(board)]
        assert res["skipped"] == []
        assert "backups" not in res
        for path in (project, schematic, board):
            assert path.is_file()

    def test_validate_project_accepts_skeleton(self, tools, trusted_tmp):
        from kcaa.tools.analysis_tools import register_analysis_tools

        proj = trusted_tmp / "demo"
        res = _create(tools, proj)
        assert res["success"] is True

        analysis = _registered(register_analysis_tools)
        validation = analysis["validate_project"](project_path=res["project_path"])
        assert validation["valid"] is True, validation
        assert validation["issues"] is None

    def test_board_is_empty_two_layer_kicad10_board(self, tools, trusted_tmp):
        proj = trusted_tmp / "demo"
        res = _create(tools, proj)
        data = load_pcb(res["files"]["board"])

        assert _sym(data[0]) == "kicad_pcb"
        assert _child(data, "version")[1] == 20260206
        assert _child(data, "generator")[1] == "pcbnew"
        assert _child(data, "generator_version")[1] == "10.0"
        assert _child(data, "paper")[1] == "A4"

        general = _child(data, "general")
        assert _child(general, "thickness")[1] == pytest.approx(1.6)
        assert _child(general, "legacy_teardrops")[1] == sexpdata.Symbol("no")

        layers_node = _child(data, "layers")
        layers = []
        for entry in layers_node[1:]:
            alias = entry[3] if len(entry) > 3 else None
            layers.append((int(entry[0]), entry[1], _sym(entry[2]), alias))
        assert layers == EXPECTED_LAYERS

        setup = _child(data, "setup")
        assert _child(setup, "pad_to_mask_clearance")[1] == 0
        assert _child(_child(setup, "tenting"), "front")[1] == sexpdata.Symbol("yes")
        assert _child(setup, "pcbplotparams") is not None

        kinds = {_sym(item[0]) for item in data if isinstance(item, list) and item}
        assert not kinds & {"footprint", "segment", "arc", "via", "zone"}

    def test_schematic_is_empty_kicad10_root_sheet(self, tools, trusted_tmp):
        from kcaa.utils.netlist_parser import SchematicParser

        proj = trusted_tmp / "demo"
        res = _create(tools, proj)
        path = res["files"]["schematic"]
        root = _schematic_root(path)

        assert _sym(root[0]) == "kicad_sch"
        assert _child(root, "version")[1] == 20260306
        assert _child(root, "generator")[1] == "eeschema"
        assert _child(root, "generator_version")[1] == "10.0"
        assert _child(root, "paper")[1] == "A4"
        assert _child(root, "lib_symbols") == [sexpdata.Symbol("lib_symbols")]
        sheet = _child(root, "sheet_instances")
        path_node = _child(sheet, "path")
        assert path_node[1] == "/"
        assert _child(path_node, "page")[1] == "1"

        parser = SchematicParser(path)
        geometry = parser.parse_geometry()
        assert geometry["components"] == {}
        assert geometry["wires"] == []

    def test_project_uuid_is_fresh_per_project(self, tools, trusted_tmp):
        first = _create(tools, trusted_tmp / "one", name="p")
        second = _create(tools, trusted_tmp / "two", name="p")
        first_uuid = _child(_schematic_root(first["files"]["schematic"]), "uuid")[1]
        second_uuid = _child(_schematic_root(second["files"]["schematic"]), "uuid")[1]

        assert first_uuid != second_uuid
        assert uuid.UUID(first_uuid).version == 4
        assert uuid.UUID(second_uuid).version == 4

    def test_project_json_has_meta_rules_and_default_netclass(self, tools, trusted_tmp):
        from kcaa.utils.file_utils import load_project_json

        proj = trusted_tmp / "demo"
        res = _create(tools, proj, name="board")
        project = load_project_json(res["project_path"])

        assert project["meta"] == {"filename": "board.kicad_pro", "version": 1}
        assert project["board"]["design_settings"]["rules"] == _KICAD_DEFAULT_DESIGN_RULES
        assert project["net_settings"]["netclass_patterns"] == []
        assert project["net_settings"]["classes"] == [
            {
                "name": "Default",
                "clearance": 0.2,
                "track_width": 0.25,
                "via_diameter": 0.6,
                "via_drill": 0.3,
            }
        ]

        # The file is plain, reloadable JSON.
        reloaded = json.loads(Path(res["project_path"]).read_text(encoding="utf-8"))
        assert reloaded == project

    def test_project_records_root_sheet_in_top_level_sheets(self, tools, trusted_tmp):
        proj = trusted_tmp / "demo"
        res = _create(tools, proj, name="board")
        assert res["success"] is True, res

        root = _schematic_root(res["files"]["schematic"])
        root_uuid = _child(root, "uuid")[1]
        project = json.loads(Path(res["project_path"]).read_text(encoding="utf-8"))
        assert project["schematic"]["top_level_sheets"] == [
            {"filename": "board.kicad_sch", "uuid": root_uuid}
        ]
        assert uuid.UUID(root_uuid).version == 4

    def test_effective_design_rules_read_default_netclass(self, tools, trusted_tmp):
        from kcaa.tools.drc_tools import register_drc_tools

        proj = trusted_tmp / "demo"
        res = _create(tools, proj)

        drc = _registered(register_drc_tools)
        effective = drc["get_effective_design_rules"](project_path=res["project_path"])

        assert effective["success"] is True, effective
        assert effective["design_rules"]["min_via_size"] == 0.5
        assert effective["design_rules"]["min_track_width"] == 0.2
        default = [nc for nc in effective["net_classes"] if nc["name"] == "Default"]
        assert len(default) == 1
        assert default[0]["clearance"] == 0.2
        assert default[0]["track_width"] == 0.25
        assert default[0]["via_diameter"] == 0.6


class TestDownstreamConsumption:
    def test_board_and_schematic_are_directly_editable(self, tools, trusted_tmp):
        from kcaa.tools.pcb_edit_tools import register_pcb_edit_tools
        from kcaa.tools.pcb_library_tools import register_pcb_library_tools
        from kcaa.tools.symbol_edit_tools import register_symbol_edit_tools
        from kcaa.utils.netlist_parser import SchematicParser

        proj = trusted_tmp / "demo"
        res = _create(tools, proj)
        assert res["success"] is True
        board = res["files"]["board"]
        schematic = res["files"]["schematic"]

        # Outline: the empty skeleton board accepts Edge.Cuts editing.
        pcb = _registered(register_pcb_edit_tools)
        outline = asyncio.run(
            pcb["set_board_outline_rect"](
                pcb_path=board,
                x=10.0,
                y=10.0,
                width=60.0,
                height=40.0,
                line_width=0.05,
                corner_radius=0.0,
                ctx=None,
            )
        )
        assert "error" not in outline, outline
        assert outline["items_added"] == 1

        # Footprints: a project fp-lib-table plus one library footprint.
        lib_dir = proj / "TestLib.pretty"
        lib_dir.mkdir()
        (lib_dir / "R_0402_1005Metric.kicad_mod").write_text(FOOTPRINT_MOD)
        (proj / "fp-lib-table").write_text(FP_TABLE)

        library = _registered(register_pcb_library_tools)
        placed = asyncio.run(
            library["add_footprints_to_pcb"](
                pcb_path=board,
                footprints=[
                    {
                        "footprint": "TestLib:R_0402_1005Metric",
                        "reference": "R1",
                        "x": 30.0,
                        "y": 30.0,
                        "nets": {"1": "", "2": ""},
                    }
                ],
            )
        )
        assert placed["success"] is True, placed
        assert placed["results"][0]["result"]["reference"] == "R1"
        assert len(_board_nodes(load_pcb(board), "footprint")) == 1

        # Symbols: the empty root schematic accepts a library symbol.
        symbols = _registered(register_symbol_edit_tools)
        with patch(
            "kcaa.tools.symbol_edit_tools._get_index_manager",
            return_value=_mock_index_manager(),
        ):
            added = asyncio.run(
                symbols["add_symbol_to_schematic"](
                    schematic_path=schematic,
                    library_name=SYMBOL_LIBRARY,
                    symbol_name=SYMBOL_NAME,
                    x=50.0,
                    y=50.0,
                )
            )
        assert added["success"] is True, added
        assert added["reference_assigned"] == "R1"
        assert f'"{SYMBOL_LIBRARY}:{SYMBOL_NAME}"' in Path(schematic).read_text(encoding="utf-8")

        components = SchematicParser(schematic).parse_geometry()["components"]
        assert list(components) == ["R1"]


class TestConflict:
    def test_partial_skeleton_is_a_conflict_and_writes_nothing(self, tools, trusted_tmp):
        proj = trusted_tmp / "demo"
        proj.mkdir()
        existing = proj / "demo.kicad_sch"
        existing.write_text("SENTINEL", encoding="utf-8")

        res = _create(tools, proj)

        assert res["success"] is False
        assert res["existing"] == [str(existing)]
        assert "overwrite=True" in res["error"]
        assert existing.read_text(encoding="utf-8") == "SENTINEL"
        assert not (proj / "demo.kicad_pro").exists()
        assert not (proj / "demo.kicad_pcb").exists()

    def test_directory_targets_are_a_conflict_not_an_idempotent_success(self, tools, trusted_tmp):
        proj = trusted_tmp / "demo"
        targets = [proj / f"demo{s}" for s in (".kicad_pro", ".kicad_sch", ".kicad_pcb")]
        for path in targets:
            path.mkdir(parents=True)
        (targets[0] / "keep.txt").write_text("SENTINEL", encoding="utf-8")

        res = _create(tools, proj)

        assert res["success"] is False
        assert res["existing"] == [str(path) for path in targets]
        assert "not a file" in res["error"]
        for path in targets:
            assert path.is_dir()
        assert (targets[0] / "keep.txt").read_text(encoding="utf-8") == "SENTINEL"
        assert not list(proj.glob("*.bak"))
        assert "skipped" not in res

    def test_mixed_file_and_directory_targets_are_a_conflict(self, tools, trusted_tmp):
        proj = trusted_tmp / "demo"
        proj.mkdir()
        project = proj / "demo.kicad_pro"
        schematic = proj / "demo.kicad_sch"
        board_dir = proj / "demo.kicad_pcb"
        project.write_text("OLD PRO", encoding="utf-8")
        schematic.write_text("OLD SCH", encoding="utf-8")
        board_dir.mkdir()

        res = _create(tools, proj)

        assert res["success"] is False
        assert res["existing"] == [str(project), str(schematic), str(board_dir)]
        assert str(board_dir) in res["error"]
        assert project.read_text(encoding="utf-8") == "OLD PRO"
        assert schematic.read_text(encoding="utf-8") == "OLD SCH"
        assert board_dir.is_dir() and not any(board_dir.iterdir())
        assert not list(proj.glob("*.bak"))

    def test_directory_targets_conflict_even_with_overwrite(self, tools, trusted_tmp):
        proj = trusted_tmp / "demo"
        targets = [proj / f"demo{s}" for s in (".kicad_pro", ".kicad_sch", ".kicad_pcb")]
        for path in targets:
            path.mkdir(parents=True)

        res = _create(tools, proj, overwrite=True)

        assert res["success"] is False
        assert res["existing"] == [str(path) for path in targets]
        assert "not a file" in res["error"]
        for path in targets:
            assert path.is_dir() and not any(path.iterdir())
        assert not list(proj.glob("*.bak"))


class TestOverwrite:
    def test_overwrite_backs_up_every_existing_target(self, tools, trusted_tmp):
        proj = trusted_tmp / "demo"
        proj.mkdir()
        sentinels = {}
        for suffix in (".kicad_pro", ".kicad_sch", ".kicad_pcb"):
            path = proj / f"demo{suffix}"
            sentinels[str(path)] = f"OLD {suffix}"
            path.write_text(sentinels[str(path)], encoding="utf-8")

        res = _create(tools, proj, overwrite=True)

        assert res["success"] is True, res
        expected_backups = [path + ".bak" for path in sentinels]
        assert res["backups"] == expected_backups
        assert res["created"] == [
            str(proj / f"demo{s}") for s in (".kicad_pro", ".kicad_sch", ".kicad_pcb")
        ]
        assert res["skipped"] == []
        for path, sentinel in sentinels.items():
            backup = Path(path + ".bak")
            assert backup.read_text(encoding="utf-8") == sentinel
            assert Path(path).read_text(encoding="utf-8") != sentinel
        assert load_pcb(res["files"]["board"])[0] == sexpdata.Symbol("kicad_pcb")
        assert _child(_schematic_root(res["files"]["schematic"]), "version")[1] == 20260306
        root_uuid = _child(_schematic_root(res["files"]["schematic"]), "uuid")[1]
        project = json.loads(Path(res["files"]["project"]).read_text(encoding="utf-8"))
        assert project["schematic"]["top_level_sheets"] == [
            {"filename": "demo.kicad_sch", "uuid": root_uuid}
        ]

    def test_overwrite_without_prior_files_reports_no_backups(self, tools, trusted_tmp):
        res = _create(tools, trusted_tmp / "fresh", overwrite=True)
        assert res["success"] is True, res
        assert res["backups"] == []


class TestIdempotency:
    def test_reentry_writes_nothing(self, tools, trusted_tmp):
        proj = trusted_tmp / "demo"
        first = _create(tools, proj)
        assert first["success"] is True

        before = {
            path: (
                Path(path).read_bytes(),
                os.stat(path).st_mtime_ns,
            )
            for path in first["created"]
        }

        second = _create(tools, proj)

        assert second["success"] is True
        assert second["project_path"] == first["project_path"]
        assert second["created"] == []
        assert second["skipped"] == first["created"]
        for path, (content, mtime_ns) in before.items():
            assert Path(path).read_bytes() == content
            assert os.stat(path).st_mtime_ns == mtime_ns
            assert not Path(path + ".bak").exists()
        root_uuid = _child(_schematic_root(first["files"]["schematic"]), "uuid")[1]
        project = json.loads(Path(first["files"]["project"]).read_text(encoding="utf-8"))
        assert project["schematic"]["top_level_sheets"] == [
            {"filename": "demo.kicad_sch", "uuid": root_uuid}
        ]


class TestBoardLayers:
    @pytest.mark.parametrize("value", [3, 0, -1, "2", 2.0, True, None])
    def test_rejects_anything_but_two_layers(self, tools, trusted_tmp, value):
        proj = trusted_tmp / "demo"
        res = _create(tools, proj, board_layers=value)

        assert res["success"] is False
        assert "#457" in res["error"]
        assert "set_board_layer_count" in res["error"]
        assert not proj.exists()


class TestPathAndNameValidation:
    @pytest.mark.parametrize(
        "name",
        ["", ".", "..", "../evil", "/abs/evil", "sub/evil", "sub\\evil", "bad\x00name"],
    )
    def test_rejects_names_that_are_not_a_single_component(self, tools, trusted_tmp, name):
        proj = trusted_tmp / "demo"
        res = _create(tools, proj, name=name)

        assert res["success"] is False
        assert "Project name" in res["error"]
        assert not proj.exists()
        assert not (trusted_tmp / "evil.kicad_pro").exists()

    def test_rejects_directory_outside_trusted_roots(self, tools, trusted_tmp, monkeypatch):
        import kcaa.utils.path_validator as path_validator_mod

        allowed = trusted_tmp / "allowed"
        allowed.mkdir()
        monkeypatch.setattr(
            path_validator_mod,
            "_default_validator",
            path_validator_mod.PathValidator(trusted_roots={str(allowed)}),
        )
        outside = trusted_tmp / "outside"

        res = _create(tools, outside)

        assert res["success"] is False
        assert "outside trusted directories" in res["error"]
        assert not outside.exists()

    def test_rejects_existing_file_as_project_dir(self, tools, trusted_tmp):
        target = trusted_tmp / "not_a_dir"
        target.write_text("x", encoding="utf-8")

        res = _create(tools, target)

        assert res["success"] is False
        assert "not a directory" in res["error"]


class TestLibTables:
    def test_tables_are_optional(self, tools, trusted_tmp):
        proj = trusted_tmp / "demo"
        res = _create(tools, proj)
        assert res["success"] is True
        assert not (proj / "sym-lib-table").exists()
        assert not (proj / "fp-lib-table").exists()

    def test_tables_are_created_and_parseable_when_requested(self, tools, trusted_tmp):
        from kcaa.utils.symbol_library_utils import parse_sym_lib_table

        proj = trusted_tmp / "demo"
        res = _create(tools, proj, create_lib_tables=True)

        assert res["success"] is True, res
        sym_table = proj / "sym-lib-table"
        fp_table = proj / "fp-lib-table"
        assert res["created"] == [
            str(proj / "demo.kicad_pro"),
            str(proj / "demo.kicad_sch"),
            str(proj / "demo.kicad_pcb"),
            str(sym_table),
            str(fp_table),
        ]

        sym_root = sexpdata.loads(sym_table.read_text(encoding="utf-8"))
        assert _sym(sym_root[0]) == "sym_lib_table"
        assert parse_sym_lib_table(str(sym_table)) == []

        fp_root = sexpdata.loads(fp_table.read_text(encoding="utf-8"))
        assert _sym(fp_root[0]) == "fp_lib_table"
        assert _child(fp_root, "version")[1] == 7

    def test_conflict_and_reentry_include_tables_in_the_target_set(self, tools, trusted_tmp):
        proj = trusted_tmp / "demo"

        first = _create(tools, proj, create_lib_tables=True)
        assert first["success"] is True
        second = _create(tools, proj, create_lib_tables=True)
        assert second["success"] is True
        assert second["created"] == []
        assert len(second["skipped"]) == 5

        # One table alone is a partial skeleton -> conflict.
        other = trusted_tmp / "partial"
        other.mkdir()
        (other / "sym-lib-table").write_text("(sym_lib_table\n)\n", encoding="utf-8")
        conflict = _create(tools, other, create_lib_tables=True)
        assert conflict["success"] is False
        assert conflict["existing"] == [str(other / "sym-lib-table")]
        assert not (other / "demo.kicad_pro").exists()


class TestRegistration:
    def test_tool_is_registered_by_default(self, tools):
        from kcaa.tools.project_tools import register_project_tools

        assert "create_project" in tools
        default = inspect.signature(register_project_tools).parameters["tools"].default
        assert default == (
            "list_projects",
            "get_project_structure",
            "open_project",
            "create_project",
        )

    def test_unknown_project_tool_still_raises(self):
        from kcaa.tools.project_tools import register_project_tools

        with pytest.raises(ValueError, match="Unknown project tool"):
            register_project_tools(_MockMCP(), tools=("nope",))

    def test_tool_policy_is_a_bare_file_mutation(self):
        from kicad_plugin.tool_registry import TOOL_POLICIES

        policy = TOOL_POLICIES["create_project"]
        assert policy.kind == "file_mutation"
        assert policy.path_arg is None
        assert policy.auto_snapshot is False
        assert policy.track_snapshot is False
        assert policy.mark_dirty is False
        assert policy.dry_run_arg is None
