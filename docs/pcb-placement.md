# PCB Placement Objective and Analytic Placer

The placement pipeline has one shared objective, one analytic solver and one
legalizer:

| Stage | Module | Role |
| --- | --- | --- |
| Objective | `kcaa/placement/objective.py` | the single implementation of HPWL, peak density, decap proximity and the scalar `J` |
| Global solve | `kcaa/placement/analytic.py` | continuous ePlace-family placement (smooth surrogate) |
| Legalization | `kcaa/placement/legalizer.py` | 1.27 mm lattice (edge clamps may be off-grid), courtyard non-overlap, outline containment |
| Hard gate | `kcaa/placement/legality.py` | the shared legality rules and structured violation metrics (true outline, keepouts, openings, edge clearance) |
| Orchestration | `kcaa/placement/planner.py` | solve + legalize in one call |

`score_placement` reports the metrics and `J` from the objective module; the
placement job started by `start_placement_job` reports the same `J` before and
after.
Neither path has a private copy of a metric.

## The objective

```text
J = w_hpwl    * HPWL      / HPWL_0
  + w_density * peak      / peak_0
  + w_decap   * decap     / decap_0
```

All three metrics are lower-is-better and are measured on the unrounded
values:

* **HPWL** — sum over nets of the pad bounding-box half-perimeter
  (`kcaa.tools.pcb_placement_helpers._compute_hpwl`).
* **peak** — the largest courtyard **area fraction** in one 5 mm cell
  (`DENSITY_GRID_MM`): `Σ(courtyard area ∩ cell) / cell area`, dimensionless
  (above 1 only where courtyards overlap), with the hotspot reported in board
  coordinates.  `score_placement` also reports the diagnostic `mean_density`
  (mean fraction over all grid cells) and `peak_component_count` (the legacy
  courtyard-centre count); neither enters `J`.
* **decap** — mean distance from each decoupling capacitor's supply pad to the
  nearest same-net IC power pad.  ICs are `U`/`IC` footprints or footprints
  with more than eight pads; decaps are `C` footprints with at most two pads.
  Ground-return nets are excluded when choosing the decap's supply pad.

`HPWL_0`, `peak_0` and `decap_0` are references captured **before**
optimization (`ObjectiveBaseline.from_board`).  Default weights are
`hpwl = 1.0`, `density = 0.3`, `decap = 0.2`.

Normalization rules:

* A term is **omitted**, not zeroed, when its metric or its baseline is
  `None` or non-positive.  Dividing by a zero baseline is undefined, and a
  `None` decap metric means the board has no decaps or no IC power pads.
* `effective_weight_sum` is the sum of the weights that actually contributed,
  so `J` can be reproduced from the report.
* Without a baseline, `score_placement` returns `objective = None` and all
  three `objective_terms` as `None`; inventing a baseline from the current
  board would make `J` a constant equal to the weight sum.
* If **no term contributes** — every metric/baseline unavailable or zero — the
  objective is undefined: `ObjectiveResult.j` is `None`, `score_placement`
  returns `objective: None`, and the placement job reports
  `objective_before`/`objective_after` as `null` with `improved = false`.
  `0.0` would read as a perfect placement, so it is never reported for an
  unavailable objective; `effective_weight_sum == 0.0` identifies this case.
* `J` and the normalized terms are computed unrounded; reports round to six
  decimals (metrics to two or three).

## Smoothing scheme

HPWL contains `min`/`max` and is not differentiable, so the solver minimizes a
smooth surrogate:

```text
F(x) = WL_lse(x) / WL_lse(x0) + w_density * U(x) / U(x0) + w_decap * D(x) / D(x0)
```

`w_hpwl` does not appear in `F`: the wirelength term is normalized by its own
initial value with unit coefficient.  Only `density` and `decap` shape the
surrogate; the `hpwl` weight still weights the exact `J` that is reported and
compared.

