"""Tests for ``kcaa/tools/pcb_stackup_tools.py`` and the stackup closed loop."""

import asyncio
from pathlib import Path

import pytest

from kcaa.router.length import PS_PER_MM, read_stackup
from kcaa.router.path_postprocess import emit_segment_nodes
from kcaa.tools.pcb_impedance_tools import register_pcb_impedance_tools
from kcaa.tools.pcb_length_tools import register_pcb_length_tools
from kcaa.tools.pcb_stackup_tools import register_pcb_stackup_tools
from kicad_plugin import llm_client
from kicad_plugin.tool_registry import TOOL_POLICIES
from tests.unit.router.test_length import _STACKUP, _append, _segment, _two_pad_board


class _MockMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def stackup_tools():
    mock = _MockMCP()
    register_pcb_stackup_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def length_tools():
    mock = _MockMCP()
    register_pcb_length_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def impedance_tools():
    mock = _MockMCP()
    register_pcb_impedance_tools(mock)
    return mock.tools


def _routed_board(tmp_path):
    """Two-pad N1 board with a 10 mm F.Cu segment and a declared stackup."""
    path = _two_pad_board(tmp_path, stackup=_STACKUP, name="routed")
    _append(path, emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0)]))
    return path


def _length_report(tools, path):
    return tools["pcb_get_length_report"](
        pcb_path=path,
        ctx=None,
        scope="net",
        names=["N1"],
        options={"per_layer": True},
    )


def _impedance(tools, path):
    return asyncio.run(tools["pcb_get_impedance"](path, "F.Cu", net="N1"))


def test_tool_is_registered_with_a_file_mutation_policy(stackup_tools):
    assert "set_stackup_layer" in stackup_tools

    policy = TOOL_POLICIES["set_stackup_layer"]
    assert policy.kind == "file_mutation"
    assert policy.path_arg == "pcb_path"
    assert policy.auto_snapshot is True
    assert policy.mark_dirty is True


def test_every_board_writer_policy_snapshots_and_marks_dirty():
    board_writers = {
        name: policy
        for name, policy in TOOL_POLICIES.items()
        if policy.kind == "file_mutation" and policy.path_arg == "pcb_path"
    }
    assert board_writers
    missing = [
        name
        for name, policy in board_writers.items()
        if not (policy.auto_snapshot and policy.mark_dirty)
    ]
    assert not missing, f"board writers without snapshot/dirty flags: {missing}"


def test_tool_is_declared_in_the_routing_skill():
    skill = Path(llm_client.__file__).resolve().parent / "skills" / "pcb-routing.md"
    meta = llm_client._parse_skill_front_matter(skill.read_text(encoding="utf-8"))

    assert "set_stackup_layer" in (meta.get("tools") or [])


def test_tool_writes_and_returns_the_structured_result(stackup_tools, tmp_path):
    path = _routed_board(tmp_path)

    result = stackup_tools["set_stackup_layer"](
        path, "dielectric 1", thickness_mm=1.0, epsilon_r=4.7
    )

    assert "error" not in result
    assert result["pcb_path"] == path
    assert result["backup_path"] == path + ".bak"
    assert result["layer_name"] == "dielectric 1"
    assert result["changed"] is True
    assert result["thickness_mm"] == pytest.approx(1.0)
    assert result["epsilon_r"] == pytest.approx(4.7)
    assert result["board_thickness_mm"] == pytest.approx(1.07)
    assert result["thickness_source"] == "stackup"


def test_tool_refuses_a_call_with_neither_field(stackup_tools, tmp_path):
    path = _routed_board(tmp_path)
    before = Path(path).read_bytes()

    result = stackup_tools["set_stackup_layer"](path, "dielectric 1")

    assert "error" in result
    assert "at least one" in result["error"]
    assert Path(path).read_bytes() == before


def test_er_edit_changes_the_length_report_delay(length_tools, stackup_tools, tmp_path):
    path = _routed_board(tmp_path)
    before = _length_report(length_tools, path)
    before_layer = next(row for row in before["nets"][0]["per_layer"] if row["layer"] == "F.Cu")
    assert before_layer["delay_ps"] == pytest.approx(PS_PER_MM * 10.0 * (4.2**0.5), abs=1e-6)

    written = stackup_tools["set_stackup_layer"](path, "dielectric 1", epsilon_r=6.0)

    assert "error" not in written
    after = _length_report(length_tools, path)
    after_layer = next(row for row in after["nets"][0]["per_layer"] if row["layer"] == "F.Cu")
    assert after_layer["length_mm"] == pytest.approx(before_layer["length_mm"])
    assert after_layer["delay_ps"] == pytest.approx(PS_PER_MM * 10.0 * (6.0**0.5), abs=1e-6)
    assert after_layer["delay_ps"] > before_layer["delay_ps"]
    assert after["stackup"]["layer_eps_r"]["F.Cu"] == pytest.approx(6.0)
    assert after["stackup"]["thickness_mm"] == pytest.approx(1.6)


