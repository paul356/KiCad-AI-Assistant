# Placement Evaluation B2/B3 Validation Plan

Status: draft for owner confirmation

Refs #420, Refs #436

This document is a plan, not an implementation. **No B1/B2/B3 coding sub-issue will be
split until the owner confirms this document.** It fixes the method and the review
questions for issue #436 Phase B step 2: class labels, the ground-truth acquisition
pipeline, per-class threshold derivation and the B3 agent review gate calibration plan.

No measurements are claimed here. No threshold value in this document is adopted: numeric
thresholds are produced by the derivation run once the owner confirms the method. The
collection script and the actual corpus run belong to the B2 coding sub-issue; this
document fixes the specification they must implement.

Framing that this plan keeps unchanged:

- `J` is the placement optimisation objective, a regression gate and a diagnostic panel
  entry (relative and comparable between states of a board). It is not an absolute
  single-number criterion for "the layout is good".
- "Is the layout good" is decided by the multi-indicator panel plus the hard legality
  gate plus the B3 agent review gate, validated against downstream outcomes.
- There is no single scalar absolute criterion.
- The router is the in-repo `kcaa/router`; FreeRouting is not part of this plan.
  Manufacturing outputs (for example Gerber files) are out of scope.

## 1. Class labels

### 1.1 Taxonomy and counting rules

The taxonomy and counting rules are reused from `docs/placement-eval-corpus.md`; the full
39-board inventory is not duplicated here.

| Class | Domain | Accepted boards | Families |
|---|---|---|---|
| A | MCU / sensor-class small systems | 6 | 6 |
| B | SoC / motherboard-class digital | 9 | 6 |
| C | power / PDN / motor | 8 | 7 |
| D | mixed-signal / precision analog / RF | 7 | 6 |
| E | connector / electromechanical | 7 | 6 |
| qa | QA regression fixtures (excluded from product classes) | 2 | 2 |
| **Total** | A-E product classes (`qa` excluded) | 37 | 31 |

Counting rules applied unchanged:

- One **family** is one independent design. Revisions and variants of one design count
  once toward the class minimum.
- **Every product class must have at least 6 independent designs** (families).
- **QA regression fixtures** (`qa`: `issue21482` and the `pns_regressions` copy of
  `video`) are excluded from all product-class counts and from calibration populations.
- `reform2-keyboard` and `reform2-trackball` are two distinct boards (keyboard PCB and
  trackball PCB) and are two families in the taxonomy.

### 1.2 Current standing from the delivered corpus

Derived from `docs/placement-eval-corpus.md` (snapshot 2026-12-19). Board counts here
count files; families count collapsed independent designs.

| Class | Families | Boards | `routed-reference` boards | `unrouted` boards | Minimum 6 families met? |
|---|---|---|---|---|---|
| A | 6 | 6 | 3 | 3 | yes (6) |
| B | 6 | 9 | 6 | 3 | yes (6) |
| C | 7 | 8 | 5 | 3 | yes (7) |
| D | 6 | 7 | 7 | 0 | yes (6) |
| E | 6 | 7 | 5 | 2 | yes (6) |
| qa | 2 | 2 | 2 | 0 | excluded |
| **Product total** | **31** | **37** | **26** | **11** | **all met** |

Corpus totals including `qa`: 39 boards, 28 `routed-reference` and 11 `unrouted`.

Families per class (names reused verbatim from `docs/placement-eval-corpus.md`):

- **A** (6): `anavi-flex`, `mozc-dial`, `royalblue54l-feather`, `ttc-blinky`,
  `ttc-pi-servo-hat`, `ttc-usb-uart`
- **B** (6): `barebones-motherboard`, `benchy-motherboard`, `c4puter-motherboard`,
  `cm5-minima`, `video`, `vme-wren`
- **C** (7): `barebones-battery`, `lumenpnp-mobo`, `racer`, `ttc-servo-power`,
  `ethersweep`, `nurdspace-pps`, `rp2040-motor-controller`
- **D** (6): `freedsp-addonb`, `freedsp-aurora`, `glasgow`, `4ch-rf-fe`,
  `castor-pollux`, `mwgen-g1`
- **E** (6): `benchy-frontpanel`, `lumenpnp-ftp0402`, `system76-launch`,
  `lumenpnp-feeder-mobo`, `reform2-keyboard`, `reform2-trackball`

Quota compliance and its deviation are already recorded in `docs/placement-eval-corpus.md`
§4 (9 new boards delivered against the approved ~7; C carries one margin board). This
plan does not reopen the collection result.

### 1.3 How a board gets its class label

- The label is assigned at **family/repository level** and recorded in the corpus's
  `class-labels.json` with a rationale per board/family. A board does not get an
  unrecorded ad-hoc label during a run.
- The family label is the default for all board files of that family; an explicit
  exception must carry its own rationale in `class-labels.json`.
- **Pure-RF boards sit in class D** (mixed-signal / precision analog / RF), alongside
  mixed-signal boards. The two pure-RF designs are `4ch-rf-fe` and `mwgen-g1`.
- **Revision/variant collapse** is applied before counting and before any class-level
  derivation: files in the same family count once. The collapsed families recorded in
  the corpus are B `benchy-motherboard` (3 board files), B `c4puter-motherboard` (2),
  C `barebones-battery` (2), D `glasgow` (2) and E `system76-launch` (2).
- `qa` fixtures never enter product-class counts, reference populations or calibration
  populations.

### 1.4 Future additions

- Every future board must be labeled within the A-E taxonomy plus `qa`; new boards join
  an existing family or a new family in an existing class, with the label and rationale
  recorded in `class-labels.json`.
- A **new product class** is a product decision for the owner, not a plan decision. No
  class is invented by a derivation run or by the B2 coding sub-issue.
- Future additions must preserve the minimum of 6 independent designs per class; adding
  files to an existing family does not increase the family count.
- Corpus additions change the pinned corpus version, so they trigger re-derivation and
  re-calibration under section 3.5 rather than silent threshold reuse.

## 2. Ground-truth acquisition pipeline

### 2.1 Scope and input states

The pipeline consumes the corpus `boards-current/` files (35 converted boards according
to `docs/placement-eval-corpus.md` §8). Two of those 35 are `qa` fixtures, so the
**converted product population is 33 boards** — A 3, B 9, C 7, D 7, E 7 — plus 2 `qa`
boards excluded from product evaluation. Four `earthtojake/text-to-cad` boards were not
converted and exist only in the corpus `boards/` directory: 3 class A (`ttc-blinky`,
`ttc-pi-servo-hat`, `ttc-usb-uart`) and 1 class C (`ttc-servo-power`), all `unrouted`.
They remain counted in the class taxonomy but have no `boards-current/` copy, no
auto-placed pipeline record and no post-route calibration record; they are recorded as a
conversion gap in `gaps` rather than silently dropped or replaced. All 26 product
`routed-reference` boards have `boards-current/` copies and are available for
author-layout measurement. Corpus identity is pinned per board by repository commit and
SHA-256 content hash from the corpus manifest/testset files.

