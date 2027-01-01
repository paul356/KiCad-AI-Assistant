# KiCad Plugin UX Design

## 1. Overview

The KiCad plugin provides an engineer-facing chat and action interface for an LLM that edits KiCad schematics through MCP tools. The plugin is responsible for gathering context, displaying LLM activity, and giving the engineer control over what changes are applied.

---

## 2. Panel Layout

The plugin opens as a KiCad action panel (docked or floating) with three zones:

```
┌──────────────────────────────────────────────────────────────┐
│  🔧 KiCad AI Assistant                                 [✕]   │
├──────────────────────────────────────────────────────────────┤
│                                                              │
│  CONVERSATION                                                │
│  ┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄    │
│  [User] Add a 100nF bypass capacitor near U1 pin 4           │
│                                                              │
│  [AI] Reading schematic…                                     │
│    ↳ extract_schematic_netlist  ✓ 32 nets                    │
│    ↳ search_library_symbols  ✓ "C" → Device:C                │
│    ↳ add_symbol_to_schematic  ✓ C3 placed at (120, 95)       │
│    ↳ schematic_apply_wiring_plan ✓ C3.1 → U1.4               │
│    ↳ add_label_to_schematic   ✓ C3.2 → GND net               │
│  I added C3 (100nF, Device:C) connected to U1 pin 4 and GND. │
│  Please review the change in the schematic editor.           │
│                                                              │
├──────────────────────────────────────────────────────────────┤
│  TOOL LOG  [collapse ▼]                                      │
│  ┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄    │
│  14:02:31 extract_schematic_netlist → 32 nets, 8 components  │
│  14:02:32 add_symbol_to_schematic → C3 at (120, 95)          │
│  14:02:33 schematic_apply_wiring_plan → C3.1–U1.4           │
├──────────────────────────────────────────────────────────────┤
│  [Reload Schematic]         [Ask something…]  [Send ↩]       │
└──────────────────────────────────────────────────────────────┘
```

---

## 3. Conversation Flow

### 3.1 Engineer enters a request
- Free-text input field at the bottom of the panel
- Enter or Send button submits
- Previous conversation is preserved in the panel scroll

### 3.2 Context injection
Before sending to the LLM, the plugin silently prepends the canonical project
record:
- Project root and project file (absolute)
- Every schematic file under the project root (absolute)
- Every PCB file under the project root (absolute)
- No "current" file: the record does not know which editor has focus

The engineer does not see this context payload; it is added automatically.

### 3.3 LLM response with tool calls
- Each tool call is shown in the conversation area as `↳ <tool_name>  ⏳ in progress…`
- When the tool returns, the indicator updates to `✓ <summary>` or `✗ <error>`
- Tool results are not shown in full to reduce clutter; the tool log (below) has full detail
- Multiple sequential tool calls are shown as a indented list under the initiating AI turn

### 3.4 Final LLM message
- Displayed as a regular chat message
- If one or more files were mutated, a notice appears: `⚠ Schematic file modified. [Reload Schematic]`

### 3.5 Reload notification
- After any successful mutation, the plugin shows a "Reload Schematic" button
- The engineer clicks it to trigger a KiCad file reload
- The plugin does **not** auto-reload without explicit confirmation because KiCad may have unsaved in-memory changes

---

## 4. Tool Log

- A collapsible section below the conversation area
- Shows: timestamp, tool name, key return fields, elapsed time
- On error: full error message in red
- "Clear log" button resets without affecting conversation history

---

## 5. Edit Approval Model

### Policy: immediate apply, manual reload

Tool mutations are **applied to disk immediately** when the LLM calls the tool. There is no staged approval gate before the file write. However:

- The file is written to disk but **not reloaded into KiCad** until the engineer clicks "Reload Schematic"
- A `.bak` backup is written before every mutation
- The engineer can discard the change by closing the panel and restoring from `.bak`

### Rationale
A pre-apply approval gate would require the plugin to preview a diff before writing, which is complex for KiCad's S-expression format and not required for the initial milestone. The `.bak` + manual reload pattern gives the engineer an implicit rejection path.

### Future: optional approval gate
A per-tool approve/reject mode can be added in a later milestone. In that mode, the plugin would hold mutations in memory and only write when explicitly confirmed.

---

## 6. Error Handling

| Situation | Plugin Behaviour |
|-----------|-----------------|
| Tool returns `{"success": false}` | Error shown in tool call indicator; LLM receives the error and can retry or report |
| MCP tool call exceeds the configured timeout (`mcp_tool_timeout_seconds`) | Explicit timeout error in the tool card; turn ends with a recorded error instead of hanging silently |
| Stop pressed during a long tool call | Tool card shows "tool call … interrupted by user"; the interruption is recorded in the session |
| MCP server not responding | Yellow warning banner: "Backend unavailable. [Restart]" |
| LLM API error | Red notice in chat: "LLM request failed: `<reason>`" |
| Schematic parse failure | Error shown in tool log; file is not written; backup is not needed |
| Network timeout (LLM) | Chat shows spinner timeout; engineer can retry |

---

## 7. Settings Panel

Accessed via **Server → Settings**. Exposes:
- LLM provider selector with a visible guidance note next to it stating the
  supported API formats: `openai` = OpenAI Chat Completions API (or an
  OpenAI-compatible custom endpoint), `anthropic` = Anthropic Messages API,
  `ollama` = Ollama native API, `bedrock` = Amazon Bedrock Runtime native
  `InvokeModel` API with an Anthropic Messages body. A custom endpoint URL must
  speak the selected provider's API format; other provider-native API formats
  are not supported (no translation or auto-detection), and the model name is
  passed through and must support tool calling (and vision when enabled)
- API key input (stored securely in KiCad plugin settings)
- Model selector
- Show/hide tool log by default
- MCP tool-call timeout (seconds) — deadline for long server tools; exceeded calls end the turn with an explicit error. Takes effect after the plugin restarts
- Server log path (read-only display)

---

## 8. First-Run Experience

On first open:
1. Panel shows a welcome message explaining the assistant
2. If no API key is configured, settings panel opens automatically
3. If MCP backend is not running, a one-time start prompt is shown
4. A brief example request is shown: "Try: 'List all components in the active schematic'"

---

## 9. Accessibility and Keyboard

- Chat input is focusable with Tab
- Enter sends; Shift+Enter inserts newline
- Conversation history is scrollable with arrow keys
- All interactive elements have labels for screen readers

---

## 10. Out of Scope for Milestone 1

- Diff/preview view of pending edits before they are written
- Undo/redo integration with KiCad's native undo stack
- Multi-turn context window management (conversation is not pruned)
- Streaming LLM responses (full response shown when complete)
- PCB editor interaction
