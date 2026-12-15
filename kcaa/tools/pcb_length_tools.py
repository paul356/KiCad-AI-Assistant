"""
PCB copper length report tool.

Read-only: measures written track/arc/via geometry (see
:mod:`kcaa.router.length`) and optionally checks the measurement against
``length`` / ``skew`` constraints from the board's ``.kicad_dru``.  Nothing
here writes the board file.

Scope availability follows the issue's phasing: ``"net"`` and ``"board"``
ship now; ``"pair"`` and ``"group"`` arrive with pair routing and length
tuning and are rejected with a structured error instead of being emulated.
"""

from __future__ import annotations

import fnmatch
import os
import re
from typing import Any

from fastmcp import Context, FastMCP

from kcaa.router.length import board_nets, measure_board, measure_nets, read_stackup
from kcaa.utils.net_pairs import load_net_settings, resolve_net_classes
from kcaa.utils.pcb_design_rules import get_custom_rules_from_file
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.project_resolution import find_project_file

#: Option keys accepted in ``options`` with their defaults.
_OPTION_DEFAULTS: dict[str, bool] = {
    "pad_to_pad": True,
    "per_layer": False,
    "with_rules": True,
    "render": False,
}

#: Constraint types this report can reason about.
_LENGTH_CONSTRAINTS = frozenset({"length", "skew"})

#: Bound keys in a ``(constraint ...)`` form.
_BOUNDS = ("min", "max", "opt")

_QUOTED_RE = re.compile(r"'([^']*)'|\"([^\"]*)\"")

_REASON_RENDER = (
    "rendering a length report arrives with pair routing (P1); this round is measurement-only"
)
_REASON_SKEW = "skew needs both members of a measured pair; pair length tuning arrives with P1/P3"


def _quoted_tokens(condition: str) -> list[str]:
    return [a or b for a, b in _QUOTED_RE.findall(condition)]


def _is_glob(token: str) -> bool:
    return any(ch in token for ch in "*?[")


def _rule_applies(
    condition: str | None,
    net: str,
    netclass: str | None,
    board_names: set[str],
) -> bool:
    """Whether a custom rule's condition targets *net*.

    This is a name-match heuristic, not a DSL evaluator: quoted tokens that
    name a net or netclass on this board (or that glob-match one) make the
    rule net-specific; the net matches when one of those tokens is its name,
    its netclass, or a glob covering its name.  A condition with no
    net/netclass reference (``A.Type == 'track'``) is generic and applies.
    """
    if not condition:
        return True
    tokens = _quoted_tokens(condition)
    if not tokens:
        return True
    relevant: list[str] = []
    for token in tokens:
        if token in board_names:
            relevant.append(token)
        elif _is_glob(token) and any(fnmatch.fnmatchcase(name, token) for name in board_names):
            relevant.append(token)
    if not relevant:
        return True
    if net in relevant or (netclass is not None and netclass in relevant):
        return True
    return any(_is_glob(token) and fnmatch.fnmatchcase(net, token) for token in relevant)


def _bound_check(
    rule: dict[str, Any],
    constraint: dict[str, Any],
    bound: str,
    actual: float | None,
    unrouted: bool,
) -> dict[str, Any]:
    check: dict[str, Any] = {
        "rule": rule.get("name"),
        "severity": rule.get("severity", "error"),
        "condition": rule.get("condition"),
        "constraint": constraint.get("type"),
        "bound": bound,
        "limit_mm": constraint.get(bound),
        "actual_mm": actual,
        "pass": None,
    }
    if constraint.get("type") == "skew":
        check["reason"] = _REASON_SKEW
    elif unrouted or actual is None:
        check["reason"] = "net is unrouted; nothing measured"
    elif bound == "opt":
        check["reason"] = "opt is a target, not a pass/fail bound"
    elif bound == "min":
        check["pass"] = actual >= constraint["min"]
    elif bound == "max":
        check["pass"] = actual <= constraint["max"]
    return check


