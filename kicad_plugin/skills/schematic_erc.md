---
name: schematic-erc
priority: 45
description: "Run headless Electrical Rules Check (ERC) on a schematic and triage the violations"
tools: [run_erc]
---
# Schematic ERC workflow

Run **run_erc(schematic_path, severity="default")** on a wired schematic to
find electrical rule violations before moving to the PCB.

## Preconditions
- `schematic_path` must be an existing `.kicad_sch` file inside the
  PathValidator roots.
- The schematic should already be wired (symbols placed, pins connected or
  explicitly marked with `add_no_connect`); ERC reports what is still open.
- `run_erc` shells out to `kicad-cli sch erc --format json` (headless).  If
  `kicad-cli` is not available it returns `{"success": False, "error": ...}`
  instead of raising.
- `severity` selects the check set: `"default"` | `"all"` | `"error"` |
  `"warning"`.

## Order of operations
1. Finish the schematic edit (place symbols, connect pins, add labels /
   no-connect flags), then call **run_erc**.
2. Read the result: `success`, `violation_count`, `error_count`,
   `warning_count`, `exclusion_count`, `violations` (each entry has `type`,
   `severity`, `description`, `sheet`, and `items` with `description`, `x`,
   `y`, `uuid`), `kicad_version`, `source`, `coordinate_units`.
3. Fix the `error` violations first, grouping by `sheet` and `type`:
   connect missing pins/wires, add `add_no_connect` for intentionally
   unused pins, resolve pin/label conflicts on the symbol or wire side.
4. Re-run **run_erc** after the fix; repeat steps 2–4 until `error_count`
   is 0.
5. Clean up `warning` violations as needed (re-run with a narrower
   `severity` such as `"error"` to confirm no hard errors remain).

ERC is schematic-side only; check the board separately with
**run_drc_check**.
