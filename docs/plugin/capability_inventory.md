# Capability Inventory

This document records the **keep / defer / remove** classification for the tools enumerated below, which are part of the plugin-facing profile as it stands today. It covers the schematic/symbol editing surface with its symbol and footprint library tools, plus the project and DRC rows that were formerly deferred or removed. The rest of the plugin profile — PCB editing, query, routing, zones, placement and groups, hierarchical sheets, no-connect flags, versioning, skills, ERC and KiCad IPC — is not enumerated here. The README's *Available Tools* tables document the **full server surface**, including full-profile-only tools such as `list_projects`; the plugin profile is not limited to what is listed here: §1.1 lists the part of that profile this document classifies; the remaining areas above are documented in the README, and `kicad_plugin/tool_registry.py` holds the profile's per-tool policies.

---

## 1. Tools

### 1.1 Keep — plugin-facing surface (36 tools)

Every tool listed here is registered by the plugin profile, grouped by area; the profile's other areas (e.g. PCB, sheets, no-connect, versioning, skills, ERC, KiCad IPC) are out of scope for this document and documented in the README. `run_drc_check` runs headless `kicad-cli pcb drc` (read-only by default; `persist_refill=True` on KiCad 10+ writes the refilled board); the rest edit files directly (skip or `sexpdata`; no `kicad-cli`).

#### Netlist / Inspection (`netlist_tools.py`)

| Tool | Purpose |
|------|---------|
| `extract_schematic_netlist` | Read connectivity and components from one `.kicad_sch` file |
| `find_component_connections` | Find all nets connected to a specific component reference |

These are **read-before-edit** tools. The LLM must call at least one of these before making changes to understand existing connectivity.

#### Symbol Index (`symbol_tools.py`)

| Tool | Purpose |
|------|---------|
| `sync_symbol_index` | Build or refresh the SQLite symbol search index |
| `get_symbol_sync_status` | Check whether the index is current |
| `search_library_symbols` | Full-text search across all indexed symbol libraries |
| `get_library_symbol` | Get full definition of one symbol by library + name |
| `list_symbol_libraries` | Enumerate all known `.kicad_sym` libraries |
| `list_library_symbols` | List all symbols in one library |
| `get_symbol_index_stats` | Return total library / symbol counts |
| `get_library_symbol_pins` | Get pin list for a symbol |

These are read-only tools. They must be used when the LLM is asked to add a component so it can find the correct library name and symbol name before calling `add_symbol_to_schematic`.

#### Component and Label Editing (`symbol_edit_tools.py`)

| Tool | Purpose |
|------|---------|
| `add_symbol_to_schematic` | Place a new symbol at a given position |
| `create_symbol` | Define a new symbol into a symbol library (definition only — no schematic placement) |
| `remove_symbol_from_schematic` | Remove one or more symbols by reference |
| `set_symbol_property` | Update any property and/or the DNP, BOM, board and simulation flags on one or more components (batch, partial-apply) |
| `update_schematic_symbol_pin` | Rename a pin number/name in a schematic's cached `lib_symbols` copy |
| `update_schematic_symbol_from_library` | Replace a schematic's cached `lib_symbols` definition with the current library version (definition only) |
| `list_symbol_properties` | Read all properties and the DNP/BOM/board/simulation flags of one or more components (batch) |
| `delete_symbol_property` | Remove a custom property |
| `add_label_to_schematic` | Add a local, global, or hierarchical net label at a position; justify follows the angle |
| `list_labels_in_schematic` | Enumerate all labels in a schematic |
| `delete_label_from_schematic` | Remove a label by text and position |

All write operations create a `.bak` backup before writing.

#### Library Management (`symbol_edit_tools.py`, `pcb_library_tools.py`)

| Tool | Purpose |
|------|---------|
| `create_symbol_library` | Create a `.kicad_sym` library (global 3rd-party or project-local) and register it in sym-lib-table |
| `delete_symbol_library` | Delete an **empty** symbol library (file + table entry + index) |
| `add_symbols_to_library` | Copy cached schematic symbols into a symbol library, re-indexing it |
| `remove_symbols_from_library` | Remove named symbol definitions from a library and re-index it |
| `update_library_symbol_pin` | Rename a pin number/name in a library symbol definition (format-preserving) |
| `find_symbols_not_in_libraries` | List schematic symbols missing from all available libraries |
| `remove_footprints_from_library` | Remove named footprints from a library directory and re-index it |
| `delete_footprint_library` | Delete an **empty** footprint library (directory + table entry + index) |

Empty-only deletion refuses to remove a library that still holds definitions. Only the library file/directory, its lib-table entry and its index rows are touched — never the schematic or board.

#### Wiring Plan / Wire Editing (`schematic_wiring_plan_tools.py`, `wire_edit_tools.py`)

