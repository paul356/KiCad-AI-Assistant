"""PCB stackup write tool.

Exposes :func:`kcaa.router.stackup_write.set_stackup_layer` over MCP.  The
tool edits only the thickness and relative permittivity of an existing
``(layer ...)`` record in the board's ``(setup (stackup ...))`` block, so the
read-only length and impedance tools immediately see the corrected stackup.
No layer is added, removed, or reordered.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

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
