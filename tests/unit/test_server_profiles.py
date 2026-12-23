"""Server profile tool-set tests.

Pins which tools each server profile exposes: the plugin profile
(``KICAD_MCP_PROFILE=plugin``, used by the KiCad plugin) must include the
``get_project_structure`` query tool the LLM uses to plan cross-file
operations and the ``create_project`` skeleton writer, while the
full-profile management tools (``list_projects`` / ``open_project``) stay
out of it. Tools are the only MCP primitive either profile advertises;
prompts, resources and resource templates are gone.
"""

import asyncio
from pathlib import Path
import re

import pytest

from kcaa.server import ServerProfile, create_server

README_PATH = Path(__file__).resolve().parents[2] / "kicad_plugin" / "README.md"


def _tool_names(profile: ServerProfile) -> set[str]:
    return {tool.name for tool in asyncio.run(create_server(profile=profile).list_tools())}


@pytest.fixture(autouse=True)
def _clear_profile_env(monkeypatch):
    """The suite must not inherit a KICAD_MCP_PROFILE override."""
    monkeypatch.delenv("KICAD_MCP_PROFILE", raising=False)


def test_plugin_profile_exposes_project_creation_and_structure():
    server = create_server("plugin")
    names = {tool.name for tool in asyncio.run(server.list_tools())}
    assert "get_project_structure" in names
    assert "create_project" in names
    assert "list_projects" not in names
    assert "open_project" not in names
    assert asyncio.run(server.list_prompts()) == []
    assert asyncio.run(server.list_resources()) == []
    assert asyncio.run(server.list_resource_templates()) == []


def test_plugin_tool_count_matches_readme():
    """The README's advertised plugin total must match the real tool set."""
    readme = README_PATH.read_text()
    documented = {int(count) for count in re.findall(r"(\d+) tools(?: in total|;)", readme)}
    assert documented == {len(_tool_names("plugin"))}


def test_readme_milestone_one_count_matches_its_bullets():
    """The README's milestone-1 total must match the listed tool names."""
    readme = README_PATH.read_text()
    milestone = readme.split("## Available Tools (Milestone 1)", 1)[1]
    milestone = milestone.split("\n## ", 1)[0]

    advertised = re.search(r"The (\d+) tools below", milestone)
    assert advertised is not None

    listed = 0
    for line in milestone.splitlines():
        if not line.startswith("- **"):
            continue
        listed += len(re.findall(r"`[^`]+`", line))
        more = re.search(r"\+ (\d+) more", line)
        if more is not None:
            listed += int(more.group(1))
    assert listed == int(advertised.group(1))


def test_full_profile_registers_all_project_tools():
    names = _tool_names("full")
    for tool in ("get_project_structure", "list_projects", "open_project", "create_project"):
        assert tool in names


def test_full_profile_advertises_tools_without_prompts_or_resources():
    server = create_server("full")
    assert asyncio.run(server.list_prompts()) == []
    assert asyncio.run(server.list_resources()) == []
    assert asyncio.run(server.list_resource_templates()) == []

    full_names = {tool.name for tool in asyncio.run(server.list_tools())}
    plugin_names = _tool_names("plugin")
    # The full profile keeps every plugin tool and adds the management tools
    # the existing profile comparison leaves out of the plugin.
    assert plugin_names < full_names
    assert {"list_projects", "open_project"} <= full_names - plugin_names


def test_plugin_profile_exposes_file_only_analysis_and_validation_tools():
    """File-only tools without kicad-cli dependency belong to the plugin profile."""
    names = _tool_names("plugin")
    assert "validate_project" in names
    assert "identify_circuit_patterns" in names
    assert len(names) == 161
    # kicad-cli-dependent wiring review stays out of the plugin profile.
    assert "schematic_review_placement" in names
    assert "schematic_review_wiring" not in names
    # kicad-cli / KiCad-Python dependent tools stay out of the plugin profile.
    for tool in (
        "analyze_bom",
        "export_bom_csv",
        "generate_pcb_thumbnail",
        "list_projects",
        "open_project",
    ):
        assert tool not in names


def test_full_profile_tool_set_is_plugin_plus_kicad_cli_dependent_tools():
    """The full profile equals the plugin set plus the documented extras."""
    plugin_names = _tool_names("plugin")
    full_names = _tool_names("full")
    assert len(full_names) == 167
    assert full_names - plugin_names == {
        "analyze_bom",
        "export_bom_csv",
        "generate_pcb_thumbnail",
        "list_projects",
        "open_project",
        "schematic_review_wiring",
    }
