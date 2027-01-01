# KiCad AI Assistant

KiCad AI Assistant is a KiCad action plugin that embeds an LLM-powered chat panel directly inside KiCad. It runs a built-in [MCP](https://modelcontextprotocol.io/) server and exposes a rich set of tools so the LLM can read and edit your schematics and PCB layouts through natural-language conversation.

Tested on **KiCad 10.0 / Linux & Windows**.

KiCad-AI-Assistant supports **KiCad 10 boards only**.  Pre-KiCad-10 board
files are rejected by the shared PCB query/zone and routing tools with a
structured `unsupported_board_format` error (detected `board_version` and
`format_dialect`); they are never converted or partially parsed.

[![CI](https://github.com/paul356/KiCad-AI-Assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/paul356/KiCad-AI-Assistant/actions/workflows/ci.yml)

**Contributions welcome!** Bug reports, feature ideas, and pull requests are all appreciated — see [Contributing](#contributing) for how to get started.

## Table of Contents

- [KiCad AI Assistant](#kicad-ai-assistant)
  - [Table of Contents](#table-of-contents)
  - [Prerequisites](#prerequisites)
  - [Installation](#installation)
    - [1. Clone the repository (optional)](#1-clone-the-repository-optional)
    - [2. Install the plugin](#2-install-the-plugin)
    - [3. Create the plugin virtual environment](#3-create-the-plugin-virtual-environment)
    - [4. Load the plugin in KiCad](#4-load-the-plugin-in-kicad)
  - [Configuration](#configuration)
  - [Standalone MCP Server](#standalone-mcp-server)
  - [Feature Highlights](#feature-highlights)
  - [Available Tools](#available-tools)
    - [Project Tools](#project-tools)
    - [Symbol Library](#symbol-library)
    - [Schematic Editing](#schematic-editing)
    - [Schematic Groups](#schematic-groups)
    - [Schematic Analysis](#schematic-analysis)
    - [Hierarchical Sheets](#hierarchical-sheets)
    - [PCB Library](#pcb-library)
    - [PCB Query](#pcb-query)
    - [PCB Editing](#pcb-editing)
    - [PCB Routing](#pcb-routing)
    - [PCB Placement](#pcb-placement)
    - [PCB Groups](#pcb-groups)
    - [PCB Zones](#pcb-zones)
    - [DRC \& Design Rules](#drc--design-rules)
    - [Versioning \& Export](#versioning--export)
    - [Skill System](#skill-system)
    - [KiCad IPC](#kicad-ipc)
  - [Project Structure](#project-structure)
  - [Troubleshooting](#troubleshooting)
  - [Contributing](#contributing)
  - [License](#license)

## Prerequisites

- KiCad 10.0 or higher
- [`uv`](https://github.com/astral-sh/uv) — manages the Python virtual environment and installs the correct Python version automatically
  - Linux/macOS: `curl -Lsf https://astral.sh/uv/install.sh | sh`
  - Windows: `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
- An API key for OpenAI, Anthropic, Amazon Bedrock, or a compatible LLM provider (Ollama needs none)

## Installation

### 1. Clone the repository (optional)

Only needed if you want to build the plugin from source or contribute to the project. Skip this step if you're downloading the pre-built plugin from the Releases page.

```bash
git clone https://github.com/paul356/KiCad-AI-Assistant.git
cd KiCad-AI-Assistant
```

### 2. Install the plugin

Two release archives are published:

- `kicad_ai_assistant.zip` — manual installation and the in-panel updater.
- `kicad_ai_assistant_pcm.zip` — installation through KiCad's Plugin and Content Manager ("Install from File…").

Both install the same plugin contents; the installed folder names differ (`kicad_ai_assistant/` for manual installs, `com_github_paul356_kicad-ai-assistant/` for PCM). `10.0` below is your KiCad `<major>.<minor>` version. `KICAD_DOCUMENTS_HOME` overrides the documents directory on every OS.

| OS | Manual install: `scripting/plugins` | PCM install: `3rdparty/plugins` |
|----|-------------------------------------|---------------------------------|
| Linux | `~/.local/share/kicad/10.0/scripting/plugins` | `~/.local/share/kicad/10.0/3rdparty/plugins` |
| macOS | `~/Documents/KiCad/10.0/scripting/plugins` | `~/Documents/KiCad/10.0/3rdparty/plugins` |
| Windows | `%USERPROFILE%\Documents\KiCad\10.0\scripting\plugins` | `%USERPROFILE%\Documents\KiCad\10.0\3rdparty\plugins` |

Download `kicad_ai_assistant.zip` from the [Releases page](https://github.com/paul356/KiCad-AI-Assistant/releases) and unzip it into the manual directory:

**Linux:**
```bash
KICAD_PLUGIN_DIR=~/.local/share/kicad/10.0/scripting/plugins
mkdir -p "$KICAD_PLUGIN_DIR"
unzip kicad_ai_assistant.zip -d "$KICAD_PLUGIN_DIR"
```

**macOS:**
```bash
KICAD_PLUGIN_DIR=~/Documents/KiCad/10.0/scripting/plugins
mkdir -p "$KICAD_PLUGIN_DIR"
unzip kicad_ai_assistant.zip -d "$KICAD_PLUGIN_DIR"
```

**Windows (PowerShell):**
```powershell
$KICAD_PLUGIN_DIR = "$env:USERPROFILE\Documents\KiCad\10.0\scripting\plugins"
New-Item -ItemType Directory -Force -Path $KICAD_PLUGIN_DIR
Expand-Archive -Path kicad_ai_assistant.zip -DestinationPath $KICAD_PLUGIN_DIR
```

The archive already contains the `kicad_ai_assistant/` root directory. Keep that name so the documented `cd`/setup commands and the manual-install convention match; renaming the installed folder is unsupported. Do not hand-unzip this archive into `3rdparty/plugins` — that directory belongs to the Plugin and Content Manager, and a manually copied folder there is not a PCM install.

**Plugin and Content Manager:** open **Preferences → Plugin and Content Manager → Install from File…** and select `kicad_ai_assistant_pcm.zip`. KiCad extracts the package to `<3rdparty>/plugins/com_github_paul356_kicad-ai-assistant/`; that package directory is the plugin directory (its `__init__.py` sits directly inside it). Do not unzip this archive yourself. PCM updates keep `.venv` and the freerouting JAR (`keep_on_update`); rerun the setup script after an update so the venv gets the matching `kcaa` version.

Or build from source:

```bash
# In the repo root:
make dist-plugin          # dist/kicad_ai_assistant.zip (manual install + updater)
make dist-pcm             # dist/kicad_ai_assistant_pcm.zip (PCM install)

# Linux:
KICAD_PLUGIN_DIR=~/.local/share/kicad/10.0/scripting/plugins
mkdir -p "$KICAD_PLUGIN_DIR"
unzip dist/kicad_ai_assistant.zip -d "$KICAD_PLUGIN_DIR"

# macOS:
KICAD_PLUGIN_DIR=~/Documents/KiCad/10.0/scripting/plugins
mkdir -p "$KICAD_PLUGIN_DIR"
unzip dist/kicad_ai_assistant.zip -d "$KICAD_PLUGIN_DIR"
```

### 3. Create the plugin virtual environment

Run the setup script from inside the installed plugin directory to create a `.venv`, install `kcaa` from PyPI, install **PyMuPDF** (imported as `fitz`, used for PDF import), and download the freerouting JAR. This requires `uv`; when it is missing the script prints an error and exits non-zero — install it from <https://docs.astral.sh/uv/getting-started/installation/> or with the command in [Prerequisites](#prerequisites). `uv` will automatically install the required Python version.

**Linux:**
```bash
cd ~/.local/share/kicad/10.0/scripting/plugins/kicad_ai_assistant
./setup_plugin.sh
```

**macOS:**
```bash
cd ~/Documents/KiCad/10.0/scripting/plugins/kicad_ai_assistant
./setup_plugin.sh
```

**Windows (PowerShell):**
```powershell
cd "$env:USERPROFILE\Documents\KiCad\10.0\scripting\plugins\kicad_ai_assistant"
.\setup_plugin.ps1
```

**Windows (Command Prompt):**
```cmd
cd /d "%USERPROFILE%\Documents\KiCad\10.0\scripting\plugins\kicad_ai_assistant"
setup_plugin.bat
```

For a PCM install, run the same script from `...\3rdparty\plugins\com_github_paul356_kicad-ai-assistant`. The script detects your KiCad version from the plugin directory path. KiCad already provides all necessary environment variables (`KICAD_VERSION`, `KICAD*_DIR`, etc.), so no `.env` file is needed.

The short version of these instructions also ships inside the plugin zip (`kicad_plugin/README.md`).

### 4. Load the plugin in KiCad

1. Open KiCad and load your project.
2. Open the **PCB Editor**.
3. Go to **Preferences → Plugins** and enable **Enable KiCad API**. The panel needs this IPC socket for **Reload PCB**; without it that feature fails, while file-based editing keeps working. This package does not declare the IPC runtime, so KiCad does not prompt for the toggle — enable it manually.
4. Go to **Tools → External Plugins → Refresh Plugins**.
5. Click **KiCad AI Assistant** in the plugin list to open the chat panel.
6. Go to **Server → Settings** and enter your LLM API key.

The panel publishes the open project from the PCB editor. Editing tools that
need a project (including the automatic pre-edit snapshots) therefore require
a saved KiCad project with the PCB editor open; when no project can be read
they return an actionable error instead of guessing from sibling files.
Save the project and open its PCB editor, then retry.

## Configuration

Plugin settings are stored in the KiCad user config directory, under `kicad/<ver>/kcaa/`:

- Linux: `~/.config/kicad/10.0/kcaa/kicad_ai_assistant.json`
- macOS: `~/Library/Preferences/kicad/10.0/kcaa/kicad_ai_assistant.json`
- Windows: `%APPDATA%\kicad\10.0\kcaa\kicad_ai_assistant.json`

The file is created the first time you save the settings dialog, so its absence before that is normal.

All settings can be changed through **Server → Settings** in the plugin panel:

| Setting | Description | Default |
|---------|-------------|---------|
| `llm_provider` | LLM provider: `openai`, `anthropic`, `ollama`, or `bedrock` | `openai` |
| `llm_api_key` | Your LLM API key (stored with owner-only permissions). For `bedrock`, a Bedrock API key used as a bearer token | *(empty)* |
| `llm_model` | Model name. For `bedrock`, a Bedrock model or inference-profile id — newer Claude models need the cross-region profile form, e.g. `us.anthropic.claude-opus-5-5` (swap `us.` for your region) | `gpt-4o` |
| `llm_base_url` | Custom endpoint URL (overrides the provider default); must speak the selected provider's API format | *(provider default)* |
| `llm_aws_region` | AWS region for the Bedrock endpoint (also used for SigV4 signing) | `us-east-1` |
| `llm_aws_access_key_id` | AWS access key id — set this (plus the secret) to use SigV4 instead of a Bedrock API key | *(empty)* |
| `llm_aws_secret_access_key` | AWS secret access key for SigV4 auth | *(empty)* |
| `llm_aws_session_token` | Optional STS session token for temporary AWS credentials | *(empty)* |
| `server_port` | Fixed port for the built-in MCP server (`0` = auto) | `0` |
| `mcp_tool_timeout_seconds` | Per-call deadline (s) for MCP tool calls (e.g. PCB routing); longer calls end the turn with an explicit timeout error. Takes effect after the plugin restarts | `300` |
| `show_tool_log` | Show tool-call log panel by default | `true` |
| `llm_context_tokens` | Total context window size in tokens | `128000` |
| `llm_compact_threshold` | Trigger context compaction at this usage fraction | `0.70` |

### Supported LLM providers and API formats

The plugin implements four LLM API formats. `llm_provider` selects the format
(wire protocol) the plugin speaks; it does **not** automatically make every
vendor work:

| `llm_provider` | API format used by the plugin |
|----------------|-------------------------------|
| `openai` | OpenAI Chat Completions API (`/chat/completions`), including any OpenAI-compatible endpoint via `llm_base_url` |
| `anthropic` | Anthropic Messages API |
| `ollama` | Ollama native API (local or custom endpoint) |
| `bedrock` | Amazon Bedrock Runtime native `InvokeModel` API with an Anthropic Messages body (Claude models) |

- **Custom endpoints must speak the selected format.** `llm_base_url` (Custom
  endpoint URL in **Server → Settings**) is sent through the selected
  provider's code path, so it must match that API format: `openai` expects
  OpenAI Chat Completions (for example an OpenAI-compatible gateway),
  `anthropic` expects the Anthropic Messages API, `ollama` expects the Ollama
  native API, and `bedrock` uses Bedrock Runtime `InvokeModel`.
- **Other provider-native API formats are not supported.** The plugin does not
  translate between formats or auto-detect what an endpoint speaks. If a
  service exposes an OpenAI Chat Completions-compatible endpoint, select
  `openai` with its custom URL; a service whose native API is not one of the
  four formats above cannot be used.
- **Model names are passed through.** The plugin does not validate model names;
  the model you enter must exist on the selected provider/endpoint and support
  tool calling (function calling). If **Model supports vision** is enabled, the
  model must also accept image input.

The **Server → Settings** dialog shows the same summary next to the provider
selector.

### Amazon Bedrock

Bedrock requests go to the native Bedrock Runtime `InvokeModel` API (not the OpenAI-compatible endpoint, which only serves non-Claude models), using the Anthropic Messages format. Authentication is chosen automatically:

- **Bedrock API key** — leave the AWS credential fields blank and put the key in `llm_api_key`; it is sent as a bearer token.
- **AWS SigV4** — set `llm_aws_access_key_id` + `llm_aws_secret_access_key` (and optionally `llm_aws_session_token`); requests are signed with SigV4 for the configured `llm_aws_region`.

Use a model id enabled in your account/region — the cross-region inference-profile ids work well, e.g. `us.anthropic.claude-opus-5-5` or a versioned id like `us.anthropic.claude-sonnet-4-5-20250929-v1:0`. List yours with `aws bedrock list-inference-profiles --region <region>`. Responses are streamed to the chat panel in a single block, since Bedrock's streaming uses a binary framing the plugin's transport does not decode.

## Standalone MCP Server

You can also run `kcaa` as a standalone MCP server without the KiCad plugin. This is useful for integrating with other MCP clients (e.g., Claude Desktop, Cursor).

Create a `.env` file in your working directory:

```dotenv
KICAD_SEARCH_PATHS=/home/user/pcb
KICAD_APP_PATH=/usr
KICAD_VERSION=10.0
KICAD_CONFIG_DIR=~/.config/kicad/10.0
KICAD_3RD_PARTY=~/.local/share/kicad/10.0/3rdparty
MCP_TRANSPORT=streamable-http
```

Then start the server:

```bash
kcaa
```

## Feature Highlights

- **Schematic editing** — Add/remove symbols, set/rename properties, draw and delete wires, connect pins automatically
- **Hierarchical sheets** — Create, read, update, and delete hierarchical sheet symbols and sheet pins
- **PCB footprint library** — Search the system footprint library index by name, description, or tag; set footprints on schematic symbols
- **PCB synchronisation** — Trigger *Update PCB from Schematic* via KiCad's IPC API
- **PCB placement** — Query, move, rotate, flip, align, and distribute footprints; define or clear the board outline
- **Design rules** — View and modify board-level design rules, net classes, and custom DRC rules
- **DRC** — Run Design Rules Check headlessly via kicad-cli; structured violations are returned to the assistant
- **Context management** — Automatic compaction of the LLM context window when it approaches the limit
- **Session management** — Save, restore, and reset the current conversation; save design snapshots for rollback
- **Skill system** — On-demand workflow guidance for the LLM via user-definable Markdown skill files

## Available Tools

**Naming convention** — a `library_` prefix means a **definition inside a library**; no prefix means an **object placed on a board or in a schematic**. A `library_` tool never returns placement.

- `get_library_footprint` — footprint **definition** in a library; key `library_name` + `footprint_name`. Returns pads/courtyard/attributes; pad coordinates are footprint-local, with no board-level placement anchor.
- `get_footprint` — footprint **placed on a PCB**; key `pcb_path` + `references[]` (world position, rotation, layer, properties, pads).
- `list_symbol_properties` — symbol **placed in a schematic**; key `schematic_path` + `references[]` (properties only, no geometry, position, or nets).
- `extract_schematic_netlist` — returns the **whole netlist**, including the placement of **every** placed symbol (`components[ref].units[n].position`, `rotation`, per-unit `body_bbox`, world-coordinate `pins`); not a cheap single-coordinate lookup.
- `find_component_connections` — placement and connections for a **single reference** (`project_path` + `component_ref`); returns only that reference's `component_info` (also with `units[n].position`), not the whole netlist.

### Project Tools

| Tool | Description |
|------|-------------|
| `list_projects` | Find and list all KiCad projects |
| `get_project_structure` | Get the structure and files of a KiCad project |
| `open_project` | Open a KiCad project in KiCad |
| `create_project` | Create a minimal KiCad project skeleton (project, empty schematic, empty two-layer board) in a directory |

### Symbol Library

| Tool | Description |
|------|-------------|
| `sync_symbol_index` | Build or refresh the symbol library index |
| `get_symbol_sync_status` | Query symbol index build progress |
| `get_symbol_index_stats` | Get statistics about the symbol index |
| `list_symbol_libraries` | List all symbol libraries; `list_library_symbols` lists the symbols inside one library (keyed by `library_name`) |
| `search_library_symbols` | Full-text search across indexed symbols |
| `get_library_symbol` | Look up a symbol by library and name |
| `list_library_symbols` | List the symbols inside one library, keyed by `library_name`; `list_symbol_libraries` lists all libraries |
| `get_library_symbol_pins` | Get pin definitions for a symbol |
| `create_symbol_library` | Create a new `.kicad_sym` library (global 3rd-party or project-local) and register it in the library table |
| `delete_symbol_library` | Delete an empty symbol library (file, library-table entry, and index) |
| `add_symbols_to_library` | Copy symbols from a schematic's cached `lib_symbols` into an existing library |
| `remove_symbols_from_library` | Remove named symbol definitions from a library and re-index it |
| `update_library_symbol_pin` | Rename a pin number and/or pin name in a library symbol definition (format-preserving) |
| `find_symbols_not_in_libraries` | List schematic symbols that resolve to no available library (read-only) |

### Schematic Editing

| Tool | Description |
|------|-------------|
| `add_symbol_to_schematic` | Place a symbol on the schematic |
| `create_symbol` | Define a new symbol into a symbol library (definition only — no schematic placement) |
| `remove_symbol_from_schematic` | Remove placed symbol by reference |
| `set_symbol_property` | Set property fields and DNP/BOM/board/simulation flags on a placed symbol |
| `update_schematic_symbol_pin` | Rename a pin number and/or pin name in a schematic's cached `lib_symbols` copy |
| `update_schematic_symbol_from_library` | Refresh a schematic's cached `lib_symbols` definition from the library (graphics, pins, unit sub-symbols and definition properties; placements keep their fields) |
| `rename_symbol` | Rename a placed symbol's reference designator |
| `list_symbol_properties` | List properties (name → value) of placed schematic symbols — no geometry, position, or nets |
| `get_symbol_text` | Read a placed symbol property's text-field geometry (position, rotation, justify, visibility) |
| `set_symbol_text` | Set a placed symbol property's text-field geometry (position, rotation, justify, visibility) |
| `delete_symbol_property` | Delete a property from a placed symbol |
| `check_reference_conflicts` | Check for duplicate reference designators |
| `schematic_plan_wiring` | Read-only deterministic net-based wiring plan (single-page or hierarchical multi-sheet: per-page routes, junctions, labels, local/global/hierarchical semantics, skipped items, conflicts, unresolved cross-page links) |
| `schematic_review_wiring` | Read-only hierarchy wiring review (full profile): per-sheet logical-vs-geometric connectivity, label scope/sheet-pin checks, shorts, dangling wires, junction issues, aesthetics, per-sheet ERC and overlays |
| `schematic_apply_wiring_plan` | Apply a wiring plan (subsets, page filter, strategy/label overrides, conflict/unresolved/legality checks, per-page atomic write + `.bak` with multi-file rollback) |
| `delete_wire_from_schematic` | Remove wire segments by endpoints |
| `delete_junctions_from_schematic` | Remove junction dots by coordinate |
| `prune_orphan_junctions` | Delete unreferenced junction dots (no pin or label, at most one wire or bus) |
| `add_label_to_schematic` | Add a local, global, or hierarchical net label at a position; justify follows the angle |
| `list_labels_in_schematic` | List all local net labels |
| `delete_label_from_schematic` | Delete net labels |
| `add_no_connect` | Add a no-connect flag at a pin coordinate |
| `list_no_connects` | List all no-connect flags |
| `remove_no_connect` | Remove no-connect flag(s) by coordinate |
| `get_schematic_sheet_info` | Get drawing area, paper size, and grid |

### Schematic Placement

| Tool | Description |
|------|-------------|
| `assign_symbols_to_group` | Assign symbols to a named placement group (stored as the `placement_group` property) |
| `list_symbol_groups` | List all symbol placement groups with member counts and bounding boxes |
| `get_symbol_group` | Get a group's members, positions, anchor and bounding box |
| `schematic_plan_placement` | Read-only deterministic flow-aware placement plan (single-page or hierarchical multi-sheet: per-page groups/rows/cols/orientations, opaque sheet-block moves, metrics, predicted review alignment (`predicted_review`/`predicted_review_clean`), violations) |
| `schematic_review_placement` | Read-only hierarchy placement review: per-sheet hard violations, opaque sheet-symbol class checks, ungrouped/unplaced/isolated symbols, origin-based alignment with genuine-drift detection, orientation/same-kind/group/spacing metrics and per-sheet overlays |
| `schematic_apply_placement_plan` | Apply a plan (full, subset, page/sheet-block selectors or overrides) with hierarchy fingerprint, wire and hard-constraint validation, per-page atomic write + `.bak` with multi-file rollback |

### Schematic Analysis

| Tool | Description |
|------|-------------|
| `extract_schematic_netlist` | Extract netlist from a schematic |
| `find_component_connections` | Find all connections for a component |
| `run_erc` | Run Electrical Rules Check (headless `kicad-cli`) and return violations |
| `identify_circuit_patterns` | Identify common circuit patterns |
| `validate_project` | Basic validation of a KiCad project |

### Hierarchical Sheets

| Tool | Description |
|------|-------------|
| `list_sheet_symbols` | List all hierarchical sheet symbols in a schematic |
| `get_sheet_hierarchy` | Get the full sheet hierarchy tree |
| `add_sheet_symbol` | Add a new hierarchical sheet symbol |
| `remove_sheet_symbol` | Remove a sheet symbol (with optional child file deletion) |
| `update_sheet_symbol` | Update a sheet symbol's properties and geometry |
| `add_sheet_pin` | Add a hierarchical pin to a sheet symbol |
| `remove_sheet_pin` | Remove a hierarchical pin from a sheet symbol |

### PCB Library

| Tool | Description |
|------|-------------|
| `sync_footprint_index` | Build or refresh the footprint library index |
| `get_footprint_sync_status` | Query footprint index build progress |
| `list_footprint_libraries` | List all available footprint libraries |
| `search_library_footprints` | Search footprints by name, description, or tag |
| `get_library_footprint` | Get a footprint **library definition** (pads, bounding box, etc.) by library name + footprint name — not a board placement |
| `list_library_footprints` | List every footprint in one library (names and light metadata) (offset paging) |
| `find_footprints_not_in_libraries` | List board footprints missing from every indexed library |
| `create_footprint_library` | Create a global 3rdparty or project-local footprint library |
| `add_footprints_to_library` | Export explicitly named board footprints into a library |
| `delete_footprint_library` | Delete an empty footprint library (directory, library-table entry, and index) |
| `remove_footprints_from_library` | Remove named footprints from a footprint library and re-index it |

### PCB Query

| Tool | Description |
|------|-------------|
| `get_board_info` | Get basic PCB board information |
| `list_footprints` | List all footprints placed on the board |
| `get_footprint` | Get details of footprints **placed on the PCB**, one payload per reference in `references` (pads, properties, Edge.Cuts geometry) |
| `get_footprint_bbox` | Get the courtyard bounding box of a footprint |
| `get_board_bounding_box` | Get the union bounding box of all footprints |
| `list_nets` | List all nets on the board |
| `list_tracks` | List track segments and arcs grouped into traces, optionally filtered by net and layer |
| `list_vias` | List through-hole vias with position, size, drill, layers and net, optionally filtered by net |
| `get_ratsnest` | Get unrouted ratsnest connections |
| `score_placement` | Score the current PCB placement quality and report structured legality diagnostics (diagnostic only, never part of `J`) |
| `suggest_placement_order` | Get recommended footprint placement order |

### PCB Editing

| Tool | Description |
|------|-------------|
| `get_board_outline` | Read Edge.Cuts board outline elements |
| `clear_board_outline` | Clear the board outline |
| `add_board_outline_segment` | Add a line segment to the board outline |
| `add_board_outline_arc` | Add an arc to the board outline |
| `set_board_outline_rect` | Set a rectangular board outline (with optional rounded corners) |
| `pcb_add_text` | Add board-level text (`gr_text`) to a silk, fab or user layer |
| `pcb_list_text` | List board-level text items, optionally filtered by layer |
| `pcb_update_text` | Change a board text item's content, layer, position, angle or style |
| `pcb_delete_text` | Delete a board text item by uuid |
| `set_footprint_property` | Set or create a property field on a footprint |
| `get_footprint_text` | Read a footprint text field's size, thickness, position, rotation, alignment, layer, and visibility |
| `set_footprint_text` | Set a footprint text field's size, thickness, position, rotation, alignment, or visibility |
| `add_footprints_to_pcb` | Import footprints from footprint libraries onto the board at given positions, assigning every pad's net |
| `remove_footprints_from_pcb` | Remove footprints from the board by reference designator (batch) |
| `sync_pcb_from_schematic` | Headless pure-file sync of schematic components+nets into the board, including hierarchical multi-sheet schematics (all pages, per-device sheet links, full hierarchical nets; dry-run by default) |

### PCB Routing

| Tool | Description |
|------|-------------|
| `pcb_route_pad_to_pad` | Route a single track between two pads with the obstacle-avoiding router (PNS shove or grid A*), optionally across layers via through-vias |
| `pcb_route_points` | Route between arbitrary points on a net's existing copper (pads, tracks/arcs, vias) for localized repair; validates endpoints, internally splits mid-segment/arc endpoints into real vertices, and applies the same connectivity/contact guards |
| `pcb_route_plan` | Read-only coarse route plan (Stage A congestion map + Stage B subnet decomposition/negotiation): returns a `plan_id` and a concise soft-intent report with net/subnet coarse region corridors, corridor layer coverage, priority/difficulty/estimated cost, via budget/preference, iteration `stopped_reason`/`overflow_trend` (default `max_iterations=10`, `stagnation_patience=4`), unroutable reasons with failure taxonomy/groups, suggested actions and actionable hotspots; dense anchors/layer sequences/via points are opt-in (`include_detailed_guide=True`); writes nothing |
| `pcb_route_preflight` | Read-only dry-run of selected route plan subnets through the same PNS soft-corridor/override request and gates as execute: reports per-subnet feasibility and `blocking_class` (`planning_unrouted`/`not_realizable_by_pns`/`actionable_constraint`), blocking reason, corridor/layer/via/pad/ref/hotspot evidence, failure taxonomy/suggested action and unchanged board hashes; cancellation returns structured `cancelled`, expired plans are unavailable without eviction; writes no board/copper/backup/checkpoint and never mutates/prunes the plan registry |
| `pcb_route_replan` | Read-only selective replan of remaining/failed route plan subnet ids (or all remaining when `subnet_ids=None`) with optional partial Stage-B negotiation options (`max_iterations`, `stagnation_patience`, `pres_fac_init`, `pres_fac_mult`, `pres_fac_cap`, `history_growth`, `via_penalty_mm`) merged over the plan options; structural Stage-A options (`pitch_mm`, `track_width_mm`, `clearance_mm`, `via_diameter_mm`) require a fresh plan and are rejected before mutation; preserves plan id/board binding/executed set/successful copper and unselected entries/corridors, reports `replanned_subnet_ids`, `superseded_entries` (old/new status/category), updated options/summary/selected subnets, `written_ids: []`, `failed_ids` and remaining ids; no copper writes, registry pruning or automatic execute/DRC loop |
| `pcb_route_execute` | Execute selected subnets of a route plan through PNS (Stage C only) using the soft corridor by default (corridor fixes layer sequence/via budget; PNS owns local detours and via-site tolerance), with optional selector and per-subnet overrides; lazy byte-exact pre-write checkpoint created only before the first copper write (none on no-write calls) with `checkpoint_id`/hashes/`restore_guidance`, structured failure categories/groups/suggested actions, consistent written/failed/remaining id aliases, atomic per-subnet writes, no automatic retry/rework/restore, stale-plan and external-conflict refusal |
| `pcb_review_routing` | Read-only routing review report: DRC groups with net/reference attribution, unconnected ratsnest pairs, length/skew rule failures, per-net state and optional overlay PNG; never writes the board or reworks automatically |
| `pcb_clear_affected_nets` | Report or remove copper owned by moved footprints' pad nets: read-only by default (`dry_run=True`), reports per-net track/arc/via counts, layers, bounds and connectivity (`connected: null` + `connectivity_error` if the check fails); explicit `dry_run=False` deletes only those nets' segments/arcs/vias while other nets, footprints and all zones stay byte-identical, with board lock, atomic write and `.bak`; no automatic replan |
| `pcb_add_vias` | Add one or more through-hole vias in a single write, pre-checked against netclass and clearance rules |
| `pcb_delete_tracks` | Delete track segments and arcs matched by their endpoint coordinates |
| `pcb_delete_vias` | Delete vias matched by their (x, y) position |
| `pcb_get_length_report` | Read-only measurement of written copper length for nets, groups, differential pairs or the whole board: pad-to-pad and all-copper bases, per-layer delay, pair skew/coupling, and comparison with the board's `.kicad_dru` length/skew constraints |
| `pcb_route_diff_pair` | Route a differential pair as one corridor expanded into two coupled traces: edge-to-edge gap from the pair netclass, cocircular bends, paired layer-change vias (`via_gap` is a lower bound, never a cap); the board gains the complete pair or stays byte-identical |
| `pcb_tune_length` | Tune nets to an absolute copper length or match a group to its longest member with arc-based meanders; `tolerance_mm` is required, tuning only adds length (never shortens a net or deletes vias), all-or-nothing with post-write re-measure and rollback |
| `pcb_tune_diff_pair_skew` | Lengthen only the short side of a differential pair inside its uncoupled sub-runs to bound skew; the long side and coupled copper stay untouched, `max_uncoupled_mm` is a hard limit when provided, all-or-nothing with post-write re-measure and rollback |
| `pcb_get_impedance` | Read-only closed-form impedance of a trace on one copper layer: Hammerstad-Jensen microstrip, embedded microstrip, IPC-2141A stripline and edge-coupled `Zdiff` from the board's own stackup, with the model's validity range and any out-of-range warning in the response |
| `pcb_solve_impedance` | Read-only solver: bisect the width for a target `Z0`, or the gap (default) / width for a target `Zdiff`, bracketing inside the model's fit range; an unreachable target reports the reachable span, and no rule or netclass is ever written |
| `set_stackup_layer` | Format-preserving edit of one existing stackup layer's dielectric `thickness_mm` and/or `epsilon_r`; validates before writing, keeps every other file byte, writes a `.bak` backup only on an actual change (a byte-identical no-op writes nothing and creates no backup), and leaves the derived board thickness and the impedance/length read tools immediately reflecting the corrected stackup |
| `set_board_layer_count` | Change the board's copper layer count and layer roles to a 2/4/6-layer preset, updating both the `(layers ...)` table and the `(setup (stackup ...))` block together; defaults to `dry_run=True`, creates a standard FR4 stackup when absent, is a no-op for the current count, refuses removal when tracks/vias/pads/zones still use a layer being removed (listing conflicts), and writes atomically with a `.bak` backup |

### PCB Placement

| Tool | Description |
|------|-------------|
| `set_footprint_position` | Move and/or rotate one or more footprints (via `items`) |
| `flip_footprint` | Flip a footprint between top and bottom layer |
| `align_footprints` | Align footprints to the same axis |
| `distribute_footprints` | Distribute footprints evenly along an axis |
| `move_footprints_by_delta` | Translate footprints by (dx, dy) |
| `start_placement_job` | Start a background analytic-placement job (global solve + hard legality gate: true-outline containment, keepouts and openings); defaults to `dry_run=True` (read-only); a gate failure writes nothing and reports structured violations; reports the shared placement objective before and after |
| `pcb_plan_placement` | Compute a read-only, reviewable placement proposal with per-footprint `from`/`to` moves, objective comparison and legality payload; returns a fingerprint-bound `plan_id`, canonical `pcb_path` and exact stored targets (1 h TTL, single-use) without touching the board; plan/apply share the board lock |
| `pcb_apply_placement_plan` | Apply a reviewed plan to its canonical `pcb_path` (all movable footprints or a `refs` subset) with optional per-footprint `overrides`; re-runs the hard legality gate on the final exact positions, refuses invalid/stale/expired/consumed/busy plans or write failures, and writes atomically with `.bak` after a board-fingerprint check |
| `pcb_review_placement` | Read-only placement review report mirroring `score_placement` metrics/indicators with sorted blocking/diagnostic legality violations, HPWL/density hotspots and optional overlay PNG; never writes the board or auto-reworks |
| `find_free_pcb_area` | Find an area free of existing footprints, keepouts and outside the true board outline |
| `get_placement_job_status` | Poll a background analytic-placement job |
| `cancel_placement_job` | Request cancellation of an analytic-placement job |

See [the placement objective guide](docs/pcb-placement.md) for the objective
terms, the smooth surrogate, legalization guarantees and lock semantics, and
[the PCB agent workflow guide](docs/pcb-workflow.md) for the explicit
plan → review → cleanup/checkpoint outer loop and stop criteria.  The
[deterministic schematic → PCB reference baseline](docs/pcb-workflow.md#reference-schematic--pcb-baseline-deterministic-issue-499)
is exercised by `tests/integration/test_sch_to_pcb_workflow.py` (ERC/review →
sync → placement → routing → DRC clean, with a real negative control and
tracked pilot gaps).

### PCB Groups

| Tool | Description |
|------|-------------|
| `assign_footprints_to_group` | Assign footprints to a placement group |
| `list_footprint_groups` | List all placement groups on the board |
| `get_footprint_group` | Get details of a placement group |
| `move_footprint_group` | Translate a placed group |
| `rotate_footprint_group` | Rotate a placed group around its anchor |

### PCB Zones

| Tool | Description |
|------|-------------|
| `list_zones` | List all copper-pour and keepout zones |
| `add_zone` | Add a copper-pour or keepout zone |
| `delete_zone` | Delete a zone by UUID |
| `refill_zones` | Refill all zones on the PCB |

### DRC & Design Rules

| Tool | Description |
|------|-------------|
| `get_effective_design_rules` | Get all design constraints (board rules, net classes, custom rules) |
| `set_design_rules` | Update board-level design rule minimums |
| `set_net_class_rules` | Create or update a net class's design parameters |
| `assign_nets_to_class` | Assign nets to a net class |
| `remove_nets_from_class` | Remove nets from a net class (revert to Default) |
| `delete_net_class` | Delete a net class |
| `add_custom_rule` | Add a custom DRC rule to the project |
| `del_custom_rule` | Delete a custom DRC rule by name |
| `run_drc_check` | Run Design Rules Check (headless kicad-cli) and return violations |
| `analyze_bom` | Analyze the bill of materials |
| `export_bom_csv` | Export the BOM to CSV |

### Versioning & Export

| Tool | Description |
|------|-------------|
| `save_project_version` | Save a project version archive (schematic+PCB+project file) |
| `list_project_versions` | List saved project version archives |
| `restore_project_version` | Restore project files together to a saved archive |
| `save_pcb_checkpoint` | Save a lightweight byte-exact board checkpoint bound to the current SHA-256 (optional label/note/iteration); stored in the bounded user-data checkpoint directory, never inside the project/repository |
| `list_pcb_checkpoints` | List saved board checkpoints newest-first with time, label, note, iteration, hash and id; read-only for the board |
| `restore_pcb_checkpoint` | Restore one board checkpoint's exact bytes after validating id/archive/content hash, keeping the current board in `.bak`; atomic and explicit—no automatic best-round choice |
| `save_schematic_checkpoint` | Save a byte-exact schematic checkpoint bound to the current SHA-256 (label/note/iteration/keep), stored under the bounded user-data checkpoint root, never in the project |
| `list_schematic_checkpoints` | List saved schematic checkpoints newest-first with time, label, note, iteration, hash and id; read-only for the schematic |
| `restore_schematic_checkpoint` | Restore one schematic checkpoint byte-exactly after id/archive/hash validation, keeping the current schematic in `.kicad_sch.bak`; explicit only |
| `generate_pcb_thumbnail` | Render a PCB thumbnail image |
| `export_pcb_layer_image` | Render the board — or a single copper layer — as an image returned to the model; writes a PNG file only when `output_dir` is given |

### Skill System

| Tool | Description |
|------|-------------|
| `list_skills` | List all available skill documents |
| `get_skill` | Get the full content of a skill document |
| `add_skill` | Create a new skill document |
| `append_to_skill` | Append content to an existing skill |
| `delete_skill` | Soft-delete a skill document |

### KiCad IPC

| Tool | Description |
|------|-------------|
| `check_kicad_ipc_connection` | Check if the KiCad IPC socket is responsive |
| `save_document` | Save the active document in KiCad |
| `reload_kicad` | Explicit tool to reload KiCad documents in the running GUI (PCB via IPC; schematic via IPC where supported — on KiCad 10 use manual File → Revert; automatic end-of-turn refresh is PCB-only; do not retry failures) |

## Project Structure

```
kcaa/
├── main.py                  # MCP server entry point
├── pyproject.toml           # Package metadata and dependencies
├── run_tests.py             # Test runner script
├── kcaa/                    # MCP server package
│   ├── server.py            # Server setup and tool registration
│   ├── context.py           # Request context management
│   ├── tools/               # All MCP tool implementations
│   └── utils/               # Utility functions (config.py: Config singleton and KiCad paths)
├── kicad_plugin/            # KiCad action plugin
│   ├── __init__.py          # Plugin entry point (KiCadAIPlugin)
│   ├── server_manager.py    # Start/stop the kcaa subprocess
│   ├── llm_client.py        # Agentic tool-call loop (OpenAI / Anthropic)
│   ├── context_bridge.py    # Collect active project paths from KiCad
│   ├── settings.py          # Load/save plugin settings
│   ├── autorouter.py        # FreeRouting integration
│   ├── tool_registry.py     # Tool metadata and categorization
│   ├── setup_plugin.sh      # Linux/macOS setup script
│   ├── setup_plugin.ps1     # Windows PowerShell setup script
│   ├── setup_plugin.bat     # Windows batch setup script
│   └── ui/                  # wxPython chat panel and settings dialog
├── docs/                    # Feature documentation
└── tests/                   # Unit tests
```

## Troubleshooting

**Plugin does not appear in KiCad:**
- Manual install: confirm you used the documented folder name `<documents>/kicad/<ver>/scripting/plugins/kicad_ai_assistant` (the old instructions used `kicad_ai_plugin`) so the commands below work.
- PCM install: confirm `<documents>/kicad/<ver>/3rdparty/plugins/com_github_paul356_kicad-ai-assistant` exists and came from `kicad_ai_assistant_pcm.zip`.
- Run **Tools → External Plugins → Refresh Plugins** after installing.
- Linux: Check that `setup_plugin.sh` completed without errors and that `.venv/bin/python` exists inside the plugin directory.
- Windows: Check that `setup_plugin.bat` (or `setup_plugin.ps1`) completed without errors and that `.venv/Scripts/python.exe` exists inside the plugin directory.
- If the setup script failed, see [the setup troubleshooting entry](docs/troubleshooting.md#setup-script-fails-and-the-window-closes).

**MCP server fails to start:**
- Linux: Check the plugin log in `~/.config/kicad/` for Python tracebacks.
- Windows: Check the plugin log in `%APPDATA%/kicad/` for Python tracebacks.

**Schematic editor does not refresh after edits (KiCad 10):**
- On KiCad 10, the explicit `reload_kicad` tool cannot reload schematics via IPC. Your edits are already saved on disk; use **File → Revert** in the Schematic Editor to load them. Do not call or retry `reload_kicad` for schematics — the framework leaves schematic reloads to this manual step. On newer KiCad versions with IPC schematic revert support, the explicit `reload_kicad` tool can reload schematics when requested; the automatic end-of-turn refresh remains PCB-only.

**Maximum tool-call iterations reached:**
- The assistant allows at most 60 tool-call rounds per turn. This is a per-turn work cap, not a `reload_kicad` retry count (and the framework stops a turn early when the same failed tool call is repeated consecutively). For complex boards, split the work into stages — for example finish and review the schematic first, then placement, then routing — instead of asking for the whole board in one turn.

**LLM API errors:**
- Confirm the API key is correct in **Server → Settings**.
- Check that `llm_model` is a valid model name for your chosen provider.

## Contributing

1. Fork the repository
2. Create a feature branch
3. Add your changes with tests
4. Submit a pull request **against the `develop` branch**

> **PR requirements:**
> - One pull request should contain **only one** fix, enhancement, or
>   feature. If you have multiple independent changes, please submit them
>   as separate pull requests.
> - Include tests for your changes.

> **Branch policy:**
> - The `develop` branch is where new features are stabilized — please
>   submit your changes there first so they can be tested and reviewed.
> - The `main` branch is reserved for releasing versions. Changes are
>   merged from `develop` into `main` once they have passed testing.

## License

This project is open source under the MIT license.
