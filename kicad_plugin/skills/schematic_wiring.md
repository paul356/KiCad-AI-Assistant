---
name: schematic-wiring
priority: 70
description: "Net-based wiring plan/apply, hierarchical cross-page and global labels, junctions"
tools: [schematic_plan_wiring, schematic_apply_wiring_plan, delete_wire_from_schematic, delete_junctions_from_schematic, prune_orphan_junctions, add_no_connect, list_no_connects]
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
   cross_group="label", use_power_symbols=True, use_global_labels=False)`.
   The input may be a root or child `.kicad_sch`; a hierarchical design is
   resolved to its root and every reachable page is planned independently.
   It writes nothing, creates no `.bak` and returns a deterministic `plan_id`
   bound to the hierarchy/project fingerprint and parameters: per-net `name`,
   `scope`, `sheet_paths`, `pins`, `spans`, `edges` (`routed`/`labelled`/
   `conflict`/`skipped`), `segments`, `junctions`, `labels`, `skipped`,
   `conflicts`, `pages[]` per-page blocks and `unresolved`; plus aggregate
   `metrics` and flattened top-level `conflicts`/`unresolved`/`pages` on
   multi-page plans. All planned coordinates are on the 1.27 mm grid
   (Manhattan routes, pin endpoints preserved). Single-page plans keep the
   old payload keys.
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
5. **Verify** — run `extract_schematic_netlist` before and after (hierarchical
   netlist), confirm the target cross-page net merged, different-page local
   nets stayed separate, and run `run_erc` (see `schematic-erc`) for no new
   errors/unconnected items. When `kicad-cli` is locally available, export a
   hierarchical netlist and compare connectivity. Then review readability.

# Retained repair primitives
- `delete_wire_from_schematic` / `delete_junctions_from_schematic` /
  `prune_orphan_junctions` remove old wiring/junctions only on explicit
  request; the wiring planner never calls them automatically.
- `add_no_connect` / `list_no_connects` mark intentionally unconnected pins;
  they do not connect nets.
- `add_label_to_schematic` is a general repair primitive for one-off label
  edits. Use the sheet tools to add missing sheet pins/hierarchical labels
  before re-planning unresolved cross-page nets.

# Scope and limits
- Hierarchical multi-sheet designs are supported, including global labels
  (must be explicitly allowed with `use_global_labels=True` for generated
  ones) and existing hierarchical-label ↔ sheet-pin bridges. Bus objects
  (`bus`/`bus_entry`/`bus_alias`) return `unsupported`; a child sheet file
  reused by two sheet symbols is `unsupported` (`sheet_reuse`). No automatic
  sheet/sheet-pin/hierarchical-label creation, no symbol movement, no
  automatic deletion/re-routing of existing wires/labels, no ERC fixes, no
  simulation and no guarantee of zero crossings in arbitrary density;
  conflicts and unresolved links are reported honestly.
