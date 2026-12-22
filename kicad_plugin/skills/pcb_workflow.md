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

## 1. Placement plan → review → apply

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
   `summary` (congestion hotspots/overflow), `subnets` (marks, anchors,
   layer sequence, via points, costs) and `unrouted` reasons.
2. The agent reads the report, selects a subnet/net subset and adjusts only
   what the evidence calls for (anchors/waypoints, layer hint, via pairs, or
   skipping subnets).  Replanning is an explicit agent choice, never a silent
   retry.
3. Execute the reviewed selection with **pcb_route_execute**.  Failed
   subnets return structured evidence (`status`, `reason`, violated
   waypoints, corridor exits, via violations) and write no copper.  Read the
   evidence before deciding the next call.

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

After each reviewed round, record what happened with
**save_pcb_checkpoint**: pass `label` (for example round or plan id),
`iteration` and a `note` containing the round's plan id, review summary and
decision reason.  The returned `checkpoint_id` and `sha256` bind the exact
board bytes; **list_pcb_checkpoints** shows time, label, note, iteration and
hash.  Use **restore_pcb_checkpoint** only when the agent explicitly decides
to roll back; it validates the id/archive/hash and keeps the pre-restore
board in `.bak`.  There is no automatic best-round selection or auto-restore.

## 5. Stop criteria

Stop only when all of the following hold and cite the measured evidence:

1. **run_drc_check** reports no blocking DRC errors (DRC clean);
2. **run_placement_gate** returns `overall_verdict == "pass"` (placement gate
   pass, with its evidence items complete);
3. **pcb_review_routing** reports no blocking items (and ratsnest/DRC
   evidence is clean);
4. risk items (B2/B3 records) are satisfied with the required gate/evidence
   records.

If any criterion is not met, choose the appropriate explicit action above,
save the next checkpoint and continue.  Never treat a skipped review or
missing evidence as a pass.