The corpus is stored outside the repository; all paths inside this repository are
relative (`docs/...`, `kcaa/...`). The pipeline works on copies and never writes back to
the corpus.

Two board states are recorded separately and never mixed:

- **Author layout** (`routed-reference` boards only): the original author's finished
  layout as-is. This is the expert reference.
- **Auto-placed layout** (the 33 product boards with a `boards-current/` copy: A 3,
  B 9, C 7, D 7, E 7): the board after the in-repo placement pipeline with `refine`
  enabled, then the downstream stages. The 4 conversion-gap boards have no auto-placed
  state; their absence is recorded in `gaps` and they are not counted as auto-placed
  samples.

For the auto-placed state, pre-existing author copper (tracks, vias, zones) must not be
counted as router output or as evidence of auto-placement routability. The B2 coding
sub-issue must fix the deterministic preparation of the working copy before auto
placement/routing (for example, using existing in-repo track/via/zone removal tools on
the working copy) and record that preparation in the record's `gaps` or preparation
metadata; the plan requires that author copper and auto-placed copper measurements are
distinguishable.

The pinned run inputs are:

- repository commit of this project at run time (the plan branch base is `3d9f98c`);
- Python version according to `pyproject.toml` (`requires-python >= 3.10`);
- headless `kicad-cli` **10.0.6** (`pcb upgrade` was used for the corpus format upgrade,
  per `docs/placement-eval-corpus.md` §8);
- corpus version: each board's repository commit + content SHA-256, plus the corpus
  manifest/testset snapshot identifiers.

### 2.2 Stages

For each board the run records the stages below. The callable names are the in-repo
interfaces verified before writing this plan; the B2 coding sub-issue must call these
entry points rather than duplicate their logic.

| Stage | Callable / command | Pinned version / inputs | JSON record produced | Determinism notes |
|---|---|---|---|---|
| 0. Corpus identity and format | `kicad-cli pcb upgrade` (already applied for 35 boards); identity from corpus `manifest.json`, `testset.json`, `class-labels.json` | `kicad-cli` 10.0.6; per-board commit + SHA-256; board file relative to corpus root | Identity block: class, family, tier, repository, commit, licence, SHA-256, conversion status, legacy-zone flag | Content hash identifies the exact input; no board file is rewritten by the pipeline |
| 1. Baseline / auto placement (`refine` on) | `kcaa.placement.planner.plan_placement(data, refine=True, refinement=RefinementConfig(...))`, then `kcaa.placement.analytic.apply_positions(data, plan.positions, rotations=plan.refinement.rotations)`; the MCP job is `start_placement_job` with `refine=True` | Project commit; parsed tree from `kcaa.utils.pcb_sexp_utils.load_pcb`; explicit `refine=True` because `plan_placement` defaults to `refine=False`; `apply_positions` must receive `plan.refinement.rotations` so accepted rotations are not dropped; default refinement config recorded | Placement diagnostics: config, positions hash, rotations hash, `objective_before`/`objective_after`, `actions_attempted`/`accepted`, `stopped_reason`, legality before/after | Analytic solver and legalizer are deterministic. Refinement is deterministic only when its wall-clock budget does not bind: a record with `stopped_reason == "time_limit"` is non-reproducible. Every calibration record must have `stopped_reason` in `{"converged", "max_passes", "max_actions"}`; if `"time_limit"` occurs, record it and re-run with a fixed budget that completes without `"time_limit"` before including the board |
| 2. Hard legality gate | `kcaa.placement.legality.measure_violations(...)` + `kcaa.placement.legality.hard_gate(...)`; reported by `score_placement` under `legality` | Same parsed/placed tree; `edge_clearance_mm` resolved by `resolve_edge_clearance_mm` | `gate_passed`, `violation_count`, `violations[]`, `edge_clearance_mm`, `outline_mode` | Deterministic geometry checks |
| 3. Placement panel | `score_placement(pcb_path=..., baseline=..., weights=...)` (MCP tool backed by `kcaa.placement.objective`) | Baseline captured before optimisation via `ObjectiveBaseline.from_board` or equivalent weighted pre-optimisation metrics; default term weights `w_hpwl=1.0`, `w_density=0.3`, `w_decap=0.2`; default netclass weights 2.0/3.0/2.0/1.0 when netclass data exists | Full panel payload: `hpwl_mm`, `hpwl_weighted_mm`, `netclass_hpwl`, `congestion` (`peak_density`, `mean_density`, `peak_component_count`, hotspot), `decap_proximity_mm`, `worst_contributors`, `objective` (J), `objective_terms`, `objective_basis`, `legality` | Deterministic; values are computed unrounded and rounded at the reporting boundary; a board without a readable `.kicad_pro` has inert netclass weighting at 1.0, which must be recorded, not guessed |
| 4. Pre-route headless DRC | `run_drc_check(project_path=..., severity="all", schematic_parity=False, all_track_errors=True, refill_zones=True, persist_refill=False)` | `kicad-cli` 10.0.6; `project_path` is the board path (the corpus has no `.kicad_pro` requirement; `get_project_files` resolves the `.kicad_pcb` under key `pcb`, and the DRC result reports it as `pcb_file`); read-only: `persist_refill=False` writes no board | `success`, `violation_count`, `error_count`, `warning_count`, `exclusion_count`, `violations[]` with `excluded` flags, `kicad_version`, `board_written`, `refill_applied` | Excluded markers retain their underlying severity but are counted in `exclusion_count` and excluded from live `error_count`/`warning_count`; `all` includes excluded buckets; `refill_zones=True` refills in memory on the working copy; record KiCad version |
| 5. In-repo routing | `pcb_route_plan` then `pcb_route_execute` (Stage A/B plan and Stage C agent-selected execution; the old single-call global route tool is retired) backed by `kcaa/router` (`kcaa.router.global_route.assign_subnets`, `guide_to_waypoints`, `kcaa.router.congestion.build_congestion_map`, `kcaa.router.router.auto_route_pair`, `kcaa.router.route_engine.route_engine`) | Project commit; board working copy; `track_width_mm` and `clearance_mm` required by the global route tool must be resolved from the board's effective design rules and recorded; other options recorded verbatim | Routing record: options, `total_overflow`, `subnets_done`/`subnets_total`, `per_subnet` statuses (`routed`, `pending-refine`, `refined`, `unrouted`, `unrouted-in-guide`, `via-violation`, `route-failure`) | Deterministic given fixed options and board hash; record options and router commit; never use FreeRouting |
| 6. Completion and copper metrics | `get_ratsnest(pcb_path=...)`; `pcb_get_length_report(pcb_path=..., scope="board", names=None, options={"pad_to_pad": True, "per_layer": True})` backed by `kcaa.router.length.measure_board`; post-route `run_drc_check(...)` with the same pinned arguments; `list_zones`; `get_board_info` | Project commit; `kicad-cli` 10.0.6 for post-route DRC | Completion: `unconnected_count`, `fully_routed`; per-net length fields including `unrouted`, `unrouted_reason` (`no_copper`, `incomplete_connection`, `no_pads`), `length_unavailable_reason`, `length_mm`, `copper_length_mm`, `track_length_mm`, `arc_length_mm`, `via_length_mm`, `via_count`, `delay_ps`; totals; zone counts; board info counts | Deterministic geometry measurement over written copper; zone pours join connectivity but contribute no `length_mm`; pour-only nets carry `length_unavailable_reason: "pour_only_connection"`; no copper-area estimator exists in-repo |

