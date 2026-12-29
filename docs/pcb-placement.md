# PCB Placement Objective and Analytic Placer

The placement pipeline has one shared objective, one analytic solver and one
legalizer:

| Stage | Module | Role |
| --- | --- | --- |
| Objective | `kcaa/placement/objective.py` | the single implementation of (netclass-weighted) HPWL, peak density, decap proximity and the scalar `J` |
| Global solve | `kcaa/placement/analytic.py` | continuous ePlace-family placement (smooth surrogate) |
| Legalization | `kcaa/placement/legalizer.py` | 1.27 mm lattice (edge clamps may be off-grid), courtyard non-overlap, outline containment |
| Refinement | `kcaa/placement/refinement.py` | deterministic discrete local search: single-footprint moves, pairwise swaps, 90-degree rotations on exact `J` and the hard gate |
| Hard gate | `kcaa/placement/legality.py` | the shared legality rules and structured violation metrics (true outline, keepouts, openings, edge clearance) |
| Orchestration | `kcaa/placement/planner.py` | solve + legalize + optional refine in one call |

`score_placement` reports the metrics and `J` from the objective module; the
placement job started by `start_placement_job` reports the same `J` before and
after.
Neither path has a private copy of a metric.

## Read-only placement review report (`pcb_review_placement`)

`pcb_review_placement(pcb_path, *, top_n=5, edge_clearance_mm=None, weights=None, baseline=None, include_image=False, output_dir=None, ctx=None)`
is the read-only report an LLM reviews before deciding the next placement
step.  It reuses `score_placement`'s calculation through the shared
`kcaa.tools.pcb_query_tools._build_placement_report` helper, always
including the deterministic indicators block, and adds sorted legality
violations and hotspot summaries.  It never writes the board, never creates
a `.bak`, never acquires the board lock, performs no automatic rework and
never calls `run_placement_gate` — the B3 gate remains an independent tool.

### Parameters and validation

| Parameter | Meaning |
| --- | --- |
| `pcb_path` | Path to the `.kicad_pcb` file.  Missing, unreadable or non-PCB input returns `{"success": False, "error": ...}`.  Pre-KiCad-10 boards are rejected with the structured `unsupported_board_format` error (`board_version`, `format_dialect`). |
| `top_n` | Number of HPWL contributor hotspots to keep, integer `1..20`.  A bool, non-integer or out-of-range value raises `ValueError`. |
| `edge_clearance_mm` | Optional tier-1 anchor edge-clearance diagnostic limit, validated exactly as in `score_placement` (invalid values raise `ValueError`). |
| `weights` / `baseline` | Optional objective weights and baseline, passed unchanged to the shared score calculation; invalid mappings raise `ValueError` as in `score_placement`. |
| `include_image` | When `True`, a successful render returns `(json_text, Image)`; default `False` returns the report dict only. |
| `output_dir` | Only effective with `include_image=True`: write the overlay as `review_placement_<board_stem>.png` and report it in `render.output_path`.  With `include_image=False` no file is created. |
| `ctx` | MCP context (unused). |

### Reused calculations and report fields

* `objective`, `objective_terms`, `objective_basis`, `legality`, and the
  `indicators` block are exactly the values `score_placement(pcb_path,
  baseline=..., weights=..., edge_clearance_mm=...,
  include_indicators=True)` returns for the same inputs.
* `metrics` echoes the score metrics: `hpwl_mm`, `hpwl_weighted_mm`,
  `peak_density`, `mean_density`, `decap_proximity_mm`, `grid_size_mm`,
  `hotspot_x`, `hotspot_y`.
* Top-level `violations` is `legality.violations` sorted by `(reference,
  rule, value)`.  `blocking_violations` keeps the entries whose rule is one
  of the four blocking rules (`courtyard_overlap`, `outline_violation`,
  `keepout_violation`, `opening_violation`) and `diagnostic_violations`
  holds the remaining findings such as `edge_clearance`.  `legality` itself
  is preserved unchanged, including its original `gate_passed` value.
* `hotspots.hpwl_contributors` is `worst_contributors(data, limit=top_n)`
  in the score report's `{reference, avg_displacement_mm}` shape;
  `hotspots.density` echoes the score density hotspot as
  `{peak_density, mean_density, x, y, grid_size_mm}`.
* `clean` is `true` exactly when `legality.violation_count == 0`.  On a
  clean board `violations`, `blocking_violations` and
  `diagnostic_violations` are all `[]` and every key is present.

### Returned schema (success)

