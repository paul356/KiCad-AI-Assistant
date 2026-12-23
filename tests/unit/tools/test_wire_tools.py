"""
Tests for wire-related tools in schematic_edit_tools.py.

Uses smart-keyboard.kicad_sch as the reference schematic.  Every test that
writes to disk works on a temporary copy so the original file is never
modified.

Pin positions in smart-keyboard.kicad_sch (rotation=0 for all symbols):
    R2 (at 100,100):  pin1 -> (100.0, 97.46)  pin2 -> (100.0, 102.54)
    R3 (at 120,100):  pin1 -> (120.0, 97.46)  pin2 -> (120.0, 102.54)
    R4 (at 140,100):  pin1 -> (140.0, 97.46)  pin2 -> (140.0, 102.54)
    R5 (at 160,100):  pin1 -> (160.0, 97.46)  pin2 -> (160.0, 102.54)
    C1 (at 150,100):  pin1 -> (150.0, 96.19)  pin2 -> (150.0, 103.81)
"""

import asyncio
import os
from pathlib import Path
import shutil
import tempfile

import pytest
import skip

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SCHEMATIC_PATH = str(Path(__file__).parent / "fixtures" / "tools_test.kicad_sch")


def _make_temp_copy() -> str:
    """Return path to a fresh temporary copy of smart-keyboard.kicad_sch."""
    tmp = tempfile.NamedTemporaryFile(suffix=".kicad_sch", delete=False, dir=tempfile.gettempdir())
    tmp.close()
    shutil.copy(SCHEMATIC_PATH, tmp.name)
    return tmp.name


class _MockMCP:
    """Minimal FastMCP stand-in that captures @mcp.tool()-decorated functions."""

    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    """Register schematic and wire edit tools against a mock MCP and return the dict."""
    from kcaa.tools.symbol_edit_tools import register_symbol_edit_tools
    from kcaa.tools.wire_edit_tools import register_wire_edit_tools

    mock = _MockMCP()
    register_symbol_edit_tools(mock)
    register_wire_edit_tools(mock)
    return mock.tools


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


@pytest.fixture()
def tmp_sch():
    """Yield a temp copy of the schematic, then clean up."""
    path = _make_temp_copy()
    yield path
    for p in [path, path + ".bak"]:
        if os.path.exists(p):
            os.unlink(p)


# ---------------------------------------------------------------------------
# _get_pin_schematic_position — unit tests
# ---------------------------------------------------------------------------


class TestGetPinSchematicPosition:
    """Tests for the _get_pin_schematic_position internal helper."""

    def setup_method(self):
        from kcaa.tools.wire_edit_tools import _get_pin_schematic_position

        self._fn = _get_pin_schematic_position
        self._sch = skip.Schematic(SCHEMATIC_PATH)

    def test_r2_pin1(self):
        x, y = self._fn(self._sch, "R2", "1")
        assert abs(x - 100.0) < 0.01
        assert abs(y - 97.46) < 0.01

    def test_r2_pin2(self):
        x, y = self._fn(self._sch, "R2", "2")
        assert abs(x - 100.0) < 0.01
        assert abs(y - 102.54) < 0.01

    def test_c1_pin1(self):
        x, y = self._fn(self._sch, "C1", "1")
        assert abs(x - 150.0) < 0.01
        assert abs(y - 96.19) < 0.01

    def test_c1_pin2(self):
        x, y = self._fn(self._sch, "C1", "2")
        assert abs(x - 150.0) < 0.01
        assert abs(y - 103.81) < 0.01

    def test_unknown_reference_raises(self):
        with pytest.raises(ValueError, match="ZZZQ99"):
            self._fn(self._sch, "ZZZQ99", "1")

    def test_unknown_pin_raises(self):
        with pytest.raises(ValueError, match="pin"):
            self._fn(self._sch, "R2", "99")


# ---------------------------------------------------------------------------
# Retained wire deletion tests
# ---------------------------------------------------------------------------


