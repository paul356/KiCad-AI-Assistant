"""
Tests for the DRC tool in drc_tools.py (run_drc_check).

The kicad-cli invocation is mocked so these run without KiCad installed; the
live integration tests run the real CLI when it is available.
"""

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

FIXTURES_DIR = Path(__file__).parent / "fixtures"
BOARD_FIXTURE = FIXTURES_DIR / "test_board.kicad_pcb"

SAMPLE_DRC_REPORT = {
    "$schema": "https://schemas.kicad.org/drc.v1.json",
    "source": "/board/test_board.kicad_pcb",
    "date": "2026-12-18T08:00:00+00:00",
    "kicad_version": "10.0.8",
    "coordinate_units": "mm",
    "included_severities": ["error", "warning"],
    "violations": [
        {
            "type": "clearance",
            "description": (
                "Clearance violation (netclass 'Default'; clearance 0.2000 mm; actual 0.1500 mm)"
            ),
            "severity": "error",
            "layer": "F.Cu",
            "items": [
                {
                    "uuid": "11111111-1111-1111-1111-111111111111",
                    "description": "Track [Net-(R1-Pad1)] on F.Cu",
                    "pos": {"x": 10.0, "y": 20.0},
                },
                {
                    "uuid": "22222222-2222-2222-2222-222222222222",
                    "description": "Pad 2 [Net-(R1-Pad2)] of R1 on F.Cu",
                    "pos": {"x": 10.15, "y": 20.0},
                },
            ],
        },
        {
            "type": "track_width",
            "description": ("Track width (netclass 'Default'; min 0.2500 mm; actual 0.2000 mm)"),
            "severity": "warning",
            "items": [
                {
                    "uuid": "33333333-3333-3333-3333-333333333333",
                    "description": "Track [GND] on B.Cu",
                    "pos": {"x": 5.0, "y": 7.5},
                }
            ],
        },
    ],
    "unconnected_items": [
        {
            "type": "unconnected_items",
            "description": "Missing connection between items",
            "severity": "error",
            "items": [
                {
                    "uuid": "44444444-4444-4444-4444-444444444444",
                    "description": "Pad 1 [Net-(U1-Pad1)] of U1 on F.Cu",
                    "pos": {"x": 1.0, "y": 2.0},
                },
                {
                    "uuid": "55555555-5555-5555-5555-555555555555",
                    "description": "Pad 3 [Net-(U1-Pad1)] of R2 on F.Cu",
                    "pos": {"x": 3.0, "y": 4.0},
                },
            ],
        }
    ],
    "schematic_parity": [],
    "ignored_checks": [],
}


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.drc_tools import register_drc_tools

    mock = _MockMCP()
    register_drc_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


@pytest.fixture
def board(tmp_path):
    """A real .kicad_pcb file, so byte-identity assertions compare real bytes."""
    path = tmp_path / "board.kicad_pcb"
    path.write_bytes(BOARD_FIXTURE.read_bytes())
    return path


def _fake_cli(report=None, *, returncode=0, stderr="", captured=None, body=None):
    """Build an async stand-in for run_kicad_command_async that writes a report
    to the requested output file and records the command in *captured*."""

    async def _fake(command, input_files=None, output_files=None, timeout=None):
        if captured is not None:
            captured["command"] = command
            captured["timeout"] = timeout
            captured["input_files"] = input_files
        if returncode == 0 and output_files:
            target = Path(output_files[0])
            if body is not None:
                target.write_text(body, encoding="utf-8")
            else:
                target.write_text(json.dumps(report), encoding="utf-8")
        return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

    return _fake


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class TestRunDrcValidation:
    def test_invalid_severity_rejected(self, tools, board):
        result = asyncio.run(tools["run_drc_check"](project_path=str(board), severity="bogus"))
        assert result["success"] is False
        assert result["error"] == (
            "Invalid severity 'bogus'. Must be one of: all, default, error, warning"
        )

    def test_project_not_found(self, tools, tmp_path):
        missing = tmp_path / "missing.kicad_pro"
        result = asyncio.run(tools["run_drc_check"](project_path=str(missing)))
        assert result == {"success": False, "error": f"Project not found: {missing}"}

    def test_project_without_pcb(self, tools, tmp_path):
        project = tmp_path / "empty.kicad_pro"
        project.write_text("{}", encoding="utf-8")
        result = asyncio.run(tools["run_drc_check"](project_path=str(project)))
        assert result == {"success": False, "error": "PCB file not found in project"}


