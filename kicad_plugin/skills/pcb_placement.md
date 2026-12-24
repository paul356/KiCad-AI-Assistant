---
name: pcb-placement
priority: 60
description: "Footprint positioning, overlap check, align/distribute, placement plan/apply, placement jobs, scoring, ordering, free-area search"
tools: [set_footprint_position, get_footprint_bbox, get_board_bounding_box, flip_footprint, set_footprint_property, get_footprint_text, set_footprint_text, align_footprints, distribute_footprints, move_footprints_by_delta, assign_footprints_to_group, move_footprint_group, add_footprints_to_pcb, remove_footprints_from_pcb, suggest_placement_order, score_placement, pcb_review_placement, pcb_plan_placement, pcb_apply_placement_plan, start_placement_job, get_placement_job_status, cancel_placement_job, find_free_pcb_area, run_placement_gate]
---
# PCB placement workflow
**Review before deciding the next step:** call `pcb_review_placement` for a
read-only placement report reusing the `score_placement` objective, metrics
and indicators plus sorted legality violations (blocking vs diagnostic),
HPWL contributor hotspots and density hotspot.  It never writes the board or
creates a `.bak`, never calls `run_placement_gate`, and performs no automatic
rework — use it to decide which explicit placement tool or gate call to make
next.
- Before placing, call **get_board_info** + **list_footprints** to understand
  the current layout.
- Use **get_footprint_bbox** (batch: `references` list) to get the courtyard
  bounding box of one or more footprints in world coordinates.  Use this to
  check for overlaps before positioning.
- Use **get_board_bounding_box** to get the union bbox of all footprint
  courtyards — useful for sizing the board outline around all components.
- Move or rotate footprints: **set_footprint_position(pcb_path, items)**.
  Each ``items`` entry is ``{"reference", "x"?, "y"?, "rotation"?}`` (e.g.
  ``[{"reference": "U1", "x": 100.0, "y": 50.0}, {"reference": "R2",
  "rotation": 90}]``).  Any of x/y/rotation omitted (or ``null``) in an
  entry leaves that coordinate unchanged; at least one must be provided per
  entry.  All references are validated against the board before any move:
  an unknown reference rejects the whole batch with ``success: false``,
  ``applied_count: 0`` and no file change.  After that pre-check, if a
  requested position causes a courtyard collision, the tool automatically
  adjusts to the nearest free spot; if none is found within 20 mm, that
  footprint keeps a per-reference error while the rest of the batch is still
  applied.  A write failure leaves the original board untouched.
- Flip a footprint between F.Cu and B.Cu: **flip_footprint(pcb_path,
  reference)**.  All child layer items are updated automatically, and the
  geometry is mirrored by KiCad's flip rules (pad local coordinates/angles,
  graphics, text position and mirror flag, footprint rotation), so the
  component's board position is unchanged — only the pad-relative geometry
  reflects across the footprint origin.
- Set or create a footprint property (Reference, Value, Datasheet, or custom
  field) on one or more footprints: **set_footprint_property(pcb_path, items)**.
  Each ``items`` entry is ``{"reference", "property_name", "value"}``, so
  targets can carry different property/value pairs in one call.
- Inspect and fix silkscreen text geometry: **get_footprint_text(pcb_path,
  references?)** returns each field's size, thickness, position, rotation,
  alignment, layer, and visibility; **set_footprint_text(pcb_path, items)**
  changes any subset of those per ``{"reference", "field", ...}`` entry
  (move, resize, rotate, align, hide/show) without changing the text value.

## Editable placement proposal (plan → review/adjust → apply)

Preferred workflow for an LLM-driven global pass: produce a read-only plan,
review or edit a subset of footprints, then apply it once.

1. **Plan** — **pcb_plan_placement(pcb_path, weights?, iterations?,
   locked_refs?, *, refine=True, edge_clearance_mm?)** runs the same shared
   solver/legalizer/refinement and hard legality gate as the job, but never
   writes the board (content, mtime and backups unchanged).  It returns
   canonical ``pcb_path``, ``plan_id`` (bound to the board fingerprint, TTL
   1 hour, single-use), ``created_at``/``expires_at``, ``parameters`` and
   ``moves`` — one entry per movable footprint, sorted by reference:
   ``{reference, from: {x_mm, y_mm, rotation_deg}, to: {...}, moved}``
   (unchanged movable footprints are listed with ``moved: False``).  Reported
   coordinates are four-decimal approximations; the stored plan keeps exact
   final positions and rotations.  Locked/fixed footprints and those without
   a courtyard are omitted from ``moves`` but still count in the objective
   and legality checks.  The payload also carries
   ``objective_before/after``, ``terms_before/after``,
   ``metrics_before/after``, ``movable_count``, ``moved_count``,
   ``max_displacement_mm``, ``legality`` and ``refinement``.  A plan with no
   movable footprints succeeds with ``moves: []``.
