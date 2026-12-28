---
name: schematic-wiring
priority: 70
description: "Net-based wiring plan/apply, hierarchical cross-page and global labels, junctions"
tools: [schematic_plan_wiring, schematic_apply_wiring_plan, save_schematic_checkpoint, list_schematic_checkpoints, restore_schematic_checkpoint, delete_wire_from_schematic, delete_junctions_from_schematic, prune_orphan_junctions, add_no_connect, list_no_connects]
---
# Wiring workflow
The LLM owns electrical intent (which pins are on which net) and reviews
exceptions; the deterministic planner owns orthogonal geometry, avoidance,
label placement and junctions.

1. **Place first** — finish schematic placement with `schematic_plan_placement` /
   `schematic_apply_placement_plan` and confirm groups/positions. Wiring reads
   the current placement and the `placement_group` properties; it never moves
   symbols.
2. **Plan (read-only)** — call `schematic_plan_wiring(schematic_path, nets?,
   cross_group="label", use_power_symbols=True, use_global_labels=False,
   wire_labeled_nets=False)`.
   The input may be a root or child `.kicad_sch`; a hierarchical design is
   resolved to its root and every reachable page is planned independently.
   It writes nothing, creates no `.bak` and returns a deterministic `plan_id`
   bound to the hierarchy/project fingerprint and parameters: per-net `name`,
   `scope`, `sheet_paths`, `pins`, `spans`, `edges` (`routed`/`labelled`/
   `conflict`/`skipped`), `segments`, `junctions`, `labels`, `skipped`,
   `conflicts`, `pages[]` per-page blocks and `unresolved`; plus aggregate
   `metrics` and flattened top-level `conflicts`/`unresolved`/`pages` on
   multi-page plans. All planned coordinates are on the 1.27 mm grid
   (Manhattan routes, pin endpoints preserved). Single-page plans preserve
   existing payload fields and add `parameters.wire_labeled_nets` (included
   in the plan-id hash).
   - **Hierarchy semantics** — wires and junctions stay within one
     `.kicad_sch`. Same-name local labels connect only within their own page;
     identical local names on two child pages are distinct nets and are never
     merged. A child `hierarchical_label` joins its matching parent
     sheet-symbol pin; same-name global labels and power symbols join across
     the whole design. Sheet symbols and sheet pins on a parent page are
     routing obstacles; child geometry never enters the parent page.
   - **Unresolved links** — missing endpoints are reported in `unresolved`
     (`cross_page_requires_global_label`, `missing_sheet_pin`,
     `parent_pin_unconnected`, `missing_hierarchical_label`) with net/page/
     pins/reason. Never create sheet symbols, sheet pins or hierarchical
     labels from this tool: repair the hierarchy with the sheet tools and
     re-plan. Without `use_global_labels`, pending cross-page nets generate
     no cross-page wire/local-label fake connection. With
     `use_global_labels=True`, a safe pending net gets a global label on each
     side; apply then connects it legally.
   - Multi-pin nets within a page use a deterministic Manhattan minimum
     spanning tree, favouring same `placement_group` and same row/column;
     tie-break is fixed by `(ref, pin)`. Same-group pins use orthogonal wires;
     cross-group/ungrouped pins default to `cross_group="label"` (one label
     per group-connected cluster) or `cross_group="wire"`. `cross_group`
     never routes wires across pages.
   - Power/GND nets are skipped (`skipped: power_symbol`) only when the net
     contains a power-symbol pin (`#PWR`/`#FLG` or `power:` symbol), never by
     name substrings. `use_power_symbols=False` treats them as ordinary nets.
     Pins with no-connect flags are skipped; existing wires and same-label
     connections are skipped (`already_connected` / `existing_label`).
     By default same-name labels also merge pin clusters, so a label-defined
     net is skipped as `existing_label`. Recommended order: place labels as
     net intent first, then pass `wire_labeled_nets=True` with
     `cross_group="wire"` to treat existing labels as net intent and plan
     real wire spans for label-defined nets using wire-only clusters, without
     deleting or modifying the existing labels.
     With `cross_group="label"`, cross-group edges whose labels already exist
     remain explicitly `skipped`/`existing_label` (labels are the requested
     connection); within-group edges still route wires. Apply replays the
     recorded flag, including override re-plans.
   - Routing avoids symbol bodies, pins, existing wires/junctions/labels,
     no-connect flags, sheet blocks/sheet pins, all planned wires/labels and
     page/title-block bounds. If a path or label anchor cannot be placed
     cleanly the edge is in `conflicts` (`blocked_path` / `existing_wire` /
     `existing_label` / `label_no_space`) and never forced. Existing objects
     are never deleted or rerouted; clean up with the delete/prune tools and
     re-plan.
   - Anonymous nets receive a deterministic generated label name
     `NET_<lowest_ref>_<lowest_pin>`; local/hierarchical design nets are
     qualified by `sheet_path`.
