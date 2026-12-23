"""
Project management tools for KiCad.
"""

from collections.abc import Sequence
import json
import logging
import os
from typing import Any
import uuid

from fastmcp import FastMCP

from kcaa.tools.sheet_tools import _build_sheet_tree
from kcaa.utils.atomic_io import atomic_write_text
from kcaa.utils.file_utils import get_project_files, load_project_json
from kcaa.utils.kicad_utils import find_kicad_projects, open_kicad_project
from kcaa.utils.path_validator import PathValidationError, get_default_validator
from kcaa.utils.pcb_design_rules import _KICAD_DEFAULT_DESIGN_RULES
from kcaa.utils.project_resolution import PROJECT_SUFFIX, project_name

# Version stamp copied from the KiCad 10 schematic fixture
# (tests/unit/tools/fixtures/tools_test.kicad_sch); never invent a format.
_SCH_VERSION = 20260306

# Empty two-layer board: header, general, paper, the fixture's exact layer
# table, and the fixture's setup block.  No footprints, tracks or graphics.
_PCB_SKELETON = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general
\t\t(thickness 1.6)
\t\t(legacy_teardrops no)
\t)
\t(paper "A4")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t\t(5 "F.SilkS" user "F.Silkscreen")
\t\t(7 "B.SilkS" user "B.Silkscreen")
\t\t(25 "Edge.Cuts" user)
\t\t(27 "Margin" user)
\t\t(31 "F.CrtYd" user "F.Courtyard")
\t\t(29 "B.CrtYd" user "B.Courtyard")
\t\t(35 "F.Fab" user)
\t\t(33 "B.Fab" user)
\t)
\t(setup
\t\t(pad_to_mask_clearance 0)
\t\t(allow_soldermask_bridges_in_footprints no)
\t\t(tenting
\t\t\t(front yes)
\t\t\t(back yes)
\t\t)
\t\t(covering
\t\t\t(front no)
\t\t\t(back no)
\t\t)
\t\t(plugging
\t\t\t(front no)
\t\t\t(back no)
\t\t)
\t\t(capping no)
\t\t(filling no)
\t\t(pcbplotparams
\t\t\t(layerselection 0x00000000_00000000_55555555_5755f5ff)
\t\t\t(plot_on_all_layers_selection 0x00000000_00000000_00000000_00000000)
\t\t\t(disableapertmacros no)
\t\t\t(usegerberextensions no)
\t\t\t(usegerberattributes yes)
\t\t\t(usegerberadvancedattributes yes)
\t\t\t(creategerberjobfile yes)
\t\t\t(dashed_line_dash_ratio 12)
\t\t\t(dashed_line_gap_ratio 3)
\t\t\t(svgprecision 4)
\t\t\t(plotframeref no)
\t\t\t(mode 1)
\t\t\t(useauxorigin no)
\t\t\t(pdf_front_fp_property_popups yes)
\t\t\t(pdf_back_fp_property_popups yes)
\t\t\t(pdf_metadata yes)
\t\t\t(pdf_single_document no)
\t\t\t(dxfpolygonmode yes)
\t\t\t(dxfimperialunits yes)
\t\t\t(dxfusepcbnewfont yes)
\t\t\t(psnegative no)
\t\t\t(psa4output no)
\t\t\t(plot_black_and_white yes)
\t\t\t(sketchpadsonfab no)
\t\t\t(plotpadnumbers no)
\t\t\t(hidednponfab no)
\t\t\t(sketchdnponfab yes)
\t\t\t(crossoutdnponfab yes)
\t\t\t(subtractmaskfromsilk no)
\t\t\t(outputformat 1)
\t\t\t(mirror no)
\t\t\t(drillshape 1)
\t\t\t(scaleselection 1)
\t\t\t(outputdirectory "")
\t\t)
\t)
)
"""

# KiCad's project lib tables: fp-lib-table carries the ``(version 7)`` header;
# sym-lib-table does not (see kcaa/utils/sym_lib_table_utils.py).
_SYM_LIB_TABLE_SKELETON = "(sym_lib_table\n)\n"
_FP_LIB_TABLE_SKELETON = "(fp_lib_table\n\t(version 7)\n)\n"

_DEFAULT_NETCLASS = {
    "name": "Default",
    "clearance": 0.2,
    "track_width": 0.25,
    "via_diameter": 0.6,
    "via_drill": 0.3,
}


def _schematic_skeleton(root_uuid: str) -> str:
    """Return an empty root schematic carrying *root_uuid*."""
    return (
        "(kicad_sch\n"
        f"\t(version {_SCH_VERSION})\n"
        '\t(generator "eeschema")\n'
        '\t(generator_version "10.0")\n'
        f'\t(uuid "{root_uuid}")\n'
        '\t(paper "A4")\n'
        "\t(lib_symbols)\n"
        "\t(sheet_instances\n"
        '\t\t(path "/"\n'
        '\t\t\t(page "1")\n'
        "\t\t)\n"
        "\t)\n"
        ")\n"
    )


def _project_skeleton(name: str, root_uuid: str) -> str:
    """Return the .kicad_pro JSON text for project *name* and *root_uuid*."""
    data = {
        "board": {"design_settings": {"rules": dict(_KICAD_DEFAULT_DESIGN_RULES)}},
        "meta": {"filename": f"{name}{PROJECT_SUFFIX}", "version": 1},
        "net_settings": {
            "classes": [dict(_DEFAULT_NETCLASS)],
            "netclass_patterns": [],
        },
        "schematic": {
            "top_level_sheets": [
                {"filename": f"{name}.kicad_sch", "uuid": root_uuid},
            ]
        },
    }
    return json.dumps(data, indent=2) + "\n"


def _validate_project_name(name: str) -> str | None:
    """Return an error message when *name* is not a single path component."""
    if not isinstance(name, str) or not name:
        return "Project name must be a non-empty string."
    if name in (".", ".."):
        return f"Project name must be a single path component, got {name!r}."
    if "\x00" in name or "/" in name or "\\" in name:
        return (
            "Project name must be a single path component without '/', '\\' "
            f"or NUL characters, got {name!r}."
        )
    return None


def _sheet_tree(root_schematic: str) -> dict[str, Any]:
    """Build a nested sheet-hierarchy node rooted at *root_schematic*.

    Delegates the recursive walk to the shared
    :func:`~kcaa.tools.sheet_tools._build_sheet_tree` and maps each node
    to the ``{"path", "children"}`` shape.  ``children`` is omitted when
    the sheet has no sub-sheets, so leaves are ``{"path": ...}`` nodes.
    """

    def _map(node: dict[str, Any]) -> dict[str, Any]:
        mapped: dict[str, Any] = {"path": os.path.abspath(node["file"])}
        children = node.get("children")
        if children:
            mapped["children"] = [_map(child) for child in children]
        return mapped

    return _map(_build_sheet_tree(root_schematic))


def register_project_tools(
    mcp: FastMCP,
    tools: Sequence[str] = (
        "list_projects",
        "get_project_structure",
        "open_project",
        "create_project",
    ),
) -> None:
    """Register project management tools with the MCP server.

    Args:
        mcp: The FastMCP server instance
        tools: Names of the project tools to register.  Defaults to all
            four; pass a subset (e.g. ``("get_project_structure",)``) to
            expose individual tools on profiles that should stay lean.

    Raises:
        ValueError: if a name in ``tools`` is not a known project tool.
    """
    registry: dict[str, Any] = {}

    def list_projects() -> list[dict[str, Any]]:
        """Find and list all KiCad projects on this system."""
        logging.info("Executing list_projects tool...")
        projects = find_kicad_projects()
        logging.info(f"list_projects tool returning {len(projects)} projects.")
        return projects

    registry["list_projects"] = list_projects

    def get_project_structure(project_path: str) -> dict[str, Any]:
        """Get the structure and files of a KiCad project.

        Returns the project metadata and flat file set, plus the layout an
        LLM needs to plan cross-file operations without guessing:

        * ``sheets`` — the schematic sheet hierarchy: the root
          ``.kicad_sch`` and every hierarchical sub-sheet reachable through
          ``(sheet ...)`` references, as a nested tree of ``{"path",
          "children"}`` nodes with absolute paths (cycle-free,
          depth-bounded; ``children`` omitted when empty).
        * ``lib_tables`` — project-local ``sym-lib-table`` / ``fp-lib-table``
          paths, or None when absent.

        Args:
            project_path: Path to the KiCad project file (.kicad_pro)

        Returns:
            dict with keys: name, path, directory, files, metadata, sheets,
            lib_tables.
        """
        if not os.path.exists(project_path):
            return {"error": f"Project not found: {project_path}"}

        project_label = project_name(project_path) or os.path.basename(project_path)

        # Get related files
        files = get_project_files(project_path)
        project_file = files.get("project") or project_path
        project_dir = os.path.dirname(project_file)

        # KiCad stores project metadata under the ``meta`` key of the
        # .kicad_pro JSON (``{filename, version}``); surface it as-is.
        metadata = {}
        project_data = load_project_json(project_file)
        if project_data and "meta" in project_data:
            metadata = project_data["meta"]

        # Schematic sheet hierarchy (root + hierarchical sub-sheets)
        sheets: list[dict[str, Any]] = []
        root_sch = files.get("schematic")
        if root_sch:
            sheets.append(_sheet_tree(root_sch))

        sym_lib_table = os.path.join(project_dir, "sym-lib-table")
        fp_lib_table = os.path.join(project_dir, "fp-lib-table")

        return {
            "name": project_label,
            "path": project_path,
            "directory": project_dir,
            "files": files,
            "metadata": metadata,
            "sheets": sheets,
            "lib_tables": {
                "sym_lib_table": sym_lib_table if os.path.isfile(sym_lib_table) else None,
                "fp_lib_table": fp_lib_table if os.path.isfile(fp_lib_table) else None,
            },
        }

    registry["get_project_structure"] = get_project_structure

    def open_project(project_path: str) -> dict[str, Any]:
        """Open a KiCad project in KiCad."""
        return open_kicad_project(project_path)

    registry["open_project"] = open_project

    def create_project(
        project_dir: str,
        name: str,
        *,
        board_layers: int = 2,
        create_lib_tables: bool = False,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Create a minimal KiCad project skeleton in a directory.

        Writes a ``.kicad_pro`` project file, an empty root schematic
        (``.kicad_sch``) and an empty two-layer board (``.kicad_pcb``) that
        the other editing tools accept immediately, so a design can start
        from an empty directory without the KiCad GUI.  The schematic gets a
        fresh project UUID on every creation; the board carries KiCad 10's
        default two-copper-layer stackup (F.Cu/B.Cu plus the standard user
        layers) and no footprints, tracks or graphics.  The project file
        contains the ``meta`` record, KiCad 10's default design-rule
        minimums and a ``Default`` net class (0.2 mm clearance / 0.25 mm
        track width), plus the root sheet entry in
        ``schematic.top_level_sheets`` (filename and UUID matching the
        generated root schematic) so hierarchical sheet tools work
        immediately.

        Re-entry is idempotent: when every target file already exists and
        ``overwrite`` is false, nothing is written and the tool reports the
        files under ``skipped``.  A partially present skeleton is a conflict
        (``success=False``, ``existing`` lists the present files) rather than
        a silent mix of old and new content.  A target path that exists as a
        directory (or any non-file) is refused before anything is written,
        with or without ``overwrite``.

        Args:
            project_dir: Directory that receives the project files.  It is
                validated against the path trust roots and created when it
                does not exist.
            name: File stem for the three project files.  Must be a single
                path component (no ``/``, ``\\`` or NUL; not the special
                names ``.`` or ``..``).
            board_layers: Copper layer count.  Only ``2`` is supported.
                Variable copper stacks are out of scope and tracked in
                issue #457 (``set_board_layer_count``); any other value
                returns an error.
            create_lib_tables: Also write empty project ``sym-lib-table`` and
                ``fp-lib-table`` files.
            overwrite: Replace existing target files, copying each previous
                file to ``<file>.bak`` first.  Without it an existing file is
                never modified.

        Returns:
            On success, ``{"success": True, "project_path": <abs .kicad_pro>,
            "files": {"project", "schematic", "board"}, "created": [...],
            "skipped": [...]}`` (absolute paths; ``created`` is empty on
            idempotent re-entry).  With ``overwrite=True`` the result also
            carries ``"backups": [...]``.  On failure,
            ``{"success": False, "error": ...}`` plus ``"existing"`` for
            conflicts.
        """
        if not isinstance(board_layers, int) or board_layers != 2:
            return {
                "success": False,
                "error": (
                    f"board_layers must be 2 (the default two-layer stackup); "
                    f"got {board_layers!r}. Variable copper-layer counts are "
                    "tracked in issue #457 (set_board_layer_count)."
                ),
            }

        name_error = _validate_project_name(name)
        if name_error is not None:
            return {"success": False, "error": name_error}

        try:
            target_dir = get_default_validator().validate_directory(project_dir, must_exist=False)
        except PathValidationError as exc:
            return {"success": False, "error": f"Invalid project directory: {exc}"}

        if os.path.exists(target_dir) and not os.path.isdir(target_dir):
            return {
                "success": False,
                "error": f"Project path exists and is not a directory: {target_dir}",
            }

        project_path = os.path.join(target_dir, f"{name}{PROJECT_SUFFIX}")
        schematic_path = os.path.join(target_dir, f"{name}.kicad_sch")
        board_path = os.path.join(target_dir, f"{name}.kicad_pcb")
        files = {
            "project": project_path,
            "schematic": schematic_path,
            "board": board_path,
        }

        targets = [project_path, schematic_path, board_path]
        if create_lib_tables:
            targets.append(os.path.join(target_dir, "sym-lib-table"))
            targets.append(os.path.join(target_dir, "fp-lib-table"))

        existing = [path for path in targets if os.path.exists(path)]
        non_files = [path for path in existing if not os.path.isfile(path)]
        if non_files:
            # A directory (or other non-file) at a target path can neither
            # satisfy the skeleton nor be backed up as a file; writing would
            # fail midway, so refuse before touching anything.
            return {
                "success": False,
                "error": (
                    "Project skeleton target path exists but is not a file: "
                    f"{', '.join(non_files)}. Remove or rename these paths and retry."
                ),
                "existing": existing,
            }
        if existing and not overwrite:
            if len(existing) == len(targets):
                return {
                    "success": True,
                    "project_path": project_path,
                    "files": files,
                    "created": [],
                    "skipped": targets,
                }
            return {
                "success": False,
                "error": (
                    f"Project directory already contains {len(existing)} of "
                    f"{len(targets)} skeleton files "
                    f"({', '.join(os.path.basename(path) for path in existing)}). "
                    "Remove them or pass overwrite=True to back them up and replace them."
                ),
                "existing": existing,
            }

        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError as exc:
            return {
                "success": False,
                "error": f"Cannot create project directory {target_dir}: {exc}",
            }

        # Build the contents only once the write is certain: the schematic
        # carries a fresh UUID and must never be generated for a no-op.
        root_uuid = str(uuid.uuid4())
        writes: list[tuple[str, str]] = [
            (project_path, _project_skeleton(name, root_uuid)),
            (schematic_path, _schematic_skeleton(root_uuid)),
            (board_path, _PCB_SKELETON),
        ]
        if create_lib_tables:
            writes.append((os.path.join(target_dir, "sym-lib-table"), _SYM_LIB_TABLE_SKELETON))
            writes.append((os.path.join(target_dir, "fp-lib-table"), _FP_LIB_TABLE_SKELETON))

        backups: list[str] = []
        try:
            for path, text in writes:
                backup = atomic_write_text(path, text, create_backup=overwrite)
                if backup is not None:
                    backups.append(backup)
        except OSError as exc:
            return {"success": False, "error": f"Failed to write project skeleton: {exc}"}

        result: dict[str, Any] = {
            "success": True,
            "project_path": project_path,
            "files": files,
            "created": targets,
            "skipped": [],
        }
        if overwrite:
            result["backups"] = backups
        return result

    registry["create_project"] = create_project

    for name in tools:
        if name not in registry:
            raise ValueError(f"Unknown project tool: {name!r}")
        mcp.tool()(registry[name])