| Field | Description |
| --- | --- |
| `success` | `true` on a reported board. |
| `pcb_path` | The requested board path. |
| `clean` | `legality.violation_count == 0`. |
| `objective` | Current `J` (or `null` without a baseline / contributing terms). |
| `objective_terms` | Unrounded normalized `hpwl`, `density`, `decap` terms. |
| `objective_basis` | Baseline, weights, effective weight sum, baseline flag and `netclass_hpwl`. |
| `metrics` | The eight echoing score metrics listed above. |
| `indicators` | Always present `drc`, `routing_completion`, `copper_quantity`, `pairs` block from `score_placement(include_indicators=True)`. |
| `legality` | `gate_passed`, `violations`, `violation_count`, `edge_clearance_mm`, `outline_mode`. |
| `violations` | Sorted legality violation entries. |
| `blocking_violations` | Subset with a blocking rule. |
| `diagnostic_violations` | Non-blocking findings (e.g. `edge_clearance`). |
| `hotspots` | `hpwl_contributors` (truncated to `top_n`) and `density`. |
| `render` | `rendered`, `output_path`, `reason`; with `include_image=False` it is always `{"rendered": False, "output_path": None, "reason": None}`. |

### Optional overlay image

With `include_image=True` the board is rendered using the existing board
renderer (same palette, `render_locked` serialization and read-only board
access) with violation footprint courtyards marked at their `location`
(red = blocking, amber = diagnostic, labeled `ref: rule`, using the
footprint courtyard box when available) and the density hotspot cell boxed
in cyan (dashed).  Success returns `(json.dumps(report), Image)` and sets
`render.rendered=True`; a render failure returns the report dict with
`render.rendered=False`, `render.output_path=None` and `render.reason` set,
keeping every other field intact.  The PNG is written only when
`output_dir` is provided.

## The objective

```text
J = w_hpwl    * HPWL_weighted / HPWL_0
  + w_density * peak          / peak_0
  + w_decap   * decap         / decap_0
```

All three metrics are lower-is-better.  Internally — and therefore everywhere
they feed `J` — they are measured on unrounded values.  `score_placement`
rounds only at the reporting boundary.