3. **Review / adjust** — inspect `conflicts`, `skipped`, `unresolved`,
   per-net `strategy` and label names. The LLM may select a subset by `nets`
   or item ids (`N1/S0`, `N1/J0`, `N1/L0`) and override per-net strategy
   (`net_strategies={"N1": "wire"}` or `"label"`) and label text only for
   anonymous (`name_source: "generated"`) nets
   (`label_names={"NET_R1_1": "MY_NET"}`; unique and single-line). Explicit
   empty/disjoint selections or renaming an existing net are rejected. Pin
   choice follows electrical intent: isotropic interchangeable pins may be
   optimised by distance, while polarised parts, ICs, connectors and named pins
   follow datasheet semantics. Do not invent nets with duplicate labels or
   unrelated wiring.
4. **Apply** — call `schematic_apply_wiring_plan(plan_id, schematic_path,
   nets?, items?, net_strategies?, label_names?, sheet_paths?)`. The path
   must be the plan's root or originally supplied child path. On multi-page
   plans all page + project fingerprints and pin snapshots are checked first;
   `sheet_paths` filters affected pages. Selected nets with `conflicts` or
   `unresolved` reject with that reason (`unresolved`/`conflicts`); unrelated
   unselected nets do not block. Legality verifies page-local connectivity and
   design-level cross-page grouping (no unintended local-net merges/splits,
   existing named nets preserved). Only selected new wire/junction/label
   nodes are appended per page; each write is atomic with its own `.bak`, and
   a multi-file write failure rolls back already-written pages and backup
   state (`write_failed`). Single-page responses are unchanged. A review
   failure writes nothing; re-applying the same plan returns `stale_plan`.
5. **Verify and review (read-only)** — run `extract_schematic_netlist`
   before and after (hierarchical netlist), confirm the target cross-page net
   merged, different-page local nets stayed separate, and run `run_erc` (see
   `schematic-erc`) for no new errors/unconnected items. When `kicad-cli` is
   locally available, export a hierarchical netlist and compare connectivity.
   Then call `schematic_review_wiring(schematic_path, nets?, include_image?)`.
   It never writes and reviews the whole hierarchy (root + reachable child
   sheets) per sheet with `sheet_path`/`sheet_file` attribution: `sheets[]`
   each with `clean`, `summary`, `connectivity`, `label_issues`, `metrics`,
   `erc`, `render`, plus top-level aggregate fields and `hierarchy` metadata.
   Connectivity compares the logical netlist baseline vs geometric union-find
   per sheet (unconnected pins/nets, shorts, dangling wire ends, missing/extra
   junctions). Local labels are per-sheet scoped — same-name local labels in
   different child sheets are NOT connected; cross-page connectivity uses
   global labels and hierarchical label ↔ parent sheet pin pairs.
   Missing/mismatched hierarchical label↔sheet pin issues and global-label
   scope are reported in `hierarchy` and mirrored in per-sheet `label_issues`.
   `cross_sheet_unconnected` (missing/mismatched links or logical cross-sheet
   nets not physically realized) and `cross_sheet_extra_connections`
   (global/sheet-pin links joining distinct logical nets; equal power-symbol
   values like VCC/GND share the global-label net namespace) carry
   `sheet_path`/`sheet_file`. `nets` is resolved across the selected
   hierarchy scope; a `sheet_paths` filter still evaluates the whole hierarchy
   and keeps issues attached to selected sheets (touching issues make that
   sheet non-clean). `label_issues` also reports stacked same-point
   duplicates, conflicting names on one node, invalid/unattached labels and
   labels overlapping symbols/text/wires; distinct-position same-text labels
   are valid KiCad connectivity and are not flagged. `metrics` covers
   wirelength, detour ratio, crossings, edge-hugging/tight-channel wires,
   unaligned stubs and label overlaps. `erc` reuses the existing `run_erc`
   classification unchanged, summarized per sheet and aggregated by net/ref.
   Review findings are tiered: every finding keeps its existing fields and
   carries `severity: "blocking" | "advisory"`; `summary.blocking_count` /
   `summary.advisory_count` and separated `blocking_findings` /
   `advisory_findings` arrays are additive (existing arrays/counts remain).
   **Blocking**: unconnected pins/nets, shorts/multi-connections, dangling wire
   ends, missing/extra junctions, cross-sheet unconnected/extra connections,
   hierarchy issues, `label_unattached`, `stacked_label`,
   `conflicting_label_names`, `invalid_label_name`, `label_overlap_wire`,
   ERC unavailable/non-zero counted errors or warnings, baseline unavailable,
   and filter mismatch/no match. Top-level normalized arrays/counts deduplicate
   identical full-field findings across sheets and omit legacy
   `cross_sheet_unconnected` mirrors of `hierarchy_issues` (the original entry
   remains blocking; genuine `logical_net_not_realized` cross-sheet issues
   remain blocking); distinct findings and synthetic precondition entries are
   retained, per-sheet counts stay local, and legacy detailed arrays keep
   mirrors/touched-sheet views. **Advisory**: `label_overlap_symbol`,
   `label_overlap_text`, `long_wire`, `wire_crossing`, `edge_hugging_wire`,
   `tight_channel_wire` and `unaligned_stub` remain fully visible and tagged
   advisory but do not fail `clean`. `erc` keeps KiCad's original violation
   `severity` (`error`/`warning`); normalized ERC entries in
   `blocking_findings` use `severity: "blocking"` and preserve the original as
   `source_severity`. `clean` requires matched filters (when `nets`/`sheet_paths`
   are non-empty), no blocking findings, baseline netlist available, and ERC
   available with zero counted findings; advisory-only findings keep `clean`
   true. Unavailable ERC keeps the report usable but `clean` false. A non-empty
   filter matching nothing is `filter_matched: false` and `clean: false`. Render per-sheet
   overlays with `include_image=True` / `output_dir`
   (`review_wiring_<sheet_token>_<stem>.png`; single sheet keeps
   `review_wiring_<stem>.png`); per-sheet render failure preserves the
   structured report. Review only reports — never auto-fixes, deletes or
   rolls back. This tool depends on kicad-cli and is registered in the full
   profile only (placement review and checkpoints remain in the plugin
   profile).
