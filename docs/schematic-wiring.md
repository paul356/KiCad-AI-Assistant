# Net-Based Schematic Wiring Plan / Apply

## Overview

Schematic wiring follows the same reviewable lifecycle as placement:

**placement apply → read-only wiring plan → LLM review/adjust → validated apply → ERC/review.**

The LLM owns electrical intent (nets, strategies and exceptions); the
deterministic planner owns orthogonal routing, obstacle avoidance, label
placement and junctions.  No random choices are used.

Both placement and wiring plan/apply accept a single-page schematic or any
page of a hierarchical (multi-sheet) design.  Existing single-page fields and
behavior are preserved; #520 adds the `wire_labeled_nets` key to `parameters`
for both single-page and multi-page plans and includes it in the `plan_id`
hash, so deterministic/cached plan IDs are recomputed versus pre-#520
(clients must not compare old cached plan IDs).  Multi-page payloads also add
`sheet_path` attribution and per-page objects; geometry is always written only
inside its own `.kicad_sch`.

## Reference end-to-end baseline

`tests/integration/test_sch_to_pcb_workflow.py` runs this wiring workflow in
a real three-sheet hierarchy (root + `MCU` + `Status`): labels are added with
`add_label_to_schematic`, the wiring plan/apply produces the checked wires,
`run_erc` reports 0 errors / 0 warnings, `schematic_review_wiring` is clean
on every sheet, and `save_schematic_checkpoint` snapshots the 3 schematics
before `sync_pcb_from_schematic`.  The same fixture verifies `/SIG` vs
`/MCU/SIG` local-net separation, hierarchical-label ↔ sheet-pin continuity,
the global `EN` net and power-net connectivity in the hierarchical netlist.
The full agent loop, evidence table, negative control and gap links are
documented in `docs/pcb-workflow.md`; no legacy pair-wiring entry points are
used.

 ## Review severity tiers

Read-only schematic reviews separate **blocking** from **advisory** findings.
Every finding keeps its existing fields and gains
`severity: "blocking" | "advisory"`; reports and per-sheet objects add
`summary.blocking_count` / `summary.advisory_count` and normalized
`blocking_findings` / `advisory_findings` arrays without changing or removing
`violations`, `label_issues`, connectivity arrays, metrics or existing counts.
`clean` is true only when filters match, preconditions hold (baseline and ERC
available, ERC zero counted findings for wiring), and `blocking_count == 0`.

- **Wiring blocking**: unconnected pins/nets, shorts/multi-connections,
  dangling wire ends, missing/extra junctions, cross-sheet
  unconnected/extra connections, hierarchy structural issues,
  `label_unattached`, `stacked_label`, `conflicting_label_names`,
  `invalid_label_name`, `label_overlap_wire`, ERC unavailable or non-zero
  counted errors/warnings, unavailable baseline and filter mismatch/no match.
- **Wiring advisory**: `label_overlap_symbol`, `label_overlap_text`,
  `long_wire`, `wire_crossing`, `edge_hugging_wire`, `tight_channel_wire` and
  `unaligned_stub` remain visible but do not fail `clean`.
- **Placement blocking**: `violations` (all hard placement rules),
  `unplaced`, `ungrouped`, filter mismatch and `success: false`.
- **Placement advisory**: `isolated_symbol`, `orientation_inconsistency`,
  alignment deviations and `same_kind_misaligned` remain visible but do not
  fail `clean`.
- **ERC severity collision**: the embedded `erc` block mirrors `run_erc`
  unchanged, so ERC items keep KiCad's `severity` (`error`/`warning`).
  Normalized ERC entries in `blocking_findings` carry
  `severity: "blocking"` and preserve the original value as
  `source_severity`.

Placement aggregates sum per-sheet counts and concatenate findings. Wiring
aggregates keep per-sheet counts local and deduplicate identical full-field
findings across sheets into the top-level arrays/counts; distinct findings,
including synthetic preconditions with different fields or `sheet_path`
attribution, are retained. Normalized wiring lists do not double-count
hierarchy-issue mirrors that legacy `cross_sheet_unconnected` also exposes:
the original `hierarchy_issues` entry remains blocking, while genuine
cross-sheet faults (`logical_net_not_realized`) and
`cross_sheet_extra_connection` remain blocking. Legacy detailed arrays retain
their mirrors and touched-sheet views. A hierarchy with only advisory findings
stays `clean: true`, while any blocking finding on any selected sheet keeps
aggregate `clean: false`.

