"""Unit tests for schematic symbol group CRUD helpers.

Tests use the fixture derived from tools_test.kicad_sch (R1-R7, C1).

Tools tested:
  1. assign_symbols_to_group
  2. list_symbol_groups
  3. get_symbol_group
"""

import asyncio
import os
import shutil

import pytest

from kcaa.tools.schematic_group_tools import (
    _GROUP_PROPERTY,
    _find_anchor,
    _get_group_members,
    _get_sym_at,
    _get_sym_property,
    _iter_symbols,
)
from kcaa.utils.skip_compat import safe_schematic

FIXTURE_SCH = os.path.join(os.path.dirname(__file__), "fixtures", "tools_test.kicad_sch")
_PLACED_REFS = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "C1")
_TEST_GROUP = "test_power"


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.schematic_group_tools import register_schematic_group_tools

    mock = _MockMCP()
    register_schematic_group_tools(mock)
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def sch_data():
    return safe_schematic(FIXTURE_SCH)


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


@pytest.fixture
def sch_copy(tmp_path):
    dest = tmp_path / "test.kicad_sch"
    shutil.copy(FIXTURE_SCH, dest)
    return str(dest)


@pytest.fixture
def sch_with_group(sch_copy, tools):
    result = _run(tools["assign_symbols_to_group"](sch_copy, ["R1", "R2", "R3", "R4"], _TEST_GROUP))
    assert "error" not in result, f"assign failed: {result.get('error')}"
    return sch_copy


class TestPropertyHelpers:
    def test_get_existing_property(self, sch_data):
        for sym in _iter_symbols(sch_data):
            if _get_sym_property(sym, "Reference") == "R1":
                assert _get_sym_property(sym, "Value") == "R_Small"
                return
        pytest.fail("R1 not found in fixture")

    def test_get_nonexistent_property(self, sch_data):
        for sym in _iter_symbols(sch_data):
            if _get_sym_property(sym, "Reference") == "R1":
                assert _get_sym_property(sym, "nonexistent_prop") is None
                return
        pytest.fail("R1 not found in fixture")

    def test_set_and_delete_property(self, sch_copy, tools):
        result = _run(tools["assign_symbols_to_group"](sch_copy, ["R1"], "temp_group"))
        assert "error" not in result
        assert result["assigned"] == ["R1"]

        sch = safe_schematic(sch_copy)
        found = False
        for sym in _iter_symbols(sch):
            if _get_sym_property(sym, "Reference") == "R1":
                assert _get_sym_property(sym, _GROUP_PROPERTY) == "temp_group"
                found = True
        assert found

        result2 = _run(tools["assign_symbols_to_group"](sch_copy, ["R1"], ""))
        assert "error" not in result2
        assert result2["group_name"] == "(unassigned)"

        sch2 = safe_schematic(sch_copy)
        for sym in _iter_symbols(sch2):
            if _get_sym_property(sym, "Reference") == "R1":
                assert _get_sym_property(sym, _GROUP_PROPERTY) is None
                return
        pytest.fail("R1 not found")


class TestSymbolInfo:
    def test_get_sym_at_returns_expected_position(self, sch_data):
        for sym in _iter_symbols(sch_data):
            if _get_sym_property(sym, "Reference") == "R1":
                x, y, rot = _get_sym_at(sym)
                assert x == pytest.approx(161.29, abs=0.1)
                assert y == pytest.approx(105.41, abs=0.1)
                assert rot == 0.0
                return
        pytest.fail("R1 not found")

    def test_find_anchor_prefers_highest_pin_count_then_reference(self):
        members = [
            {"reference": "C1", "pin_count": 2},
            {"reference": "R2", "pin_count": 2},
            {"reference": "R1", "pin_count": 4},
        ]
        assert _find_anchor(members)["reference"] == "R1"
        assert _find_anchor([]) is None