6. **Checkpoints (explicit)** — use `save_schematic_checkpoint` before a
   risky wiring round (saves the WHOLE hierarchy: all reachable `.kicad_sch`
   with relative paths/hashes in one record) and `restore_schematic_checkpoint`
   only on explicit request (validates format/id/binding/all hashes, writes
   all files atomically with per-file `.kicad_sch.bak`, rolls back on any
   failure); never choose/restore automatically. Old v1 single-file records
   stay restorable.
7. **Aesthetic checklist (LLM final judgement)** — use metrics + optional
   overlay: functional blocks clear, signal flow left→right, balanced
   whitespace, labels readable and not stacked over symbols/wires/pins,
   wires short/orthogonal with no needless detours/crossings/tight channels
   or page-edge hugging, junctions only where three or more arms meet. If a
   conflict or bad strategy was found, clean up the affected primitives and
   create a fresh plan.

# Retained repair primitives
- `delete_wire_from_schematic` / `delete_junctions_from_schematic` /
  `prune_orphan_junctions` remove old wiring/junctions only on explicit
  request; the wiring planner never calls them automatically.
- `add_no_connect` / `list_no_connects` mark intentionally unconnected pins;
  they do not connect nets.
- `add_label_to_schematic` is a general repair primitive for one-off label
  edits. Use the sheet tools to add missing sheet pins/hierarchical labels
  before re-planning unresolved cross-page nets.

## Reference end-to-end verification and stop evidence
The deterministic reference flow (`tests/integration/test_sch_to_pcb_workflow.py`)
applies the wiring plan and then checks `run_erc`,
`schematic_review_wiring`, `extract_hierarchy_netlist` semantics and a saved
checkpoint before syncing to PCB.

- After `schematic_apply_wiring_plan`, inspect `extract_hierarchy_netlist`
  before and after: verify hierarchical labels join their matching parent
  sheet pin, global labels join their net, and same-name local labels on
  different child pages remain distinct nets.  A multi-page plan is not done
  until `run_erc` has zero errors/warnings and `schematic_review_wiring`
  reports `clean: true` on every sheet with no `cross_sheet_unconnected` or
  `cross_sheet_extra_connections`.
- Treat an unavailable ERC/netlist baseline or an unmatched filter as not
  clean; never convert a conflict, unresolved link or skipped plan apply into
  a pass.  If wiring is skipped or a netlist is left unsynced, the reference
  invariant must fail (the integration test's negative control uses an
  intentionally unapplied sync and asserts the shared clean invariant raises).
- Save a `save_schematic_checkpoint` after each reviewed wiring round and
  list it with `list_schematic_checkpoints`; restore is explicit only.  The
  wiring/placement/ERC/review evidence belongs in the report without local
  absolute paths.  For the PCB continuation see `pcb-workflow` and
  `docs/pcb-workflow.md`.

# Scope and limits
- Hierarchical multi-sheet designs are supported by planner/apply, reviews
  and checkpoints, including global labels (must be explicitly allowed with
  `use_global_labels=True` for generated ones) and existing hierarchical-label
  ↔ sheet-pin bridges. Planner/apply rejects a child sheet file reused by two
  sheet symbols (`sheet_reuse`) because edits to the shared file would affect
  every instance; reviews enumerate each sheet-symbol instance separately and
  checkpoints deduplicate the shared bytes. Bus objects
  (`bus`/`bus_entry`/`bus_alias`) return `unsupported`. No automatic
  sheet/sheet-pin/hierarchical-label creation, no symbol movement, no
  automatic deletion/re-routing of existing wires/labels, no ERC fixes, no
  simulation and no guarantee of zero crossings in arbitrary density;
  conflicts and unresolved links are reported honestly.