Notes on the calls:

- The legality module defines five rules: `courtyard_overlap`, `outline_violation`,
  `keepout_violation`, `opening_violation` and `edge_clearance`. In
  `kcaa/placement/legality.py`, `BLOCKING_RULES` contains the first four; `edge_clearance`
  is explicitly **diagnostic only** (tier-1 anchor edge clearance, never part of
  `hard_gate`). This plan follows the code and records all five findings; the owner is
  asked to confirm this in section 5.
- `run_drc_check` is headless and read-only by default. `persist_refill=True` writes the
  refilled board; the pipeline uses `refill_zones=True` with `persist_refill=False` on a
  working copy so the corpus file is never modified. `board_written` and
  `refill_applied` are recorded in every DRC record.
- `score_placement` returns `congestion.peak_density` as a courtyard area fraction on the
  fixed 5 mm grid (not a component count); `peak_component_count` is retained only as a
  legacy diagnostic. `J` is `None` when no baseline or no term contributes; the pipeline
  records that state rather than inventing a baseline.
- The router length report reports per-net copper length (`length_mm`) plus the
  `unrouted` state and `unrouted_reason`; totals include `length_mm`,
  `copper_length_mm`, `delay_ps`, `routed_nets` and `unrouted_nets`.

### 2.3 Draft per-board ground-truth record schema

This is a draft schema for the B2 coding sub-issue; field names may be tightened there,
but every source group below must be represented.

```json
{
  "schema_version": "b2-ground-truth-draft-v0",
  "corpus_identity": {
    "board_file": "<corpus-relative path>",
    "class": "A|B|C|D|E",
    "family": "<family>",
    "tier": "routed-reference|unrouted",
    "sha256": "<board content sha256>",
    "repository": "<owner/repo>",
    "commit": "<pinned commit>",
    "licence": "<licence>",
    "conversion_status": "upgraded|not_available_in_boards_current",
    "legacy_zone_fill_warning": false
  },
  "run_identity": {
    "kcaa_commit": "<project commit>",
    "python": "<version>",
    "kicad_cli": "10.0.6",
    "pipeline_version": "<version>",
    "board_state": "author|auto-placed"
  },
  "placement": {
    "callable": "plan_placement(refine=True)",
    "config": {},
    "positions_hash": "<hash>",
    "rotations_hash": "<hash>",
    "objective_before": null,
    "objective_after": null,
    "stopped_reason": "<reason>"
  },
  "panel": {
    "score_placement": {}
  },
  "legality": {
    "gate_passed": false,
    "violation_count": 0,
    "violations": [],
    "edge_clearance_mm": null,
    "outline_mode": "<mode>"
  },
  "drc": {
    "pre_route": {
      "success": false,
      "violation_count": 0,
      "error_count": 0,
      "warning_count": 0,
      "exclusion_count": 0,
      "violations": [],
      "refill_applied": false,
      "board_written": false,
      "kicad_version": "10.0.6"
    },
    "post_route": {
      "success": false,
      "violation_count": 0,
      "error_count": 0,
      "warning_count": 0,
      "exclusion_count": 0,
      "violations": [],
      "refill_applied": false,
      "board_written": false,
      "kicad_version": "10.0.6"
    }
  },
  "routing": {
    "options": {},
    "total_overflow": null,
    "subnets_total": null,
    "subnets_done": null,
    "per_subnet": {},
    "ratsnest": {
      "unconnected_count": null,
      "fully_routed": null
    }
  },
  "copper": {
    "totals": {
      "length_mm": null,
      "copper_length_mm": null,
      "delay_ps": null,
      "routed_nets": null,
      "unrouted_nets": null
    },
    "per_net": [],
    "track_length_mm": null,
    "arc_length_mm": null,
    "via_length_mm": null,
    "via_count": null,
    "zones": {
      "count": null,
      "copper_pour_count": null,
      "keepout_count": null,
      "per_zone": []
    },
    "board_info": {
      "segment_count": null,
      "via_count": null
    },
    "copper_area_mm2": null
  },
  "gaps": []
}
```

The `gaps` array records unavailable measurements and board-specific limitations (for
example a missing `.kicad_pro`/netclass table, a missing `boards-current/` copy, or a
legacy-zone-fill re-verification flag). `null` is used for unavailable values; a value is
never fabricated to fill a record field. `copper.zones.per_zone` carries the `list_zones`
zone rows, including each zone's type, net, layer and `fill` state; `drc.*.violations`
carries the flattened DRC violation records with their `excluded` flags.

### 2.4 Determinism and re-run stability

- The analytic solver, legalizer, legality gate, panel metrics and length measurement are
  deterministic given the same board content and project commit.
- Placement refinement has a wall-clock budget (`DEFAULT_TIME_LIMIT_S` in
  `kcaa/placement/refinement.py`) and is deterministic only when that budget does not
  bind. The derivation run must record the refinement config and `stopped_reason`;
  every record used for threshold derivation or calibration must have `stopped_reason`
  in `{"converged", "max_passes", "max_actions"}` (never `"time_limit"`). If a run stops
  with `"time_limit"`, record it as non-reproducible and re-run with a fixed budget that
  completes without `"time_limit"` before including the board. The pipeline must be
  re-run on the same corpus version and the JSON records compared after removing
  timing/path fields. Any non-identical result is recorded as a determinism failure and
  blocks threshold adoption until resolved.
