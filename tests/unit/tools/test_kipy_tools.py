"""
Unit tests for kcaa/tools/kipy_tools.py.

Mocks kipy module and related dependencies so tests are self-contained.
"""

import asyncio
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# MockMCP — captures @mcp.tool()-decorated coroutines
# ---------------------------------------------------------------------------


class _MockMCP:
    """Minimal FastMCP stand-in that captures @mcp.tool()-decorated functions."""

    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    """Register kipy tools against a mock MCP and return the captured dict."""
    from kcaa.tools.kipy_tools import register_kipy_tools

    mock = _MockMCP()
    register_kipy_tools(mock)
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def tools():
    return _get_tools()


@pytest.fixture()
def mock_ctx():
    ctx = MagicMock()
    ctx.info = MagicMock()
    ctx.report_progress = MagicMock(return_value=asyncio.sleep(0))
    return ctx


# ---------------------------------------------------------------------------
# _find_kicad_socket (tested indirectly through tool behavior)
# ---------------------------------------------------------------------------


class TestFindKicadSocket:
    """Test socket discovery logic by calling tools that use it."""

    @patch.dict(os.environ, {"KICAD_API_SOCKET": "ipc:///custom/socket.sock"})
    @patch("kcaa.tools.kipy_tools._connect")
    def test_socket_from_env_var(self, mock_connect, tools):
        """When KICAD_API_SOCKET is set, use it."""
        mock_kicad = MagicMock()
        mock_kicad.ping.return_value = None
        mock_connect.return_value = mock_kicad

        fn = tools["check_kicad_ipc_connection"]
        result = _run(fn(ctx=None))

        assert result["success"] is True
        assert result["socket_path"] == "ipc:///custom/socket.sock"

    @patch.dict(os.environ, {}, clear=True)
    @patch("kcaa.tools.kipy_tools.glob.glob")
    @patch("kcaa.tools.kipy_tools.os.path.getmtime")
    @patch("kcaa.tools.kipy_tools._connect")
    def test_socket_from_glob_linux(self, mock_connect, mock_getmtime, mock_glob, tools):
        """When no env var, glob for socket files and pick newest."""
        # Remove KICAD_API_SOCKET if it exists
        os.environ.pop("KICAD_API_SOCKET", None)

        mock_glob.return_value = ["/tmp/kicad/api-123.sock", "/tmp/kicad/api-456.sock"]
        mock_getmtime.side_effect = [1000, 2000]  # second is newer

        mock_kicad = MagicMock()
        mock_kicad.ping.return_value = None
        mock_connect.return_value = mock_kicad

        fn = tools["check_kicad_ipc_connection"]
        result = _run(fn(ctx=None))

        assert result["success"] is True
        assert "api-456.sock" in result["socket_path"]

    @patch.dict(os.environ, {}, clear=True)
    @patch("kcaa.tools.kipy_tools.glob.glob", return_value=[])
    @patch("kcaa.tools.kipy_tools._connect")
    def test_socket_default_fallback(self, mock_connect, mock_glob, tools):
        """When no env var and no socket files, use default."""
        os.environ.pop("KICAD_API_SOCKET", None)

        mock_kicad = MagicMock()
        mock_kicad.ping.return_value = None
        mock_connect.return_value = mock_kicad

        fn = tools["check_kicad_ipc_connection"]
        result = _run(fn(ctx=None))

        assert result["success"] is True
        assert result["socket_path"] == "ipc:///tmp/kicad/api.sock"


# ---------------------------------------------------------------------------
# check_kicad_ipc_connection
# ---------------------------------------------------------------------------


