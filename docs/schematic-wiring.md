# Net-Based Schematic Wiring Plan / Apply

## Overview

Schematic wiring follows the same reviewable lifecycle as placement:

**placement apply → read-only wiring plan → LLM review/adjust → validated apply → ERC/review.**

The LLM owns electrical intent (nets, strategies and exceptions); the
deterministic planner owns orthogonal routing, obstacle avoidance, label
placement and junctions.  No random choices are used.

## Files

- `kcaa/tools/schematic_wiring_plan_tools.py` — `schematic_plan_wiring` and
  `schematic_apply_wiring_plan`.
- `kcaa/tools/schematic_placement_plan_tools.py` — reused parsing,
  connectivity, placement-group and geometry helpers.
- `kcaa/tools/wire_edit_tools.py` — retained clean-up primitives
  (`delete_wire_from_schematic`, `delete_junctions_from_schematic`,
  `prune_orphan_junctions`); pair-wire helpers were removed in #497.
- `kicad_plugin/skills/schematic_wiring.md` — agent workflow guidance.
- `tests/unit/tools/test_schematic_wiring_plan_tools.py` — behavioral tests.

## `schematic_plan_wiring`

```python
schematic_plan_wiring(
    schematic_path: str,
    nets: list[str] | None = None,
    cross_group: str = "label",
    use_power_symbols: bool = True,
    use_global_labels: bool = False,
) -> dict
```

Strictly read-only: the `.kicad_sch` bytes and mtime are unchanged and no
`.bak` is created.  `nets` filters by existing net name or deterministic
generated anonymous name; unknown names return `invalid_argument` with
`unknown_nets` (an empty list means no filter).  v1 supports a single-sheet
schematic; hierarchical sheets, hierarchical labels and bus objects return
`unsupported`.

- **Nets and names** — pure-Python KiCad connectivity forms pin groups from
  existing wires, junctions, same-name labels/global labels and power
  symbols.  Named nets keep their names (`name_source: "existing"`);
  anonymous nets use `NET_<lowest_ref>_<lowest_pin>` with non-alphanumeric
  characters replaced by `_` (`name_source: "generated"`).
- **Existing connections and skips** — pins already connected through
  existing wire geometry or labels, pins carrying no-connect flags and
  power/GND rails (when `use_power_symbols=True`, the default) are not
  duplicated.  `skipped` records `already_connected`, `existing_label`,
  `power_symbol` or `no_connect` with the affected pins and detail.
  `use_power_symbols=False` treats a power/GND rail as an ordinary net.
- **Topology** — each net is decomposed by a deterministic Manhattan minimum
  spanning tree over geometric clusters, favouring pins in the same non-empty
  `placement_group` and same row/column, with a fixed `(ref, pin)` tie-break.
  Existing objects are never deleted, split or re-routed.
- **Within vs cross group** — same non-empty group pins are connected with
  orthogonal wires on the 1.27 mm grid.  Different groups or any ungrouped
  pin use `cross_group="label"` (default: one local label per group-connected
  cluster, or global with `use_global_labels=True`, placed at a free pin
  anchor or a short stub) or `cross_group="wire"` (route wires throughout).
  Label text defaults to the net name and must not overlap symbol bodies,
  pins, text, wires or other labels.
- **Routing** — wires avoid symbol body boxes, pins, existing wires,
  junctions, labels, no-connect flags, page margins and the title block.  If
  no clean path or label anchor exists, the edge is reported in `conflicts`
  with coordinates, reason (`blocked_path`, `existing_wire`,
  `existing_label`, `label_no_space`) and involved pins; it is never forced
  through a component or onto another net.  New wires on one net may share a
  planned trunk; branch points (three or more wire arms) produce junctions.
  Existing wire interiors are never split in v1 (connecting to a new pin on
  an existing wire interior is reported as `existing_wire`).
- **Determinism** — identical file and parameters return the same `plan_id`
  and byte-identical payload (including `created_at`/`expires_at` while the
  cached plan is live, TTL 3600 s).

### Response schema