## Files

- `kcaa/tools/schematic_hierarchy_plan.py` — shared internal hierarchy model
  (no MCP tools): page ordering, `sheet_path`, sheet-symbol/pin geometry,
  cycle/reuse detection, project fingerprint and hierarchy fingerprint.
- `kcaa/tools/schematic_wiring_plan_tools.py` — `schematic_plan_wiring` and
  `schematic_apply_wiring_plan`.
- `kcaa/tools/schematic_placement_plan_tools.py` — reused parsing,
  connectivity, placement-group and geometry helpers.
- `kcaa/tools/wire_edit_tools.py` — retained clean-up primitives
  (`delete_wire_from_schematic`, `delete_junctions_from_schematic`,
  `prune_orphan_junctions`); pair-wire helpers were removed in #497.
- `kicad_plugin/skills/schematic_wiring.md` — agent workflow guidance.
- `tests/unit/tools/test_schematic_wiring_plan_tools.py` and
  `tests/unit/tools/test_schematic_multisheet_plan_tools.py` — behavioral
  tests and the reusable hierarchy fixture builder
  (`tests/unit/hierarchy_fixture.py`).

## Hierarchy model (shared with placement)

- Input may be the root `.kicad_sch` or a child page.  The root page is
  resolved from the project `.kicad_pro` `schematic.top_level_sheets[]` UUID
  (falling back to the root file's `(uuid ...)` for a standalone single-page
  schematic or an empty project file).  A file with no owning `.kicad_pro`
  and no `sheet` nodes is always treated as a standalone single-page root,
  even when legacy kcaa versions wrote a non-`"/"` `sheet_instances` path in
  it.  Contradictory project metadata, unreadable/missing children, cycles
  (`hierarchy_cycle`), and reuse of the same child file by two sheet symbols
  (`sheet_reuse`) return `{"error", "reason": "unsupported",
  "hierarchy_error": ...}` without a plan.  Maximum depth is 10.
- Root `sheet_path` is `"/<root-uuid>"`; a child is
  `"<parent-sheet_path>/<sheet-node-uuid>"`.  Pages are collected depth-first
  in each file's sheet-symbol order.  Each page records `sheet_file` relative
  to the root directory, `sheet_path`, `sheet_name`, `is_root`, per-file
  `fingerprint` and absolute path (internal only).
- The hierarchy `fingerprint` is sha256 over all reachable page contents plus
  the project `.kicad_pro` bytes when present.  Any page or project change
  makes an existing plan `stale_plan` on apply and changes the next `plan_id`.
  Multi-page `plan_id` values also bind the canonical root path, so
  byte-identical hierarchies copied into different project directories never
  share plan ids or cached plans.
- Sheet symbols are opaque parent-page rectangles (`size`, sheet pins).  Sheet
  pins are stored as **absolute canvas coordinates** (KiCad 10 native format);
  a sheet-relative pin is accepted only as a legacy hand-authored/fixture
  fallback when that point lies outside the absolute sheet rectangle but
  inside the sheet-size rectangle.  When both interpretations fit (including
  the sheet origin, edges and boundary axes), absolute wins.  Moving a sheet
  block translates its absolute pin `(at)` coordinates by the same delta so
  pins stay attached; legacy relative pins keep their stored relative values.
  Child-page symbols and geometry never participate in parent routing.

## `schematic_plan_wiring`

```python
schematic_plan_wiring(
    schematic_path: str,
    nets: list[str] | None = None,
    cross_group: str = "label",
    use_power_symbols: bool = True,
    use_global_labels: bool = False,
    wire_labeled_nets: bool = False,
) -> dict
```

Strictly read-only: the `.kicad_sch` bytes and mtime are unchanged and no
`.bak` is created.  `nets` filters by existing net name or deterministic
generated anonymous name; unknown names return `invalid_argument` with
`unknown_nets` (for planning, an empty list means no filter; apply rejects an
explicit empty list as `invalid_argument` — see below).  Bus objects
(`bus`, `bus_entry`, `bus_alias`) still return `unsupported`.
Hierarchical labels and sheets are supported.

### Connectivity and cross-page rules

