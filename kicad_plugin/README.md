# KiCad AI Assistant Plugin

This directory contains the KiCad action plugin that connects to the `kcaa` MCP server, allowing an LLM to edit KiCad schematics through natural-language chat.

## Architecture

```
KiCad (GUI)
  └─ kicad_plugin/          ← this directory (action plugin)
       ├─ __init__.py        ← KiCad plugin entry point
       ├─ settings.py        ← Load/save LLM API key and preferences
       ├─ server_manager.py  ← Start/stop the kcaa subprocess
       ├─ context_bridge.py  ← Collect active project/schematic paths from KiCad
       ├─ llm_client.py      ← Agentic tool-call loop (OpenAI / Anthropic)
       └─ ui/
            ├─ panel.py         ← Main chat panel (wx.Frame)
            └─ settings_dialog.py ← Settings dialog

kcaa MCP server (subprocess, streamable-http on localhost)
  └─ Profile: "plugin" — 163 tools; 27 are the milestone-1 schematic/symbol core below
```

## Installation

The plugin is a folder inside KiCad's user plugin directory. Release archives
already use `kicad_ai_assistant` for manual installs; keep that name so the
documented `cd`/setup commands and the manual-install convention match.
Renaming the installed folder is unsupported. `10.0` below is your KiCad
`<major>.<minor>` version.

| OS | Manual install (unzip `kicad_ai_assistant.zip` here) | PCM install (`Install from File...`) |
|----|-----------------------------------------------------|--------------------------------------|
| Linux | `~/.local/share/kicad/10.0/scripting/plugins` | `~/.local/share/kicad/10.0/3rdparty/plugins` |
| macOS | `~/Documents/KiCad/10.0/scripting/plugins` | `~/Documents/KiCad/10.0/3rdparty/plugins` |
| Windows | `%USERPROFILE%\Documents\KiCad\10.0\scripting\plugins` | `%USERPROFILE%\Documents\KiCad\10.0\3rdparty\plugins` |

`KICAD_DOCUMENTS_HOME` overrides the documents directory on every OS.

### 1. Install the plugin

**Manual install:** unzip `kicad_ai_assistant.zip` into the manual directory for
your OS. It creates `<manual>/kicad_ai_assistant/`; keep that name so the
documented `cd`/setup commands match. Do not hand-unzip into `3rdparty/plugins`
— that directory belongs to the Plugin and Content Manager, and a manually
copied folder there is not a PCM install.

**PCM install:** use `kicad_ai_assistant_pcm.zip`, not the manual archive. Open
**Preferences → Plugin and Content Manager → Install from File…** and select it.
KiCad extracts the package to
`<3rdparty>/plugins/com_github_paul356_kicad-ai-assistant/`; that package
directory is the plugin directory, with `__init__.py` directly inside it. PCM
updates keep `.venv` and the freerouting JAR (`keep_on_update`); rerun the
setup script after an update so the venv gets the matching `kcaa` version.

### 2. Run the setup script

The script creates `.venv`, installs `kcaa` and **PyMuPDF** (imported as
`fitz`, used for PDF import), and downloads the freerouting JAR. `uv` is
required; if it is missing the script prints an error and exits non-zero.
Install it from <https://docs.astral.sh/uv/getting-started/installation/>.

Run it from the installed plugin directory (the folder containing this README):

**Linux/macOS:**
```bash
cd "<installed plugin directory>"
./setup_plugin.sh
```

**Windows:**
```powershell
cd "<installed plugin directory>"
.\setup_plugin.bat
```

For a manual install the directory is
`...\scripting\plugins\kicad_ai_assistant`; for a PCM install it is
`...\3rdparty\plugins\com_github_paul356_kicad-ai-assistant`.

#### Installing an unreleased build

A PR branch or a CI `dist` artifact usually carries the same version as the last release, so a plain
install would silently keep the PyPI release and the new tools would be missing. Pass the build instead:

**Linux/macOS:**
```bash
./setup_plugin.sh /path/to/kcaa-build          # artifact file or source directory
```

**Windows:**
```powershell
.\setup_plugin.ps1 C:\path\to\kcaa-build       # artifact file or source directory
```

The local build is reinstalled over any equal version, and no `VERSION` file is required. Re-running
`./setup_plugin.sh` (or `.\setup_plugin.ps1`) **without** an argument targets the released `kcaa` from
PyPI again; if that release has the same version as the local build, delete `.venv` first to force the
PyPI copy back.

### 3. Enable the KiCad API

**Preferences → Plugins → Enable KiCad API.** The panel uses this IPC socket for
**Reload PCB**; without it that feature fails, while file-based editing keeps
working. This package does not declare the IPC runtime, so KiCad does not prompt
for the toggle — enable it manually.

