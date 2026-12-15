# KiCad Design Rule Check (DRC) Guide

This guide explains how the KiCad MCP Server interacts with KiCad's Design Rule
Check and with board design rules.

The server does **not** implement its own DRC engine. DRC is always run by KiCad;
the server can open KiCad's DRC dialog and can read/write the rule files KiCad
uses.

## How DRC Runs

`run_drc_check` takes a project path, confirms the project has a PCB file, and
connects to a running KiCad over kipy IPC. It then asks KiCad to open the DRC
dialog:

```
run_action("pcbnew.DRCTool.runDRC")
```

The tool returns `{"success": true, "pcb_file": ...}` once the dialog is open (or
`{"success": false, "error": ...}` if the project/board is missing or KiCad is
unreachable). It does **not** return violations: the results are listed in
KiCad's dialog and you read them there. Nothing is saved between runs, and there
is no comparison against previous runs.

`kicad-cli` is not involved.

## Running a DRC Check

With the project open in KiCad, ask the assistant:

```
Run a DRC check on my project at /path/to/your/project.kicad_pro
```

The tool opens KiCad's Design Rules Checker dialog. Click **Run DRC** there if
KiCad has not started the check automatically, then review the violation list.

## Reading the Results

The dialog groups violations by rule type — for example:

| Category | Typical cause |
|----------|---------------|
| Clearance | Items are too close together |
| Track Width | Traces are narrower than the design rules allow |
| Annular Ring | Via rings are too small |
| Drill Size | Holes are too small |
| Silkscreen | Silkscreen overlaps pads or other silkscreen |
| Courtyard | Component courtyards overlap |

Selecting a violation in the dialog cross-probes to its location on the board.
Fix the issue in KiCad, then open the DRC dialog again to re-check. Because the
tool only triggers the dialog, re-running it reopens/re-runs the check in KiCad
rather than returning a fresh report to the assistant.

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
- **`KiCad connection failed` / `No board is currently open in KiCad`** — start
  KiCad and open the board before running the tool; DRC runs through the running
  KiCad instance, not a standalone engine.

### Rule changes do not show up

Reopen the project in KiCad. The tools edit the files on disk; an already-open
KiCad window keeps the values it loaded until the project is reloaded.