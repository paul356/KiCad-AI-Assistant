---
name: pcb-workflow
priority: 70
description: "Agent PCB loop: placement plan/review/apply, route plan/execute, review, affected-net cleanup, checkpoints"
tools: [pcb_clear_affected_nets, save_pcb_checkpoint, list_pcb_checkpoints, restore_pcb_checkpoint]
---
# PCB agent outer loop (review-driven, no automatic loop)

This playbook is the explicit decision procedure for one PCB iteration.  The
agent owns every decision and every checkpoint choice; MCP tools only compute
evidence or execute an explicit request.  Automatic tools are never the
decision-maker, and the agent must not skip review/evidence and reroute
directly.  No tool automatically picks a "best" round, restores a checkpoint,
or starts an automatic placement-routing loop.

## 0. Schematic sync first

Start only after schematic ERC, placement review and wiring review are clean
(see `schematic-placement` / `schematic-wiring`).  Call
**sync_pcb_from_schematic(dry_run=True)** and review `added`, `updated`,
`unchanged`, `unmatched`, `missing_nets` and `errors`; then call again with
`dry_run=False` only when the report is understood and acceptable.  Confirm
that serialized board pad nets match the hierarchical schematic netlist
before placement.  Unmatched nets or sync errors are evidence to fix, never
a reason to weaken assertions.  Use only the current registered sync, plan,
apply and review tools (no removed legacy batch entry points).

Newly added footprints land in deterministic default positions; they are not
yet legally placed.  Continue with the placement/outline steps below.

## 1. Placement plan → review → apply

0. First call **set_board_outline_rect** for the target board and use
   **set_footprint_position** to move tier-1/2 anchors (connectors,
   regulators, MCUs) inside the outline; tier-1/2 anchors are fixed by the
   planner and an out-of-outline anchor makes legality/review fail.
1. Call **pcb_plan_placement** to get a read-only placement proposal
   (`plan_id`, canonical `pcb_path`, per-footprint `from`/`to` moves,
   objective before/after, legality payload).  It writes nothing.
2. Review the proposal with **pcb_review_placement** (read-only legality,
   objective metrics, indicators and hotspots) and/or **score_placement**.
   For the B3 review gate, collect the required evidence and call
   **run_placement_gate** only when the deterministic checks are ready.
3. Adjust or accept the proposal: choose a subset with `refs` and/or edit
   individual targets with `overrides`, then call
   **pcb_apply_placement_plan**.  Do not assume unselected footprints moved.
4. If the board was changed externally, the plan is stale: create a new one
   with **pcb_plan_placement** instead of forcing the old plan.

## 2. Coarse route plan → agent adjustment → detail execute

1. Call **pcb_route_plan** (read-only) with the routing options and inspect
   the concise soft-intent report: netless pads with an empty/blank net
   (`(net "")`, e.g. NPTH mounting holes) are excluded from default plan
   scope and decomposition; an explicit `nets` filter must name real
   non-empty nets (`nets=[""]`/unknown names return the existing
   unknown-net error and create no plan).  The report includes `summary`
   (`stopped_reason`
   `converged`/`max_iterations`/`stagnant`, `overflow_trend`,
   `iteration_history`, effective `max_iterations` default 10 and
   `stagnation_patience` default 4, congestion hotspots/overflow + affected
   nets/pads/refs), `nets` and `subnets` (corridor regions,
   priority/difficulty/estimated cost, allowed/preferred layers, via
   budget/preference, topology) and `unrouted` reasons/actions (`reason_code`
   values `no_region`, `pad_isolated`, `steiner_branch_incomplete`,
   `no_path`, `unrouted`) with
   `failure_category`/`failure_group`/`failure_context`.  Synthetic Steiner
   branch groups are all-or-nothing: an incomplete group withholds every
   sibling leg with `reason_code="steiner_branch_incomplete"` so no dangling
   partial branch is written.  Dense anchors/layer sequences/via points
   require `include_detailed_guide=True` (debug/backward view), and both
   `include_detailed_guide` and `include_congestion_map` are strict JSON
   booleans (`true`/`false`; strings/numbers are rejected at the MCP
   boundary).  Required options include `track_width_mm` and
   `clearance_mm` (reference fixture: `0.25` / `0.2`); both also propagate
   into Stage-C `RouteRequest.width`/`clearance` for preflight/execute,
   overrides, selectors and replans.  Effective clearance is
   `max(project, explicit)` when project design rules resolve; a board with
   no `.kicad_pro`/design-rules section (reference `.kicad_pcb`-only copy)
   uses the explicit plan clearance directly, while a malformed/corrupt
   `.kicad_pro` (unreadable/non-UTF-8, invalid JSON, explicit `null`/non-object
   nested sections, non-numeric known design-rule values) and a missing-both
   case still fail loudly (the error names `clearance=` on the manual
   tools, `options.clearance_mm` when creating a plan with
   `pcb_route_plan` — preflight/execute use the plan's stored options,
   and replan cannot change Stage-A options such as `clearance_mm` — and
   `RouteRequest.clearance`).  For `.kicad_pcb`-only/reference boards
   without `.kicad_pro`, manual fallback `pcb_route_pad_to_pad` /
   `pcb_route_points` must pass both `width` and `clearance`; with
   project rules effective clearance is `max(project, explicit)` (never
   a silent relaxation), missing rules use explicit directly, malformed
   `.kicad_pro` still fails loudly, and default `None` keeps
   design-rule-only behavior.  Optional `edge_clearance_mm` sets the
   Stage-C board-edge copper clearance: effective value is
   `max(project_copper_edge_clearance, explicit)` when project rules resolve,
   the project value alone when only rules exist, explicit-only when project
   rules are unavailable, otherwise KiCad's default 0.5 mm; malformed
   `.kicad_pro` fails loudly.  Stage-C tracks/arcs/junctions/vias keep their
   copper edge (`width / 2 + edge_clearance`; via radius plus edge clearance)
   inside the Edge.Cuts outline and away from cutouts, preserving endpoint
   pad-zone exemptions for edge-mounted pads; `check_vias` uses
   `max(project_edge, edge_clearance_mm)`.  Effective `edge_clearance_mm` is
   reported in plan/preflight/execute reports.  `pcb_route_diff_pair` keeps
   its pair-gap contract and still needs project design rules; it is outside
   #560 Stage-C edge enforcement (pair envelope only; project edge clearance
   on paired vias only).  Keep the selected
   `pcb_route_plan` / `pcb_route_preflight` / `pcb_route_execute` evidence
   separate from later repairs; never report a failed execute as a pass.