class TestAssignListGet:
    def test_assigns_symbols_and_returns_expected_fields(self, tools, sch_copy):
        result = _run(tools["assign_symbols_to_group"](sch_copy, ["R1", "R2", "R3"], _TEST_GROUP))
        assert "error" not in result
        assert result["group_name"] == _TEST_GROUP
        assert sorted(result["assigned"]) == ["R1", "R2", "R3"]
        assert result["not_found"] == []
        assert os.path.exists(result["backup_path"])

    def test_reports_not_found(self, tools, sch_copy):
        result = _run(
            tools["assign_symbols_to_group"](sch_copy, ["R1", "NONEXISTENT"], _TEST_GROUP)
        )
        assert "error" not in result
        assert result["assigned"] == ["R1"]
        assert result["not_found"] == ["NONEXISTENT"]

    def test_all_not_found_returns_error(self, tools, sch_copy):
        result = _run(tools["assign_symbols_to_group"](sch_copy, ["XXX", "YYY"], _TEST_GROUP))
        assert "error" in result
        assert result["not_found"] == ["XXX", "YYY"]

    def test_remove_from_group_with_empty_name(self, tools, sch_with_group):
        result = _run(tools["assign_symbols_to_group"](sch_with_group, ["R1"], ""))
        assert "error" not in result
        assert result["group_name"] == "(unassigned)"
        assert result["assigned"] == ["R1"]

    def test_reassign_to_different_group(self, tools, sch_with_group):
        result = _run(tools["assign_symbols_to_group"](sch_with_group, ["R1", "R2"], "other_group"))
        assert "error" not in result
        assert sorted(result["assigned"]) == ["R1", "R2"]

    def test_rejects_non_sch_file(self, tools):
        result = _run(tools["assign_symbols_to_group"]("/tmp/test.txt", ["R1"], _TEST_GROUP))
        assert "error" in result
        assert ".kicad_sch" in result["error"]

    def test_list_empty_no_groups(self, tools, sch_copy):
        result = _run(tools["list_symbol_groups"](sch_copy))
        assert "error" not in result
        assert result["group_count"] == 0
        assert result["ungrouped_count"] == len(_PLACED_REFS)
        assert result["groups"] == []

    def test_lists_groups_after_assign(self, tools, sch_with_group):
        result = _run(tools["list_symbol_groups"](sch_with_group))
        assert result["group_count"] == 1
        group = result["groups"][0]
        assert group["group_name"] == _TEST_GROUP
        assert group["member_count"] == 4
        assert sorted(group["members"]) == ["R1", "R2", "R3", "R4"]
        assert group["anchor_ref"] in ("R1", "R2", "R3", "R4")
        assert result["ungrouped_count"] == 4

    def test_multiple_groups(self, tools, sch_copy):
        _run(tools["assign_symbols_to_group"](sch_copy, ["R1", "R2"], "group_a"))
        _run(tools["assign_symbols_to_group"](sch_copy, ["R3", "R4"], "group_b"))
        result = _run(tools["list_symbol_groups"](sch_copy))
        assert result["group_count"] == 2
        assert {g["group_name"] for g in result["groups"]} == {"group_a", "group_b"}

    def test_get_returns_member_details(self, tools, sch_with_group):
        result = _run(tools["get_symbol_group"](sch_with_group, _TEST_GROUP))
        assert "error" not in result
        assert result["group_name"] == _TEST_GROUP
        assert result["member_count"] == 4
        assert {m["reference"] for m in result["members"]} == {"R1", "R2", "R3", "R4"}
        for member in result["members"]:
            assert {"x", "y", "rotation", "pin_count"} <= set(member)
        assert result["anchor_ref"] in ("R1", "R2", "R3", "R4")

    def test_unknown_group_returns_error(self, tools, sch_copy):
        result = _run(tools["get_symbol_group"](sch_copy, "nonexistent"))
        assert "error" in result
        assert "nonexistent" in result["error"]

    def test_get_group_members_helper(self, sch_data):
        members = _get_group_members(sch_data, FIXTURE_SCH, "does-not-exist")
        assert members == []