- DRC is pinned to headless `kicad-cli` 10.0.6 and records `kicad_version`; routing is
  pinned to the project commit and fixed option dictionaries.
- Re-run stability is checked on the full corpus (or at minimum a fixed representative
  subset recorded in the derivation report) before the threshold set is proposed.

### 2.5 Downstream truth indicators: what is and is not measurable in-repo

The pipeline is honest about the instrumentation boundary. No tool, numeric threshold or
field-solver result is invented here.

| Indicator | In-repo instrument today | B2 treatment |
|---|---|---|
| Hard placement legality | `kcaa/placement/legality.py`, reported by `score_placement` | Deterministic; blocking gate result plus structured violations |
| Placement panel (HPWL, density, decap, J terms) | `score_placement` / `kcaa.placement.objective` | Deterministic numeric panel; per-class thresholds for selected metrics (section 3) |
| Design rule check | `run_drc_check` over headless `kicad-cli` 10.0.6 | Deterministic counts and violations; pre- and post-route records |
| Routability / completion | `pcb_route_plan` / `pcb_route_execute` (`kcaa/router`), `get_ratsnest`, `pcb_get_length_report` | Deterministic completion/unrouted counts and router status |
| Copper quantity / routing cost | `pcb_get_length_report` / `kcaa.router.length.measure_board` | Deterministic copper length, track/arc/via length, via count, delay approximation, routed/unrouted net counts |
| Zone/copper-pour quantity | `list_zones` (zone count, pour count, per-zone fill state) | Counts and per-zone fill state recorded; filled copper **area** is not measured by an in-repo instrument and is recorded as unavailable in `gaps` (no checklist item or numeric threshold in B2) |
| High-speed length matching / differential pairs | `pcb_get_length_report(scope="pair")` (`skew_mm`, `coupled_mm`, `uncoupled_mm`, `coupled_ratio`, `measured_gap_mm`); transmission-line impedance estimates via `pcb_get_impedance` / `kcaa.router.impedance` | Available as numeric evidence where pairs exist; selected pair metrics receive class thresholds (section 3); placement symmetry/compactness remainder is `R-HS`; it is a closed-form transmission-line approximation, not a field solver |
| SI beyond length/skew/delay/impedance (insertion loss, eye, crosstalk) | No field solver or SI simulation instrument in-repo | Recorded as a gap (no in-repo instrument); out of the bounded B3 checklist scope in B2 and no numeric threshold; adding an item later is a checklist revision |
| PI / IR drop / PDN loop inductance | No power-integrity solver in-repo | No numeric threshold. Qualitative PDN/return-path plausibility is bounded checklist item `R-PDN`; quantitative IR drop and loop inductance are recorded as gaps |
| Thermal hotspots | No thermal simulator in-repo | No numeric threshold; enters only as bounded agent-review checklist item `R-THERMAL` |
| EMC / emissions | No EMC instrument in-repo | Recorded as a gap (no in-repo instrument); out of the bounded B3 checklist scope in B2 and no numeric threshold; adding an item later is a checklist revision |
| Assembly / test accessibility | No dedicated numeric accessibility instrument; board-query geometry is available | No numeric threshold; enters only as bounded agent-review checklist item `R-ASSEMBLY` |

### 2.6 Legacy-zone-fill warning caveat

`docs/placement-eval-corpus.md` §8 records that 8 boards emitted the legacy-zone-fill
warning during the format upgrade: c4puter x2, freeDSP x2, reform x2 (keyboard and
trackball), `4ch-rf-fe` and `anavi-flex`. Placement evaluation reads courtyards and the
outline, which are unaffected, but **copper length or DRC measurements on those 8 boards
must re-verify the fills**. The pipeline therefore records the legacy-zone flag and, for
those boards, records the DRC fill state (`refill_zones=True`, `persist_refill=False`,
`refill_applied`) and treats copper/DRC results as requiring fill re-verification before
they can support calibration.

### 2.7 B2 coding sub-issue boundary

The collection script, the actual corpus run and persistence of the generated records
are the B2 coding sub-issue, not part of this document. This document fixes the
specification: callables, pinned versions, argument policy, record schema, determinism
checks, gaps and the legacy-fill caveat the implementation must preserve.

## 3. Per-class threshold derivation

### 3.1 No single-fixture calibration

**Single-fixture calibration is forbidden.** `board_mozc_dial` (the unit-test fixture at
`tests/unit/placement/fixtures/board_mozc_dial.kicad_pcb`) or any other single board must
never be the calibration basis for a threshold. A single fixture may be used only as a
smoke test of the implementation. Every threshold is derived **per class** from the
class's independent-design population, with the class minimum of 6 independent designs
applied as the product-class requirement.

### 3.2 Reference population

- The "must pass" reference population for a class is the class's **`routed-reference`
  tier author layouts** — the original author's finished layout, which is the expert
  truth already in the corpus. No new human annotation is added.
- Revision/variant collapse applies to family counts: a family counts once as an
  independent design, even when several reference board files exist.
- The class's full independent-design population is the set counted in section 1
  (minimum 6 families). The routed-reference subset is the subset with expert truth.
- The derivation run must report the actual reference sample size per class. The current
  corpus yields the following counts; where the routed-reference subset is below 6
  families, the owner is asked to confirm the small-sample treatment in section 5. No
  synthetic or single-fixture substitute is introduced.

| Class | Product families | `routed-reference` families (reference n) | `routed-reference` boards (author layouts) | Note |
|---|---|---|---|---|
| A | 6 | 3 | 3 | below 6 reference families; owner confirmation point |
| B | 6 | 5 | 6 | below 6 reference families; owner confirmation point |
| C | 7 | 5 | 5 | below 6 reference families; owner confirmation point |
| D | 6 | 6 | 7 | meets 6 reference families |
| E | 6 | 4 | 5 | below 6 reference families; owner confirmation point |
| **Product total** | **31** | **23** | **26** | `qa` excluded |

### 3.3 Metrics with per-class thresholds now vs later

`J` itself is an optimisation objective, regression gate and diagnostic panel entry; it
is relative/comparable between states of the same board and is not given an absolute
class threshold. Thresholds attach to the panel and downstream indicators, not to a
single scalar "good layout" score.

Metrics with a draft per-class threshold in B2 **now** (lower-is-better unless noted):

