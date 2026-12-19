# KiCad Design Rule Check (DRC) Guide

This guide explains how the KiCad MCP Server interacts with KiCad's Design Rule
Check and with board design rules.

The server does **not** implement its own DRC engine. DRC is always run by KiCad;
the server can run KiCad's DRC checker headlessly and can read/write the rule
files KiCad uses.

## How DRC Runs

`run_drc_check` resolves the project's board and runs KiCad's headless CLI:

```
kicad-cli pcb drc <board> --format json --output <report>
```

No running KiCad instance and no IPC connection are needed. The JSON report is
parsed and the violations are returned to the assistant as structured data, so
the model can read them and act on them directly. The tool is read-only by
default: `refill_zones` refills zones in memory only, and the one explicit
exception is `persist_refill=True` (KiCad 10+), which writes the refilled board
back to disk.

## Running a DRC Check

Ask the assistant:

```
Run a DRC check on my project at /path/to/your/project.kicad_pro
```

`run_drc_check` resolves the board from the project (a `.kicad_pcb` path is also
accepted) and returns the violation report.

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `project_path` | — | `.kicad_pro`, or any file inside the project |
| `severity` | `"default"` | `"default"` (errors + warnings), `"all"` (also excluded), `"error"` (errors only), `"warning"` (warnings only) |
| `schematic_parity` | `false` | Compare the board against the schematic (`--schematic-parity`) |
| `all_track_errors` | `false` | Report every error per track instead of only the first (`--all-track-errors`) |
| `refill_zones` | `false` | Refill copper zones in memory before checking (`--refill-zones`); requires KiCad 10 or later |
| `persist_refill` | `false` | Refill copper zones and write the refilled board back to disk (`--refill-zones` + `--save-board`); implies `refill_zones` and requires KiCad 10 or later. An older CLI returns a structured error instead of silently skipping the write |

## Reading the Results

A successful run returns `success: true`, the violation counts
(`violation_count`, `error_count`, `warning_count`, `exclusion_count`), the
report metadata (`kicad_version`, `source`, `coordinate_units`), the
`board_written` / `refill_applied` flags (whether this call actually wrote the
board and whether the CLI refilled zones; both `false` by default), and the
`violations` list. Each violation has:

- `type` — rule name (e.g. `clearance`, `track_width`)
- `severity` — `error` or `warning`
- `excluded` — whether the marker is excluded, plus its `comment`
- `description` — human-readable explanation
- `category` — which report bucket it came from: `violations`,
  `unconnected_items`, or `schematic_parity`
- `layer` — board layer, when the rule applies to one
- `pos` — the marker location as a raw `{x, y}` object in `coordinate_units`
  (mm), or `None` when the report omits it; it is the fallback location when
  `items` is empty
- `items` — the involved objects, each with `description`, `uuid`, and `x`/`y`
  in `coordinate_units` (mm) when the report provides item positions (`None`
  otherwise)

Excluded violations are counted separately and do not inflate `error_count` or
`warning_count`. Use the item coordinates and UUIDs to locate each issue on the
board, fix it, then call `run_drc_check` again until no live errors remain.

The rule types you will see map to common causes:

| Category | Typical cause |
|----------|---------------|
| Clearance | Items are too close together |
| Track Width | Traces are narrower than the design rules allow |
| Annular Ring | Via rings are too small |
| Drill Size | Holes are too small |
| Silkscreen | Silkscreen overlaps pads or other silkscreen |
| Courtyard | Component courtyards overlap |

## Design-Rule Tools

The server can read and edit the rules KiCad stores in the project:

| Tool | What it does | File it writes |
|------|--------------|----------------|
| `get_effective_design_rules` | Returns `design_rules` (board minimums), `net_classes`, and `custom_rules` — each rule lists every `constraints` entry it declares (`type` plus `min`/`max`/`opt`/`args`) | reads `.kicad_pro` and `.kicad_dru` |
| `set_design_rules` | Updates board-level minimums (clearance, track width, via/drill sizes, …) | `.kicad_pro` (`board.design_settings.rules`) |
| `set_net_class_rules` | Creates or updates a net class's working values | `.kicad_pro` (`net_settings.classes`) |
| `assign_nets_to_class` | Adds nets to a net class (moving them if already assigned elsewhere) | `.kicad_pro` |
| `remove_nets_from_class` | Removes nets from a class, reverting them to Default | `.kicad_pro` |
| `delete_net_class` | Deletes a net class and its assignments (Default cannot be deleted) | `.kicad_pro` |
| `add_custom_rule` | Appends a conditional rule (condition + single constraint + severity) | `.kicad_dru` |
| `del_custom_rule` | Removes a conditional rule by name | `.kicad_dru` |

Rules are checked in three layers during DRC: board-level minimums, per-net-class
values, and conditional custom rules. Violating any layer is a DRC error.

### Backups

When a rule write overwrites an existing file, the previous contents are copied
to `<file>.bak` and the tool response includes its path as `backup_path`. The
first time a `.kicad_dru` is created there is no previous file to copy, so
`backup_path` is `null`. There is no restore tool; roll back by copying the
`.bak` file over the edited one.

Changes to `.kicad_pro` take effect after reopening the project in KiCad; the
tool response includes a `warning` saying so.

## Troubleshooting

### `run_drc_check` returns an error

- **`Project not found`** — the path passed to the tool does not exist. Use the
  absolute path to a `.kicad_pro` file.
- **`PCB file not found in project`** — no matching `.kicad_pcb` was found next
  to the project file.
- **KiCad CLI not found** — install KiCad and make sure `kicad-cli` is on
  `PATH`, or set `KICAD_APP_PATH` to the KiCad install root. DRC runs through
  the standalone CLI, not a running KiCad window.
- **`kicad-cli pcb drc failed (exit N)`** — the CLI exited nonzero, which
  signals a real failure (a board with violations still exits 0). The error
  text carries the CLI's stderr.
- **`refill_zones requires KiCad 10 or later`** — `--refill-zones` does not
  exist in the 9.x CLI; upgrade KiCad or run without `refill_zones`.
  `persist_refill=True` needs the same version and reports
  `persist_refill requires KiCad 10 or later` instead, rather than silently
  skipping the board write.

### Rule changes do not show up

Reopen the project in KiCad. The tools edit the files on disk; an already-open
KiCad window keeps the values it loaded until the project is reloaded.