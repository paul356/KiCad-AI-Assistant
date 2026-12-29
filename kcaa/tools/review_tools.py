"""Read-only review tools for PCB routing and placement.

Both tools report evidence for an LLM to decide the next step; neither
writes the board, acquires a board lock, or creates a backup file.

``pcb_review_routing`` aggregates the existing DRC, ratsnest, copper-length
and custom-rule measurements, attributes DRC findings to nets/references
through the board tree, and can optionally render an overlay image.  DRC
types are classified for the report with :data:`COPPER_DRC_TYPES`: only
those type names count toward ``copper_violation_count``; every other type
(silkscreen, courtyard, edge, library, footprint, ...) counts as non-copper.

``pcb_review_placement`` reuses the exact score-placement calculation
(extracted into ``pcb_query_tools._build_placement_report``) and always
includes the deterministic indicators block, grouping its structured
legality findings into blocking and diagnostic violations.  It never calls
the B3 ``run_placement_gate``.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import re
from typing import Any

import matplotlib

matplotlib.use("Agg")
from fastmcp import Context, FastMCP
from fastmcp.utilities.types import Image
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt

from kcaa.placement.legality import BLOCKING_RULES
from kcaa.placement.objective import worst_contributors
from kcaa.tools import render_board_tools as _render
from kcaa.tools.drc_tools import run_drc_headless
from kcaa.tools.pcb_length_tools import (
    _VERDICT_KEY,
    _rule_applies,
    _settings_context,
    compute_length_report,
    detect_board_pairs,
)
from kcaa.tools.pcb_placement_helpers import _get_all_footprint_bboxes
from kcaa.tools.pcb_query_tools import (
    _build_placement_report,
    compute_ratsnest,
)
from kcaa.tools.render_lock import render_locked
from kcaa.utils.board_format import format_issue_payload, load_supported_pcb
from kcaa.utils.pcb_design_rules import get_custom_rules_from_file
from kcaa.utils.pcb_footprint_utils import get_fp_property
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

#: DRC ``type`` names treated as copper-related violations for the summary
#: ``copper_violation_count`` / ``non_copper_violation_count`` split.  Any
#: type outside this set (silkscreen, courtyard, edge, library, footprint,
#: schematic parity, ...) is counted as non-copper.  Classification is by
#: DRC type name only; DRC behaviour itself is unchanged.
COPPER_DRC_TYPES = frozenset(
    {
        "clearance",
        "copper_clearance",
        "copper_edge_clearance",
        "copper_sliver",
        "hole_clearance",
        "hole_to_hole",
        "isolated_copper",
        "pad_clearance",
        "shorting_items",
        "starved_thermal",
        "track_dangling",
        "track_in_pad",
        "track_length",
        "track_width",
        "tracks_crossing",
        "unconnected_items",
        "via_dangling",
        "via_diameter",
        "via_hole_clearance",
        "via_hole_larger_than_pad",
        "via_hole_to_hole",
    }
)

_BRACKET_NET_RE = re.compile(r"\[([^\[\]]+)\]")
_REF_OF_RE = re.compile(r"\bof\s+([A-Za-z][A-Za-z0-9_-]*)\b")
_REF_FOOTPRINT_RE = re.compile(r"\bFootprint\s+([A-Za-z][A-Za-z0-9_-]*)\b")
_DRC_CATEGORIES = ("violations", "unconnected_items", "schematic_parity")

_ROUTING_RENDER_COLORS = {
    "error": "#FF3B30",
    "warning": "#FFB300",
    "ratsnest": "#00E676",
    "length": "#E040FB",
    "skew": "#9C27B0",
}
_PLACEMENT_RENDER_COLORS = {
    "blocking": "#FF3B30",
    "diagnostic": "#FFB300",
    "hotspot": "#00BCD4",
}


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _to_float(value: Any) -> float | None:
    return float(value) if _is_number(value) else None


def _node_tag(node: Any) -> str:
    if isinstance(node, list) and node:
        return _sym(node[0])
    return ""


def _node_direct_str(node: list[Any], tag: str) -> str | None:
    for sub in node:
        if (
            isinstance(sub, list)
            and len(sub) >= 2
            and _sym(sub[0]) == tag
            and isinstance(sub[1], str)
        ):
            return _sym(sub[1])
    return None


def _node_list_str(node: list[Any], tag: str) -> list[str]:
    for sub in node:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == tag:
            return [_sym(value) for value in sub[1:] if isinstance(value, str)]
    return []


def _net_declaration_name(node: list[Any]) -> str:
    """Return the non-empty name of a ``(net <code> "<name>")`` form."""
    for value in node[1:]:
        if isinstance(value, str):
            name = _sym(value)
            if name:
                return name
    return ""


def _node_net_name(node: list[Any]) -> str:
    for sub in node:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "net":
            return _net_declaration_name(sub)
    return ""


def _collect_board_context(
    data: list[Any],
) -> tuple[set[str], set[str], dict[str, str]]:
    """Collect board net names, references and uuid→reference lookup."""
    net_names: set[str] = set()
    refs: set[str] = set()
    ref_by_uuid: dict[str, str] = {}
    for item in data:
        if not isinstance(item, list) or not item:
            continue
        tag = _node_tag(item)
        if tag == "footprint":
            ref = get_fp_property(item, "Reference") or ""
            if ref:
                refs.add(ref)
            fp_uuid = _node_direct_str(item, "uuid")
            if fp_uuid and ref:
                ref_by_uuid[fp_uuid] = ref
            for sub in item:
                if not (isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "pad"):
                    continue
                net = _node_net_name(sub)
                if net:
                    net_names.add(net)
                pad_uuid = _node_direct_str(sub, "uuid")
                if pad_uuid and ref:
                    ref_by_uuid[pad_uuid] = ref
        elif tag == "net":
            name = _net_declaration_name(item)
            if name:
                net_names.add(name)
        elif tag in ("segment", "arc", "via", "zone"):
            name = _node_net_name(item)
            if name:
                net_names.add(name)
    return net_names, refs, ref_by_uuid


def _parse_description_nets(description: str, board_nets: set[str]) -> set[str]:
    matches = {_sym(token) for token in _BRACKET_NET_RE.findall(description or "") if _sym(token)}
    return matches & board_nets


def _parse_description_refs(description: str, board_refs: set[str]) -> set[str]:
    found: set[str] = set()
    for regex in (_REF_OF_RE, _REF_FOOTPRINT_RE):
        for match in regex.finditer(description or ""):
            if match.group(1) in board_refs:
                found.add(match.group(1))
    return found


def _normalize_drc_violations(
    raw_violations: list[Any],
    board_net_names: set[str],
    board_refs: set[str],
    ref_by_uuid: dict[str, str],
) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    for raw in raw_violations:
        if not isinstance(raw, dict):
            continue
        raw_items = raw.get("items") or []
        items: list[dict[str, Any]] = []
        coords: list[tuple[float, float]] = []
        nets: set[str] = set()
        refs: set[str] = set()
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            description = raw_item.get("description", "") or ""
            uuid = raw_item.get("uuid", "") or ""
            x = _to_float(raw_item.get("x"))
            y = _to_float(raw_item.get("y"))
            ref: str | None = None
            if uuid and uuid in ref_by_uuid:
                ref = ref_by_uuid[uuid]
            else:
                parsed = _parse_description_refs(description, board_refs)
                if parsed:
                    ref = sorted(parsed)[0]
                    refs.update(parsed)
            if ref:
                refs.add(ref)
            nets |= _parse_description_nets(description, board_net_names)
            if x is not None and y is not None:
                coords.append((x, y))
            items.append(
                {
                    "description": description,
                    "uuid": uuid,
                    "x": x,
                    "y": y,
                    "ref": ref,
                }
            )

        description = raw.get("description", "") or ""
        nets |= _parse_description_nets(description, board_net_names)
        if not refs:
            refs |= _parse_description_refs(description, board_refs)

        position: dict[str, float] | None = None
        pos = raw.get("pos")
        if isinstance(pos, dict):
            px = _to_float(pos.get("x"))
            py = _to_float(pos.get("y"))
            if px is not None and py is not None:
                position = {"x": px, "y": py}
        if position is None and coords:
            position = {"x": float(coords[0][0]), "y": float(coords[0][1])}

        bbox: dict[str, float] | None = None
        if coords:
            xs = [coord[0] for coord in coords]
            ys = [coord[1] for coord in coords]
            bbox = {
                "x_min": float(min(xs)),
                "y_min": float(min(ys)),
                "x_max": float(max(xs)),
                "y_max": float(max(ys)),
            }

        category = raw.get("category", "violations")
        if category not in _DRC_CATEGORIES:
            category = "violations"
        violations.append(
            {
                "type": str(raw.get("type", "") or ""),
                "severity": str(raw.get("severity", "") or ""),
                "category": category,
                "layer": str(raw.get("layer", "") or ""),
                "description": description,
                "position": position,
                "bbox": bbox,
                "nets": sorted(nets),
                "refs": sorted(refs),
                "items": items,
                "_excluded": bool(raw.get("excluded", False)),
            }
        )
    return violations


def _filter_drc_violations(
    violations: list[dict[str, Any]],
    selected_nets: set[str] | None,
) -> list[dict[str, Any]]:
    if selected_nets is None:
        return [dict(violation) for violation in violations]
    filtered: list[dict[str, Any]] = []
    for violation in violations:
        overlap = set(violation["nets"]) & selected_nets
        if not overlap:
            continue
        kept = dict(violation)
        kept["nets"] = sorted(overlap)
        filtered.append(kept)
    return filtered


def _public_violation(violation: dict[str, Any]) -> dict[str, Any]:
    return {
        **{
            key: violation[key]
            for key in (
                "type",
                "severity",
                "category",
                "layer",
                "description",
                "position",
                "bbox",
                "nets",
                "refs",
                "items",
            )
        },
        "excluded": bool(violation.get("_excluded", False)),
    }


def _drc_violation_sort_key(violation: dict[str, Any]) -> tuple[Any, ...]:
    position = violation.get("position")
    y = float(position["y"]) if isinstance(position, dict) else math.inf
    x = float(position["x"]) if isinstance(position, dict) else math.inf
    first_uuid = ""
    for item in violation.get("items", []):
        if item.get("uuid"):
            first_uuid = item["uuid"]
            break
    return (y, x, first_uuid, violation.get("description", ""))


def _build_drc_block(
    drc_raw: dict[str, Any] | None,
    drc_error: str | None,
    board_net_names: set[str],
    board_refs: set[str],
    ref_by_uuid: dict[str, str],
    selected_nets: set[str] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, int]]:
    drc_success = bool(isinstance(drc_raw, dict) and drc_raw.get("success") is True)
    if not drc_success:
        error = drc_error
        if error is None:
            error = (
                str(drc_raw.get("error", "DRC unavailable"))
                if isinstance(drc_raw, dict)
                else "DRC unavailable"
            )
        block = {
            "available": False,
            "success": False,
            "error": error,
            "kicad_version": "",
            "total_count": 0,
            "error_count": 0,
            "warning_count": 0,
            "exclusion_count": 0,
            "by_type": {},
            "by_category": dict.fromkeys(_DRC_CATEGORIES, 0),
            "non_copper_counts": {},
            "groups": [],
        }
        counts = {
            "total": 0,
            "error": 0,
            "warning": 0,
            "exclusion": 0,
            "copper": 0,
            "non_copper": 0,
        }
        return block, [], counts

    raw_violations = drc_raw.get("violations") or []
    if not isinstance(raw_violations, list):
        raw_violations = []
    normalized = _normalize_drc_violations(raw_violations, board_net_names, board_refs, ref_by_uuid)
    filtered = _filter_drc_violations(normalized, selected_nets)
    exclusion_count = sum(1 for violation in filtered if violation["_excluded"])
    included = [violation for violation in filtered if not violation["_excluded"]]
    public = [_public_violation(violation) for violation in included]

    total_count = len(public)
    error_count = sum(1 for violation in public if violation["severity"] == "error")
    warning_count = sum(1 for violation in public if violation["severity"] == "warning")

    by_type_counter: dict[str, int] = {}
    non_copper_counter: dict[str, int] = {}
    by_category = dict.fromkeys(_DRC_CATEGORIES, 0)
    for violation in public:
        vtype = violation["type"]
        by_type_counter[vtype] = by_type_counter.get(vtype, 0) + 1
        if vtype not in COPPER_DRC_TYPES:
            non_copper_counter[vtype] = non_copper_counter.get(vtype, 0) + 1
        by_category[violation["category"]] += 1

    copper_count = sum(1 for violation in public if violation["type"] in COPPER_DRC_TYPES)
    non_copper_count = total_count - copper_count

    group_map: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for violation in public:
        key = (violation["type"], violation["severity"], violation["category"])
        group_map.setdefault(key, []).append(violation)
    groups: list[dict[str, Any]] = []
    for key in sorted(group_map):
        members = sorted(group_map[key], key=_drc_violation_sort_key)
        groups.append(
            {
                "type": key[0],
                "severity": key[1],
                "category": key[2],
                "count": len(members),
                "violations": members,
            }
        )

    block = {
        "available": True,
        "success": True,
        "error": None,
        "kicad_version": str(drc_raw.get("kicad_version", "") or ""),
        "total_count": total_count,
        "error_count": error_count,
        "warning_count": warning_count,
        "exclusion_count": exclusion_count,
        "by_type": {key: by_type_counter[key] for key in sorted(by_type_counter)},
        "by_category": by_category,
        "non_copper_counts": {key: non_copper_counter[key] for key in sorted(non_copper_counter)},
        "groups": groups,
    }
    counts = {
        "total": total_count,
        "error": error_count,
        "warning": warning_count,
        "exclusion": exclusion_count,
        "copper": copper_count,
        "non_copper": non_copper_count,
    }
    return block, public, counts


def _length_violation_sort_key(violation: dict[str, Any]) -> tuple[Any, ...]:
    limit = violation.get("limit")
    return (
        violation.get("kind", ""),
        violation.get("net") or "",
        tuple(violation.get("pair") or ()),
        violation.get("rule") or "",
        float(limit) if _is_number(limit) else float("-inf"),
    )


def _rules_unavailable_error(report: Any, scope: str) -> str | None:
    """Return an error when a length report's custom-rule summary is unusable."""
    if not isinstance(report, dict):
        return f"custom rules unavailable: {scope} length report is not a dict"
    rules = report.get("rules")
    if isinstance(rules, dict) and rules.get("available") is True:
        return None
    if isinstance(rules, dict):
        reason = rules.get("reason") or rules.get("error") or "unknown error"
    else:
        reason = "length report has no rules summary"
    return f"custom rules unavailable: {reason}"


