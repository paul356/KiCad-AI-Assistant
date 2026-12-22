"""Explicit tool policy registry for plugin-side MCP orchestration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

ToolKind = Literal["query", "file_mutation", "versioning", "ui_refresh", "ipc_action", "indexing"]

# Signature for post-process hooks: (result_dict) -> result_dict
PostProcessHook = Callable[[dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class ToolPolicy:
    """Framework policy for one plugin-exposed MCP tool."""

    kind: ToolKind
    path_arg: str | None = None
    auto_snapshot: bool = False
    track_snapshot: bool = False
    mark_dirty: bool = False
    # Argument name that, when truthy, makes the call read-only in effect:
    # snapshotting, dirty marking and stale-result annotation are skipped.
    # An absent argument counts as truthy — the tool's own default is a
    # dry run; only an explicit false enables the side effects.
    dry_run_arg: str | None = None
    clear_dirty_paths_arg: str | None = None
    # Optional hook run *after* the MCP tool returns, on the plugin side.
    # Receives the MCP result dict; returns the (possibly modified) result.
    post_process: PostProcessHook | None = None
    # Argument name that, when exactly True, enables write side effects.
    # Inverse polarity of dry_run_arg, for tools whose own default is
    # read-only: an absent argument or exactly False keeps the call a dry
    # run; every other value counts as a real write (same conservative
    # identity discipline as dry_run_arg — pydantic coerces lax bools).
    write_arg: str | None = None


TOOL_POLICIES: dict[str, ToolPolicy] = {
    # Netlist tools
    "extract_schematic_netlist": ToolPolicy(kind="query"),
    "find_component_connections": ToolPolicy(kind="query"),
    # Project tools
    # create_project creates a brand-new file set: there is nothing to
    # snapshot and no open document to mark dirty, so it is a bare
    # file_mutation like create_symbol/create_symbol_library below.
    "create_project": ToolPolicy(kind="file_mutation"),
    "get_project_structure": ToolPolicy(kind="query", path_arg="project_path"),
    "list_projects": ToolPolicy(kind="query"),
    "open_project": ToolPolicy(kind="ipc_action", path_arg="project_path"),
    # Symbol tools
    "sync_symbol_index": ToolPolicy(kind="indexing"),
    "get_symbol_sync_status": ToolPolicy(kind="query"),
    "search_library_symbols": ToolPolicy(kind="query"),
    "get_library_symbol": ToolPolicy(kind="query"),
    "list_symbol_libraries": ToolPolicy(kind="query"),
    "list_library_symbols": ToolPolicy(kind="query"),
    "get_symbol_index_stats": ToolPolicy(kind="query"),
    "get_library_symbol_pins": ToolPolicy(kind="query"),
    # Schematic edit tools
    "add_symbol_to_schematic": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "create_symbol": ToolPolicy(kind="file_mutation"),
    "create_symbol_library": ToolPolicy(kind="file_mutation"),
    "add_symbols_to_library": ToolPolicy(kind="file_mutation"),
    "remove_symbols_from_library": ToolPolicy(kind="file_mutation"),
    "update_library_symbol_pin": ToolPolicy(kind="file_mutation"),
    "delete_symbol_library": ToolPolicy(kind="file_mutation"),
    "find_symbols_not_in_libraries": ToolPolicy(kind="query"),
    "place_symbol_relative": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "remove_symbol_from_schematic": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "set_symbol_property": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "set_symbol_text": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "update_schematic_symbol_pin": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "update_schematic_symbol_from_library": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "rename_symbol": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "list_symbol_properties": ToolPolicy(kind="query"),
    "get_symbol_text": ToolPolicy(kind="query"),
    "delete_symbol_property": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "move_component": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "add_label_to_schematic": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "list_labels_in_schematic": ToolPolicy(kind="query"),
    "delete_label_from_schematic": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "check_reference_conflicts": ToolPolicy(kind="query"),
    # No-connect flag tools
    "add_no_connect": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "list_no_connects": ToolPolicy(kind="query"),
    "remove_no_connect": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    # Sheet tools
    "list_sheet_symbols": ToolPolicy(kind="query"),
    "get_sheet_hierarchy": ToolPolicy(kind="query"),
    "add_sheet_symbol": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "remove_sheet_symbol": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "update_sheet_symbol": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "add_sheet_pin": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "remove_sheet_pin": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    # Wire edit tools
    "connect_points_with_wire": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "connect_pins_with_wire": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "delete_wire_from_schematic": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "delete_junctions_from_schematic": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "prune_orphan_junctions": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
        dry_run_arg="dry_run",
    ),
    # PCB library/index tools
    "add_footprints_to_pcb": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "remove_footprints_from_pcb": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "sync_footprint_index": ToolPolicy(kind="indexing"),
    "get_footprint_sync_status": ToolPolicy(kind="query"),
    "list_footprint_libraries": ToolPolicy(kind="query"),
    "list_library_footprints": ToolPolicy(kind="query"),
    "search_library_footprints": ToolPolicy(kind="query"),
    "get_library_footprint": ToolPolicy(kind="query"),
    # PCB → library export tools
    "find_footprints_not_in_libraries": ToolPolicy(kind="query"),
    "create_footprint_library": ToolPolicy(kind="file_mutation"),
    # Writes .kicad_mod files into the target library; the PCB itself is
    # never modified, so no PCB snapshot/dirty tracking is attached.
    "add_footprints_to_library": ToolPolicy(kind="file_mutation"),
    # Removes .kicad_mod files from the target library / deletes empty
    # libraries; the PCB itself is never modified.
    "remove_footprints_from_library": ToolPolicy(kind="file_mutation"),
    "delete_footprint_library": ToolPolicy(kind="file_mutation"),
    # PCB query tools
    "get_board_info": ToolPolicy(kind="query"),
    "list_footprints": ToolPolicy(kind="query"),
    "get_footprint": ToolPolicy(kind="query"),
    "get_footprint_text": ToolPolicy(kind="query"),
    "list_nets": ToolPolicy(kind="query"),
    "get_ratsnest": ToolPolicy(kind="query"),
    "pcb_get_length_report": ToolPolicy(kind="query"),
    "pcb_get_impedance": ToolPolicy(kind="query"),
    "pcb_solve_impedance": ToolPolicy(kind="query"),
    "set_stackup_layer": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "set_board_layer_count": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
        dry_run_arg="dry_run",
    ),
    "score_placement": ToolPolicy(kind="query"),
    "pcb_review_routing": ToolPolicy(kind="query"),
    "pcb_review_placement": ToolPolicy(kind="query"),
    "suggest_placement_order": ToolPolicy(kind="query"),
    "export_pcb_layer_image": ToolPolicy(kind="query"),
    # PCB placement tools
    # The job is read-only by default (dry_run defaults to True); only an
    # explicit dry_run=False writes, so the pre-call snapshot is skipped for
    # the default dry-run call.
    "start_placement_job": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
        dry_run_arg="dry_run",
    ),
    "pcb_plan_placement": ToolPolicy(kind="query"),
    "pcb_apply_placement_plan": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "get_placement_job_status": ToolPolicy(kind="query"),
    "cancel_placement_job": ToolPolicy(kind="query"),
    "set_footprint_position": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "flip_footprint": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "set_footprint_property": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "set_footprint_text": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "sync_pcb_from_schematic": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
        dry_run_arg="dry_run",
    ),
    # PCB edit tools
    "get_board_outline": ToolPolicy(kind="query"),
    "clear_board_outline": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "add_board_outline_segment": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "add_board_outline_arc": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "set_board_outline_rect": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "pcb_add_text": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "pcb_list_text": ToolPolicy(kind="query"),
    "pcb_update_text": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "pcb_delete_text": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "get_footprint_bbox": ToolPolicy(kind="query"),
    "get_board_bounding_box": ToolPolicy(kind="query"),
    "align_footprints": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "distribute_footprints": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "move_footprints_by_delta": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    # Placement helpers
    "find_free_pcb_area": ToolPolicy(kind="query"),
    "get_schematic_sheet_info": ToolPolicy(kind="query"),
    "find_free_area": ToolPolicy(kind="query"),
    # PCB group tools
    "assign_footprints_to_group": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "list_footprint_groups": ToolPolicy(kind="query"),
    "get_footprint_group": ToolPolicy(kind="query"),
    "move_footprint_group": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "rotate_footprint_group": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    # Schematic group tools
    "assign_symbols_to_group": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "list_symbol_groups": ToolPolicy(kind="query"),
    "get_symbol_group": ToolPolicy(kind="query"),
    "score_symbol_group": ToolPolicy(kind="query"),
    "place_symbol_group": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "move_symbol_group": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "rotate_symbol_group": ToolPolicy(
        kind="file_mutation",
        path_arg="schematic_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    # PCB zone tools
    "list_zones": ToolPolicy(kind="query"),
    "add_zone": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "delete_zone": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    # PCB routing tools
    "pcb_route_pad_to_pad": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "pcb_route_points": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "pcb_route_diff_pair": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "pcb_tune_length": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "pcb_tune_diff_pair_skew": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "pcb_add_vias": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    # Coarse route planning is read-only (Stage A/B report only, no write);
    # detail execution writes selected subnets atomically under the route
    # lock, so the plugin snapshots the board before and marks it dirty.
    "pcb_route_plan": ToolPolicy(kind="query"),
    "pcb_route_execute": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "pcb_delete_tracks": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "pcb_delete_vias": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "list_tracks": ToolPolicy(kind="query"),
    "list_vias": ToolPolicy(kind="query"),
    # DRC tools
    # run_drc_check runs headless kicad-cli pcb drc. Read-only by default;
    # persist_refill=True (KiCad 10+) refills zones AND writes the board, so
    # that call gets the pre-call snapshot and the dirty mark.
    "run_drc_check": ToolPolicy(
        kind="file_mutation",
        path_arg="project_path",
        auto_snapshot=True,
        mark_dirty=True,
        write_arg="persist_refill",
    ),
    # ERC tool (headless kicad-cli, read-only)
    "run_erc": ToolPolicy(
        kind="query",
        path_arg="schematic_path",
    ),
    "get_effective_design_rules": ToolPolicy(
        kind="query",
        path_arg="project_path",
    ),
    "set_design_rules": ToolPolicy(
        kind="file_mutation",
        path_arg="project_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "set_net_class_rules": ToolPolicy(
        kind="file_mutation",
        path_arg="project_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "assign_nets_to_class": ToolPolicy(
        kind="file_mutation",
        path_arg="project_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "remove_nets_from_class": ToolPolicy(
        kind="file_mutation",
        path_arg="project_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "delete_net_class": ToolPolicy(
        kind="file_mutation",
        path_arg="project_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "add_custom_rule": ToolPolicy(
        kind="file_mutation",
        path_arg="project_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    "del_custom_rule": ToolPolicy(
        kind="file_mutation",
        path_arg="project_path",
        auto_snapshot=True,
        mark_dirty=True,
    ),
    # Skill tools
    "list_skills": ToolPolicy(kind="query"),
    "get_skill": ToolPolicy(kind="query"),
    "add_skill": ToolPolicy(kind="query"),
    "append_to_skill": ToolPolicy(kind="query"),
    "delete_skill": ToolPolicy(kind="query"),
    # KiCad IPC / UI tools
    "check_kicad_ipc_connection": ToolPolicy(kind="query"),
    "save_document": ToolPolicy(kind="ipc_action", path_arg="file_path"),
    "refill_zones": ToolPolicy(kind="ipc_action"),
    "update_pcb_from_schematic": ToolPolicy(kind="ipc_action"),
    "reload_kicad": ToolPolicy(kind="ui_refresh", clear_dirty_paths_arg="paths"),
    # PCB workflow tools (affected-net cleanup and board checkpoints)
    # Cleanup defaults to dry_run=True; only explicit dry_run=False writes,
    # so the plugin's snapshot/dirty side effects follow the same flag.
    "pcb_clear_affected_nets": ToolPolicy(
        kind="file_mutation",
        path_arg="pcb_path",
        auto_snapshot=True,
        mark_dirty=True,
        dry_run_arg="dry_run",
    ),
    "save_pcb_checkpoint": ToolPolicy(kind="versioning", path_arg="pcb_path"),
    "list_pcb_checkpoints": ToolPolicy(kind="query"),
    "restore_pcb_checkpoint": ToolPolicy(
        kind="versioning",
        path_arg="pcb_path",
        mark_dirty=True,
    ),
    # Version tools
    "save_project_version": ToolPolicy(
        kind="versioning",
        path_arg="project_file",
        track_snapshot=True,
    ),
    "run_placement_gate": ToolPolicy(
        kind="versioning",
        path_arg="project_file",
        track_snapshot=True,
    ),
    "list_project_versions": ToolPolicy(kind="versioning"),
    "restore_project_version": ToolPolicy(
        kind="versioning",
        path_arg="project_file",
        track_snapshot=True,
        mark_dirty=True,
    ),
    # Shared plugin/full tools — file-only validation and schematic pattern
    # analysis (no kicad-cli dependency), exposed in both profiles.
    "validate_project": ToolPolicy(kind="query", path_arg="project_path"),
    "identify_circuit_patterns": ToolPolicy(kind="query", path_arg="schematic_path"),
    # Full-profile-only tools (Claude Desktop etc.) — BOM analysis, CSV export
    # and thumbnail generation (kicad-cli / KiCad Python module dependent).
    # None of these mutate project files, so no snapshot/dirty flags.
    "analyze_bom": ToolPolicy(kind="query", path_arg="project_path"),
    "export_bom_csv": ToolPolicy(kind="query", path_arg="project_path"),
    "generate_pcb_thumbnail": ToolPolicy(kind="query", path_arg="project_path"),
}


def get_tool_policy(tool_name: str) -> ToolPolicy:
    """Return the explicit policy for *tool_name*."""

    return TOOL_POLICIES[tool_name]


def get_missing_tool_policies(tool_names: list[str]) -> list[str]:
    """Return sorted tool names that are not covered by the registry."""

    return sorted(name for name in set(tool_names) if name not in TOOL_POLICIES)