- `peak_density` (courtyard area fraction on the fixed 5 mm grid);
- `decap_proximity_mm` (when the board has decaps and IC power pads; `null` is recorded,
  not treated as zero);
- `hpwl_weighted_mm` (with `hpwl_mm` recorded as the unweighted diagnostic; inert
  netclass weighting on boards without `.kicad_pro` is recorded);
- post-route DRC `error_count` and non-excluded `warning_count` (with `exclusion_count`
  recorded separately);
- routing completion: `unrouted_nets` and `get_ratsnest` `unconnected_count`
  (lower-is-better); `fully_routed` is a binary check; a higher-is-better completion
  fraction is diagnostic only and is not thresholded;
- `via_count` and routed copper length (`length_mm` / `copper_length_mm`), recorded with
  their reports;
- differential-pair `skew_mm` and `uncoupled_mm` where a board has pairs
  (`N/A` otherwise).

Metrics that are **diagnostic only** (recorded, no threshold): `mean_density`,
`peak_component_count` (legacy count), `worst_contributors`, `hpwl_mm` as diagnostic
alongside `hpwl_weighted_mm`, and `J`/`objective_terms` as relative panel diagnostics.

Metrics deferred to **later / no numeric threshold in B2**: zone filled copper area (no
in-repo area instrument; recorded as unavailable), SI beyond length/skew/delay/impedance,
and EMC emissions (no in-repo instrument; recorded as gaps and out of the bounded B3
checklist scope in B2). PI / IR drop / PDN loop inductance, thermal and assembly/test
accessibility have no numeric threshold in B2; their qualitative checks are the bounded
checklist items `R-PDN`, `R-THERMAL` and `R-ASSEMBLY` in section 4 (quantitative IR drop
and loop inductance remain recorded gaps).

### 3.4 Draft derivation rule

Draft rule for turning a class reference distribution into a threshold (the owner is
asked to confirm the rule, metric set and margin parameters; **numeric threshold values
are filled by the derivation run**):

1. For each class and metric, collect the measured values from the class's
   `routed-reference` author layouts (one value per reference board; family collapse
   affects independent-design counts, not the fact that a board has a measured value).
2. **Statistic**: for lower-is-better metrics use the reference **maximum** (worst
   author-layout value); for higher-is-better metrics use the reference **minimum**
   (worst author-layout value). This choice makes the reference layouts pass at the
   reference point by construction.
3. **Margin rule (draft)**:
   - lower-is-better: `threshold = max_ref + max(margin_floor, margin_fraction * max_ref)`
     for positive `max_ref`; when `max_ref` is zero, `threshold = margin_floor`;
   - higher-is-better: derive a numeric threshold only when `min_ref > 0`:
     `threshold = min_ref - max(margin_floor, margin_fraction * min_ref)`. When
     `min_ref <= 0`, the metric is **non-discriminative** and receives no numeric
     threshold: record it as diagnostic or use a bounded binary metric (for example
     `fully_routed`) instead. Express completion as lower-is-better (`unrouted_nets`,
     `unconnected_count`) rather than as a higher-is-better fraction.
   `margin_fraction` and `margin_floor` are explicit derivation-run parameters recorded in
   the derivation report and confirmed by the owner; they are not adopted as numeric
   values in this draft. The draft's intent is that every reference author layout passes
   by construction while mutated degraded layouts fail during calibration; a
   non-discriminative metric is not thresholded and cannot pass mutated layouts
   trivially.
4. **Binary rules**: the hard legality gate requires zero blocking findings (the
   blocking set and the diagnostic `edge_clearance` rule are recorded separately), and a
   DRC error-count rule may use a zero-slack floor only if the derivation and mutation
   calibration confirm it; no number is adopted here.
5. For any metric with `null` on a board (for example no decaps), record `null` and
   applicability; never coerce `null` to zero or a passing value.

How author layouts are guaranteed to pass by construction: the statistic is the
worst-case reference value plus a non-negative margin, so every reference layout is on
the passing side at derivation time. If a reference layout later fails a threshold, the
threshold set is rejected and re-derived over the updated class population under the
adoption and versioning rules; the threshold is never hand-loosened to make that one
layout pass.

### 3.5 Adoption rule

A threshold set is adopted only when **all three calibration methods pass**:

1. agreement with downstream physical truth (post-route DRC, routability, copper
   quantity);
2. the routed-reference authors' finished layouts pass;
3. deliberately degraded (mutated) placements fail, while mild legal negative controls
   pass.

If any method fails, the threshold set is rejected and re-derived; **never loosen a
threshold to make it pass**. The three experiments are specified in section 4.

### 3.6 Versioning

- A threshold set is pinned to the **corpus version**: per-board repository commit and
  content SHA-256, plus the manifest/testset snapshot identifiers, and the project
  commit / rule-set version that produced the measurements.
- Thresholds are persisted with the **project version** using the same mechanism as
  decision 2: the project-version archive mechanism in `kcaa/utils/version_manager.py`
  (`save_project_version` / `list_project_versions` / `restore_project_version` via
  `kcaa/tools/version_tools.py`, stored under `.versions/project/`). No second
  versioning scheme is introduced. The persisted record links the threshold set,
  corpus version and project version id.

### 3.7 Draft threshold table (for owner confirmation)

**Status of this table: draft for owner confirmation.** Numeric threshold values are
**not adopted** here; they are filled by the derivation run once the method is
confirmed. The rule, metric set and adoption criteria are what the owner is asked to
confirm.

| Class | Metric | Direction | Draft statistic and margin rule | Reference n (families) | Draft threshold value | Status |
|---|---|---|---|---|---|---|
| A | `peak_density` | lower | max(reference) + margin rule §3.4 | 3 | pending derivation run | draft |
| A | `decap_proximity_mm` | lower | max(reference) + margin rule §3.4 | 3 | pending derivation run | draft |
| A | `hpwl_weighted_mm` | lower | max(reference) + margin rule §3.4 | 3 | pending derivation run | draft |
| A | post-route DRC error/warning counts | lower | worst reference + margin rule §3.4 | 3 | pending derivation run | draft |
| A | `unrouted_nets` / `unconnected_count` (`fully_routed` binary) | lower / binary | worst reference + margin rule §3.4 | 3 | pending derivation run | draft |
| A | `via_count`, routed copper length | lower | max(reference) + margin rule §3.4 | 3 | pending derivation run | draft |
| A | pair `skew_mm`, `uncoupled_mm` (when applicable) | lower | max(reference) + margin rule §3.4 | 3 | pending derivation run | draft |
| B | same metric set as A | per metric | same rule §3.4 | 5 | pending derivation run | draft |
| C | same metric set as A | per metric | same rule §3.4 | 5 | pending derivation run | draft |
| D | same metric set as A | per metric | same rule §3.4 | 6 | pending derivation run | draft |
| E | same metric set as A | per metric | same rule §3.4 | 4 | pending derivation run | draft |

