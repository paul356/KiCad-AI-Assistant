"""Tests for the B3 placement gate MCP tool and its plugin wiring."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from kcaa.server import create_server


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _registered_tools() -> dict:
    from kcaa.tools.placement_gate_tools import register_placement_gate_tools

    mock = _MockMCP()
    register_placement_gate_tools(mock)
    return mock.tools


@pytest.fixture(autouse=True)
def _clear_profile_env(monkeypatch):
    monkeypatch.delenv("KICAD_MCP_PROFILE", raising=False)


def test_tool_registered_and_profile_counts():
    tools = _registered_tools()
    assert "run_placement_gate" in tools
    docstring = tools["run_placement_gate"].__doc__ or ""
    normalized_docstring = " ".join(docstring.lower().split())
    first_line = next(line.strip() for line in docstring.splitlines() if line.strip())
    assert len(first_line) <= 100
    for checklist_id in (
        "R-ROUTE",
        "R-ESCAPE",
        "R-PDN",
        "R-HS",
        "R-THERMAL",
        "R-ASSEMBLY",
    ):
        assert checklist_id in docstring
    for needle in (
        "evidence",
        "insufficient-evidence",
        "no human review",
        "escalation",
        "project-version",
        "threshold_set_file",
    ):
        assert needle.lower() in normalized_docstring


def test_plugin_and_full_profiles_expose_run_placement_gate():
    plugin_tools = {tool.name for tool in asyncio.run(create_server(profile="plugin").list_tools())}
    full_tools = {tool.name for tool in asyncio.run(create_server(profile="full").list_tools())}
    assert "run_placement_gate" in plugin_tools
    assert "run_placement_gate" in full_tools


def test_tool_policy_registry_entry():
    from kicad_plugin.tool_registry import TOOL_POLICIES

    policy = TOOL_POLICIES["run_placement_gate"]
    assert policy.kind == "versioning"
    assert policy.path_arg == "project_file"
    assert policy.track_snapshot is True
    assert policy.dry_run_arg is None


def test_pcb_placement_skill_declares_and_guides_gate():
    from kicad_plugin import llm_client

    skill_path = Path(llm_client.__file__).resolve().parent / "skills" / "pcb_placement.md"
    text = skill_path.read_text(encoding="utf-8")
    meta = llm_client._parse_skill_front_matter(text)
    assert "run_placement_gate" in (meta.get("tools") or [])
    body = text.split("---", 2)[-1]
    for needle in (
        "run_placement_gate",
        "R-ROUTE",
        "R-ESCAPE",
        "R-PDN",
        "R-HS",
        "R-THERMAL",
        "R-ASSEMBLY",
        "evidence",
        "overall_verdict",
        "threshold_set_file",
        "insufficient-evidence",
        "no human review",
    ):
        assert needle in body


def test_run_placement_gate_loads_threshold_file_and_forwards_arguments(tmp_path, monkeypatch):
    from kcaa.tools import placement_gate_tools

    captured: dict = {}

    async def fake_run_gate(pcb_path: str, **kwargs):
        captured["pcb_path"] = pcb_path
        captured.update(kwargs)
        return {"overall_verdict": "pass", "deterministic_prechecks": {}}

    monkeypatch.setattr(placement_gate_tools, "run_gate", fake_run_gate)
    threshold_file = tmp_path / "thresholds.json"
    threshold_payload = {
        "schema_version": "b2-threshold-record-v1",
        "classes": {"A": {"metrics": {}}},
    }
    threshold_file.write_text(json.dumps(threshold_payload), encoding="utf-8")

    tools = _registered_tools()
    items = [{"id": "R-ROUTE", "verdict": "pass", "evidence": []}]
    result = asyncio.run(
        tools["run_placement_gate"](
            "board.kicad_pcb",
            items=items,
            project_file="board.kicad_pro",
            corpus_class="A",
            threshold_set_file=str(threshold_file),
            corpus_identity={"board_file": "boards-current/a.kicad_pcb"},
            persist=False,
        )
    )
    assert result["overall_verdict"] == "pass"
    assert captured["pcb_path"] == "board.kicad_pcb"
    assert captured["items"] == items
    assert captured["project_file"] == "board.kicad_pro"
    assert captured["corpus_class"] == "A"
    assert captured["threshold_set"] == threshold_payload
    assert captured["corpus_identity"] == {"board_file": "boards-current/a.kicad_pcb"}
    assert captured["persist"] is False


def test_run_placement_gate_returns_error_for_missing_threshold_file(tmp_path):
    tools = _registered_tools()
    result = asyncio.run(
        tools["run_placement_gate"](
            "board.kicad_pcb",
            threshold_set_file=str(tmp_path / "missing.json"),
            persist=False,
        )
    )
    assert "error" in result


def test_run_placement_gate_returns_error_when_gate_rejects_persist(tmp_path, monkeypatch):
    from kcaa.tools import placement_gate_tools

    async def fake_run_gate(pcb_path: str, **kwargs):
        raise ValueError("project file required")

    monkeypatch.setattr(placement_gate_tools, "run_gate", fake_run_gate)
    tools = _registered_tools()
    result = asyncio.run(tools["run_placement_gate"]("board.kicad_pcb"))
    assert result == {"error": "project file required"}