2. **Review/adjust** — compare the moves and objective, then choose either a
   full apply, a subset ``refs``, or per-footprint ``overrides``
   (``[{reference, x_mm?, y_mm?, rotation_deg?}]``; omitted coordinate keys
   take the plan's exact stored target, not the rounded report ``to`` or the
   board's current value).
3. **Apply** — **pcb_apply_placement_plan(plan_id, pcb_path, *, refs?,
   overrides?)** must receive the exact ``pcb_path`` returned by the plan
   (mismatched paths return ``invalid_argument``).  It validates the
   request, re-runs the hard legality gate on the final exact positions of
   the applied refs, checks the board fingerprint, writes once atomically
   with a ``.bak`` backup and consumes the plan.  Unselected footprints keep
   their existing position and orientation untouched; ``refs=None`` applies
   every movable footprint in the plan (a zero-movable plan returns
   ``invalid_argument``).
4. **Errors** — payloads are ``{error, reason}``: ``plan_not_found``,
   ``plan_expired`` (older than TTL), ``plan_consumed`` (already applied),
   ``stale_plan`` (board changed after planning), ``invalid_argument``,
   ``legality_failed`` (with structured ``violations`` and ``legality``),
   ``board_busy``, ``conflict`` or ``write_failed``.  Failed applies do not
   consume the plan; a stale/expired plan must be regenerated with
   ``pcb_plan_placement``.  Plan and apply both take the per-board lock;
   a busy board returns ``board_busy``.

## Reference schematic-to-PCB placement sequence

For the end-to-end reference workflow, sync the schematic first
(`sync_pcb_from_schematic`), draw the outline with `set_board_outline_rect`,
and place tier-1/2 anchors inside it with `set_footprint_position` before
`pcb_plan_placement` (fixed anchors outside the outline make the hard
legality gate fail).  Review `pcb_plan_placement` metrics and legality, then
apply with `pcb_apply_placement_plan`; require `pcb_review_placement` clean
(`violation_count == 0`) before routing.  If a later footprint move makes
existing copper stale, inspect its nets with `pcb_clear_affected_nets`
(`dry_run=True`) and execute cleanup explicitly with `dry_run=False` before
replanning.  Call `run_placement_gate` only with real fixed thresholds and
complete evidence; otherwise report legality + review clean rather than
faking a gate pass.  Save a checkpoint with `save_pcb_checkpoint` after each
reviewed round (list with `list_pcb_checkpoints`, restore explicitly with
`restore_pcb_checkpoint`).  The deterministic reference fixture is
`tests/integration/test_sch_to_pcb_workflow.py`.

## Automatic placement (analytic job, legacy single-call path)

The background job remains available for callers that want a single
fire-and-forget pass; for reviewable placement prefer the plan → adjust →
apply flow above.  The job now defaults to ``dry_run=True`` (read-only, no
board write and no ``.bak``); only an explicit ``dry_run=False`` opts into
the legacy automatic write.

1. **Read the tier order** — **suggest_placement_order(pcb_path)** sorts
   every footprint by tier.  Tier 1 (connectors, mounting holes, test
   points, single-pad parts) and tier 2 (ICs, transistors, regulators,
   relays ``RLY``/``K``, high-pad-count parts) are the fixed anchors;
   tier 3 (crystals, larger passives) and tier 4 (resistors, small
   capacitors, inductors, diodes) are the movable ones.  The job uses the
   same classification, so this call previews what it will keep pinned.
2. **Take the baseline before optimizing** — call **score_placement(pcb_path)**
   on the untouched board and keep ``hpwl_weighted_mm`` (the netclass-weighted
   value ``J`` uses; on an all-Default board it equals ``hpwl_mm``),
   ``congestion.peak_density``
   (peak courtyard **area fraction** of a 5 mm grid cell, 0–1; the legacy
   component count is the diagnostic ``congestion.peak_component_count``) and
   ``decap_proximity_mm``
   (``null`` when no decoupling capacitors are detected).  Rebuild the
   ``baseline`` argument from these keys (feed the weighted HPWL as
   ``hpwl_mm``, plus ``peak_density`` and ``decap_proximity_mm``) for every
   later score call.  A baseline taken
   after the optimization makes J meaningless (see invariants).
3. **Preview with the default dry run** — **start_placement_job(pcb_path, ...)**
   returns a ``job_id`` in well under a second and runs the solve on a
   worker thread: solve → legalize → (skipped) write.  ``dry_run`` now
   defaults to ``True`` (read-only: content and mtime unchanged, no ``.bak``);
   pass ``dry_run=False`` explicitly for the legacy automatic write.  Prefer
   ``pcb_plan_placement`` → review/adjust → ``pcb_apply_placement_plan``
   (passing back the plan's ``pcb_path``) when you want to inspect or edit
   individual moves first.  ``weights``
   (``hpwl``/``density``/``decap``, default 1.0/0.3/0.2, plus optional
   ``netclass_power``/``netclass_high_speed``/``netclass_differential``/
   ``netclass_default`` per-net HPWL overrides), ``iterations``
   (1-500, default 100) and ``locked_refs`` are the other knobs.
4. **Poll** — **get_placement_job_status(job_id)** reports ``state``
   (``queued``/``running``/``done``/``cancelled``/``failed``/``conflict``),
   ``phase`` (``solve``/``write``/``done``) and ``iteration``.  A ``done``
   job carries ``result`` (``objective_before``/``objective_after``,
   ``terms_after``, metrics, ``effective_weight_sum``, ``backup_path``) —
   or ``report_error`` instead of ``result`` when building the report
   failed after the board was committed; that case is still ``done``,
   never ``failed``.
5. **Cancel if needed** — **cancel_placement_job(job_id)** sets the
   cancel token and returns immediately.  A cancellation before the single
   atomic write leaves the board file byte-identical and creates no backup;
   the terminal state is ``cancelled``, not ``failed``.
6. **Compare on the same baseline** — the job reports ``objective_before``,
   ``objective_after``, ``terms_after`` and ``improved`` in ``result``.
   After a writing run, re-score the board with the baseline from step 2 to
   confirm the on-disk result; a dry run leaves the board untouched, so the
   job's reported metrics are the comparison.
7. **Write once the hard legality gate passes** — use
   ``pcb_plan_placement`` → ``pcb_apply_placement_plan(plan_id, pcb_path,
   ...)`` for the primary write flow, or dispatch the legacy
   ``start_placement_job(..., dry_run=False)`` explicitly: a blocking
   violation (``courtyard_overlap``,
   ``outline_violation``, ``keepout_violation`` or ``opening_violation``)
   refuses the write and returns structured ``violations``.  Report the
   before/after J comparison and any ``violations`` to the user, but do not
   wait for user confirmation before writing.  The job writes once, atomically,
   and creates a ``.bak``.

### Deterministic downstream indicators (opt-in, issue #474)

**score_placement(pcb_path, include_indicators=True)** adds an
``indicators`` block to the same payload: DRC counts (excluded separated
from live errors/warnings, read-only), routing completion, copper quantity
and differential-pair skew/uncoupling, each with ``applicability`` where a
value can be ``null`` (no detected pairs gives ``"no_pairs"`` + ``null``;
detected but unrouted pairs give ``"unrouted"`` + ``null``, never 0).
It reuses the existing DRC/ratsnest/length tools, applies **no threshold**
and leaves ``J`` unchanged; the default ``False`` keeps the report
unchanged (plan §3.3 metric set, §2.5 instrumentation boundary).

### Invariants

- The baseline must be captured **before** optimization.  Without one,
  ``score_placement`` returns ``objective: None``; a baseline derived from
  the current board would make J a constant equal to the weight sum.
- **J is a relative compass, not an absolute pass criterion.**  There is no
  universal "good" J value; the job does not refuse a result that does not
  improve; J is only compared before/after against the same baseline.
- ``J = w_hpwl * HPWL_weighted / HPWL_0 + w_density * peak_density / peak_0 +
  w_decap * decap_proximity / decap_0``.  ``HPWL_weighted`` is
  ``Σ w(netclass) * hpwl(net)``; the default weights are power/ground 2.0,
  high-speed 3.0, differential 2.0, default 1.0, and ``HPWL_0`` must be the
  weighted baseline (``hpwl_weighted_mm``; equal to ``hpwl_mm`` on an
  all-Default board).  ``netclass_hpwl`` in the report explains every weight
  and its source.  A term whose metric or baseline is
  unavailable is omitted and reported as ``null``, never as ``0.0``;
  ``effective_weight_sum`` names the sum of the weights that actually
  contributed.  When no term contributes, ``objective`` is ``None`` and
  ``improved`` is false.
- Locked parts stay put: the KiCad ``locked`` flag plus the ``locked_refs``
  argument; tier 1/2 anchors are fixed; footprints without courtyard
  geometry are fixed.  Parts pinned by ``locked_refs`` still contribute to
  the metrics — only their coordinates are not variables.
- **Writing is atomic and reversible** — the hard legality gate runs
  before the write: a blocking ``violations`` finding refuses the write
  and nothing is written; otherwise the job then writes once, atomically,
  and creates a   ``.bak`` next to the board.  ``dry_run`` defaults to ``True`` and never
  writes (content and mtime unchanged); ``dry_run=False`` is the explicit
  legacy write opt-in.  Cancellation before the write leaves the bytes
  unchanged and
  creates no backup.  The job fingerprints the board when it reads it and
  re-checks the fingerprint before writing: an external change in between
  ends the job in ``conflict`` — nothing written, no backup — and the job
  must be re-dispatched against the current board.

## Finding a free area for one footprint

**find_free_pcb_area(pcb_path, footprint_ref?)** scans the board on a
1.27 mm (50 mil) grid and returns non-overlapping candidate anchor
positions for one footprint (``candidates`` with ``x``/``y``/``rank`` (and
``distance_mm`` when ``prefer_near_ref`` is set), plus ``board_bounds``,
``footprint_size`` and ``search_grid_mm``).  Only
footprints on the same side block candidates (an F.Cu footprint may sit
directly over a B.Cu one); without ``footprint_ref`` there is no side to
compare, so parts on both sides block.

- Give ``footprint_ref`` to take the size from that footprint's courtyard,
  or explicit ``width``/``height``; one of the two is required.
- The Edge.Cuts outline is the candidate search area: a rectangular board
  is confined to its AABB, while a non-rectangular outline or a panel is
  enforced as a real polygon; candidates intruding into a blocking keepout
  are excluded (``footprints allowed`` keepouts still permit them).  This
  is a query — it does not forbid placing outside the area deliberately
  via ``set_footprint_position``.
- ``margin`` (default 0.5 mm) inflates each blocking courtyard;
  ``prefer_near_ref`` sorts candidates by distance to that footprint's
  courtyard centre; ``max_candidates`` caps the list (default 5).
- Coordinates are mm, +X right, **+Y down**.

## Agent review gate (`run_placement_gate`)

After placement and routing are complete, the board is not a passing result
until **run_placement_gate** returns ``overall_verdict == "pass"``.  Call it
with the six checklist items after running the deterministic checks and
collecting evidence:

1. Run the deterministic measurements first (`score_placement` with
   `include_indicators=True`, `run_drc_check`, `get_ratsnest`,
   `pcb_get_length_report`, legality via `score_placement`).  Do not re-judge
   legality, DRC, panel metrics, routing completion, copper quantity or
   threshold checks yourself — the gate computes those deterministic
   pre-checks from the board.
2. Build `items` with exactly the six checklist ids in order: `R-ROUTE`
   (routability beyond deterministic checks), `R-ESCAPE` (BGA/connector
   escape space), `R-PDN` (power/return-path plausibility), `R-HS`
   (high-speed/differential compactness and symmetry), `R-THERMAL` (heat
   spread/copper access) and `R-ASSEMBLY` (assembly/rework/test access).
   Each item is `{"id", "verdict", "evidence", "notes"?}` with verdict
   `pass`, `fail`, `insufficient-evidence` or `not-applicable`.
3. Every `pass` or `fail` item must cite at least one `evidence` entry
   `{"tool", "field", "value"}` using a board-query tool allowed for that
   item (for example `score_placement`, `get_ratsnest`,
   `pcb_get_length_report`, `list_tracks`, `list_vias`, `list_zones`,
   `get_board_info` for `R-ROUTE`).  Evidence-free assertions and tools
   outside the item's allow-list are downgraded to `insufficient-evidence`.
   `not-applicable` is only accepted when board facts make the item truly
   inapplicable (for example `R-HS` with no differential pairs); otherwise it
   is downgraded to `insufficient-evidence` and never removes the item from
   the aggregate verdict.  Missing items count as
   `insufficient-evidence`.
4. Call `run_placement_gate(pcb_path, items, project_file?, corpus_class?,
   threshold_set_file?, corpus_identity?, persist=True)`.  Pass the B2
   threshold record path as `threshold_set_file`.  The gate persists
   `placement-gate-verdict.json` through the existing project-version
   mechanism (`list_project_versions` / `restore_project_version`) and never
   modifies the input board.
5. Only `overall_verdict == "pass"` is a passing result.  `fail` and
   `insufficient-evidence` are not passes; there is no human review, manual
   exemption or escalation channel — fix the board or supply missing board
   evidence and re-run the gate.

# PCB group operations
- **align_footprints(pcb_path, references, axis, coordinate)** — align all
  listed footprints to the same X or Y.  ``coordinate=null`` uses the mean.
- **distribute_footprints(pcb_path, references, axis)** — evenly space ≥3
  footprints along X or Y; outermost positions are fixed.  A proposed layout
  that fails the hard legality gate (courtyard overlap, true-outline
  containment, keepout or opening intrusion) is refused with structured
  ``violations`` and nothing is written.
- **move_footprints_by_delta(pcb_path, references, dx, dy)** — shift a group
  by the same offset without changing their relative positions.
- **move_footprint_group(pcb_path, group_name, anchor_x, anchor_y)** — move
  a named placement group as one rigid body (the delta is applied to every
  member, relative layout unchanged), placing the group's anchor at
  `(anchor_x, anchor_y)`.
  - Precondition: the group must already have members — create or update
    it first with **assign_footprints_to_group(pcb_path, references,
    group_name)** (membership is stored as each footprint's
    `placement_group` property, persisted in the `.kicad_pcb`).  Inspect
    members, `anchor_ref` and bbox with **get_footprint_group(pcb_path,
    group_name)** / **list_footprint_groups(pcb_path)**.  An empty group
    returns an error telling you to assign footprints first — do not retry
    the move until you have.
  - Inter-group collisions are checked **before** any write.  On collision
    the tool returns `{error, inter_group_collisions, group_name}`, does
    **not** move the group, writes no backup and does **not** write the
    file — choose a different `(anchor_x, anchor_y)` and call again, and do
    not assume anything was written.  Only when the collision check passes
    is the `.kicad_pcb.bak` backup created and the file written; success
    returns `{group_name, anchor_ref, anchor_position, moved_count,
    backup_path, pcb_path}` (no `inter_group_collisions` key).
  - After the move, re-check overlaps with **get_footprint_bbox** /
    **get_footprint_group** and re-run **score_placement** to compare the
    placement score.

# Adding / removing footprints
- **add_footprints_to_pcb(pcb_path, footprints)** — place several footprints
  in one call.  Each ``footprints`` entry is ``{"footprint", "reference",
  "x", "y", "nets", "rotation"?: 0}`` where ``footprint`` is
  ``"Library:Name"`` or a bare ``"Name"`` searched across fp-lib-table
  libraries, and ``nets`` maps EVERY pad number (``"1"``, ``"2"``, ...) to
  that pad's net name (``""`` = net 0 / unconnected).  A pad missing from
  ``nets`` is a hard error for that item — a partial nets dict can never
  silently land an uncovered pad on net 0 and short the part.  A net name
  not in the board's net list is auto-added; unknown nets are never
  created silently.  Unresolvable footprint, duplicate reference, missing
  x/y, or unsafe names fail that item only; successful items are written
  one at a time (atomic save + .bak).  Returns ``{success, results[],
  placed_count, failed_count, failed[]}``.
- **remove_footprints_from_pcb(pcb_path, references)** — remove footprints
  by reference designator, all in one call.  Board loaded once; each
  reference removed once in order; a repeated reference counts as not
  found.  One atomic save + .bak only when at least one footprint was
  removed; an all-not-found batch leaves the file untouched (``backup_path:
  None``).  Dangling net definitions are left in place (KiCad tolerates
  them; rewriting the net table risks breaking surviving footprints).
  Returns ``{success, results[], removed_count, not_found_count,
  not_found[], backup_path, pcb_path}``.
