# PCB Agent Workflow Guide

This page documents the explicit outer loop an agent follows to iterate on a
PCB: placement proposal, routing proposal, review, targeted rollback/cleanup,
and bounded checkpoints.  There is **no automatic convergence loop**: the
agent is the only decision-maker, and every write is an explicit tool call
with its own evidence.

## Loop overview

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
2. **Coarse route plan → agent adjustment → detail execute**
   - `pcb_route_plan` is read-only and returns a `plan_id` plus the report:
     congestion summary/hotspots, per-subnet anchors/layer sequence/via
     points/costs, and unrouted reasons.
   - The agent reads the report, selects a subnet/net subset and supplies
     overrides only where the evidence requires it.
   - `pcb_route_execute` routes the reviewed selection through Stage C once
     per subnet; failures return structured evidence and write no copper.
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
   - `save_pcb_checkpoint` stores exact board bytes bound to their SHA-256,
     with optional `label`, `note` (round plan id, review summary, decision
     reason) and `iteration`.
   - `list_pcb_checkpoints` lists time/label/note/iteration/hash/id.
   - `restore_pcb_checkpoint` is always explicit; it validates the id,
     archive and content hash and keeps the pre-restore board in `.bak`.
     Nothing selects a "best" round or restores automatically.
5. **Stop criteria**
   - `run_drc_check` is clean;
   - `run_placement_gate` returns `overall_verdict == "pass"`;
   - `pcb_review_routing` has no blocking items;
   - risk items are satisfied with the required B2/B3 records.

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

## Non-goals

No joint placement-routing optimizer, automatic convergence loop or
auto-rework; no electrical/SI/EMC sign-off; no multi-user or remote
checkpoint storage.
