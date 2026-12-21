"""PCB stackup write tools.

Exposes :func:`kcaa.router.stackup_write.set_stackup_layer` (thickness and
relative permittivity of an existing stackup layer) and
:func:`kcaa.router.layer_count_write.set_board_layer_count` (copper layer
count and layer roles, with the matching ``(layers ...)`` table and
``(setup (stackup ...))`` block updated together) over MCP.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from kcaa.router.layer_count_write import (
    set_board_layer_count as _set_board_layer_count,
)
from kcaa.router.stackup_write import set_stackup_layer as _set_stackup_layer


def register_pcb_stackup_tools(mcp: FastMCP) -> None:
    """Register the stackup write tool with the MCP server."""

    @mcp.tool()
    def set_stackup_layer(
        pcb_path: str,
        layer_name: str,
        thickness_mm: float | None = None,
        epsilon_r: float | None = None,
    ) -> dict[str, Any]:
        """Edit one existing stackup layer's thickness and/or relative permittivity.

        Format-preserving: only the target ``(layer ...)`` record's
        ``(thickness ...)`` / ``(epsilon_r ...)`` value(s) change; every other
        byte of the ``.kicad_pcb`` file is kept and a real change is written
        atomically with a ``.bak`` backup.  Writing a value the record already
        declares is a no-op (``changed: false``, no backup rotation).  At least
        one of *thickness_mm* / *epsilon_r* is required.  The layer must already
        exist — this tool never creates, removes, or reorders stackup layers.
        ``epsilon_r`` only applies to a dielectric record (core/prepreg); it is
        refused on copper and other layers.  A board without a
        ``(stackup ...)`` block is refused with an error telling the user to
        define one in KiCad.

        Board thickness is NOT written to ``(general (thickness ...))``: the
        reported board thickness stays the derived sum of the stackup's
        copper and dielectric thicknesses (``thickness_source="stackup"``),
        so editing a dielectric thickness changes the derived thickness and
        the impedance/length results.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            layer_name: Existing stackup layer record name, e.g.
                ``"dielectric 1"``.
            thickness_mm: New thickness in mm; must be > 0.
            epsilon_r: New relative permittivity; must be >= 1 and only applies
                to a dielectric layer.

        Returns:
            On success a dict with ``pcb_path``, ``backup_path`` (``None`` on a
            no-op), ``layer_name``, ``changed``, the resulting
            ``thickness_mm`` / ``epsilon_r``, the derived ``board_thickness_mm``
            and its ``thickness_source``.  On failure ``{"error": "<message>"}``;
            the file is unchanged.
        """
        return _set_stackup_layer(pcb_path, layer_name, thickness_mm, epsilon_r)

    @mcp.tool()
    def set_board_layer_count(
        pcb_path: str,
        layer_count: int,
        *,
        dielectric_thickness_mm: float | None = None,
        epsilon_r: float | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Change copper layer count and layer roles to a 2/4/6-layer preset.

        This tool changes the board's **layer count and layer roles** and
        keeps the ``(layers ...)`` table and the ``(setup (stackup ...))``
        block in sync; :func:`set_stackup_layer` changes only the
        **thickness** and **relative permittivity** of existing stackup
        layers.  They are complementary and non-overlapping.

        Presets (verified against KiCad 10): 2 layers = F.Cu/B.Cu signal;
        4 layers = F.Cu signal, In1.Cu/In2.Cu power, B.Cu signal; 6 layers =
        F.Cu signal, In1.Cu power, In2.Cu/In3.Cu signal, In4.Cu power, B.Cu
        signal.  Any other count is rejected.  A board without a
        ``(stackup ...)`` block gets a standard FR4 stackup created; an
        existing block is rewritten in place.  Defaults are 0.035 mm copper,
        FR4 material, ``epsilon_r`` 4.5 and loss tangent 0.02, with
        dielectric profiles: 2 layers core 1.53 mm; 4 layers prepreg 0.2 /
        core 1.06 / prepreg 0.2 mm; 6 layers prepreg 0.2 / core 0.4 /
        prepreg 0.2 / core 0.4 / prepreg 0.2 mm.  When
        *dielectric_thickness_mm* or *epsilon_r* is supplied it replaces
        every dielectric's value.

        Reducing the layer count is refused when tracks, arcs, vias, pads or
        zones still reference a layer that would be removed; the response
        lists the conflicting objects and leaves the file untouched.  A
        target count equal to the current count is a no-op (``changed:
        false``, bytes unchanged).  Writes are format-preserving and atomic
        with a ``.bak`` backup.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            layer_count: Target copper layer count; only 2, 4 or 6.
            dielectric_thickness_mm: Optional thickness in mm (> 0) for every
                dielectric in the target stackup.
            epsilon_r: Optional relative permittivity (>= 1) for every
                dielectric in the target stackup.
            dry_run: Default true; report the planned changes without
                writing the board.  Pass false to write.

        Returns:
            A dict with ``success``, ``changed``, ``dry_run``,
            ``layer_count``, ``layers``, ``stackup``, ``backup`` and
            ``errors`` (plus ``added_layers`` / ``removed_layers``).  On
            failure ``success`` is false, ``errors`` is structured and the
            board file is unchanged; removal conflicts add ``conflicts``.
        """
        return _set_board_layer_count(
            pcb_path,
            layer_count,
            dielectric_thickness_mm=dielectric_thickness_mm,
            epsilon_r=epsilon_r,
            dry_run=dry_run,
        )