# ---------------------------------------------------------------------------
# Parsing & behavior (mocked CLI)
# ---------------------------------------------------------------------------


class TestRunDrcParsing:
    def test_success_flattens_and_counts(self, tools, board):
        with patch(
            "kcaa.tools.drc_tools.run_kicad_command_async",
            new=_fake_cli(SAMPLE_DRC_REPORT),
        ):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board)))

        assert result["success"] is True
        assert result["violation_count"] == 3
        assert result["error_count"] == 2
        assert result["warning_count"] == 1
        assert result["exclusion_count"] == 0
        assert result["kicad_version"] == "10.0.8"
        assert result["coordinate_units"] == "mm"
        assert result["source"] == "/board/test_board.kicad_pcb"
        assert result["pcb_file"] == str(board)

        clearances = [v for v in result["violations"] if v["category"] == "violations"]
        assert len(clearances) == 2
        v0 = result["violations"][0]
        assert v0["type"] == "clearance"
        assert v0["severity"] == "error"
        assert v0["excluded"] is False
        assert v0["category"] == "violations"
        assert v0["description"] == (
            "Clearance violation (netclass 'Default'; clearance 0.2000 mm; actual 0.1500 mm)"
        )
        assert v0["layer"] == "F.Cu"
        assert v0["pos"] is None
        assert v0["items"][0]["description"] == "Track [Net-(R1-Pad1)] on F.Cu"
        assert v0["items"][0]["x"] == 10.0
        assert v0["items"][0]["y"] == 20.0
        assert v0["items"][0]["uuid"] == "11111111-1111-1111-1111-111111111111"

        unconnected = [v for v in result["violations"] if v["type"] == "unconnected_items"]
        assert len(unconnected) == 1
        assert unconnected[0]["category"] == "unconnected_items"
        assert unconnected[0]["severity"] == "error"
        assert unconnected[0]["layer"] == ""

    def test_violation_pos_with_empty_items(self, tools, board):
        report = {
            "source": "/board/test_board.kicad_pcb",
            "kicad_version": "10.0.8",
            "coordinate_units": "mm",
            "violations": [
                {
                    "type": "clearance",
                    "description": "Clearance violation with unresolved items",
                    "severity": "error",
                    "pos": {"x": 12.5, "y": 34.5},
                    "items": [],
                }
            ],
            "unconnected_items": [],
            "schematic_parity": [],
        }

        with patch("kcaa.tools.drc_tools.run_kicad_command_async", new=_fake_cli(report)):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board)))

        assert result["success"] is True
        violation = result["violations"][0]
        assert violation["pos"] == {"x": 12.5, "y": 34.5}
        assert violation["items"] == []

    def test_missing_item_pos_yields_none(self, tools, board):
        report = {
            "source": "/board/test_board.kicad_pcb",
            "kicad_version": "10.0.8",
            "coordinate_units": "mm",
            "violations": [
                {
                    "type": "clearance",
                    "description": "Partial report",
                    "severity": "error",
                    "items": [
                        {
                            "uuid": "77777777-7777-7777-7777-777777777777",
                            "description": "Track without coordinates",
                        }
                    ],
                }
            ],
            "unconnected_items": [],
            "schematic_parity": [],
        }

        with patch("kcaa.tools.drc_tools.run_kicad_command_async", new=_fake_cli(report)):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board)))

        assert result["success"] is True
        item = result["violations"][0]["items"][0]
        assert item["x"] is None
        assert item["y"] is None

    def test_excluded_counted_separately(self, tools, board):
        report = copy.deepcopy(SAMPLE_DRC_REPORT)
        report["violations"][0]["excluded"] = True
        report["violations"][0]["comment"] = "known false positive"

        with patch("kcaa.tools.drc_tools.run_kicad_command_async", new=_fake_cli(report)):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board), severity="all"))

        assert result["success"] is True
        assert result["violation_count"] == 3
        assert result["error_count"] == 1  # excluded error is not counted as live
        assert result["warning_count"] == 1
        assert result["exclusion_count"] == 1
        excluded = [v for v in result["violations"] if v["excluded"]]
        assert len(excluded) == 1
        assert excluded[0]["comment"] == "known false positive"

    def test_empty_report(self, tools, board):
        report = {
            "source": "/board/test_board.kicad_pcb",
            "kicad_version": "10.0.8",
            "coordinate_units": "mm",
            "violations": [],
            "unconnected_items": [],
            "schematic_parity": [],
        }
        with patch("kcaa.tools.drc_tools.run_kicad_command_async", new=_fake_cli(report)):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board)))

        assert result["success"] is True
        assert result["violation_count"] == 0
        assert result["error_count"] == 0
        assert result["warning_count"] == 0
        assert result["exclusion_count"] == 0
        assert result["violations"] == []

    def test_kicad9_report_without_optional_fields(self, tools, board):
        report = copy.deepcopy(SAMPLE_DRC_REPORT)
        report.pop("included_severities")
        report.pop("ignored_checks")
        for bucket in ("violations", "unconnected_items", "schematic_parity"):
            for violation in report[bucket]:
                violation.pop("excluded", None)
                violation.pop("comment", None)

        with patch("kcaa.tools.drc_tools.run_kicad_command_async", new=_fake_cli(report)):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board)))

        assert result["success"] is True
        assert result["violation_count"] == 3
        assert all(v["excluded"] is False for v in result["violations"])
        assert all(v["comment"] == "" for v in result["violations"])

    def test_schematic_parity_bucket(self, tools, board):
        report = copy.deepcopy(SAMPLE_DRC_REPORT)
        report["schematic_parity"] = [
            {
                "type": "schematic_parity",
                "description": "Board differs from schematic",
                "severity": "error",
                "items": [
                    {
                        "uuid": "66666666-6666-6666-6666-666666666666",
                        "description": "Pad 1 of R9 on F.Cu",
                        "pos": {"x": 8.0, "y": 9.0},
                    }
                ],
            }
        ]

        with patch("kcaa.tools.drc_tools.run_kicad_command_async", new=_fake_cli(report)):
            result = asyncio.run(
                tools["run_drc_check"](project_path=str(board), schematic_parity=True)
            )

        assert result["success"] is True
        assert result["violation_count"] == 4
        assert result["error_count"] == 3
        parity = [v for v in result["violations"] if v["category"] == "schematic_parity"]
        assert len(parity) == 1
        assert parity[0]["items"][0]["x"] == 8.0

    def test_bad_json_is_error(self, tools, board):
        with patch(
            "kcaa.tools.drc_tools.run_kicad_command_async",
            new=_fake_cli(body="{not json"),
        ):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board)))
        assert result["success"] is False
        assert "Failed to read DRC report" in result["error"]

    def test_empty_output_is_error(self, tools, board):
        with patch(
            "kcaa.tools.drc_tools.run_kicad_command_async",
            new=_fake_cli(body=""),
        ):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board)))
        assert result["success"] is False
        assert "no DRC report" in result["error"]

    def test_nonzero_exit_is_error(self, tools, board):
        with patch(
            "kcaa.tools.drc_tools.run_kicad_command_async",
            new=_fake_cli(SAMPLE_DRC_REPORT, returncode=2, stderr="boom"),
        ):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board)))
        assert result["success"] is False
        assert "exit 2" in result["error"]
        assert "boom" in result["error"]

    def test_cli_not_found_is_error(self, tools, board):
        from kcaa.utils.kicad_cli import KiCadCLIError

        async def _raise(*a, **k):
            raise KiCadCLIError("KiCad CLI not found.")

        with patch("kcaa.tools.drc_tools.run_kicad_command_async", new=_raise):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board)))
        assert result["success"] is False
        assert "not found" in result["error"]


