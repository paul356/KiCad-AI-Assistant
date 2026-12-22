"""Issue #208 + #438: bidirectional coverage between the MCP plugin tool
registry and the skill frontmatter ``tools:`` declarations.

The contract runs in both directions:

* declared ⊆ registry — every ``tools:`` entry in kicad_plugin/skills/*.md
  names a tool that exists in the plugin registry (no ghost names);
* registry ⊆ declared ∪ exempt — every registry tool is advertised by at
  least one skill, or listed in ``_EXEMPT_TOOLS`` with a reason.

The auto-inject mapping is author-declared and may drift; these tests pin the
declared names to the actual registry so a misspelled, renamed or silently
unadvertised tool is caught at authoring time (fix the frontmatter, never the
test).  An exemption is deliberate, tracked debt: it carries a category from
``_ALLOWED_EXEMPT_CATEGORIES`` (``mcp_only`` / ``internal`` / ``deferred``)
plus a concrete, verifiable reason, must still name a live registry tool,
must not already be declared by a skill, and the auto-placement tools
exposed in #438 are never exempt.

The registry is read dynamically (never a hard-coded count), so tools added
by later changes fail the reverse direction until a skill declares them or an
explicit exemption covers them.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil

import pytest

from kcaa.server import create_server
from kicad_plugin import llm_client

_SKILLS_DIR = Path(llm_client.__file__).resolve().parent / "skills"

#: Tool names exposed by #438 that must stay declared, never exempt.
_AUTO_PLACEMENT_TOOLS = frozenset(
    {
        "cancel_placement_job",
        "find_free_pcb_area",
        "get_placement_job_status",
        "pcb_apply_placement_plan",
        "pcb_plan_placement",
        "score_placement",
        "start_placement_job",
        "suggest_placement_order",
    }
)

#: Allowed exemption categories (中文对照):
#:   mcp_only — 仅 MCP 侧使用: harness/panel-driven; the system prompt forbids
#:              the model from calling it on its own.
#:   internal — 内部工具: skill-system bootstrap, not part of a design workflow.
#:   deferred — 待后续单暴露: pending a dedicated exposure.
_ALLOWED_EXEMPT_CATEGORIES = frozenset({"mcp_only", "internal", "deferred"})

#: Reasons that say nothing about why a tool is exempt.
_PLACEHOLDER_REASONS = frozenset(
    {
        "todo",
        "tbd",
        "fixme",
        "n/a",
        "na",
        "none",
        "-",
        "--",
        "...",
        "placeholder",
        "reason",
        "pending",
    }
)

#: A reason must be a sentence a reviewer can verify, not a label.
_MIN_REASON_LEN = 20

#: Registry tools deliberately left out of the skill frontmatter for now,
#: mapped to ``(category, reason)``.  Every entry needs a category from
#: ``_ALLOWED_EXEMPT_CATEGORIES`` and a concrete reason; a tool that gets
#: declared must leave this table in the same change.
_EXEMPT_TOOLS: dict[str, tuple[str, str]] = {
    # internal (5): skill-system bootstrap tools.
    "add_skill": (
        "internal",
        "Skill-catalogue meta tool (creates a skill file); exposed through the system prompt, not a board task workflow.",
    ),
    "append_to_skill": (
        "internal",
        "Skill-catalogue meta tool (appends to a skill body); exposed through the system prompt, not a board task workflow.",
    ),
    "delete_skill": (
        "internal",
        "Skill-catalogue meta tool (soft-deletes a skill file); exposed through the system prompt, not a board task workflow.",
    ),
    "get_skill": (
        "internal",
        "Skill-catalogue meta tool (loads a skill body on demand); exposed through the system prompt, not a board task workflow.",
    ),
    "list_skills": (
        "internal",
        "Skill-catalogue meta tool (lists available skills); exposed through the system prompt, not a board task workflow.",
    ),
    # mcp_only (5): panel/harness-driven operations the model must not call.
    "check_kicad_ipc_connection": (
        "mcp_only",
        "KiCad application/IPC diagnostic (probes whether the kipy socket is open); the system prompt says 'Unless asked, never call check_kicad_ipc_connection'.",
    ),
    "reload_kicad": (
        "mcp_only",
        "KiCad application/IPC operation (reloads documents in the running GUI); the system prompt says 'Unless asked, never call reload_kicad'.",
    ),
    "save_document": (
        "mcp_only",
        "KiCad application/IPC operation (saves the open PCB in the running GUI); the system prompt says 'Unless asked, never call save_document'.",
    ),
    "update_pcb_from_schematic": (
        "mcp_only",
        "MCP-side only: registered as ipc_action and triggers the GUI 'Update PCB from Schematic' dialog; sync footprints with explicit tools (add_footprints_to_pcb) instead.",
    ),
    "save_project_version": (
        "mcp_only",
        "MCP-side only: the system prompt says 'Unless asked, never call save_project_version'; version snapshots are panel-driven.",
    ),
    # deferred (31): pending a dedicated exposure.
    "get_project_structure": (
        "deferred",
        "Pending a dedicated exposure (project/version management); #438 covers placement and impedance only.",
    ),
    "list_project_versions": (
        "deferred",
        "Pending a dedicated exposure (project/version management: saved archives); #438 covers placement and impedance only.",
    ),
    "restore_project_version": (
        "deferred",
        "Pending a dedicated exposure (project/version management: snapshot restore); #438 covers placement and impedance only.",
    ),
    "add_no_connect": (
        "deferred",
        "Pending a dedicated exposure (schematic wiring: no-connect flags); #438 covers placement and impedance only.",
    ),
    "remove_no_connect": (
        "deferred",
        "Pending a dedicated exposure (schematic wiring: no-connect flags); #438 covers placement and impedance only.",
    ),
    "list_no_connects": (
        "deferred",
        "Pending a dedicated exposure (schematic wiring: no-connect flags); #438 covers placement and impedance only.",
    ),
    "delete_junctions_from_schematic": (
        "deferred",
        "Pending a dedicated exposure (schematic wiring: junction cleanup); #438 covers placement and impedance only.",
    ),
    "prune_orphan_junctions": (
        "deferred",
        "Pending a dedicated exposure (schematic wiring: orphan junction cleanup); #438 covers placement and impedance only.",
    ),
    "find_component_connections": (
        "deferred",
        "Pending a dedicated exposure (schematic wiring: component connectivity); #438 covers placement and impedance only.",
    ),
    "remove_symbol_from_schematic": (
        "deferred",
        "Pending a dedicated exposure (schematic wiring: symbol removal); #438 covers placement and impedance only.",
    ),
    "add_symbols_to_library": (
        "deferred",
        "Pending a dedicated exposure (symbol authoring/library: copy from schematic cache); #438 covers placement and impedance only.",
    ),
    "create_symbol": (
        "deferred",
        "Pending a dedicated exposure (symbol authoring/library: new symbol definition); #438 covers placement and impedance only.",
    ),
    "create_symbol_library": (
        "deferred",
        "Pending a dedicated exposure (symbol authoring/library: library creation); #438 covers placement and impedance only.",
    ),
    "delete_symbol_library": (
        "deferred",
        "Pending a dedicated exposure (symbol authoring/library: empty library deletion); #438 covers placement and impedance only.",
    ),
    "find_symbols_not_in_libraries": (
        "deferred",
        "Pending a dedicated exposure (symbol authoring/library: missing symbols); #438 covers placement and impedance only.",
    ),
    "remove_symbols_from_library": (
        "deferred",
        "Pending a dedicated exposure (symbol authoring/library: definition removal); #438 covers placement and impedance only.",
    ),
    "update_schematic_symbol_from_library": (
        "deferred",
        "Pending a dedicated exposure (symbol authoring/library: refresh cached definition); #438 covers placement and impedance only.",
    ),
    "get_symbol_text": (
        "deferred",
        "Pending a dedicated exposure (symbol authoring/library: text-field geometry read); #438 covers placement and impedance only.",
    ),
    "set_symbol_text": (
        "deferred",
        "Pending a dedicated exposure (symbol authoring/library: text-field geometry write); #438 covers placement and impedance only.",
    ),
    "assign_symbols_to_group": (
        "deferred",
        "Pending a dedicated exposure (schematic symbol groups: assignment); #438 covers placement and impedance only.",
    ),
    "get_symbol_group": (
        "deferred",
        "Pending a dedicated exposure (schematic symbol groups: inspection); #438 covers placement and impedance only.",
    ),
    "list_symbol_groups": (
        "deferred",
        "Pending a dedicated exposure (schematic symbol groups: listing); #438 covers placement and impedance only.",
    ),
    "move_symbol_group": (
        "deferred",
        "Pending a dedicated exposure (schematic symbol groups: rigid translation); #438 covers placement and impedance only.",
    ),
    "place_symbol_group": (
        "deferred",
        "Pending a dedicated exposure (schematic symbol groups: grid layout); #438 covers placement and impedance only.",
    ),
    "rotate_symbol_group": (
        "deferred",
        "Pending a dedicated exposure (schematic symbol groups: rigid rotation); #438 covers placement and impedance only.",
    ),
    "score_symbol_group": (
        "deferred",
        "Pending a dedicated exposure (schematic symbol groups: quality score); #438 covers placement and impedance only.",
    ),
    "get_footprint_group": (
        "deferred",
        "Pending a dedicated exposure (footprint groups: inspection); #438 covers placement and impedance only.",
    ),
    "list_footprint_groups": (
        "deferred",
        "Pending a dedicated exposure (footprint groups: listing); #438 covers placement and impedance only.",
    ),
    "rotate_footprint_group": (
        "deferred",
        "Pending a dedicated exposure (footprint groups: rigid rotation); #438 covers placement and impedance only.",
    ),
    "delete_footprint_library": (
        "deferred",
        "Pending a dedicated exposure (footprint library: empty library deletion); #438 covers placement and impedance only.",
    ),
    "remove_footprints_from_library": (
        "deferred",
        "Pending a dedicated exposure (footprint library: footprint removal); #438 covers placement and impedance only.",
    ),
}


@pytest.fixture(autouse=True)
def _clear_profile_env(monkeypatch):
    """The suite must not inherit a KICAD_MCP_PROFILE override."""
    monkeypatch.delenv("KICAD_MCP_PROFILE", raising=False)


def _plugin_tool_names() -> set[str]:
    return {tool.name for tool in asyncio.run(create_server(profile="plugin").list_tools())}


def _declared_tools(skills_dir: Path) -> dict[str, set[str]]:
    """Map each declared tool name to the skill files declaring it."""
    declared: dict[str, set[str]] = {}
    for path in sorted(skills_dir.glob("*.md")):
        meta = llm_client._parse_skill_front_matter(path.read_text(encoding="utf-8"))
        for tool in meta.get("tools") or []:
            declared.setdefault(tool, set()).add(path.name)
    return declared


def _coverage_gaps(
    skills_dir: Path,
    registry_names: set[str],
    exemptions: dict[str, tuple[str, str]] | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(undeclared, ghosts)`` for ``skills_dir``.

    ``undeclared`` are registry tools that no skill declares and that are not
    exempt; ``ghosts`` are declared names that the registry does not expose.
    """
    exempt = set(exemptions or {})
    declared = set(_declared_tools(skills_dir))
    return sorted(registry_names - declared - exempt), sorted(declared - registry_names)