| Tool | Purpose |
|------|---------|
| `schematic_plan_wiring` | Read-only net-based wiring plan for single-page or hierarchical multi-sheet schematics (per-page orthogonal routes, junctions, labels, local/global/hierarchical rules, conflicts and unresolved cross-page links) |
| `schematic_apply_wiring_plan` | Apply reviewed plan subsets/overrides/page filters with conflict, unresolved and hierarchy netlist-equivalence checks; transactional per-page atomic writes with rollback |
| `schematic_review_placement` | Read-only hierarchy placement review with hard violations, opaque sheet-symbol checks, readability metrics and overlays |
| `schematic_review_wiring` | Read-only hierarchy wiring review (full profile): per-sheet connectivity, label scope/sheet-pin checks, aesthetics and ERC summary |
| `save_schematic_checkpoint` / `list_schematic_checkpoints` / `restore_schematic_checkpoint` | Explicit whole-hierarchy byte-exact schematic checkpoints sharing the bounded checkpoint store/atomic restore system |
| `delete_wire_from_schematic` | Remove a wire segment by start/end coordinates |
| `delete_junctions_from_schematic` | Remove junction dots at the given coordinates |
| `prune_orphan_junctions` | Delete unreferenced junction dots — no pin or label and at most one wire or bus (dry run by default) |

#### Project Query (`project_tools.py`)

| Tool | Purpose |
|------|---------|
| `get_project_structure` | Return project metadata, the sheet hierarchy and the local lib-table paths |

#### DRC (`drc_tools.py`)

| Tool | Purpose |
|------|---------|
| `run_drc_check` | Run Design Rules Check headlessly via `kicad-cli` and return structured violations (read-only by default; `persist_refill=True` on KiCad 10+ writes the refilled board) |

---

### 1.1.1 Agent-guided batch routing surface

The route planning and detail execution tools — `pcb_route_plan` (read-only
Stage A/B report with iteration control/stopped_reason/trend and failure
taxonomy), `pcb_route_preflight` (read-only **per-entry** PNS dry-run
feasibility/gate report; it does not enforce execute's Steiner branch-group
selection/atomic-postcheck rules), `pcb_route_replan` (read-only selective
replan of remaining/failed subnets) and `pcb_route_execute` (Stage C
per-subnet execution with working-snapshot-staged atomic Steiner branch
groups, branch-level postcheck and lazy pre-write checkpoint/restore
guidance) — are part of the
PCB routing surface, not the schematic/symbol inventory counted above.
Their contract (plan handle, coarse soft-corridor intent report, corridor
layer coverage and planned transition/via budget, opt-in detailed guide,
selector/overrides, corridor/layer/via-budget checks, atomic writes,
stale-plan refusal, checkpoint/hash reporting and independent DRC review)
is documented in `README.md` and `docs/pcb-routing.md`.

### 1.2 Defer — valid tools outside the plugin profile (1 tool)

These tools exist and are registered by the full profile, but the plugin profile does not expose them.

| Tool | Module | Reason Deferred |
|------|--------|----------------|
| `list_projects` | `project_tools.py` | Plugin provides project context directly; filesystem scanning is not needed |

---

### 1.3 Remove from the plugin-facing profile (7 tools)

These tools are excluded from the plugin profile: they depend on `kicad-cli` subprocesses, perform OS-level actions that belong to KiCad itself, or serve use cases not relevant to the plugin.

| Tool | Module | Reason |
|------|--------|--------|
| `open_project` | `project_tools.py` | Uses OS-level `open`/`xdg-open`; KiCad plugin manages project lifecycle |
| `validate_project` | `analysis_tools.py` | Superseded by netlist inspection; unclear CLI dependency |
| `generate_pcb_thumbnail` | `export_tools.py` | `kicad-cli` dependent |
| `analyze_bom` | `bom_tools.py` | `kicad-cli` dependent |
| `export_bom_csv` | `bom_tools.py` | `kicad-cli` dependent |
| `identify_circuit_patterns` | `pattern_tools.py` | Pattern recognition not needed for editing workflows |
| `validate_project_boundaries` | `validation_tools.py` | Module deleted in #239; it was never registered and could not be imported (missing utils) |

---

## 2. Summary

| Category | Keep | Defer | Remove |
|----------|------|-------|--------|
| Tools | 36 | 1 | 7 |
| **Total** | **36** | **1** | **7** |

Section 1.1 holds 36 tools: 21 come from the original milestone-1 list — 18 keep their names and 3 were renamed in `820c1b9` (`set_symbol_property`, `list_symbol_properties`, `delete_symbol_property`). `create_symbol` and the schematic wiring plan/apply pair `schematic_plan_wiring` / `schematic_apply_wiring_plan` (superseding the removed pair-wire helpers) came later (making 24 from that surface), as did the seven symbol- and footprint-library tools, the two pin-editing tools `update_library_symbol_pin` and `update_schematic_symbol_pin`, the definition-refresh tool `update_schematic_symbol_from_library`, the junction-cleanup tools `delete_junctions_from_schematic` and `prune_orphan_junctions`, and `get_project_structure` and `run_drc_check` were reclassified from §1.2/§1.3 once the plugin profile started exposing them.