# ---------------------------------------------------------------------------
# CLI argument construction
# ---------------------------------------------------------------------------


class TestRunDrcArguments:
    def test_default_command_argv(self, tools, board):
        captured: dict = {}
        with patch(
            "kcaa.tools.drc_tools.run_kicad_command_async",
            new=_fake_cli(SAMPLE_DRC_REPORT, captured=captured),
        ):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board)))

        assert result["success"] is True
        argv = captured["command"]
        assert argv[:3] == ["pcb", "drc", str(board)]
        assert argv[3:6] == ["--format", "json", "--output"]
        assert argv[6].endswith(".json")
        assert argv[7:] == ["--severity-error", "--severity-warning"]
        assert captured["input_files"] == [str(board)]
        assert captured["timeout"] == 300.0

        assert "--exit-code-violations" not in argv
        assert "--save-board" not in argv
        assert "--refill-zones" not in argv
        assert "--schematic-parity" not in argv
        assert "--all-track-errors" not in argv

    def test_severity_all_maps_to_flag(self, tools, board):
        captured: dict = {}
        with patch(
            "kcaa.tools.drc_tools.run_kicad_command_async",
            new=_fake_cli(SAMPLE_DRC_REPORT, captured=captured),
        ):
            asyncio.run(tools["run_drc_check"](project_path=str(board), severity="all"))
        assert captured["command"][7:] == ["--severity-all"]

    def test_optional_flags(self, tools, board):
        captured: dict = {}
        with patch(
            "kcaa.tools.drc_tools.run_kicad_command_async",
            new=_fake_cli(SAMPLE_DRC_REPORT, captured=captured),
        ):
            asyncio.run(
                tools["run_drc_check"](
                    project_path=str(board),
                    schematic_parity=True,
                    all_track_errors=True,
                )
            )

        argv = captured["command"]
        assert "--schematic-parity" in argv
        assert "--all-track-errors" in argv
        assert "--save-board" not in argv


