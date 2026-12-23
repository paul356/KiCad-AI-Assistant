---
name: schematic-wiring
priority: 70
description: "Net-based wiring plan/apply, label strategy, junction handling"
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
   cross_group="label", use_power_symbols=True, use_global_labels=False)`. It
   writes nothing, creates no `.bak` and returns a deterministic `plan_id`
   bound to the file fingerprint and parameters: per-net `pins`, `spans`,
   `edges` (`routed`/`labelled`/`conflict`/`skipped`), `segments`,
   `junctions`, `labels`, `skipped` reasons and `conflicts`; plus `metrics`
   and flattened top-level `conflicts`. All planned coordinates are on the
   1.27 mm grid (Manhattan routes, pin endpoints preserved).
   - Multi-pin nets are decomposed by a deterministic Manhattan minimum
     spanning tree, favouring pins in the same non-empty `placement_group`
     and same row/column; tie-break is fixed by `(ref, pin)`. This is the
     readable trunk/branch policy; the planner does not alter circuit
     topology or net names.
   - Same-group pins are connected by orthogonal wires in the channels left
     by placement. Cross-group or ungrouped pins default to
     `cross_group="label"`: one label per group-connected cluster (not per
     pin), placed at a free pin anchor or a short stub. Set
     `use_global_labels=True` for global labels. Use `cross_group="wire"` when
     explicit wires across groups are required.
   - Power/GND nets are skipped (`skipped: power_symbol`) only when the net
     actually contains a power-symbol pin (`#PWR`/`#FLG` or a `power:` symbol);
     ordinary names such as `PWR_EN`, `GND_DETECT` or `VDDIO_EN` are never
     guessed from substrings. Set `use_power_symbols=False` to treat a
     power-symbol net as an ordinary net (wire/label it explicitly). Pins
     with no-connect flags are skipped (`no_connect`); same-name labels
     connect pins electrically under KiCad semantics, so existing wires and
     same-label connections are skipped rather than duplicated
     (`already_connected` / `existing_label`).
   - Routing avoids symbol bodies (including zero-width/zero-height boxes
     such as power-symbol stems), pins, existing wires/junctions/labels and
     no-connect flags, page margins and the title block. Label and stub
     placement also avoids all planned wires and labels from earlier nets as
     well as existing labels. If a path or label anchor cannot be placed
     cleanly, the edge stays in `conflicts` with coordinates, reason
     (`blocked_path` / `existing_wire` / `existing_label` /
     `label_no_space`) and involved pins. The planner never deletes or reroutes
     existing wires/labels; clean up with `delete_wire_from_schematic` /
     `delete_junctions_from_schematic` (or `prune_orphan_junctions`) and plan
     again if needed.
   - Existing wires and junctions are never split or modified in v1. New wires
     may share a planned trunk and branch at a T junction; junctions are added
     only at branch points. Unnamed anonymous nets receive a deterministic
     generated label name `NET_<lowest_ref>_<lowest_pin>`.
3. **Review / adjust** — inspect `conflicts`, `skipped`, per-net `strategy`
   and label names. The LLM may choose a subset by `nets` or item ids
   (`N1/S0`, `N1/J0`, `N1/L0`) and override per-net strategy
   (`net_strategies={"N1": "wire"}` or `"label"`) and label text only for
   anonymous (`name_source: "generated"`) nets
   (`label_names={"NET_R1_1": "MY_NET"}`; unique and single-line). Explicit
   empty `nets`/`items` lists, a disjoint nets/items intersection, or a
   different label name for an existing named net are rejected. Pin choice is
   led by electrical intent — **isotropic** interchangeable pins (e.g. the two
   leads of a non-polarised resistor/capacitor) may be optimised by distance,
   while polarised parts, ICs, connectors and named pins (VCC, GND, EN, CLK,
   D+, …) must follow the datasheet semantics. Do not invent nets by
   duplicating labels or wiring unrelated pins.
4. **Apply** — call `schematic_apply_wiring_plan(plan_id, schematic_path,
   nets?, items?, net_strategies?, label_names?)`. It checks plan existence/
   expiry, the canonical path, the file fingerprint (`stale_plan` on external
   edits), unchanged pin positions/orientations, overrides and conflicts on
   the nets actually selected by `nets`/`items`, then verifies the pure-Python
   pin connectivity partition and existing named-net names are unchanged
   (labelling an anonymous net is allowed; merging, splitting or renaming an
   existing named net returns `legality_failed`). Only selected new wire,
   junction and label nodes are appended atomically with a `.kicad_sch.bak`
   backup; symbols, properties and existing objects are untouched. A review
   failure writes nothing. Repeat apply on the same plan returns `stale_plan`.
5. **Verify** — run `extract_schematic_netlist` to confirm connectivity and
   run `run_erc` (see `schematic-erc`) to confirm no new ERC errors or
   unconnected items; then review readability (label overlaps, wire
   crossings/length, junction placement). If a conflict or bad strategy was
   found, clean up the affected primitives and create a fresh plan.

# Retained repair primitives
- `delete_wire_from_schematic` / `delete_junctions_from_schematic` /
  `prune_orphan_junctions` remove old wiring/junctions only on explicit
  request; they are never called automatically by the wiring planner.
- `add_no_connect` / `list_no_connects` (and `remove_no_connect` when
  available) mark intentionally unconnected pins; they do not connect nets.
- `add_label_to_schematic` in the symbol-edit skill is a general repair
  primitive for exceptional one-off label edits. Normal net-based wiring
  should use `schematic_plan_wiring` → `schematic_apply_wiring_plan` rather
  than ad-hoc labels.

# Scope and limits (v1)
- Single-sheet schematic only; hierarchical sheets, hierarchical labels,
  buses and bus entries return `unsupported`.
- No automatic symbol movement, no automatic deletion/re-routing of existing
  wires/labels, no ERC fixes, no simulation and no guarantee of zero
  crossings in arbitrary density; conflicts are reported honestly.
