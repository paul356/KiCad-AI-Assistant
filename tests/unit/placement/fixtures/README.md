# Placement fixtures (provenance)

Fixtures used by `tests/unit/placement/` for the analytic placer and its
legalizer (issue #415).

## Verbatim extract of a real board

| Fixture | Source board | Region |
| --- | --- | --- |
| `board_mozc_dial.kicad_pcb` | `google/mozc-devices` — `mozc-dial/board/main/main.kicad_pcb` | the whole board, x 18–116 mm, y 33–104 mm (81.0 × 71.0 mm area, 98 × 71 mm outline), all 112 footprints and all Edge.Cuts items |

The extract keeps, verbatim from the source board:

- the board header (`version`, `generator`, `generator_version`, `general`,
  `paper`, the full `layers` block and `setup`), rewritten only by KiCad's own
  serialization;
- every top-level `(net ...)` record;
- every footprint with its `layer`, `at`, `locked` (when present),
  `Reference`/`Value` properties, all `pad` nodes (`at`, `size`, `layers`,
  `net`, `drill`) and all `fp_line`/`fp_rect`/`fp_arc`/`fp_circle` graphics.
  Graphics are kept even on non-courtyard layers because five of the
  footprints have no courtyard-layer geometry and
  `get_fp_courtyard_bbox` deliberately falls back to all their graphics;
- every top-level `Edge.Cuts` graphics item.

Omitted: zones, tracks, vias, silkscreen and fab text, 3D models, footprint
`uuid`s and property metadata (effects, justification, uuid).  No geometry
that participates in pads, courtyards or the outline was altered.  The extract
reproduces the source board's HPWL (4476.6784 mm), decap proximity
(10.4424 mm), peak courtyard area fraction (1.0 at hotspot (50.5, 60.5) mm;
mean 0.31790) and legacy courtyard-centre count (4) exactly.

Two connectors, `J201` and `J301`, intentionally overhang the board edge in
the source design (their courtyard boxes cross the Edge.Cuts rectangle by
0.731 mm and 1.069 mm).  They are tier-1 anchors, so the placer holds them
fixed; the legalizer reports them through `outside_fixed` rather than moving
them.  Every footprint the legalizer places is fully inside the outline.

## Synthetic asymmetric B-side mirror fixture

| Fixture | Purpose |
| --- | --- |
| `board_b_side_asym.kicad_pcb` | Pin KiCad 10 B-side mirror semantics (issue #431) |

A synthetic 40 x 40 mm board with six footprints, all placed on F.Cu:
`J1` (`Fixture:ASYM_CONN`, anchor (10, 10)) has three pads at asymmetric local
offsets, an L-shaped courtyard polygon and one `fp_line` on `In1.Cu`; `U1`
(`Fixture:IC4`, (25, 25)) has four pads on VCC/GND/NET_A/NET_B; `C1` (100n,
(20, 20)) and `R1`/`R2` (10k, (15, 10) and (15, 20)) are two-pad 0603 parts;
`R3` (10k, (30, 10)) is the same part rotated 90 deg.  The four copper layers
are `F.Cu`, `In1.Cu`, `In2.Cu`, `B.Cu`, and the nets are `NET_A`, `NET_B`,
`VCC`, `GND`.

The file is KiCad 10 native output: pads carry the `(net "name")` form with no
numeric net id.  Its geometry is identical to the probe fixture; only the
`(layers ...)` block ids were canonicalized to KiCad 10 file-format ids
(inner copper `In{n}.Cu = 2n+2`, front/back pairs odd/even) to satisfy the
`test_fixtures_are_kicad10.py` guard.  Do not renumber or regenerate it,
because the regression test pins exact KiCad-verified coordinates.

Ground truth for the expected coordinates was calibrated with `kicad-cli`
10.0.6: `pcb export ipcd356` (0.1 mil quantisation) for pad world positions and
`pcb export gerbers --layers F.CrtYd|B.CrtYd` for courtyard vertices.  See
`docs/pcb-b-side-mirror-verification.md` for the measured values, the method,
and the known divergences.

## Hard legality gate fixtures (issue #432)

| Fixture | Purpose |
| --- | --- |
| `board_nonrect_arc.kicad_pcb` | Single closed non-rectangular outline: a 40 x 30 mm board with a chamfered corner (`(40,20)` -> `(30,30)`) and an arc on the left edge (`start (0,30)`, `mid (-1,15)`, `end (0,0)`).  `R1` (2-pad 0402-style, courtyard `(-1,-1)`..`(1,1)`) has an AABB-inside but true-outline-outside target at `(34,25)`: the courtyard corner crosses the `x+y=60` chamfer. |
| `board_keepout_L.kicad_pcb` | L-shaped 40 x 40 mm outline (`x<15` vertical arm, `y<15` horizontal arm).  Three movable resistors: `R1` (5,5), `R2` (10,5), `R3` (32,10).  Zone 1 is an `F.Cu` keepout with `footprints not_allowed` over `(15,3)`..`(30,12)`; zone 2 is the `footprints allowed` control over `(3,20)`..`(12,35)`. |

`board_nonrect_arc` exercises true-outline containment and arc
discretisation; `board_keepout_L` exercises keepout intrusion, the
`footprints allowed` exception, `distribute_footprints` refusal and
`find_free_pcb_area` filtering.  `board_mozc_dial.kicad_pcb` (no zones,
rectangular) is the legacy-behaviour control.

The keepout cross-validation test uses the router fixture
`tests/unit/router/fixtures/zone_keepout_with_fill.kicad_pcb` directly, so
placement and routing parse the same zone.

## Programmatically generated fixtures

These boards are built in-test as S-expression strings; no `*.kicad_pcb` file
exists on disk.  They use fixed constants only — **no RNG, so no seed is
needed** — and every run produces byte-identical input.

| Test | Board | Purpose |
| --- | --- | --- |
| `test_density_benchmark_nonsaturated.py` | 20 x 5 mm rectangle (four 5 mm cells, origin (0,0)).  Four movable tier-4 footprints `R1`..`R4`, each with a 1.8 x 1.8 mm courtyard, clustered in cell (0,0) at anchors (1.1,1.1), (3.9,1.1), (1.1,3.9), (3.9,3.9): covered area 4 x 3.24 = 12.96 mm^2, peak fraction 12.96/25 = 0.5184, mean 12.96/100 = 0.1296.  Each footprint carries two coincident pads on a private net, which keeps the solver's initial log-sum-exp wirelength non-zero while exact HPWL is 0 and its gradient vanishes; the density term is therefore the only face of `J`. | Strict, non-saturated density descent (measured peak 0.5184 -> 0.2592, `peak_component_count` 4 -> 2, `J` 0.3 -> 0.15).  `board_mozc_dial` is saturated at peak 1.0 by fixed full-cell footprints, so this board guards the strict density contract there. |

## Golden baseline (`golden/`, issues #432 and #433)

The golden files pin rectangular-board solver output for the current
implementation.  They were originally captured from `origin/develop` at
`50ae5d1` ("test(placement): pin B-side mirror semantics against KiCad ground
truth (A6) (#440)") and were **regenerated for issue #433**: switching the
density caliber to courtyard area fraction changes the analytic placement
trajectory, hence the legalized positions, and `score_placement`'s
`congestion` payload gains `mean_density`/`peak_component_count` while
`peak_density` becomes a dimensionless fraction.  The A4 legality rules
themselves are unchanged.

| File | Content |
| --- | --- |
| `board_mozc_dial.legalized.positions.json` | `plan_placement(board_mozc_dial, iterations=30)` reference -> `[x, y]` |
| `board_mozc_dial.legalized.kicad_pcb` | bytes after `apply_positions` + `save_pcb` on a copy of the fixture |
| `board_mozc_dial.score.json` | `score_placement` payloads without and with an `ObjectiveBaseline`, including the area-fraction congestion keys |

Generation (run from the repo root, in the worktree that contains the change):

```sh
KICAD_VERSION=10 uv run python <script>
```

The script runs the same `plan_placement`/`apply_positions`/`save_pcb` and
`score_placement` calls the tests use.  `test_hard_legality_gate.py` re-runs
them in the working tree and compares positions value-for-value and the saved
board byte-for-byte; the score comparison excludes only the generated
`legality` key.