# ---------------------------------------------------------------------------
# KiCad version gate
# ---------------------------------------------------------------------------


class TestRefillZonesVersionGate:
    @pytest.mark.parametrize(
        ("version", "expected"),
        [
            ("10.0.0", True),
            ("10.0.8", True),
            ("9.0.6", False),
            ("", False),
            (None, False),
            ("garbage", False),
        ],
    )
    def test_refill_zones_supported(self, version, expected):
        from kcaa.tools.drc_tools import _refill_zones_supported

        assert _refill_zones_supported(version) is expected

    def test_refill_zones_kicad10(self, tools, board):
        captured: dict = {}
        with (
            patch("kcaa.tools.drc_tools.get_kicad_version", return_value="10.0.8"),
            patch(
                "kcaa.tools.drc_tools.run_kicad_command_async",
                new=_fake_cli(SAMPLE_DRC_REPORT, captured=captured),
            ),
        ):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board), refill_zones=True))

        assert result["success"] is True
        assert "--refill-zones" in captured["command"]
        assert "--save-board" not in captured["command"]

    def test_refill_zones_kicad9_rejected(self, tools, board):
        with (
            patch("kcaa.tools.drc_tools.get_kicad_version", return_value="9.0.6"),
            patch("kcaa.tools.drc_tools.run_kicad_command_async", new=_fake_cli(SAMPLE_DRC_REPORT)),
        ):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board), refill_zones=True))

        assert result["success"] is False
        assert "KiCad 10" in result["error"]
        assert "9.0.6" in result["error"]

    def test_refill_zones_unknown_version_rejected(self, tools, board):
        with (
            patch("kcaa.tools.drc_tools.get_kicad_version", return_value=None),
            patch("kcaa.tools.drc_tools.run_kicad_command_async", new=_fake_cli(SAMPLE_DRC_REPORT)),
        ):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board), refill_zones=True))

        assert result["success"] is False
        assert "KiCad 10" in result["error"]

    def test_refill_never_writes_board(self, tools, board):
        before = board.read_bytes()
        captured: dict = {}
        with (
            patch("kcaa.tools.drc_tools.get_kicad_version", return_value="10.0.8"),
            patch(
                "kcaa.tools.drc_tools.run_kicad_command_async",
                new=_fake_cli(SAMPLE_DRC_REPORT, captured=captured),
            ),
        ):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board), refill_zones=True))

        assert result["success"] is True
        assert board.read_bytes() == before
        assert "--save-board" not in captured["command"]


