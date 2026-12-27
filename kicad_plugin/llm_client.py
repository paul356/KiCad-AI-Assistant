"""
LLM client: drives the agentic tool-call loop between the engineer's message
and the MCP server.

Supports OpenAI-compatible and Anthropic APIs. The client is intentionally
thin — it delegates all KiCad knowledge to the MCP tool surface.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import datetime
import difflib
from enum import Enum
import ipaddress
import json
import logging
import os
from pathlib import Path
import platform
import random
import secrets
import subprocess  # nosec B404 -- controlled subprocess execution, no user input
import threading
import time
from typing import Any

from . import project_state
from .tool_registry import TOOL_POLICIES, ToolPolicy, get_missing_tool_policies, get_tool_policy

# Notice colour for wait progress; single source of truth is ui/colors.py
# (shared with the panel), kept alias-local so call sites stay unchanged.
from .ui.colors import WARN_HEX as _STATUS_EVENT_COLOR_HEX

log = logging.getLogger(__name__)


class ProjectSnapshotUnavailable(RuntimeError):
    """The published record cannot back a whole-project snapshot."""


def _resolve_project(
    file_path: str, state_file: str | None = None
) -> tuple[str | None, str | None]:
    """Resolve the project owning *file_path* from the published record.

    The state file is the only source: there is no filesystem search
    fallback.  A missing/invalid record, a path outside the published
    ``project_root``, or a recorded project file that has disappeared all
    fail closed with a message telling the user to retry.

    Returns ``(project_file, error)``; exactly one is None.
    """
    record = project_state.read_state(state_file)
    if record is None:
        return None, (
            "No KiCad project is published for the plugin. Save the project and open "
            "its PCB editor so the panel can detect it, then retry; if the panel still "
            "shows no project, reopen it."
        )
    root = record["project_root"]
    project_file = os.path.join(root, record["profile_file"])
    if not project_state.is_within(root, file_path):
        return None, (
            f"{file_path!r} is outside the active KiCad project <{root}>; "
            "refusing to resolve a project for it."
        )
    if not os.path.isfile(project_file):
        return None, (
            f"The project file recorded for <{root}> no longer exists; "
            "reopen the plugin panel and retry."
        )
    return project_file, None


def _snapshot_include_files(
    project_file: str, touched: str, state_file: str | None = None
) -> list[str]:
    """Return the absolute files a pre-edit snapshot must cover.

    The canonical project record lists every board and sheet under
    ``project_root``; when it agrees with *project_file*'s directory those
    files are returned so one archive holds the whole project.  *touched* is
    always appended and duplicates are dropped in insertion order.

    Raises :class:`ProjectSnapshotUnavailable` instead of degrading to
    *touched* whenever the record is missing, describes another root, the
    project file has disappeared, or *touched* itself is outside
    ``project_root``.
    """
    record = project_state.read_state(state_file)
    if record is None:
        raise ProjectSnapshotUnavailable(
            "No KiCad project is published for the plugin. Save the project and open "
            "its PCB editor so the panel can detect it, then retry; if the panel still "
            "shows no project, reopen it."
        )
    root = record["project_root"]
    if os.path.realpath(os.path.dirname(os.path.abspath(project_file))) != os.path.realpath(root):
        raise ProjectSnapshotUnavailable(
            "The project state and the resolved project disagree; reopen the panel and retry."
        )
    if not os.path.isfile(project_file):
        raise ProjectSnapshotUnavailable(
            f"The project file <{project_file}> no longer exists; reopen the panel and retry."
        )
    if not project_state.is_within(root, touched):
        raise ProjectSnapshotUnavailable(
            f"The file to edit <{touched}> is outside the current project <{root}>; "
            "reopen the plugin panel and retry."
        )
    files = [os.path.join(root, rel) for rel in record["pcb_files"] + record["schematic_files"]]
    files.append(os.path.abspath(touched))
    return list(dict.fromkeys(files))


def _project_path_for(file_path: str, state_file: str | None = None) -> str | None:
    """Return the .kicad_pro path of the project owning *file_path*, or None.

    See :func:`_resolve_project`; this never fabricates a sibling path.
    """
    return _resolve_project(file_path, state_file)[0]


def _project_relative_path(project_file: str, path: str) -> str | None:
    """Return *path* relative to the project directory, or None if outside.

    Uses the realpath of both ends so a symlinked file is compared by its
    target, and returns POSIX separators to match ``save_project_version``'s
    reported ``files`` list.
    """
    project_root = os.path.realpath(os.path.dirname(os.path.abspath(project_file)))
    target = os.path.realpath(os.path.abspath(path))
    try:
        rel = os.path.relpath(target, project_root)
    except ValueError:
        return None
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
        return None
    return rel.replace(os.sep, "/")


def _normalize_tool_arguments(value: Any) -> str:
    """Return tool-call arguments as a JSON string (provider-agnostic).

    OpenAI-compatible endpoints send ``function.arguments`` already serialized
    as a JSON string, while Ollama's native ``/api/chat`` sends a ready-made
    JSON object (and some gateways send lists or scalars).  Normalising every
    provider to a string keeps downstream ``json.loads(arguments or "{}")``
    and ``json.dumps`` round-trips valid.

    - ``None`` -> ``""`` (callers already fall back to ``"{}"``)
    - ``str`` -> returned unchanged; it is NOT re-serialized, so whitespace
      and key order survive for byte-exact comparisons
    - ``dict`` / ``list`` / other scalars -> ``json.dumps(value, ensure_ascii=False)``
    - unserializable objects -> ``json.dumps(str(value), ensure_ascii=False)``

    Never raises.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        try:
            return json.dumps(str(value), ensure_ascii=False)
        except Exception:  # noqa: BLE001 -- normalization must never raise
            return ""


def _normalize_tool_calls(tool_calls: Any) -> Any:
    """Return *tool_calls* with every ``function.arguments`` normalised to str.

    The list and each tool-call entry are shallow copies, so the response body
    a caller parsed is never mutated in place.  Non-list values and non-dict
    entries pass through untouched.
    """
    if not isinstance(tool_calls, list):
        return tool_calls
    normalized: list[Any] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            normalized.append(tc)
            continue
        tc = dict(tc)
        fn = tc.get("function")
        if isinstance(fn, dict):
            fn = dict(fn)
            fn["arguments"] = _normalize_tool_arguments(fn.get("arguments"))
            tc["function"] = fn
        normalized.append(tc)
    return normalized


def _flatten_stream_content(value: Any) -> str:
    """Return one streamed ``delta.content`` as plain text (#386).

    OpenAI-compatible servers usually stream ``delta.content`` as a string,
    but Mistral's reasoning models (mistral-large-4 / Magistral) send an
    array of typed content blocks instead::

        [{"type": "thinking",
          "thinking": [{"type": "text", "text": "The user just"}],
          "closed": True},
         {"type": "text", "text": "OK"}]

    Only ``type == "text"`` blocks contribute.  Reasoning (``thinking``),
    image and tool blocks are ignored rather than JSON-pasted into the
    reply, which matches the non-streaming OpenAI path: ``_openai_request``
    returns ``message.content`` as the provider sent it and never promotes
    block reasoning into ``reasoning_content``.

    - ``str`` -> returned unchanged
    - ``list`` -> the text of its ``type == "text"`` blocks, in order
    - ``dict`` -> the same block rules for that single block
    - anything else -> ``""``

    A text block's ``text`` may itself be a list of
    ``{"type": "text", "text": ...}`` blocks; those are joined too.

    ``_SUBPROCESS_SSE_SCRIPT`` inlines the same logic as ``flatten_content``
    (the relay cannot import this module; keep the two in sync).

    Never raises.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        blocks = value
    elif isinstance(value, dict):
        blocks = [value]
    else:
        return ""
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if isinstance(text, str):
            parts.append(text)
        elif isinstance(text, list):
            for inner in text:
                if (
                    isinstance(inner, dict)
                    and inner.get("type") == "text"
                    and isinstance(inner.get("text"), str)
                ):
                    parts.append(inner["text"])
    return "".join(parts)


def _wire_message(msg: dict[str, Any]) -> dict[str, Any]:
    """Copy only the fields defined by the chat-message wire contract.

    History also carries client-side bookkeeping such as
    ``reasoning_content``; spreading the entry would echo it back to the
    provider (#283).  Adding another internal key later must not reach the
    wire by accident.
    """
    return {
        key: msg[key]
        for key in ("role", "content", "name", "tool_calls", "tool_call_id")
        if key in msg and not (key == "tool_calls" and not msg[key])
    }


def _is_slot_index(value: Any) -> bool:
    """Return whether *value* is a usable tool-call slot index (bools are not)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _tool_call_slot(
    tool_calls: dict[int, dict],
    entry: dict[str, Any],
    next_slot: int,
    last_slot: int | None,
) -> tuple[int, int, int]:
    """Return the accumulator slot for one streamed tool-call delta (#234).

    The provider's own index is the merge key when present: OpenAI-style
    deltas carry it at the top level (``entry["index"]``), Ollama's native
    /api/chat nests it inside the call (``entry["function"]["index"]``, one
    complete call per chunk in 0.30.5).  Servers that never populate the
    field (e.g. Ollama 0.12) and bare argument fragments omit it, so the
    rest is routing:

    - an index-less entry with a non-empty name opens a new call in the
      next free slot;
    - an index-less entry without a name is an argument fragment of the
      call routed just before it (slot 0 before any call).

    Defaulting every index-less entry to slot 0 concatenated parallel
    Ollama calls into one name and kept only the first call's arguments.

    Returns ``(slot, next_slot, last_slot)``; the caller keeps the two
    counters for the next entry.
    """
    fn = entry.get("function")
    raw_index = entry.get("index")
    if not _is_slot_index(raw_index) and isinstance(fn, dict):
        raw_index = fn.get("index")
    if _is_slot_index(raw_index):
        # Keep derived slots above every provider index: otherwise a later
        # index-less call is allocated slot 0 and `sorted()` replays the
        # stream out of wire order.
        return raw_index, max(next_slot, raw_index + 1), raw_index
    name = fn.get("name") if isinstance(fn, dict) else None
    if isinstance(name, str) and name:
        slot = next_slot
        while slot in tool_calls:
            slot += 1
        return slot, slot + 1, slot
    if last_slot is None:
        return 0, next_slot, 0
    return last_slot, next_slot, last_slot


def _to_ollama_tool_arguments(value: Any) -> Any:
    """Return tool-call arguments in the shape Ollama's native API accepts.

    Internally ``function.arguments`` is always a JSON string, but Ollama's
    ``/api/chat`` unmarshals ``ToolCallFunctionArguments`` from a JSON
    **object**: strings, arrays and scalars are all rejected with
    ``400 Value looks like object, but can't find closing '}' symbol``.

    - ``dict`` -> returned as-is (shared, not copied)
    - ``str`` -> ``json.loads``; only a decoded object is kept
    - ``""`` / ``None`` / lists / scalars / unparseable / non-object JSON
      -> ``{}`` (a no-argument call still sends a valid object; every
      rejected value is logged at debug level and never raises)

    The caller's value is never mutated.
    """
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError as e:
        log.debug("Could not decode tool-call arguments for Ollama: %s", e)
        return {}
    if isinstance(decoded, dict):
        return decoded
    log.debug("Ignoring non-object tool-call arguments for Ollama: %r", decoded)
    return {}


def _anthropic_tool_input(arguments: Any) -> dict[str, Any]:
    """Return Anthropic ``tool_use.input`` as an object.

    Anthropic requires ``input`` to be a JSON object; the internal string
    representation may encode an array or a scalar, and a no-argument call
    normalizes to ``""``.  Restored session history may also hold a
    non-string value.  Anything that is not a JSON object becomes ``{}``.
    """
    if isinstance(arguments, dict):
        return arguments
    try:
        decoded = json.loads(arguments or "{}")
    except (json.JSONDecodeError, TypeError) as e:
        log.debug("Could not decode tool-call arguments for Anthropic: %s", e)
        return {}
    if isinstance(decoded, dict):
        return decoded
    log.debug("Ignoring non-object tool-call arguments for Anthropic: %r", decoded)
    return {}


# Synthetic user message prepended to history when a framework tool_direct
# turn (e.g. auto footprint sync) would otherwise open the conversation with
# an assistant tool-call message — providers require the first message to
# have role "user".
FRAMEWORK_PREAMBLE = (
    "(A framework-initiated tool call ran before this conversation: see the tool result below.)"
)

# ------------------------------------------------------------------
# P1  stale-query detection: category mappings
# ------------------------------------------------------------------

# Categories assigned to *query* tools based on what they return.
# Library/lookup-only queries (search_library_symbols, get_library_symbol, …) are excluded
# because they are never invalidated by a file mutation.
QUERY_CATEGORY: dict[str, str] = {
    # Schematic queries
    "list_symbol_properties": "symbol_properties",
    "get_symbol_text": "symbol_properties",
    "get_library_symbol_pins": "symbol_pins",
    "check_reference_conflicts": "symbol_inventory",
    "list_labels_in_schematic": "labels",
    "extract_schematic_netlist": "netlist",
    "find_component_connections": "netlist",
    "get_schematic_sheet_info": "sheet_meta",
    "list_sheet_symbols": "sheet_inventory",
    "get_sheet_hierarchy": "sheet_structure",
    # PCB queries
    "get_board_info": "pcb_meta",
    "list_footprints": "pcb_inventory",
    "get_footprint": "pcb_properties",
    "get_footprint_text": "pcb_properties",
    "list_nets": "pcb_nets",
    "get_ratsnest": "pcb_nets",
    "pcb_review_routing": "pcb_nets",
    "score_placement": "pcb_placement",
    "pcb_review_placement": "pcb_placement",
    "suggest_placement_order": "pcb_placement",
    "get_board_outline": "pcb_outline",
    "get_footprint_bbox": "pcb_bbox",
    "get_board_bounding_box": "pcb_bbox",
    "find_free_pcb_area": "pcb_placement",
    "list_footprint_groups": "pcb_groups",
    "get_footprint_group": "pcb_groups",
    "list_symbol_groups": "symbol_groups",
    "get_symbol_group": "symbol_groups",
    "schematic_plan_placement": "placement",
    "schematic_plan_wiring": "netlist",
    "schematic_review_placement": "placement",
    "schematic_review_wiring": "netlist",
    "list_schematic_checkpoints": "schematic_checkpoints",
    "list_zones": "pcb_zones",
    "list_pcb_checkpoints": "pcb_checkpoints",
}

# Per-mutation categories that become stale.
MUTATION_RIPPLES: dict[str, set[str]] = {
    # Schematic mutations
    "add_symbol_to_schematic": {
        "symbol_inventory",
        "symbol_properties",
        "symbol_pins",
        "netlist",
        "placement",
    },
    "remove_symbol_from_schematic": {
        "symbol_inventory",
        "symbol_properties",
        "symbol_pins",
        "netlist",
        "placement",
    },
    "set_symbol_property": {"symbol_properties"},
    "set_symbol_text": {"symbol_properties"},
    "update_schematic_symbol_pin": {"netlist"},
    "update_schematic_symbol_from_library": {"symbol_pins", "netlist"},
    "update_library_symbol_pin": {"symbol_pins"},
    "rename_symbol": {"symbol_inventory"},
    "delete_symbol_property": {"symbol_properties"},
    "schematic_apply_placement_plan": {"symbol_inventory", "placement"},
    "schematic_apply_wiring_plan": {"netlist", "labels"},
    "add_label_to_schematic": {"labels"},
    "delete_label_from_schematic": {"labels"},
    "delete_wire_from_schematic": {"netlist"},
    "delete_junctions_from_schematic": {"netlist"},
    "prune_orphan_junctions": {"netlist"},
    "add_sheet_symbol": {"sheet_inventory", "sheet_structure", "placement"},
    "remove_sheet_symbol": {"sheet_inventory", "sheet_structure", "placement"},
    "update_sheet_symbol": {"sheet_inventory", "sheet_structure"},
    "add_sheet_pin": {"sheet_structure"},
    "remove_sheet_pin": {"sheet_structure"},
    # PCB mutations
    "start_placement_job": {"pcb_inventory", "pcb_placement"},
    "pcb_apply_placement_plan": {"pcb_inventory", "pcb_placement"},
    "set_footprint_position": {"pcb_inventory", "pcb_placement"},
    "flip_footprint": {"pcb_inventory", "pcb_placement"},
    "set_footprint_property": {"pcb_properties"},
    "set_footprint_text": {"pcb_properties"},
    "clear_board_outline": {"pcb_outline"},
    "add_board_outline_segment": {"pcb_outline"},
    "add_board_outline_arc": {"pcb_outline"},
    "set_board_outline_rect": {"pcb_outline"},
    "align_footprints": {"pcb_inventory", "pcb_placement"},
    "distribute_footprints": {"pcb_inventory", "pcb_placement"},
    "move_footprints_by_delta": {"pcb_inventory", "pcb_placement"},
    "assign_footprints_to_group": {"pcb_groups", "pcb_inventory"},
    "move_footprint_group": {"pcb_inventory", "pcb_groups", "pcb_placement"},
    "rotate_footprint_group": {"pcb_inventory", "pcb_groups", "pcb_placement"},
    "assign_symbols_to_group": {"symbol_groups", "symbol_inventory"},
    "add_zone": {"pcb_zones"},
    "delete_zone": {"pcb_zones"},
    "pcb_clear_affected_nets": {"pcb_nets", "pcb_inventory"},
    "restore_pcb_checkpoint": {
        "pcb_inventory",
        "pcb_nets",
        "pcb_placement",
        "pcb_properties",
        "pcb_zones",
    },
    "restore_schematic_checkpoint": {
        "symbol_inventory",
        "symbol_properties",
        "symbol_pins",
        "netlist",
        "labels",
        "placement",
        "schematic_checkpoints",
    },
}

# Token-efficient annotation prefix.
_STALE_PREFIX = (
    "⚠️ STALE — file was modified after this query. Re-query if the data may have changed.\n"
)

_STALE_PREFIX_LEN = len(_STALE_PREFIX)


def tool_call_is_dry_run(policy: ToolPolicy | None, args: dict[str, Any]) -> bool:
    """Return True when this call is a dry run under *policy*.

    Identity comparison is deliberate: pydantic's lax bool coerces the
    strings ``"false"``, ``"0"`` and ``"no"`` to False at the MCP layer, so
    Python truthiness would disagree with how the server executes the call
    and could skip the pre-call snapshot for a real write.  Only an absent
    argument (the tool's own ``dry_run=True`` default) or exactly ``True``
    counts as a dry run; every other value is treated as a real write.

    ``write_arg`` is the inverse polarity, for tools whose own default is a
    dry run: an absent argument or exactly ``False`` counts as a dry run;
    every other value (including a lax ``"false"`` string) is a real write.
    """
    if policy is None:
        return False
    if policy.write_arg:
        if policy.write_arg not in args:
            return True
        return args[policy.write_arg] is False
    if not policy.dry_run_arg:
        return False
    if policy.dry_run_arg not in args:
        return True
    return args[policy.dry_run_arg] is True


def _extract_file_path(args: dict[str, Any]) -> str:
    """Return the first file-path value found in *args*, or ``""``."""
    for key in ("file_path", "schematic_path", "pcb_path", "project_path"):
        v = args.get(key, "")
        if v:
            return v
    return ""


_SKILLS_DIR = Path(
    os.environ.get("KCAA_SKILLS_DIR", str(Path(__file__).resolve().parent / "skills"))
)


def _split_tools_value(value: str) -> list[str]:
    """Split a frontmatter ``tools:`` value into a list of tool names.

    Accepts YAML-ish bracket syntax (``[a, b, c]``) and bare comma-separated
    lists (``a, b, c``); the bracket form is stripped before splitting so
    both parse identically.  Empty/absent values yield ``[]``.
    """
    value = value.strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    return [t.strip() for t in value.split(",") if t.strip()]


def _parse_skill_front_matter(text: str) -> dict[str, Any]:
    """Return flat front-matter metadata from a skill Markdown file.

    The optional ``tools:`` field (issue #208) is parsed into a list of MCP
    tool names; every other field stays a string.
    """
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    meta: dict[str, Any] = {}
    for line in text[3:end].strip().splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        if key == "tools":
            meta["tools"] = _split_tools_value(value)
        else:
            meta[key] = value.strip().strip('"').strip("'")
    return meta


def _load_skill_catalog_entries() -> list[dict[str, str]]:
    """Load skill metadata for prompt-time catalog generation."""
    if not _SKILLS_DIR.exists():
        return []

    skills: list[dict[str, str]] = []
    for path in _SKILLS_DIR.glob("*.md"):
        try:
            meta = _parse_skill_front_matter(path.read_text(encoding="utf-8"))
            name = meta.get("name") or path.stem.replace("_", "-")
            skills.append(
                {
                    "name": name,
                    "description": meta.get("description", ""),
                    "priority": meta.get("priority", "50"),
                }
            )
        except Exception:
            log.warning("Failed to read skill file %s", path)

    return sorted(skills, key=lambda s: (-int(s["priority"]), s["name"]))


# Static category → skill fast-path for the prompt-level catalog. Hardcoded
# (not derived from the skill directory) so the system prompt stays
# size-stable regardless of skill authoring; list_skills() remains the
# authoritative, always-current catalog for everything else.
_SKILL_CATEGORY_GUIDE = (
    "Skills are organized by task category — `list_skills()` lists the how-to "
    "guides for MCP tools and `get_skill(name)` loads the one matching your "
    "task: routing→pcb-routing, placement→pcb-placement/schematic-placement, "
    "DRC→drc-rules, wiring→schematic-wiring, symbol→symbol-edit/symbol-library, "
    "geometry→pcb-outline/pcb-zone, footprint→pcb-footprint-library, "
    "query→pcb-query, sheet→sheet-management."
)


def _build_skill_catalog_block() -> str:
    """Render the category guide plus the full ``- name: description`` list.

    Every line comes from the skill front-matter via ``_load_skill_catalog_entries()``
    (name falls back to the stem, description omitted when absent), so the block
    never drifts from the authored skills.
    """
    skills = _load_skill_catalog_entries()
    if not skills:
        return ""
    lines = [
        f"- {skill['name']}: {skill['description']}"
        if skill["description"]
        else f"- {skill['name']}"
        for skill in skills
    ]
    return "# Skills\n" + _SKILL_CATEGORY_GUIDE + "\n" + "\n".join(lines)


# ---------------------------------------------------------------------------
# Issue #208: harness-side skill auto-injection.
#
# When the LLM calls a tool that a skill's frontmatter ``tools:`` field
# declares, that skill's body is injected into history as a user-role message
# (``[Skill guide: <name>]`` header), exactly once per session.  Skills
# without ``tools:`` are never auto-injected — get_skill stays their only
# load path (fallback preserved, tools untouched).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _SkillRef:
    """One frontmatter-declared auto-inject target: skill name + body file."""

    name: str
    body_path: Path


def _load_skill_tool_mapping() -> dict[str, _SkillRef]:
    """Map MCP tool name → declaring skill from every ``tools:`` frontmatter.

    Iterates ``_SKILLS_DIR/*.md`` (sorted for determinism).  A skill without
    a ``tools:`` field never appears in the mapping.  When several files
    declare the same tool the last file (sorted by path) wins — authors must
    not overlap declarations across skills.
    """
    mapping: dict[str, _SkillRef] = {}
    if not _SKILLS_DIR.exists():
        return mapping
    for path in sorted(_SKILLS_DIR.glob("*.md")):
        try:
            meta = _parse_skill_front_matter(path.read_text(encoding="utf-8"))
        except Exception:
            log.warning("Failed to read skill file %s", path)
            continue
        name = meta.get("name") or path.stem.replace("_", "-")
        for tool in meta.get("tools") or []:
            mapping[tool] = _SkillRef(name=name, body_path=path)
    return mapping


def _skill_guide_body(path: Path) -> str:
    """Return a skill file's body with the front-matter fence stripped.

    Matches ``get_skill``'s output shape (skill_tools ``_parse_front_matter``
    slices the same way), so model-facing skill content is identical whether
    loaded on demand or auto-injected.
    """
    text = path.read_text(encoding="utf-8")
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4 :].lstrip("\n")
    return text


