"""
MCP server creation and configuration.

Two server profiles are supported, selected via the KICAD_MCP_PROFILE environment variable:

  full   (default) — registers all tools. No prompts or resources are exposed
                     in either profile. Intended for standalone MCP clients
                     such as Claude Desktop.

  plugin            — registers the skip-based schematic/PCB editing tools,
                     the ``get_project_structure`` query tool and
                     ``create_project`` skeleton writer, plus the file-only
                     analysis tools ``validate_project`` and
                     ``identify_circuit_patterns``. No resources, no prompts,
                     no kicad-cli-dependent tools. Intended for the KiCad
                     plugin integration where the plugin supplies project
                     context directly and the LLM drives editing via tool
                     calls.
"""

import atexit
from collections.abc import Callable
import functools
import logging
import os
import signal
from typing import Literal

from fastmcp import FastMCP

# Full-profile imports are deferred inside _register_full_profile() to avoid
# loading kicad-cli-dependent modules when running in plugin mode.
from kcaa.context import kicad_lifespan
from kcaa.tools.analysis_tools import register_analysis_tools
from kcaa.tools.drc_tools import register_drc_tools
from kcaa.tools.erc_tools import register_erc_tools
from kcaa.tools.kipy_tools import register_kipy_tools

# Plugin profile tools — always imported (skip-based, no kicad-cli dependency)
from kcaa.tools.netlist_tools import register_netlist_tools
from kcaa.tools.no_connect_tools import register_no_connect_tools
from kcaa.tools.pattern_tools import register_pattern_tools
from kcaa.tools.pcb_edit_tools import register_pcb_edit_tools
from kcaa.tools.pcb_group_tools import register_pcb_group_tools
from kcaa.tools.pcb_impedance_tools import register_pcb_impedance_tools
from kcaa.tools.pcb_length_tools import register_pcb_length_tools
from kcaa.tools.pcb_library_tools import register_pcb_library_tools
from kcaa.tools.pcb_placement_helpers import register_pcb_placement_helper_tools
from kcaa.tools.pcb_placement_tools import register_pcb_placement_tools
from kcaa.tools.pcb_query_tools import register_pcb_query_tools
from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools
from kcaa.tools.pcb_stackup_tools import register_pcb_stackup_tools
from kcaa.tools.pcb_text_tools import register_pcb_text_tools
from kcaa.tools.pcb_workflow_tools import register_pcb_workflow_tools
from kcaa.tools.pcb_zone_tools import register_pcb_zone_tools
from kcaa.tools.placement_gate_tools import register_placement_gate_tools
from kcaa.tools.placement_helpers import register_placement_helpers
from kcaa.tools.project_tools import register_project_tools
from kcaa.tools.render_board_tools import register_render_board_tools
from kcaa.tools.review_tools import register_review_tools
from kcaa.tools.schematic_checkpoint_tools import register_schematic_checkpoint_tools
from kcaa.tools.schematic_group_tools import register_schematic_group_tools
from kcaa.tools.schematic_placement_plan_tools import register_schematic_placement_plan_tools
from kcaa.tools.schematic_review_tools import register_schematic_review_tools
from kcaa.tools.schematic_wiring_plan_tools import register_schematic_wiring_plan_tools
from kcaa.tools.sheet_tools import register_sheet_tools
from kcaa.tools.skill_tools import register_skill_tools
from kcaa.tools.symbol_edit_tools import register_symbol_edit_tools
from kcaa.tools.symbol_tools import register_symbol_tools
from kcaa.tools.sync_tools import register_sync_tools
from kcaa.tools.version_tools import register_version_tools
from kcaa.tools.wire_edit_tools import register_wire_edit_tools

ServerProfile = Literal["full", "plugin"]

# Track cleanup handlers
cleanup_handlers = []

# Flag to track whether we're already in shutdown process
_shutting_down = False


def add_cleanup_handler(handler: Callable) -> None:
    """Register a function to be called during cleanup.

    Args:
        handler: Function to call during cleanup
    """
    cleanup_handlers.append(handler)


def run_cleanup_handlers() -> None:
    """Run all registered cleanup handlers."""
    global _shutting_down

    # Prevent running cleanup handlers multiple times
    if _shutting_down:
        return

    _shutting_down = True
    logging.info("Running cleanup handlers...")

    for handler in cleanup_handlers:
        try:
            handler()
            logging.info("Cleanup handler %s completed successfully", handler.__name__)
        except Exception as e:
            logging.error(
                "Error in cleanup handler %s: %s", handler.__name__, str(e), exc_info=True
            )


