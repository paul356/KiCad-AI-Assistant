---
name: schematic-placement
priority: 70
description: "Group symbols, plan flow-aware placement, review/adjust, apply with wire and geometry checks"
tools: [assign_symbols_to_group, list_symbol_groups, get_symbol_group, schematic_plan_placement, schematic_apply_placement_plan, schematic_review_placement, save_schematic_checkpoint, list_schematic_checkpoints, restore_schematic_checkpoint, get_schematic_sheet_info, extract_schematic_netlist, add_symbol_to_schematic, update_schematic_symbol_pin]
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
   orientation rationale), `metrics`, `predicted_review`,
   `predicted_review_clean`, `violations` and `ungrouped`. `predicted_review`
   is the predicted alignment component of `schematic_review_placement` for
   the planned movers at planned geometry (clean flag, `alignment_violations`,
   deviations with group/axis/ref/unit/baseline, baselines and max deviation)
   and matches the actual review alignment after apply, including sheet-block
   review identities (`#SHEET_<uuid>`, resolved `placement_group` or
   `__ungrouped__`, `kind: "sheet_symbol"`). It never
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
     single-page payloads keep the existing schema plus the added
     `predicted_review`/`predicted_review_clean` keys.
3. **Review / adjust** — read `moves`, `metrics` and `violations`. The
   planner orders series chains left-to-right in one row, puts parallel
   2-pin branches (shared two signal nets, including multi-connection nets)
   above/below the trunk, aligns power/GND symbols on a rail column, places
   decoupling near its power pin, unifies pin-1 direction (accounting for an
   existing mirror) and keeps power up / GND down (rotations 0/90/180/270
   only, never auto-mirror). Alignment uses placement origins shared with the
   reviewer (mixed-shape pin/body offsets in a row/column are not flagged;
   genuine origin drift is), and orientation uses the role rule table. The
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
5. **Review (read-only)** — call
   `schematic_review_placement(schematic_path, groups?, include_image?)` on the
   current hierarchy (root + reachable child sheets, no apply, no writes, no
   `.bak`, no mtime change). It returns per-sheet `sheets[]` with
   `sheet_path`/`sheet_file`, `clean`, `summary`, `violations`, `ungrouped`,
   `unplaced`, `metrics`, `render` plus aggregate fields; every item carries
   `sheet_path`/`sheet_file`. Parent pages treat sub-sheet symbols as opaque
   block symbols (bbox/overlap/alignment/spacing as their own `sheet_symbol`
   class, no child expansion); child pages are reviewed independently with
   their own paper/title block. Violations cover page/title-block bounds,
   symbol overlap, off-grid, illegal rotation, clearance and pin-on-other-net
   wire collision; metrics cover alignment violations/deviations (shared
   placement-origin row/column baselines, so mixed-shape aligned rows/columns
   are not flagged while genuine origin drift still is), orientation
   inconsistency, same-kind alignment, group bbox/density/blank ratio,
   spacing distribution, isolated symbols, estimated crossings and
   wirelength. Findings are tiered: every finding keeps its existing fields
   and carries `severity: "blocking" | "advisory"`, and each summary/report
   adds `blocking_count`/`advisory_count` plus separated
   `blocking_findings`/`advisory_findings` arrays while existing
   `violations`/`ungrouped`/`unplaced`/metrics stay intact. **Blocking**:
   non-empty `violations` (all hard placement rules including clearance,
   off-grid, illegal rotation, overlap and pin collisions), `unplaced`,
   `ungrouped`, filter mismatch and `success: false`. **Advisory**:
   `isolated_symbol` (power symbols and intentionally isolated pins are not
   hidden), `orientation_inconsistency`, alignment deviations and
   `same_kind_misaligned`; they stay visible with severity/counts but do not
   make `clean` false. `clean` is true only when the filter matched and there
   are no blocking findings (empty filter result is not clean). A groups
   filter is resolved across the
   selected hierarchy scope (a group on one sheet does not become unmatched on
   another); `sheet_paths` selects pages, and `unmatched_groups`/
   `unmatched_sheet_paths` list names absent from every selected sheet. Render
   overlays with `include_image=True` / `output_dir`
   (`review_placement_<sheet_token>_<stem>.png`; single sheet keeps
   `review_placement_<stem>.png`); render failure keeps the report intact.
   Review only reports — it never fixes, applies or rolls back.