def _evaluate_rules(
    nets: list[dict[str, Any]],
    custom_rules: list[dict[str, Any]],
    net_to_class: dict[str, str],
    class_names: set[str],
    board_names: set[str],
) -> dict[str, Any]:
    """Attach applicable constraint checks to each measured net.

    Returns the summary dict; each net dict gains a ``rules`` list.
    """
    passed = failed = skipped = 0
    for net in nets:
        name = net["name"]
        netclass = net_to_class.get(name)
        if netclass is None and "Default" in class_names:
            # KiCad assigns every unlisted net to the Default netclass.
            netclass = "Default"
        checks: list[dict[str, Any]] = []
        for rule in custom_rules:
            if not _rule_applies(rule.get("condition"), name, netclass, board_names):
                continue
            for constraint in rule.get("constraints", []):
                if constraint.get("type") not in _LENGTH_CONSTRAINTS:
                    continue
                bounds = [bound for bound in _BOUNDS if bound in constraint]
                if not bounds:
                    checks.append(
                        {
                            "rule": rule.get("name"),
                            "severity": rule.get("severity", "error"),
                            "condition": rule.get("condition"),
                            "constraint": constraint.get("type"),
                            "bound": None,
                            "limit_mm": None,
                            "actual_mm": net["length_mm"],
                            "pass": None,
                            "reason": "constraint declares no bound",
                        }
                    )
                    skipped += 1
                    continue
                for bound in bounds:
                    check = _bound_check(
                        rule,
                        constraint,
                        bound,
                        net["length_mm"],
                        net["unrouted"],
                    )
                    checks.append(check)
                    if check["pass"] is True:
                        passed += 1
                    elif check["pass"] is False:
                        failed += 1
                    else:
                        skipped += 1
        net["rules"] = checks
    return {
        "available": True,
        "checks": passed + failed + skipped,
        "passed": passed,
        "failed": failed,
        "not_evaluated": skipped,
    }


def _totals(nets: list[dict[str, Any]]) -> dict[str, Any]:
    routed = [net for net in nets if not net["unrouted"]]
    return {
        "length_mm": round(sum(net["length_mm"] or 0.0 for net in routed), 6),
        "copper_length_mm": round(sum(net["copper_length_mm"] for net in nets), 6),
        "delay_ps": round(sum(net["delay_ps"] or 0.0 for net in routed), 6),
        "routed_nets": len(routed),
        "unrouted_nets": len(nets) - len(routed),
    }