def _build_length_block(
    pcb_path: str,
    data: list[Any],
    net_names: set[str],
    selected_nets: set[str] | None,
) -> tuple[dict[str, Any], dict[str, float | None]]:
    empty_block = {
        "available": False,
        "error": None,
        "violations": [],
        "nets_over": [],
        "pairs_over": [],
        "evaluated_nets": 0,
        "evaluated_pairs": 0,
    }
    try:
        board_report = compute_length_report(
            pcb_path,
            "board",
            options={"with_rules": True},
            data=data,
        )
    except Exception as exc:  # noqa: BLE001 - one failed block must not fail the report
        empty_block["error"] = str(exc)
        return empty_block, {}
    if not isinstance(board_report, dict) or not board_report.get("success"):
        error = (
            str(board_report.get("error", "length report failed"))
            if isinstance(board_report, dict)
            else "length report returned an image"
        )
        empty_block["error"] = error
        return empty_block, {}
    board_rules_error = _rules_unavailable_error(board_report, "board")
    if board_rules_error is not None:
        empty_block["error"] = board_rules_error
        return empty_block, {}

    nets_rows = board_report.get("nets") or []
    length_by_net: dict[str, float | None] = {}
    length_violations: list[dict[str, Any]] = []
    evaluated_nets = 0
    for row in nets_rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if name is not None:
            length_by_net[name] = _to_float(row.get("length_mm"))
        checks = row.get("rules") or []
        has_length_check = False
        for check in checks:
            if not isinstance(check, dict):
                continue
            if check.get("constraint") != "length":
                continue
            has_length_check = True
            if check.get(_VERDICT_KEY) is False:
                length_violations.append(
                    {
                        "kind": "length",
                        "net": name,
                        "pair": None,
                        "rule": check.get("rule"),
                        "actual": _to_float(check.get("actual_mm")),
                        "limit": _to_float(check.get("limit_mm")),
                        "detail": check,
                    }
                )
        if has_length_check and (selected_nets is None or name in selected_nets):
            evaluated_nets += 1

    skew_violations: list[dict[str, Any]] = []
    evaluated_pairs = 0
    try:
        pair_names = detect_board_pairs(pcb_path, data=data)
    except Exception as exc:  # noqa: BLE001
        empty_block["error"] = f"pair detection failed: {exc}"
        return empty_block, {}
    if pair_names:
        try:
            pair_report = compute_length_report(
                pcb_path,
                "pair",
                names=pair_names,
                options={"with_rules": True},
                data=data,
            )
        except Exception as exc:  # noqa: BLE001
            pair_report = {"success": False, "error": str(exc)}
        if not isinstance(pair_report, dict) or not pair_report.get("success"):
            error = (
                pair_report.get("error", "pair length report failed")
                if isinstance(pair_report, dict)
                else "pair length report failed"
            )
            empty_block["error"] = f"pair length report failed: {error}"
            return empty_block, {}
        pair_rules_error = _rules_unavailable_error(pair_report, "pair")
        if pair_rules_error is not None:
            empty_block["error"] = pair_rules_error
            return empty_block, {}
        custom = get_custom_rules_from_file(pcb_path)
        if not isinstance(custom, dict) or not custom.get("success"):
            reason = (
                custom.get("error", "unknown error")
                if isinstance(custom, dict)
                else "unknown error"
            )
            empty_block["error"] = f"custom rules unavailable: {reason}"
            return empty_block, {}
        rules = custom.get("rules", []) or []
        try:
            sorted_nets = sorted(net_names)
            net_to_class, _classes, class_names, _settings = _settings_context(
                pcb_path, data=data, nets=sorted_nets
            )
            board_names = set(sorted_nets) | class_names
        except Exception:  # noqa: BLE001
            net_to_class, class_names, board_names = {}, set(), set(net_names)
        for row in pair_report.get("pairs") or []:
            if not isinstance(row, dict):
                continue
            pair_nets = row.get("nets") or []
            if not isinstance(pair_nets, list) or len(pair_nets) != 2:
                continue
            net_p, net_n = pair_nets[0], pair_nets[1]
            pair_label = row.get("name") or f"{net_p}/{net_n}"
            skew_actual = _to_float(row.get("skew_mm"))
            pair_has_skew_check = False
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                condition = rule.get("condition")
                if not (
                    _rule_applies(
                        condition,
                        net_p,
                        net_to_class.get(net_p)
                        or ("Default" if "Default" in class_names else None),
                        board_names,
                    )
                    or _rule_applies(
                        condition,
                        net_n,
                        net_to_class.get(net_n)
                        or ("Default" if "Default" in class_names else None),
                        board_names,
                    )
                ):
                    continue
                for constraint in rule.get("constraints", []) or []:
                    if not isinstance(constraint, dict) or constraint.get("type") != "skew":
                        continue
                    if skew_actual is None:
                        continue
                    bounds: list[tuple[str, float]] = []
                    for bound in ("min", "max"):
                        limit = _to_float(constraint.get(bound))
                        if limit is not None:
                            bounds.append((bound, limit))
                    if not bounds:
                        continue
                    pair_has_skew_check = True
                    for bound, limit in bounds:
                        failed = skew_actual < limit if bound == "min" else skew_actual > limit
                        if not failed:
                            continue
                        detail = {
                            "rule": rule.get("name"),
                            "severity": rule.get("severity", "error"),
                            "condition": condition,
                            "constraint": "skew",
                            "bound": bound,
                            "limit_mm": limit,
                            "actual_mm": skew_actual,
                            _VERDICT_KEY: False,
                            "pair": pair_label,
                            "nets": [net_p, net_n],
                        }
                        skew_violations.append(
                            {
                                "kind": "skew",
                                "net": None,
                                "pair": [net_p, net_n],
                                "rule": rule.get("name"),
                                "actual": skew_actual,
                                "limit": limit,
                                "detail": detail,
                            }
                        )
            if pair_has_skew_check and (
                selected_nets is None or net_p in selected_nets or net_n in selected_nets
            ):
                evaluated_pairs += 1

    violations = length_violations + skew_violations
    if selected_nets is not None:
        filtered: list[dict[str, Any]] = []
        for violation in violations:
            if violation["kind"] == "length":
                if violation["net"] in selected_nets:
                    filtered.append(violation)
            elif any(net in selected_nets for net in violation["pair"] or []):
                filtered.append(violation)
        violations = filtered
    violations.sort(key=_length_violation_sort_key)

    nets_over = sorted(
        {
            violation["net"]
            for violation in violations
            if violation["kind"] == "length" and violation["net"]
        }
    )
    pairs_over = [
        list(pair)
        for pair in sorted(
            {
                tuple(violation["pair"])
                for violation in violations
                if violation["kind"] == "skew" and violation["pair"]
            }
        )
    ]
    block = {
        "available": True,
        "error": None,
        "violations": violations,
        "nets_over": nets_over,
        "pairs_over": pairs_over,
        "evaluated_nets": evaluated_nets,
        "evaluated_pairs": evaluated_pairs,
    }
    return block, length_by_net