# ---------------------------------------------------------------------------
# persist_refill (issue #455): explicit headless board write
# ---------------------------------------------------------------------------


class TestPersistRefill:
    """persist_refill implies refill and writes the board; default stays read-only."""

    @staticmethod
    def _run(
        tools,
        board,
        *,
        version="10.0.8",
        persist_refill,
        refill_zones=False,
        captured=None,
        fake=None,
    ):
        if fake is None:
            fake = _fake_cli(SAMPLE_DRC_REPORT, captured=captured)
        with (
            patch("kcaa.tools.drc_tools.get_kicad_version", return_value=version),
            patch("kcaa.tools.drc_tools.run_kicad_command_async", new=fake),
        ):
            return asyncio.run(
                tools["run_drc_check"](
                    project_path=str(board),
                    refill_zones=refill_zones,
                    persist_refill=persist_refill,
                )
            )

    def test_persist_refill_argv_kicad10(self, tools, board):
        captured: dict = {}
        result = self._run(tools, board, persist_refill=True, captured=captured)

        argv = captured["command"]
        assert argv[-2:] == ["--refill-zones", "--save-board"]
        assert "--exit-code-violations" not in argv
        assert result["success"] is True
        assert result["board_written"] is True
        assert result["refill_applied"] is True
        assert result["pcb_file"] == str(board)

    def test_persist_refill_with_explicit_refill_zones(self, tools, board):
        captured: dict = {}
        result = self._run(
            tools,
            board,
            persist_refill=True,
            refill_zones=True,
            captured=captured,
        )

        argv = captured["command"]
        assert argv.count("--refill-zones") == 1
        assert "--refill-zones" in argv
        assert "--save-board" in argv
        assert argv.index("--refill-zones") < argv.index("--save-board")
        assert result["success"] is True
        assert result["board_written"] is True
        assert result["refill_applied"] is True

    def test_persist_refill_kicad9_rejected(self, tools, board):
        captured: dict = {}
        result = self._run(
            tools,
            board,
            version="9.0.6",
            persist_refill=True,
            captured=captured,
        )

        assert result["success"] is False
        assert "persist_refill" in result["error"]
        assert "KiCad 10" in result["error"]
        assert "9.0.6" in result["error"]
        assert result["board_written"] is False
        assert result["refill_applied"] is False
        # The gate must return before any argv is built or CLI launched.
        assert captured == {}

    def test_persist_refill_unknown_version_rejected(self, tools, board):
        captured: dict = {}
        result = self._run(
            tools,
            board,
            version=None,
            persist_refill=True,
            captured=captured,
        )

        assert result["success"] is False
        assert "persist_refill" in result["error"]
        assert "KiCad 10" in result["error"]
        assert "unknown" in result["error"]
        assert result["board_written"] is False
        assert result["refill_applied"] is False
        assert captured == {}

    def test_persist_refill_cli_failure(self, tools, board):
        result = self._run(
            tools,
            board,
            persist_refill=True,
            fake=_fake_cli(SAMPLE_DRC_REPORT, returncode=2, stderr="boom"),
        )

        assert result["success"] is False
        assert "exit 2" in result["error"]
        assert result["board_written"] is False
        assert result["refill_applied"] is False

    def test_persist_refill_missing_report(self, tools, board):
        async def _fake_missing_report(command, input_files=None, output_files=None, timeout=None):
            Path(output_files[0]).unlink()
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        result = self._run(tools, board, persist_refill=True, fake=_fake_missing_report)

        assert result["success"] is False
        assert "Failed to read DRC report" in result["error"]
        assert result["board_written"] is False
        assert result["refill_applied"] is False

    def test_default_path_new_fields_false(self, tools, board):
        # The default path must not even probe the KiCad version.
        with (
            patch(
                "kcaa.tools.drc_tools.get_kicad_version",
                side_effect=AssertionError("default path must not probe the version"),
            ),
            patch("kcaa.tools.drc_tools.run_kicad_command_async", new=_fake_cli(SAMPLE_DRC_REPORT)),
        ):
            result = asyncio.run(tools["run_drc_check"](project_path=str(board)))

        assert result["success"] is True
        assert result["board_written"] is False
        assert result["refill_applied"] is False

    def test_refill_only_fields(self, tools, board):
        captured: dict = {}
        result = self._run(
            tools,
            board,
            refill_zones=True,
            persist_refill=False,
            captured=captured,
        )

        assert result["success"] is True
        assert result["refill_applied"] is True
        assert result["board_written"] is False
        assert "--refill-zones" in captured["command"]
        assert "--save-board" not in captured["command"]

    def test_persist_refill_writes_board_bytes(self, tools, board):
        """Byte-level negative control.

        The fake runner mirrors upstream JobExportDrc: it touches the board
        only when both --refill-zones and --save-board are present. The fixture
        carries no zone, so a sentinel append simulates the refilled fill;
        real KiCad 10 write-back still needs manual verification.
        """
        sentinel = b"\n; persist_refill sentinel\n"
        captured: dict = {}

        async def _fake_persisting(command, input_files=None, output_files=None, timeout=None):
            captured["command"] = command
            if "--refill-zones" in command and "--save-board" in command:
                target_board = Path(input_files[0])
                target_board.write_bytes(target_board.read_bytes() + sentinel)
            Path(output_files[0]).write_text(json.dumps(SAMPLE_DRC_REPORT), encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        before = board.read_bytes()
        result = self._run(
            tools, board, persist_refill=True, captured=captured, fake=_fake_persisting
        )
        after = board.read_bytes()

        assert result["success"] is True
        assert result["board_written"] is True
        assert after != before
        assert sentinel in after

        # Control: the default read-only path leaves the bytes untouched.
        default_result = self._run(
            tools, board, persist_refill=False, captured=captured, fake=_fake_persisting
        )
        assert default_result["success"] is True
        assert default_result["board_written"] is False
        assert board.read_bytes() == after
        assert "--save-board" not in captured["command"]

    def test_persist_refill_gate_before_tempfile(self, tools, board):
        with (
            patch("kcaa.tools.drc_tools.get_kicad_version", return_value="9.0.6"),
            patch("kcaa.tools.drc_tools.create_temp_file") as create_temp,
            patch("kcaa.tools.drc_tools.run_kicad_command_async") as run_cli,
        ):
            result = asyncio.run(
                tools["run_drc_check"](project_path=str(board), persist_refill=True)
            )

        assert result["success"] is False
        assert "persist_refill" in result["error"]
        create_temp.assert_not_called()
        run_cli.assert_not_called()


# ---------------------------------------------------------------------------
# Live integration (only when kicad-cli is installed)
# ---------------------------------------------------------------------------


def _kicad_cli_available() -> bool:
    from kcaa.utils.kicad_cli import is_kicad_cli_available

    return is_kicad_cli_available()


def _kicad_major_version() -> int | None:
    from kcaa.utils.kicad_cli import get_kicad_version

    version = get_kicad_version()
    if not version:
        return None
    try:
        return int(version.split(".")[0])
    except (ValueError, IndexError):
        return None


@pytest.fixture
def live_project_state(tmp_path, monkeypatch):
    """Publish a tmp project containing a copy of the PCB fixture.

    The live tests run the real CLI, so ``run_drc_check``'s path validation
    needs a trusted project root; provision one instead of relying on a host
    KiCad session having a project open.
    """
    from kcaa.utils.config import config
    import kcaa.utils.path_validator as path_validator_mod
    import kcaa.utils.secure_subprocess as secure_subprocess_mod

    project = tmp_path / "proj"
    project.mkdir()
    board = project / "test_board.kicad_pcb"
    board.write_bytes(BOARD_FIXTURE.read_bytes())
    (project / "test_board.kicad_pro").write_text("{}", encoding="utf-8")

    state_file = tmp_path / "project_state.json"
    state_file.write_text(
        json.dumps(
            {
                "version": 2,
                "written_at": "2026-12-18T00:00:00Z",
                "project_root": str(project),
                "profile_file": "test_board.kicad_pro",
                "pcb_files": ["test_board.kicad_pcb"],
                "schematic_files": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KCAA_PROJECT_STATE_FILE", str(state_file))
    # Server temp files go to a scratch data dir, not the user's config dir.
    monkeypatch.setattr(config, "get_kcaa_data_dir", lambda: str(tmp_path / "kcaa_data"))
    monkeypatch.setattr(path_validator_mod, "_default_validator", None)
    monkeypatch.setattr(secure_subprocess_mod, "_subprocess_runner", None)
    return board


@pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")
class TestRunDrcLive:
    def test_real_drc_on_fixture(self, tools, live_project_state):
        board = live_project_state
        before = board.read_bytes()
        result = asyncio.run(tools["run_drc_check"](project_path=str(board), severity="all"))

        assert result["success"] is True, result
        assert isinstance(result["violation_count"], int)
        assert isinstance(result["error_count"], int)
        assert isinstance(result["warning_count"], int)
        for violation in result["violations"]:
            assert violation["severity"] in {"error", "warning"}
            assert "description" in violation
            assert violation["category"] in {
                "violations",
                "unconnected_items",
                "schematic_parity",
            }
        assert board.read_bytes() == before

    def test_real_drc_with_refill_never_writes_board(self, tools, live_project_state):
        if (_kicad_major_version() or 0) < 10:
            pytest.skip("--refill-zones requires KiCad 10+")

        board = live_project_state
        before = board.read_bytes()
        result = asyncio.run(tools["run_drc_check"](project_path=str(board), refill_zones=True))

        assert result["success"] is True, result
        assert board.read_bytes() == before

    def test_real_drc_with_persist_refill(self, tools, live_project_state):
        """Real KiCad 10 write-back (skipped without kicad-cli 10+).

        The fixture board carries no copper zone, so this only pins the real
        CLI path and the reported flags; actual fill changes still need manual
        verification on a board with zones.
        """
        if (_kicad_major_version() or 0) < 10:
            pytest.skip("--refill-zones/--save-board require KiCad 10+")

        board = live_project_state
        result = asyncio.run(tools["run_drc_check"](project_path=str(board), persist_refill=True))

        assert result["success"] is True, result
        assert result["board_written"] is True
        assert result["refill_applied"] is True

        # A subsequent default call stays read-only and still succeeds.
        after = board.read_bytes()
        read_only = asyncio.run(tools["run_drc_check"](project_path=str(board)))
        assert read_only["success"] is True, read_only
        assert read_only["board_written"] is False
        assert read_only["refill_applied"] is False
        assert board.read_bytes() == after