2. Call **pcb_route_preflight** (read-only, same selector/overrides
   schema as execute) before writing copper.  It is a **per-entry dry
   run**: it evaluates each selected subnet through the same PNS dry-run
   request and gates and reports `feasible`,
   `blocking_class` (`planning_unrouted` / `not_realizable_by_pns` /
   `actionable_constraint`), blocking reason, effective
   `edge_clearance_mm`, corridor/layer/via/pad/ref evidence,
   `failure_category`/`failure_group`/`suggested_action` and
   `board_sha256_before`/`after` with no board write, `.bak`, checkpoint,
   or plan mutation/pruning.  Preflight does **not** enforce execute's
   Steiner branch-group all-or-nothing rules (partial selection, group-leg
   `skip`, mixed executed/non-executed groups) and does not run the
   branch-level atomic commit/postcheck, so a partial group leg can
   preflight `feasible` while execute refuses/stages the whole group;
   execute owns those group rules.  Cancellation returns structured
   `reason: "cancelled"` with unchanged hashes and no writes, and expired
   plans are unavailable without eviction.  Malformed/incomplete plan
   entries return a structured blocked result with `reason_code`/
   `failure_category: "invalid_plan_entry"` and `failure_group: null`;
   unexpected router errors become structured blocked results
   (`failure_kind: "internal-error"`); neither aborts sibling subnets or
   leaks raw exceptions.  The agent reads the report,
   selects a subnet/net
   subset/order and adjusts only what the evidence calls for (`via_pairs`
   to restrict transitions, explicit `waypoints` override, or skipping
   subnets; `layer_hint` is accepted only with explicit `waypoints`).
   Replanning is an explicit agent choice, never a silent retry.
3. Execute the reviewed selection with **pcb_route_execute**.  By default
   PNS uses the soft corridor: PNS owns local path geometry, detours,
   waypoint-gate tolerance and via-site micro-shift, while the corridor
   fixes the layer transition sequence and via budget.  Route copper must
   stay in the corridor tube, use only `allowed_layers` and stay within
   `via_budget`; missed waypoint gates are informational, but failed via
   gates return `route-failure` with actionable `failure_category`
   (`via_site_unavailable` / `via_transition_not_allowed`).  Board-edge
   constraints return structured `failure_category: "board_edge"`,
   `failure_group: "clearance_violation"`, `failure_kind: "board-edge"` and
   `constraint: "board_edge"` with no violating copper written; there is no
   automatic retry/rework.  Failed subnets
   return structured evidence (`status`, `failure_category`,
    `failure_group`, `suggested_action`, `failure_context`, `reason`,
   violated waypoints, corridor/layer/via exits, via violations) and write
   no copper.  Malformed/incomplete plan entries return a structured
   `route-failure` with `failure_category: "invalid_plan_entry"`, and
   unexpected router errors return `failure_kind: "internal-error"`;
   neither aborts sibling subnets.  Execute lazily saves an automatic
   pre-write checkpoint immediately before the first actual copper write
   and returns `checkpoint_id`, checkpoint/board hashes and
   `restore_guidance`; calls that write no copper create no checkpoint and
   report `checkpoint_id: null` with no-checkpoint guidance.  A foreign
   change before/during the checkpoint read discards any just-created
   checkpoint and returns `external_conflict` with `checkpoint_id: null`.
   Checkpoint failure aborts before any write with `checkpoint_failed`.
   Malformed non-finite/huge numeric entry fields are rejected as
   `invalid_plan_entry` before geometry is built.  Responses
   include consistent `written_ids`/`failed_ids`/`remaining_ids` aliases.
   Clearance/obstacle
   PNS failures are classified before layer/via heuristics (real
   `No obstacle-avoiding path ... on layer F.Cu` -> `obstacle_blocked`,
   final DRC/clearance -> `clearance_violation`); operational
   `postcheck_failed`/`write_failed`/`external_conflict`/cancelled entries
   report `failure_group: null` with operational actions.  Read the
   evidence before deciding the next call.  The deterministic reference
   board runs its full multi-net batch cleanly (different nets are
   negotiated out of shared same-layer region cells, with vias/B.Cu where
   needed); if a subnet still fails, use **pcb_route_replan** to recompute
   only the remaining/failed ids (read-only, preserves successful copper,
   unselected corridors and plan id; options limited to Stage-B
   negotiation knobs, structural Stage-A changes require a fresh plan) or
   keep the real result and repair explicit pad pairs with
   **pcb_route_pad_to_pad** (PNS first, A* fallback when a path fails);
   pass `allow_same_net_contact=True` only for intentional same-net
   branches/merges.  Re-run DRC/review after repairs; do not hide failed
   subnets.  There is no automatic DRC→rework loop or auto-restore.