* **HPWL_weighted** — `Σ_net w(netclass(net)) * hpwl(net)`, where `hpwl(net)`
  is the pad bounding-box half-perimeter from the single shared kernel
  (`kcaa.tools.pcb_placement_helpers.per_net_hpwl`) and `w` comes from the
  project netclasses (see “Netclass HPWL weights” below).  `score_placement`
  also reports the unweighted `hpwl_mm` as a diagnostic; on a board whose nets
  all weigh 1.0 the two values are identical.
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
optimization (`ObjectiveBaseline.from_board`).  `HPWL_0` must use the same
netclass mapping as the optimized evaluation (`from_board(data, net_weights)`,
or `score_placement`'s `hpwl_weighted_mm` fed back as `baseline.hpwl_mm`);
mixing weighted and unweighted values makes `J` meaningless.  Feeding the
**reported** (2-decimal) `hpwl_weighted_mm` back as `HPWL_0` introduces at most
0.005 mm of rounding: on an unmoved board the HPWL term is about 1.0000002, a
negligible deviation that matches the long-standing `hpwl_mm` convention.
Consumers that need exact per-bit caliber should keep the unrounded value
(`ObjectiveBaseline.from_board` / `hpwl_weighted_mm`) instead of the report.
Default term weights are `hpwl = 1.0`, `density = 0.3`, `decap = 0.2`.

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

## Netclass HPWL weights (issue #434)

The HPWL term is weighted per net::

    HPWL_weighted = Σ_net w(netclass(net)) * hpwl(net)

The reader and classifier are pure functions in
`kcaa.placement.objective`; they reuse the existing project-file resolution
(`find_project_file` → `load_net_settings` → `resolve_net_classes`) and the
existing differential-pair detection (`pair_infos`) — there is no second
netclass reader in the placement code.

### Default weights and rationale

| Category | Default | Why |
| --- | --- | --- |
| `power` | 2.0 | Supply/ground nets should stay short and wide to limit impedance and IR drop, but they are usually plane/star connections with many alternative paths, so they rank below timing-critical nets. |
| `high_speed` | 3.0 | Length directly affects timing, skew and loss; highest priority at the placement stage. |
| `differential` | 2.0 | The two nets must route as one matched pair, so the placement should keep them compact and symmetric; same tier as power. |
| `default` | 1.0 | Preserves the historical unweighted caliber: a board whose nets are all default scores exactly as before. |

These are engineering starting points, not measurements.  Every one can be
overridden through `score_placement`/`start_placement_job`'s `weights`
argument:

```json
{"netclass_power": 5.0, "netclass_high_speed": 4.0,
 "netclass_differential": 2.5, "netclass_default": 1.0}
```

Omitting a key — or passing `null` for a `netclass_*` key — keeps that
category on the convention/explicit path (no override).  `null` for a term
key (`hpwl`/`density`/`decap`) is rejected.

### Classification rules (reproducible, netclass-name only)

The category is derived from the **netclass name**, never from a net-name
guess.  The upper-cased name is tested in this order; the first match wins:

1. **differential** — contains `DIFF` or `PAIR`.
2. **high_speed** — contains one of `HIGH_SPEED`, `HIGHSPEED`, `HIGH-SPEED`,
   `DDR`, `PCIE`, `USB3`, `LVDS`, `SERDES`, `MIPI`, `HDMI`, `CLOCK`; or a
   token (split on non-alphanumerics) equals `HS` or `CLK`.  Token matching
   keeps `HSC` out.
3. **power** — contains one of `POWER`, `PWR`, `GND`, `GROUND`, `SUPPLY`,
   `RAIL`, `VCC`, `VDD`, `VSS`, `VEE`, `VBAT`; or matches a voltage-rail
   name such as `3V3`, `5V`, `12V`, `1V8`, `3.3V` (the boundary groups keep
   `5VIA` out).
4. **default** — everything else, including unassigned nets and an empty
   class name.

**Confirmed differential pairs override the class-name category only when
there is netclass evidence.**  When `pair_infos` reports a non-`null` partner
and its `pair_source` is `"netclass"` or `"name+netclass"` — two
`<base>_P`/`<base>_N` netclasses, one `DIFF`/`PAIR` class holding exactly two
nets, or either of those cross-confirmed by the `_P`/`_N` name convention —
both nets are classified `differential`.

A pair confirmed by the **net-name convention alone** (`pair_source ==
"name"`, no netclass marking) does **not** change the category.  Each net is
classified from its class name, and unassigned nets stay `default`.  This is
what makes "no special netclass" a universal backward-compatibility
guarantee: a board with `_P`/`_N` names but no project/netclass data scores
exactly as it did before, bit for bit.  Such a name-only pair still appears in
the `pairs` report block, but its equalized weight is `1.0`.

### Weight priority and pair equalization

Per net, highest priority first:

1. **override** — the matching `netclass_*` field on `ObjectiveWeights`.
2. **explicit** — an `hpwl_weight` field on the net's netclass entry in
   `.kicad_pro`.  The current KiCad schema does not emit this field; it is
   read for forward compatibility and consumed read-only.  A value that is
   not a finite, non-negative number (`bool` included) is ignored and falls
   back to the convention — a malformed file never fails scoring.
3. **convention** — the default in the table above.

The two nets of **every** confirmed pair are then **equalized**: both receive
the weight resolved for the lexicographically smaller net name.  This is
deterministic and independent of input order, and it keeps a pair matched even
when the two nets sit in different netclasses with different explicit values.
With no netclass data every weight is `1.0`, so equalization is a no-op.

### Backward compatibility and reporting

When there is no readable `.kicad_pro`, no `net_settings`, or every net lands
on `default`, the weighted sum is bit-for-bit identical to the unweighted
`hpwl_mm` (multiplication by `1.0` is exact; the accumulation order is the
shared net-encounter order).  This includes boards whose nets use the
`_P`/`_N` name convention: name-only pairs are not netclass evidence and do
not alter the category or the weight.

A board with no `.kicad_pro` therefore has every net at weight 1.0 and the
netclass weighting is **inert** — classification reads netclass names only and
never guesses from net names (approved design), which is also why the pinned
golden values are unchanged.  Do not expect power/ground nets to be amplified
automatically on such a board.

`score_placement` returns both:

* `hpwl_mm` — unweighted diagnostic (unchanged), rounded to 2 decimals;
* `hpwl_weighted_mm` — weighted value used by `J`, rounded to 2 decimals;
* `netclass_hpwl` — the audit report, also echoed inside `objective_basis`:

```python
{
  "category_weights": {"power": 2.0, "high_speed": 3.0,
                       "differential": 2.0, "default": 1.0},
  "classes": [{"netclass", "category", "weight", "weight_source", "nets"}],
  "unassigned": {"category": "default", "weight", "weight_source", "nets"},
  "pairs": [{"pair", "nets": [a, b], "weight"}],
  "net_weights": {net: weight},
}
```

`classes` is sorted by netclass name and lists only classes that own nets;
`unassigned` appears only when a net has no class; `pairs` appears only for
confirmed differential pairs.  `weight_source` is `override`, `explicit` or
`convention`.  `classes[*].weight` is the class-level **pre-equalization**
resolved weight; `pairs[*].weight` and `net_weights` carry the
**post-equalization** weight actually applied.  `unassigned.weight` is one
representative scalar for the whole unassigned group (the alphabetically first
unassigned net); it cannot express divergent post-equalization weights across
that group — `net_weights` is the authoritative per-net view.  `weight_source`
still names where the representative/pre-equalization weight came from.
`start_placement_job` puts the same report under `result["netclass_hpwl"]`.

## Smoothing scheme

HPWL contains `min`/`max` and is not differentiable, so the solver minimizes a
smooth surrogate:

```text
F(x) = WL_lse(x) / WL_lse(x0) + w_density * U(x) / U(x0) + w_decap * D(x) / D(x0)
```

`w_hpwl` does not appear in `F`: the wirelength term is normalized by its own
initial value with unit coefficient.  The **per-net netclass weights do** enter
`F` (issue #434): each net's log-sum-exp term and gradient are scaled by its
weight, so the surrogate and `J` agree on which nets matter.  The scalar
`hpwl` weight still only weights the exact `J` that is reported and compared.
`density` and `decap` shape the surrogate as before.

* **Wirelength** — weighted log-sum-exp in each axis with `gamma = 0.5 mm`
  (`LSE_GAMMA_MM`).  Each net's term carries its netclass HPWL weight.  The
  gradient is the weighted softmax difference between the `+x`/`-x` (and
  `+y`/`-y`) terms; fixed footprints still appear in the sums but receive no
  gradient.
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
minimize it exactly.  After legalization the optional deterministic discrete
refinement stage (single-footprint moves, pairwise swaps and 90-degree
rotations accepted only on exact `J` plus the hard legality gate) improves the
legalized placement further; see “Discrete refinement” below.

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
rest of DRC (only courtyard/keepout/outline geometry).  The discrete
refinement stage below is a bounded deterministic local search, not a global
optimizer.

## Discrete refinement

After legalization, `kcaa/placement/refinement.py::refine_placement` runs a
fully deterministic discrete local search consuming the same
`PlacementObjective.evaluate` (A1/A2) and the same
`measure_violations`/`hard_gate` legality implementation (A4); it has no
second objective, no second legality rule and no randomness.  The input board
tree is never mutated (the search works on an internal deep copy).

* **Planner default vs MCP job default.** `plan_placement` keeps
  `refine=False` by default so the golden legalized positions/board bytes
  remain pinned; callers opt in with `plan_placement(..., refine=True,
  refinement=RefinementConfig(...), edge_clearance_mm=...)`.  The MCP job
  `start_placement_job` defaults to `refine=True` (pass `refine=False` to
  disable it), so the user-facing job path refines for normal use.
* **Neighborhoods, fixed order per pass.** (1) Single-footprint moves:
  actors in sorted reference order, directions fixed as `(+step, 0)`,
  `(-step, 0)`, `(0, +step)`, `(0, -step)`; first accepted direction per
  footprint wins.  (2) Pairwise swaps: actor pairs in lexicographic
  `i < j` order; an accepted swap is kept immediately for later pairs.  (3)
  90-degree rotations when enabled: actors in sorted order, trying
  `(rotation + 90) % 360` then `(rotation + 270) % 360`; first accepted wins.
  The 90-degree rotation neighborhood applies quarter-turn (90° / 270°)
  increments to the current orientation and normalizes the result to
  `[0, 360)`; it does not force orientations to 0/90/180/270.  Rotation
  deltas propagate to child pad/property/fp_text `(at ...)` angles through
  `set_fp_at`.
* **Acceptance rule.** A candidate is accepted only when the exact shared
  objective improves by at least the positive tolerance, inclusively
  `J_new <= J_old - eps` (default `eps = 1e-9`; `eps <= 0` is rejected by
  `RefinementConfig`), **and** the shared hard legality gate passes for the
  full movable set (`measure_violations(..., movable=set(movable))` followed
  by `hard_gate`).  Passing the full movable set ensures a fixed-footprint
  conflict is reported on the movable side.  Rejected candidates restore the
  footprint subtree snapshot exactly, including child angle nodes.
* **Locks and anchors.** `locked_refs` are validated like the legalizer
  (unknown names raise `ValueError`); KiCad `(locked yes)` footprints are
  added before seeding and keep their board anchor/rotation regardless of
  the caller's `positions` map.  Tier-1 anchors (connectors, mounting holes,
  test points, antennas) are not actors by default; set
  `RefinementConfig(allow_anchor_actions=True)` to permit tier-1 moves.
  Locked footprints never move, even with `allow_anchor_actions=True`.
* **Budgets and defaults.** `move_steps_mm=(2.54, 1.27)` (2x/1x the 1.27 mm
  grid; later passes reuse the last entry), `max_passes=4`,
  `max_actions=120` candidate evaluations (attempts, not accepted actions),
  `time_limit_s=15.0`, `eps=1e-9`.  Before every attempt the search checks
  cancellation, then `max_actions`, then elapsed `clock() > time_limit_s`.
  Stop reasons are `converged` (a complete pass accepted nothing),
  `max_passes`, `max_actions`, and `time_limit`; `passes_completed` counts
  only fully completed passes.
* **Report.** `PlacementPlan.refinement` is a `RefinementResult` (or `None`
  when `refine=False`) containing final `positions` and `rotations` for all
  footprints, `objective_before`/`objective_after`,
  `actions_attempted`/`actions_accepted`/`actions_rejected`,
  `accepted_moves`/`accepted_swaps`/`accepted_rotations`,
  `passes_completed`, `stopped_reason`, `legality_before`/`legality_after`
  and `config`.  The MCP job result exposes the same report (without the
  bulky positions/rotations maps) under `result["placement"]["refinement"]`;
  job status also carries the `refine` flag.  Its before/after `J` and
  legality payloads use the same caliber as `score_placement`.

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

For direct manual batches (`set_footprint_position`), two failure classes
are deliberately distinct: invalid batches (empty/duplicate/malformed items)
and unknown references are validated against the board before any move, so
they reject the whole batch (`success: false`, `applied_count: 0`,
`backup_path: null`) with no file change.  After that pre-check, a
per-footprint placement failure (for example a courtyard collision with no
free spot in the 20 mm search) keeps a per-reference error while the other
items in the batch are still applied and saved.  A write failure leaves the
original board untouched.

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

### Netclass HPWL diagnostics in `score_placement`

`score_placement` reports `hpwl_mm` (unweighted), `hpwl_weighted_mm` (the
value `J` normalizes) and `netclass_hpwl` (the per-class/per-net audit
described above).  `objective_basis.netclass_hpwl` is the same object, so a
caller holding only the basis can still explain every multiplier.  Neither key
is part of the legality diagnostic, and both are always reported, even when
`objective` is `None` for lack of a baseline.  A baseline must carry the
weighted value: feed `hpwl_weighted_mm` back as `baseline.hpwl_mm`; on an
all-default board it equals `hpwl_mm`.

### Deterministic indicator block in `score_placement` (issue #474)

`score_placement(..., include_indicators=True)` adds a top-level `indicators`
key to the same payload.  The default `False` leaves the report keys/values
and the work performed byte-for-byte unchanged; `J`, `objective_terms` and
`objective_basis` are untouched and no new scalar score is introduced.

The block carries deterministic downstream evidence for the plan metric set
(`docs/plans/placement-eval-b2-plan.md` §3.3), reusing the existing in-repo
measurement paths rather than duplicating logic.  **No threshold is applied.**
Values that can be `null` carry an `applicability` record (§2.5/§3.4):

```python
"indicators": {
    "drc": {
        "success": True, "violation_count": 2, "error_count": 1,
        "warning_count": 0, "exclusion_count": 1,
        "kicad_version": "10.0.6",
        "refill_applied": True, "board_written": False,
    },
    "routing_completion": {
        "unconnected_count": 0, "fully_routed": True,
        "connected_count": 12, "applicability": "measured",
    },
    "copper_quantity": {
        "via_count": 4, "length_mm": 123.4, "copper_length_mm": 130.2,
        "track_length_mm": 120.0, "arc_length_mm": 3.0,
        "via_length_mm": 6.4, "delay_ps": 700.0,
        "routed_nets": 8, "unrouted_nets": 0, "applicability": "measured",
    },
    "pairs": {
        "applicability": "measured", "skew_mm": 0.2, "uncoupled_mm": 2.8,
        "coupled_ratio": 0.88, "pair_count": 1,
        "measured_pair_count": 1,
    },
}
```

* `drc` runs `run_drc_check` with the pinned §2.2 stage-4 policy —
  `severity="all"`, `schematic_parity=False`, `all_track_errors=True`,
  `refill_zones=True`, `persist_refill=False`, `project_path=<pcb_path>` — and
  reports counts only (no violations list).  Excluded markers are counted in
  `exclusion_count`, separated from live `error_count`/`warning_count`; the
  call is read-only (`board_written` is false in the normal path).
* `routing_completion` comes from `get_ratsnest` with connected pads;
  `fully_routed` stays binary and the counts are the tool's values (a board
  with no nets reports the zero-count/true values the tool produces).