def _build_connectivity_block(
    ratsnest: dict[str, Any],
    public_drc_violations: list[dict[str, Any]],
    selected_nets: set[str] | None,
) -> dict[str, Any]:
    unavailable = ratsnest.get("success") is False
    unconnected = [] if unavailable else (ratsnest.get("unconnected") or [])
    if selected_nets is not None:
        unconnected = [
            record
            for record in unconnected
            if isinstance(record, dict) and record.get("net") in selected_nets
        ]
    by_net_acc: dict[str, list[dict[str, Any]]] = {}
    for record in unconnected:
        if not isinstance(record, dict):
            continue
        net = record.get("net")
        source = record.get("from") or {}
        target = record.get("to") or {}
        if not net:
            continue
        by_net_acc.setdefault(net, []).append(
            {
                "from": {
                    "ref": source.get("ref"),
                    "pad": source.get("pad"),
                    "x": source.get("x"),
                    "y": source.get("y"),
                },
                "to": {
                    "ref": target.get("ref"),
                    "pad": target.get("pad"),
                    "x": target.get("x"),
                    "y": target.get("y"),
                },
            }
        )
    by_net = {
        net: {"count": len(pairs), "pairs": pairs} for net, pairs in sorted(by_net_acc.items())
    }

    unconnected_drc = [
        violation
        for violation in public_drc_violations
        if violation.get("category") == "unconnected_items"
    ]
    drc_unconnected_by_net: dict[str, int] = {}
    for violation in unconnected_drc:
        nets = violation.get("nets") or []
        for net in set(nets):
            if selected_nets is not None and net not in selected_nets:
                continue
            drc_unconnected_by_net[net] = drc_unconnected_by_net.get(net, 0) + 1

    return {
        "available": not unavailable,
        "error": ratsnest.get("error") if unavailable else None,
        "fully_routed": None if unavailable else len(unconnected) == 0,
        "unconnected_count": None if unavailable else len(unconnected),
        "by_net": by_net,
        "drc_unconnected_count": len(unconnected_drc),
        "drc_unconnected_by_net": {
            net: drc_unconnected_by_net[net] for net in sorted(drc_unconnected_by_net)
        },
    }


