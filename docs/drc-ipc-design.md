# DRC IPC Integration & FreeRouting Constraint Design

> **Status: superseded.** The IPC dialog trigger described here was replaced by headless
> `kicad-cli pcb drc` (issue #437): `run_drc_check` now returns structured violations without
> a GUI or IPC connection. This document is preserved as historical design context; its
> description of the implementation no longer applies.

> **Status: ✅ Implemented — Phase 1 rule tools, 0.3 tests, 3.1 (backup snapshots), 3.3 (docs).**
> **Not implemented: 0.1/0.2 DRC result readback (only the dialog trigger exists),
> 2.1 wiring, 2.2, 2.3 (checkbox missing), 3.2 (violation history).**
> See [Implementation Notes](#implementation-notes).

## Background

DRC runs over kipy IPC today, but only as a dialog trigger:

- **`kicad-cli pcb drc`** was the legacy CLI approach — it required KiCad CLI installed,
  worked only on saved files, and was incompatible with live-plugin workflows.
  **That path has been removed** in favor of IPC; no CLI DRC module remains in the codebase.
- **kipy IPC** (`kcaa/tools/kipy_tools.py`): connects to running KiCad for save/reload and
  can trigger KiCad actions. `run_drc_check` uses it to open the DRC dialog
  (`kcaa/utils/ipc_drc.py`); violations are shown in that dialog and are not read back
  into the tool response.

FreeRouting (`kicad_plugin/autorouter.py`) exports `SpecctraDSN` → routes → imports `SpecctraSES`.
Its runner accepts a design-rule clearance flag (`-dr`, `autorouter.py:228-231`), but the only
call site (`kicad_plugin/ui/panel.py:3669`, `start_freerouting_thread(...)`) does not pass
`clearance_mm`, so routing uses the DSN-embedded clearance; the panel only turns the current
rules into a hint line (`panel.py:3492-3530`).

This document specifies a two-pronged design:
- **A**: Trigger DRC via IPC and surface the results in the tool response — currently only
  the trigger half exists.
- **B**: Pipe board constraints into FreeRouting and validate results post-route — not wired.

---

## Design Goals

1. Both plugin (`kicad_plugin/`) and standalone MCP server use kipy IPC for DRC
   execution — no `kicad-cli` fallback anywhere.
2. Board design rules (constraints, custom rules) are readable/writable through
   file parsing, with typed Python wrappers in `pcb_design_rules.py`. When kipy's
   `board_rules` proto wrappers mature, this can be migrated to IPC.
3. FreeRouting receives relevant constraint values before routing, and results are
   DRC-validated automatically. *(Goal — not wired yet, see Phase 2.)*
4. All new tools follow the existing registration pattern (`register_*_tools(mcp)`).

---

## Architecture (as implemented)

```
┌──────────────────────────────────────────────────────────────────┐
│                MCP Tools (kcaa/tools/drc_tools.py)               │
│                                                                  │
│  run_drc_check() ─── triggers the KiCad DRC dialog (kipy)        │
│  get_effective_design_rules() ─── reads rules/netclasses/custom  │
│  set_design_rules() ─── updates .kicad_pro                       │
│  set_net_class_rules()/assign_nets_to_class()/… ── .kicad_pro    │
│  add_custom_rule()/del_custom_rule() ─── writes .kicad_dru       │
└───────────────────────────────┬──────────────────────────────────┘
                                │
              ┌─────────────────┴─────────────────┐
              ▼                                   ▼
│  kipy IPC               │    │  File parsing (sexpdata /    │
│                         │    │  json)                       │
│  run_action(            │    │                              │
│    "pcbnew.DRCTool.     │    │  pcb_design_rules.py:        │
│     runDRC")            │    │    rules/net classes from    │
│                         │    │    .kicad_pro, custom rules  │
│  Opens the DRC dialog;  │    │    from .kicad_dru           │
│  KiCad shows violations │    │  net_settings.py: net        │
│  in that dialog. The    │    │    classes in .kicad_pro     │
│  response carries only  │    │  -> no KiCad process needed  │
│  {"success", "pcb_file"}│    │  -> .bak on overwrite only   │
│                         │    │    (not on first create)     │
│  Requires: KiCad running│    │                              │
└─────────────────────────┘    └──────────────────────────────┘
```

**Rationale for the dual-path approach**:

- **DRC execution** uses kipy IPC because the DRC dialog lives in the running KiCad
  process. Only the trigger is remote today: violations stay in the dialog
  (`kcaa/utils/ipc_drc.py:13-49`) and are not read back.
- **Design rules** use file parsing because kipy v9.1.0's `board_rules`
  module does not provide full wrapper classes for `GetBoardDesignRules` /
  `UpdateBoardDesignRules` protobuf operations. Reading/writing the rule files
  directly via `sexpdata`/`json` is process-independent and CI-testable.

This replaces the original plan's single-IPC approach (both DRC and design rules
via kipy protobuf) with a pragmatic hybrid that avoids depending on kipy proto
wrappers that don't fully exist yet.

---

## kipy IPC Capabilities (KiCad 10+)

### Available via `kipy.board_rules` (kipy v9.1.0)

**Note**: The following classes exist in the kipy package but the protobuf wire
commands (`GetBoardDesignRules`, `UpdateBoardDesignRules`, `GetCustomRules`,
`SetCustomRules`) do not have full wrapper coverage in the current version.
See [Implementation Notes](#implementation-notes) for the chosen workaround.

| Class | What it provides |
|-------|-----------------|
| `BoardDesignRules` | `constraints`, `predefined_sizes`, `solder_mask_paste`, `teardrops`, `via_protection`, `severities`, `exclusions` |
| `MinimumConstraints` | `min_clearance`, `min_track_width`, `min_via_size`, `min_through_drill`, `min_via_annular_width`, `hole_clearance`, `hole_to_hole_min`, `copper_edge_clearance`, `silk_clearance`, `min_silk_text_height`, `min_silk_text_thickness`, `min_resolved_spokes`, `min_connection_width`, `min_groove_width`, `min_microvia_size`, `min_microvia_drill` |
| `PredefinedSizes` | `tracks[]`, `vias[]`, `diff_pairs[]` — each with width/gap/diameter/drill |
| `SolderMaskPasteDefaults` | `mask_expansion`, `mask_min_width`, `mask_to_copper_clearance`, `paste_margin`, `paste_margin_ratio` |
| `CustomRule` | `name`, `condition` (Lisp DSL), `constraints[]` (`CustomRuleConstraint`), `severity`, `layer_mode` |
| `CustomRuleConstraint` | `type` (40 constraint types), `numeric` (MinOptMax), `disallow`, `zone_connection`, `assertion_expression`, `options` |
| `DrcSeveritySetting` | `rule_type` → `severity` mapping per `DrcErrorType` |
| `DrcExclusion` | `marker` (RuleCheckerMarker) + `comment` |

### Available via `kipy.KiCad.run_action()`

| Action | Effect |
|--------|--------|
| `"pcbnew.DRCTool.runDRC"` | Opens the DRC dialog in the KiCad GUI — the only action `kcaa` uses today (`kcaa/utils/ipc_drc.py:35`) |

The following actions are **not used** by `kcaa` (no call sites; presence/behavior
in kipy is UNVERIFIED): `"pcbnew.InspectionTool.clearMarkers"`,
`"pcbnew.InspectionTool.listUnconnected"`.

### Available via `board` object methods

| Method | Effect |
|--------|--------|
| `board.refill_zones(block=True, max_poll_seconds=…)` | Refills all zones, blocks until complete (uses `RefillZones` proto). Already implemented in `kcaa/tools/pcb_zone_tools.py:480`. |

### kipy Limitations (as of v9.1.0)

| Gap | Why | Resolution |
|-----|-----|------------|
| Cannot read `PCB_MARKER` items | No wrapper class in kipy `_proto_to_object` | Unresolved: `run_drc_check` opens the dialog and returns only `{"success", "pcb_file"}`; the user reads violations in the dialog |
| Design rules proto commands not fully wrapped | `kipy.board_rules` types exist but `GetBoardDesignRules`/`UpdateBoardDesignRules` send path not exposed | Read rules/net classes from `.kicad_pro` (JSON), custom rules from `.kicad_dru` (S-expression) |
| No `refill_zones` via `run_action` | KiCad action toolbar doesn't expose it as a named action | Use kipy's `board.refill_zones()` proto wrapper (already available) |

---

## Task Breakdown

### Phase 0 — Foundation (no user-visible change)

> **Goal**: Build IPC DRC runner and replace the CLI-based `run_drc_check` with it.

- [ ] **0.1 Create `kcaa/utils/ipc_drc.py`** — partially implemented (trigger only)
  - `async def run_drc_via_ipc(pcb_file, ctx) -> dict` (`ipc_drc.py:13`):
    1. Connect via the `_connect()` helper from `kcaa/tools/kipy_tools.py`.
    2. `kicad.run_action("pcbnew.DRCTool.runDRC")` (`ipc_drc.py:35`).
    3. Return `{"success": True, "pcb_file": ...}`; on connection error an
       `{"success": False, "error": ..., "pcb_file": ...}` dict.
  - **Marker readback from this plan is not implemented**: no marker parsing, no
    `violations`, no `violation_categories`.
  - Handles: KiCad not running, no board open.

- [ ] **0.2 Replace `run_drc_check` in `kcaa/tools/drc_tools.py`** — partially implemented
  - `run_drc_check()` (`drc_tools.py:38-59`) resolves the PCB via
    `get_project_files()` and awaits `run_drc_via_ipc(files["pcb"], ctx)` —
    single IPC code path, no CLI dispatch.
  - Returns `{"success": True, "pcb_file": ...}`, or
    `{"success": False, "error": ...}` when the project/PCB is missing or
    KiCad is unreachable.

- [x] **0.3 Write tests for IPC DRC**
  - `tests/unit/tools/test_ipc_drc.py` — tests exist and are CI-safe (all
    connection attempts mocked).

### Phase 1 — Design Rules Read/Write ✅

> **Goal**: LLM can inspect and modify board design rules through typed MCP tools.

- [x] **1.1 Create `kcaa/utils/pcb_design_rules.py`**
  - `get_effective_design_rules_from_file(pcb_file) -> dict` (`:143`):
    unified view of `design_rules` (from `board.design_settings.rules` in the
    owning `.kicad_pro`), `net_classes` (from `net_settings.classes` in the
    same `.kicad_pro`), and `custom_rules` (from the `.kicad_dru` sexp
    section next to the board).
  - `update_design_rules_in_file(pro_file, updates) -> dict` (`:243`):
    partial update of `board.design_settings.rules` in the `.kicad_pro` file;
    takes a `.kicad_pro.bak` backup and reports `updated` + `backup_path`.
  - `get_custom_rules_from_file(pcb_file) -> dict` (`:313`):
    reads the `.kicad_dru` rules as dicts.
  - `add_custom_rule_to_file(pcb_file, ...) -> dict` (`:347`):
    appends one custom rule to the `.kicad_dru` file (creates it with a
    `(version 1)` header when missing). Overwriting an existing `.kicad_dru`
    takes a `.kicad_dru.bak`; the first creation has nothing to back up, so
    `backup_path` is `null`.
  - `remove_custom_rule_from_file(pcb_file, rule_name) -> dict` (`:421`):
    removes a rule from `.kicad_dru`; `.kicad_dru.bak` backup (the file must
    exist for the call to succeed).
  - **Design deviation**: file parsing instead of kipy protobuf, because kipy
    v9.1.0's `board_rules` module does not fully expose
    `GetBoardDesignRules`/`UpdateBoardDesignRules`.

- [x] **1.2 Register MCP tools in `kcaa/tools/drc_tools.py`**
  - `get_effective_design_rules(project_path)` (`:62`): `design_rules`,
    `net_classes`, `custom_rules`.
  - `set_design_rules(project_path, rules)` (`:95`): partial update of the
    `.kicad_pro` design rules; returns `updated` and `backup_path`.
  - `set_net_class_rules` / `assign_nets_to_class` / `remove_nets_from_class` /
    `delete_net_class` (`:117`–`:241`): net-class edits in `.kicad_pro` via
    `kcaa/utils/net_settings.py`.
  - `add_custom_rule(project_path, ...)` (`:244`), `del_custom_rule(...)` (`:286`):
    custom-rule edits in `.kicad_dru`.

- [x] **1.3 Test design rules tools**
  - `tests/unit/tools/test_pcb_design_rules.py` — CI-safe (no KiCad process).

### Phase 2 — FreeRouting Constraint Integration

> **Goal**: FreeRouting respects board design rules, and routed result is automatically DRC-checked.

- [ ] **2.1 Pre-routing constraint extraction** — not wired
  - `kicad_plugin/autorouter.py` already supports a `clearance_mm` parameter
    that adds the `-dr` flag (`autorouter.py:228-231`).
  - The only call site, `start_freerouting_thread(...)` at
    `kicad_plugin/ui/panel.py:3669`, does not pass `clearance_mm`; the panel
    (`panel.py:3492-3530`) reads rules via
    `get_effective_design_rules_from_file` only to build a hint line, not to
    feed the router.

- [ ] **2.2 Post-routing DRC validation** — not implemented
  - `_on_autoroute_done()` (`kicad_plugin/ui/panel.py:3677`) imports the SES
    and saves the board, but no DRC run follows; no call site invokes
    `run_drc_via_ipc` from the plugin. The panel only appends a hint entry
    suggesting the user run DRC (`panel.py:3732-3738`).

- [ ] **2.3 Autoroute constraint UI hint** — partially implemented
  - The constraint summary line exists (`panel.py:3508-3527`: "Board
    constraints: Clearance: … mm, Min Track: … mm, Edge Clearance: … mm").
  - The "Re-run DRC after routing" checkbox does not exist.

- [ ] **2.4 Test FreeRouting integration**
  - Unit test: `test_autoroute_constraint_extraction` — mock kipy, verify `-dr` flag in CLI.
  - Unit test: `test_autoroute_post_drc` — mock run_drc returning violations, verify conversation entry.
  - Integration test: with a real KiCad board (manual) — route, verify DRC results appear in chat.

### Phase 3 — Polish & Rollback

> **Goal**: Safe DRC change tracking and rollback.

- [x] **3.1 DRC rule change rollback**
  - Rule writes snapshot the target file to `<file>.bak` **only when it already
    exists** (`kcaa/utils/atomic_io.py:183` guards the copy with
    `os.path.exists(path)`) and return its path as `backup_path`; when the
    target is created for the first time (e.g. a project without `.kicad_dru`)
    there is nothing to back up and `backup_path` is `null`
    (`atomic_io.py:228` returns `bak_path if backed_up else None`).
  - Targets: `.kicad_pro` for board rules (`pcb_design_rules.py`) and net
    classes (`kcaa/utils/net_settings.py`); `.kicad_dru` for custom rules.
  - No restore tool is registered: rolling back means copying the `.bak` file back
    manually.

- [ ] **3.2 DRC violation history integration** — not implemented
  - `run_drc_check` opens the DRC dialog in KiCad via kipy
    (`run_action("pcbnew.DRCTool.runDRC")`) and returns only
    `{"success": True, "pcb_file": ...}`; violations are listed in the dialog, not in
    the tool response.
  - Nothing is persisted between runs: there is no history store and no
    compare-with-previous-run helper.

- [x] **3.3 Documentation**
  - Updated this design document to reflect actual implementation.
  - All new tools have docstrings (required by FastMCP convention).
  - README updated with new DRC tools.

---

## File Map (actual)

| New File | Purpose |
|----------|---------|
| `kcaa/utils/ipc_drc.py` | Opens the KiCad DRC dialog via kipy `run_action` |
| `kcaa/utils/pcb_design_rules.py` | File-based design rules / net classes (.kicad_pro) and custom rules (.kicad_dru) |
| `tests/unit/tools/test_ipc_drc.py` | Tests for the IPC DRC trigger (connection mocked) |
| `tests/unit/tools/test_pcb_design_rules.py` | Tests for design rules file operations (CI-safe) |
| `tests/integration/test_drc_integration.py` | Design-rule/net-class file round-trips, clearance→`-dr` extraction, and tool-registration tests |

| Modified File | Change |
|---------------|--------|
| `kcaa/tools/drc_tools.py` | Registered `run_drc_check`, `get_effective_design_rules`, `set_design_rules`, net-class and custom-rule tools; replaced CLI runner with IPC |
| `kicad_plugin/autorouter.py` | FreeRouting runner gained `-dr` / `clearance_mm` support (not yet passed by the panel) |
| `kicad_plugin/ui/panel.py` | Pre-route constraint hint line + post-route DRC hint text (no automated DRC run) |

---

## Risks & Mitigations

| Risk | Mitigation |
|------|-----------|
| KiCad not running / no board open | `run_drc_via_ipc` returns `{"success": False, "error": ...}` naming the connection failure |
| FreeRouting `-dr` flag may conflict with DSN-embedded rules | Test empirically, prefer DSN preprocessing if CLI flag causes issues |
| Custom rules can't be round-tripped perfectly | Read side reports every constraint of a rule (`constraints` list with `type` and `min`/`max`/`opt`/`args`) as written in the `.kicad_dru`; write side (`add_custom_rule`) still emits a single `(min ...)` bound, so edits remain a lowest-common-denominator subset |

---

## Key Design Decisions

1. **IPC-only, all modes** — Both plugin and standalone MCP server use kipy IPC to
   trigger DRC. The standalone server connects to a running KiCad instance just like
   the plugin does. No `kicad-cli` involved.

2. **Dialog trigger, not result readback** — `run_drc_check` opens KiCad's DRC dialog
   and returns `{"success": True, "pcb_file": ...}`; the violation list lives in the
   dialog. Reading markers back (the original plan's `pcbnew.GetMarkers()` path) is
   not implemented.

3. **File parsing for design rules** — kipy v9.1.0's `board_rules`
   module has type definitions for `BoardDesignRules`, `CustomRule`, etc. but does not
   fully expose the protobuf wire commands (`GetBoardDesignRules` /
   `UpdateBoardDesignRules`) through its public API. Rather than using raw protobuf
   sends (`kicad.client.send()`), we parse and write the rule files directly:
   design rules and net classes as JSON in `.kicad_pro`, custom rules as
   S-expressions in `.kicad_dru`. This is process-independent and fully
   CI-testable without a running KiCad instance.

4. **Custom rules as opaque text + typed helper** — Custom rules are stored in
   KiCad's Lisp-like DSL. The LLM can generate DSL condition text; basic
   validation is done on the structure.

5. **Rollback via .bak snapshots** — when a rule write overwrites an existing
   file, it copies it to `<file>.bak` first and reports `backup_path`; creating a
   rule file that does not exist yet produces no backup and a `null`
   `backup_path`. There is no restore tool; recovering means copying the `.bak`
   back.

---

## Implementation Notes

### Design deviation: S-expression instead of kipy protobuf

The original plan called for reading/writing board design rules via kipy's protobuf
IPC (`GetBoardDesignRules` / `UpdateBoardDesignRules`). Investigation revealed that
kipy v9.1.0's `board_rules` module defines the Python type wrappers
(`BoardDesignRules`, `CustomRule`, `MinimumConstraints`, etc.) but does **not**
expose the send/receive methods for the corresponding protobuf wire commands through
its public API.

Raw protobuf sends via `kicad.client.send()` were considered but rejected because:
- The protobuf message structure is internal and may change across KiCad/kipy versions.
- Type safety is lost — no compile-time guarantees that the message is well-formed.
- S-expression/JSON file parsing is simpler, more testable, and operates on the same
  native KiCad formats that KiCad uses (`.kicad_pro`, `.kicad_dru`).

When kipy's `board_rules` module matures to fully support `GetBoardDesignRules` /
`UpdateBoardDesignRules` in a future release, the file-based approach can be smoothly
migrated by replacing `pcb_design_rules.py`'s `sexpdata` calls with kipy proto calls
— the MCP tool signatures remain unchanged.

### Phase 2.4 (FreeRouting integration tests)

The FreeRouting integration tests (Phase 2.4) remain as manual integration checks
because FreeRouting requires a running Java process and a real board. Unit tests for
constraint extraction and CLI flag logic are covered by existing autorouter tests.
