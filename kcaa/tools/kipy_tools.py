"""
KiCad IPC API tools using kicad-python (kipy).

Requires KiCad 10+ to be running with the IPC API enabled (KICAD_IPC_API=ON,
which is the default in KiCad 10).  All tools in this module communicate
with the live KiCad GUI process via a local socket; they do NOT modify files
directly.

WARNING: run_action uses an unstable KiCad internal API.  Action names may
change between KiCad versions.
"""

import glob
import logging
import os
import platform
import tempfile
from typing import Any

from fastmcp import Context, FastMCP

log = logging.getLogger(__name__)


def _find_kicad_socket() -> str:
    """Return the IPC socket URL for the running KiCad instance.

    Preference order:
    1. ``KICAD_API_SOCKET`` environment variable (set by KiCad for plugins).
    2. Newest ``api*.sock`` file inside the KiCad temp directory (handles
       PID-stamped names like ``api-465732.sock`` created by KiCad 10+).
    3. Hard-coded default ``ipc:///tmp/kicad/api.sock``.
    """
    env = os.environ.get("KICAD_API_SOCKET")
    if env:
        return env

    if platform.system() == "Windows":
        from tempfile import gettempdir

        return f"ipc://{gettempdir()}\\kicad\\api.sock"

    # Candidate directories (Flatpak first, then standard)
    home = os.environ.get("HOME", "")
    candidate_dirs = []
    if home:
        candidate_dirs.append(f"{home}/.var/app/org.kicad.KiCad/cache/tmp/kicad")
    candidate_dirs.append(os.path.join(tempfile.gettempdir(), "kicad"))

    for sock_dir in candidate_dirs:
        matches = glob.glob(os.path.join(sock_dir, "api*.sock"))
        if matches:
            # Pick the most-recently modified socket (newest KiCad instance)
            newest = max(matches, key=os.path.getmtime)
            return f"ipc://{newest}"

    return "ipc:///tmp/kicad/api.sock"


def _connect(timeout_ms: int = 5000) -> Any:
    """Return a connected kipy.KiCad instance, or raise ConnectionError.

    Args:
        timeout_ms: Maximum time to wait for KiCad responses (default 5000ms).
    """
    try:
        import kipy  # imported lazily so the module loads even without kipy

        return kipy.KiCad(socket_path=_find_kicad_socket(), timeout_ms=timeout_ms)
    except ImportError as exc:
        raise RuntimeError(
            "kicad-python is not installed. Run: uv pip install kicad-python"
        ) from exc
    except Exception as exc:
        # kipy raises kipy.errors.ConnectionError (subclass of OSError) when
        # KiCad is not running or the socket is unavailable.
        raise RuntimeError(
            f"Not connected to KiCad: {exc}. Make sure KiCad is running and the IPC API is enabled."
        ) from exc