```json
{
  "success": true,
  "plan_id": "wiringplan-...",
  "schematic_path": "/canonical/path.kicad_sch",
  "fingerprint": "sha256-hex",
  "created_at": 0.0,
  "expires_at": 3600.0,
  "parameters": {
    "nets": null,
    "cross_group": "label",
    "use_power_symbols": true,
    "use_global_labels": false,
    "grid_mm": 1.27
  },
  "nets": [
    {
      "net": "N1",
      "name_source": "existing",
      "strategy": {"within_group": "wire", "cross_group": "label"},
      "pins": [{"ref": "R1", "pin": "1", "x_mm": 50.8, "y_mm": 48.26, "group": "g1", "role": "signal"}],
      "spans": [{"from": {"ref": "R1", "pin": "1", "x_mm": 50.8, "y_mm": 48.26}, "to": {"ref": "R2", "pin": "1", "x_mm": 63.5, "y_mm": 48.26}, "kind": "within_group"}],
      "edges": [{"id": "N1/E0", "from": {"ref": "R1", "pin": "1", "x_mm": 50.8, "y_mm": 48.26}, "to": {"ref": "R2", "pin": "1", "x_mm": 63.5, "y_mm": 48.26}, "kind": "within_group", "route": [[50.8, 48.26], [50.8, 45.72], [63.5, 45.72], [63.5, 48.26]], "status": "routed", "reason": null}],
      "segments": [{"id": "N1/S0", "x1": 50.8, "y1": 48.26, "x2": 50.8, "y2": 45.72, "role": "wire"}],
      "junctions": [{"id": "N1/J0", "x": 50.8, "y": 45.72}],
      "labels": [{"id": "N1/L0", "text": "N1", "x": 50.8, "y": 45.72, "angle": 90, "label_type": "local", "shape": null, "pin": {"ref": "R1", "pin": "1"}}],
      "skipped": [{"reason": "power_symbol", "pins": [{"ref": "R1", "pin": "1"}], "detail": "..."}],
      "conflicts": [{"id": "N1/C0", "x_mm": 50.8, "y_mm": 48.26, "reason": "blocked_path", "pins": [{"ref": "R1", "pin": "1"}], "detail": "..."}]
    }
  ],
  "metrics": {"net_count": 1, "span_count": 1, "segment_count": 1, "junction_count": 1, "label_count": 1, "skipped_count": 1, "conflict_count": 0},
  "conflicts": []
}
```

Top-level `conflicts` is the flattened union of each net's conflicts with an
added `"net"` field; it is `[]` when clean.

## `schematic_apply_wiring_plan`

```python
schematic_apply_wiring_plan(
    plan_id: str,
    schematic_path: str,
    *,
    nets: list[str] | None = None,
    items: list[str] | None = None,
    net_strategies: dict[str, str] | None = None,
    label_names: dict[str, str] | None = None,
) -> dict
```

`nets` selects plan net names; `items` selects plan object ids (`N1/S0`,
`N1/J0`, `N1/L0`).  When both are given the result is their intersection;
when neither is given all successful objects in the plan are applied.
`net_strategies` overrides `cross_group` per net (`label`/`wire`) and
`label_names` overrides label text per net (non-empty, single-line, unique
across nets).  Overrides are re-planned in memory and re-checked for
conflicts on the selected nets.

Validation order inside the per-file lock (`busy` on timeout):

1. Plan exists (`plan_not_found`) and is not expired (`plan_expired`, TTL
   3600 s, clock injectable through `_plan_now`).
2. `schematic_path` is required and canonicalizes to the plan's path
   (`invalid_argument` otherwise).
3. File fingerprint matches the plan's fingerprint (`stale_plan` on external
   edits; nothing written and no backup created).
4. Selection/override arguments are valid (`invalid_argument` for unknown or
   duplicate net/item ids, unknown override keys, invalid strategies or
   duplicate/blank label names).
5. Pin existence, coordinates and orientations still match the plan
   (`stale_plan` with the first changed pin in `detail`).
6. Recomputed selected nets have no conflicts (`conflicts` with the list;
   nothing written).  Conflicts on unselected nets do not block a clean
   subset.
7. Pure-Python connectivity pre-check on the in-memory result verifies that
   the pin equivalence partition is unchanged (new labels may rename an
   anonymous net, but merging or splitting nets returns `legality_failed`).
8. Only the selected new wire/junction/label nodes are appended to a freshly
   loaded schematic and written with the shared atomic `save_schematic`
   (`.kicad_sch.bak` backup).  Existing symbols, properties, wires, labels,
   junctions and text are untouched.  `OSError`/write failures return
   `write_failed`; concurrent applies serialize on the file lock and the
   later one sees `stale_plan`.

Success response:

```json
{
  "success": true,
  "plan_id": "wiringplan-...",
  "schematic_path": "/canonical/path.kicad_sch",
  "applied": {
    "nets": ["N1"],
    "items": ["N1/J0", "N1/S0"],
    "segments": 1,
    "junctions": 1,
    "labels": 0,
    "per_net": [
      {"net": "N1", "segments": 1, "junctions": 1, "labels": 0, "label_names": [], "cross_group": "label"}
    ]
  },
  "backup_path": "/canonical/path.kicad_sch.bak",
  "fingerprint_before": "sha256-hex",
  "fingerprint_after": "sha256-hex"
}
```

Plans remain in the process store after a successful apply; re-applying the
same `plan_id` returns `stale_plan` because the file fingerprint changed.
Failed applies leave the plan untouched.

## Scope, limits and verification

- Single-sheet schematics only; no hierarchical labels/sheets, buses or
  differential-pair layout in v1.
- Existing wiring is never deleted or re-routed; use the retained clean-up
  primitives and re-plan instead.
- Wiring is verified with `extract_schematic_netlist` (same logical netlist
  before/after apply) and `run_erc` (no new ERC errors/unconnected items).
  The pure-Python partition check does not require `kicad-cli`, so the core
  planner/apply tests run without it.
