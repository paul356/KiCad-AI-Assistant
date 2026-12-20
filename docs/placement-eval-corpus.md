# Placement Evaluation Corpus

This is the repository-side inventory record of the placement evaluation corpus used by
the placement pipeline's evaluation work (Phase B, #420 / #436). The board files themselves
are stored **outside this repository** and are not vendored or redistributed with the
project; this document records what the corpus contains, how each board passed the
admission gate, and where every board comes from and under which licence.

Snapshot: curated **2026-12-19** (collection tracked in #461). Counts in this document are
taken from the corpus snapshot's `testset.json`, `class-labels.json`, `usability.json`,
`conversion.json`, `manifest.json` and `manifest-kicad9.json`; no board file is part of
this repository.

No new human annotations were added. In the `routed-reference` tier, the original
author's finished layout is the expert reference.

## 1. Admission gate

The existing gate was applied unchanged (decision 1 of #436):

- **Source**: open-hardware boards only.
- **Storage**: one file per board, outside the repository; per board we record repository, commit, licence and a content hash.
- **Courtyard coverage ≥ 0.60**: measured per footprint as `with_courtyard / footprints`.
- **Content-hash dedupe**: identical files are removed by SHA-256 of the board file.
- **Two tiers**: `unrouted` (sparse routing; at most ~200 track segments) and
  `routed-reference` (finished layout by the original author).
- **File format is not a gate**: older-format boards are admitted with a
  `needs_conversion` flag and are converted to the current format for use.

## 2. Class taxonomy and counting rules

| Class | Domain | Accepted boards | Families |
|---|---|---|---|
| A | MCU / sensor-class small systems | 6 | 6 |
| B | SoC / motherboard-class digital | 9 | 6 |
| C | power / PDN / motor | 8 | 7 |
| D | mixed-signal / precision analog / RF | 7 | 6 |
| E | connector / electromechanical | 7 | 6 |
| qa | QA regression fixtures (excluded from product classes) | 2 | 2 |
| **Total** | A–E product classes (qa excluded) | 37 | 31 |

Counting rules:

- One **family** is one independent design; revisions and variants of one design count
  once. Families that collapse several files: B `benchy-motherboard` (3), B
  `c4puter-motherboard` (2), C `barebones-battery` (2), D `glasgow` (2), E
  `system76-launch` (2).
- **QA regression fixtures** (class `qa`, 2 boards: `issue21482` and the `pns_regressions`
  copy of `video`) are excluded from all product-class counts.
- `reform2-keyboard` and `reform2-trackball` are two distinct boards (keyboard PCB vs
  trackball PCB) and are two families in the taxonomy.

## 3. Per-class independent-design checklist (minimum 6 per class)

| Class | Existing families | New families | Total families | Min 6 met? |
|---|---|---|---|---|
| A | 6 | 0 | 6 | yes (6 ≥ 6) |
| B | 6 | 0 | 6 | yes (6 ≥ 6) |
| C | 4 | 3 | 7 | yes (7 ≥ 6) |
| D | 3 | 3 | 6 | yes (6 ≥ 6) |
| E | 3 | 3 | 6 | yes (6 ≥ 6) |

Families per class (existing families, then families newly collected on 2026-12-19):

- **A** (6): existing — `anavi-flex`, `mozc-dial`, `royalblue54l-feather`, `ttc-blinky`, `ttc-pi-servo-hat`, `ttc-usb-uart`; new — none
- **B** (6): existing — `barebones-motherboard`, `benchy-motherboard`, `c4puter-motherboard`, `cm5-minima`, `video`, `vme-wren`; new — none
- **C** (7): existing — `barebones-battery`, `lumenpnp-mobo`, `racer`, `ttc-servo-power`; new — `ethersweep`, `nurdspace-pps`, `rp2040-motor-controller`
- **D** (6): existing — `freedsp-addonb`, `freedsp-aurora`, `glasgow`; new — `4ch-rf-fe`, `castor-pollux`, `mwgen-g1`
- **E** (6): existing — `benchy-frontpanel`, `lumenpnp-ftp0402`, `system76-launch`; new — `lumenpnp-feeder-mobo`, `reform2-keyboard`, `reform2-trackball`

## 4. Quota compliance (decision 3) and its deviation

| Class | Approved addition | Delivered | Families before → after | Status |
|---|---|---|---|---|
| C — power/PDN | +2 | +3 | 4 → 7 | met (+1 margin board) |
| D — mixed-signal/RF | +3 (at least one pure RF) | +3 | 3 → 6 | met; pure RF: `4ch-rf-fe`, `mwgen-g1` |
| E — connector/electromechanical | +2 | +3 | 3 → 6 | met (third board needed to reach 6 families) |
| **Total** | **~7** | **9 boards / 8 repositories** | — | **+2 above plan** |

Deviation: the collection delivered 9 new boards (C +3, D +3, E +3) against the approved
~7 (C +2, D +3, E +2). With the pre-collection baselines (C 4 families, D 3, E 3),
reaching the 6-family minimum required +2 in C, +3 in D and +3 in E; the third E board was
therefore needed to reach 6 families, and C carries one margin board
(`rp2040-motor-controller`). The collection was carried out on 2026-12-19 and this
document records it as-is; no board was added or removed afterwards.

## 5. New boards — provenance and measurement evidence

Each row is one of the 9 boards collected on 2026-12-19; `With courtyard / footprints = coverage`.
All nine are ≥ 0.60 (min 0.778 `reform2-keyboard`, max 1.000 `mwgen-g1`).

| Board file (stored name) | Class | Family | Repository | Commit | Licence | Tier | Footprints | With courtyard | Coverage | SHA-256 |
|---|---|---|---|---|---|---|---|---|---|---|
| `Neumi__ethersweep__electronic_design__production__ethersweep405__ethersweep.kicad_pcb` | C | ethersweep | Neumi/ethersweep | `67f2547e582de59cb77d4b3c2a25c8a6326ed864` | MIT | routed-reference | 110 | 109 | 0.991 | `bb12b0bfddf261134ebdd297b64b4cc4331214b197b4b371e86f7c11d8090362` |
| `FunDeckHermit__2026-NURDspace-PPS__2026-NURDspace-PPS.kicad_pcb` | C | nurdspace-pps | FunDeckHermit/2026-NURDspace-PPS | `e18015204b91a7686584981e58fd6e7fdccae4cb` | MIT | unrouted | 122 | 121 | 0.992 | `7cd8e45d6a811dce9cb44dc0291d4a08cae9e685b1d7f94f412605931b7fb5c9` |
| `Twisted-Fields__rp2040-motor-controller__RP2040_base__RP2040_base.kicad_pcb` | C | rp2040-motor-controller | Twisted-Fields/rp2040-motor-controller | `d51dc5441ad7371df24abd6f7f8783ccf11461ff` | CERN-OHL-P-2.0 | routed-reference | 325 | 314 | 0.966 | `1519c06cbc3cc8db5c31665fa763b5affd60bde538a868fcc6fa95166dd3f563` |
| `JohnnyGOX17__4ch-RF-FE__4ch_RF_FE_KiCad__4ch_RF_FE_KiCad.kicad_pcb` | D | 4ch-rf-fe | JohnnyGOX17/4ch-RF-FE | `e69f06d569a078e92df3398e9315fc2b1c2cf1c1` | MIT | routed-reference | 287 | 282 | 0.983 | `91f7467843ca6dd9d7e5c7def4f4387a3c6ee676add457e1e6b4ca4f735115bd` |
| `wntrblm__castor_and_pollux__hardware__mainboard__mainboard.kicad_pcb` | D | castor-pollux | wntrblm/castor_and_pollux | `652b28c950ed04ca41f0d8aa98d9b1be2f310f76` | CERN-OHL-P-2.0 | routed-reference | 235 | 191 | 0.813 | `49e0eb1777957893d979ef459ae66b82a840c2bd8bf51231e20c14193c4ddb24` |
| `MR-DOS__MWGEN-G1__MWGEN-G1.kicad_pcb` | D | mwgen-g1 | MR-DOS/MWGEN-G1 | `2fc77c9068534ed38f275337907b41942ff4621d` | GPL-3.0 | routed-reference | 373 | 373 | 1.000 | `acc1e240f99f59e68d698c19bd01eb6c6f736bcfea63a6b6dfdc7fb884a96299` |
| `opulo-inc__feeder__src__PCB__feeder-mobo-ott__feeder-mobo-ott.kicad_pcb` | E | lumenpnp-feeder-mobo | opulo-inc/feeder | `a343f997e6e4b293793fa61dee4c48958126c93d` | CERN-OHL-W-2.0 | routed-reference | 86 | 78 | 0.907 | `e27ce0077ae9cb7db4375ae202dd07ba41bc8f9e605ab6e8bb39d707c90f9d55` |
| `reform__reform__reform2-keyboard-pcb__reform2-keyboard.kicad_pcb` | E | reform2-keyboard | reform/reform | `73c561875a542665881ee8266c7242f327388084` | CERN-OHL-S-2.0 | routed-reference | 383 | 298 | 0.778 | `b2606cfc6d90d53e51318a5854a7629c46f526a8a6d469f8841cc20c6825a009` |
| `reform__reform__reform2-trackball-pcb__reform2-trackball.kicad_pcb` | E | reform2-trackball | reform/reform | `73c561875a542665881ee8266c7242f327388084` | CERN-OHL-S-2.0 | routed-reference | 47 | 40 | 0.851 | `309986e10b4b464ef7c73741d7ac6e95c6d260cacc48f658c02cca2b28a9e976` |

Commit-pinned source URLs:

| Board file | Source URL |
|---|---|
| `Neumi__ethersweep__electronic_design__production__ethersweep405__ethersweep.kicad_pcb` | https://github.com/Neumi/ethersweep/blob/67f2547e582de59cb77d4b3c2a25c8a6326ed864/electronic_design/production/ethersweep405/ethersweep.kicad_pcb |
| `FunDeckHermit__2026-NURDspace-PPS__2026-NURDspace-PPS.kicad_pcb` | https://github.com/FunDeckHermit/2026-NURDspace-PPS/blob/e18015204b91a7686584981e58fd6e7fdccae4cb/2026-NURDspace-PPS.kicad_pcb |
| `Twisted-Fields__rp2040-motor-controller__RP2040_base__RP2040_base.kicad_pcb` | https://github.com/Twisted-Fields/rp2040-motor-controller/blob/d51dc5441ad7371df24abd6f7f8783ccf11461ff/RP2040_base/RP2040_base.kicad_pcb |
| `JohnnyGOX17__4ch-RF-FE__4ch_RF_FE_KiCad__4ch_RF_FE_KiCad.kicad_pcb` | https://github.com/JohnnyGOX17/4ch-RF-FE/blob/e69f06d569a078e92df3398e9315fc2b1c2cf1c1/4ch_RF_FE_KiCad/4ch_RF_FE_KiCad.kicad_pcb |
| `wntrblm__castor_and_pollux__hardware__mainboard__mainboard.kicad_pcb` | https://github.com/wntrblm/castor_and_pollux/blob/652b28c950ed04ca41f0d8aa98d9b1be2f310f76/hardware/mainboard/mainboard.kicad_pcb |
| `MR-DOS__MWGEN-G1__MWGEN-G1.kicad_pcb` | https://github.com/MR-DOS/MWGEN-G1/blob/2fc77c9068534ed38f275337907b41942ff4621d/MWGEN-G1.kicad_pcb |
| `opulo-inc__feeder__src__PCB__feeder-mobo-ott__feeder-mobo-ott.kicad_pcb` | https://github.com/opulo-inc/feeder/blob/a343f997e6e4b293793fa61dee4c48958126c93d/src/PCB/feeder-mobo-ott/feeder-mobo-ott.kicad_pcb |
| `reform__reform__reform2-keyboard-pcb__reform2-keyboard.kicad_pcb` | https://source.mnt.re/reform/reform/-/blob/73c561875a542665881ee8266c7242f327388084/reform2-keyboard-pcb/reform2-keyboard.kicad_pcb |
| `reform__reform__reform2-trackball-pcb__reform2-trackball.kicad_pcb` | https://source.mnt.re/reform/reform/-/blob/73c561875a542665881ee8266c7242f327388084/reform2-trackball-pcb/reform2-trackball.kicad_pcb |

Licence notes for the new boards:

- `Neumi/ethersweep` — MIT text plus a non-commercial sale clause (not an OSI-clean MIT).
- `wntrblm/castor_and_pollux` — CERN-OHL-P-2.0, hardware designs per LICENSE.md item 3.
- `opulo-inc/feeder` — CERN-OHL-W-2.0, hardware designs per LICENSE item 1.
- `reform/reform` is hosted at source.mnt.re (not GitHub); its URLs use `/-/blob/`.
- The two pure-RF boards are `JohnnyGOX17/4ch-RF-FE` (287 footprints of RX/TX switch-bank
  front-end) and `MR-DOS/MWGEN-G1` (RF clock synthesis, LMX2572/LMX2595 signal generator).

## 6. Accepted corpus inventory (39 boards)

| Board file | Class | Family | Repository | Licence | Tier | Footprints | With courtyard | Coverage | Origin |
|---|---|---|---|---|---|---|---|---|---|
| `AnaviTechnology__anavi-flex__RaspberyPI_Hat.kicad_pcb` | A | anavi-flex | AnaviTechnology/anavi-flex | none | routed-reference | 46 | 39 | 0.848 | existing |
| `google__mozc-devices__mozc-dial__board__main__main.kicad_pcb` | A | mozc-dial | google/mozc-devices | Apache-2.0 | routed-reference | 112 | 107 | 0.955 | existing |
| `KiCad__kicad-source-mirror__demos__royalblue54L_feather__RoyalBlue54L-Feather.kicad_pcb` | A | royalblue54l-feather | KiCad/kicad-source-mirror | GPL-3.0 | routed-reference | 71 | 70 | 0.986 | existing |
| `earthtojake__text-to-cad__models__electronics__blinky__blinky.kicad_pcb` | A | ttc-blinky | earthtojake/text-to-cad | MIT | unrouted | 3 | 3 | 1.000 | existing |
| `earthtojake__text-to-cad__models__electronics__pi_servo_hat__pi_servo_hat.kicad_pcb` | A | ttc-pi-servo-hat | earthtojake/text-to-cad | MIT | unrouted | 23 | 23 | 1.000 | existing |
| `earthtojake__text-to-cad__models__electronics__usb_uart__usb_uart.kicad_pcb` | A | ttc-usb-uart | earthtojake/text-to-cad | MIT | unrouted | 13 | 13 | 1.000 | existing |
| `nzevh__barebones__hardware__motherboard__barebones.kicad_pcb` | B | barebones-motherboard | nzevh/barebones | CERN-OHL-S-2.0 | routed-reference | 1058 | 1044 | 0.987 | existing |
| `Daxxn__BenchyReloaded__BenchyMotherBoard-PCB.kicad_pcb` | B | benchy-motherboard | Daxxn/BenchyReloaded | AGPL-3.0 | unrouted | 980 | 970 | 0.990 | existing |
| `Daxxn__BenchyReloaded__MotherBoard__BenchyMotherBoard-AM625__BenchyMotherBoard-AM625.kicad_pcb` | B | benchy-motherboard | Daxxn/BenchyReloaded | AGPL-3.0 | unrouted | 1054 | 1052 | 0.998 | existing |
| `Daxxn__BenchyReloaded__MotherBoard__BenchyMotherBoard-PI__BenchyMotherBoard-PI.kicad_pcb` | B | benchy-motherboard | Daxxn/BenchyReloaded | AGPL-3.0 | unrouted | 612 | 612 | 1.000 | existing |
| `c4puter__motherboard__motherboard-stable.kicad_pcb` | B | c4puter-motherboard | c4puter/motherboard | CC0-1.0 | routed-reference | 609 | 542 | 0.890 | existing |
| `c4puter__motherboard__motherboard.kicad_pcb` | B | c4puter-motherboard | c4puter/motherboard | CC0-1.0 | routed-reference | 609 | 542 | 0.890 | existing |
| `KiCad__kicad-source-mirror__demos__cm5_minima__CM5_MINIMA_3.kicad_pcb` | B | cm5-minima | KiCad/kicad-source-mirror | GPL-3.0 | routed-reference | 112 | 73 | 0.652 | existing |
| `KiCad__kicad-source-mirror__demos__video__video.kicad_pcb` | B | video | KiCad/kicad-source-mirror | GPL-3.0 | routed-reference | 189 | 187 | 0.989 | existing |
| `KiCad__kicad-source-mirror__vme-wren.kicad_pcb` | B | vme-wren | KiCad/kicad-source-mirror | GPL-3.0 | routed-reference | 1508 | 1469 | 0.974 | existing |
| `nzevh__barebones__hardware__battery__battery-backups__battery-2026-07-03_124623__battery.kicad_pcb` | C | barebones-battery | nzevh/barebones | CERN-OHL-S-2.0 | unrouted | 49 | 37 | 0.755 | existing |
| `nzevh__barebones__hardware__battery__battery.kicad_pcb` | C | barebones-battery | nzevh/barebones | CERN-OHL-S-2.0 | routed-reference | 47 | 35 | 0.745 | existing |
| `Neumi__ethersweep__electronic_design__production__ethersweep405__ethersweep.kicad_pcb` | C | ethersweep | Neumi/ethersweep | MIT | routed-reference | 110 | 109 | 0.991 | new |
| `opulo-inc__lumenpnp__src__PCB__mobo__mobo.kicad_pcb` | C | lumenpnp-mobo | opulo-inc/lumenpnp | NOASSERTION | routed-reference | 399 | 359 | 0.900 | existing |
| `FunDeckHermit__2026-NURDspace-PPS__2026-NURDspace-PPS.kicad_pcb` | C | nurdspace-pps | FunDeckHermit/2026-NURDspace-PPS | MIT | unrouted | 122 | 121 | 0.992 | new |
| `StuckAtPrototype__Racer__hardware__racer__racer.kicad_pcb` | C | racer | StuckAtPrototype/Racer | Apache-2.0 | routed-reference | 83 | 73 | 0.880 | existing |
| `Twisted-Fields__rp2040-motor-controller__RP2040_base__RP2040_base.kicad_pcb` | C | rp2040-motor-controller | Twisted-Fields/rp2040-motor-controller | CERN-OHL-P-2.0 | routed-reference | 325 | 314 | 0.966 | new |
| `earthtojake__text-to-cad__models__electronics__servo_power__servo_power.kicad_pcb` | C | ttc-servo-power | earthtojake/text-to-cad | MIT | unrouted | 17 | 17 | 1.000 | existing |
| `JohnnyGOX17__4ch-RF-FE__4ch_RF_FE_KiCad__4ch_RF_FE_KiCad.kicad_pcb` | D | 4ch-rf-fe | JohnnyGOX17/4ch-RF-FE | MIT | routed-reference | 287 | 282 | 0.983 | new |
| `wntrblm__castor_and_pollux__hardware__mainboard__mainboard.kicad_pcb` | D | castor-pollux | wntrblm/castor_and_pollux | CERN-OHL-P-2.0 | routed-reference | 235 | 191 | 0.813 | new |
| `freeDSP__freeDSP-aurora__AddOnB.kicad_pcb` | D | freedsp-addonb | freeDSP/freeDSP-aurora | CC-BY-SA-4.0 | routed-reference | 138 | 115 | 0.833 | existing |
| `freeDSP__freeDSP-aurora__freeDSP-aurora.kicad_pcb` | D | freedsp-aurora | freeDSP/freeDSP-aurora | CC-BY-SA-4.0 | routed-reference | 506 | 492 | 0.972 | existing |
| `glasgowEmbedded__glasgow__hardware__boards__glasgow__revD0__glasgow.kicad_pcb` | D | glasgow | glasgowEmbedded/glasgow | 0BSD | routed-reference | 722 | 720 | 0.997 | existing |
| `glasgowEmbedded__glasgow__hardware__boards__glasgow__revD1__glasgow.kicad_pcb` | D | glasgow | glasgowEmbedded/glasgow | 0BSD | routed-reference | 782 | 780 | 0.997 | existing |
| `MR-DOS__MWGEN-G1__MWGEN-G1.kicad_pcb` | D | mwgen-g1 | MR-DOS/MWGEN-G1 | GPL-3.0 | routed-reference | 373 | 373 | 1.000 | new |
| `Daxxn__BenchyReloaded__FrontPanel__BenchyFrontPanel__BenchyFrontPanel.kicad_pcb` | E | benchy-frontpanel | Daxxn/BenchyReloaded | AGPL-3.0 | unrouted | 174 | 173 | 0.994 | existing |
| `opulo-inc__feeder__src__PCB__feeder-mobo-ott__feeder-mobo-ott.kicad_pcb` | E | lumenpnp-feeder-mobo | opulo-inc/feeder | CERN-OHL-W-2.0 | routed-reference | 86 | 78 | 0.907 | new |
| `opulo-inc__lumenpnp__src__PCB__ftp__ftp0402__ftp0402.kicad_pcb` | E | lumenpnp-ftp0402 | opulo-inc/lumenpnp | NOASSERTION | unrouted | 90 | 88 | 0.978 | existing |
| `reform__reform__reform2-keyboard-pcb__reform2-keyboard.kicad_pcb` | E | reform2-keyboard | reform/reform | CERN-OHL-S-2.0 | routed-reference | 383 | 298 | 0.778 | new |
| `reform__reform__reform2-trackball-pcb__reform2-trackball.kicad_pcb` | E | reform2-trackball | reform/reform | CERN-OHL-S-2.0 | routed-reference | 47 | 40 | 0.851 | new |
| `system76__launch__launch-lite.kicad_pcb` | E | system76-launch | system76/launch | GPL-3.0 | routed-reference | 225 | 154 | 0.684 | existing |
| `system76__launch__launch.kicad_pcb` | E | system76-launch | system76/launch | GPL-3.0 | routed-reference | 385 | 300 | 0.779 | existing |
| `KiCad__kicad-source-mirror__qa__data__pcbnew__issue21482__issue21482.kicad_pcb` | qa | issue21482 | KiCad/kicad-source-mirror | GPL-3.0 | routed-reference | 11 | 11 | 1.000 | existing |
| `KiCad__kicad-source-mirror__qa__data__pcbnew__pns_regressions__boards__video-v10.kicad_pcb` | qa | video | KiCad/kicad-source-mirror | GPL-3.0 | routed-reference | 189 | 187 | 0.989 | existing |

Tiers: `routed-reference` 28 boards, `unrouted` 11 boards.

Content hashes (SHA-256 of each board file; content-hash dedupe removed 0 duplicates):

```
88fac987d683e356022a8783fa05915a9042fed82230858667a673f0012c4570  AnaviTechnology__anavi-flex__RaspberyPI_Hat.kicad_pcb
aed9cc0c066c77889d9e4b663085f6070509b12edcb56544a833242df8928803  Daxxn__BenchyReloaded__BenchyMotherBoard-PCB.kicad_pcb
afb85ef4011f22632ccf8910c368ee243dffb6ed3f35c47a1b3ab87deebcd50a  Daxxn__BenchyReloaded__FrontPanel__BenchyFrontPanel__BenchyFrontPanel.kicad_pcb
1f9d40f5a84364432d0e279d7e96ae028d59d590482123392bd0fe381fc1cd79  Daxxn__BenchyReloaded__MotherBoard__BenchyMotherBoard-AM625__BenchyMotherBoard-AM625.kicad_pcb
edf666b073b1c7a6cb6c0f939695c3ef6b9d84d2ac31f9257f9c75073df807a1  Daxxn__BenchyReloaded__MotherBoard__BenchyMotherBoard-PI__BenchyMotherBoard-PI.kicad_pcb
7cd8e45d6a811dce9cb44dc0291d4a08cae9e685b1d7f94f412605931b7fb5c9  FunDeckHermit__2026-NURDspace-PPS__2026-NURDspace-PPS.kicad_pcb
91f7467843ca6dd9d7e5c7def4f4387a3c6ee676add457e1e6b4ca4f735115bd  JohnnyGOX17__4ch-RF-FE__4ch_RF_FE_KiCad__4ch_RF_FE_KiCad.kicad_pcb
123e209e6245cbcc344c1c70b425dcb44a12cd0a2d05f00a39d3f2e7ff307ffa  KiCad__kicad-source-mirror__demos__cm5_minima__CM5_MINIMA_3.kicad_pcb
535dbe212f43a8bab12b23277e176a94ac9694177258af2981c0e7b08e4b7252  KiCad__kicad-source-mirror__demos__royalblue54L_feather__RoyalBlue54L-Feather.kicad_pcb
f620675158ddd5c61e5ce9e15f4c92b230ae1df1cbcec6c502b8ce266e4007ea  KiCad__kicad-source-mirror__demos__video__video.kicad_pcb
e6e3f1ccfe583b36c93b831a4cbddfb7d6dd21a02693f5f99b12ac171c935344  KiCad__kicad-source-mirror__qa__data__pcbnew__issue21482__issue21482.kicad_pcb
a9d1e5a33b07875dd4dbd16691ced428bcef7f481ac91b3afb56d7187c82b4be  KiCad__kicad-source-mirror__qa__data__pcbnew__pns_regressions__boards__video-v10.kicad_pcb
f36c0202a51817ed929cee3538bd601e7b268ad2df4d998a7564fcd60cee0eea  KiCad__kicad-source-mirror__vme-wren.kicad_pcb
acc1e240f99f59e68d698c19bd01eb6c6f736bcfea63a6b6dfdc7fb884a96299  MR-DOS__MWGEN-G1__MWGEN-G1.kicad_pcb
bb12b0bfddf261134ebdd297b64b4cc4331214b197b4b371e86f7c11d8090362  Neumi__ethersweep__electronic_design__production__ethersweep405__ethersweep.kicad_pcb
ad2878b6e06bdb6e53990bcfc0bf30c91e7bd89516b8328599d4ee54d61cc22c  StuckAtPrototype__Racer__hardware__racer__racer.kicad_pcb
1519c06cbc3cc8db5c31665fa763b5affd60bde538a868fcc6fa95166dd3f563  Twisted-Fields__rp2040-motor-controller__RP2040_base__RP2040_base.kicad_pcb
0f12743bc2b1812408eaf39edbaa54c70bd12ebb6f244a312f2b0ef4a4076d41  c4puter__motherboard__motherboard-stable.kicad_pcb
0e24751979748e72be18247ce8fe2147f875f9c53b33695d26dd6e6dc6dad6c7  c4puter__motherboard__motherboard.kicad_pcb
05049ba74468f633432419580735a20f14905b6c58bc07ee0ad2349b4117f701  earthtojake__text-to-cad__models__electronics__blinky__blinky.kicad_pcb
acdf429b8a43f5d30179448964a0817dcf87f83388ee7b98b0528c78db9b34a2  earthtojake__text-to-cad__models__electronics__pi_servo_hat__pi_servo_hat.kicad_pcb
f3d24ba0e166d58320741492e87c98988f118088a04d0b4fb55894172e99dc76  earthtojake__text-to-cad__models__electronics__servo_power__servo_power.kicad_pcb
ea978f9a7114f9c8d64c0a23e0f2d0ba517ed08cacecc2175a31710f72179b72  earthtojake__text-to-cad__models__electronics__usb_uart__usb_uart.kicad_pcb
937be22101b080f253e6bd1313f0d52423e70da00f91dc5fa221feaaede657e2  freeDSP__freeDSP-aurora__AddOnB.kicad_pcb
14c6859745a712e793a12349b76a9228d53597fbaf29117569119c7c8213ce78  freeDSP__freeDSP-aurora__freeDSP-aurora.kicad_pcb
90dc5fa3ceca611aa44cc2a247a70fff7ec593a07b6fd33f5df34355e0c2e1c2  glasgowEmbedded__glasgow__hardware__boards__glasgow__revD0__glasgow.kicad_pcb
f7dbdc27da4b32462d983d23b45b5c057f2a1cee0fc35c2cf1eac166f7793737  glasgowEmbedded__glasgow__hardware__boards__glasgow__revD1__glasgow.kicad_pcb
32b8187d38d51aed7d1e80ae00de75e6ccc6fd85a3b9152abf700e7e0a9ba5fc  google__mozc-devices__mozc-dial__board__main__main.kicad_pcb
6a4890a0c3d6133330e7c5c8e9fb52b047cdfa57ebb3515f9f6dbff340252fd8  nzevh__barebones__hardware__battery__battery-backups__battery-2026-07-03_124623__battery.kicad_pcb
2c3be1ffd665ec2ac8a2fca674ba6961c1eb8a599386a9384b99d42c0c16acd5  nzevh__barebones__hardware__battery__battery.kicad_pcb
09acc1aa1c3031145ea5b7a178ddc1eb31b8bceef17bc82a4717b16ffe739d4e  nzevh__barebones__hardware__motherboard__barebones.kicad_pcb
e27ce0077ae9cb7db4375ae202dd07ba41bc8f9e605ab6e8bb39d707c90f9d55  opulo-inc__feeder__src__PCB__feeder-mobo-ott__feeder-mobo-ott.kicad_pcb
da429d178f1776db249725c261c3b2161e8e4bdf399b79d508d8e4837752d831  opulo-inc__lumenpnp__src__PCB__ftp__ftp0402__ftp0402.kicad_pcb
15f5f03ede22de79fd4db057af0d0afdf195f9bc60b6ae61b4d87d2a76d5aeda  opulo-inc__lumenpnp__src__PCB__mobo__mobo.kicad_pcb
b2606cfc6d90d53e51318a5854a7629c46f526a8a6d469f8841cc20c6825a009  reform__reform__reform2-keyboard-pcb__reform2-keyboard.kicad_pcb
309986e10b4b464ef7c73741d7ac6e95c6d260cacc48f658c02cca2b28a9e976  reform__reform__reform2-trackball-pcb__reform2-trackball.kicad_pcb
ffbcbb107022d445d655eb8803bded0ea1a4b45363667ffc133d1bb26bbeb741  system76__launch__launch-lite.kicad_pcb
2cae4fa3fbef3cf582acf23d441047c9caf4d336be3b1215ba2061f6eb6f80ba  system76__launch__launch.kicad_pcb
49e0eb1777957893d979ef459ae66b82a840c2bd8bf51231e20c14193c4ddb24  wntrblm__castor_and_pollux__hardware__mainboard__mainboard.kicad_pcb
```

## 7. Licence and provenance summary by repository (20 repositories)

| Repository | Host | Commit | Licence | Licence note | Accepted boards |
|---|---|---|---|---|---|
| AnaviTechnology/anavi-flex | github.com | `a45cac00d6e23291e0c8fde86638d546657a890f` | none | — | 1 |
| c4puter/motherboard | github.com | `092f32317de2abf190503bb090af7d59ca3b94f2` | CC0-1.0 | — | 2 |
| Daxxn/BenchyReloaded | github.com | `8a61394de04bbc72d819138672c613d46e26aa9a` | AGPL-3.0 | — | 4 |
| earthtojake/text-to-cad | github.com | `5ee29e3b846ac38c213a012f77926c92edc8de8a` | MIT | — | 4 |
| freeDSP/freeDSP-aurora | github.com | `15c3e18da4cf1320a9ea7cdb4968581ddda0b827` | CC-BY-SA-4.0 | — | 2 |
| FunDeckHermit/2026-NURDspace-PPS | github.com | `e18015204b91a7686584981e58fd6e7fdccae4cb` | MIT | — | 1 |
| glasgowEmbedded/glasgow | github.com | `fdc81853ce259713aa9d3997c08b2e803e32f0e7` | 0BSD | — | 2 |
| google/mozc-devices | github.com | `e6a233680ee1967bfaa0eadfe9b931ee4b22ab6d` | Apache-2.0 | — | 1 |
| JohnnyGOX17/4ch-RF-FE | github.com | `e69f06d569a078e92df3398e9315fc2b1c2cf1c1` | MIT | — | 1 |
| KiCad/kicad-source-mirror | github.com | `56535244d71ed1dddb33a67337bdd61e3c05a169` | GPL-3.0 | — | 6 |
| MR-DOS/MWGEN-G1 | github.com | `2fc77c9068534ed38f275337907b41942ff4621d` | GPL-3.0 | — | 1 |
| Neumi/ethersweep | github.com | `67f2547e582de59cb77d4b3c2a25c8a6326ed864` | MIT | MIT text plus non-commercial sale clause | 1 |
| nzevh/barebones | github.com | `90c73e0c408ac8d3197a3a504946fa7f56e9ed38` | CERN-OHL-S-2.0 | — | 3 |
| opulo-inc/feeder | github.com | `a343f997e6e4b293793fa61dee4c48958126c93d` | CERN-OHL-W-2.0 | hardware designs per LICENSE item 1 | 1 |
| opulo-inc/lumenpnp | github.com | `64cf68d5b7980f095ef11913065e7f45a1e3e447` | NOASSERTION | — | 2 |
| reform/reform | source.mnt.re | `73c561875a542665881ee8266c7242f327388084` | CERN-OHL-S-2.0 | — | 2 |
| StuckAtPrototype/Racer | github.com | `846dd3e61d09326e859afb4a6e73fecdc2f2f016` | Apache-2.0 | — | 1 |
| system76/launch | github.com | `04dc963adad49b6c8c81e77382fb644e48d4f98b` | GPL-3.0 | — | 2 |
| Twisted-Fields/rp2040-motor-controller | github.com | `d51dc5441ad7371df24abd6f7f8783ccf11461ff` | CERN-OHL-P-2.0 | — | 1 |
| wntrblm/castor_and_pollux | github.com | `652b28c950ed04ca41f0d8aa98d9b1be2f310f76` | CERN-OHL-P-2.0 | hardware designs per LICENSE.md item 3 | 1 |

Notes:

- `AnaviTechnology/anavi-flex`: the manifest records licence `none` — no licence file was detected at collection (board from the earlier corpus batch).
- `opulo-inc/lumenpnp`: the manifest records `NOASSERTION`. The repository LICENSE states
  the hardware designs under `./pnp/cad` and `./pnp/pcb` are CERN-OHL-W v2 (item 1),
  while the accepted boards sit under `src/PCB/`; recorded as `NOASSERTION` with this note.
- `Neumi/ethersweep`: MIT text plus a non-commercial sale clause (see section 5).
  `reform/reform` is hosted at source.mnt.re (not GitHub).
- All board files stay outside the repository and are not redistributed; licences are recorded for attribution only.

## 8. Conversion and verification notes

- 39 accepted boards: 35 upgraded to the current file format with headless
  kicad-cli 10.0.6 `pcb upgrade` (status ok, zero topology changes);
  4 `earthtojake/text-to-cad` boards (file version 20260901, generator 10.99 —
  newer than the converter) failed to upgrade and are kept as-is in `boards/` only.
- 8 boards emitted the legacy-zone-fill warning during upgrade:
  c4puter ×2, freeDSP ×2, reform ×2 (keyboard, trackball), 4ch-RF-FE, anavi-flex.
  Placement evaluation reads courtyards and the outline, which are unaffected; copper
  length or DRC measurements on these boards must re-verify the fills.
- c4puter ×2 (`motherboard`, `motherboard-stable`) each needed 31 quoted net names in the
  upgraded file (name quoting only).
- All 9 new boards converted with zero footprint / courtyard / segment / via / zone changes;
  `boards-current/` holds 35 `.kicad_pcb` + 35 `.kicad_prl` pairs.
- **Verification scope**: courtyard coverage is computed by the corpus's own script
  `measure_usability.py` from footprint courtyard primitives — it is not a KiCad DRC
  result. The format upgrade used headless kicad-cli; **no GUI verification in KiCad was
  performed**.

## 9. Rejected candidates

31 board files were rejected by the same gate, all for courtyard coverage below 0.60:
17 at 0.000 (14 with footprints, plus 3 boards with no footprints at all), 1 at 0.002,
4 at 0.005–0.012, 2 at 0.018, 2 at 0.035–0.042, and one each at 0.375, 0.410, 0.436,
0.476 and 0.514. Representative rejections (footprints / with courtyard / coverage):

- KiCad `VCU118_REV2-0` — 2079 / 0 / 0.000.
- `azonenberg/starshipraider` maxwell-main — 997 / 0 / 0.000.
- `greatscottgadgets/hackrf` hackrf-one — 437 / 1 / 0.002.
- `OLIMEX/OLINUXINO` A64-OlinuXino_Rev_H — 459 / 4 / 0.009.
- `nasa-jpl/open-source-rover` Control_Board — 148 / 76 / 0.514.

Repository-level exclusions recorded in the collection report:

- `loxodes/vna`: modern breakouts pass coverage (0.91 / 0.95) but the repository declares
  no licence at root (only vendored-library licences) — left out.
- `odriverobotics/ODriveHardware`, `myriadrf/LimeSDR-Mini`: not KiCad (Altium). `greatscottgadgets/greatfet-hardware`, `eez-open/psu-hw`, `myriadrf/LimeRFE`: all boards below 0.60.
- `Nuand/bladeRF`, `ttrftech/NanoVNA`, `hugen79/NanoVNA-H`, `opulo-inc/paste-extruder`,
  `clockworkpi/uConsole`, `BastardKB/Charybdis`, `BastardKB/Skeletyl`: no KiCad board
  sources in the tree.
- `vedderb/bldc-hardware`: `design/BLDC_4.kicad_pcb` has courtyard coverage 0.01 (127
  footprints, pre-6 format with no courtyards) — below the gate.
- `Pine64/PinePhone-Keyboard`: repository not found (public) at collection time.
- Verified spares not taken: `FrameworkComputer/ExpansionCards`, the remaining
  `wntrblm/castor_and_pollux` PCBs and the remaining `reform/reform` PCBs.

Content-hash dedupe: 0 duplicate board files removed.

## 10. Corpus layout

Paths below are relative to the corpus root, which lives outside this repository:

```
boards/                  raw board files, named <owner>__<repo>__<source path with '/' → '__'>
boards-current/          converted copies (35 .kicad_pcb + 35 .kicad_prl pairs)
manifest.json            repositories and boards, with commit, licence, source path and commit-pinned URL
manifest-kicad9.json     manifest of the earlier corpus batch
usability.json           per-board usability measurements (footprints, courtyards, nets, segments, vias, zones)
testset.json             accepted / rejected sets with courtyard coverage, tier and sha256
class-labels.json        per-board class, family and rationale
conversion.json          format-upgrade status, warnings and topology changes per board
collection-report.md     report of the 2026-12-19 collection
add_to_corpus.py         store candidate board files into boards/ and append provenance to manifest.json
measure_usability.py     parse boards and write usability.json
convert_to_current.py    upgrade boards into boards-current/ with kicad-cli
curate_testset.py        apply the admission gate and write testset.json
```