* `copper_quantity` comes from the board-scope length report with
  `options={"pad_to_pad": True, "per_layer": True}`: totals for measured
  length, copper length, delay, routed/unrouted nets; written track/arc/via
  length and via count are summed from the report's per-net rows (no length
  math is re-implemented).
* `pairs` reuses the pair-scope report over the board's detected pairs (the
  same `pair_infos` detection as `list_nets(pairs=True)`).  Only pair rows
  whose two net lengths were actually measured (both nets routed) are
  aggregated; the block reports the worst measured pair (max `skew_mm`, max
  `uncoupled_mm`, min `coupled_ratio`).  A board with no detected pairs
  reports `applicability="no_pairs"` with `null` metrics, never `0`.  A
  board with detected pairs but none measurable (for example an unrouted
  placement) reports `applicability="unrouted"` with `null` metrics, never
  `0`.  When only some pairs are measured, the measured rows are aggregated
  and `pair_count` (detected pairs) exceeds `measured_pair_count` (measured
  rows); unrouted rows are never mixed in as `0` values.

Per plan §2.5, the block never invents copper-area, SI-beyond-length/skew/
delay/impedance, EMC, IR-drop / loop-inductance, thermal or assembly metrics.
If a sub-measurement fails (for example `kicad-cli` unavailable), it is
recorded honestly (`{"success": false, "error": ...}` or
`applicability: "unavailable"`) and the placement metrics are still returned.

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
7–8 seconds on the benchmark in this environment at the default budget,
measured below): two quick edits still serialise transparently,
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