def register_kipy_tools(mcp: FastMCP) -> None:
    """Register KiCad IPC API tools with the MCP server."""

    # ------------------------------------------------------------------
    # check_kicad_ipc_connection
    # ------------------------------------------------------------------

    @mcp.tool()
    async def check_kicad_ipc_connection(ctx: Context | None = None) -> dict[str, Any]:
        """Check if the KiCad IPC socket is open and responsive.

        Uses kipy's ping() command to actively test the connection to the
        running KiCad instance. Works on both Linux (Unix domain sockets)
        and Windows (named pipes).

        Returns:
            dict with:
                success (bool): True if the tool executed without errors.
                connected (bool): True if KiCad is reachable via IPC.
                socket_path (str): The socket path that was tested, or
                    "unknown" if discovery failed; always present so callers
                    never have to guess.
                error (str): Present only if connection failed.
        """
        socket_path = "unknown"
        try:
            socket_path = _find_kicad_socket()
        except OSError:
            # The socket can vanish between glob() and getmtime(); an
            # unresolvable path must not turn the availability check into a
            # tool-level error.  Keep "unknown" and try to connect anyway.
            log.warning("Could not resolve the KiCad IPC socket path", exc_info=True)
        try:
            import kipy.errors  # noqa: PLC0415

            # Use longer timeout for ping check since KiCad may be slow to respond
            kicad = _connect(timeout_ms=10000)

            try:
                kicad.ping()
                return {
                    "success": True,
                    "connected": True,
                    "socket_path": socket_path,
                }
            except kipy.errors.ConnectionError as exc:
                # Timeout means socket exists but KiCad is slow/busy
                # Connection refused/missing means socket doesn't exist
                error_msg = str(exc).lower()
                if "timed out" in error_msg or "timeout" in error_msg:
                    # Socket exists, just slow response - consider it connected
                    log.debug("IPC ping timed out, but socket appears available: %s", exc)
                    return {
                        "success": True,
                        "connected": True,
                        "socket_path": socket_path,
                        "warning": "Ping timed out but socket is available",
                    }
                else:
                    # Real connection error - socket doesn't exist or permission denied
                    return {
                        "success": True,
                        "connected": False,
                        "socket_path": socket_path,
                        "error": str(exc),
                    }
        except RuntimeError as exc:
            return {
                "success": True,
                "connected": False,
                "socket_path": socket_path,
                "error": str(exc),
            }
        except Exception as exc:
            log.exception("Unexpected error in check_kicad_ipc_connection")
            return {
                "success": True,
                "connected": False,
                "socket_path": socket_path,
                "error": str(exc),
            }

    # ------------------------------------------------------------------
    # save_document
    # ------------------------------------------------------------------

    @mcp.tool()
    async def save_document(file_path: str, ctx: Context | None = None) -> dict:
        """Save the currently open PCB document in KiCad.

        Uses the IPC API to trigger KiCad's save operation, which writes
        the document to disk and clears the modified (dirty) flag in the UI.

        Note: Schematic (.kicad_sch) save is not yet supported in KiCad 10
        due to breaking IPC API changes.  Project files (.kicad_pro) are
        managed automatically by KiCad when you save the board.

        Args:
            file_path: Path to the PCB file (.kicad_pcb).

        Returns:
            dict with keys:
                success (bool): True if the save succeeded.
                document_type (str): Type of document saved ("pcb" or "schematic").
                error (str): Present only if the save failed.
        """
        try:
            kicad = _connect(timeout_ms=10000)

            if file_path.endswith(".kicad_pcb"):
                from kipy.board import Board  # noqa: PLC0415
                from kipy.proto.common.types import DocumentType  # noqa: PLC0415

                docs = kicad.get_open_documents(DocumentType.DOCTYPE_PCB)
                if not docs:
                    return {"success": False, "error": "No PCB is currently open in KiCad"}
                board = Board(kicad._client, docs[0])
                board.save()
                return {"success": True, "document_type": "pcb"}

            elif file_path.endswith(".kicad_sch"):
                return {
                    "success": False,
                    "error": (
                        "Schematic save is not yet supported in KiCad 10 due to breaking API changes. "
                        "As a workaround, KiCad auto-saves schematics — use File → Save in the "
                        "Schematic Editor or press Ctrl+S after editing."
                    ),
                }

            elif file_path.endswith(".kicad_pro"):
                return {
                    "success": False,
                    "error": (
                        "Project files (.kicad_pro) are managed automatically by KiCad when you "
                        "save the board. Use the .kicad_pcb path instead to save changes."
                    ),
                }

            else:
                return {
                    "success": False,
                    "error": (
                        f"Unsupported file type: {file_path}. "
                        "Only .kicad_pcb files can be saved via the IPC API."
                    ),
                }

        except RuntimeError as exc:
            return {"success": False, "error": str(exc)}
        except ConnectionError as exc:
            # kipy raises ConnectionError when IPC API is not available
            return {
                "success": False,
                "error": (
                    f"Cannot connect to KiCad IPC API: {exc}. "
                    "Please enable IPC in KiCad: Preferences → Preferences → Plugins → 'Enable KiCad API' (KiCad 10+)."
                ),
            }
        except Exception as exc:
            log.exception("Unexpected error in save_document")
            return {"success": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # reload_kicad
    # ------------------------------------------------------------------

    @mcp.tool()
    async def reload_kicad(
        paths: list[str],
        ctx: Context | None = None,
    ) -> dict:
        """Reload KiCad GUI documents; call only when the user explicitly asks.

        Do not call this proactively after edits: the framework automatically
        reloads modified PCBs at the end of each turn.  Call it only when the
        user explicitly asks to reload, and never retry a failed call with the
        same arguments.

        Schematic reload depends on the KiCad IPC API: on KiCad 10 it is
        unsupported, so ``.kicad_sch`` paths return ``success: false`` with
        ``manual_revert_required: true``.  Newer KiCad versions with IPC
        schematic revert support reload schematics normally.  When unsupported,
        ask the user to use File → Revert in the KiCad Schematic Editor instead
        of retrying.

        Supported extensions:
            .kicad_pcb  — reverts the board via the IPC API
            .kicad_sch  — reloads where the IPC API supports schematic revert
                           (e.g. newer KiCad); on KiCad 10 returns a manual-revert hint

        Project files (.kicad_pro) do not need separate reloading — KiCad
        manages them automatically when you reload the board.

        Args:
            paths: List of absolute file paths to reload (e.g.
                   ["/path/to/design.kicad_pcb"]).

        Returns:
            dict with keys:
                success (bool): True if all requested reloads succeeded.
                reloaded (list[str]): Paths that were successfully reloaded.
                failed (list[str]): Paths that could not be reloaded (KiCad
                    not running, IPC unavailable, unsupported, or path mismatch).
                errors (dict[str, str]): Per-path error messages for failures.
                manual_revert_required (bool): Present and True when at least
                    one .kicad_sch path requires a manual File → Revert in the
                    Schematic Editor; do not retry those paths.
                manual_revert_paths (list[str]): Present with the affected
                    .kicad_sch paths when manual_revert_required is True.
        """
        from kcaa.utils.kipy_reload import (  # noqa: PLC0415
            try_reload_pcb_in_kicad,
            try_reload_schematic_in_kicad,
        )

        reloaded: list[str] = []
        failed: list[str] = []
        errors: dict[str, str] = {}
        manual_revert_paths: list[str] = []

        for path in paths:
            lower_path = path.lower()
            if lower_path.endswith(".kicad_sch"):
                ok = try_reload_schematic_in_kicad(path)
                if ok:
                    reloaded.append(path)
                else:
                    failed.append(path)
                    manual_revert_paths.append(path)
                    errors[path] = (
                        "Schematic reload is not yet supported in KiCad 10. "
                        "Do not retry: use File → Revert in the KiCad Schematic Editor "
                        "to load the saved changes."
                    )
            elif lower_path.endswith(".kicad_pcb"):
                try:
                    try_reload_pcb_in_kicad(path)
                    reloaded.append(path)
                except Exception as exc:
                    failed.append(path)
                    errors[path] = str(exc)
            elif lower_path.endswith(".kicad_pro"):
                failed.append(path)
                errors[path] = (
                    "Project files (.kicad_pro) are managed automatically by KiCad when you "
                    "reload the board. Use the .kicad_pcb path instead to reload changes."
                )
            else:
                failed.append(path)
                errors[path] = (
                    f"Unsupported file extension: {path!r}. "
                    "Only .kicad_pcb and .kicad_sch files can be reloaded."
                )

        result = {
            "success": len(failed) == 0,
            "reloaded": reloaded,
            "failed": failed,
            **({"errors": errors} if errors else {}),
        }
        if manual_revert_paths:
            result["manual_revert_required"] = True
            result["manual_revert_paths"] = manual_revert_paths
        return result