def _drop_tool_declaration(text: str, tool: str) -> str:
    """Remove ``tool`` from the frontmatter ``tools:`` list of a skill file."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if not line.startswith("tools: ["):
            continue
        for separator in (f"{tool}, ", f", {tool}"):
            if separator in line:
                lines[index] = line.replace(separator, "", 1)
                return "".join(lines)
        raise AssertionError(f"{tool!r} is not declared on the tools: line")
    raise AssertionError("skill file has no tools: frontmatter line")


def test_every_declared_tool_exists_in_registry():
    registry = _plugin_tool_names()
    _, ghosts = _coverage_gaps(_SKILLS_DIR, registry, _EXEMPT_TOOLS)
    if ghosts:
        declared = _declared_tools(_SKILLS_DIR)
        missing = [f"{name}: {tool}" for tool in ghosts for name in sorted(declared[tool])]
    else:
        missing = []
    assert not missing, "frontmatter tools: entries missing from the MCP registry: " + ", ".join(
        missing
    )


def test_author_declared_length_for_known_skills():
    """All shipped skill files carry a non-empty ``tools:`` field."""
    names = []
    for path in sorted(_SKILLS_DIR.glob("*.md")):
        meta = llm_client._parse_skill_front_matter(path.read_text(encoding="utf-8"))
        if not meta.get("tools"):
            names.append(path.name)
    assert names == [], f"skills missing tools: declarations: {names}"


def test_every_registry_tool_is_declared_or_exempt():
    undeclared, _ = _coverage_gaps(_SKILLS_DIR, _plugin_tool_names(), _EXEMPT_TOOLS)
    assert not undeclared, "registry tools declared by no skill and not exempt: " + ", ".join(
        undeclared
    )


def test_exemptions_are_hygienic():
    registry = _plugin_tool_names()
    declared = set(_declared_tools(_SKILLS_DIR))
    no_reason = sorted(
        name for name, (_category, reason) in _EXEMPT_TOOLS.items() if not reason.strip()
    )
    bad_category = sorted(
        f"{name}: {category}"
        for name, (category, _reason) in _EXEMPT_TOOLS.items()
        if category not in _ALLOWED_EXEMPT_CATEGORIES
    )
    placeholder = sorted(
        name
        for name, (_category, reason) in _EXEMPT_TOOLS.items()
        if reason.strip().lower() in _PLACEHOLDER_REASONS
    )
    too_short = sorted(
        name
        for name, (_category, reason) in _EXEMPT_TOOLS.items()
        if len(reason.strip()) < _MIN_REASON_LEN
    )
    stale = sorted(set(_EXEMPT_TOOLS) - registry)
    already_declared = sorted(set(_EXEMPT_TOOLS) & declared)
    assert not no_reason, f"exemptions without a reason: {no_reason}"
    assert not bad_category, f"exemptions with an unknown category: {bad_category}"
    assert not placeholder, f"exemptions with a placeholder reason: {placeholder}"
    assert not too_short, (
        f"exemptions whose reason is under {_MIN_REASON_LEN} characters: {too_short}"
    )
    assert not stale, f"exemptions naming tools absent from the registry: {stale}"
    assert not already_declared, (
        f"exemptions for tools a skill already declares: {already_declared}"
    )


def test_auto_placement_tools_are_exposed():
    path = _SKILLS_DIR / "pcb_placement.md"
    meta = llm_client._parse_skill_front_matter(path.read_text(encoding="utf-8"))
    declared = set(meta.get("tools") or [])
    missing = sorted(_AUTO_PLACEMENT_TOOLS - declared)
    exempt = sorted(_AUTO_PLACEMENT_TOOLS & set(_EXEMPT_TOOLS))
    assert not missing, f"pcb_placement.md does not declare: {missing}"
    assert not exempt, f"auto-placement tools must never be exempt: {exempt}"


def test_coverage_helper_flags_removed_declaration(tmp_path):
    """Permanent negative control: a dropped declaration is a reported gap."""
    copy_dir = tmp_path / "skills"
    shutil.copytree(_SKILLS_DIR, copy_dir)
    target = copy_dir / "pcb_placement.md"
    target.write_text(
        _drop_tool_declaration(target.read_text(encoding="utf-8"), "score_placement"),
        encoding="utf-8",
    )

    registry = _plugin_tool_names()
    undeclared, ghosts = _coverage_gaps(copy_dir, registry, _EXEMPT_TOOLS)
    assert "score_placement" in undeclared
    assert not ghosts

    # The untouched directory keeps the tool covered.
    undeclared_on_disk, _ = _coverage_gaps(_SKILLS_DIR, registry, _EXEMPT_TOOLS)
    assert "score_placement" not in undeclared_on_disk


def test_automation_loop_tools_are_declared_with_guidance():
    """The previously deferred automation-loop tools ship in their owning skills
    with prose guidance (not just a bare name in ``tools:``)."""
    expected = {
        "run_erc": "schematic_erc.md",
        "list_tracks": "pcb-routing.md",
        "pcb_delete_tracks": "pcb-routing.md",
        "move_footprint_group": "pcb_placement.md",
        "validate_project": "project_management.md",
        "identify_circuit_patterns": "circuit_patterns.md",
    }
    registry = _plugin_tool_names()
    declared = _declared_tools(_SKILLS_DIR)
    for tool, filename in expected.items():
        assert tool in registry
        assert tool in declared, f"{tool} is declared by no skill"
        assert declared[tool] == {filename}, (
            f"{tool} declared in unexpected skills: {declared[tool]}"
        )
        assert tool not in _EXEMPT_TOOLS, f"{tool} is still exempt"
        text = (_SKILLS_DIR / filename).read_text(encoding="utf-8")
        body = text.split("---", 2)[2]
        assert tool in body, f"{filename} names {tool} only in frontmatter, not in guidance"