- **Within a page** — pure-Python connectivity uses existing wires,
  junctions, same-name local labels, same-name hierarchical labels and power
  symbols/power pins.  Same-name local labels connect only inside their own
  `.kicad_sch`; identical local-label names on two child pages are two
  distinct design nets and are never merged by name.  Logical net identity
  always follows these label/bridge rules; `wire_labeled_nets=True` only
  changes routing clusters to wire-only geometry on each page (see
  **Existing connections and skips**).
- **Hierarchical bridge** — a child hierarchical label named `H` joins the
  parent sheet symbol pin named `H` that references that child page (the pin
  position is the parent-side anchor).  A disconnected parent pin, an orphan
  child hierarchical label without a matching parent sheet pin, or a parent
  pin with no child hierarchical label is listed in `unresolved` and is never
  auto-created.  No sheet symbol, sheet pin or hierarchical label is added or
  deleted by the wiring planner.
- **Design-wide** — same-name global labels and same-name power symbols join
  across all pages.  Different child pages sharing a local name stay distinct.
- **Missing endpoints** — if a pending parent sheet pin matches a child-page
  local/global/power label but the child has no hierarchical label:
  `use_global_labels=False` reports `cross_page_requires_global_label` (no
  cross-page wire or fake local label is generated); with
  `use_global_labels=True` and no other blocking unresolved endpoint, a global
  label is generated for each side and the net becomes truly connected after
  apply.  Missing parent/child endpoints report `missing_sheet_pin`,
  `parent_pin_unconnected` or `missing_hierarchical_label` as applicable.
- **Existing connections and skips** — pins already connected through
  existing wire geometry, same-name labels, global/power unions or a valid
  hierarchical bridge are skipped rather than duplicated.  Skips record
  `already_connected`, `existing_label`, `power_symbol` or `no_connect`.
  By default same-name labels also merge pin clusters, so a label-defined
  net is skipped as `existing_label`.  With `wire_labeled_nets=True`
  existing labels are treated as **net intent** instead of pre-existing
  geometric connections: routing uses wire-only geometric clusters, so
  pins joined only by labels are planned with real wire spans (the net is
  no longer skipped as `existing_label`) while pins already joined by
  existing wires remain `already_connected` and are not duplicated.
  Existing labels are kept in place (never modified or deleted) and are
  still used for net identity and as routing obstacles.  This is opt-in and
  backward compatible: omitting the flag or passing `False` keeps the
  label-first behavior.  Recommended ordering is to place labels as net
  intent first, then call with `wire_labeled_nets=True` and
  `cross_group="wire"` to add real wires while keeping the labels; default
  `False` leaves label-defined nets as `existing_label` skips.
  `wire_labeled_nets` affects routing only and is replayed by
  `schematic_apply_wiring_plan` from the recorded plan parameters
  (including override re-plans).  Power nets are recognized only
  by a power-symbol pin (`#PWR`/`#FLG` or a `power:` symbol), never by name
  substrings.  `use_power_symbols=False` treats a power-symbol net as an
  ordinary net for explicit routing/labels.
- **Topology** — each net is decomposed by a deterministic Manhattan minimum
  spanning tree over geometric clusters within each page, favouring pins in
  the same non-empty `placement_group` and same row/column, with a fixed
  `(ref, pin)` tie-break.  Existing objects are never deleted, split or
  re-routed.
- **Within vs cross group** — same non-empty group pins are connected with
  orthogonal wires on the 1.27 mm grid.  Different groups or ungrouped pins
  use `cross_group="label"` (default: one label per group-connected cluster,
  or global with `use_global_labels=True`, placed at a free pin anchor or a
  short stub) or `cross_group="wire"` (route wires throughout the page).
  With `wire_labeled_nets=True` the recommended pairing is
  `cross_group="wire"`, which routes wires for all same-net clusters.
  With `cross_group="label"`, within-group clusters still route wires, while
  a cross-group edge whose two clusters already carry the net label is
  reported explicitly as `edges[].status == "skipped"` /
  `reason == "existing_label"` (span kind `"existing"`) instead of adding a
  duplicate label; missing labels are placed normally.
  Label text defaults to the net name and must not overlap symbol bodies,
  pins, text, existing wires, any planned wire or other labels.  A generated
  label is scoped `"global"` (global label) only for an allowed cross-page
  net; otherwise local labels stay page-local.
