# Schematic Flow-Aware Placement Plan / Apply

## Overview

Schematic placement follows the same reviewable lifecycle as PCB placement:

**LLM groups → read-only plan → LLM reviews/adjusts → validated apply.**

The LLM owns semantic grouping and exceptions; the deterministic planner owns
geometry. There are no random or annealing-based placement heuristics.

## Files

- `kcaa/tools/schematic_placement_plan_tools.py` — new tools.
- `kcaa/tools/schematic_group_tools.py` — group CRUD only
  (`assign_symbols_to_group`, `list_symbol_groups`, `get_symbol_group`).
- `kcaa/server.py` — registers the new tools in both profiles.
- `tests/unit/tools/test_schematic_placement_plan_tools.py` — behavioral tests.

## Workflow

1. **Group** — `assign_symbols_to_group` writes the existing
   `placement_group` symbol property. Symbols without a group are returned as
   `ungrouped` by the planner and are never auto-placed.
2. **Plan** — `schematic_plan_placement(schematic_path, group_order?,
   min_clearance_mm?)` is strictly read-only (no `.kicad_sch` write, unchanged
   mtime, no `.bak`). It returns a deterministic `plan_id` (bound to the file
   fingerprint and request options), `groups[]` (bbox, rows, cols, members),
   per-unit `moves[]` with `from`/`to` `{x_mm, y_mm, rotation_deg}` plus
   `group`/`row`/`col`/alignment/orientation rationale, `metrics`,
   `violations` and `ungrouped`.
   - Grid: 1.27 mm; clearance default 2.54 mm, minimum 1.27 mm, configurable
     and finite.
   - Usable page: page margins and the conservative default title block are
     excluded (same semantics as `get_schematic_sheet_info`).
   - Group level: `group_order` hint first, otherwise deterministic
     connectivity-derived order using shared signal nets only (shared
     power/GND rails are excluded from inter-group weights); groups never
     overlap, avoid ungrouped symbols and never leave the usable page. If they
     do not fit, the plan returns `violations` and no moves.
   - Intra-group: connectivity identifies series chains (one row, left to
     right), parallel 2-pin branches sharing two signal nets (rows
     above/below the trunk; detection still applies when a net touches more
     than two chain/connected nodes), shared power/GND rails (rail column
     beside the group) and decoupling devices (next to their power row).
     Local adjacent swaps reduce estimated crossings then estimated
     wirelength with a fixed tie-break.
   - Orientation: rotations 0/90/180/270 only; no automatic mirror. ICs /
     multi-pin devices unify pin-1 exit direction to the left, accounting for
     any existing mirror without changing it; series 2-pin devices lie along
     the row, parallel/decoupling devices are perpendicular to the trunk
     (vertical with pin 1 top for a horizontal trunk), power symbols point up
     and GND symbols point down. Multi-unit parts are planned per unit.
   - Alignment: same-row members share anchor Y, same-column members share
     anchor X. `metrics.alignment_violations` and
     `metrics.orientation_inconsistency_count` are computed against
     independent layout anchors/geometry baselines and the published role
     rule table rather than copied move values. Reference/Value reflow uses
     the shared autoplace rule.
   - Scope: single-page and hierarchical multi-sheet designs (issue #502):
     every reachable page is planned independently, parent sheet symbols are
     opaque translation-only sheet blocks, and payloads add per-page results
     with `sheet_path`/`sheet_file`; cycles/reused children/missing children
     return `unsupported` with `hierarchy_error`. Single-page payloads keep
     the original schema.
3. **Review / adjust** — the LLM reads the report and may apply only a
   `refs` / `units` subset and/or per-symbol `overrides` keyed by `"REF"` or
   `"REF.UNIT"` (partial `x_mm` / `y_mm` / `rotation_deg`; coordinates snap to
   the 1.27 mm grid and actual values are returned).
4. **Apply** — `schematic_apply_placement_plan(plan_id, refs?, units?,
   overrides?, sheet_paths?, sheet_blocks?)` validates:
   - plan exists and is not expired;
   - hierarchy/project/page fingerprints still match (`stale_plan` on external
     edits; multi-page plans additionally accept page and sheet-block selectors
     and roll back already-written pages on write failure);
   - overrides/selectors are valid (unknown refs, non-finite numbers, invalid
     rotations and malformed entries are rejected without writing);
   - pins of movers do not touch existing wires, junctions or labels
     (`wired_symbols` refusal, 0.01 mm tolerance; wiring is never deleted);
   - final merged layout stays inside the usable page, outside the title
     block, and has no symbol or multi-unit bbox overlap (`violations`
     refusal, no write);
   - destination pins of selected movers do not land within 0.01 mm of
     existing wires, junctions or labels belonging to another net or with an
     unresolved net, or of a no-connect flag not intentionally owned by that
     same pin (`pin_wire_collision` / `pin_label_collision` /
     `pin_no_connect_collision` violations, no write).  Ownership means the
     destination pin was already on the flag at its current position and
     remains the sole pin endpoint there, so unchanged own flags are allowed
     while pins moved onto another pin's flag or a destination-only flag are
     refused.

   Only selected symbols/units move; all others keep their exact parsed
   position/rotation. The write uses the shared atomic schematic save with a
   byte-exact `.bak` backup and never changes connectivity, pins, properties
   or electrical content.

## Non-goals

No automatic wiring or labels, no multi-page auto-pagination, no automatic
mirror, no ERC fixes, no simulation and no automatic topology/component
choice.
