"""
PCB impedance query and width/gap solver tools.

Read-only: both tools read the board file, its declared stackup and (when a
net or netclass is named) the project's net classes, then evaluate the
closed-form models of :mod:`kcaa.router.impedance`.  Neither tool writes the
board, a rule, or a netclass — a solved width/gap is a *recommendation* the
author applies in KiCad.
"""

from __future__ import annotations

import math
from typing import Any

from fastmcp import FastMCP

from kcaa.router.impedance import (
    DEFAULT_COPPER_MM,
    ImpedanceError,
    diff_microstrip,
    diff_stripline,
    embedded_microstrip,
    layer_geometry,
    microstrip_hj,
    solve_gap_for_zdiff,
    solve_width_for_z0,
    solve_width_for_zdiff,
    symmetric_stripline,
)
from kcaa.router.length import (
    DEFAULT_EPS_R,
    Stackup,
    _copper_layers,
    _net_name,
    arc_length_mm,
    parse_stackup,
)
from kcaa.utils.net_pairs import load_net_settings, resolve_net_classes
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.project_resolution import find_project_file
from kcaa.utils.sexp_utils import sym_str as _sym

#: Netclass fields this module reads and reports.
_NETCLASS_FIELDS = ("track_width", "diff_pair_width", "diff_pair_gap", "diff_pair_via_gap")

_NOTE = "rules are author-controlled; this tool never writes rules"


# ---------------------------------------------------------------------------
# Board reading
# ---------------------------------------------------------------------------


def _child(node: list, tag: str) -> list | None:
    for item in node:
        if isinstance(item, list) and len(item) >= 2 and _sym(item[0]) == tag:
            return item
    return None


def _child_str(node: list, tag: str) -> str | None:
    sub = _child(node, tag)
    return None if sub is None else _sym(sub[1])


def _child_float(node: list, tag: str) -> float | None:
    sub = _child(node, tag)
    if sub is None:
        return None
    try:
        return float(sub[1])
    except (IndexError, TypeError, ValueError):
        return None


def _child_xy(node: list, tag: str) -> tuple[float, float] | None:
    sub = _child(node, tag)
    if sub is None or len(sub) < 3:
        return None
    try:
        return float(sub[1]), float(sub[2])
    except (TypeError, ValueError):
        return None


def _written_widths(data: list, net: str, layer: str) -> list[tuple[float, float]]:
    """``(length_mm, width_mm)`` for every written segment/arc of net on layer."""
    out: list[tuple[float, float]] = []
    for node in data:
        if not (isinstance(node, list) and node):
            continue
        tag = _sym(node[0])
        if tag not in ("segment", "arc"):
            continue
        if _net_name(node) != net or _child_str(node, "layer") != layer:
            continue
        width = _child_float(node, "width")
        if width is None or width <= 0:
            continue
        start = _child_xy(node, "start")
        end = _child_xy(node, "end")
        if start is None or end is None:
            continue
        if tag == "segment":
            length = math.hypot(end[0] - start[0], end[1] - start[1])
        else:
            mid = _child_xy(node, "mid")
            if mid is None:
                continue
            length = arc_length_mm(start, mid, end)
        out.append((length, width))
    return out


def _dominant_width(pairs: list[tuple[float, float]]) -> tuple[float | None, tuple[str, ...]]:
    """The one written width, or the length-weighted dominant one."""
    if not pairs:
        return None, ()
    totals: dict[float, float] = {}
    for length, width in pairs:
        key = round(width, 6)
        totals[key] = totals.get(key, 0.0) + max(length, 0.0)
    if len(totals) == 1:
        (width,) = totals
        return width, ()
    width = max(totals.items(), key=lambda item: (item[1], item[0]))[0]
    return width, ("multiple_widths",)