- **Routing obstacles** — wires avoid symbol body boxes (including
  degenerate power-symbol stems), pins, existing wires/junctions/labels,
  no-connect flags, page margins, title block, and the parent page's sheet
  symbol bboxes and sheet pins.  Child-page geometry never appears in the
  parent page.  If no clean path or label anchor exists, the edge is reported
  in `conflicts` (`blocked_path`, `existing_wire`, `existing_label`,
  `label_no_space`) with coordinates and involved pins; it is never forced
  through a component or onto another net.
- **Determinism** — identical hierarchy/project content and parameters
  return the same `plan_id` and byte-identical payload (including
  `created_at`/`expires_at` while cached, TTL 3600 s).  `parameters.nets` is
  returned sorted; filter order does not alter the plan id or payload.

### Names, scopes and page attribution

- Local/hierarchical design net names are qualified as
  `"<sheet_path>/<name>"` (with a deterministic suffix if duplicate);
  global and power names remain plain.  When a pending cross-page net needs
  a generated global label and its base name collides with an existing global
  or power name (or an already-used net name), the planner keeps the existing
  net unchanged and gives the generated net `"<base>_GLOBAL"` (then
  `"<base>_GLOBAL_2"`, ...); every generated label on that pending net uses
  the chosen collision-free name, and the existing global net is never
  merged with it.  Each net carries `name`, `scope`
  (`"local"`, `"hierarchical"`, `"global"`, `"power"` or `"unnamed"`),
  `name_source` (`"existing"` or `"generated"`), `sheet_paths[]`, and a
  `pages[]` list of per-page blocks (old per-net shape: `sheet_path`,
  `sheet_file`, `pins`, `spans`, `edges`, `segments`, `junctions`, `labels`,
  `skipped`, `conflicts`, `unresolved`).  Top-level per-net flattened items
  carry `sheet_path`/`sheet_file`, and ids (`PREFIX/S0`, `/J0`, `/L0`, `/E0`,
  `/C0`) are globally unique.
- **Single-page payload** preserves the #497 fields and behavior, with the
  additive `parameters.wire_labeled_nets` key (also included in the
  single-page `plan_id` hash): no `unresolved`, no `pages`, no
  `parameters.sheet_paths`.
- **Multi-page payload** keeps all old top-level keys and adds:
  - `parameters.sheet_paths` (ordered page paths),
  - per-net `name`, `scope`, `sheet_paths`, `pages[]`, `unresolved`,
  - top-level `unresolved` (flat list of unresolved entries with `net`,
    `name`, `sheet_path`, `sheet_file`, `pins`, `reason`, `detail`,
    `sheet_pin`),
  - top-level `pages[]` with complete per-page objects (`sheet_path`,
    `sheet_file`, `nets` in old per-net shape, `conflicts`, `unresolved`),
  - `metrics` adds `unresolved_count`.
  `plan_id` derives from the hierarchy fingerprint, selected nets and
  parameters (`schematic-wiring-hierarchy-v1`), including
  `wire_labeled_nets` so opt-in and default plans never share a cached id or
  payload.

### Response schema (multi-page additions)

