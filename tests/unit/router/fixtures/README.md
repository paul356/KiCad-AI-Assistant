# Zone fixtures (provenance)

Fixtures used by `tests/unit/router/test_length_zones.py` for zone-aware
connectivity (issue #412).  Every file loads and plots in KiCad 10.0.6
(`kicad-cli pcb export svg`).

## Verbatim extracts of real boards

Each record that describes copper — footprint placement, pad geometry, track
segments, vias, the zone record with its outline and its complete
`filled_polygon` children — is copied verbatim from the source board.  Only
unrelated footprints, tracks outside the extracted region, unrelated pads of
the kept footprints, and fills outside the extracted region are omitted; the
board header (layer stack, thickness) is rewritten for the extract, so a
declared zone layer may name a copper layer the source board has but this
extract's stack now declares explicitly (see `zone_thermal_relief`).

| Fixture | Source board | Region |
| --- | --- | --- |
| `zone_pour_only.kicad_pcb` | `c4puter/motherboard/motherboard.kicad_pcb` | zone `/12VIN_LIM` (F.Cu) with pads `Q101.3` and `F101.1`, x 14.5–22 mm, y 100.5–114 mm |
| `zone_unfilled.kicad_pcb` | same as `zone_pour_only` | same records, `filled_polygon` children removed, `(fill yes ...)` kept |
| `zone_track_into_pour.kicad_pcb` | `nzevh/barebones/…/motherboard/barebones.kicad_pcb` | zone `VCC_2V0_PLDO_S3` (F.Cu), pads `U12.41` (outside the fill), `C187.1`, `C188.1`, plus the real track chain from `U12.41` ending at (180.2, 317.3) inside the fill |
| `zone_thermal_relief.kicad_pcb` | `glasgowEmbedded/glasgow/hardware/boards/glasgow/revD1/glasgow.kicad_pcb` | zone `GND` (B.Cu), the 0.41 × 0.8 mm fill between pads `C72.2` and `C73.2`; both pad centres sit on the fill boundary and their copper overlaps it.  The kept fill is one complete `filled_polygon` of the source zone (not a crop), and the zone record keeps its verbatim `(layers "B.Cu" "In1.Cu" "In4.Cu")`, so this extract declares a 6-copper-layer stack |
| `zone_multi_layer.kicad_pcb` | `nzevh/barebones/…/motherboard/barebones.kicad_pcb` | zone `VCC_3V3_S3`, declared `(layers "F.Cu" "B.Cu")`; pads `C503.2`, `C504.2` (F.Cu fill), `J12.4` (B.Cu fill) and the real through-via at (422.4875, 137.654323) that joins the two fills |
| `zone_track_and_pour.kicad_pcb` | same glasgow board | zone `/Power/BOOST_OUT15V` (B.Cu), pads `C113.1`, `C115.1` and the real 1.5 mm segment joining them |

`zone_unfilled.kicad_pcb` is generated from the same extract as
`zone_pour_only.kicad_pcb`, so the pair differs only in the presence of the
zone's fill geometry.

## Constructed parser-guard fixtures

**These are not board output.**  They are minimal boards written by hand to
drive one parser rule each, and must never be read as evidence of how a real
board is laid out.  Coordinates are chosen for a readable margin.

| Fixture | Rule it guards |
| --- | --- |
| `pad_shape_gap.kicad_pcb` | pour attachment uses the pad's real outline, not its bounding box: net `TRAP` has a `trapezoid` pad (2 × 1, `rect_delta 0.8 0`) whose fill overlaps the box but stays 0.129987 mm clear of the copper; net `RND` has a `roundrect` pad (4 × 2, `roundrect_rratio 0.25`) whose fill overlaps the box at the cut corner and stays 0.178823 mm clear |
| `zone_boundary_endpoint.kicad_pcb` | attachment is boundary-inclusive: the net `EDGE` track ends exactly on the fill's x = 7 edge |
| `zone_invalid_ring.kicad_pcb` | an invalid (double-wound) fill ring is repaired before predicates run, so the pads it encloses attach |
| `zone_keepout_with_fill.kicad_pcb` | a `keepout` zone is not copper even when the record carries `filled_polygon` geometry (no real board does this, so the skip is only observable here) |
| `zone_numbered_net.kicad_pcb` | the legacy `(net 2) (net_name "GND")` zone form resolves to the net name the pads use |
| `zone_layer_mismatch.kicad_pcb` | a fill on F.Cu does not attach B.Cu-only pads |
| `pad_trapezoid_overhang.kicad_pcb` | the pour pre-filter must bound the real copper, not the size box: a 2 × 2 trapezoid with `rect_delta 1.5 0` reaches y ±1.75 while its size box stops at ±1, and the fill touches only that overhang |
| `pad_custom_anchor.kicad_pcb` | a custom pad's circle anchor is sized by `size.x`: the 2 × 1 pad's anchor radius is 1 mm, and the fill sits inside it and 0.348528 mm outside a `min(w, h)/2` circle |
| `pad_roundrect_default.kicad_pcb` | an absent `(roundrect_rratio …)` is KiCad's 0.25 (net `ROUNDDEFAULT`: the corner fill must not attach), while an explicit `(roundrect_rratio 0)` keeps the square corner (net `SQUARE`) |
| `pad_edge_overlap.kicad_pcb` | attachment is copper overlap, not centre coverage: a 2 × 2 roundrect's straight edge reaches 0.1 mm into a fill while its centre is 0.9 mm clear (the thermal fixture's centres sit *on* the boundary, where a boundary-inclusive centre test still passes) |
| `pad_chamfer_gap.kicad_pcb` | a chamfered pad is written `roundrect` + `(chamfer_ratio 0.25)` + `(chamfer top_left top_right bottom_left bottom_right)`, cutting 2 mm along each edge of an 8 × 8 pad; the fill is 0.141421 mm outside that cut and inside the rounded approximation.  Net `CHAMFERDEFAULT` adds a 4 × 4 `rect` pad with `(chamfer top_left)` and **no** `(chamfer_ratio …)`: KiCad cuts `0.2 × min(w, h) = 0.8` mm (29-point polygon, area 15.020947 mm²), and the fill 0.141421 mm outside that cut must not attach |
| `pad_chamfer_shapes.kicad_pcb` | `(chamfer_ratio 0.25) (chamfer top_left)` on pads declared `rect` (`CHAMRECT`), `trapezoid` with `rect_delta 0.5 0` (`CHAMTRAP`), `custom` (`CHAMCUSTOM`), `oval` (`CHAMOVAL`, pad `SO` at x = 30) and `circle` (`CHAMCIRCLE`, pad `SC` at x = 40): KiCad 10.0.6 upgrades all five to CHAMFERED_RECT (radius 0.25, an identical 23-point 3.707022 mm² polygon), dropping the delta, anchor and capsule/disc geometry.  The three phantom-corner nets put a fill in the cut corner.  `CHAMOVAL`/`CHAMCIRCLE` also carry sink pads `SOS` (28.45, 0.65) and `SCS` (38.45, 0.65) whose copper is 0.45 mm outside the 2 × 2 pad's size box, inside a fill at x − 1.8 … − 0.9, y 0.55 … 0.75 that reaches the upgraded rounded corner and misses the capsule/disc (fill-to-centre 1.055 mm > radius 1): before the shape upgrade these nets measured `unrouted`, `no_copper` with the sink unconnected; now they connect through the pour.  Net `CHAMZERO` (pad `SZ`, 4 × 4 `rect` at x = 60 with `(chamfer_ratio 0)(chamfer top_left)`) keeps the selected corner sharp — KiCad's 28-point 15.340947 mm² polygon — with its other three corners rounded at 0.25, and the fill in that sharp corner (x 56.8 … 58.1, y −3.2 … −1.9, 0.01 mm² overlap) must attach |
