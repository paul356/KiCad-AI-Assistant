# PCB Agent Workflow Guide

This page documents the explicit outer loop an agent follows to iterate on a
PCB: placement proposal, routing proposal, review, targeted rollback/cleanup,
and bounded checkpoints.  There is **no automatic convergence loop**: the
agent is the only decision-maker, and every write is an explicit tool call
with its own evidence.

**Board format policy:** the PCB routing and shared net/zone query tools
support **KiCad 10 boards only**; legacy boards are never converted.  A board
with a pre-KiCad-10 version, numbered net references, or board/object-level
`(tstamp ...)` ids outside footprints (zone tstamps included) returns a
structured `unsupported_board_format` error (with
`board_version`/`format_dialect`) instead of a partial or vacuous result, and
no board/`.bak`/checkpoint is written.  Legacy footprint-local `(tstamp ...)`
tokens from allowed `.kicad_mod` seeds are ignored.  `list_zones` returns only zones with a
valid stable `(uuid "...")`; `delete_zone` refuses empty/whitespace,
duplicate/ambiguous and unknown ids without writing.  A zero-subnet route
plan executes as a no-op with no checkpoint.

## Loop overview

0. **Schematic sync**
   - Start after schematic ERC, placement review and wiring review are clean.
   - `sync_pcb_from_schematic(dry_run=True)` first; inspect `added`,
     `updated`, `unchanged`, `unmatched`, `missing_nets` and `errors`, then
     apply with `dry_run=False` and verify board pad nets match the
     hierarchical schematic netlist.  New footprints land in deterministic
     default positions, so continue with outline + anchor placement below.
1. **Placement plan → review → apply**
   - `pcb_plan_placement` computes a read-only proposal with per-footprint
     `moves`, objective comparison and legality payload.
   - `pcb_review_placement` returns the read-only placement review report
     (the same objective/indicators calculation as `score_placement`) with
     sorted blocking/diagnostic legality findings and hotspots.
   - `score_placement` supplies the baseline/current scoring evidence, and
     `run_placement_gate` is the independent B3 review gate.
   - Adjust the proposal with `refs`/`overrides`, then call
     `pcb_apply_placement_plan` (a stale/expired/consumed plan is refused).
