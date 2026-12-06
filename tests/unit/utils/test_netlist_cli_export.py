"""Tests for the ``kicad-cli`` netlist export path.

CI has no KiCad, so every test here installs a fake CLI (path + subprocess
behavior) and feeds a recorded ``kicadsexpr`` payload.  The one real-CLI
differential test lives in ``test_netlist_parser_real_cli.py``.
"""

import asyncio
import os
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

import pytest

from kcaa.utils import netlist_parser
from kcaa.utils.netlist_parser import (
    KICAD_CLI_NOT_FOUND,
    clear_netlist_cache,
    extract_netlist,
)

# These tests install their own fake or real CLI; the unit-test autouse
# fixture must not replace ``export_kicad_netlist``.
pytestmark = pytest.mark.real_netlist_export

FIXTURES = Path(__file__).parent / "fixtures"
RECORDED = FIXTURES / "recorded"
MID_WIRE_FIXTURE = FIXTURES / "mid_wire.kicad_sch"
SINGLE_PIN_FIXTURE = FIXTURES / "single_pin_symbol.kicad_sch"
FAKE_CLI = "/fake/bin/kicad-cli"


def _payload(name: str) -> str:
    return (RECORDED / name).read_text(encoding="utf-8")


def _install_fake_cli(
    monkeypatch,
    payload: str,
    *,
    returncode: int = 0,
    stderr: str = "",
    spawns: list[list[str]] | None = None,
):
    """Patch detection and subprocess execution; record spawned argv."""

    def fake_run(cmd, **kwargs):
        if spawns is not None:
            spawns.append(list(cmd))
        if returncode == 0:
            output_path = cmd[cmd.index("-o") + 1]
            Path(output_path).write_text(payload, encoding="utf-8")
        return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

    monkeypatch.setattr(netlist_parser, "find_kicad_cli", lambda: FAKE_CLI)
    monkeypatch.setattr(netlist_parser.subprocess, "run", fake_run)