def register_signal_handlers(server: FastMCP) -> None:
    """Register handlers for system signals to ensure clean shutdown.

    Args:
        server: The FastMCP server instance
    """

    def handle_exit_signal(signum, frame):
        logging.info("Received signal %s, initiating shutdown...", signum)
        run_cleanup_handlers()
        # os._exit skips atexit handlers and buffered stdio — necessary here
        # because the stdio MCP transport may be blocking on reads.
        os._exit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handle_exit_signal)
            logging.info("Registered handler for signal %s", sig)
        except (ValueError, AttributeError) as e:
            logging.error("Could not register handler for signal %s: %s", sig, str(e))


def _register_plugin_profile(mcp: FastMCP) -> None:
    """Register the skip-based editing, file-only analysis and IPC tools for the plugin profile."""
    logging.info("Registering plugin profile: schematic + PCB tools")
    register_netlist_tools(mcp)
    # Project structure queries plus skeleton creation for the plugin LLM;
    # keep full-profile management tools (list_projects/open_project) out of
    # this profile.
    register_project_tools(mcp, tools=("get_project_structure", "create_project"))
    # File-only validation/pattern analysis (no kicad-cli dependency) so the
    # agent can self-check the project skeleton it just created.
    register_analysis_tools(mcp, tools=("validate_project",))
    register_pattern_tools(mcp, tools=("identify_circuit_patterns",))
    register_symbol_tools(mcp)
    register_symbol_edit_tools(mcp)
    register_sheet_tools(mcp)
    register_wire_edit_tools(mcp)
    register_no_connect_tools(mcp)
    register_pcb_library_tools(mcp)
    register_pcb_query_tools(mcp)
    register_pcb_length_tools(mcp)
    register_pcb_impedance_tools(mcp)
    register_pcb_stackup_tools(mcp)
    register_pcb_placement_tools(mcp)
    register_pcb_edit_tools(mcp)
    register_sync_tools(mcp)
    register_pcb_text_tools(mcp)
    register_pcb_placement_helper_tools(mcp)
    register_placement_helpers(mcp)
    register_review_tools(mcp)
    # B3 agent review gate tool: run_placement_gate
    register_placement_gate_tools(mcp)
    register_pcb_group_tools(mcp)
    register_schematic_group_tools(mcp)
    register_schematic_placement_plan_tools(mcp)
    register_schematic_wiring_plan_tools(mcp)
    register_schematic_review_tools(mcp, include_wiring=False)
    register_schematic_checkpoint_tools(mcp)
    register_pcb_zone_tools(mcp)
    register_pcb_routing_tools(mcp)
    register_pcb_workflow_tools(mcp)
    register_render_board_tools(mcp)
    register_kipy_tools(mcp)
    register_drc_tools(mcp)
    register_erc_tools(mcp)
    register_skill_tools(mcp)
    register_version_tools(mcp)


def _register_full_profile(mcp: FastMCP) -> None:
    """Register all tools for the full profile.

    Full-profile imports are deferred here so that kicad-cli-dependent modules
    are never loaded when the server runs in plugin mode.
    """
    logging.info("Registering full profile: all tools")

    from kcaa.tools.bom_tools import register_bom_tools
    from kcaa.tools.drc_tools import register_drc_tools
    from kcaa.tools.export_tools import register_export_tools
    from kcaa.tools.project_tools import register_project_tools

    # Tools
    register_project_tools(mcp)
    register_analysis_tools(mcp)
    register_export_tools(mcp)
    register_render_board_tools(mcp)
    register_drc_tools(mcp)
    register_erc_tools(mcp)
    register_bom_tools(mcp)
    register_netlist_tools(mcp)
    register_pattern_tools(mcp)
    register_symbol_tools(mcp)
    register_symbol_edit_tools(mcp)
    register_sheet_tools(mcp)
    register_wire_edit_tools(mcp)
    register_no_connect_tools(mcp)
    register_pcb_library_tools(mcp)
    register_pcb_query_tools(mcp)
    register_pcb_length_tools(mcp)
    register_pcb_impedance_tools(mcp)
    register_pcb_stackup_tools(mcp)
    register_pcb_placement_tools(mcp)
    register_pcb_edit_tools(mcp)
    register_sync_tools(mcp)
    register_pcb_text_tools(mcp)
    register_pcb_placement_helper_tools(mcp)
    register_placement_helpers(mcp)
    register_review_tools(mcp)
    # B3 agent review gate tool: run_placement_gate
    register_placement_gate_tools(mcp)
    register_pcb_group_tools(mcp)
    register_schematic_group_tools(mcp)
    register_schematic_placement_plan_tools(mcp)
    register_schematic_wiring_plan_tools(mcp)
    register_schematic_review_tools(mcp)
    register_schematic_checkpoint_tools(mcp)
    register_pcb_zone_tools(mcp)
    register_pcb_routing_tools(mcp)
    register_pcb_workflow_tools(mcp)
    register_kipy_tools(mcp)
    register_skill_tools(mcp)
    register_version_tools(mcp)