6. **Checkpoints (explicit)** — before an edit round use
   `save_schematic_checkpoint(schematic_path, label?, note?, iteration?,
   keep?)`; list with `list_schematic_checkpoints`; restore only on explicit
   request with `restore_schematic_checkpoint` (byte-exact for the WHOLE
   hierarchy: all reachable `.kicad_sch`, per-file relative paths/hashes,
   validates format/id/binding/all hashes before writing, keeps per-file
   `.kicad_sch.bak`, rolls back on failure). Checkpoints live outside the
   project; never restore automatically. After a review, decide from metrics
   + optional image and save/restore only when the user or plan asks.
7. **Wire next** — after placement is applied, call `schematic_plan_wiring`
   (read-only) to review nets/strategies/conflicts/unresolved cross-page
   links, then `schematic_apply_wiring_plan` to append the selected wires,
   junctions and labels per page; see the `schematic-wiring` skill and
   `run_erc` afterwards.

## End-to-end reference loop and evidence
The deterministic reference flow in `tests/integration/test_sch_to_pcb_workflow.py`
runs the real tool chain from an empty project: `create_project` →
`add_sheet_symbol` (two child sheets + sheet pins + hierarchical/global/local
labels) → local symbol/footprint libs and placed symbols → groups →
`schematic_plan_placement` → review/adjust via `overrides` →
`schematic_apply_placement_plan` → `schematic_review_placement` →
`schematic_plan_wiring` / `schematic_apply_wiring_plan` →
`run_erc` / `schematic_review_wiring` → `save_schematic_checkpoint` /
`list_schematic_checkpoints` → `sync_pcb_from_schematic`.

- The LLM owns grouping, placement exceptions, net topology and labels; the
  tools compute and execute requests (never choose topology or change the
  netlist automatically).  Labels/power connections must be real KiCad
  connectivity (hierarchical label ↔ parent sheet pin, global label across
  pages, same-name local labels scoped to one page).
- Review each round before applying: reject plans with non-empty
  `violations`, check `ungrouped`, then require `schematic_review_placement`
  clean for every sheet and `schematic_review_wiring` clean for every sheet.
  Stop schematic work only when ERC reports zero errors and warnings, both
  reviews are clean, the hierarchical netlist matches the intended
  connectivity (different-page local names stay distinct), and a checkpoint
  records the reviewed bytes.
- Save a checkpoint after every applied/reviewed round and restore only on an
  explicit request; keep reports free of absolute host paths.  If a later
  placement change invalidates wiring, review the evidence and replan/apply
  the affected wiring rather than hiding conflicts.
- A fresh `create_project` project already includes the root
  `schematic.top_level_sheets` entry (root filename + matching top-level
  UUID), so hierarchical sheet tools work without patching `.kicad_pro`.
- Known pilot gaps with workarounds isolated in the reference fixture:
  `schematic_apply_placement_plan` misses a lone child sheet (#508);
  review sheet-block Y convention flags near-top sheet moves (#510).

# LLM aesthetic / readability checklist
The LLM owns final visual judgement using the report metrics and rendered
overlay; rules alone cannot capture intent. Check:
- Functional blocks are obvious and grouped (`group_count`, group bboxes,
  density/blank ratios, ungrouped count); groups do not overlap or drift.
- Signal flow reads left→right (and power top / GND bottom): orientation
  inconsistencies, same-kind alignment and row/column baselines.
- Layout is balanced: fill/blank ratios and occupancy variation are
  reasonable, not cramped against page/title-block edges.
- Labels and reference text are readable: no symbol overlap, off-grid,
  clearance or pin-collision violations, spacing distribution not cramped.
- Readability metrics (alignment deviations, isolated symbols, estimated
  crossings/wirelength) are understood before accepting a plan; if the
  overlay looks wrong, adjust with the plan/overrides, never by guessing.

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
