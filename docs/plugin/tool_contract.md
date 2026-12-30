# KiCad MCP Plugin — Tool Contract (Schematic/Symbol Surface)

> **Scope:** This document defines the tool contract for the plugin's schematic/symbol editing surface. It is not an exhaustive list of the plugin profile: some registered schematic/symbol tools have no contract here (e.g. `rename_symbol`, `check_reference_conflicts`), and `get_project_structure` and `run_drc_check` are exposed by the profile but sit outside §1. Later milestones added PCB library, PCB editing, query, routing, zones, placement and groups; hierarchical sheets; no-connect flags; DRC/ERC; versioning; skills; layer export; KiCad IPC — those are documented in the README and are outside §3. The symbol/footprint library-management tools were also added after milestone 1 and *are* covered here (§1, §3.3).

---

## Naming conventions

- **Path validation (ERC/subprocess surface only):** `run_erc` / `run_drc_check` — and any tool that goes through `SecureSubprocessRunner` — requires its file, output-directory and working-directory arguments to resolve, after `realpath` (so `..` and symlinks included), **inside the open project or one of the KiCad directories** (the KiCad user directory, the symbol/footprint/third-party directories, `KICAD_SEARCH_PATHS`). The server's process working directory is not a trust root, and under the plugin it is the plugin data directory. Paths outside those roots are rejected with an `outside trusted directories` error. Other tools do **not** validate path arguments yet.
- A `library_` prefix means a **definition inside a library**: `get_library_symbol`, `get_library_symbol_pins`, `get_library_footprint`, `search_library_symbols`, `search_library_footprints`, `list_library_symbols`, `list_library_footprints`. These take `library_name` plus the object name and **never return placement**.
- No prefix means an **object placed on a board or in a schematic**. Reference-addressed tools take `pcb_path` / `schematic_path` plus `references[]`: `get_footprint`, `get_footprint_bbox`, `list_symbol_properties`. `list_footprints` instead takes `pcb_path` plus an optional `ref_prefix` and lists matching footprints.
- `extract_schematic_netlist` returns the whole netlist, and with it the placement (`position`, `rotation`, `body_bbox`) of **every** symbol placed in a schematic (`components[ref].units[n].position`). For a **single reference**, `find_component_connections(project_path, component_ref)` returns that reference's own `component_info` (also with `units[n].position`) and its connections, without the whole netlist.

---

## 1. Plugin Tool Surface

| Tool | Module | Description |
|---|---|---|
| `extract_schematic_netlist` | `netlist_tools` | Extract component inventory, nets, pin positions, and optionally wire topology from a `.kicad_sch` file |
| `find_component_connections` | `netlist_tools` | List all electrical connections for a single reference designator |
| `sync_symbol_index` | `symbol_tools` | Build or refresh the full-text symbol search index from installed KiCad libraries |
| `get_symbol_sync_status` | `symbol_tools` | Return the last-sync timestamp and index size |
| `search_library_symbols` | `symbol_tools` | Full-text search across all indexed symbols |
| `get_library_symbol` | `symbol_tools` | Retrieve full definition and metadata for one symbol |
| `list_symbol_libraries` | `symbol_tools` | List all known symbol libraries (names and paths) |
| `list_library_symbols` | `symbol_tools` | List every symbol in a specific library |
| `get_symbol_index_stats` | `symbol_tools` | Return aggregate counts for the index |
| `get_library_symbol_pins` | `symbol_tools` | Return pin list (number, name, type, direction) for one symbol |
| `add_symbol_to_schematic` | `symbol_edit_tools` | Place a library symbol onto a schematic |
| `create_symbol_library` | `symbol_edit_tools` | Create a new `.kicad_sym` library and register it in sym-lib-table |
| `create_symbol` | `symbol_edit_tools` | Generate a new symbol definition into an existing library (definition only — no schematic placement) |
| `add_symbols_to_library` | `symbol_edit_tools` | Export cached symbols from a schematic into a library |
| `find_symbols_not_in_libraries` | `symbol_edit_tools` | List schematic symbols missing from all available libraries |
| `remove_symbols_from_library` | `symbol_edit_tools` | Remove named symbol definitions from an existing library |
| `update_library_symbol_pin` | `symbol_edit_tools` | Rename pin numbers/names in a library symbol definition (batch, format-preserving) |
| `update_schematic_symbol_pin` | `symbol_edit_tools` | Rename pin numbers/names in a schematic's cached `lib_symbols` copy (batch) |
| `update_schematic_symbol_from_library` | `symbol_edit_tools` | Replace a schematic's cached `lib_symbols` definition with the current library version (definition only) |
| `delete_symbol_library` | `symbol_edit_tools` | Delete an **empty** symbol library (file + table entry + index) |
| `remove_footprints_from_library` | `pcb_library_tools` | Remove named footprints from an existing footprint library |
| `delete_footprint_library` | `pcb_library_tools` | Delete an **empty** footprint library (directory + table entry + index) |
| `remove_symbol_from_schematic` | `symbol_edit_tools` | Remove one or more components by reference designator |
| `set_symbol_property` | `symbol_edit_tools` | Set or create a named property and/or the DNP, BOM, board and simulation flags on one or more components (batch, partial-apply) |
| `list_symbol_properties` | `symbol_edit_tools` | Return all properties and the DNP/BOM/board/simulation flags for one or more components (batch) |
| `get_symbol_text` | `symbol_edit_tools` | Read text-field geometry (position, rotation, justify, visibility) for properties of placed schematic symbols |
| `set_symbol_text` | `symbol_edit_tools` | Set text-field geometry (position, rotation, justify, visibility) for existing properties of placed schematic symbols (batch, partial-apply) |
| `delete_symbol_property` | `symbol_edit_tools` | Delete a named property from a component |
| `add_label_to_schematic` | `symbol_edit_tools` | Place a net label at specific coordinates |
| `list_labels_in_schematic` | `symbol_edit_tools` | Return all net labels and their positions |
| `delete_label_from_schematic` | `symbol_edit_tools` | Remove a net label by text and coordinates |
| `schematic_plan_wiring` | `schematic_wiring_plan_tools` | Read-only deterministic net-based wiring plan for single-page or hierarchical multi-sheet schematics (per-page routes, junctions, labels, conflicts, unresolved cross-page links) |
| `schematic_apply_wiring_plan` | `schematic_wiring_plan_tools` | Apply a reviewed wiring plan (subset/page filter/strategy/label overrides) with conflict, unresolved and hierarchy netlist-equivalence checks; transactional multi-page atomic writes with rollback |
| `schematic_review_placement` | `schematic_review_tools` | Strictly read-only placement review on the current file (hard violations, readability metrics, optional PNG overlay) |
| `schematic_review_wiring` | `schematic_review_tools` | Strictly read-only wiring review (logical/geometric connectivity, labels, aesthetics, existing ERC summary, optional PNG overlay) |
| `save_schematic_checkpoint` | `schematic_checkpoint_tools` | Save a byte-exact schematic checkpoint under the bounded user-data store |
| `list_schematic_checkpoints` | `schematic_checkpoint_tools` | List saved schematic checkpoints newest-first (read-only) |
| `restore_schematic_checkpoint` | `schematic_checkpoint_tools` | Explicit byte-exact restore with id/hash validation and pre-restore `.bak` |
| `delete_wire_from_schematic` | `wire_edit_tools` | Remove a wire segment matching given start/end coordinates |
| `delete_junctions_from_schematic` | `wire_edit_tools` | Remove junction dots matching given coordinates |
| `prune_orphan_junctions` | `wire_edit_tools` | Delete unreferenced junction dots — no pin or label and at most one wire or bus (dry run by default) |

---

## 2. Recommended Usage Order

A typical LLM editing session follows this pattern:

1. **Read current state** — call `extract_schematic_netlist` with the schematic path from the `## Active KiCad Context` block. Inspect `analysis.components`, `analysis.power_nets`, and `analysis.signal_nets` to understand what is already present.
2. **Find symbols** — if adding a new component, call `search_library_symbols` first to obtain the exact `library_name` and `name` values required by `add_symbol_to_schematic`. Never guess library names.
3. **Place / edit / connect** — use the symbol-editing and wire-editing tools to make changes. After placing a symbol, call `extract_schematic_netlist` to get the new pin positions before routing wires.
4. **Verify** — call `extract_schematic_netlist` again after all edits. Confirm expected nets exist in `analysis.signal_nets` or `analysis.power_nets` and that `analysis.floating_nets` is empty.

> **Profiles:** the plugin profile (file-only, no kicad-cli) registers
> `schematic_review_placement`, the schematic checkpoint tools and the
> planning/apply tools; `schematic_review_wiring` (logical netlist + ERC
> baseline from kicad-cli) is registered in the full profile only.
>
> **Tip:** Use `schematic_plan_wiring` → review → `schematic_apply_wiring_plan` for net-based wiring. Existing pair-wire helpers were removed in #497; clean up existing wires/junctions with the retained delete/prune primitives and re-plan.

---

## 3. Tool Groups

### 3.1 Netlist / Inspection Tools

---

#### `extract_schematic_netlist(schematic_path, include_wire_topology=False)`

**Purpose:** Primary inspection tool. Returns the complete component inventory, net classification, pin positions, and optional wire geometry for a schematic file.

**Key parameters:**
- `schematic_path` (`str`) — absolute path to a `.kicad_sch` file.
- `include_wire_topology` (`bool`, default `False`) — when `True`, adds a `wires` dict to `analysis` with per-wire net membership, start/end coordinates, and which pins touch each endpoint.

**Return shape (`analysis` object):**

```json
{
  "component_count": 12,
  "net_count": 8,
  "component_types": {"R": 4, "C": 2, "U": 1},
  "components": {
    "U2": {
      "value": "motor driver",
      "units": {
        "1": {
          "position": {"x": 101.6, "y": 93.8022, "rotation": 90},
          "body_bbox": {"min_x": 96.52, "min_y": 89.2, "max_x": 142.24, "max_y": 98.4},
          "pins": [
            {"num": "14", "name": "PC11", "x": "96.52", "y": "172.54", "direction": "left", "net": "..."}
          ]
        },
        "2": {
          "position": {"x": 185.42, "y": 223.3422, "rotation": 90},
          "body_bbox": {"min_x": 180.34, "min_y": 218.56, "max_x": 210.82, "max_y": 228.12},
          "pins": [...]
        }
      }
    }
  },
  "power_nets": [{"name": "GND", "pin_count": 6}],
  "signal_nets": [{"name": "SDA", "pin_count": 3}],
  "floating_nets": [{"net": "unconnected-(R2-Pad1)", "description": "..."}]
}
```

`direction` is the wire-exit direction in screen coordinates: `"right"`, `"down"`, `"left"`, or `"up"`.

**Net membership and names are KiCad's.** They come from
`kicad-cli sch export netlist --format kicadsexpr`, joined on
`(reference, pin number)` — never on coordinates. The s-expression pass in
the same call supplies only geometry: unit placement, pin world `x`/`y` and
`direction`, `body_bbox`, `wires`, `buses`, labels, junctions, and power
symbols. Names are used verbatim, with no translation layer:
`/MID` for a local label, `unconnected-(R1-Pad1)` for an unconnected pin,
sheet-path-qualified names in hierarchical designs. Repeated calls on an
unchanged design reuse a small in-process export cache keyed on the root
sheet, every recursively referenced sub-sheet (found through the
`Sheetfile`, `Sheet file` or `Sheet_File` property) and the owning project
file. Each is stat'ed as `(mtime_ns, size, inode)`; only a stat-visible
change to one of them invalidates the cache (an in-place rewrite that keeps
size, `mtime_ns` and inode identical is not detected). `Sheetfile` values
are decoded with the escape set KiCad's writer emits — `\"`, `\\`, `\n`,
`\r` — so legal names containing quotes, newlines or carriage returns are
included. Other sequences (`\t`, octal, `\xNN`) only appear in
hand-edited or third-party files and are left untouched. A backslash is
treated as a path separator, as it does in KiCad; a filename containing a
literal backslash therefore cannot be referenced (KiCad itself cannot load
it). `${...}` paths are not expanded, matching the KiCad 10.0.6 CLI. A
working `kicad-cli` is required —
without one the tool returns
`{"success": false, "error": "kicad-cli not found; set KICAD_APP_PATH or install KiCad"}`
and never falls back to a geometry-derived netlist. Only nets with at least
one node on the requested sheet are returned; nets entirely inside
sub-sheets are omitted, so `net_count` is sheet-local.

**Power-name matching uses the sheet-local leaf.** `analysis.power_nets`
compares the part after the last `/` with `startswith` over `VCC`, `VDD`,
`GND`, `+5V`, `+3V3` and `+12V`, so `/GND`, `/Sheet1/GND`, `GND_SENSE` and
`+3V3_FILTER` are power nets while `VSS` is not (it remains a signal net).
`pattern_recognition.identify_filters` uses the same leaf with the exact
set `GND`/`AGND`/`DGND`/`VSS` to decide a capacitor is grounded, so a
sheet-local `/Sheet1/GND` counts as ground. The net names themselves are
never rewritten.

Components are nested per unit: `units` is keyed by unit number, and each
unit carries its own `position` (anchor), `body_bbox` (world-space
footprint), and `pins`. A single-unit component is nested under
`units["1"]`. There is no merged top-level bbox — union the per-unit
bboxes when you need a component's whole occupied region.

Sub-sheets appear as ordinary components with `type: "sheet"`. Their
`value` is the sub-sheet file path (not a symbol value), and
`units[n].position` has no `rotation`. Their `pins` are the reduced
sheet-pin shape `{num, number, name, x, y, net}`: there is no `electrical`
or `direction` key (`pin["direction"]` raises `KeyError`), and
`num == number == name ==` the sheet-pin name — sheet pins are addressed
by name, never `REF.N`. KiCad's netlist export contains component pins
only — sheet symbols are not components — so a sub-sheet pin's `net` is
`null` (unless its reference happens to name an exported component).

Junction dots, wire crossings and bus geometry are still reported by the
geometry pass, but they do not decide connectivity: KiCad does, and its
`nets` are copied verbatim. `include_wire_topology` names wires from the
geometric point table derived from those same KiCad nets.

Symbol moves are applied through `schematic_plan_placement` and
`schematic_apply_placement_plan` (plan → review/adjust → apply) with
fingerprint, wired-symbol and hard-geometry validation; read the current
anchor from `position` when reviewing a plan.

**When to use:** At the start of every session and after any structural edit to verify the result.

---

#### `find_component_connections(project_path, component_ref)`