The table is intentionally per-class, not per-board: a single class threshold applies to
all boards in that class after family collapse. `J` is not in the table as an absolute
threshold.

## 4. B3 agent review gate calibration plan

### 4.1 Gate design (decision 2 restated)

The B3 gate is a **pure agent automatic gate**:

- **Deterministic rules** cover everything encodable as a deterministic check on the
  board/project (legality, DRC, panel metrics, routing completion, copper length, and
  the threshold checks derived in section 3).
- An **agent reviewer with board-query tools** covers the remaining items that cannot
  be expressed as deterministic checks.
- The **structured verdict is persisted with the project version** using the same
  project-version mechanism as decision 2.
- **Every auto-placed board passes the gate.** A board without a pass verdict is not
  admitted as a passing auto-placed result.
- There is **no standing human review** and **no human escalation** channel. Human
  expertise enters only through the routed-reference author layouts (the finished
  layouts already in the corpus), which are used as calibration truth in method (b).
- Gate calibration has **three methods, all required**: (a) agreement with downstream
  physical truth, (b) the authors' finished layouts must pass, and (c) deliberately
  degraded (mutated) placements must fail. The three experiments are distinct and are
  specified below.

### 4.2 Calibration method (a): downstream physical truth consistency

- **Inputs**: the 33 product boards with a `boards-current/` copy (35 converted minus 2
  `qa`; per-class auto-placed board counts A 3, B 9, C 7, D 7, E 7; tier split
  routed-reference/unrouted: A 3/0, B 6/3, C 5/2, D 7/0, E 5/2), auto-placed states,
  plus the 26 routed-reference author layouts (all converted) for cross-checking. The 4
  conversion-gap boards (A 3, C 1; all `unrouted`) have no auto-placed state and are
  excluded from method (a)'s auto-placed comparison; their exclusion is recorded in the
  calibration report (`gaps`), not filled with synthetic data. Corpus class totals remain
  37 product boards / 31 families (`qa` excluded).
- **Procedure**: run the complete B3 gate on each auto-placed board. Separately compute
  an **independent downstream-truth verdict** from the raw post-route physical outcome
  only, not from the gate's deterministic threshold pre-checks: downstream-pass requires
  (i) post-route DRC `error_count == 0` (with `warning_count` and `exclusion_count`
  recorded), (ii) routed completion (`get_ratsnest` `fully_routed` true and
  `pcb_get_length_report` `unrouted_nets == 0`), and (iii) valid copper quantity
  measurements (no net left `unrouted` with an `unrouted_reason`; pour-only connections
  accounted for via `length_unavailable_reason`; totals finite). The same post-route DRC,
  completion and copper measurements are reported against the class thresholds as the
  gate's deterministic pre-checks, so that comparison is a **consistency check by
  construction**, not independent evidence. Method (a)'s independent calibration signal
  is the agreement of the overall gate verdict and its agent-checklist verdicts with the
  independent downstream-truth verdict — in particular false fails from the checklist
  and false passes where the gate passes while downstream truth fails. Build the
  confusion matrix (gate pass/fail vs downstream truth pass/fail) per class and overall;
  record the deterministic consistency check separately. The calibration report lists
  every disagreement with cited evidence.
- **Pass criterion (draft; exact numbers are produced by the calibration run)**: the
  gate verdict must agree with the independent downstream physical-truth verdict on the
  auto-placed calibration set, with zero false passes (no board passed by the gate while
  post-route DRC, completion or valid copper quantity fails) and no unexplained false
  fails (a board that satisfies the independent downstream checks and has complete
  evidence must pass). The deterministic pre-check consistency result is recorded
  separately and is not counted as independent agreement. The exact confusion matrix is
  recorded and confirmed with the owner.
- **What failure means**: a false pass indicates a missing or too-lenient checklist item
  or threshold; a false fail indicates an over-strict item or insufficient evidence /
  tooling. The gate version is rejected; the checklist or threshold set is revised and
  all three methods are re-run. Failure is not resolved by human review of the board.

### 4.3 Calibration method (b): authors' finished layouts must pass

- **Inputs**: the `routed-reference` tier author layouts of classes A-E — currently 26
  product reference boards across 23 reference families (A 3/3, B 6/5, C 5/5, D 7/6,
  E 5/4: boards/families). `qa` is excluded.
- **Procedure**: run the complete B3 gate on each untouched author layout, without
  applying auto placement or mutations. Both deterministic pre-checks and agent checklist
  items run; the agent must cite board-query evidence for each item.
- **Pass criterion**: **every** author layout in the routed-reference tier passes the
  gate (overall verdict `pass` for 100% of reference boards). A required checklist item
  returning `insufficient-evidence` is not a pass; applicability must be defined per
  board type so an inapplicable item is marked not applicable, not silently passed.
- **What failure means**: the gate rejects expert truth (a deterministic rule or agent
  checklist item is wrong, over-broad or unsupported by the available board-query tools).
  Reject the gate version, revise the rule/checklist/threshold and re-run all three
  methods. Author layouts are never exempted by hand, and no human escalation channel is
  added to accommodate them.

### 4.4 Calibration method (c): mutation tests

- **Inputs**: mutated placements derived from the 33 converted product boards with a
  `boards-current/` copy across classes A-E (A 3, B 9, C 7, D 7, E 7), plus a
  **negative-control set**. The 4 conversion-gap boards are not eligible for mutation
  and their absence is recorded in the calibration report (`gaps`). Minimum sample size:
  one degraded mutation and one matched legal negative control for every thresholded
  metric and every agent checklist item in every product class (A-E), drawn from that
  class's converted independent designs; the exact count is fixed in the B3 coding
  sub-issue and recorded in the calibration report. Mutations are applied to working
  copies with the mutation operation, source board hash and result hash recorded.
- **Procedure**:
  - **Degraded mutations** (must fail): deliberate moves/rotations that create
    deterministic violations — `courtyard_overlap`, `outline_violation`,
    `keepout_violation`, `opening_violation`, plus degraded `edge_clearance` diagnostic
    evidence where relevant — and placements that degrade the panel/downstream
    indicators: worse `J`, higher `peak_density` / congestion, worse `decap_proximity_mm`
    and degraded escape/routing/thermal/assembly evidence targeted by the checklist.
    Each mutation should exercise a known gate rule or checklist item so the failure is
    attributable.
  - **Negative controls**: mild but legal perturbations (for example legal small moves
    inside the panel thresholds that create no blocking violation and preserve routing
    and assembly evidence) that should still pass, so the gate is not trivially
    rejecting everything.
  - Run the complete B3 gate on every mutated and negative-control board and record the
    verdict plus evidence.