def _build_net_summary(
    data: list[Any],
    net_names: set[str],
    selected_nets: set[str] | None,
    length_by_net: dict[str, float | None],
    public_drc_violations: list[dict[str, Any]],
    connectivity: dict[str, Any],
    length_block: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    summary: dict[str, dict[str, Any]] = {}
    for net in sorted(net_names):
        if selected_nets is not None and net not in selected_nets:
            continue
        summary[net] = {
            "segments": 0,
            "arcs": 0,
            "vias": 0,
            "layers": set(),
            "drc_violation_count": 0,
            "drc_by_type": {},
            "unconnected_count": 0,
            "length_violations": 0,
            "length_mm": length_by_net.get(net),
        }

    for item in data:
        if not isinstance(item, list) or not item:
            continue
        tag = _node_tag(item)
        if tag in ("segment", "arc"):
            net = _node_net_name(item)
            if net not in summary:
                continue
            entry = summary[net]
            entry["segments" if tag == "segment" else "arcs"] += 1
            layer = _node_direct_str(item, "layer")
            if layer:
                entry["layers"].add(layer)
        elif tag == "via":
            net = _node_net_name(item)
            if net not in summary:
                continue
            entry = summary[net]
            entry["vias"] += 1
            for layer in _node_list_str(item, "layers"):
                entry["layers"].add(layer)

    for violation in public_drc_violations:
        vtype = violation.get("type", "")
        for net in violation.get("nets") or []:
            if net not in summary:
                continue
            entry = summary[net]
            entry["drc_violation_count"] += 1
            entry["drc_by_type"][vtype] = entry["drc_by_type"].get(vtype, 0) + 1

    for net, info in connectivity["by_net"].items():
        if net in summary:
            summary[net]["unconnected_count"] = info["count"]

    for violation in length_block["violations"]:
        if violation["kind"] == "length":
            net = violation.get("net")
            if net in summary:
                summary[net]["length_violations"] += 1
        else:
            for net in violation.get("pair") or []:
                if net in summary:
                    summary[net]["length_violations"] += 1

    result: dict[str, dict[str, Any]] = {}
    for net in sorted(summary):
        entry = summary[net]
        result[net] = {
            "segments": entry["segments"],
            "arcs": entry["arcs"],
            "vias": entry["vias"],
            "layers": sorted(entry["layers"]),
            "drc_violation_count": entry["drc_violation_count"],
            "drc_by_type": {key: entry["drc_by_type"][key] for key in sorted(entry["drc_by_type"])},
            "unconnected_count": entry["unconnected_count"],
            "length_violations": entry["length_violations"],
            "length_mm": entry["length_mm"],
        }
    return result


def _render_base_png(
    pcb_path: str,
    overlay: Any,
    extra_edges: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
) -> bytes:
    board = _render.parse_board(pcb_path)
    xmin, ymin, xmax, ymax = _render._bounds(board, list(extra_edges or []))
    fig, ax, eff_dpi, _mm_per_px = _render._new_board_figure(xmin, ymin, xmax, ymax, 200)
    try:
        _render._draw_board_layers(
            ax,
            board,
            show_pad_labels=False,
            show_footprint_refs=True,
        )
        overlay(ax, board)
        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=_render._BG_COLOR, dpi=eff_dpi)
        return buf.getvalue()
    finally:
        plt.close(fig)