**Purpose:** Returns all nets and connected pins for a single reference designator. It parses the same netlist internally, so the parsing cost is the same as `extract_schematic_netlist`; the saving is a **smaller response**, which suits cases where the LLM only needs one component's connectivity and not the full schematic state.

**Key parameters:**
- `project_path` (`str`) — absolute path to a `.kicad_pro` file.
- `component_ref` (`str`) — reference designator (e.g. `"R1"`).

**Return shape:** `{"success": true, "project_path": "...", "schematic_path": "...", "component": "R1", "component_info": {"reference": "R1", "lib_id": "Device:R", "value": "10k", "footprint": "...", "units": {"1": {"position": {"x": 50.8, "y": 63.5, "rotation": 0}, "body_bbox": {"min_x": ..., ...}, "pins": [{"num": "1", "name": "~", "electrical": "passive", "x": ..., "y": ..., "direction": "up"}]}}}, "connections": [{"pin": "1", "net": "VCC", "connected_to": [{"component": "U1", "pin": "4"}]}], "connected_nets": ["VCC"], "pin_functions": {"1": {"name": "~", "type": "unknown"}}, "total_connections": 1}`

**When to use:** When the engineer asks "what is R1 connected to?" without needing the full schematic state.

A sub-sheet reference (`type: "sheet"`) returns that reduced sheet-pin shape minus the tool-added `net`: `{num, number, name, x, y}`, with no `electrical` or `direction` and `num == number == name ==` the sheet-pin name.

---

### 3.2 Symbol Index Tools

> **Project scope:** Omitting `project_path` reads global libraries only. When working inside a project, pass that project's directory so its own `sym-lib-table` entries are included; other projects' libraries are never searched. The tools that accept `project_path` are `sync_symbol_index`, `search_library_symbols`, `get_library_symbol`, `get_library_symbol_pins`, `list_symbol_libraries`, `list_library_symbols`, and `get_symbol_index_stats`.

#### `sync_symbol_index(force=False, project_path=None)`

**Purpose:** Scans all installed KiCad symbol libraries and populates the local full-text search index. Must be called at least once before `search_library_symbols` will return results.

**Key parameters:**
- `force` (`bool`) — when `True`, rebuilds even if the index appears current.
- `project_path` (`str | None`) — optional path to a project directory or a file inside it (e.g. the schematic). Syncs global plus that project's libraries; other projects' rows are never touched. Omit for global libraries only; when working inside a project, pass that project's directory.

---

#### `get_symbol_sync_status()`

**Purpose:** Returns the last-sync timestamp and the number of indexed symbols. Use to decide whether `sync_symbol_index` is needed.

---

#### `search_library_symbols(query, project_path=None, limit=50)`

**Purpose:** Full-text search across symbol name, description, and keywords in the index.

**Key parameters:**
- `query` (`str`) — search string (e.g. `"NPN transistor"`, `"STM32F4"`).
- `project_path` (`str | None`) — optional path to a project directory or a file inside it. Global plus that project's libraries are searched; other projects' libraries are never shown. Omit for global libraries only; when working inside a project, pass that project's directory.
- `limit` (`int`, default `50`) — maximum results.

**Return shape:** `{"success": true, "count": N, "symbols": [{"library_name": "...", "name": "...", "description": "...", "pin_count": N}, ...]}`

> **Important:** Always use the `library_name` value returned here verbatim as the `library_name` argument to other tools. For KiCad 10 symdir-style libraries the format is `"TableName/FileBaseName"` (e.g. `"Device/R_Small"`), **not** the bare table name (`"Device"`).

---

#### `get_library_symbol(library_name, symbol_name, project_path=None)`

**Purpose:** Retrieve the full symbol definition including all properties and pin details.

**Key parameters:**
- `library_name` and `symbol_name` exactly as returned by `search_library_symbols`.
- `project_path` (`str | None`) — optional path to a project directory or a file inside it. The lookup is scoped to global plus that project's libraries; other projects' libraries are never matched. Omit for global only; when working inside a project, pass that project's directory.

---

#### `list_symbol_libraries(limit=200, offset=0, project_path=None)`

**Purpose:** Returns one row per known symbol library in scope — `name`, `symbol_count`, `file_path` — as a flat, paginated list. Useful for exploration when `search_library_symbols` returns no results; looking for a specific component, prefer `search_library_symbols`.

**Key parameters:** `limit` / `offset` — pagination as described in the tool docstring; `project_path` scopes the listing exactly like `search_library_symbols`. Watch the `truncated` field to know when more pages remain.

---

#### `list_library_symbols(library_name, limit=50, offset=0, project_path=None)`

**Purpose:** Lists every symbol inside a specific library. Use to browse a library after identifying it via `list_symbol_libraries`.

**Key parameters:**
- `library_name` — same format as above (`"TableName/FileBaseName"`).
- `project_path` (`str | None`) — scopes the lookup to global plus that project's libraries; other projects' libraries are never matched.

---

#### `get_symbol_index_stats(project_path=None)`