def test_thickness_edit_changes_the_impedance(
    length_tools, impedance_tools, stackup_tools, tmp_path
):
    path = _routed_board(tmp_path)
    before = _impedance(impedance_tools, path)
    assert before["success"] is True
    assert before["geometry"]["h_mm"] == pytest.approx(1.53)

    written = stackup_tools["set_stackup_layer"](path, "dielectric 1", thickness_mm=0.8)

    assert "error" not in written
    after = _impedance(impedance_tools, path)
    assert after["success"] is True
    assert after["geometry"]["h_mm"] == pytest.approx(0.8)
    assert after["z0_ohm"] < before["z0_ohm"]
    assert abs(after["z0_ohm"] - before["z0_ohm"]) > 1.0

    reported = read_stackup(path)
    assert reported["thickness_mm"] == pytest.approx(0.87)
    assert reported["thickness_source"] == "stackup"


def test_board_layer_count_tool_has_dry_run_mutation_policy(stackup_tools):
    assert "set_board_layer_count" in stackup_tools

    policy = TOOL_POLICIES["set_board_layer_count"]
    assert policy.kind == "file_mutation"
    assert policy.path_arg == "pcb_path"
    assert policy.auto_snapshot is True
    assert policy.mark_dirty is True
    assert policy.dry_run_arg == "dry_run"


def test_board_layer_count_tool_is_declared_in_the_routing_skill():
    skill = Path(llm_client.__file__).resolve().parent / "skills" / "pcb-routing.md"
    meta = llm_client._parse_skill_front_matter(skill.read_text(encoding="utf-8"))

    assert "set_board_layer_count" in (meta.get("tools") or [])


def test_board_layer_count_tool_dry_run_is_the_default(stackup_tools, tmp_path):
    path = _routed_board(tmp_path)
    before = Path(path).read_bytes()
    backup = Path(path + ".bak")
    backup.write_bytes(b"sentinel")

    result = stackup_tools["set_board_layer_count"](path, 4)

    assert result["success"] is True
    assert result["changed"] is True
    assert result["dry_run"] is True
    assert result["backup"] is None
    assert [layer["name"] for layer in result["layers"]] == [
        "F.Cu",
        "In1.Cu",
        "In2.Cu",
        "B.Cu",
    ]
    assert Path(path).read_bytes() == before
    assert backup.read_bytes() == b"sentinel"


def test_board_layer_count_tool_writes_and_updates_stackup(stackup_tools, tmp_path):
    path = _routed_board(tmp_path)

    result = stackup_tools["set_board_layer_count"](
        path, 6, dielectric_thickness_mm=0.2, epsilon_r=4.4, dry_run=False
    )

    assert result["success"] is True
    assert result["changed"] is True
    assert result["dry_run"] is False
    assert result["backup"] == path + ".bak"
    assert result["errors"] == []
    assert [layer["name"] for layer in result["layers"]] == [
        "F.Cu",
        "In1.Cu",
        "In2.Cu",
        "In3.Cu",
        "In4.Cu",
        "B.Cu",
    ]
    reported = read_stackup(path)
    copper = [item for item in reported["layers"] if item["kind"] == "copper"]
    assert [item["name"] for item in copper] == [
        "F.Cu",
        "In1.Cu",
        "In2.Cu",
        "In3.Cu",
        "In4.Cu",
        "B.Cu",
    ]
    dielectrics = [item for item in reported["layers"] if item["kind"] in ("core", "prepreg")]
    assert len(dielectrics) == 5
    assert all(item["thickness_mm"] == pytest.approx(0.2) for item in dielectrics)
    assert all(item["epsilon_r"] == pytest.approx(4.4) for item in dielectrics)


def test_board_layer_count_tool_refuses_invalid_count_without_writing(stackup_tools, tmp_path):
    path = _routed_board(tmp_path)
    before = Path(path).read_bytes()
    backup = Path(path + ".bak")
    backup.write_bytes(b"sentinel")

    result = stackup_tools["set_board_layer_count"](path, 3, dry_run=False)

    assert result["success"] is False
    assert result["changed"] is False
    assert result["errors"]
    assert Path(path).read_bytes() == before
    assert backup.read_bytes() == b"sentinel"


def test_board_layer_count_tool_refuses_removing_used_layer(stackup_tools, tmp_path):
    path = _routed_board(tmp_path)
    assert stackup_tools["set_board_layer_count"](path, 4, dry_run=False)["success"]
    _append(path, emit_segment_nodes([_segment(0.0, 0.0, 5.0, 0.0, layer="In1.Cu")]))
    before = Path(path).read_bytes()

    result = stackup_tools["set_board_layer_count"](path, 2, dry_run=False)

    assert result["success"] is False
    assert result["changed"] is False
    assert result["conflicts"]
    assert any(item["layer"] == "In1.Cu" for item in result["conflicts"])
    assert Path(path).read_bytes() == before
