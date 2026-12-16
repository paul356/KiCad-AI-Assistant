# Zone fixtures (provenance)

Small extracts of real KiCad 10 boards, used by
`tests/unit/router/test_length_zones.py` for zone-aware connectivity
(issue #412).  Every record that describes copper — footprint placement,
pad geometry, track segments, zone outline, `filled_polygon` vertices — is
copied verbatim from the source board; only unrelated footprints, tracks
outside the extracted region and unrelated pads of the kept footprints are
omitted.  Each file loads and plots in KiCad 10.0.6
(`kicad-cli pcb export svg`).

| Fixture | Source board | Region |
| --- | --- | --- |
| `zone_pour_only.kicad_pcb` | `c4puter/motherboard/motherboard.kicad_pcb` | zone `/12VIN_LIM` (F.Cu) with pads `Q101.3` and `F101.1`, x 14.5–22 mm, y 100.5–114 mm |
| `zone_unfilled.kicad_pcb` | same as `zone_pour_only` | same records, `filled_polygon` children removed, `(fill yes ...)` kept |
| `zone_track_into_pour.kicad_pcb` | `nzevh/barebones/…/motherboard/barebones.kicad_pcb` | zone `VCC_2V0_PLDO_S3` (F.Cu), pads `U12.41` (outside the fill), `C187.1`, `C188.1`, plus the real track chain from `U12.41` ending at (180.2, 317.3) inside the fill |
| `zone_thermal_relief.kicad_pcb` | `glasgowEmbedded/glasgow/hardware/boards/glasgow/revD1/glasgow.kicad_pcb` | zone `GND` (B.Cu), the 0.41 × 0.8 mm fill between pads `C72.2` and `C73.2`; both pad centres sit on the fill boundary, their copper overlaps it |
| `zone_multi_layer.kicad_pcb` | `nzevh/barebones/…/motherboard/barebones.kicad_pcb` | zone `VCC_3V3_S3`, declared `(layers "F.Cu" "B.Cu")`; pads `C503.2`, `C504.2` (F.Cu fill), `J12.4` (B.Cu fill) and the real through-via at (422.4875, 137.654323) that joins the two fills |
| `zone_track_and_pour.kicad_pcb` | same glasgow board | zone `/Power/BOOST_OUT15V` (B.Cu), pads `C113.1`, `C115.1` and the real 1.5 mm segment joining them |

`zone_unfilled.kicad_pcb` is generated from the same extract as
`zone_pour_only.kicad_pcb`, so the pair differs only in the presence of the
zone's fill geometry.