**Purpose:** Returns aggregate statistics (total symbols, total libraries, index size) for the scoped index (global plus the given project's, when `project_path` is set). Diagnostic only.

---

#### `get_library_symbol_pins(library_name, symbol_name, project_path=None)`

**Purpose:** Returns the pin list (number, name, electrical type, direction) for a symbol without fetching the full definition. Use when planning wiring before placing a component.

**Key parameters:** `library_name`, `symbol_name` as returned by `search_library_symbols`; `project_path` scopes the lookup like `get_library_symbol`.

---

### 3.3 Component Editing Tools

All tools in this group write a backup to `<schematic_path>.bak` before saving.

#### `add_symbol_to_schematic(schematic_path, library_name, symbol_name, x, y, rotation=0, value=None, fields_autoplaced=True)`

**Purpose:** Places a symbol from a KiCad library onto a schematic. Injects the library definition, places one instance per symbol unit, and auto-aligns to the 1.27 mm (50-mil) grid.

**Key parameters:**
- `schematic_path` (`str`) — absolute path to `.kicad_sch`.
- `library_name` (`str`) — as returned by `search_library_symbols`.
- `symbol_name` (`str`) — as returned by `search_library_symbols`.
- `x`, `y` (`float`) — placement coordinates in mm; snapped to 1.27 mm grid.
- `rotation` (`int`) — `0`, `90`, `180`, or `270`.
- `value` (`str | None`) — overrides the `Value` property; defaults to `symbol_name`.
- `fields_autoplaced` (`bool`) — when `True` (the default) the placed symbol node gets
  `(fields_autoplaced yes)`; when `False` the node is omitted and every property of the
  placed symbol carries `(do_not_autoplace yes)`.  The Reference/Value coordinates are
  computed and written by the tool either way: `FIELD_GAP = 2.6` mm above the
  pin-inclusive world bbox for Reference, and Value a further `2.4` mm below the
  Reference (`_FIELD_VALUE_PITCH`), i.e. 0.2 mm above the bbox top.  The flag records
  that those positions came from an autoplace pass; it does **not** make KiCad reflow
  fields when the schematic is opened — a schematic with `(fields_autoplaced yes)` and a
  Reference deliberately at `(at 200 200 90)` kept that position through a KiCad 10.0.6
  load + save, which only added fields such as `(do_not_autoplace no)` and
  `(body_style 1)`.  The editor recomputes field positions only when the symbol is
  moved/rotated or autoplace is triggered again, and `do_not_autoplace` opts an
  individual field out of that recomputation. That marker does **not** freeze a
  field in absolute sheet coordinates: a hand-placed field still translates and
  rotates with the symbol, keeping its offset from the anchor.

**Success response:** `{"success": true, "reference_assigned": "R3", "units_added": 1, "position": {"x": ..., "y": ...}}`

**Failure response:** validation failures return `{"error": "<message>"}`; an unexpected exception during the write returns `{"success": false, "error": "<message>"}`.

---

#### `create_symbol_library(name, project_dir=None)`

**Purpose:** Creates a new empty symbol library (`.kicad_sym`) and registers it in sym-lib-table, making it the target for the new library-aware `create_symbol`. Call this **before** `create_symbol` — that tool now requires an existing library.

**Key parameters:**
- `name` (`str`) — library nickname (sanitised to sym-lib-table-safe characters).
- `project_dir` (`str | None`) — when given, the library file is created inside the project directory and registered in the project's `sym-lib-table` (created if absent) with a `${KIPRJMOD}` URI. When omitted, the library is created under `${KICADxx_3RD_PARTY}/symbols` and registered in the global user sym-lib-table.

The library is created empty and indexed immediately, so `search_library_symbols` / `list_symbol_libraries` see it. Fails if the name is invalid, the library or file already exists (no silent overwrite), or the project directory does not exist.

**Success response:** `{"library": "MyLib", "path": "/abs/MyLib.kicad_sym", "table_path": "/abs/sym-lib-table", "registered": true, "indexed": 0}`

---

#### `create_symbol(library, symbol_name, pins, reference_prefix="U", value=None, body_width=None, body_height=None, project_dir=None)`

**Purpose:** Defines a brand-new symbol (rectangular body + one pin per entry) into an existing **user symbol library** (`.kicad_sym`) — **definition-only**. The schematic is never touched. To place an instance of the new symbol afterwards, call `add_symbol_to_schematic` with `library_name` + `symbol_name`. Unlike `add_symbol_to_schematic`, no external library lookup is needed — the definition is generated from the `pins` argument. `library` must already exist — call `create_symbol_library` first.

**Key parameters:**
- `library` (`str`) — target library nickname; **must already exist** (create it with `create_symbol_library` first). Resolved through sym-lib-table.
- `symbol_name` (`str`) — new symbol name; must match `^[A-Za-z][A-Za-z0-9_]*$` (no leading digit). Must **not** already exist in the library — no overwrite.
- `pins` (`list[dict]`) — one entry per pin: `{"number": "1", "name": "IN", "type": "input", "direction": "left"}`. `type` must be in the pin-type whitelist: `input`, `output`, `bidirectional`, `tri_state`, `passive`, `free`, `no_connect`, `power_in`, `power_out`, `open_collector`, `open_emitter`, `unspecified`. `direction` must be `left`, `right`, `up`, or `down`. `number` must be a non-empty, unique string; `name` must be a string or `None` (rendered as empty). Pins on one side are laid out in counter-clockwise order (KiCad DIP convention), 2.54 mm (100 mil) apart.
- `reference_prefix` (`str`) — prefix for the symbol's default `Reference` property (e.g. `U`); must match `^[A-Za-z][A-Za-z0-9_]*$` (must start with a letter). Defaults to `"U"`.
- `value` (`str | None`) — overrides the `Value` property; defaults to `symbol_name`.
- `body_width` / `body_height` (`float | None`) — body size in mm; omitted → default width 6.35 mm / height derived from the pin span. Enlarged (with a warning) if too small to contain the pins.
- `project_dir` (`str | None`) — optional project directory when the target library is project-local (`${KIPRJMOD}` URI); the library is resolved in the global plus that project's scope. Omit for global libraries.

The `lib_id` is `<library>:<symbol_name>`. Calling with a `symbol_name` that already exists in the library fails — there is no silent overwrite. Libraries inside the KiCad installation (system libraries) are refused with `{"error": ...}` — user libraries only.

**Success response:** `{"success": true, "lib_id": "MyLib:MYOP", "library": "MyLib", "library_path": "/abs/MyLib.kicad_sym", "units_added": 1, "pin_count": N, "warnings": [...]}`

**Failure response:** `{"error": "<message>"}` — note there is **no `success` key at all** in failures (unlike `add_symbol_to_schematic`, whose failures are `{"success": false, "error": ...}`). Treat any response containing `"error"` as a failure.

---

#### `add_symbols_to_library(schematic_path, symbols, library)`

**Purpose:** Copies raw symbol definitions from a schematic's `lib_symbols` cache into an existing library (`.kicad_sym`). Read-only with respect to the schematic — the source file is never modified. Handles **any** cached symbol, not just `create_symbol`-generated ones.

**Key parameters:**
- `schematic_path` (`str`) — absolute path to the source `.kicad_sch`.
- `symbols` (`list[str]`) — fully-qualified lib_ids (`"自定义:MYOP"`, `"Device:R"`). Matching is exact on the full lib_id; plain names are rejected (`failed` with reason `must_be_lib_id`).
- `library` (`str`) — target library nickname (must already exist).

Entries already present in the target library are reported in `skipped` (never overwritten); entries not present in the schematic are reported in `failed`. The library is re-indexed afterwards, keeping the row's **owning scope** — when the target library is declared in the project's sym-lib-table the index row stays project-owned, otherwise it stays global (never re-attributed to the project). Like `create_symbol`, a target library that resolves inside the KiCad installation is refused with `{"error": ...}` — user libraries only.

**Success response:** `{"library": "MyLib", "library_path": "...", "exported": ["MyLib:MYOP"], "exported_count": 1, "failed": [], "failed_count": 0, "skipped": [], "skipped_count": 0, "indexed": 1}`

---

#### `find_symbols_not_in_libraries(schematic_path)`

**Purpose:** Read-only discovery. Compares the `lib_id` of every symbol instance referenced by the schematic against the libraries actually available (project sym-lib-table, global user table, system libraries) and returns the symbols whose `(library, name)` resolves to nothing, consolidated per symbol with the reference designators that use it. Use before `add_symbols_to_library` to see which cached custom symbols still need exporting.

**Key parameters:**
- `schematic_path` (`str`) — absolute path to the `.kicad_sch` to inspect.

**Success response:** `{"missing": [{"name": "MYOP", "library": "自定义", "references": ["U1"], "reference_count": 1}], "missing_count": 1}`

---

#### `remove_symbols_from_library(library, symbols, project_dir=None)`

**Purpose:** Removes named symbol definitions from an existing symbol library (`.kicad_sym`). Only the library file is modified — no schematic is ever touched. Each requested plain symbol name must exist as a top-level definition; missing or unsafe names are reported in `failed` (valid names are still removed — no partial-commit ambiguity). The library is re-indexed so removed symbols disappear from search. Removing the *last* symbol leaves a valid empty library file.

**Key parameters:**
- `library` (`str`) — nickname of the target library (must exist in sym-lib-table).
- `symbols` (`list[str]`) — plain symbol names to remove (e.g. `["NINJA_IO"]`). Must be non-empty.
- `project_dir` (`str | None`) — project directory when the library is project-local; scopes the re-index so the project-owned row (not a same-nickname row of another project or the global scope) is updated.

**Success response:** `{"library": "MyLib", "library_path": "...", "removed": ["MyLib:MYOP"], "removed_count": 1, "failed": [], "failed_count": 0, "indexed": 0}`

---

#### `update_library_symbol_pin(project_dir, lib_id, pins)`

**Purpose:** Renames pin numbers and/or pin names in a **symbol library definition** (`.kicad_sym`) as a batch. This is the fix for symbols whose pins are numbered `P$1`, `P$2`, … while the assigned footprint uses `1`, `2`, … — the symbol↔footprint mapping only works when the numbers match. A one-pin edit is a one-element `pins` list.

Only the quoted literals of the targeted `(number "…")` / `(name "…")` nodes are replaced: every other byte of the file (header, `generator` lines, formatting, original `\r\n`/`\n`, other symbols) stays byte-identical. The schematic is never touched — already-placed parts keep their cached copy until `update_schematic_symbol_pin` is called.

**A pin number is the identity.** KiCad identifies a physical connection by pin **number** (duplicate numbers are legal and act as jumpers), so a rename applies to every definition that carries it, in the same write.

**Numbers stay unique where they were unique.** A batch that would give two pins of the same part the same number is rejected with `{"error": ...}`; duplicates that already existed before the batch (KiCad stacked pins / `duplicate_pin_numbers_are_jumpers`) stay legal, so stacked pins can be renumbered. Pin **names** are not required to be unique and may be empty — only numbers carry identity.

**Batch semantics:** the whole request is validated against its **final state** before anything is written. Selectors always match the pre-edit snapshot, so chains and cycles that form a valid permutation (`P$1 → 1`, `1 → 2`) are accepted. Exactly one `.bak`, one atomic write and one re-index are produced. A batch whose requested values are all already present returns `"changed": false` and writes nothing; partial no-ops inside a changed batch are fine. The library's permission bits are preserved, and a read-only file is refused with an actionable error instead of being silently rewritten. A file that is not valid s-expression data (no root node, unbalanced parentheses) is refused with a syntax error rather than reported as a missing symbol.

**Key parameters:**
- `project_dir` (`str`, required) — project directory (or a file inside it). Its `sym-lib-table` is searched first, then the global table, and the re-index is scoped to it. The libraries inside the KiCad installation are refused with the exact `{"error": ...}` used by `remove_symbols_from_library` (symbol library tools operate on user libraries only). A nickname in neither table returns the sym-lib-table not-found error; an entry whose URI points at a missing file keeps the plain missing-file message.
- `lib_id` (`str`) — target as `"Library:Symbol"`, split on the **first** colon: the nickname registered in sym-lib-table plus the plain (unqualified) top-level symbol name. Both halves must be non-empty; there is no fallback lookup, no "unique nickname" guess and no scanning of other projects' tables — the nickname resolves exactly as given. Malformed values (missing colon or an empty half) return `{"error": "lib_id must be 'Library:Symbol' (got '...')"}`.
- `pins` (`list[dict]`) — non-empty batch, at most 256 entries. Each entry:
  - `pin_number` (`str`, required) — existing pin number selecting the pin(s) to edit;
  - `new_number` (`str`, optional) — replacement number: non-empty token without whitespace, quotes, parentheses, backslashes or control characters, max 32 chars;
  - `new_name` (`str`, optional) — replacement name: quotes, parentheses, backslashes and control characters (C0/DEL) are rejected; spaces and an empty string are written verbatim.

  At least one of `new_number` / `new_name` is required per entry, and selectors must be unique.

Errors — unknown selector, duplicate selector, a collision introduced by the batch, invalid field, derived symbol without own pins, empty list or more than 256 entries — return `{"error": ...}` and leave the file byte-identical with no `.bak` and no `.tmp`. Collision messages distinguish the cases the caller can act on: `pin number '7' is requested for more than one pin in this batch; give each pin a distinct number`, or `pin number '7' is already used by another pin in the symbol`. A new number that duplicates a pin KiCad resolves separately (another part of a multi-part symbol) is allowed and reported as a warning (`pin number '7' is also used by another pin of this symbol`); a number already used inside the same part is rejected, with no write.

`pins_requested` counts requested entries; `pins_changed` counts changed pin **occurrences**, so a selector that matches two pins (stacked pins, shared numbers) reports `pins_requested: 1`, `occurrences: 2`, `pins_changed: 2`.

**Success response:** `{"success": true, "library_name": "MyLib", "symbol_name": "MYOP", "library_path": "...", "pins_requested": 2, "pins_changed": 2, "occurrences": 2, "changes": [{"pin_number": "P$1", "old_number": "P$1", "old_name": "A", "new_number": "1", "new_name": "A", "changed": true}, {"pin_number": "P$2", "old_number": "P$2", "old_name": "B", "new_number": "2", "new_name": "B", "changed": true}], "changed": true, "backup_path": "...bak", "indexed": true, "warnings": []}`

**Failure response:** `{"error": "<message>"}` — no `success` key.

---

#### `update_schematic_symbol_pin(schematic_path, lib_id, pins)`

**Purpose:** Renames pin numbers and/or pin names in a schematic's **cached** `lib_symbols` copy as a batch. KiCad renders that embedded copy rather than the library file at load time, so an already-placed symbol (and every instance sharing `lib_id`) only sees the fix after this tool runs. The parsed tree is mutated and saved through the project's normal schematic save path, with a `.kicad_sch.bak` backup; the whole file is re-serialised, so formatting is **not** preserved byte-for-byte.

The batch is validated against its **final state** before writing, with exactly one backup and one save. Chains/cycles that form a valid final permutation are accepted.

When numbers change, the tool also rewrites the matching `(pin "<number>" (uuid …))` keys on the affected placements, preserving each `(uuid …)`: the instance key **is** the pin number (skip resolves placement pins by number and ignores the uuid child), so leaving the keys stale would drop pins from netlist/geometry queries. The rewrite uses one simultaneous mapping built from the pre-edit snapshot, so a chain never rewrites a key twice and a number freed by the batch cannot leave a stale key. Because a pin number is the identity of a physical connection (duplicate numbers are legal jumpers), every matching definition is edited together and every placement of `lib_id` gets its instance keys rewritten. Wires, junctions, labels, `instances`, properties and every other cached symbol are left untouched. The count is reported as `placements_updated`. The count is reported as `placements_updated`.

**Key parameters:**
- `schematic_path` (`str`) — absolute path to the `.kicad_sch` file.
- `lib_id` (`str`) — the id **exactly as stored as the key** in the schematic's `lib_symbols` cache (`"Library:Symbol"` for library symbols; a bare `"R"` when that is what the file stores). Matching is byte-for-byte on that stored key: no format check, no nickname prefixing or stripping, no case folding, and no fallback between `"R"` and `"Device:R"` in either direction. An unknown id returns the not-found error with up to five available ids, e.g. `lib_id 'R' not found in the schematic's lib_symbols cache (available: 'Device:R', 'MyLib:LED')`.
- `pins` (`list[dict]`) — same batch contract as `update_library_symbol_pin` (max 256 entries, unique selectors, final-state validation, control-character rejection). Numbers stay unique where they were unique: a batch that would give two pins of the same part the same number is rejected, while duplicates that already existed stay legal; names may repeat or be empty. `pins_changed` counts changed occurrences, not request entries.

Every reference designator using `lib_id` is reported in `affected_references`, so the caller sees the blast radius. A missing `lib_id`, an unknown pin, a duplicate selector, a collision, or invalid arguments return `{"error": ...}` with the file untouched. Requested values already present → `"changed": false` and no write.

**Success response:** `{"success": true, "lib_id": "Device:R", "symbol_name": "R", "pins_requested": 2, "pins_changed": 2, "occurrences": 2, "changes": [...], "changed": true, "backup_path": "...bak", "affected_references": ["R1", "R2"], "affected_count": 2, "placements_updated": 2, "warnings": []}`

**Failure response:** `{"error": "<message>"}` — no `success` key.

**Pairing rule:** the two tools edit independent copies. Fixing the library does **not** update schematics that already embed the old definition, and fixing a schematic does **not** update the library (future placements would still be wrong). For an already-placed part, call both — library first, then schematic — before `set_symbol_property` assigns the footprint:

```text
get_library_symbol_pins(library_name="MyLib", symbol_name="MYOP",
                        project_path="/abs/project")
update_library_symbol_pin(
    project_dir="/abs/project", lib_id="MyLib:MYOP",
    pins=[{"pin_number": "P$1", "new_number": "1"},
          {"pin_number": "P$2", "new_number": "2"}])
update_schematic_symbol_pin(
    schematic_path="/abs/project/board.kicad_sch", lib_id="MyLib:MYOP",
    pins=[{"pin_number": "P$1", "new_number": "1"},
          {"pin_number": "P$2", "new_number": "2"}])
set_symbol_property(schematic_path="/abs/project/board.kicad_sch",
                    items=[{"reference": "U1", "property_name": "Footprint",
                            "property_value": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"}])
```

---

#### `update_schematic_symbol_from_library(schematic_path, project_dir, lib_id, dry_run=False)`

**Purpose:** Replaces the schematic's cached `lib_symbols` definition of `lib_id` with the current definition read from the indexed symbol library — the "Update Symbols from Library" operation after a library change (for example renamed pins). The definition is replaced as a whole: graphics, pins (number, name, electrical type, shape, position, length), unit/style sub-symbols, symbol-level flags (`pin_numbers`, `pin_names`, `in_bom`, `on_board`, …) and the definition's symbol-level properties. Derived (`extends`) library symbols are flattened into a self-contained cache entry, and any degradation of that merge is reported in `warnings`.

**Definition-only scope:** placements are deliberately **not** refreshed. Their `at`, rotation, mirror, unit, `uuid`, `instances` and every property (Reference, Value, Footprint, Datasheet, custom fields and their positions) stay exactly as they are. "Update fields" and dropping extra fields are non-goals of this tool; changing a placed part's fields is `set_symbol_property`'s job. Wires, junctions, labels, sheets and every other cached symbol are untouched. This keeps the operation predictable: a library refresh must not silently move parts, rewrite values, or change netlist identity.

**Pin-key rewrite rule:** KiCad's `(pin "<number>" (uuid …))` placement key **is** the pin number, so a renumbering has to be mirrored or skip loses the pin. Renumbering is inferred positionally, because the library no longer carries the old numbers, and the inferred maps are kept **per `(unit, style)`**: a placement receives only the maps for its own unit plus unit `0` (common pins), so a renumber in one unit can never rewrite another unit's keys. A placement is skipped — `renumber_ambiguous` becomes true and the existing conflict warning is emitted — when its own-unit and unit-0 maps disagree, or when one scope maps a number that the other scope retains (including retaining the target). Within one scope, a positional group maps when every old occurrence there shares one number and every new occurrence shares one different number, with equal occurrence counts; this accepts a single pin and a fully renumbered stack (`1,1 -> 9,9`) but refuses a partially changed or heterogeneous stack visibly. The whole mapping is also rejected — nothing is rewritten and `renumber_ambiguous` is true with a warning — when one old number would map to two targets, when two old numbers would map to the same target, when a target collides with an old number that is deliberately retained (including a pin that keeps its number, e.g. `2 -> 3` while `3 -> 3`), or when only some occurrences of a duplicated number are mapped. Applied mappings are simultaneous (no chains), preserve each `(uuid …)`, and a mapping for a unit/style with no placement is reported (no pin keys needed rewriting). A pin that disappeared from the library keeps its placement key — removing it would silently change netlist identity. When a rejected renumber would otherwise make the per-key diff claim a pin was removed or moved, that diagnostic is qualified or suppressed in favour of the ambiguity warning. A pin that kept its number but moved is warned about with old and new coordinates, unit and style; attached wires are **not** moved by this tool.

**Key parameters:**
- `schematic_path` (`str`) — path to the target `.kicad_sch` file.
- `project_dir` (`str`, required) — project directory (or a file inside it) scoping the symbol index. Only libraries visible in that scope are consulted: the project's own libraries plus the global libraries. There is no fallback outside that scope and no scanning of other projects.
- `lib_id` (`str`) — the id **exactly as stored as the key** in the schematic's `lib_symbols` cache, as `"Library:Symbol"`. Lookup is an exact, case-sensitive match on the stored key; an unknown id returns the not-found error with up to five available ids. The id must contain a colon with both halves non-empty: a bare cached id such as `"R"` cannot be resolved to a library and returns an actionable error instead of guessing.
- `dry_run` (`bool`, default `False`) — return the full diff summary and `changed` value without writing anything; the file stays byte-identical and no `.bak`/`.tmp` is produced.

**Diff summary:** returned whether or not anything changed: `pins_added` / `pins_removed` (`number`, `name`, `unit`, `style`), `pins_renamed` (`number`, `old_name`, `new_name`, `unit`, `style`), `pins_renumbered` (`old_number`, `new_number`, `name`, `unit`, `style`), `pins_moved` (`number`, `name`, `old_at`, `new_at`, `unit`, `style`), `pins_modified` (one `number`, `unit`, `style`, `field`, `old`, `new` entry per changed pin field — electrical type, shape, length, hide, or `node` for any other pin-node difference), `pins_unclassified` (`number`, `unit`, `style`, `old`/`new` occurrence summaries for pin-multiset changes the number-keyed entries cannot attribute, e.g. a stacked pin shadowed by the same number), `properties_added` / `properties_removed` / `properties_changed` (property names), `properties_reordered` (pure order change) and `graphics_changed` (any non-pin, non-property child of the unit sub-symbols or symbol body differs). `changed` is the union of these reported components, so it is never true with an empty, unexplained diff and never false while the pin-occurrence multiset differs. The comparison is structural: whitespace, formatting and the top-level name prefix (`"Library:Symbol"` in the cache, plain name in the library) are ignored. Malformed or duplicate-keyed library nodes are invalid KiCad input and are outside the comparison scope: `changed` reflects pins, graphics, properties and symbol-level flags only.

**Write behaviour:** `changed: false` writes nothing and returns `backup_path: null`. Otherwise the parsed tree is mutated in memory and saved exactly once through the project's normal schematic save path, which creates a `.kicad_sch.bak`; the file is re-serialised, so formatting is not preserved byte-for-byte. A second identical call returns `changed: false` (idempotent).

**Success response:** `{"success": true, "lib_id": "MyLib:MYOP", "symbol_name": "MYOP", "library_name": "MyLib", "library_path": "...", "changed": true, "dry_run": false, "backup_path": "...bak", "pins_added": [], "pins_removed": [], "pins_renamed": [{"number": "1", "old_name": "IN", "new_name": "ANODE", "unit": 1, "style": 1}], "pins_renumbered": [], "pins_moved": [], "pins_modified": [], "pins_unclassified": [], "properties_added": [], "properties_removed": [], "properties_changed": [], "properties_reordered": false, "graphics_changed": false, "renumber_ambiguous": false, "affected_references": ["U1", "U2"], "affected_count": 2, "placements_updated": 0, "warnings": []}`. `placements_updated` counts placements whose pin keys were rewritten; `affected_references` lists every reference using `lib_id`; `renumber_ambiguous` reports a rejected mapping or a placement skipped because its own-unit and common-unit maps disagree.

**Failure response:** `{"error": "<message>"}` — no `success` key. Missing file, wrong extension, unknown cached id, a bare `lib_id`, an unresolvable library/symbol (the error names the nickname, the symbol and the searched project scope), a malformed `extends` chain, definition-apply failures and save failures are all reported this way. These failures do not replace the target file. A save failure can still leave the `.bak` copied by the save path (and possibly a `.tmp`) beside the original, and the error message says so; earlier validation/extraction/extends failures leave the directory untouched.

**Pairing rule:** this tool pushes a definition from library to schematic. To change the library *and* every placed part, edit the library first (`update_library_symbol_pin`, or external editing plus `sync_symbol_index`) and then call `update_schematic_symbol_from_library` for each affected schematic. Future placements pick up the library automatically; this tool only fixes schematics that already embed an old copy. Because placements are not refreshed, follow up with `set_symbol_property` only for fields you explicitly want to change on placed parts.

---

#### `delete_symbol_library(library, project_dir=None)`

**Purpose:** Deletes an **empty** symbol library: the `.kicad_sym` file, its sym-lib-table entry (with `.bak` backup of the table), and its index entries. Refuses with `error` while the library still contains any top-level symbol — empty it first with `remove_symbols_from_library`. This tool never deletes a non-empty library.

**Key parameters:**
- `library` (`str`) — nickname of the library to delete.
- `project_dir` (`str`, optional) — project directory when the library is project-local (`${KIPRJMOD}` URI). Omit for global libraries.

**Ownership:** the index delete matches by **ownership** — with `project_dir` set, only the project-owned row is removed; a same-nickname library of another project (or the global scope) is never touched. Without it, the library must resolve in the global scope.

**Success response:** `{"library": "MyLib", "path": "...", "table_path": "...", "unregistered": true, "table_backup": "...", "index_removed": true, "deleted": true}`

**Non-empty refusal:** `{"error": "Library 'MyLib' is not empty (2 symbol(s): A, B); refusing to delete. Use remove_symbols_from_library first."}`

**Partial-state failure:** if the file is removed but the sym-lib-table entry cannot be unregistered, the tool returns `{"error": ..., "file_removed": true, "table_unregistered": false, "index_removed": ..., "deleted": false}` — the index cleanup is still attempted and the error states exactly what was removed vs left; the tool never reports success in this state.

---

#### `remove_footprints_from_library(library, footprints, project_dir=None)`

**Purpose:** Removes named footprint definitions (`.kicad_mod` files) from an existing footprint library (`.pretty` directory). Only the library directory is modified — the board (PCB) is never touched. Each requested plain footprint name must exist in the library directory; missing or unsafe names are reported in `failed` (valid names are still removed — no partial-commit ambiguity). The library is re-indexed so removed footprints disappear from search. Removing the *last* footprint leaves a valid empty library directory.

**Key parameters:**
- `library` (`str`) — nickname of the target library (must exist in fp-lib-table).
- `footprints` (`list[str]`) — plain footprint names to remove (e.g. `["MYOP"]`). Must be non-empty.

**Success response:** `{"library": "MyLib", "library_path": "...", "removed": ["MyLib:MYOP"], "removed_count": 1, "failed": [], "failed_count": 0, "indexed": 0}`

---

#### `delete_footprint_library(library, project_dir=None)`

**Purpose:** Deletes an **empty** footprint library: the `.pretty` directory, its fp-lib-table entry (with `.bak` backup of the table), and its index entries. Refuses with `error` while the library directory still contains any `.kicad_mod` footprint — empty it first with `remove_footprints_from_library`. This tool never deletes a non-empty library.

**Key parameters:**
- `library` (`str`) — nickname of the library to delete.
- `project_dir` (`str`, optional) — project directory when the library is project-local (`${KIPRJMOD}` URI). Omit for global libraries.

**Success response:** `{"library": "MyLib", "path": "...", "table_path": "...", "unregistered": true, "table_backup": "...", "index_removed": true, "deleted": true}`

**Non-empty refusal:** `{"error": "Library 'MyLib' is not empty (2 footprint(s): A.kicad_mod, B.kicad_mod); refusing to delete. Use remove_footprints_from_library first."}`

**Partial-state failure:** if the directory is removed but the fp-lib-table entry cannot be unregistered, the tool returns `{"error": ..., "file_removed": true, "table_unregistered": false, "index_removed": ..., "deleted": false}` — the index cleanup is still attempted and the error states exactly what was removed vs left; the tool never reports success in this state.

---

#### `remove_symbol_from_schematic(schematic_path, references)`

**Purpose:** Removes all placed units for one or more reference designators. Also removes the `lib_symbols` entry if no other placed symbol uses the same library ID.

**Key parameters:**
- `references` (`list[str]`) — one or more reference designators (e.g. `["C1", "R3"]`).

**Success response:** `{"success": true, "total_removed_units": 2, "results": {"C1": {...}, "R3": {...}}, "warnings": []}`

---

#### `set_symbol_property(schematic_path, items)`

**Purpose:** Sets or creates a named property and/or sets the placed symbol's KiCad boolean flags (`exclude_from_sim`, `in_bom`, `on_board`, `dnp`) on one or more placed components (e.g. `"Footprint"`, `"Value"`, `"MPN"`). Each `items` entry is `{"reference", "property_name", "property_value", "attributes"}`; an entry must carry the property pair, `attributes`, or both. All entries are processed in one parse and one save (single `.bak`). Partial-apply: an entry that errors (e.g. unknown designator) keeps a per-reference error while the remaining properties and flags are still written. Duplicate, empty, or unknown-field entries in `items` are rejected up front.

**Key parameters:**
- `items` (`list[dict]`) — one or more self-contained entries, e.g. `[{"reference": "R1", "property_name": "Value", "property_value": "22k"}, {"reference": "R2", "attributes": {"dnp": true, "in_bom": false}}]`. `property_name` is case-sensitive and must match the KiCad field name exactly; each target may carry its own property/value. `attributes` is an optional non-empty object whose keys are any subset of `exclude_from_sim` / `in_bom` / `on_board` / `dnp` and whose values must be real booleans (`"yes"`, `1`, and `null` are rejected, not coerced). A `property_name` equal to one of those four flag names is rejected; use `attributes` for flags. Flags omitted from `attributes` keep their current value, and missing flag nodes are inserted rather than raising.

**Success response:** `{"success": true, "results": [{"success": true, "reference": "R1", "action": "updated", "units_updated": 1, "units_where_updated": 1, "units_where_added": 0, "attributes_applied": ["dnp", "in_bom"]}], "count": 1, "applied_count": 1, "failure_count": 0, "file_modified": "...", "backup_path": "..."}`

`action` is `"attributes"` when only flags were requested; `attributes_applied` is the sorted list of flags written (property-only entries return `[]`); `units_where_updated` / `units_where_added` count property writes only. `units_updated` is the number of placed units that share the reference and were written — it does not depend on whether a value actually changed, unlike `units_where_updated` / `units_where_added`.

---

#### `list_symbol_properties(schematic_path, references)`

**Purpose:** Returns all properties and their values for one or more components, plus the placed symbol's boolean flags (`exclude_from_sim`, `in_bom`, `on_board`, `dnp`). Use before `set_symbol_property` to discover existing field names and flag states.

**Key parameters:**
- `references` (`list[str]`) — one or more component designators, e.g. `["R1", "C2"]`. Must be non-empty and unique.

**Success response:** `{"success": true, "results": [{"success": true, "reference": "R1", "properties": [{"name": "Reference", "value": "R1"}, {"name": "Value", "value": "10k"}], "attributes": {"exclude_from_sim": false, "in_bom": true, "on_board": true, "dnp": false}}], "count": 1, "failure_count": 0}`

All four `attributes` keys are always present; each is `true` / `false`, or `null` when the flag node is missing or its value is unrecognised. Both `properties` and `attributes` are read from the first unit of the reference; a well-formed multi-unit symbol should carry identical flags on every unit. Flags never appear in `properties`.

---

#### `get_symbol_text(schematic_path, references=None)`

**Purpose:** Returns the text-field geometry of every property on placed schematic symbols, one item per `(unit, property)` in file order. Use it to find fields that overlap the symbol body or each other before calling `set_symbol_text`.

**Key parameters:**
- `references` (`list[str] | None`) — optional reference designators. `None` returns every placed symbol; unknown references are listed in `not_found` without aborting the rest of the query.

**Success response:** `{"items": [{"reference": "R1", "unit": 1, "property_name": "Value", "text": "10k", "x": 163.83, "y": 106.68, "relative_x": 2.54, "relative_y": 1.27, "rotation_deg": 0, "justify": ["left"], "visible": true, "do_not_autoplace": true}], "count": 1, "not_found": []}`

`x`/`y` are the field **text's own** absolute schematic coordinates in mm (**+Y down**), exactly as stored in the property's `(at x y rot)` node — not an offset from the symbol. `relative_x`/`relative_y` are `x`/`y` minus that unit's own `(at x y)` anchor. `rotation_deg` is the raw file angle as an int. `justify` preserves file order and is empty when centred. `visible` is `false` when either the property-level or effects-level `(hide yes)` is present. A property without an `(at ...)` node is reported at its unit's anchor with rotation `0`; a unit whose own `(at ...)` is missing is reported at the drawing origin (`0, 0`). This read-side fallback is informational — `set_symbol_text` rejects relative writes on such a unit instead of writing near the origin.

---

#### `set_symbol_text(schematic_path, items)`

**Purpose:** Sets the position, rotation, justification and visibility of a property's text field on a placed symbol. The property's value is not changed (use `set_symbol_property`) and the symbol body is not moved (use `schematic_apply_placement_plan`). All items are processed in one parse and one save (single `.bak`). Partial-apply: a missing reference/property or a multi-unit absolute write keeps a per-item error while the remaining items are still applied and saved. Unknown keys, missing/empty `property_name`, duplicate `(reference, property_name)` pairs, invalid numbers/rotations/justify flags, and absolute+relative mixing are rejected before the file is parsed; validation failures never touch disk.

**Key parameters:**
- `items` (`list[dict]`) — each entry is `{"reference", "property_name", "x", "y", "relative_x", "relative_y", "rotation_deg", "justify", "visible"}`. `reference` and `property_name` are required; `property_name` has **no default**, must be a non-empty string, and must match an existing property case-insensitively (the file's original spelling is kept for writes). Symbol flags (`dnp`, `in_bom`, `on_board`, `exclude_from_sim`) are rejected — use `set_symbol_property`'s `attributes`. At least one geometry key is required.
- **Coordinates:** `x`/`y` are the field text's **own absolute** schematic coordinates in mm (**+Y down**) — the property's `(at ...)` node already stores drawing coordinates, not a symbol-relative offset. `relative_x`/`relative_y` are offsets from the unit's own `(at x y)` anchor (`world = anchor + offset`). The absolute and relative families are **mutually exclusive as a group**: an item may use `x`/`y` or `relative_x`/`relative_y`, never both. Absolute `x`/`y` is rejected when **more than one unit of the reference is placed in this file** (each placed unit has its own anchor); a multi-unit part with only one unit placed here is accepted. A `relative_*` item whose unit has no `(at ...)` anchor is a per-item error — it is never resolved against the drawing origin. (`get_symbol_text`, by contrast, reports such a symbol at the drawing origin for reads.)
- `rotation_deg` — int or float (`90.0` is valid), rounded to an int and normalized to `[0, 360)`.
- `justify` — list of `left`/`right`/`top`/`bottom` (case-insensitive, stored lowercase); `[]` clears alignment to centred; `left`+`right` or `top`+`bottom` is rejected. Tokens outside those four (e.g. `mirror`) already in the node are preserved across the write and may also be passed through unchanged, so `get_symbol_text` output round-trips mirrored fields.
- `visible` — bool. `false` writes a **property-level** `(hide yes)` immediately after `(at ...)`, before `(show_name ...)`, `(do_not_autoplace ...)` and `(effects ...)`; `true` removes both property-level and effects-level hide markers.

Emitted property children follow KiCad's order: `(at ...)`, `(hide ...)`, `(show_name ...)`, `(do_not_autoplace ...)`, `(effects ...)` last.

Only a coordinate write (`x`/`y`/`relative_x`/`relative_y`/`rotation_deg`) marks the property `(do_not_autoplace yes)` (an existing `(do_not_autoplace no)` is flipped in place). The auto-placer then leaves that field alone instead of re-deriving its position from the body bounding box. The field is still translated with the symbol and, when the symbol rotates, its offset is rotated around the anchor, preserving its position relative to the body — it is not frozen at fixed absolute sheet coordinates. This deliberately **differs from KiCad 10.0**, where a field with autoplace suppressed keeps its absolute position through a rotation because only the symbol-position delta is applied; a schematic written here and then rotated in KiCad can place a marked field differently than KiCad would, and vice versa. An **unmarked** Reference/Value is re-derived from the new body bounding box when the symbol rotates. A `justify`-only or `visible`-only write leaves `do_not_autoplace` untouched.

**Success response:** `{"success": true, "results": [{"success": true, "reference": "R1", "property_name": "Value", "previous": {"relative_x": 2.54, "rotation_deg": 0, "visible": true}}], "count": 1, "applied_count": 1, "failure_count": 0, "backup_path": "...", "schematic_path": "..."}`

`previous` holds the original values of only the keys that item changed, read from the first unit of the reference placed in this file. A failed item is `{"error": "...", "reference": "R1", "property_name": "Value"}`; a missing property error lists the symbol's available property names in file order.

---

#### `delete_symbol_property(schematic_path, reference, property_name)`

**Purpose:** Deletes a non-mandatory property from a component. Cannot delete `Reference` or `Value`.

---

#### `schematic_plan_placement(schematic_path, group_order=None, min_clearance_mm=2.54)`

**Purpose:** Computes a deterministic, strictly read-only flow-aware placement
plan from the `placement_group` symbol properties and geometric connectivity.
Groups follow `group_order` first and a signal-net connectivity-derived order
otherwise (shared power/GND rails are excluded from inter-group weights);
inside each group, series chains share a row, parallel 2-pin branches sharing
two signal nets use rows above/below the trunk (even when a net touches more
than two connected nodes), power/GND symbols align on a rail column and
decoupling devices sit next to their power row. Rotations are 0/90/180/270
only; multi-pin pin-1 direction accounts for an existing mirror without
changing it. Plan `predicted_review` and `metrics.alignment_violations` use
the shared bbox-overlap placement-origin alignment geometry (same rule as
`schematic_review_placement`); apply-time metrics verify selected moves
against independent layout row/column anchors and the same origin baseline,
and orientation metrics against the role rule table. Alignment shares the
reviewer's placement-origin convention: symbols aligned by origin in a
row/column are not flagged for mixed-shape pin-mean or body-center offsets
(connectors of different pin counts, IC vs power/mounting symbols), while
genuine origin drift is reported. All coordinates are on the 1.27 mm grid
inside the usable page area (margins and title block excluded).
Returns `plan_id` (bound to the file/hierarchy fingerprint and options),
`groups`, per-unit `moves`, `metrics`, `predicted_review`,
`predicted_review_clean`, `violations` and `ungrouped`. `predicted_review`
reports the predicted `schematic_review_placement` alignment status for the
planned movers at their planned geometry with the review field names:
`clean` (alignment-clean boolean), `alignment_violations`,
`alignment_deviations` (group/axis/ref/unit/baseline/reference/deviation and
message), `alignment_baselines` and `alignment_max_deviation_mm` (entries
carry `sheet_path`/`sheet_file` like review); `predicted_review_clean`
mirrors `clean`, and `metrics.alignment_violations` equals the predicted
count. Sheet blocks use review identifiers in predicted entries:
`#SHEET_<uuid>` refs, resolved `placement_group` (or `__ungrouped__`) and
`kind: "sheet_symbol"`. Single-page
payloads keep that schema plus these added keys. For hierarchical multi-sheet
input (root or child page) every reachable page is planned independently;
the payload adds `pages[]` (each page also carries `predicted_review`),
flattens top-level items with `sheet_path`/`sheet_file`, aggregates `metrics`
(and `predicted_review`) with `page_count`/`per_page`, and adds
`parameters.sheet_paths`. Parent sheet symbols become opaque
`sheet_symbol`/`sheet_block` movers (bbox plus sheet pins; translation only,
never rotation or child expansion) in their `placement_group` or implicit
`sheets` group. Cycles, reused child files (`sheet_reuse`), missing children
and contradictory project metadata return `unsupported` with
`hierarchy_error`. The planner never returns an out-of-bounds plan; the file
bytes, mtime and backups are untouched.

#### `schematic_review_placement(schematic_path, groups=None, min_clearance_mm=2.54, include_image=False, output_dir=None, sheet_paths=None, sheet_path=None)`

**Purpose:** Strictly read-only hierarchy-wide placement/readability review
(no apply, no writes, no `.bak`, no mtime change). The root and every
reachable child `.kicad_sch` are enumerated recursively (cycle-safe) with
stable `sheet_path` (`/<root_uuid>/<sheet_uuid>...`) and relative
`sheet_file` identities. Each sheet is reviewed independently: parent pages
treat sub-sheet symbols as opaque block symbols (bbox/overlap/clearance/row-
col alignment/spacing as their own `sheet_symbol` class; no component pin-1 or
same-kind rules and no child expansion), while child pages are reviewed on
their own paper/title block. Every item/entry carries `sheet_path` and
`sheet_file`. Returns per-sheet `sheets[]` (each with `sheet_path`,
`sheet_file`, `clean`, `summary`, `violations`, `ungrouped`, `unplaced`,
`metrics`, `render`) plus aggregate `clean`, `summary`, `violations`,
`ungrouped`, `unplaced` and `metrics` (single-sheet reports keep the existing
top-level fields directly). Hard violations cover out-of-page, title-block
intrusion, symbol/sheet-symbol overlap, off-grid 1.27 mm, illegal rotation,
clearance and pin-on-other-net wire/label or non-own no-connect collisions
(a no-connect flag on its own uniquely placed pin is intentional and
exempt); `metrics` includes alignment
violations/deviations/baselines/max deviation, orientation inconsistency,
same-kind alignment, group bbox/density/blank ratio, spacing distribution,
isolated symbols, estimated crossings/wirelength and `sheet_symbols`;
multi-sheet aggregate `metrics` concatenates alignment deviations/baselines
and takes the maximum deviation across sheets. Findings use a two-tier
contract: every finding keeps its existing fields and gains `severity:
"blocking" | "advisory"`; report top level and each sheet carry
`summary.blocking_count`/`summary.advisory_count` and additive
`blocking_findings`/`advisory_findings` arrays (existing `violations`,
`ungrouped`, `unplaced` and metrics arrays remain unchanged). **Blocking**:
any `violations` entry (all hard rules above), non-empty `unplaced`,
non-empty `ungrouped`, filter mismatch/no match and `success: false`.
**Advisory**: `isolated_symbol` (power symbols and valid isolated cases are
not hidden), `orientation_inconsistency`, alignment deviations and
`same_kind_misaligned`; they stay visible with severity/counts but do not
fail `clean`. `clean` is true only when the filter matched and there are no
blocking findings; empty filters are never clean. Aggregate `clean` is true
when all selected sheets have only advisory findings, counts sum per sheet,
and any blocking finding keeps it false. `groups`
and `sheet_paths`/`sheet_path` filter the report; unmatched names are in
`unmatched_groups`/`unmatched` and `unmatched_sheet_paths`.
`alignment_violations`/`alignment_deviations` compare placement origins
(row/column baselines) within bbox-overlap candidate groups: mixed-shape
pin-mean/body-center offsets do not flag symbols that share their placement
origin, while genuine origin row/column drift beyond the fixed tolerance
still does; same-kind alignment still uses the geometry baseline and keeps
its existing rules. With
`include_image=True`, per-sheet overlays are returned as `(json_text, Image)`
(first sheet image) and, with `output_dir`, written as
`review_placement_<sheet_token>_<stem>.png` (single-sheet keeps
`review_placement_<stem>.png`); each `sheets[].render` records
`{rendered, output_path, reason}` and render failure never fails structured
fields.

#### `schematic_review_wiring(schematic_path, nets=None, include_image=False, output_dir=None, sheet_paths=None, sheet_path=None)`

**Purpose:** Strictly read-only hierarchy wiring review. Recursively reviews
every reachable sheet with `sheet_path`/`sheet_file` attribution and
per-sheet ERC/clean. Local labels are per-sheet scoped (geometric union-find
never merges same-name local labels from different child pages); cross-page
connectivity only uses global labels and hierarchical label ↔ parent sheet
pin pairs. Reports missing/mismatched hierarchical-label↔sheet-pin issues,
global-label scope (`global_labels`, `global_label_scope`),
`hierarchical_connections`, `cross_sheet_connections`, `local_label_scopes`,
`cross_sheet_unconnected` (missing/mismatched hierarchical links and logical
nets not realized by actual sheet geometry/links) and
`cross_sheet_extra_connections` (actual global/hierarchical links joining
pins from distinct logical nets), each located by `sheet_path`/`sheet_file`.
`nets` is matched once across the selected hierarchy scope (a net present on
any selected sheet is not unmatched on another), and `sheet_paths` filters
attached cross-sheet issues to selected sheets while still evaluating the
whole hierarchy; per-sheet `hierarchy_issues`/`cross_sheet_*` and `clean`
reflect the issues touching that sheet. Per sheet it compares the logical netlist baseline with
geometric connectivity (unconnected pins/nets, shorts, dangling wire ends,
missing/extra junctions), reports label issues (stacked same-point duplicates,
conflicting names on one node, invalid/misnamed/unattached labels and overlaps
with symbols/text/wires — distinct-position same-text labels are valid
connectivity and are not flagged), aesthetic metrics (wirelength, detour,
crossings, edge hugging, tight channels, unaligned stubs, label overlaps), and
embeds existing `run_erc` output unchanged (aggregated per sheet/ref/net) in
`erc`. Findings use a two-tier contract: every finding keeps its existing
fields and gains `severity: "blocking" | "advisory"`; report top level and
each sheet carry `summary.blocking_count`/`summary.advisory_count` and
additive `blocking_findings`/`advisory_findings` arrays (existing
`label_issues`, connectivity arrays, metrics and counts remain unchanged).
**Blocking**: `unconnected_pins`, `unconnected_nets`,
`multi_connections`/shorts, `dangling_wire_ends`, `missing_junctions`,
`extra_junctions`, cross-sheet unconnected (`logical_net_not_realized`)/extra
connections, hierarchy structural issues (`hierarchical_label_missing_sheet_pin`,
`hierarchical_label_shape_mismatch`, `sheet_pin_missing_hierarchical_label`;
their legacy `cross_sheet_unconnected` mirrors are not repeated in
`blocking_findings`), `label_unattached`, `stacked_label`,
`conflicting_label_names`, `invalid_label_name`, `label_overlap_wire`, ERC
unavailable or non-zero counted errors/warnings, baseline unavailable and
filter mismatch/no match. **Advisory**: `label_overlap_symbol`,
`label_overlap_text`, `long_wire`, `wire_crossing`, `edge_hugging_wire`,
`tight_channel_wire` and `unaligned_stub` remain fully visible with severity
`advisory` but do not fail `clean`. `erc` keeps KiCad's original violation
`severity` (`error`/`warning`) unchanged; the normalized ERC entries added to
`blocking_findings` carry `severity: "blocking"` and preserve the original in
`source_severity` (the severity-field collision is explicit and tested).
`clean` requires matched filters (when supplied), no blocking findings,
baseline netlist available, and ERC available with zero counted findings;
advisory-only findings keep `clean: true`, while unavailable ERC keeps the
report usable with `clean: false`. A non-empty `nets` or `sheet_paths` filter
matching nothing returns `filter_matched: false` and `clean: false`.
Aggregate `clean` stays true when every selected sheet has only advisory
findings. Top-level normalized arrays deduplicate identical canonical findings
across sheets using full-field JSON identity (distinct findings and synthetic
preconditions with different fields or `sheet_path` are retained), and
top-level counts match those arrays; per-sheet counts remain local. Legacy
detailed arrays (`hierarchy_issues`, `cross_sheet_unconnected`,
`cross_sheet_extra_connections`, `label_issues`) keep mirrors and
touched-sheet views. Overlay convention matches
placement review (`review_wiring_<sheet_token>_<stem>.png`; single-sheet
keeps `review_wiring_<stem>.png`). Review only reports — never fixes or
rolls back. Registered in the full profile only (kicad-cli netlist/ERC
dependency); plugin profile registers the file-only placement review.

#### `schematic_apply_placement_plan(plan_id, refs=None, units=None, overrides=None, sheet_paths=None, sheet_blocks=None)`

**Purpose:** Applies a reviewed plan, optionally to a `refs`/`units` subset
and with per-symbol `overrides` keyed by `"REF"` or `"REF.UNIT"` (partial
`x_mm`/`y_mm`/`rotation_deg`, snapped to 1.27 mm, rotations restricted to
0/90/180/270). Refuses unknown references, non-finite numbers and malformed
overrides without writing. Re-checks the file fingerprint (`stale_plan`),
refuses movers whose current pins touch a wire/junction/label
(`wired_symbols`), and re-validates the final merged layout for usable-page
bounds, title-block intrusion, symbol/multi-unit bbox overlap, and selected
destination pins landing within 0.01 mm of existing wires, junctions or
labels belonging to another net or with an unresolved net, or of a
no-connect flag not intentionally owned by that same pin (`pin_wire_collision`
/ `pin_label_collision` / `pin_no_connect_collision`; any violation returns
`legality_failed` and writes nothing). A no-connect flag is owned only when
the destination pin already sat on it at its current position and remains the
sole pin endpoint there, so unchanged own flags pass while a pin moved onto
another pin's flag or a destination-only flag is refused. Multi-page plans
accept `sheet_paths` page filters and
`sheet_blocks` (`SHEET:<uuid>` or bare uuid) sheet-symbol selectors, plus
`{"SHEET:<uuid>": {"x_mm": ..., "y_mm": ...}}` translation overrides (rotation
is rejected). Explicit empty/unknown/duplicate selectors, ambiguous
references across pages without `sheet_paths`, and selections matching no
mover return `invalid_argument`. All page and project fingerprints are
checked before any write (`stale_plan`); per-page revalidation and writes are
transactional, and a multi-file write failure rolls already-written pages and
`.bak` files back (`write_failed` with `rolled_back`/`pages_written`). Only
selected symbols/sheet blocks move; each written page uses the shared atomic
save plus its own byte-exact `.bak` backup and never changes electrical
content or child files. Multi-page success adds per-page `pages[]` and
`backup_paths`; single-page responses are unchanged.

---

### 3.4 Label Editing Tools

All label tools write `.kicad_sch.bak` before saving.

#### `add_label_to_schematic(schematic_path, text, x, y, angle=0, label_type="local", shape="input")`

**Purpose:** Places a local, global, or hierarchical net label at the given coordinates. A label connects all pins that touch the same label text.

**Key parameters:**
- `text` (`str`) — label text; must not be empty.
- `x`/`y` (`float`, mm) — connection point; must be on the 1.27 mm grid (the tool does not snap or validate grid alignment).
- `angle` (`int`) — 0, 90, 180, or 270.
- `label_type` (`str`) — `local`, `global`, or `hierarchical`.
- `shape` (`str`) — shape for global/hierarchical labels (`input`, `output`, `bidirectional`, `tri_state`, `passive`).

**Justify:** `(justify ...)` is derived from `angle`; it is never left at the template default.

| angle | local | global | hierarchical |
|---|---|---|---|
| 0 | `left bottom` | `left` | `left` |
| 90 | `left bottom` | `left` | `left` |
| 180 | `right bottom` | `right` | `right` |
| 270 | `right bottom` | `right` | `right` |

**Success response:** `{"success": true, "label": {"text": "SDA", "x": 100.0, "y": 50.0, "direction": "right", "label_type": "local", "shape": null}, "file_modified": "...", "backup_path": "...kicad_sch.bak"}` — `direction` describes the text orientation derived from `angle` (`0` → `right`, `90` → `up`, `180` → `left`, `270` → `down`); `shape` is `null` for local labels.

---

#### `list_labels_in_schematic(schematic_path)`

**Purpose:** Returns every net label in the schematic with its text and position. Use before placing a new label to avoid duplicates or to find a label's coordinates for deletion.

**Success response:** `{"success": true, "labels": [{"text": "SDA", "x": ..., "y": ..., "rotation": 0}, ...]}`

---

#### `delete_label_from_schematic(schematic_path, label_text, x, y)`

**Purpose:** Removes a specific label instance identified by text and position. If two labels share the same text, only the one at the given coordinates is removed.

---

### 3.5 Wire Tools

All tools in this group write `.kicad_sch.bak` before saving.

#### `schematic_plan_wiring(schematic_path, nets=None, cross_group="label", use_power_symbols=True, use_global_labels=False, wire_labeled_nets=False)`

**Purpose:** Strictly read-only net-based wiring plan on the 1.27 mm grid for a single-page schematic or any page of a hierarchical multi-sheet design. Returns a deterministic `plan_id` bound to the file/hierarchy fingerprint and sorted parameters, per-net pins/spans/edges/segments/junctions/labels/skipped/conflicts, aggregate metrics and flattened conflicts. Wires/junctions only stay within a page. Same-page local labels connect only on that page (same local name on different child pages stays separate); hierarchical labels join matching parent sheet-symbol pins; global labels and power symbols join design-wide. Parent sheet blocks/pins are routing obstacles; sheet reuse (`sheet_reuse`), cycles, missing children and contradictions return `unsupported` with `hierarchy_error`; bus objects remain `unsupported`. Recommended ordering is to place labels as net intent first, then call with `wire_labeled_nets=True` and `cross_group="wire"` to add real wires while keeping the labels; default `False` leaves label-defined nets as `existing_label` skips (`wire_labeled_nets=True` routes from wire-only clusters). Same-group pins use orthogonal wires while cross-group/ungrouped pins use one label per group-connected cluster by default (`cross_group="wire"` routes wires instead), avoiding obstacles, planned wires/labels and degenerate boxes. Nets containing power-symbol pins are skipped only when `use_power_symbols=True` (never by name substrings). Missing hierarchical endpoints and pending cross-page nets that need global labels are reported in `unresolved` (no fake local/global connectivity); `use_global_labels=True` generates safe global labels. Existing payload fields and behavior are preserved; `parameters.wire_labeled_nets` is additive for single-page and multi-page plans and is included in the plan-id hash, so deterministic/cached plan IDs are recomputed versus pre-#520 (clients must not compare old cached plan IDs). Multi-page adds `pages[]`, flattened `sheet_path`/`sheet_file` items, qualified design net names/`scope`/`sheet_paths`/per-page blocks, `parameters.sheet_paths`, top-level `unresolved` and `pages`.

---

#### `schematic_apply_wiring_plan(plan_id, schematic_path, *, nets=None, items=None, net_strategies=None, label_names=None, sheet_paths=None)`

**Purpose:** Applies a reviewed wiring plan inside fixed-order file locks after checking existence/expiry, canonical root-or-originally-supplied-child path, all page and project fingerprints, unchanged per-page pin geometry, valid non-empty selections/page filter, anonymous-only `label_names` overrides, selected-net conflicts and `unresolved` entries (`conflicts`/`unresolved` reasons reject without writing; unselected nets do not block), and pure-Python legality: per-page pin partitions plus existing named nets and design-level cross-page pin grouping under the hierarchy connectivity model must be preserved (no split, no unintended cross-page local-net merge). Apply re-plans in memory from the recorded plan parameters, including `wire_labeled_nets` (and any `net_strategies`/`label_names` overrides). Only selected new wire/junction/label nodes are appended per page atomically with each page's `.kicad_sch.bak`; any multi-file write failure rolls already-written pages/backups back (`write_failed`, `rolled_back`/`pages_written`). Existing objects, sheet symbols and child files are untouched. Multi-page success returns `applied.pages[]`/`backup_paths`/`fingerprints`; single-page responses are unchanged. See `docs/schematic-wiring.md`.

---

#### `delete_wire_from_schematic(schematic_path, start_x, start_y, end_x, end_y)`

**Purpose:** Removes a wire segment whose start and end coordinates match the given values (within floating-point tolerance). Use `extract_schematic_netlist` with `include_wire_topology=True` to obtain exact wire coordinates before calling.

---

#### `delete_junctions_from_schematic(schematic_path, points, tolerance=0.01)`

**Purpose:** Removes every junction dot that coincides with one of `points` (a list of `{"x", "y"}` dicts in mm) within `tolerance`. A point reports as found when at least one junction matches it; all junctions at a matching coordinate are removed. Use it to clear dots left behind after `delete_wire_from_schematic`.

**Success response:** `{"success": true, "deleted_count": n, "deleted": [{"x", "y"}, ...], "file_modified": "...", "backup_path": "..."}` — `"not_found": [indices]` is present only when at least one point matched nothing. When no point matches, the file is left untouched and the response is `{"error": "...", "not_found": [indices]}`.

---

#### `prune_orphan_junctions(schematic_path, dry_run=True)`

**Purpose:** Scans every junction and deletes one only when **both** conditions hold (within 0.01 mm): no symbol pin, power-symbol pin, local/global/hierarchical net label, or hierarchical sheet pin lies at the point; and at most one wire or bus segment touches it, counting a segment once whether an endpoint is there or its interior passes through.

Everything else is kept. The rule is deliberately conservative because KiCad can attach a conductor *mid-segment*, where the junction is the only thing making the connection: a pin landing on a wire's interior, two wires crossing with a junction, a bus T, and a wire ending on another wire's interior all have at most one endpoint at the point. Even two collinear wire ends are kept — a leftover dot is harmless, a broken net is not.

`dry_run=True` (default) returns `candidates` (`{x, y, wires, buses, has_pin, has_label}`, only for junctions that would be deleted) and `junction_count` without writing the file or a backup. `dry_run=False` also returns `deleted_count`, `deleted`, `file_modified`, and `backup_path`, and writes only when at least one junction is removed.

---

### 3.6 Version Tools

#### `save_project_version(project_file, keep=None, include_files=None)`

**Purpose:** Saves one project version archive so the whole file set can be restored together.

**Key parameters:**
- `project_file` (`str`) — absolute path to the owning `.kicad_pro`.
- `keep` (`int | None`) — number of archives to retain (default 10); oldest are pruned first.
- `include_files` (`list[str] | None`) — extra files to archive, such as `sym-lib-table`/`fp-lib-table`. A relative entry is resolved against the project directory (the directory containing `project_file`), not the server process cwd; absolute entries are used as given.

**Whole-project merge:** in plugin mode the tool reads the published project state (`KCAA_PROJECT_STATE_FILE`) and, when the record's `project_root` (realpath) equals the project directory and its `profile_file` equals `project_file`'s basename, merges every `pcb_files`/`schematic_files` entry into the archive. A standalone MCP server (no state variable), an invalid record, or a record naming another project silently keeps the explicit list only.

**Containment rule:** every `include_files` entry (explicit or merged) is archived only when it is an existing file whose `realpath` (symlinks resolved) is inside the project directory. A missing file, a non-file, a `..` escape, or an absolute path/symlink outside the root fails the tool call with an error naming the entry as supplied; the snapshot is never silently narrowed. Entries already covered are skipped silently. The resolved `files` list uses project-relative paths, so those names can be passed back as `include_files`.

**Archive layout:** a single `.tar.gz` at `<project_dir>/.versions/project/<project_stem>.project.<timestamp>.tar.gz`. Members are stored under their project-relative paths (`hardware/main_bus.kicad_sch`), plus `.manifest.json` with each member's SHA-256. Restore extracts every member over the project tree, and the `files` result lists the archived relative paths.

**Success response:** `{"success": true, "version_id": "...", "archive_path": "...", "created": true, "files": [...]}`

#### `restore_project_version(project_file, version_id)`

**Purpose:** Restores every file in a saved version archive over the project tree, returning the whole project to one consistent state.

**Pre-restore backup:** before extracting, the tool archives the current on-disk state of every safe file member of the selected archive (manifest, non-files, absolute paths, `..`, symlinked parents and members that resolve outside the project are refused). This is the archive's file set — including nested sheets such as `hardware/main_bus.kicad_sch` — not just the default project trio; safe members that no longer exist on disk are skipped. The backup's path and version id are returned as `backup_of_current` and `backup_version_id`, so restoring that backup rolls the edited nested file back too. Unsafe members are never extracted, cannot abort the restore, and are counted in `backup_skipped`. The source archive is excluded from retention pruning while it is being restored. Archives written before manifests existed are restored from their member list alone.

**Success response:** `{"success": true, "restored_from": "...", "backup_of_current": "...", "backup_version_id": "...", "backup_skipped": 0, "files": [...]}`

---

#### `save_schematic_checkpoint(schematic_path, label=None, note=None, iteration=None, keep=None, storage_dir=None)`

**Purpose:** Saves a whole-hierarchy schematic checkpoint: from the root (or
the discovered root when a child `.kicad_sch` is passed) every reachable
`.kicad_sch` file is stored in one JSON record with relative path, exact
bytes and SHA-256. Uses the shared bounded store (default platform data root
`kcaa/schematic_checkpoints`, `KCAA_SCHEMATIC_CHECKPOINT_DIR` override, or
explicit `storage_dir`; path-hash subdir; atomic write; newest 20 kept by
default; never inside the project). New records use `format_version` 2 with a
`files` array plus legacy root fields; old `format_version` 1 single-file
schematic records remain readable/restorable. Saving is read-only for all
schematic files and creates no `.bak`.

#### `list_schematic_checkpoints(schematic_path, storage_dir=None)`

**Purpose:** Lists saved schematic hierarchy checkpoints newest-first with
`checkpoint_id`, `created_at`, `label`, `note`, `iteration`, `sha256`,
`size_bytes`, `format_version`, `root_file`, `file_count`, `sheet_files`,
`sheets` (every sheet-symbol instance, including reused child files) and
deduplicated per-file `files` metadata (`sheet_paths` lists all instances);
read-only.

#### `restore_schematic_checkpoint(schematic_path, checkpoint_id, storage_dir=None)`

**Purpose:** Explicitly restores one whole-hierarchy checkpoint. Validates
format version, checkpoint id/record id, hierarchy binding, every file's
safe relative path and size/SHA-256 (including same-length corruption) before
writing any file; unknown/invalid/corrupted/format-mismatched/hash-mismatched
checkpoints return structured errors (`format_mismatch`, `hash_mismatch`, …)
and write nothing (no `.bak`). On success all hierarchy files are written
atomically under per-file locks with `<file>.bak` pre-restore backups; any
write failure rolls back every file (never a half-restore). There is no
automatic pick/best/restore. PCB checkpoint behavior remains
`format_version` 1 and validates that version on restore too.

---

### 3.7 Project Tools

#### `create_project(project_dir, name, *, board_layers=2, create_lib_tables=False, overwrite=False)`

**Purpose:** Creates a minimal KiCad 10 project skeleton so a design can start from an empty directory without the GUI: `<name>.kicad_pro` (meta record, default design-rule minimums, `Default` net class 0.2 mm clearance / 0.25 mm track width, and the root `schematic.top_level_sheets` entry with the root schematic filename and matching top-level UUID), `<name>.kicad_sch` (empty root sheet with a fresh UUID, empty `lib_symbols`, `sheet_instances` page 1) and `<name>.kicad_pcb` (empty two-copper-layer board, F.Cu/B.Cu plus the standard user layers, no footprints or tracks). Every file is replaced atomically.

**Key parameters:**
- `project_dir` (`str`) — destination directory; created when missing and validated against the path trust roots.
- `name` (`str`) — file stem; must be a single path component (no `/`, `\` or NUL; not the special names `.` or `..`).
- `board_layers` (`int`) — only `2` is accepted; other copper stacks are tracked in issue #457 (`set_board_layer_count`).
- `create_lib_tables` (`bool`) — also write empty project `sym-lib-table` / `fp-lib-table`.
- `overwrite` (`bool`) — copy each existing target to `<file>.bak` before writing.

**Policy:** bare `file_mutation` — no framework auto-snapshot and no dirty marking, because the tool creates a brand-new file set (nothing to snapshot, no open document to reload). The per-file `.bak` copies taken under `overwrite=True` are its safety mechanism, matching the `create_symbol` / `create_symbol_library` precedent.

**Idempotency / conflict:** when every target already exists *as a file* and `overwrite=False`, nothing is written and the files are reported under `skipped` (identical bytes, no `.bak`). A partially present skeleton returns `{"success": false, "error": ..., "existing": [...]}` without writing anything. A target path that exists as a directory (or any non-file) is refused the same way before anything is written, with or without `overwrite`.

**Success response:** `{"success": true, "project_path": "...", "files": {"project", "schematic", "board"}, "created": [...], "skipped": [...]}` — `backups` is added when `overwrite=True`.

---

### 3.8 PCB route plan / preflight / replan / execute (soft-corridor default, issues #540/#543)

**Board format policy (issue #550):** KiCad-AI-Assistant supports **KiCad 10
boards only** and does not convert legacy formats.  `pcb_route_plan`,
`pcb_route_preflight`, `pcb_route_replan`, `pcb_route_execute` and the shared
query/zone tools (`list_nets`, `get_ratsnest`, `list_zones`, `add_zone`,
`delete_zone`) detect the board version and dialect markers before using the
board: pre-KiCad-10 version headers (`< 20251028`), numbered net references
(`(net 0 "")`, `(net 1 "GND")`, etc. in pads/footprints/nets), and
board/object-level `(tstamp ...)` ids outside footprints (zone tstamps are
`zone_tstamp_id`) are unsupported even when the header claims a KiCad 10
version; legacy `(tstamp ...)` tokens local to a footprint from an allowed
`.kicad_mod` seed are ignored.  Such calls return a structured error with `success: false`,
`reason: "unsupported_board_format"`, `board_version`/`detected_version`,
`format_dialect`, `detected_dialects`, `error` and `suggestion`, and write no
board/`.bak`/checkpoint.  A board that contains pads/nets but whose net
extraction yields zero nets fails the same way instead of returning an empty
`all_routed`/`fully_routed` success.  `list_zones` returns only zones with a
valid non-empty stable `(uuid "...")` id (zones without one are omitted, never
reported as `uuid: ""`); `delete_zone` rejects empty/whitespace `zone_uuid`
with `reason: "invalid_argument"`, duplicate/ambiguous ids with
`reason: "ambiguous_zone_uuid"`, and unknown ids with `reason: "not_found"`,
deleting and writing nothing on any rejection.  A zero-subnet plan executes as
a no-op (`written: false`, `checkpoint_id: null`) and creates no checkpoint.

`pcb_route_plan(pcb_path, nets=None, options=None, include_congestion_map=False, include_detailed_guide=False, max_hotspots=5)` is read-only (no board/schematic writes, no `.bak`) and returns:

- top level: `success`, `plan_id`, `pcb_path`, `net_selection`, `options`, `detail` (`"soft"` default / `"full"` with `include_detailed_guide=True`), `summary`, `nets`, `subnets`, `unrouted` (plus `congestion_map` only when `include_congestion_map=True`).  `include_congestion_map` and `include_detailed_guide` are strict JSON booleans: only `true`/`false` are accepted; strings (`"yes"`/`"true"`/`"false"`/`"1"`), ints (`1`/`0`), floats, `null` and lists are rejected at the MCP schema boundary before planning (no plan stored, board untouched); direct calls return `{"error": "include_... must be a JSON boolean (true/false); ..."}`.
- `summary`: `iterations`, `converged`, `stopped_reason` (`converged`/`max_iterations`/`stagnant`), `overflow_trend`, `iteration_history`, `max_iterations`, `stagnation_patience`, effective `options`, `total_overflow`, `assigned`, `unassigned`, `all_routed`, `nets`, `pitch_mm`, `origin_mm`, `layers`, `routing_order`, and `hotspots` (`layer`, `region`, `mm`, `overflow`, `usage`, `capacity`, `affected_nets`, `pads`, `nearby_refs`; capped at `max_hotspots`);
- `nets`: per-net soft intent (`net`, `status`, `priority`, `difficulty`, `estimated_cost`, `allowed_layers` ordered board-stack union of planned corridor layers, `preferred_layers` corridor traversal order, `via_budget` planned transition sum, `via_preference`, `subnets`, `pads`, `topology{edges,steiner_points}`, `corridors`, `hotspots` all matching overflow edges, `unrouted`);
- `subnets`: per-subnet soft intent (`subnet_id`, `net`, `from`, `to`, `status`, `steiner_branch`, `priority`, `difficulty`, `estimated_cost`, `corridor{pitch_mm,origin_mm,regions,soft_margin_mm}`, `allowed_layers` ordered board-stack corridor layer subset, `preferred_layers`, `via_budget` planned corridor transitions, `via_preference`); unrouted entries have empty corridor/allowed/preferred layers and zero via budget;
- `unrouted`: soft intent fields plus `reason`, machine-readable `reason_code` (`no_region`, `pad_isolated`, `steiner_branch_incomplete`, `no_path` or `unrouted`), `pads`, `nearby_pads`, `nearby_refs`, `hotspots` (all matching overflow edges), `failure_category`, `failure_group`, `suggested_action` selected from the reason code/refined taxonomy, and `failure_context{nets,pads,refs,hotspots}`.  Pad access uses every region cell overlapped by the pad's own copper when the centre cell is isolated by its clearance-buffered obstacle (large SMD / THT connector pads on grid lines).  Synthetic Steiner legs are planned all-or-nothing per connected branch group: if any leg is unrouted, all sibling legs are reported unrouted with `reason_code="steiner_branch_incomplete"` and withheld from execution (even when explicit waypoint overrides are supplied), so `pcb_route_execute` returns `status: "unrouted"` and writes no dangling partial branch.

The default response intentionally has **no** dense per-node `anchors`, `layer_sequence`, `via_points` or legacy `cost`.  `include_detailed_guide=True` adds those legacy fields for debug/backward inspection.  `options` accepts only `track_width_mm` and `clearance_mm` (required) plus `pitch_mm`, `via_diameter_mm`, `via_penalty_mm`, `history_growth`, `max_iterations` (default **10**), `stagnation_patience` (default **4**; positive int, bool/<=0 rejected), `pres_fac_init`, `pres_fac_mult`, `pres_fac_cap`; unknown keys/values return `{"error": ...}`.  `track_width_mm` and `clearance_mm` propagate into every Stage-C `RouteRequest` built by `pcb_route_preflight`/`pcb_route_execute` (soft corridor, explicit overrides, selectors, replanned plans) as `width`/`clearance`: resolvable project rules combine with the explicit value as `max(project_clearance, explicit_clearance)`, a board with no `.kicad_pro` or no design-rules section uses the explicit plan clearance directly (reference `.kicad_pcb`-only boards route), a malformed `.kicad_pro` (unreadable/non-UTF-8, invalid JSON, explicit `null`/non-object nested sections, or non-numeric known design-rule values) still fails loudly, and the absence of both project rules and explicit clearance returns an actionable error naming `clearance=` and `options.clearance_mm`.  Deterministic ordering: `subnets`/`unrouted` by `(net, from, to)`; `priority` ranks planned subnets by `(-difficulty, -estimated_cost, subnet_id)`; `difficulty = round(estimated_cost / max(1, (len(path)-1)+len(vias)), 6)`.  Iteration control is deterministic and read-only: small-budget `plan -> review -> adjust -> plan` loops work by re-calling the tool with adjusted options.  Failure taxonomy: every planning `unrouted` entry and every actionable execution/preflight failure carries specific `failure_category` plus a normalized `failure_group` (only when evidence supports a geometric/routing cause; operational `postcheck_failed`, `write_failed`, `external_conflict` and cancelled/rolled-back `cancelled` keep `failure_group: null` with operational suggested actions) in `pad_escape_blocked`, `planner_region_graph_gap`, `obstacle_blocked`, `clearance_violation`, `layer_via_restriction` or `corridor_exhausted` (unknown fallbacks `planning_unrouted` / `route_failure`); clearance (final DRC audit/clearance/spacing) and obstacle (`No obstacle-avoiding path`, blockers/keepouts/board edge) evidence is classified before any layer/via heuristic so generic layer names like `on layer F.Cu`/`layer=F.Cu` do not become `layer_via_restriction`; execute and preflight pass the same `RouteFailure.detail` evidence; existing specific execution categories are preserved (`outside_corridor` -> `corridor_exhausted`; `layer_not_allowed`/`via_budget_exceeded`/`via_site_unavailable`/`via_transition_not_allowed`/`via_violation` -> `layer_via_restriction`; `waypoint_violation` -> `corridor_exhausted`), with linked hotspots/pads/refs in `failure_context` and a specific `suggested_action`.

`pcb_route_preflight(plan_id, pcb_path, selector=None, overrides=None)` is read-only (query policy; no snapshot/dirty): it is a **per-entry dry run** using the same plan/board binding, selector/override schema and per-entry Stage-C request/soft-corridor gates as `pcb_route_execute`, holds the per-board route lock, and writes nothing (no board bytes/mtime change, `.bak`, checkpoint, or plan mutation/pruning; expired entries are unavailable without eviction).  Preflight does not enforce execute's Steiner branch-group all-or-nothing rules (partial selection, group-leg `skip`, mixed executed/non-executed groups) or branch-level atomic commit/postcheck, so one leg of a complete branch may preflight `feasible` while `pcb_route_execute` refuses the partial selection or stages the whole group atomically; execute enforces those group rules.  Per result: `subnet_id`, `net`, `feasible`, `status` (`feasible`/`blocked`/`skipped`), `blocking_class` (`planning_unrouted`/`not_realizable_by_pns`/`actionable_constraint` or `None`), `blocking_reason`, `reason_code` (where applicable), `failure_category`, `failure_group`, `suggested_action`, `corridor`, `allowed_layers`, `preferred_layers`, `via_budget`, `pads`, `refs`/`nearby_refs`, `hotspots`, `failure_context` and route evidence when available.  Top level: `success: true`, `plan_id`, `pcb_path`, `dry_run: true`, `written: false`, `board_sha256_before`, `board_sha256_after`, `board_unchanged: true`, `summary` counts (`total`, `feasible`, `blocked`, `skipped`, `planning_unrouted`, `not_realizable_by_pns`, `actionable_constraint`) and `results`.  Invalid args/unknown plan/selector/stale/board-changed return `success: false` with stable reason (`invalid_argument`/`plan_not_found`/`stale_plan`/`board_changed`) and no writes.  Cancellation during the PNS dry-run or a gate returns structured `success: false`, `reason: "cancelled"`, `dry_run: true`, empty results and unchanged board hashes (protocol `asyncio.CancelledError` still propagates).

`pcb_route_replan(plan_id, pcb_path, subnet_ids=None, options=None)` is read-only (query policy; no copper/`.bak`/checkpoint writes): `subnet_ids=None` selects all remaining non-executed entries; an explicit list must be non-empty strings known to the plan and may not contain executed ids (rejected with `invalid_argument`); duplicate requested ids are deduped in plan order.  Steiner branch groups are all-or-nothing: an explicit selection intersecting a group must include all non-executed sibling legs together, and a mixed executed/non-executed group is refused with `invalid_argument` (no partial group can be replanned; create a fresh `pcb_route_plan` after review), leaving the plan/board unchanged.  Existing and rebuilt plan entries are validated as a full list before selection/dict conversion: duplicate `subnet_id`s fail with `reason: "replan_failed"`, an actionable error naming the duplicate id/count, and structured `validation_errors`/`duplicate_subnet_ids`/`duplicate_subnet_id_counts`/`duplicate_entry_count` (never collapsed into an empty `missing:` inconsistency), leaving plan/board/registry unchanged.  Valid unique-ID solo non-Steiner subnets and complete Steiner groups replan normally while preserving executed copper and never auto-executing.  `options` is a partial dict merged over `plan.options` and validated before any mutation; only Stage-B negotiation keys may change (`max_iterations`, `stagnation_patience`, `pres_fac_init`, `pres_fac_mult`, `pres_fac_cap`, `history_growth`, `via_penalty_mm`), while structural Stage-A keys (`pitch_mm`, `track_width_mm`, `clearance_mm`, `via_diameter_mm`) and unknown keys are rejected with `invalid_argument` and actionable guidance to create a fresh `pcb_route_plan`.  Reuses the existing Stage-A grid/map and recomputes Stage B only for selected remaining entries (structural Stage-A options are rejected rather than shifting unselected corridors), preserves `plan_id`/board binding/`created_at`/executed set/successful copper/unselected entries, and returns `success`, `plan_id`, `pcb_path`, `replanned_subnet_ids`, `superseded_subnet_ids`, `superseded_entries` (`subnet_id`, `old_status`/`new_status`, `old_failure_category`/`new_failure_category`), updated `options`/`summary`/`nets`/selected `subnets`/`unrouted`, `executed_subnet_ids`, `written_ids` (`[]`), `failed_ids`, `remaining_ids` and aliases `written_subnets`/`failed_subnets`/`remaining_subnet_ids`.  Unmatched new decomposition returns `reason: "replan_failed"` with the plan unchanged; no automatic execute or DRC loop.  Replan never prunes the plan registry: error paths and expired plans (`plan_not_found`) leave every entry unchanged, and successful replan mutates only the target plan after validation.

Plan subnet IDs, pad resolution and validation (#553): a logical pin is one `(footprint, pad_number)` pair.  Pad deduplication is scoped per footprint and consumes only a net-connected candidate with a valid center and copper on board layers; a netless/malformed first same-number pad never shadows a later connected pad.  Empty/whitespace net names (`(net "")`, e.g. netless NPTH mounting-hole pads) are parsed as netless for plan scope, pad decomposition, reference connectivity and net selection, so they never produce plan entries; their physical pad/drill obstacles remain in the world model but carry `net=None` and are not matched or filtered by a net filter, so they still block foreign-net routing.  Explicit `nets` must contain real non-empty net names (`nets=[""]` returns the existing unknown-net error and creates no plan).  Multi-pad same-number footprints (mounting-hole thermal pads, connector shields, edge-connector fingers) collapse to the first valid same-net pad *instance*, whose exact center/layers are used by Stage B while Stage C net-aware center/size/rotation/net/raw-node and candidate lookups prefer the same net-matching pads (net preference precedes layer filtering) and skip malformed pads without a resolvable center consistently, so Stage B and Stage C agree and never emit a degenerate self-pair (`net:X.Y->X.Y`) or duplicate `subnet_id`.  A net whose pads collapse to one logical pin is not planned; `summary.assigned`/`unassigned` and per-net `subnets`/`pads` count the unique logical subnets/pins.  Same-number pads assigned to different nets in one footprint (KiCad jumper duplicate-pad pattern) are not disambiguated end-to-end: `pcb_route_plan` fails explicitly with `success: false`, `reason: "conflicting_duplicate_pad_numbers"`, actionable `error`, `conflicts` (`ref`/`pad`/`nets`) and `conflict_count` (never silently dropping a net or reporting `all_routed: true`).  Reference tracking covers all footprints with non-empty references, including padless footprints: duplicate references fail when any group member has a net-connected pad (all-netless groups remain allowed), and missing/empty references fail for net-connected footprints, with `success: false`, `reason: "ambiguous_footprint_reference"`, `footprint_reference_errors` (`code` `missing_reference`/`empty_reference`/`duplicate_reference`, `reference`, footprint index/indices) and `footprint_reference_error_count`.  Duplicate `subnet_id`s are rejected before dict conversion: `pcb_route_plan` returns `success: false`, `reason: "duplicate_subnet_id"`, `error`, `validation_errors` (`code: "duplicate_subnet_id"`, `subnet_id`, `count`, `message`), `duplicate_subnet_ids`, `duplicate_subnet_id_counts` and `duplicate_entry_count`.  Malformed raw assignment entries return `success: false`, `reason: "invalid_plan_entry"`, `error`, structured `validation_errors` (`code`, `section`, `index`, `issues`, `message`) instead of a raw exception.  All these error paths create no plan and leave the board untouched.

`pcb_route_execute(plan_id, pcb_path, selector=None, overrides=None)` executes Stage C from the plan registry.  Default execution hands each subnet's **soft region corridor** to PNS as sparse tolerant waypoint gates plus one required via gate per corridor layer change.  PNS owns the actual path geometry, local detours, waypoint-gate tolerance and via-site micro-shift within tolerance; the corridor fixes the layer sequence and via count (`via_budget` = planned transitions), while extra layer/via freedom remains out of scope.  The route must stay within the corridor tube (`soft_margin_mm`, one grid pitch), the corridor's `allowed_layers` set and `via_budget`.  Missed waypoint gates are informational; a via gate with no DRC-clean site or a transition excluded by `via_pairs` returns `route-failure` with `failure_category` `via_site_unavailable` or `via_transition_not_allowed`, `failure_group` `layer_via_restriction` and `suggested_action`.  There is no automatic re-negotiation/retry/rework or automatic restore.  `overrides` accepts `skip`, explicit `waypoints` (replaces the soft corridor for that subnet with the legacy anchor-chain contract), `layer_hint` (only together with explicit `waypoints`; otherwise `invalid_argument` because the soft corridor fixes layer sequence) and `via_pairs` (restricts transitions; cannot rewrite corridor sequence); unknown keys/ids/kinds/values return `{"success": false, "error": ..., "reason": "invalid_argument"}` without writing.  Per-subnet failure records keep the existing `status`/`reason`/evidence shape and add `failure_category`, evidence-backed `failure_group` (or `null` for operational `postcheck_failed`/`write_failed`/`external_conflict`/`cancelled`), `suggested_action` and linked `failure_context`/`hotspots`; corridor/layer/via-budget failures add `outside_point` or `disallowed_layers` / `via_count` / `via_budget` plus `route`.  After validation and the stale check, execute captures `board_sha256_before` from the pre-call board bytes and lazily saves a byte-exact automatic checkpoint under the route lock immediately before the first actual copper write (`save_checkpoint`, label `pcb_route_execute`, default storage outside project); save failure aborts before the write with `reason: "checkpoint_failed"` and no board/`.bak` change; calls that write no copper create no checkpoint and report `checkpoint_id: null` with no-checkpoint guidance.  Completed/partial/cancelled/error/external-conflict responses with a write carry `checkpoint_id`, `checkpoint_sha256`, `board_sha256_before`/`board_sha256_after` (plus `board_hash_*` aliases), `restore_tool: "restore_pcb_checkpoint"` and `restore_guidance` (early validation/stale failures return `checkpoint_id: null` and no-checkpoint guidance; external conflicts warn to review the external save first and never auto-restore over it).  All return paths include consistent `written_subnets`/`written_ids`, `failed_subnets`/`failed_ids`, `remaining_subnet_ids`/`remaining_ids` aliases.  `pcb_route_pad_to_pad`, `pcb_route_points` and `pcb_route_diff_pair` contracts are unchanged.  P2 placement-routing feedback/evaluation metrics remain out of scope; the merged baseline already includes the THT/Steiner planning fixes, strict boolean option validation (`StrictBool`) and version `0.2.17`, with no automatic DRC→rework loop or one-shot convergence requirement.

Atomic Steiner branch group execution (issue #559): all legs of each
connected synthetic `#steiner` branch group (the same grouping used by
plan/replan) are routed sequentially against one working in-memory board
snapshot (base board plus earlier legs' staged copper/shove displacements,
visible to later via placement and via-check validation), staged together
(segments/arcs/vias and displaced tracks) and committed in
one `_commit_board_with_postcheck` call (one save, one backup path, one
branch-level postcheck) — intermediate `#steiner->#steiner` legs are never
written alone.  Complete shared-root branch topology is valid: sibling legs
launching from the same synthetic `#steiner` root on the same net/layer
(matching width for track copper) have their shared initial trunk
segments/arcs and identical same-net vias along the trimmed prefix
(matching position, diameter, drill and layer set) trimmed/deduplicated
from later legs and written once before staging; later-leg result geometry
lists carry only their remaining unique copper, with logical start/end
points preserved and deterministic ordering, and `via_sites`/`layers_used`
are recomputed to match the retained copper.  A group leg with no usable
copper left after dropping zero-length/sub-tolerance geometry is rejected
atomically (`steiner_branch_aborted` with
`failure_kind: "steiner-branch-empty-leg"`) rather than reported written.
Before commit a
defense-in-depth combined-board audit checks staged group copper against
final-board foreign-net obstacles (including displaced foreign tracks) with
the plan clearance and rejects positive-length collinear same-net track/arc
overlap (self-overlap, divergence overlap, duplicate injected copper or
pre-existing base copper) and duplicate identical same-net vias; zero-length
point contacts such as crossings/T-junctions are outside this overlap
audit.  Clearance failure returns `route-failure` with
`reason_code`/`failure_category`/`failure_group: "clearance_violation"` and
staged coverage mismatch returns `route-failure` with
`steiner_branch_aborted`, both writing nothing.  The
branch postcheck verifies the staged leg ID set equals the expected complete
group, copper-island partitioning for each involved net
(`copper_components`/`_connectivity_error`: no split, no island increase,
no isolated new island; zero-initial-copper nets may form one island), and
that every resolved real plan pad centre and synthetic `#steiner` point is
connected to one common anchor per net, with no dangling new track/arc
endpoint and layer-aware expected endpoints (multilayer pads accept their
copper layers, a via may join a layer it spans, and a wrong-layer free
endpoint at a planned point is rejected precommit); per-leg
corridor/layer/via/waypoint checks remain.  Groups are
all-or-nothing:
partial selector selection returns per-selected-leg `route-failure` with
`reason_code`/`failure_category: "steiner_branch_partial_selection"`;
`skip: true` on a leg returns that leg `skipped`/`skipped_by_override` and
siblings `route-failure`/`steiner_branch_aborted`; a malformed leg keeps
`invalid_plan_entry` with siblings `steiner_branch_aborted`; a mixed
executed/non-executed group returns selected executed legs
`skipped`/`already_executed` and non-executed legs `route-failure`/
`steiner_branch_mixed_executed`; withheld/unrouted incomplete groups keep
`unrouted`/`steiner_branch_incomplete`; any leg routing/corridor/via/waypoint
failure keeps that leg's real status/reason and marks siblings
`route-failure`/`steiner_branch_aborted`; group commit/postcheck failure
restores pre-branch bytes and reports all selected group legs
`postcheck-failed` (or `write-failed`), never `written`; a postcheck restore
failure reports `partial_write: true` with the surviving backup path/warning.  These
`steiner_branch_*` codes are operational (`failure_group: null`) with
`suggested_action`; `clearance_violation` maps to `failure_group:
clearance_violation`.  Results are one per selected entry in canonical
selection/plan order.  No partial/dangling branch remains and no checkpoint
is created when failure occurs before a commit; previously committed
non-group entries stay written and later selected entries continue.  A full
group commit records all its legs in `written_ids`/`plan.executed` and
advances the board identity once; selecting/replanning remaining non-group
entries afterwards succeeds normally (no false mixed-group refusal), while
a mixed executed/non-executed group remains refused by `pcb_route_replan`
with `invalid_argument` and unchanged plan/board.  Execute responses include
the `skipped_ids` alias (`= skipped_subnets`) alongside `written_ids`,
`failed_ids` and `remaining_ids`.

Malformed-entry and no-write clarifications (issue #548): malformed or
incomplete route-plan entries (including non-finite/huge numeric path/via
cells or endpoint coordinates) never leak a raw `IndexError`/traceback or
abort selected sibling subnets.  `pcb_route_preflight` returns a per-subnet
`blocked` record and `pcb_route_execute` a per-subnet `route-failure` record
with `reason_code`/`failure_category: "invalid_plan_entry"`, `failure_group:
null` and actionable `suggested_action`; unexpected router exceptions return
per-subnet records with `failure_kind: "internal-error"`.  `pcb_route_execute`
creates no checkpoint when no copper write occurs (reporting
`checkpoint_id: null` and no-checkpoint `restore_guidance`), creates the
byte-exact checkpoint lazily immediately before the first actual write, and
aborts before any write with `reason: "checkpoint_failed"` if that save fails.
The board identity is re-checked immediately before checkpoint creation; a
foreign change before/during the checkpoint read discards any just-created
checkpoint file and returns `reason: "external_conflict"` with
`checkpoint_id: null` and no-checkpoint/external-save guidance.
`pcb_route_replan` validates existing entries before selection/filter building
and every rebuilt plan entry, and returns `reason: "replan_failed"` with the
plan unchanged (entries, options, executed set, assignment, map payload,
`created_at`, identity) if existing/selected entries are missing,
incomplete/malformed, duplicated or inconsistent.

### 3.9 Manual PCB routing primitives (issue #561)

`pcb_route_pad_to_pad(..., clearance=None)` and
`pcb_route_points(..., clearance=None)` accept an optional top-level
`clearance` (`number | null`, default `null`) propagated to
`RouteRequest.clearance`; the parameter is appended after existing
parameters so positional/keyword callers stay compatible.  The schema is
strict: MCP schema validation rejects booleans and strings (for example
`true` or `"0.2"`) before the handler with an MCP validation error
(`ToolError`), not the structured error payload.  Admitted numeric values
such as `0` or negative numbers reach the handler and return the
structured `{"error": "clearance must be a positive finite number, got
..."}` before any board lock/lookup/write, leaving the board
byte-identical (no `.bak`/checkpoint).  Direct calls bypass MCP schema
coercion and return that same structured error for all invalid values
(booleans, `<= 0`, NaN/inf, non-numeric/string); standard JSON cannot
represent NaN/inf, and the FastMCP client sends `null` for them.  `None`/
omitted (default) is accepted and preserves the existing design-rule-only
lookup and actionable `Cannot determine clearance` error.  With resolvable
project design rules the effective clearance is
`max(project_clearance, explicit_clearance)` (never smaller than either);
when project rules are unavailable (no `.kicad_pro` or no design-rules
section) the explicit value is used directly; a malformed/corrupt
`.kicad_pro` still fails loudly.  The missing-clearance error names
`clearance=` on both manual tools, `options.clearance_mm` when creating a
plan with `pcb_route_plan` (`pcb_route_preflight`/`pcb_route_execute` use
the plan's stored options, and `pcb_route_replan` cannot change Stage-A
options), and `RouteRequest.clearance` for direct router use.  Both tools
also resolve and enforce effective board-edge copper clearance (see 3.10).
The explicit clearance gate covers actual round-capped track copper
(including foreign track endpoints) for PNS placement, shove displacement
and the final audit; an unsatisfiable route returns the existing structured
`{"error": ...}` failure (with `failed_path` when available) and writes
nothing (#568).
The `options` contract (`via_pairs`, `turn_penalty`, `layer_hint`),
connectivity guards, waypoint/dry-run behavior and write/backup semantics
are unchanged.  `pcb_route_diff_pair` is unchanged: its `gap`/`via_gap` are
coupled pair spacing, not board clearance, and its board clearance still
resolves only from project design rules (no explicit fallback; no-project
boards remain unsupported for pair routing).

### 3.10 Board-edge copper clearance (issue #560)

`options.edge_clearance_mm` is an optional finite non-negative non-boolean
Stage-C plan option (also accepted by `pcb_route_replan`; unknown
keys/invalid values still return `{"error": ...}`).  Required options remain
only `track_width_mm` and `clearance_mm`.  Effective edge clearance is
`max(project_copper_edge_clearance, edge_clearance_mm)` when project design
rules resolve; project rules alone use the project value; when project rules
are unavailable (no `.kicad_pro` or no rules section) the explicit value
applies, otherwise KiCad's default 0.5 mm.  Malformed `.kicad_pro` fails
loudly.  The effective value is reported as `edge_clearance_mm` at the plan
top level and summary, on every preflight result and execute result/top
level (and via `RouteResult.edge_clearance`); `pcb_route_replan` reports it
and allows changing it.  Stage-C tracks, arcs, waypoint/branch junctions and
vias keep their copper edge (`width / 2 + edge_clearance`; via radius plus
edge clearance) inside the Edge.Cuts outline and away from cutouts, while
endpoint pad-zone exemptions for edge-mounted pads are preserved; `check_vias`
uses `max(project_edge, edge_clearance_mm)`.  Unavoidable edge constraints
fail per subnet with `failure_category: "board_edge"`,
`failure_group: "clearance_violation"`, `failure_kind: "board-edge"` and
`constraint: "board_edge"` (preflight `blocking_class:
"actionable_constraint"`), write no violating copper, preserve checkpoint and
rollback semantics, and trigger no automatic retry/rework loop.
`pcb_route_pad_to_pad` and `pcb_route_points` route through
`auto_route_pair`, so they resolve and enforce this same effective board-edge
rule (project `copper_edge_clearance` or default 0.5 mm; malformed
`.kicad_pro` fails loudly).  **Out-of-scope limitation:**
`pcb_route_diff_pair` remains outside #560's Stage-C edge enforcement — its
corridor tracks are confined only by the pair envelope against the board
outline (no additional project/default edge clearance), and paired-via
validation uses project `copper_edge_clearance` only (no 0.5 mm fallback or
explicit edge rule).  Use `pcb_route_pad_to_pad`/`pcb_route_points` or Stage-C
plan/execute when strict board-edge clearance is required.

---

## 4. Deferred Capabilities

| Capability | Reason deferred | Target milestone |
|---|---|---|
| `list_projects` | Plugin provides active-project context directly; the profile exposes `get_project_structure` instead (see README) | Review after initial plugin is stable |
| `open_project` | KiCad plugin manages project opening directly | Not applicable |
| `get_drc_history` | Tool removed; DRC history is not exposed in the plugin profile | Not planned |
| `generate_pcb_thumbnail`, `generate_thumbnail_with_cli` | `kicad-cli` dependency | Separate milestone |
| `get_bom`, `export_bom_csv` | `kicad-cli` dependency | Separate milestone |
| All pattern tools (`pattern_tools.py`) | Not needed for direct editing workflows | Optional future addition |
| `validate_project` | Superseded by netlist inspection tools for editing validation | Review later |
| `validate_project_boundaries`, `generate_validation_report` | Module deleted in #239; it was never registered and could not be imported (missing utils) | Not applicable |
| PCB edit / query / routing / zone / group tools | Shipped in later milestones; see README *Available Tools* | Shipped |

---

## 5. Context Passed by the Plugin

The plugin renders the canonical project record (see
[project_state.md](project_state.md)) into the system prompt:

```
## Active KiCad Context
Project root: /path/to/project
Project file: /path/to/project/project.kicad_pro
Schematic files:
- /path/to/project/project.kicad_sch
- /path/to/project/hardware/main_bus.kicad_sch
PCB files:
- /path/to/project/hardware/main.kicad_pcb
```

Manifest entries are absolute paths under `Project root`. The block names no
"current" file: the state tracks the project, not editor focus. Pass one of
the listed schematic/PCB paths as the explicit path argument; the LLM must
ask the engineer which file to edit when the decision is ambiguous. When the
record is missing or invalid the whole block is omitted.

### 5.1 Project resolution failures

Project-relative paths are resolved from the same record, with no fallback
search:

- a path inside `project_root` resolves to the record's `profile_file`;
- a path outside the current project is refused with an error naming the
  active `<project_root>` — another project's `.kicad_pro` is never adopted;
- with no valid record, or when the recorded project file has disappeared,
  resolution fails with a message telling the user to reopen the panel and
  retry;
- the same rules back the pre-edit and Auto Route snapshots: a snapshot that
  cannot name the whole project fails before any edit instead of degrading
  to the touched file alone.

---

## 6. Error Handling Contract

- **All tools** return `{"success": false, "error": "<human-readable message>"}` on failure. A missing `success` key should be treated as a failure.
- The LLM **must check `success`** before using any other fields in the response. Do not assume a tool succeeded because it returned a dict.
- If a file write fails mid-save, the backup at `<schematic_path>.bak` remains valid and can be used for recovery.
- The LLM should **report errors clearly to the engineer** rather than silently retrying or continuing with a partial state. Include the `error` string verbatim in the message to the user.
- If `success` is `false` after `add_symbol_to_schematic` or a wire edit, do not attempt further edits that depend on that operation.
