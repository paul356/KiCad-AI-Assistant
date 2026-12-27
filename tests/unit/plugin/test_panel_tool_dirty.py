"""Panel dirty-tracking for real vs synthetic (skipped) tool results."""

from __future__ import annotations

import collections
import types

import pytest

from tests.unit.plugin.test_active_project_state import _panel_module


@pytest.fixture()
def panel():
    with _panel_module() as module:
        obj = object.__new__(module.AssistantPanel)
        obj._stream_events = collections.deque()
        obj._event_gen = 1
        obj._pending_ai_text = ""
        obj._conv_entries = []
        obj._tool_calls_made = False
        obj._turn_had_text = False
        obj._stream_delta_chars = 0
        obj._cancel_event = None
        obj._conv_version = 0
        obj._use_webview = False
        obj._render_conversation = lambda *args, **kwargs: None
        obj._schematic_edited = False
        obj._pcb_edited = False
        obj._busy = False
        obj._toggle_send_stop = lambda busy: None
        obj._hide_stream_wrapper = lambda: None
        obj._stream_timer = types.SimpleNamespace(Stop=lambda: None)
        obj._follow_output_to_bottom = False
        obj._save_session_to_disk = lambda: None
        yield obj


def test_skipped_tail_edit_events_do_not_mark_dirty_or_warn(panel) -> None:
    panel._busy = True
    panel._stream_events.extend(
        [
            {
                "type": "tool_call",
                "name": "add_symbol_to_schematic",
                "args": {"schematic_path": "board.kicad_sch"},
                "result": {
                    "success": False,
                    "error": "tool call add_symbol_to_schematic not executed",
                    "skipped": True,
                },
                "_gen": 1,
            },
            {
                "type": "tool_call",
                "name": "add_footprints_to_pcb",
                "args": {"pcb_path": "board.kicad_pcb"},
                "result": {
                    "success": False,
                    "error": "tool call add_footprints_to_pcb not executed",
                    "skipped": True,
                },
                "_gen": 1,
            },
            {
                "type": "turn_end",
                "reply": "[Error] Tool failed repeatedly",
                "failure": "repeated_tool_failure",
                "_gen": 1,
            },
        ]
    )

    panel._on_stream_flush(None)

    assert panel._schematic_edited is False
    assert panel._pcb_edited is False
    texts = [entry.get("text", "") for entry in panel._conv_entries]
    assert not any("Schematic updated on disk" in text for text in texts)
    assert not any("Board view refreshed" in text for text in texts)


@pytest.mark.parametrize(
    ("name", "args", "flag"),
    [
        ("add_symbol_to_schematic", {"schematic_path": "board.kicad_sch"}, "_schematic_edited"),
        ("add_footprints_to_pcb", {"pcb_path": "board.kicad_pcb"}, "_pcb_edited"),
    ],
)
def test_executed_failed_edit_still_marks_dirty(panel, name, args, flag) -> None:
    panel._stream_events.append(
        {
            "type": "tool_call",
            "name": name,
            "args": args,
            "result": {"success": False, "error": "partial write failed"},
            "_gen": 1,
        }
    )

    panel._on_stream_flush(None)

    assert getattr(panel, flag) is True