### 4. Open KiCad

1. Open KiCad and load your project
2. In the PCB editor or schematic editor, go to **Tools → External Plugins → Refresh Plugins**
3. The **KiCad AI Assistant** plugin will appear in the plugin list
4. Click it to open the chat panel
5. Enter your LLM API key in **Server → Settings** if your endpoint requires one

## Configuration

Settings are stored under `<config>/kicad/<ver>/kcaa/kicad_ai_assistant.json`:
- Linux: `~/.config/kicad/10.0/kcaa/kicad_ai_assistant.json`
- macOS: `~/Library/Preferences/kicad/10.0/kcaa/kicad_ai_assistant.json`
- Windows: `%APPDATA%\kicad\10.0\kcaa\kicad_ai_assistant.json`

| Setting | Description | Default |
|---------|-------------|---------|
| `llm_provider` | `openai`, `anthropic`, `ollama`, or `bedrock` (see supported API formats below) | `openai` |
| `llm_api_key` | API key; optional for unauthenticated compatible endpoints | (empty) |
| `llm_model` | Model name | `gpt-4o` |
| `llm_base_url` | Custom endpoint URL; must speak the selected provider's API format | (uses provider default) |
| `server_port` | Fixed port for MCP server (0 = auto) | `0` |
| `show_tool_log` | Show tool-call log by default | `true` |

### Supported LLM providers and API formats

The plugin implements four LLM API formats. Selecting a provider picks the API
format (wire protocol) the plugin speaks; it does **not** automatically make
every vendor work:

| `llm_provider` | API format used by the plugin |
|----------------|-------------------------------|
| `openai` | OpenAI Chat Completions API (`/chat/completions`), including any OpenAI-compatible endpoint via `llm_base_url` |
| `anthropic` | Anthropic Messages API |
| `ollama` | Ollama native API (local or custom endpoint) |
| `bedrock` | Amazon Bedrock Runtime native `InvokeModel` API with an Anthropic Messages body (Claude models) |

- **Custom endpoints must speak the selected format.** The Custom endpoint URL
  (in **Server → Settings**) is sent through the selected provider's code path,
  so it must match that API format: `openai` expects OpenAI Chat Completions
  (for example an OpenAI-compatible gateway), `anthropic` expects the Anthropic
  Messages API, `ollama` expects the Ollama native API, and `bedrock` uses
  Bedrock Runtime `InvokeModel`.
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

## Available Tools (Milestone 1)

The plugin registers 163 tools in total (the full profile adds 6 kicad-cli-dependent tools including `schematic_review_wiring`, for 169 total). The 27 tools below are the milestone-1 schematic/symbol core:

- **Netlist inspection:** `extract_schematic_netlist`, `find_component_connections`
- **Symbol search:** `search_library_symbols`, `get_library_symbol`, `list_symbol_libraries`, `get_library_symbol_pins` + 4 more
- **Component editing:** `add_symbol_to_schematic`, `remove_symbol_from_schematic`, `set_symbol_property`, `get_symbol_text`, `set_symbol_text` + 6 more
- **Wire planning/editing:** `schematic_plan_wiring`, `schematic_apply_wiring_plan` (single-page and hierarchical multi-sheet, per-page atomic writes with rollback), `schematic_review_placement`, `delete_wire_from_schematic`, `delete_junctions_from_schematic`, `prune_orphan_junctions`

The reviewed schematic → PCB agent loop (sync → placement plan/apply →
route plan/execute → reviews/DRC → checkpoints) is documented in
[`docs/pcb-workflow.md`](../docs/pcb-workflow.md) and exercised end to end by
`tests/integration/test_sch_to_pcb_workflow.py`.

See `docs/plugin/tool_contract.md` for full documentation.

## Safety

- Every schematic mutation writes a `.kicad_sch.bak` backup before saving
- The MCP server only listens on `127.0.0.1` (never exposed to the network)
- The LLM API key is stored in the KiCad config directory, not in environment variables or source code
- File mutations are visible to you before you click **Reload Schematic**

## Development

To exercise the plugin outside KiCad, use a **source checkout** — this snippet imports `kicad_plugin.*` and uses the checkout's `.venv`:

```bash
cd /path/to/kcaa
.venv/bin/python3 -c "
from kicad_plugin.settings import PluginSettings
from kicad_plugin.server_manager import ServerManager
s = PluginSettings.load()
mgr = ServerManager(s)
print('Settings:', s)
"
```

An **installed plugin directory** has a different layout: the directory itself is the package (`__init__.py`, `settings.py`, `server_manager.py`, `ui/` directly at the top level, with no `kicad_plugin` subpackage). The checkout command above therefore fails there with `ModuleNotFoundError: No module named 'kicad_plugin'`; launch the plugin through KiCad instead.