```json
{
  "success": true,
  "plan_id": "wiringplan-...",
  "schematic_path": "/canonical/root.kicad_sch",
  "fingerprint": "hierarchy-sha256-hex",
  "parameters": {
    "nets": null,
    "cross_group": "label",
    "use_power_symbols": false,
    "use_global_labels": false,
    "wire_labeled_nets": false,
    "grid_mm": 1.27,
    "sheet_paths": ["/<root-uuid>", "/<root-uuid>/<sheet-uuid>"]
  },
  "nets": [
    {
      "net": "/<root-uuid>/<sheet-uuid>/CROSS",
      "name": "CROSS",
      "scope": "local",
      "name_source": "existing",
      "sheet_paths": ["/<root-uuid>", "/<root-uuid>/<sheet-uuid>"],
      "pins": [{"ref": "R17", "unit": 1, "pin": "1", "sheet_path": "/<root-uuid>/<sheet-uuid>", "sheet_file": "child.kicad_sch"}],
      "segments": [],
      "junctions": [],
      "labels": [],
      "skipped": [],
      "conflicts": [],
      "unresolved": [{"reason": "cross_page_requires_global_label", "sheet_path": "/<root-uuid>", "pins": [], "sheet_pin": "CROSS", "detail": "..."}],
      "pages": [
        {"sheet_path": "/<root-uuid>", "sheet_file": "root.kicad_sch", "pins": [], "spans": [], "edges": [], "segments": [], "junctions": [], "labels": [], "skipped": [], "conflicts": [], "unresolved": []}
      ]
    }
  ],
  "metrics": {"net_count": 1, "span_count": 0, "segment_count": 0, "junction_count": 0, "label_count": 0, "skipped_count": 0, "conflict_count": 0, "unresolved_count": 2},
  "conflicts": [],
  "unresolved": [],
  "pages": [{"sheet_path": "/<root-uuid>", "sheet_file": "root.kicad_sch", "nets": [], "conflicts": [], "unresolved": []}]
}
```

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
    sheet_paths: list[str] | None = None,
) -> dict
```

- `nets` selects plan net names; `items` selects globally unique plan object
  ids (`N1/S0`, `N1/J0`, `N1/L0`).  When both are given the result is their
  intersection; only an omitted argument (`None`) is unfiltered.  Explicit
  empty lists and a disjoint selection return `invalid_argument`.  On a
  multi-page plan `sheet_paths` optionally restricts selected objects to
  those pages (explicit empty/unknown/duplicate list →
  `invalid_argument`).
- `net_strategies` overrides `cross_group` per design net (`label`/`wire`),
  and `label_names` overrides label text only for anonymous nets
  (`name_source == "generated"`).  Renaming an existing named net returns
  `invalid_argument`; the same name is a no-op.  Overrides are re-planned in
  memory for the selected pages/nets and re-checked for conflicts/unresolved
  on selected nets.
- `schematic_path` must canonicalize to the plan's root or originally
  supplied child input path (`invalid_argument` otherwise).  On multi-page
  plans locks for the root and every page are acquired in sorted canonical
  order (timeout → `busy`) before plan lookup/expiry.

Validation order inside the locks:

1. Plan exists (`plan_not_found`) and is not expired (`plan_expired`, TTL
   3600 s, clock injectable through `_plan_now`).
2. Every planned page file and the project `.kicad_pro` association/bytes
   still match the recorded fingerprints (`stale_plan`; nothing written).
3. Hierarchy resolves to the same model; per-page pin snapshots still match
   existence, coordinates and orientations (`stale_plan` on change).
4. Selection/override arguments and `sheet_paths` are valid
   (`invalid_argument` for empty/unknown/disjoint/duplicate ids, unknown
   override keys, attempts to rename an existing named net, invalid
   strategies or duplicate/blank label names).
5. Recomputed selected nets have no `unresolved` entries and no `conflicts`
   (`unresolved` / `conflicts` with lists; nothing written).  Unselected nets
   do not block a clean subset.
6. Legal check: page-local pin partitions and existing named nets are
   preserved, and the design-level pin grouping under the shared hierarchy
   connectivity model (page-local wires/labels plus hierarchical
   bridges/global/power unions) before and after adding the selected objects
   must be equivalent: no split, no unintended cross-page merge of distinct
   local nets, existing named nets unchanged, and only allowed generated
   global labels may merge the intended pending net.  Failures return
   `legality_failed` with details; nothing written.
7. Only the selected new wire/junction/label nodes are appended to their own
   page; each affected page is saved with the shared atomic `save_schematic`
   plus a byte-exact `.kicad_sch.bak`.  Existing symbols, sheet symbols,
   wires, labels, junctions, properties and child files are untouched.
 8. Any page write failure rolls every already-written page back to its
    original bytes and restores/removes `.bak` files to their pre-transaction
    state, returning `{"error", "reason": "write_failed", "rolled_back": [...],
    "pages_written": [...]}`; never a half-applied hierarchy.  Each atomic
    page save records the page as written before post-save fingerprinting or
    response assembly, so an error in those later steps also triggers the
    same full rollback.

Single-page success responses are unchanged from #497: `applied` (`nets`,
`items`, counts, `per_net`), `backup_path`, and before/after fingerprints.
Multi-page success returns `applied` with aggregate counts plus
`pages: [{sheet_path, sheet_file, items, segments, junctions, labels,
per_net, backup_path, fingerprint_before, fingerprint_after}]`,
`backup_paths` (`{sheet_path: path}`), per-page `fingerprints`, and
`backup_path` for the root page when written.

Plans remain in the process store after a successful apply; re-applying the
same `plan_id` returns `stale_plan` because page fingerprints changed.
Failed applies leave the plan and all files untouched.

## Scope, limits and verification

- Multi-sheet/hierarchical schematics are supported across a single resolved
  hierarchy; a child file reused by two sheet symbols is explicitly rejected
  (`sheet_reuse`) because editing a shared file would affect every instance.
- Existing wiring is never deleted or re-routed; use the retained clean-up
  primitives and re-plan instead.
- Bus objects (`bus`, `bus_entry`, `bus_alias`) and differential-pair layout
  remain unsupported.  Automatic creation of sheet symbols, sheet pins or
  hierarchical labels is intentionally out of scope — unresolved endpoints
  are reported for the agent to repair with the sheet tools and re-plan.
- Wiring is verified with `extract_schematic_netlist` (same logical netlist
  before/after apply), `run_erc` (no new ERC errors/unconnected items) and,
  when available locally, `kicad-cli sch export netlist --format kicadsexpr`
  on the hierarchical design.  The pure-Python hierarchy/partition checks do
  not require `kicad-cli`, so core tests run without it; CLI checks skip when
  it is absent.

## Read-only wiring review and checkpoints (#498)

`schematic_review_wiring` is strictly read-only and hierarchy-aware: it walks
the root and all reachable child `.kicad_sch` files with cycle detection,
reviews each sheet independently and attaches `sheet_path`/`sheet_file` to
every item. Parent sub-sheet symbols are opaque blocks; local labels are
scoped to one sheet and same-name local labels in different children are
never merged; cross-page connectivity uses global labels and hierarchical
label ↔ parent sheet-pin pairs. Missing/mismatched hierarchical label ↔ sheet
pin issues, global label scope, local label scopes and cross-sheet
connections are reported in `hierarchy` (and hierarchy issues are mirrored in
per-sheet `label_issues`). `cross_sheet_unconnected` lists missing/mismatched
hierarchical links and logical nets spanning sheets whose pins are not joined
by actual geometry/links; `cross_sheet_extra_connections` lists actual
global/hierarchical links that join pins from distinct logical nets. Global
labels and equal power-symbol values (`VCC`, `GND`, ...) share one canonical
global-net namespace in the same comparison, matching KiCad's power-rail
semantics (a `VCC` global label connects to a `VCC` power symbol). Both are located by
`sheet_path`/`sheet_file`. `nets` is matched across the selected
hierarchy scope (a net present on one selected sheet is not unmatched on the
others), and a `sheet_paths` subset keeps cross-sheet issues attached to the
selected sheets (selected sheets touching them are non-clean) while evaluating
the whole hierarchy. Each sheet compares logical netlist with geometric
connectivity (unconnected pins/nets, shorts, dangling wire ends, missing/
extra junctions), reports stacked/conflicting/overlapping label issues
(distinct-position same-text labels are valid connectivity), computes
aesthetic metrics (wirelength, detour/excess, crossings, edge hugging, tight
channels, unaligned stubs, label overlaps), and carries an unchanged
per-sheet `erc` summary aggregated at top level. `clean` per sheet/aggregate
requires matched filters, no connectivity/label/hierarchy/aesthetic blocking
problems and ERC available with zero counted findings; a non-empty `nets` or
`sheet_paths` filter matching nothing returns `filter_matched: false`, empty
sections and `clean: false`.

Optional `include_image=True` renders per-sheet diagnostic overlays (returned
as `(json_text, Image)` with the first sheet image and, when `output_dir` is
given, saved as `review_wiring_<sheet_token>_<stem>.png`; per-sheet
`sheets[].render` records status). Render failure per sheet keeps the
structured report. No files are written and mtime is unchanged when rendering
is off.

Schematic checkpoints (`save_schematic_checkpoint`, `list_schematic_checkpoints`,
`restore_schematic_checkpoint`) save the whole hierarchy in one record
(relative path + bytes + SHA-256 per `.kicad_sch`; `format_version` 2, old v1
single-file records still restored), validate every file before writing,
write all files atomically with per-file `.bak` backups and roll back on any
failure (never half-restore). Use them explicitly around review/edit rounds;
reviews only report and never auto-fix or auto-rollback.