- **Pass criterion**: 100% of deliberately degraded mutations are judged `fail` (zero
  false passes) and 100% of mild legal negative controls are judged `pass` (zero trivial
  rejects). Any mutation that passes, or any negative control that fails, is a
  calibration failure.
- **What failure means**: a degraded placement passing means the checklist/threshold is
  too lenient or the agent lacked evidence; a legal control failing means the gate is
  too strict or overfitted. Reject the gate version, revise, and re-run all three
  methods; never loosen or tighten a threshold arbitrarily to make one mutation pass.

### 4.5 Agent checklist boundary

Decision procedure (binding for the B3 coding sub-issue):

> If it can be expressed as a deterministic check on the board or project, it is a
> deterministic rule and must not be an agent checklist item.

Consequences:

- The hard legality rules `courtyard_overlap`, `outline_violation`,
  `keepout_violation`, `opening_violation` (the blocking set) and `edge_clearance`
  (diagnostic) are deterministic and explicitly **excluded** from the agent checklist.
- DRC counts, panel metrics, routing completion, copper length measurements and
  per-class threshold comparisons are deterministic pre-checks and are reported as
  deterministic results, never re-judged by the agent.
- A checklist item exists only for a question that cannot be decided deterministically
  with the in-repo tools. If a checklist item later becomes encodable as a deterministic
  check, it moves to the deterministic rule set and is removed from the checklist.
- The checklist is bounded to the items below; no item duplicates a deterministic rule.

### 4.6 Agent checklist draft (for owner confirmation)

All items are agent-judgement items. Where partial numeric evidence exists it is cited
as evidence, but no numeric threshold is adopted for these items in B2. Deterministic
numeric conditions (legality, DRC, routing completion, copper length, policy thresholds)
are decided by the deterministic pre-checks and are excluded from each item's pass/fail
criterion; each item judges only the non-deterministic remainder.

| ID | Question | Evidence the agent must cite from board-query tools | Draft pass/fail criterion | Numeric status |
|---|---|---|---|---|
| `R-ROUTE` | Are crowded regions still routable beyond the deterministic density/completion checks? | `score_placement` `congestion` (`peak_density`, `mean_density`, `hotspot_x`/`hotspot_y`) and `worst_contributors`; `get_ratsnest`; `pcb_get_length_report` `unrouted_nets`; `list_tracks`; `list_vias`; `list_zones`; `get_board_info` | The numeric `peak_density` threshold and routing completion are decided deterministically; this item judges the non-deterministic remainder: pass when cited obstacle/net/fanout geometry leaves routing channels for all nets and shows no unavoidable blockage; fail when a hotspot combines with obstacles/fanout shortage that prevents completion. | Partial numeric evidence; deterministic numeric conditions excluded |
| `R-ESCAPE` | Do BGA and connector footprints have space and copper access for escape routing / fanout beyond deterministic legality? | `list_footprints`; `get_footprint`; `get_footprint_bbox`; `get_board_bounding_box`; `get_board_outline`; `list_tracks`/`list_vias`; `score_placement` density hotspot | Deterministic legality findings are excluded; pass when evidence shows adjacent free space or demonstrated fanout on the relevant layers for every BGA/connector; fail when evidence shows insufficient escape channel/fanout access beyond any deterministic rule finding. No numeric threshold. | Agent judgement |
| `R-PDN` | Is the power/return-path topology plausible beyond the deterministic decap-distance threshold? | `score_placement` `decap_proximity_mm`; `get_ratsnest`; `list_nets` (power/ground nets); `get_footprint` (pad positions); `list_zones`; `pcb_get_length_report` on supply nets | The numeric `decap_proximity_mm` condition is decided by the deterministic threshold check and is not re-judged here; pass when cited evidence shows a plausible return path and supply-pad topology with no obvious long detour or isolated power pin; fail when cited evidence shows a broken or implausible return path. | Partial numeric evidence; deterministic numeric condition excluded |
| `R-HS` | Are high-speed and differential nets placed compactly and symmetrically beyond the deterministic length/skew thresholds? | `list_nets` (pair/differential information); `pcb_get_length_report(scope="pair")` (`skew_mm`, `coupled_mm`, `uncoupled_mm`, `coupled_ratio`, `measured_gap_mm`); `score_placement` `netclass_hpwl`; `get_ratsnest`; `pcb_get_impedance` | The numeric `skew_mm`/`uncoupled_mm` conditions are decided by the deterministic thresholds/length report and are not re-judged here; pass when cited evidence shows compact, symmetric placement/pair orientation with no crossing-forced detour or symmetry break; fail when placement symmetry or compactness is clearly broken. | Partial numeric evidence; deterministic numeric conditions excluded |
| `R-THERMAL` | Are heat-dissipating components spread with enough clearance and copper access to avoid concentrating heat? | `list_footprints`; `get_footprint`; `get_footprint_bbox`; `score_placement` density hotspot; `get_board_bounding_box`; `list_zones`; `list_tracks` | Pass when high-dissipation parts are not clustered without spread or copper access; fail when multiple heat sources share a crowded hotspot with no thermal spreading evidence. No thermal solver exists in-repo; agent judgement. | Agent judgement; no numeric threshold |
| `R-ASSEMBLY` | Are footprints, connectors and test points accessible for assembly, rework and test? | `list_footprints`; `get_footprint_bbox`; `get_board_outline`; `get_board_bounding_box`; `list_nets`; `score_placement` `legality` (including diagnostic `edge_clearance`); `export_pcb_layer_image` | Pass when connectors/test points are accessible at the board edge, mating faces are unobstructed and no footprint blocks assembly/rework access; fail when cited geometry shows inaccessible parts or blocked mating/test points. No numeric threshold. | Agent judgement |

The agent must return `pass`, `fail` or `insufficient-evidence` per applicable item and
cite the tool outputs/values used; evidence-free assertions are not a pass.

### 4.7 Structured verdict record draft (for owner confirmation)

Draft schema for persistence with the project version. Field names and the exact archive
member path are fixed by the B3 coding sub-issue; the content below is the required
record shape.