def _get_tools() -> dict:
    from kcaa.tools.netlist_tools import register_netlist_tools

    class _MockMCP:
        def __init__(self):
            self.tools: dict = {}

        def tool(self):
            def decorator(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorator

    mock = _MockMCP()
    register_netlist_tools(mock)
    return mock.tools


def test_unescape_kicad_string_decodes_the_writer_escape_set():
    """KiCad's writer escapes ``"``, ``\\``, LF and CR; leave ``\\t`` alone."""
    assert netlist_parser._unescape_kicad_string(r"c\"d\\e\t") == 'c"d\\e\\t'
    assert netlist_parser._unescape_kicad_string(r"line\nnext") == "line\nnext"
    assert netlist_parser._unescape_kicad_string(r"line\rnext") == "line\rnext"


def test_unescape_kicad_string_resolves_backslash_before_newline():
    """``a\\\\nb`` is a literal backslash + ``n``, not a newline.

    A scanner that decodes ``\\n`` before consuming the escaped ``\\\\``
    would turn the first sequence into LF.
    """
    assert netlist_parser._unescape_kicad_string(r"a\\nb") == "a\\nb"
    assert netlist_parser._unescape_kicad_string(r"a\nb") == "a\nb"


class TestExportArgv:
    def test_export_command_shape(self, monkeypatch, tmp_path):
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(MID_WIRE_FIXTURE, schematic)
        spawns: list[list[str]] = []
        _install_fake_cli(monkeypatch, _payload("mid_wire.net"), spawns=spawns)

        result = extract_netlist(str(schematic))

        assert "error" not in result
        assert len(spawns) == 1
        cmd = spawns[0]
        assert cmd[0] == FAKE_CLI
        assert cmd[1:6] == ["sch", "export", "netlist", "--format", "kicadsexpr"]
        assert cmd[6] == "-o"
        assert cmd[-1] == os.path.abspath(str(schematic))
        # The output file is a real path next to -o and is removed afterwards.
        assert not os.path.exists(cmd[7])

    def test_output_file_is_unique_per_call(self, monkeypatch, tmp_path):
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(MID_WIRE_FIXTURE, schematic)
        outputs: list[str] = []

        def fake_run(cmd, **kwargs):
            outputs.append(cmd[cmd.index("-o") + 1])
            Path(outputs[-1]).write_text(_payload("mid_wire.net"), encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(netlist_parser, "find_kicad_cli", lambda: FAKE_CLI)
        monkeypatch.setattr(netlist_parser.subprocess, "run", fake_run)
        clear_netlist_cache()

        extract_netlist(str(schematic))
        # A rewrite changes the cache key, forcing a second export.
        schematic.write_text(schematic.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        extract_netlist(str(schematic))

        assert len(outputs) == 2
        assert outputs[0] != outputs[1]


class TestMissingCli:
    def test_extract_netlist_returns_error_without_spawning(self, monkeypatch, tmp_path):
        monkeypatch.setattr(netlist_parser, "find_kicad_cli", lambda: None)
        monkeypatch.setattr(
            netlist_parser.subprocess,
            "run",
            lambda *args, **kwargs: pytest.fail("subprocess must not run without a CLI"),
        )
        clear_netlist_cache()
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(MID_WIRE_FIXTURE, schematic)

        result = extract_netlist(str(schematic))

        assert result["error"] == KICAD_CLI_NOT_FOUND
        assert result["nets"] == {}

    def test_tool_returns_exact_error(self, monkeypatch, tmp_path):
        monkeypatch.setattr(netlist_parser, "find_kicad_cli", lambda: None)
        monkeypatch.setattr(
            netlist_parser.subprocess,
            "run",
            lambda *args, **kwargs: pytest.fail("subprocess must not run without a CLI"),
        )
        clear_netlist_cache()
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(MID_WIRE_FIXTURE, schematic)
        tool = _get_tools()["extract_schematic_netlist"]

        result = asyncio.run(tool(str(schematic), ctx=None))

        assert result == {"success": False, "error": KICAD_CLI_NOT_FOUND}


class TestExportFailures:
    def test_nonzero_exit_is_reported_without_payload(self, monkeypatch, tmp_path):
        _install_fake_cli(monkeypatch, "", returncode=3, stderr="failed to load schematic")
        clear_netlist_cache()
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(MID_WIRE_FIXTURE, schematic)

        result = extract_netlist(str(schematic))

        assert "kicad-cli netlist export failed with exit code 3" in result["error"]
        assert "failed to load schematic" in result["error"]
        assert result["components"] == {}
        assert result["nets"] == {}
        assert result["net_count"] == 0

    def test_unparseable_output_is_reported(self, monkeypatch, tmp_path):
        _install_fake_cli(monkeypatch, "this is not an export")
        clear_netlist_cache()
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(MID_WIRE_FIXTURE, schematic)

        result = extract_netlist(str(schematic))

        assert "Failed to parse kicad-cli netlist export" in result["error"]
        assert result["nets"] == {}


class TestExportCache:
    def test_repeated_call_spawns_once(self, monkeypatch, tmp_path):
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(MID_WIRE_FIXTURE, schematic)
        spawns: list[list[str]] = []
        _install_fake_cli(monkeypatch, _payload("mid_wire.net"), spawns=spawns)
        clear_netlist_cache()

        first = extract_netlist(str(schematic))
        second = extract_netlist(str(schematic))

        assert len(spawns) == 1
        assert first["nets"] == second["nets"]

    def test_rewrite_invalidates_cache(self, monkeypatch, tmp_path):
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(MID_WIRE_FIXTURE, schematic)
        spawns: list[list[str]] = []
        _install_fake_cli(monkeypatch, _payload("mid_wire.net"), spawns=spawns)
        clear_netlist_cache()

        extract_netlist(str(schematic))
        schematic.write_text(schematic.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        extract_netlist(str(schematic))

        assert len(spawns) == 2

    @pytest.mark.parametrize("property_name", ["Sheetfile", "Sheet file"])
    def test_subsheet_edit_invalidates_cache_without_kicad(
        self, monkeypatch, tmp_path, property_name
    ):
        """The cache key must include sub-sheets in both property spellings.

        The plugin writes ``Sheetfile``; older/KiCad-written files use
        ``Sheet file``.  A regex that only accepts the latter leaves the
        export cached after a sub-sheet edit (the round-2 blocker).
        """
        project = tmp_path / "hier"
        shutil.copytree(FIXTURES / "hierarchical", project)
        root = project / "root.kicad_sch"
        sub = project / "sub.kicad_sch"
        if property_name != "Sheetfile":
            text = root.read_text(encoding="utf-8")
            assert '"Sheetfile"' in text
            root.write_text(text.replace('"Sheetfile"', f'"{property_name}"', 1), encoding="utf-8")

        dependencies = {
            os.path.realpath(path) for path in netlist_parser._hierarchical_dependencies(str(root))
        }
        assert os.path.realpath(sub) in dependencies

        spawns: list[list[str]] = []
        _install_fake_cli(monkeypatch, _payload("mid_wire.net"), spawns=spawns)
        clear_netlist_cache()

        extract_netlist(str(root))
        extract_netlist(str(root))
        assert len(spawns) == 1

        sub.write_text(sub.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        extract_netlist(str(root))
        assert len(spawns) == 2

    @pytest.mark.parametrize(
        ("sub_relative", "encoded"),
        [
            ('c"d.kicad_sch', 'c\\"d.kicad_sch'),
            ("a/b.kicad_sch", "a\\\\b.kicad_sch"),
            ("new\nline.kicad_sch", "new\\nline.kicad_sch"),
            ("car\rreturn.kicad_sch", "car\\rreturn.kicad_sch"),
        ],
        ids=["quote", "backslash", "newline", "carriage_return"],
    )
    def test_escaped_sheetfile_is_a_cache_dependency(
        self, monkeypatch, tmp_path, sub_relative, encoded
    ):
        """Escaped sub-sheet names must stay in the cache fingerprint.

        The quote/newline/carriage-return cases guard KiCad's escape
        decoding: a missing decode leaves the sub-sheet out of the key, so a
        cached export survives its edit.  The backslash case guards a
        separate step: after decoding, KiCad treats the backslash as a path
        separator, so the dependency must resolve to ``a/b.kicad_sch``.
        """
        if any(char in sub_relative for char in '"\n\r') and sys.platform == "win32":
            pytest.skip("quote, LF and CR in filenames are not legal on Windows")

        project = tmp_path / "hier"
        shutil.copytree(FIXTURES / "hierarchical", project)
        root = project / "root.kicad_sch"
        sub = project / sub_relative
        sub.parent.mkdir(parents=True, exist_ok=True)
        (project / "sub.kicad_sch").rename(sub)

        root_text = root.read_text(encoding="utf-8")
        assert '"sub.kicad_sch"' in root_text
        root.write_text(root_text.replace('"sub.kicad_sch"', f'"{encoded}"', 1), encoding="utf-8")

        dependencies = {
            os.path.realpath(path) for path in netlist_parser._hierarchical_dependencies(str(root))
        }
        assert os.path.realpath(sub) in dependencies

        spawns: list[list[str]] = []
        _install_fake_cli(monkeypatch, _payload("mid_wire.net"), spawns=spawns)
        clear_netlist_cache()

        extract_netlist(str(root))
        extract_netlist(str(root))
        assert len(spawns) == 1

        sub.write_text(sub.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        extract_netlist(str(root))
        assert len(spawns) == 2

    def test_project_file_change_invalidates_cache(self, monkeypatch, tmp_path):
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(MID_WIRE_FIXTURE, schematic)
        project = tmp_path / "board.kicad_pro"
        project.write_text("{}", encoding="utf-8")
        spawns: list[list[str]] = []
        _install_fake_cli(monkeypatch, _payload("mid_wire.net"), spawns=spawns)
        clear_netlist_cache()

        extract_netlist(str(schematic))
        extract_netlist(str(schematic))
        project.write_text('{"meta": {"filename": "board.kicad_pro"}}', encoding="utf-8")
        extract_netlist(str(schematic))

        assert len(spawns) == 2

    def test_clear_netlist_cache_forces_new_export(self, monkeypatch, tmp_path):
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(MID_WIRE_FIXTURE, schematic)
        spawns: list[list[str]] = []
        _install_fake_cli(monkeypatch, _payload("mid_wire.net"), spawns=spawns)
        clear_netlist_cache()

        extract_netlist(str(schematic))
        clear_netlist_cache()
        extract_netlist(str(schematic))

        assert len(spawns) == 2


class TestToolPayload:
    def test_tool_reports_kicad_membership(self, monkeypatch, tmp_path):
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(FIXTURES / "multi_unit.kicad_sch", schematic)
        _install_fake_cli(monkeypatch, _payload("multi_unit.net"))
        clear_netlist_cache()
        tool = _get_tools()["extract_schematic_netlist"]

        result = asyncio.run(tool(str(schematic), ctx=None))

        assert result["success"] is True
        analysis = result["analysis"]
        assert analysis["net_count"] == 18
        pin_nets = {
            pin["num"]: pin["net"]
            for unit in analysis["components"]["U1"]["units"].values()
            for pin in unit["pins"]
        }
        assert pin_nets["3"] == "Net-(R3-Pad1)"
        assert pin_nets["4"] == "Net-(R3-Pad2)"
        assert pin_nets["1"] == "unconnected-(U1-Pad1)"
        r3_nets = {
            pin["num"]: pin["net"]
            for unit in analysis["components"]["R3"]["units"].values()
            for pin in unit["pins"]
        }
        assert r3_nets == {"1": "Net-(R3-Pad1)", "2": "Net-(R3-Pad2)"}


class TestHierarchicalFiltering:
    def test_nodes_outside_this_file_are_dropped(self, monkeypatch, tmp_path):
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(SINGLE_PIN_FIXTURE, schematic)
        payload = """
        (export
          (version "E")
          (components
            (comp (ref "MGT1"))
            (comp (ref "R1")))
          (nets
            (net (code "1") (name "SHARED")
              (node (ref "MGT1") (pin "1"))
              (node (ref "Z9") (pin "1")))
            (net (code "2") (name "OTHER_SHEET")
              (node (ref "Z9") (pin "2")))
            (net (code "3") (name "LOCAL")
              (node (ref "R1") (pin "1")))))
        """
        _install_fake_cli(monkeypatch, payload)
        clear_netlist_cache()

        result = extract_netlist(str(schematic))

        assert result["net_count"] == 2
        assert result["nets"] == {
            "SHARED": [{"component": "MGT1", "pin": "1"}],
            "LOCAL": [{"component": "R1", "pin": "1"}],
        }

    def test_net_with_only_foreign_nodes_is_dropped(self, monkeypatch, tmp_path):
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(SINGLE_PIN_FIXTURE, schematic)
        payload = """
        (export
          (version "E")
          (components (comp (ref "MGT1")))
          (nets
            (net (code "1") (name "FOREIGN")
              (node (ref "Z9") (pin "1")))
            (net (code "2") (name "LOCAL")
              (node (ref "MGT1") (pin "1")))))
        """
        _install_fake_cli(monkeypatch, payload)
        clear_netlist_cache()

        result = extract_netlist(str(schematic))

        assert list(result["nets"]) == ["LOCAL"]


class TestGeometryPreserved:
    def test_geometry_fields_unchanged_by_the_export(self, monkeypatch, tmp_path):
        """The export supplies only nets; geometry keeps its old shape."""
        schematic = tmp_path / "board.kicad_sch"
        shutil.copy(MID_WIRE_FIXTURE, schematic)
        _install_fake_cli(monkeypatch, _payload("mid_wire.net"))
        clear_netlist_cache()

        result = extract_netlist(str(schematic))

        r1 = result["components"]["R1"]["units"]["1"]
        pin = next(pin for pin in r1["pins"] if pin["num"] == "2")
        assert set(pin) == {"num", "name", "electrical", "x", "y", "direction"}
        assert pin["x"] == "100.0"
        assert pin["y"] == "102.54"
        assert pin["direction"] == "down"
        assert result["wires"] == [
            {"start": {"x": 100.0, "y": 102.54}, "end": {"x": 100.0, "y": 112.46}},
            {"start": {"x": 150.0, "y": 97.46}, "end": {"x": 150.0, "y": 105.0}},
        ]
        assert result["buses"] == []
        assert result["junctions"] == []
        assert result["labels"] == [
            {
                "type": "local",
                "text": "MID",
                "position": {"x": 100.0, "y": 107.5, "angle": 0.0},
            }
        ]
