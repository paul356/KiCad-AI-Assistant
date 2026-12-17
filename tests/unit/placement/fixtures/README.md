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