```json
{
  "schema_version": "b3-verdict-draft-v0",
  "identity": {
    "board_file": "<corpus-relative path>",
    "corpus_class": "A|B|C|D|E",
    "corpus_family": "<family>",
    "corpus_tier": "routed-reference|unrouted",
    "board_sha256": "<content sha256>",
    "repository": "<owner/repo>",
    "commit": "<pinned commit>",
    "licence": "<licence>",
    "kcaa_commit": "<project commit>",
    "kicad_cli": "10.0.6",
    "python": "<version>",
    "project_version_id": "<project version archive id>"
  },
  "gate": {
    "gate_version": "<version>",
    "rule_set_version": "<version>",
    "threshold_set_version": "<version>",
    "corpus_version": {
      "board_sha256": "<content sha256>",
      "commit": "<pinned commit>"
    }
  },
  "deterministic_prechecks": {
    "legality": {},
    "panel": {},
    "drc": {
      "pre_route": {},
      "post_route": {}
    },
    "routing_completion": {},
    "copper_quantity": {},
    "threshold_checks": [
      {
        "metric": "<metric>",
        "value": null,
        "threshold": null,
        "pass": null
      }
    ]
  },
  "items": [
    {
      "id": "R-ROUTE",
      "verdict": "pass|fail|insufficient-evidence",
      "evidence": [
        {
          "tool": "<board-query tool name>",
          "field": "<field or value>",
          "value": null
        }
      ],
      "criterion": "<draft pass/fail criterion>",
      "notes": "<short rationale>"
    }
  ],
  "overall_verdict": "pass|fail|insufficient-evidence"
}
```

Persisted with the project version: the verdict record is stored through the same
project-version mechanism as decision 2 (`save_project_version` /
`list_project_versions` / `restore_project_version`, `.versions/project/`), linked by
`project_version_id`. `overall_verdict` is `pass` only when all deterministic
pre-checks pass and every applicable checklist item is `pass`; `insufficient-evidence`
is not a pass. No standing human review or human escalation channel exists for an
unresolved verdict.

## 5. Open points for owner confirmation

The owner is asked to confirm the following before any B1/B2/B3 coding sub-issue is
split:

1. **Class labels and counting rules as applied**: the A-E taxonomy, `qa` exclusion,
   family = independent design, revision/variant collapse (B `benchy-motherboard` x3,
   B `c4puter-motherboard` x2, C `barebones-battery` x2, D `glasgow` x2,
   E `system76-launch` x2), pure-RF boards in D, and the standing that all product
   classes meet the 6-independent-design minimum. Future new classes are an owner
   decision, not a plan decision.
2. **Ground-truth pipeline specification**: the stage callables and pinned versions
   (including headless `kicad-cli` 10.0.6, Python >= 3.10, corpus per-board commit +
   SHA-256), the draft record schema (including the rotations hash and per-zone fill
   state), determinism/re-run checks requiring `stopped_reason != "time_limit"`, the
   measurable auto-placed population (33 converted product boards: A 3, B 9, C 7, D 7,
   E 7; 35 converted minus 2 `qa`), and the handling of the 4
   `earthtojake/text-to-cad` conversion-gap boards (A 3, C 1, all `unrouted`) that have
   no `boards-current/` copy and are excluded from auto-placed records and calibration
   samples. Also confirm the separation of author and auto-placed copper states; that
   filled copper area, SI beyond length/skew/delay/impedance and EMC are recorded as
   unavailable/gaps and are out of the bounded checklist scope in B2; and that PI/PDN
   loop inductance, thermal and assembly/test accessibility have no numeric threshold
   and enter only as bounded qualitative checklist items (`R-PDN`, `R-THERMAL`,
   `R-ASSEMBLY`; quantitative IR drop and loop inductance remain gaps). Confirm the
   legacy-zone-fill re-verification caveat for the 8 affected boards and the pinned DRC
   arguments (`severity="all"`, `all_track_errors=True`, `refill_zones=True`,
   `persist_refill=False`). Confirm that the code's blocking legality set is the four
   rules `courtyard_overlap`, `outline_violation`, `keepout_violation`,
   `opening_violation` plus the diagnostic `edge_clearance` rule (the issue text called
   all five blocking).
3. **Threshold derivation rule**: no single-fixture calibration (in particular
   `board_mozc_dial` is never a threshold basis); per-class derivation over the class's
   independent designs; the `routed-reference` author layouts as the "must pass"
   reference population; the reference-size issue for classes A, B, C and E (reference
   families 3, 5, 5 and 4 respectively, below 6) and how the owner wants the
   small-sample treatment handled; the draft statistic (worst reference value) and
   margin rule with margin parameters to be recorded by the derivation run, including
   the `min_ref > 0` condition for higher-is-better metrics (metrics with
   `min_ref <= 0` are non-discriminative and receive no numeric threshold; completion
   is expressed lower-is-better via `unrouted_nets`/`unconnected_count`); the metric set
   with thresholds now versus metrics deferred/diagnostic; the rule that numeric
   threshold values follow from the derivation run and are not adopted in this document;
   and versioning with the corpus and project version without a second versioning
   scheme.
4. **Three-method calibration plan**: the three distinct experiments (downstream
   physical truth agreement against an independent post-route truth verdict with
   deterministic pre-check consistency recorded separately, authors' finished layouts
   pass, mutation tests including matched legal negative controls), the adoption rule
   requiring all three to pass (reject and re-derive on failure; never loosen a
   threshold to make it pass), and the draft pass criteria for each experiment.
5. **Agent checklist boundary and checklist draft**: the decision procedure "if it can
   be expressed as a deterministic check on the board or project, it is a deterministic
   rule"; explicit exclusion of the legality rules and deterministic panel/DRC/route/
   length pre-checks; and the six bounded checklist items (`R-ROUTE`, `R-ESCAPE`,
   `R-PDN`, `R-HS`, `R-THERMAL`, `R-ASSEMBLY`), their required evidence and draft
   pass/fail criteria limited to the non-deterministic remainder (deterministic numeric
   conditions such as `decap_proximity_mm`, `skew_mm`/`uncoupled_mm` and density/
   completion are not re-judged), including which items have no numeric threshold and
   the fact that SI beyond length/skew/delay/impedance, EMC and filled copper area are
   out of the bounded checklist scope.
6. **Verdict record schema and persistence**: the draft structured verdict fields
   (identity, gate/rule/corpus versions, deterministic pre-checks, per-item
   `pass`/`fail`/`insufficient-evidence` with cited evidence, overall verdict), the
   `insufficient-evidence` = non-pass rule, and persistence with the project version
   via the existing project-version archive mechanism (same mechanism as decision 2).