_RENDER_LEGEND = (
    "Routing review  clean={clean}  DRC={drc}  unconnected={unconnected}  "
    "length/skew={length}/{skew}  red=DRC error  amber=DRC warning  "
    "green=ratsnest  magenta/purple=length/skew"
)
_PLACEMENT_LEGEND = (
    "Placement review  clean={clean}  violations={total}  blocking={blocking}  "
    "diagnostic={diagnostic}  red=blocking  amber=diagnostic  cyan=density hotspot"
)


@render_locked
def _render_routing_image(pcb_path: str, report: dict[str, Any]) -> bytes:
    """Render the routing review overlay as PNG bytes (read-only)."""
    edges: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for info in report["connectivity"]["by_net"].values():
        for pair in info["pairs"]:
            source = pair["from"]
            target = pair["to"]
            if _is_number(source.get("x")) and _is_number(source.get("y")):
                if _is_number(target.get("x")) and _is_number(target.get("y")):
                    edges.append(
                        (
                            (float(source["x"]), float(source["y"])),
                            (float(target["x"]), float(target["y"])),
                        )
                    )

    def overlay(ax: Any, board: Any) -> None:
        colors = _ROUTING_RENDER_COLORS
        for info in report["connectivity"]["by_net"].values():
            for pair in info["pairs"]:
                source = pair["from"]
                target = pair["to"]
                if not (
                    _is_number(source.get("x"))
                    and _is_number(source.get("y"))
                    and _is_number(target.get("x"))
                    and _is_number(target.get("y"))
                ):
                    continue
                sx, sy = float(source["x"]), float(source["y"])
                tx, ty = float(target["x"]), float(target["y"])
                ax.plot(
                    [sx, tx],
                    [sy, ty],
                    color=colors["ratsnest"],
                    linewidth=1.4,
                    linestyle=(0, (4, 2)),
                    alpha=0.9,
                    zorder=11,
                )
                ax.plot(
                    [sx],
                    [sy],
                    marker="o",
                    markersize=4,
                    color=colors["ratsnest"],
                    linestyle="none",
                    zorder=12,
                )
                ax.plot(
                    [tx],
                    [ty],
                    marker="o",
                    markersize=4,
                    color=colors["ratsnest"],
                    linestyle="none",
                    zorder=12,
                )

        for group in report["drc"]["groups"]:
            for violation in group["violations"]:
                color = (
                    colors["error"] if violation.get("severity") == "error" else colors["warning"]
                )
                bbox = violation.get("bbox")
                if isinstance(bbox, dict):
                    width = max(float(bbox["x_max"]) - float(bbox["x_min"]), 0.01)
                    height = max(float(bbox["y_max"]) - float(bbox["y_min"]), 0.01)
                    ax.add_patch(
                        mpatches.Rectangle(
                            (float(bbox["x_min"]), float(bbox["y_min"])),
                            width,
                            height,
                            fill=False,
                            edgecolor=color,
                            linewidth=1.4,
                            zorder=13,
                        )
                    )
                position = violation.get("position")
                if isinstance(position, dict) and _is_number(position.get("x")):
                    if _is_number(position.get("y")):
                        ax.plot(
                            [float(position["x"])],
                            [float(position["y"])],
                            marker="o",
                            markersize=8,
                            markerfacecolor="none",
                            markeredgecolor=color,
                            markeredgewidth=1.8,
                            linestyle="none",
                            zorder=14,
                        )

        net_centers: dict[str, list[tuple[float, float]]] = {}
        for pad in board.pads:
            if pad.net:
                net_centers.setdefault(pad.net, []).append(pad.center)
        for violation in report["length"]["violations"]:
            if violation["kind"] == "length" and violation.get("net"):
                nets = [violation["net"]]
                color = colors["length"]
            else:
                nets = list(violation.get("pair") or [])
                color = colors["skew"]
            for net in nets:
                points = net_centers.get(net) or []
                if not points:
                    continue
                cx = sum(point[0] for point in points) / len(points)
                cy = sum(point[1] for point in points) / len(points)
                ax.plot(
                    [cx],
                    [cy],
                    marker="D",
                    markersize=7,
                    color=color,
                    linestyle="none",
                    zorder=15,
                )

        summary = report["summary"]
        ax.figure.text(
            0.01,
            0.99,
            _RENDER_LEGEND.format(
                clean=summary["clean"],
                drc=summary["drc_violation_count"],
                unconnected=summary["unconnected_count"],
                length=summary["length_violation_count"],
                skew=summary["skew_violation_count"],
            ),
            color="#E8E8E8",
            fontsize=7,
            ha="left",
            va="top",
            zorder=20,
        )

    return _render_base_png(pcb_path, overlay, edges)