## Reference schematic-to-PCB placement baseline (issue #499)

The deterministic end-to-end fixture (`tests/integration/test_sch_to_pcb_workflow.py`)
syncs the schematic first, calls `set_board_outline_rect`, places all 14
footprints inside the outline with `set_footprint_position` (especially
tier-1/2 anchors, which the planner keeps fixed), then reviews
`pcb_plan_placement` legality and applies it with
`pcb_apply_placement_plan`.  `pcb_review_placement` must be clean
(`violation_count == 0`, `gate_passed == true`) before routing; the reference
run moves 11 movable footprints with zero violations and then achieves clean
routing review + DRC.  If a later footprint move invalidates copper, use
`pcb_clear_affected_nets(dry_run=True)` to inspect the moved pads' nets,
counts, layer/bounds and connectivity, then explicitly execute
`dry_run=False` only when cleanup is intended and re-place/re-route.  Do not
claim `run_placement_gate` pass without a real fixed threshold record and
complete gate evidence.  Save checkpoints after reviewed rounds and keep
report paths relative; see `docs/pcb-workflow.md` for the complete loop,
negative control and gaps (#508–#509).

## Editable placement proposal (plan → adjust → apply)

The primary LLM-driven workflow is a two-step proposal: compute a read-only
plan, review or edit individual footprints, then apply it in one validated
write.  Both tools reuse the shared planner, objective, legalizer, refinement
and hard legality gate — no private metric or legality rule.

### `pcb_plan_placement`

```python
pcb_plan_placement(
    pcb_path: str,
    weights: dict[str, float | None] | None = None,
    iterations: int = 100,
    locked_refs: list[str] | None = None,
    *,
    refine: bool = True,
    edge_clearance_mm: float | None = None,
) -> dict
```

* **Read-only**: the board is loaded with `load_pcb` only; content, mtime
  and backups are unchanged.  The file fingerprint (`_board_identity`, size
  + SHA-256) is captured before and after the load; a change while reading
  returns `{"error": ..., "reason": "conflict"}` and creates no plan.  The
  read is serialized with the per-board `_board_lock`; a busy board returns
  `{"error": ..., "reason": "board_busy"}` after
  `BOARD_LOCK_TIMEOUT_S`.
* **Shared pipeline**: `plan_placement` with the same `iterations`,
  `weights`, `locked_refs`, `refine` (`RefinementConfig`) and resolved
  `edge_clearance_mm` as the job.  `before = objective.evaluate(data)` uses
  `ObjectiveBaseline.from_board(data, net_weights)`; the in-memory
  `after` is evaluated after `apply_positions(data, plan.positions,
  rotations=refinement.rotations or None)` and nothing is written.
* **Hard gate**: `measure_violations` + `hard_gate` on the planned
  positions with the same movable-set semantics as the job, plus
  `legality_payload(..., edge_clearance_mm=clearance,
  outline_mode=outline_geometry(data).mode)`.  Blocking findings
  (`courtyard_overlap`, `outline_violation`, `keepout_violation`,
  `opening_violation` on a movable footprint) refuse to create a plan and
  return `{"error": "Hard legality gate failed: ...", "reason":
  "legality_failed", "violations": [...], "legality": {...}}`.
  `PlacementLegalizationError` refusals from the shared legalizer also
  return `legality` with the same five keys (`gate_passed: False`, an empty
  `violations` list when the legalizer has no structured finding).
  `edge_clearance` is diagnostic only and never blocks.
* **Result**: `success: True`, `plan_id` (opaque uuid hex bound to the board
  fingerprint and request parameters), canonical `pcb_path`, `created_at`,
  `expires_at` (Unix seconds), `parameters` (`weights`, `iterations`,
  `locked_refs`, `refine`, `edge_clearance_mm`), `moves`,
  `movable_count`, `moved_count`, `max_displacement_mm`,
  `objective_before`/`objective_after` (rounded to 6 decimals or `null`),
  `terms_before`/`terms_after`, `metrics_before`/`metrics_after`,
  `legality` and `refinement` (`None` when `refine=False`).
* **`moves`**: exactly one entry per footprint in the plan's movable set,
  sorted by `reference`:
  `{"reference", "from": {"x_mm", "y_mm", "rotation_deg"}, "to": {...},
  "moved"}` with coordinates rounded to four decimals **for reporting
  only**.  The stored `_PlacementPlan` keeps exact final `positions` and
  `rotations`; four-decimal values are never fed back into apply.  Locked
  footprints (KiCad `locked` flag or `locked_refs`), tier-1/2 anchors and
  footprints without courtyard geometry are **omitted** from `moves` (they
  still contribute to the objective and legality checks).  Unchanged
  movable footprints are listed with `moved: False` (`from == to`).  `from`
  is the current board position; `to` is the final planned position plus
  the refinement rotation (or the current exact rotation when refinement is
  off).  `moved` compares the exact positions/rotations; `moved_count`
  counts entries with `moved: True` (including refinement-only rotations);
  the legalizer's internal `moved` diagnostic counts anchor moves before
  refinement.

### `pcb_apply_placement_plan`

```python
pcb_apply_placement_plan(
    plan_id: str,
    pcb_path: str,
    *,
    refs: list[str] | None = None,
    overrides: list[dict[str, Any]] | None = None,
) -> dict
```

* `pcb_path` is required and must be the canonical `pcb_path` returned by
  `pcb_plan_placement` (pass it straight back).  Both the argument and the
  plan record are normalized with `os.path.realpath(os.path.abspath(...))`
  and compared; an empty/mismatched value returns `invalid_argument`
  without writing.  The argument is also the plugin framework's path source
  for pre-call snapshots and dirty tracking.
* `refs=None` applies every movable footprint in the plan.  A list applies
  only those references; each must belong to the plan's movable set, and
  unknown, non-movable or duplicate entries (as well as an empty list) return
  `invalid_argument` without writing.  A plan with no movable footprints is
  a valid read-only plan (`moves: []`) and returns `invalid_argument` on
  apply because there is nothing to apply.
* `overrides` is `[{"reference", "x_mm"?, "y_mm"?, "rotation_deg"?}, ...]`.
  Every entry needs at least one coordinate/rotation field, its `reference`
  must be among the applied refs, and every value must be a finite real
  number (`bool`, NaN, Inf, oversized ints and strings are rejected).
  Unknown fields and duplicate overrides return `invalid_argument`.
  Omitted fields keep the plan's **exact stored target** (not the
  four-decimal report `to` value or the board's current value).
* Unselected footprints keep their existing position and orientation
  byte-for-byte; locked/fixed footprints never appear in `moves` and cannot
  be applied.
* **Validation order**: look up the plan (exists / not expired / not
  consumed) → verify the canonical `pcb_path` matches the plan →
  take the per-board lock (`_board_lock`) → re-check consumed → compare the
  board fingerprint against the plan (`stale_plan` if different) → load the
  board and re-check the fingerprint (`conflict` if it changed) → validate
  `refs`/`overrides` → build each selected reference's final
  `(x, y, rotation)` from exact plan targets plus overrides → re-run
  `measure_violations` + `hard_gate` on the **final** positions of the
  applied refs, with the plan's clearance and final rotations → on a
  blocking finding return `legality_failed` with `violations` and
  `legality` (board untouched, plan not consumed) → record `before` →
  `apply_positions` → record `after` → re-check the board fingerprint
  immediately before `save_pcb` (`conflict` if it changed) → atomic write
  with `.bak` (`write_failed` on `OSError`, plan not consumed) → mark the
  plan consumed.
* **Success result**: `success: True`, `plan_id`, `pcb_path`, `applied`
  (`[{reference, from, to}]` sorted by reference, reflecting overrides;
  `from`/`to` are four-decimal report approximations of the exact values
  written), `applied_count`, `objective_before`/`objective_after`,
  `terms_before`/`terms_after`, `metrics_before`/`metrics_after`,
  `legality`, `backup_path` (`save_pcb` return value) and `dry_run: False`.

### Plan lifecycle and error reasons

Plans are held in `_PLACEMENT_PLANS` (one per-process dict with its own lock),
bounded by `_PLACEMENT_PLAN_LIMIT = 64` and
`_PLACEMENT_PLAN_TTL_SECONDS = 3600.0`.  Expired entries are pruned by
`created_at`; over the limit, consumed plans are evicted before the oldest,
and plans currently in use by an apply are never evicted.  A successful apply
consumes the plan immediately; a failed apply (validation, gate, stale, busy,
conflict) does not, so a corrected retry is allowed.  A stale plan remains
usable until its TTL expires (or is regenerated).

All apply errors use `{"error": "<message>", "reason": "<code>"}`:

| `reason` | Meaning |
| --- | --- |
| `plan_not_found` | Unknown id, or already pruned/expired out of the table. |
| `plan_expired` | The plan is older than the 1-hour TTL; create a new plan. |
| `plan_consumed` | The plan was already applied successfully. |
| `stale_plan` | The board file fingerprint differs from the plan's record; nothing written. Create a new plan. |
| `invalid_argument` | Bad `pcb_path` (empty or not the plan's canonical board), bad `refs`/`overrides`, or a plan with no movable footprints; nothing written. |
| `legality_failed` | Final positions fail the hard gate; carries `violations` and `legality`; nothing written, plan not consumed. |
| `board_busy` | Another operation holds the board lock (apply and `pcb_plan_placement` returns this when locked); retry later. |
| `conflict` | The board fingerprint changed during the apply after it was loaded; nothing written. |
| `write_failed` | `save_pcb` raised `OSError`; nothing was consumed, no backup was completed. |

Concurrent applies of the same plan are serialized by the board lock; the
second normally observes `plan_consumed` once the first has marked the plan
consumed.  `stale_plan` or `conflict` can only happen when the board file
changes externally during the race.  The plan lock is never held while
waiting for the board lock.

## Background job

`start_placement_job` is the legacy single-call path; for reviewable edits
prefer `pcb_plan_placement` → review/adjust → `pcb_apply_placement_plan`.
It is a cancellable background job, following the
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
* `dry_run` defaults to `True`: an omitted flag only computes and reports, so
  content and mtime are unchanged and no `.bak` is created.  Explicit
  `dry_run=False` opts into the legacy automatic board write.

## Reporting an improvement

The job started by `start_placement_job` captures the baseline from the board
as it is before the job.  `objective_before` is therefore the sum of the contributing
weights (typically `1.5`), and `objective_after` is the exact `J` of the
resulting board against that baseline.  On the real 112-footprint
`google/mozc-dial` benchmark fixture:

* `KICAD_VERSION=10 uv run --offline python -m pytest tests/unit/placement/test_benchmark.py -s --no-cov`
  prints the solve+legalize benchmark, measured as
  `J 1.500000 -> 1.343308` with
  `hpwl 4476.68->4473.59 mm`, `decap 10.442->2.297 mm`.
* The benchmark configuration (`iterations=30`, solve+legalize+refine) was
  measured with:

  ```sh
  KICAD_VERSION=10 uv run --offline python -c "import time; from kcaa.placement.planner import plan_placement; from kcaa.utils.pcb_sexp_utils import load_pcb; d=load_pcb('tests/unit/placement/fixtures/board_mozc_dial.kicad_pcb'); t=time.monotonic(); p0=plan_placement(d,iterations=30); t1=time.monotonic(); p1=plan_placement(d,iterations=30,refine=True); t2=time.monotonic(); r=p1.refinement; print(f'legalize={t1-t:.3f}s legalize+refine={t2-t1:.3f}s J={r.objective_before:.9f}->{r.objective_after:.9f} attempts={r.actions_attempted} accepted={r.actions_accepted} moves={r.accepted_moves} stopped={r.stopped_reason}')"
  ```

  Measured output: `legalize=2.466s legalize+refine=5.805s
  J=1.343307801->1.342933067 attempts=120 accepted=2 moves=2
  stopped=max_actions` (default `RefinementConfig`; the refinement stopped on
  its 120-attempt budget).  The MCP job default is `iterations=100`; a probe
  at `iterations=100` with `refine=True` on the same fixture measured
  `elapsed=7.475s` and the same `J = 1.343307801 -> 1.342933067` (120
  attempts, 2 accepted moves, `stopped=max_actions`), so default-budget
  timing is about 7–8 seconds in this environment.  The job reports
  `J = 1.500000 -> 1.342933`, with the three normalized terms in
  `terms_after`.  The
  `tests/unit/placement/test_regression_high_hpwl.py` test covers the
  specific case of a collision-free but high-HPWL group that the old group
  placer returned unchanged.
