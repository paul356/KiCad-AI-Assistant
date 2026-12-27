"""
AssistantPanel: the main wx.Frame for the KiCad AI Assistant plugin.

Layout:
  ┌──────────────────────────────────────────────────────────┐
  │  Conversation log (scrollable, tool calls folded inline) │
  ├──────────────────────────────────────────────────────────┤
  │  [input field]                             [Stop]        │
  └──────────────────────────────────────────────────────────┘
"""

from __future__ import annotations

import collections
from collections.abc import Callable, Iterable
import dataclasses
import datetime
import json
import logging
import os
import threading
import time
from typing import Any

from .. import project_state as _pstate
from ..project_resolution import find_project_file
from .colors import ERR_HEX, WARN_HEX
from .stream_events import apply_stream_event, make_ai_entry

log = logging.getLogger(__name__)

# Project watch: poll the open board every second; rescan the project tree
# only every fifth tick.  A project switch is noticed on the next tick, a new
# or removed sub-sheet within five ticks.
_PROJECT_TICK_MS = 1000
_PROJECT_SCAN_TICKS = 5

# Replay poll for a conversation render deferred behind a modal or
# quasi-modal dialog (issue #339).  Slow enough to be invisible, fast enough
# that the conversation catches up as soon as the dialog closes.
_MODAL_RENDER_POLL_MS = 200

# Find-as-you-type debounce.  EVT_TEXT must not run JS: RunScript pumps the
# GTK loop and resets GtkEntry's caret (issue #341), and RunScriptAsync avoids
# both the pump and the modal-dialog abort (#339).  750 ms waits for the user
# to stop typing before a search is issued.
_SEARCH_DEBOUNCE_MS = 750

# Result modes of _execute_find(), the single find-script dispatcher.
_SEARCH_SENT_ASYNC = "async"  # handed to RunScriptAsync; reply via message
_SEARCH_RAN_SYNC = "sync"  # synchronous RunScript; label updated in place
_SEARCH_DEFERRED = "deferred"  # modal dialog owns the loop; nothing ran
_SEARCH_FAILED = "failed"  # re-entrant sync call or execution error

# Async render/probe dispatch (issue #342).  No call site may use the
# synchronous RunScript: it pumps the event loop (wxYield), and a click queued
# during that pump can open a quasi-modal dialog whose nested loop then starts
# while our script call is still on the stack (issue #339).  Every
# render/probe script leaves through _dispatch_render, which posts it with
# RunScriptAsync and receives the result as a "kcaa" script message.  The
# synchronous call survives only as _dispatch_render's fallback for backends
# without the script-message channel.
_SCRIPT_TIMEOUT_MS = 2000  # reply deadline for one dispatched script
_SCRIPT_SWEEP_MS = 250  # timeout sweep cadence while requests are pending

# Pending-request kinds: renders own the replay flags, probes are read-only.
_SCRIPT_KIND_RENDER = "render"
_SCRIPT_KIND_PROBE = "probe"

# Request labels that decide post-reply bookkeeping.
_SCRIPT_LABEL_REBUILD = "update_conversation"
_SCRIPT_LABEL_APPEND = "append_entry"
_SCRIPT_LABEL_STREAM_UPDATE = "stream_update"
_SCRIPT_LABEL_WRAPPER_HIDE = "hide_stream_wrapper"
_SCRIPT_LABEL_JUMP_START = "jump_start"
_SCRIPT_LABEL_JUMP_LATEST = "jump_latest"
_SCRIPT_LABEL_SHELL = "shell_probe"
_SCRIPT_LABEL_DIAG = "diag_probe"

# Shell readiness probe (issue #342 review): EVT_WEBVIEW_LOADED is not raised
# on every WebView2 version, so the probe is the only readiness source and a
# single lost reply must not stall rendering forever.  Retries are bounded;
# the first one waits for the page's scripts, the rest back off.
_SHELL_PROBE_FIRST_DELAY_MS = 1000
_SHELL_PROBE_RETRY_MS = (250, 500, 1000, 2000)
_SHELL_PROBE_MAX_ATTEMPTS = 5
# Once the budget is spent the probe is not retried on every modal tick: it
# waits one quiet period and then starts a fresh budget (issue #342 note 3).
_SHELL_PROBE_IDLE_RESET_S = 10.0
_SHELL_PROBE_IDLE_RESET_MS = int(_SHELL_PROBE_IDLE_RESET_S * 1000)


@dataclasses.dataclass
class _PendingScript:
    """One dispatched script awaiting its exec reply.

    The render flags live here rather than in the shared ``_pending_*``
    attributes: an overlapping request must not overwrite the flags of the
    request whose reply (or timeout) is being reported.
    """

    seq: int
    kind: str
    label: str
    js_len: int
    deadline: float  # time.monotonic() deadline
    retry_on_failure: bool
    force_scroll_to_bottom: bool
    replace: bool
    follow: bool
    restore_search: bool = False
    generation: int = 0  # page generation at dispatch (stale replies dropped)


def _wrap_script(seq: int, js: str, *, expression: bool = False) -> str:
    """Wrap one script so its result comes back over the "kcaa" channel.

    ``expression=True`` evaluates ``js`` as an expression and reports its
    value (``return (js);``); without it ``js`` runs as a statement block and
    the reply carries ``result: null``.  A statement-mode block would
    otherwise return ``undefined``, which ``JSON.stringify`` drops — so the
    wrapper normalises ``undefined`` to ``null`` for both modes.

    The payload is ``{kind:'exec', seq, ok, result, error}``.  Braces are
    concatenated here, never formatted into the template, and every ``js`` is
    followed by a newline so a trailing ``//`` comment cannot comment out the
    wrapper tail.
    """
    if expression:
        body = "return (\n" + js + "\n);"
    else:
        body = js + "\n"
    return (
        "(function(){var s=" + str(seq) + ";var r=null;var e=null;"
        "try{r=(function(){\n" + body + "})();}catch(x){e=String(x&&x.message||x);}"
        "if(r===undefined){r=null;}"
        "try{kcaa.postMessage(JSON.stringify({kind:'exec',seq:s,ok:e===null,"
        "result:r,error:e}));}catch(_){}})()"
    )


def _same_project_content(left: dict, right: dict) -> bool:
    """Compare two state records ignoring the ``written_at`` stamp."""
    return {k: v for k, v in left.items() if k != "written_at"} == {
        k: v for k, v in right.items() if k != "written_at"
    }


def _take_autoroute_snapshot(
    board_path: str, base_url: str, call_tool, state_file: str | None = None
) -> tuple[str, str | None]:
    """Snapshot the project before FreeRouting touches the board.

    Returns ``(backup_path, error)``.  Any failure to save the snapshot —
    unresolvable project, unavailable include list, or a failing MCP call —
    yields an actionable *error* and the caller aborts before launching the
    router, matching the fail-closed pre-edit path.
    """
    if not board_path or not os.path.isfile(board_path):
        return "", (
            f"Auto Route needs the board saved to disk first: "
            f"{board_path or '(unsaved board)'}. Save the .kicad_pcb file, "
            "then retry."
        )

    from ..llm_client import (
        ProjectSnapshotUnavailable,
        _resolve_project,
        _snapshot_include_files,
    )

    project_path, project_error = _resolve_project(board_path, state_file)
    if project_path is None:
        return "", (
            project_error
            or (
                f"Auto Route needs a KiCad project before routing: no .kicad_pro "
                f"found for {board_path!r}. Save or create a project alongside the "
                "board (File → Save Project), then retry."
            )
        )
    try:
        include_files = _snapshot_include_files(project_path, board_path, state_file)
    except ProjectSnapshotUnavailable as exc:
        log.warning("autoroute: project snapshot unavailable: %s", exc)
        return "", str(exc)
    try:
        result = call_tool(
            base_url,
            "save_project_version",
            {
                "project_file": project_path,
                "include_files": include_files,
            },
        )
    except Exception as exc:  # noqa: BLE001 -- report instead of crashing the UI
        log.warning("autoroute: version snapshot failed: %s", exc)
        return "", f"Auto Route could not save a project snapshot before routing: {exc}"
    if not isinstance(result, dict):
        return "", (
            "Auto Route could not save a project snapshot before routing: "
            "the server returned an invalid result."
        )
    if result.get("success") is False or "error" in result:
        detail = result.get("error") or "the server reported failure"
        log.warning("autoroute: version snapshot failed: %s", detail)
        return "", f"Auto Route could not save a project snapshot before routing: {detail}"
    archive_path = result.get("archive_path")
    if not archive_path:
        log.warning("autoroute: version snapshot returned no archive path")
        return "", (
            "Auto Route could not save a project snapshot before routing: "
            "the server returned no archive path."
        )
    log.info("autoroute: project version snapshot saved to %s", archive_path)
    return archive_path, None


try:
    import wx
    import wx.html

    _WX_AVAILABLE = True
except ImportError:
    _WX_AVAILABLE = False

# Try to use WebView (HTML5 + <details>/<summary> for folding).
# Falls back to wx.html.HtmlWindow when unavailable.
_WEBVIEW_AVAILABLE = False
if _WX_AVAILABLE:
    try:
        import wx.html2 as _wx_html2

        _WEBVIEW_AVAILABLE = True
    except ImportError:
        pass


def _strip_images_from_history(history: list[dict]) -> list[dict]:
    """Drop image_url blocks (base64 bloat) from history before persisting."""
    stripped = []
    for msg in history:
        content = msg.get("content")
        if isinstance(content, list):
            text_blocks = [b for b in content if b.get("type") == "text"]
            if len(text_blocks) == 1:
                content = text_blocks[0].get("text", "")
            elif text_blocks:
                content = text_blocks
            else:
                content = ""
            msg = {**msg, "content": content}
        stripped.append(msg)
    return stripped


_IMAGE_PREVIEW_BYTES = 16

# Upgrade dialog width budget.  The labels wrap at ``_UPGRADE_DIALOG_WRAP`` and
# the dialog height comes from the laid-out sizer, so no platform font/DPI can
# clip the hint; the minimum width stops it collapsing to a narrow column.
_UPGRADE_DIALOG_WRAP = 440
_UPGRADE_DIALOG_MIN_WIDTH = 460

_EDITABLE_INSTALL_MESSAGE = (
    "kcaa is installed in editable mode (source checkout); the panel will not "
    "upgrade the plugin. Update the checkout and rerun setup_plugin.sh."
)


# Prompt-field drag limits.  The default is DIP-scaled at the call site; the
# helper below stays DPI-free so it can be unit-tested without wx.
_PROMPT_MIN_HEIGHT = 28


def _prompt_height_for_drag(
    start_height: int, dy: int, max_height: int, min_height: int = _PROMPT_MIN_HEIGHT
) -> int:
    """New prompt-field height for a pointer delta.

    ``dy`` is positive when the pointer moved up (grow).  ``max_height`` is the
    cap measured at drag start: the current height plus whatever vertical
    space the conversation view can give up before its 120 px floor.  The
    result is clamped to ``[min_height, max(min_height, max_height)]``; when
    the cap is below the minimum, the minimum wins.
    """
    return max(min_height, min(max(min_height, max_height), start_height + dy))


def _elide_tool_result_image(result: Any) -> Any:
    """Shallow-copy a tool result for UI display, eliding base64 image data.

    Tools that render a PNG (e.g. ``export_pcb_layer_image``) return the
    payload as a ``_image`` dict of ``{media_type, data}`` — tens of
    thousands of base64 characters that would flood the tool card and the
    persisted session.  The copy keeps only the first few bytes of the
    payload plus a byte-length marker so the UI still shows that an image
    was returned.  The caller's original dict is never mutated: the LLM
    history consumes the full payload afterwards (``run_engineer_request``
    pops ``_image`` after the ``on_tool_call`` callback).
    """
    if not isinstance(result, dict):
        return result
    img = result.get("_image")
    if not isinstance(img, dict) or not isinstance(img.get("data"), str):
        return result
    data = img["data"]
    if len(data) <= _IMAGE_PREVIEW_BYTES:
        return result
    out = dict(result)
    out["_image"] = {
        **img,
        "data": f"{data[:_IMAGE_PREVIEW_BYTES]}…[{len(data)} bytes]",
    }
    return out


def _should_offer_update(latest: str, current: str) -> bool:
    """Panel-side decision: offer an upgrade when the release tag differs."""
    from .. import updater

    return updater.is_update_available(latest, current)


def _update_check_message(result, current: str, editable: bool = False) -> str | None:
    """Message for a finished manual update check, or None to offer an upgrade.

    ``result`` is an ``updater.CheckResult``.  The wording distinguishes an
    unusable release (``metadata``) from a transport failure (``network`` /
    ``timeout``), so the panel never blames the connection for a release that
    simply lacks the assets the updater needs.  ``editable`` is the plugin
    venv's PEP 610 editable state; a source ``kcaa`` install is never offered
    an in-panel upgrade, so it always gets a message (no dialog, no banner).
    """
    from .. import updater

    if result.info is None:
        if result.reason == updater.CHECK_REASON_METADATA:
            return "Could not check for updates: the latest release is missing required files."
        return "Could not check for updates. Check your network connection and try again."

    if editable:
        return _EDITABLE_INSTALL_MESSAGE
    if _should_offer_update(result.info.version, current):
        return None
    return f"You are running the latest version ({current})."


def _jump_chevron_geometry(
    width: int, height: int, direction: str
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]]:
    """Return (tip, left_wing, right_wing) for the up/down chevrons."""
    cx = width / 2
    cy = height / 2
    if direction == "up":
        return ((cx, cy - 3.5), (cx - 6.0, cy + 3.5), (cx + 6.0, cy + 3.5))
    if direction == "down":
        return ((cx, cy + 3.5), (cx - 6.0, cy - 3.5), (cx + 6.0, cy - 3.5))
    raise ValueError(f"unknown jump chevron direction: {direction!r}")


def _is_dialog_window(window: Any) -> bool:
    """True for a ``wx.Dialog``-like object, without importing wx.

    ``wx.Frame`` has no ``IsModal``/``ShowModal``; only dialog windows do.
    Duck typing keeps this decision testable with plain fakes.
    """
    return hasattr(window, "IsModal") and hasattr(window, "ShowModal")


def _dialog_owns_event_loop(window: Any) -> bool:
    """True when a shown window is a dialog with a nested modal event loop.

    Two dialog flavours own such a loop:

    * ``wx.Dialog::ShowModal()`` -- ``IsModal()`` is true;
    * KiCad's ``DIALOG_SHIM::ShowQuasiModal()`` -- ``IsModal()`` is false
      (the dialog is merely ``Show()``-ed) but its parent is disabled by
      ``WINDOW_DISABLER(parent)`` right before the nested
      ``wxGUIEventLoop::Run()``.

    ``WINDOW_DISABLER`` disables only the dialog's parent -- not every
    top-level window as ``wxWindowDisabler`` would -- so the plugin's own
    frame stays enabled.  The disabled parent is therefore the reliable
    footprint of a KiCad quasi-modal.

    A non-modal dialog with no parent is not blocking: without a disabled
    parent there is no observable evidence of a nested loop, and a plain
    floating dialog must not stall the conversation indefinitely.  A parent
    that is a child of a disabled window reports ``IsEnabled()`` false too,
    so inspecting the immediate parent is sufficient.
    """
    if not _is_dialog_window(window):
        return False
    if window.IsModal():
        return True
    parent = window.GetParent()
    return parent is not None and not parent.IsEnabled()


def _window_blocks_render(window: Any, is_plugin_window: Callable[[Any], bool]) -> bool:
    """True when this window owns a nested loop that forbids ``RunScript``.

    Windows that vanish between enumeration and probing raise from the
    duck-typed calls; such a window is ignored rather than aborting the scan.
    """
    try:
        if not window.IsShown():
            return False
        if is_plugin_window(window):
            return not window.IsEnabled()
        return _dialog_owns_event_loop(window)
    except Exception:
        return False


def _render_blocking_window(
    windows: Iterable[Any], is_plugin_window: Callable[[Any], bool]
) -> Any | None:
    """Return the top-level window whose event loop forbids ``RunScript``.

    ``windows`` is any iterable of window-like objects and only
    ``IsShown()``/``IsModal()``/``IsEnabled()``/``GetParent()`` are read, so
    this is pure enough to unit-test without a wx instance.

    Calling ``RunScript`` while an application-modal or quasi-modal dialog
    owns a nested wx event loop pumps that loop (``YieldFor``) while WebKit
    creates a JS context; on GTK this aborts the process (issue #339).

    Blocking signals (any one suffices):

    * a shown modal dialog (``IsModal()`` true);
    * a shown non-modal dialog whose parent is disabled -- the
      ``DIALOG_SHIM::ShowQuasiModal()`` footprint.  Checking only whether
      our own window is disabled is not enough: quasi-modal disables the
      dialog's parent (the PCB editor), not every top-level window, so the
      plugin frame remains enabled;
    * one of our own visible top-level windows disabled by a true
      application-modal dialog.

    Hidden windows, plain (non-dialog) top-level windows and our own enabled
    windows do not block.  Windows that vanish between enumeration and
    probing are ignored.
    """
    for window in windows:
        if _window_blocks_render(window, is_plugin_window):
            return window
    return None


