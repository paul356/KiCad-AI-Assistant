---
name: project-management
priority: 50
description: "Create a KiCad project skeleton from an empty directory"
tools: [create_project]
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

## End-to-end board start
1. **create_project** — bootstrap the project trio.
2. **set_board_outline_rect** — define Edge.Cuts on the new board.
3. **add_footprints_to_pcb** — place footprints (register their library in
   `fp-lib-table` first when using project libraries).
4. **add_symbol_to_schematic** — build the schematic from library symbols.
5. Later slices add `sync_pcb_from_schematic` to carry schematic changes
   onto the board.