# ---------------------------------------------------------------------------
# HTTPS shim
#
# KiCad's embedded interpreter on some platforms (notably the Linux AppImage)
# ships without a working ``_ssl`` extension, so an in-process
# ``urllib.request.urlopen("https://…")`` raises
# ``URLError("unknown url type: https")``.  When that happens we shell out to
# the plugin's own venv Python (the same interpreter that runs the MCP server)
# which has full SSL support.
# ---------------------------------------------------------------------------

# Marker substring used to detect the missing-ssl failure mode.
_NO_HTTPS_MARKER = "unknown url type: https"

# Cached result of whether in-process urllib can reach HTTPS.
# None = unknown, True = works, False = SSL unavailable (use subprocess).
_in_process_ssl: bool | None = None

# Storage for reasoning_content (DeepSeek thinking mode)
_current_reasoning: list[str] = []

# The Anthropic Messages API requires max_tokens on every request; some
# Anthropic-compatible gateways (e.g. Alibaba Model Studio) reject requests
# without it.  Use this default when the user has not configured an output
# cap via llm_max_tokens.  65536 is accepted by the token-plan gateway
# (probed up to 131072 without rejection) and far above any realistic
# single-turn output, so max_tokens never becomes the binding constraint
# that truncates a tool-calling response.
_ANTHROPIC_DEFAULT_MAX_TOKENS = 65536

# Minimum summary size (chars) guaranteed during compaction. Large enough to
# carry user intent + agreed plan + completed steps (~200 tokens) instead of
# being starved to a couple of clipped sentences when the preserved block
# alone nearly fills the history budget (issue #140).
_COMPACTION_SUMMARY_FLOOR_CHARS = 800

# Fallback User-Agent for OpenAI/Anthropic requests, used only when the
# llm_user_agent setting is empty (e.g. a legacy in-memory settings object).
# urllib's default "Python-urllib/x.y" is rejected with HTTP 403 by some
# OpenAI/Anthropic-compatible gateways (OpenRouter, Groq, vLLM, LM Studio,
# corporate proxies). The user-facing default is the proven
# "python-requests/2.32.3" from PluginSettings ("Don't use kicad plugin as a
# type of agent" — review on #150). Version literal must stay in sync with
# pyproject.toml (the plugin package has no __version__).
_LLM_USER_AGENT = "KiCad-AI-Assistant/0.2.16 (+https://github.com/paul356/KiCad-AI-Assistant)"

# ------------------------------------------------------------------
# On-demand tool loading (issue #129)
# ------------------------------------------------------------------
#
# The full tool catalog (110+ schemas) is expensive as a fixed per-request
# cost (~46K estimated tokens). Instead of sending every schema with every
# request, the client exposes three small discovery meta-tools and only sends
# schemas the model explicitly loaded. The budget check in _maybe_compact
# accounts for the loaded subset.
#
# The request tool list is rebuilt per loop iteration (see run()), so tools
# enabled in a previous iteration have their full schema in the next request
# — the "included in the next request" contract holds at request granularity.

_META_TOOL_NAMES = frozenset({"enable_tool", "disable_tool", "get_tool_schema"})

_TOOL_LOADING_PROMPT = (
    "\n\n## Tool loading protocol\n"
    "- All catalog tools are callable immediately — `enable_tool` is optional "
    "and only pins a tool's schema into every request for repeated use.\n"
    "- `enable_tool(tools=[...])` activates a batch; schemas appear in the next "
    "request, in catalog order. `disable_tool` drops them when done.\n"
    "- Prefer `get_tool_schema(tools=[...])` for parameter lookups — it previews "
    "schemas WITHOUT enabling and never touches the tools segment or provider "
    "cache; call `enable_tool` only for tools you will use repeatedly.\n"
    "- Tool calls are rejected only for unknown names (not in the catalog) or "
    "tools with no execution policy — otherwise they run directly.\n"
    "- Workflow skills: `list_skills()` lists how-to guides for using MCP tools; "
    "`get_skill(name)` loads the one matching your task's category (routing, "
    "placement, DRC, …). Load it BEFORE executing task tools — the guides carry "
    "the correct workflows and pitfalls (waypoints/vias, spacing, pin choice) "
    "that bare `get_tool_schema` parameter schemas cannot convey.\n"
    "- Avoid per-step enable/disable toggling — each one rewrites the tools "
    "segment and loses the provider cache on it; do one enable round per task."
)

_META_TOOL_DEFS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "enable_tool",
            "description": (
                "Activate one or more tools from the catalog above by exact name. Their full "
                "schemas will be included in every subsequent request, in catalog order."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tools": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Exact tool names from the catalog. All must be valid; "
                        "the batch is rejected atomically otherwise.",
                    }
                },
                "required": ["tools"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "disable_tool",
            "description": (
                "Deactivate one or more tools by exact name so their schemas stop being sent "
                "and their calls are rejected again."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tools": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Exact tool names from the catalog.",
                    }
                },
                "required": ["tools"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_tool_schema",
            "description": (
                "Preview parameter schemas of one or more tools — all catalog tools are "
                "callable regardless; use this mainly for tools that are NOT enabled "
                "(their schema is absent from your request) so you call them with "
                "correct arguments. Pass a `tools` batch (or legacy `tool_name`); "
                "enabled tools are skipped (schema already in context)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tools": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Exact tool names from the catalog to preview as a batch.",
                    },
                    "tool_name": {
                        "type": "string",
                        "description": "Exact single tool name (legacy; prefer `tools`).",
                    },
                },
            },
        },
    },
]


def _is_certificate_verification_error(error: BaseException) -> bool:
    """Return whether *error* was caused by an untrusted certificate chain."""
    reason = getattr(error, "reason", error)
    try:
        import ssl

        if isinstance(reason, ssl.SSLCertVerificationError):
            return True
    except ImportError:
        pass
    return "certificate verify failed" in str(reason).lower()


def _needs_https_fallback(error: BaseException) -> bool:
    """Return whether HTTPS should be retried with the plugin venv Python."""
    reason = getattr(error, "reason", error)
    return _NO_HTTPS_MARKER in str(reason) or _is_certificate_verification_error(error)


def _plugin_ssl_context():
    """Build an SSL context from the certifi bundle installed in the plugin venv."""
    try:
        import ssl

        venv_dir = Path(__file__).resolve().parent / ".venv"
        candidates = [venv_dir / "Lib" / "site-packages" / "certifi" / "cacert.pem"]
        candidates.extend(venv_dir.glob("lib/python*/site-packages/certifi/cacert.pem"))
        for ca_bundle in candidates:
            if ca_bundle.is_file():
                return ssl.create_default_context(cafile=str(ca_bundle))
    except (ImportError, OSError):
        pass
    return None


def _urlopen_with_plugin_ca_retry(request, timeout: float):
    """Open a URL, retrying certificate failures with the plugin's CA bundle."""
    import urllib.error
    import urllib.request

    try:
        return urllib.request.urlopen(request, timeout=timeout)  # nosec B310 -- user-configured LLM endpoint
    except urllib.error.URLError as error:
        if not _is_certificate_verification_error(error):
            raise
        context = _plugin_ssl_context()
        if context is None:
            raise
        return urllib.request.urlopen(  # nosec B310 -- user-configured LLM endpoint
            request, timeout=timeout, context=context
        )


def _is_loopback_url(url: str) -> bool:
    """Return whether *url* points at a loopback destination.

    Matches ``localhost`` (with an optional trailing dot), ``::1``, the
    unspecified IPv4 address, dotted IPv4 shorthand (``127.1``), and
    IPv4-mapped IPv6 addresses (``::ffff:127.0.0.1``).  Address parsing is
    required: a string prefix check would also match the DNS name
    ``127.evil.com``.

    Integer-decimal spellings (``http://2130706433/``) are deliberately not
    supported.  ``getaddrinfo`` accepts them, but they are rare in
    configuration, and treating them as ordinary host names keeps this
    decision conservative.
    """
    import socket
    import urllib.parse

    try:
        hostname = urllib.parse.urlsplit(url).hostname
    except ValueError:
        return False
    if not hostname:
        return False
    host = hostname.lower().rstrip(".")
    if host in ("localhost", "::1"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Dotted IPv4 shorthand (127.1, 127.0.1).  A bare integer has no dot
        # and is intentionally not accepted.
        if "." not in host:
            return False
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except (OSError, ValueError):
            # inet_aton raises ValueError (not OSError) for a host with an
            # embedded NUL byte.
            return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    # The unspecified IPv4 address is not "loopback" per ipaddress, but a
    # client connecting to it reaches the local host.
    return address.is_loopback or (
        isinstance(address, ipaddress.IPv4Address) and address.is_unspecified
    )


def _proxy_would_intercept(url: str) -> bool:
    """Return whether the system proxy would be used for a loopback *url*.

    Deliberately conservative: any configured HTTP or HTTPS proxy counts.
    A false positive only sends a local request direct (harmless); a false
    negative reproduces the Windows registry quirk where
    ``ProxyOverride=<local>`` bypasses dotted-free names such as
    ``localhost`` but not ``127.0.0.1`` (issue #230).
    """
    import urllib.request

    if not _is_loopback_url(url):
        return False
    proxies = urllib.request.getproxies()
    # The Windows registry reader does not normalise key case.
    return any(value for key, value in proxies.items() if key.lower() in ("http", "https"))


# Cached opener that ignores the system proxy.  Built at most once; plugin
# threads (panel polling, IPC checks, streaming reads) may race for it.
_loopback_opener: Any = None
_loopback_opener_lock = threading.Lock()


def _get_loopback_opener():
    """Return the cached proxy-less opener used for loopback requests."""
    global _loopback_opener
    opener = _loopback_opener
    if opener is None:
        with _loopback_opener_lock:
            if _loopback_opener is None:
                import urllib.request

                _loopback_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            opener = _loopback_opener
    return opener


def _urlopen(request, timeout: float, *, ca_retry: bool = False):
    """Open *request*, bypassing the system proxy for loopback destinations.

    Loopback requests use a cached ``ProxyHandler({})`` opener, but only
    when a system proxy is configured and would otherwise intercept them.
    Without a proxy, and for every outbound request, the existing behaviour
    is unchanged: the global opener (system proxy) is used, with the plugin
    CA fallback when *ca_retry* is set.

    A global ``install_opener()`` is deliberately avoided: the plugin runs
    inside KiCad's interpreter, so replacing the opener would change
    ``urllib`` for the whole application.
    """
    import urllib.request

    url = getattr(request, "full_url", request)
    if isinstance(url, str) and _proxy_would_intercept(url):
        return _get_loopback_opener().open(request, timeout=timeout)
    if ca_retry:
        return _urlopen_with_plugin_ca_retry(request, timeout)
    return urllib.request.urlopen(request, timeout=timeout)  # nosec B310 -- caller controls the endpoint


def _resolve_plugin_python() -> str | None:
    """Return the path to the plugin venv's Python, or None if absent."""
    plugin_dir = os.path.dirname(os.path.abspath(__file__))
    if platform.system() == "Windows":
        candidate = os.path.join(plugin_dir, ".venv", "Scripts", "python.exe")
    else:
        candidate = os.path.join(plugin_dir, ".venv", "bin", "python")
    return candidate if os.path.isfile(candidate) else None


# Subprocess script: read raw body bytes from stdin, perform the POST, emit
# a single-line JSON object on stdout describing the outcome.
# Always exits with code 0 and communicates errors via the JSON payload:
#   success/HTTP error -> {"status": <http_code>, "body": "<response_text>"}
#   network/other error -> {"status": 0, "error": "<description>"}
_SUBPROCESS_SCRIPT = r"""
import json, sys, urllib.request, urllib.error
try:
    url = sys.argv[1]
    headers = json.loads(sys.argv[2])
    timeout = float(sys.argv[3])
    body = sys.stdin.buffer.read()
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = {"status": resp.status, "body": resp.read().decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        result = {"status": e.code, "body": e.read().decode("utf-8", "replace")}
    except Exception as e:
        result = {"status": 0, "error": f"{type(e).__name__}: {e}"}
except Exception as e:
    result = {"status": 0, "error": f"subprocess setup error: {type(e).__name__}: {e}"}
sys.stdout.write(json.dumps(result))
sys.stdout.flush()
"""

# Environment allowlist for plugin-venv subprocesses. KiCad's AppImage sets
# PYTHONHOME/PYTHONPATH/LD_LIBRARY_PATH for its own embedded interpreter;
# inheriting them would break the venv Python.
_SUBPROCESS_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)


def _subprocess_env() -> dict[str, str]:
    """Build a clean environment for plugin-venv subprocesses."""
    return {k: os.environ[k] for k in _SUBPROCESS_ENV_ALLOWLIST if k in os.environ}


# Subprocess SSE relay: read raw body bytes from stdin, perform the POST,
# stream-parse the SSE response, and relay parsed deltas back over stdout.
# Used when in-process SSL is unavailable so streaming still works with the
# same per-read socket timeout as the in-process path.
# Protocol (one JSON payload per line, whitespace-separated kind prefix):
#   SSE-DATA  {"content": "..."}  text delta -> on_stream_event
#   SSE-DONE  {"finish_reason": ..., "message": {...}}
#   SSE-ERROR {"kind": "exception", "error": "..."} |
#             {"status": <http_code>, "body": "..."} |
#             {"kind": "stream", "error": "..."}
_SUBPROCESS_SSE_SCRIPT = r"""
import json, sys, urllib.request, urllib.error


def emit(kind, payload):
    sys.stdout.write("%s %s\n" % (kind, json.dumps(payload)))
    sys.stdout.flush()


def flatten_content(value):
    # Inlined copy of _flatten_stream_content (the relay cannot import the
    # plugin module; keep the two in sync): a string passes through, a typed
    # content-block list/dict contributes only its text blocks, and
    # thinking/image/tool blocks are ignored (#386).
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        blocks = value
    elif isinstance(value, dict):
        blocks = [value]
    else:
        return ""
    parts = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if isinstance(text, str):
            parts.append(text)
        elif isinstance(text, list):
            for inner in text:
                if (
                    isinstance(inner, dict)
                    and inner.get("type") == "text"
                    and isinstance(inner.get("text"), str)
                ):
                    parts.append(inner["text"])
    return "".join(parts)


try:
    url = sys.argv[1]
    headers = json.loads(sys.argv[2])
    timeout = float(sys.argv[3])
    fmt = sys.argv[4]
    body = sys.stdin.buffer.read()

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if fmt == "anthropic":
                text_blocks = {}
                tool_blocks = {}
                stop_reason = "end_turn"
                current_event = ""
                while True:
                    raw = resp.readline()
                    if raw == b"":
                        break
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line.startswith("event:"):
                        current_event = line[6:].strip()
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    try:
                        event_data = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    etype = event_data.get("type", current_event)
                    if etype == "content_block_start":
                        idx = event_data.get("index", 0)
                        block = event_data.get("content_block", {})
                        btype = block.get("type")
                        if btype == "text":
                            text_blocks[idx] = block.get("text", "")
                        elif btype == "tool_use":
                            tool_blocks[idx] = {
                                "id": block.get("id", ""),
                                "name": block.get("name", ""),
                                "input_json": "",
                            }
                    elif etype == "content_block_delta":
                        idx = event_data.get("index", 0)
                        delta = event_data.get("delta", {})
                        dtype = delta.get("type")
                        if dtype == "text_delta":
                            chunk = delta.get("text", "")
                            text_blocks[idx] = text_blocks.get(idx, "") + chunk
                            if chunk:
                                emit("SSE-DATA", {"content": chunk})
                        elif dtype == "input_json_delta":
                            partial = delta.get("partial_json", "")
                            if idx in tool_blocks:
                                tool_blocks[idx]["input_json"] += partial
                    elif etype == "message_delta":
                        sr = event_data.get("delta", {}).get("stop_reason")
                        if sr:
                            stop_reason = sr
                    elif etype == "error":
                        err = event_data.get("error", {})
                        emit("SSE-ERROR", {"kind": "stream", "error": err.get("message", str(err))})
                        sys.exit(0)
                full_text = "\n".join(text_blocks[k] for k in sorted(text_blocks))
                tool_calls = []
                for k in sorted(tool_blocks):
                    tb = tool_blocks[k]
                    try:
                        inp = json.loads(tb["input_json"]) if tb["input_json"] else {}
                    except json.JSONDecodeError:
                        inp = {}
                    tool_calls.append({
                        "id": tb["id"], "type": "function",
                        "function": {"name": tb["name"], "arguments": json.dumps(inp)},
                    })
                message_out = {"content": full_text}
                if tool_calls:
                    message_out["tool_calls"] = tool_calls
                finish = "tool_calls" if tool_calls else "stop"
                if stop_reason == "max_tokens":
                    finish = "stop"
                emit("SSE-DONE", {"finish_reason": finish, "message": message_out})
                sys.exit(0)

            # fmt == "openai"
            text_parts = []
            tool_calls = {}
            next_slot = 0
            last_slot = None
            finish_reason = "stop"
            reasoning = []
            while True:
                raw = resp.readline()
                if raw == b"":
                    break
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                _choices = chunk.get("choices") or []
                if not _choices:
                    continue
                choice = _choices[0]
                fr = choice.get("finish_reason")
                if fr is not None:
                    finish_reason = fr
                delta = choice.get("delta", {})
                content = flatten_content(delta.get("content"))
                if content:
                    text_parts.append(content)
                    emit("SSE-DATA", {"content": content})
                reasoning_part = delta.get("reasoning_content")
                # Some shims send reasoning as blocks too; only strings can
                # join into the accumulated text (#386).
                if isinstance(reasoning_part, str) and reasoning_part:
                    reasoning.append(reasoning_part)
                for tc_delta in delta.get("tool_calls") or []:
                    # Inlined copy of _tool_call_slot (the relay cannot import
                    # it; keep the two in sync): a top-level or nested
                    # function.index is the merge key, a named index-less
                    # entry opens a new call, a nameless one continues the
                    # call routed just before it (#234).
                    raw_index = tc_delta.get("index")
                    _fn = tc_delta.get("function")
                    if (
                        not (isinstance(raw_index, int) and not isinstance(raw_index, bool))
                        and isinstance(_fn, dict)
                    ):
                        raw_index = _fn.get("index")
                    if isinstance(raw_index, int) and not isinstance(raw_index, bool):
                        idx = raw_index
                        next_slot = max(next_slot, raw_index + 1)
                    else:
                        _name = _fn.get("name") if isinstance(_fn, dict) else None
                        if isinstance(_name, str) and _name:
                            idx = next_slot
                            while idx in tool_calls:
                                idx += 1
                            next_slot = idx + 1
                        elif last_slot is not None:
                            idx = last_slot
                        else:
                            idx = 0
                    last_slot = idx
                    if idx not in tool_calls:
                        tool_calls[idx] = {
                            "id": "", "type": "function",
                            "function": {"name": "", "arguments": ""},
                        }
                    tc = tool_calls[idx]
                    call_id = tc_delta.get("id")
                    if isinstance(call_id, str) and call_id:
                        tc["id"] += call_id
                    fn = tc_delta.get("function") or {}
                    if not isinstance(fn, dict):
                        continue
                    name = fn.get("name")
                    if isinstance(name, str) and name:
                        tc["function"]["name"] += name
                    arguments = fn.get("arguments")
                    if arguments:
                        if isinstance(arguments, str):
                            tc["function"]["arguments"] += arguments
                        else:
                            # Object-style delta (Ollama /v1, LM Studio):
                            # serialize once instead of str + dict.
                            tc["function"]["arguments"] = json.dumps(
                                arguments, ensure_ascii=False
                            )
            tool_calls_list = [tool_calls[k] for k in sorted(tool_calls)]
            message_out = {"content": "".join(text_parts)}
            if tool_calls_list:
                message_out["tool_calls"] = tool_calls_list
            if reasoning:
                message_out["reasoning_content"] = "".join(reasoning)
            emit("SSE-DONE", {"finish_reason": finish_reason, "message": message_out})
            sys.exit(0)
    except urllib.error.HTTPError as e:
        emit("SSE-ERROR", {"status": e.code, "body": e.read().decode("utf-8", "replace")})
        sys.exit(0)
    except Exception as e:
        emit("SSE-ERROR", {"kind": "exception", "error": f"{type(e).__name__}: {e}"})
        sys.exit(0)
except Exception as e:
    emit("SSE-ERROR", {"kind": "exception", "error": f"subprocess setup error: {type(e).__name__}: {e}"})
    sys.exit(0)
"""


