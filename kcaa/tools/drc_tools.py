"""Design Rule Check (DRC) tools for KiCad PCB files.

``run_drc_check`` runs ``kicad-cli pcb drc`` headlessly and returns the
violations as structured data. It is read-only by default: the board is
never written unless ``persist_refill=True`` on KiCad 10+, which refills
copper zones and saves the refilled board.
"""

import json
import os
from typing import Any

from fastmcp import Context, FastMCP

from kcaa.tools.erc_tools import _SEVERITY_FLAGS
from kcaa.utils.file_utils import get_project_files
from kcaa.utils.kicad_cli import KiCadCLIError, get_kicad_version
from kcaa.utils.net_settings import (
    assign_nets_to_class_in_pro,
    delete_net_class_from_pro,
    remove_nets_from_class_in_pro,
    set_net_class_in_pro,
)
from kcaa.utils.pcb_design_rules import (
    add_custom_rule_to_file,
    get_effective_design_rules_from_file,
    remove_custom_rule_from_file,
    update_design_rules_in_file,
)
from kcaa.utils.secure_subprocess import (
    create_temp_file,
    run_kicad_command,
    run_kicad_command_async,
)


def _refill_zones_supported(version: str | None) -> bool:
    """--refill-zones exists only in KiCad 10+ (absent from the 9.x CLI)."""
    if not version:
        return False
    try:
        return int(version.split(".")[0]) >= 10
    except (ValueError, IndexError):
        return False