def _numeric_field(fields: dict, key: str) -> float | None:
    value = fields.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _resolve_netclass(
    pcb_path: str, net: str | None, netclass: str | None
) -> tuple[str | None, dict, str | None]:
    """The class named explicitly, else the class the net is assigned to.

    Returns ``(name, fields, error)``.  A named class the project does not
    declare is an error (``"unknown_netclass"``), never an empty class: echoing
    the requested name back with no dimensions would hide the typo.
    """
    if net is None and netclass is None:
        return None, {}, None
    pro_path = find_project_file(pcb_path)
    settings = (load_net_settings(pro_path) if pro_path is not None else None) or {}
    classes = _class_table(settings)
    if netclass is not None:
        if netclass not in classes:
            return None, {}, "unknown_netclass"
        return netclass, classes[netclass], None
    if net is None:
        return None, {}, None
    name = resolve_net_classes(settings, [net]).get(net)
    if name is None:
        return None, {}, None
    return name, classes.get(name, {}), None


def _class_table(settings: dict) -> dict[str, dict]:
    classes: dict[str, dict] = {}
    for entry in settings.get("classes", []):
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            classes[entry["name"]] = entry
    return classes


def _fields_snapshot(fields: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for key in _NETCLASS_FIELDS:
        value = _numeric_field(fields, key)
        if value is not None:
            out[key] = round(value, 6)
    return out


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------


def _derive_geometry(
    data: list,
    stackup: Stackup,
    layer: str,
    *,
    h_mm: float | None,
    er: float | None,
    t_mm: float | None,
    cover_mm: float | None,
    b_mm: float | None,
) -> dict:
    """Merge explicit overrides with the stackup-derived geometry.

    Explicit values win field by field; whatever is not explicit still comes
    from the stackup, so ``geometry_source`` is ``"explicit"`` as soon as one
    override is given and ``"stackup"``/``"default"`` otherwise.
    """
    copper_layers = _copper_layers(data)
    if layer not in copper_layers:
        raise ImpedanceError(f"{layer!r} is not a copper layer of this board")
    explicit = any(value is not None for value in (h_mm, er, t_mm, cover_mm, b_mm))
    try:
        derived = layer_geometry(stackup, layer, copper_layers=copper_layers)
    except ImpedanceError:
        if not explicit:
            raise
        derived = None

    h = h_mm if h_mm is not None else (derived.h_mm if derived is not None else None)
    b = b_mm if b_mm is not None else (derived.b_mm if derived is not None else None)
    cover = (
        cover_mm if cover_mm is not None else (derived.cover_mm if derived is not None else None)
    )
    er_value = er if er is not None else (derived.er if derived is not None else None)
    t = t_mm if t_mm is not None else (derived.t_mm if derived is not None else None)

    defaulted: list[str] = []
    if t is None:
        t = DEFAULT_COPPER_MM
        defaulted.append("copper_thickness_defaulted")
    if er_value is None:
        er_value = DEFAULT_EPS_R
        defaulted.append("eps_defaulted")

    if b is not None:
        model = "symmetric_stripline"
    elif cover is not None:
        model = "embedded_microstrip"
    else:
        model = "microstrip_hj"
    if model != "symmetric_stripline" and h is None:
        raise ImpedanceError("missing_h_mm")

    if explicit:
        # Keep what still applies: a token is dropped when the caller supplied
        # the field it describes, or when the chosen model no longer takes any
        # field from the stackup at all.  The no-stackup er default is
        # signalled only by eps_source_default, so it is kept unless er itself
        # is given.
        if model == "symmetric_stripline":
            supplied = (b_mm, er, t_mm)
        elif model == "embedded_microstrip":
            supplied = (h_mm, cover_mm, er, t_mm)
        else:
            supplied = (h_mm, er, t_mm)
        used_derived = derived is not None and any(value is None for value in supplied)
        warnings = list(derived.warnings) if used_derived else []
        if t_mm is not None:
            warnings = [warning for warning in warnings if warning != "copper_thickness_defaulted"]
        if er is not None:
            warnings = [
                warning
                for warning in warnings
                if warning != "eps_defaulted" and not warning.startswith("eps_source_")
            ]
        if h_mm is not None or b_mm is not None:
            warnings = [
                warning
                for warning in warnings
                if warning != "no_stackup_default_geometry"
                and not warning.startswith("thickness_source_")
            ]
        warnings.extend(warning for warning in defaulted if warning not in warnings)
        source = "explicit"
    else:
        warnings = list(derived.warnings)
        source = derived.geometry_source

    return {
        "model": model,
        "h_mm": h,
        "b_mm": b,
        "cover_mm": cover,
        "er": er_value,
        "t_mm": t,
        "geometry_source": source,
        "warnings": tuple(warnings),
    }


def _solver_geometry(geometry: dict) -> dict:
    """Only the keys the single-ended model needs (the solver's contract)."""
    model = geometry["model"]
    out: dict[str, float | str] = {
        "model": model,
        "er": geometry["er"],
        "t_mm": geometry["t_mm"],
    }
    if model == "symmetric_stripline":
        out["b_mm"] = geometry["b_mm"]
    else:
        out["h_mm"] = geometry["h_mm"]
        if model == "embedded_microstrip":
            out["cover_mm"] = geometry["cover_mm"]
    return out


def _evaluate(geometry: dict, width_mm: float, gap_mm: float | None):
    """Call the matching model; ``gap_mm`` selects the differential form."""
    model = geometry["model"]
    er = geometry["er"]
    t = geometry["t_mm"]
    if gap_mm is not None:
        if model == "symmetric_stripline":
            return diff_stripline(width_mm, geometry["b_mm"], gap_mm, er, t)
        return diff_microstrip(width_mm, geometry["h_mm"], gap_mm, er, t)
    if model == "symmetric_stripline":
        return symmetric_stripline(width_mm, geometry["b_mm"], er, t)
    if model == "embedded_microstrip":
        return embedded_microstrip(width_mm, geometry["h_mm"], geometry["cover_mm"], er, t)
    return microstrip_hj(width_mm, geometry["h_mm"], er, t)


def _load(pcb_path: str) -> tuple[list, Stackup]:
    data = load_pcb(pcb_path)
    return data, parse_stackup(pcb_path, data=data)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def register_pcb_impedance_tools(mcp: FastMCP) -> None:
    """Register the impedance query and width/gap solver tools."""

    @mcp.tool()
    async def pcb_get_impedance(
        pcb_path: str,
        layer: str,
        *,
        net: str | None = None,
        netclass: str | None = None,
        width_mm: float | None = None,
        gap_mm: float | None = None,
        differential: bool = False,
        h_mm: float | None = None,
        er: float | None = None,
        t_mm: float | None = None,
        cover_mm: float | None = None,
        b_mm: float | None = None,
    ) -> dict[str, Any]:
        """Compute the closed-form impedance of a trace on one copper layer.

        Read-only: the ``.kicad_pcb`` file, its netclasses and its rules are
        never modified.  The model is chosen from the layer's stackup
        geometry: an inner copper layer between two planes is a symmetric
        stripline (IPC-2141A), a covered outer layer (solder mask, prepreg
        skin) is embedded microstrip, any other outer layer is
        Hammerstad-Jensen microstrip.  ``differential=True`` applies the
        IPC-2141A edge-coupled factor to the matching single-ended model;
        embedded differential pairs are not modelled.

        The returned ``z0_ohm`` is one trace's characteristic impedance;
        ``zdiff_ohm`` is set for differential calls.  Every result carries
        ``eps_r_eff``, ``delay_ps_per_mm`` (``3.3356 * sqrt(eps_r_eff)``),
        the model's fit range in ``validity`` and ``in_range``.  A geometry
        outside the fit range still returns a number but sets
        ``in_range: false`` and names the warning — no extrapolation is ever
        silent.  A physical-domain violation (``w <= 0``, ``b <= t``,
        ``er < 1``, a missing dimension) returns ``success: false`` with the
        reason.

        Sources, in order:

        * **Geometry** — explicit ``h_mm``/``er``/``b_mm``/``cover_mm``/
          ``t_mm``, else the layer's stackup records.  The substrate is the
          dielectric below the copper (the dielectric above for the bottom
          copper, mirroring the delay model); the nearest copper above and
          below is assumed to be the reference plane, which a KiCad stackup
          does not mark.  Without a stackup a two-copper board falls back to
          ``thickness - 2 * t`` with ``er`` 4.5 and says so in ``warnings``;
          a board with more copper layers needs an explicit geometry or a
          stackup.  An unknown copper thickness defaults to 0.035 mm (1 oz)
          and is always flagged.
        * **Width** — explicit ``width_mm``, else the dominant written track
          width of *net* on *layer* (length-weighted; mixed widths warn
          ``multiple_widths``), else the netclass ``diff_pair_width``
          (differential) or ``track_width``.
        * **Gap** (``differential=True``) — explicit ``gap_mm``, else the
          netclass ``diff_pair_gap``; without one the call fails with
          ``gap_required_for_differential``.  A single-ended call ignores
          the gap.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            layer: Copper layer name, e.g. ``"F.Cu"`` or ``"In1.Cu"``.
            net: Net whose written width and netclass are used.
            netclass: Netclass whose dimensions are used.
            width_mm: Trace width override.
            gap_mm: Edge-to-edge gap for a differential pair.
            differential: Compute ``Zdiff`` for an edge-coupled pair.
            h_mm: Substrate height override (microstrip, embedded).
            er: Relative permittivity override.
            t_mm: Copper thickness override.
            cover_mm: Dielectric thickness above the trace (embedded).
            b_mm: Plane-to-plane spacing override (stripline).

        Returns:
            dict with ``success``, ``model``, ``z0_ohm``, ``zdiff_ohm``,
            ``eps_r_eff``, ``delay_ps_per_mm``, ``in_range``, ``warnings``,
            ``validity``, ``geometry``, ``geometry_source`` and, when a
            class was resolved, ``netclass_context``.  On failure
            ``success`` is ``false`` and ``reason`` says why.
        """
        try:
            data, stackup = _load(pcb_path)
        except (OSError, ValueError) as exc:
            return {"success": False, "reason": f"cannot_read_board: {exc}"}

        class_name, fields, class_error = _resolve_netclass(pcb_path, net, netclass)
        if class_error is not None:
            return {"success": False, "reason": f"{class_error}: {netclass}"}
        netclass_context = (
            None if class_name is None else {"name": class_name, "fields": _fields_snapshot(fields)}
        )

        try:
            geometry = _derive_geometry(
                data,
                stackup,
                layer,
                h_mm=h_mm,
                er=er,
                t_mm=t_mm,
                cover_mm=cover_mm,
                b_mm=b_mm,
            )
        except ImpedanceError as exc:
            return {
                "success": False,
                "reason": str(exc),
                "netclass_context": netclass_context,
            }

        warnings = list(geometry["warnings"])
        width = width_mm
        width_source = "explicit" if width is not None else None
        if width is None and net is not None:
            width, extra = _dominant_width(_written_widths(data, net, layer))
            warnings.extend(extra)
            if width is not None:
                width_source = "written"
        if width is None and class_name is not None:
            field = "diff_pair_width" if differential else "track_width"
            width = _numeric_field(fields, field)
            if width is not None:
                width_source = f"netclass:{field}"
        if width is None:
            return {
                "success": False,
                "reason": "width_required",
                "netclass_context": netclass_context,
            }

        gap = None
        if differential:
            gap = gap_mm
            if gap is None and class_name is not None:
                gap = _numeric_field(fields, "diff_pair_gap")
            if gap is None:
                return {
                    "success": False,
                    "reason": "gap_required_for_differential",
                    "netclass_context": netclass_context,
                }
            if geometry["model"] == "embedded_microstrip":
                return {
                    "success": False,
                    "reason": "embedded_differential_unsupported",
                    "netclass_context": netclass_context,
                }

        try:
            result = _evaluate(geometry, width, gap if differential else None)
        except ImpedanceError as exc:
            return {
                "success": False,
                "reason": str(exc),
                "model": geometry["model"],
                "geometry": _round_geometry(geometry, width, gap),
                "netclass_context": netclass_context,
            }

        return {
            "success": True,
            "layer": layer,
            "model": result.model,
            "z0_ohm": result.z0_ohm,
            "zdiff_ohm": result.zdiff_ohm,
            "eps_r_eff": result.eps_r_eff,
            "delay_ps_per_mm": result.delay_ps_per_mm,
            "in_range": result.in_range,
            "warnings": list(result.warnings)
            + [token for token in warnings if token not in result.warnings],
            "validity": result.validity,
            "geometry": result.geometry,
            "geometry_source": geometry["geometry_source"],
            "width_source": width_source,
            "netclass_context": netclass_context,
        }

    @mcp.tool()
    async def pcb_solve_impedance(
        pcb_path: str,
        layer: str,
        target_ohm: float,
        *,
        mode: str = "z0",
        solve_for: str | None = None,
        net: str | None = None,
        netclass: str | None = None,
        width_mm: float | None = None,
        gap_mm: float | None = None,
        w_min_mm: float = 0.05,
        w_max_mm: float = 10.0,
        gap_min_mm: float = 0.05,
        gap_max_mm: float = 5.0,
        h_mm: float | None = None,
        er: float | None = None,
        t_mm: float | None = None,
        cover_mm: float | None = None,
        b_mm: float | None = None,
        tol_ohm: float = 1e-4,
    ) -> dict[str, Any]:
        """Solve the trace width (or pair gap) that meets a target impedance.

        Read-only: a solved dimension is a recommendation for the author's
        netclass or routing; the board, the rules and the project file are
        never written.  The search is a bisection over the closed-form model
        of :mod:`kcaa.router.impedance`, bracketed strictly inside the
        model's fit range, so a solved geometry is never an extrapolation.

        Modes:

        * ``mode="z0"`` — solve the width for a single-ended ``Z0``.
        * ``mode="zdiff"`` — solve for a differential pair.  The default
          ``solve_for="gap"`` holds the width and solves the edge-to-edge
          gap; ``solve_for="width"`` holds the gap and solves the width.
          The fixed dimension comes from ``width_mm``/``gap_mm``, else the
          netclass (``diff_pair_width`` / ``diff_pair_gap``), else the net's
          written width for the gap solve.

        An unreachable target (outside the impedance span the allowed
        widths can produce) returns ``success: false`` with
        ``reason: "unreachable"`` and ``reachable_ohm`` — the span that
        *was* reachable.  Contradictory bounds, a non-positive substrate
        height/spacing and other physical-domain violations return
        ``reason: "invalid_constraints"``.  When the closest dimension the
        1e-6 mm grid can express still misses ``tol_ohm`` (thin substrates
        and narrow traces, where the impedance moves faster than the grid),
        the call returns ``success: false`` with
        ``reason: "tolerance_not_met"`` **and** the achieved dimension,
        ``achieved_ohm`` and ``residual_ohm``: treat that dimension as the
        achievable answer and the residual as its accuracy.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            layer: Copper layer name, e.g. ``"F.Cu"``.
            target_ohm: Desired impedance (``Z0`` or ``Zdiff``).
            mode: ``"z0"`` or ``"zdiff"``.
            solve_for: For ``zdiff``: ``"gap"`` (default) or ``"width"``.
            net: Net whose written width and netclass are used.
            netclass: Netclass whose dimensions are used.
            width_mm: Fixed or overriding trace width.
            gap_mm: Fixed or overriding edge-to-edge gap.
            w_min_mm: Lower width bound.
            w_max_mm: Upper width bound.
            gap_min_mm: Lower gap bound.
            gap_max_mm: Upper gap bound.
            h_mm: Substrate height override.
            er: Relative permittivity override.
            t_mm: Copper thickness override.
            cover_mm: Dielectric thickness above the trace (embedded).
            b_mm: Plane-to-plane spacing override (stripline).
            tol_ohm: Accepted absolute impedance error.

        Returns:
            dict with ``success``, ``solved``, ``solved_width_mm``,
            ``solved_gap_mm``, ``achieved_ohm``, ``residual_ohm``,
            ``reachable_ohm``, ``reason``, ``model``, ``geometry``,
            ``iterations``, ``netclass_expressible`` and the author-control
            ``note``.  ``netclass_expressible`` compares the current netclass
            fields with the solved values so the author can see whether the
            class already encodes the answer.
        """
        if mode not in ("z0", "zdiff"):
            return {"success": False, "reason": f"unknown_mode: {mode}", "note": _NOTE}
        requested = solve_for or "gap"
        if mode == "zdiff" and requested not in ("gap", "width"):
            return {
                "success": False,
                "reason": f"unknown_solve_for: {requested}",
                "note": _NOTE,
            }

        try:
            data, stackup = _load(pcb_path)
        except (OSError, ValueError) as exc:
            return {
                "success": False,
                "reason": f"cannot_read_board: {exc}",
                "note": _NOTE,
            }

        class_name, fields, class_error = _resolve_netclass(pcb_path, net, netclass)
        if class_error is not None:
            return {
                "success": False,
                "reason": f"{class_error}: {netclass}",
                "note": _NOTE,
            }
        try:
            geometry = _derive_geometry(
                data,
                stackup,
                layer,
                h_mm=h_mm,
                er=er,
                t_mm=t_mm,
                cover_mm=cover_mm,
                b_mm=b_mm,
            )
        except ImpedanceError as exc:
            return {
                "success": False,
                "reason": str(exc),
                "netclass_expressible": _netclass_expressible(
                    class_name, fields, mode, requested, None, None, None
                ),
                "note": _NOTE,
            }

        solver_geometry = _solver_geometry(geometry)
        fixed_width: float | None = None
        fixed_gap: float | None = None

        if mode == "z0":
            result = solve_width_for_z0(
                target_ohm,
                geometry=solver_geometry,
                w_min_mm=w_min_mm,
                w_max_mm=w_max_mm,
                tol_ohm=tol_ohm,
            )
            model = geometry["model"]
        else:
            if geometry["model"] == "embedded_microstrip":
                return {
                    "success": False,
                    "reason": "embedded_differential_unsupported",
                    "note": _NOTE,
                }
            model = (
                "diff_stripline"
                if geometry["model"] == "symmetric_stripline"
                else "diff_microstrip"
            )
            if requested == "gap":
                fixed_width = width_mm
                if fixed_width is None and class_name is not None:
                    fixed_width = _numeric_field(fields, "diff_pair_width")
                if fixed_width is None and net is not None:
                    fixed_width, _extra = _dominant_width(_written_widths(data, net, layer))
                if fixed_width is None:
                    return {
                        "success": False,
                        "reason": "width_required",
                        "netclass_expressible": _netclass_expressible(
                            class_name, fields, mode, requested, None, None, None
                        ),
                        "note": _NOTE,
                    }
                result = solve_gap_for_zdiff(
                    target_ohm,
                    geometry=solver_geometry,
                    w_mm=fixed_width,
                    gap_min_mm=gap_min_mm,
                    gap_max_mm=gap_max_mm,
                    tol_ohm=tol_ohm,
                )
            else:
                fixed_gap = gap_mm
                if fixed_gap is None and class_name is not None:
                    fixed_gap = _numeric_field(fields, "diff_pair_gap")
                if fixed_gap is None:
                    return {
                        "success": False,
                        "reason": "gap_required",
                        "netclass_expressible": _netclass_expressible(
                            class_name, fields, mode, requested, None, None, None
                        ),
                        "note": _NOTE,
                    }
                result = solve_width_for_zdiff(
                    target_ohm,
                    geometry=solver_geometry,
                    gap_mm=fixed_gap,
                    w_min_mm=w_min_mm,
                    w_max_mm=w_max_mm,
                    tol_ohm=tol_ohm,
                )

        return {
            "success": result.solved,
            "solved": result.solved,
            "solved_width_mm": result.solved_width_mm,
            "solved_gap_mm": result.solved_gap_mm,
            "achieved_ohm": None if result.achieved_ohm is None else round(result.achieved_ohm, 6),
            "residual_ohm": None if result.residual_ohm is None else round(result.residual_ohm, 6),
            "reachable_ohm": result.reachable_ohm,
            "reason": result.reason,
            "model": model,
            "geometry": _round_geometry(
                geometry,
                fixed_width if fixed_width is not None else result.solved_width_mm,
                fixed_gap if fixed_gap is not None else result.solved_gap_mm,
            ),
            "iterations": result.iterations,
            "netclass_expressible": _netclass_expressible(
                class_name, fields, mode, requested, result, fixed_width, fixed_gap
            ),
            "note": _NOTE,
        }


# ---------------------------------------------------------------------------
# Reporting helpers
# ---------------------------------------------------------------------------


def _round_geometry(geometry: dict, width_mm: float | None, gap_mm: float | None) -> dict:
    out = {
        key: (None if value is None else round(float(value), 6))
        for key, value in geometry.items()
        if key in ("h_mm", "b_mm", "cover_mm", "er", "t_mm")
    }
    out["width_mm"] = None if width_mm is None else round(float(width_mm), 6)
    if gap_mm is not None:
        out["gap_mm"] = round(float(gap_mm), 6)
    out["geometry_source"] = geometry["geometry_source"]
    return out


def _netclass_expressible(
    class_name: str | None,
    fields: dict,
    mode: str,
    solve_for: str,
    result,
    fixed_width: float | None,
    fixed_gap: float | None,
) -> dict | None:
    """Whether the resolved netclass already encodes the solved values.

    The comparison uses a *reported* dimension, so a ``tolerance_not_met``
    answer participates with its achieved width/gap; an unreachable or invalid
    solve reports no dimension and therefore empty ``solved_values``.
    """
    if class_name is None:
        return None
    current = _fields_snapshot(fields)
    solved: dict[str, float] = {}
    matches = False
    if mode == "z0":
        if result is not None and result.solved_width_mm is not None:
            solved["track_width"] = result.solved_width_mm
            current_width = current.get("track_width")
            matches = current_width is not None and (
                abs(current_width - result.solved_width_mm) <= 1e-6
            )
    elif solve_for == "gap":
        if fixed_width is not None:
            solved["diff_pair_width"] = round(fixed_width, 6)
        if result is not None and result.solved_gap_mm is not None:
            solved["diff_pair_gap"] = result.solved_gap_mm
            current_gap = current.get("diff_pair_gap")
            matches = current_gap is not None and (abs(current_gap - result.solved_gap_mm) <= 1e-6)
    else:
        if fixed_gap is not None:
            solved["diff_pair_gap"] = round(fixed_gap, 6)
        if result is not None and result.solved_width_mm is not None:
            solved["diff_pair_width"] = result.solved_width_mm
            current_width = current.get("diff_pair_width")
            matches = current_width is not None and (
                abs(current_width - result.solved_width_mm) <= 1e-6
            )
    return {
        "name": class_name,
        "current_fields": current,
        "solved_values": solved,
        "matches_current": bool(matches),
    }
