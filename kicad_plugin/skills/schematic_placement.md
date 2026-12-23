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
   - **Hierarchical / multi-page** — the input may be the root or a child
     `.kicad_sch` of a project hierarchy. Every reachable page is planned
     independently using its own paper, title block and `placement_group`
     values; page order is depth-first and each move/item carries its
     `sheet_path`/`sheet_file`. Parent sheet symbols become opaque
     `sheet_symbol`/`sheet_block` movers (bbox plus sheet pins, in their
     `placement_group` or implicit `"sheets"` group) and are translated
     only — never rotated, resized, or expanded into child geometry. Child
     pages never move with a parent sheet block. Cycles, reused child files
     (`sheet_reuse`), missing children and contradictory project metadata
     return `reason: "unsupported"` with `hierarchy_error`.
     Multi-page payloads add `pages[]` (per-page plan objects), flattened
     top-level items with `sheet_path`/`sheet_file`, aggregate
     `metrics.page_count`/`per_page`, and `parameters.sheet_paths`;
     single-page payloads keep the old schema exactly.
3. **Review / adjust** — read `moves`, `metrics` and `violations`. The
   planner orders series chains left-to-right in one row, puts parallel
   2-pin branches (shared two signal nets, including multi-connection nets)
   above/below the trunk, aligns power/GND symbols on a rail column, places
   decoupling near its power pin, unifies pin-1 direction (accounting for an
   existing mirror) and keeps power up / GND down (rotations 0/90/180/270
   only, never auto-mirror). Alignment and orientation metrics are checked
   against independent layout anchors/geometry and the role rule table. The
   LLM may adjust exceptional symbols with `refs` / `units` subsets and
   `overrides` (`{"REF": {"x_mm": ...}}`, `{"REF.UNIT": {"rotation_deg": ...}}`
   or `{"SHEET:<uuid>": {"x_mm": ..., "y_mm": ...}}` for sheet blocks;
   partial fields allowed, snapped to 1.27 mm; sheet block rotation is
   rejected).
4. **Apply** — `schematic_apply_placement_plan(plan_id, refs?, units?,
   overrides?, sheet_paths?, sheet_blocks?)`. Multi-page plans accept
   `sheet_paths` page filters and `sheet_blocks` (`SHEET:<uuid>` or bare
   uuid) sheet-symbol selectors; explicit empty/unknown selectors or a
   selection matching no mover are rejected. Only selected symbols/sheet
   blocks move; all others keep their exact position. All page and project
   fingerprints are checked first (`stale_plan` on external edits, nothing
   written); wired sheet blocks whose pins touch existing wires/junctions/
   labels/no-connects are refused (`wired_symbols`). The final merged layout
   is checked for page/title-block bounds, bbox overlap, and destination pins
   landing within 0.01 mm on other-net/unresolved wires, junctions, labels or
   no-connect flags (`pin_wire_collision` / `pin_label_collision` /
   `pin_no_connect_collision`; anything invalid writes nothing). Each affected
   page is written with atomic save + its own `.kicad_sch.bak`; a multi-file
   write failure rolls already-written pages/backups back (`write_failed`
   with `rolled_back`/`pages_written`). Multi-page success adds per-page
   results and `backup_paths`; single-page responses are unchanged. Sheet
   block moves change only parent-page sheet position (never child files,
   size, pins or metadata).
5. **Wire next** — after placement is applied, call `schematic_plan_wiring`
   (read-only) to review nets/strategies/conflicts/unresolved cross-page
   links, then `schematic_apply_wiring_plan` to append the selected wires,
   junctions and labels per page; see the `schematic-wiring` skill and
   `run_erc` afterwards.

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