def _aws_sigv4_headers(
    method: str,
    url: str,
    region: str,
    service: str,
    access_key: str,
    secret_key: str,
    session_token: str,
    payload: bytes,
    base_headers: dict[str, str],
    now: datetime.datetime | None = None,
) -> dict[str, str]:
    """Sign an HTTP request with AWS Signature Version 4 (stdlib only).

    Returns ``base_headers`` augmented with the ``Authorization``,
    ``X-Amz-Date`` (and, when a session token is supplied,
    ``X-Amz-Security-Token``) headers Bedrock requires. Implemented with
    ``hashlib``/``hmac`` so the plugin keeps its no-SDK, urllib-only design
    (boto3 does not run cleanly inside KiCad's embedded Python). The signed
    headers are static for the exact ``payload`` bytes, so they survive the
    subprocess HTTPS/SSE fallbacks unchanged.
    """
    import hashlib
    import hmac
    import urllib.parse

    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc
    # SigV4 canonical URI: for every service except S3, the already-URL-encoded
    # path is URI-encoded a SECOND time (AWS re-encodes the received path when
    # it verifies the signature). This is a no-op for paths with no percent-
    # or reserved characters, so the common inference-profile ids (e.g.
    # "us.anthropic.claude-opus-5-5") are unaffected; it matters for versioned
    # model ids whose ':' is sent as "%3A" and must be signed as "%253A".
    canonical_uri = urllib.parse.quote(parsed.path or "/", safe="/~")
    canonical_querystring = parsed.query  # empty for the Bedrock invoke endpoint

    now = now or datetime.datetime.now(datetime.UTC)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    payload_hash = hashlib.sha256(payload).hexdigest()

    # Headers covered by the signature. Keys must be lowercase and sorted.
    signed: dict[str, str] = {"host": host, "x-amz-date": amz_date}
    content_type = base_headers.get("Content-Type")
    if content_type:
        signed["content-type"] = content_type
    if session_token:
        signed["x-amz-security-token"] = session_token
    sorted_keys = sorted(signed)
    canonical_headers = "".join(f"{k}:{signed[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)

    canonical_request = "\n".join(
        [
            method,
            canonical_uri,
            canonical_querystring,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )

    algorithm = "AWS4-HMAC-SHA256"
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            algorithm,
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )

    def _hmac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    k_date = _hmac(("AWS4" + secret_key).encode(), date_stamp)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, service)
    k_signing = _hmac(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()

    authorization = (
        f"{algorithm} Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    out = dict(base_headers)
    out["Host"] = host
    out["X-Amz-Date"] = amz_date
    out["Authorization"] = authorization
    if session_token:
        out["X-Amz-Security-Token"] = session_token
    return out


def _https_post_json(
    url: str,
    headers: dict[str, str],
    body: bytes,
    timeout: float,
) -> tuple[int, str]:
    """POST ``body`` to ``url`` and return ``(status_code, response_text)``.

    Tries in-process ``urllib`` first; on the missing-https-handler failure
    mode, falls back to invoking the plugin venv Python as a one-shot proxy.
    Raises ``RuntimeError`` with a clear message if both paths fail.
    """
    global _in_process_ssl
    import urllib.error
    import urllib.request

    if _in_process_ssl is not False:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with _urlopen(req, timeout, ca_retry=True) as resp:
                _in_process_ssl = True
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            _in_process_ssl = True
            return e.code, e.read().decode("utf-8", "replace")
        except urllib.error.URLError as e:
            if not _needs_https_fallback(e):
                raise RuntimeError(f"HTTPS request failed: {e}") from e
            _in_process_ssl = False
            # Fall through to subprocess fallback below.
        except Exception as e:  # noqa: BLE001 — surface unexpected errors verbatim
            raise RuntimeError(f"HTTPS request failed: {e}") from e

    # Subprocess fallback: embedded Python lacks working ssl.
    venv_python = _resolve_plugin_python()
    if not venv_python:
        raise RuntimeError(
            "KiCad's embedded Python lacks SSL support and no plugin venv "
            "Python was found. Run 'kicad_plugin/setup_plugin.sh' to create one."
        )

    # Build a clean env using an explicit allowlist (mirrors ServerManager).
    clean_env = _subprocess_env()

    try:
        proc = subprocess.run(  # nosec B603 -- input is validated
            [venv_python, "-I", "-c", _SUBPROCESS_SCRIPT, url, json.dumps(headers), str(timeout)],
            input=body,
            capture_output=True,
            timeout=timeout + 5,
            check=False,
            env=clean_env,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"HTTPS subprocess timed out after {timeout}s") from e

    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace")[:500]
        raise RuntimeError(f"HTTPS subprocess crashed (exit {proc.returncode}): {stderr}")

    try:
        out = json.loads(proc.stdout.decode("utf-8", "replace"))
    except json.JSONDecodeError as e:
        raise RuntimeError(f"HTTPS subprocess returned invalid JSON: {e}") from e

    status = out.get("status", 0)
    if status == 0:
        raise RuntimeError(f"HTTPS request failed: {out.get('error', 'unknown error')}")
    return int(status), str(out.get("body", ""))


def _subprocess_sse_stream(
    url: str,
    headers: dict[str, str],
    payload: bytes,
    timeout: float,
    fmt: str,
    on_stream_event: Callable[[dict], None] | None,
) -> dict[str, Any]:
    """Stream an HTTP SSE response through the plugin-venv Python subprocess.

    Mirrors the in-process streaming path when KiCad's embedded Python lacks
    SSL: the subprocess owns the socket (its ``urlopen`` timeout is the same
    per-read deadline as in-process), parses deltas, and relays them over
    stdout via ``SSE-DATA`` / ``SSE-DONE`` / ``SSE-ERROR`` lines.

    Returns the same shape as the in-process ``_stream_*`` methods, including
    the ``{"error": ...}`` convention.
    """
    venv_python = _resolve_plugin_python()
    if not venv_python:
        return {
            "error": (
                "KiCad's embedded Python lacks SSL support and no plugin venv "
                "Python was found. Run 'kicad_plugin/setup_plugin.sh' to create one."
            )
        }

    proc = subprocess.Popen(  # nosec B603 -- input is validated
        [
            venv_python,
            "-u",
            "-I",
            "-c",
            _SUBPROCESS_SSE_SCRIPT,
            url,
            json.dumps(headers),
            str(timeout),
            fmt,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_subprocess_env(),
    )
    if proc.stdin is None or proc.stdout is None:
        proc.kill()
        return {"error": "HTTPS subprocess stream could not be started"}
    try:
        proc.stdin.write(payload)
        proc.stdin.close()
    except OSError as e:
        proc.kill()
        return {"error": f"HTTPS request failed: {e}"}

    if on_stream_event is not None:
        try:
            on_stream_event({"type": "text_start"})
        except Exception as e:  # noqa: BLE001 -- UI callback errors must not kill the turn
            log.error("Subprocess stream event callback error: %s", e)

    done: dict[str, Any] | None = None
    error_result: dict[str, Any] | None = None
    for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        kind, _, body = line.partition(" ")
        if kind == "SSE-DATA" and body:
            try:
                content = json.loads(body).get("content") or ""
            except json.JSONDecodeError:
                continue
            if content and on_stream_event is not None:
                try:
                    on_stream_event({"type": "text_chunk", "content": content})
                except Exception as e:  # noqa: BLE001 -- UI callback errors must not kill the turn
                    log.error("Subprocess text delta callback error: %s", e)
        elif kind == "SSE-DONE" and body:
            try:
                done = json.loads(body)
            except json.JSONDecodeError as e:
                return {"error": f"HTTPS subprocess returned invalid SSE-DONE: {e}"}
        elif kind == "SSE-ERROR" and body:
            try:
                err = json.loads(body)
            except json.JSONDecodeError:
                error_result = {
                    "error": f"HTTPS subprocess returned invalid SSE-ERROR: {body[:200]}"
                }
                break
            if err.get("kind") == "exception":
                error_result = {"error": f"HTTPS request failed: {err['error']}"}
                break
            status = err.get("status")
            if status:
                error_result = {"error": f"HTTP {status}: {err.get('body', '')[:200]}"}
                break
            error_result = {"error": f"HTTPS request failed: {err.get('error', 'unknown error')}"}
            break

    if error_result is not None:
        return error_result
    if done is None:
        stderr_tail = ""
        if proc.stderr is not None:
            stderr_tail = proc.stderr.read().decode("utf-8", "replace")[:500]
        return {
            "error": "HTTPS subprocess stream ended unexpectedly "
            f"(exit {proc.returncode}): {stderr_tail}"
        }
    try:
        proc.wait(timeout=30)  # recycle; the relay exits right after SSE-DONE
    except subprocess.TimeoutExpired:
        proc.kill()

    done_message = done.get("message") or {}
    if not isinstance(done_message, dict):
        done_message = {}
    message: dict[str, Any] = {"content": done_message.get("content", "")}
    if done_message.get("tool_calls"):
        message["tool_calls"] = _normalize_tool_calls(done_message["tool_calls"])
    if done_message.get("reasoning_content"):
        message["reasoning_content"] = done_message["reasoning_content"]
    if on_stream_event is not None:
        try:
            on_stream_event({"type": "text_end"})
        except Exception as e:  # noqa: BLE001 -- UI callback errors must not kill the turn
            log.error("Subprocess stream event callback error: %s", e)

    return {"finish_reason": done.get("finish_reason", "stop"), "message": message}


# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

_PROMPT_HEADER = """\
You are a KiCad assistant — modest, cautious, and proactive.
- Before every task, briefly share your intent and plan with the user.
- When a tool returns unexpected results or errors, pause and ask the user
  for guidance. The user is more experienced at solving circuit design
  problems — defer to their judgment.
- Edit schematics/PCBs via MCP tools.
- Unless asked, never call `save_project_version`, `reload_kicad`,
  `check_kicad_ipc_connection`, or `save_document`.
- The framework handles snapshots and PCB reloads automatically at the end
  of each turn. Never call `reload_kicad` for schematics: KiCad 10 has no
  schematic reload IPC API, so the user must use File → Revert in the
  Schematic Editor (the saved changes are already on disk).
- Never retry a failed tool call with identical arguments; report the error
  or change approach instead of repeating the same call.\
"""

_PROMPT_SCHEMATIC = """\

# Schematic coordinate system
- All coordinates are in **millimetres** with **+X right, +Y DOWN** (KiCad
  schematic screen convention).
- Schematic symbol local coordinates (in .kicad_sym files) use **Y-UP**.
  However, every tool that takes or returns placed-symbol coordinates uses
  Y-DOWN. You only ever reason in Y-DOWN.
- Rotation in symbol (.kicad_sym) files is **counterclockwise (CCW)**.
  0°=unrotated, 90°=tilt left, 180°=flipped, 270°=tilt right.
- The schematic grid is **1.27 mm (50 mil)**. Coordinates are snapped
  automatically; rotation is restricted to 0/90/180/270.
- Default sheet is **A4 (297 x 210 mm)**. For spatial changes, call
  get_schematic_sheet_info once to confirm the actual paper size and the
  recommended drawing area (title-block aware).

# Hard rules (schematic)
- Always call extract_schematic_netlist (or get_schematic_sheet_info) for
  state before making spatial changes. Never invent coordinates.
- Use an absolute path listed under Schematic files in the context block below
  as the schematic_path argument for every editing tool.
- Mutations auto-write a .kicad_sch.bak backup; the framework handles the
  version snapshot and final reload automatically.
- Report errors clearly. Do not silently retry failed tool calls.
- Layout: group via assign_symbols_to_group, review schematic_plan_placement,
  apply via schematic_apply_placement_plan (ask if nothing fits); then
  schematic_plan_wiring → review → schematic_apply_wiring_plan.
"""

_PROMPT_PCB = """\

# PCB coordinate system
- All PCB coordinates are **millimetres**, **+X right, +Y DOWN** (same screen
  convention as schematics).
- Footprint (.kicad_mod) files internally use **Y-DOWN** coordinates.
- Rotation in footprint (.kicad_mod) files is **counterclockwise (CCW)**.
  0°=unrotated, 90°=tilt left, 180°=flipped, 270°=tilt right.
- There is no auto-snap for PCB tools.  Pass coordinates already aligned to
  your board grid.  Typical grids: **0.1 mm or 0.05 mm** for SMD work,
  **1.27 mm (50 mil)** for through-hole.
- PCB layers of interest: ``F.Cu`` / ``B.Cu`` (copper), ``F.SilkS`` /
  ``B.SilkS`` (silkscreen), ``F.Courtyard`` / ``B.Courtyard`` (keep-out),
  ``Edge.Cuts`` (board outline).

# Hard rules (PCB)
- Always call get_board_info + list_footprints before making spatial changes.
  Never invent footprint coordinates.
- Use an absolute path listed under PCB files in the context block below as
  the pcb_path argument for every PCB editing tool.
- Mutations auto-write a .kicad_pcb.bak backup; the framework handles the
  version snapshot and final reload automatically.
- Report errors clearly. Do not silently retry failed tool calls.
- Do not overlap footprint courtyards.  Verify clearances with
  get_footprint_bbox / get_board_bounding_box before committing a move.\
"""

_PROMPT_SKILL_CATALOG = _build_skill_catalog_block()
if _PROMPT_SKILL_CATALOG:
    _PROMPT_PCB = _PROMPT_PCB + "\n\n" + _PROMPT_SKILL_CATALOG


def build_system_prompt(context_block: str) -> str:
    """Assemble the system prompt with both schematic and PCB sections."""
    return _PROMPT_HEADER + _PROMPT_SCHEMATIC + "\n" + _PROMPT_PCB + "\n\n" + context_block


# ---------------------------------------------------------------------------
# MCP HTTP tool caller
# ---------------------------------------------------------------------------


def _parse_mcp_response_text(text: str) -> dict[str, Any]:
    """Parse a FastMCP streamable-http response body.

    The server may reply with either plain JSON (``json_response=True``) or an
    SSE event stream containing ``data: {...}`` lines. Handle both shapes.
    """
    text = text.strip()
    if text.startswith("{") or text.startswith("["):
        return json.loads(text)
    # SSE framing: collect the last `data:` payload (the JSON-RPC reply).
    last_data: str | None = None
    for line in text.splitlines():
        if line.startswith("data:"):
            last_data = line[5:].strip()
    if last_data is None:
        raise json.JSONDecodeError("No JSON or SSE 'data:' frame in response", text, 0)
    return json.loads(last_data)


def _mcp_error_message(result: dict[str, Any]) -> str:
    """Extract a readable message from a failed (``isError: true``) CallToolResult.

    FastMCP pydantic validation failures arrive as prose in a text content
    block; some servers additionally/alternatively attach a structured
    payload.  Prefer a structured ``error``/``message`` when present, then
    join the text blocks, and finally fall back to a concise marker.
    """
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        for key in ("error", "message"):
            value = structured.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        try:
            serialized = json.dumps(structured)
        except (TypeError, ValueError):
            serialized = ""
        if serialized:
            return serialized
    content = result.get("content", [])
    if isinstance(content, list):
        texts = [
            block.get("text", "").strip()
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        joined = "\n".join(text for text in texts if text).strip()
        if joined:
            return joined
    return "MCP tool call failed (server reported isError)"


def call_mcp_tool(
    base_url: str,
    tool_name: str,
    arguments: dict[str, Any],
    timeout: float = 30.0,
) -> dict[str, Any]:
    """
    Call one MCP tool over HTTP and return the result dict.

    Uses urllib (stdlib only) so there is no extra dependency beyond what
    KiCad's bundled Python provides.

    *timeout* is a wall-clock deadline for the whole call.  A long server
    tool (e.g. PNS routing) can stream for minutes while keeping the socket
    alive, so a socket-only timeout would never fire; the deadline is
    enforced here by running the POST on a worker thread and abandoning it
    when the deadline passes.  On abandonment the call returns a
    distinguishable timeout error dict and the worker's late result is
    discarded (issue #176).
    """
    import urllib.error
    import urllib.request

    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
    ).encode()

    url = f"{base_url}/mcp"
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            # FastMCP's streamable-http transport requires the client to
            # advertise both possible reply types or it returns 406.
            "Accept": "application/json, text/event-stream",
        },
        method="POST",
    )

    box: dict[str, Any] = {"done": False, "result": None}

    def _post() -> None:
        """Run the HTTP POST + parse in the worker; never raises."""
        try:
            with _urlopen(req, timeout) as resp:
                body = _parse_mcp_response_text(resp.read().decode())
        except urllib.error.URLError as e:
            box["result"] = {"success": False, "error": f"MCP server unreachable: {e}"}
        except json.JSONDecodeError as e:
            box["result"] = {"success": False, "error": f"Invalid JSON from MCP server: {e}"}
        except Exception as e:  # e.g. read timeout / disconnect escaping urlopen
            # Log the failure kind only — never the arguments/payload, which
            # can carry paths or other local context.
            log.warning("MCP tool call %s failed: %s: %s", tool_name, type(e).__name__, e)
            box["result"] = {
                "success": False,
                "error": f"MCP tool call failed: {type(e).__name__}: {e}",
            }
        else:
            if "error" in body:
                box["result"] = {
                    "success": False,
                    "error": body["error"].get("message", str(body["error"])),
                }
            else:
                result = body.get("result", {})
                # FastMCP marks failed calls (e.g. pydantic validation
                # errors) with isError: true.  Normalize those to a
                # structured failure instead of wrapping the error prose
                # in success: True (issue #195).  The spec types isError
                # as a bool; tolerate a sloppy serializer's string/int
                # truthy variants too — anything else (e.g. "false", 0,
                # None) keeps the strict default: success path.
                if result.get("isError") in (True, "true", "True", 1):
                    box["result"] = {
                        "success": False,
                        "error": _mcp_error_message(result),
                    }
                else:
                    # FastMCP returns content as a list of {type, text} /
                    # {type, image} blocks
                    content = result.get("content", [])
                    image: dict[str, str] | None = None
                    if isinstance(content, list):
                        text = next((b for b in content if b.get("type") == "text"), None)
                        img = next((b for b in content if b.get("type") == "image"), None)
                        if img is not None:
                            image = {
                                "media_type": img.get("mimeType", "image/png"),
                                "data": img.get("data", ""),
                            }
                        if text is not None:
                            # Coerce a null/non-string text value so a
                            # malformed block degrades to the non-JSON
                            # fallback instead of letting TypeError
                            # escape the worker thread.
                            text_content = text.get("text")
                            if not isinstance(text_content, str):
                                text_content = ""
                            try:
                                out = json.loads(text_content)
                            except json.JSONDecodeError:
                                out = {"success": True, "text": text_content}
                            if isinstance(out, dict) and image is not None:
                                out["_image"] = image
                            box["result"] = out
                        elif image is not None:
                            box["result"] = {"success": True, "_image": image}
                        else:
                            box["result"] = result
                    else:
                        box["result"] = result
        finally:
            box["done"] = True

    worker = threading.Thread(target=_post, name=f"mcp-call-{tool_name}", daemon=True)
    worker.start()
    worker.join(timeout)
    if not box["done"]:
        # Deadline exceeded: the worker is still blocked reading the SSE
        # stream.  Return a distinguishable timeout so the caller can record
        # it instead of hanging (or worse, silently dropping) the turn.
        return {
            "success": False,
            "error": f"MCP tool call {tool_name!r} did not complete within {timeout:g} seconds",
            "timed_out": True,
        }
    return box["result"]


def _is_retryable_llm_error(error: str) -> bool:
    """Return True if *error* indicates a transient server-side issue worth retrying."""
    lower = error.lower()
    return any(
        kw in lower
        for kw in (
            "503",
            "429",
            "service_unavailable",
            "service is too busy",
            "rate limit",
        )
    )


@dataclass
class _ToolExecutionState:
    """Per-request framework state for snapshot and reload orchestration."""

    # One snapshot per (project, file) per turn, so a second file edited in
    # the same project still gets its own pre-edit archive.
    snapshotted_paths: set[tuple[str, str]] = field(default_factory=set)
    # Explicit save_project_version/restore_project_version calls report the
    # project-relative files they covered; only those files are suppressed.
    covered_files: dict[str, set[str]] = field(default_factory=dict)
    dirty_paths: set[str] = field(default_factory=set)


# ---------------------------------------------------------------------------
# Background-operation status polling (issue #190)
# ---------------------------------------------------------------------------
#
# sync_symbol_index / sync_footprint_index return immediately and run in a
# server-side thread; the model then polls get_symbol_sync_status /
# get_footprint_sync_status until the operation finishes.  Each poll used to
# be a full LLM round-trip against the turn's iteration cap, so a long sync
# could starve the turn of iterations before any real work happened.  When a
# mapped status tool reports the operation still running, the client now
# blocks on it (see _wait_for_background_op) and hands the model the final
# snapshot, so the whole wait costs one poll round.  Mapped tools must return
# a dict with a truthy "running" key while the operation is in flight.
# _STATUS_POLL_LABELS maps each such tool to its user-facing label (used in
# the progress notices) and is the single source of truth: the mapped set
# derives from the keys, so names and labels can't drift.
_STATUS_POLL_LABELS = {
    "get_symbol_sync_status": "Symbol sync",
    "get_footprint_sync_status": "Footprint sync",
}
_STATUS_POLL_TOOLS = frozenset(_STATUS_POLL_LABELS)

# Interval between client-side re-queries while waiting for a background op.
_STATUS_POLL_INTERVAL_SECONDS = 1.0

# Rate limit for the transient progress notices emitted while blocking on a
# background op: at most one notice per this many elapsed seconds, plus one
# immediately when the wait starts (see _wait_for_background_op), so the user
# sees polling begin right away instead of a silent multi-minute block
# (issue #190 follow-up).
_STATUS_EVENT_INTERVAL_SECONDS = 5.0

# Iteration ceiling for the agentic loop.  This is a guard against an LLM
# that never stops requesting tools, NOT a working budget: legitimate turns
# need a handful of rounds (and status polling blocks client-side instead of
# consuming rounds), so reaching the cap means the loop is genuinely stuck.
# Raised from 20 so that long multi-step turns survive (issue #190).
_MAX_ITERATIONS = 60

# Stop a turn when the same tool call (name + normalized arguments) fails this
# many times in a row: a deterministic failure will not recover by retrying.
_REPEATED_TOOL_FAILURE_THRESHOLD = 2


def _wait_status_text(tool_name: str, result: dict[str, Any]) -> str:
    """One-line transient notice with real sync progress (issue #190).

    Surfaces the latest status snapshot's current/total counters and the
    library currently being processed, e.g.
    "Symbol sync: 342/1250 — Device/R".  Guards: total==0 (sync still
    counting libraries) renders "preparing…" instead of a fraction, and a
    missing/empty current_library drops the trailing dash segment.  The
    label comes from _STATUS_POLL_LABELS (raw tool name if unmapped).
    """

    label = _STATUS_POLL_LABELS.get(tool_name, tool_name)
    current = result.get("current")
    total = result.get("total")
    if total:
        progress = f"{current if current is not None else 0}/{total}"
    else:
        progress = "preparing…"
    library = result.get("current_library")
    if library:
        return f"{label}: {progress} — {library}"
    return f"{label}: {progress}"


def _emit_wait_status_notice(
    on_stream_event: Callable[[dict[str, Any]], None] | None, text: str
) -> None:
    """Emit one transient status notice for a background-op wait (issue #190).

    Uses the same ``{"type": "status", text, color_hex}`` event channel the
    panel renders as notices.  Mirrors _emit_tool_callback's exception
    safety: a UI callback failure must never break the wait loop or the turn.
    """

    if not on_stream_event:
        return
    try:
        on_stream_event({"type": "status", "text": text, "color_hex": _STATUS_EVENT_COLOR_HEX})
    except Exception as e:  # same contract as _emit_tool_callback
        log.error("status event callback error in _emit_wait_status_notice: %s", e)


# Turn-failure categories (issue #191, Plan A)
# ---------------------------------------------------------------------------


class LLMTurnFailure(Enum):
    """Structured category for a turn that ended without a final answer.

    Reported through ``run()``'s ``on_turn_failure`` callback; the panel
    carries the ``.value`` string on the turn_end event so the UI never has
    to infer a failure by matching reply text.
    """

    COMPACTION_ERROR = "compaction_error"
    FRAMEWORK_ERROR = "framework_error"
    LLM_ERROR = "llm_error"
    INTERRUPTED = "interrupted"
    TIMED_OUT = "timed_out"
    REPEATED_TOOL_FAILURE = "repeated_tool_failure"
    ITERATION_CAP = "iteration_cap"
    UNKNOWN_FAILURE = "unknown_failure"


def _signal_turn_failure(
    on_turn_failure: Callable[[LLMTurnFailure], None] | None,
    category: LLMTurnFailure,
) -> None:
    """Fire the turn-failure callback for a fatal exit, if one is wired up."""
    if on_turn_failure is not None:
        on_turn_failure(category)


# ---------------------------------------------------------------------------
# OpenAI-compatible agentic loop
# ---------------------------------------------------------------------------


class LLMClient:
    """
    Drives an agentic conversation loop with tool calls.

    Supports:
      - provider="openai"    → OpenAI chat completions API (and compatible endpoints)
      - provider="anthropic" → Anthropic messages API
      - provider="ollama"    → Ollama native API
      - provider="bedrock"   → Amazon Bedrock OpenAI-compatible endpoint
                               (Bedrock API key bearer token, or AWS SigV4)
    """

    def __init__(self, settings, mcp_base_url: str) -> None:
        self._settings = settings
        self._mcp_base_url = mcp_base_url
        config_dir = getattr(settings, "config_dir", None)
        # Canonical project record written by the panel.  Every project
        # resolution in this process reads the same file the server does.
        self._state_file: str | None = (
            project_state.state_path(config_dir)
            if config_dir
            else project_state.state_file_from_env()
        )
        self._context_tokens: int = getattr(settings, "llm_context_tokens", 128_000)
        self._compact_threshold: float = getattr(settings, "llm_compact_threshold", 0.70)
        self._compact_target_threshold: float = getattr(
            settings, "llm_compact_target_threshold", 0.49
        )
        self._keep_recent_turns: int = getattr(settings, "llm_keep_recent_turns", 4)
        self._max_tokens: int = getattr(settings, "llm_max_tokens", 0)
        # Per-call wall-clock deadline for MCP tool calls (issue #176).
        self._mcp_tool_timeout: float = getattr(settings, "mcp_tool_timeout_seconds", 300)
        self._history: list[dict[str, Any]] = []
        # Tool schema management: full catalog cached per session; only
        # explicitly enabled schemas are sent, in stable catalog order, so the
        # request head stays byte-identical across turns (cache-friendly).
        self._tool_registry: dict[str, dict[str, Any]] | None = None
        self._enabled_tools: set[str] = set()
        # Issue #208: frontmatter-declared tool→skill auto-inject state.  The
        # mapping is derived from _SKILLS_DIR/*.md and built lazily on the
        # first tool call; _injected_skills is session-scoped like the
        # enabled-tool set (cleared by reset(), NOT rebuilt by set_history()).
        self._skill_tool_map: dict[str, _SkillRef] | None = None
        self._injected_skills: set[str] = set()
        self._warned_missing_tool_skills: set[tuple[str, str]] = set()
        # One-shot context-window diagnostics (issue #129).
        self._fixed_overhead_warned: bool = False
        self._budget_warned: bool = False

    def reset(self) -> None:
        """Clear conversation history, enabled-tool set, and one-shot warnings.

        Must not be called while a turn is in flight on another thread: the
        panel serializes chat turns, but other callers need their own
        synchronization around run()/reset()/tool_direct.
        """
        self._history = []
        self._enabled_tools.clear()
        self._injected_skills.clear()
        self._fixed_overhead_warned = False
        self._budget_warned = False
        # self._tool_registry and self._skill_tool_map are kept: the tool
        # catalog and the skill mapping are stable per session.

    def set_base_url(self, url: str | None) -> None:
        """Set the MCP backend base URL after construction.

        The URL is only known once the backend has finished starting, which
        may happen after the client is created (e.g. on panel display before
        the backend came up).

        The backend runs on a dynamically chosen port and may be restarted on
        a new port (plugin ServerManager) without a client rebuild: a changed
        URL invalidates the cached tool registry so the next turn refetches
        from the new endpoint.  The enabled set is session state (persisted
        with the session) and is kept; names the new endpoint no longer
        registers are pruned lazily by ``_build_request_tools`` once the
        catalog is refetched.
        """
        if url == self._mcp_base_url:
            return
        self._tool_registry = None
        self._mcp_base_url = url

    def get_history(self) -> list[dict[str, Any]]:
        """Return a copy of the conversation history for session persistence."""
        return list(self._history)

    def set_history(self, history: list[dict[str, Any]]) -> None:
        """Replace conversation history when restoring a saved session."""
        self._history = list(history)

    def get_enabled_tools(self) -> list[str]:
        """Return the currently enabled tool names (sorted, stable) for persistence."""
        return sorted(self._enabled_tools)

    def set_enabled_tools(self, names: list[str]) -> None:
        """Replace the enabled tool set when restoring a saved session.

        Unconditionally adopts *names*: matched against the catalog lazily —
        ``_build_request_tools`` already filters by ``registry`` membership,
        so names for tools not yet fetched stay inert until the catalog is
        available (same semantics as the fresh-session path).
        """
        self._enabled_tools = set(names)

    def _run_tool_direct(
        self,
        request: dict[str, Any],
        on_tool_call: Callable[[str, dict, Any], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Any:
        """Execute a framework tool_direct request (e.g. auto footprint sync).

        The request itself is not a chat message: it is never sent to the
        LLM and no user text is fabricated for it.  Only the tool call pair
        — an assistant message declaring the call and the role="tool"
        result — is appended to history, shaped exactly like ``run()``
        output, so ``_validate_history`` accepts it, the next request
        exposes it to the LLM, and the session's ``llm_history`` persists
        it across reloads.

        If history is empty, a synthetic user message is prepended first:
        providers (Anthropic) require the first message to have role
        "user".  With non-empty history the first message is already a
        user message (every chat turn and every restored session opens
        with one), so no preamble is needed.

        An execution exception is captured and recorded as a failed result
        instead of propagating: the history pair stays complete and the UI
        callback still fires with the error.
        """
        tool_name = request.get("name") or ""
        args = request.get("arguments") or {}
        if not tool_name:
            log.error("tool_direct: missing tool name")
            return {"success": False, "error": "tool_direct request missing 'name'"}
        call_id = f"fw-{tool_name}-{secrets.token_hex(4)}"

        # Providers require the first message to have role "user".  This
        # only ever fires for an empty history: a framework call is the
        # first thing in a fresh session.  Once any chat turn or session
        # restore exists, history already opens with a user message.
        if not self._history:
            self._history.insert(
                0,
                {
                    "role": "user",
                    "content": FRAMEWORK_PREAMBLE,
                },
            )

        self._history.append(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": tool_name, "arguments": json.dumps(args)},
                    }
                ],
            }
        )
        state = _ToolExecutionState()
        try:
            result = self._execute_tool_with_policy(
                tool_name, args, state, on_tool_call, cancel_event
            )
        except Exception as exc:
            log.error("Direct tool %s failed: %s", tool_name, exc, exc_info=True)
            result = {"success": False, "error": str(exc)}
            self._emit_tool_callback(on_tool_call, tool_name, args, result)
        self._history.append(
            {"role": "tool", "tool_call_id": call_id, "content": json.dumps(result)}
        )
        return result

    def _trim_history(self) -> None:
        """Drop oldest complete turns until history is within the cap.

        A "turn" is one assistant message optionally followed by consecutive
        tool-result messages.  We never split a turn in half, and we never
        drop user messages ahead of assistant turns.
        """
        while len(self._history) > self._max_history:
            # Find the first assistant message and drop it together with any
            # immediately following tool-result messages.
            dropped = False
            for i, msg in enumerate(self._history):
                if msg.get("role") == "assistant":
                    # Count how many consecutive tool messages follow
                    j = i + 1
                    while j < len(self._history) and self._history[j].get("role") == "tool":
                        j += 1
                    del self._history[i:j]
                    dropped = True
                    break
            if not dropped:
                # Fallback: drop the oldest message of any role
                self._history.pop(0)

    def _estimate_tokens(self, messages: list[dict[str, Any]]) -> int:
        """Estimate token count as character count divided by 4 (no external tokenizer)."""
        return sum(len(json.dumps(m)) for m in messages) // 4

    def _dedup_tool_calls(self) -> None:
        """Remove stale duplicate tool calls, keeping only the latest call to each tool.

        Walks history from tail to head. A "tool turn" is one assistant message
        that contains tool_calls plus all immediately-following role=="tool" messages.
        If every tool name in a turn has already been seen in a more-recent turn,
        the entire turn (assistant + its tool results) is deleted.
        """
        seen_tools: set[str] = set()
        i = len(self._history) - 1
        while i >= 0:
            msg = self._history[i]
            if msg.get("role") == "tool":
                i -= 1
                continue
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                # Find the extent of this tool turn: assistant msg at i,
                # followed by consecutive tool messages at i+1 …
                j = i + 1
                while j < len(self._history) and self._history[j].get("role") == "tool":
                    j += 1
                tool_names = {tc["function"]["name"] for tc in msg["tool_calls"]}
                if tool_names.issubset(seen_tools):
                    # All tools in this turn are superseded — drop the whole turn
                    del self._history[i:j]
                    i -= 1
                    continue
                # Keep this turn; mark its tools as seen
                seen_tools.update(tool_names)
            i -= 1

    def _compact_history(
        self,
        system_prompt: str,
        target_summary_chars: int,
        target_history_tokens: int | None = None,
    ) -> bool:
        """Summarise the oldest part of history into a single compact message.

        Runs ``_dedup_tool_calls`` first as a compaction sub-step: superseded
        tool turns are dropped before summarising so both the transcript and
        the preserved block stay lean.

        The tail "pending" block — messages after the last assistant reply,
        i.e. the unanswered user question that just triggered run() — is
        always preserved verbatim and never counts toward the
        ``keep_recent_turns`` budget. Folding the live question into the
        summary is the original #140 bug.

        When ``target_history_tokens`` is given, the most recent
        ``keep_recent_turns`` user turns (user->user boundary; does not include
        the pending block) are kept verbatim from the newest backwards while
        their cumulative size fits ``target_history_tokens`` minus the pending
        block and an 800-char summary floor. Turns that don't fit fold into the
        compactable prefix. The summary budget is then recomputed from the
        ACTUAL preserved-block size, so folding turns releases space back to
        the summary — the pre-deduction cycle that pinned the summary at the
        200-char floor while the question was being dropped (#140) is broken.

        Builds a text-only transcript of the prefix (user/assistant text only;
        tool names noted inline; raw tool results omitted) and asks the LLM to
        summarise it with user intentions and agreements listed first.  When
        the transcript exceeds half the context window it is split at turn
        boundaries (a single turn larger than the budget is hard-split) and
        summarised incrementally: each chunk is summarised together with the
        running summary of the previous chunks (map-reduce).  The summary is
        capped at a quarter of the window and each chunk's budget subtracts
        the running summary plus prompt overhead, so no compaction call can
        itself overflow the window.
        The final summary is hard-clipped to ``target_summary_chars`` at a
        word boundary before storing.

        Returns True on success, False if nothing was compacted or an error occurred.
        """
        self._dedup_tool_calls()

        if not self._history:
            return False  # nothing to compact

        # ---- Locate the tail pending block --------------------------------
        # The pending block is the run of unanswered user messages at the very
        # tail of history — the live question(s) that just triggered run().
        # It is always preserved verbatim and never counts toward the
        # keep_recent_turns budget: folding the live question into the summary
        # is the original #140 bug.
        # Trailing tool messages (tool results with no following assistant
        # reply) are NOT pending — they belong to the preceding assistant turn
        # and may be folded into the prefix by absorption.
        pending_start = len(self._history)
        while pending_start > 0:
            if self._history[pending_start - 1].get("role") == "user":
                pending_start -= 1
            else:
                break

        # ---- Identify the split point ------------------------------------
        # The tail pending block (last assistant reply → end) is always
        # preserved verbatim — it is the unanswered user question that just
        # triggered run(). Folding it into the summary is the original #140
        # bug. It does not count toward keep_recent_turns.
        #
        # From the pending block backwards, keep up to keep_recent_turns
        # complete user turns (user->user boundary; includes each turn's
        # assistant reply and trailing tool-result messages). When a joint
        # history budget is given, fold turns that don't fit into the prefix;
        # otherwise keep them all (only budget-less callers reach here).
        cum = [0] * (len(self._history) + 1)
        for idx, m in enumerate(self._history):
            cum[idx + 1] = cum[idx] + len(json.dumps(m))

        if target_history_tokens is None:
            split_chars = None  # no budget — keep all recent turns
        else:
            pending_tokens = self._estimate_tokens(self._history[pending_start:])
            summary_floor_tokens = _COMPACTION_SUMMARY_FLOOR_CHARS // 4
            split_chars = max(
                4, (target_history_tokens - pending_tokens - summary_floor_tokens) * 4
            )

        new_split = pending_start  # pending always preserved
        acc = 0
        turns_kept = 0
        i = pending_start - 1
        while i >= 0 and turns_kept < self._keep_recent_turns:
            if self._history[i].get("role") == "user":
                turn_chars = cum[new_split] - cum[i]
                if split_chars is not None and acc + turn_chars > split_chars:
                    break  # this and all older turns fold in
                acc += turn_chars
                new_split = i
                turns_kept += 1
            i -= 1
        split_idx = new_split

        if target_history_tokens is not None:
            # Recompute summary budget from the actual preserved block so the
            # account closes (summary + preserved == target_history_tokens
            # modulo clamps). Folding turns shrinks preserved and grows the
            # summary — this breaks the pre-deduction cycle that pinned the
            # summary at the 800-char floor while the live question was being
            # dropped (#140).
            preserved_tokens = self._estimate_tokens(self._history[split_idx:])
            # int() is the final gate: context_tokens * float threshold in
            # _maybe_compact is snapped, but the min() above could still
            # select the float operand if that ever regresses — a float
            # summary budget would crash `summary[:target_summary_chars]`.
            target_summary_chars = int(
                max(
                    _COMPACTION_SUMMARY_FLOOR_CHARS,
                    min(
                        int(self._context_tokens * 0.25 * 4),
                        (target_history_tokens - preserved_tokens) * 4,
                    ),
                )
            )

        prefix = self._history[:split_idx]
        if len(prefix) < 4:
            return False  # nothing worth compacting yet

        # ---- Build text-only transcript of the prefix -----------------------
        lines: list[str] = []
        for msg in prefix:
            role = msg.get("role", "")
            if role == "user":
                content = msg.get("content") or ""
                if isinstance(content, list):
                    content = " ".join(
                        b.get("text", "") for b in content if b.get("type") == "text"
                    )
                lines.append(f"User: {content}")
            elif role == "assistant":
                content = msg.get("content") or ""
                tool_calls = msg.get("tool_calls") or []
                if content:
                    lines.append(f"Assistant: {content}")
                if tool_calls:
                    names = ", ".join(tc["function"]["name"] for tc in tool_calls)
                    lines.append(f"Assistant called tools: {names}")
            # role=="tool" messages are omitted entirely

        # ---- Window safety for every compaction call -------------------------
        # Each compaction call sends preamble + running summary + chunk.
        # Bound the summary at a quarter of the window and subtract summary
        # plus prompt overhead from the per-chunk budget, so no single call
        # exceeds half the window even at the worst case (issue #140).
        target_summary_chars = min(target_summary_chars, int(self._context_tokens * 0.25 * 4))
        head_overhead_chars = 800  # preamble + <session> delimiters, worst case
        target_words = max(50, target_summary_chars // 4)

        # ---- Chunked incremental summarisation ------------------------------
        # Never send more than half the window per compaction call.  The
        # transcript is split at line (turn) boundaries; each chunk is
        # summarised together with the running summary of earlier chunks.
        def _build_prompt(running_summary: str, chunk: str) -> str:
            head = (
                f"Summarize the following KiCad assistant session excerpt in approximately "
                f"{target_words} words.\n"
                "Structure your summary as follows:\n"
                "1. User intentions and agreed proposals (list these first)\n"
                "2. Any other relevant context\n\n"
                "Drop intermediate tool roundtrips, failed attempts, superseded proposals, "
                "and tool-returned data (placements, net lists, positions — those will be "
                "re-fetched from tools when needed).\n\n"
            )
            if running_summary:
                head += (
                    f"Existing partial summary of earlier content:\n{running_summary}\n\n"
                    "Now extend it with the following additional session content:\n\n"
                )
            return head + f"<session>\n{chunk}\n</session>"

        max_chunk_chars = max(
            1_000,
            int(self._context_tokens * 0.5 * 4) - target_summary_chars - head_overhead_chars,
        )
        chunks: list[list[str]] = []
        cur_lines: list[str] = []
        cur_len = 0
        for line in lines:
            if len(line) > max_chunk_chars:
                # One turn alone overflows the per-call budget (e.g. a pasted
                # document): flush the current chunk, hard-split the line at the
                # character boundary so no compaction call exceeds half the
                # window, keeping each part well-formed for summarising.
                if cur_lines:
                    chunks.append(cur_lines)
                    cur_lines, cur_len = [], 0
                for i in range(0, len(line), max_chunk_chars):
                    chunks.append([line[i : i + max_chunk_chars]])
                continue
            if cur_lines and cur_len + len(line) > max_chunk_chars:
                chunks.append(cur_lines)
                cur_lines, cur_len = [], 0
            cur_lines.append(line)
            cur_len += len(line)
        if cur_lines:
            chunks.append(cur_lines)

        summary = ""
        for chunk_lines in chunks:
            compact_prompt = _build_prompt(summary, "\n".join(chunk_lines))

            # ---- Call LLM for this chunk (no tools, short timeout) ---------
            try:
                provider = self._settings.llm_provider
                compaction_history = [{"role": "user", "content": compact_prompt}]
                # Temporarily swap history for the compaction call
                original_history = self._history
                self._history = compaction_history
                if provider == "anthropic":
                    resp = self._call_anthropic(
                        "You are a helpful assistant that summarizes conversations concisely.",
                        [],
                    )
                elif provider == "bedrock":
                    resp = self._call_bedrock(
                        "You are a helpful assistant that summarizes conversations concisely.",
                        [],
                    )
                else:
                    resp = self._call_openai(
                        "You are a helpful assistant that summarizes conversations concisely.",
                        [],
                    )
                self._history = original_history
            except Exception as e:
                self._history = original_history  # type: ignore[possibly-undefined]
                log.warning("History compaction failed: %s", e)
                return False

            if resp.get("error"):
                log.warning("History compaction LLM error: %s", resp["error"])
                return False

            summary = resp.get("message", {}).get("content") or ""
            if not summary:
                return False
            # keep the running summary bounded so the loop terminates
            if len(summary) > target_summary_chars:
                clipped = summary[:target_summary_chars]
                last_space = clipped.rfind(" ")
                if last_space > target_summary_chars // 2:
                    clipped = clipped[:last_space]
                summary = clipped

        if not chunks or not summary:
            # prefix contained nothing summarisable (e.g. only tool messages)
            # or the LLM returned no text — store nothing, report failure
            return False

        # ---- Hard-clip summary to target_summary_chars at a word boundary ---
        if len(summary) > target_summary_chars:
            clipped = summary[:target_summary_chars]
            # Walk back to last space to avoid cutting mid-word
            last_space = clipped.rfind(" ")
            if last_space > target_summary_chars // 2:
                clipped = clipped[:last_space]
            summary = clipped

        # ---- Replace the compactable prefix with the summary message --------
        summary_msg = {
            "role": "user",
            "content": f"[Session summary – earlier context]: {summary}",
        }
        self._history = [summary_msg] + self._history[split_idx:]
        log.debug(
            "History compacted: prefix of %d messages → 1 summary message (%d chars)",
            len(prefix),
            len(summary),
        )
        return True

    def _prune_rollback_history(self) -> None:
        """Prune the history interval invalidated by restore_project_version.

        When the LLM restores a project to an earlier version, everything that
        happened between the save point and the restore is based on state that
        no longer exists.  The whole interval — user turns, assistant text, and
        tool calls/results — is dropped; keeping fragments of it leaves stale
        instructions and orphaned tool calls in the prompt.  The save and
        restore turns themselves stay so the model can see the rollback.

        Nested restores inside the interval are removed with it; the most
        recent resolvable restore wins.  A restore whose result reports an
        error is ignored — nothing was rolled back.

        The cut starts right after the save *result*, so a save batched with
        later calls in the same assistant turn loses those calls' results.
        They are dropped from the save turn in the same pass, keeping the
        rebuilt history pairing-valid without relying on
        ``_validate_history``.
        """

        # ---- Build save-point lookup ------------------------------------------
        # For each save_project_version result, record (project_file, version_id) → index.
        save_points: dict[tuple[str, str], int] = {}
        for i, msg in enumerate(self._history):
            if msg.get("role") != "tool":
                continue
            p_idx = self._find_parent_assistant(i)
            if p_idx is None:
                continue
            parent = self._history[p_idx]
            tc_id = msg.get("tool_call_id")
            for tc in parent.get("tool_calls") or []:
                if tc.get("id") != tc_id:
                    continue
                if tc.get("function", {}).get("name") != "save_project_version":
                    continue
                try:
                    args = json.loads(tc["function"].get("arguments", "{}"))
                    result = json.loads(msg.get("content", "{}"))
                except (json.JSONDecodeError, KeyError, TypeError):
                    continue
                if not isinstance(args, dict) or not isinstance(result, dict):
                    continue
                fp = args.get("project_file", "")
                vid = result.get("version_id", "")
                if fp and vid:
                    save_points[(fp, vid)] = i

        # ---- Scan from tail for restore_project_version ----------------------
        # An unresolvable or failed restore must not stop the scan: an earlier
        # restore may still have a usable save point.
        stale: range | None = None
        save_idx: int | None = None
        for i in range(len(self._history) - 1, -1, -1):
            msg = self._history[i]
            if msg.get("role") != "tool":
                continue
            p_idx = self._find_parent_assistant(i)
            if p_idx is None:
                continue
            parent = self._history[p_idx]
            tc_id = msg.get("tool_call_id")
            for tc in parent.get("tool_calls") or []:
                if tc.get("id") != tc_id:
                    continue
                if tc.get("function", {}).get("name") != "restore_project_version":
                    continue
                try:
                    args = json.loads(tc["function"].get("arguments", "{}"))
                    result = json.loads(msg.get("content", "{}"))
                except (json.JSONDecodeError, KeyError, TypeError):
                    break
                if not isinstance(args, dict):
                    break
                if isinstance(result, dict) and (
                    result.get("success") is False or "error" in result
                ):
                    break  # The restore failed; the interval is still valid.
                found = save_points.get((args.get("project_file", ""), args.get("version_id", "")))
                if found is not None and found + 1 < p_idx:
                    # Everything between the save result and the restore call
                    # describes state that the restore rolled back.
                    stale = range(found + 1, p_idx)
                    save_idx = found
                break
            if stale is not None:
                break

        if stale is None or save_idx is None:
            return

        save_turn_idx = self._find_parent_assistant(save_idx)
        self._history = self._history[: stale.start] + self._history[stale.stop :]
        if save_turn_idx is not None:
            self._trim_save_turn_calls(save_turn_idx)
        log.info("_prune_rollback_history: pruned %d stale messages", len(stale))

    def _trim_save_turn_calls(self, turn_idx: int) -> None:
        """Drop calls of *turn_idx* whose tool results the interval cut removed.

        The interval starts after the save result, so any sibling call issued
        later in the same assistant turn loses its result with the interval.
        Leaving the declaration behind would make pruning depend on a later
        ``_validate_history`` pass to repair its own output.
        """
        msg = self._history[turn_idx]
        tool_calls = msg.get("tool_calls")
        if msg.get("role") != "assistant" or not tool_calls:
            return
        surviving_ids: set[Any] = set()
        j = turn_idx + 1
        while j < len(self._history) and self._history[j].get("role") == "tool":
            surviving_ids.add(self._history[j].get("tool_call_id"))
            j += 1
        kept = [tc for tc in tool_calls if tc.get("id") in surviving_ids]
        if len(kept) == len(tool_calls):
            return
        updated = dict(msg)
        if kept:
            updated["tool_calls"] = kept
        else:
            updated.pop("tool_calls", None)
        if not kept and not updated.get("content"):
            del self._history[turn_idx]
            return
        self._history[turn_idx] = updated

    def _find_parent_assistant(self, tool_result_index: int) -> int | None:
        """Return the index of the assistant message that issued the tool call
        whose result is at *tool_result_index*."""
        for j in range(tool_result_index - 1, -1, -1):
            if self._history[j].get("role") == "assistant":
                return j
        return None

    def _annotate_stale_queries(self) -> None:
        """Annotate query results that became stale due to a later file mutation.

        For each ``file_mutation`` tool result we record the (file_path, categories)
        pairs it invalidates. Then we walk forward and prepend a stale-warning to
        any earlier query result whose category + file_path matches a later mutation.

        This is non-destructive — it only adds a warning prefix, never removes data.
        """
        # ---- 1. Collect (file_path, rippled_categories) for every mutation ----
        mutation_ripples: dict[int, tuple[str, set[str]]] = {}
        for i, msg in enumerate(self._history):
            if msg.get("role") != "tool":
                continue
            p_idx = self._find_parent_assistant(i)
            if p_idx is None:
                continue
            parent = self._history[p_idx]
            tc_id = msg.get("tool_call_id")
            for tc in parent.get("tool_calls") or []:
                if tc.get("id") != tc_id:
                    continue
                name = tc.get("function", {}).get("name", "")
                ripples = MUTATION_RIPPLES.get(name)
                if not ripples:
                    continue
                try:
                    args = json.loads(tc["function"].get("arguments", "{}"))
                except (json.JSONDecodeError, KeyError, TypeError):
                    continue
                if tool_call_is_dry_run(TOOL_POLICIES.get(name), args):
                    continue  # a dry run writes nothing, so nothing goes stale
                fp = _extract_file_path(args)
                if fp:
                    mutation_ripples[i] = (fp, ripples)

        if not mutation_ripples:
            return

        # ---- 2. For each query result, check if a later mutation invalidates it
        annotated = 0
        for i, msg in enumerate(self._history):
            if msg.get("role") != "tool":
                continue
            p_idx = self._find_parent_assistant(i)
            if p_idx is None:
                continue
            parent = self._history[p_idx]
            tc_id = msg.get("tool_call_id")
            for tc in parent.get("tool_calls") or []:
                if tc.get("id") != tc_id:
                    continue
                name = tc.get("function", {}).get("name", "")
                category = QUERY_CATEGORY.get(name)
                if category is None:
                    continue  # not tracked (library query, etc.)
                try:
                    args = json.loads(tc["function"].get("arguments", "{}"))
                except (json.JSONDecodeError, KeyError, TypeError):
                    continue
                q_fp = _extract_file_path(args)
                if not q_fp:
                    continue

                # Check if any LATER mutation on same file invalidates this category
                for m_idx, (m_fp, m_cats) in mutation_ripples.items():
                    if m_idx <= i:
                        continue  # only later mutations matter
                    if m_fp != q_fp:
                        continue
                    if category not in m_cats:
                        continue
                    # Found a matching invalidation
                    content = msg.get("content", "")
                    if not content.startswith(_STALE_PREFIX):
                        msg["content"] = _STALE_PREFIX + content
                        annotated += 1
                    break  # one annotation per query is enough
        if annotated:
            log.info("_annotate_stale_queries: tagged %d stale query result(s)", annotated)

    def _validate_history(self) -> None:
        """Repair orphaned tool_calls in self._history.

        An assistant message that contains ``tool_calls`` must be immediately
        followed by role="tool" messages with matching ``tool_call_id`` values.
        If any are missing (e.g. due to a truncated stream), the API will
        reject the request with HTTP 400.  This method detects and repairs
        such inconsistencies before they reach the LLM.

        Repair strategy for each malformed assistant message:
        * If ALL tool_calls are orphaned → drop the entire assistant message.
        * If SOME are orphaned → strip only the orphaned entries from
          ``tool_calls``, keeping the valid ones and any text content.
        * An empty ``tool_calls`` list is stripped (it is invalid on the wire).
          A textless assistant with such a list is dropped.  Either way, any
          immediately-following ``tool`` messages are dropped too: no id was
          declared, so they cannot be paired and would become orphans.
        """
        i = 0
        removed_count = 0
        while i < len(self._history):
            msg = self._history[i]
            tool_calls = msg.get("tool_calls") if msg.get("role") == "assistant" else None
            if not tool_calls:
                if tool_calls == []:
                    # ``"tool_calls": []`` is rejected by OpenAI-compatible
                    # APIs (min length 1); old sessions may still carry it.
                    # Keep any text as a plain assistant turn.
                    msg = dict(msg)
                    msg.pop("tool_calls", None)
                    removed_count += 1
                    log.warning("_validate_history: removed empty tool_calls at history[%d]", i)
                    if not msg.get("content"):
                        del self._history[i]
                    else:
                        self._history[i] = msg
                        i += 1
                    # No id was declared, so following tool messages have no
                    # parent and must go with the turn (or the stripped key).
                    while i < len(self._history) and self._history[i].get("role") == "tool":
                        del self._history[i]
                    continue
                i += 1
                continue

            # Collect all tool_call_ids declared by this assistant message
            declared_ids: set[str] = set()
            tc_names: dict[str, str] = {}
            for tc in tool_calls:
                tc_id = tc.get("id", "")
                if tc_id:
                    declared_ids.add(tc_id)
                    tc_names[tc_id] = tc.get("function", {}).get("name", "?")

            if not declared_ids:
                i += 1
                continue

            # Collect tool_call_ids from immediately-following tool messages
            satisfied_ids: set[str] = set()
            j = i + 1
            while j < len(self._history) and self._history[j].get("role") == "tool":
                tc_id = self._history[j].get("tool_call_id", "")
                if tc_id:
                    satisfied_ids.add(tc_id)
                j += 1

            orphaned = declared_ids - satisfied_ids
            if not orphaned:
                i = j  # skip past the tool-results we just scanned
                continue

            # Log the corruption
            orphaned_info = ", ".join(f"{tc_names.get(oid, '?')}({oid[:8]}…)" for oid in orphaned)
            log.warning(
                "_validate_history: %d orphaned tool_call(s) at history[%d]: %s",
                len(orphaned),
                i,
                orphaned_info,
            )

            if orphaned == declared_ids:
                # All tool_calls are orphaned — drop the entire assistant message
                log.warning(
                    "_validate_history: dropping assistant message at history[%d] "
                    "(all %d tool_calls orphaned)",
                    i,
                    len(orphaned),
                )
                del self._history[i]
                removed_count += 1
                # Don't advance i — next message slides into this position
                continue

            # Partial corruption — strip only orphaned tool_calls
            surviving = [tc for tc in tool_calls if tc.get("id") not in orphaned]
            log.warning(
                "_validate_history: stripping %d orphaned tool_call(s) from "
                "assistant at history[%d] (%d surviving)",
                len(orphaned),
                i,
                len(surviving),
            )
            msg = dict(msg)  # shallow copy before mutating
            msg["tool_calls"] = surviving
            self._history[i] = msg
            removed_count += 1
            i = j  # skip past the tool-results we scanned

        if removed_count:
            log.warning(
                "_validate_history: repaired %d corrupted assistant turn(s)",
                removed_count,
            )

    def _maybe_compact(
        self, system_prompt: str, on_compacted=None, on_warning=None, tools_est_tokens: int = 0
    ) -> str | None:
        """Manage history purely by token budget.

        Under budget, history is left byte-identical (append-only growth), so
        provider automatic prefix caches stay valid across turns.  All history
        mutation — dedup of superseded tool turns, stale-query annotations, and
        compaction — happens only once the budget is exceeded.

        Usage includes ``tools_est_tokens`` (the loaded tool schemas), so the
        budget reflects the real request size (issue #129).  One-shot warnings
        are emitted through ``on_warning`` when the window is hopelessly small
        (fixed overhead alone over budget) or the budget is exceeded with
        nothing to compact — instead of silently sending an oversized request.

        Assumes provider-side rendering order system → tools → history: the
        fixed head (system + catalog + meta-tools) is the byte-identical cache
        prefix. Keep it stable across turns — never reorder or repopulate the
        enabled-tools segment mid-session; the only mutation the budget check
        performs on the head is evicting enabled tool schemas (described
        below), which is cheap to reverse with enable_tool.

        When the budget is exceeded, enabled tool schemas are trimmed from the
        tail of the request list first (stable catalog order; meta tools are
        never evicted) down to the compaction target — tool schemas are cheap
        and renewable, whereas conversation text is not (issue #133).  Only if
        the request still exceeds the compaction target after eviction is the
        history compacted (issue #133: eviction-first ordering); the preserved
        recent turns are folded into the summary when they alone would overrun
        the joint budget.  If the request cannot fit the real window
        (``llm_context_tokens``) even after eviction and compaction, this
        returns an error string and the caller must not send the request.

        The one exception is ``_prune_rollback_history``: restoring an earlier
        file version invalidates the whole interval since its save point, so
        those messages are removed every turn for correctness regardless of
        budget (rare, restore-only).
        """
        self._prune_rollback_history()

        # ---- Budget check --------------------------------------------------
        system_tokens = len(system_prompt) // 4
        history_tokens = self._estimate_tokens(self._history)
        used = system_tokens + history_tokens + tools_est_tokens
        budget = self._context_tokens * self._compact_threshold

        # Fixed overhead (system + discovery tools) alone over budget: no
        # request can ever fit, regardless of history — surface it once.
        fixed = system_tokens + len(json.dumps(_META_TOOL_DEFS)) // 4
        if fixed > budget and not self._fixed_overhead_warned:
            self._fixed_overhead_warned = True
            msg = (
                f"Context window too small for fixed overhead: system + discovery tools "
                f"≈{fixed} tokens exceeds {self._compact_threshold:.0%} of the configured "
                f"{self._context_tokens}-token window (budget {budget:.0f}). Increase "
                "llm_context_tokens in the settings."
            )
            log.warning("%s", msg)
            if on_warning is not None:
                try:
                    on_warning(msg)
                except Exception as e:
                    log.warning("on_warning callback failed: %s", e)

        if used <= budget:
            return  # well within limits — history stays append-only for cache

        # ---- Over budget: evict enabled tool schemas first -----------------
        # Tool schemas are the cheapest, most renewable part of the request
        # (re-enableable with enable_tool); conversation text is only compacted
        # once the tool set has given all it can (issue #133).  Eviction stops
        # at the compaction target — it never evicts meta tools.
        # Context * float threshold is a float; snap to int so every
        # downstream budget (target_history_tokens, _compact_history's
        # summary chars) stays an integer.  A float target_history_tokens
        # leaks into `summary[:target_summary_chars]` as a slice index and
        # crashes with "slice indices must be integers" (the min() against
        # the int window cap only sometimes lands on the int side).
        target_post_compact = int(self._context_tokens * self._compact_target_threshold)
        # snapshot the initial estimates — eviction and compaction overwrite
        # `tools_est_tokens` / `history_tokens` / `used` below; keep the
        # originals for the single before -> after notice.
        tools_est_before = tools_est_tokens
        history_before = history_tokens
        used_before_evict = used
        evicted = self._evict_tools_to_target(target_post_compact, used)
        if evicted:
            tools_est_tokens = (
                self._enabled_tools_est_tokens() + len(json.dumps(_META_TOOL_DEFS)) // 4
            )
            used = system_tokens + history_tokens + tools_est_tokens

        compacted = False
        if used > target_post_compact:
            # ---- Still over target: compact history ------------------------
            # _compact_history runs dedup as its first sub-step, identifies the
            # tail pending block (messages after the last assistant reply,
            # i.e. the unanswered user question that just triggered run()),
            # always preserves it verbatim, then folds recent turns into the
            # prefix on a user->user boundary until they fit the joint budget.
            # The summary budget is computed AFTER absorption from the actual
            # preserved-block size — folding releases space back to the
            # summary, so the question is never starved out of the prompt
            # (issue #140). Chunks oversized transcripts so no compaction call
            # itself overflows the window.
            target_history_tokens = max(0, target_post_compact - system_tokens - tools_est_tokens)
            compacted = self._compact_history(system_prompt, 0, target_history_tokens)
            self._validate_history()  # compaction rebuilds history; verify integrity

            # Recompute after compaction: history shrank, so the estimate
            # above is stale.
            history_tokens = self._estimate_tokens(self._history)
            used = system_tokens + history_tokens + tools_est_tokens

        if (evicted or compacted) and on_compacted is not None:
            actions = []
            if compacted:
                actions.append("earlier context summarised; recent turns kept verbatim")
            if evicted:
                actions.append(f"tools trimmed: {', '.join(sorted(evicted))}")

            old_size = (
                f"≈{used_before_evict} (system {system_tokens} + tools {tools_est_before} "
                f"+ history {history_before})"
            )
            new_size = (
                f"≈{used} (system {system_tokens} + tools {tools_est_tokens} "
                f"+ history {history_tokens})"
            )
            on_compacted(
                "⟲ Context compressed for budget — "
                + "; ".join(actions)
                + f". {old_size} => {new_size} tokens"
            )
        if (
            not compacted
            and not evicted
            and not self._budget_warned
            and not self._fixed_overhead_warned
        ):
            self._budget_warned = True
            msg = (
                f"Context budget exceeded but history is too short to compact (used ≈{used} "
                f"tokens of budget {budget:.0f}: system {system_tokens} + history "
                f"{history_tokens} + loaded tools {tools_est_tokens}). The next request may "
                "overflow the model window. Increase llm_context_tokens or reduce the tool set."
            )
            log.warning("%s", msg)
            if on_warning is not None:
                try:
                    on_warning(msg)
                except Exception as e:
                    log.warning("on_warning callback failed: %s", e)

        # Annotate stale query results among the preserved turns only — the
        # compacted prefix is summarized, so nothing earlier needs marking.
        # Runs before the overflow abort: annotations persist in history and
        # stay correct for whichever turn eventually sends a request.
        self._annotate_stale_queries()

        # ---- Hard fail: even with every enabled tool evicted the request
        # cannot fit the real window — surface the error, do not send.
        if used > self._context_tokens:
            msg = (
                f"Context window overflow: request needs ≈{used} tokens but the window is "
                f"{self._context_tokens} (system {system_tokens} + history {history_tokens} "
                f"+ tools {tools_est_tokens}). Not sent — increase llm_context_tokens or "
                "reduce the conversation length."
            )
            log.warning("%s", msg)
            if on_warning is not None:
                try:
                    on_warning(msg)
                except Exception as e:
                    log.warning("on_warning callback failed: %s", e)
            return msg

        return None

    def _evict_tools_to_target(self, target_tokens: int, current_used: int) -> list[str]:
        """Evict enabled tool schemas from the tail of the request list.

        Walks the stable catalog order used by ``_build_request_tools``
        backwards (meta tools are never evicted) and disables schemas until
        the estimated request size fits ``target_tokens`` or the enabled set
        is empty.  Returns the names of the evicted tools.
        """
        registry = self._tool_registry or {}
        order = [name for name in registry if name in self._enabled_tools]
        evicted: list[str] = []
        for name in reversed(order):
            if current_used <= target_tokens:
                break
            if name in _META_TOOL_NAMES:
                continue
            self._enabled_tools.discard(name)
            evicted.append(name)
            current_used -= len(json.dumps(registry[name])) // 4
        return evicted

    @staticmethod
    def _tool_result_succeeded(result: Any) -> bool:
        """Return True when *result* represents a successful tool execution."""

        if not isinstance(result, dict):
            return True
        if result.get("success") is False:
            return False
        return "error" not in result

    @staticmethod
    def _get_required_path(
        args: dict[str, Any], tool_name: str, arg_name: str | None
    ) -> str | None:
        """Extract a non-empty path argument required by the tool policy."""

        if not arg_name:
            return None
        value = args.get(arg_name)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
        log.warning("Tool %s is missing required %s argument", tool_name, arg_name)
        return None

    @staticmethod
    def _tool_result_error_text(result: Any) -> str:
        """Return a concise error string for a failed tool result."""

        if isinstance(result, dict):
            error = result.get("error")
            if error:
                return str(error)
            errors = result.get("errors")
            if isinstance(errors, dict) and errors:
                return "; ".join(f"{path}: {message}" for path, message in sorted(errors.items()))
            failed = result.get("failed")
            if isinstance(failed, list) and failed:
                return "failed paths: " + ", ".join(str(path) for path in failed)
        return str(result) if result is not None else "unknown error"

    @staticmethod
    def _format_reload_failure(result: dict[str, Any]) -> str:
        """Render a concise user-facing warning for a failed auto reload."""

        errors = result.get("errors")
        if isinstance(errors, dict) and errors:
            parts = [f"{path}: {message}" for path, message in sorted(errors.items())]
            return "KiCad reload failed: " + "; ".join(parts)
        failed = result.get("failed")
        if isinstance(failed, list) and failed:
            return "KiCad reload failed for: " + ", ".join(str(path) for path in failed)
        return str(result.get("error") or "KiCad reload failed.")

    @staticmethod
    def _emit_tool_callback(
        on_tool_call: Callable[[str, dict, Any], None] | None,
        tool_name: str,
        args: dict[str, Any],
        result: Any,
    ) -> None:
        """Safely notify the UI about a tool execution."""

        if not on_tool_call:
            return
        try:
            on_tool_call(tool_name, args, result)
        except Exception as e:
            log.error("UI callback error in _emit_tool_callback: %s", e)  # must not break the loop

    def _call_mcp_tool_guarded(
        self,
        tool_name: str,
        args: dict[str, Any],
        cancel_event: threading.Event | None,
    ) -> dict[str, Any]:
        """Call one MCP tool with the per-call timeout AND Stop-awareness.

        The actual HTTP call runs on a daemon worker so this method can
        observe *cancel_event* while the transport is blocked reading a
        long-lived SSE stream (issue #176).  On cancellation the call is
        abandoned — its late result is discarded — and a distinguishable
        interruption error dict is returned so the turn records the reason
        instead of dropping the call silently.  The worker only owns the
        socket: all framework/plugin-side logic (snapshot bookkeeping,
        pcbnew post-processing) stays on the caller's thread.
        """
        box: dict[str, Any] = {}
        done = threading.Event()

        def _run() -> None:
            try:
                box["result"] = call_mcp_tool(
                    self._mcp_base_url, tool_name, args, timeout=self._mcp_tool_timeout
                )
            except Exception as e:  # transport safety net — never lose the error
                box["result"] = {
                    "success": False,
                    "error": f"MCP tool call failed: {type(e).__name__}: {e}",
                }
            finally:
                done.set()

        threading.Thread(target=_run, name=f"mcp-guard-{tool_name}", daemon=True).start()

        deadline = time.monotonic() + self._mcp_tool_timeout
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "success": False,
                    "error": f"tool call {tool_name} interrupted by user",
                    "interrupted": True,
                }
            if done.wait(0.05):
                return box["result"]
            # Belt-and-suspenders deadline: call_mcp_tool enforces the same
            # timeout internally, but a caller must never wait longer than the
            # configured threshold even if the transport misbehaves.
            if time.monotonic() >= deadline:
                return {
                    "success": False,
                    "error": (
                        f"tool call {tool_name} did not complete within "
                        f"{self._mcp_tool_timeout:g} seconds"
                    ),
                    "timed_out": True,
                }

    def _skip_remaining_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
        from_index: int,
        on_tool_call: Callable[[str, dict[str, Any], Any], None] | None,
        tool_results: list[dict[str, Any]],
        interrupted: bool,
        reason: str | None = None,
    ) -> None:
        """Record synthetic results for tool calls skipped when a batch aborts.

        When the aborting call (at *from_index*) was interrupted or timed
        out, the rest of the batch is deliberately NOT executed.  Those
        calls still need a recorded result entry: the assistant ``tool_calls``
        message is already in *self._history*, and every ``tool_call_id`` in
        it must have a matching ``role: "tool"`` result or the next turn's
        provider request fails the tool_result pairing (issue #176).
        """
        if reason is None:
            reason = (
                "interrupted by user"
                if interrupted
                else "not executed: a previous tool call in the batch timed out"
            )
        for tc in tool_calls[from_index + 1 :]:
            name = tc["function"]["name"]
            try:
                # ``or "{}"`` also covers providers sending "arguments": null
                # (json.loads(None) would otherwise raise TypeError).
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            result: dict[str, Any] = {
                "success": False,
                "error": f"tool call {name} {reason}",
                "skipped": True,
            }
            if interrupted:
                result["interrupted"] = True
            self._emit_tool_callback(on_tool_call, name, args, result)
            tool_results.append(
                {"role": "tool", "tool_call_id": tc["id"], "content": json.dumps(result)}
            )

    @staticmethod
    def _failure_carrying_markers(result: dict[str, Any], error: str) -> dict[str, Any]:
        """Synthesize a failure dict carrying *result*'s interrupted /
        timed_out marker, so a Stop/deadline that lands during the snapshot
        phase still aborts run()'s tool loop (issue #176)."""
        out: dict[str, Any] = {"success": False, "error": error}
        for flag in ("interrupted", "timed_out"):
            if result.get(flag):
                out[flag] = True
        return out

    def _execute_tool_with_policy(
        self,
        tool_name: str,
        args: dict[str, Any],
        state: _ToolExecutionState,
        on_tool_call: Callable[[str, dict, Any], None] | None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Execute one tool call with framework-managed snapshot tracking.

        *cancel_event* (the panel's Stop signal) is threaded into every MCP
        call so a Stop press during a long tool call is recorded as an
        interruption result instead of silently abandoning the turn.
        """

        policy = get_tool_policy(tool_name)
        path = self._get_required_path(args, tool_name, policy.path_arg)

        # A call whose dry-run flag is truthy writes nothing: no pre-call
        # snapshot, no dirty mark, no coverage tracking.  This holds only for
        # tools whose policy declares ``dry_run_arg``.  ``start_placement_job``
        # declares it because its default is now a read-only dry run; only an
        # explicit ``dry_run=False`` takes the snapshot and writes.
        dry_run = tool_call_is_dry_run(policy, args)

        # Resolve the project once for both the pre-edit snapshot and the
        # post-success coverage tracking of this tool call.
        project_path: str | None = None
        project_error: str | None = None
        if path and not dry_run and (policy.auto_snapshot or policy.track_snapshot):
            project_path, project_error = _resolve_project(path, self._state_file)

        if not dry_run and policy.auto_snapshot:
            if not path:
                return {
                    "success": False,
                    "error": (
                        f"Framework policy for {tool_name} requires a non-empty "
                        f"{policy.path_arg!r} argument."
                    ),
                }
            if project_path is None:
                return {
                    "success": False,
                    "error": project_error
                    or f"No .kicad_pro project file found for {path!r}; reopen the panel and retry.",
                }
            file_key = (project_path, os.path.abspath(path))
            file_relative = _project_relative_path(project_path, path)
            covered = state.covered_files.get(project_path, set())
            if file_key not in state.snapshotted_paths and (
                file_relative is None or file_relative not in covered
            ):
                # Save the document in KiCad first to sync in-memory changes
                # (e.g. from IPC operations) to disk before taking a snapshot.
                save_args = {"file_path": path}
                save_result = self._call_mcp_tool_guarded("save_document", save_args, cancel_event)
                self._emit_tool_callback(on_tool_call, "save_document", save_args, save_result)
                if not self._tool_result_succeeded(save_result):
                    if save_result.get("interrupted") or save_result.get("timed_out"):
                        # Stop / deadline landed during the pre-save: abort the
                        # turn here.  Marching on would give the snapshot and
                        # the main call fresh deadlines (doubling the timeout
                        # window), and the run() loop only aborts on the marker.
                        return self._failure_carrying_markers(
                            save_result,
                            f"Failed to save document before {tool_name}: "
                            f"{save_result.get('error', 'unknown error')}",
                        )
                    log.warning(
                        "save_document failed before %s: %s",
                        tool_name,
                        save_result.get("error", "unknown error"),
                    )

                try:
                    include_files = _snapshot_include_files(project_path, path, self._state_file)
                except ProjectSnapshotUnavailable as exc:
                    # A degraded archive silently drops project files the edit
                    # may touch; fail before the edit tool runs instead.
                    return self._failure_carrying_markers(
                        {},
                        f"Failed to save project version before {tool_name}: {exc}",
                    )
                snapshot_args = {
                    "project_file": project_path,
                    "include_files": include_files,
                }
                snapshot_result = self._call_mcp_tool_guarded(
                    "save_project_version", snapshot_args, cancel_event
                )
                self._emit_tool_callback(
                    on_tool_call, "save_project_version", snapshot_args, snapshot_result
                )
                if not self._tool_result_succeeded(snapshot_result):
                    error = snapshot_result.get("error", "unknown error")
                    return self._failure_carrying_markers(
                        snapshot_result,
                        f"Failed to save project version before {tool_name}: {error}",
                    )
                state.snapshotted_paths.add(file_key)

        result = self._call_mcp_tool_guarded(tool_name, args, cancel_event)

        # Run plugin-side post-process hook (e.g. DRC marker reading via pcbnew)
        if policy.post_process is not None:
            result = policy.post_process(result)

        _img = result.get("_image") if isinstance(result, dict) else None
        if isinstance(_img, dict):
            _img_desc = f"dict(data_len={len(_img.get('data', ''))})"
        else:
            _img_desc = repr(_img)
        log.info(
            "tool_call_flow emit_pre: name=%s result_keys=%s _image=%s",
            tool_name,
            sorted(result.keys()) if isinstance(result, dict) else type(result).__name__,
            _img_desc,
        )
        self._emit_tool_callback(on_tool_call, tool_name, args, result)

        # Mark the path dirty even when the tool call fails: a failed edit may
        # still have partially modified the file (e.g. IPC routing tools), so
        # the end-of-turn reload must still run — keeping the actual refresh
        # consistent with the UI's refresh entry.
        if not dry_run and policy.mark_dirty and path:
            state.dirty_paths.add(path)

        if not self._tool_result_succeeded(result):
            return result

        if not dry_run and policy.track_snapshot and path and project_path is not None:
            covered = state.covered_files.setdefault(project_path, set())
            reported = result.get("files") if isinstance(result, dict) else None
            if isinstance(reported, list):
                for rel in reported:
                    if isinstance(rel, str):
                        covered.add(rel.replace(os.sep, "/"))
        if policy.clear_dirty_paths_arg:
            reload_paths = args.get(policy.clear_dirty_paths_arg, [])
            if isinstance(reload_paths, list):
                for reload_path in reload_paths:
                    if isinstance(reload_path, str):
                        state.dirty_paths.discard(reload_path)
        return result

    # ------------------------------------------------------------------
    # On-demand tool loading (issue #129)
    # ------------------------------------------------------------------

    def _build_tool_catalog_block(self) -> str:
        """One-line-per-tool catalog rendered from the cached registry (never hardcoded).

        Names and summaries come from the MCP registration payload, so new tools
        appear automatically. The block is deterministic per session, keeping
        the request head byte-identical across turns.
        """
        if self._tool_registry is None:
            self._fetch_tool_definitions()
        if self._tool_registry is None:
            # tools/list failed (e.g. backend still starting): never silently
            # run catalog-less — the LLM would enable against names it cannot
            # know, burning the turn on "Unknown tool(s)" errors.
            return (
                "\n\n# Available tools\n"
                "- (tool catalog unavailable: MCP server not reachable — "
                "retry next turn)"
            )
        registry = self._tool_registry or {}
        if not registry:
            return ""
        lines = []
        for tname, tdef in registry.items():  # registration order
            # First non-empty docstring line doubles as the summary; blank
            # leading lines (docstrings that open with a newline) are skipped.
            desc = (tdef["function"].get("description") or "").splitlines()
            first_line = next((line.strip() for line in desc if line.strip()), "")
            # Keep the catalog compact: first sentence only, <= 100 chars.
            summary = first_line.split(".", 1)[0] + "." if "." in first_line else first_line
            lines.append(f"- {tname}: {summary[:100]}")
        return "\n\n# Available tools\n" + "\n".join(lines)

    def _build_request_tools(self) -> list[dict[str, Any]]:
        """Meta-tools plus enabled schemas, in stable catalog registration order.

        Once the catalog is known, enabled names it no longer contains (tools
        the backend stopped registering after a restart) are pruned, so session
        persistence never keeps stale names.  With the catalog still unknown
        the enabled set is left untouched (lazy schema adoption).
        """
        registry = self._tool_registry or {}
        if self._tool_registry is not None:
            self._enabled_tools.intersection_update(registry)
        return list(_META_TOOL_DEFS) + [
            registry[name] for name in registry if name in self._enabled_tools
        ]

    def _enabled_tools_est_tokens(self) -> int:
        """Estimated token cost of enabled schemas (chars/4, matching _estimate_tokens)."""
        registry = self._tool_registry or {}
        enabled_chars = sum(
            len(json.dumps(registry[name])) for name in registry if name in self._enabled_tools
        )
        return enabled_chars // 4

    def _execute_meta_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Execute one of the tool-management meta-tools locally (never sent to MCP)."""
        if name in ("enable_tool", "disable_tool"):
            tools = args.get("tools")
            if not isinstance(tools, list) or not tools:
                return {
                    "success": False,
                    "error": "Pass a non-empty 'tools' list of exact catalog names.",
                }
            names = [str(t).strip() for t in tools]
            if self._tool_registry is None:
                self._fetch_tool_definitions()
            registry = self._tool_registry or {}
            if not registry:
                return {
                    "success": False,
                    "error": "Tool catalog unavailable (MCP server not reachable) — retry next turn.",
                }
            unknown = [t for t in names if t not in registry]
            if unknown:  # atomic: one bad name rejects the whole batch
                return {
                    "success": False,
                    "error": (
                        "Unknown tool(s): "
                        + ", ".join(map(repr, unknown))
                        + " — use exact names from the catalog above."
                    ),
                    "suggestions": {
                        t: difflib.get_close_matches(t, registry.keys(), n=5, cutoff=0.4)
                        for t in unknown
                    },
                }
            if name == "enable_tool":
                missing_policies = get_missing_tool_policies(names)
                if missing_policies:  # atomic: nothing activates without policies
                    return {
                        "success": False,
                        "error": (
                            "Refusing to enable tool(s) with no execution policy: "
                            + ", ".join(missing_policies)
                            + " (server/client mismatch)."
                        ),
                    }
                self._enabled_tools.update(names)
                return {
                    "success": True,
                    "enabled": sorted(names),
                    "note": "Schemas are included in the next request, in catalog order.",
                }
            self._enabled_tools.difference_update(names)
            return {
                "success": True,
                "disabled": sorted(names),
                "note": "Calls to disabled tools are rejected until re-enabled.",
            }

        if name == "get_tool_schema":
            if self._tool_registry is None:
                self._fetch_tool_definitions()
            registry = self._tool_registry or {}
            if not registry:
                return {
                    "success": False,
                    "error": "Tool catalog unavailable (MCP server not reachable) — retry next turn.",
                }
            tools = args.get("tools")
            if tools is not None:  # batch preview (primary interface)
                if not isinstance(tools, list) or not tools:
                    return {
                        "success": False,
                        "error": "Pass a non-empty 'tools' list of exact catalog names.",
                    }
                names = [str(t).strip() for t in tools]
                unknown = [t for t in names if t not in registry]
                if unknown:  # atomic: one bad name rejects the whole batch
                    return {
                        "success": False,
                        "error": (
                            "Unknown tool(s): "
                            + ", ".join(map(repr, unknown))
                            + " — use exact names from the catalog above."
                        ),
                        "suggestions": {
                            t: difflib.get_close_matches(t, registry.keys(), n=5, cutoff=0.4)
                            for t in unknown
                        },
                    }
                previews: dict[str, Any] = {}
                skipped = []
                for t in names:
                    if t in self._enabled_tools:
                        skipped.append(t)
                        previews[t] = {
                            "enabled": True,
                            "note": "Already enabled — schema is in the current context; use it directly.",
                        }
                    else:
                        tdef = registry[t]
                        previews[t] = {
                            "enabled": False,
                            "description": tdef["function"].get("description") or "",
                            "schema": tdef["function"].get("parameters") or {},
                        }
                result: dict[str, Any] = {"success": True, "tools": previews}
                if skipped:
                    result["note"] = (
                        f"{len(skipped)} already-enabled tool(s) skipped — schemas already in context."
                    )
                return result
            if not (args.get("tool_name") or "").strip():
                return {
                    "success": False,
                    "error": "Pass a non-empty 'tools' list (or a single 'tool_name').",
                }
            tool_name = (args.get("tool_name") or "").strip()
            if tool_name in registry:
                if tool_name in self._enabled_tools:
                    return {
                        "success": False,
                        "error": (
                            f"Tool {tool_name!r} is already enabled — its full schema is "
                            "included in the current context; use it directly."
                        ),
                    }
                tdef = registry[tool_name]
                return {
                    "success": True,
                    "tool": tool_name,
                    "enabled": False,
                    "description": tdef["function"].get("description") or "",
                    "schema": tdef["function"].get("parameters") or {},
                }
            suggestions = (
                difflib.get_close_matches(tool_name, registry.keys(), n=5, cutoff=0.4)
                if tool_name
                else []
            )
            return {
                "success": False,
                "error": f"Unknown tool {tool_name!r}. Use exact names from the catalog above.",
                "suggestions": suggestions,
            }
        return {"success": False, "error": f"Unknown meta tool {name!r}"}

    def _execute_or_reject_tool(
        self,
        name: str,
        args: dict[str, Any],
        state: _ToolExecutionState,
        on_tool_call: Callable[[str, dict, Any], None] | None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Dispatch one model tool call: meta tools locally, real tools via policy.

        Enable is not a call gate (PR #173 review): every catalog tool executes
        through the framework policy path even when never enabled — enabling
        only pins the schema into every request (cache/perf optimization).
        Names outside the catalog and tools without an execution policy are
        still refused, guarding against hallucinated names and unhandled
        mutation semantics.

        *cancel_event* (the panel's Stop signal) is forwarded to the policy
        executor so long MCP calls can be interrupted and recorded (issue
        #176).
        """
        if name in _META_TOOL_NAMES:
            result = self._execute_meta_tool(name, args)
            self._emit_tool_callback(on_tool_call, name, args, result)
            return result
        registry = self._tool_registry or {}
        if registry and name not in registry:
            result = {
                "success": False,
                "error": (
                    f"Unknown tool {name!r} — it is not in the catalog; use exact "
                    "names from the catalog above."
                ),
            }
            self._emit_tool_callback(on_tool_call, name, args, result)
            return result
        if name not in TOOL_POLICIES:
            result = {
                "success": False,
                "error": (
                    f"Tool {name!r} has no execution policy (server/client mismatch) — "
                    "refusing to execute it."
                ),
            }
            self._emit_tool_callback(on_tool_call, name, args, result)
            return result
        return self._execute_tool_with_policy(name, args, state, on_tool_call, cancel_event)

    def _wait_for_background_op(
        self,
        tool_name: str,
        args: dict[str, Any],
        result: dict[str, Any],
        cancel_event: threading.Event | None,
        on_stream_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Block on a background-operation status poll until it completes.

        ``sync_symbol_index`` / ``sync_footprint_index`` return immediately
        and run in a server-side thread; ``get_symbol_sync_status`` /
        ``get_footprint_sync_status`` report progress.  If the first status
        call reports the operation still running, this re-queries it here —
        reusing the existing per-call timeout machinery — instead of letting
        every status round-trip count against the turn's iteration cap, a
        long sync could otherwise starve the turn (issue #190).

        The result stays a plain status snapshot, so model-side poll logic is
        unchanged (the model just sees a later point in the sync).  Stop
        (cancel_event) and the per-call timeout budget are honoured; when the
        budget runs out the last snapshot is returned and the model may poll
        again with a fresh budget.  Never synthesizes an error.

        While blocked, rate-limited transient status notices (e.g. "Symbol
        sync: 342/1250 — Device/R") are emitted through *on_stream_event* so
        the user sees real progress instead of a silent multi-minute block;
        nothing is emitted once the wait ends (the result snapshot itself
        carries completion).
        """
        deadline = time.monotonic() + self._mcp_tool_timeout
        started = time.monotonic()
        # Emit the first notice as soon as the wait begins (won't emit at all
        # when the budget is already exhausted — remaining <= 0 below).
        last_status_elapsed = -_STATUS_EVENT_INTERVAL_SECONDS
        while result.get("running"):
            if cancel_event is not None and cancel_event.is_set():
                # Stop was pressed while blocked: abort the turn now (issue
                # #176 semantics) instead of waiting out another LLM round.
                return {
                    "success": False,
                    "error": f"tool call {tool_name} interrupted by user",
                    "interrupted": True,
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.info(
                    "Status wait budget (%g s) exhausted for %s; returning last "
                    "snapshot so the model can poll again.",
                    self._mcp_tool_timeout,
                    tool_name,
                )
                break
            elapsed = time.monotonic() - started
            if elapsed - last_status_elapsed >= _STATUS_EVENT_INTERVAL_SECONDS:
                # Progress from the newest snapshot seen so far (the initial
                # policy result on the first pass, then each re-poll's).
                _emit_wait_status_notice(on_stream_event, _wait_status_text(tool_name, result))
                last_status_elapsed = elapsed
            time.sleep(min(_STATUS_POLL_INTERVAL_SECONDS, remaining))
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "success": False,
                    "error": f"tool call {tool_name} interrupted by user",
                    "interrupted": True,
                }
            result = self._call_mcp_tool_guarded(tool_name, args, cancel_event)
            if result.get("interrupted") or result.get("timed_out"):
                break
        return result

    def _auto_reload_modified_files(
        self,
        state: _ToolExecutionState,
        on_tool_call: Callable[[str, dict, Any], None] | None,
    ) -> str | None:
        """Reload dirty PCBs at turn end, skipping non-reloadable paths.

        Only ``.kicad_pcb`` files (case-insensitive) are supported by
        ``reload_kicad`` for automatic refresh.  ``.kicad_sch`` is manual-only
        on KiCad 10 (the panel already shows File → Revert), ``.kicad_pro`` is
        project bookkeeping managed by KiCad, and unknown extensions must not
        be sent to the tool just to produce a framework warning.  Those paths
        are cleared from the dirty set without an MCP call or callback.
        """

        if not state.dirty_paths:
            return None

        reload_paths = sorted(
            path for path in state.dirty_paths if path.lower().endswith(".kicad_pcb")
        )
        reloadable = set(reload_paths)
        state.dirty_paths.intersection_update(reloadable)
        if not reload_paths:
            return None

        reload_args = {"paths": reload_paths}
        reload_result = call_mcp_tool(
            self._mcp_base_url, "reload_kicad", reload_args, timeout=self._mcp_tool_timeout
        )
        self._emit_tool_callback(on_tool_call, "reload_kicad", reload_args, reload_result)

        if self._tool_result_succeeded(reload_result):
            state.dirty_paths.clear()
            return None
        return self._format_reload_failure(reload_result)

    def _get_skill_tool_map(self) -> dict[str, _SkillRef]:
        """Return the session's frontmatter tool→skill map, built on first use."""
        if self._skill_tool_map is None:
            self._skill_tool_map = _load_skill_tool_mapping()
            self._warn_missing_declared_tools()
        return self._skill_tool_map

    def _warn_missing_declared_tools(self) -> None:
        """Log (once per skill/tool pair) declared tools absent from the registry.

        The mapping is author-declared and may drift from the live MCP
        catalog; a stale name must never crash a turn.  Called at map build
        time and again after every registry (re)fetch so a catalog populated
        after the map was built still surfaces the warning.
        """
        registry = self._tool_registry
        if registry is None or self._skill_tool_map is None:
            return
        for tool, ref in self._skill_tool_map.items():
            if tool in registry:
                continue
            key = (ref.name, tool)
            if key in self._warned_missing_tool_skills:
                continue
            self._warned_missing_tool_skills.add(key)
            log.warning(
                "Skill '%s' declares frontmatter tool '%s' that is not in the "
                "MCP tool registry; auto-inject for that name is disabled",
                ref.name,
                tool,
            )

    def _inject_skill_guides(self, tool_calls: list[dict[str, Any]]) -> None:
        """Append frontmatter-declared skill bodies to history, once per session.

        Called right after a batch of tool results has been appended to
        history, so the assistant ``tool_calls`` message stays contiguous
        with its role:"tool" results (provider pairing requirement).  Only
        tools that actually executed qualify — pre-execution rejections (name
        absent from the catalog / missing execution policy, mirroring
        ``_execute_or_reject_tool``) never trigger an injection.  Skills
        without a ``tools:`` field are never injected; a repeated call to an
        already-injected skill is a pure no-op.
        """
        if not tool_calls:
            return
        mapping = self._get_skill_tool_map()
        if not mapping:
            return
        registry = self._tool_registry or {}
        to_inject: list[_SkillRef] = []
        seen: set[str] = set()
        for tc in tool_calls:
            name = tc.get("function", {}).get("name", "")
            if name not in _META_TOOL_NAMES and (
                name not in TOOL_POLICIES or (registry and name not in registry)
            ):
                continue
            ref = mapping.get(name)
            if ref is None or ref.name in self._injected_skills or ref.name in seen:
                continue
            seen.add(ref.name)
            to_inject.append(ref)
        for ref in to_inject:
            try:
                body = _skill_guide_body(ref.body_path)
            except OSError as e:
                log.warning("Skill auto-inject: cannot read %s: %s", ref.body_path, e)
                continue
            self._history.append(
                {"role": "user", "content": f"[Skill guide: {ref.name}]\n\n{body}"}
            )
            self._injected_skills.add(ref.name)
            log.info(
                "Skill auto-inject: injected '%s' (%d chars) after first declared tool call",
                ref.name,
                len(body),
            )

    def run(
        self,
        user_message: str | dict[str, Any],
        context_block: str,
        on_tool_call: Callable[[str, dict, Any], None] | None = None,
        on_stream_event: Callable[[dict], None] | None = None,
        on_compacted: Callable[[str], None] | None = None,
        on_warning: Callable[[str], None] | None = None,
        images: list[dict[str, Any]] | None = None,
        cancel_event: threading.Event | None = None,
        on_turn_failure: Callable[[LLMTurnFailure], None] | None = None,
    ) -> str:
        """
        Run one engineer request through the agentic loop.

        Args:
            user_message:  The engineer's chat message, or a tool_direct
                           request dict ({"kind": "tool_direct", "name": ...,
                           "arguments": {...}}) for a framework-initiated
                           tool call that skips the LLM entirely.
            context_block: Rendered KiCad context from context_bridge.
            on_tool_call:  Optional callback(tool_name, arguments, result) fired
                           after each tool execution — use this to update the UI.
            on_stream_event: Optional callback(evt) fired for each streaming
                           lifecycle event: text_start / text_chunk / text_end.
            on_compacted:  Optional callback(notice) fired when history
                           compaction summarised part of the conversation —
                           the UI surfaces this as a chat notice.
            on_warning:    Optional callback(notice) for one-shot context-window
                           diagnostics (fixed overhead over budget, budget
                           exceeded with nothing to compact).
            on_turn_failure: Optional callback(category) fired once when the
                           turn ends in a fatal failure (iteration cap, LLM
                           error, tool interrupt/timeout, framework or
                           compaction error).  Carries the structured
                           LLMTurnFailure category so the UI does not have to
                           infer failures from reply text (issue #191); NOT
                           called when the turn completes normally.
            images:        Optional list of dicts {"media_type": "image/png",
                           "data": "<base64>"} attached to this user message.
            cancel_event:  Set by the UI Stop button.  Tool calls observe it
                           while the MCP transport is blocked, so an in-flight
                           long call is recorded as an interruption error entry
                           instead of being silently dropped (issue #176).

        Returns:
            The final assistant text message for display.
        """
        # Framework tool_direct request (e.g. auto footprint sync): route
        # through run() so it shares the turn lifecycle, but never send it
        # to the LLM — execute the call directly and record the tool pair.
        if isinstance(user_message, dict) and user_message.get("kind") == "tool_direct":
            return self._run_tool_direct(user_message, on_tool_call, cancel_event)

        system = (
            build_system_prompt(context_block)
            + self._build_tool_catalog_block()
            + _TOOL_LOADING_PROMPT
        )
        content = self._build_user_content(user_message, images)
        self._history.append({"role": "user", "content": content})
        tools_est = self._enabled_tools_est_tokens() + len(json.dumps(_META_TOOL_DEFS)) // 4
        compact_error = self._maybe_compact(
            system, on_compacted, on_warning=on_warning, tools_est_tokens=tools_est
        )
        if compact_error:
            reply = f"[Error] {compact_error}"
            log.warning("LLM turn failed: %s", reply)
            _signal_turn_failure(on_turn_failure, LLMTurnFailure.COMPACTION_ERROR)
            return reply

        tools = self._build_request_tools()
        missing_policies = get_missing_tool_policies(
            [
                tool["function"]["name"]
                for tool in tools
                if tool["function"]["name"] not in _META_TOOL_NAMES
            ]
        )
        if missing_policies:
            reply = "[Framework error] Tool policy registry is missing entries for: " + ", ".join(
                missing_policies
            )
            log.warning("LLM turn failed: %s", reply)
            _signal_turn_failure(on_turn_failure, LLMTurnFailure.FRAMEWORK_ERROR)
            return reply

        state = _ToolExecutionState()
        reply: str | None = None
        is_final_text = False
        last_failed_tool_key: tuple[str, str] | None = None
        consecutive_failed_attempts = 0

        try:
            for _ in range(_MAX_ITERATIONS):  # guard against infinite loops (issue #190)
                # Rebuild the request tool list every iteration: tools enabled
                # in a previous iteration must have their full schema in the
                # NEXT request, not just in this loop's enabled-set (issue #129).
                tools = self._build_request_tools()
                response = self._call_llm(system, tools, on_stream_event=on_stream_event)

                if response.get("error"):
                    reply = f"[LLM error] {response['error']}"
                    log.warning("LLM turn failed: %s", reply)
                    _signal_turn_failure(on_turn_failure, LLMTurnFailure.LLM_ERROR)
                    break

                message = response.get("message", {})
                tool_calls = message.get("tool_calls") or []

                if not tool_calls:
                    # Final text response
                    reply = message.get("content") or ""
                    is_final_text = True
                    break

                # Execute tool calls
                # Save message, preserving thinking content for DeepSeek models
                msg_to_save = {"role": "assistant"}
                if message.get("content"):
                    msg_to_save["content"] = message["content"]
                if message.get("reasoning_content"):
                    msg_to_save["reasoning_content"] = message["reasoning_content"]
                if message.get("tool_calls"):
                    msg_to_save["tool_calls"] = message["tool_calls"]
                self._history.append(msg_to_save)
                tool_results = []
                result_images: list[dict[str, str]] = []
                aborted_turn = False
                for idx, tc in enumerate(tool_calls):
                    name = tc["function"]["name"]
                    try:
                        args = json.loads(tc["function"].get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}

                    if cancel_event is not None and cancel_event.is_set():
                        # Stop was pressed: record the interruption instead of
                        # executing the tool — the turn must not end with a
                        # silently dropped call (issue #176).
                        result = {
                            "success": False,
                            "error": f"tool call {name} interrupted by user",
                            "interrupted": True,
                            "skipped": True,
                        }
                        self._emit_tool_callback(on_tool_call, name, args, result)
                    else:
                        result = self._execute_or_reject_tool(
                            name, args, state, on_tool_call, cancel_event
                        )

                    if (
                        isinstance(result, dict)
                        and name in _STATUS_POLL_TOOLS
                        and result.get("running")
                        and not result.get("interrupted")
                        and not result.get("timed_out")
                    ):
                        # A status poll for a background operation that is still
                        # running.  Block here (bounded by the per-call timeout)
                        # instead of making the model burn one iteration per poll
                        # round (issue #190); the result stays a plain status
                        # snapshot, so model-side poll logic is unchanged.
                        result = self._wait_for_background_op(
                            name,
                            args,
                            result,
                            cancel_event,
                            on_stream_event=on_stream_event,
                        )

                    # Image-bearing tool results (e.g. export_pcb_layer_image)
                    # carry the PNG as a separate MCP image block.  Peel it off
                    # the JSON text payload and relay it as an OpenAI-style
                    # image_url user message so every provider conversion
                    # (_anthropic_content / _ollama_messages) can see the image.
                    image = None
                    if isinstance(result, dict) and result.get("_image"):
                        image = result.pop("_image")
                    if image:
                        result_images.append(image)

                    tool_results.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": json.dumps(result),
                        }
                    )

                    if isinstance(result, dict) and (
                        result.get("interrupted") or result.get("timed_out")
                    ):
                        # A tool call that timed out or was interrupted ends the
                        # turn with the recorded error.  The result entry stays
                        # in history so the next turn sees why it failed; the
                        # error is NOT fed back to the LLM, because retrying a
                        # multi-minute call would just restart the clock.
                        reply = (
                            f"[Interrupted] {result['error']}"
                            if result.get("interrupted")
                            else f"[Error] {result['error']}"
                        )
                        log.warning("LLM turn failed: %s", reply)
                        _signal_turn_failure(
                            on_turn_failure,
                            LLMTurnFailure.INTERRUPTED
                            if result.get("interrupted")
                            else LLMTurnFailure.TIMED_OUT,
                        )
                        # The rest of the batch is skipped (not executed):
                        # every tool_call_id in the saved assistant message
                        # must still get a recorded result, or the next turn's
                        # provider request fails the tool_result pairing.
                        self._skip_remaining_tool_calls(
                            tool_calls,
                            idx,
                            on_tool_call,
                            tool_results,
                            interrupted=bool(result.get("interrupted")),
                        )
                        aborted_turn = True
                        break

                    if self._tool_result_succeeded(result):
                        last_failed_tool_key = None
                        consecutive_failed_attempts = 0
                    else:
                        call_key = (
                            name,
                            json.dumps(args, sort_keys=True, default=str),
                        )
                        if call_key == last_failed_tool_key:
                            consecutive_failed_attempts += 1
                        else:
                            last_failed_tool_key = call_key
                            consecutive_failed_attempts = 1
                        if consecutive_failed_attempts >= _REPEATED_TOOL_FAILURE_THRESHOLD:
                            error_text = self._tool_result_error_text(result)
                            reply = (
                                f"[Error] Tool '{name}' failed repeatedly with the same "
                                "arguments; stopped to avoid a retry loop. "
                                f"Last error: {error_text}"
                            )
                            log.warning("LLM turn failed: %s", reply)
                            _signal_turn_failure(
                                on_turn_failure, LLMTurnFailure.REPEATED_TOOL_FAILURE
                            )
                            self._skip_remaining_tool_calls(
                                tool_calls,
                                idx,
                                on_tool_call,
                                tool_results,
                                interrupted=False,
                                reason=(
                                    "not executed: an earlier tool call in the batch "
                                    "failed repeatedly with the same arguments"
                                ),
                            )
                            aborted_turn = True
                            break

                self._history.extend(tool_results)
                if result_images and self._settings.llm_supports_vision:
                    self._history.append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "image_url",
                                    "image_url": {
                                        "url": (f"data:{img['media_type']};base64,{img['data']}")
                                    },
                                }
                                for img in result_images
                            ],
                        }
                    )
                # Issue #208: auto-inject frontmatter-declared skill guides.
                # Must run strictly after the whole tool-results batch — a
                # user message between the assistant tool_calls message and
                # its role:"tool" results breaks provider pairing validation.
                self._inject_skill_guides(tool_calls)
                if aborted_turn:
                    break
            else:
                reply = (
                    "[Error] Maximum tool-call iterations reached. Please try a simpler request."
                )
                log.warning("LLM turn failed: %s", reply)
                _signal_turn_failure(on_turn_failure, LLMTurnFailure.ITERATION_CAP)
        finally:
            # Single shared flush for every exit path (final reply, LLM error,
            # iteration cap, or an escaping exception): keep the KiCad reload in
            # sync with the UI refresh display even when tools or the LLM failed.
            # Wrapped so a reload failure can never mask the turn's own result.
            try:
                reload_warning = self._auto_reload_modified_files(state, on_tool_call)
            except Exception as e:
                log.warning("Auto-reload at end of turn failed: %s", e)
                reload_warning = None
            if reload_warning and reply is not None:
                reply = (
                    f"{reply}\n\n[Framework warning] {reload_warning}"
                    if reply
                    else f"[Framework warning] {reload_warning}"
                )

        if is_final_text:
            self._history.append({"role": "assistant", "content": reply})
        if reply is None:
            reply = "[Error] Unknown failure."
            log.warning("LLM turn failed: %s", reply)
            _signal_turn_failure(on_turn_failure, LLMTurnFailure.UNKNOWN_FAILURE)
        return reply

    @staticmethod
    def _build_user_content(
        user_message: str, images: list[dict[str, Any]] | None
    ) -> str | list[dict[str, Any]]:
        """Build the user message content (plain string or multimodal array).

        The canonical format stored in history is OpenAI-style content blocks;
        provider-specific formats (Anthropic / Ollama) are converted at request
        time by _anthropic_content / _ollama_messages.
        """
        if not images:
            return user_message
        blocks: list[dict[str, Any]] = [{"type": "text", "text": user_message}]
        for img in images:
            media = img.get("media_type", "image/png")
            data = img.get("data", "")
            blocks.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{media};base64,{data}"},
                }
            )
        return blocks

    def _fetch_tool_definitions(self) -> list[dict[str, Any]]:
        """Fetch the full tool catalog from the MCP server and cache it per session.

        Returns all converted definitions (consumed by the catalog block,
        enable/disable management, and get_tool_schema); the per-request
        schema set comes from ``_build_request_tools`` (enabled subset +
        meta-tools, in catalog order).
        """
        if self._tool_registry is not None:
            return list(self._tool_registry.values())

        import urllib.error
        import urllib.request

        url = f"{self._mcp_base_url}/mcp"
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        ).encode()
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            method="POST",
        )
        try:
            with _urlopen(req, 10) as resp:
                body = _parse_mcp_response_text(resp.read().decode())
        except Exception as e:
            log.warning(f"Could not fetch tool list: {e}")
            return []

        tools_raw = body.get("result", {}).get("tools", [])
        # Convert MCP tool schema to OpenAI function-call format
        converted = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("inputSchema", {"type": "object", "properties": {}}),
                },
            }
            for t in tools_raw
        ]
        self._tool_registry = {d["function"]["name"]: d for d in converted}
        # The registry may have been populated after the skill map was built
        # (first turn while the backend was still starting): surface the
        # drift warning now that the catalog is known.
        self._warn_missing_declared_tools()
        return converted

    def _call_llm(self, system: str, tools: list[dict], on_stream_event=None) -> dict[str, Any]:
        """Dispatch to the configured LLM provider."""
        provider = self._settings.llm_provider
        tool_names = [t.get("function", {}).get("name", "?") for t in tools]
        total_payload = len(system) + len(json.dumps(self._history)) + len(json.dumps(tools))
        log.info(
            "LLM request — provider=%s model=%s tools=%d (%s) history=%d system=%dB total≈%dB",
            provider,
            self._settings.llm_model,
            len(tools),
            ", ".join(tool_names[:10]) + ("…" if len(tool_names) > 10 else ""),
            len(self._history),
            len(system),
            total_payload,
        )
        self._validate_history()  # guard against corrupted history before every API call

        max_retries = 5
        for attempt in range(max_retries):
            if provider == "ollama":
                if on_stream_event is not None:
                    response = self._stream_ollama(system, tools, on_stream_event)
                else:
                    response = self._call_ollama(system, tools)
            elif provider == "bedrock":
                if on_stream_event is not None:
                    response = self._stream_bedrock(system, tools, on_stream_event)
                else:
                    response = self._call_bedrock(system, tools)
            elif on_stream_event is not None:
                if provider == "anthropic":
                    response = self._stream_anthropic(system, tools, on_stream_event)
                elif self._is_gemini_endpoint():
                    # Google's OpenAI-compatible endpoint streams, but we
                    # deliberately SKIP its SSE streaming path and always use
                    # the non-streaming call. Known compat-layer bugs (verified
                    # against googleapis/python-genai#2868 and
                    # discuss.ai.google.dev#60140):
                    #   1. stream deltas omit the tool_call index field, which
                    #      used to collapse parallel tool calls into one slot
                    #      with concatenated names (e.g.
                    #      "extract_schematic_netlistlist_..."). The
                    #      index-less name rule in _tool_call_slot now covers
                    #      that shape;
                    #   2. stream deltas omit the tool_call id -> empty id in
                    #      the next-turn history is rejected (HTTP 400);
                    #   3. finish_reason comes back "stop" instead of
                    #      "tool_calls", ending the tool loop prematurely.
                    # A local-id generator is community-verified to work
                    # (non-empty id + matching tool_call_id) and would close
                    # #2, but #3 alone still ends the tool loop early, and both
                    # depend on a moving compat layer Google is actively
                    # fixing, so a real streaming fix is on hold (issue #145).
                    # Non-streaming responses carry a genuine model-issued id
                    # and finish_reason, so they are safe.
                    response = self._call_openai(system, tools)
                    if not response.get("error"):
                        on_stream_event({"type": "text_start"})
                        content = response.get("message", {}).get("content")
                        if content:
                            on_stream_event({"type": "text_chunk", "content": content})
                        on_stream_event({"type": "text_end"})
                else:
                    response = self._stream_openai(system, tools, on_stream_event)
            elif provider == "anthropic":
                response = self._call_anthropic(system, tools)
            else:
                response = self._call_openai(system, tools)

            error = response.get("error") if isinstance(response, dict) else None
            if error and _is_retryable_llm_error(error):
                if attempt < max_retries - 1:
                    delay = 1.0 + random.uniform(-0.5, 0.5)  # nosec B311 -- retry jitter, not cryptographic
                    delay = max(0.1, delay)
                    log.warning(
                        "LLM retry %d/%d — waiting %.1fs: %s",
                        attempt + 1,
                        max_retries - 1,
                        delay,
                        error[:120],
                    )
                    time.sleep(delay)
                    continue
            return response

        return response  # unreachable; placate static analysis

    def _build_anthropic_messages(self) -> list[dict]:
        """Convert self._history from OpenAI format to Anthropic message format.

        Consecutive role="tool" messages are batched into a single role="user"
        message with multiple tool_result content blocks — Anthropic requires
        strictly alternating user/assistant roles.
        """
        messages = []
        i = 0
        while i < len(self._history):
            m = self._history[i]
            role = m.get("role")
            if role == "tool":
                # Batch all consecutive tool results into one user message.
                # A plain user text that follows directly (e.g. the next chat
                # message after a tool_direct pair) is folded into the same
                # user message as a text block: Anthropic requires strictly
                # alternating user/assistant roles.
                tool_results = []
                while i < len(self._history) and self._history[i].get("role") == "tool":
                    t = self._history[i]
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": t.get("tool_call_id"),
                            "content": t.get("content"),
                        }
                    )
                    i += 1
                if i < len(self._history) and self._history[i].get("role") == "user":
                    content = self._history[i].get("content") or ""
                    if isinstance(content, str):
                        if content.strip():
                            tool_results.append({"type": "text", "text": content})
                    elif isinstance(content, list):
                        # Multimodal follow-up (e.g. a rendered board image from
                        # export_pcb_layer_image): convert OpenAI-style blocks
                        # to Anthropic blocks and fold into the tool results.
                        converted = self._anthropic_content(content)
                        if isinstance(converted, list):
                            tool_results.extend(converted)
                    i += 1
                messages.append({"role": "user", "content": tool_results})
                continue
            elif role == "assistant" and m.get("tool_calls"):
                # Include any assistant text alongside tool_use blocks
                content_blocks: list[dict[str, Any]] = []
                if m.get("content"):
                    content_blocks.append({"type": "text", "text": m["content"]})
                content_blocks.extend(
                    [
                        {
                            "type": "tool_use",
                            "id": tc["id"],
                            "name": tc["function"]["name"],
                            "input": _anthropic_tool_input(tc["function"].get("arguments")),
                        }
                        for tc in m["tool_calls"]
                    ]
                )
                messages.append({"role": "assistant", "content": content_blocks})
            else:
                messages.append(
                    {"role": role, "content": self._anthropic_content(m.get("content", ""))}
                )
            i += 1
        return messages

    @staticmethod
    def _anthropic_content(content) -> str | list[dict[str, Any]]:
        """Convert OpenAI-style content blocks to Anthropic message format."""
        if isinstance(content, str):
            return content
        blocks: list[dict[str, Any]] = []
        for block in content:
            if block.get("type") == "text":
                blocks.append({"type": "text", "text": block.get("text", "")})
            elif block.get("type") == "image_url":
                url = block.get("image_url", {}).get("url", "")
                if url.startswith("data:"):
                    header, _, data = url.partition(",")
                    media_type = header[5:].split(";")[0]
                    blocks.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": media_type,
                                "data": data,
                            },
                        }
                    )
        return blocks

    def _stream_openai(self, system: str, tools: list[dict], on_stream_event) -> dict[str, Any]:
        """Call OpenAI-compatible API with streaming enabled.

        Uses in-process urllib for true SSE streaming when SSL is available;
        otherwise relays the SSE stream through the plugin-venv Python
        subprocess (_subprocess_sse_stream).  Both paths stream — there is no
        non-streaming fallback here; _call_openai is used only by callers
        that do not provide on_stream_event (e.g. history compaction).
        """
        base = self._settings.llm_base_url or "https://api.openai.com"
        url = self._openai_endpoint_url(base)

        messages = [{"role": "system", "content": system}] + [
            _wire_message(msg) for msg in self._history
        ]
        payload = json.dumps(
            {
                "model": self._settings.llm_model,
                "messages": messages,
                "tools": tools or None,
                "stream": True,
            }
        ).encode()
        headers = self._openai_headers()
        return self._stream_openai_request(url, headers, payload, on_stream_event)

    def _stream_openai_request(
        self, url: str, headers: dict[str, str], payload: bytes, on_stream_event
    ) -> dict[str, Any]:
        """Stream and parse an OpenAI-compatible SSE response.

        Shared by _stream_openai and _stream_bedrock: the caller supplies the
        resolved URL, headers (bearer or SigV4-signed) and request body.
        """
        global _current_reasoning
        _current_reasoning = []
        global _in_process_ssl
        import urllib.error
        import urllib.request

        if _in_process_ssl is not False:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            try:
                with _urlopen(req, 300, ca_retry=True) as resp:
                    _in_process_ssl = True
                    text_parts = []
                    if on_stream_event is not None:
                        on_stream_event({"type": "text_start"})
                    tool_calls_by_index: dict[int, dict] = {}
                    next_slot = 0
                    last_slot: int | None = None
                    finish_reason = "stop"

                    while True:
                        raw = resp.readline()
                        if raw == b"":
                            break
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        _choices = chunk.get("choices") or []
                        if not _choices:
                            continue
                        choice = _choices[0]
                        fr = choice.get("finish_reason")
                        if fr is not None:
                            finish_reason = fr

                        delta = choice.get("delta", {})
                        # Reasoning shims (Mistral / Magistral) stream
                        # content as typed blocks instead of a string; only
                        # text blocks reach the transcript (#386).
                        content = _flatten_stream_content(delta.get("content"))
                        if content:
                            text_parts.append(content)
                            try:
                                on_stream_event({"type": "text_chunk", "content": content})
                            except Exception as e:
                                log.error("Text delta callback error in streaming: %s", e)

                        reasoning = delta.get("reasoning_content")
                        # Some shims send reasoning as blocks too; only
                        # strings can join into the accumulated text (#386).
                        if isinstance(reasoning, str) and reasoning:
                            _current_reasoning.append(reasoning)

                        for tc_delta in delta.get("tool_calls") or []:
                            # Index-less deltas are routed by slot: a named
                            # entry opens a new call, a nameless one continues
                            # the previous call (Gemini shims omit the index,
                            # as does Ollama's native format).
                            idx, next_slot, last_slot = _tool_call_slot(
                                tool_calls_by_index, tc_delta, next_slot, last_slot
                            )
                            if idx not in tool_calls_by_index:
                                tool_calls_by_index[idx] = {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                }
                            tc = tool_calls_by_index[idx]
                            call_id = tc_delta.get("id")
                            if isinstance(call_id, str) and call_id:
                                tc["id"] += call_id
                            elif call_id:
                                log.debug("Skipping non-string tool-call id %r", call_id)
                            fn = tc_delta.get("function") or {}
                            if not isinstance(fn, dict):
                                continue
                            name = fn.get("name")
                            if isinstance(name, str) and name:
                                tc["function"]["name"] += name
                            elif name:
                                log.debug("Skipping non-string tool name %r", name)
                            arguments = fn.get("arguments")
                            if arguments:
                                if isinstance(arguments, str):
                                    tc["function"]["arguments"] += arguments
                                else:
                                    # Object-style delta (Ollama /v1, LM Studio,
                                    # llama.cpp): serialize once instead of
                                    # concatenating a dict onto a str.
                                    tc["function"]["arguments"] = _normalize_tool_arguments(
                                        arguments
                                    )

                    tool_calls = [tool_calls_by_index[k] for k in sorted(tool_calls_by_index)]
                    message: dict[str, Any] = {"content": "".join(text_parts)}
                    if tool_calls:
                        message["tool_calls"] = tool_calls
                    if _current_reasoning:
                        message["reasoning_content"] = "".join(_current_reasoning)
                    if on_stream_event is not None:
                        on_stream_event({"type": "text_end"})
                    return {"finish_reason": finish_reason, "message": message}

            except urllib.error.HTTPError as e:
                return {"error": f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}"}
            except urllib.error.URLError as e:
                if not _needs_https_fallback(e):
                    return {"error": f"HTTPS request failed: {e}"}
                _in_process_ssl = False
                # Fall through to subprocess streaming below.
            except Exception as e:
                return {"error": f"Streaming request failed: {e}"}

        # In-process SSL unavailable: stream via the plugin-venv Python subprocess.
        return _subprocess_sse_stream(
            url, headers, payload, timeout=300, fmt="openai", on_stream_event=on_stream_event
        )

    def _ollama_messages(self) -> list[dict[str, Any]]:
        """Convert self._history to Ollama /api/chat message format.

        Multimodal history (OpenAI-style image_url blocks) is flattened: text
        becomes a plain string and base64 images are attached via the
        per-message ``images`` field (supported by all Ollama versions).
        """
        out: list[dict[str, Any]] = []
        for msg in self._history:
            content = msg.get("content", "")
            images: list[str] = []
            if isinstance(content, list):
                text_parts: list[str] = []
                for block in content:
                    if block.get("type") == "text":
                        text_parts.append(block.get("text", ""))
                    elif block.get("type") == "image_url":
                        url = block.get("image_url", {}).get("url", "")
                        if url.startswith("data:"):
                            _, _, data = url.partition(",")
                        else:
                            data = url
                        images.append(data)
                content = "\n".join(p for p in text_parts if p)
            converted = _wire_message(msg)
            converted["content"] = content
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                # Ollama's native API requires arguments as JSON objects; the
                # internal representation is always a JSON string.
                outbound: list[Any] = []
                for tc in msg["tool_calls"]:
                    fn = tc.get("function") if isinstance(tc, dict) else None
                    if not isinstance(fn, dict):
                        outbound.append(tc)
                        continue
                    outbound.append(
                        {
                            **tc,
                            "function": {
                                **fn,
                                "arguments": _to_ollama_tool_arguments(fn.get("arguments")),
                            },
                        }
                    )
                converted["tool_calls"] = outbound
            if images:
                converted["images"] = images
            out.append(converted)
        return out

    def _stream_ollama(self, system: str, tools: list[dict], on_stream_event) -> dict[str, Any]:
        """Call Ollama native API with streaming enabled.

        Uses the Ollama /api/chat endpoint with ``stream: true``.
        Ollama returns newline-delimited JSON (NDJSON), not SSE.
        Since Ollama runs on localhost, no SSL fallback is needed.
        """
        base = (self._settings.llm_base_url or "http://localhost:11434").rstrip("/")
        url = f"{base}/api/chat"

        messages = [{"role": "system", "content": system}] + self._ollama_messages()
        payload_dict: dict[str, Any] = {
            "model": self._settings.llm_model,
            "messages": messages,
            "tools": tools or None,
            "stream": True,
            "options": {"num_ctx": self._context_tokens},
        }
        if self._max_tokens > 0:
            payload_dict["options"]["num_predict"] = self._max_tokens
        payload = json.dumps(payload_dict).encode()
        headers = {"Content-Type": "application/json"}

        import urllib.error
        import urllib.request

        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with _urlopen(req, 300) as resp:
                text_parts = []
                thinking_parts: list[str] = []
                pending_whitespace: list[str] = []

                def emit_text(chunk_text: str) -> None:
                    if on_stream_event is None:
                        return
                    try:
                        on_stream_event({"type": "text_chunk", "content": chunk_text})
                    except Exception as e:
                        log.error("Text delta callback error in Ollama streaming: %s", e)

                if on_stream_event is not None:
                    on_stream_event({"type": "text_start"})
                tool_calls_by_index: dict[int, dict] = {}
                next_slot = 0
                last_slot: int | None = None
                finish_reason = "stop"

                while True:
                    raw = resp.readline()
                    if raw == b"":
                        break
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    done = bool(chunk.get("done"))

                    msg = chunk.get("message")
                    if not isinstance(msg, dict):
                        # e.g. an /api/generate-style payload (bare string) or a
                        # truncated chunk — nothing to accumulate.
                        msg = None
                    if msg is not None:
                        content = msg.get("content")
                        if isinstance(content, str):
                            if content:
                                text_parts.append(content)
                                if on_stream_event is not None:
                                    if content.strip():
                                        emit_text("".join(pending_whitespace) + content)
                                        pending_whitespace.clear()
                                    else:
                                        pending_whitespace.append(content)
                        elif content:
                            # Some compatible endpoints return content blocks
                            # (list/dict).  Joining them would raise TypeError
                            # and JSON-pasting them would corrupt the chat text.
                            log.warning(
                                "Ignoring non-string content in Ollama stream (%s)",
                                type(content).__name__,
                            )

                        thinking = msg.get("thinking")
                        if isinstance(thinking, str) and thinking:
                            thinking_parts.append(thinking)

                        raw_tool_calls = msg.get("tool_calls")
                        if raw_tool_calls is not None and not isinstance(raw_tool_calls, list):
                            log.warning(
                                "Ignoring non-list tool_calls in Ollama stream (%s)",
                                type(raw_tool_calls).__name__,
                            )
                            raw_tool_calls = None
                        for tc_delta in raw_tool_calls or []:
                            # Ollama nests the call index inside `function`
                            # (older releases omit it and send one complete call
                            # per chunk); _tool_call_slot honours either and
                            # gives every index-less named entry its own slot
                            # instead of merging into slot 0 (#234).
                            idx, next_slot, last_slot = _tool_call_slot(
                                tool_calls_by_index, tc_delta, next_slot, last_slot
                            )
                            if idx not in tool_calls_by_index:
                                tool_calls_by_index[idx] = {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                }
                            tc = tool_calls_by_index[idx]
                            call_id = tc_delta.get("id")
                            if isinstance(call_id, str) and call_id:
                                tc["id"] += call_id
                            elif call_id:
                                log.debug("Skipping non-string tool-call id %r", call_id)
                            fn = tc_delta.get("function") or {}
                            if not isinstance(fn, dict):
                                continue
                            name = fn.get("name")
                            if isinstance(name, str) and name:
                                tc["function"]["name"] += name
                            elif name:
                                log.debug("Skipping non-string tool name %r", name)
                            arguments = fn.get("arguments")
                            if arguments:
                                if isinstance(arguments, str):
                                    tc["function"]["arguments"] += arguments
                                else:
                                    # Ollama's native /api/chat sends arguments
                                    # as a JSON object, not a serialized string:
                                    # dumping once replaces the empty
                                    # accumulator instead of raising TypeError
                                    # on str + dict (#232).
                                    tc["function"]["arguments"] = _normalize_tool_arguments(
                                        arguments
                                    )

                    if done:
                        # The final chunk may also carry the last assistant
                        # message (content and/or tool calls); it was consumed
                        # above before leaving the stream (#272).  Ollama emits
                        # that message as a delta (empty content, calls sent
                        # once), so accumulating it is not double-counting; a
                        # shim that repeats the cumulative message is out of
                        # contract.
                        finish_reason = chunk.get("done_reason", "stop")
                        break

                # A stream can end without a done chunk (connection closed or
                # truncated); the calls accumulated so far are still usable.
                if tool_calls_by_index:
                    finish_reason = "tool_calls"

                tool_calls = [tool_calls_by_index[k] for k in sorted(tool_calls_by_index)]
                content_text = "".join(text_parts)
                thinking_text = "".join(thinking_parts)
                used_thinking = False
                # Some models answer only in ``message.thinking``, which would
                # otherwise leave the assistant message blank.  Treat that
                # reasoning as the reply when no content was produced — but
                # never for a tool-call turn (even an unparsable one), whose
                # content must stay empty.
                if (
                    not tool_calls
                    and finish_reason != "tool_calls"
                    and not content_text.strip()
                    and thinking_text.strip()
                ):
                    content_text = thinking_text
                    used_thinking = True
                if (tool_calls or finish_reason == "tool_calls") and not content_text.strip():
                    # Whitespace-only content on a tool-call turn is noise: the
                    # UI and history must show nothing for that message.
                    content_text = ""
                    pending_whitespace.clear()
                message: dict[str, Any] = {"content": content_text}
                if tool_calls:
                    message["tool_calls"] = tool_calls
                if on_stream_event is not None:
                    if used_thinking:
                        # Buffered whitespace would duplicate the fallback text.
                        emit_text(content_text)
                    elif pending_whitespace:
                        # No fallback: keep the streamed text equal to content.
                        emit_text("".join(pending_whitespace))
                    on_stream_event({"type": "text_end"})
                return {"finish_reason": finish_reason, "message": message}

        except urllib.error.HTTPError as e:
            # HTTPError is a URLError subclass; surface the reason phrase and
            # (crucially) the provider's body instead of a bare status code.
            try:
                body = e.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001 -- the body is best-effort context
                body = ""
            detail = f"HTTP {e.code}: {body}" if body else f"HTTP {e.code}: {e.reason}"
            return {"error": f"Ollama request failed: {detail}"}
        except urllib.error.URLError as e:
            return {"error": f"Ollama request failed: {e}"}
        except Exception as e:
            return {"error": f"Ollama streaming request failed: {e}"}

    def _stream_anthropic(self, system: str, tools: list[dict], on_stream_event) -> dict[str, Any]:
        """Call Anthropic API with streaming enabled.

        Uses in-process urllib for true SSE streaming when SSL is available;
        otherwise relays the SSE stream through the plugin-venv Python
        subprocess (_subprocess_sse_stream, fmt="anthropic").  Both paths
        stream — there is no non-streaming fallback here; _call_anthropic is
        used only by callers without on_stream_event (e.g. history compaction).
        """
        global _in_process_ssl
        import urllib.error
        import urllib.request

        base = (self._settings.llm_base_url or "https://api.anthropic.com").rstrip("/")
        # Accept full endpoint URL or bare hostname — only append the default
        # path when the user hasn't already specified one.
        if "/v1/messages" in base:
            url = base
        elif base.endswith("/v1"):
            url = f"{base}/messages"
        else:
            url = f"{base}/v1/messages"
        anthropic_tools = [
            {
                "name": t["function"]["name"],
                "description": t["function"].get("description", ""),
                "input_schema": t["function"].get("parameters", {}),
            }
            for t in tools
        ]
        messages = self._build_anthropic_messages()
        payload: dict[str, Any] = {
            "model": self._settings.llm_model,
            "system": system,
            "messages": messages,
            "stream": True,
            # Anthropic API requires max_tokens on every request; compatible
            # gateways reject requests without it (400 InvalidParameter).
            "max_tokens": self._max_tokens or _ANTHROPIC_DEFAULT_MAX_TOKENS,
        }
        if anthropic_tools:
            payload["tools"] = anthropic_tools
        encoded = json.dumps(payload).encode()
        headers = self._anthropic_headers()

        if _in_process_ssl is not False:
            req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
            try:
                with _urlopen(req, 300, ca_retry=True) as resp:
                    _in_process_ssl = True
                    if on_stream_event is not None:
                        on_stream_event({"type": "text_start"})
                    text_blocks: dict[int, str] = {}
                    tool_blocks: dict[int, dict] = {}
                    stop_reason = "end_turn"
                    current_event = ""

                    while True:
                        raw = resp.readline()
                        if raw == b"":
                            break
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if line.startswith("event:"):
                            current_event = line[6:].strip()
                            continue
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        try:
                            event_data = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        etype = event_data.get("type", current_event)

                        if etype == "content_block_start":
                            idx = event_data.get("index", 0)
                            block = event_data.get("content_block", {})
                            btype = block.get("type")
                            if btype == "text":
                                text_blocks[idx] = block.get("text", "")
                            elif btype == "tool_use":
                                tool_blocks[idx] = {
                                    "id": block.get("id", ""),
                                    "name": block.get("name", ""),
                                    "input_json": "",
                                }

                        elif etype == "content_block_delta":
                            idx = event_data.get("index", 0)
                            delta = event_data.get("delta", {})
                            dtype = delta.get("type")
                            if dtype == "text_delta":
                                chunk = delta.get("text", "")
                                text_blocks[idx] = text_blocks.get(idx, "") + chunk
                                if chunk:
                                    try:
                                        on_stream_event({"type": "text_chunk", "content": chunk})
                                    except Exception as e:
                                        log.error("Anthropic text delta callback error: %s", e)
                            elif dtype == "input_json_delta":
                                partial = delta.get("partial_json", "")
                                if idx in tool_blocks:
                                    tool_blocks[idx]["input_json"] += partial

                        elif etype == "message_delta":
                            delta = event_data.get("delta", {})
                            sr = delta.get("stop_reason")
                            if sr:
                                stop_reason = sr

                        elif etype == "error":
                            err = event_data.get("error", {})
                            return {
                                "error": f"Anthropic stream error: {err.get('message', str(err))}"
                            }

                    full_text = "\n".join(text_blocks[k] for k in sorted(text_blocks))
                    tool_calls = []
                    for k in sorted(tool_blocks):
                        tb = tool_blocks[k]
                        try:
                            inp = json.loads(tb["input_json"]) if tb["input_json"] else {}
                        except json.JSONDecodeError:
                            inp = {}
                        tool_calls.append(
                            {
                                "id": tb["id"],
                                "type": "function",
                                "function": {
                                    "name": tb["name"],
                                    "arguments": json.dumps(inp),
                                },
                            }
                        )
                    message_out: dict[str, Any] = {"content": full_text}
                    if tool_calls:
                        message_out["tool_calls"] = tool_calls
                    finish = "tool_calls" if tool_calls else "stop"
                    if stop_reason == "max_tokens":
                        finish = "stop"
                    if on_stream_event is not None:
                        on_stream_event({"type": "text_end"})
                    return {"finish_reason": finish, "message": message_out}

            except urllib.error.HTTPError as e:
                return {"error": f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}"}
            except urllib.error.URLError as e:
                if not _needs_https_fallback(e):
                    return {"error": f"HTTPS request failed: {e}"}
                _in_process_ssl = False
                # Fall through to subprocess streaming below.
            except Exception as e:
                return {"error": f"Streaming request failed: {e}"}

        # In-process SSL unavailable: stream via the plugin-venv Python subprocess.
        return _subprocess_sse_stream(
            url, headers, encoded, timeout=300, fmt="anthropic", on_stream_event=on_stream_event
        )

    def _user_agent(self) -> str:
        """User-Agent for OpenAI/Anthropic requests: the llm_user_agent
        setting value (defaults to the proven python-requests UA, issue
        #149). The plugin constant is only a safety net for empty settings
        (legacy in-memory objects)."""
        return getattr(self._settings, "llm_user_agent", "") or _LLM_USER_AGENT

    def _anthropic_headers(self) -> dict[str, str]:
        """Build headers for Anthropic-compatible endpoints with optional auth."""
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "User-Agent": self._user_agent(),
        }
        if self._settings.llm_api_key:
            headers["x-api-key"] = self._settings.llm_api_key
        return headers

    def _is_gemini_endpoint(self) -> bool:
        """True when the configured base URL targets Google's OpenAI-compatible
        endpoint (generativelanguage.googleapis.com). Detection is URL-based
        rather than provider-tagged because the SSE bugs this works around (see
        _call_llm) belong to Google's compat layer, not to any local provider
        label. An empty base URL (default OpenAI endpoint) is not Gemini."""
        base = (self._settings.llm_base_url or "").rstrip("/")
        return "generativelanguage.googleapis.com" in base

    def _openai_headers(self) -> dict[str, str]:
        """Build headers for OpenAI-compatible endpoints with optional auth."""
        headers = {"Content-Type": "application/json", "User-Agent": self._user_agent()}
        if self._settings.llm_api_key:
            headers["Authorization"] = f"Bearer {self._settings.llm_api_key}"
        return headers

    @staticmethod
    def _openai_endpoint_url(base: str) -> str:
        """Resolve the chat-completions URL for an OpenAI-compatible base.

        Accepts either a server root (e.g. "https://api.openai.com") or a
        full endpoint URL (e.g. ".../v1/chat/completions"); only appends the
        default path when the user hasn't already specified one.
        """
        base = base.rstrip("/")
        if "/chat/completions" in base:
            return base
        if base.endswith("/v1"):
            return f"{base}/chat/completions"
        if base.endswith("/openai"):
            # Gemini's OpenAI-compatible shim: <v1beta/openai> already
            # pins the API version, so the endpoint is .../chat/completions,
            # not .../v1/chat/completions.
            return f"{base}/chat/completions"
        return f"{base}/v1/chat/completions"

    def _openai_payload(self, system: str, tools: list[dict], stream: bool) -> bytes:
        """Build the OpenAI-compatible chat-completions request body."""
        messages = [{"role": "system", "content": system}] + [
            _wire_message(msg) for msg in self._history
        ]
        payload_dict: dict[str, Any] = {
            "model": self._settings.llm_model,
            "messages": messages,
            "tools": tools or None,
        }
        if stream:
            payload_dict["stream"] = True
        if self._max_tokens > 0:
            payload_dict["max_tokens"] = self._max_tokens
        return json.dumps(payload_dict).encode()

    def _openai_request(
        self, url: str, headers: dict[str, str], payload: bytes, label: str = "OpenAI"
    ) -> dict[str, Any]:
        """POST an OpenAI-compatible request and parse the (non-streaming) reply."""
        try:
            status, text = _https_post_json(url, headers, payload, timeout=300)
        except RuntimeError as e:
            return {"error": str(e)}

        if status >= 400:
            return {"error": f"HTTP {status}: {text[:200]}"}
        try:
            body = json.loads(text)
        except json.JSONDecodeError as e:
            return {"error": f"Invalid JSON from {label}: {e}"}

        if not isinstance(body, dict):
            return {"error": f"Unexpected response from {label}: {text[:200]}"}

        _choices = body.get("choices") or []
        if not _choices:
            return {"error": f"{label} response contained no choices"}
        choice = _choices[0]
        message = choice.get("message", {})
        # Some providers return content as typed blocks even without
        # streaming; keep history text-only so downstream slicing works
        # (#386).  None/str keep their existing pass-through behavior.
        if isinstance(message, dict):
            content = message.get("content")
            if content is not None and not isinstance(content, str):
                message["content"] = _flatten_stream_content(content)
        # Ollama's OpenAI-compatible endpoint (/v1/chat/completions) returns
        # tool-call arguments as JSON objects; normalize the copy we hand back
        # so downstream json.loads(arguments) works.
        if isinstance(message, dict) and message.get("tool_calls"):
            message = {**message, "tool_calls": _normalize_tool_calls(message["tool_calls"])}
        return {
            "finish_reason": choice.get("finish_reason", "stop"),
            "message": message,
        }

    def _call_openai(self, system: str, tools: list[dict]) -> dict[str, Any]:
        base = self._settings.llm_base_url or "https://api.openai.com"
        url = self._openai_endpoint_url(base)
        payload = self._openai_payload(system, tools, stream=False)
        headers = self._openai_headers()
        return self._openai_request(url, headers, payload)

    def _bedrock_region(self) -> str:
        return (getattr(self._settings, "llm_aws_region", "") or "us-east-1").strip()

    def _bedrock_base_url(self) -> str:
        """Default base URL for Amazon Bedrock's runtime endpoint.

        An explicit llm_base_url still overrides this (e.g. a VPC endpoint).
        Bedrock's OpenAI-compatible endpoint only serves the OpenAI OSS
        models, so Claude requests use the native InvokeModel API under this
        host; the model-specific path is appended per request.
        """
        return f"https://bedrock-runtime.{self._bedrock_region()}.amazonaws.com"

    def _bedrock_headers(self, url: str, payload: bytes) -> dict[str, str]:
        """Headers for a Bedrock request, choosing the auth method.

        If an AWS access key id + secret are configured, the request is signed
        with SigV4; otherwise the API Key field is sent as a Bedrock API key
        (bearer token). Signing needs the final payload bytes, so this is
        called after the body is built (unlike _openai_headers).
        """
        base = {"Content-Type": "application/json", "User-Agent": self._user_agent()}
        access = (getattr(self._settings, "llm_aws_access_key_id", "") or "").strip()
        secret = (getattr(self._settings, "llm_aws_secret_access_key", "") or "").strip()
        if access and secret:
            token = (getattr(self._settings, "llm_aws_session_token", "") or "").strip()
            return _aws_sigv4_headers(
                "POST", url, self._bedrock_region(), "bedrock", access, secret, token, payload, base
            )
        if self._settings.llm_api_key:
            base["Authorization"] = f"Bearer {self._settings.llm_api_key}"
        return base

    def _bedrock_invoke_url(self) -> str:
        """Build the Bedrock InvokeModel URL for the configured model.

        The model id becomes a path segment, so characters like ':' in
        versioned ids (e.g. "...-v1:0") are percent-encoded.
        """
        import urllib.parse

        base = (self._settings.llm_base_url or self._bedrock_base_url()).rstrip("/")
        model_id = urllib.parse.quote(self._settings.llm_model, safe="")
        return f"{base}/model/{model_id}/invoke"

    def _call_bedrock(self, system: str, tools: list[dict]) -> dict[str, Any]:
        """Call a Claude model on Amazon Bedrock via the native InvokeModel API.

        Bedrock accepts the Anthropic Messages body (with "anthropic_version"
        instead of a top-level "model") and returns the Anthropic response
        shape, so the message/tool conversion and response parsing are shared
        with _call_anthropic.
        """
        url = self._bedrock_invoke_url()
        payload = self._anthropic_base_payload(system, tools)
        payload["anthropic_version"] = "bedrock-2023-05-31"
        encoded = json.dumps(payload).encode()
        headers = self._bedrock_headers(url, encoded)
        try:
            status, text = _https_post_json(url, headers, encoded, timeout=300)
        except RuntimeError as e:
            return {"error": str(e)}
        return self._parse_anthropic_response(status, text, "Bedrock")

    def _stream_bedrock(self, system: str, tools: list[dict], on_stream_event) -> dict[str, Any]:
        """Stream a Bedrock response.

        Bedrock's streaming endpoint uses AWS binary event-stream framing
        rather than SSE, which the plugin's urllib/subprocess transport can't
        decode. So we make a single non-streaming InvokeModel call and replay
        the result through on_stream_event (same approach as the Gemini
        workaround in _call_llm).
        """
        response = self._call_bedrock(system, tools)
        if not response.get("error") and on_stream_event is not None:
            on_stream_event({"type": "text_start"})
            content = response.get("message", {}).get("content")
            if content:
                on_stream_event({"type": "text_chunk", "content": content})
            on_stream_event({"type": "text_end"})
        return response

    def _call_ollama(self, system: str, tools: list[dict]) -> dict[str, Any]:
        """Call Ollama native API (non-streaming).

        Uses the Ollama /api/chat endpoint.  No API key is required.
        Tool format is the same as OpenAI-compatible (Ollama supports it natively).
        """
        base = (self._settings.llm_base_url or "http://localhost:11434").rstrip("/")
        url = f"{base}/api/chat"

        messages = [{"role": "system", "content": system}] + self._ollama_messages()
        payload_dict: dict[str, Any] = {
            "model": self._settings.llm_model,
            "messages": messages,
            "tools": tools or None,
            "stream": False,
            "options": {"num_ctx": self._context_tokens},
        }
        if self._max_tokens > 0:
            payload_dict["options"]["num_predict"] = self._max_tokens
        payload = json.dumps(payload_dict).encode()
        headers = {"Content-Type": "application/json"}

        try:
            status, text = _https_post_json(url, headers, payload, timeout=300)
        except RuntimeError as e:
            return {"error": str(e)}

        if status >= 400:
            return {"error": f"HTTP {status}: {text[:200]}"}
        try:
            body = json.loads(text)
        except json.JSONDecodeError as e:
            return {"error": f"Invalid JSON from Ollama: {e}"}

        if not isinstance(body, dict):
            return {"error": f"Unexpected response from Ollama: {text[:200]}"}

        msg = body.get("message", {})
        # Ollama returns tool-call arguments as JSON objects; normalize the
        # copy we hand back so downstream json.loads(arguments) works.
        has_tool_calls = (
            isinstance(msg, dict)
            and isinstance(msg.get("tool_calls"), list)
            and bool(msg["tool_calls"])
        )
        # Ollama's DoneReason is only stop/length/connection_closed, so a
        # tool-call turn is identified by the message payload; otherwise keep
        # the provider's reason (e.g. "length" when num_predict truncates).
        finish_reason = "tool_calls" if has_tool_calls else body.get("done_reason", "stop")
        # Some models answer only in ``message.thinking``, which this client
        # would otherwise drop, leaving the assistant message blank.  Treat
        # that reasoning as the reply when no content was produced — but never
        # for a tool-call turn (even an unparsable one), whose content must
        # stay empty.
        if not has_tool_calls and finish_reason != "tool_calls" and isinstance(msg, dict):
            content = msg.get("content")
            thinking = msg.get("thinking")
            if (
                (not isinstance(content, str) or not content.strip())
                and isinstance(thinking, str)
                and thinking.strip()
            ):
                msg = {**msg, "content": thinking}
        if isinstance(msg, dict) and (has_tool_calls or finish_reason == "tool_calls"):
            content = msg.get("content")
            if not isinstance(content, str) or not content.strip():
                msg = {**msg, "content": ""}
            if has_tool_calls:
                msg = {**msg, "tool_calls": _normalize_tool_calls(msg["tool_calls"])}
        return {
            "finish_reason": finish_reason,
            "message": msg,
        }

    def _anthropic_base_payload(self, system: str, tools: list[dict]) -> dict[str, Any]:
        """Build the shared Anthropic Messages payload (no model field).

        Reused by the direct Anthropic API path (_call_anthropic) and the
        Amazon Bedrock InvokeModel path (_call_bedrock), which send the same
        message/tool shape and differ only in how the model is identified
        (top-level "model" vs. the URL plus "anthropic_version").
        """
        anthropic_tools = [
            {
                "name": t["function"]["name"],
                "description": t["function"].get("description", ""),
                "input_schema": t["function"].get("parameters", {}),
            }
            for t in tools
        ]
        payload: dict[str, Any] = {
            "system": system,
            "messages": self._build_anthropic_messages(),
            # Anthropic API requires max_tokens on every request; compatible
            # gateways reject requests without it (400 InvalidParameter).
            "max_tokens": self._max_tokens or _ANTHROPIC_DEFAULT_MAX_TOKENS,
        }
        if anthropic_tools:
            payload["tools"] = anthropic_tools
        return payload

    @staticmethod
    def _parse_anthropic_response(status: int, text: str, label: str) -> dict[str, Any]:
        """Parse an Anthropic Messages response into the internal format.

        Shared by the Anthropic API and Bedrock InvokeModel paths, which
        return the identical response body shape.
        """
        if status >= 400:
            return {"error": f"HTTP {status}: {text[:200]}"}
        try:
            body = json.loads(text)
        except json.JSONDecodeError as e:
            return {"error": f"Invalid JSON from {label}: {e}"}

        if not isinstance(body, dict):
            return {"error": f"Unexpected response from {label}: {text[:200]}"}

        content_blocks_resp = body.get("content", [])
        text_blocks = [b.get("text", "") for b in content_blocks_resp if b.get("type") == "text"]
        tool_use_blocks = [b for b in content_blocks_resp if b.get("type") == "tool_use"]
        message: dict[str, Any] = {"content": "\n".join(text_blocks)}
        if tool_use_blocks:
            message["tool_calls"] = [
                {
                    "id": b.get("id", ""),
                    "type": "function",
                    "function": {
                        "name": b.get("name", ""),
                        "arguments": json.dumps(b.get("input", {})),
                    },
                }
                for b in tool_use_blocks
            ]
        return {
            "finish_reason": "tool_calls" if tool_use_blocks else "stop",
            "message": message,
        }

    def _call_anthropic(self, system: str, tools: list[dict]) -> dict[str, Any]:
        base = (self._settings.llm_base_url or "https://api.anthropic.com").rstrip("/")
        # Accept full endpoint URL or bare hostname — only append the default
        # path when the user hasn't already specified one.
        if "/v1/messages" in base:
            url = base
        elif base.endswith("/v1"):
            url = f"{base}/messages"
        else:
            url = f"{base}/v1/messages"
        payload = self._anthropic_base_payload(system, tools)
        payload["model"] = self._settings.llm_model
        encoded = json.dumps(payload).encode()
        headers = self._anthropic_headers()
        try:
            status, text = _https_post_json(url, headers, encoded, timeout=300)
        except RuntimeError as e:
            return {"error": str(e)}
        return self._parse_anthropic_response(status, text, "Anthropic")