class TestCheckKicadIpcConnection:
    def setup_method(self):
        self.tools = _get_tools()
        self.fn = self.tools["check_kicad_ipc_connection"]

    @patch("kcaa.tools.kipy_tools._connect")
    def test_connected_successfully(self, mock_connect):
        """When kipy connects and ping succeeds, return connected=True."""
        mock_kicad = MagicMock()
        mock_kicad.ping.return_value = None
        mock_connect.return_value = mock_kicad

        result = _run(self.fn(ctx=None))

        assert result["success"] is True
        assert result["connected"] is True
        assert "socket_path" in result

    @patch("kcaa.tools.kipy_tools._connect")
    def test_ping_timeout_still_connected(self, mock_connect):
        """When ping times out but socket exists, still consider connected."""
        # Create a mock kipy.errors module
        mock_kipy_errors = MagicMock()

        class MockConnectionError(Exception):
            pass

        mock_kipy_errors.ConnectionError = MockConnectionError

        # Mock the kipy module
        mock_kipy = MagicMock()
        mock_kipy.errors = mock_kipy_errors

        with patch.dict(sys.modules, {"kipy": mock_kipy, "kipy.errors": mock_kipy_errors}):
            mock_kicad = MagicMock()
            mock_kicad.ping.side_effect = MockConnectionError("Connection timed out")
            mock_connect.return_value = mock_kicad

            result = _run(self.fn(ctx=None))

            assert result["success"] is True
            assert result["connected"] is True
            assert "warning" in result

    @patch("kcaa.tools.kipy_tools._connect")
    def test_connection_refused(self, mock_connect):
        """When connection is refused, return connected=False."""
        mock_kipy_errors = MagicMock()

        class MockConnectionError(Exception):
            pass

        mock_kipy_errors.ConnectionError = MockConnectionError

        mock_kipy = MagicMock()
        mock_kipy.errors = mock_kipy_errors

        with patch.dict(sys.modules, {"kipy": mock_kipy, "kipy.errors": mock_kipy_errors}):
            mock_kicad = MagicMock()
            mock_kicad.ping.side_effect = MockConnectionError("Connection refused")
            mock_connect.return_value = mock_kicad

            result = _run(self.fn(ctx=None))

            assert result["success"] is True
            assert result["connected"] is False
            assert "error" in result
            # #230: the tested path is still reported on failure, so the UI
            # never has to show "unknown".
            assert result["socket_path"]

    @patch("kcaa.tools.kipy_tools._connect")
    def test_kipy_not_installed(self, mock_connect):
        """When kipy import fails, return error message."""
        mock_connect.side_effect = RuntimeError("kicad-python is not installed")

        result = _run(self.fn(ctx=None))

        assert result["success"] is True
        assert result["connected"] is False
        assert "not installed" in result["error"]
        assert result["socket_path"]

    @patch("kcaa.tools.kipy_tools._connect")
    def test_unexpected_exception(self, mock_connect):
        """When unexpected error occurs, return error."""
        mock_connect.side_effect = RuntimeError("Unexpected error")

        result = _run(self.fn(ctx=None))

        assert result["success"] is True
        assert result["connected"] is False
        assert "error" in result
        assert result["socket_path"]


# ---------------------------------------------------------------------------
# check_kicad_ipc_connection: socket discovery failure
# ---------------------------------------------------------------------------


class TestSocketPathDiscoveryFailure:
    """Socket discovery failures must not turn the availability check into a
    tool-level error (issue #230 review, P2-4).

    ``_find_kicad_socket`` is patched directly so the case exercises the
    tool's fallback on every platform: the Windows branch returns a fixed
    path without touching ``glob``/``getmtime``, so a discovery-race test
    written against those internals would fail there.
    """

    @pytest.mark.parametrize("system", ["Linux", "Darwin", "Windows"])
    def test_unresolvable_socket_returns_unknown_path(self, system, tools):
        with (
            patch("kcaa.tools.kipy_tools.platform.system", return_value=system),
            patch(
                "kcaa.tools.kipy_tools._find_kicad_socket",
                side_effect=FileNotFoundError("socket vanished"),
            ),
            patch(
                "kcaa.tools.kipy_tools._connect",
                side_effect=RuntimeError("kicad-python is not installed"),
            ),
        ):
            fn = tools["check_kicad_ipc_connection"]
            result = _run(fn(ctx=None))

        assert result["success"] is True
        assert result["connected"] is False
        assert result["socket_path"] == "unknown"
        assert "not installed" in result["error"]


# ---------------------------------------------------------------------------
# save_document
# ---------------------------------------------------------------------------


