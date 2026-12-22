"""Plugin-orchestration tests for the editable placement plan tools."""

from __future__ import annotations

import json
import os
from pathlib import Path
import types
from unittest.mock import patch

import pytest

from kicad_plugin import llm_client
from kicad_plugin import project_state as pstate
from kicad_plugin.llm_client import LLMClient
from kicad_plugin.settings import DEFAULT_LLM_USER_AGENT
from kicad_plugin.tool_registry import TOOL_POLICIES

_STALE_MARKER = "⚠️ STALE"


def _make_client() -> LLMClient:
    settings = types.SimpleNamespace(
        llm_provider="openai",
        llm_api_key="sk-test",
        llm_user_agent=DEFAULT_LLM_USER_AGENT,
        llm_model="gpt-4o",
        llm_base_url="",
        llm_context_tokens=10_000,
        llm_compact_threshold=0.70,
        llm_compact_target_threshold=0.49,
        llm_keep_recent_turns=4,
        llm_supports_vision=False,
    )
    return LLMClient(settings, mcp_base_url="http://127.0.0.1:9999")


@pytest.fixture()
def placement_project(tmp_path: Path, monkeypatch) -> tuple[str, str]:
    board = tmp_path / "board.kicad_pcb"
    pro = tmp_path / "board.kicad_pro"
    board.write_text("(kicad_pcb)\n", encoding="utf-8")
    pro.write_text("{}\n", encoding="utf-8")
    state_file = tmp_path / "project_state.json"
    record = pstate.build_record(str(pro))
    assert record is not None
    assert pstate.write_state(str(state_file), record)
    monkeypatch.setenv(pstate.PROJECT_STATE_ENV, str(state_file))
    return str(board), str(pro)


def test_apply_policy_is_snapshot_dirty_with_path_arg() -> None:
    policy = TOOL_POLICIES["pcb_apply_placement_plan"]
    assert policy.kind == "file_mutation"
    assert policy.path_arg == "pcb_path"
    assert policy.auto_snapshot is True
    assert policy.mark_dirty is True
    assert policy.dry_run_arg is None

    plan_policy = TOOL_POLICIES["pcb_plan_placement"]
    assert plan_policy.kind == "query"
    assert plan_policy.auto_snapshot is False
    assert plan_policy.mark_dirty is False


def test_placement_plan_ripple_contract() -> None:
    assert llm_client.MUTATION_RIPPLES["pcb_apply_placement_plan"] == {
        "pcb_inventory",
        "pcb_placement",
    }
    assert "pcb_plan_placement" not in llm_client.MUTATION_RIPPLES
    assert (
        llm_client._extract_file_path({"plan_id": "plan-1", "pcb_path": "/x/board.kicad_pcb"})
        == "/x/board.kicad_pcb"
    )


def test_apply_orchestration_snapshots_marks_dirty_and_reloads(
    placement_project: tuple[str, str],
) -> None:
    board, pro = placement_project
    client = _make_client()
    state = llm_client._ToolExecutionState()

    with patch("kicad_plugin.llm_client.call_mcp_tool") as mock_call:
        mock_call.side_effect = [
            {"success": True},  # save_document
            {"success": True, "version_id": "v1"},  # save_project_version
            {"success": True, "applied_count": 1, "dry_run": False},
        ]
        result = client._execute_tool_with_policy(
            "pcb_apply_placement_plan",
            {"plan_id": "plan-1", "pcb_path": board},
            state,
            None,
        )

        assert result["success"] is True
        assert [call.args[1] for call in mock_call.call_args_list] == [
            "save_document",
            "save_project_version",
            "pcb_apply_placement_plan",
        ]
        assert state.dirty_paths == {board}
        assert (pro, os.path.abspath(board)) in state.snapshotted_paths

        mock_call.reset_mock()
        mock_call.side_effect = [{"success": True}]
        warning = client._auto_reload_modified_files(state, None)

    assert warning is None
    assert mock_call.call_count == 1
    assert mock_call.call_args.args[1] == "reload_kicad"
    assert mock_call.call_args.args[2] == {"paths": [board]}
    assert state.dirty_paths == set()


def _history_query_then_call(query_args: dict, mutation_name: str, mutation_args: dict):
    def tool_call(call_id: str, name: str, args: dict) -> dict:
        return {
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }

    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [tool_call("q1", "score_placement", query_args)],
        },
        {"role": "tool", "tool_call_id": "q1", "content": '{"objective": 1.0}'},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [tool_call("m1", mutation_name, mutation_args)],
        },
        {"role": "tool", "tool_call_id": "m1", "content": "{}"},
    ]


def test_plan_call_does_not_mark_earlier_query_stale() -> None:
    board = "/x/board.kicad_pcb"
    client = _make_client()
    client._history = _history_query_then_call(
        {"pcb_path": board},
        "pcb_plan_placement",
        {"pcb_path": board, "iterations": 5},
    )

    client._annotate_stale_queries()

    query_result = next(m for m in client._history if m.get("tool_call_id") == "q1")
    assert not query_result["content"].startswith(_STALE_MARKER)


def test_apply_call_marks_earlier_query_stale() -> None:
    board = "/x/board.kicad_pcb"
    client = _make_client()
    client._history = _history_query_then_call(
        {"pcb_path": board},
        "pcb_apply_placement_plan",
        {"plan_id": "plan-1", "pcb_path": board},
    )

    client._annotate_stale_queries()

    query_result = next(m for m in client._history if m.get("tool_call_id") == "q1")
    assert query_result["content"].startswith(_STALE_MARKER)
