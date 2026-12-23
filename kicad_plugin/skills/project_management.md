---
name: project-management
priority: 50
description: "Create a KiCad project skeleton from an empty directory and validate the result"
tools: [create_project, validate_project, sync_pcb_from_schematic]
---
# Project creation workflow
- Create the skeleton: **create_project(project_dir, name, board_layers=2,
  create_lib_tables=False, overwrite=False)** writes `<name>.kicad_pro`,
  `<name>.kicad_sch` and `<name>.kicad_pcb` (empty two-layer board, empty
  root schematic with a fresh UUID) into `project_dir`, creating the
  directory when missing.  `board_layers` accepts only `2`; other copper
  stacks are tracked in issue #457 (`set_board_layer_count`).
- Re-entry is idempotent: when all skeleton files exist and `overwrite` is
  false the call writes nothing and reports them under `skipped`.  A
  partial skeleton is a conflict (`success=False`, `existing`); pass
  `overwrite=True` to back each previous file up to `<file>.bak` and
  replace it.
- `create_lib_tables=True` also writes empty project `sym-lib-table` /
  `fp-lib-table` files.

## Self-check after creation
- **validate_project(project_path)** takes the path to the `.kicad_pro`
  file (e.g. `<project_dir>/<name>.kicad_pro`).  When the file exists it
  returns `{valid, path, issues, files_found}`, where `issues` is `None`
  (not `[]`) when the project is clean and a list of strings otherwise.
  If the path does not exist it returns `{valid: False, error: "Project
  not found: ..."}` with no `path`, `issues` or `files_found` keys.
- Call it immediately after **create_project** succeeds, and again after
  any later step that rewrites or replaces the project files, so the agent
  verifies its own output without a human.
- `issues` lists what is wrong: missing PCB layout file, missing schematic
  file, `.kicad_pro` JSON parse error, or a read error.  When
  `valid == false`, fix the reported issues (e.g. re-run `create_project`
  with `overwrite=True` for a partial skeleton) and call
  `validate_project` again.
- This is a **shallow check**: it only confirms the project trio exists and
  the `.kicad_pro` file parses as JSON — it does not prove KiCad can open
  or render the project.

## End-to-end board start
1. **create_project** — bootstrap the project trio.
2. **validate_project** — self-check the skeleton before building on it.
3. **set_board_outline_rect** — define Edge.Cuts on the new board.
4. **add_footprints_to_pcb** — place footprints (register their library in
   `fp-lib-table` first when using project libraries).
5. **add_symbol_to_schematic** — build the schematic from library symbols.
6. **sync_pcb_from_schematic** — headless, pure-file sync of schematic
   components+nets onto the board (no KiCad instance, deterministic).  Pass
   `schematic_path` + `pcb_path`; `dry_run=True` (default) returns the plan
   (`added` / `updated` / `unchanged` / `unmatched` / `missing_nets`)
   without writing.  `dry_run=False` writes; `place_missing=False` /
   `update_nets=False` / `write_sheet_link=False` narrow the sync.  This is
   the sole schematic-to-board sync entry and needs no running KiCad instance.
