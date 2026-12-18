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
reproduces the source board's HPWL (4476.6784 mm), peak density (4 at
55.5, 55.5 mm) and decap proximity (10.4424 mm) exactly.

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