def register_pcb_length_tools(mcp: FastMCP) -> None:
    """Register copper-length measurement tools with the MCP server."""

    @mcp.tool()
    def pcb_get_length_report(
        pcb_path: str,
        ctx: Context | None,
        scope: str,
        names: list[str] | None = None,
        options: dict | None = None,
    ) -> dict[str, Any]:
        """Measure written copper length for nets on a KiCad PCB.

        Read-only: the ``.kicad_pcb`` file is never modified.  Lengths come
        from the board's own track segments, track arcs (measured as
        ``r * dtheta``, never the chord) and through-vias (one board
        thickness each); nothing is derived from a routing search grid.

        ``scope="net"`` requires *names*; ``scope="board"`` measures every
        net and rejects *names*.  ``"pair"`` and ``"group"`` are not
        available yet — they arrive with pair routing / length tuning and
        are rejected with ``success: false`` rather than emulated.

        ``options`` (all optional, default ``{}``):

        * ``pad_to_pad`` (default ``True``): measure the minimum copper tree
          joining the net's pad centres, excluding dangling stubs.  ``False``
          measures every written segment/arc/via on the net.
        * ``per_layer`` (default ``False``): add a per-copper-layer breakdown
          (track/arc length, measured portion, ``delay_ps``, ``eps_r`` and
          where ``eps_r`` came from).
        * ``with_rules`` (default ``True``): compare each measurement with
          the applicable ``length`` / ``skew`` constraints from the board's
          ``.kicad_dru``.  ``length`` bounds are evaluated pass/fail; ``skew``
          bounds are reported with their limits but ``pass: null`` because
          skew needs a measured pair (arrives with P1/P3) — never faked.
        * ``render`` (default ``False``): accepted for forward
          compatibility; rendering arrives with P1 and the report says so.

        Coordinates are mm, +X right, +Y down.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            ctx: MCP context (unused; the measurement is synchronous).
            scope: ``"net"`` or ``"board"``.
            names: Net names; required for ``"net"``, must be ``None`` for
                ``"board"``.
            options: Optional dict of the flags listed above.

        Returns:
            dict with ``success``, ``scope``, ``options``, ``stackup``
            (``thickness_mm``/``thickness_source``, per-layer ``eps_r`` and
            its source), ``nets`` (each with ``length_mm``, ``copper_length_mm``,
            per-kind lengths, ``unrouted``/``unrouted_reason``, ``delay_ps``
            and optional ``per_layer``/``rules``), ``count``, ``totals`` and
            the ``rules`` summary.  ``length_mm`` is ``None`` for an unrouted
            net — never a short length that looks routed.
        """
        del ctx  # synchronous, read-only measurement

        if not os.path.isfile(pcb_path):
            return {"success": False, "error": f"PCB not found: {pcb_path}"}

        if scope in ("pair", "group"):
            feature = "pair routing (P1)" if scope == "pair" else "length tuning (P2/P3)"
            return {
                "success": False,
                "scope": scope,
                "error": (
                    f"scope '{scope}' is not available yet; it arrives with {feature}. "
                    "Use scope 'net' or 'board' for now."
                ),
            }
        if scope not in ("net", "board"):
            return {
                "success": False,
                "scope": scope,
                "error": f"scope must be 'net' or 'board', got '{scope}'.",
            }
        if scope == "board" and names is not None:
            return {
                "success": False,
                "scope": scope,
                "error": "scope 'board' measures every net; 'names' must be None.",
            }
        if scope == "net":
            if not names:
                return {
                    "success": False,
                    "scope": scope,
                    "error": "scope 'net' requires a non-empty 'names' list.",
                }
            if not all(isinstance(name, str) and name for name in names):
                return {
                    "success": False,
                    "scope": scope,
                    "error": "'names' entries must be non-empty net names.",
                }

        opts = dict(_OPTION_DEFAULTS)
        if options is not None:
            if not isinstance(options, dict):
                return {"success": False, "error": "'options' must be a dict."}
            unknown = sorted(set(options) - set(_OPTION_DEFAULTS))
            if unknown:
                return {
                    "success": False,
                    "error": (
                        f"Unknown option(s): {', '.join(unknown)}. "
                        f"Valid options: {', '.join(sorted(_OPTION_DEFAULTS))}."
                    ),
                }
            for key, value in options.items():
                if not isinstance(value, bool):
                    return {
                        "success": False,
                        "error": f"Option '{key}' must be a boolean.",
                    }
                opts[key] = value

        try:
            data = load_pcb(pcb_path)
        except (OSError, ValueError) as exc:
            return {"success": False, "error": f"Cannot read PCB: {exc}"}

        net_names = board_nets(pcb_path, data=data)

        if scope == "net":
            selected = list(dict.fromkeys(names))
            unknown = [name for name in selected if name not in net_names]
            if unknown:
                return {
                    "success": False,
                    "scope": scope,
                    "error": f"Unknown net(s): {', '.join(unknown)}.",
                }
            nets = measure_nets(
                pcb_path,
                selected,
                pad_to_pad=opts["pad_to_pad"],
                per_layer=opts["per_layer"],
                data=data,
            )
        else:
            board = measure_board(
                pcb_path,
                pad_to_pad=opts["pad_to_pad"],
                per_layer=opts["per_layer"],
                data=data,
            )
            nets = board["nets"]

        result: dict[str, Any] = {
            "success": True,
            "scope": scope,
            "pcb_path": pcb_path,
            "options": opts,
            "stackup": read_stackup(pcb_path, data=data),
            "nets": nets,
            "count": len(nets),
            "totals": _totals(nets),
        }

        if opts["with_rules"]:
            custom = get_custom_rules_from_file(pcb_path)
            if not custom.get("success"):
                result["rules"] = {
                    "available": False,
                    "reason": f"Cannot read custom rules: {custom.get('error')}",
                }
            else:
                pro_path = find_project_file(pcb_path)
                net_settings = (load_net_settings(pro_path) if pro_path is not None else None) or {}
                net_to_class = resolve_net_classes(net_settings, net_names)
                class_names = {
                    entry["name"]
                    for entry in net_settings.get("classes", [])
                    if isinstance(entry, dict) and isinstance(entry.get("name"), str)
                }
                board_names = set(net_names) | class_names
                result["rules"] = _evaluate_rules(
                    nets,
                    custom.get("rules", []),
                    net_to_class,
                    class_names,
                    board_names,
                )

        if opts["render"]:
            result["render"] = {
                "requested": True,
                "rendered": False,
                "reason": _REASON_RENDER,
            }

        return result