def create_server(profile: ServerProfile = "full") -> FastMCP:
    """Create and configure the KiCad MCP server.

    Args:
        profile: Server capability profile.
            "full"   — all tools; no resources or prompts (default; for Claude Desktop etc.)
            "plugin" — plugin-facing profile: skip-based schematic/PCB editing
                       tools plus the get_project_structure query tool,
                       create_project skeleton writer and the file-only
                       validate_project / identify_circuit_patterns analysis
                       tools; no resources, no prompts, no kicad-cli-dependent
                       tools. Override via KICAD_MCP_PROFILE env var.
    """
    # Allow env var to override the profile argument; strip whitespace/case variants
    raw = os.environ.get("KICAD_MCP_PROFILE", profile).strip().lower()
    if raw not in ("full", "plugin"):
        logging.warning("Unknown KICAD_MCP_PROFILE '%s'; falling back to 'full'", raw)
        raw = "full"
    profile = "plugin" if raw == "plugin" else "full"

    logging.info(f"Initializing KiCad MCP server (profile={profile})")

    kicad_modules_available = False
    logging.info("KiCad Python module setup removed; relying on kicad-cli for external operations.")

    lifespan_factory = functools.partial(
        kicad_lifespan, kicad_modules_available=kicad_modules_available
    )

    mcp = FastMCP("KiCad", lifespan=lifespan_factory)
    logging.info("Created FastMCP server instance with lifespan management")

    if profile == "plugin":
        _register_plugin_profile(mcp)
    else:
        _register_full_profile(mcp)

    # Register signal handlers and cleanup
    register_signal_handlers(mcp)
    atexit.register(run_cleanup_handlers)

    # Add specific cleanup handlers
    add_cleanup_handler(lambda: logging.info("KiCad MCP server shutdown complete"))

    # Add temp directory cleanup
    def cleanup_temp_dirs():
        """Clean up any temporary directories created by the server."""
        import shutil

        from kcaa.utils.temp_dir_manager import get_temp_dirs

        temp_dirs = get_temp_dirs()
        logging.info(f"Cleaning up {len(temp_dirs)} temporary directories")

        for temp_dir in temp_dirs:
            try:
                if os.path.exists(temp_dir):
                    shutil.rmtree(temp_dir, ignore_errors=True)
                    logging.info(f"Removed temporary directory: {temp_dir}")
            except Exception as e:
                logging.error(f"Error cleaning up temporary directory {temp_dir}: {str(e)}")

    add_cleanup_handler(cleanup_temp_dirs)

    logging.info("Server initialization complete")
    return mcp


def setup_signal_handlers() -> None:
    """Setup signal handlers for graceful shutdown."""
    # Signal handlers are set up in register_signal_handlers
    pass


def cleanup_handler() -> None:
    """Handle cleanup during shutdown."""
    run_cleanup_handlers()


def setup_logging() -> None:
    """Configure logging for the server."""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )


def main() -> None:
    """Start the KiCad MCP server (blocking)."""
    setup_logging()
    logging.info("Starting KiCad MCP server...")

    server = create_server()

    # Read transport from environment variable; default to 'stdio'
    # Supported values: 'stdio', 'streamable-http', 'sse'
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    logging.info(f"Using transport: {transport}")

    transport_kwargs: dict = {}
    if transport in ("streamable-http", "sse"):
        transport_kwargs["host"] = os.environ.get("MCP_HOST", "127.0.0.1")
        port_str = os.environ.get("MCP_PORT", "8000")
        try:
            transport_kwargs["port"] = int(port_str)
        except ValueError:
            logging.warning("Invalid MCP_PORT '%s'; defaulting to 8000", port_str)
            transport_kwargs["port"] = 8000

    # The plugin profile is consumed by an in-process HTTP client that does
    # not implement the MCP session/initialize handshake. Run streamable-http
    # in stateless mode with plain-JSON responses so each POST is
    # self-contained.
    profile_env = os.environ.get("KICAD_MCP_PROFILE", "").strip().lower()
    if profile_env == "plugin" and transport == "streamable-http":
        transport_kwargs["stateless_http"] = True
        transport_kwargs["json_response"] = True

    try:
        server.run(transport=transport, **transport_kwargs)
    except KeyboardInterrupt:
        logging.info("Server interrupted by user")
    except Exception as e:
        logging.error(f"Server error: {e}")
    finally:
        logging.info("Server shutdown complete")


if __name__ == "__main__":
    main()