@render_locked
def _render_placement_image(pcb_path: str, report: dict[str, Any]) -> bytes:
    """Render the placement review overlay as PNG bytes (read-only)."""
    data = load_pcb(pcb_path)
    bbox_by_ref = {bbox["ref"]: bbox for bbox in _get_all_footprint_bboxes(data) if bbox.get("ref")}

    def overlay(ax: Any, board: Any) -> None:
        colors = _PLACEMENT_RENDER_COLORS
        for violation in report["violations"]:
            reference = str(violation.get("reference", "") or "")
            rule = str(violation.get("rule", "") or "")
            blocking = rule in BLOCKING_RULES
            color = colors["blocking" if blocking else "diagnostic"]
            bbox = bbox_by_ref.get(reference)
            if bbox is not None:
                width = max(float(bbox["max_x"]) - float(bbox["min_x"]), 0.01)
                height = max(float(bbox["max_y"]) - float(bbox["min_y"]), 0.01)
                ax.add_patch(
                    mpatches.Rectangle(
                        (float(bbox["min_x"]), float(bbox["min_y"])),
                        width,
                        height,
                        fill=False,
                        edgecolor=color,
                        linewidth=1.8,
                        zorder=13,
                    )
                )
            location = violation.get("location") or {}
            x = location.get("x")
            y = location.get("y")
            if _is_number(x) and _is_number(y):
                ax.plot(
                    [float(x)],
                    [float(y)],
                    marker="o",
                    markersize=7,
                    markerfacecolor="none",
                    markeredgecolor=color,
                    markeredgewidth=1.6,
                    linestyle="none",
                    zorder=14,
                )
                ax.text(
                    float(x),
                    float(y),
                    f"{reference}: {rule}",
                    color=color,
                    fontsize=6,
                    ha="left",
                    va="bottom",
                    zorder=15,
                )

        density = report["hotspots"]["density"]
        cell = density.get("grid_size_mm")
        if (
            _is_number(density.get("peak_density"))
            and float(density["peak_density"]) > 0.0
            and _is_number(cell)
            and float(cell) > 0.0
        ):
            hx = float(density["x"])
            hy = float(density["y"])
            side = float(cell)
            ax.add_patch(
                mpatches.Rectangle(
                    (hx - side / 2.0, hy - side / 2.0),
                    side,
                    side,
                    fill=False,
                    edgecolor=colors["hotspot"],
                    linestyle="--",
                    linewidth=1.5,
                    zorder=12,
                )
            )
            ax.plot(
                [hx],
                [hy],
                marker="+",
                markersize=8,
                color=colors["hotspot"],
                linestyle="none",
                zorder=13,
            )

        ax.figure.text(
            0.01,
            0.99,
            _PLACEMENT_LEGEND.format(
                clean=report["clean"],
                total=len(report["violations"]),
                blocking=len(report["blocking_violations"]),
                diagnostic=len(report["diagnostic_violations"]),
            ),
            color="#E8E8E8",
            fontsize=7,
            ha="left",
            va="top",
            zorder=20,
        )

    return _render_base_png(pcb_path, overlay, [])


async def _maybe_render(
    report: dict[str, Any],
    pcb_path: str,
    include_image: bool,
    output_dir: str | None,
    filename_prefix: str,
    render_fn: Any,
) -> dict[str, Any] | tuple[str, Image]:
    if not include_image:
        report["render"] = {"rendered": False, "output_path": None, "reason": None}
        return report
    try:
        png = await asyncio.to_thread(render_fn, pcb_path, report)
        output_path: str | None = None
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)
            stem = os.path.splitext(os.path.basename(pcb_path))[0]
            output_path = os.path.join(output_dir, f"{filename_prefix}_{stem}.png")
            with open(output_path, "wb") as fh:
                fh.write(png)
        report["render"] = {
            "rendered": True,
            "output_path": output_path,
            "reason": None,
        }
        return json.dumps(report, ensure_ascii=False), Image(data=png, format="png")
    except Exception as exc:  # noqa: BLE001 - render failure must not fail the report
        report["render"] = {
            "rendered": False,
            "output_path": None,
            "reason": str(exc),
        }
        return report


def _load_board_for_review(
    pcb_path: str,
) -> tuple[list[Any] | None, dict[str, Any] | None]:
    if not isinstance(pcb_path, str) or not os.path.isfile(pcb_path):
        return None, {"success": False, "error": f"PCB not found: {pcb_path}"}
    try:
        data, issue = load_supported_pcb(pcb_path)
    except (OSError, ValueError) as exc:
        return None, {"success": False, "error": f"Cannot read PCB: {exc}"}
    if issue is not None:
        return None, format_issue_payload(issue)
    if not isinstance(data, list) or not data:
        return None, {"success": False, "error": f"Not a KiCad PCB file: {pcb_path}"}
    return data, None