class TestSaveDocument:
    def setup_method(self):
        self.tools = _get_tools()
        self.fn = self.tools["save_document"]

    @patch("kcaa.tools.kipy_tools._connect")
    def test_save_pcb_success(self, mock_connect):
        """When saving a PCB file successfully."""
        mock_kicad = MagicMock()
        mock_connect.return_value = mock_kicad

        # Mock kipy imports
        mock_document_type = MagicMock()
        mock_document_type.DOCTYPE_PCB = "pcb"

        mock_board_doc = MagicMock()
        mock_kicad.get_open_documents.return_value = [mock_board_doc]

        mock_board = MagicMock()
        mock_board.save.return_value = None

        with patch.dict(
            sys.modules,
            {
                "kipy": MagicMock(),
                "kipy.proto": MagicMock(),
                "kipy.proto.common": MagicMock(),
                "kipy.proto.common.types": MagicMock(DocumentType=mock_document_type),
                "kipy.board": MagicMock(Board=MagicMock(return_value=mock_board)),
            },
        ):
            result = _run(self.fn("/path/to/board.kicad_pcb", ctx=None))

            assert result["success"] is True
            assert result["document_type"] == "pcb"

    @patch("kcaa.tools.kipy_tools._connect")
    def test_save_schematic_not_supported_in_kicad10(self, mock_connect):
        """Schematic save is not supported in KiCad 10."""
        mock_kicad = MagicMock()
        mock_connect.return_value = mock_kicad

        result = _run(self.fn("/path/to/design.kicad_sch", ctx=None))

        assert result["success"] is False
        assert "not yet supported in KiCad 10" in result["error"]

    @patch("kcaa.tools.kipy_tools._connect")
    def test_no_pcb_open(self, mock_connect):
        """When no PCB is open in KiCad."""
        mock_kicad = MagicMock()
        mock_connect.return_value = mock_kicad

        mock_document_type = MagicMock()
        mock_document_type.DOCTYPE_PCB = "pcb"

        mock_kicad.get_open_documents.return_value = []

        with patch.dict(
            sys.modules,
            {
                "kipy": MagicMock(),
                "kipy.proto": MagicMock(),
                "kipy.proto.common": MagicMock(),
                "kipy.proto.common.types": MagicMock(DocumentType=mock_document_type),
                "kipy.board": MagicMock(),
            },
        ):
            result = _run(self.fn("/path/to/board.kicad_pcb", ctx=None))

            assert result["success"] is False
            assert "No PCB is currently open" in result["error"]

    @patch("kcaa.tools.kipy_tools._connect")
    def test_save_schematic_not_supported_kicad10(self, mock_connect):
        """Schematic save is not supported in KiCad 10."""
        mock_kicad = MagicMock()
        mock_connect.return_value = mock_kicad

        result = _run(self.fn("/path/to/design.kicad_sch", ctx=None))

        assert result["success"] is False
        assert "not yet supported in KiCad 10" in result["error"]

    def test_unsupported_file_type(self):
        """When file extension is not supported."""
        result = _run(self.fn("/path/to/file.txt", ctx=None))

        assert result["success"] is False
        assert "Only .kicad_pcb files can be saved" in result["error"]

    @patch("kcaa.tools.kipy_tools._connect")
    def test_kicad_not_running(self, mock_connect):
        """When KiCad is not running or IPC unavailable."""
        mock_connect.side_effect = RuntimeError("Not connected to KiCad")

        result = _run(self.fn("/path/to/board.kicad_pcb", ctx=None))

        assert result["success"] is False
        assert "error" in result


# ---------------------------------------------------------------------------
# reload_kicad
# ---------------------------------------------------------------------------