def _flatten_drc_report(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten the three flat violation buckets of a kicad-cli DRC report."""
    violations: list[dict[str, Any]] = []
    for bucket in ("violations", "unconnected_items", "schematic_parity"):
        for v in report.get(bucket, []) or []:
            items = []
            for it in v.get("items", []) or []:
                pos = it.get("pos") or {}
                items.append(
                    {
                        "description": it.get("description", ""),
                        "x": pos.get("x"),
                        "y": pos.get("y"),
                        "uuid": it.get("uuid", ""),
                    }
                )
            violations.append(
                {
                    "type": v.get("type", ""),
                    "severity": v.get("severity", ""),
                    "excluded": bool(v.get("excluded", False)),
                    "comment": v.get("comment", ""),
                    "description": v.get("description", ""),
                    "category": bucket,
                    "layer": v.get("layer", ""),
                    "pos": v.get("pos"),
                    "items": items,
                }
            )
    return violations


def build_drc_command(
    pcb: str,
    out_path: str,
    *,
    severity: str = "default",
    schematic_parity: bool = False,
    all_track_errors: bool = False,
    refill_zones: bool = False,
    persist_refill: bool = False,
) -> list[str]:
    """Build the headless ``kicad-cli pcb drc`` argument list.

    Shared by ``run_drc_check`` and the routing feedback loop so both use
    the same command shape.  ``severity`` must be a key of
    ``_SEVERITY_FLAGS``.
    """
    command = [
        "pcb",
        "drc",
        pcb,
        "--format",
        "json",
        "--output",
        out_path,
        *_SEVERITY_FLAGS[severity],
    ]
    if schematic_parity:
        command.append("--schematic-parity")
    if all_track_errors:
        command.append("--all-track-errors")
    if refill_zones or persist_refill:
        command.append("--refill-zones")
    if persist_refill:
        command.append("--save-board")
    return command


def run_drc_headless(
    pcb: str,
    *,
    severity: str = "default",
    schematic_parity: bool = False,
    all_track_errors: bool = False,
) -> dict[str, Any]:
    """Run headless DRC synchronously and return flattened violations.

    Synchronous counterpart of ``run_drc_check`` for worker threads (the
    routing feedback loop runs inside a board-lock worker and cannot await).
    Reuses the exact same command builder and ``_flatten_drc_report``
    parser.  Read-only: refill/persist options are not exposed here.

    Returns ``{"success": True, "violations": [...], "violation_count",
    "error_count", "warning_count", "exclusion_count", "kicad_version",
    "source", "coordinate_units"}`` or ``{"success": False, "error": str}``.
    """
    if severity not in _SEVERITY_FLAGS:
        return {"success": False, "error": f"Invalid severity '{severity}'"}
    out_path = create_temp_file(suffix=".json", prefix="kcaa_drc_")
    command = build_drc_command(
        pcb,
        out_path,
        severity=severity,
        schematic_parity=schematic_parity,
        all_track_errors=all_track_errors,
    )
    try:
        try:
            result = run_kicad_command(
                command,
                input_files=[pcb],
                output_files=[out_path],
                timeout=300.0,
            )
        except KiCadCLIError as exc:
            return {"success": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - surface CLI failures
            return {"success": False, "error": f"DRC failed: {exc}"}
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            return {
                "success": False,
                "error": f"kicad-cli pcb drc failed (exit {result.returncode}): {stderr}",
            }
        try:
            with open(out_path, encoding="utf-8") as f:
                text = f.read()
        except OSError as exc:
            return {"success": False, "error": f"Failed to read DRC report: {exc}"}
        if not text.strip():
            return {"success": False, "error": "kicad-cli produced no DRC report"}
        try:
            report = json.loads(text)
        except json.JSONDecodeError as exc:
            return {"success": False, "error": f"Failed to read DRC report: {exc}"}
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass

    violations = _flatten_drc_report(report)
    error_count = sum(1 for v in violations if v["severity"] == "error" and not v["excluded"])
    warning_count = sum(1 for v in violations if v["severity"] == "warning" and not v["excluded"])
    exclusion_count = sum(1 for v in violations if v["excluded"])
    return {
        "success": True,
        "violation_count": len(violations),
        "error_count": error_count,
        "warning_count": warning_count,
        "exclusion_count": exclusion_count,
        "violations": violations,
        "kicad_version": report.get("kicad_version", ""),
        "source": report.get("source", ""),
        "coordinate_units": report.get("coordinate_units", "mm"),
    }


async def run_drc_check_impl(
    project_path: str,
    severity: str = "default",
    schematic_parity: bool = False,
    all_track_errors: bool = False,
    refill_zones: bool = False,
    persist_refill: bool = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Run KiCad's Design Rule Check (DRC) on a PCB.

    Runs ``kicad-cli pcb drc`` headlessly (no GUI, no IPC socket needed)
    and returns the violations as structured data. The check is read-only
    by default: the board is never written unless ``persist_refill=True``.

    Args:
        project_path: Path to the KiCad project file (.kicad_pro), or to
            a file inside the project; the board is resolved through
            ``get_project_files``.
        severity: Which violations to report: "default" (errors +
            warnings), "all" (also excluded), "error" (errors only), or
            "warning" (warnings only).
        schematic_parity: Also compare the board against the schematic
            (``--schematic-parity``). Off by default.
        all_track_errors: Report every error per track instead of only
            the first one (``--all-track-errors``). Off by default.
        refill_zones: Refill copper zones before checking
            (``--refill-zones``). Requires KiCad 10 or later; the refill
            happens in memory and does not modify the board on disk
            unless ``persist_refill`` is also set.
        persist_refill: Refill copper zones and write the refilled board
            back to disk (``--refill-zones`` + ``--save-board``). Implies
            ``refill_zones``. Requires KiCad 10 or later; an older CLI
            gets a structured error instead of a silent no-write. Off by
            default, which keeps the call strictly read-only.
        ctx: MCP context for progress reporting.

    Returns:
        dict with keys: success (bool), violation_count (int),
        error_count, warning_count, exclusion_count, violations (list of
        {type, severity, excluded, comment, description, category, layer,
        pos, items:[{description, x, y, uuid}]}), pcb_file, kicad_version,
        source, coordinate_units, board_written (bool: this call wrote
        the board file, whose path is ``pcb_file``), refill_applied
        (bool: the CLI refilled copper zones). On failure after the
        version gate: {success: False, error: str, board_written: False,
        refill_applied: False}. The earlier severity/project/PCB
        validation failures return {success: False, error: str} without
        the two new fields.
    """
    if severity not in _SEVERITY_FLAGS:
        return {
            "success": False,
            "error": (
                f"Invalid severity '{severity}'. Must be one of: "
                f"{', '.join(sorted(_SEVERITY_FLAGS))}"
            ),
        }
    if not os.path.exists(project_path):
        return {"success": False, "error": f"Project not found: {project_path}"}

    try:
        files = get_project_files(project_path)
    except (ValueError, FileNotFoundError) as exc:
        return {"success": False, "error": str(exc)}

    pcb = files.get("pcb")
    if not pcb or not os.path.isfile(pcb):
        return {"success": False, "error": "PCB file not found in project"}

    # --refill-zones only exists in KiCad 10+; gate before doing any work
    # so an unsupported CLI leaves no temporary files behind.
    # persist_refill writes the board, so it must never silently degrade.
    refill_requested = refill_zones or persist_refill
    if refill_requested:
        version = get_kicad_version()
        if not _refill_zones_supported(version):
            requested_arg = "persist_refill" if persist_refill else "refill_zones"
            return {
                "success": False,
                "error": (
                    f"{requested_arg} requires KiCad 10 or later (detected: {version or 'unknown'})"
                ),
                "board_written": False,
                "refill_applied": False,
            }

    if ctx is not None:
        ctx.info(f"Running DRC (headless kicad-cli) on {pcb}")
        await ctx.report_progress(10, 100)

    out_path = create_temp_file(suffix=".json", prefix="kcaa_drc_")
    command = build_drc_command(
        pcb,
        out_path,
        severity=severity,
        schematic_parity=schematic_parity,
        all_track_errors=all_track_errors,
        refill_zones=refill_requested,
        persist_refill=persist_refill,
    )

    # Deliberately omit --exit-code-violations so a board with violations
    # still exits 0; a nonzero code then signals a real failure.
    # The tool is read-only by default: upstream JobExportDrc only writes
    # the board when BOTH --refill-zones and --save-board are set, so
    # --save-board is passed only for an explicit persist_refill=True.
    try:
        try:
            result = await run_kicad_command_async(
                command,
                input_files=[pcb],
                output_files=[out_path],
                timeout=300.0,
            )
        except KiCadCLIError as exc:
            return {
                "success": False,
                "error": str(exc),
                "board_written": False,
                "refill_applied": False,
            }
        except Exception as exc:  # noqa: BLE001 — surface CLI/subprocess failures
            return {
                "success": False,
                "error": f"DRC failed: {exc}",
                "board_written": False,
                "refill_applied": False,
            }

        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            return {
                "success": False,
                "error": f"kicad-cli pcb drc failed (exit {result.returncode}): {stderr}",
                "board_written": False,
                "refill_applied": False,
            }

        try:
            with open(out_path, encoding="utf-8") as f:
                text = f.read()
        except OSError as exc:
            return {
                "success": False,
                "error": f"Failed to read DRC report: {exc}",
                "board_written": False,
                "refill_applied": False,
            }
        if not text.strip():
            return {
                "success": False,
                "error": "kicad-cli produced no DRC report",
                "board_written": False,
                "refill_applied": False,
            }
        try:
            report = json.loads(text)
        except json.JSONDecodeError as exc:
            return {
                "success": False,
                "error": f"Failed to read DRC report: {exc}",
                "board_written": False,
                "refill_applied": False,
            }
    finally:
        # Always clean up the temp report, including on the error returns above.
        try:
            os.unlink(out_path)
        except OSError:
            pass

    violations = _flatten_drc_report(report)
    # Excluded markers keep their underlying severity but must not count as
    # live errors/warnings; they are tallied separately.
    error_count = sum(1 for v in violations if v["severity"] == "error" and not v["excluded"])
    warning_count = sum(1 for v in violations if v["severity"] == "warning" and not v["excluded"])
    exclusion_count = sum(1 for v in violations if v["excluded"])

    if ctx is not None:
        await ctx.report_progress(100, 100)
        ctx.info(
            f"DRC complete: {error_count} error(s), {warning_count} warning(s), "
            f"{exclusion_count} excluded"
        )

    return {
        "success": True,
        "violation_count": len(violations),
        "error_count": error_count,
        "warning_count": warning_count,
        "exclusion_count": exclusion_count,
        "violations": violations,
        "pcb_file": pcb,
        "kicad_version": report.get("kicad_version", ""),
        "source": report.get("source", ""),
        "coordinate_units": report.get("coordinate_units", "mm"),
        "board_written": bool(persist_refill),
        "refill_applied": bool(refill_requested),
    }


def register_drc_tools(mcp: FastMCP) -> None:
    """Register DRC tools with the MCP server.

    Args:
        mcp: The FastMCP server instance
    """

    @mcp.tool()
    async def run_drc_check(
        project_path: str,
        severity: str = "default",
        schematic_parity: bool = False,
        all_track_errors: bool = False,
        refill_zones: bool = False,
        persist_refill: bool = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Run KiCad's Design Rule Check (DRC) on a PCB.

        Runs ``kicad-cli pcb drc`` headlessly (no GUI, no IPC socket needed)
        and returns the violations as structured data. The check is read-only
        by default: the board is never written unless ``persist_refill=True``.

        Args:
            project_path: Path to the KiCad project file (.kicad_pro), or to
                a file inside the project; the board is resolved through
                ``get_project_files``.
            severity: Which violations to report: "default" (errors +
                warnings), "all" (also excluded), "error" (errors only), or
                "warning" (warnings only).
            schematic_parity: Also compare the board against the schematic
                (``--schematic-parity``). Off by default.
            all_track_errors: Report every error per track instead of only
                the first one (``--all-track-errors``). Off by default.
            refill_zones: Refill copper zones before checking
                (``--refill-zones``). Requires KiCad 10 or later; the refill
                happens in memory and does not modify the board on disk
                unless ``persist_refill`` is also set.
            persist_refill: Refill copper zones and write the refilled board
                back to disk (``--refill-zones`` + ``--save-board``). Implies
                ``refill_zones``. Requires KiCad 10 or later; an older CLI
                gets a structured error instead of a silent no-write. Off by
                default, which keeps the call strictly read-only.
            ctx: MCP context for progress reporting.

        Returns:
            dict with keys: success (bool), violation_count (int),
            error_count, warning_count, exclusion_count, violations (list of
            {type, severity, excluded, comment, description, category, layer,
            pos, items:[{description, x, y, uuid}]}), pcb_file, kicad_version,
            source, coordinate_units, board_written (bool: this call wrote
            the board file, whose path is ``pcb_file``), refill_applied
            (bool: the CLI refilled copper zones). On failure after the
            version gate: {success: False, error: str, board_written: False,
            refill_applied: False}. The earlier severity/project/PCB
            validation failures return {success: False, error: str} without
            the two new fields.
        """
        return await run_drc_check_impl(
            project_path,
            severity=severity,
            schematic_parity=schematic_parity,
            all_track_errors=all_track_errors,
            refill_zones=refill_zones,
            persist_refill=persist_refill,
            ctx=ctx,
        )

    @mcp.tool()
    def get_effective_design_rules(project_path: str) -> dict[str, Any]:
        """Get all design constraints for a KiCad project.

        Returns a unified view with three sections:

        * ``design_rules`` — global minimums (clearance, track width,
          via sizes, etc.) from the project file's
          ``board.design_settings.rules`` section (``.kicad_pro``). These
          are checked against **all** objects during DRC.
        * ``net_classes`` — per-netclass working values (clearance, track
          width, via sizes, diff-pair dimensions). Each entry includes a
          ``nets`` list of assigned net names.
        * ``custom_rules`` — additional conditional DRC rules. Each rule
          carries a ``constraints`` list (every constraint the rule
          declares, with its ``type`` and ``min``/``max``/``opt``/``args``).

        **All layers are checked independently during DRC** — violating
        any one triggers an error.

        Args:
            project_path: Path to the KiCad project file (.kicad_pro)

        Returns:
            Dictionary with ``design_rules``, ``net_classes``,
            and ``custom_rules`` keys.
        """
        if not os.path.exists(project_path):
            return {"success": False, "error": f"Project not found: {project_path}"}

        files = get_project_files(project_path)
        if "pcb" not in files:
            return {"success": False, "error": "PCB file not found in project"}

        return get_effective_design_rules_from_file(files["pcb"])

    @mcp.tool()
    def set_design_rules(project_path: str, rules: dict[str, float]) -> dict[str, Any]:
        """Update board-level design rule minimums (global hard floor).

        Only the fields provided in *rules* are modified.  A ``.bak``
        backup is created automatically.

        If the project has no ``board.design_settings.rules`` section,
        it is created from KiCad 10's default values before the requested
        fields are applied — no need to open Board Setup in KiCad first.

        These are **global minimums** checked against all objects during
        DRC.  To change per-netclass working values, use ``set_net_class_rules``.

        Args:
            project_path: Path to the KiCad project file (.kicad_pro)
            rules: Dict mapping field names to new values in millimeters.

        Returns:
            Dictionary with ``updated`` list of changes and ``backup_path``.
            When the rules section had to be created, the result also
            contains ``bootstrapped: True`` and a ``warning`` stating that
            KiCad defaults were used and should be reviewed.
        """
        if not os.path.exists(project_path):
            return {"success": False, "error": f"Project not found: {project_path}"}

        return update_design_rules_in_file(project_path, rules)

    @mcp.tool()
    def set_net_class_rules(
        project_path: str,
        class_name: str,
        updates: dict[str, float],
    ) -> dict[str, Any]:
        """Update a net class's design parameters in the project file.

        Net classes define working values (clearance, track width, via sizes,
        diff-pair dimensions) for nets in that class.  These are checked
        **in addition to** the board-level minimums — violating either
        triggers a DRC error.

        If the net class does not exist, it is **automatically created**
        using the Default net class values as a baseline, then the provided
        *updates* are applied on top.  Specify only the fields you want to
        override — all others inherit from Default.

        Use ``get_design_rules`` to see current net class values before
        modifying.

        Valid fields: ``clearance``, ``track_width``, ``via_diameter``,
        ``via_drill``, ``microvia_diameter``, ``microvia_drill``,
        ``diff_pair_width``, ``diff_pair_gap``, ``diff_pair_via_gap``.

        Args:
            project_path: Path to the KiCad project file (.kicad_pro)
            class_name: Net class name (e.g. ``"Default"``, ``"HV"``)
            updates: Dict mapping field names to new values in millimeters.

        Returns:
            Dictionary with ``updated`` list of changes and ``backup_path``.
            Includes ``"created": true`` when the net class was auto-created.
        """
        if not os.path.exists(project_path):
            return {"success": False, "error": f"Project not found: {project_path}"}

        return set_net_class_in_pro(project_path, class_name, updates)

    @mcp.tool()
    def assign_nets_to_class(
        project_path: str,
        class_name: str,
        nets: list[str],
    ) -> dict[str, Any]:
        """Assign nets to a net class in the project file.

        Adds exact-match entries to ``net_settings.netclass_patterns`` so each
        listed net appears in the **Members** tab of Board Setup → Net Classes
        and receives the class's design constraints (clearance, track width,
        via size, etc.).

        If a net was previously assigned to a different class, the old pattern
        is **removed** (net is moved to the new class).

        Nets already in the target class are silently skipped (returned in
        ``existing``).  Use this after ``set_net_class_rules`` to make the
        class constraints apply to specific nets.

        Args:
            project_path: Path to the KiCad project file (.kicad_pro)
            class_name: Net class name to assign nets to (e.g. ``"VBUS"``)
            nets: List of net names (e.g. ``["/tp4056/VBUS", "VCC_SYS"]``)

        Returns:
            Dictionary with ``assigned`` (newly assigned nets),
            ``existing`` (already assigned), and ``backup_path``.
        """
        if not os.path.exists(project_path):
            return {"success": False, "error": f"Project not found: {project_path}"}

        return assign_nets_to_class_in_pro(project_path, class_name, nets)

    @mcp.tool()
    def remove_nets_from_class(
        project_path: str,
        class_name: str,
        nets: list[str],
    ) -> dict[str, Any]:
        """Remove nets from a net class, reverting them to Default.

        Deletes exact-match entries from ``net_settings.netclass_patterns``
        so the listed nets no longer receive the class's design constraints.
        After removal, nets fall back to the Default net class.

        Nets not currently in the specified class are silently skipped
        (returned in ``not_found``).

        Args:
            project_path: Path to the KiCad project file (.kicad_pro)
            class_name: Net class name to remove nets from (e.g. ``"VBUS"``)
            nets: List of net names (e.g. ``["/tp4056/VBUS"]``)

        Returns:
            Dictionary with ``removed`` (nets taken out of the class),
            ``not_found`` (nets not in the class), and ``backup_path``.
        """
        if not os.path.exists(project_path):
            return {"success": False, "error": f"Project not found: {project_path}"}

        return remove_nets_from_class_in_pro(project_path, class_name, nets)

    @mcp.tool()
    def delete_net_class(project_path: str, class_name: str) -> dict[str, Any]:
        """Delete a net class definition from the project file.

        Removes the net class entry and cleans up all net assignments
        pointing to it — those nets revert to the Default net class.
        A ``.bak`` backup is created automatically.

        The ``"Default"`` net class cannot be deleted.  Use
        ``remove_nets_from_class`` first if you only want to move nets
        out of a class while keeping the class definition.

        Args:
            project_path: Path to the KiCad project file (.kicad_pro)
            class_name: Name of the net class to delete (e.g. ``"Power"``)

        Returns:
            Dictionary with ``deleted``, ``cleared_patterns``, and
            ``backup_path`` keys, or error.
        """
        if not os.path.exists(project_path):
            return {"success": False, "error": f"Project not found: {project_path}"}

        return delete_net_class_from_pro(project_path, class_name)

    @mcp.tool()
    def add_custom_rule(
        project_path: str,
        name: str,
        condition: str,
        constraint_type: str,
        value: float | None = None,
        severity: str = "error",
        min: float | None = None,
        max: float | None = None,
    ) -> dict[str, Any]:
        """Add a custom design rule to the ``.kicad_dru`` file.

        Custom rules use KiCad's constraint DSL to target specific objects
        (nets, layers, etc.).  Common constraint types include
        ``clearance``, ``track_width``, ``hole_size``, ``annular_width``,
        ``courtyard_clearance``, ``length``, and ``skew``.

        Example condition: ``"A.NetClass == 'HV'"`` (apply to nets in
        the HV net class).

        Write a rule in exactly one of two shapes:

        * ``value`` only — a single ``(min <value>mm)`` constraint, as before.
        * ``min`` and/or ``max`` — explicit bounds, e.g.
          ``(constraint length (min 40mm) (max 42mm))``.

        Passing both ``value`` and a bound, or neither, is a hard error and
        nothing is written.  ``True``/``False`` is not accepted as a number.

        Args:
            project_path: Path to the KiCad project file (.kicad_pro)
            name: Human-readable name for the rule
            condition: Lisp-style condition expression
            constraint_type: Type of constraint to enforce
            value: Constraint value in millimeters (single-value form).
                Mutually exclusive with ``min``/``max``.
            severity: ``"error"``, ``"warning"``, ``"ignore"``, or
                      ``"exclusion"`` (default: ``"error"``)
            min: Lower bound in millimeters
            max: Upper bound in millimeters

        Returns:
            Dictionary with the created rule and ``backup_path``, or a
            structured ``success: false`` error with nothing written.
        """
        if not os.path.exists(project_path):
            return {"success": False, "error": f"Project not found: {project_path}"}

        files = get_project_files(project_path)
        if "pcb" not in files:
            return {"success": False, "error": "PCB file not found in project"}

        return add_custom_rule_to_file(
            files["pcb"],
            name,
            condition,
            constraint_type,
            value=value,
            severity=severity,
            min=min,
            max=max,
        )

    @mcp.tool()
    def del_custom_rule(project_path: str, rule_name: str) -> dict[str, Any]:
        """Remove a custom design rule by name from the ``.kicad_dru`` file.

        A ``.bak`` backup is created automatically.

        Args:
            project_path: Path to the KiCad project file (.kicad_pro)
            rule_name: Name of the custom rule to remove (matches the name
                       argument from ``add_custom_rule``).

        Returns:
            Dictionary with ``removed`` and ``backup_path`` keys, or error.
        """
        if not os.path.exists(project_path):
            return {"success": False, "error": f"Project not found: {project_path}"}

        files = get_project_files(project_path)
        if "pcb" not in files:
            return {"success": False, "error": "PCB file not found in project"}

        return remove_custom_rule_from_file(files["pcb"], rule_name)
