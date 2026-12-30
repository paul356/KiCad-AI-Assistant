"""
PCB copper length report tool.

Read-only: measures written track/arc/via geometry (see
:mod:`kcaa.router.length`) and optionally checks the measurement against
``length`` / ``skew`` constraints from the board's ``.kicad_dru``.  Nothing
here writes the board file.

Scopes: ``"net"`` and ``"board"`` measure copper length; ``"pair"`` reports
per-pair skew and coupling (using the same written geometry); ``"group"``
reports the named nets as one group (spread, longest, per-member length).
``render=True`` renders the board with each measured net's traces drawn as
its own polyline and returns the image content block.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import math
import os
import re
from typing import Any

from fastmcp import Context, FastMCP
from fastmcp.utilities.types import Image

from kcaa.router.length import (
    board_nets,
    measure_board,
    measure_nets,
    net_polylines,
    read_stackup,
)
from kcaa.router.pair import pair_skew_from_file
from kcaa.tools.render_route_state import render_route_attempt
from kcaa.utils.net_pairs import (
    load_net_settings,
    pair_infos,
    resolve_net_classes,
)
from kcaa.utils.pcb_design_rules import get_custom_rules_from_file
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.project_resolution import find_project_file

#: Boolean option keys accepted in ``options`` with their defaults.
_OPTION_DEFAULTS: dict[str, bool] = {
    "pad_to_pad": True,
    "per_layer": False,
    "with_rules": True,
    "render": False,
}

#: Numeric option keys accepted in ``options`` with their defaults.
_NUMERIC_OPTIONS: dict[str, float | None] = {"max_uncoupled_mm": None}

#: Constraint types this report can reason about.
_LENGTH_CONSTRAINTS = frozenset({"length", "skew"})

#: Bound keys in a ``(constraint ...)`` form.
_BOUNDS = ("min", "max", "opt")

_QUOTED_RE = re.compile(r"'([^']*)'|\"([^\"]*)\"")
# The emitted JSON key must stay exactly "pass"; the constant name must not
# look like a credential (bandit B105 matches the assignment name).
_VERDICT_KEY = "pass"
log = logging.getLogger(__name__)

_REASON_SKEW = (
    "skew rule bounds are not evaluated by this report; the pair scope "
    "reports the measured skew and pcb_tune_diff_pair_skew tunes it"
)

#: Why a ``length`` check has no number for a net the board does connect:
#: a poured plane is copper but has no measured path.
_REASON_POUR_ONLY = "net is routed only through a pour; no measured length"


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
    length_unavailable_reason: str | None = None,
) -> dict[str, Any]:
    check: dict[str, Any] = {
        "rule": rule.get("name"),
        "severity": rule.get("severity", "error"),
        "condition": rule.get("condition"),
        "constraint": constraint.get("type"),
        "bound": bound,
        "limit_mm": constraint.get(bound),
        "actual_mm": actual,
        _VERDICT_KEY: None,
    }
    if constraint.get("type") == "skew":
        check["reason"] = _REASON_SKEW
    elif unrouted or actual is None:
        # A net routed only through a pour has no measured length but is
        # not unrouted: say which one it is.
        check["reason"] = (
            _REASON_POUR_ONLY
            if length_unavailable_reason == "pour_only_connection"
            else "net is unrouted; nothing measured"
        )
    elif bound == "opt":
        check["reason"] = "opt is a target, not a pass/fail bound"
    elif bound == "min":
        check[_VERDICT_KEY] = actual >= constraint["min"]
    elif bound == "max":
        check[_VERDICT_KEY] = actual <= constraint["max"]
    return check


def _evaluate_rules(
    nets: list[dict[str, Any]],
    custom_rules: list[dict[str, Any]],
    net_to_class: dict[str, str],
    class_names: set[str],
    board_names: set[str],
) -> dict[str, Any]:
    """Attach applicable constraint checks to each measured net."""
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
                            _VERDICT_KEY: None,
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
                        net.get("length_unavailable_reason"),
                    )
                    checks.append(check)
                    if check[_VERDICT_KEY] is True:
                        passed += 1
                    elif check[_VERDICT_KEY] is False:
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


def _settings_context(
    pcb_path: str,
    *,
    data: list | None = None,
    nets: list[str] | None = None,
) -> tuple[dict[str, str], dict[str, dict[str, Any]], set[str], dict[str, Any]]:
    """Net→class map, class table, class names, raw net_settings."""
    pro_path = find_project_file(pcb_path)
    settings = (load_net_settings(pro_path) if pro_path is not None else None) or {}
    net_names = nets if nets is not None else board_nets(pcb_path, data=data)
    net_to_class = resolve_net_classes(settings, net_names)
    classes: dict[str, dict[str, Any]] = {}
    for entry in settings.get("classes", []):
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            classes[entry["name"]] = entry
    return net_to_class, classes, set(classes), settings


def _resolve_pairs(
    pcb_path: str,
    names: list[str],
    *,
    data: list | None = None,
) -> tuple[list[tuple[str, str, str]], str | None]:
    """Resolve requested pair identifiers.

    Accepted forms (the same pair naming ``list_nets(pairs=True)``
    reports):

    * a net name that participates in a pair — its partner is resolved
      from the ``_P``/``_N`` suffix or the explicit netclass marking;
    * ``"<net_a>/<net_b>"`` where the two nets are each other's pair.

    Returns ``([(label, net_p, net_n), ...], None)`` or ``([], error)``.
    """
    board_net_names = board_nets(pcb_path, data=data)
    board_names = set(board_net_names)
    net_to_class, classes, _, _ = _settings_context(pcb_path, data=data, nets=board_net_names)
    infos = pair_infos(list(board_names), net_to_class, classes)

    pairs: list[tuple[str, str, str]] = []
    seen: set[frozenset[str]] = set()
    for raw in dict.fromkeys(names):
        if not isinstance(raw, str) or not raw.strip():
            return [], "'names' entries must be non-empty pair identifiers."
        if "/" in raw:
            left, _, right = raw.partition("/")
            left, right = left.strip(), right.strip()
            if not left or not right or left == right:
                return [], f"Invalid pair identifier {raw!r}; expected '<net_a>/<net_b>'."
            missing = [net for net in (left, right) if net not in board_names]
            if missing:
                return [], f"Unknown net(s) in pair {raw!r}: {', '.join(missing)}."
            if infos.get(left, {}).get("pair") != right or infos.get(right, {}).get("pair") != left:
                return [], f"{raw!r} is not a recognised differential pair."
            net_p, net_n = (right, left) if infos[left].get("role") == "N" else (left, right)
        else:
            if raw not in board_names:
                return [], f"Unknown net {raw!r}."
            partner = infos.get(raw, {}).get("pair")
            if not partner:
                return [], (
                    f"Net {raw!r} has no differential-pair partner; pass a "
                    "paired net name or '<net_a>/<net_b>'."
                )
            net_p, net_n = (partner, raw) if infos[raw].get("role") == "N" else (raw, partner)
        key = frozenset((net_p, net_n))
        if key in seen:
            continue
        seen.add(key)
        pairs.append((f"{net_p}/{net_n}", net_p, net_n))
    if not pairs:
        return [], "No pairs resolved from 'names'."
    return pairs, None


def detect_board_pairs(pcb_path: str, *, data: list | None = None) -> list[str]:
    """Return ``"<net_p>/<net_n>"`` identifiers for every detected diff pair.

    Uses the same pair detection as ``list_nets(pairs=True)`` and the
    ``scope="pair"`` report (``pair_infos`` over the board's net names and
    project netclasses).  Each pair is returned once, ordered P side first
    when the pair convention names the sides, otherwise lexicographically.
    """
    net_names = board_nets(pcb_path, data=data)
    net_to_class, classes, _, _ = _settings_context(pcb_path, data=data, nets=net_names)
    infos = pair_infos(list(net_names), net_to_class, classes)
    pairs: dict[frozenset[str], tuple[str, str]] = {}
    for name in net_names:
        info = infos.get(name) or {}
        partner = info.get("pair")
        if not isinstance(partner, str) or not partner:
            continue
        key = frozenset((name, partner))
        if key in pairs:
            continue
        role = info.get("role")
        if role == "P":
            net_p, net_n = name, partner
        elif role == "N":
            net_p, net_n = partner, name
        else:
            net_p, net_n = sorted((name, partner))
        pairs[key] = (net_p, net_n)
    return [f"{net_p}/{net_n}" for net_p, net_n in sorted(pairs.values())]


def _chain_polylines(polylines: list[list[tuple[float, float]]]) -> list[tuple[float, float]]:
    """Greedily chain unordered polylines into one continuous path."""
    remaining = [list(line) for line in polylines if len(line) >= 2]
    if not remaining:
        return []
    chain = remaining.pop(0)
    while remaining:
        end = chain[-1]
        best_index = min(
            range(len(remaining)),
            key=lambda i: min(
                math.hypot(remaining[i][0][0] - end[0], remaining[i][0][1] - end[1]),
                math.hypot(remaining[i][-1][0] - end[0], remaining[i][-1][1] - end[1]),
            ),
        )
        line = remaining.pop(best_index)
        if math.hypot(line[-1][0] - end[0], line[-1][1] - end[1]) < math.hypot(
            line[0][0] - end[0], line[0][1] - end[1]
        ):
            line.reverse()
        chain.extend(line)
    return chain


def _render_report(
    pcb_path: str,
    paths: list[list[tuple[float, float]]],
) -> tuple[bytes | None, str | None]:
    """Render the board with one highlighted polyline per measured net."""
    try:
        _lines, png, _report = render_route_attempt(
            pcb_path,
            attempted_paths=paths or None,
            min_width_px=1024,
        )
        return png, None
    except Exception as exc:  # noqa: BLE001 - render failure must not mask the report
        return None, str(exc)


def compute_length_report(
    pcb_path: str,
    scope: str,
    names: list[str] | None = None,
    options: dict | None = None,
    *,
    data: list | None = None,
) -> dict[str, Any] | tuple[str, Image]:
    """Measure written copper length for nets and differential pairs.

    Read-only: the ``.kicad_pcb`` file is never modified.  Lengths come
    from the board's own track segments, track arcs (measured as
    ``r * dtheta``, never the chord) and through-vias (one board
    thickness each); nothing is derived from a routing search grid.
    Connectivity counts filled zone pours: a net whose pads are joined
    only by a ground or power plane is ``unrouted: false``, and its
    ``length_mm`` stays ``null`` — a pour carries copper but no tracked
    path, so no length is invented across it.

    Scopes:

    * ``"net"`` — requires *names*; measures the named nets.
    * ``"pair"`` — requires *names* of differential pairs.  Each name is
      either a net name that participates in a pair (the partner is
      resolved exactly as ``list_nets(pairs=True)`` reports it, from the
      ``_P``/``_N`` suffix or explicit netclass marking) or
      ``"<net_a>/<net_b>"`` for two nets that are each other's pair.
      The response adds a ``pairs`` list with ``skew_mm``,
      ``coupled_mm``, ``uncoupled_mm``, ``max_uncoupled_mm``,
      ``coupled_ratio`` and ``measured_gap_mm`` alongside the per-net
      lengths.  ``skew_mm`` is ``|length_p - length_n|`` measured through
      :mod:`kcaa.router.length` from the written geometry.
    * ``"group"`` — requires *names*; measures the named nets as one
      group and adds ``group`` with each member's length, the longest
      net and the spread (max - min).
    * ``"board"`` — measures every net; *names* must be ``None``.

    ``options`` (all optional, default ``{}``):

    * ``pad_to_pad`` (default ``True``): measure the minimum copper tree
      joining the net's pad centres, excluding dangling stubs.  ``False``
      measures every written segment/arc/via on the net.
    * ``per_layer`` (default ``False``): add a per-copper-layer
      breakdown.  Rows describe the measured length; ``delay_ps`` sums
      to the net delay (a ``vias`` row carries barrel delay), while
      ``track_mm``/``arc_mm``/``copper_delay_ps`` describe all written
      copper on the layer.
    * ``with_rules`` (default ``True``): compare each measurement with
      the applicable ``length`` / ``skew`` constraints from the board's
      ``.kicad_dru``.  ``length`` bounds are evaluated pass/fail; ``skew``
      bounds are reported with their limits but ``pass: null``: a skew
      bound needs a measured pair, which this per-net check does not
      have.  The ``pair`` scope reports the measured skew and
      ``pcb_tune_diff_pair_skew`` tunes it.  Never faked.
    * ``render`` (default ``False``): render the board with the measured
      traces highlighted and return it as the image content block.  The
      JSON envelope then reports ``render.rendered``.
    * ``max_uncoupled_mm`` (pair scope): optional audit limit compared
      against each pair's measured uncoupled length.

    Coordinates are mm, +X right, +Y down.

    Args:
        pcb_path: Absolute path to the .kicad_pcb file.
        scope: ``"net"``, ``"pair"``, ``"group"`` or ``"board"``.
        names: Net names (``"net"``), pair identifiers (``"pair"``), or
            ``None`` (``"board"``).
        options: Optional dict of the flags listed above.

    Returns:
        dict with ``success``, ``scope``, ``options``, ``stackup``,
        ``nets``, ``count``, ``totals``, optional ``pairs`` and the
        ``rules`` summary.  Each net carries ``unrouted``,
        ``unrouted_reason`` and ``length_unavailable_reason``:
        ``length_mm`` is ``None`` when the net is unrouted
        (``unrouted_reason`` says why), or when its pads are joined only
        through a pour (``length_unavailable_reason:
        "pour_only_connection"``); a net with a written track path
        measures exactly what it would measure without pours.  A
        ``length`` rule check on a pour-only net is reported as not
        evaluated with that reason, never as an unrouted net.  With
        ``render=True`` the result is ``(json_text, Image)``; if the
        render fails the dict is returned with ``render.rendered:
        false`` and the reason.
    """
    if not os.path.isfile(pcb_path):
        return {"success": False, "error": f"PCB not found: {pcb_path}"}

    if scope not in ("net", "pair", "group", "board"):
        return {
            "success": False,
            "scope": scope,
            "error": (f"scope must be 'net', 'pair', 'group' or 'board', got '{scope}'."),
        }
    if scope == "board" and names is not None:
        return {
            "success": False,
            "scope": scope,
            "error": "scope 'board' measures every net; 'names' must be None.",
        }
    if scope in ("net", "pair", "group"):
        if not names:
            return {
                "success": False,
                "scope": scope,
                "error": f"scope '{scope}' requires a non-empty 'names' list.",
            }
        if not all(isinstance(name, str) and name for name in names):
            return {
                "success": False,
                "scope": scope,
                "error": "'names' entries must be non-empty strings.",
            }

    opts: dict[str, Any] = {**_OPTION_DEFAULTS, **_NUMERIC_OPTIONS}
    if options is not None:
        if not isinstance(options, dict):
            return {"success": False, "error": "'options' must be a dict."}
        unknown = sorted(set(options) - set(opts))
        if unknown:
            return {
                "success": False,
                "error": (
                    f"Unknown option(s): {', '.join(unknown)}. "
                    f"Valid options: {', '.join(sorted(opts))}."
                ),
            }
        for key, value in options.items():
            if key in _NUMERIC_OPTIONS:
                if value is None:
                    continue
                if isinstance(value, bool) or not isinstance(value, int | float):
                    return {
                        "success": False,
                        "error": f"Option '{key}' must be a number.",
                    }
                number = float(value)
                if not math.isfinite(number) or number < 0:
                    return {
                        "success": False,
                        "error": f"Option '{key}' must be a finite non-negative number.",
                    }
                opts[key] = number
            else:
                if not isinstance(value, bool):
                    return {
                        "success": False,
                        "error": f"Option '{key}' must be a boolean.",
                    }
                opts[key] = value
    if opts["max_uncoupled_mm"] is not None and scope != "pair":
        return {
            "success": False,
            "error": "'max_uncoupled_mm' is only valid with scope='pair'.",
        }

    try:
        if data is None:
            data = load_pcb(pcb_path)
    except (OSError, ValueError) as exc:
        return {"success": False, "error": f"Cannot read PCB: {exc}"}

    net_names = board_nets(pcb_path, data=data)
    pairs: list[tuple[str, str, str]] = []
    if scope == "pair":
        pairs, error = _resolve_pairs(pcb_path, list(names), data=data)
        if error is not None:
            return {"success": False, "scope": scope, "error": error}
        selected = [net for _, net_p, net_n in pairs for net in (net_p, net_n)]
    elif scope in ("net", "group"):
        selected = list(dict.fromkeys(names))
        unknown = [name for name in selected if name not in net_names]
        if unknown:
            return {
                "success": False,
                "scope": scope,
                "error": f"Unknown net(s): {', '.join(unknown)}.",
            }
    else:
        selected = net_names

    try:
        if scope == "board":
            board = measure_board(
                pcb_path,
                pad_to_pad=opts["pad_to_pad"],
                per_layer=opts["per_layer"],
                data=data,
            )
            nets = board["nets"]
        else:
            nets = measure_nets(
                pcb_path,
                list(dict.fromkeys(selected)),
                pad_to_pad=opts["pad_to_pad"],
                per_layer=opts["per_layer"],
                data=data,
            )
    except (OSError, ValueError) as exc:
        return {
            "success": False,
            "scope": scope,
            "error": f"Cannot measure PCB: {exc}",
        }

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

    if scope == "group":
        measured = {net["name"]: net["length_mm"] for net in nets if not net["unrouted"]}
        unrouted = [net["name"] for net in nets if net["unrouted"]]
        lengths = [length for length in measured.values() if length is not None]
        # A member can be routed with no measured length (joined only by a
        # pour): it is no one's "longest" member.
        measured_names = [name for name, length in measured.items() if length is not None]
        result["group"] = {
            "names": [net["name"] for net in nets],
            "lengths": measured,
            "longest": (
                max(measured_names, key=lambda name: measured[name]) if measured_names else None
            ),
            "spread_mm": (round(max(lengths) - min(lengths), 6) if lengths else None),
            "unrouted": unrouted,
        }

    if scope == "pair":
        limit = opts["max_uncoupled_mm"]
        pair_reports: list[dict[str, Any]] = []
        for label, net_p, net_n in pairs:
            metrics = pair_skew_from_file(
                pcb_path,
                net_p,
                net_n,
                data=data,
                pad_to_pad=opts["pad_to_pad"],
            )
            uncoupled = metrics.get("uncoupled_mm")
            within = None if limit is None or uncoupled is None else uncoupled <= limit + 1e-9
            pair_reports.append(
                {
                    "name": label,
                    "nets": [net_p, net_n],
                    **metrics,
                    "max_uncoupled_mm": limit,
                    "uncoupled_within_limit": within,
                }
            )
        result["pairs"] = pair_reports
        result["pair_count"] = len(pair_reports)

    if opts["with_rules"]:
        custom = get_custom_rules_from_file(pcb_path)
        if not custom.get("success"):
            result["rules"] = {
                "available": False,
                "reason": f"Cannot read custom rules: {custom.get('error')}",
            }
        else:
            net_to_class, _, class_names, _ = _settings_context(pcb_path, data=data, nets=net_names)
            board_names = set(net_names) | class_names
            result["rules"] = _evaluate_rules(
                nets,
                custom.get("rules", []),
                net_to_class,
                class_names,
                board_names,
            )

    if opts["render"]:
        paths: list[list[tuple[float, float]]] = []
        render_errors: list[dict[str, str]] = []
        for net in selected if scope != "board" else []:
            try:
                chain = _chain_polylines(net_polylines(pcb_path, net, data=data))
                if chain:
                    paths.append(chain)
            except Exception as exc:  # noqa: BLE001 - render must not mask the report
                log.warning("length report render: cannot measure net %s: %s", net, exc)
                render_errors.append({"net": net, "error": str(exc)})
        png, reason = _render_report(pcb_path, paths)
        if png is None:
            result["render"] = {
                "requested": True,
                "rendered": False,
                "reason": reason or "render unavailable",
            }
            if render_errors:
                result["render"]["errors"] = render_errors
            return result
        result["render"] = {
            "requested": True,
            "rendered": True,
            "bytes": len(png),
            "paths": len(paths),
        }
        if render_errors:
            result["render"]["errors"] = render_errors
        return json.dumps(result, ensure_ascii=False), Image(data=png, format="png")

    return result


def register_pcb_length_tools(mcp: FastMCP) -> None:
    """Register copper-length measurement tools with the MCP server."""

    @mcp.tool()
    def pcb_get_length_report(
        pcb_path: str,
        ctx: Context | None,
        scope: str,
        names: list[str] | None = None,
        options: dict | None = None,
    ) -> dict[str, Any] | tuple[str, Image]:
        """Measure written copper length for nets and differential pairs.

        Read-only: the ``.kicad_pcb`` file is never modified.  Lengths come
        from the board's own track segments, track arcs (measured as
        ``r * dtheta``, never the chord) and through-vias (one board
        thickness each); nothing is derived from a routing search grid.
        Connectivity counts filled zone pours: a net whose pads are joined
        only by a ground or power plane is ``unrouted: false``, and its
        ``length_mm`` stays ``null`` — a pour carries copper but no tracked
        path, so no length is invented across it.

        Scopes:

        * ``"net"`` — requires *names*; measures the named nets.
        * ``"pair"`` — requires *names* of differential pairs.  Each name is
          either a net name that participates in a pair (the partner is
          resolved exactly as ``list_nets(pairs=True)`` reports it, from the
          ``_P``/``_N`` suffix or explicit netclass marking) or
          ``"<net_a>/<net_b>"`` for two nets that are each other's pair.
          The response adds a ``pairs`` list with ``skew_mm``,
          ``coupled_mm``, ``uncoupled_mm``, ``max_uncoupled_mm``,
          ``coupled_ratio`` and ``measured_gap_mm`` alongside the per-net
          lengths.  ``skew_mm`` is ``|length_p - length_n|`` measured through
          :mod:`kcaa.router.length` from the written geometry.
        * ``"group"`` — requires *names*; measures the named nets as one
          group and adds ``group`` with each member's length, the longest
          net and the spread (max - min).
        * ``"board"`` — measures every net; *names* must be ``None``.

        ``options`` (all optional, default ``{}``):

        * ``pad_to_pad`` (default ``True``): measure the minimum copper tree
          joining the net's pad centres, excluding dangling stubs.  ``False``
          measures every written segment/arc/via on the net.
        * ``per_layer`` (default ``False``): add a per-copper-layer
          breakdown.  Rows describe the measured length; ``delay_ps`` sums
          to the net delay (a ``vias`` row carries barrel delay), while
          ``track_mm``/``arc_mm``/``copper_delay_ps`` describe all written
          copper on the layer.
        * ``with_rules`` (default ``True``): compare each measurement with
          the applicable ``length`` / ``skew`` constraints from the board's
          ``.kicad_dru``.  ``length`` bounds are evaluated pass/fail; ``skew``
          bounds are reported with their limits but ``pass: null``: a skew
          bound needs a measured pair, which this per-net check does not
          have.  The ``pair`` scope reports the measured skew and
          ``pcb_tune_diff_pair_skew`` tunes it.  Never faked.
        * ``render`` (default ``False``): render the board with the measured
          traces highlighted and return it as the image content block.  The
          JSON envelope then reports ``render.rendered``.
        * ``max_uncoupled_mm`` (pair scope): optional audit limit compared
          against each pair's measured uncoupled length.

        Coordinates are mm, +X right, +Y down.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            ctx: MCP context (unused; the measurement is synchronous).
            scope: ``"net"``, ``"pair"``, ``"group"`` or ``"board"``.
            names: Net names (``"net"``), pair identifiers (``"pair"``), or
                ``None`` (``"board"``).
            options: Optional dict of the flags listed above.

        Returns:
            dict with ``success``, ``scope``, ``options``, ``stackup``,
            ``nets``, ``count``, ``totals``, optional ``pairs`` and the
            ``rules`` summary.  Each net carries ``unrouted``,
            ``unrouted_reason`` and ``length_unavailable_reason``:
            ``length_mm`` is ``None`` when the net is unrouted
            (``unrouted_reason`` says why), or when its pads are joined only
            through a pour (``length_unavailable_reason:
            "pour_only_connection"``); a net with a written track path
            measures exactly what it would measure without pours.  A
            ``length`` rule check on a pour-only net is reported as not
            evaluated with that reason, never as an unrouted net.  With
            ``render=True`` the result is ``(json_text, Image)``; if the
            render fails the dict is returned with ``render.rendered:
            false`` and the reason.
        """
        del ctx  # synchronous, read-only measurement
        return compute_length_report(pcb_path, scope, names=names, options=options)