class TestReloadKicad:
    def setup_method(self):
        self.tools = _get_tools()
        self.fn = self.tools["reload_kicad"]

    def test_docstring_guides_manual_revert_and_no_retry(self):
        doc = self.fn.__doc__ or ""
        first_line = next(line.strip() for line in doc.splitlines() if line.strip())
        assert "explicitly asks" in first_line
        assert "framework automatically" in doc
        assert "File → Revert" in doc
        assert "never retry" in doc
        assert "on KiCad 10 it is" in doc
        assert "Newer KiCad versions with IPC" in doc
        assert "reload schematics normally" in doc

    @patch("kcaa.utils.kipy_reload.try_reload_schematic_in_kicad", return_value=True)
    def test_reload_schematic_success(self, mock_reload):
        """When schematic reload succeeds."""
        result = _run(self.fn(["/path/to/design.kicad_sch"], ctx=None))

        assert result["success"] is True
        assert "/path/to/design.kicad_sch" in result["reloaded"]
        assert result["failed"] == []

    @patch("kcaa.utils.kipy_reload.try_reload_pcb_in_kicad", return_value=None)
    def test_reload_pcb_success(self, mock_reload):
        """When PCB reload succeeds (no exception)."""
        result = _run(self.fn(["/path/to/board.kicad_pcb"], ctx=None))

        assert result["success"] is True
        assert "/path/to/board.kicad_pcb" in result["reloaded"]
        assert result["failed"] == []
        assert "manual_revert_required" not in result

    @patch("kcaa.utils.kipy_reload.try_reload_pcb_in_kicad", return_value=None)
    def test_reload_pcb_extension_is_case_insensitive(self, mock_reload):
        result = _run(self.fn(["/path/to/BOARD.KICAD_PCB"], ctx=None))

        assert result["success"] is True
        assert "/path/to/BOARD.KICAD_PCB" in result["reloaded"]
        assert result["failed"] == []

    @patch("kcaa.utils.kipy_reload.try_reload_schematic_in_kicad", return_value=False)
    def test_reload_schematic_failure(self, mock_reload):
        """When schematic reload fails, it is marked as manual-only."""
        result = _run(self.fn(["/path/to/design.kicad_sch"], ctx=None))

        assert result["success"] is False
        assert "/path/to/design.kicad_sch" in result["failed"]
        assert result["manual_revert_required"] is True
        assert result["manual_revert_paths"] == ["/path/to/design.kicad_sch"]
        assert "errors" in result
        error = result["errors"]["/path/to/design.kicad_sch"]
        assert "not yet supported in KiCad 10" in error
        assert "Do not retry" in error
        assert "File → Revert" in error

    @patch("kcaa.utils.kipy_reload.try_reload_pcb_in_kicad", side_effect=RuntimeError("IPC error"))
    def test_reload_pcb_failure(self, mock_reload):
        """When PCB reload raises exception."""
        result = _run(self.fn(["/path/to/board.kicad_pcb"], ctx=None))

        assert result["success"] is False
        assert "/path/to/board.kicad_pcb" in result["failed"]
        assert "errors" in result
        assert "IPC error" in result["errors"]["/path/to/board.kicad_pcb"]

    def test_unsupported_extension(self):
        """When file extension is not supported."""
        result = _run(self.fn(["/path/to/file.txt"], ctx=None))

        assert result["success"] is False
        assert "/path/to/file.txt" in result["failed"]
        assert "errors" in result
        assert "Unsupported file extension" in result["errors"]["/path/to/file.txt"]

    @patch("kcaa.utils.kipy_reload.try_reload_schematic_in_kicad", return_value=True)
    @patch("kcaa.utils.kipy_reload.try_reload_pcb_in_kicad", side_effect=RuntimeError("error"))
    def test_mixed_paths(self, mock_pcb, mock_sch):
        """When some paths succeed and others fail."""
        paths = [
            "/path/to/design.kicad_sch",
            "/path/to/board.kicad_pcb",
            "/path/to/file.txt",
        ]
        result = _run(self.fn(paths, ctx=None))

        assert result["success"] is False
        assert "/path/to/design.kicad_sch" in result["reloaded"]
        assert "/path/to/board.kicad_pcb" in result["failed"]
        assert "/path/to/file.txt" in result["failed"]
        assert len(result["reloaded"]) == 1
        assert len(result["failed"]) == 2

    def test_empty_paths(self):
        """When paths list is empty."""
        result = _run(self.fn([], ctx=None))

        assert result["success"] is True
        assert result["reloaded"] == []
        assert result["failed"] == []