* **Wirelength** — log-sum-exp in each axis with `gamma = 0.5 mm`
  (`LSE_GAMMA_MM`).  The gradient is the softmax difference between the
  `+x`/`-x` (and `+y`/`-y`) terms; fixed footprints still appear in the sums
  but receive no gradient.
* **Density** — footprint courtyards deposit unit **areal** mass over their
  box, so the occupancy accumulates covered courtyard area and the 2 mm bin
  field (`DENSITY_BIN_MM`) is the same dimensionless area fraction the scored
  peak uses, at finer resolution (both go through the single
  `objective.accumulate_courtyard_area` kernel).  The excess over the uniform
  target is treated as charge, and the potential is solved with a DCT (FFT)
  Poisson solve on the Neumann grid.  The gradient is the electric field
  integrated over each courtyard box, so crowded parts are pushed toward low
  potential.
* **Decap** — a spring toward the paired IC power pad, using the same
  `decap_pairs` pad identification as the scored metric.  The IC pad is
  fixed, so the gradient is the unit vector from the capacitor pad to it.
* **Solver** — Nesterov-accelerated projected gradient with Armijo
  backtracking, `MAX_STEP_MM = 2.0` per iteration.  The projection keeps every
  movable courtyard inside the Edge.Cuts bounding box.  The loop is
  deterministic (no RNG) and calls the cooperative cancellation checkpoint at
  every iteration boundary.

### What the surrogate does NOT guarantee

The optimizer minimizes `F`, **not** `J`.  The exact `J` is never used as a
gradient target:

* the density potential is a smooth 2 mm bin field, while `J` uses the peak
  courtyard area fraction on the fixed 5 mm reporting grid;
* wirelength is smoothed, so the reported HPWL can rise while `J` falls
  (density/decap gains can outweigh a small wirelength loss);
* legalization then moves footprints onto the target-anchored lattice, which can change all
  three metrics again.

The accepted, reported and compared objective is always the exact shared
`PlacementObjective.evaluate` on the resulting board.  The benchmark and
regression tests demonstrate that `J` decreases; the solver does not claim to
minimize it exactly.  There is no detailed-improvement stage (single-component
relocation, pairwise swap, 90-degree rotation accepted only on exact `J`);
that is a known gap in the issue's design section.

## Legalization model

After the continuous solve, the legalizer (`legalize_placement`) produces a
placement with these guarantees:

1. **No same-side courtyard overlap among the footprints it places.**  Every
   placed (movable) courtyard is checked against every fixed courtyard and
   against the other placed courtyards; pre-existing fixed-fixed overlaps
   remain the designer's input and are not "fixed" by moving anchors.
   Courtyards are the AABB of the courtyard-layer graphics
   (`get_fp_courtyard_bbox`), falling back to all footprint graphics for
   footprints without courtyard layers.  Overlap uses `_bboxes_overlap`,
   where touching edges are **legal** (zero overlap area).  Footprints on
   opposite sides (`F.Cu` vs `B.Cu`) may share XY area; an unknown side
   conservatively collides with both.  The **authoritative** verdict for the
   completed placement is `kcaa.tools.pcb_placement_helpers.find_collisions`:
   `legalize_placement` passes every placed footprint through it and raises
   `PlacementLegalizationError` if it reports any conflict.