2. **Coarse route plan → feasibility preflight → agent adjustment → detail execute**
   - `pcb_route_plan` is read-only and returns a `plan_id` plus the coarse
     soft-intent report: netless pads (empty/blank net, for example NPTH
     mounting holes with `(net "")`) are excluded from default plan scope
     and decomposition, and an explicit `nets` filter must name real
     non-empty nets (blank/unknown names return the existing unknown-net
     error and create no plan); congestion summary/hotspots with affected nets,
     pads and nearby footprint refs, per-net/per-subnet corridor regions,
     priority/difficulty/estimated cost, allowed/preferred layers, via
     budget/preference, and actionable unrouted reasons with `reason_code`
     (`no_region`, `pad_isolated`, `steiner_branch_incomplete`, `no_path`
     or `unrouted`).  Synthetic Steiner branch legs are planned
     all-or-nothing: an incomplete branch group reports every sibling leg
     as unrouted with `reason_code="steiner_branch_incomplete"` so
     execution never writes a dangling partial branch.  The summary also
     reports `stopped_reason` (`converged` / `max_iterations` / `stagnant`),
     `overflow_trend`, `iteration_history` and the effective
     `max_iterations` (default 10) / `stagnation_patience` (default 4), so
     small-budget deterministic `plan -> review -> adjust -> plan` loops
     work without one opaque long call.  `include_congestion_map` and
     `include_detailed_guide` are strict JSON booleans (`true`/`false`);
     strings such as `"yes"`/`"true"`, numbers such as `1`/`0`, floats,
     `null` and lists are rejected at the MCP boundary before planning.
     Dense per-node anchors/layer sequences/via coordinates are only
     returned with `include_detailed_guide=True` for debug/backward
     inspection.  Plan `subnet_id`s are unique: deduplication is scoped to
     one footprint and a logical `(footprint, pad_number)` pin collapses
     only to the first valid net-connected, center/copper-bearing pad
     instance.  A netless/malformed first same-number pad never shadows a
     later connected pad; multi-pad same-number footprints (mounting
     holes, connector shields, edge fingers) yield one representative whose
     exact center/layers Stage B and Stage C share, with no degenerate
     self-pair (`net:X.Y->X.Y`); a net collapsing to one logical pin is not
     planned.  Net-aware Stage C pad-center/size/rotation/net/raw-node and
     candidate lookups apply net preference across all same-name pads
     before layer filtering and skip malformed pads without a resolvable
     center consistently.  `assigned`/`unassigned` and per-net
     `subnets`/`pads` count those unique logical subnets/pins.  Reference
     tracking covers all footprints with non-empty references, including
     padless footprints: duplicate references fail when any group member
     has a net-connected pad (all-netless groups remain allowed), and
     missing/empty references fail for net-connected footprints.
     Same-number pads on different nets in one footprint (jumper pattern)
     are rejected with `reason: "conflicting_duplicate_pad_numbers"`,
     `conflicts` (`ref`/`pad`/`nets`) and `conflict_count`; ambiguous
     footprint references are rejected with
     `reason: "ambiguous_footprint_reference"` and
     `footprint_reference_errors` (`missing_reference`/`empty_reference`/
     `duplicate_reference`) plus
     `footprint_reference_error_count` -- never silent net/pad omission or
     `all_routed: true`.  Duplicate `subnet_id`s and malformed raw
     assignment entries are structured validation errors (`success: false`,
     `reason: "duplicate_subnet_id"` / `"invalid_plan_entry"`,
     `validation_errors`, plus duplicate-id counts/fields) with no plan
     created and the board untouched.
   - `pcb_route_preflight` (read-only, same selector/overrides schema as
     execute) is a per-entry dry run: it evaluates each selected subnet
     through the same PNS dry-run request and gates without writing copper,
     `.bak` or checkpoints and without mutating or pruning the plan
     registry.  It does not enforce execute's Steiner branch-group
     all-or-nothing selection rules (partial selection, group-leg `skip`,
     mixed executed/non-executed groups) or branch-level atomic
     commit/postcheck, so a partial group leg can be `feasible` here while
     execute refuses/stages the whole group; execute enforces those rules.
     It reports per-subnet feasibility and
     `blocking_class` (`planning_unrouted` / `not_realizable_by_pns` /
      `actionable_constraint`), blocking reason, effective
      `edge_clearance_mm`, corridor/layer/via/pad/ref evidence,
      `failure_category`/`failure_group`/`suggested_action` and board
      hashes before/after, catching unrealizable guides before any partial
      copper write.  Board-edge constraints are actionable
    `board_edge` / `clearance_violation` failures with
    `constraint: "board_edge"`; preflight writes nothing.
    Malformed/incomplete plan entries return a structured blocked result
    with `reason_code`/`failure_category`
     `invalid_plan_entry` and `failure_group: null`; unexpected router
     exceptions become structured blocked results (`failure_kind:
     "internal-error"`) instead of escaping; neither aborts sibling
     results.  Cancellation returns a structured
     `reason: "cancelled"` payload with unchanged board hashes (never an
     escaping worker exception); expired plans report `plan_not_found`
     without evicting registry entries.
   - The agent reads the report, selects a subnet/net subset and supplies
     overrides only where the evidence requires it (explicit `waypoints`,
     `via_pairs`, or `skip`; `layer_hint` is accepted only together with
     explicit `waypoints`).  Corridor `allowed_layers` is the corridor's
     layer set, `preferred_layers` its traversal order, and `via_budget`
     the planned corridor layer-transition count.  Unrouted entries and
     execution failures carry specific `failure_category`, normalized
     `failure_group` when supported by evidence (`pad_escape_blocked`,
     `planner_region_graph_gap`, `obstacle_blocked`, `clearance_violation`,
     `layer_via_restriction`, `corridor_exhausted`) and linked
     hotspots/pads/refs in `failure_context`.  Operational statuses
     (`postcheck_failed`, `write_failed`, `external_conflict`,
     cancelled/rolled-back as `cancelled`) keep `failure_group: null` and
     operational suggested actions; clearance/obstacle evidence is
     classified before layer/via heuristics so real PNS failures map
     correctly.  `invalid_plan_entry` is operational (`failure_group:
     null`) and reported per malformed subnet (including non-finite/huge
     numeric path/via/endpoint values) by both preflight and execute
     without aborting sibling subnets.
   - `pcb_route_execute` routes the reviewed selection through Stage C once
     per subnet (and once per complete synthetic Steiner branch group) using
     the soft corridor by default: PNS owns local path
     geometry, detours, waypoint-gate tolerance and via-site micro-shift,
     while the corridor fixes the layer sequence/via count.  Route copper
     must stay in the corridor tube, use only `allowed_layers` and stay
     within `via_budget`; missed waypoint gates are informational, while
     failed via gates return `route-failure` with `failure_category`
     `via_site_unavailable` / `via_transition_not_allowed`.  Failures
     include `failure_group`/`suggested_action`/`failure_context` and write
     no copper; planning-unrouted entries also carry `reason_code`, and
     withheld incomplete Steiner branches return `status: "unrouted"` and
     write nothing.  Synthetic Steiner branch groups execute atomically:
     all legs are routed sequentially on one working in-memory board
     snapshot (including earlier legs' staged copper and shove
     displacements, visible to later via placement/validation), staged
     together and committed in one save with a
     combined foreign-net clearance/same-net-overlap audit and a
     branch-level postcheck (staged leg coverage, copper island partition,
     all resolved plan pad/Steiner endpoints connected; no isolated new
     island/dangling group endpoint).  Complete shared-root Steiner groups
     are valid branch topology: sibling legs launching from the same
     synthetic root on the same net/layer (matching width for track copper)
     have their shared initial trunk segments/arcs, and identical same-net
     vias along the trimmed prefix (matching position, diameter, drill and
     layer set), trimmed/deduplicated from later legs and written once,
     preserving root-to-pad coverage; later-leg `via_sites`/`layers_used`
     describe only retained copper.  A group leg emptied by dropping
     zero-length/sub-tolerance geometry is rejected atomically
     (`steiner_branch_aborted`/`steiner-branch-empty-leg`) even when existing
     same-net copper connects its endpoints.  Residual positive-length collinear
     same-net overlap (self-overlap, overlap after divergence, duplicate
     injected copper or base-copper overlap), duplicate identical same-net
     vias, and foreign-net clearance collisions still reject the branch
     atomically; zero-length point contacts such as crossings/T-junctions
     are outside this overlap audit.  Partial selection,
     group-leg `skip: true`, malformed legs, mixed executed/non-executed
     groups, leg route failures and group commit/postcheck failures leave
     no partial branch copper and return structured per-subnet results
     (canonical selection order; failing leg keeps its real status/reason,
     siblings report `steiner_branch_aborted`, group-level refusals use
     `steiner_branch_partial_selection` / `steiner_branch_mixed_executed` /
     `steiner_branch_aborted`; all operational with `failure_group: null`
     and actionable `suggested_action`).  Previously committed non-group
     entries stay written and later selected entries still run; a full
     committed group records all its legs in `written_ids`/`plan.executed`.
     Malformed/incomplete plan entries return a
     structured `route-failure` with `failure_category:
     "invalid_plan_entry"`, `failure_group: null` and `suggested_action`;
     unexpected router exceptions return `failure_kind: "internal-error"`;
     board-edge failures return structured `failure_category: "board_edge"`,
     `failure_group: "clearance_violation"`, `failure_kind: "board-edge"`,
     `constraint: "board_edge"` and write no violating copper; neither
     aborts the selected sibling subnets.  Execute lazily saves a
     byte-exact automatic checkpoint immediately before the first actual
     copper write and returns `checkpoint_id`, checkpoint/board hashes and
     `restore_guidance`; calls that write no copper (including partial/
     skipped/mixed Steiner-group refusals before a commit and a zero-subnet
     plan) create no checkpoint and report `checkpoint_id:
     null` with no-checkpoint guidance.  The board identity is re-checked
     immediately before checkpoint creation;
     if a foreign change lands before/during the checkpoint read, any
     just-created checkpoint file is discarded and the call returns
     `external_conflict` with `checkpoint_id: null`.  Checkpoint save
     failure aborts before the write with `checkpoint_failed` and writes
     nothing.  Responses include consistent
     `written_ids`/`failed_ids`/`skipped_ids`/`remaining_ids` aliases.
     There is no automatic DRC→rework loop and no automatic restore.
   - `pcb_route_replan` reuses the existing Stage-A grid/map and selectively
     recomputes Stage B only for requested remaining/failed subnet ids (or
     all remaining when `subnet_ids=None`); Steiner branch groups are
     all-or-nothing so explicit selections must include all non-executed
     sibling legs and mixed executed/non-executed groups are refused.  After
     a full group is executed atomically, all group legs are recorded as
     executed, so replanning remaining non-group entries succeeds normally.
     It is
     read-only with optional partial `options` merged over `plan.options`:
     successful copper, `plan_id`, board binding, `created_at` and executed
     ids are preserved; only selected entries are replaced and
     `superseded_entries` shows old/new status/category.  It reports
     `replanned_subnet_ids`, `superseded_subnet_ids`, updated options/
     summary/selected subnets, `written_ids: []`, `failed_ids`, remaining
     ids and aliases; executed ids are rejected with `invalid_argument`.
     Replan options are limited to Stage-B negotiation knobs
     (`max_iterations`, `stagnation_patience`, `pres_fac_init`,
     `pres_fac_mult`, `pres_fac_cap`, `history_growth`, `via_penalty_mm`);
     structural Stage-A options (`pitch_mm`, `track_width_mm`,
     `clearance_mm`, `via_diameter_mm`) require a fresh `pcb_route_plan`
     and are rejected before any mutation.  Existing and rebuilt entries
     are validated as a full list before selection/dict conversion;
     duplicate `subnet_id`s fail with `reason: "replan_failed"`, explicit
     duplicate fields/`validation_errors` and an actionable error naming
     the duplicate id/count (never an empty `missing:` list), leaving the
     plan/board/registry unchanged.  Valid unique-ID solo non-Steiner
     subnets and complete Steiner branch groups replan successfully while
     preserving executed copper and never auto-executing.  The plan
     registry is never pruned by preflight/replan; error paths and expired
     plans leave every entry unchanged.
   - Stage-C clearance propagation (#552): `pcb_route_preflight` and
     `pcb_route_execute` build every `RouteRequest` with the plan's
     `width=track_width_mm` and `clearance=clearance_mm`, including
     soft-corridor execution, explicit-waypoint overrides, selectors and
     replanned plans.  Effective clearance is
     `max(project_clearance, explicit_clearance)` when project design rules
     resolve; when the board has no `.kicad_pro` or no design-rules section
     (for example a reference `.kicad_pcb` copied alone), the explicit plan
     clearance is used directly and the request no longer fails with
     `Cannot determine clearance` or a missing-design-rules
     `clearance_violation`.  A malformed `.kicad_pro` (unreadable/non-UTF-8,
     invalid JSON, explicit `null`/non-object nested sections, or non-numeric
     known design-rule values) still fails loudly;
     if neither project rules nor explicit clearance is available, the
     structured error names `clearance=` on the manual tools,
     `options.clearance_mm` when creating a plan with `pcb_route_plan`
     (`pcb_route_preflight`/`pcb_route_execute` use the plan's stored
     options, and `pcb_route_replan` cannot change Stage-A options), and
     `RouteRequest.clearance`.  Manual fallback on
     `.kicad_pcb`-only/reference boards:
     `pcb_route_pad_to_pad` and `pcb_route_points` accept optional
     top-level `clearance` (propagated to `RouteRequest.clearance`);
     supply `width` + `clearance` when project design rules are missing.
     With project rules the effective clearance is
     `max(project_clearance, explicit_clearance)` — never smaller than
     either source, so thresholds are never silently relaxed; without
     rules the explicit value is used directly; a malformed `.kicad_pro`
     still fails loudly; default `None` preserves the design-rule-only
     behavior and actionable missing-clearance error.  Invalid clearance
     values are rejected before any board lock/lookup/write (no `.bak`/
     checkpoint): MCP schema validation rejects booleans/strings before
     the handler, admitted non-positive numbers return the structured
     error, and direct calls return that structured error for all invalid
     values (including NaN/inf).
     Manual primitives (`pcb_route_pad_to_pad`, `pcb_route_points`) keep
     `RouteRequest.clearance=None` by default for copper clearance but, via
     `auto_route_pair`, resolve and enforce effective board-edge clearance
     (project `copper_edge_clearance`, else default 0.5 mm; malformed
     project fails loudly).  Diff-pair routing is currently outside #560
     Stage-C edge enforcement: its tracks use only the pair envelope
     against the board outline and paired vias use project edge clearance
     only (no 0.5 mm fallback or explicit rule); `pcb_route_diff_pair`
     also keeps its `gap`/`via_gap` pair-spacing contract, which is not
     board clearance and still requires project design rules.  Use
     pad-to-pad/points or Stage-C when strict edge clearance is required.
     Stage A/B coarse planning is unchanged.
   - Stage-C board-edge clearance (#560): optional plan option
     `edge_clearance_mm` (finite non-negative non-boolean) resolves against
     the project `copper_edge_clearance` as `max(project, explicit)` (never
     weaker); without project rules the explicit value applies, otherwise
     KiCad's default 0.5 mm; malformed `.kicad_pro` still fails loudly.
     The effective value is reported in plan/summary, preflight/execute and
     `RouteResult`.  Stage-C tracks, arcs, waypoint/branch junctions and
     vias keep their copper edge (`width/2 + edge_clearance` or via radius
     plus edge clearance) inside the Edge.Cuts outline and away from cutouts,
     while endpoint pad-zone exemptions for edge-mounted pads are preserved.
     Preflight/execute classify unavoidable edge constraints as
     `failure_category: "board_edge"`,
     `failure_group: "clearance_violation"`, `failure_kind: "board-edge"`,
     `constraint: "board_edge"` and write no violating copper; there is no
     automatic retry/rework.
   - P1 (#543) covers preflight/dry-run, selective replan, automatic
     checkpoints/restore guidance, iteration control and the failure
     taxonomy.  P2 placement-routing feedback and extra Stage-C layer/via
     freedom remain separate; manual routing primitives remain available,
     with the optional explicit `clearance` floor/fallback on pad-to-pad/
     points, pad-to-pad/points enforcing effective board-edge clearance,
     and diff-pair edge clearance documented as a follow-up limitation.
3. **Routing review → explicit decision**
   - `pcb_review_routing` aggregates DRC groups with net/reference
     attribution, ratsnest connectivity, length/skew rule findings and
     per-net state; `run_drc_check`, `get_ratsnest` and `list_tracks`
     provide the underlying evidence.
   - On blocking findings the agent chooses:
     - partial rollback/repair: `pcb_delete_tracks` (and `pcb_delete_vias`)
       or `pcb_route_points`, then re-review; or
     - change placement: use `pcb_clear_affected_nets` to inspect the nets of
       the moved footprints' pads, execute the cleanup when intended, return
       to `pcb_plan_placement` / `pcb_apply_placement_plan`, then replan with
       `pcb_route_plan` / `pcb_route_execute` or repair with
       `pcb_route_points`.
   - Never skip review/evidence and reroute directly.
4. **Checkpoint each round**
   - `pcb_route_execute` lazily creates a byte-exact automatic checkpoint
     (`label="pcb_route_execute"`) immediately before the first actual
     copper write and reports `checkpoint_id`, `checkpoint_sha256`,
     `board_sha256_before`/`board_sha256_after` and `restore_guidance`;
     calls that write no copper (all selected subnets skipped/unrouted/
     malformed/failed before a commit, including partial/skipped/mixed
     Steiner group refusals) create no checkpoint and report
     `checkpoint_id: null` with no-checkpoint guidance; a foreign change
     before/during the checkpoint read discards any orphan checkpoint and
     returns `external_conflict` with `checkpoint_id: null`.  Checkpoint
     save failure aborts before any board write with `reason:
     "checkpoint_failed"`.  Partial failures/cancellation/errors after a
     write keep the checkpoint and remaining state for explicit
     review/rollback.  External conflicts warn to review the external save
     first and never auto-restore over it.
   - `save_pcb_checkpoint` stores additional explicit round checkpoints of
     exact board bytes bound to their SHA-256, with optional `label`, `note`
     (round plan id, review summary, decision reason) and `iteration`.
   - `list_pcb_checkpoints` lists time/label/note/iteration/hash/id.
   - `restore_pcb_checkpoint` is always explicit; it validates the id,
     archive and content hash and keeps the pre-restore board in `.bak`.
     Nothing selects a "best" round or restores automatically.
5. **Stop criteria**
   - `run_drc_check` reports zero blocking errors/warnings (and zero
     unconnected pads);
   - `pcb_review_placement` and `pcb_review_routing` are clean;
   - `run_placement_gate` returns `overall_verdict == "pass"` only with a
     real fixed threshold record and complete evidence; otherwise report
     legality + review clean and never fabricate a gate pass;
   - risk items are satisfied with the required B2/B3 records.

## Reference schematic → PCB baseline (deterministic, issue #499)

`tests/integration/test_sch_to_pcb_workflow.py` is the reproducible reference
baseline.  It starts from an empty project with local (offline) symbol and
footprint libraries, builds a three-sheet hierarchy (root + `MCU` + `Status`)
with 14 footprints / 32 pads, and drives the real tool implementations with
fixed inputs/options.  The module skips with an explicit reason only when a
working headless `kicad-cli` 10 is unavailable; with it available the whole
flow runs.  Run from the repository root:

```bash
UV_FROZEN=1 KICAD_VERSION=10 uv run pytest tests/integration/test_sch_to_pcb_workflow.py -q
```

The LLM owns the design decisions (grouping, placement exceptions, net/pad
topology, routing link order and repair choice); tools compute reports or
execute explicit requests and never choose topology or modify the netlist.
The fixed fixture only proves the tool chain works end to end and does not
hard-code LLM output or random choices.

### Tool sequence and measured reference evidence

| Stage | Real tools exercised | Reference result recorded in report |
| --- | --- | --- |
| Schematic hierarchy | `create_project`, `add_sheet_symbol` with sheet pins, `add_label_to_schematic` (hierarchical/global/local), local libraries and place builders | 3 reachable sheets; 14 symbols / 32 pins; `/SIG` and `/MCU/SIG` remain distinct; `EN` global; power nets connected |
| Placement | groups via `assign_symbols_to_group`, `schematic_plan_placement`, `schematic_apply_placement_plan`, `schematic_review_placement` | placement review clean on every sheet; explicit overrides applied (no ungrouped/illegal items) |
| Wiring + ERC | `schematic_plan_wiring`, `schematic_apply_wiring_plan`, `run_erc`, `schematic_review_wiring` | 20 wire segments, 5 junctions, 0 conflicts/unresolved; ERC 0 errors / 0 warnings; wiring review clean for all 3 sheets |
| Checkpoint | `save_schematic_checkpoint`, `list_schematic_checkpoints` | checkpoint snapshot contains the 3 hierarchical `.kicad_sch` files and lists it |
| PCB sync | `sync_pcb_from_schematic` dry-run then apply | dry-run `added=14`; apply `added=14`, `updated=0`, `unmatched=0`, `errors=[]`; 32 board pads match schematic pin nets with 0 mismatches |
| PCB placement | `set_board_outline_rect`, `set_footprint_position`, `pcb_plan_placement`, `pcb_apply_placement_plan`, `pcb_review_placement` | 14 anchors placed inside 80×60 mm outline; plan legality clean (11 moves); apply succeeds; placement review clean (0 violations) |
| Routing + DRC | `pcb_route_plan`, `pcb_route_execute`, `pcb_route_pad_to_pad`, `run_drc_check`, `pcb_review_routing` | EN plan assigned=1/unassigned=0; execute written=1/failed=0; 22 remaining MST links routed (21 PNS + 1 A*), 0 failed; full multi-net batch assigned=23/written=23/failed=0 across both copper layers; DRC 0 errors / 0 warnings; routing review clean with 0 unconnected pads |

**Stop criteria for this loop:** schematic ERC 0 errors/0 warnings,
`schematic_review_placement` and `schematic_review_wiring` clean on every
sheet, hierarchical semantic checks pass, PCB sync errors/unmatched/mismatches
are zero, `pcb_review_placement` and `pcb_review_routing` are clean, and
`run_drc_check` reports 0 errors / 0 warnings with zero unconnected pads.
If no fixed threshold record and complete evidence items exist, report
legality + review clean rather than fabricating `run_placement_gate` pass;
the reference test does not claim a gate pass without its threshold set.
Save a checkpoint after each reviewed round (`save_schematic_checkpoint` /
`save_pcb_checkpoint`) and restore only on explicit request.  When a later
footprint move makes copper stale, use `pcb_clear_affected_nets(dry_run=True)`
to inspect the affected nets/copper/connectivity, then `dry_run=False` only
if cleanup is intended, followed by re-placement and re-routing.

### Negative control (real failure, not hidden)

The integration file includes
`test_negative_control_unapplied_sync_fails_clean_invariant`: it runs the
same deterministic flow but applies only the dry-run sync.  The real tool
returns `sync_dry_run_added=14` while the board is never written, so the
recorded report has `sync_success=false`, `board_footprint_count=0`,
`board_pad_count=0` and `netlist_mismatch_count=32` (all schematic pins
missing).  The shared invariant assertion raises `AssertionError: PCB sync
was not applied`; the test verifies that red path with `pytest.raises` and
writes the report without local absolute paths.  Run it with:

```bash
UV_FROZEN=1 KICAD_VERSION=10 uv run pytest tests/integration/test_sch_to_pcb_workflow.py -k negative_control -q
```

### Pilot gaps and scoped workarounds

Fresh `create_project` output already writes the root
`schematic.top_level_sheets` entry (root schematic filename and matching
top-level UUID), so the hierarchical sheet tools work without patching
`.kicad_pro`.  The reference fixture can run today with narrow, documented
workarounds for the remaining gaps; the real reports/assertions remain
unrelaxed.  Each gap is tracked separately:

- #508 — `schematic_apply_placement_plan` cannot locate a lone child sheet
  symbol; the fixture uses two child sheets (also required by the hierarchy
  reference design).
- #509 (fixed) — multi-net `pcb_route_plan` / `pcb_route_execute` now
  negotiates different nets out of shared interior same-layer region cells
  (endpoint-only coexistence does not block convergence, while endpoints still
  block other nets' interior traversals), so the full 23-subnet reference
  batch executes cleanly (PNS guided routing with vias where needed); the
  fixture also keeps the reviewed EN selection plus explicit
  `pcb_route_pad_to_pad` repair path (PNS then A*) verified with real DRC and
  routing review.

## Affected-net copper cleanup (`pcb_clear_affected_nets`)

`pcb_clear_affected_nets(pcb_path, refs, dry_run=True)` targets exactly the
nets connected to the listed moved footprints' pads.

* **Read-only default (`dry_run=True`)** leaves board bytes and mtime
  unchanged, creates no `.bak`, and reports:
  - `footprints`: each reference's pad entries and pad nets;
  - `affected_nets`: per net, `tracks`/`segments`, `arcs`, `vias`, sorted
    `layers`/`layer_counts`, coordinate `bounds`, `pad_count`, `connected`
    (shared router connectivity graph), `unconnected_pads` and
    `connectivity_error` (`connected: null` with an error message when the
    check fails, never a false disconnected verdict);
  - `counts`: total segments/arcs/vias that would be removed.
* **Execution (`dry_run=False`)** removes only those affected nets'
  top-level `(segment ...)`, `(arc ...)` and `(via ...)` records.  Other
  nets' copper, all footprints and all zones stay byte-identical.  The write
  uses the per-board single-writer lock, an external-change fingerprint
  check, an atomic write and a `.bak`; the result returns `deleted_counts`,
  `deleted_objects` and `backup_path`.
* An unknown reference returns a structured error and writes nothing.
* With no affected nets or nothing to delete the call is a no-op (`written:
  False`, no backup).
* Cleanup never replans or reroutes automatically; the agent follows with
  `pcb_route_plan` / `pcb_route_execute` or `pcb_route_points`.

## Board checkpoints (`save_pcb_checkpoint`, `list_pcb_checkpoints`, `restore_pcb_checkpoint`)

* **Format:** one JSON file per checkpoint containing the exact board bytes
  (base64), metadata (`checkpoint_id`, `created_at`, `label`, `note`,
  `iteration`, `size_bytes`) and the SHA-256 of the stored bytes.
* **Storage and retention:** under the user-data checkpoint root
  `kcaa/pcb_checkpoints` (overridable with the `KCAA_PCB_CHECKPOINT_DIR`
  environment variable or the `storage_dir` argument); never inside the
  project or repository.  Each board gets a subdirectory keyed by a hash of
  its canonical path.  The newest 20 checkpoints per board are retained by
  default (`keep` overrides); older files are pruned when a new checkpoint is
  saved.
* **Safety:** saves and restores are atomic; restore validates the checkpoint
  id, board binding, archive JSON and content SHA-256 before writing, keeps
  the current board in `<pcb_path>.bak` and records `backup_path`.  Unknown
  ids, invalid ids, corrupted files and hash mismatches return structured
  errors and write nothing.  Restore is explicit — there is no automatic
  best-round selection or automatic rollback.
* **Route execution integration:** `pcb_route_execute` lazily calls the
  same checkpoint manager automatically immediately before the first
  actual batch write; calls that write no copper create no checkpoint and
  return `checkpoint_id: null` with no-checkpoint guidance, while a
  checkpoint save failure aborts before any board write.  Responses with a
  checkpoint return `checkpoint_id`, `checkpoint_sha256`, board hashes and
  `restore_tool`/`restore_guidance` so a partial or failed attempt can be
  rolled back with `restore_pcb_checkpoint`.  `pcb_route_preflight` and
  `pcb_route_replan` never create checkpoints or write the board.

## Non-goals

No joint placement-routing optimizer, automatic convergence loop,
automatic DRC→rework/re-negotiation or auto-rollback; no electrical/SI/EMC
sign-off; no multi-user or remote checkpoint storage.  Manual routing
primitives (`pcb_route_pad_to_pad`, `pcb_route_points`, multi-layer PNS)
remain available: pad-to-pad/points add the optional explicit `clearance`
floor/fallback (#561) and enforce effective board-edge clearance, while
diff-pair edge clearance is an explicit follow-up limitation
(`pcb_route_diff_pair` keeps its pair-gap contract and project
design-rule clearance behavior).  P2 placement-routing
feedback/evaluation metrics remain out of scope; the merged baseline
already includes the THT/Steiner planning fixes, strict boolean option
validation (`StrictBool`) and version `0.2.17`, and there is no automatic
DRC→rework loop or one-shot convergence requirement.
