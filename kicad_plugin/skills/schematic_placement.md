---
name: schematic-placement
priority: 70
description: "Group symbols, plan flow-aware placement, review/adjust, apply with wire and geometry checks"
tools: [assign_symbols_to_group, list_symbol_groups, get_symbol_group, schematic_plan_placement, schematic_apply_placement_plan, get_schematic_sheet_info, extract_schematic_netlist, add_symbol_to_schematic, update_schematic_symbol_pin]
---
# Flow-aware schematic placement
The LLM owns groups and exceptions; the planner owns geometry.

1. **Group** — assign each schematic symbol to a named group with
   `assign_symbols_to_group` (stored as the `placement_group` property).
   Ungrouped symbols are reported by `schematic_plan_placement` as
   `ungrouped` and are not auto-placed; assign them first. Inspect groups with
   `list_symbol_groups` / `get_symbol_group`. Use `get_schematic_sheet_info`
   for the paper size, `recommended_area` and 1.27 mm grid.
2. **Plan (read-only)** — `schematic_plan_placement(schematic_path,
   group_order?, min_clearance_mm?)` returns a deterministic `plan_id`,
   `groups[]` (bbox, rows, cols, members), per-unit `moves[]`
   (`from`/`to` `{x_mm, y_mm, rotation_deg}`, group, row, col, alignment and
   orientation rationale), `metrics`, `violations` and `ungrouped`. It never
   writes the file or creates a `.bak`. Use `group_order` for flow hints
   (e.g. power → input → processing → output → connector); groups without a
   hint follow shared signal-net connectivity, never power/GND rails. If
   `violations` is non-empty (group/page overflow), do not apply; regroup,
   raise the clearance, or change the page/request instead. Groups never
   leave the usable page or overlap; grid is 1.27 mm; default clearance
   2.54 mm (minimum 1.27).
3. **Review / adjust** — read `moves`, `metrics` and `violations`. The
   planner orders series chains left-to-right in one row, puts parallel
   2-pin branches (shared two signal nets, including multi-connection nets)
   above/below the trunk, aligns power/GND symbols on a rail column, places
   decoupling near its power pin, unifies pin-1 direction (accounting for an
   existing mirror) and keeps power up / GND down (rotations 0/90/180/270
   only, never auto-mirror). Alignment and orientation metrics are checked
   against independent layout anchors/geometry and the role rule table. The
   LLM may adjust exceptional symbols with `refs` / `units` subsets and `overrides`
   (`{"REF": {"x_mm": ...}}` or `{"REF.UNIT": {"rotation_deg": ...}}`;
   partial fields allowed, values snap to 1.27 mm).
4. **Apply** — `schematic_apply_placement_plan(plan_id, refs?, units?,
   overrides?)`. Only selected symbols/units move; all others keep their
    exact position. The tool re-validates the file fingerprint (external edit
    → `stale_plan`), refuses pins already touching a wire/junction/label
    (`wired_symbols`; clean up wiring and re-plan, never auto-delete), and
   checks the final merged layout for page/title-block bounds, bbox overlap
   and destination pins landing within 0.01 mm on existing wires, junctions,
   labels or no-connect flags belonging to another net or with an unresolved
   net (`pin_wire_collision` / `pin_label_collision` /
   `pin_no_connect_collision`; any violation writes nothing). Writes use the
   atomic save with a byte-exact `.kicad_sch.bak` and do not change
   electrical content.
5. **Wire next** — after placement is applied, call `schematic_plan_wiring`
   (read-only) to review nets/strategies/conflicts, then
   `schematic_apply_wiring_plan` to append the selected wires, junctions and
   labels; see the `schematic-wiring` skill and `run_erc` afterwards.

# Adding and fixing symbols
- `add_symbol_to_schematic` places a library symbol on the 1.27 mm grid and
  returns its `body_bbox`; `extract_schematic_netlist` returns per-unit
  `body_bbox` and pins in schematic (Y-down) world coordinates.
- Keep at least 1.27 mm between symbol bboxes (2.54 mm preferred); align
  rows on Y and columns on X; stay inside `recommended_area` and outside
  `title_block_default`.
- If a library symbol has placeholder pin numbers (`P$1`, `P$2`, …), fix the
  definition with `update_library_symbol_pin(project_dir, lib_id, pins)` and
  the cached schematic copy with `update_schematic_symbol_pin`
  (`schematic_path`, `lib_id`, `pins`) before assigning footprints. Both
  save `.bak` backups; `lib_id` is `"Library:Symbol"` for the library tool
  and the exact cached entry name for the schematic tool.
