# PCB Placement Objective and Analytic Placer

The placement pipeline has one shared objective, one analytic solver and one
legalizer:

| Stage | Module | Role |
| --- | --- | --- |
| Objective | `kcaa/placement/objective.py` | the single implementation of HPWL, peak density, decap proximity and the scalar `J` |
| Global solve | `kcaa/placement/analytic.py` | continuous ePlace-family placement (smooth surrogate) |
| Legalization | `kcaa/placement/legalizer.py` | 1.27 mm grid, courtyard non-overlap, outline containment |
| Orchestration | `kcaa/placement/planner.py` | solve + legalize in one call |

`score_placement` reports the metrics and `J` from the objective module; the
placer (`place_components_analytic`) reports the same `J` before and after.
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
* **peak** — the largest number of courtyard-box centres in one 5 mm cell
  (`DENSITY_GRID_MM`), with the hotspot reported in board coordinates.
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
* `J` and the normalized terms are computed unrounded; reports round to six
  decimals (metrics to two or three).

## Smoothing scheme

HPWL contains `min`/`max` and is not differentiable, so the solver minimizes a
smooth surrogate:

```text
F(x) = WL_lse(x) / WL_lse(x0) + w_density * U(x) / U(x0) + w_decap * D(x) / D(x0)
```

* **Wirelength** — log-sum-exp in each axis with `gamma = 0.5 mm`
  (`LSE_GAMMA_MM`).  The gradient is the softmax difference between the
  `+x`/`-x` (and `+y`/`-y`) terms; fixed footprints still appear in the sums
  but receive no gradient.
* **Density** — footprint courtyards deposit one "part" of mass each over a
  2 mm bin grid (`DENSITY_BIN_MM`).  The excess over the uniform target is
  treated as charge, and the potential is solved with a DCT (FFT) Poisson
  solve on the Neumann grid.  The gradient is the electric field integrated
  over each courtyard box, so crowded parts are pushed toward low potential.
  The bin field models part *counts*, matching the scored metric's
  centre-count definition more closely than an area model would.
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

* the density potential is a smooth 2 mm bin field, while `J` counts courtyard
  centres per 5 mm cell;
* wirelength is smoothed, so the reported HPWL can rise while `J` falls
  (density/decap gains can outweigh a small wirelength loss);
* legalization then moves footprints to grid positions, which can change all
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

1. **No same-side courtyard overlap.**  Courtyards are the AABB of the
   courtyard-layer graphics (`get_fp_courtyard_bbox`), falling back to all
   footprint graphics for footprints without courtyard layers.  Overlap uses
   `_bboxes_overlap`, where touching edges count as overlap.  Footprints on
   opposite sides (`F.Cu` vs `B.Cu`) may share XY area; an unknown side
   conservatively collides with both.
2. **Containment of every placed footprint.**  The legalizer places movable
   footprints so their courtyard stays inside the Edge.Cuts bounding box.
   Fixed footprints are constraints: they keep their exact position, and any
   that already overhangs the outline are reported in `outside_fixed` instead
   of being moved.  (Real edge connectors commonly overhang; the guarantee is
   "no footprint the legalizer moves leaves the outline".)
3. **Fixed and locked footprints do not move.**  Locked footprints, tier-1/2
   anchors and geometry-less footprints keep their exact position and
   rotation.  A target for a fixed reference is rejected rather than ignored.

Placement order is deterministic: larger courtyards first, then by target
position, then by reference.  Each footprint takes the free grid position
nearest its analytic target (1.27 mm pitch, `_GRID_MM`).  If no legal position
exists, `PlacementLegalizationError` is raised instead of writing an
overlapping board.

Limits: containment is checked against the outline's bounding box, not a
non-rectangular polygon; courtyard geometry without usable line/rect/arc/
circle items cannot be bounded and stays fixed; the model does not enforce
copper clearance, keepouts or DRC rules.

## Lock semantics

* **KiCad `locked` flag** (`(locked yes)`): the footprint is never moved; the
  flag is read by `get_fp_locked`.
* **`locked_refs`** (`place_components_analytic` argument): extra references
  pinned for that run, even without the file flag.  They still contribute to
  the objective (their pads and courtyards are counted) but their coordinates
  are not variables; position and rotation are byte-identical afterwards.  An
  unknown reference fails the job, matching the named-reference errors of the
  other placement tools.
* **Tiers** from `_classify_footprint`: tier 1 (connectors, mounting holes,
  test points, single-pad parts) and tier 2 (ICs, transistors, regulators,
  high-pad-count parts) are fixed; tiers 3 and 4 (crystals, relays, large and
  small passives) move.  Footprints without courtyard geometry are fixed.

## Background job

`place_components_analytic` is a cancellable background job, following the
routing job pattern (`CancelToken`, `check_cancel`, `RouteCancelled`):

* dispatch validates arguments and returns a `job_id` in well under a second;
* poll `get_placement_job_status` for `state`/`phase`/`iteration` and the
  result once done;
* `cancel_placement_job` sets the token; the solver checks it every iteration;
* the board is written exactly once, atomically, after a final cancellation
  check.  A cancelled job leaves the board file byte-identical and creates no
  backup;
* `dry_run=True` never writes, so content and mtime are unchanged.

## Reporting an improvement

`place_components_analytic` captures the baseline from the board as it is
before the job.  `objective_before` is therefore the sum of the contributing
weights (typically `1.5`), and `objective_after` is the exact `J` of the
resulting board against that baseline.  On the real 112-footprint
`google/mozc-dial` benchmark fixture the default run reports
`J = 1.500000 -> 1.343005`, with the three normalized terms in
`terms_after`.  The `tests/unit/placement/test_regression_high_hpwl.py` test
covers the specific case of a collision-free but high-HPWL group that the old
group placer returned unchanged.