class TestDeleteWireFromSchematic:
    def _call(self, tools, schematic_path, wires, **kwargs):
        return asyncio.run(
            tools["delete_wire_from_schematic"](
                schematic_path=schematic_path,
                wires=wires,
                **kwargs,
            )
        )

    def _add_wire(self, tools, tmp_sch, sx, sy, ex, ey):
        sch = skip.Schematic(tmp_sch)
        w = sch.wire.new()
        w.start_at([sx, sy])
        w.end_at([ex, ey])
        sch.write(tmp_sch)

    def _spec(self, sx, sy, ex, ey):
        return {"start_x": sx, "start_y": sy, "end_x": ex, "end_y": ey}

    # --- validation errors ---------------------------------------------------

    def test_wrong_extension(self, tools):
        result = self._call(tools, schematic_path="/tmp/bad.txt", wires=[self._spec(0, 0, 10, 0)])
        assert "error" in result

    def test_file_not_found(self, tools):
        result = self._call(
            tools, schematic_path="/tmp/no_such.kicad_sch", wires=[self._spec(0, 0, 10, 0)]
        )
        assert "error" in result

    def test_empty_wires_list(self, tools):
        result = self._call(tools, schematic_path=SCHEMATIC_PATH, wires=[])
        assert "error" in result

    def test_non_finite_coordinate(self, tools):
        import math as _math

        result = self._call(
            tools, schematic_path=SCHEMATIC_PATH, wires=[self._spec(_math.inf, 0, 10, 0)]
        )
        assert "error" in result

    def test_no_matching_wire(self, tools, tmp_sch):
        result = self._call(
            tools, schematic_path=tmp_sch, wires=[self._spec(999.0, 999.0, 1000.0, 999.0)]
        )
        assert "error" in result

    # --- happy path ----------------------------------------------------------

    def test_delete_exact_wire(self, tools, tmp_sch):
        self._add_wire(tools, tmp_sch, 100.0, 97.46, 120.0, 97.46)
        result = self._call(
            tools, schematic_path=tmp_sch, wires=[self._spec(100.0, 97.46, 120.0, 97.46)]
        )
        assert result.get("success") is True
        assert result["deleted_count"] == 1

        sch2 = skip.Schematic(tmp_sch)
        assert len(list(sch2.wire)) == 0

    def test_delete_reverse_direction(self, tools, tmp_sch):
        """Wire stored as A→B should also be found when queried as B→A."""
        self._add_wire(tools, tmp_sch, 100.0, 97.46, 120.0, 97.46)
        result = self._call(
            tools, schematic_path=tmp_sch, wires=[self._spec(120.0, 97.46, 100.0, 97.46)]
        )
        assert result.get("success") is True
        assert result["deleted_count"] == 1

    def test_delete_one_of_two_wires(self, tools, tmp_sch):
        self._add_wire(tools, tmp_sch, 100.0, 97.46, 120.0, 97.46)
        self._add_wire(tools, tmp_sch, 100.0, 102.54, 120.0, 102.54)

        result = self._call(
            tools, schematic_path=tmp_sch, wires=[self._spec(100.0, 97.46, 120.0, 97.46)]
        )
        assert result.get("success") is True
        assert result["deleted_count"] == 1

        sch2 = skip.Schematic(tmp_sch)
        remaining = list(sch2.wire)
        assert len(remaining) == 1
        assert abs(remaining[0].start.value[1] - 102.54) < 0.01

    def test_delete_batch_two_wires(self, tools, tmp_sch):
        """Batch deletion removes two wires in a single call."""
        self._add_wire(tools, tmp_sch, 100.0, 97.46, 120.0, 97.46)
        self._add_wire(tools, tmp_sch, 100.0, 102.54, 120.0, 102.54)

        result = self._call(
            tools,
            schematic_path=tmp_sch,
            wires=[
                self._spec(100.0, 97.46, 120.0, 97.46),
                self._spec(100.0, 102.54, 120.0, 102.54),
            ],
        )
        assert result.get("success") is True
        assert result["deleted_count"] == 2
        assert "not_found" not in result

        sch2 = skip.Schematic(tmp_sch)
        assert len(list(sch2.wire)) == 0

    def test_batch_partial_match_reports_not_found(self, tools, tmp_sch):
        """Specs with no match are reported in not_found, matched ones are deleted."""
        self._add_wire(tools, tmp_sch, 100.0, 97.46, 120.0, 97.46)

        result = self._call(
            tools,
            schematic_path=tmp_sch,
            wires=[
                self._spec(100.0, 97.46, 120.0, 97.46),  # index 0 — exists
                self._spec(999.0, 999.0, 1000.0, 999.0),  # index 1 — does not exist
            ],
        )
        assert result.get("success") is True
        assert result["deleted_count"] == 1
        assert result.get("not_found") == [1]

        sch2 = skip.Schematic(tmp_sch)
        assert len(list(sch2.wire)) == 0

    def test_backup_created(self, tools, tmp_sch):
        self._add_wire(tools, tmp_sch, 100.0, 97.46, 120.0, 97.46)
        self._call(tools, schematic_path=tmp_sch, wires=[self._spec(100.0, 97.46, 120.0, 97.46)])
        assert os.path.exists(tmp_sch + ".bak")