2. **Containment of every placed footprint.**  On a non-rectangular single
   Edge.Cuts outline and on a panel the courtyard must lie inside the **true
   polygon**; for a panel that is the max-area face the router fences copper
   to (`world_model._board_outline`).  On a rectangular or open outline the
   historical Edge.Cuts bounding box is used (see the mode table below).
   Fixed footprints are constraints:
   they keep their exact position, and any that already overhangs the outline
   are reported in `outside_fixed` instead of being moved.  (Real edge
   connectors commonly overhang; the guarantee is "no footprint the legalizer
   moves leaves the outline".)

   `outside_fixed` covers overhang of the **outer** outline only; a fixed
   courtyard sitting over an internal opening is surfaced as
   `opening_violation` in the legality diagnostics, not via `outside_fixed`.
3. **No keepout or opening intrusion among the footprints it places.**  A
   courtyard may not intrude into a blocking keepout zone or into an internal
   Edge.Cuts opening, on non-rectangular outlines and on rectangular boards
   with cutouts.  Keepout polygons come from the router's parser; see the
   rule table below.
4. **Fixed and locked footprints do not move.**  Locked footprints, tier-1/2
   anchors and geometry-less footprints keep their exact position and
   rotation.  A target for a fixed reference is rejected rather than ignored.

Placement order is deterministic: larger courtyards first, then by current
anchor position, then by reference.  Each footprint takes the free lattice
position nearest its analytic target: a 1.27 mm lattice anchored at the
footprint's snapped target.  A position clamped into the board edge can be off
the global 1.27 mm grid, because the clamp bounds are derived from the outline
and the courtyard offsets.  If no legal position exists,
`PlacementLegalizationError` is raised instead of writing an illegal board;
the exception carries the structured `violations` that explain the refusal.
The completed placement is re-measured with the same rules and raises with
`legalized placement fails the hard legality gate` if a movable footprint
still violates one.

On a rectangular board with no keepouts every added check is a no-op, so
candidate order, positions and the serialized bytes are unchanged from
`origin/develop@50ae5d1` (pinned by the golden files in
`tests/unit/placement/fixtures/golden/`).

### What is shared and what is re-implemented

`find_collisions` is the single authoritative collision rule.  The candidate
search does **not** call it per candidate because that function re-derives
every static courtyard box on every call.  Measured on the 112-footprint
benchmark: one `find_collisions` call costs about 4.8 ms, and the scan
evaluates 396 candidates, so a per-candidate reuse would cost about 1.9 s
against about 0.14 s for the scan alone (about 0.17 s including the one-time
verification, which costs about 27 ms).

The scan therefore uses a private `_is_clear` filter composed from the same
two primitives as `find_collisions` — `_bboxes_overlap` and
`_sides_can_collide` — with the side read from the same
`_get_footprint_sides` map, plus the shared
`kcaa.placement.legality.placement_clear` predicate for outline, keepout and
opening containment.  There is **one** implementation of each rule:
`measure_violations` reports exactly what the scan enforces.
`tests/unit/placement/test_legalizer_differential.py`
pins case-matrix agreement with `find_collisions` on the benchmark and on
constructed opposite-side and unknown-side cases, and a monkeypatch test pins
that the authoritative check is wired in.

The free-position search is likewise private (`_nearest_free`) and differs
from `kcaa.tools.pcb_placement_helpers.find_nearest_free_position` in three
deliberate ways:

* it is board-bounded — candidates must keep the courtyard inside the board
  outline (AABB or true polygon), while `find_nearest_free_position` knows no
  outline and can return an out-of-board anchor (pinned by
  `test_legalizer_containment_is_stricter_than_nearest_free_helper`);
* it excludes every not-yet-placed movable footprint, whereas the helper
  excludes only the footprint being moved (the legalizer has a mutable placed
  set, not a single static tree);
* it has no search-radius cap (the helper defaults to 20 mm and returns
  `None` beyond it), scanning the whole board lattice nearest-first.  One
  helper call at a 20 mm radius costs about 6.7 ms on the benchmark; the
  legalizer's whole board-bounded scan for 61 footprints costs about 0.14 s.

`find_nearest_free_position` remains the collision guard for direct placement
(`set_footprint_position`), where a 20 mm local search is the intended
behaviour.

Limits: courtyard geometry without usable line/rect/arc/circle items cannot be
bounded and stays fixed; the model does not enforce copper clearance or the
rest of DRC (only courtyard/keepout/outline geometry).  The
detailed-improvement stage (single-component relocation, pairwise swap and
90-degree rotation accepted only when the exact `J` improves) is **not
implemented**.

## Hard legality gate

`kcaa/placement/legality.py` is the single authority for the hard-gate rules
and for the structured metrics reported by `score_placement` and the
placement job.  Each finding is

```python
{"reference": str, "rule": str, "value": float,
 "limit": float, "location": {"x": float, "y": float}, **extra}
```

`value`/`limit` and the location coordinates are rounded to six decimals only
at this report boundary; all internal geometry is unrounded.

| rule | value | limit | location | blocking? |
| --- | --- | --- | --- | --- |
| `courtyard_overlap` | same-side intersection area (mm²) | 0 | intersection centroid; `extra.other_reference` | yes |
| `outline_violation` | area outside the outline (mm²) | 0 | centroid of the outside region; `extra.max_distance_mm` is the largest courtyard-corner distance to the outline | yes |
| `keepout_violation` | intrusion area (mm²) | 0 | intersection centroid; `extra.keepout_layer` | yes |
| `opening_violation` | intrusion area (mm²) | 0 | intersection centroid | yes |
| `edge_clearance` | courtyard-to-edge distance (mm) | configured threshold | nearest point on the board edge; `extra.classification = "tier1_anchor"` | **diagnostic only** |

`BLOCKING_RULES` is the four-rule set above; `hard_gate(violations,
movable_refs)` keeps blocking findings attributed to a movable reference.
For a movable/fixed overlap pair the finding is reported under the movable
reference (so the gate sees it); for two footprints of the same kind it is
reported under the later reference in sort order.

### Boundary conventions

* touching courtyards and other zero-area contact are legal;
* an overlap/outline/keepout/opening area of at most `1e-9` mm² is legal
  (`AREA_EPS_MM2`);
* an edge distance exactly equal to the threshold is legal.

### Outline modes and arc discretisation

| outline | mode | containment | openings |
| --- | --- | --- | --- |
| single closed rectangular face | `bounding_box` | Edge.Cuts AABB | not enforced |
| rectangular face with internal cutout | `bounding_box` | Edge.Cuts AABB | enforced |
| single closed non-rectangular face | `true_outline` | real polygon | enforced |
| panel (several disjoint faces) | `true_outline` | max-area face polygon (router parity) | enforced on that face |
| open or absent outline | `bounding_box` | Edge.Cuts AABB (footprint fallback) | not enforced |

The outline, its openings and keepout polygons are parsed by
`kcaa.router.world_model` — the same code the router uses.  An arc becomes 16
chords between its start/mid/end points, with the sampled endpoints pinned to
the exact input points; the sagitta error per segment is bounded by
`r * (1 - cos(theta / 32))` for an arc of radius `r` and sweep `theta`; for a
quarter arc of `r = 10 mm` that is `0.012045 mm`.  The chord lies inside the
true arc, so the direction of the error depends on which boundary it belongs
to: on the **outer** edge the sampled board polygon is smaller than the real
board, so containment over-reports (conservative); on an **internal opening**
the sampled hole is smaller than the real hole, so opening intrusion is
under-reported by the same sagitta.  `gr_circle`/`fp_circle` outlines are
sampled into 32 chords instead of 16; their error is bounded by
`r * (1 - cos(pi / 32))` (about `0.048 mm` at `r = 10 mm`).

The outline rule uses the exterior ring only; internal cutouts are the
`opening_violation` rule's business, so one physical intrusion is reported
once (they are disjoint).

### Keepouts

A zone with a `(keepout ...)` child becomes an obstacle exactly as in the
router (`world_model._keepout_obstacle`): its layers from either a single
`(layer ...)` or a multi-layer `(layers ...)` node, and its first
`(polygon ...)`.  Placement-specific flag handling:

* `(footprints allowed)` permits placement inside the zone;
* `(footprints not_allowed)` **or a missing flag** blocks placement
  (conservative — a track-only keepout still stops footprints);
* `F.Cu` matches F-side footprints and `B.Cu` matches B-side footprints; an
  inner-copper keepout does not block surface placement;
* an unknown footprint side conservatively matches both `F.Cu` and `B.Cu`;
* openings match every copper layer.

A regular copper-pour zone (no `keepout` child) is never an obstacle, exactly
as in the router.

### Edge clearance threshold

The `edge_clearance` limit is resolved in this order:

1. the explicit `edge_clearance_mm` argument of `score_placement` /
   `start_placement_job` (must be a finite, non-negative real number; `bool`
   is rejected);
2. `design_rules["copper_edge_clearance"]` from the board's project file
   (`get_effective_design_rules_from_file`, KiCad key
   `min_copper_edge_clearance`);
3. `0.5 mm`, KiCad's default `min_copper_edge_clearance`.

`edge_clearance` is deliberately diagnostic: tier-1 anchors (connectors,
mounting holes, test points, single-pad parts) are held fixed by design and
the placer does not move them; absolute qualification belongs to Phase B.  It
therefore never refuses a placement.

### Known limitations

* Multi-layer `(layers "F.Cu" "B.Cu")` keepouts are parsed by the shared
  router/placement parser (`world_model._keepout_obstacle`) and enforced on
  both sides: placement blocks a footprint on any matching copper layer, and
  routing treats the zone as an obstacle on every listed layer.  A
  keepout restricted to inner copper (`(layers "In1.Cu" "In2.Cu")`) is still
  parsed as a routing obstacle but does not block surface placement.
* Panel files achieve router parity: placement confines containment to the
  same usable outline as the router, the max-area face returned by
  `world_model._board_outline`.  A part in the gap between panel boards is
  outside that face, so `score_placement` reports `outline_violation` and the
  hard gate refuses it — the same positions where the router refuses copper.
  A part on a smaller, non-selected face is refused too, because the router
  would refuse copper there.  Open and absent outlines still fall back to the
  AABB (follow-up).
* Internal cutouts on a rectangular board are enforced as openings in
  `bounding_box` mode (issue #443): `score_placement` reports
  `opening_violation` and the legalizer rejects candidates inside the cutout.
  The outer containment stays the historical AABB, so a rectangular board
  without cutouts is byte-identical to the prior behaviour.  Enforcing
  open-outline geometry beyond the AABB remains a follow-up behaviour change.
* Manual positioning (`set_footprint_position`, and the
  `find_nearest_free_position` helper it uses) is explicit user intent and is
  not subject to the hard gate; `distribute_footprints` is gated, while `align`,
  `move_footprints_by_delta` and `flip` retain their collision guard.

### Failure semantics

When the hard gate refuses a placement:

* `legalize_placement` raises `PlacementLegalizationError` with `violations`;
* the placement job ends `failed` with a structured `violations` list **before**
  `apply_positions`, so the board tree is untouched, nothing is written and no
  `.bak` is created (the same holds for `dry_run`);
* `distribute_footprints` returns
  `{"error": "Hard legality gate failed: ...", "violations": [...]}` without
  writing;
* there is no force flag and no silent relaxation.

### Diagnostics in `score_placement`

`score_placement(..., edge_clearance_mm=None)` adds a `legality` key:

```python
{"gate_passed": bool, "violations": [...], "violation_count": int,
 "edge_clearance_mm": float, "outline_mode": "bounding_box" | "true_outline"}
```

It measures every footprint at its current position (fixed footprints
included).  `violation_count` counts every finding, diagnostics included;
`gate_passed` is true only when no blocking rule fires for any reference.

The placement job computes the same object on the planned positions and
stores it under `result["legality"]` on a done job (its `gate_passed` reflects
the job's movable-only gate).  This is what makes the job's
`edge_clearance_mm` argument observable: raising the limit adds
`edge_clearance` findings to the diagnostic list without blocking.  This key, and the findings inside it, are **diagnostic only and
never part of `J`**, `objective`, `objective_terms` or `objective_basis`; the
existing report is unchanged.

## Lock semantics

* **KiCad `locked` flag** (`(locked yes)`): the footprint is never moved; the
  flag is read by `get_fp_locked`.
* **`locked_refs`** (`start_placement_job` argument): extra references
  pinned for that run, even without the file flag.  They still contribute to
  the objective (their pads and courtyards are counted) but their coordinates
  are not variables; position and rotation are byte-identical afterwards.  An
  unknown reference fails the job, matching the named-reference errors of the
  other placement tools.
* **Tiers** from `_classify_footprint`: tier 1 (connectors, mounting holes,
  test points, single-pad parts) and tier 2 (ICs, transistors, regulators,
  relays, high-pad-count parts) are fixed; tiers 3 and 4 (crystals, large and
  small passives) move.  Relays (`RLY`/`K`) are tier 2 and therefore stay
  pinned.  Footprints without courtyard geometry are fixed.

## Concurrency contract

The placement job and the five synchronous placement mutators
(`set_footprint_position`, `flip_footprint`, `align_footprints`,
`distribute_footprints`, `move_footprints_by_delta`) share one per-board lock
(`kcaa.utils.board_locks.route_lock_for`).  Each mutator holds the lock across
the whole read → modify → write critical section, not just the write, so it
cannot serialise a tree parsed before a concurrent job finished and silently
discard that job's result.

A mutator that finds the board held by a placement job or a routing operation
waits up to `BOARD_LOCK_TIMEOUT_S` (3 seconds) and then returns
`{"error": "Board '<path>' is busy: ..."}`.  The timeout is orders of
magnitude above a normal edit (milliseconds) but below a full job (about
8 seconds on the benchmark in this environment at the default budget): two
quick edits still serialise transparently,
while a manual edit issued during a job is refused with a clear message
instead of hanging the caller or being lost.  The refused call performs no
write and leaves no `.bak`.  If the job finishes within the timeout, the edit
runs after it and survives.

Scope, stated precisely: this contract covers the placement job and the five
placement mutators; the routing tools use the same lock.  Other write sites in
the tool surface — zone, text, edit, library and group tools — do **not** take
this lock in this change and are not serialised by it.  The job still detects
them: it fingerprints the board on read and re-checks the fingerprint before
its single write, so a change by one of those sites ends the job in
``conflict`` instead of being overwritten.

## Background job

`start_placement_job` is a cancellable background job, following the
routing job pattern (`CancelToken`, `check_cancel`, `RouteCancelled`):

* dispatch validates arguments and returns a `job_id` in well under a second;
* poll `get_placement_job_status` for `state`/`phase`/`iteration` and the
  result once done.  A done job normally carries `result`; if building the
  report failed after the board was committed, it carries `report_error`
  instead (no `result`) and is still `done`, never `failed`;
* `cancel_placement_job` sets the token; the solver checks it every iteration;
* the board is written exactly once, atomically, after a final cancellation
  check.  A cancelled job leaves the board file byte-identical and creates no
  backup;
* the job fingerprints the board (size + SHA-256, the routing job's
  `_board_identity`) when it reads it, and re-checks the fingerprint
  immediately before the write.  If any writer changed the file in between,
  the job ends in the distinct `conflict` state with an error naming the file,
  leaves the board byte-identical and creates no backup.  This covers the
  other board-write sites — some already take the same board lock, the rest
  are outside this change; it is a check-then-write rule, not a lock;
* `dry_run=True` never writes, so content and mtime are unchanged.

## Reporting an improvement

The job started by `start_placement_job` captures the baseline from the board
as it is before the job.  `objective_before` is therefore the sum of the contributing
weights (typically `1.5`), and `objective_after` is the exact `J` of the
resulting board against that baseline.  On the real 112-footprint
`google/mozc-dial` benchmark fixture the default run reports
`J = 1.500000 -> 1.343005`, with the three normalized terms in
`terms_after`.  The `tests/unit/placement/test_regression_high_hpwl.py` test
covers the specific case of a collision-free but high-HPWL group that the old
group placer returned unchanged.