## 3. Routing review and the rollback/repair decision

1. Call **pcb_review_routing** for the read-only report (DRC groups with
   net/reference attribution, ratsnest unconnected pairs, length/skew rules,
   per-net state), and use **run_drc_check**, **get_ratsnest** and
   **list_tracks** as needed to confirm the evidence.
2. If the report has no blocking items, continue to the stop check below.
3. Otherwise the agent explicitly chooses one action:
   - **Partial rollback/repair:** remove the bad copper with
     **pcb_delete_tracks** (and **pcb_delete_vias** for vias) or repair a
     dangling endpoint with **pcb_route_points**, then re-check with
     **pcb_review_routing** / **run_drc_check**.
   - **Change placement:** if a footprint move makes old copper stale, call
     **pcb_clear_affected_nets(pcb_path, refs=[...], dry_run=True)** to list
     the moved footprints' pad nets, per-net copper counts/layers/bounds and
     connectivity (`connected: null` plus `connectivity_error` if the check
     fails).  Review that report, then call the same tool with
     `dry_run=False` to remove only those affected nets' segments/arcs/vias
     (other nets, footprints and all zones stay byte-identical).  Return to
     step 1 with **pcb_plan_placement** / **pcb_apply_placement_plan**, then
     replan with **pcb_route_plan** / **pcb_route_execute** or repair with
     **pcb_route_points**.
   Never skip the review/evidence and reroute directly; never assume the
   cleanup tool rerouted anything.

## 4. Save a round checkpoint

**pcb_route_execute** lazily creates a byte-exact automatic checkpoint
immediately before the first actual copper write and returns
`checkpoint_id`, `checkpoint_sha256`, `board_sha256_before`/`after` and
`restore_guidance`; calls that write no copper create no checkpoint and
report `checkpoint_id: null` with no-checkpoint guidance, a foreign
change before/during the checkpoint read discards any orphan checkpoint
and returns `external_conflict` with no checkpoint, and checkpoint save
failure aborts before any write.  Partial
failures/cancellation/errors after a write keep that checkpoint and the
remaining state for explicit review.  For external conflicts review the
external save first and never auto-restore over it.  After each reviewed round,
record additional checkpoints with **save_pcb_checkpoint**: pass `label`
(for example round or plan id), `iteration` and a `note` containing the
round's plan id, review summary and decision reason.  The returned
`checkpoint_id` and `sha256` bind the exact board bytes;
**list_pcb_checkpoints** shows time, label, note, iteration and hash.  Use
**restore_pcb_checkpoint** only when the agent explicitly decides to roll
back; it validates the id/archive/hash and keeps the pre-restore board in
`.bak`.  There is no automatic best-round selection or auto-restore.

## 5. Stop criteria and evidence

Stop only when all of the following hold and cite the measured evidence:

1. **run_drc_check** reports zero blocking errors and zero warnings (and
   **pcb_review_routing** is clean with zero unconnected pads);
2. schematic ERC/placement/wiring reviews are clean and synced board pad
   nets equal the hierarchical schematic netlist;
3. **pcb_review_placement** is clean (legality violation count 0, gate
   passed) and **pcb_review_routing** is clean;
4. a fixed threshold record and complete evidence items exist before
   claiming **run_placement_gate** returns `overall_verdict == "pass"`; if
   no fixed gate thresholds/records were supplied, use legality + review
   clean as the acceptance evidence and never fabricate gate pass;
5. **save_pcb_checkpoint** records the final reviewed board with the plan
   id/review summary/decision reason, and the report/evidence omits local
   absolute paths.

If any criterion is not met, choose the appropriate explicit action above,
save the next checkpoint and continue.  Never treat a skipped review,
unapplied sync or missing evidence as a pass.  For the deterministic
reference command and real negative-control summary see
`tests/integration/test_sch_to_pcb_workflow.py` and `docs/pcb-workflow.md`.
