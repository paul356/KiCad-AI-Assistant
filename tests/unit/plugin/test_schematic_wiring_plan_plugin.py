"""Plugin orchestration contract for the wiring plan/apply tools."""

from __future__ import annotations

from kicad_plugin import llm_client
from kicad_plugin.tool_registry import TOOL_POLICIES


def test_wiring_plan_apply_policy_contract() -> None:
    plan_policy = TOOL_POLICIES["schematic_plan_wiring"]
    assert plan_policy.kind == "query"
    assert plan_policy.auto_snapshot is False
    assert plan_policy.mark_dirty is False

    apply_policy = TOOL_POLICIES["schematic_apply_wiring_plan"]
    assert apply_policy.kind == "file_mutation"
    assert apply_policy.path_arg == "schematic_path"
    assert apply_policy.auto_snapshot is True
    assert apply_policy.mark_dirty is True

    assert "connect_pins_with_wire" not in TOOL_POLICIES
    assert "connect_points_with_wire" not in TOOL_POLICIES


def test_wiring_ripple_and_query_category_contract() -> None:
    assert llm_client.MUTATION_RIPPLES["schematic_apply_wiring_plan"] == {
        "netlist",
        "labels",
    }
    assert "schematic_plan_wiring" not in llm_client.MUTATION_RIPPLES
    assert llm_client.QUERY_CATEGORY["schematic_plan_wiring"] == "netlist"
    assert "connect_points_with_wire" not in llm_client.MUTATION_RIPPLES
    assert "connect_pins_with_wire" not in llm_client.MUTATION_RIPPLES