if _WX_AVAILABLE:

    class _FileDropTarget(wx.FileDropTarget):
        """Drag-and-drop handler for images and PDFs onto the input box."""

        def __init__(self, panel: AssistantPanel) -> None:
            super().__init__()
            self._panel = panel

        def OnDropFiles(self, x: int, y: int, filenames: list[str]) -> bool:  # noqa: N802
            log.info("OnDropFiles: %d file(s)", len(filenames))
            for path in filenames:
                ftype = "pdf" if path.lower().endswith(".pdf") else "image"
                entry = (path, ftype)
                if entry not in self._panel._attached_files:  # noqa: SLF001
                    self._panel._attached_files.append(entry)  # noqa: SLF001
            self._panel._refresh_attachments_bar()  # noqa: SLF001
            return True

    class AssistantPanel(wx.Frame):
        """Main floating panel for the KiCad AI Assistant."""

        def __init__(self, parent, server_mgr, settings) -> None:
            super().__init__(
                parent,
                title="KiCad AI Assistant",
                size=(520, 680),
                style=wx.DEFAULT_FRAME_STYLE,
            )
            self._server_mgr = server_mgr
            self._settings = settings
            self._llm_client: Any | None = None
            self._fp_sync_pending: str | None = None
            # True once the MCP backend reported a successful start; the LLM
            # client is only created when this and panel display both hold.
            self._server_ready: bool = False
            self._busy = False
            # threading.Event for cancelling an in-progress LLM turn
            self._cancel_event: threading.Event | None = None
            # FIFO of stream-lifecycle events produced by the background LLM
            # thread (text_start/text_chunk/text_end/tool_call/turn_end).
            # The 50 ms _stream_timer is the ONLY consumer; it drains the
            # queue in order and renders once per tick.
            self._stream_events: collections.deque = collections.deque()
            # Generation of the active turn.  Every event carries the
            # generation it was emitted under; the consumer drops events of
            # older turns (a cancelled turn's leftover text and turn_end).
            self._event_gen: int = 0
            # True once any text chunk of the active turn was consumed
            # (replaces the old was_streamed / ai_turn_started tracking).
            self._turn_had_text: bool = False
            # Set to True when at least one tool call happens during a turn
            self._tool_calls_made: bool = False
            # Set to True when any tool modifies a .kicad_sch file this turn
            self._schematic_edited: bool = False
            # Set to True when any tool modifies a .kicad_pcb file this turn
            self._pcb_edited: bool = False
            # Structured conversation history for HTML rendering.
            # Each entry is one of:
            #   {"type": "user",   "text": str}
            #   {"type": "ai",     "text": str,
            #                      "tools": [{"name":str,"args":dict,"result":dict},...]}
            #   {"type": "status", "text": str, "color_hex": str}
            self._conv_entries: list[dict] = []
            # Accumulates streamed AI text before it is finalised as an entry
            self._pending_ai_text: str = ""
            # Basename of the current session file; None means no file yet.
            # _save_session_to_disk overwrites this file when set, or creates
            # a new timestamped one otherwise.
            self._current_session_file: str | None = None
            # Keep the conversation pinned to the newest output while one AI
            # turn is actively streaming / appending tool results.
            self._follow_output_to_bottom: bool = False
            # True while SetPage(shell) is in-flight.  Only relevant during
            # initial shell load — subsequent updates use the async dispatcher.
            self._page_loading: bool = False
            # True once the shell HTML (CSS + JS framework + empty containers)
            # has been successfully loaded into the WebView.
            self._set_shell_loaded(False, "init")
            # True while any WebView script is in-flight.  The lock is taken
            # by _dispatch_render and released by the exec reply (or the
            # timeout sweep), so re-entrant dispatches are turned into
            # "defer and replay as a full rebuild" instead of interleaving.
            self._js_running: bool = False
            # Set when a render is skipped (script in flight / shell not
            # loaded / page loading).  Flushed as a full-conversation rebuild
            # by whoever releases the render lock, or by the shell-load
            # completion path.
            self._render_pending: bool = False
            # Flags of the render request that set _render_pending.  The
            # deferred request owns them; the replay must not borrow the
            # flags of whichever call happens to release the lock.
            self._pending_force_scroll_to_bottom: bool = False
            self._pending_replace: bool = False
            self._pending_follow: bool = False
            # True when the stream-wrapper table is visible in the shell.
            self._stream_wrapper_visible: bool = False
            # Shell load retry counter (prevents infinite retry on WebView2 failure).
            self._shell_retry_count: int = 0
            # Paths of images the user attached for the next message (cleared
            # after send). Populated via the "Attach image" button or clipboard.
            self._attached_files: list[tuple[str, str]] = []  # (path, "image"|"pdf")

            # Page-load watchdog: if _on_webview_loaded never fires (WebView2
            # glitch on Windows), reset _page_loading so renders are not
            # permanently blocked.
            self._page_watchdog = wx.Timer(self)
            # Replay poll for renders deferred while an application-modal or
            # KiCad quasi-modal dialog owns a nested wx event loop (issue
            # #339).  Created stopped; started only while a deferred render
            # waits for that dialog to close.
            self._modal_render_timer = wx.Timer(self)
            # Async render/probe dispatch (issue #342): one monotonic sequence
            # counter, one pending table keyed by seq, and one sweep timer that
            # fails requests past their deadline.  The sweep runs only while
            # requests are pending.
            self._script_seq: int = 0
            self._script_requests: dict[int, _PendingScript] = {}
            self._script_timeout_timer = wx.Timer(self)
            # Shell readiness probe: bounded retries with backoff, armed from
            # EVT_WEBVIEW_LOADED and from every probe timeout.  The page
            # generation increments whenever the shell is (re)loaded; a probe
            # reply from an older generation is discarded.
            self._shell_probe_timer = wx.Timer(self)
            self._shell_probe_attempts: int = 0
            self._shell_probe_timeouts: int = 0
            self._shell_probe_last_ts: float = 0.0
            self._page_generation: int = 0
            # Find/search runs off RunScriptAsync: EVT_TEXT only stores the
            # query and restarts this debounce; results arrive through the
            # "kcaa" script message handler and carry a sequence number so a
            # stale result cannot overwrite a newer one.
            self._search_timer = wx.Timer(self)
            self._search_query: str = ""
            self._search_seq: int = 0
            # True once the "kcaa" script message channel is registered with
            # the WebView.  Find results and async render/probe replies both
            # arrive through it, so this flag gates every async dispatch and
            # both fall back to synchronous RunScript without it.
            self._script_channel_ok: bool = False
            # True while the synchronous find fallback's RunScript is in
            # flight.  RunScript pumps the loop, so EVT_TEXT can re-enter
            # _execute_find; a second call would reset WebView's single
            # sync-result slot and could spin forever.
            self._search_script_running: bool = False
            # Monotonic timestamp of the last read-only page probe; the
            # per-tick diagnostic is throttled to at most once per second.
            self._last_diag_ts: float = 0.0
            # Send timestamps by search sequence number, used to log the
            # async round-trip time.  Bounded: at most 10 outstanding seqs.
            self._search_sent_at: dict[int, float] = {}
            # A find action deferred while a modal dialog owns the event
            # loop.  The shared 200 ms replay timer executes it once the
            # dialog closes; kind is search/next/prev/clear.
            self._search_pending: bool = False
            self._search_pending_kind: str = ""
            # Project-scoped session watch: tracks the open KiCad project so
            # switching projects can re-offer that project's saved sessions
            # (same flow as startup auto-restore). Started by _init_llm_client.
            # _published is the last valid record this panel wrote; it drives change
            # detection and is the session-stamp fallback when the state file
            # is unreadable.
            self._published: dict | None = None
            self._ticks_until_scan: int = 0
            self._project_watch_timer = wx.Timer(self)
            # Version-based dirty tracking: _conv_version bumps on every
            # conversation mutation; saves skip the write when the last
            # successful save already covered the current version (a plain
            # close must not rewrite — and re-stamp — the session file).
            self._conv_version: int = 0
            self._saved_conv_version: int = 0

            # ---- Self-update state ----
            # One silent check per panel lifetime; manual checks may run later.
            self._update_check_started: bool = False
            self._update_check_running: bool = False
            self._update_in_progress: bool = False
            self._update_cancel_event: threading.Event | None = None
            self._recovery_checked: bool = False
            self._check_updates_item: Any | None = None
            self._update_progress: Any | None = None
            self._update_progress_timer: Any | None = None

            self._build_ui()
            self._start_server()
            self.Centre()

        # ------------------------------------------------------------------ #
        # UI Construction
        # ------------------------------------------------------------------ #

        # Colour palette (RGB tuples) — centralised for easy theming
        _C_USER = (34, 85, 204)  # Blue    – "You:" prefix
        _C_AI = (0, 130, 80)  # Green   – "AI:" prefix
        _C_TOOL = (120, 120, 120)  # Grey    – tool-call lines
        _C_OK = (0, 140, 0)  # Green   – success notices
        _C_WARN = (190, 100, 0)  # Amber   – warnings
        _C_ERR = (190, 30, 30)  # Red     – errors
        _C_GREY = (140, 140, 140)  # Grey   – idle status dot
        _BG_CONV = wx.Colour(245, 247, 252)  # Very light blue-grey conversation bg
        _BG_TOOL = wx.Colour(250, 248, 240)  # Warm off-white tool-log bg
        # Separator bar above the prompt field; mid-grey reads on light and dark
        # themes without competing with the native text control.
        _BG_GRIP = wx.Colour(198, 203, 213)

        # Hex equivalents for HTML rendering
        _C_USER_HEX = "#2255CC"
        _C_AI_HEX = "#008250"
        _C_TOOL_HEX = "#787878"
        _C_OK_HEX = "#008C00"
        _C_WARN_HEX = WARN_HEX  # from ui/colors.py (single source of truth)
        _C_ERR_HEX = ERR_HEX  # from ui/colors.py (single source of truth)
        _BG_CONV_HEX = "#F5F7FC"

        @staticmethod
        def _build_shell_html() -> str:
            """Build the static shell HTML (CSS + JS framework + empty containers).

            This is loaded once via SetPage at startup.  All subsequent UI
            updates happen through async script calls to the JS functions defined
            here — SetPage is never called again (unless the shell needs to be
            reloaded after a WebView error).
            """
            import os

            # Get the path to shell.js (in the same directory as this file)
            script_dir = os.path.dirname(os.path.abspath(__file__))
            shell_js_path = os.path.join(script_dir, "shell.js")

            # Read the JS file
            js_code = "// shell.js not found"
            try:
                with open(shell_js_path, encoding="utf-8") as f:
                    js_code = f.read()
                log.info("Loaded shell.js: %d bytes", len(js_code))
                # Check first few chars
                log.info("shell.js starts with: %s", js_code[:100])
            except Exception as e:
                log.error("Failed to load shell.js: %s", e)

            return (
                "<!DOCTYPE html><html><head><meta charset='utf-8'>"
                "<style>"
                "body{font-family:Microsoft YaHei,Ubuntu,Noto Sans CJK SC,Noto Sans CJK,DejaVu Sans,Arial,sans-serif;font-size:11pt;font-weight:400;background:#F5F7FC;margin:4px;color:#1E1E1E}"
                "table.msg{width:100%;border-collapse:collapse;margin-bottom:8px}"
                "table.msg td{padding:8px 10px;border-radius:4px}"
                ".tool-list{margin-top:6px;font-size:9pt}"
                "details.tools{margin:2px 0}"
                "details.tools summary{cursor:pointer;color:#333;font-weight:600;user-select:none;"
                "padding:2px 4px;border-radius:3px;list-style:disclosure-closed}"
                "details.tools summary:hover{background:#e8e8e8}"
                "details.tools[open] summary{list-style:disclosure-open}"
                ".tool-entry{margin:2px 0;padding:4px 8px;background:#f5f5f0;"
                "border-left:3px solid #999;border-radius:2px;"
                "font-family:Microsoft YaHei UI,monospace;font-size:9pt;font-weight:600;white-space:pre-wrap;"
                "word-break:break-all;color:#222}"
                ".tool-ok{border-left-color:#2e7d32}"
                ".tool-err{border-left-color:#c62828}"
                "pre{font-family:Microsoft YaHei UI,monospace;white-space:pre;background:#e8e8e8;"
                "padding:8px;border-radius:4px;overflow-x:auto;font-size:9pt;font-weight:500;"
                "line-height:1.4;color:#222}"
                "pre code{background:none;padding:0;border-radius:0;font-size:inherit}"
                "code{font-family:Microsoft YaHei UI,monospace;background:#e0e0e0;"
                "padding:1px 3px;border-radius:2px;font-weight:600}"
                "mark.search-match{background:#FFEB3B;color:#000;padding:0 1px;border-radius:1px}"
                "mark.search-active{background:#FF9800;color:#fff;padding:0 1px;border-radius:1px}"
                "</style>"
                "<script>" + js_code + "</script>"
                "</head>"
                "<body>"
                "<div id='conversation'></div>"
                "<table class='msg' id='stream-wrapper' style='display:none'>"
                "<tr><td style='background:#EBF7F2'>"
                "<b><span style='color:#008250'>AI</span></b><br>"
                "<div id='pending-ai-text'></div>"
                "</td></tr></table>"
                "</body></html>"
            )

        def _set_shell_loaded(self, value: bool, reason: str) -> None:
            """Assign _shell_loaded and log the transition with its reason."""
            self._shell_loaded = value
            if value:
                self._cancel_shell_probe()
            log.info("render: shell_loaded -> %s (reason=%s)", value, reason)

        def _load_shell(self, reason: str) -> None:
            """Load the static shell HTML into the WebView.

            Called once at startup and on WebView error recovery.  After this,
            all UI updates go through the async script dispatcher — SetPage is
            never called again
            (unless the shell needs to be reloaded).
            """
            log.info("render: load_shell called (reason=%s)", reason)
            shell_html = self._build_shell_html()
            log.debug("Loading shell HTML: %d bytes", len(shell_html))
            # A new page invalidates everything in flight: requests from the
            # old document cannot be answered and a probe reply must not
            # confirm a page that is being replaced.
            self._page_generation += 1
            self._abort_script_requests()
            self._cancel_shell_probe()
            self._shell_probe_attempts = 0
            self._shell_probe_timeouts = 0
            self._page_loading = True
            self._set_shell_loaded(False, "page-load-start")
            self._stream_wrapper_visible = False
            self._page_watchdog.Start(5000, oneShot=True)
            self._conv_view.SetPage(shell_html, "")

        def _build_ui(self) -> None:
            panel = wx.Panel(self)
            self._ui_panel = panel  # stored for Layout() calls
            vbox = wx.BoxSizer(wx.VERTICAL)

            # ---- Conversation view (WebView when available, HtmlWindow fallback) ----
            self._use_webview = False
            if _WEBVIEW_AVAILABLE:
                try:
                    self._conv_view = _wx_html2.WebView.New(
                        panel,
                        style=wx.BORDER_SUNKEN,
                    )
                    self._use_webview = True
                    self.Bind(
                        _wx_html2.EVT_WEBVIEW_LOADED,
                        self._on_webview_loaded,
                        self._conv_view,
                    )
                    self.Bind(
                        _wx_html2.EVT_WEBVIEW_ERROR,
                        self._on_webview_error,
                        self._conv_view,
                    )

                    # Block navigation to any URL — prevents files (PDFs, images,
                    # etc.) dropped onto the WebView from being opened inside it.
                    # Only the shell page (loaded via SetPage) should ever display.
                    #
                    # NOTE (Windows): wx.html2.WebView.SetPage() triggers a
                    # EVT_WEBVIEW_NAVIGATING with a `data:text/html;base64,...`
                    # URL on WebView2.  Vetoing it would silently break the
                    # shell load (EVT_WEBVIEW_LOADED never fires, JS never
                    # executes).  Allow all `data:` URLs so SetPage works,
                    # while still blocking external navigation.
                    def _on_navigating(event):
                        url = event.GetURL()
                        if url not in ("", "about:blank") and not url.startswith("data:"):
                            event.Veto()

                    self.Bind(
                        _wx_html2.EVT_WEBVIEW_NAVIGATING,
                        _on_navigating,
                        self._conv_view,
                    )
                    # Async replies for both find and render/probe dispatch.
                    # Needs AddScriptMessageHandler (wxWidgets 3.1.5+) and
                    # RunScriptAsync (3.1.6+); older webkit1 backends use the
                    # synchronous fallbacks.  Registration is retried once
                    # from EVT_WEBVIEW_LOADED: on GTK the handler needs the
                    # native view, which does not exist yet here.
                    self._script_channel_ok = self._setup_script_channel()
                    self._log_script_channel(retried=False)
                    # Load the static shell (CSS + JS + empty containers).
                    # After this, all UI updates go through _dispatch_render.
                    self._load_shell("startup")
                except Exception as e:
                    log.warning("WebView init failed, falling back to HtmlWindow: %s", e)
                    self._use_webview = False

            if not self._use_webview:
                self._conv_view = wx.html.HtmlWindow(
                    panel,
                    style=wx.BORDER_SUNKEN,
                )
                self._conv_view.SetBackgroundColour(self._BG_CONV)
                self._conv_view.SetPage(f'<html><body bgcolor="{self._BG_CONV_HEX}"></body></html>')

            self._conv_view.SetMinSize((-1, 120))
            vbox.Add(self._conv_view, 1, wx.ALL | wx.EXPAND, 4)

            # ---- Search bar (hidden by default, shown via Ctrl+F or Tools→Find) ----
            search_hbox = wx.BoxSizer(wx.HORIZONTAL)
            self._search_ctrl = wx.SearchCtrl(panel, style=wx.TE_PROCESS_ENTER)
            self._search_ctrl.Show(False)
            self._search_ctrl.SetDescriptiveText("Find in conversation\u2026")
            search_hbox.Add(self._search_ctrl, 1, wx.RIGHT, 4)
            self._search_prev_btn = wx.BitmapButton(
                panel, bitmap=wx.ArtProvider.GetBitmap(wx.ART_GO_UP, wx.ART_BUTTON, (20, 20))
            )
            self._search_prev_btn.Show(False)
            self._search_prev_btn.SetToolTip("Previous match (Shift+Enter)")
            search_hbox.Add(self._search_prev_btn, 0, wx.RIGHT, 2)
            self._search_next_btn = wx.BitmapButton(
                panel, bitmap=wx.ArtProvider.GetBitmap(wx.ART_GO_DOWN, wx.ART_BUTTON, (20, 20))
            )
            self._search_next_btn.Show(False)
            self._search_next_btn.SetToolTip("Next match (Enter)")
            search_hbox.Add(self._search_next_btn, 0, wx.RIGHT, 4)
            self._search_count_label = wx.StaticText(panel, label="0/0")
            self._search_count_label.Show(False)
            search_hbox.Add(self._search_count_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
            self._search_close_btn = wx.BitmapButton(
                panel, bitmap=wx.ArtProvider.GetBitmap(wx.ART_CLOSE, wx.ART_BUTTON, (20, 20))
            )
            self._search_close_btn.Show(False)
            self._search_close_btn.SetToolTip("Close search (Escape)")
            search_hbox.Add(self._search_close_btn, 0)
            vbox.Add(search_hbox, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 4)

            # ---- Attachments bar (image thumbnails; empty when none attached) ----
            self._attachments_hbox = wx.BoxSizer(wx.HORIZONTAL)
            self._attachments_sizer_item = vbox.Add(
                self._attachments_hbox, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 4
            )
            self._attachments_sizer_item.Show(False)  # hidden until images attached

            # ---- Prompt-field drag grip ----
            # Thin full-width bar; dragging vertically resizes the input below.
            grip_h = panel.FromDIP(6)
            self._prompt_grip = wx.Panel(panel, size=(-1, grip_h), style=wx.BORDER_NONE)
            self._prompt_grip.SetBackgroundColour(self._BG_GRIP)
            self._prompt_grip.SetCursor(wx.Cursor(wx.CURSOR_SIZENS))
            self._prompt_grip.SetToolTip("Drag to resize the prompt field (double-click to reset)")
            vbox.Add(self._prompt_grip, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 4)
            self._prompt_drag_start_y: int | None = None
            self._prompt_drag_start_height = 0
            self._prompt_drag_max_height = 0

            # ---- Input row ----
            #  [📎] [____ Ask the AI assistant… ____] [↑ ↓]
            #  Attach  Text input (expands)      [➤/⬛  ●]
            hbox = wx.BoxSizer(wx.HORIZONTAL)

            # Attach button — single entry point for images & PDFs.
            self._attach_btn = wx.BitmapButton(
                panel,
                bitmap=self._make_attach_bitmap(bg=panel.GetBackgroundColour()),
                style=wx.BU_EXACTFIT | wx.BORDER_NONE,
            )
            self._attach_btn.SetToolTip("Attach image or PDF…")
            hbox.Add(self._attach_btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

            # Plain native TextCtrl — GTK themes paint the background (light)
            # and SetBackgroundColour would be ignored, so leave it untouched.
            self._input = wx.TextCtrl(
                panel, style=wx.TE_PROCESS_ENTER | wx.TE_MULTILINE | wx.BORDER_SIMPLE
            )
            self._input.SetHint("Ask the AI assistant…")
            # Original min size, restored by double-clicking the grip.
            self._prompt_default_min_size = self._input.GetMinSize()
            hbox.Add(self._input, 1, wx.EXPAND)

            # Right-hand column: jump-up, [send ●], jump-down.
            side_vbox = wx.BoxSizer(wx.VERTICAL)

            # Jump-to-start: 36×18 so the column stays 76 px tall.
            # Centred over the send+status row below.
            icon_bg = panel.GetBackgroundColour()
            self._jump_top_btn = wx.BitmapButton(
                panel,
                bitmap=self._make_jump_bitmap("up", bg=icon_bg),
                style=wx.BU_EXACTFIT | wx.BORDER_NONE,
            )
            self._jump_top_btn.SetToolTip("Jump to start")
            self._jump_top_btn.SetName("Jump to start")
            side_vbox.Add(self._jump_top_btn, 0, wx.ALIGN_CENTER_HORIZONTAL | wx.BOTTOM, 2)

            # Send/Stop with the backend status dot 12 px to its right.
            send_row = wx.BoxSizer(wx.HORIZONTAL)
            # Send / Stop toggle button — doubles as Stop during generation.
            self._send_btn = wx.BitmapButton(
                panel,
                bitmap=self._make_send_bitmap(bg=panel.GetBackgroundColour()),
                style=wx.BU_EXACTFIT | wx.BORDER_NONE,
            )
            self._send_btn.SetToolTip("Send message (Enter)")
            # Backend not ready until _on_server_started(True); the button is
            # enabled there, not clickable while the backend is down.
            self._send_btn.Disable()
            send_row.Add(self._send_btn, 0, wx.ALIGN_CENTER_VERTICAL)

            # Status dot — 18 px bitmap: 16 px green ball inside the light ring.
            self._status_dot = wx.StaticBitmap(
                panel,
                bitmap=self._make_status_dot_bitmap(self._C_GREY, bg=panel.GetBackgroundColour()),
            )
            self._status_dot.SetToolTip("Starting backend…")
            # 16 px left, 18 px dot, 12 px right + the 4 px hbox border:
            # the dot is centred between the chip and the panel edge.
            send_row.Add(self._status_dot, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 16)
            send_row.AddSpacer(12)

            side_vbox.Add(send_row, 0, wx.ALIGN_LEFT | wx.BOTTOM, 2)

            # Jump-to-latest: 36×18, centred over the send+status row.
            self._jump_latest_btn = wx.BitmapButton(
                panel,
                bitmap=self._make_jump_bitmap("down", bg=icon_bg),
                style=wx.BU_EXACTFIT | wx.BORDER_NONE,
            )
            self._jump_latest_btn.SetToolTip("Jump to latest")
            self._jump_latest_btn.SetName("Jump to latest")
            side_vbox.Add(self._jump_latest_btn, 0, wx.ALIGN_CENTER_HORIZONTAL)

            hbox.Add(side_vbox, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 4)

            vbox.Add(hbox, 0, wx.ALL | wx.EXPAND, 4)

            panel.SetSizer(vbox)

            # ---- Menu bar ----
            menu_bar = wx.MenuBar()

            # Session menu
            self._menu_new_session_id = wx.NewIdRef()
            self._menu_load_session_id = wx.NewIdRef()
            session_menu = wx.Menu()
            session_menu.Append(self._menu_new_session_id, "New Session")
            session_menu.Append(self._menu_load_session_id, "Load Session\u2026")
            menu_bar.Append(session_menu, "&Session")

            # Tools menu
            self._menu_autoroute_id = wx.NewIdRef()
            self._menu_find_id = wx.NewIdRef()
            tools_menu = wx.Menu()
            tools_menu.Append(self._menu_autoroute_id, "Auto Route\u2026")
            tools_menu.Enable(self._menu_autoroute_id, False)
            tools_menu.AppendSeparator()
            tools_menu.Append(self._menu_find_id, "Find in Conversation\tCtrl+F")
            menu_bar.Append(tools_menu, "&Tools")

            # Server menu (merged from Options + Backend)
            self._menu_settings_id = wx.NewIdRef()
            self._menu_restart_id = wx.NewIdRef()
            server_menu = wx.Menu()
            # wxWidgets on macOS hides menu items using the stock preferences
            # id and merges them into the application menu, which belongs to
            # the KiCad host process — the plugin must use its own id to keep
            # the item visible.
            server_menu.Append(self._menu_settings_id, "&Settings\tCtrl+,")
            server_menu.AppendSeparator()
            server_menu.Append(self._menu_restart_id, "Restart Backend")
            menu_bar.Append(server_menu, "&Server")

            # Help menu
            self._menu_about_id = wx.NewIdRef()
            self._menu_check_updates_id = wx.NewIdRef()
            help_menu = wx.Menu()
            self._check_updates_item = help_menu.Append(
                self._menu_check_updates_id, "Check for Updates\u2026"
            )
            help_menu.AppendSeparator()
            help_menu.Append(self._menu_about_id, "About\u2026")
            menu_bar.Append(help_menu, "&Help")

            self.SetMenuBar(menu_bar)

            # ---- Events ----
            self._send_btn.Bind(wx.EVT_BUTTON, self._on_send_btn)
            self._jump_top_btn.Bind(wx.EVT_BUTTON, self._on_jump_start)
            self._jump_latest_btn.Bind(wx.EVT_BUTTON, self._on_jump_latest)
            self._attach_btn.Bind(wx.EVT_BUTTON, self._on_attach)
            self._input.Bind(wx.EVT_TEXT_ENTER, self._on_send)
            self._input.Bind(wx.EVT_CHAR_HOOK, self._on_input_key)
            # Enable drag-and-drop of images and PDFs onto the input box.
            self._input.SetDropTarget(_FileDropTarget(self))
            # Prompt-field height drag.
            self._prompt_grip.Bind(wx.EVT_LEFT_DOWN, self._on_prompt_grip_down)
            self._prompt_grip.Bind(wx.EVT_MOTION, self._on_prompt_grip_motion)
            self._prompt_grip.Bind(wx.EVT_LEFT_UP, self._on_prompt_grip_up)
            self._prompt_grip.Bind(wx.EVT_LEFT_DCLICK, self._on_prompt_grip_dclick)
            self._prompt_grip.Bind(wx.EVT_MOUSE_CAPTURE_LOST, self._on_prompt_grip_capture_lost)
            self.Bind(wx.EVT_MENU, self._on_settings, id=self._menu_settings_id)
            self.Bind(wx.EVT_MENU, self._on_new_session, id=self._menu_new_session_id)
            self.Bind(wx.EVT_MENU, self._on_load_session, id=self._menu_load_session_id)
            self.Bind(wx.EVT_MENU, self._on_restart, id=self._menu_restart_id)
            self.Bind(wx.EVT_MENU, self._on_autoroute, id=self._menu_autoroute_id)
            self.Bind(wx.EVT_MENU, self._on_find, id=self._menu_find_id)
            self.Bind(wx.EVT_MENU, self._on_check_for_updates, id=self._menu_check_updates_id)
            self.Bind(wx.EVT_MENU, self._on_about, id=self._menu_about_id)
            self._search_ctrl.Bind(wx.EVT_SEARCHCTRL_SEARCH_BTN, self._on_search)
            self._search_ctrl.Bind(wx.EVT_TEXT, self._on_search_text)
            self._search_ctrl.Bind(wx.EVT_TEXT_ENTER, self._on_search_next)
            self._search_ctrl.Bind(wx.EVT_CHAR_HOOK, self._on_search_key)
            self._search_next_btn.Bind(wx.EVT_BUTTON, self._on_search_next)
            self._search_prev_btn.Bind(wx.EVT_BUTTON, self._on_search_prev)
            self._search_close_btn.Bind(wx.EVT_BUTTON, self._on_search_close)
            self.Bind(wx.EVT_CLOSE, self._on_close)
            self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)

            # Timer that drains the streaming text buffer at ~20 fps
            self._stream_timer = wx.Timer(self)
            self.Bind(wx.EVT_TIMER, self._on_stream_flush, self._stream_timer)

            # Suicide watchdog: when KiCad is closed, our top-level wx.Frame
            # would otherwise keep the wx event loop alive. KiCad's shutdown
            # does not reliably propagate EVT_CLOSE / EVT_WINDOW_DESTROY to
            # plugin frames, so we instead poll wx.GetTopLevelWindows(): once
            # we are the only visible top-level window left, KiCad's main
            # window is gone and we close ourselves.
            self._suicide_timer = wx.Timer(self)
            self.Bind(wx.EVT_TIMER, self._on_suicide_check, self._suicide_timer)
            self._suicide_timer.Start(500)  # 500 ms poll

            # Page-load watchdog: if _on_webview_loaded never fires (WebView2
            # glitch on Windows), reset _page_loading so renders are not
            # permanently blocked.
            self.Bind(wx.EVT_TIMER, self._on_page_watchdog, self._page_watchdog)
            self.Bind(wx.EVT_TIMER, self._on_modal_render_tick, self._modal_render_timer)
            self.Bind(wx.EVT_TIMER, self._on_script_sweep, self._script_timeout_timer)
            self.Bind(wx.EVT_TIMER, self._on_shell_probe_tick, self._shell_probe_timer)
            self.Bind(wx.EVT_TIMER, self._on_search_tick, self._search_timer)
            self.Bind(wx.EVT_TIMER, self._on_project_watch_tick, self._project_watch_timer)
            self.Bind(wx.EVT_SHOW, self._on_panel_show)

        # ------------------------------------------------------------------ #
        # Server lifecycle
        # ------------------------------------------------------------------ #

        def _start_server(self) -> None:
            def _do_start():
                ok = self._server_mgr.start()
                wx.CallAfter(self._on_server_started, ok)

            t = threading.Thread(target=_do_start, daemon=True)
            t.start()

        def _on_server_started(self, ok: bool) -> None:
            try:
                if ok:
                    self._set_status("✅ Backend ready", self._C_OK)
                    self.GetMenuBar().Enable(self._menu_autoroute_id, True)
                    self._check_kicad_ipc_environment()
                    self._auto_save_pcb_on_open()
                    self._server_ready = True
                    # The client captures the backend base URL at
                    # construction; if it was created before the backend was
                    # up (panel shown early), inject the URL now.
                    if self._llm_client is not None:
                        self._llm_client.set_base_url(self._server_mgr.base_url)
                    # Flush any footprint sync parked before the backend was up.
                    if self._fp_sync_pending:
                        project = self._fp_sync_pending
                        self._fp_sync_pending = None
                        self._start_footprint_sync(project)
                else:
                    self._server_ready = False
                    self._set_status(
                        "❌ Backend failed to start — use Server → Restart Backend to retry",
                        self._C_ERR,
                    )
                self._sync_send_button_state()
                self.Layout()
            except Exception as e:
                import traceback

                log.error("_on_server_started failed: %s\n%s", e, traceback.format_exc())

        def _init_llm_client(self) -> None:
            try:
                from ..llm_client import LLMClient

                self._llm_client = LLMClient(self._settings, self._server_mgr.base_url)
                # Publish this run's project record first so auto-restore
                # judges the session against the project that is open now.
                # A failed probe must not restore a stale session: only a
                # record written this run permits auto-restore.
                record = self._write_project_state()
                if record is not None:
                    self._autoload_session()
                self._start_project_watch()
                # Auto-sync the footprint index for this run's project.  Use
                # the record written above, not a fresh disk read: a failed
                # probe must not sync a stale project.
                project_file = _pstate.project_file_path(record)
                if project_file:
                    self._request_footprint_sync(project_file)
            except Exception as e:
                import traceback

                log.error("_init_llm_client failed: %s\n%s", e, traceback.format_exc())

        def _on_panel_show(self, event) -> None:
            """Initialise on first display; re-sync the session after hides.

            Deferred from plugin registration so restore/prompt only happens
            while the user looks at the panel.  The backend base URL is
            injected later by _on_server_started once the backend is up, so
            an early panel display is safe.  An already-initialised client
            (e.g. after a backend Restart) is left untouched.  On a re-show
            the project may have changed while the panel was hidden (the
            project watch stays silent then), so the session is re-synced
            with the current project — applied exactly once, on display.
            """
            if event.IsShown() and self._llm_client is None:
                self._init_llm_client()
            elif event.IsShown():
                try:
                    # Probe and publish this display's record first.  Only a
                    # record written in this run may drive auto-restore; a
                    # stale on-disk record (or no board) never restores a
                    # session from another project.
                    project = self._probe_project()
                    published_project = _pstate.project_file_path(self._published)
                    record = self._write_project_state(project) if project is not None else None
                    current_project = _pstate.project_file_path(record)
                    log.debug(
                        "panel show: current=%r published=%r busy=%r",
                        current_project,
                        published_project,
                        self._busy,
                    )
                    if (
                        current_project is not None
                        and current_project != published_project
                        and not self._busy
                    ):
                        log.info(
                            "panel show: project re-sync %r -> %r; re-running restore flow",
                            published_project,
                            current_project,
                        )
                        self._autoload_session(prompt_if_missing=True)
                        self._request_footprint_sync(current_project)
                except Exception:
                    log.debug("project re-sync on panel show failed", exc_info=True)
            if event.IsShown() and not self._recovery_checked:
                # Restore an interrupted install before any update check.
                self._recovery_checked = True
                self._maybe_recover_interrupted_update()
            if event.IsShown() and not self._update_check_started:
                # Silent, once-per-panel-lifetime release check.  Failures
                # stay in the log; a found update prompts the user.  Dev
                # checkouts skip it (self-update refuses .git); the manual
                # menu item still runs and surfaces that guard.
                self._update_check_started = True
                if not os.path.exists(os.path.join(self._plugin_dir(), ".git")):
                    self._start_update_check(manual=False)
            event.Skip()

        # ------------------------------------------------------------------ #
        # KiCad IPC API status check
        # ------------------------------------------------------------------ #

        def _check_kicad_ipc_environment(self) -> None:
            """Check that kipy is in the MCP venv and the KiCad IPC socket exists.

            The "Reload PCB" feature depends on the kicad-python (kipy)
            module (installed in
            the plugin's .venv, *not* in KiCad's Python) and a live KiCad IPC
            socket (default ``/tmp/kicad/api.sock`` on Linux/macOS).
            If either is missing, surface a friendly warning in the
            conversation panel so the user knows what to enable.
            """
            import glob
            import os

            # 1) kipy presence check in the plugin's .venv -----------------
            # kipy runs inside the MCP server venv, not KiCad's Python, so
            # we must NOT do `import kipy` here.  Instead probe the venv's
            # site-packages on disk.
            plugin_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            venv_site = os.path.join(plugin_dir, ".venv", "lib")
            # On Windows the venv layout is .venv/Lib/site-packages/ (capital
            # Lib, no python* subdirectory).  Check both layouts.
            kipy_found = bool(
                glob.glob(os.path.join(venv_site, "python*", "site-packages", "kipy"))
            )
            if not kipy_found:
                win_site = os.path.join(plugin_dir, ".venv", "Lib", "site-packages", "kipy")
                kipy_found = os.path.isdir(win_site)
            kipy_ok = kipy_found
            if not kipy_ok:
                self._append_entry(
                    {
                        "type": "status",
                        "text": (
                            "⚠ kicad-python (kipy) is not installed in the MCP "
                            "server's virtual environment. The 'Reload PCB' "
                            "feature will be disabled. Run: "
                            f".venv/bin/pip install kicad-python  "
                            f"(looked in {venv_site})"
                        ),
                        "color_hex": self._C_WARN_HEX,
                    }
                )
                self._render_conversation()

            # 2) IPC socket check ------------------------------------------
            # This MUST run on a background thread: it connects to the KiCad
            # IPC socket and sends a ping with a 10-second timeout.  Doing
            # this on the KiCad main (UI) thread would block KiCad, which in
            # turn prevents KiCad from accepting the IPC connection — a
            # deadlock that freezes the entire application on startup.
            t = threading.Thread(target=self._check_ipc_socket, daemon=True)
            t.start()

        def _check_ipc_socket(self) -> None:
            """Probe KiCad's IPC API through the MCP server (background thread).

            ``check_kicad_ipc_connection`` is the only source of truth for
            IPC availability: its result always carries ``connected``.  A
            result without that key means the MCP request never reached the
            tool (transport failure, port race, server still starting), which
            says nothing about the KiCad preference — so log the transport
            error instead of telling the user to enable an API that may
            already be enabled (issue #230).
            """
            base_url = self._server_mgr.base_url
            if not base_url:
                log.warning("IPC check skipped: MCP server URL is not available")
                return
            try:
                from ..llm_client import call_mcp_tool

                result = call_mcp_tool(base_url, "check_kicad_ipc_connection", {})
            except Exception as exc:
                log.warning("Failed to check IPC socket via MCP tool: %s", exc)
                return
            if "connected" not in result:
                log.warning(
                    "IPC check could not reach the MCP server: %s",
                    result.get("error", "unknown"),
                )
                return
            wx.CallAfter(
                self._on_ipc_socket_checked,
                bool(result.get("connected")),
                result.get("socket_path", "unknown"),
            )

        def _on_ipc_socket_checked(self, socket_exists: bool, checked_path: str) -> None:
            """Callback invoked on the UI thread after the async IPC socket check."""
            if not socket_exists:
                self._append_entry(
                    {
                        "type": "status",
                        "text": (
                            f"⚠ KiCad IPC API socket not available at {checked_path}. "
                            "The 'Reload PCB' feature requires it. Enable it in KiCad: "
                            "Preferences → Preferences → Plugins → "
                            "'Enable KiCad API' (KiCad 10+)."
                        ),
                        "color_hex": self._C_WARN_HEX,
                    }
                )
                self._render_conversation()

        def _auto_save_pcb_on_open(self) -> None:
            """Auto-save the PCB when the plugin opens.

            KiCad marks the PCB editor as dirty when the plugin is opened,
            so we save it immediately to clear the dirty state.
            Uses the save_document MCP tool via IPC for proper state management.

            This MUST run on a background thread to avoid blocking the KiCad
            main thread, which would prevent KiCad from responding to IPC
            connections and cause a deadlock.
            """

            def _do_auto_save():
                try:
                    import pcbnew as _pcbnew

                    board = _pcbnew.GetBoard()
                    if not board:
                        log.debug("Auto-save: no board open")
                        return

                    file_path = board.GetFileName()
                    if not file_path:
                        log.debug("Auto-save: board has no file path")
                        return

                    from ..llm_client import call_mcp_tool

                    result = call_mcp_tool(
                        self._server_mgr.base_url,
                        "save_document",
                        {"file_path": file_path},
                    )
                    if result.get("success"):
                        log.info("Auto-saved document on plugin open via save_document tool")
                    else:
                        log.debug("Auto-save document failed: %s", result.get("error", "unknown"))
                except Exception as exc:
                    log.debug("Auto-save document skipped or failed: %s", exc)

            t = threading.Thread(target=_do_auto_save, daemon=True)
            t.start()

        # ------------------------------------------------------------------ #
        # Event handlers
        # ------------------------------------------------------------------ #

        def _on_send(self, event) -> None:
            """Chat send button / Enter: route a user message (chat kind)."""
            self._send_request("chat", {})

        def _send_request(self, kind: str, payload: dict) -> None:
            """Route a request through the shared turn pipeline.

            kind == "chat": user chat message → LLM loop (original _on_send
            flow: input clear, user entry, context collection, PDF
            extraction).
            kind == "tool_direct": framework tool call (e.g. the auto
            footprint sync) — executed directly via LLMClient.run's
            tool_direct branch, never sent to the LLM; only the tool call
            pair lands in history so the next request sees it and
            llm_history persists it.  The request itself is not stored.

            Shared skeleton: busy guard, generation-scoped event queue,
            background thread, turn_end → _finish_turn (session save, busy
            reset).
            """
            if self._busy or not self._llm_client:
                log.debug(
                    "_send_request(%s): skipped (busy=%s, client=%s)",
                    kind,
                    self._busy,
                    self._llm_client is not None,
                )
                return

            ctx: dict = {}
            context_block = ""
            text = ""
            images = []
            pdfs = []
            _user_entry: dict | None = None
            if kind == "chat":
                if not self._server_ready:
                    log.debug("_on_send: skipped (backend not ready)")
                    return
                text = self._input.GetValue().strip()
                images = self._encode_attached_images()
                pdfs = [p for p, t in self._attached_files if t == "pdf"]
                if not text and not images and not pdfs:
                    return
                if images and not self._settings.llm_supports_vision:
                    log.info(
                        "_on_send: blocked — %d image(s) but vision disabled in settings",
                        len(images),
                    )
                    wx.MessageBox(
                        "The current model is configured as not supporting vision. "
                        'Enable "Model supports vision" in Settings or remove the attached '
                        "image(s) before sending.",
                        "Vision not enabled",
                        wx.OK | wx.ICON_WARNING,
                        self,
                    )
                    return
                log.info(
                    "_on_send: user message (%d chars, %d image(s), %d PDF(s), vision=%s)",
                    len(text),
                    len(images),
                    len(pdfs),
                    self._settings.llm_supports_vision,
                )
                self._input.Clear()
                display_text = text or "(attachment)"
                if images:
                    display_text += f"\n\n[📎 {len(images)} image(s) attached]"
                if pdfs:
                    display_text += f"\n\n[📄 {len(pdfs)} PDF(s) attached]"
                # Placeholder — pdf_texts filled in after background extraction
                self._conv_entries.append(
                    {
                        "type": "user",
                        "text": display_text,
                        "timestamp": datetime.datetime.now().strftime("%H:%M:%S"),
                        "pdf_texts": [],
                    }
                )
                _user_entry = self._conv_entries[-1]
                self._conv_version += 1
                self._attached_files.clear()
                self._refresh_attachments_bar()
                self._follow_output_to_bottom = True
                # Follow, not force: sending must not yank a reader who has
                # scrolled up back to the bottom.  If they are at the bottom
                # they stay there for the whole turn; if they are not, the
                # new user entry lands below the viewport and the turn's
                # streamed reply leaves their position alone.
                self._render_conversation(follow=True)

            # Busy from here on: the turn owns the UI until turn_end.
            self._busy = True
            self._cancel_event = threading.Event()
            self._toggle_send_stop(busy=True)

            from ..context_bridge import context_to_system_prompt_block

            if kind == "chat":
                state = _pstate.read_state(self._state_path())
                context_block = context_to_system_prompt_block(state)
            else:
                log.info("_send_request(tool_direct): %s", payload.get("name"))

            # Reset streaming state and start the flush timer.  A new turn
            # bumps the generation: events still in flight from a cancelled
            # previous turn are then ignored by the consumer (see
            # _on_stream_flush), while their tool cards still land.
            self._stream_events.clear()
            self._pending_ai_text = ""
            self._stream_delta_chars = 0
            self._tool_calls_made = False
            self._schematic_edited = False
            self._pcb_edited = False
            self._turn_had_text = False
            self._event_gen += 1
            self._stream_timer.Start(50)  # flush every 50 ms → ~20 fps

            gen = self._event_gen

            def _emit(evt: dict) -> None:
                # Sole producer (background thread): every lifecycle event
                # carries this turn's generation; FIFO order == occurrence
                # order by construction.  Drop events if the panel has moved
                # on (New Session / Clear bumped _event_gen) so a cancelled
                # turn whose thread keeps streaming cannot grow the deque
                # unbounded.
                if gen != self._event_gen:
                    return
                evt = dict(evt)
                evt["_gen"] = gen
                self._stream_events.append(evt)

            def _on_tool(name, args, result) -> None:
                """UI callback for every tool execution in this turn."""
                _img = result.get("_image") if isinstance(result, dict) else None
                if isinstance(_img, dict):
                    _img_desc = f"dict(data_len={len(_img.get('data', ''))})"
                else:
                    _img_desc = repr(_img)
                log.info(
                    "tool_call_flow panel_on_tool: name=%s result_keys=%s _image=%s",
                    name,
                    sorted(result.keys()) if isinstance(result, dict) else type(result).__name__,
                    _img_desc,
                )
                _emit(
                    {
                        "type": "tool_call",
                        "name": name,
                        "args": args,
                        "result": _elide_tool_result_image(result),
                    }
                )
                if isinstance(result, dict) and (
                    result.get("interrupted") or result.get("timed_out")
                ):
                    # Issue #176: a tool call that timed out or was interrupted
                    # by Stop must surface an explicit error in the chat even
                    # when the turn already streamed partial text (the
                    # turn_end reply is dropped in that case).
                    _emit(
                        {
                            "type": "status",
                            "text": result.get("error") or f"tool call {name} did not complete",
                            "color_hex": self._C_ERR_HEX,
                        }
                    )
                if kind == "tool_direct" and name == "sync_footprint_index":
                    # Mirror the old auto-sync status notices: started /
                    # failed surface as status entries, already_running is
                    # silent (the tool card alone tells the story).
                    status = (result or {}).get("status") if isinstance(result, dict) else None
                    if status == "already_running":
                        log.debug("footprint sync: already running — skipping")
                    elif isinstance(result, dict) and (
                        result.get("success") is False or result.get("error")
                    ):
                        _emit(
                            {
                                "type": "status",
                                "text": "⚠ Footprint index sync failed: %s"
                                % (result.get("error") or result),
                                "color_hex": self._C_ERR_HEX,
                            }
                        )
                    else:
                        _emit(
                            {
                                "type": "status",
                                "text": (
                                    "⟳ Footprint index sync started in the background "
                                    "for this project."
                                ),
                                "color_hex": self._C_WARN_HEX,
                            }
                        )

            def _run():
                log.info("Background _run (%s): started", kind)
                # Imported here (not module level) to keep llm_client lazily
                # loaded until a turn actually runs.
                from ..llm_client import LLMTurnFailure

                # Structured turn-failure signal (issue #191, Plan A): set by
                # run()'s on_turn_failure callback on a fatal exit, None for a
                # normal turn, so the UI never colors replies by text prefix.
                failure: LLMTurnFailure | None = None

                def _on_turn_failure(category: LLMTurnFailure) -> None:
                    nonlocal failure
                    failure = category

                try:
                    if kind == "chat":
                        # Extract PDF text before sending to LLM
                        text_with_pdf = text
                        if pdfs:
                            self._set_status("⏳ Extracting PDF text…", self._C_WARN)
                            pdf_texts: list[dict] = []
                            pdf_blocks: list[str] = []
                            for pdf_path in pdfs:
                                extracted = self._extract_pdf_text(pdf_path)
                                basename = os.path.basename(pdf_path)
                                if extracted.startswith("[Error]"):
                                    log.error("PDF extraction failed: %s — %s", pdf_path, extracted)
                                    pdf_texts.append(
                                        {"name": basename, "text": extracted, "error": True}
                                    )
                                    pdf_blocks.append(f"--- PDF: {basename} ---\n{extracted}")
                                else:
                                    log.info(
                                        "PDF extracted: %s → %d chars", basename, len(extracted)
                                    )
                                    pdf_texts.append({"name": basename, "text": extracted})
                                    pdf_blocks.append(
                                        f"--- PDF: {basename} "
                                        f"(text extracted with page numbers) ---\n\n{extracted}"
                                    )
                            self._set_status("Ready", self._C_OK)
                            # Store extracted texts for UI display
                            if _user_entry is not None:
                                _user_entry["pdf_texts"] = pdf_texts
                            if pdf_blocks:
                                pdf_block = "\n\n".join(pdf_blocks)
                                text_with_pdf = text + ("\n\n" if text else "") + pdf_block
                            # Re-render so the collapsible PDF text appears
                            wx.CallAfter(self._render_conversation, follow=True)
                        reply = self._llm_client.run(
                            text_with_pdf,
                            context_block,
                            on_tool_call=_on_tool,
                            on_stream_event=_emit,
                            on_compacted=lambda notice: _emit(
                                {"type": "status", "text": notice, "color_hex": self._C_WARN_HEX}
                            ),
                            on_warning=lambda notice: _emit(
                                {"type": "status", "text": notice, "color_hex": self._C_WARN_HEX}
                            ),
                            images=images,
                            cancel_event=self._cancel_event,
                            on_turn_failure=_on_turn_failure,
                        )
                    else:  # tool_direct
                        self._llm_client.run(
                            {
                                "kind": "tool_direct",
                                "name": payload.get("name") or "",
                                "arguments": payload.get("arguments") or {},
                            },
                            context_block,
                            on_tool_call=_on_tool,
                        )
                        # tool_direct produces no assistant text: keep the
                        # turn_end reply empty so no AI entry is rendered.
                        reply = ""
                except Exception as e:
                    log.exception("LLM request failed")
                    reply = f"[Error] {e}"
                    failure = LLMTurnFailure.UNKNOWN_FAILURE
                log.info("Background _run (%s): finished (reply_len=%d)", kind, len(reply))
                # turn_end is the queue's final event: emitted after the
                # reload_kicad / tool callbacks, so the consumer orders it
                # strictly after the last text of the turn.
                _emit(
                    {
                        "type": "turn_end",
                        "reply": reply,
                        "failure": None if failure is None else failure.value,
                        "ctx": ctx,
                    }
                )

            threading.Thread(target=_run, daemon=True).start()

        def _on_input_key(self, event) -> None:
            """Handle keyboard shortcuts in the multi-line input.

            - Shift+Enter:  insert a newline.
            - Enter alone:  let EVT_TEXT_ENTER fire (→ _on_send).
            """
            key_code = event.GetKeyCode()
            if key_code == wx.WXK_RETURN and event.ShiftDown():
                self._input.WriteText("\n")
                return  # consume the event — don't fire EVT_TEXT_ENTER
            if key_code == ord("V") and event.ControlDown():
                # If the clipboard holds a bitmap, attach it as an image instead
                # of pasting text; otherwise fall through to normal paste.
                if self._clipboard_has_bitmap():
                    self._on_paste_from_clipboard()
                    return
            event.Skip()

        # ------------------------------------------------------------------ #
        # Prompt-field height drag
        # ------------------------------------------------------------------ #

        def _on_prompt_grip_down(self, event) -> None:
            """Start a prompt-field resize drag.

            Screen coordinates are stored so the grab point does not jump when
            the pointer leaves the grip.  The cap is measured here: the
            conversation view is proportion=1, so any height above its 120 px
            floor can be handed to the prompt field — this accounts for the
            attachments strip and search bar whenever they are visible.
            """
            if not self._prompt_grip.HasCapture():
                self._prompt_grip.CaptureMouse()
            self._prompt_drag_start_y = wx.GetMousePosition().y
            self._prompt_drag_start_height = self._input.GetSize().height
            self._prompt_drag_max_height = self._prompt_drag_start_height + max(
                0, self._conv_view.GetSize().height - 120
            )
            event.Skip()

        def _on_prompt_grip_motion(self, event) -> None:
            """Resize the prompt field while the grip drag is active."""
            if self._prompt_drag_start_y is None:
                return
            if not event.LeftIsDown():
                # EVT_LEFT_UP was missed (e.g. capture was lost): hovering the
                # grip must not keep resizing.
                self._prompt_drag_start_y = None
                return
            new_h = _prompt_height_for_drag(
                self._prompt_drag_start_height,
                self._prompt_drag_start_y - wx.GetMousePosition().y,
                self._prompt_drag_max_height,
                self._ui_panel.FromDIP(_PROMPT_MIN_HEIGHT),
            )
            self._input.SetMinSize((-1, new_h))
            self._ui_panel.Layout()

        def _on_prompt_grip_up(self, event) -> None:
            """Finish a prompt-field resize drag."""
            if self._prompt_grip.HasCapture():
                self._prompt_grip.ReleaseMouse()
            self._prompt_drag_start_y = None
            event.Skip()

        def _on_prompt_grip_capture_lost(self, event) -> None:
            """Stop tracking a drag when another widget steals the mouse."""
            self._prompt_drag_start_y = None
            event.Skip()

        def _on_prompt_grip_dclick(self, event) -> None:
            """Restore the prompt field's height captured at construction."""
            self._prompt_drag_start_y = None
            self._input.SetMinSize(self._prompt_default_min_size)
            self._ui_panel.Layout()
            event.Skip()

        # ------------------------------------------------------------------ #
        # Input-row helpers (bitmaps, status dot, send/stop toggle)
        # ------------------------------------------------------------------ #

        @staticmethod
        def _new_icon_bitmap(
            size: int, bg: wx.Colour | None = None, height: int | None = None
        ) -> tuple[wx.Bitmap, wx.MemoryDC]:
            """Create a canvas for a custom-drawn icon with the given background.

            ``height`` defaults to ``size`` for square icons; the jump icons
            pass 36×18 so the column stays short.

            wx.Bitmap(size, size) starts uninitialised (often black on GTK) and
            MemoryDC.Clear() does not reliably repaint it, so build the base
            from a wx.Image filled with the panel background colour instead.
            """
            if bg is None:
                # Explicit RGB: wx.WHITE is a null placeholder when KiCad's
                # embedded wxPython never created a wx.App (see issue #225).
                bg = wx.Colour(255, 255, 255)
            h = size if height is None else height
            data = bytes((bg.Red(), bg.Green(), bg.Blue())) * (size * h)
            img = wx.Image(size, h, data)
            bmp = wx.Bitmap(img)
            mdc = wx.MemoryDC()
            mdc.SelectObject(bmp)
            return bmp, mdc

        @staticmethod
        def _make_attach_bitmap(size: int = 28, bg: wx.Colour | None = None) -> wx.Bitmap:
            """Paperclip icon: 3 semicircles + 4 line segments.

            Layout (28×28 grid):
                8  12  14  16  20
             4      ╭───────╮          ← arc 2: inverted U (top)
             8      ●       ●          ← arc 2 endpoints (8,8)(16,8)
            12      │       │
            16      │       │
            20      ●─╮   ╭─●  ●───╯  ╰───●  ← arc 3 endpoints (12,20)(16,20)
            26      ╰───────────╯        ← arc 1: large U (bottom)
            """
            if bg is None:
                bg = wx.Colour(255, 255, 255)
            bmp, mdc = AssistantPanel._new_icon_bitmap(size, bg)
            pen = wx.Pen(wx.Colour(90, 90, 90), 2)
            mdc.SetPen(pen)
            # wxGCDCImpl::DoDrawEllipticArc() calls wxBrush::GetStyle(), which
            # asserts IsOk().  wx.TRANSPARENT_BRUSH is a null placeholder in
            # KiCad's embedded wxPython (no Python wx.App ran OnPreInit), and
            # wx.MemoryDC is GCDC-backed on wxGTK3, so using it aborts KiCad.
            # Filling with the icon's own background is visually identical.
            mdc.SetBrush(wx.Brush(bg))

            # Arc 1: Large bottom U (opening up)
            # Center (14,20), r=6, bbox (8,14,12,12)
            mdc.DrawEllipticArc(8, 14, 12, 12, 180, 360)

            # Arc 2: Inverted U (opening down)
            # Center (12,8), r=4, bbox (8,4,8,8)
            mdc.DrawEllipticArc(8, 4, 8, 8, 0, 180)

            # Arc 3: Small bottom U (opening up, smaller)
            # Center (14,20), r=2, bbox (12,18,4,4)
            mdc.DrawEllipticArc(12, 18, 4, 4, 180, 360)

            # 4 line segments connecting arc endpoints
            # Left outer:  arc1 left  (8,20) → arc2 left  (8,8)
            # Right outer: arc1 right (20,20) → arc2 right (16,8)
            # Left inner:  arc3 left  (12,20) → arc2 left  (8,8)
            # Right inner: arc3 right (16,20) → arc2 right (16,8)
            for x1, y1, x2, y2 in [
                (8, 20, 8, 8),
                (12, 20, 12, 8),
                (16, 20, 16, 8),
                (20, 20, 20, 8),
            ]:
                mdc.DrawLine(x1, y1, x2, y2)

            del mdc
            return bmp

        @staticmethod
        def _make_send_bitmap(size: int = 36, bg: wx.Colour | None = None) -> wx.Bitmap:
            """Blue rounded chip with a white paper-plane glyph."""
            bmp, mdc = AssistantPanel._new_icon_bitmap(size, bg)
            gc = wx.GraphicsContext.Create(mdc)
            chip = gc.CreatePath()
            chip.AddRoundedRectangle(0.5, 0.5, size - 1, size - 1, 8)
            gc.SetBrush(wx.Brush(wx.Colour(34, 85, 204)))  # #2255CC
            gc.SetPen(wx.Pen(wx.Colour(28, 76, 184), 1))  # #1C4CB8
            gc.DrawPath(chip)

            # White paper plane, 16 px across, centred.
            cx = size / 2
            cy = size / 2
            plane = gc.CreatePath()
            plane.MoveToPoint(cx - 8, cy - 6)
            plane.AddLineToPoint(cx + 8, cy)
            plane.AddLineToPoint(cx - 8, cy + 6)
            plane.AddLineToPoint(cx - 4, cy)
            plane.CloseSubpath()
            gc.SetBrush(wx.Brush(wx.Colour(255, 255, 255)))
            gc.SetPen(wx.Pen(wx.Colour(255, 255, 255), 1))
            gc.DrawPath(plane)
            del gc, mdc
            return bmp

        @staticmethod
        def _make_stop_bitmap(size: int = 36, bg: wx.Colour | None = None) -> wx.Bitmap:
            """Red rounded chip with a white stop square."""
            bmp, mdc = AssistantPanel._new_icon_bitmap(size, bg)
            gc = wx.GraphicsContext.Create(mdc)
            chip = gc.CreatePath()
            chip.AddRoundedRectangle(0.5, 0.5, size - 1, size - 1, 8)
            gc.SetBrush(wx.Brush(wx.Colour(220, 70, 70)))  # #DC4646
            gc.SetPen(wx.Pen(wx.Colour(185, 56, 56), 1))  # #B93838
            gc.DrawPath(chip)

            # White 12×12 stop square, centred.
            margin = (size - 12) / 2
            square = gc.CreatePath()
            square.AddRoundedRectangle(margin, margin, 12, 12, 2)
            gc.SetBrush(wx.Brush(wx.Colour(255, 255, 255)))
            gc.SetPen(wx.Pen(wx.Colour(255, 255, 255), 1))
            gc.DrawPath(square)
            del gc, mdc
            return bmp

        @staticmethod
        def _make_jump_bitmap(
            direction: str,
            width: int = 36,
            height: int = 18,
            bg: wx.Colour | None = None,
        ) -> wx.Bitmap:
            """Bold grey chevron for the conversation jump buttons."""
            bmp, mdc = AssistantPanel._new_icon_bitmap(width, bg, height)
            gc = wx.GraphicsContext.Create(mdc)
            colour = wx.Colour(91, 100, 112)  # #5B6470
            gc.SetPen(wx.Pen(colour, 3))
            tip, left_wing, right_wing = _jump_chevron_geometry(width, height, direction)
            path = gc.CreatePath()
            path.MoveToPoint(left_wing[0], left_wing[1])
            path.AddLineToPoint(tip[0], tip[1])
            path.AddLineToPoint(right_wing[0], right_wing[1])
            gc.StrokePath(path)
            del gc, mdc
            return bmp

        @staticmethod
        def _make_status_dot_bitmap(
            rgb: tuple, size: int = 18, bg: wx.Colour | None = None
        ) -> wx.Bitmap:
            """16 px status-coloured ball inside a 1 px light ring on an 18 px bitmap.

            The fill path is 15 px; its 1 px centred stroke extends 0.5 px on
            each side, rendering a 16 px ball. The ring path is 17 px, kept
            1 px outside the fill path so the ball never covers the ring,
            leaving 1 px visible. (Previously the bitmap was 16 px, the fill
            path 12 px and the ring 14 px.)
            """
            bmp, mdc = AssistantPanel._new_icon_bitmap(size, bg)
            gc = wx.GraphicsContext.Create(mdc)
            ring = wx.Colour(214, 218, 224)  # #D6DAE0
            gc.SetBrush(wx.Brush(ring))
            gc.SetPen(wx.Pen(ring, 1))
            gc.DrawEllipse(0.5, 0.5, size - 1, size - 1)
            fill = wx.Colour(*rgb)
            gc.SetBrush(wx.Brush(fill))
            gc.SetPen(wx.Pen(fill, 1))
            gc.DrawEllipse(1.5, 1.5, size - 3, size - 3)
            del gc, mdc
            return bmp

        def _set_status(self, text: str, colour: tuple | None = None) -> None:
            """Update the status dot colour + tooltip text."""
            self._status_dot.SetToolTip(text)
            if colour is not None:
                bg = self._ui_panel.GetBackgroundColour()
                self._status_dot.SetBitmap(self._make_status_dot_bitmap(colour, bg=bg))

        def _toggle_send_stop(self, busy: bool) -> None:
            """Switch the send button between Send and Stop modes."""
            bg = self._ui_panel.GetBackgroundColour()
            if busy:
                self._send_btn.SetBitmap(self._make_stop_bitmap(bg=bg))
                self._send_btn.SetToolTip("Stop generation (Escape)")
            else:
                self._send_btn.SetBitmap(self._make_send_bitmap(bg=bg))
                self._send_btn.SetToolTip("Send message (Enter)")

        def _sync_send_button_state(self) -> None:
            """Enable the send button unless the backend is not ready.

            A busy button is the Stop button and must stay clickable.
            """
            self._send_btn.Enable(self._server_ready or self._busy)

        def _on_send_btn(self, event) -> None:
            """Handle send/stop button click depending on current state."""
            if self._busy:
                self._on_stop(event)
            else:
                self._on_send(event)

        def _on_jump_start(self, event) -> None:
            """Scroll the conversation to its first entry."""
            try:
                if self._use_webview and self._shell_loaded:
                    self._dispatch_render("_jumpToStart()", label=_SCRIPT_LABEL_JUMP_START)
                elif not self._use_webview:
                    self._conv_view.Scroll(0, 0)
            except Exception as e:
                log.warning("_on_jump_start: %s", e)

        def _on_jump_latest(self, event) -> None:
            """Scroll the conversation to its newest entry."""
            try:
                if self._use_webview and self._shell_loaded:
                    self._dispatch_render("_jumpToLatest()", label=_SCRIPT_LABEL_JUMP_LATEST)
                elif not self._use_webview:
                    self._conv_view.Scroll(0, self._conv_view.GetScrollRange(wx.VERTICAL))
            except Exception as e:
                log.warning("_on_jump_latest: %s", e)

        def _on_attach(self, event) -> None:
            """Unified attach dialog: images or PDF in one file picker."""
            wildcard = (
                "Images (*.png;*.jpg;*.jpeg;*.bmp;*.webp;*.gif)"
                "|*.png;*.jpg;*.jpeg;*.bmp;*.webp;*.gif|"
                "PDF documents (*.pdf)|*.pdf|"
                "All files (*.*)|*.*"
            )
            dlg = wx.FileDialog(
                self,
                "Attach image or PDF…",
                wildcard=wildcard,
                style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST,
            )
            if dlg.ShowModal() == wx.ID_OK:
                paths = dlg.GetPaths()
                log.info("_on_attach: %d file(s) selected", len(paths))
                for path in paths:
                    ftype = "pdf" if path.lower().endswith(".pdf") else "image"
                    entry = (path, ftype)
                    if entry not in self._attached_files:
                        self._attached_files.append(entry)
                self._refresh_attachments_bar()
            dlg.Destroy()

        # ------------------------------------------------------------------ #
        # Image attachments
        # ------------------------------------------------------------------ #

        def _on_add_image(self, event) -> None:
            """Open a file dialog and attach the selected images."""
            wildcard = (
                "Images (*.png;*.jpg;*.jpeg;*.bmp;*.webp;*.gif)"
                "|*.png;*.jpg;*.jpeg;*.bmp;*.webp;*.gif|All files (*.*)|*.*"
            )
            dlg = wx.FileDialog(
                self,
                "Attach image(s)",
                wildcard=wildcard,
                style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST,
            )
            if dlg.ShowModal() == wx.ID_OK:
                for path in dlg.GetPaths():
                    entry = (path, "image")
                    if entry not in self._attached_files:
                        self._attached_files.append(entry)
                self._refresh_attachments_bar()
            dlg.Destroy()

        def _on_paste_from_clipboard(self, event=None) -> None:
            """Read a bitmap from the OS clipboard and attach it as an image."""
            if not wx.TheClipboard.Open():
                log.warning("_on_paste_from_clipboard: could not open clipboard")
                wx.MessageBox(
                    "Could not open the system clipboard.",
                    "Clipboard",
                    wx.OK | wx.ICON_INFORMATION,
                )
                return
            try:
                if wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_BITMAP)):
                    bdo = wx.BitmapDataObject()
                    if wx.TheClipboard.GetData(bdo):
                        bmp = bdo.GetBitmap()
                        if bmp.IsOk():
                            path = self._save_clipboard_bitmap(bmp)
                            if path:
                                entry = (path, "image")
                                if entry not in self._attached_files:
                                    self._attached_files.append(entry)
                                    self._refresh_attachments_bar()
                                log.info(
                                    "_on_paste_from_clipboard: pasted image %dx%d → %s",
                                    bmp.GetWidth(),
                                    bmp.GetHeight(),
                                    os.path.basename(path),
                                )
                            return
                    else:
                        log.warning("_on_paste_from_clipboard: GetData returned False")
                else:
                    log.debug("_on_paste_from_clipboard: clipboard has no bitmap")
                wx.MessageBox(
                    "No image found in the clipboard.",
                    "Clipboard",
                    wx.OK | wx.ICON_INFORMATION,
                )
            finally:
                wx.TheClipboard.Close()

        def _clipboard_has_bitmap(self) -> bool:
            if not wx.TheClipboard.Open():
                return False
            try:
                return wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_BITMAP))
            finally:
                wx.TheClipboard.Close()

        @staticmethod
        def _save_clipboard_bitmap(bmp: wx.Bitmap) -> str | None:
            """Persist a clipboard bitmap to a temp PNG and return its path."""
            import tempfile
            import uuid

            img = bmp.ConvertToImage()
            path = os.path.join(tempfile.gettempdir(), f"kicad_ai_clip_{uuid.uuid4().hex}.png")
            return path if img.SaveFile(path, wx.BITMAP_TYPE_PNG) else None

        def _remove_attachment(self, index: int) -> None:
            if 0 <= index < len(self._attached_files):
                del self._attached_files[index]
            self._refresh_attachments_bar()

        def _clear_attachments(self, event=None) -> None:
            self._attached_files.clear()
            self._refresh_attachments_bar()

        def _refresh_attachments_bar(self) -> None:
            """Rebuild the thumbnail strip from self._attached_files."""
            for item in list(self._attachments_hbox.GetChildren()):
                win = item.GetWindow()
                self._attachments_hbox.Detach(win)
                if win:
                    win.Destroy()

            # Show/hide the sizer item so the bar collapses when empty
            self._attachments_sizer_item.Show(bool(self._attached_files))
            if self._attached_files:
                img_count = sum(1 for _, t in self._attached_files if t == "image")
                pdf_count = sum(1 for _, t in self._attached_files if t == "pdf")
                for idx, (path, ftype) in enumerate(self._attached_files):
                    if ftype == "image":
                        bmp = self._fit_thumbnail(path)
                    else:
                        bg = self._ui_panel.GetBackgroundColour()
                        bmp = self._make_pdf_thumbnail(bg=bg)
                    sb = wx.StaticBitmap(self._ui_panel, bitmap=bmp)
                    sb.SetToolTip(os.path.basename(path))
                    sb.Bind(
                        wx.EVT_LEFT_DOWN,
                        lambda evt, i=idx: self._remove_attachment(i),
                    )
                    self._attachments_hbox.Add(sb, 0, wx.RIGHT, 4)
                parts = []
                if img_count:
                    parts.append(f"{img_count} image(s)")
                if pdf_count:
                    parts.append(f"{pdf_count} PDF(s)")
                count = wx.StaticText(self._ui_panel, label=" + ".join(parts))
                self._attachments_hbox.Add(count, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
                clear_btn = wx.Button(self._ui_panel, label="✕ clear")
                clear_btn.Bind(wx.EVT_BUTTON, self._clear_attachments)
                self._attachments_hbox.Add(clear_btn, 0, wx.ALIGN_CENTER_VERTICAL)
            # Defer layout to next idle so window destruction (Destroy() above)
            # is fully processed before recalculating sizer geometry.
            wx.CallAfter(self._ui_panel.Layout)
            wx.CallAfter(self.SendSizeEvent)

        @staticmethod
        def _fit_thumbnail(path: str, max_size: int = 48) -> wx.Bitmap:
            """Load an image and scale it to fit within max_size×max_size."""
            try:
                img = wx.Image(path, wx.BITMAP_TYPE_ANY)
                w, h = img.GetWidth(), img.GetHeight()
                scale = min(max_size / w, max_size / h, 1.0)
                if scale < 1.0:
                    img = img.Scale(
                        max(1, int(round(w * scale))),
                        max(1, int(round(h * scale))),
                        wx.IMAGE_QUALITY_HIGH,
                    )
                return wx.Bitmap(img)
            except Exception as e:
                log.warning("Could not load thumbnail %s: %s", path, e)
                return wx.Bitmap(max_size, max_size)

        @staticmethod
        def _make_pdf_thumbnail(size: int = 48, bg: wx.Colour | None = None) -> wx.Bitmap:
            """Draw a simple PDF file icon with 'PDF' label."""
            bmp, mdc = AssistantPanel._new_icon_bitmap(size, bg)
            gc = wx.GraphicsContext.Create(mdc)
            # White page with folded corner
            page_w = size * 0.55
            page_h = size * 0.7
            x0 = (size - page_w) / 2
            y0 = (size - page_h) / 2
            fold = page_w * 0.25
            path = gc.CreatePath()
            path.MoveToPoint(x0, y0)
            path.AddLineToPoint(x0 + page_w - fold, y0)
            path.AddLineToPoint(x0 + page_w, y0 + fold)
            path.AddLineToPoint(x0 + page_w, y0 + page_h)
            path.AddLineToPoint(x0, y0 + page_h)
            path.CloseSubpath()
            gc.SetBrush(wx.Brush(wx.Colour(255, 255, 255)))
            gc.SetPen(wx.Pen(wx.Colour(120, 120, 120), 1))
            gc.DrawPath(path)
            # Folded corner
            fold_path = gc.CreatePath()
            fold_path.MoveToPoint(x0 + page_w - fold, y0)
            fold_path.AddLineToPoint(x0 + page_w - fold, y0 + fold)
            fold_path.AddLineToPoint(x0 + page_w, y0 + fold)
            fold_path.CloseSubpath()
            gc.SetBrush(wx.Brush(wx.Colour(220, 220, 220)))
            gc.DrawPath(fold_path)
            # 'PDF' text
            font = wx.Font(
                max(7, int(size * 0.16)),
                wx.FONTFAMILY_DEFAULT,
                wx.FONTSTYLE_NORMAL,
                wx.FONTWEIGHT_BOLD,
            )
            gc.SetFont(font, wx.Colour(200, 40, 40))
            gc.DrawText("PDF", x0 + 2, y0 + page_h * 0.35)
            del gc, mdc
            return bmp

        def _encode_attached_images(self) -> list[dict]:
            """Resize (≤1024px longest edge) and base64-encode attached images."""
            import base64
            import tempfile
            import uuid

            encoded: list[dict] = []
            for path, ftype in list(self._attached_files):
                if ftype != "image":
                    continue
                try:
                    img = wx.Image(path, wx.BITMAP_TYPE_ANY)
                    if not img.IsOk():
                        log.warning(
                            "_encode_attached_images: %s failed to load (IsOk=False)",
                            path,
                        )
                        continue
                    w, h = img.GetWidth(), img.GetHeight()
                    longest = max(w, h)
                    if longest > 1024:
                        scale = 1024.0 / longest
                        img = img.Scale(
                            int(round(w * scale)),
                            int(round(h * scale)),
                            wx.IMAGE_QUALITY_HIGH,
                        )
                        log.debug(
                            "_encode_attached_images: %s resized %dx%d → %dx%d",
                            os.path.basename(path),
                            w,
                            h,
                            img.GetWidth(),
                            img.GetHeight(),
                        )
                    tmp = os.path.join(
                        tempfile.gettempdir(), f"kicad_ai_enc_{uuid.uuid4().hex}.png"
                    )
                    if not img.SaveFile(tmp, wx.BITMAP_TYPE_PNG):
                        log.warning(
                            "_encode_attached_images: %s SaveFile failed",
                            path,
                        )
                        continue
                    with open(tmp, "rb") as f:
                        data = base64.b64encode(f.read()).decode()
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                    encoded.append({"media_type": "image/png", "data": data})
                    log.debug(
                        "_encode_attached_images: %s encoded (%d bytes base64)",
                        os.path.basename(path),
                        len(data),
                    )
                except Exception as e:
                    log.warning("Could not encode attachment %s: %s", path, e)
            img_total = sum(1 for _, t in self._attached_files if t == "image")
            log.info(
                "_encode_attached_images: %d/%d image(s) encoded successfully",
                len(encoded),
                img_total,
            )
            return encoded

        # ------------------------------------------------------------------ #
        # PDF text extraction
        # ------------------------------------------------------------------ #

        def _on_add_pdf(self, event=None, *, pdf_path: str | None = None) -> None:
            """Add a PDF to the attachments bar (text extracted at send time)."""
            if pdf_path is None:
                wildcard = "PDF documents (*.pdf)|*.pdf|All files (*.*)|*.*"
                dlg = wx.FileDialog(
                    self,
                    "Select PDF",
                    wildcard=wildcard,
                    style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST,
                )
                if dlg.ShowModal() != wx.ID_OK:
                    dlg.Destroy()
                    return
                for path in dlg.GetPaths():
                    entry = (path, "pdf")
                    if entry not in self._attached_files:
                        self._attached_files.append(entry)
                dlg.Destroy()
            else:
                entry = (pdf_path, "pdf")
                if entry not in self._attached_files:
                    self._attached_files.append(entry)
            self._refresh_attachments_bar()

        def _extract_pdf_text(self, pdf_path: str) -> str:
            """Extract text from a PDF (called from background thread at send time).

            Returns the extracted text or an error message prefixed with [Error].
            """
            import subprocess  # nosec B404 -- controlled subprocess, no user input

            python = self._server_mgr._resolve_python()  # noqa: SLF001
            plugin_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            env = self._server_mgr._build_env(port=0)  # noqa: SLF001
            for k in ("MCP_TRANSPORT", "MCP_PORT", "MCP_HOST"):
                env.pop(k, None)
            cmd = [
                python,
                "-m",
                "kicad_plugin.pdf_extractor",
                pdf_path,
                "--max-pages",
                "50",
            ]
            try:
                result = subprocess.run(  # nosec B603 -- paths validated
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    cwd=plugin_dir,
                    env=env,
                )
            except Exception as e:  # noqa: BLE001
                return f"[Error] Subprocess failed: {e}"
            if result.returncode != 0:
                err = result.stderr.strip() or "Unknown extraction error"
                return f"[Error] {err}"
            return result.stdout or ""

        def _on_stream_flush(self, event) -> None:
            """Consume the unified stream-event queue (main thread, 50 ms timer).

            Sole consumer: drains ALL queued events in FIFO order (occurrence
            order is guaranteed by the single background producer) and applies
            each via the wx-free state machine in stream_events, then performs
            one merged render per tick.  A ``text_end`` is therefore always
            applied before the ``tool_call`` / ``turn_end`` events that follow
            it — the race where an end-of-turn notification (``reload_kicad``)
            finalised a draft that was still being filled through the old
            50 ms text pipeline is structurally impossible.  Draft
            finalisation is driven by the explicit ``text_end`` marker, never
            by heuristics about pending text.

            Output paths are unchanged: only the input pipeline moved into
            the queue.  Non-stream events (status bar, project switch,
            session load) still go through wx directly.
            """

            if not self._stream_events:
                return
            events = []
            while self._stream_events:
                try:
                    events.append(self._stream_events.popleft())
                except IndexError:
                    break

            draft_changed = False
            entries_changed = False
            turn_ended = False
            turn_ctx: dict = {}
            for evt in events:
                etype = evt.get("type")
                if evt.get("_gen", -1) != self._event_gen:
                    # Stale turn (cancelled or replaced by a newer send or
                    # session reset): drop its text and turn-end; its tool
                    # cards still land (pre-refactor behaviour — the old
                    # _on_tool_call always reached the UI).
                    if etype != "tool_call":
                        continue

                st = apply_stream_event(
                    pending=self._pending_ai_text,
                    entries=self._conv_entries,
                    tool_calls_made=self._tool_calls_made,
                    turn_had_text=self._turn_had_text,
                    delta_chars=self._stream_delta_chars,
                    cancelled=self._cancel_event is not None and self._cancel_event.is_set(),
                    evt=evt,
                    timestamp=lambda: datetime.datetime.now().strftime("%H:%M:%S"),
                )
                self._pending_ai_text = st.pending
                self._tool_calls_made = st.tool_calls_made
                self._turn_had_text = st.turn_had_text
                self._stream_delta_chars = st.delta_chars
                draft_changed |= st.draft_changed
                entries_changed |= st.entries_changed
                if st.entries_changed:
                    self._conv_version += 1
                if etype == "turn_end":
                    turn_ended = True
                    turn_ctx = evt.get("ctx") or {}
                if etype == "tool_call" and evt.get("name"):
                    self._mark_tool_dirty(evt["name"], evt.get("args") or {}, evt.get("result"))

            # One merged render pass per tick: incremental stream update for
            # the draft, then a full conversation render for new entries.
            if draft_changed:
                if self._use_webview:
                    # _updateStream displays the stream wrapper itself.  A
                    # separate display script would hold the render lock and
                    # force the update it precedes to defer, escalating every
                    # flush into a full rebuild (issue #342 review).
                    if not self._incremental_stream_update():
                        log.debug(
                            "chat: stream flush skipped incremental update "
                            "(superseded / shell not loaded, pending=%d chars)",
                            len(self._pending_ai_text),
                        )
                else:
                    self._render_conversation(follow=True)
            if entries_changed or turn_ended:
                self._render_conversation(follow=True)

            if turn_ended:
                self._finish_turn(turn_ctx)

        def _finish_turn(self, ctx: dict) -> None:
            """Close out a finished turn: hide preview, reset state, save.

            Takes over the tail of the old _on_reply — everything that is not
            part of the pure event state machine in stream_events.
            """
            log.info(
                "chat: turn finished pending_len=%d delta_chars=%d",
                len(self._pending_ai_text),
                getattr(self, "_stream_delta_chars", 0),
            )
            if self._use_webview:
                self._hide_stream_wrapper()
            self._busy = False
            self._cancel_event = None
            self._toggle_send_stop(busy=False)
            # Auto-refresh after tool calls
            if self._tool_calls_made:
                self._auto_refresh(ctx)
            self._follow_output_to_bottom = False
            if not self._stream_events:
                self._stream_timer.Stop()
            # Persist the completed turn so disk always holds the full
            # conversation.  Teardown persistence (Bug A) covers an
            # in-flight close; this write covers the complete turn.
            err = self._save_session_to_disk()
            if err:
                log.warning("Could not save session after reply: %s", err)

        def _incremental_stream_update(self) -> bool:
            """Update streaming AI text via _updateStream JS call.

            The #pending-ai-text div always exists in the shell HTML, so this
            should always succeed when the shell is loaded.  It is dispatched
            as a supersedable script: each call carries the entire draft, so
            when the render lock is busy this update is dropped and the next
            flush re-sends it — no full rebuild is scheduled for it.  A
            genuine script failure still records the pending rebuild.
            """
            if not self._use_webview:
                return False

            import json as _json

            body_html = self._md_to_html(self._pending_ai_text)
            follow = self._follow_output_to_bottom
            scroll_arg = '"follow"' if follow else '"none"'
            js = f"_updateStream({_json.dumps(body_html)}, {scroll_arg})"

            dispatched = self._dispatch_render(
                js,
                follow=follow,
                retry_on_failure=True,
                label=_SCRIPT_LABEL_STREAM_UPDATE,
                supersedable=True,
            )
            if dispatched:
                # _updateStream shows the wrapper and writes the draft in one
                # script; claim the flag now so _hide_stream_wrapper at turn
                # end still runs when the reply is still in flight.
                self._stream_wrapper_visible = True
            return dispatched

        def _on_page_watchdog(self, event) -> None:
            """Safety net: detect shell load timeout.

            The shell is the only thing loaded via SetPage.  If it times out,
            we reset state and retry (up to 3 times).  Once the shell is
            loaded, there is no further SetPage activity, so the watchdog
            is not needed.
            """
            if not self._page_loading:
                return
            self._shell_retry_count += 1
            self._page_loading = False
            self._abort_script_requests()
            self._set_shell_loaded(False, "watchdog")
            self._stream_wrapper_visible = False
            self._render_pending = False

            if self._shell_retry_count > 3:
                log.error(
                    "WebView shell failed to load after %d retries — giving up",
                    self._shell_retry_count,
                )
                self._append_entry(
                    {
                        "type": "status",
                        "text": (
                            "⚠ WebView failed to initialize after multiple retries. "
                            "The chat panel may not work. Try restarting KiCad."
                        ),
                        "color_hex": self._C_ERR_HEX,
                    }
                )
                return

            log.warning(
                "WebView watchdog: shell load timed out (>5s), retry %d/3", self._shell_retry_count
            )
            self._append_entry(
                {
                    "type": "status",
                    "text": (
                        f"⚠ WebView initialization timed out (>5s). "
                        f"Retrying ({self._shell_retry_count}/3)…"
                    ),
                    "color_hex": self._C_WARN_HEX,
                }
            )
            wx.CallAfter(self._load_shell, "watchdog-retry")

        def _mark_tool_dirty(self, name: str, args: dict, result: Any = None) -> None:
            """Track whether a tool call modified the PCB/schematic on disk.

            Synthetic "not executed" results from an aborted batch carry
            ``skipped: true``; they never touched a file, so they must not
            trigger the board refresh or the manual-revert schematic notice.
            Genuinely executed failures still mark dirty because a partial
            write may have landed before the error.
            """
            if isinstance(result, dict) and result.get("skipped") is True:
                return
            try:
                from ..llm_client import _META_TOOL_NAMES, tool_call_is_dry_run
                from ..tool_registry import get_tool_policy

                # Meta tools (enable_tool/disable_tool/get_tool_schema) are
                # handled locally by the LLM client and are intentionally not
                # in TOOL_POLICIES; they never touch the board files.
                policy = get_tool_policy(name) if name not in _META_TOOL_NAMES else None
            except Exception as e:
                log.error("Failed to get tool policy for %s: %s", name, e)
                policy = None
                tool_call_is_dry_run = None

            # A dry run writes nothing, so the "Schematic updated on disk"
            # notice would be false.
            if tool_call_is_dry_run is not None and tool_call_is_dry_run(policy, args):
                return

            if policy and policy.path_arg == "pcb_path" and policy.mark_dirty:
                self._pcb_edited = True
            elif policy and policy.path_arg == "schematic_path" and policy.mark_dirty:
                self._schematic_edited = True

        def _append_entry(self, entry: dict) -> None:
            """Append a conversation entry and mark the conversation dirty.

            Every status / autoroute-log append goes through here so the
            version-based save gate (``_save_session_to_disk``) cannot skip a
            write that should persist them.  AI / user entries that already
            bump ``_conv_version`` at their call site may append directly.
            """
            self._conv_entries.append(entry)
            self._conv_version += 1

        def _auto_refresh(self, ctx: dict) -> None:
            """Refresh the KiCad view automatically after tool calls."""
            if self._pcb_edited:
                try:
                    import pcbnew

                    pcbnew.Refresh()
                    self._append_entry(
                        {
                            "type": "status",
                            "text": "⟳ Board view refreshed.",
                            "color_hex": self._C_OK_HEX,
                        }
                    )
                    self._render_conversation(follow=True)
                except ImportError:
                    pass  # outside KiCad — silently skip
                except Exception as e:
                    self._append_entry(
                        {
                            "type": "status",
                            "text": f"⚠ Auto-refresh failed: {e}",
                            "color_hex": self._C_WARN_HEX,
                        }
                    )
                    self._render_conversation(follow=True)
                    return
            if self._schematic_edited:
                self._append_entry(
                    {
                        "type": "status",
                        "text": "ℹ Schematic updated on disk — use File → Revert in the Schematic Editor to see the changes.",
                        "color_hex": self._C_WARN_HEX,
                    }
                )
                self._render_conversation(follow=True)

        def _on_stop(self, event) -> None:
            """Stop button: cancel the in-progress LLM turn."""
            if not self._busy or self._cancel_event is None:
                return
            # Drain any text chunks the producer already enqueued since the
            # last timer tick before cancelling — otherwise the archived
            # partial silently loses the tail received in the last tick
            # window (the same truncation class Bug B fixes).  Only fold
            # text_* of this turn; tool_call/turn_end are left for the timer.
            gen = self._event_gen
            for evt in list(self._stream_events):
                if evt.get("_gen") != gen:
                    continue
                if evt.get("type") == "text_chunk":
                    self._pending_ai_text += evt.get("content") or ""
                    self._turn_had_text = True
                    self._stream_delta_chars += len(evt.get("content") or "")
            self._cancel_event.set()  # consumer drops subsequent text_* of this turn
            if self._use_webview:
                self._hide_stream_wrapper()
            # Finalise whatever text the consumer already moved into the draft.
            # The queue keeps draining afterwards: later text events are
            # dropped (cancel is set), tool cards still land, and the turn_end
            # event clears the cancel flag when it arrives.
            if self._pending_ai_text:
                entry = make_ai_entry(
                    self._pending_ai_text,
                    datetime.datetime.now().strftime("%H:%M:%S"),
                )
                self._conv_entries.append(entry)
                self._pending_ai_text = ""
                self._conv_version += 1
                if self._use_webview and self._shell_loaded:
                    self._append_entry_js(entry, follow=True)
                else:
                    self._render_conversation(follow=True)
            self._busy = False
            self._toggle_send_stop(busy=False)
            # Persist what has been finalised so far — the turn was cancelled
            # mid-flight and on-exit autosave is best-effort only.  Note the
            # cancel event is intentionally left SET here; _finish_turn (via
            # the turn_end event) resets it once the turn is truly drained.
            err = self._save_session_to_disk()
            if err:
                log.warning("Could not save session after stop: %s", err)

        def _on_restart(self, event) -> None:
            if self._busy:
                wx.MessageBox(
                    "Please wait for the current request to finish.",
                    "Busy",
                    wx.OK | wx.ICON_INFORMATION,
                )
                return
            self._set_status("⏳ Restarting backend…", self._C_WARN)
            # Messages are blocked while the backend is down.
            self._server_ready = False
            self._sync_send_button_state()
            self._append_entry(
                {
                    "type": "status",
                    "text": "↺ Restarting MCP backend…",
                    "color_hex": self._C_WARN_HEX,
                }
            )
            self._render_conversation()

            def _do_restart():
                ok = self._server_mgr.restart()
                wx.CallAfter(self._on_restart_done, ok)

            threading.Thread(target=_do_restart, daemon=True).start()

        def _on_restart_done(self, ok: bool) -> None:
            if ok:
                self._append_entry(
                    {
                        "type": "status",
                        "text": "✅ Backend restarted successfully.",
                        "color_hex": self._C_OK_HEX,
                    }
                )
                self._render_conversation()
                # Rebuild the LLM client: the backend may have come back on a
                # new port, so the old client's base URL is stale.  Session
                # restore here is lossless — disk holds every completed turn.
                self._init_llm_client()
                self._on_server_started(True)
            else:
                self._append_entry(
                    {
                        "type": "status",
                        "text": "❌ Backend failed to restart.",
                        "color_hex": self._C_ERR_HEX,
                    }
                )
                self._render_conversation()
                self._on_server_started(False)

        def _on_about(self, event) -> None:
            """Show the About dialog with version, license, dependencies, and links."""
            # -- Resolve version from the VERSION file shipped alongside the plugin --
            #    (generated by 'make dist-plugin' from pyproject.toml)
            _kcaa_ver = "unknown"
            try:
                _version_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "VERSION")
                if os.path.isfile(_version_path):
                    with open(_version_path, encoding="utf-8") as _vf:
                        _kcaa_ver = _vf.read().strip()
            except OSError:
                pass

            # -- Build HTML content with clickable links (label-only, no raw URLs) --
            _gh = "https://github.com"
            _html = (
                "<html><body style='font-size:11pt; font-family:sans-serif; "
                "padding:8px 12px; color:#222;'>"
                "<p><b>KiCad AI Assistant</b></p>"
                f"<p>Version: &nbsp; {_kcaa_ver}<br>"
                "License: &nbsp; MIT</p>"
                "<p>"
                f"Copyright &copy; 2025 "
                f"<a href='{_gh}/lamaalrajih'>Lama Al Rajih</a><br>"
                f"Copyright &copy; 2024-2026 "
                f"<a href='{_gh}/paul356'>paul356</a>"
                "</p>"
                "<p>LLM-powered schematic and PCB editing assistant.</p>"
                "<p><b>Dependencies:</b><br>"
                f"&bull; "
                f"<a href='{_gh}/paul356/KiCad-AI-Assistant'>"
                f"kcaa (KiCad MCP Server) &nbsp; v{_kcaa_ver}</a>"
                "&nbsp;&nbsp;(based on "
                f"<a href='{_gh}/lamaalrajih/kicad-mcp'>"
                "lamaalrajih/kicad-mcp</a>)"
                "<br><br>"
                "&bull; "
                f"<a href='{_gh}/freerouting/freerouting'>FreeRouting</a>"
                "</p>"
                "<p><b>Project:</b><br>"
                f"&bull; <a href='{_gh}/paul356/KiCad-AI-Assistant'>Homepage</a>"
                "<br/>"
                f"&bull; <a href='{_gh}/paul356/KiCad-AI-Assistant/issues'>"
                "Issue Tracker</a>"
                "</p>"
                "</body></html>"
            )

            _dlg = wx.Dialog(
                self,
                wx.ID_ANY,
                "About KiCad AI Assistant",
                size=(480, 400),
                style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
            )
            _dlg.SetMinSize((400, 320))

            _panel = wx.Panel(_dlg)
            _sizer = wx.BoxSizer(wx.VERTICAL)

            _html_win = wx.html.HtmlWindow(
                _panel,
                wx.ID_ANY,
                style=wx.html.HW_SCROLLBAR_AUTO | wx.BORDER_NONE,
            )
            _html_win.SetPage(_html)
            _html_win.SetBackgroundColour(_panel.GetBackgroundColour())

            # Open external links in the default browser
            def _on_link_clicked(event):
                wx.LaunchDefaultBrowser(event.GetLinkInfo().GetHref())

            _html_win.Bind(wx.html.EVT_HTML_LINK_CLICKED, _on_link_clicked)

            _sizer.Add(_html_win, 1, wx.EXPAND | wx.ALL, 8)

            _btn_ok = wx.Button(_panel, wx.ID_OK, "OK")
            _btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
            _btn_sizer.AddStretchSpacer()
            _btn_sizer.Add(_btn_ok, 0, wx.ALL, 8)
            _btn_sizer.AddStretchSpacer()
            _sizer.Add(_btn_sizer, 0, wx.EXPAND)

            _panel.SetSizer(_sizer)
            _dlg.CentreOnParent()
            _dlg.ShowModal()
            _dlg.Destroy()

        # ---- Self-update handlers ----

        def _plugin_dir(self) -> str:
            """Absolute path of the plugin root (the directory holding VERSION)."""
            return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        def _set_check_updates_enabled(self, enabled: bool) -> None:
            if self._check_updates_item is not None:
                self._check_updates_item.Enable(enabled)

        def _set_check_updates_label(self, version: str | None) -> None:
            if self._check_updates_item is None:
                return
            if version:
                label = f"Check for Updates (v{version} available)\u2026"
            else:
                label = "Check for Updates\u2026"
            self._check_updates_item.SetItemLabel(label)

        def _maybe_recover_interrupted_update(self) -> None:
            """Offer to restore the newest backup left by a crashed update."""
            from .. import updater

            plugin_dir = self._plugin_dir()
            try:
                pending = updater.has_pending_recovery(plugin_dir)
            except Exception:
                log.debug("could not check for interrupted update", exc_info=True)
                return
            if not pending:
                return

            answer = wx.MessageBox(
                "A previous plugin update was interrupted. Restore the previous "
                "version from its backup now?",
                "Recover interrupted update",
                wx.YES_NO | wx.ICON_WARNING,
                self,
            )
            if answer != wx.YES:
                return

            try:
                backup_dir = updater.recover_incomplete_install(plugin_dir)
            except Exception as exc:
                log.error("interrupted update recovery failed: %s", exc, exc_info=True)
                wx.MessageBox(
                    f"Recovery failed.\n\n{exc}",
                    "Recovery failed",
                    wx.OK | wx.ICON_ERROR,
                    self,
                )
                return

            wx.MessageBox(
                f"The previous version was restored from:\n{backup_dir}\n\n"
                "Restart KiCad before using the plugin.",
                "Recovery complete",
                wx.OK | wx.ICON_INFORMATION,
                self,
            )

        def _on_check_for_updates(self, event) -> None:
            """Menu handler: Help → Check for Updates…"""
            if self._update_in_progress:
                return
            self._start_update_check(manual=True)

        def _start_update_check(self, manual: bool) -> None:
            if self._update_check_running or self._update_in_progress:
                return
            self._update_check_running = True
            self._set_check_updates_enabled(False)
            plugin_dir = self._plugin_dir()

            def _run():
                result = None
                current = ""
                editable = False
                try:
                    from .. import updater

                    current = updater.current_version(plugin_dir)
                    result = updater.check_latest()
                    editable = updater.installed_kcaa_info(plugin_dir).editable
                except Exception:
                    log.debug("update check failed", exc_info=True)
                wx.CallAfter(self._on_update_check_done, result, current, manual, editable)

            threading.Thread(target=_run, daemon=True).start()

        def _on_update_check_done(
            self, result, current: str, manual: bool, editable: bool = False
        ) -> None:
            self._update_check_running = False
            self._set_check_updates_enabled(True)

            from .. import updater

            if result is None:
                result = updater.CheckResult(info=None, reason=updater.CHECK_REASON_NETWORK)
            log_fn = log.info if manual else log.debug
            log_fn(
                "update check: reason=%s version=%s editable=%s",
                result.reason,
                result.info.version if result.info is not None else None,
                editable,
            )

            message = _update_check_message(result, current, editable=editable)
            if message is not None:
                if manual:
                    icon = (
                        wx.ICON_INFORMATION
                        if result.reason == updater.CHECK_REASON_OK
                        else wx.ICON_WARNING
                    )
                    wx.MessageBox(
                        message,
                        "Check for Updates",
                        wx.OK | icon,
                        self,
                    )
                return

            if result.info is None:  # defensive: no upgrade without a release
                return
            self._set_check_updates_label(result.info.version)
            self._prompt_upgrade(result.info, current)

        def _prompt_upgrade(self, info, current: str) -> None:
            dialog = wx.Dialog(self, wx.ID_ANY, "Update available")
            sizer = wx.BoxSizer(wx.VERTICAL)

            message = wx.StaticText(
                dialog,
                wx.ID_ANY,
                f"Version {info.version} is available. You are running {current}.",
            )
            message.Wrap(_UPGRADE_DIALOG_WRAP)
            sizer.Add(message, 0, wx.EXPAND | wx.ALL, 12)

            hint = wx.StaticText(
                dialog,
                wx.ID_ANY,
                "The plugin files and its kcaa package will be updated. "
                "KiCad must be restarted afterwards.",
            )
            hint.Wrap(_UPGRADE_DIALOG_WRAP)
            sizer.Add(hint, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)

            button_sizer = wx.BoxSizer(wx.HORIZONTAL)
            upgrade_btn = wx.Button(dialog, wx.ID_ANY, "Upgrade now")
            later_btn = wx.Button(dialog, wx.ID_CANCEL, "Later")
            page_btn = wx.Button(dialog, wx.ID_ANY, "Open release page")
            button_sizer.Add(page_btn, 0, wx.RIGHT, 8)
            button_sizer.AddStretchSpacer()
            button_sizer.Add(later_btn, 0, wx.RIGHT, 8)
            button_sizer.Add(upgrade_btn, 0)
            sizer.Add(button_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)

            choice = {"value": "later"}

            def _choose(value: str):
                def _handler(_event):
                    choice["value"] = value
                    dialog.EndModal(wx.ID_OK)

                return _handler

            upgrade_btn.Bind(wx.EVT_BUTTON, _choose("upgrade"))
            page_btn.Bind(wx.EVT_BUTTON, _choose("page"))
            # The wrapped labels' height depends on the platform font/DPI, so
            # the dialog is fitted to the laid-out sizer instead of a fixed
            # height (which clipped the restart hint); the width floor keeps
            # it from collapsing on a small font.
            dialog.SetSizerAndFit(sizer)
            dialog.SetMinSize((_UPGRADE_DIALOG_MIN_WIDTH, -1))
            dialog.CentreOnParent()
            dialog.ShowModal()
            dialog.Destroy()

            if choice["value"] == "upgrade":
                self._start_upgrade(info)
            elif choice["value"] == "page":
                from .. import updater

                try:
                    updater._checked_url(info.page_url)
                except updater.UpdateError as exc:
                    wx.MessageBox(
                        f"Cannot open the release page: {exc}",
                        "Update",
                        wx.OK | wx.ICON_WARNING,
                        self,
                    )
                else:
                    wx.LaunchDefaultBrowser(info.page_url)

        def _start_upgrade(self, info) -> None:
            if self._update_in_progress:
                return
            self._update_in_progress = True
            self._update_cancel_event = threading.Event()
            try:
                self._update_progress = wx.ProgressDialog(
                    "Updating KiCad AI Assistant",
                    f"Downloading version {info.version}\u2026",
                    100,
                    self,
                    wx.PD_ELAPSED_TIME | wx.PD_AUTO_HIDE,
                )
                # The progress dialog is not a modal dialog, so block the panel
                # explicitly for the duration of the install.
                self.Disable()
                self._update_progress.Enable()
                # Pulse the gauge while the worker runs; actual percentages are
                # pushed through _apply_update_progress.
                self._update_progress.Pulse(f"Downloading version {info.version}\u2026")
                self._update_progress_timer = wx.Timer(self)
                self.Bind(
                    wx.EVT_TIMER,
                    self._on_update_progress_pulse,
                    self._update_progress_timer,
                )
                self._update_progress_timer.Start(120)
                threading.Thread(
                    target=self._run_upgrade_worker,
                    args=(info,),
                    daemon=True,
                ).start()
            except Exception as exc:
                self._update_in_progress = False
                self._update_cancel_event = None
                if self._update_progress_timer is not None:
                    self._update_progress_timer.Stop()
                    self._update_progress_timer = None
                if self._update_progress is not None:
                    self._update_progress.Destroy()
                    self._update_progress = None
                self.Enable()
                log.error("could not start plugin update: %s", exc, exc_info=True)
                wx.MessageBox(
                    f"Could not start the update.\n\n{exc}",
                    "Update failed",
                    wx.OK | wx.ICON_ERROR,
                    self,
                )

        def _on_update_progress_pulse(self, event) -> None:
            if self._update_progress is not None:
                self._update_progress.Pulse()

        def _update_progress_cb(self, done: int, total: int | None) -> None:
            # Called from the worker thread; marshal onto the GUI thread.
            wx.CallAfter(self._apply_update_progress, done, total)

        def _apply_update_progress(self, done: int, total: int | None) -> None:
            if self._update_progress is None:
                return
            if total:
                percent = max(0, min(100, int(done * 100 / total)))
                self._update_progress.Pulse(f"Updating KiCad AI Assistant\u2026 {percent}%")

        def _run_upgrade_worker(self, info) -> None:
            error = ""
            restored: bool | None = None
            backup_dir: str | None = None
            try:
                import tempfile

                from .. import updater

                with tempfile.TemporaryDirectory(prefix="kcaa-update-") as tmp:
                    download = updater.download_and_verify(
                        info, tmp, progress_cb=self._update_progress_cb
                    )
                    updater.install_update(
                        download.path,
                        self._plugin_dir(),
                        info.version,
                        progress_cb=self._update_progress_cb,
                        cancel_event=self._update_cancel_event,
                        expected_sha256=download.sha256,
                    )
            except Exception as exc:
                error = str(exc) or exc.__class__.__name__
                restored = getattr(exc, "restored", None)
                backup_dir = getattr(exc, "backup_dir", None)
                log.error("plugin update failed: %s", exc, exc_info=True)
            wx.CallAfter(self._on_upgrade_finished, info, error, restored, backup_dir)

        def _on_upgrade_finished(
            self,
            info,
            error: str,
            restored: bool | None,
            backup_dir: str | None,
        ) -> None:
            self._update_in_progress = False
            self._update_cancel_event = None
            self.Enable()
            if self._update_progress_timer is not None:
                self._update_progress_timer.Stop()
                self._update_progress_timer = None
            if self._update_progress is not None:
                self._update_progress.Destroy()
                self._update_progress = None

            if error:
                message = f"The update could not be installed.\n\n{error}"
                if restored is True:
                    message += "\n\nYour previous version was restored."
                elif restored is False:
                    where = f"\n\nA backup is kept at:\n{backup_dir}" if backup_dir else ""
                    message += (
                        "\n\nThe installation is in an inconsistent state." + where + "\n\n"
                        "Restart KiCad before using the plugin, then reinstall if needed."
                    )
                wx.MessageBox(message, "Update failed", wx.OK | wx.ICON_ERROR, self)
                return

            self._set_check_updates_label(None)
            message = (
                f"KiCad AI Assistant was updated to version {info.version}.\n\n"
                "Restart KiCad to apply the update."
            )
            wx.MessageBox(
                message,
                "Update complete",
                wx.OK | wx.ICON_INFORMATION,
                self,
            )

        # ---- Search / Find handlers ----
        # Find never uses synchronous RunScript while async support is
        # available: RunScriptAsync posts its result through the "kcaa"
        # script message handler, so EVT_TEXT never pumps the GTK loop
        # (#341) and a modal dialog's nested loop is never entered (#339).
        # Older webkit1 backends fall back to synchronous RunScript guarded
        # by _blocking_dialog().

        def _next_search_seq(self) -> int:
            """Issue the next find sequence number; stale results carry lower."""
            self._search_seq += 1
            return self._search_seq

        def _note_search_sent(self, seq: int) -> None:
            """Remember when an async find was sent so the reply can be timed."""
            self._search_sent_at[seq] = time.monotonic()
            while len(self._search_sent_at) > 10:
                self._search_sent_at.pop(next(iter(self._search_sent_at)), None)

        def _script_channel_available(self) -> bool:
            """True when scripts can be dispatched asynchronously.

            Shared by find and by render/probe dispatch: both need
            RunScriptAsync plus the "kcaa" message channel.
            """
            return self._script_channel_ok and hasattr(self._conv_view, "RunScriptAsync")

        def _execute_find(self, js: str, seq: int) -> str:
            """Dispatch one find script; the only place find JS is executed.

            Async first (RunScriptAsync + "kcaa" reply), then the synchronous,
            modal-guarded fallback.  Returns one of _SEARCH_SENT_ASYNC /
            _SEARCH_RAN_SYNC / _SEARCH_DEFERRED / _SEARCH_FAILED.
            """
            if self._script_channel_available():
                try:
                    self._conv_view.RunScriptAsync(js)
                    self._note_search_sent(seq)
                    log.debug("search: exec seq=%d mode=async", seq)
                    return _SEARCH_SENT_ASYNC
                except Exception as e:
                    log.warning("search: RunScriptAsync failed (%s) — falling back to sync", e)
                    # Fall through to the single synchronous attempt below.

            if self._search_script_running:
                log.debug("search: exec seq=%d mode=failed (sync already running)", seq)
                return _SEARCH_FAILED
            if self._blocking_dialog() is not None:
                log.debug("search: exec seq=%d mode=deferred (modal dialog open)", seq)
                return _SEARCH_DEFERRED

            self._search_script_running = True
            try:
                found = self._conv_view.RunScript(js)
            except Exception as e:
                log.warning("search: RunScript failed (%s) — find skipped", e)
                log.debug("search: exec seq=%d mode=failed (sync exception)", seq)
                return _SEARCH_FAILED
            finally:
                self._search_script_running = False
            self._apply_search_result(found)
            log.debug("search: exec seq=%d mode=sync", seq)
            return _SEARCH_RAN_SYNC

        def _apply_search_result(self, found) -> None:
            """Write a synchronous find result to the count label.

            Only _execute_find calls this; callers never inspect the tuple.
            """
            if found is None:
                return
            ok, result = found
            if ok and result:
                self._search_count_label.SetLabel(str(result))

        def _restore_search_after_render(self) -> None:
            """Re-apply the active find after the conversation DOM changed.

            A full rebuild replaces ``#conversation``'s children (and an
            append adds nodes), invalidating the shell's match list and
            highlight nodes.  ``_findTextAndJump`` first clears any stale
            find state, then re-highlights the live query and posts a fresh
            count with the newest sequence number.
            """
            if not self._use_webview or not self._search_query:
                return
            seq = self._next_search_seq()
            js = f"_findTextAndJump({json.dumps(self._search_query)}, {seq})"
            if self._execute_find(js, seq) == _SEARCH_DEFERRED:
                self._defer_search("search")

        def _on_script_message(self, event) -> None:
            """Route an async shell message: find results, exec replies, diags.

            The payload is one of:

            * ``{kind:"find", seq, count, query, index}`` — a find result.  A
              result whose ``seq`` is older than the latest issued search is
              dropped, so fast typing cannot let a slow result win;
            * ``{kind:"exec", seq, ok, result, error}`` — the reply of one
              script dispatched by _dispatch_render;
            * ``{kind:"diag", level, message}`` — a shell-side diagnostic.

            Malformed payloads and unknown kinds are ignored.
            """
            try:
                payload = json.loads(event.GetString())
            except Exception as e:
                log.debug("script: message dropped — bad payload: %s", e)
                return
            if not isinstance(payload, dict):
                log.debug("script: message dropped — bad payload (not an object)")
                return
            kind = payload.get("kind")
            if kind == "exec":
                self._on_exec_reply(payload)
                return
            if kind == "diag":
                if payload.get("level") == "warning":
                    log.warning("%s", payload.get("message", "diagnostic"))
                else:
                    log.info("diag: ui state %s", payload)
                return
            if kind != "find":
                log.debug("search: message dropped — bad payload (kind=%r)", kind)
                return
            seq = payload.get("seq")
            if not isinstance(seq, int):
                log.debug("search: message dropped — bad payload (seq=%r)", seq)
                return
            sent_at = self._search_sent_at.pop(seq, None)
            if seq < self._search_seq:
                log.debug(
                    "search: message dropped — stale seq=%d current=%d",
                    seq,
                    self._search_seq,
                )
                return
            count = payload.get("count")
            if not isinstance(count, int) or count < 0:
                log.debug("search: message dropped — bad payload (count=%r)", count)
                return
            index = payload.get("index")
            log_index = index if isinstance(index, int) else 0
            marked = payload.get("marked")
            if not isinstance(marked, int) or marked < 0:
                marked = 0
            if sent_at is None:
                log.debug(
                    "search: result seq=%d count=%d index=%d marked=%d rtt_ms=unknown",
                    seq,
                    count,
                    log_index,
                    marked,
                )
            else:
                rtt_ms = (time.monotonic() - sent_at) * 1000.0
                log.debug(
                    "search: result seq=%d count=%d index=%d marked=%d rtt_ms=%.1f",
                    seq,
                    count,
                    log_index,
                    marked,
                    rtt_ms,
                )
            if count == 0:
                self._search_count_label.SetLabel("0/0")
                return
            if isinstance(index, int) and 1 <= index <= count:
                self._search_count_label.SetLabel(f"{index}/{count}")
            else:
                self._search_count_label.SetLabel(f"1/{count}")

        def _on_exec_reply(self, payload: dict) -> None:
            """Apply the reply of one script dispatched by _dispatch_render.

            ``seq`` identifies the request; unknown, stale (already timed out)
            and duplicate replies are logged at debug and ignored.
            """
            seq = payload.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool):
                log.debug("script: exec reply dropped — bad seq=%r", seq)
                return
            request = self._script_requests.get(seq)
            if request is None:
                log.debug("script: exec reply dropped — unknown seq=%d", seq)
                return
            ok = payload.get("ok")
            if not isinstance(ok, bool):
                log.debug("script: exec reply dropped — bad ok=%r (seq=%d)", ok, seq)
                return
            rtt_ms = (time.monotonic() - (request.deadline - _SCRIPT_TIMEOUT_MS / 1000.0)) * 1000.0
            log.debug(
                "script: reply seq=%d kind=%s label=%s ok=%s rtt_ms=%.1f len=%d",
                seq,
                request.kind,
                request.label,
                ok,
                rtt_ms,
                request.js_len,
            )
            # A reply without a ``result`` key (older wrapper, or a script
            # that returned undefined) is a success with no value, not an
            # error: only ``ok`` decides.
            result = payload.get("result")
            self._complete_script(request, ok, result, payload.get("error"))

        def _log_ui_state(self, reason: str) -> None:
            """Asynchronously report the live page state for diagnostics.

            Read-only probe: it is dispatched through _dispatch_render as a
            probe and never blocks, retries or falls back to the synchronous
            ``RunScript``.  The state comes back as this probe's exec reply
            and is logged by _on_probe_reply.
            """
            if not self._script_channel_available():
                log.warning("diag: async unavailable, cannot probe page")
                return
            js = (
                "(function(){var c = document.getElementById('conversation');"
                "return {"
                f"reason: {json.dumps(reason)},"
                "conversationChildren: c ? c.childElementCount : -1,"
                "bodyChildren: document.body ? document.body.childElementCount : -1,"
                "href: String(location.href),"
                "findMatches: (window.__findMatches || []).length,"
                "marks: document.querySelectorAll('mark.search-match').length"
                "};})()"
            )
            if not self._dispatch_render(
                js,
                kind=_SCRIPT_KIND_PROBE,
                label=_SCRIPT_LABEL_DIAG,
                expression=True,
            ):
                log.debug("diag: probe deferred (reason=%s)", reason)

        def _maybe_log_ui_state(self, reason: str) -> None:
            """Probe the page at most once per second (used after each tick)."""
            now = time.monotonic()
            if now - self._last_diag_ts < 1.0:
                return
            self._last_diag_ts = now
            self._log_ui_state(reason)

        def _on_find(self, event) -> None:
            """Show the search bar (Ctrl+F or Tools→Find)."""
            log.debug(
                "search: find seq=%d query_len=%d async_ok=%s",
                self._search_seq,
                len(self._search_query),
                self._script_channel_ok,
            )
            self._search_ctrl.Show(True)
            self._search_prev_btn.Show(True)
            self._search_next_btn.Show(True)
            self._search_count_label.Show(True)
            self._search_close_btn.Show(True)
            self._search_ctrl.SetFocus()
            self._ui_panel.Layout()
            # Clear previous search.  SetValue can fire EVT_TEXT; drop the
            # debounce it arms so no stale query runs later.
            self._search_ctrl.SetValue("")
            self._search_timer.Stop()
            self._search_query = ""
            if self._use_webview:
                seq = self._next_search_seq()
                if self._execute_find(f"_clearFind({seq})", seq) == _SEARCH_DEFERRED:
                    self._defer_search("clear")
            self._log_ui_state("find")

        def _on_search_close(self, event=None) -> None:
            """Hide search bar and clear highlights."""
            self._search_timer.Stop()
            self._search_query = ""
            self._search_ctrl.Show(False)
            self._search_prev_btn.Show(False)
            self._search_next_btn.Show(False)
            self._search_count_label.Show(False)
            self._search_close_btn.Show(False)
            self._ui_panel.Layout()
            if self._use_webview:
                seq = self._next_search_seq()
                if self._execute_find(f"_clearFind({seq})", seq) == _SEARCH_DEFERRED:
                    self._defer_search("clear")
            self._conv_view.SetFocus()
            self._log_ui_state("search_close")

        def _on_search_key(self, event) -> None:
            """Handle keyboard shortcuts in search bar."""
            key = event.GetKeyCode()
            if key == wx.WXK_ESCAPE:
                self._on_search_close()
                return
            event.Skip()

        def _on_search_text(self, event) -> None:
            """Record the query and restart the debounce; never run JS here.

            RunScript pumps the GTK main loop (wxYield) while the key event is
            still being dispatched, which resets GtkEntry's caret/input-method
            state: typing "hello" landed as "olleh" (issue #341).  Execution
            happens in _on_search_tick, asynchronously.
            """
            self._search_query = self._search_ctrl.GetValue().strip()
            self._search_timer.Start(_SEARCH_DEBOUNCE_MS)

        def _on_search_tick(self, event=None) -> None:
            """Run the debounced find off RunScriptAsync.

            No modal gate and no replay queue: RunScriptAsync does not pump the
            dialog's nested loop, so it is safe while a dialog is open.  Match
            counts arrive later through _on_script_message.
            """
            self._search_timer.Stop()
            log.debug(
                "search: tick seq=%d query_len=%d async_ok=%s",
                self._search_seq,
                len(self._search_query),
                self._script_channel_ok,
            )
            if not self._use_webview:
                self._maybe_log_ui_state("search_tick")
                return
            if not self._search_query:
                seq = self._next_search_seq()
                if self._execute_find(f"_clearFind({seq})", seq) == _SEARCH_DEFERRED:
                    self._defer_search("clear")
                self._maybe_log_ui_state("search_tick")
                return
            seq = self._next_search_seq()
            js = f"_findTextAndJump({json.dumps(self._search_query)}, {seq})"
            if self._execute_find(js, seq) == _SEARCH_DEFERRED:
                self._defer_search("search")
            self._maybe_log_ui_state("search_tick")

        def _on_search(self, event) -> None:
            """Search button clicked."""
            self._on_search_text(event)

        def _on_search_next(self, event=None) -> None:
            """Jump to next match."""
            log.debug(
                "search: next seq=%d query_len=%d async_ok=%s",
                self._search_seq,
                len(self._search_query),
                self._script_channel_ok,
            )
            if not self._use_webview:
                return
            seq = self._next_search_seq()
            if self._execute_find(f"_findNext({seq})", seq) == _SEARCH_DEFERRED:
                self._defer_search("next")

        def _on_search_prev(self, event=None) -> None:
            """Jump to previous match."""
            log.debug(
                "search: prev seq=%d query_len=%d async_ok=%s",
                self._search_seq,
                len(self._search_query),
                self._script_channel_ok,
            )
            if not self._use_webview:
                return
            seq = self._next_search_seq()
            if self._execute_find(f"_findPrev({seq})", seq) == _SEARCH_DEFERRED:
                self._defer_search("prev")

        def _on_autoroute(self, event) -> None:
            """Menu handler: Tools → Auto Route…

            All pcbnew calls (ExportSpecctraDSN, ImportSpecctraSES, Refresh)
            must happen on the wx main thread to avoid corruption of the board
            view.  Only the FreeRouting subprocess runs in a background thread.
            """
            if self._busy:
                wx.MessageBox(
                    "Please wait for the current AI request to finish.",
                    "Busy",
                    wx.OK | wx.ICON_INFORMATION,
                )
                return

            # ---- 1. Get board (main thread) ----
            try:
                import pcbnew as _pcbnew

                board = _pcbnew.GetBoard()
            except Exception:
                board = None

            if board is None:
                self._append_entry(
                    {
                        "type": "status",
                        "text": "⚠ No board is currently open. Open a .kicad_pcb file before running Auto Route.",
                        "color_hex": self._C_WARN_HEX,
                    }
                )
                self._render_conversation()
                return

            # ---- 2. Read design rules for constraint pass-through ----
            board_path = board.GetFileName()
            if not board_path or not os.path.isfile(board_path):
                self._append_entry(
                    {
                        "type": "status",
                        "text": (
                            "⚠ Auto Route needs the board saved to disk first: "
                            f"{board_path or '(unsaved board)'}. Save the .kicad_pcb "
                            "file, then retry."
                        ),
                        "color_hex": self._C_WARN_HEX,
                    }
                )
                self._render_conversation()
                return
            constraint_hint = ""
            if board_path and os.path.isfile(board_path):
                try:
                    from kcaa.utils.pcb_design_rules import get_effective_design_rules_from_file

                    dr_result = get_effective_design_rules_from_file(board_path)
                    if dr_result.get("success"):
                        rules = dr_result.get("design_rules", {})
                        min_clear = rules.get("min_clearance")
                        min_track = rules.get("min_track_width")
                        ce_clear = rules.get("copper_edge_clearance")
                        parts = []
                        if min_clear is not None:
                            parts.append(f"Clearance: {min_clear} mm")
                        if min_track is not None:
                            parts.append(f"Min Track: {min_track} mm")
                        if ce_clear is not None:
                            parts.append(f"Edge Clearance: {ce_clear} mm")
                        if parts:
                            constraint_hint = "Board constraints: " + ", ".join(parts) + ".\n"
                            log.info("autoroute: extracted constraints from %s", board_path)
                except Exception as exc:
                    log.warning("autoroute: failed to read design rules: %s", exc)

            # ---- 3. Enumerate net names from board, show checklist ----
            # Net code 0 is the unconnected pseudo-net — skip it.
            all_nets = []
            try:
                for net_code in range(1, board.GetNetCount()):
                    net = board.FindNet(net_code)
                    if net is not None:
                        name = net.GetNetname()
                        if name:
                            all_nets.append(name)
                all_nets.sort()
            except Exception:
                all_nets = []

            # Fallback: plain text entry if we couldn't enumerate nets
            if not all_nets:
                dlg = wx.TextEntryDialog(
                    self,
                    constraint_hint + "Net names to skip (comma-separated, e.g. GND,+3.3V).\n"
                    "Leave blank to route all nets.",
                    "Auto Route — Skip Nets",
                    value="",
                )
                if dlg.ShowModal() != wx.ID_OK:
                    dlg.Destroy()
                    return
                ignore_input = dlg.GetValue().strip()
                dlg.Destroy()
                ignore_nets = [n.strip() for n in ignore_input.split(",") if n.strip()] or None
            else:
                dlg = wx.MultiChoiceDialog(
                    self,
                    constraint_hint + "Select nets FreeRouting should NOT route.\n"
                    "(These stay as ratsnest — route them manually, e.g. via power planes.)",
                    "Auto Route — Skip Nets",
                    all_nets,
                )
                dlg.SetSelections([])
                if dlg.ShowModal() != wx.ID_OK:
                    dlg.Destroy()
                    return
                selections = dlg.GetSelections()
                dlg.Destroy()
                ignore_nets = [all_nets[i] for i in selections] or None

            # ---- 4. Export DSN (main thread — pcbnew call) ----
            import shutil
            import tempfile

            tmp_dir = tempfile.mkdtemp(prefix="kicad_autoroute_")
            dsn_path = os.path.join(tmp_dir, "board.dsn")
            ses_path = os.path.join(tmp_dir, "board.ses")

            # ---- Take a version snapshot via MCP tool before routing ----
            from ..llm_client import call_mcp_tool

            backup_path, snapshot_error = _take_autoroute_snapshot(
                board_path,
                self._server_mgr.base_url,
                call_mcp_tool,
                self._state_path(),
            )
            if snapshot_error:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                self._append_entry(
                    {
                        "type": "status",
                        "text": f"⚠ {snapshot_error}",
                        "color_hex": self._C_WARN_HEX,
                    }
                )
                self._render_conversation()
                return

            try:
                _pcbnew.ExportSpecctraDSN(board, dsn_path)
            except Exception as exc:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                self._append_entry(
                    {
                        "type": "autoroute_log",
                        "success": False,
                        "message": f"DSN export failed: {exc}",
                        "stdout": "",
                        "stderr": "",
                    }
                )
                self._render_conversation()
                return

            if not os.path.isfile(dsn_path):
                shutil.rmtree(tmp_dir, ignore_errors=True)
                self._append_entry(
                    {
                        "type": "autoroute_log",
                        "success": False,
                        "message": "DSN export produced no output file.",
                        "stdout": "",
                        "stderr": "",
                    }
                )
                self._render_conversation()
                return

            # ---- 5. Update UI, then start background thread ----
            self.GetMenuBar().Enable(self._menu_autoroute_id, False)
            self._set_status("⏳ Auto-routing in progress…", self._C_WARN)
            self.Layout()

            self._append_entry(
                {
                    "type": "status",
                    "text": "⏳ Auto Route started — running FreeRouting in background…",
                    "color_hex": self._C_WARN_HEX,
                }
            )
            self._render_conversation()

            from ..autorouter import start_freerouting_thread

            def _progress(msg: str) -> None:
                wx.CallAfter(self._set_status, f"⏳ {msg}", self._C_WARN)

            def _routing_done(success: bool, message: str, stdout: str, stderr: str) -> None:
                # Marshal back to main thread for pcbnew import + UI update.
                wx.CallAfter(
                    self._on_autoroute_done,
                    success,
                    message,
                    stdout,
                    stderr,
                    ses_path,
                    tmp_dir,
                    backup_path,
                    board_path,
                )

            start_freerouting_thread(
                dsn_path,
                ses_path,
                on_done=_routing_done,
                on_progress=_progress,
                ignore_nets=ignore_nets,
            )

        def _on_autoroute_done(
            self,
            success: bool,
            message: str,
            stdout: str,
            stderr: str,
            ses_path: str,
            tmp_dir: str,
            backup_path: str = "",
            board_path: str = "",
        ) -> None:
            """Called on the wx main thread after FreeRouting finishes.

            Performs ImportSpecctraSES + Refresh here so that all pcbnew UI
            operations stay on the main thread, preventing the blank-view bug.
            """

            try:
                if success and os.path.isfile(ses_path):
                    # ---- Import SES (main thread — pcbnew call) ----
                    try:
                        import pcbnew as _pcbnew

                        board = _pcbnew.GetBoard()
                        _pcbnew.ImportSpecctraSES(board, ses_path)
                        board.SetModified()
                        file_name = board.GetFileName()
                        if file_name:
                            board.Save(file_name)
                        _pcbnew.Refresh()
                    except Exception as exc:
                        success = False
                        message = f"SES import failed: {exc}"
                        log.error("autoroute: SES import error: %s", exc)
            finally:
                # shutil.rmtree(tmp_dir, ignore_errors=True)
                log.info("autoroute: temp dir preserved at %s", tmp_dir)

            # ---- Restore menu item and status bar ----
            self.GetMenuBar().Enable(self._menu_autoroute_id, True)
            if success:
                self._set_status("✅ Backend ready", self._C_OK)
            else:
                self._set_status("❌ Auto-routing failed", self._C_ERR)
            self.Layout()

            # FreeRouting SMD padstack note
            if success:
                message += (
                    " Note: if traces look sparse on a pure-SMD board, "
                    "FreeRouting may have skipped pads with '(attach off)' padstacks."
                )
                if backup_path:
                    message += f"\nBackup saved to: {backup_path}"

            # ---- Post-route DRC hint ----
            drc_hint = ""
            if success and board_path:
                drc_hint = (
                    "\n\n💡 After routing, run a Design Rule Check to verify the result."
                    ' Use the DRC tool ("Check Board DRC" in the AI panel) to check for violations.'
                )

            # ---- Append collapsible log entry ----
            self._append_entry(
                {
                    "type": "autoroute_log",
                    "success": success,
                    "message": message + drc_hint,
                    "stdout": stdout,
                    "stderr": stderr,
                }
            )
            self._render_conversation()

        def _on_settings(self, event) -> None:
            from .settings_dialog import SettingsDialog

            dlg = SettingsDialog(self, self._settings)
            if dlg.ShowModal() == wx.ID_OK:
                if dlg.apply_to(self._settings):
                    self._settings.save()
            dlg.Destroy()

        # ------------------------------------------------------------------ #
        # Session persistence
        # ------------------------------------------------------------------ #

        def _on_new_session(self, event) -> None:
            """Save the current session (if non-empty) then clear to start a new one."""
            if self._busy:
                wx.MessageBox(
                    "Please wait for the current request to finish.",
                    "Busy",
                    wx.OK | wx.ICON_INFORMATION,
                )
                return

            if not self._start_blank_session(save_first=True):
                return

        def _start_blank_session(self, save_first: bool) -> bool:
            """Save (optionally) then clear everything for a blank session.

            Shared by the New Session button and the "New session" entry in
            the project session picker.  The picker path passes
            ``save_first=False``: its session content is already persisted
            turn-by-turn, and stamping it with the *new* project would rewrite the
            old project's file ownership.
            """
            saved_previous = False
            if save_first:
                err = self._save_session_to_disk()
                if err:
                    wx.MessageBox(
                        f"Could not save session:\n{err}",
                        "Error",
                        wx.OK | wx.ICON_ERROR,
                    )
                    return False
                # The save guard skips empty / sync-only sessions, so
                # "previous session saved" must reflect what actually
                # happened, not just that save_first was requested.
                saved_previous = self._saved_conv_version == self._conv_version

            # Clear conversation and LLM history for the new session.
            self._stream_timer.Stop()
            self._stream_events.clear()
            self._event_gen += 1
            self._turn_had_text = False
            self._stream_delta_chars = 0
            self._conv_entries.clear()
            self._conv_version += 1
            self._pending_ai_text = ""
            self._current_session_file = None
            self._render_conversation(force_scroll_to_bottom=True, replace=True)
            if self._llm_client:
                self._llm_client.reset()

            # Remove current.json so a blank close won't restore the old session.
            from .. import session_store as _sstore

            _sstore.remove_current_link(self._settings.config_dir)

            self._set_status(
                "✅ New session started" + (" (previous session saved)" if saved_previous else ""),
                self._C_OK,
            )
            self.Layout()
            return True

        def _session_has_real_content(self) -> bool:
            """True when the session holds real conversation — user text or
            an AI reply — as opposed to an empty session or a lone auto
            footprint sync turn.  Shared by the save guard, the New Session
            save-first check, and teardown persistence.
            """
            if not self._conv_entries:
                return False
            if self._history_is_sync_only():
                return False
            return True

        def _history_is_sync_only(self) -> bool:
            """True when history is exactly the three messages an auto
            footprint sync leaves behind: the synthetic user preamble, the
            sync tool-call declaration, and its tool result.

            The length check is the primary gate — any other turn count
            means real messages were exchanged (user text, AI reply, or a
            different tool), so the session must save normally.
            """
            from ..llm_client import FRAMEWORK_PREAMBLE

            if self._llm_client is None:
                return False
            h = self._llm_client.get_history()
            if len(h) != 3:
                return False
            # [0] synthetic user preamble
            if h[0].get("role") != "user" or h[0].get("content") != FRAMEWORK_PREAMBLE:
                return False
            # [1] assistant declaring exactly the sync tool call
            if h[1].get("role") != "assistant":
                return False
            tcs = h[1].get("tool_calls") or []
            if len(tcs) != 1:
                return False
            if tcs[0].get("function", {}).get("name") != "sync_footprint_index":
                return False
            # [2] its tool result
            if h[2].get("role") != "tool":
                return False
            return True

        def _save_session_to_disk(self) -> str | None:
            """Write current conv_entries + history to disk and update current.json.

            Sessions are stamped with the currently open KiCad project
            (schema v2), so a session never silently leaks into a different
            project.  The stamp is the project file derived from the record
            this panel last published — not a live probe: at teardown KiCad
            is already exiting and ``pcbnew`` no longer returns a board,
            which would clobber the session's project ownership (issue #108).

            If ``_current_session_file`` is already set the existing file is
            overwritten; otherwise a new timestamped file is created and
            ``_current_session_file`` is updated to track it.

            Returns an error string on failure, None on success.
            """
            from .. import session_store as _sstore

            # No conversation changes since the last successful save — skip
            # the write entirely (and do not touch current.json).  A teardown
            # save on a plain close is then a no-op instead of rewriting the
            # file with a fresh timestamp / project stamp.
            if self._conv_version == self._saved_conv_version:
                return None

            # A session with no real conversation must not be written or
            # repointed — that would orphan a pointless file.  Two shapes
            # are skipped: a completely empty session (nothing was said or
            # done), and one holding only the auto footprint sync's tool
            # turn (checked precisely against history below).  Any real
            # content — a user message, an AI reply, or a non-sync tool
            # call — saves normally.  Every caller (turn end, teardown,
            # New Session) funnels through this single guard.
            if not self._session_has_real_content():
                return None

            if self._current_session_file:
                filename = self._current_session_file
            else:
                ts = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
                filename = f"session_{ts}.json"
                self._current_session_file = filename
            project_stamp = self._session_project_path()
            log.info(
                "save session: file=%s stamp=%r (conv_version=%d saved=%d)",
                filename,
                project_stamp,
                self._conv_version,
                self._saved_conv_version,
            )
            payload = _sstore.make_payload(
                self._conv_entries,
                (
                    _strip_images_from_history(self._llm_client.get_history())
                    if self._llm_client
                    else []
                ),
                project_stamp,
                (self._llm_client.get_enabled_tools() if self._llm_client else []),
            )
            err = _sstore.save_session(self._settings.config_dir, filename, payload)
            if err:
                return err
            _sstore.update_current_link(self._settings.config_dir, filename)
            self._saved_conv_version = self._conv_version
            return None

        def _on_load_session(self, event) -> None:
            from .. import session_store as _sstore

            if self._busy:
                wx.MessageBox(
                    "Please wait for the current request to finish.",
                    "Busy",
                    wx.OK | wx.ICON_INFORMATION,
                )
                return

            files = _sstore.list_loadable_sessions(
                self._settings.config_dir, self._current_project_path()
            )
            if not files:
                wx.MessageBox(
                    "No saved sessions found for the current project.",
                    "Load Session",
                    wx.OK | wx.ICON_INFORMATION,
                )
                return

            # Build display labels
            labels = []
            for f in files:
                d, _ = _sstore.load_session(f)
                if d is None:
                    labels.append(os.path.basename(f))
                    continue
                ts = d.get("timestamp", "")[:19].replace("T", " ")
                title = d.get("title", "")[:50]
                suffix = "" if d.get("project_path") else "  [no project]"
                labels.append(f"{ts}  —  {title}{suffix}")

            dlg = wx.SingleChoiceDialog(
                self,
                "Select a session to restore:",
                "Load Session",
                labels,
            )
            if dlg.ShowModal() != wx.ID_OK:
                dlg.Destroy()
                return
            idx = dlg.GetSelection()
            dlg.Destroy()
            if 0 <= idx < len(files):
                self._restore_session_file(files[idx])

        def _restore_session_file(self, path: str) -> bool:
            """Load a saved session file into the panel and point current.json at it.

            Returns True on success; shows an error dialog and returns False
            when the file cannot be loaded.
            """
            from .. import session_store as _sstore

            data, err = _sstore.load_session(path)
            if data is None:
                wx.MessageBox(f"Could not load session:\n{err}", "Error", wx.OK | wx.ICON_ERROR)
                return False

            # Restore state.  Bump the generation so events still in flight
            # from a previous turn are dropped by the consumer; if a turn was
            # unexpectedly busy, leave it cancelled and clear the UI state.
            self._stream_timer.Stop()
            self._stream_events.clear()
            self._event_gen += 1
            self._turn_had_text = False
            self._stream_delta_chars = 0
            self._pending_ai_text = ""
            self._conv_entries = data.get("conv_entries", [])
            # Loaded content already matches this file on disk: mark it as
            # saved so a plain close (no user edits) does not rewrite it.
            self._saved_conv_version = self._conv_version
            if self._busy:
                self._busy = False
                self._cancel_event = None
                self._toggle_send_stop(busy=False)
            if self._llm_client:
                self._llm_client.set_history(data.get("llm_history", []))
                # Restore the enabled tool set saved with the session; legacy
                # files (no field) initialize empty — same as a fresh session.
                self._llm_client.set_enabled_tools(_sstore.session_enabled_tools(data))
            # Track which file is now active; point current.json at it.
            self._current_session_file = os.path.basename(path)
            _sstore.update_current_link(self._settings.config_dir, self._current_session_file)

            self._render_conversation(force_scroll_to_bottom=True, replace=True)
            self._set_status("✅ Session restored", self._C_OK)
            self.Layout()
            return True

        def _state_path(self) -> str:
            """Canonical project-state file path for this plugin install."""
            return _pstate.state_path(self._settings.config_dir)

        def _current_project_path(self) -> str | None:
            """Absolute ``.kicad_pro`` path from the published record, or None.

            This path has no live probe and no in-memory fallback.  A missing,
            corrupt, ``null`` or otherwise invalid record means "no project"
            for session restore, the Load dialog and the context block.
            Session stamps use :meth:`_session_project_path`, which has its
            own narrow fallback.
            """
            state = _pstate.read_state(self._state_path())
            return _pstate.project_file_path(state)

        def _session_project_path(self) -> str | None:
            """Project stamp for a saved session.

            The canonical state file is authoritative.  Only when it is
            missing or unreadable does the session stamp fall back to the
            record this panel last published — it survives teardown, when
            pcbnew no longer returns a board.
            """
            state = _pstate.read_state(self._state_path())
            if state is not None:
                return _pstate.project_file_path(state)
            return _pstate.project_file_path(self._published)

        def _probe_project(self) -> str | None:
            """Absolute ``.kicad_pro`` path of the open board, or None.

            Write path only: ``pcbnew.GetBoard()`` followed by the upward
            project search.  A failed probe changes no state and triggers no
            write.
            """
            try:
                import pcbnew
            except ImportError:
                return None
            try:
                board = pcbnew.GetBoard()
                if not board:
                    return None
                board_path = board.GetFileName()
                if not board_path:
                    return None
                return find_project_file(os.path.abspath(board_path))
            except Exception:
                log.debug("_probe_project failed", exc_info=True)
                return None

        def _write_project_state(self, project_file: str | None = None) -> dict | None:
            """Scan, validate and atomically publish the open project record.

            Returns the record now in effect, or None when nothing can be
            published (no probe result, vanished project file, failed write).
            The state file is never touched when an invalid record would
            result, nor when the scanned content matches the record already
            on disk (so an idle project does not churn its mtime); a state
            file deleted externally is recreated on the next scan.
            """
            project_file = project_file or self._probe_project()
            if project_file is None:
                return None
            record = _pstate.build_record(project_file)
            if record is None:
                return None
            # Compare with what is actually on disk, not with the in-memory
            # mirror: the state file may have been deleted or replaced
            # externally, in which case this probe recreates it.
            published = _pstate.read_state(self._state_path())
            if published is not None and _same_project_content(record, published):
                self._published = published
                return published
            try:
                written = _pstate.write_state(self._state_path(), record)
            except OSError as exc:
                log.warning("Could not publish project state: %s", exc)
                return None
            if not written:
                return None
            self._published = record
            return record

        def _start_project_watch(self) -> None:
            """Start polling for KiCad project switches (1 s interval).

            The state file was already written by ``_init_llm_client``; the
            watcher only reacts to *later* project changes.  Scanning the
            project tree is throttled to every fifth tick.
            """
            if not self._project_watch_timer:
                return
            self._ticks_until_scan = _PROJECT_SCAN_TICKS if self._published else 0
            log.info("project watch started: published=%r", self._published)
            self._project_watch_timer.Start(_PROJECT_TICK_MS)

        def _on_project_watch_tick(self, event) -> None:
            """Keep the published project record current.

            Every tick probes the open board.  A failed probe changes nothing:
            no scan, no write, no counter movement (the next tick that sees a
            board resumes normally).  When the project changed or the scan
            countdown expired, the project tree is rescanned and the record
            written only if its content differs.  A switch runs the session
            restore flow once.
            """
            if not self.IsShown():
                # Panel dismissed: stay silent.  The tick resumes when the
                # panel is shown again; a switch made while hidden is applied
                # then, within one tick.
                return
            if self._busy:
                log.debug("project watch: busy — skip project poll")
                return
            project = self._probe_project()
            if project is None:
                log.debug("project watch: no project — no scan, no write")
                return
            changed = project != _pstate.project_file_path(self._published)
            self._ticks_until_scan -= 1
            if not (changed or self._ticks_until_scan <= 0):
                return
            record = self._write_project_state(project)
            self._ticks_until_scan = _PROJECT_SCAN_TICKS
            if changed and record is not None:
                log.info("Project switch detected: %r; switching session", project)
                # Keep this panel open and re-run the startup restore flow
                # for the new project: matching current.json is restored in
                # place, otherwise the new project's sessions are offered.
                # Never Destroy() the window — on a top-level wx.Frame that
                # behaves as a forced Close and closed KiCad's windows.
                self._autoload_session(prompt_if_missing=True)
                # Refresh the footprint index for the newly active project so
                # find_footprints_not_in_libraries never reads a stale DB.
                self._request_footprint_sync(project)

        def _prompt_project_session_choice(self, project_path: str | None) -> None:
            """Offer the open project's saved sessions after a skip.

            Invoked when current.json cannot be auto-restored for the open
            project — callers (auto-restore, project switch) check that first.
            Candidates are the sessions stamped with *project_path*; a single
            candidate is restored directly (a one-option dialog adds no
            information), and the user may cancel a multi-candidate picker to
            start blank.
            """
            from .. import session_store as _sstore

            if not project_path:
                return
            candidates = _sstore.list_project_sessions(self._settings.config_dir, project_path)
            log.info("Session picker for %s: %d candidate(s)", project_path, len(candidates))
            if not candidates:
                return
            if len(candidates) == 1:
                self._restore_session_file(candidates[0])
                return

            labels = []
            for f in candidates:
                d, _ = _sstore.load_session(f)
                if d is None:
                    labels.append(os.path.basename(f))
                    continue
                ts = d.get("timestamp", "")[:19].replace("T", " ")
                title = d.get("title", "")[:50]
                labels.append(f"{ts}  —  {title}")

            labels.insert(0, "New session (start blank)")
            dlg = wx.SingleChoiceDialog(
                self,
                "Saved sessions for this project found — restore one?",
                "Restore Session",
                labels,
            )
            if dlg.ShowModal() != wx.ID_OK:
                dlg.Destroy()
                return
            idx = dlg.GetSelection()
            dlg.Destroy()
            if idx == 0:
                self._start_blank_session(save_first=False)
                return
            if 1 <= idx < len(candidates) + 1:
                self._restore_session_file(candidates[idx - 1])

        def _on_clear(self, event) -> None:
            if self._busy:
                wx.MessageBox(
                    "Please wait for the current request to finish.",
                    "Busy",
                    wx.OK | wx.ICON_INFORMATION,
                )
                return
            self._stream_timer.Stop()
            self._stream_events.clear()
            self._event_gen += 1
            self._turn_had_text = False
            self._stream_delta_chars = 0
            self._conv_entries.clear()
            self._conv_version += 1
            self._pending_ai_text = ""
            self._render_conversation(force_scroll_to_bottom=True, replace=True)
            if self._llm_client:
                self._llm_client.reset()

        def _finalise_and_save_on_teardown(self) -> None:
            """Persist the draft + conversation before the panel goes away.

            Bug A: the old code only saved at send / turn-end / stop, so an
            in-flight turn's answer was lost when KiCad closed mid-turn.
            Everything the stream consumer already moved into the draft or
            the archive is finalised and written to disk here.
            """
            # Drain any text chunks the producer already enqueued since the
            # last timer tick — the timer cannot fire between here and
            # Destroy(), so without this fold the saved answer would lose the
            # tail received in the last tick window (Bug A's guarantee).
            gen = self._event_gen
            for evt in list(self._stream_events):
                if evt.get("_gen") != gen:
                    continue
                if evt.get("type") == "text_chunk":
                    self._pending_ai_text += evt.get("content") or ""
                    self._turn_had_text = True
                    self._stream_delta_chars += len(evt.get("content") or "")
            if self._pending_ai_text:
                self._conv_entries.append(
                    make_ai_entry(
                        self._pending_ai_text,
                        datetime.datetime.now().strftime("%H:%M:%S"),
                    )
                )
                self._pending_ai_text = ""
                self._conv_version += 1
            err = self._save_session_to_disk()
            if err:
                log.warning("Could not save session on teardown: %s", err)

        def _on_close(self, event) -> None:
            """Panel close: user X hides; watchdog force-close tears down.

            A user-close is vetoed and the panel hidden, never destroyed:
            AssistantPanel is a top-level wx.Frame, and Destroy() on such a
            frame behaves as a forced close that cascades into closing
            KiCad's own project windows (issue #93).  The same frame and its
            live MCP server are reused on the next reopen, and the suicide
            watchdog ensures the hidden frame never outlives KiCad.  Only
            the force-close path (KiCad itself already gone) tears down.
            """
            self._stop_modal_render_replay()
            if event.CanVeto():
                event.Veto()
                self.Hide()
                return
            # Force-close (suicide watchdog after KiCad exited) — tear down.
            if self._busy and self._cancel_event is not None:
                # An in-flight turn ends with the panel: ask it to stop
                # writing before we tear down.
                self._cancel_event.set()
            self._finalise_and_save_on_teardown()
            self._server_mgr.stop()
            self.Destroy()

        def _on_suicide_check(self, event) -> None:
            """Periodically check if KiCad is gone.

            If the only visible top-level wx windows left are our own plugin
            panels — including any other AssistantPanel instances (a second
            panel must not count as a reason to stay alive) — KiCad's own
            windows are all gone, so close ourselves.  Any non-panel window
            (project manager, editors, dialogs) keeps us alive.
            """
            others = [
                w
                for w in wx.GetTopLevelWindows()
                if not isinstance(w, AssistantPanel) and w.IsShown()
            ]
            if not others:
                self.Close(force=True)

        def _on_destroy(self, event) -> None:
            """Called when the wx window is actually destroyed (e.g. KiCad shutdown)."""
            if event.GetEventObject() is self:
                self._stop_modal_render_replay()
                self._abort_script_requests()
                self._cancel_shell_probe()
                self._search_timer.Stop()
                if self._update_cancel_event is not None:
                    self._update_cancel_event.set()
                if self._update_progress_timer is not None:
                    self._update_progress_timer.Stop()
                    self._update_progress_timer = None
                if self._project_watch_timer is not None:
                    self._project_watch_timer.Stop()
                self._finalise_and_save_on_teardown()
                self._server_mgr.stop()
            event.Skip()

        def _request_footprint_sync(self, project_path: str) -> None:
            """Sync now when the backend is up, else park until it is ready.

            Called from the first-show/auto-load path, which can run before
            the MCP backend has reported ready; the parked project is
            flushed by ``_on_server_started`` once the base URL exists.
            """
            if self._server_mgr.base_url:
                self._start_footprint_sync(project_path)
            else:
                self._fp_sync_pending = project_path

        def _start_footprint_sync(self, project_path: str) -> None:
            """Fire a non-force footprint index sync for the project.

            Fired on project open/switch so the index stays fresh for
            ``find_footprints_not_in_libraries``; now runs through the same
            chat entry as a user message (tool_direct request) instead of a
            private thread, so it shares the busy guard, event stream and
            turn lifecycle.  The call itself is never sent to the LLM — run()
            executes it directly and records the assistant+tool pair in
            history.  The server's sync tool guards against duplicates
            (``already_running``).  Status updates are emitted from the
            tool-call callback in ``_send_request``.
            """
            self._send_request(
                "tool_direct",
                {
                    "name": "sync_footprint_index",
                    "arguments": {"project_path": project_path},
                },
            )

        # ------------------------------------------------------------------ #
        # Auto-load
        # ------------------------------------------------------------------ #

        def _autoload_session(self, prompt_if_missing: bool = False) -> None:
            """Restore the session pointed to by ``current.json`` on startup.

            Project-aware since schema v2: a session is auto-restored only
            when it belongs to the currently open KiCad project.  Legacy v1
            sessions (no project stamp) and sessions saved in other projects
            are skipped; if the open project has sessions of its own, the
            user is asked to pick one.

            Only follows current.json — no glob fallback. This ensures "New
            Session" (which removes current.json) always starts blank.

            When *prompt_if_missing* is set (project-switch paths) a missing
            current.json is *not* treated as "stay blank": the open project's
            saved sessions are offered instead — a New Session in one project
            must not freeze the next project into a blank, unsaved state.

            Runs when the LLM client is initialised — on first panel display, or
            after a manual backend Restart.  Since every turn is persisted as
            it completes (send/reply/stop), the disk snapshot is always the
            newest completed state, and restoring it is lossless.
            """
            from .. import session_store as _sstore

            path = _sstore.resolve_current_session(self._settings.config_dir)
            if path is None:
                if prompt_if_missing:
                    self._prompt_project_session_choice(self._current_project_path())
                return  # No current.json and no sessions dir — blank start.

            data, err = _sstore.load_session(path)
            if data is None:
                log.warning("Auto-load failed: %s (%s)", path, err)
                return

            current_project = self._current_project_path()

            # Legacy v1 sessions and sessions of other projects must not leak
            # into the open project — skip and offer project sessions instead.
            if not _sstore.is_project_session(data, current_project):
                self._prompt_project_session_choice(current_project)
                return

            conv = data.get("conv_entries", [])
            history = data.get("llm_history", [])
            if not conv:
                return

            self._conv_entries = conv
            self._saved_conv_version = self._conv_version
            self._current_session_file = os.path.basename(path)
            if self._llm_client:
                self._llm_client.set_history(history)
                self._llm_client.set_enabled_tools(_sstore.session_enabled_tools(data))
            self._conv_entries.append(
                {
                    "type": "status",
                    "text": "↺ Previous session restored automatically.",
                    "color_hex": self._C_TOOL_HEX,
                }
            )
            # Render once with all content and force scroll to bottom
            self._render_conversation(force_scroll_to_bottom=True, replace=True)

        # ------------------------------------------------------------------ #
        # Rendering helpers
        # ------------------------------------------------------------------ #

        @staticmethod
        def _md_to_html(text: str) -> str:
            """Convert markdown text to HTML.

            Uses the ``markdown`` package when available; otherwise falls back
            to a built-in converter that handles the most common syntax:
            ATX headings, bold/italic/code spans, pipe tables, and unordered lists.
            """
            try:
                import markdown

                return markdown.markdown(text, extensions=["tables", "fenced_code"])
            except ImportError:
                pass

            import html as _h
            import re

            def _inline(s: str) -> str:
                s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
                s = re.sub(r"\*(.+?)\*", r"<i>\1</i>", s)
                s = re.sub(r"`([^`]+)`", r"<tt>\1</tt>", s)
                return s

            lines = text.split("\n")
            out: list[str] = []
            in_list = False
            i = 0

            while i < len(lines):
                line = lines[i]

                # Fenced code block  ``` … ```
                if re.match(r"^```", line):
                    if in_list:
                        out.append("</ul>")
                        in_list = False
                    i += 1
                    code_lines: list[str] = []
                    while i < len(lines) and not re.match(r"^```", lines[i]):
                        code_lines.append(_h.escape(lines[i]))
                        i += 1
                    i += 1  # skip closing ```
                    code_content = "\n".join(code_lines)
                    out.append(
                        '<pre style="font-family:monospace;white-space:pre;'
                        "background:#f4f4f4;padding:8px;border-radius:4px;"
                        'overflow-x:auto;font-size:9pt">' + code_content + "</pre>"
                    )
                    continue

                # Pipe table: header row followed by a separator row  |---|---|
                if (
                    "|" in line
                    and i + 1 < len(lines)
                    and re.match(r"^\s*\|?[\s:|-]+\|", lines[i + 1])
                ):
                    if in_list:
                        out.append("</ul>")
                        in_list = False
                    cells = [c.strip() for c in line.strip().strip("|").split("|")]
                    out.append('<table border="1" cellpadding="4" cellspacing="0"><tr>')
                    for c in cells:
                        out.append(f"<th>{_inline(_h.escape(c))}</th>")
                    out.append("</tr>")
                    i += 2  # skip separator row
                    while i < len(lines) and "|" in lines[i] and lines[i].strip():
                        row_cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                        out.append("<tr>")
                        for c in row_cells:
                            out.append(f"<td>{_inline(_h.escape(c))}</td>")
                        out.append("</tr>")
                        i += 1
                    out.append("</table>")
                    continue

                # ATX headings  # … ######
                hm = re.match(r"^(#{1,6})\s+(.*)", line)
                if hm:
                    if in_list:
                        out.append("</ul>")
                        in_list = False
                    level = len(hm.group(1))
                    out.append(f"<h{level}>{_inline(_h.escape(hm.group(2)))}</h{level}>")
                    i += 1
                    continue

                # Unordered list items  - … or * …
                lm = re.match(r"^\s*[-*]\s+(.*)", line)
                if lm:
                    if not in_list:
                        out.append("<ul>")
                        in_list = True
                    out.append(f"<li>{_inline(_h.escape(lm.group(1)))}</li>")
                    i += 1
                    continue

                if in_list:
                    out.append("</ul>")
                    in_list = False

                if not line.strip():
                    out.append("<p>")
                else:
                    out.append(_inline(_h.escape(line)) + "<br>")
                i += 1

            if in_list:
                out.append("</ul>")

            return "".join(out)

        def _setup_script_channel(self) -> bool:
            """Register the ``kcaa`` script message handler for async replies.

            ``AddScriptMessageHandler`` needs wxWidgets 3.1.5 and
            ``RunScriptAsync`` 3.1.6; the old webkit1 backend has neither.
            Returns False so find and render dispatch fall back to the
            synchronous, modal-guarded ``RunScript``.
            """
            event_type = getattr(_wx_html2, "EVT_WEBVIEW_SCRIPT_MESSAGE_RECEIVED", None)
            add_handler = getattr(self._conv_view, "AddScriptMessageHandler", None)
            if event_type is None or add_handler is None:
                log.warning("script: script message handler unavailable; using sync fallbacks")
                return False
            try:
                if not add_handler("kcaa"):
                    log.warning(
                        "script: AddScriptMessageHandler('kcaa') rejected; using sync fallbacks"
                    )
                    return False
                self.Bind(event_type, self._on_script_message, self._conv_view)
            except Exception as e:
                log.warning("script: async setup failed, using sync fallbacks: %s", e)
                return False
            return True

        def _log_script_channel(self, *, retried: bool) -> None:
            """Log the script-message channel state (initial attempt vs retry)."""
            log.info(
                "script: channel async_ok=%s run_script_async=%s script_messages=%s retried=%s",
                self._script_channel_ok,
                hasattr(self._conv_view, "RunScriptAsync"),
                getattr(_wx_html2, "EVT_WEBVIEW_SCRIPT_MESSAGE_RECEIVED", None) is not None,
                retried,
            )

        def _retry_script_channel(self) -> None:
            """Register the script message channel again once the page loaded.

            On GTK ``AddScriptMessageHandler`` needs the native view, which
            may not exist while the panel is being built; the first attempt
            then fails permanently, silently disabling both search-async and
            render-async.  EVT_WEBVIEW_LOADED is the first point where the
            view is guaranteed to exist, so a single retry runs there.
            """
            if self._script_channel_ok or not self._use_webview:
                return
            self._script_channel_ok = self._setup_script_channel()
            self._log_script_channel(retried=True)

        def _on_webview_loaded(self, event) -> None:
            """Called when the shell HTML has finished loading.

            This fires exactly once at startup (and once after each shell
            reload on WebView error recovery).  It transitions the shell
            state and triggers the first conversation render.
            """
            log.info("render: webview loaded event")
            log.debug(
                "_on_webview_loaded: shell ready (render_pending=%s, entries=%d)",
                self._render_pending,
                len(self._conv_entries),
            )
            self._page_loading = False
            self._shell_retry_count = 0
            self._page_watchdog.Stop()

            # The view exists now: retry a channel registration that failed
            # while the panel was still being built (GTK needs the native
            # view), then arm the readiness probe.  The probe retries on its
            # own from here (see _schedule_shell_probe); this event is not
            # raised on every WebView2 version.
            self._retry_script_channel()
            self._shell_probe_attempts = 0
            self._shell_probe_timeouts = 0
            self._schedule_shell_probe(_SHELL_PROBE_FIRST_DELAY_MS)

        def _on_webview_error(self, event) -> None:
            """Handle WebView errors by reloading the shell.

            Since the shell is the only thing loaded via SetPage, an error
            means the shell failed to load.  We reset state and retry.
            """
            description = ""
            try:
                description = event.GetString()
            except Exception as e:
                log.debug("WebView error description not available: %s", e)
            log.warning("WebView error: %s — reloading shell", description)
            self._page_loading = False
            self._set_shell_loaded(False, "webview-error")
            self._abort_script_requests()
            self._cancel_shell_probe()
            self._shell_probe_attempts = 0
            self._shell_probe_timeouts = 0
            self._stream_wrapper_visible = False
            self._page_watchdog.Stop()
            self._append_entry(
                {
                    "type": "status",
                    "text": f"⚠ WebView error: {description}. Retrying…",
                    "color_hex": self._C_WARN_HEX,
                }
            )
            self._render_pending = False
            wx.CallAfter(self._load_shell, "webview-error-reload")

        def _schedule_shell_probe(self, delay_ms: int | None = None) -> None:
            """Arm the next readiness probe (idempotent, bounded).

            Called from EVT_WEBVIEW_LOADED, from every probe timeout and from
            a render that found the shell not loaded.  The retries stop at
            ``_SHELL_PROBE_MAX_ATTEMPTS``; the last timeout logs one error so
            a dead channel is visible instead of a silently blank panel.
            """
            if not self._use_webview or self._shell_loaded:
                return
            timer = self._shell_probe_timer
            if self._shell_probe_attempts >= _SHELL_PROBE_MAX_ATTEMPTS:
                # Budget spent: keep exactly one probe per idle window instead
                # of re-arming on every modal tick.
                if timer is not None and not timer.IsRunning():
                    timer.Start(_SHELL_PROBE_IDLE_RESET_MS, oneShot=True)
                log.debug(
                    "render: shell probe budget exhausted (%d/%d) — next attempt in %d ms",
                    self._shell_probe_attempts,
                    _SHELL_PROBE_MAX_ATTEMPTS,
                    _SHELL_PROBE_IDLE_RESET_MS,
                )
                return
            if delay_ms is None:
                # Back off with the attempt count, whether the previous probe
                # timed out or answered "not ready yet".
                index = max(0, min(self._shell_probe_attempts - 1, len(_SHELL_PROBE_RETRY_MS) - 1))
                delay_ms = _SHELL_PROBE_RETRY_MS[index]
            if timer is not None and not timer.IsRunning():
                timer.Start(delay_ms, oneShot=True)

        def _cancel_shell_probe(self) -> None:
            """Disarm a pending readiness probe (shell confirmed or reloading)."""
            timer = self._shell_probe_timer
            if timer is not None:
                timer.Stop()

        def _on_shell_probe_tick(self, event=None) -> None:
            """Fire the armed readiness probe."""
            if self._shell_loaded:
                self._cancel_shell_probe()
                return
            self._request_shell_probe()

        def _request_shell_probe(self) -> None:
            """Ask the shell, asynchronously, whether its JS API is ready.

            This is the only readiness probe: EVT_WEBVIEW_LOADED plus its
            reply decide ``_shell_loaded`` (the old synchronous probe chain is
            gone, issue #342).  The script is read-only and returns a JSON
            string, so the async and sync-fallback paths carry the same
            information.
            """
            if not self._use_webview or self._shell_loaded:
                return
            if any(
                request.label == _SCRIPT_LABEL_SHELL for request in self._script_requests.values()
            ):
                # One probe in flight at a time: re-requesting it on every
                # modal tick would burn the budget in dispatches nobody waits
                # for, and two replies could each trigger a render.
                log.debug("render: shell probe already in flight — not re-probing")
                return
            if self._shell_probe_attempts >= _SHELL_PROBE_MAX_ATTEMPTS:
                idle_s = time.monotonic() - self._shell_probe_last_ts
                if idle_s < _SHELL_PROBE_IDLE_RESET_S:
                    # Quiet period: renders stay deferred and exactly one
                    # probe is retried per idle window (see _schedule_shell_probe).
                    log.debug(
                        "render: shell probe skipped — %.1f s of the quiet period left",
                        _SHELL_PROBE_IDLE_RESET_S - idle_s,
                    )
                    self._render_pending = True
                    self._schedule_shell_probe()
                    return
                log.info(
                    "render: shell probe quiet period elapsed (%.0f s) — new attempt budget",
                    idle_s,
                )
                self._shell_probe_attempts = 0
                self._shell_probe_timeouts = 0
            # A dialog owning the loop forbids the synchronous fallback.
            if self._blocking_dialog() is not None:
                self._render_pending = True
                self._schedule_modal_render_replay()
                log.info("render: shell probe deferred — modal dialog open")
                return
            js = (
                "JSON.stringify({conv: !!document.getElementById('conversation'), "
                "js: typeof _updateConversation === 'function', "
                "font: getComputedStyle(document.body).fontFamily})"
            )
            if not self._dispatch_render(
                js,
                kind=_SCRIPT_KIND_PROBE,
                label=_SCRIPT_LABEL_SHELL,
                expression=True,
            ):
                log.debug("render: shell probe not dispatched — retry scheduled")
                self._render_pending = True
                self._schedule_shell_probe()
                return
            self._shell_probe_attempts += 1
            self._shell_probe_last_ts = time.monotonic()
            log.debug(
                "render: shell probe dispatched (attempt %d/%d)",
                self._shell_probe_attempts,
                _SHELL_PROBE_MAX_ATTEMPTS,
            )

        @staticmethod
        def _probe_state(result: object) -> dict | None:
            """Interpret a probe result from either dispatch path.

            The async path delivers the JSON string produced by the probe
            script; the synchronous fallback delivers ``RunScript``'s string.
            Older pages answered with a bare ``loaded``/``ok`` token.
            """
            if isinstance(result, dict):
                return result
            if not isinstance(result, str):
                return None
            text = result.strip()
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                return parsed
            if text in ("loaded", "ok"):
                return {"conv": True, "js": True, "font": None}
            return None

        def _on_shell_probe_reply(
            self, request: _PendingScript, ok: bool, result: object, error: object
        ) -> None:
            """Decide shell readiness from a probe reply, then render."""
            if request.generation != self._page_generation:
                log.debug(
                    "render: stale shell probe reply dropped (gen=%d current=%d, seq=%d)",
                    request.generation,
                    self._page_generation,
                    request.seq,
                )
                return
            # Any answer means the channel is alive: only unanswered probes
            # count as consecutive timeouts.
            self._shell_probe_timeouts = 0
            state = self._probe_state(result) if ok else None
            if state is not None and state.get("conv") and state.get("js"):
                self._set_shell_loaded(True, "probe-ok")
                self._page_loading = False
                self._shell_probe_attempts = 0
                log.info("render: shell probe ok (font=%r)", state.get("font"))
            else:
                log.warning(
                    "render: shell probe not ready (ok=%s, result=%r, error=%r)",
                    ok,
                    result,
                    error,
                )
                # The page may still be executing its scripts: retry within
                # the same bounded budget instead of stalling for good.
                self._schedule_shell_probe()

            # Trigger render if there is content or pending
            if self._render_pending or self._conv_entries:
                self._render_pending = False
                self._update_conversation(True)

        # ------------------------------------------------------------------ #
        # WebView rendering: SetPage-once architecture
        # ------------------------------------------------------------------ #
        # The shell HTML (CSS + JS framework + empty containers) is loaded
        # exactly once via SetPage.  All subsequent UI updates go through
        # async script calls to JS functions defined in the shell.  This
        # eliminates the Windows WebView2 deadlock caused by repeated SetPage
        # calls triggering nested message-pump re-entrancy.
        # ------------------------------------------------------------------ #

        def _prepare_entries_for_js(self) -> list[dict]:
            """Serialize _conv_entries for JavaScript consumption.

            - AI text: render markdown to HTML
            - Tool calls: truncate args/result for display
            - User text / status: kept as-is (JS will escape)
            """
            result = []
            for entry in self._conv_entries:
                e = dict(entry)  # shallow copy — don't mutate originals
                if e["type"] == "ai":
                    e["text"] = self._md_to_html(e.get("text", ""))
                elif e["type"] == "autoroute_log":
                    raw_out = (e.get("stdout") or "").strip()
                    raw_err = (e.get("stderr") or "").strip()
                    combined = "\n".join(
                        filter(
                            None,
                            [
                                raw_out,
                                ("--- stderr ---\n" + raw_err) if raw_err else "",
                            ],
                        )
                    )
                    e["output"] = combined or "(no output)"
                result.append(e)
            return result

        def _prepare_single_entry(self, entry: dict) -> dict:
            """Prepare a single entry for JavaScript consumption."""
            e = dict(entry)
            if e["type"] == "ai":
                e["text"] = self._md_to_html(e.get("text", ""))
            elif e["type"] == "autoroute_log":
                raw_out = (e.get("stdout") or "").strip()
                raw_err = (e.get("stderr") or "").strip()
                combined = "\n".join(
                    filter(
                        None,
                        [
                            raw_out,
                            ("--- stderr ---\n" + raw_err) if raw_err else "",
                        ],
                    )
                )
                e["output"] = combined or "(no output)"
            return e

        def _update_conversation(
            self,
            force_scroll_to_bottom: bool = False,
            replace: bool = False,
            follow: bool = False,
        ) -> None:
            """Full conversation update via the async dispatcher (WebView path).

            Serializes all entries as JSON and calls _updateConversation()
            in the shell.  Locking/deferral is handled by _dispatch_render;
            the result is applied by _on_render_reply.

            ``replace`` marks a wholesale conversation swap (session load /
            restore / clear): the shell must not carry over the previous
            document's scroll offset or expanded tool rows.  ``follow`` asks
            the shell to stick to the bottom only when the reader was already
            there; ``force_scroll_to_bottom`` wins over it.
            """
            if not self._use_webview:
                return

            import json as _json

            js_entries = self._prepare_entries_for_js()
            if force_scroll_to_bottom:
                scroll = '"bottom"'
            elif follow:
                scroll = '"follow"'
            else:
                scroll = '"none"'
            replace_arg = "true" if replace else "false"
            # Double json.dumps: inner produces JSON string, outer escapes it
            # for safe embedding inside a JS function call argument.
            js = (
                f"_updateConversation({_json.dumps(_json.dumps(js_entries))}, "
                f"{scroll}, {replace_arg})"
            )
            log.debug(
                "_updateConversation: %d entries, scroll=%s, replace=%s, js_size=%d",
                len(js_entries),
                scroll,
                replace_arg,
                len(js),
            )

            # Expression mode: the shell returns 'ok:<n>' / 'error:<why>' and
            # _on_render_reply inspects it (error logging, find re-apply).
            if not self._dispatch_render(
                js,
                force_scroll_to_bottom=force_scroll_to_bottom,
                replace=replace,
                follow=follow,
                label=_SCRIPT_LABEL_REBUILD,
                restore_search=True,
                expression=True,
            ):
                log.debug("_updateConversation deferred (pending rebuild scheduled)")

        def _process_pending_render(self) -> None:
            """Process any pending render after _js_running is reset.

            The flags stored when the request was deferred are replayed;
            the call that releases the lock does not own them.
            """
            if not self._render_pending:
                # A successful render supersedes anything deferred behind a
                # modal dialog, so the replay poll has nothing left to do --
                # unless a search replay is still waiting on the same timer.
                log.debug(
                    "render: replay skipped — nothing pending (running=%s pending=%s)",
                    self._js_running,
                    self._render_pending,
                )
                if not self._search_pending:
                    self._stop_modal_render_replay()
                return
            log.debug(
                "render: replaying pending render (running=%s pending=%s force=%s replace=%s follow=%s)",
                self._js_running,
                self._render_pending,
                self._pending_force_scroll_to_bottom,
                self._pending_replace,
                self._pending_follow,
            )
            self._render_pending = False
            wx.CallAfter(
                self._update_conversation,
                self._pending_force_scroll_to_bottom,
                self._pending_replace,
                self._pending_follow,
            )

        # ------------------------------------------------------------------ #
        # Modal-dialog render guard (issue #339)
        # ------------------------------------------------------------------ #
        # RunScript pumps the wx event loop (YieldFor).  While a KiCad modal
        # or quasi-modal dialog owns a nested loop, that pump runs inside the
        # dialog's loop and WebKit's JS-context creation aborts GTK.  The
        # wx.CallAfter replay above would land in the same nested loop, so a
        # render deferred for this reason waits on a low-frequency timer that
        # checks the dialog has closed before replaying through the normal
        # render path.

        def _blocking_dialog(self) -> Any | None:
            """Top-level window whose nested modal loop forbids RunScript."""
            return _render_blocking_window(
                wx.GetTopLevelWindows(),
                lambda window: isinstance(window, AssistantPanel),
            )

        def _schedule_modal_render_replay(self) -> None:
            """Arm the replay poll (idempotent)."""
            timer = self._modal_render_timer
            if timer is not None and not timer.IsRunning():
                timer.Start(_MODAL_RENDER_POLL_MS)

        def _stop_modal_render_replay(self) -> None:
            """Stop the replay poll; harmless when it is already stopped."""
            timer = self._modal_render_timer
            if timer is not None:
                timer.Stop()

        def _defer_search(self, kind: str) -> None:
            """Defer a find action until the modal dialog closes (no JS now)."""
            self._search_pending = True
            self._search_pending_kind = kind
            self._schedule_modal_render_replay()
            log.debug(
                "search: deferred while modal dialog open (kind=%s, query_len=%d)",
                kind,
                len(self._search_query),
            )

        def _replay_pending_search(self) -> None:
            """Execute the deferred find action exactly once after the dialog closes."""
            if not self._search_pending or self._blocking_dialog() is not None:
                return
            kind = self._search_pending_kind or "search"
            log.debug(
                "search: replay after dialog (kind=%s, query_len=%d)",
                kind,
                len(self._search_query),
            )
            if not self._use_webview:
                self._search_pending = False
                self._search_pending_kind = ""
                return
            seq = self._next_search_seq()
            if kind == "next":
                js = f"_findNext({seq})"
            elif kind == "prev":
                js = f"_findPrev({seq})"
            elif kind == "clear" or not self._search_query:
                js = f"_clearFind({seq})"
            else:
                js = f"_findTextAndJump({json.dumps(self._search_query)}, {seq})"
            if self._execute_find(js, seq) == _SEARCH_DEFERRED:
                # Still blocked: keep the intent for the next timer tick.
                self._schedule_modal_render_replay()
                return
            self._search_pending = False
            self._search_pending_kind = ""

        def _on_modal_render_tick(self, event) -> None:
            """Replay deferred render and search work once the dialog closes."""
            if self._blocking_dialog() is not None:
                return  # Still blocked; check again on the next tick.
            self._stop_modal_render_replay()
            if not self._shell_loaded:
                # The shell probe never reached the page (it was deferred by
                # the dialog, or the shell was reloaded since): readiness is
                # what unblocks the pending render, so ask again now.
                self._request_shell_probe()
            if self._render_pending:
                log.info("chat: render replayed after modal closed")
                self._process_pending_render()
            self._replay_pending_search()
            if not self._render_pending and not self._search_pending:
                self._stop_modal_render_replay()

        # ------------------------------------------------------------------ #
        # Render protocol: single async dispatch funnel
        # ------------------------------------------------------------------ #
        # Every render/probe script goes through _dispatch_render, which owns
        # the _js_running / _render_pending bookkeeping and the pending reply
        # table.  The script leaves through RunScriptAsync and its result
        # returns as a "kcaa" exec message, so nothing here ever pumps the wx
        # event loop (issue #339).  The lock is held from dispatch until the
        # reply or timeout, so render scripts cannot interleave; callers get
        # their result through _on_render_reply, never from a return value.

        def _next_script_seq(self) -> int:
            """Issue the next dispatch sequence number; the reply carries it."""
            self._script_seq += 1
            return self._script_seq

        def _dispatch_render(
            self,
            js: str,
            *,
            retry_on_failure: bool = False,
            force_scroll_to_bottom: bool = False,
            replace: bool = False,
            follow: bool = False,
            kind: str = _SCRIPT_KIND_RENDER,
            label: str = "",
            restore_search: bool = False,
            expression: bool = False,
            supersedable: bool = False,
        ) -> bool:
            """Dispatch one render/probe script; the only render dispatch point.

            Returns True when the script was dispatched (async) or executed
            (sync fallback), False when it was deferred.

            Async path: assigns a sequence number, records the request (its
            own render flags included) and hands the wrapped script to
            RunScriptAsync; the lock stays held until the reply or timeout.

            ``expression=True`` evaluates ``js`` as an expression so the reply
            carries its value; without it the script runs as a statement
            block and the reply carries ``result: null``.

            A deferred render sets _render_pending and stores its own flags
            for the replay.  ``supersedable=True`` marks a script whose next
            dispatch carries the same (complete) content — the incremental
            stream update: when the lock is busy it is skipped silently
            instead of scheduling a full rebuild.  A deferred probe is
            dropped without side effects: probes are observations and must
            never schedule a rebuild, take the render lock or overwrite a
            deferred render's flags.  Probes still honour the dialog gate,
            which is what keeps the sync fallback from pumping a nested loop
            (issue #339).

            Sync fallback: without the script-message channel nothing would
            deliver a reply, so the script runs once through RunScript and
            its result is applied immediately.
            """
            if not self._use_webview:
                return False
            if kind == _SCRIPT_KIND_PROBE:
                if self._blocking_dialog() is not None:
                    log.debug("script: probe deferred — modal dialog open (label=%s)", label)
                    return False
                if self._js_running and not self._script_channel_available():
                    # The sync fallback would run RunScript while a render is
                    # in flight, pumping the loop mid-render (issue #339).
                    log.debug(
                        "script: probe deferred — sync fallback during an in-flight render "
                        "(label=%s)",
                        label,
                    )
                    return False
            else:
                if not self._shell_loaded:
                    self._render_pending = True
                    # Never leave the replay armed with nothing to unblock it:
                    # the probe is what confirms the shell.
                    self._schedule_shell_probe()
                    log.debug("render: deferred — shell not loaded (label=%s)", label)
                    return False
                if not self._try_acquire_render_lock(defer_on_busy=not supersedable):
                    if supersedable:
                        log.debug(
                            "render: superseded while a script is in flight (label=%s)", label
                        )
                        return False
                    # The deferred request owns these flags; capture them now.
                    self._pending_force_scroll_to_bottom = force_scroll_to_bottom
                    self._pending_replace = replace
                    self._pending_follow = follow
                    return False

            seq = self._next_script_seq()
            request = _PendingScript(
                seq=seq,
                kind=kind,
                label=label,
                js_len=len(js),
                deadline=time.monotonic() + _SCRIPT_TIMEOUT_MS / 1000.0,
                retry_on_failure=retry_on_failure,
                force_scroll_to_bottom=force_scroll_to_bottom,
                replace=replace,
                follow=follow,
                restore_search=restore_search,
                generation=self._page_generation,
            )
            self._script_requests[seq] = request

            if self._script_channel_available():
                try:
                    self._conv_view.RunScriptAsync(_wrap_script(seq, js, expression=expression))
                except Exception as e:
                    log.warning(
                        "script: RunScriptAsync failed (label=%s, seq=%d, len=%d): %s",
                        label,
                        seq,
                        len(js),
                        e,
                    )
                    self._complete_script(request, False, None, str(e))
                    return False
                self._start_script_sweep()
                log.debug(
                    "script: dispatched seq=%d kind=%s label=%s len=%d",
                    seq,
                    kind,
                    label,
                    len(js),
                )
                return True

            try:
                ok, result = self._conv_view.RunScript(js)
            except Exception as e:
                log.warning(
                    "script: sync fallback failed (label=%s, seq=%d, len=%d): %s",
                    label,
                    seq,
                    len(js),
                    e,
                )
                ok, result = False, None
            self._complete_script(request, bool(ok), result, None)
            return True

        def _complete_script(
            self, request: _PendingScript, ok: bool, result: object, error: object
        ) -> None:
            """Apply one script outcome (reply, failed dispatch or sync run)."""
            self._script_requests.pop(request.seq, None)
            if not self._script_requests:
                self._stop_script_sweep()
            if request.kind == _SCRIPT_KIND_PROBE:
                # A probe never held the lock, so it cannot free a pending
                # render either; it must not touch render bookkeeping.
                # A missing ``result`` (older wrapper/page) is None, not an
                # error: only ``ok`` decides.
                self._on_probe_reply(request, ok, result, error)
                return
            # Release before applying: a reply may dispatch the next script
            # (a render, or the find re-apply), and that dispatch must find
            # the lock free.
            self._js_running = False
            self._on_render_reply(request, ok, result, error)
            self._process_pending_render()

        def _on_render_reply(
            self, request: _PendingScript, ok: bool, result: object, error: object
        ) -> None:
            """Apply a render result; the dispatch callers get no return value."""
            if not ok:
                log.warning(
                    "render: %s failed (seq=%d, len=%d): %s",
                    request.label or "script",
                    request.seq,
                    request.js_len,
                    error if error is not None else result,
                )
                if request.label in (
                    _SCRIPT_LABEL_STREAM_UPDATE,
                    _SCRIPT_LABEL_WRAPPER_HIDE,
                ):
                    # The display never happened / the wrapper may still be
                    # visible: let the next stream flush re-assert it.
                    self._stream_wrapper_visible = False
                if request.retry_on_failure:
                    self._render_pending = True
                    self._apply_pending_flags(request)
                return

            if request.label in (_SCRIPT_LABEL_REBUILD, _SCRIPT_LABEL_APPEND):
                self._stream_wrapper_visible = False
            elif request.label == _SCRIPT_LABEL_STREAM_UPDATE:
                # _updateStream displays the wrapper as part of the same
                # script, so the display is now handled.
                self._stream_wrapper_visible = True
            result_str = "" if result is None else str(result)
            if result_str.startswith("error:"):
                log.error(
                    "render: %s JS error: %s (seq=%d, len=%d)",
                    request.label,
                    result_str,
                    request.seq,
                    request.js_len,
                )
                return
            log.debug(
                "render: %s ok (seq=%d, len=%d, result=%r)",
                request.label,
                request.seq,
                request.js_len,
                result,
            )
            if request.restore_search:
                self._restore_search_after_render()

        def _on_probe_reply(
            self, request: _PendingScript, ok: bool, result: object, error: object
        ) -> None:
            """Apply a probe result; probes never touch render bookkeeping."""
            if request.label == _SCRIPT_LABEL_SHELL:
                self._on_shell_probe_reply(request, ok, result, error)
                return
            if not ok:
                log.debug("diag: probe failed (label=%s): %s", request.label, error)
                return
            log.info("diag: ui state %s", result)

        def _apply_pending_flags(self, request: _PendingScript) -> None:
            """Adopt a failed request's own render flags for the replay."""
            self._pending_force_scroll_to_bottom = request.force_scroll_to_bottom
            self._pending_replace = request.replace
            self._pending_follow = request.follow

        # ------------------------------------------------------------------ #
        # Script timeout sweep: fail requests the channel never answered
        # ------------------------------------------------------------------ #

        def _start_script_sweep(self) -> None:
            """Arm the timeout sweep (idempotent)."""
            timer = self._script_timeout_timer
            if timer is not None and not timer.IsRunning():
                timer.Start(_SCRIPT_SWEEP_MS)

        def _stop_script_sweep(self) -> None:
            """Stop the timeout sweep; harmless when it is already stopped."""
            timer = self._script_timeout_timer
            if timer is not None:
                timer.Stop()

        def _on_script_sweep(self, event=None) -> None:
            """Fail requests past their deadline and stop when none remain.

            A timed-out script is never re-sent: the pending rebuild plus the
            existing replay path covers it.
            """
            if not self._script_requests:
                self._stop_script_sweep()
                return
            now = time.monotonic()
            expired = [
                request for request in self._script_requests.values() if request.deadline <= now
            ]
            for request in expired:
                self._script_requests.pop(request.seq, None)
                if request.kind != _SCRIPT_KIND_RENDER:
                    # A probe owns no lock and no replay flags, but a lost
                    # readiness probe must not stall the panel.
                    self._on_probe_timeout(request)
                    continue
                log.warning(
                    "render: async script timeout after %d ms (seq=%d, len=%d)",
                    _SCRIPT_TIMEOUT_MS,
                    request.seq,
                    request.js_len,
                )
                self._js_running = False
                self._render_pending = True
                self._apply_pending_flags(request)
                self._process_pending_render()
            if not self._script_requests:
                self._stop_script_sweep()

        def _on_probe_timeout(self, request: _PendingScript) -> None:
            """Handle a probe the channel never answered.

            The shell probe retries with backoff inside a bounded budget and
            reports an unresponsive channel once; no automatic switch to the
            synchronous path happens (that would resurrect the issue #339
            abort).
            """
            if request.label != _SCRIPT_LABEL_SHELL:
                log.warning(
                    "probe: script timeout after %d ms (label=%s, seq=%d, len=%d)",
                    _SCRIPT_TIMEOUT_MS,
                    request.label,
                    request.seq,
                    request.js_len,
                )
                return
            if request.generation != self._page_generation:
                log.debug(
                    "render: stale shell probe timeout dropped (gen=%d current=%d)",
                    request.generation,
                    self._page_generation,
                )
                return
            self._shell_probe_timeouts += 1
            log.warning(
                "probe: script timeout after %d ms (attempt %d/%d, seq=%d, len=%d)",
                _SCRIPT_TIMEOUT_MS,
                self._shell_probe_attempts,
                _SHELL_PROBE_MAX_ATTEMPTS,
                request.seq,
                request.js_len,
            )
            if self._shell_probe_attempts >= _SHELL_PROBE_MAX_ATTEMPTS:
                # Only once, and only after the whole budget is spent: two
                # attempts are still pending before this point.
                log.error(
                    "render: script channel unresponsive — %d shell probe(s) timed out; "
                    "renders stay deferred, a fresh probe budget starts after %d s",
                    self._shell_probe_timeouts,
                    int(_SHELL_PROBE_IDLE_RESET_S),
                )
            self._render_pending = True
            self._schedule_shell_probe()

        def _abort_script_requests(self) -> None:
            """Drop every in-flight request, stop the sweep and free the lock."""
            if self._script_requests:
                log.debug("script: dropping %d in-flight request(s)", len(self._script_requests))
            self._script_requests.clear()
            self._stop_script_sweep()
            self._js_running = False

        # ------------------------------------------------------------------ #
        # Render lock helpers: encapsulate sync state management
        # ------------------------------------------------------------------ #
        def _try_acquire_render_lock(self, defer_on_busy: bool = True) -> bool:
            """Try to acquire the render lock. Returns True if acquired.

            If acquisition fails (another script in flight, or a modal dialog
            owning the event loop) sets _render_pending so the render is
            replayed later; ``defer_on_busy=False`` marks a supersedable
            request, whose next dispatch carries the same content, so a busy
            lock drops it instead of scheduling a rebuild.  Shell readiness is
            the caller's gate: only renders wait for _shell_loaded, never the
            shell probe (which runs before the shell is confirmed).  The lock
            is released by the exec reply or the timeout sweep, never right
            after dispatch.
            """
            if self._js_running:
                if not defer_on_busy:
                    log.debug(
                        "render: supersedable script skipped — script in flight (running=%s)",
                        self._js_running,
                    )
                    return False
                self._render_pending = True
                log.debug(
                    "render: deferred — script in flight (running=%s pending=%s)",
                    self._js_running,
                    self._render_pending,
                )
                return False

            if self._blocking_dialog() is not None:
                # A sync fallback would pump the dialog's nested event loop
                # and abort GTK/WebKit (issue #339).  Defer; the replay timer
                # re-runs the normal render path once the dialog is gone.
                self._render_pending = True
                self._schedule_modal_render_replay()
                log.debug(
                    "render: deferred — modal dialog open (running=%s pending=%s)",
                    self._js_running,
                    self._render_pending,
                )
                return False

            self._render_pending = False  # this dispatch supersedes any replay
            self._js_running = True
            return True

        def _append_entry_js(
            self,
            entry: dict,
            force_scroll_to_bottom: bool = False,
            follow: bool = False,
        ) -> None:
            """Append a single entry via JS _appendEntry (WebView path)."""
            import json as _json

            prepared = self._prepare_single_entry(entry)
            if force_scroll_to_bottom:
                scroll = '"bottom"'
            elif follow:
                scroll = '"follow"'
            else:
                scroll = '"none"'
            js = f"_appendEntry({_json.dumps(_json.dumps(prepared))}, {scroll})"
            text = entry.get("text") or ""
            log.debug(
                "_appendEntry: type=%s, text_len=%d, tail=%r, scroll=%s",
                entry.get("type"),
                len(text),
                text[-80:],
                scroll,
            )

            # Expression mode: _appendEntry returns 'ok:<type>' / 'error:<why>'.
            if not self._dispatch_render(
                js,
                force_scroll_to_bottom=force_scroll_to_bottom,
                retry_on_failure=True,
                follow=follow,
                label=_SCRIPT_LABEL_APPEND,
                restore_search=True,
                expression=True,
            ):
                # Deferred (lock busy / shell not loaded): the acquire already
                # recorded a pending full rebuild that will replay this entry.
                log.warning(
                    "chat: append_entry_js deferred (type=%s, text_len=%d) — pending rebuild scheduled",
                    entry.get("type"),
                    len(text),
                )

        def _conversation_render_pending_or_in_flight(self) -> bool:
            """True when a full conversation render will rewrite the wrapper.

            Both ``_updateConversation`` and ``_appendEntry`` hide the stream
            wrapper and clear ``#pending-ai-text`` in JS, and every pending
            replay is one of those.  A separate hide script would only defer
            behind that render and schedule a redundant rebuild of it.
            """
            if self._render_pending:
                return True
            return any(
                request.label in (_SCRIPT_LABEL_REBUILD, _SCRIPT_LABEL_APPEND)
                for request in self._script_requests.values()
            )

        def _hide_stream_wrapper(self) -> None:
            """Hide the stream-wrapper table and clear pending text."""
            if not self._shell_loaded or not self._stream_wrapper_visible:
                return  # No-op

            if self._conversation_render_pending_or_in_flight():
                # The in-flight/pending render hides the wrapper itself; fold
                # the hide into it instead of deferring behind it (issue #342
                # note 1).  This is not a supersedable drop: a hide with no
                # following render (the cancel path) still dispatches below.
                self._stream_wrapper_visible = False
                log.debug("render: stream wrapper hide folded into the pending render")
                return

            if self._dispatch_render(
                "var w=document.getElementById('stream-wrapper');"
                "if(w)w.style.display='none';"
                "document.getElementById('pending-ai-text').innerHTML='';",
                label=_SCRIPT_LABEL_WRAPPER_HIDE,
            ):
                self._stream_wrapper_visible = False

        def _render_conversation(
            self,
            force_scroll_to_bottom: bool = False,
            replace: bool = False,
            follow: bool = False,
        ) -> None:
            """Re-render the conversation.  Routes to WebView or HtmlWindow path.

            ``replace`` is set when the entries come from a different
            conversation (session load / restore / clear): the view starts
            fresh instead of inheriting the previous document's position and
            expanded tool rows.  ``follow`` asks the WebView path to stick to
            the bottom only when the reader was already there; the HtmlWindow
            fallback ignores it and keeps its legacy parked-at-bottom
            behaviour.
            """
            if self._use_webview:
                # Note: _page_loading is handled by the shell load completion events
                # which will trigger pending renders when done
                if self._page_loading:
                    self._render_pending = True
                    self._pending_force_scroll_to_bottom = force_scroll_to_bottom
                    self._pending_replace = replace
                    self._pending_follow = follow
                    return  # Let the page load complete and handle it

                # Delegate to _update_conversation which handles locking
                self._update_conversation(force_scroll_to_bottom, replace, follow)
            else:
                self._render_conversation_htmlwindow(force_scroll_to_bottom, replace, follow)

        def _render_conversation_htmlwindow(
            self,
            force_scroll_to_bottom: bool = False,
            replace: bool = False,
            follow: bool = False,
        ) -> None:
            """HtmlWindow fallback: build HTML and call SetPage.

            Used only when wx.html2.WebView is unavailable.  The WebView path
            uses _update_conversation (async script dispatch) instead.  ``follow``
            is accepted for API symmetry and ignored: this path keeps the
            legacy behaviour of following only when already near the bottom.
            """
            import html as _h

            parts = [
                f'<html><body style="font-family: Arial, sans-serif; font-size: 10pt;"'
                f' bgcolor="{self._BG_CONV_HEX}">'
            ]

            def _tool_html_plain(tools: list[dict]) -> str:
                """Compact inline tool summary for wx.html.HtmlWindow (no folding)."""
                if not tools:
                    return ""
                rows = []
                for t in tools:
                    ok = t["result"].get("success", True) if isinstance(t["result"], dict) else True
                    icon = "&#x2713;" if ok else "&#x2717;"
                    name = _h.escape(t["name"])
                    summary = _h.escape(
                        t["result"].get("message", "")
                        if isinstance(t["result"], dict)
                        else str(t["result"])
                    )[:120]
                    color = self._C_OK_HEX if ok else self._C_ERR_HEX
                    rows.append(
                        f'<font color="{color}"><tt>{icon} {name}</tt></font>'
                        f' <font color="{self._C_TOOL_HEX}"><i>{summary}</i></font>'
                    )
                inner = "<br>".join(rows)
                return f'<blockquote style="margin:4px 0">{inner}</blockquote>'

            def _msg_block(
                sender: str,
                sender_color: str,
                bg_color: str,
                body_html: str,
                tools_html: str = "",
                timestamp: str = "",
            ) -> str:
                ts_html = (
                    f' <font size="2" color="#999999"><i>{timestamp}</i></font>'
                    if timestamp
                    else ""
                )
                return (
                    f'<table width="100%" cellpadding="10" cellspacing="0" bgcolor="{bg_color}"'
                    f' border="0"><tr><td>'
                    f'<b><font color="{sender_color}" size="3">{sender}</font></b>'
                    f"{ts_html}"
                    f"<br>{body_html}{tools_html}"
                    f"</td></tr></table>"
                    f"<br>"
                )

            for entry in self._conv_entries:
                typ = entry["type"]
                text = entry.get("text", "")
                if typ == "user":
                    body = _h.escape(text).replace("\n", "<br>")
                    ts = entry.get("timestamp", "")
                    parts.append(_msg_block("You", self._C_USER_HEX, "#EBF0FF", body, timestamp=ts))
                elif typ == "ai":
                    body = self._md_to_html(text)
                    tools = entry.get("tools") or []
                    ts = entry.get("timestamp", "")
                    tools_html = _tool_html_plain(tools)
                    parts.append(
                        _msg_block("AI", self._C_AI_HEX, "#EBF7F2", body, tools_html, timestamp=ts)
                    )
                elif typ == "tool_call":
                    ok = (
                        entry["result"].get("success", True)
                        if isinstance(entry["result"], dict)
                        else True
                    )
                    icon = "&#x2713;" if ok else "&#x2717;"
                    tname = _h.escape(entry["name"])
                    color = self._C_OK_HEX if ok else self._C_ERR_HEX
                    parts.append(
                        f'<p style="margin: 2px 8px;"><font color="{color}"><tt>{icon} ↳ {tname}</tt></font></p>'
                    )
                elif typ == "status":
                    color = entry.get("color_hex", "#1E1E1E")
                    escaped = _h.escape(text)
                    parts.append(
                        f'<p style="margin: 2px 8px;"><font color="{color}">{escaped}</font></p>'
                    )
                elif typ == "autoroute_log":
                    ok = entry.get("success", False)
                    msg = _h.escape(entry.get("message", ""))
                    raw_out = (entry.get("stdout") or "").strip()
                    raw_err = (entry.get("stderr") or "").strip()
                    combined = "\n".join(
                        filter(None, [raw_out, ("--- stderr ---\n" + raw_err) if raw_err else ""])
                    )
                    icon = "&#x2713;" if ok else "&#x2717;"
                    color = self._C_OK_HEX if ok else self._C_ERR_HEX
                    snippet = _h.escape(combined[:500] + ("…" if len(combined) > 500 else ""))
                    parts.append(
                        f'<p style="margin: 2px 8px;">'
                        f'<font color="{color}"><tt>{icon} Auto Route</tt></font> {msg}</p>'
                        f'<blockquote style="margin:2px 8px"><tt><font size="2">{snippet}</font></tt></blockquote>'
                    )

            # Show pending streamed AI text (HtmlWindow path only).
            if self._pending_ai_text:
                body = self._md_to_html(self._pending_ai_text)
                parts.append(_msg_block("AI", self._C_AI_HEX, "#EBF7F2", body))

            # Capture scroll position before replacing the page
            _max = self._conv_view.GetScrollRange(wx.VERTICAL)
            _pos = self._conv_view.GetScrollPos(wx.VERTICAL)
            if replace:
                # Fresh document: only the caller's explicit choice applies.
                _at_bottom = force_scroll_to_bottom
            else:
                # Legacy parked-at-bottom behaviour; ``follow`` is ignored here.
                _at_bottom = force_scroll_to_bottom or _max == 0 or (_max - _pos) < 3

            parts.append("</body></html>")
            self._conv_view.SetPage("".join(parts))
            # Use wx.CallLater so the scroll fires after wx has finished
            # its layout pass for the new page.
            if _at_bottom:
                wx.CallLater(
                    50,
                    lambda: self._conv_view.Scroll(0, self._conv_view.GetScrollRange(wx.VERTICAL)),
                )
            elif not replace:
                _frac = _pos / _max if _max > 0 else 0.0
                wx.CallLater(
                    50,
                    lambda f=_frac: self._conv_view.Scroll(
                        0, int(f * self._conv_view.GetScrollRange(wx.VERTICAL))
                    ),
                )

else:
    # Fallback stub when wx is not available (e.g., during unit tests or dev)
    class AssistantPanel:  # type: ignore[no-redef]
        def __init__(self, parent, server_mgr, settings) -> None:
            log.warning("AssistantPanel created without wx — UI unavailable")

        def Show(self) -> None:
            pass

        def Raise(self) -> None:
            pass

        def IsShown(self) -> bool:
            return False