def register_review_tools(mcp: FastMCP) -> None:
    """Register read-only routing and placement review tools."""

    @mcp.tool()
    async def pcb_review_routing(
        pcb_path: str,
        nets: list[str] | None = None,
        include_image: bool = False,
        output_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any] | tuple[str, Image]:
        """Read-only routing review report: DRC, ratsnest, length/skew and per-net state.

        Read-only: the board file is never written, no ``.bak`` is created,
        and no board lock is acquired.  Missing or unreadable boards return
        ``{"success": False, "error": ...}``.

        Aggregates ``run_drc_headless(severity="all", all_track_errors=True)``
        (violations are grouped by ``(type, severity, category)`` and each
        violation carries net/reference attribution parsed from the DRC item
        descriptions and checked against the board tree, position, item
        bounding box and items), ``compute_ratsnest`` unconnected pads,
        ``compute_length_report`` board/pair scope results and the board's
        ``.kicad_dru`` length/skew constraints.  Only failed rule checks
        (``pass is False``) become length/skew violations; a board without a
        rule declares nothing.  DRC copper-related types are listed in
        :data:`COPPER_DRC_TYPES`; every other type counts as non-copper.
        Excluded DRC findings are counted only in ``drc.exclusion_count``:
        they are omitted from groups and all violation counts, and every
        reported violation carries ``"excluded": false``.  ``clean`` is true
        only when the filter matched (or was absent), DRC succeeded, the
        length/rule source was available, and the filtered report has no
        DRC violations, no unconnected pads and no length/skew violations.
        A DRC failure keeps the report usable with ``drc.available`` /
        ``drc.success`` false and ``clean`` false.  A failed length report,
        pair detection failure or unreadable/unparseable ``.kicad_dru``
        keeps ``length.available`` false with ``length.error`` set and
        ``clean`` false.

        ``nets=None`` and ``nets=[]`` report the whole board.  Any other
        non-empty list limits DRC groups, connectivity, length results, net
        summaries and summary counts to the matched nets; unmatched names
        are listed in ``unmatched_nets``.  When a non-empty list matches
        none of the board's nets, ``summary.filter_matched`` is false and
        ``clean`` is false (empty sections and no vacuous pass); partial
        matches report normally.  With ``include_image=True`` an SVG-free
        PNG overlay (DRC errors red, warnings amber, ratsnest green,
        length/skew magenta/purple) is returned as ``(json_text, Image)``;
        a rendering failure returns the JSON dict with ``render.rendered``
        false and a reason.  With ``output_dir`` (only when
        ``include_image=True``) the PNG is also written as
        ``review_routing_<board_stem>.png`` and ``render.output_path`` names
        it.  With ``include_image=False`` no file is written even when
        ``output_dir`` is supplied.

        Args:
            pcb_path: Path to the .kicad_pcb file.
            nets: Optional net names to filter the report to.
            include_image: Return ``(json_text, Image)`` with an overlay.
            output_dir: Optional directory for the overlay PNG.
            ctx: MCP context (unused).

        Returns:
            The fixed routing review schema (``success``, ``pcb_path``,
            ``nets_filter``, ``unmatched_nets``, ``clean``, ``summary``,
            ``drc``, ``connectivity``, ``length``, ``net_summary``,
            ``render``).  ``summary.filter_matched`` is always present.
        """
        del ctx
        data, error = _load_board_for_review(pcb_path)
        if error is not None or data is None:
            return error or {"success": False, "error": "Cannot read PCB"}
        if _sym(data[0]) != "kicad_pcb":
            return {"success": False, "error": f"Not a KiCad PCB file: {pcb_path}"}

        board_net_names, board_refs, ref_by_uuid = _collect_board_context(data)

        selected_nets: set[str] | None = None
        nets_filter: list[str] | None = None
        unmatched_nets: list[str] = []
        filter_matched = True
        if nets:
            nets_filter = []
            for name in nets:
                if not isinstance(name, str):
                    continue
                if name in board_net_names:
                    if name not in nets_filter:
                        nets_filter.append(name)
                elif name not in unmatched_nets:
                    unmatched_nets.append(name)
            selected_nets = set(nets_filter)
            filter_matched = bool(nets_filter)

        drc_raw: dict[str, Any] | None
        drc_error: str | None = None
        try:
            drc_raw = await asyncio.to_thread(
                run_drc_headless,
                pcb_path,
                severity="all",
                all_track_errors=True,
            )
        except Exception as exc:  # noqa: BLE001 - DRC failure must not fail the report
            drc_raw = None
            drc_error = str(exc)

        drc_block, public_drc, drc_counts = _build_drc_block(
            drc_raw,
            drc_error,
            board_net_names,
            board_refs,
            ref_by_uuid,
            selected_nets,
        )

        try:
            ratsnest = compute_ratsnest(pcb_path)
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": f"Connectivity failed: {exc}"}
        if ratsnest.get("success") is False:
            payload = dict(ratsnest)
            payload.setdefault("success", False)
            payload.setdefault("error", "Connectivity unavailable")
            return payload
        connectivity = _build_connectivity_block(ratsnest, public_drc, selected_nets)

        length_block, length_by_net = _build_length_block(
            pcb_path, data, board_net_names, selected_nets
        )

        net_summary = _build_net_summary(
            data,
            board_net_names,
            selected_nets,
            length_by_net,
            public_drc,
            connectivity,
            length_block,
        )

        affected_nets: set[str] = set()
        affected_refs: set[str] = set()
        for violation in public_drc:
            affected_nets.update(violation.get("nets") or [])
            affected_refs.update(violation.get("refs") or [])
        for info in connectivity["by_net"].values():
            for pair in info["pairs"]:
                for key in ("from", "to"):
                    ref = pair[key].get("ref")
                    if ref:
                        affected_refs.add(ref)
        affected_nets.update(connectivity["by_net"].keys())
        for violation in length_block["violations"]:
            if violation["kind"] == "length":
                if violation.get("net"):
                    affected_nets.add(violation["net"])
            else:
                affected_nets.update(violation.get("pair") or [])

        length_violation_count = sum(
            1 for violation in length_block["violations"] if violation["kind"] == "length"
        )
        skew_violation_count = sum(
            1 for violation in length_block["violations"] if violation["kind"] == "skew"
        )
        unconnected_count = connectivity["unconnected_count"]
        clean = bool(
            connectivity["available"]
            and filter_matched
            and drc_block["success"]
            and length_block["available"]
            and drc_counts["total"] == 0
            and unconnected_count == 0
            and not length_block["violations"]
        )
        summary = {
            "clean": clean,
            "pass": clean,
            "filter_matched": filter_matched,
            "drc_available": drc_block["available"],
            "drc_violation_count": drc_counts["total"],
            "drc_error_count": drc_counts["error"],
            "drc_warning_count": drc_counts["warning"],
            "copper_violation_count": drc_counts["copper"],
            "non_copper_violation_count": drc_counts["non_copper"],
            "unconnected_count": unconnected_count,
            "unconnected_net_count": len(connectivity["by_net"]),
            "length_violation_count": length_violation_count,
            "skew_violation_count": skew_violation_count,
            "affected_nets": sorted(affected_nets),
            "affected_refs": sorted(affected_refs),
        }
        report = {
            "success": True,
            "pcb_path": pcb_path,
            "nets_filter": nets_filter,
            "unmatched_nets": unmatched_nets,
            "clean": clean,
            "summary": summary,
            "drc": drc_block,
            "connectivity": connectivity,
            "length": length_block,
            "net_summary": net_summary,
            "render": {"rendered": False, "output_path": None, "reason": None},
        }
        return await _maybe_render(
            report,
            pcb_path,
            include_image,
            output_dir,
            "review_routing",
            _render_routing_image,
        )

    @mcp.tool()
    async def pcb_review_placement(
        pcb_path: str,
        *,
        top_n: int = 5,
        edge_clearance_mm: float | None = None,
        weights: dict[str, Any] | None = None,
        baseline: dict[str, Any] | None = None,
        include_image: bool = False,
        output_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any] | tuple[str, Image]:
        """Read-only placement review report: score, legality, hotspots and diagnostics.

        Read-only: the board file is never written, no ``.bak`` is created,
        and no board lock is acquired.  Missing or unreadable boards return
        ``{"success": False, "error": ...}``.  ``top_n`` must be an integer
        in ``1..20`` (``ValueError`` otherwise); invalid ``weights``,
        ``baseline`` or ``edge_clearance_mm`` raise ``ValueError`` as in
        ``score_placement``.  The tool never calls ``run_placement_gate``.

        Reuses :func:`kcaa.tools.pcb_query_tools._build_placement_report`
        with ``include_indicators=True`` so ``objective``, ``objective_terms``,
        ``objective_basis``, ``metrics``, ``legality`` and ``indicators``
        match ``score_placement(pcb_path, include_indicators=True)`` for the
        same arguments.  ``violations`` are the legality findings sorted by
        ``(reference, rule, value)``; ``blocking_violations`` are the four
        blocking rules and ``diagnostic_violations`` the remaining findings
        (for example ``edge_clearance``).  ``clean`` is true exactly when
        ``legality.violation_count == 0``.  ``hotspots.hpwl_contributors``
        is ``worst_contributors`` truncated to ``top_n`` and
        ``hotspots.density`` echoes the score density hotspot.

        With ``include_image=True`` a PNG overlay (blocking violations red,
        diagnostic findings amber, density hotspot cyan) is returned as
        ``(json_text, Image)``; a rendering failure returns the JSON dict
        with ``render.rendered`` false and a reason.  With ``output_dir``
        (only when ``include_image=True``) the PNG is also written as
        ``review_placement_<board_stem>.png`` and ``render.output_path``
        names it.  With ``include_image=False`` no file is written even when
        ``output_dir`` is supplied.

        Args:
            pcb_path: Path to the .kicad_pcb file.
            top_n: Number of HPWL contributor hotspots to report (1..20).
            edge_clearance_mm: Optional tier-1 edge clearance diagnostic limit.
            weights: Optional objective weights passed to the shared score.
            baseline: Optional objective baseline passed to the shared score.
            include_image: Return ``(json_text, Image)`` with an overlay.
            output_dir: Optional directory for the overlay PNG.
            ctx: MCP context (unused).

        Returns:
            The fixed placement review schema (``success``, ``pcb_path``,
            ``clean``, ``objective``, ``objective_terms``,
            ``objective_basis``, ``metrics``, ``indicators``, ``legality``,
            ``violations``, ``blocking_violations``,
            ``diagnostic_violations``, ``hotspots``, ``render``).
        """
        del ctx
        if isinstance(top_n, bool) or not isinstance(top_n, int) or not 1 <= top_n <= 20:
            raise ValueError(f"top_n must be an integer between 1 and 20, got {top_n!r}")
        data, error = _load_board_for_review(pcb_path)
        if error is not None or data is None:
            return error or {"success": False, "error": "Cannot read PCB"}
        if _sym(data[0]) != "kicad_pcb":
            return {"success": False, "error": f"Not a KiCad PCB file: {pcb_path}"}

        report_source = await _build_placement_report(
            pcb_path,
            baseline,
            weights,
            edge_clearance_mm=edge_clearance_mm,
            include_indicators=True,
        )
        legality = report_source["legality"]
        violations = sorted(
            legality["violations"],
            key=lambda violation: (
                violation.get("reference", ""),
                violation.get("rule", ""),
                violation.get("value", 0.0),
            ),
        )
        blocking_violations = [
            violation for violation in violations if violation.get("rule") in BLOCKING_RULES
        ]
        diagnostic_violations = [
            violation for violation in violations if violation.get("rule") not in BLOCKING_RULES
        ]
        clean = legality["violation_count"] == 0

        contributors = worst_contributors(data, limit=top_n)
        congestion = report_source["congestion"]
        density_hotspot = {
            "peak_density": congestion["peak_density"],
            "mean_density": congestion["mean_density"],
            "x": congestion["hotspot_x"],
            "y": congestion["hotspot_y"],
            "grid_size_mm": congestion["grid_size_mm"],
        }
        report = {
            "success": True,
            "pcb_path": pcb_path,
            "clean": clean,
            "objective": report_source["objective"],
            "objective_terms": report_source["objective_terms"],
            "objective_basis": report_source["objective_basis"],
            "metrics": {
                "hpwl_mm": report_source["hpwl_mm"],
                "hpwl_weighted_mm": report_source["hpwl_weighted_mm"],
                "peak_density": congestion["peak_density"],
                "mean_density": congestion["mean_density"],
                "decap_proximity_mm": report_source["decap_proximity_mm"],
                "grid_size_mm": congestion["grid_size_mm"],
                "hotspot_x": congestion["hotspot_x"],
                "hotspot_y": congestion["hotspot_y"],
            },
            "indicators": report_source["indicators"],
            "legality": legality,
            "violations": violations,
            "blocking_violations": blocking_violations,
            "diagnostic_violations": diagnostic_violations,
            "hotspots": {
                "hpwl_contributors": [
                    {
                        "reference": contributor.reference,
                        "avg_displacement_mm": round(contributor.avg_displacement_mm, 2),
                    }
                    for contributor in contributors
                ],
                "density": density_hotspot,
            },
            "render": {"rendered": False, "output_path": None, "reason": None},
        }
        return await _maybe_render(
            report,
            pcb_path,
            include_image,
            output_dir,
            "review_placement",
            _render_placement_image,
        )
