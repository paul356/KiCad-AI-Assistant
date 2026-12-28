"""Read-only placement and wiring review reports for one schematic.

Both tools report evidence for an LLM to decide the next step; neither writes
the ``.kicad_sch`` file, acquires a write lock, changes its mtime, creates a
``.bak`` backup or calls any apply tool.

``schematic_review_placement`` reuses the placement-plan geometry, rule table
and layout measurements on the current file and adds readability metrics
(alignment deviations, orientation consistency, same-kind alignment, group
density/blank coverage, spacing distribution and isolated/ungrouped symbols).
``schematic_review_wiring`` compares the KiCad logical netlist with the
pure-Python geometric connectivity, reports label overlaps and
dangling/missing/extra junctions, aggregates existing ``run_erc`` findings
unchanged, and adds wire readability metrics (detour, crossings, edge
hugging, tight channels and unaligned stubs).

Optional overlays are rendered with matplotlib (Agg) under the shared render
lock using the repository ``include_image`` / ``output_dir`` convention.
Render failure never fails the structured report.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import re
import statistics
from typing import Any

import matplotlib

matplotlib.use("Agg")
from fastmcp import Context, FastMCP
from fastmcp.utilities.types import Image
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt

from kcaa.tools import erc_tools
from kcaa.tools.placement_helpers import _parse_paper_size
from kcaa.tools.render_lock import render_locked
from kcaa.tools.schematic_placement_plan_tools import (
    _VALID_ROTATIONS,
    ALIGNMENT_TOLERANCE_MM,
    DEFAULT_MIN_CLEARANCE_MM,
    GRID_MM,
    MIN_CLEARANCE_FLOOR_MM,
    WIRE_TOLERANCE_MM,
    _alignment_review_geometry,
    _build_connectivity,
    _classify_roles,
    _collect_units,
    _current_bbox,
    _detect_wired_symbols,
    _expected_rotation_for_role,
    _extract_drawing_items,
    _finite_rotation,
    _layout_violations,
    _on_grid,
    _planned_pin_baseline,
    _point_on_segment,
    _point_segment_distance,
    _pt,
    _read_raw_schematic,
    _round4,
    _score_placements,
    _segments_cross,
    _SymUnit,
    _usable_area_for,
)
from kcaa.tools.schematic_wiring_plan_tools import (
    _PIN_TOL,
    _build_wiring_connectivity,
    _detect_junction_points,
    _extract_labels_full,
    _label_bbox,
    _label_text_width,
    _labels_overlap,
    _segment_enters_bbox_open,
)
from kcaa.utils.netlist_parser import export_kicad_netlist, extract_netlist, net_name_leaf
from kcaa.utils.schematic_hierarchy import (
    SchematicHierarchy,
    enumerate_schematic_hierarchy,
    extract_sheet_symbols,
    parse_raw_tree,
)
from kcaa.utils.skip_compat import safe_schematic
from kcaa.utils.symbol_geometry import BBox, bboxes_overlap, union_bboxes

#: Metrics / readability thresholds (fixed, documented, deterministic).
NARROW_CHANNEL_MM = 1.27
EDGE_HUG_MM = 2.54
DETOUR_RATIO_LIMIT = 1.5
LABEL_OVERLAP_TOL = 0.01

_PLACEMENT_COLORS = {
    "hard": "#FF3B30",
    "ungrouped": "#FFB300",
    "unplaced": "#FF9500",
    "isolated": "#00BCD4",
    "group": "#2E7D32",
    "baseline": "#1565C0",
}
_WIRING_COLORS = {
    "unconnected": "#FF3B30",
    "dangling": "#D500F9",
    "junction": "#FF6D00",
    "label": "#FFB300",
    "wire": "#1565C0",
    "hotspot": "#00BCD4",
}
_GROUP_PALETTE = (
    "#1E88E5",
    "#43A047",
    "#FB8C00",
    "#8E24AA",
    "#00897B",
    "#6D4C41",
    "#3949AB",
    "#C62828",
)

#: Severity tiers for review findings.  Blocking findings fail ``clean``;
#: advisory cosmetic/annotation findings stay visible but do not.
SEVERITY_BLOCKING = "blocking"
SEVERITY_ADVISORY = "advisory"
_WIRING_ADVISORY_LABEL_RULES = frozenset({"label_overlap_symbol", "label_overlap_text"})


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _finding_rule(item: dict[str, Any]) -> str:
    return str(item.get("rule") or item.get("type") or "")


def _make_finding(
    rule: str,
    message: str,
    *,
    severity: str = SEVERITY_BLOCKING,
    category: str = "precondition",
    **extra: Any,
) -> dict[str, Any]:
    finding: dict[str, Any] = {
        "rule": rule,
        "type": rule,
        "severity": severity,
        "category": category,
        "message": message,
    }
    finding.update({key: value for key, value in extra.items() if value is not None})
    return finding


def _set_finding_severity(
    items: list[dict[str, Any]], severity: str, category: str | None = None
) -> list[dict[str, Any]]:
    """Tag finding dicts with the review tier, preserving any legacy severity.

    ``run_erc`` findings use ``severity`` for KiCad's ``error``/``warning``
    classification; those items keep their original field and use
    ``source_severity`` on the normalized review copy so no evidence is lost.
    """
    for item in items:
        if not isinstance(item, dict):
            continue
        existing = item.get("severity")
        if existing is not None and existing not in (SEVERITY_BLOCKING, SEVERITY_ADVISORY):
            item.setdefault("source_severity", existing)
        item["severity"] = severity
        if category:
            item.setdefault("category", category)
    return items


def _collect_tiered_findings(
    entries: list[tuple[str, str, list[dict[str, Any]]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    blocking: list[dict[str, Any]] = []
    advisory: list[dict[str, Any]] = []
    seen: set[int] = set()
    for category, severity, items in entries:
        _set_finding_severity(items, severity, category)
        target = blocking if severity == SEVERITY_BLOCKING else advisory
        for item in items:
            if not isinstance(item, dict):
                continue
            oid = id(item)
            if oid in seen:
                continue
            seen.add(oid)
            target.append(item)
    return blocking, advisory


def _dedupe_findings(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep one listing entry per canonical finding JSON object."""
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        key = json.dumps(item, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _hierarchy_issue_identity(issue: dict[str, Any]) -> tuple[Any, ...]:
    return (
        str(issue.get("rule") or issue.get("type") or ""),
        str(issue.get("sheet_path") or ""),
        str(issue.get("sheet_file") or ""),
        issue.get("x_mm"),
        issue.get("y_mm"),
        str(issue.get("text") or ""),
        str(issue.get("message") or ""),
    )


def _hierarchy_mirror_identity(item: dict[str, Any]) -> tuple[Any, ...]:
    return (
        str(item.get("kind") or ""),
        str(item.get("sheet_path") or ""),
        str(item.get("sheet_file") or ""),
        item.get("x_mm"),
        item.get("y_mm"),
        str(item.get("text") or ""),
        str(item.get("message") or ""),
    )


def _non_mirror_cross_sheet_unconnected(
    report: dict[str, Any], hierarchy_issues: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Exclude cross-sheet unconnected copies that mirror hierarchy issues.

    ``cross_sheet_unconnected`` keeps those mirrors for backward-compatible
    detailed views, but normalized ``blocking_findings`` already lists the
    original ``hierarchy_issues`` entry. Genuine cross-sheet faults such as
    ``logical_net_not_realized`` do not match a hierarchy issue and remain.
    """
    known = {
        _hierarchy_issue_identity(issue) for issue in hierarchy_issues if isinstance(issue, dict)
    }
    out: list[dict[str, Any]] = []
    for item in report.get("cross_sheet_unconnected") or []:
        if not isinstance(item, dict):
            continue
        if _hierarchy_mirror_identity(item) in known:
            continue
        out.append(item)
    return out


def _failure(message: str, reason: str | None = None) -> dict[str, Any]:
    finding = _make_finding("review_failed", message)
    if reason:
        finding["reason"] = reason
    result: dict[str, Any] = {
        "success": False,
        "error": message,
        "clean": False,
        "filter_matched": False,
        "summary": {
            "clean": False,
            "filter_matched": False,
            "blocking_count": 1,
            "advisory_count": 0,
        },
        "blocking_findings": [finding],
        "advisory_findings": [],
    }
    if reason:
        result["reason"] = reason
    return result


def _canonical_net(name: Any) -> str:
    text = str(name or "")
    if not text:
        return ""
    return net_name_leaf(text)


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _validate_path(schematic_path: Any) -> str | None:
    if not isinstance(schematic_path, str) or not schematic_path.endswith(".kicad_sch"):
        return f"Not a .kicad_sch file: {schematic_path!r}"
    if not os.path.isfile(schematic_path):
        return f"Schematic not found: {schematic_path}"
    return None


def _load_context(schematic_path: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        fingerprint, _text, raw_tree = _read_raw_schematic(schematic_path)
    except Exception as exc:  # noqa: BLE001 - surface parse/read failure
        return None, _failure(f"Failed to read schematic: {exc}", "invalid_argument")
    try:
        sch = safe_schematic(schematic_path)
        units = _collect_units(sch)
    except Exception as exc:  # noqa: BLE001 - surface parser failure
        return None, _failure(f"Failed to open schematic: {exc}", "invalid_argument")
    drawing = _extract_drawing_items(raw_tree)
    full_labels = [dict(item) for item in _extract_labels_full(raw_tree)]
    usable, title_block = _usable_area_for(schematic_path)
    return (
        {
            "fingerprint": fingerprint,
            "tree": raw_tree,
            "units": units,
            "drawing": drawing,
            "full_labels": full_labels,
            "usable_area": usable,
            "title_block": title_block,
            "sheet_symbols": extract_sheet_symbols(raw_tree),
        },
        None,
    )


def _bbox_center(bbox: BBox) -> tuple[float, float]:
    return (_round4((bbox.min_x + bbox.max_x) / 2.0), _round4((bbox.min_y + bbox.max_y) / 2.0))


def _bbox_gap(a: BBox, b: BBox) -> float:
    dx = max(a.min_x - b.max_x, b.min_x - a.max_x, 0.0)
    dy = max(a.min_y - b.max_y, b.min_y - a.max_y, 0.0)
    return math.hypot(dx, dy)


def _segment_bbox_distance(ax: float, ay: float, bx: float, by: float, box: BBox) -> float:
    """Distance between an axis-aligned segment and an axis-aligned box."""
    if abs(ay - by) <= 1e-9:
        lo_x, hi_x = min(ax, bx), max(ax, bx)
        dx = max(box.min_x - hi_x, lo_x - box.max_x, 0.0)
        dy = max(box.min_y - ay, ay - box.max_y, 0.0)
        return math.hypot(dx, dy)
    if abs(ax - bx) <= 1e-9:
        lo_y, hi_y = min(ay, by), max(ay, by)
        dx = max(box.min_x - ax, ax - box.max_x, 0.0)
        dy = max(box.min_y - hi_y, lo_y - box.max_y, 0.0)
        return math.hypot(dx, dy)
    # General fallback: minimum endpoint distance to the box.
    return min(_point_box_distance(ax, ay, box), _point_box_distance(bx, by, box))


def _point_box_distance(px: float, py: float, box: BBox) -> float:
    dx = max(box.min_x - px, px - box.max_x, 0.0)
    dy = max(box.min_y - py, py - box.max_y, 0.0)
    return math.hypot(dx, dy)


def _point_in_box(px: float, py: float, box: BBox, tol: float = 1e-6) -> bool:
    return box.min_x - tol <= px <= box.max_x + tol and box.min_y - tol <= py <= box.max_y + tol


def _mst_manhattan(points: list[tuple[float, float]]) -> float:
    """Deterministic Prim MST over Manhattan distances."""
    unique = sorted({(round(x, 4), round(y, 4)) for x, y in points})
    n = len(unique)
    if n < 2:
        return 0.0
    in_tree = [False] * n
    dist = [float("inf")] * n
    dist[0] = 0.0
    total = 0.0
    for _ in range(n):
        idx = min(
            (i for i in range(n) if not in_tree[i]),
            key=lambda i: (dist[i], unique[i][0], unique[i][1]),
        )
        in_tree[idx] = True
        total += dist[idx]
        x1, y1 = unique[idx]
        for j in range(n):
            if in_tree[j]:
                continue
            x2, y2 = unique[j]
            d = abs(x1 - x2) + abs(y1 - y2)
            if d < dist[j]:
                dist[j] = d
    return total


async def _render_maybe(
    report: dict[str, Any],
    schematic_path: str,
    include_image: bool,
    output_dir: str | None,
    filename_prefix: str,
    render_fn: Any,
) -> dict[str, Any] | tuple[str, Image]:
    """Render optional overlay off the event loop (same convention as review_tools)."""
    if not include_image:
        report["render"] = {"rendered": False, "output_path": None, "reason": None}
        return report
    try:
        png = await asyncio.to_thread(render_fn, schematic_path, report)
        output_path: str | None = None
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)
            stem = os.path.splitext(os.path.basename(schematic_path))[0]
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
        report["render"] = {"rendered": False, "output_path": None, "reason": str(exc)}
        return report


def _sheet_render_filename(
    prefix: str, sheet_path: str, sheet_file: str, sheet_count: int, *, is_root: bool
) -> str:
    stem = os.path.splitext(os.path.basename(sheet_file))[0]
    if sheet_count <= 1:
        return f"{prefix}_{stem}.png"
    token = "root" if is_root else re.sub(r"[^A-Za-z0-9_.-]+", "_", sheet_path.strip("/"))
    return f"{prefix}_{token}_{stem}.png"


async def _render_hierarchy_maybe(
    report: dict[str, Any],
    include_image: bool,
    output_dir: str | None,
    filename_prefix: str,
    render_fn: Any,
) -> dict[str, Any] | tuple[str, Image]:
    """Render per-sheet overlays; write per-sheet PNGs only when output_dir is given."""
    sheets = report.get("sheets") or []
    if not include_image:
        empty = {"rendered": False, "output_path": None, "reason": None}
        report["render"] = dict(empty)
        for sheet in sheets:
            sheet["render"] = dict(empty)
            sheet.pop("_abs_path", None)
        return report
    images: list[bytes] = []
    for sheet in sheets:
        empty = {"rendered": False, "output_path": None, "reason": None}
        if not sheet.get("success", True):
            sheet["render"] = empty
            continue
        try:
            png = await asyncio.to_thread(render_fn, sheet["_abs_path"], sheet)
            filename = _sheet_render_filename(
                filename_prefix,
                sheet["sheet_path"],
                sheet["sheet_file"],
                len(sheets),
                is_root=bool(sheet.get("is_root")),
            )
            output_path: str | None = None
            if output_dir:
                os.makedirs(output_dir, exist_ok=True)
                output_path = os.path.join(output_dir, filename)
                with open(output_path, "wb") as fh:
                    fh.write(png)
            sheet["render"] = {"rendered": True, "output_path": output_path, "reason": None}
            images.append(png)
        except Exception as exc:  # noqa: BLE001 - per-sheet failure keeps other sheets
            sheet["render"] = {
                "rendered": False,
                "output_path": None,
                "reason": str(exc),
            }
    report["render"] = {
        "rendered": bool(images),
        "output_path": next(
            (s["render"]["output_path"] for s in sheets if s["render"]["output_path"]), None
        ),
        "reason": None if images else (sheets[0]["render"]["reason"] if sheets else None),
    }
    for sheet in sheets:
        sheet.pop("_abs_path", None)
    if len(sheets) == 1:
        report["render"] = dict(sheets[0]["render"])
    if images:
        return json.dumps(report, ensure_ascii=False), Image(data=images[0], format="png")
    return report


# ---------------------------------------------------------------------------
# Placement review
# ---------------------------------------------------------------------------


def _normalize_layout_violations(
    raw_violations: list[dict[str, Any]],
    units_by_key: dict[tuple[str, int], Any],
    bboxes: dict[tuple[str, int], BBox],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in raw_violations:
        item = dict(raw)
        rule = raw.get("type") or raw.get("rule") or "violation"
        item["rule"] = rule
        item["type"] = rule
        if "ref" not in item and isinstance(item.get("refs"), list) and item["refs"]:
            item["ref"] = item["refs"][0]
        coords_set = False
        if rule in ("out_of_page", "title_block_intrusion"):
            unit = units_by_key.get((item.get("ref"), item.get("unit")))
            if unit is not None:
                item["x_mm"] = _round4(unit.x)
                item["y_mm"] = _round4(unit.y)
                bb = bboxes.get(unit.key)
                if bb is not None:
                    item["bbox"] = bb.to_dict()
                coords_set = True
        elif rule in ("symbol_overlap", "multi_unit_overlap"):
            refs = item.get("refs")
            if not refs and item.get("ref"):
                refs = [item["ref"]]
            keys = []
            if refs:
                if rule == "symbol_overlap" and len(refs) >= 2 and "units" in item:
                    keys = [(refs[0], item["units"][0]), (refs[1], item["units"][1])]
                elif rule == "multi_unit_overlap" and item.get("ref") and item.get("units"):
                    keys = [
                        (item["ref"], item["units"][0]),
                        (item["ref"], item["units"][-1]),
                    ]
            boxes = [bboxes[k] for k in keys if k in bboxes]
            if boxes:
                cx, cy = _bbox_center(boxes[-1])
                item["x_mm"] = cx
                item["y_mm"] = cy
                coords_set = True
        if not coords_set:
            if "x_mm" not in item and "x" in item:
                item["x_mm"] = _round4(item["x"])
            if "y_mm" not in item and "y" in item:
                item["y_mm"] = _round4(item["y"])
        out.append(item)
    return out


def _alignment_review(
    units: list[Any], bboxes: dict[tuple[str, int], BBox]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], float]:
    """Row/column origin-baseline deviations within each placement_group.

    Delegates to the planner's shared alignment geometry so plan predictions
    and review results use one placement-origin convention (mixed-shape
    pin/body offsets are not flagged; genuine row/column drift is) and one
    normalized identifier/group/kind mapping for sheet symbols.
    """
    return _alignment_review_geometry(units, bboxes)


def _same_kind_review(
    units: list[Any], bboxes: dict[tuple[str, int], BBox]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    groups: dict[tuple[str, str], list[Any]] = {}
    for unit in units:
        kind = unit.lib_id or unit.value or ""
        groups.setdefault((unit.group or "__ungrouped__", kind), []).append(unit)
    entries: list[dict[str, Any]] = []
    misaligned: list[dict[str, Any]] = []
    for (group, kind), members in sorted(groups.items()):
        if len(members) < 2:
            continue
        ordered = sorted(members, key=lambda u: u.key)
        baselines = []
        for unit in ordered:
            bx, by = _planned_pin_baseline(unit, unit.x, unit.y, unit.rot_int)
            baselines.append((bx, by))
        same_y = all(abs(b[1] - baselines[0][1]) <= ALIGNMENT_TOLERANCE_MM for b in baselines)
        same_x = all(abs(b[0] - baselines[0][0]) <= ALIGNMENT_TOLERANCE_MM for b in baselines)
        same_rot = len({u.rot_int for u in ordered}) == 1
        aligned = (same_x or same_y) and same_rot
        entry = {
            "group": group,
            "lib_id": kind,
            "refs": [u.ref for u in ordered],
            "count": len(ordered),
            "aligned": aligned,
            "orientation_consistent": same_rot,
        }
        entries.append(entry)
        if not aligned:
            misaligned.append(
                {
                    "rule": "same_kind_misaligned",
                    "type": "same_kind_misaligned",
                    "group": group,
                    "lib_id": kind,
                    "refs": [u.ref for u in ordered],
                    "x_mm": _round4(ordered[0].x),
                    "y_mm": _round4(ordered[0].y),
                    "message": (
                        f"same-kind devices {[u.ref for u in ordered]} are not aligned "
                        "on a common row/column with a consistent rotation"
                    ),
                }
            )
    counts = {
        "same_kind_groups": len(entries),
        "same_kind_aligned_count": sum(1 for e in entries if e["aligned"]),
        "same_kind_misaligned_count": len(misaligned),
        "same_kind_orientation_mismatch_count": sum(
            1 for e in entries if not e["orientation_consistent"]
        ),
    }
    return entries, misaligned, counts


def _occupancy_metrics(
    units: list[Any], bboxes: dict[tuple[str, int], BBox], usable: dict[str, float]
) -> dict[str, Any]:
    rows, cols = 4, 4
    width = usable["max_x"] - usable["min_x"]
    height = usable["max_y"] - usable["min_y"]
    if width <= 0 or height <= 0:
        return {
            "grid_rows": rows,
            "grid_cols": cols,
            "blank_cell_ratio": 0.0,
            "occupancy_cv": 0.0,
        }
    cell_w = width / cols
    cell_h = height / rows
    cell_area = cell_w * cell_h
    occ = [[0.0] * cols for _ in range(rows)]
    for unit in units:
        bb = bboxes[unit.key]
        for r in range(rows):
            y0 = usable["min_y"] + r * cell_h
            y1 = y0 + cell_h
            oy = min(bb.max_y, y1) - max(bb.min_y, y0)
            if oy <= 0:
                continue
            for c in range(cols):
                x0 = usable["min_x"] + c * cell_w
                x1 = x0 + cell_w
                ox = min(bb.max_x, x1) - max(bb.min_x, x0)
                if ox > 0:
                    occ[r][c] += ox * oy
    fractions = [min(1.0, occ[r][c] / cell_area) for r in range(rows) for c in range(cols)]
    mean = sum(fractions) / len(fractions)
    variance = sum((f - mean) ** 2 for f in fractions) / len(fractions)
    cv = (math.sqrt(variance) / mean) if mean > 1e-12 else 0.0
    blank = sum(1 for f in fractions if f <= 1e-9) / len(fractions)
    return {
        "grid_rows": rows,
        "grid_cols": cols,
        "blank_cell_ratio": round(blank, 6),
        "occupancy_cv": round(cv, 6),
    }


def _spacing_metrics(
    units: list[Any], bboxes: dict[tuple[str, int], BBox], clearance: float
) -> dict[str, Any]:
    gaps: list[float] = []
    ordered = sorted(units, key=lambda u: u.key)
    for i in range(len(ordered)):
        for j in range(i + 1, len(ordered)):
            gap = _bbox_gap(bboxes[ordered[i].key], bboxes[ordered[j].key])
            if gap <= 0.0 and bboxes_overlap(bboxes[ordered[i].key], bboxes[ordered[j].key]):
                gap = 0.0
            gaps.append(gap)
    if not gaps:
        return {
            "pair_count": 0,
            "min_mm": 0.0,
            "median_mm": 0.0,
            "p90_mm": 0.0,
            "max_mm": 0.0,
            "below_clearance_count": 0,
        }
    gaps.sort()
    p90 = gaps[min(len(gaps) - 1, int(round(0.9 * (len(gaps) - 1))))]
    return {
        "pair_count": len(gaps),
        "min_mm": _round4(gaps[0]),
        "median_mm": _round4(statistics.median(gaps)),
        "p90_mm": _round4(p90),
        "max_mm": _round4(gaps[-1]),
        "below_clearance_count": sum(1 for g in gaps if g < clearance - 1e-9),
    }


def _sheet_symbol_units(sheet_symbols: list[dict[str, Any]]) -> list[_SymUnit]:
    """Build opaque placement units for parent-page sub-sheet symbols."""
    out: list[_SymUnit] = []
    for sheet in sheet_symbols:
        uuid = str(sheet.get("uuid") or "sheet")
        width = float(sheet.get("width") or 0.0)
        height = float(sheet.get("height") or 0.0)
        x = float(sheet.get("x") or 0.0)
        y = float(sheet.get("y") or 0.0)
        pins = [
            {
                "number": str(pin.get("name") or f"PIN{idx}"),
                "name": str(pin.get("name") or ""),
                "electrical": "passive",
                "x": float(pin.get("x") or x),
                "y": float(pin.get("y") or y),
                "angle": 0.0,
            }
            for idx, pin in enumerate(sheet.get("pins") or [])
        ]
        unit = _SymUnit(
            ref=f"#SHEET_{uuid}",
            unit=1,
            sym=None,
            lib_id="sheet",
            lib_raw=None,
            value=str(sheet.get("sheet_name") or sheet.get("sheet_file") or uuid),
            group=sheet.get("placement_group"),
            x=x,
            y=y,
            rotation=0.0,
            rot_int=0,
            mirror=None,
            body_style=1,
            # Library space is Y-up; lib_bbox_to_world flips Y so the world
            # block spans [x, x+width] x [y, y+height], with the top-left at
            # the sheet (at) position (same convention as the planner).
            lib_bbox=BBox(0.0, -height, width, 0.0),
            lib_pins=[],
            current_pins=pins,
            is_power=False,
            is_ground=False,
        )
        unit.role = "sheet"
        unit.extra["is_sheet_symbol"] = True
        unit.extra["sheet_uuid"] = uuid
        unit.extra["sheet_name"] = str(sheet.get("sheet_name") or "")
        unit.extra["sheet_file"] = str(sheet.get("sheet_file") or "")
        out.append(unit)
    return out


def _tag_sheet_items(report: dict[str, Any], sheet_path: str, sheet_file: str) -> dict[str, Any]:
    report["sheet_path"] = sheet_path
    report["sheet_file"] = sheet_file
    for key in (
        "violations",
        "ungrouped",
        "unplaced",
        "alignment_deviations",
        "orientation_inconsistencies",
        "same_kind_misaligned",
        "isolated_symbols",
        "groups",
        "alignment_baselines",
        "label_issues",
        "unconnected_pins",
        "unconnected_nets",
        "multi_connections",
        "dangling_wire_ends",
        "missing_junctions",
        "extra_junctions",
        "long_wires",
        "wire_crossing_items",
        "edge_hugging_wires",
        "tight_channel_wires",
        "unaligned_stubs",
        "blocking_findings",
        "advisory_findings",
        "hierarchy_issues",
        "cross_sheet_unconnected",
        "cross_sheet_extra_connections",
    ):
        if key in report and isinstance(report[key], list):
            for item in report[key]:
                if isinstance(item, dict):
                    item.setdefault("sheet_path", sheet_path)
                    item.setdefault("sheet_file", sheet_file)
    metrics = report.get("metrics")
    if isinstance(metrics, dict):
        for key in (
            "alignment_deviations",
            "alignment_baselines",
            "orientation_inconsistencies",
            "same_kind",
            "same_kind_misaligned",
            "groups",
            "isolated_symbols",
            "long_wires",
            "wire_crossing_items",
            "edge_hugging_wires",
            "tight_channel_wires",
            "unaligned_stubs",
            "sheet_symbols",
        ):
            if isinstance(metrics.get(key), list):
                for item in metrics[key]:
                    if isinstance(item, dict):
                        item.setdefault("sheet_path", sheet_path)
                        item.setdefault("sheet_file", sheet_file)
    connectivity = report.get("connectivity")
    if isinstance(connectivity, dict):
        for key in (
            "unconnected_pins",
            "unconnected_nets",
            "multi_connections",
            "shorts",
            "dangling_wire_ends",
            "missing_junctions",
            "extra_junctions",
        ):
            if isinstance(connectivity.get(key), list):
                for item in connectivity[key]:
                    if isinstance(item, dict):
                        item.setdefault("sheet_path", sheet_path)
                        item.setdefault("sheet_file", sheet_file)
    erc = report.get("erc")
    if isinstance(erc, dict):
        for item in erc.get("violations", []) if isinstance(erc.get("violations"), list) else []:
            if isinstance(item, dict):
                item.setdefault("sheet_path", sheet_path)
                item.setdefault("sheet_file", sheet_file)
        for group in erc.get("groups", []) if isinstance(erc.get("groups"), list) else []:
            if isinstance(group, dict):
                group.setdefault("sheet_path", sheet_path)
                group.setdefault("sheet_file", sheet_file)
        for bucket_key in ("by_net", "by_ref"):
            bucket = erc.get(bucket_key)
            if isinstance(bucket, dict):
                for entries in bucket.values():
                    if isinstance(entries, list):
                        for item in entries:
                            if isinstance(item, dict):
                                item.setdefault("sheet_path", sheet_path)
                                item.setdefault("sheet_file", sheet_file)
    return report


def _placement_review_sheet(
    schematic_path: str,
    groups: list[str] | None,
    min_clearance_mm: float,
    resolved_groups: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if groups is not None:
        if not isinstance(groups, list) or any(
            not isinstance(name, str) or not name.strip() for name in groups
        ):
            return _failure("groups must be a list of non-empty group names", "invalid_argument")
    if (
        isinstance(min_clearance_mm, bool)
        or not isinstance(min_clearance_mm, (int, float))
        or not math.isfinite(float(min_clearance_mm))
    ):
        return _failure(
            f"min_clearance_mm must be a finite number (got {min_clearance_mm!r})",
            "invalid_argument",
        )
    clearance = float(min_clearance_mm)
    if clearance < MIN_CLEARANCE_FLOOR_MM - 1e-9:
        return _failure(
            f"min_clearance_mm must be >= {MIN_CLEARANCE_FLOOR_MM} mm (got {clearance})",
            "invalid_argument",
        )
    error = _validate_path(schematic_path)
    if error:
        return _failure(error, "invalid_argument")

    ctx, err = _load_context(schematic_path)
    if err is not None or ctx is None:
        return err or _failure("Failed to read schematic")

    component_units = ctx["units"]
    drawing = ctx["drawing"]
    usable = ctx["usable_area"]
    title_block = ctx["title_block"]
    sheet_units_all = _sheet_symbol_units(ctx.get("sheet_symbols") or [])

    all_groups = sorted({u.group for u in component_units if u.group})
    groups_filter: list[str] | None = None
    groups_filter_active = False
    unmatched_groups: list[str] = []
    matched_groups: set[str] = set()
    filter_matched = True
    if resolved_groups is not None:
        # Hierarchy-wide resolution: a group absent on this sheet is not
        # unmatched as long as it exists on another sheet in the selected scope.
        groups_filter_active = bool(resolved_groups.get("filter_active", True))
        groups_filter = list(resolved_groups["matched"]) if groups_filter_active else None
        unmatched_groups = list(resolved_groups["unmatched"])
        matched_groups = set(resolved_groups["matched"])
        filter_matched = bool(matched_groups or not groups_filter_active)
    elif groups:
        groups_filter_active = True
        groups_filter = _dedupe(list(groups))
        for name in groups_filter:
            if name in all_groups:
                matched_groups.add(name)
            else:
                unmatched_groups.append(name)
        filter_matched = bool(matched_groups)

    selected = [
        u
        for u in component_units
        if not groups_filter_active or (u.group is not None and u.group in matched_groups)
    ]
    selected.sort(key=lambda u: u.key)
    selected_sheets = [
        u
        for u in sheet_units_all
        if not groups_filter_active or (u.group is not None and u.group in matched_groups)
    ]
    selected_sheets.sort(key=lambda u: u.key)
    all_units = sorted(selected + selected_sheets, key=lambda u: u.key)

    pin_to_net, net_pins, power_nets, ground_nets = _build_connectivity(all_units, drawing)
    _classify_roles(all_units, pin_to_net, power_nets, ground_nets)
    for unit in selected_sheets:
        unit.role = "sheet"

    bboxes = {u.key: _current_bbox(u) for u in all_units}
    units_by_key = {u.key: u for u in all_units}
    final_positions = {u.key: (u.x, u.y, u.rot_int) for u in all_units}

    violations: list[dict[str, Any]] = []
    if all_units:
        raw_layout = _layout_violations(
            all_units,
            final_positions,
            usable,
            title_block,
            selected_keys=set(final_positions),
            drawing=drawing,
            pin_to_net=pin_to_net,
        )
        violations.extend(_normalize_layout_violations(raw_layout, units_by_key, bboxes))
        for unit in selected:
            if not (_on_grid(unit.x) and _on_grid(unit.y)):
                violations.append(
                    {
                        "rule": "off_grid",
                        "type": "off_grid",
                        "ref": unit.ref,
                        "unit": unit.unit,
                        "x_mm": _round4(unit.x),
                        "y_mm": _round4(unit.y),
                        "rotation_deg": _finite_rotation(unit.rotation),
                        "grid_mm": GRID_MM,
                        "message": (
                            f"symbol {unit.ref} unit {unit.unit} is off the {GRID_MM} mm grid "
                            f"at ({_round4(unit.x)}, {_round4(unit.y)})"
                        ),
                    }
                )
            raw_rot = float(unit.rotation)
            norm_rot = raw_rot % 360.0
            legal = (
                math.isfinite(raw_rot)
                and abs(norm_rot - round(norm_rot / 90.0) * 90.0) <= 1e-6
                and int(round(norm_rot)) % 360 in _VALID_ROTATIONS
            )
            if not legal:
                violations.append(
                    {
                        "rule": "illegal_rotation",
                        "type": "illegal_rotation",
                        "ref": unit.ref,
                        "unit": unit.unit,
                        "x_mm": _round4(unit.x),
                        "y_mm": _round4(unit.y),
                        "rotation_deg": _finite_rotation(unit.rotation),
                        "allowed_deg": list(_VALID_ROTATIONS),
                        "message": (
                            f"symbol {unit.ref} unit {unit.unit} has illegal rotation "
                            f"{unit.rotation!r} (allowed 0/90/180/270)"
                        ),
                    }
                )
        keys = sorted(bboxes)
        for i in range(len(keys)):
            for j in range(i + 1, len(keys)):
                ka, kb = keys[i], keys[j]
                ba, bb = bboxes[ka], bboxes[kb]
                if bboxes_overlap(ba, bb):
                    continue
                gap = _bbox_gap(ba, bb)
                if gap < clearance - 1e-9:
                    ua, ub = units_by_key[ka], units_by_key[kb]
                    cx = _round4((ba.min_x + ba.max_x + bb.min_x + bb.max_x) / 4.0)
                    cy = _round4((ba.min_y + ba.max_y + bb.min_y + bb.max_y) / 4.0)
                    violations.append(
                        {
                            "rule": "clearance_violation",
                            "type": "clearance_violation",
                            "ref": ua.ref,
                            "refs": [ua.ref, ub.ref],
                            "units": [ua.unit, ub.unit],
                            "x_mm": cx,
                            "y_mm": cy,
                            "clearance_mm": _round4(gap),
                            "required_mm": _round4(clearance),
                            "message": (
                                f"symbols {ua.ref} and {ub.ref} are {gap:.4f} mm apart "
                                f"(minimum {clearance} mm)"
                            ),
                        }
                    )

    for item in violations:
        ref = item.get("ref")
        refs = item.get("refs") or []
        sheet_refs = [
            r for r in ([ref] if ref else []) + list(refs) if str(r).startswith("#SHEET_")
        ]
        if sheet_refs:
            item["kind"] = "sheet_symbol"
            item["sheet_refs"] = sorted(set(sheet_refs))
        if item.get("rule") in ("symbol_overlap", "clearance_violation") and any(
            str(x).startswith("#SHEET_") for x in ([ref] if ref else []) + list(refs)
        ):
            rule_name = (
                "sheet_symbol_overlap" if item.get("rule") == "symbol_overlap" else item["rule"]
            )
            item["rule"] = rule_name
            item["type"] = rule_name

    violations.sort(
        key=lambda v: (
            str(v.get("rule")),
            str(v.get("ref") or ""),
            float(v.get("x_mm") or 0.0),
            float(v.get("y_mm") or 0.0),
        )
    )

    title_bb = BBox(
        title_block["min_x"], title_block["min_y"], title_block["max_x"], title_block["max_y"]
    )
    unplaced: list[dict[str, Any]] = []
    for unit in all_units:
        bb = bboxes[unit.key]
        reasons = []
        if (
            bb.min_x < usable["min_x"] - 1e-6
            or bb.max_x > usable["max_x"] + 1e-6
            or bb.min_y < usable["min_y"] - 1e-6
            or bb.max_y > usable["max_y"] + 1e-6
        ):
            reasons.append("out_of_page")
        if bboxes_overlap(bb, title_bb):
            reasons.append("title_block_intrusion")
        if reasons:
            entry = {
                "ref": unit.ref,
                "unit": unit.unit,
                "value": unit.value,
                "reasons": reasons,
                "x_mm": _round4(unit.x),
                "y_mm": _round4(unit.y),
                "bbox": bb.to_dict(),
            }
            if unit.extra.get("is_sheet_symbol"):
                entry["kind"] = "sheet_symbol"
                entry["sheet_uuid"] = unit.extra.get("sheet_uuid")
            unplaced.append(entry)

    ungrouped = [
        {
            "ref": unit.ref,
            "unit": unit.unit,
            "value": unit.value,
            "x_mm": _round4(unit.x),
            "y_mm": _round4(unit.y),
            "rotation_deg": _finite_rotation(unit.rotation),
            "is_power": unit.is_power,
            "bbox": bboxes[unit.key].to_dict(),
        }
        for unit in selected
        if not unit.group
    ]

    # Isolated devices: no wired pin, no pin sharing a net with another pin.
    detected_wired = _detect_wired_symbols({u.key for u in selected}, units_by_key, drawing)
    wired_keys = {(entry["ref"], entry["unit"]) for entry in detected_wired}
    isolated: list[dict[str, Any]] = []
    for unit in selected:
        if unit.is_power or unit.key in wired_keys:
            continue
        connected = False
        for pin in unit.current_pins:
            net = pin_to_net.get((unit.ref, unit.unit, str(pin["number"])), "")
            if net and len(net_pins.get(net, [])) > 1:
                connected = True
                break
        if not connected:
            isolated.append(
                {
                    "rule": "isolated_symbol",
                    "type": "isolated_symbol",
                    "ref": unit.ref,
                    "unit": unit.unit,
                    "value": unit.value,
                    "x_mm": _round4(unit.x),
                    "y_mm": _round4(unit.y),
                    "message": (
                        f"symbol {unit.ref} unit {unit.unit} has no wired or shared-net pin"
                    ),
                }
            )

    alignment_deviations, alignment_baselines, max_alignment_deviation = _alignment_review(
        selected, bboxes
    )
    sheet_alignment_deviations, sheet_alignment_baselines, sheet_max_dev = _alignment_review(
        selected_sheets, bboxes
    )
    alignment_deviations = alignment_deviations + sheet_alignment_deviations
    alignment_baselines = alignment_baselines + sheet_alignment_baselines
    max_alignment_deviation = max(max_alignment_deviation, sheet_max_dev)
    same_kind_entries, same_kind_misaligned, same_kind_counts = _same_kind_review(selected, bboxes)

    orientation_items: list[dict[str, Any]] = []
    for unit in selected:
        expected = _expected_rotation_for_role(unit, unit.role)
        if unit.rot_int != expected:
            orientation_items.append(
                {
                    "rule": "orientation_inconsistency",
                    "type": "orientation_inconsistency",
                    "ref": unit.ref,
                    "unit": unit.unit,
                    "role": unit.role,
                    "rotation_deg": _finite_rotation(unit.rotation),
                    "expected_rotation_deg": expected,
                    "x_mm": _round4(unit.x),
                    "y_mm": _round4(unit.y),
                    "message": (
                        f"symbol {unit.ref} unit {unit.unit} uses rotation "
                        f"{_finite_rotation(unit.rotation)}; expected {expected} for role "
                        f"{unit.role!r}"
                    ),
                }
            )

    # Group boxes / density.
    group_entries: list[dict[str, Any]] = []
    grouped_names = sorted({u.group for u in selected if u.group})
    for name in grouped_names:
        members = [u for u in selected if u.group == name]
        member_boxes = [bboxes[u.key] for u in members]
        union = union_bboxes(member_boxes)
        area = sum(b.width * b.height for b in member_boxes)
        union_area = union.width * union.height
        density = (area / union_area) if union_area > 1e-9 else 0.0
        group_entries.append(
            {
                "group": name,
                "symbol_count": len(members),
                "bbox": union.to_dict(),
                "symbol_area_mm2": _round4(area),
                "density": round(density, 6),
                "blank_ratio": round(max(0.0, 1.0 - density), 6),
                "refs": sorted(u.ref for u in members),
            }
        )

    usable_area_mm2 = (usable["max_x"] - usable["min_x"]) * (usable["max_y"] - usable["min_y"])
    total_symbol_area = sum(bboxes[u.key].width * bboxes[u.key].height for u in all_units)
    fill_ratio = (total_symbol_area / usable_area_mm2) if usable_area_mm2 > 0 else 0.0
    blank_ratio = max(0.0, 1.0 - fill_ratio)

    crossings, wirelength = _score_placements(
        units_by_key,
        {u.key: (u.x, u.y) for u in all_units},
        {u.key: u.rot_int for u in all_units},
        pin_to_net,
    )
    spacing = _spacing_metrics(all_units, bboxes, clearance)
    occupancy = _occupancy_metrics(all_units, bboxes, usable)

    metrics = {
        "alignment_violations": len(alignment_deviations),
        "alignment_deviations": alignment_deviations,
        "alignment_baselines": alignment_baselines,
        "alignment_max_deviation_mm": max_alignment_deviation,
        "orientation_inconsistency_count": len(orientation_items),
        "orientation_inconsistencies": orientation_items,
        "same_kind_groups": same_kind_counts["same_kind_groups"],
        "same_kind_aligned_count": same_kind_counts["same_kind_aligned_count"],
        "same_kind_misaligned_count": same_kind_counts["same_kind_misaligned_count"],
        "same_kind_orientation_mismatch_count": same_kind_counts[
            "same_kind_orientation_mismatch_count"
        ],
        "same_kind": same_kind_entries,
        "same_kind_misaligned": same_kind_misaligned,
        "group_count": len(group_entries),
        "groups": group_entries,
        "fill_ratio": round(fill_ratio, 6),
        "blank_ratio": round(blank_ratio, 6),
        "total_symbol_area_mm2": _round4(total_symbol_area),
        "usable_area_mm2": _round4(usable_area_mm2),
        "blank_cell_ratio": occupancy["blank_cell_ratio"],
        "occupancy_cv": occupancy["occupancy_cv"],
        "symbol_spacing": spacing,
        "ungrouped_count": len(ungrouped),
        "unplaced_count": len(unplaced),
        "isolated_count": len(isolated),
        "isolated_symbols": isolated,
        "estimated_crossings": crossings,
        "estimated_wirelength_mm": wirelength,
        "placed_symbol_count": len(selected),
        "moved_count": 0,
        "sheet_symbol_count": len(selected_sheets),
        "sheet_symbol_alignment_violations": len(sheet_alignment_deviations),
        "sheet_symbols": [
            {
                "ref": unit.ref,
                "sheet_uuid": unit.extra.get("sheet_uuid"),
                "sheet_name": unit.extra.get("sheet_name"),
                "sheet_file": unit.extra.get("sheet_file"),
                "x_mm": _round4(unit.x),
                "y_mm": _round4(unit.y),
                "bbox": bboxes[unit.key].to_dict(),
            }
            for unit in selected_sheets
        ],
    }

    for entry in unplaced:
        entry.setdefault("rule", "unplaced")
        entry.setdefault("type", "unplaced")
    for entry in ungrouped:
        entry.setdefault("rule", "ungrouped")
        entry.setdefault("type", "ungrouped")
    blocking_findings, advisory_findings = _collect_tiered_findings(
        [
            ("violation", SEVERITY_BLOCKING, violations),
            ("unplaced", SEVERITY_BLOCKING, unplaced),
            ("ungrouped", SEVERITY_BLOCKING, ungrouped),
            ("isolated_symbol", SEVERITY_ADVISORY, isolated),
            ("orientation_inconsistency", SEVERITY_ADVISORY, orientation_items),
            ("alignment_violation", SEVERITY_ADVISORY, alignment_deviations),
            ("same_kind_misaligned", SEVERITY_ADVISORY, same_kind_misaligned),
        ]
    )
    if not filter_matched:
        blocking_findings.append(
            _make_finding(
                "filter_mismatch",
                "groups filter matched no symbols in this review",
                severity=SEVERITY_BLOCKING,
                category="precondition",
            )
        )
    blocking_count = len(blocking_findings)
    advisory_count = len(advisory_findings)
    clean = bool(filter_matched and blocking_count == 0)
    summary = {
        "clean": clean,
        "filter_matched": filter_matched,
        "blocking_count": blocking_count,
        "advisory_count": advisory_count,
        "symbol_count": len(selected),
        "violation_count": len(violations),
        "blocking_violation_count": len(violations),
        "ungrouped_count": len(ungrouped),
        "unplaced_count": len(unplaced),
        "isolated_count": len(isolated),
        "group_count": len(group_entries),
        "alignment_violations": len(alignment_deviations),
        "orientation_inconsistency_count": len(orientation_items),
        "same_kind_misaligned_count": same_kind_counts["same_kind_misaligned_count"],
        "sheet_symbol_count": len(selected_sheets),
    }

    report = {
        "success": True,
        "schematic_path": schematic_path,
        "groups_filter": groups_filter,
        "unmatched_groups": unmatched_groups,
        "unmatched": unmatched_groups,
        "filter_matched": filter_matched,
        "parameters": {
            "min_clearance_mm": clearance,
            "grid_mm": GRID_MM,
            "usable_area": usable,
            "title_block": title_block,
            "fingerprint": ctx["fingerprint"],
        },
        "clean": clean,
        "summary": summary,
        "blocking_findings": blocking_findings,
        "advisory_findings": advisory_findings,
        "violations": violations,
        "ungrouped": ungrouped,
        "unplaced": unplaced,
        "metrics": metrics,
        "render": {"rendered": False, "output_path": None, "reason": None},
    }
    return report


def _finalize_placement_report(
    report: dict[str, Any], sheets: list[dict[str, Any]]
) -> dict[str, Any]:
    """Aggregate separated placement findings and enforce the clean contract."""
    blocking_findings: list[dict[str, Any]] = []
    advisory_findings: list[dict[str, Any]] = []
    for sheet in sheets:
        if not sheet.get("success"):
            blocking_findings.append(
                _make_finding(
                    "sheet_failed",
                    str(sheet.get("error") or "sheet review failed"),
                    severity=SEVERITY_BLOCKING,
                    category="precondition",
                    sheet_path=sheet.get("sheet_path"),
                    sheet_file=sheet.get("sheet_file"),
                )
            )
            continue
        blocking_findings.extend(sheet.get("blocking_findings") or [])
        advisory_findings.extend(sheet.get("advisory_findings") or [])
    if not report.get("filter_matched", True) and not any(
        _finding_rule(item) == "filter_mismatch" for item in blocking_findings
    ):
        blocking_findings.append(
            _make_finding(
                "filter_mismatch",
                "review filter matched no symbols/sheets",
                severity=SEVERITY_BLOCKING,
                category="precondition",
            )
        )
    report["blocking_findings"] = blocking_findings
    report["advisory_findings"] = advisory_findings
    summary = report.get("summary")
    if not isinstance(summary, dict):
        summary = {}
        report["summary"] = summary
    summary["blocking_count"] = len(blocking_findings)
    summary["advisory_count"] = len(advisory_findings)
    summary["filter_matched"] = bool(report.get("filter_matched", True))
    clean = bool(
        report.get("filter_matched", True)
        and bool(sheets)
        and all(sheet.get("success") for sheet in sheets)
        and len(blocking_findings) == 0
    )
    summary["clean"] = clean
    report["clean"] = clean
    if len(sheets) == 1 and sheets[0].get("success"):
        sheet = sheets[0]
        sheet["blocking_findings"] = blocking_findings
        sheet["advisory_findings"] = advisory_findings
        if isinstance(sheet.get("summary"), dict):
            sheet["summary"]["blocking_count"] = len(blocking_findings)
            sheet["summary"]["advisory_count"] = len(advisory_findings)
            sheet["summary"]["clean"] = clean
        sheet["clean"] = clean
    return report


def _placement_aggregate_metrics(sheets: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate numeric metrics across sheets for the multi-page report."""
    numeric_keys = (
        "alignment_violations",
        "orientation_inconsistency_count",
        "same_kind_groups",
        "same_kind_aligned_count",
        "same_kind_misaligned_count",
        "same_kind_orientation_mismatch_count",
        "group_count",
        "ungrouped_count",
        "unplaced_count",
        "isolated_count",
        "estimated_crossings",
        "estimated_wirelength_mm",
        "placed_symbol_count",
        "moved_count",
        "sheet_symbol_count",
        "sheet_symbol_alignment_violations",
        "total_symbol_area_mm2",
        "usable_area_mm2",
    )
    aggregate: dict[str, Any] = {"sheet_count": len(sheets)}
    for key in numeric_keys:
        values = [s.get("metrics", {}).get(key, 0) for s in sheets]
        if key in ("estimated_wirelength_mm", "total_symbol_area_mm2", "usable_area_mm2"):
            aggregate[key] = _round4(sum(float(v or 0.0) for v in values))
        else:
            aggregate[key] = sum(int(v or 0) for v in values)
    aggregate["alignment_deviations"] = [
        item for s in sheets for item in s.get("metrics", {}).get("alignment_deviations", [])
    ]
    aggregate["alignment_baselines"] = [
        item for s in sheets for item in s.get("metrics", {}).get("alignment_baselines", [])
    ]
    aggregate["alignment_max_deviation_mm"] = max(
        (float(s.get("metrics", {}).get("alignment_max_deviation_mm", 0.0) or 0.0) for s in sheets),
        default=0.0,
    )
    aggregate["orientation_inconsistencies"] = [
        item for s in sheets for item in s.get("metrics", {}).get("orientation_inconsistencies", [])
    ]
    aggregate["isolated_symbols"] = [
        item for s in sheets for item in s.get("metrics", {}).get("isolated_symbols", [])
    ]
    aggregate["groups"] = [item for s in sheets for item in s.get("metrics", {}).get("groups", [])]
    aggregate["symbol_spacing"] = {
        "pair_count": sum(
            int(s.get("metrics", {}).get("symbol_spacing", {}).get("pair_count", 0)) for s in sheets
        ),
        "below_clearance_count": sum(
            int(s.get("metrics", {}).get("symbol_spacing", {}).get("below_clearance_count", 0))
            for s in sheets
        ),
    }
    return aggregate


def _placement_review(
    schematic_path: str,
    groups: list[str] | None,
    min_clearance_mm: float,
    sheet_paths: list[str] | None = None,
    sheet_path: str | None = None,
) -> dict[str, Any]:
    if groups is not None:
        if not isinstance(groups, list) or any(
            not isinstance(name, str) or not name.strip() for name in groups
        ):
            return _failure("groups must be a list of non-empty group names", "invalid_argument")
    if (
        isinstance(min_clearance_mm, bool)
        or not isinstance(min_clearance_mm, (int, float))
        or not math.isfinite(float(min_clearance_mm))
    ):
        return _failure(
            f"min_clearance_mm must be a finite number (got {min_clearance_mm!r})",
            "invalid_argument",
        )
    clearance = float(min_clearance_mm)
    if clearance < MIN_CLEARANCE_FLOOR_MM - 1e-9:
        return _failure(
            f"min_clearance_mm must be >= {MIN_CLEARANCE_FLOOR_MM} mm (got {clearance})",
            "invalid_argument",
        )
    error = _validate_path(schematic_path)
    if error:
        return _failure(error, "invalid_argument")
    requested_paths: list[str] | None = None
    if sheet_paths is not None or sheet_path is not None:
        raw_paths: list[Any] = []
        if sheet_path is not None:
            if not isinstance(sheet_path, str) or not sheet_path.strip():
                return _failure("sheet_path must be a non-empty string", "invalid_argument")
            raw_paths.append(sheet_path)
        if sheet_paths is not None:
            if not isinstance(sheet_paths, list) or any(
                not isinstance(name, str) or not name.strip() for name in sheet_paths
            ):
                return _failure(
                    "sheet_paths must be a list of non-empty sheet paths", "invalid_argument"
                )
            raw_paths.extend(sheet_paths)
        requested_paths = _dedupe(raw_paths)

    try:
        hierarchy = enumerate_schematic_hierarchy(schematic_path)
    except FileNotFoundError as exc:
        return _failure(str(exc), "schematic_not_found")
    except Exception as exc:  # noqa: BLE001 - surface parse/read failure
        return _failure(f"Failed to read schematic hierarchy: {exc}", "invalid_argument")

    for entry in hierarchy.sheets:
        if not entry.readable:
            return _failure(
                f"Failed to read schematic sheet {entry.sheet_path}: {entry.error}",
                "schematic_not_found",
            )

    known_paths = {entry.sheet_path for entry in hierarchy.sheets}
    selected_entries = hierarchy.sheets
    unmatched_sheet_paths: list[str] = []
    sheet_filter_matched = True
    if requested_paths is not None:
        matched = [p for p in requested_paths if p in known_paths]
        unmatched_sheet_paths = [p for p in requested_paths if p not in known_paths]
        sheet_filter_matched = bool(matched)
        selected_entries = [entry for entry in hierarchy.sheets if entry.sheet_path in matched]

    resolved_groups: dict[str, Any] | None = None
    groups_filter_global: list[str] | None = None
    unmatched_groups_global: list[str] = []
    groups_filter_matched = True
    if groups:
        requested_groups = _dedupe(list(groups))
        available_groups: set[str] = set()
        for entry in selected_entries:
            sheet_ctx, sheet_err = _load_context(entry.abs_path)
            if sheet_err is None and sheet_ctx is not None:
                available_groups.update(u.group for u in sheet_ctx["units"] if u.group)
        matched_groups_global = [name for name in requested_groups if name in available_groups]
        unmatched_groups_global = [
            name for name in requested_groups if name not in available_groups
        ]
        groups_filter_global = matched_groups_global
        groups_filter_matched = bool(matched_groups_global)
        resolved_groups = {
            "filter_active": True,
            "matched": matched_groups_global,
            "unmatched": unmatched_groups_global,
        }

    sheets: list[dict[str, Any]] = []
    for entry in selected_entries:
        sheet_report = _placement_review_sheet(
            entry.abs_path, groups, clearance, resolved_groups=resolved_groups
        )
        sheet_report.pop("schematic_path", None)
        sheet_report["sheet_path"] = entry.sheet_path
        sheet_report["sheet_file"] = entry.sheet_file
        sheet_report["sheet_name"] = entry.sheet_name
        sheet_report["is_root"] = entry.is_root
        sheet_report["parent_sheet_path"] = entry.parent_sheet_path
        sheet_report["parent_sheet_file"] = entry.parent_sheet_file
        sheet_report["sheet_symbol_uuid"] = entry.sheet_symbol_uuid
        sheet_report["_abs_path"] = entry.abs_path
        if sheet_report.get("success"):
            _tag_sheet_items(sheet_report, entry.sheet_path, entry.sheet_file)
        sheets.append(sheet_report)

    groups_filter = groups_filter_global if groups else None
    unmatched_groups = sorted(unmatched_groups_global)
    filter_matched = bool(sheet_filter_matched and groups_filter_matched)
    root_entry = hierarchy.sheets[0]

    if len(sheets) == 1 and sheets[0].get("success"):
        report = dict(sheets[0])
        report.pop("_abs_path", None)
        report["schematic_path"] = schematic_path
        report["root_schematic_path"] = hierarchy.root_path
        report["sheets"] = [dict(sheets[0])]
        report["sheet_paths_filter"] = requested_paths
        report["unmatched_sheet_paths"] = unmatched_sheet_paths
        report["groups_filter"] = groups_filter
        report["unmatched_groups"] = unmatched_groups
        report["unmatched"] = unmatched_groups
        report["filter_matched"] = filter_matched
        if not filter_matched:
            report["clean"] = False
            report["summary"] = dict(report.get("summary") or {})
            report["summary"]["clean"] = False
            report["summary"]["filter_matched"] = False
    else:
        all_violations = sorted(
            (item for s in sheets for item in s.get("violations", [])),
            key=lambda v: (
                str(v.get("sheet_path")),
                str(v.get("rule")),
                str(v.get("ref") or ""),
                float(v.get("x_mm") or 0.0),
                float(v.get("y_mm") or 0.0),
            ),
        )
        all_ungrouped = [item for s in sheets for item in s.get("ungrouped", [])]
        all_unplaced = [item for s in sheets for item in s.get("unplaced", [])]
        clean = bool(
            filter_matched
            and not any(not s.get("success") for s in sheets)
            and all(s.get("clean") for s in sheets)
        )
        summary = {
            "clean": clean,
            "filter_matched": filter_matched,
            "sheet_count": len(sheets),
            "clean_sheet_count": sum(1 for s in sheets if s.get("clean")),
            "symbol_count": sum(int(s.get("summary", {}).get("symbol_count", 0)) for s in sheets),
            "violation_count": len(all_violations),
            "blocking_violation_count": len(all_violations),
            "ungrouped_count": len(all_ungrouped),
            "unplaced_count": len(all_unplaced),
            "isolated_count": sum(
                int(s.get("summary", {}).get("isolated_count", 0)) for s in sheets
            ),
            "group_count": sum(int(s.get("summary", {}).get("group_count", 0)) for s in sheets),
            "alignment_violations": sum(
                int(s.get("summary", {}).get("alignment_violations", 0)) for s in sheets
            ),
            "orientation_inconsistency_count": sum(
                int(s.get("summary", {}).get("orientation_inconsistency_count", 0)) for s in sheets
            ),
            "same_kind_misaligned_count": sum(
                int(s.get("summary", {}).get("same_kind_misaligned_count", 0)) for s in sheets
            ),
            "sheet_symbol_count": sum(
                int(s.get("summary", {}).get("sheet_symbol_count", 0)) for s in sheets
            ),
        }
        report = {
            "success": True,
            "schematic_path": schematic_path,
            "root_schematic_path": hierarchy.root_path,
            "hierarchy_root_present": True,
            "groups_filter": groups_filter,
            "unmatched_groups": unmatched_groups,
            "unmatched": unmatched_groups,
            "sheet_paths_filter": requested_paths,
            "unmatched_sheet_paths": unmatched_sheet_paths,
            "filter_matched": filter_matched,
            "clean": clean,
            "summary": summary,
            "violations": all_violations,
            "ungrouped": all_ungrouped,
            "unplaced": all_unplaced,
            "metrics": _placement_aggregate_metrics(sheets),
            "parameters": {
                "min_clearance_mm": clearance,
                "grid_mm": GRID_MM,
                "sheet_count": len(sheets),
                "root_sheet_file": root_entry.sheet_file,
                "cycles": hierarchy.cycles,
            },
            "sheets": sheets,
            "render": {"rendered": False, "output_path": None, "reason": None},
        }
    # Add hierarchy identity at top level and remove internal abs paths from public sheets.
    report["sheet_path"] = root_entry.sheet_path
    report["sheet_file"] = root_entry.sheet_file
    report["sheet_paths"] = [entry.sheet_path for entry in hierarchy.sheets]
    report["sheet_files"] = [entry.sheet_file for entry in hierarchy.sheets]
    report["hierarchy_sheet_count"] = len(hierarchy.sheets)
    report["hierarchy_cycles"] = hierarchy.cycles
    _finalize_placement_report(report, sheets)
    if len(sheets) == 1 and sheets[0].get("success"):
        report["sheets"] = [dict(sheets[0])]
    return report


# ---------------------------------------------------------------------------
# Wiring review
# ---------------------------------------------------------------------------

_REF_RE = re.compile(r"(?<![A-Za-z0-9_])([#A-Za-z][A-Za-z0-9_]*\d[A-Za-z0-9_]*)")


def _pin_public_record(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "ref": rec["ref"],
        "unit": rec["unit"],
        "pin": rec["pin"],
        "x_mm": _round4(rec["x"]),
        "y_mm": _round4(rec["y"]),
    }


def _wire_entry(wire: dict[str, Any]) -> dict[str, Any]:
    return {
        "x1_mm": _round4(wire["x1"]),
        "y1_mm": _round4(wire["y1"]),
        "x2_mm": _round4(wire["x2"]),
        "y2_mm": _round4(wire["y2"]),
    }


def _point_on_any_wire(
    px: float, py: float, wires: list[dict[str, Any]], tol: float = WIRE_TOLERANCE_MM
) -> bool:
    for wire in wires:
        if _point_segment_distance(px, py, wire["x1"], wire["y1"], wire["x2"], wire["y2"]) <= tol:
            return True
    return False


def _segment_intersection(w1: dict[str, Any], w2: dict[str, Any]) -> tuple[float, float] | None:
    """Return the crossing point of two axis-aligned segments, if strict."""
    x1, y1, x2, y2 = w1["x1"], w1["y1"], w1["x2"], w1["y2"]
    x3, y3, x4, y4 = w2["x1"], w2["y1"], w2["x2"], w2["y2"]
    h1 = abs(y1 - y2) <= 1e-9
    v1 = abs(x1 - x2) <= 1e-9
    h2 = abs(y3 - y4) <= 1e-9
    v2 = abs(x3 - x4) <= 1e-9
    if h1 and v2:
        px, py = x3, y1
        if (
            min(x1, x2) - 1e-9 <= px <= max(x1, x2) + 1e-9
            and min(y3, y4) - 1e-9 <= py <= max(y3, y4) + 1e-9
        ):
            return (_round4(px), _round4(py))
    if v1 and h2:
        px, py = x1, y3
        if (
            min(x3, x4) - 1e-9 <= px <= max(x3, x4) + 1e-9
            and min(y1, y2) - 1e-9 <= py <= max(y1, y2) + 1e-9
        ):
            return (_round4(px), _round4(py))
    return None


def _units_bbox_map(units: list[Any]) -> dict[tuple[str, int], BBox]:
    return {u.key: _current_bbox(u) for u in units}


def _build_pin_lookup(
    units: list[Any], uf: Any, pin_to_net: dict[tuple[str, int, str], str]
) -> dict[tuple[str, int, str], dict[str, Any]]:
    records: dict[tuple[str, int, str], dict[str, Any]] = {}
    for unit in units:
        for pin in unit.current_pins:
            key = (unit.ref, unit.unit, str(pin["number"]))
            pt = _pt(pin["x"], pin["y"])
            net = pin_to_net.get(key, "")
            records[key] = {
                "key": key,
                "ref": unit.ref,
                "unit": unit.unit,
                "pin": str(pin["number"]),
                "x": float(pin["x"]),
                "y": float(pin["y"]),
                "point": pt,
                "root": uf.find(pt),
                "net": net,
                "canonical_net": _canonical_net(net),
                "is_power": bool(unit.is_power),
                "unit_obj": unit,
            }
    return records


def _baseline_logical_maps(
    baseline_raw: dict[str, Any],
    units: list[Any],
) -> tuple[dict[tuple[str, int, str], str], dict[str, list[tuple[str, int, str]]]]:
    """Map geometric pin keys to canonical KiCad logical net names."""
    coord_index: dict[tuple[str, str], list[tuple[str, int, str]]] = {}
    for unit in units:
        for pin in unit.current_pins:
            coord_index.setdefault((unit.ref, str(pin["number"])), []).append(
                (unit.ref, unit.unit, str(pin["number"]))
            )
    pin_to_logical: dict[tuple[str, int, str], str] = {}
    logical_nets: dict[str, list[tuple[str, int, str]]] = {}
    nets = baseline_raw.get("nets") or {}
    if not isinstance(nets, dict):
        return {}, {}
    for raw_name, members in sorted(nets.items()):
        canon = _canonical_net(raw_name)
        if not canon:
            continue
        keys: set[tuple[str, int, str]] = set()
        for member in members or []:
            if not isinstance(member, dict):
                continue
            ref = str(member.get("component", ""))
            pin = str(member.get("pin", ""))
            guessed = (ref, 1, pin)
            candidates = coord_index.get((ref, pin))
            matched = list(candidates) if candidates else []
            if not matched and ref and pin:
                # Fall back to matching ref/pin regardless of unit number.
                matched = [
                    key
                    for (uref, _upin), keys_list in coord_index.items()
                    if uref == ref
                    for key in keys_list
                    if key[2] == pin
                ]
            if not matched and guessed in coord_index.get((ref, pin), []):
                matched = [guessed]
            for key in matched:
                keys.add(key)
                pin_to_logical[key] = canon
        if keys:
            logical_nets[canon] = sorted(keys)
    return pin_to_logical, logical_nets


def _finalize_wiring_report(report: dict[str, Any]) -> dict[str, Any]:
    """Rebuild separated wiring findings, counts and the clean verdict."""
    if not report.get("success"):
        return report
    connectivity = report.get("connectivity")
    if not isinstance(connectivity, dict):
        connectivity = {}
    metrics = report.get("metrics")
    if not isinstance(metrics, dict):
        metrics = {}
    label_issues = [item for item in (report.get("label_issues") or []) if isinstance(item, dict)]
    hierarchy_issues = [
        item for item in (report.get("hierarchy_issues") or []) if isinstance(item, dict)
    ]
    blocking_labels = [
        item for item in label_issues if _finding_rule(item) not in _WIRING_ADVISORY_LABEL_RULES
    ]
    advisory_labels = [
        item for item in label_issues if _finding_rule(item) in _WIRING_ADVISORY_LABEL_RULES
    ]
    entries: list[tuple[str, str, list[dict[str, Any]]]] = [
        ("connectivity", SEVERITY_BLOCKING, connectivity.get("unconnected_pins") or []),
        ("connectivity", SEVERITY_BLOCKING, connectivity.get("unconnected_nets") or []),
        ("connectivity", SEVERITY_BLOCKING, connectivity.get("multi_connections") or []),
        ("connectivity", SEVERITY_BLOCKING, connectivity.get("dangling_wire_ends") or []),
        ("connectivity", SEVERITY_BLOCKING, connectivity.get("missing_junctions") or []),
        ("connectivity", SEVERITY_BLOCKING, connectivity.get("extra_junctions") or []),
        ("label_issue", SEVERITY_BLOCKING, blocking_labels),
        ("label_issue", SEVERITY_ADVISORY, advisory_labels),
        ("hierarchy_issue", SEVERITY_BLOCKING, hierarchy_issues),
        (
            "cross_sheet_unconnected",
            SEVERITY_BLOCKING,
            _non_mirror_cross_sheet_unconnected(report, hierarchy_issues),
        ),
        (
            "cross_sheet_extra_connection",
            SEVERITY_BLOCKING,
            report.get("cross_sheet_extra_connections") or [],
        ),
        ("aesthetic", SEVERITY_ADVISORY, metrics.get("long_wires") or []),
        ("aesthetic", SEVERITY_ADVISORY, metrics.get("wire_crossing_items") or []),
        ("aesthetic", SEVERITY_ADVISORY, metrics.get("edge_hugging_wires") or []),
        ("aesthetic", SEVERITY_ADVISORY, metrics.get("tight_channel_wires") or []),
        ("aesthetic", SEVERITY_ADVISORY, metrics.get("unaligned_stubs") or []),
    ]
    blocking, advisory = _collect_tiered_findings(entries)

    summary = report.get("summary")
    if not isinstance(summary, dict):
        summary = {}
        report["summary"] = summary

    if not report.get("filter_matched", True):
        blocking.append(
            _make_finding(
                "filter_mismatch",
                "nets/sheet filter matched no symbols in this report",
                severity=SEVERITY_BLOCKING,
                category="precondition",
            )
        )

    baseline = connectivity.get("baseline")
    if not isinstance(baseline, dict):
        baseline = {}
    baseline_available = bool(summary.get("baseline_available", baseline.get("available", True)))
    if not baseline_available:
        blocking.append(
            _make_finding(
                "baseline_unavailable",
                str(baseline.get("error") or "logical netlist baseline unavailable"),
                severity=SEVERITY_BLOCKING,
                category="precondition",
            )
        )

    erc = report.get("erc")
    if not isinstance(erc, dict):
        erc = {}
    erc_available = bool(erc.get("available", False))
    erc_error_count = int(erc.get("error_count", 0) or 0)
    erc_warning_count = int(erc.get("warning_count", 0) or 0)
    if not erc_available:
        blocking.append(
            _make_finding(
                "erc_unavailable",
                str(erc.get("error") or "ERC unavailable"),
                severity=SEVERITY_BLOCKING,
                category="erc",
            )
        )
    included_error = 0
    included_warning = 0
    for violation in erc.get("violations") or []:
        if not isinstance(violation, dict) or violation.get("excluded"):
            continue
        source_severity = violation.get("severity")
        if source_severity not in ("error", "warning"):
            continue
        if source_severity == "error":
            included_error += 1
        else:
            included_warning += 1
        normalized = dict(violation)
        normalized["source_severity"] = source_severity
        normalized["severity"] = SEVERITY_BLOCKING
        normalized["category"] = "erc"
        normalized.setdefault("rule", str(normalized.get("type") or "erc_violation"))
        blocking.append(normalized)
    if erc_available and erc_error_count > included_error:
        blocking.append(
            _make_finding(
                "erc_error",
                f"ERC reported {erc_error_count} non-excluded error(s)",
                severity=SEVERITY_BLOCKING,
                category="erc",
            )
        )
    if erc_available and erc_warning_count > included_warning:
        blocking.append(
            _make_finding(
                "erc_warning",
                f"ERC reported {erc_warning_count} non-excluded warning(s)",
                severity=SEVERITY_BLOCKING,
                category="erc",
            )
        )

    report["blocking_findings"] = blocking
    report["advisory_findings"] = advisory
    summary["blocking_count"] = len(blocking)
    summary["advisory_count"] = len(advisory)
    summary["filter_matched"] = bool(report.get("filter_matched", True))
    clean = bool(
        report.get("filter_matched", True)
        and baseline_available
        and erc_available
        and erc_error_count == 0
        and erc_warning_count == 0
        and len(blocking) == 0
    )
    summary["clean"] = clean
    report["clean"] = clean
    return report


def _finalize_wiring_aggregate(
    report: dict[str, Any], sheets: list[dict[str, Any]]
) -> dict[str, Any]:
    """Aggregate separated wiring findings, counts and the clean verdict."""
    blocking: list[dict[str, Any]] = []
    advisory: list[dict[str, Any]] = []
    for sheet in sheets:
        if not sheet.get("success"):
            blocking.append(
                _make_finding(
                    "sheet_failed",
                    str(sheet.get("error") or "sheet review failed"),
                    severity=SEVERITY_BLOCKING,
                    category="precondition",
                    sheet_path=sheet.get("sheet_path"),
                    sheet_file=sheet.get("sheet_file"),
                )
            )
            continue
        blocking.extend(sheet.get("blocking_findings") or [])
        advisory.extend(sheet.get("advisory_findings") or [])
    blocking = _dedupe_findings(blocking)
    advisory = _dedupe_findings(advisory)
    if not report.get("filter_matched", True) and not any(
        _finding_rule(item) == "filter_mismatch" for item in blocking
    ):
        blocking.append(
            _make_finding(
                "filter_mismatch",
                "nets/sheet filter matched no symbols in this hierarchy scope",
                severity=SEVERITY_BLOCKING,
                category="precondition",
            )
        )
    report["blocking_findings"] = blocking
    report["advisory_findings"] = advisory
    summary = report.get("summary")
    if not isinstance(summary, dict):
        summary = {}
        report["summary"] = summary
    summary["blocking_count"] = len(blocking)
    summary["advisory_count"] = len(advisory)
    summary["filter_matched"] = bool(report.get("filter_matched", True))
    baseline_available = summary.get("baseline_available")
    if baseline_available is None:
        baseline = (report.get("connectivity") or {}).get("baseline") or {}
        baseline_available = bool(baseline.get("available", True))
    erc_available = summary.get("erc_available")
    if erc_available is None:
        erc_available = bool((report.get("erc") or {}).get("available", False))
    erc_error_count = int(summary.get("erc_error_count", 0) or 0)
    erc_warning_count = int(summary.get("erc_warning_count", 0) or 0)
    clean = bool(
        report.get("filter_matched", True)
        and bool(sheets)
        and all(sheet.get("success") for sheet in sheets)
        and baseline_available
        and erc_available
        and erc_error_count == 0
        and erc_warning_count == 0
        and len(blocking) == 0
    )
    summary["clean"] = clean
    report["clean"] = clean
    if len(sheets) == 1 and sheets[0].get("success"):
        sheet = sheets[0]
        sheet["blocking_findings"] = blocking
        sheet["advisory_findings"] = advisory
        if isinstance(sheet.get("summary"), dict):
            sheet["summary"]["blocking_count"] = len(blocking)
            sheet["summary"]["advisory_count"] = len(advisory)
            sheet["summary"]["filter_matched"] = summary["filter_matched"]
            sheet["summary"]["clean"] = clean
        sheet["clean"] = clean
    return report


async def _wiring_review_sheet(
    schematic_path: str,
    nets: list[str] | None,
    *,
    baseline_raw_override: dict[str, Any] | None = None,
    global_net_pin_counts: dict[str, int] | None = None,
    erc_raw_override: dict[str, Any] | None = None,
    resolved_net_filter: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if nets is not None:
        if not isinstance(nets, list) or any(
            not isinstance(name, str) or not name.strip() for name in nets
        ):
            return _failure("nets must be a list of non-empty net names", "invalid_argument")
    error = _validate_path(schematic_path)
    if error:
        return _failure(error, "invalid_argument")

    ctx, err = _load_context(schematic_path)
    if err is not None or ctx is None:
        return err or _failure("Failed to read schematic")

    units = sorted(
        ctx["units"] + _sheet_symbol_units(ctx.get("sheet_symbols") or []),
        key=lambda u: u.key,
    )
    drawing = ctx["drawing"]
    full_labels = ctx["full_labels"]
    usable = ctx["usable_area"]

    # Logical KiCad netlist baseline (may be unavailable when kicad-cli is missing).
    baseline_error: str | None = None
    baseline_raw: dict[str, Any] = {}
    if baseline_raw_override is not None:
        baseline_raw = baseline_raw_override
    else:
        try:
            raw = await asyncio.to_thread(extract_netlist, schematic_path)
        except Exception as exc:  # noqa: BLE001 - unavailable baseline must not fail report
            raw = None
            baseline_error = str(exc)
        if isinstance(raw, dict) and not raw.get("error"):
            baseline_raw = raw
        else:
            baseline_error = baseline_error or (
                str(raw.get("error")) if isinstance(raw, dict) else "baseline netlist unavailable"
            )
    baseline_available = not baseline_error
    if baseline_available:
        baseline_raw.setdefault("nets", {})

    uf, pin_to_net, net_pins, power_nets, _named_nets = _build_wiring_connectivity(units, drawing)
    pin_records = _build_pin_lookup(units, uf, pin_to_net)
    wires: list[dict[str, Any]] = []
    for idx, wire in enumerate(drawing.get("wires", [])):
        x1, y1, x2, y2 = (float(v) for v in wire)
        root = uf.find(_pt(x1, y1))
        wires.append(
            {
                "index": idx,
                "x1": x1,
                "y1": y1,
                "x2": x2,
                "y2": y2,
                "length": math.hypot(x2 - x1, y2 - y1),
                "root": root,
            }
        )

    root_name: dict[tuple[float, float], str] = {}

    def _assign_root_name(root: tuple[float, float], name: str) -> None:
        canon = _canonical_net(name)
        if not canon:
            return
        current = root_name.get(root)
        if current is None or canon < current:
            root_name[root] = canon

    for rec in pin_records.values():
        if rec["net"]:
            _assign_root_name(rec["root"], rec["net"])
    for lbl in full_labels:
        root = uf.find(_pt(float(lbl["x"]), float(lbl["y"])))
        if str(lbl.get("text", "")):
            _assign_root_name(root, str(lbl["text"]))
    for wire in wires:
        wire["net"] = root_name.get(wire["root"], "")

    labels: list[dict[str, Any]] = []
    for lbl in full_labels:
        x, y = float(lbl["x"]), float(lbl["y"])
        text = str(lbl.get("text", ""))
        angle = float(lbl.get("angle", 0.0))
        root = uf.find(_pt(x, y))
        bbox = _label_bbox(x, y, angle, _label_text_width(text))
        labels.append(
            {
                "x": x,
                "y": y,
                "angle": angle,
                "text": text,
                "kind": str(lbl.get("kind", "label")),
                "shape": lbl.get("shape"),
                "root": root,
                "bbox": bbox,
                "net": root_name.get(root, _canonical_net(text)),
                "canonical_text": _canonical_net(text),
            }
        )
    labels.sort(key=lambda item: (item["x"], item["y"], item["text"]))

    if baseline_available:
        logical_pin_to_net, logical_nets = _baseline_logical_maps(baseline_raw, units)
    else:
        logical_pin_to_net, logical_nets = {}, {}

    known_nets: set[str] = set()
    known_nets.update(_canonical_net(name) for name in pin_to_net.values())
    known_nets.update(item["canonical_text"] for item in labels)
    known_nets.update(logical_nets)
    known_nets.update(_canonical_net(name) for name in power_nets)
    known_nets.discard("")

    nets_filter: list[str] | None = None
    unmatched_nets: list[str] = []
    matched_input: list[str] = []
    filter_active = False
    selected_canon: set[str] = set()
    filter_matched = True
    if resolved_net_filter is not None:
        # Hierarchy-wide resolution: absence from this sheet alone does not
        # make a requested net unmatched.
        filter_active = bool(resolved_net_filter.get("active"))
        matched_input = list(resolved_net_filter.get("matched_input") or [])
        unmatched_nets = list(resolved_net_filter.get("unmatched_nets") or [])
        selected_canon = set(resolved_net_filter.get("selected_canon") or set())
        nets_filter = matched_input if filter_active else None
        filter_matched = bool(matched_input) if filter_active else True
    elif nets:
        filter_active = True
        for raw_name in _dedupe(list(nets)):
            canon = _canonical_net(raw_name)
            if canon and (canon in known_nets or raw_name in known_nets):
                matched_input.append(raw_name)
            else:
                unmatched_nets.append(raw_name)
        selected_canon = {_canonical_net(name) for name in matched_input}
        nets_filter = matched_input
        filter_matched = bool(matched_input)

    def _matches(*names: Any) -> bool:
        if not filter_active:
            return True
        return any(_canonical_net(name) in selected_canon for name in names if name)

    selected_refs: set[str] = set()
    if filter_active:
        for key, rec in pin_records.items():
            if _matches(rec["net"], logical_pin_to_net.get(key)):
                selected_refs.add(rec["ref"])

    # Compatibility alias: existing label point / drawing label tuples.
    label_points = [_pt(float(lbl["x"]), float(lbl["y"])) for lbl in full_labels]
    no_connect_points = [_pt(float(x), float(y)) for x, y in drawing.get("no_connects", [])]

    def _is_no_connect(x: float, y: float) -> bool:
        return any(
            abs(x - nx) <= _PIN_TOL and abs(y - ny) <= _PIN_TOL for nx, ny in no_connect_points
        )

    # ------------------------------------------------------------------
    # Connectivity comparison
    # ------------------------------------------------------------------
    unconnected_pins: list[dict[str, Any]] = []
    unconnected_nets: list[dict[str, Any]] = []
    multi_connections: list[dict[str, Any]] = []
    canonical_power_nets = {_canonical_net(name) for name in power_nets}
    geom_pin_counts: dict[str, int] = {}
    for rec in pin_records.values():
        if rec["canonical_net"]:
            geom_pin_counts[rec["canonical_net"]] = geom_pin_counts.get(rec["canonical_net"], 0) + 1

    if baseline_available:
        for canon, keys in sorted(logical_nets.items()):
            signal_keys = [k for k in keys if k in pin_records and not pin_records[k]["is_power"]]
            if not signal_keys:
                continue
            if len(keys) == 1:
                key = keys[0]
                rec = pin_records.get(key)
                if rec is None or rec["is_power"] or _is_no_connect(rec["x"], rec["y"]):
                    continue
                if rec["canonical_net"] in canonical_power_nets:
                    continue
                if geom_pin_counts.get(rec["canonical_net"], 0) > 1:
                    continue
                if global_net_pin_counts and global_net_pin_counts.get(canon, 0) > len(keys):
                    label_kinds_here = {
                        lbl["kind"] for lbl in labels if _canonical_net(lbl["text"]) == canon
                    }
                    if label_kinds_here & {"global_label", "hierarchical_label"}:
                        continue
                if not _matches(rec["net"], canon):
                    continue
                unconnected_pins.append(
                    {
                        "rule": "unconnected_pin",
                        "type": "unconnected_pin",
                        "ref": rec["ref"],
                        "unit": rec["unit"],
                        "pin": rec["pin"],
                        "net": rec["net"] or canon,
                        "logical_net": canon,
                        "x_mm": _round4(rec["x"]),
                        "y_mm": _round4(rec["y"]),
                        "message": (
                            f"pin {rec['ref']}.{rec['unit']}.{rec['pin']} is not connected "
                            f"to any other pin (logical net {canon!r})"
                        ),
                    }
                )
            if len(keys) < 2:
                continue
            groups_by_geom: dict[str, list[tuple[str, int, str]]] = {}
            for key in keys:
                rec = pin_records.get(key)
                if rec is None:
                    continue
                groups_by_geom.setdefault(rec["canonical_net"] or "N$?", []).append(key)
            mapped_total = sum(len(v) for v in groups_by_geom.values())
            if mapped_total < 2 or len(groups_by_geom) <= 1:
                continue
            if not _matches(canon, *groups_by_geom.keys()):
                continue
            clusters = []
            for geom_name, gkeys in sorted(groups_by_geom.items()):
                pin_public = [
                    _pin_public_record(pin_records[k]) for k in sorted(gkeys) if k in pin_records
                ]
                clusters.append(
                    {
                        "net": geom_name,
                        "pin_count": len(pin_public),
                        "pins": pin_public,
                    }
                )
            clusters.sort(key=lambda c: (-c["pin_count"], c["net"]))
            largest = clusters[0]
            largest_keys = set(groups_by_geom.get(largest["net"], []))
            missing = [
                _pin_public_record(pin_records[k])
                for k in sorted(keys)
                if k not in largest_keys and k in pin_records
            ]
            loc_pin = missing[0] if missing else (largest["pins"][0] if largest["pins"] else None)
            unconnected_nets.append(
                {
                    "rule": "unconnected_net",
                    "type": "unconnected_net",
                    "net": canon,
                    "pin_count": mapped_total,
                    "cluster_count": len(clusters),
                    "clusters": clusters,
                    "missing_pins": missing,
                    "x_mm": loc_pin["x_mm"] if loc_pin else 0.0,
                    "y_mm": loc_pin["y_mm"] if loc_pin else 0.0,
                    "message": (
                        f"logical net {canon!r} is split across {len(clusters)} geometric clusters"
                    ),
                }
            )
    else:
        # Without a baseline, at least flag geometry-isolated signal pins.
        root_pin_counts: dict[tuple[float, float], int] = {}
        root_wire_counts: dict[tuple[float, float], int] = {}
        root_label_counts: dict[tuple[float, float], int] = {}
        for rec in pin_records.values():
            root_pin_counts[rec["root"]] = root_pin_counts.get(rec["root"], 0) + 1
        for wire in wires:
            root_wire_counts[wire["root"]] = root_wire_counts.get(wire["root"], 0) + 1
        for lbl in full_labels:
            root = uf.find(_pt(float(lbl["x"]), float(lbl["y"])))
            root_label_counts[root] = root_label_counts.get(root, 0) + 1
        for key, rec in sorted(pin_records.items()):
            if rec["is_power"] or _is_no_connect(rec["x"], rec["y"]):
                continue
            if root_pin_counts.get(rec["root"], 0) > 1:
                continue
            if root_wire_counts.get(rec["root"], 0) > 0:
                continue
            if root_label_counts.get(rec["root"], 0) > 0:
                continue
            if not _matches(rec["net"]):
                continue
            unconnected_pins.append(
                {
                    "rule": "unconnected_pin",
                    "type": "unconnected_pin",
                    "ref": rec["ref"],
                    "unit": rec["unit"],
                    "pin": rec["pin"],
                    "net": rec["net"] or None,
                    "logical_net": None,
                    "x_mm": _round4(rec["x"]),
                    "y_mm": _round4(rec["y"]),
                    "message": (
                        f"pin {rec['ref']}.{rec['unit']}.{rec['pin']} has no wire, label "
                        "or shared pin connection"
                    ),
                }
            )

    if baseline_available:
        geom_nets: dict[str, list[tuple[str, int, str]]] = {}
        for key, rec in pin_records.items():
            geom_nets.setdefault(rec["canonical_net"] or "N$?", []).append(key)
        for geom_name, keys in sorted(geom_nets.items()):
            if len(keys) < 2:
                continue
            logical_names: set[str] = set()
            for key in keys:
                logical = logical_pin_to_net.get(key)
                if logical:
                    logical_names.add(logical)
            if len(logical_names) < 2:
                continue
            if not _matches(geom_name, *logical_names):
                continue
            pins = []
            for key in sorted(keys):
                rec = pin_records[key]
                pins.append(
                    {
                        "ref": rec["ref"],
                        "unit": rec["unit"],
                        "pin": rec["pin"],
                        "net": logical_pin_to_net.get(key),
                        "x_mm": _round4(rec["x"]),
                        "y_mm": _round4(rec["y"]),
                    }
                )
            first = pins[0]
            multi_connections.append(
                {
                    "rule": "short",
                    "type": "short",
                    "net": geom_name,
                    "logical_nets": sorted(logical_names),
                    "pins": pins,
                    "x_mm": first["x_mm"],
                    "y_mm": first["y_mm"],
                    "message": (
                        f"geometric net {geom_name!r} merges pins from different logical "
                        f"nets {sorted(logical_names)}"
                    ),
                }
            )

    unconnected_pins.sort(key=lambda item: (item["ref"], item["unit"], item["pin"]))
    unconnected_nets.sort(key=lambda item: item["net"])
    multi_connections.sort(key=lambda item: item["net"])

    # ------------------------------------------------------------------
    # Dangling wire ends, missing and extra junctions
    # ------------------------------------------------------------------
    dangling_wire_ends: list[dict[str, Any]] = []
    pin_points_all = [_pt(rec["x"], rec["y"]) for rec in pin_records.values()]
    junction_points = [_pt(float(x), float(y)) for x, y in drawing.get("junctions", [])]
    for wire in wires:
        for end_name, px, py in (
            ("start", wire["x1"], wire["y1"]),
            ("end", wire["x2"], wire["y2"]),
        ):
            attached = (
                any(math.hypot(px - qx, py - qy) <= _PIN_TOL for qx, qy in pin_points_all)
                or any(math.hypot(px - qx, py - qy) <= _PIN_TOL for qx, qy in label_points)
                or any(math.hypot(px - qx, py - qy) <= _PIN_TOL for qx, qy in junction_points)
                or any(math.hypot(px - qx, py - qy) <= _PIN_TOL for qx, qy in no_connect_points)
            )
            if not attached:
                for other in wires:
                    if other["index"] == wire["index"]:
                        continue
                    if (
                        _point_segment_distance(
                            px, py, other["x1"], other["y1"], other["x2"], other["y2"]
                        )
                        <= WIRE_TOLERANCE_MM
                    ):
                        attached = True
                        break
            if attached:
                continue
            if not _matches(wire["net"]):
                continue
            dangling_wire_ends.append(
                {
                    "rule": "dangling_wire_end",
                    "type": "dangling_wire_end",
                    "x_mm": _round4(px),
                    "y_mm": _round4(py),
                    "end": end_name,
                    "wire": _wire_entry(wire),
                    "net": wire["net"] or None,
                    "message": (
                        f"wire endpoint ({_round4(px)}, {_round4(py)}) touches no pin, "
                        "label, junction or other wire"
                    ),
                }
            )
    dangling_wire_ends.sort(key=lambda item: (item["x_mm"], item["y_mm"], item["end"]))

    wire_segments = [(w["x1"], w["y1"], w["x2"], w["y2"]) for w in wires]
    candidate_points: set[tuple[float, float]] = set()
    for wire in wires:
        for px, py in ((wire["x1"], wire["y1"]), (wire["x2"], wire["y2"])):
            pt = _pt(px, py)
            arms_here = 0
            for other in wires:
                if abs(pt[0] - other["x1"]) <= _PIN_TOL and abs(pt[1] - other["y1"]) <= _PIN_TOL:
                    arms_here += 1
                elif abs(pt[0] - other["x2"]) <= _PIN_TOL and abs(pt[1] - other["y2"]) <= _PIN_TOL:
                    arms_here += 1
                elif _point_on_segment(
                    pt[0],
                    pt[1],
                    other["x1"],
                    other["y1"],
                    other["x2"],
                    other["y2"],
                    WIRE_TOLERANCE_MM,
                ):
                    arms_here += 2
            if arms_here >= 3:
                candidate_points.add(pt)
    existing_junctions = [_pt(float(x), float(y)) for x, y in drawing.get("junctions", [])]
    missing_points = _detect_junction_points(candidate_points, wire_segments, existing_junctions)
    missing_junctions: list[dict[str, Any]] = []
    for pt in missing_points:
        involved = [
            w
            for w in wires
            if _point_segment_distance(pt[0], pt[1], w["x1"], w["y1"], w["x2"], w["y2"])
            <= WIRE_TOLERANCE_MM
        ]
        nets_here = sorted({w["net"] for w in involved if w["net"]})
        if not _matches(*nets_here):
            continue
        arms = 0
        for w in wires:
            if abs(pt[0] - w["x1"]) <= _PIN_TOL and abs(pt[1] - w["y1"]) <= _PIN_TOL:
                arms += 1
            elif abs(pt[0] - w["x2"]) <= _PIN_TOL and abs(pt[1] - w["y2"]) <= _PIN_TOL:
                arms += 1
            elif _point_on_segment(
                pt[0], pt[1], w["x1"], w["y1"], w["x2"], w["y2"], WIRE_TOLERANCE_MM
            ):
                arms += 2
        missing_junctions.append(
            {
                "rule": "missing_junction",
                "type": "missing_junction",
                "x_mm": _round4(pt[0]),
                "y_mm": _round4(pt[1]),
                "arms": arms,
                "nets": nets_here,
                "wires": [_wire_entry(w) for w in involved],
                "message": (
                    f"junction dot missing at branch point ({_round4(pt[0])}, "
                    f"{_round4(pt[1])}) with {arms} wire arms"
                ),
            }
        )
    missing_junctions.sort(key=lambda item: (item["x_mm"], item["y_mm"]))

    extra_junctions: list[dict[str, Any]] = []
    for jx, jy in sorted(set(existing_junctions)):
        arms = 0
        involved_wires = []
        for w in wires:
            if abs(jx - w["x1"]) <= _PIN_TOL and abs(jy - w["y1"]) <= _PIN_TOL:
                arms += 1
                involved_wires.append(w)
            elif abs(jx - w["x2"]) <= _PIN_TOL and abs(jy - w["y2"]) <= _PIN_TOL:
                arms += 1
                involved_wires.append(w)
            elif _point_on_segment(jx, jy, w["x1"], w["y1"], w["x2"], w["y2"], WIRE_TOLERANCE_MM):
                arms += 2
                involved_wires.append(w)
        hits_pin = any(math.hypot(jx - px, jy - py) <= _PIN_TOL for px, py in pin_points_all)
        hits_label = any(math.hypot(jx - px, jy - py) <= _PIN_TOL for px, py in label_points)
        if hits_pin:
            arms += 1
        if hits_label:
            arms += 1
        if arms >= 3:
            continue
        nets_here = sorted({w["net"] for w in involved_wires if w["net"]})
        if filter_active and not _matches(*nets_here):
            continue
        extra_junctions.append(
            {
                "rule": "extra_junction",
                "type": "extra_junction",
                "x_mm": _round4(jx),
                "y_mm": _round4(jy),
                "arms": arms,
                "nets": nets_here,
                "message": (
                    f"junction dot at ({_round4(jx)}, {_round4(jy)}) has only {arms} "
                    "attached arms (no branch point)"
                ),
            }
        )
    extra_junctions.sort(key=lambda item: (item["x_mm"], item["y_mm"]))

    # ------------------------------------------------------------------
    # Label issues
    # ------------------------------------------------------------------
    label_issues: list[dict[str, Any]] = []
    unit_boxes = _units_bbox_map(units)

    def _label_selected(lbl: dict[str, Any]) -> bool:
        return _matches(lbl["text"], lbl["net"])

    for lbl in labels:
        if not _label_selected(lbl):
            continue
        text = lbl["text"]
        if not text.strip() or "\n" in text or "\r" in text:
            label_issues.append(
                {
                    "rule": "invalid_label_name",
                    "type": "invalid_label_name",
                    "text": text,
                    "kind": lbl["kind"],
                    "x_mm": _round4(lbl["x"]),
                    "y_mm": _round4(lbl["y"]),
                    "net": lbl["net"],
                    "message": f"label text {text!r} is empty/whitespace or multi-line",
                }
            )
        attached = _point_on_any_wire(lbl["x"], lbl["y"], wires) or any(
            math.hypot(lbl["x"] - px, lbl["y"] - py) <= _PIN_TOL for px, py in pin_points_all
        )
        if not attached:
            label_issues.append(
                {
                    "rule": "label_unattached",
                    "type": "label_unattached",
                    "text": text,
                    "kind": lbl["kind"],
                    "x_mm": _round4(lbl["x"]),
                    "y_mm": _round4(lbl["y"]),
                    "net": lbl["net"],
                    "message": (
                        f"label {text!r} at ({_round4(lbl['x'])}, {_round4(lbl['y'])}) "
                        "is not attached to any wire or pin"
                    ),
                }
            )
        for unit in sorted(units, key=lambda u: u.key):
            if _labels_overlap(lbl["bbox"], unit_boxes[unit.key]):
                label_issues.append(
                    {
                        "rule": "label_overlap_symbol",
                        "type": "label_overlap_symbol",
                        "text": text,
                        "kind": lbl["kind"],
                        "ref": unit.ref,
                        "unit": unit.unit,
                        "x_mm": _round4(lbl["x"]),
                        "y_mm": _round4(lbl["y"]),
                        "net": lbl["net"],
                        "label_bbox": lbl["bbox"].to_dict(),
                        "message": (f"label {text!r} overlaps symbol {unit.ref} unit {unit.unit}"),
                    }
                )
        for wire in wires:
            if not _matches(wire["net"], lbl["net"], lbl["text"]):
                continue
            if _labels_overlap(
                lbl["bbox"],
                BBox(
                    min(wire["x1"], wire["x2"]),
                    min(wire["y1"], wire["y2"]),
                    max(wire["x1"], wire["x2"]),
                    max(wire["y1"], wire["y2"]),
                ),
            ):
                pass
            # Use the shared open-interior segment/bbox predicate.
            if _segment_enters_bbox_open(
                wire["x1"], wire["y1"], wire["x2"], wire["y2"], lbl["bbox"], LABEL_OVERLAP_TOL
            ):
                label_issues.append(
                    {
                        "rule": "label_overlap_wire",
                        "type": "label_overlap_wire",
                        "text": text,
                        "kind": lbl["kind"],
                        "x_mm": _round4(lbl["x"]),
                        "y_mm": _round4(lbl["y"]),
                        "net": lbl["net"],
                        "wire": _wire_entry(wire),
                        "label_bbox": lbl["bbox"].to_dict(),
                        "message": f"wire overlaps label {text!r}",
                    }
                )

    for i in range(len(labels)):
        for j in range(i + 1, len(labels)):
            a, b = labels[i], labels[j]
            if not (_label_selected(a) or _label_selected(b)):
                continue
            if not _labels_overlap(a["bbox"], b["bbox"]):
                continue
            same_point = math.hypot(a["x"] - b["x"], a["y"] - b["y"]) <= _PIN_TOL
            if a["text"] == b["text"]:
                if not same_point:
                    # Same text at distinct locations is normal KiCad connectivity.
                    continue
                label_issues.append(
                    {
                        "rule": "stacked_label",
                        "type": "stacked_label",
                        "text": a["text"],
                        "x_mm": _round4(a["x"]),
                        "y_mm": _round4(a["y"]),
                        "other": {"x_mm": _round4(b["x"]), "y_mm": _round4(b["y"])},
                        "same_point": same_point,
                        "net": a["net"],
                        "message": (
                            f"duplicate label {a['text']!r} is stacked at "
                            f"({_round4(a['x'])}, {_round4(a['y'])})"
                        ),
                    }
                )
            else:
                label_issues.append(
                    {
                        "rule": "label_overlap_text",
                        "type": "label_overlap_text",
                        "text": a["text"],
                        "other_text": b["text"],
                        "x_mm": _round4(a["x"]),
                        "y_mm": _round4(a["y"]),
                        "other": {"x_mm": _round4(b["x"]), "y_mm": _round4(b["y"])},
                        "net": a["net"],
                        "message": f"labels {a['text']!r} and {b['text']!r} overlap",
                    }
                )

    labels_by_root: dict[tuple[float, float], list[dict[str, Any]]] = {}
    for lbl in labels:
        labels_by_root.setdefault(lbl["root"], []).append(lbl)
    for root, members in sorted(labels_by_root.items()):
        texts = sorted({m["text"] for m in members})
        if len(texts) < 2:
            continue
        if not any(_label_selected(m) for m in members):
            continue
        label_issues.append(
            {
                "rule": "conflicting_label_names",
                "type": "conflicting_label_names",
                "texts": texts,
                "x_mm": _round4(members[0]["x"]),
                "y_mm": _round4(members[0]["y"]),
                "locations": [
                    {"text": m["text"], "x_mm": _round4(m["x"]), "y_mm": _round4(m["y"])}
                    for m in members
                ],
                "net": root_name.get(root),
                "message": f"connected geometry carries conflicting label names {texts}",
            }
        )

    label_issues.sort(
        key=lambda item: (
            str(item.get("rule")),
            float(item.get("x_mm") or 0.0),
            float(item.get("y_mm") or 0.0),
            str(item.get("text") or ""),
        )
    )

    # ------------------------------------------------------------------
    # Aesthetic / readability metrics
    # ------------------------------------------------------------------
    def _wire_selected(wire: dict[str, Any]) -> bool:
        return _matches(wire["net"])

    selected_wires = [w for w in wires if _wire_selected(w)]

    total_wirelength = round(sum(float(w["length"]) for w in selected_wires), 4)

    wires_by_root: dict[tuple[float, float], list[dict[str, Any]]] = {}
    for wire in selected_wires:
        wires_by_root.setdefault(wire["root"], []).append(wire)

    long_wires: list[dict[str, Any]] = []
    detour_excess_total = 0.0
    detour_ratios: list[float] = []
    for root, root_wires in sorted(wires_by_root.items()):
        pins_here = sorted(
            {
                (round(rec["x"], 4), round(rec["y"], 4))
                for rec in pin_records.values()
                if rec["root"] == root
            }
        )
        if len(pins_here) < 2:
            continue
        direct = _mst_manhattan(pins_here)
        if direct <= 1e-9:
            continue
        routed = sum(float(w["length"]) for w in root_wires)
        ratio = routed / direct
        excess = max(0.0, routed - direct)
        detour_excess_total += excess
        detour_ratios.append(ratio)
        net_names = sorted({w["net"] for w in root_wires if w["net"]})
        if ratio > DETOUR_RATIO_LIMIT and excess > 1e-6:
            long_wires.append(
                {
                    "rule": "long_wire",
                    "type": "long_wire",
                    "net": net_names[0] if net_names else root_name.get(root),
                    "routed_length_mm": _round4(routed),
                    "direct_manhattan_mm": _round4(direct),
                    "detour_ratio": _round4(ratio),
                    "excess_mm": _round4(excess),
                    "x_mm": _round4(pins_here[0][0]),
                    "y_mm": _round4(pins_here[0][1]),
                    "wires": [_wire_entry(w) for w in root_wires],
                    "message": (
                        f"wire route is {ratio:.2f}x the direct Manhattan distance "
                        f"({_round4(routed)} vs {_round4(direct)} mm)"
                    ),
                }
            )
    long_wires.sort(key=lambda item: (str(item.get("net") or ""), item["x_mm"], item["y_mm"]))

    wire_crossings_items: list[dict[str, Any]] = []
    for i in range(len(selected_wires)):
        for j in range(i + 1, len(selected_wires)):
            a, b = selected_wires[i], selected_wires[j]
            if _segments_cross(
                (a["x1"], a["y1"]),
                (a["x2"], a["y2"]),
                (b["x1"], b["y1"]),
                (b["x2"], b["y2"]),
            ):
                point = _segment_intersection(a, b)
                if point is None:
                    point = (
                        _round4((a["x1"] + a["x2"] + b["x1"] + b["x2"]) / 4.0),
                        _round4((a["y1"] + a["y2"] + b["y1"] + b["y2"]) / 4.0),
                    )
                wire_crossings_items.append(
                    {
                        "rule": "wire_crossing",
                        "type": "wire_crossing",
                        "x_mm": point[0],
                        "y_mm": point[1],
                        "wires": [_wire_entry(a), _wire_entry(b)],
                        "nets": sorted({n for n in (a["net"], b["net"]) if n}),
                        "message": "two wire segments cross without a junction",
                    }
                )
    wire_crossings_items.sort(key=lambda item: (item["x_mm"], item["y_mm"]))

    edge_hugging_wires: list[dict[str, Any]] = []
    for wire in selected_wires:
        min_x = min(wire["x1"], wire["x2"])
        max_x = max(wire["x1"], wire["x2"])
        min_y = min(wire["y1"], wire["y2"])
        max_y = max(wire["y1"], wire["y2"])
        edge_distance = min(
            min_x - usable["min_x"],
            usable["max_x"] - max_x,
            min_y - usable["min_y"],
            usable["max_y"] - max_y,
        )
        if edge_distance < EDGE_HUG_MM - 1e-9:
            edge_hugging_wires.append(
                {
                    "rule": "edge_hugging_wire",
                    "type": "edge_hugging_wire",
                    "x_mm": _round4((wire["x1"] + wire["x2"]) / 2.0),
                    "y_mm": _round4((wire["y1"] + wire["y2"]) / 2.0),
                    "distance_mm": _round4(edge_distance),
                    "wire": _wire_entry(wire),
                    "net": wire["net"] or None,
                    "message": (
                        f"wire runs {max(0.0, edge_distance):.2f} mm from the usable page edge"
                    ),
                }
            )
    edge_hugging_wires.sort(key=lambda item: (item["distance_mm"], item["x_mm"], item["y_mm"]))

    tight_channel_wires: list[dict[str, Any]] = []
    for wire in selected_wires:
        nearby: list[str] = []
        for unit in sorted(units, key=lambda u: u.key):
            box = unit_boxes[unit.key]
            if _point_in_box(wire["x1"], wire["y1"], box, LABEL_OVERLAP_TOL) or _point_in_box(
                wire["x2"], wire["y2"], box, LABEL_OVERLAP_TOL
            ):
                continue
            if (
                _segment_bbox_distance(wire["x1"], wire["y1"], wire["x2"], wire["y2"], box)
                <= NARROW_CHANNEL_MM + 1e-9
            ):
                nearby.append(unit.ref)
        if len(set(nearby)) >= 2:
            tight_channel_wires.append(
                {
                    "rule": "tight_channel_wire",
                    "type": "tight_channel_wire",
                    "x_mm": _round4((wire["x1"] + wire["x2"]) / 2.0),
                    "y_mm": _round4((wire["y1"] + wire["y2"]) / 2.0),
                    "nearby_refs": sorted(set(nearby)),
                    "wire": _wire_entry(wire),
                    "net": wire["net"] or None,
                    "message": (
                        f"wire passes through a narrow channel between {sorted(set(nearby))}"
                    ),
                }
            )
    tight_channel_wires.sort(key=lambda item: (item["x_mm"], item["y_mm"]))

    unaligned_stubs: list[dict[str, Any]] = []
    for wire in selected_wires:
        attached_labels = [
            lbl
            for lbl in labels
            if (
                (abs(lbl["x"] - wire["x1"]) <= _PIN_TOL and abs(lbl["y"] - wire["y1"]) <= _PIN_TOL)
                or (
                    abs(lbl["x"] - wire["x2"]) <= _PIN_TOL
                    and abs(lbl["y"] - wire["y2"]) <= _PIN_TOL
                )
            )
        ]
        if not attached_labels:
            continue
        lbl = attached_labels[0]
        is_diagonal = (
            abs(wire["x1"] - wire["x2"]) > WIRE_TOLERANCE_MM
            and abs(wire["y1"] - wire["y2"]) > WIRE_TOLERANCE_MM
        )
        off_grid = any(
            not (_on_grid(wire["x1"]) and _on_grid(wire["y1"]))
            or not (_on_grid(wire["x2"]) and _on_grid(wire["y2"]))
            or not (_on_grid(lbl["x"]) and _on_grid(lbl["y"]))
            for _ in (0,)
        )
        if is_diagonal or off_grid:
            reason = "diagonal" if is_diagonal else "off_grid"
            unaligned_stubs.append(
                {
                    "rule": "unaligned_stub",
                    "type": "unaligned_stub",
                    "reason": reason,
                    "x_mm": _round4(lbl["x"]),
                    "y_mm": _round4(lbl["y"]),
                    "wire": _wire_entry(wire),
                    "label": {
                        "text": lbl["text"],
                        "x_mm": _round4(lbl["x"]),
                        "y_mm": _round4(lbl["y"]),
                    },
                    "net": wire["net"] or lbl["net"] or None,
                    "message": (f"label stub is {reason} (not a grid-aligned orthogonal stub)"),
                }
            )
    unaligned_stubs.sort(key=lambda item: (item["x_mm"], item["y_mm"]))

    label_overlap_count = sum(
        1
        for item in label_issues
        if item["rule"]
        in (
            "label_overlap_symbol",
            "label_overlap_text",
            "label_overlap_wire",
            "stacked_label",
        )
    )

    metrics = {
        "estimated_wirelength_mm": total_wirelength,
        "wire_count": len(selected_wires),
        "wire_detour_excess_mm": _round4(detour_excess_total),
        "wire_detour_ratio_max": _round4(max(detour_ratios)) if detour_ratios else 0.0,
        "long_wire_count": len(long_wires),
        "long_wires": long_wires,
        "wire_crossings": len(wire_crossings_items),
        "wire_crossing_items": wire_crossings_items,
        "edge_hugging_wire_count": len(edge_hugging_wires),
        "edge_hugging_wires": edge_hugging_wires,
        "tight_channel_wire_count": len(tight_channel_wires),
        "tight_channel_wires": tight_channel_wires,
        "unaligned_stub_count": len(unaligned_stubs),
        "unaligned_stubs": unaligned_stubs,
        "label_issue_count": len(label_issues),
        "label_overlap_count": label_overlap_count,
        "label_issue_counts": {
            rule: sum(1 for item in label_issues if item["rule"] == rule)
            for rule in sorted({item["rule"] for item in label_issues})
        },
    }

    # ------------------------------------------------------------------
    # ERC aggregation (reuses existing run_erc classification unchanged)
    # ------------------------------------------------------------------
    erc_raw: dict[str, Any]
    if erc_raw_override is not None:
        erc_raw = erc_raw_override
    else:
        try:
            erc_raw = await erc_tools.run_erc_impl(schematic_path, severity="all")
        except Exception as exc:  # noqa: BLE001 - ERC failure keeps report usable
            erc_raw = {"success": False, "error": f"ERC failed: {exc}"}

    erc_block: dict[str, Any] = {
        "available": False,
        "success": False,
        "error": None,
        "violation_count": 0,
        "error_count": 0,
        "warning_count": 0,
        "exclusion_count": 0,
        "counted_count": 0,
        "violations": [],
        "groups": [],
        "by_net": {},
        "by_ref": {},
    }
    if isinstance(erc_raw, dict) and erc_raw.get("success"):
        erc_block["available"] = True
        erc_block["success"] = True
        known_refs = {unit.ref for unit in units}
        ref_units: dict[str, list[Any]] = {}
        for unit in units:
            ref_units.setdefault(unit.ref, []).append(unit)
        filtered_erc: list[dict[str, Any]] = []
        for raw_v in erc_raw.get("violations", []) or []:
            violation = dict(raw_v)
            refs: set[str] = set()
            nets: set[str] = set()

            def _scan_text(
                text: Any, ref_target: set[str] = refs, net_target: set[str] = nets
            ) -> None:
                for match in _REF_RE.findall(str(text or "")):
                    if match in known_refs:
                        ref_target.add(match)
                for candidate in known_nets:
                    if len(candidate) >= 2 and candidate in str(text or ""):
                        net_target.add(candidate)

            _scan_text(violation.get("description"))
            located_items: list[dict[str, Any]] = []
            for item in violation.get("items", []) or []:
                item_copy = dict(item)
                _scan_text(item.get("description"))
                x, y = item.get("x"), item.get("y")
                if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                    fx, fy = float(x), float(y)
                    item_refs: list[str] = []
                    for unit in sorted(units, key=lambda u: u.key):
                        if _point_in_box(fx, fy, unit_boxes[unit.key], 0.05):
                            item_refs.append(unit.ref)
                            refs.add(unit.ref)
                        for pin in unit.current_pins:
                            if math.hypot(fx - float(pin["x"]), fy - float(pin["y"])) <= 0.05:
                                item_refs.append(unit.ref)
                                refs.add(unit.ref)
                                net = pin_to_net.get((unit.ref, unit.unit, str(pin["number"])))
                                if net:
                                    nets.add(_canonical_net(net))
                    if item_refs:
                        item_copy["refs"] = sorted(set(item_refs))
                located_items.append(item_copy)
            violation["items"] = located_items
            violation["refs"] = sorted(refs)
            violation["nets"] = sorted(nets)
            if filter_active:
                if not (refs & selected_refs or any(net in selected_canon for net in nets)):
                    continue
            filtered_erc.append(violation)
        filtered_erc.sort(
            key=lambda v: (str(v.get("type")), str(v.get("severity")), str(v.get("description")))
        )
        error_count = sum(
            1 for v in filtered_erc if v.get("severity") == "error" and not v.get("excluded")
        )
        warning_count = sum(
            1 for v in filtered_erc if v.get("severity") == "warning" and not v.get("excluded")
        )
        exclusion_count = sum(1 for v in filtered_erc if v.get("excluded"))
        groups_map: dict[tuple[str, str], dict[str, Any]] = {}
        by_net: dict[str, list[dict[str, Any]]] = {}
        by_ref: dict[str, list[dict[str, Any]]] = {}
        for violation in filtered_erc:
            key = (str(violation.get("type")), str(violation.get("severity")))
            entry = groups_map.setdefault(
                key,
                {
                    "type": key[0],
                    "severity": key[1],
                    "count": 0,
                    "excluded_count": 0,
                    "refs": set(),
                    "nets": set(),
                    "items": [],
                },
            )
            entry["count"] += 1
            if violation.get("excluded"):
                entry["excluded_count"] += 1
            entry["refs"].update(violation.get("refs", []))
            entry["nets"].update(violation.get("nets", []))
            for item in violation.get("items", []) or []:
                entry["items"].append(
                    {
                        "type": key[0],
                        "severity": key[1],
                        "description": item.get("description", ""),
                        "x": item.get("x"),
                        "y": item.get("y"),
                        "uuid": item.get("uuid", ""),
                        "refs": item.get("refs", []),
                    }
                )
            summary_entry = {
                "type": key[0],
                "severity": key[1],
                "description": violation.get("description", ""),
            }
            for net in violation.get("nets", []):
                by_net.setdefault(net, []).append(summary_entry)
            for ref in violation.get("refs", []):
                by_ref.setdefault(ref, []).append(summary_entry)
        erc_groups = []
        for key in sorted(groups_map):
            entry = groups_map[key]
            erc_groups.append(
                {
                    "type": entry["type"],
                    "severity": entry["severity"],
                    "count": entry["count"],
                    "excluded_count": entry["excluded_count"],
                    "refs": sorted(entry["refs"]),
                    "nets": sorted(entry["nets"]),
                    "items": entry["items"],
                }
            )
        erc_block.update(
            {
                "violation_count": len(filtered_erc),
                "error_count": error_count,
                "warning_count": warning_count,
                "exclusion_count": exclusion_count,
                "counted_count": error_count + warning_count,
                "violations": filtered_erc,
                "groups": erc_groups,
                "by_net": {k: by_net[k] for k in sorted(by_net)},
                "by_ref": {k: by_ref[k] for k in sorted(by_ref)},
            }
        )
    else:
        erc_block["error"] = (
            str(erc_raw.get("error")) if isinstance(erc_raw, dict) else "ERC unavailable"
        )

    # ------------------------------------------------------------------
    # Clean criteria and report
    # ------------------------------------------------------------------
    affected_nets: set[str] = set()
    for item in unconnected_pins:
        if item.get("net"):
            affected_nets.add(_canonical_net(item["net"]))
    for item in unconnected_nets:
        affected_nets.add(item["net"])
        for cluster in item["clusters"]:
            affected_nets.add(cluster["net"])
    for item in multi_connections:
        affected_nets.add(item["net"])
        affected_nets.update(item["logical_nets"])
    for item in dangling_wire_ends + missing_junctions + extra_junctions:
        affected_nets.update(item.get("nets") or [])
        if item.get("net"):
            affected_nets.add(_canonical_net(item["net"]))
    affected_nets.update(erc_block["by_net"].keys())
    affected_nets.discard("")

    summary = {
        "clean": False,
        "filter_matched": filter_matched,
        "blocking_count": 0,
        "advisory_count": 0,
        "baseline_available": baseline_available,
        "unconnected_pin_count": len(unconnected_pins),
        "unconnected_net_count": len(unconnected_nets),
        "short_count": len(multi_connections),
        "dangling_wire_end_count": len(dangling_wire_ends),
        "missing_junction_count": len(missing_junctions),
        "extra_junction_count": len(extra_junctions),
        "label_issue_count": len(label_issues),
        "long_wire_count": len(long_wires),
        "wire_crossing_count": len(wire_crossings_items),
        "edge_hugging_wire_count": len(edge_hugging_wires),
        "tight_channel_wire_count": len(tight_channel_wires),
        "unaligned_stub_count": len(unaligned_stubs),
        "erc_available": erc_block["available"],
        "erc_error_count": erc_block["error_count"],
        "erc_warning_count": erc_block["warning_count"],
        "erc_counted_count": erc_block["counted_count"],
        "affected_nets": sorted(affected_nets),
    }

    report = {
        "success": True,
        "schematic_path": schematic_path,
        "nets_filter": nets_filter,
        "unmatched_nets": unmatched_nets,
        "filter_matched": filter_matched,
        "clean": False,
        "summary": summary,
        "connectivity": {
            "baseline": {
                "available": baseline_available,
                "success": baseline_available,
                "error": baseline_error,
                "net_count": len(logical_nets) if baseline_available else 0,
                "pin_count": len(logical_pin_to_net) if baseline_available else 0,
            },
            "geometric": {
                "net_count": len(net_pins),
                "pin_count": len(pin_records),
            },
            "unconnected_pins": unconnected_pins,
            "unconnected_nets": unconnected_nets,
            "multi_connections": multi_connections,
            "shorts": multi_connections,
            "dangling_wire_ends": dangling_wire_ends,
            "missing_junctions": missing_junctions,
            "extra_junctions": extra_junctions,
        },
        "label_issues": label_issues,
        "metrics": metrics,
        "erc": erc_block,
        "render": {"rendered": False, "output_path": None, "reason": None},
    }
    return _finalize_wiring_report(report)


def _full_export_to_raw(exported: dict[str, Any]) -> dict[str, Any]:
    """Convert a KiCad exported netlist into the parser's ``{"nets": ...}`` shape."""
    nets: dict[str, list[dict[str, str]]] = {}
    for raw_net in exported.get("nets", []) or []:
        name = str(raw_net.get("name", ""))
        members = []
        for node in raw_net.get("nodes", []) or []:
            ref = str(node.get("ref", ""))
            pin = str(node.get("pin", ""))
            if ref and pin:
                members.append({"component": ref, "pin": pin})
        if name and members:
            nets[name] = members
    return {"nets": nets}


def _global_pin_counts(raw: dict[str, Any] | None) -> dict[str, int]:
    counts: dict[str, int] = {}
    if not isinstance(raw, dict):
        return counts
    for raw_name, members in (raw.get("nets") or {}).items():
        canon = _canonical_net(raw_name)
        if not canon:
            continue
        counts[canon] = counts.get(canon, 0) + len(members or [])
    return counts


def _erc_sheet_target(sheet_value: str, hierarchy: SchematicHierarchy) -> str:
    value = str(sheet_value or "/").strip()
    root = hierarchy.sheets[0]
    if value in ("", "/", root.sheet_path, "/" + root.sheet_file, root.sheet_file):
        return root.sheet_path
    for entry in hierarchy.sheets:
        if value in (
            entry.sheet_path,
            "/" + entry.sheet_file,
            entry.sheet_file,
            "/" + entry.sheet_symbol_uuid if entry.sheet_symbol_uuid else "",
        ):
            return entry.sheet_path
    # KiCad may emit an instance path using only the sheet UUID chain; match
    # the trailing UUID chain against our stable sheet_path.
    tail = value.strip("/")
    for entry in hierarchy.sheets:
        if tail and (tail == entry.sheet_path.strip("/") or entry.sheet_path.endswith("/" + tail)):
            return entry.sheet_path
    return root.sheet_path


def _erc_subset_for_sheet(
    erc_root: dict[str, Any], hierarchy: SchematicHierarchy, sheet_path: str
) -> dict[str, Any]:
    if not isinstance(erc_root, dict) or not erc_root.get("success"):
        return (
            dict(erc_root)
            if isinstance(erc_root, dict)
            else {
                "success": False,
                "error": "ERC unavailable",
            }
        )
    filtered = [
        violation
        for violation in erc_root.get("violations", []) or []
        if _erc_sheet_target(str(violation.get("sheet") or "/"), hierarchy) == sheet_path
    ]
    subset = dict(erc_root)
    subset["violations"] = filtered
    return subset


def _hierarchy_cross_sheet_issues(
    hierarchy: SchematicHierarchy,
    raw_trees: dict[str, list],
    full_raw: dict[str, Any] | None,
    hierarchy_issues: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compare full logical hierarchy connectivity with actual sheet links."""
    unconnected: list[dict[str, Any]] = []
    extras: list[dict[str, Any]] = []

    def _issue_as_unconnected(issue: dict[str, Any]) -> dict[str, Any]:
        related = issue.get("parent_sheet_path") or issue.get("child_sheet_path")
        related_file = issue.get("parent_sheet_file") or issue.get("child_sheet_file")
        return {
            "rule": "cross_sheet_unconnected",
            "type": "cross_sheet_unconnected",
            "kind": str(issue.get("rule") or ""),
            "sheet_path": issue.get("sheet_path"),
            "sheet_file": issue.get("sheet_file"),
            "sheet_paths": [issue.get("sheet_path")] if issue.get("sheet_path") else [],
            "related_sheet_path": related,
            "related_sheet_file": related_file,
            "net": issue.get("text"),
            "text": issue.get("text"),
            "x_mm": issue.get("x_mm"),
            "y_mm": issue.get("y_mm"),
            "message": issue.get("message"),
        }

    for issue in hierarchy_issues:
        unconnected.append(_issue_as_unconnected(issue))

    if len(hierarchy.sheets) <= 1:
        return unconnected, extras

    # Build real hierarchical connectivity: per-sheet geometry union-find plus
    # global-label same-name links and hierarchical-label <-> parent sheet-pin
    # links. Local labels are never joined across sheets.
    gparent: dict[Any, Any] = {}

    def gfind(token: Any) -> Any:
        if token not in gparent:
            gparent[token] = token
            return token
        root = token
        while gparent[root] != root:
            root = gparent[root]
        while gparent[token] != root:
            gparent[token], token = root, gparent[token]
        return root

    def gunion(a: Any, b: Any) -> None:
        ra, rb = gfind(a), gfind(b)
        if ra != rb:
            gparent[ra] = rb

    sheet_state: dict[str, dict[str, Any]] = {}
    records: list[dict[str, Any]] = []
    # Global labels and equal-value power symbols share one KiCad global net
    # namespace (a global label "VCC" connects to a power symbol "VCC").
    global_tokens: dict[str, list[Any]] = {}
    hier_label_tokens: dict[str, dict[str, list[Any]]] = {}
    parent_pin_tokens: dict[str, dict[tuple[str, str], Any]] = {}

    for entry in hierarchy.sheets:
        ctx, err = _load_context(entry.abs_path)
        if err is not None or ctx is None:
            continue
        units = sorted(
            ctx["units"] + _sheet_symbol_units(ctx.get("sheet_symbols") or []),
            key=lambda u: u.key,
        )
        uf, _pin_to_net, _net_pins, _power_nets, _named = _build_wiring_connectivity(
            units, ctx["drawing"]
        )
        state = {"ctx": ctx, "units": units, "uf": uf}
        sheet_state[entry.sheet_path] = state

        def token_at(sheet_path: str, uf_obj: Any, x: float, y: float) -> Any:
            return (sheet_path, uf_obj.find(_pt(float(x), float(y))))

        for lbl in ctx.get("full_labels") or []:
            text = str(lbl.get("text") or "")
            if not text:
                continue
            tok = token_at(entry.sheet_path, uf, lbl.get("x", 0.0), lbl.get("y", 0.0))
            kind = str(lbl.get("kind") or "label")
            if kind == "global_label":
                global_tokens.setdefault(_canonical_net(text), []).append(tok)
            elif kind == "hierarchical_label":
                hier_label_tokens.setdefault(entry.sheet_path, {}).setdefault(text, []).append(tok)

        for unit in ctx["units"]:
            if unit.is_power and getattr(unit, "value", None):
                power_net = _canonical_net(str(unit.value))
                if unit.current_pins:
                    for pin in unit.current_pins:
                        global_tokens.setdefault(power_net, []).append(
                            token_at(entry.sheet_path, uf, pin["x"], pin["y"])
                        )
                else:
                    global_tokens.setdefault(power_net, []).append(
                        token_at(entry.sheet_path, uf, unit.x, unit.y)
                    )
            for pin in unit.current_pins:
                tok = token_at(entry.sheet_path, uf, pin["x"], pin["y"])
                records.append(
                    {
                        "sheet_path": entry.sheet_path,
                        "sheet_file": entry.sheet_file,
                        "ref": str(unit.ref),
                        "unit": unit.unit,
                        "pin": str(pin["number"]),
                        "x_mm": _round4(float(pin["x"])),
                        "y_mm": _round4(float(pin["y"])),
                        "token": tok,
                    }
                )
        pin_tokens: dict[tuple[str, str], Any] = {}
        for unit in units:
            if not unit.extra.get("is_sheet_symbol"):
                continue
            uuid = str(unit.extra.get("sheet_uuid") or "")
            for pin in unit.current_pins:
                name = str(pin.get("name") or pin.get("number") or "")
                tok = token_at(entry.sheet_path, uf, pin["x"], pin["y"])
                pin_tokens[(uuid, name)] = tok
        parent_pin_tokens[entry.sheet_path] = pin_tokens

    for tokens in global_tokens.values():
        if len(tokens) > 1:
            first = tokens[0]
            for tok in tokens[1:]:
                gunion(first, tok)

    for entry in hierarchy.sheets:
        if entry.is_root or not entry.parent_sheet_path:
            continue
        child_labels = hier_label_tokens.get(entry.sheet_path) or {}
        parent_pins = parent_pin_tokens.get(entry.parent_sheet_path) or {}
        symbol_uuid = str(entry.sheet_symbol_uuid or "")
        for name, tokens in child_labels.items():
            parent_tok = parent_pins.get((symbol_uuid, name))
            if parent_tok is None:
                continue
            for tok in tokens:
                gunion(tok, parent_tok)

    for rec in records:
        rec["global_root"] = gfind(rec["token"])

    logical_nets: dict[str, list[tuple[str, str]]] = {}
    member_nets: dict[tuple[str, str], set[str]] = {}
    if isinstance(full_raw, dict):
        for raw_name, members in sorted((full_raw.get("nets") or {}).items()):
            pairs: list[tuple[str, str]] = []
            for member in members or []:
                if not isinstance(member, dict):
                    continue
                ref = str(member.get("component") or "")
                pin = str(member.get("pin") or "")
                if ref and pin:
                    pairs.append((ref, pin))
            if pairs:
                logical_nets[str(raw_name)] = pairs
            for pair in pairs:
                member_nets.setdefault(pair, set()).add(str(raw_name))

    records_by_rp: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rec in records:
        records_by_rp.setdefault((rec["ref"], rec["pin"]), []).append(rec)

    # Logical net spans sheets but actual hierarchy links do not realize it.
    for raw_name, members in sorted(logical_nets.items()):
        if any(len(records_by_rp.get(pair, [])) > 1 for pair in members):
            # Reused child instances share refs/pins; the KiCad netlist export
            # cannot distinguish those instances by ref/pin alone.
            continue
        member_records: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        for pair in members:
            for rec in records_by_rp.get(pair, []):
                if id(rec) not in seen_ids:
                    seen_ids.add(id(rec))
                    member_records.append(rec)
        if not member_records:
            continue
        sheet_paths = sorted({rec["sheet_path"] for rec in member_records})
        if len(sheet_paths) <= 1:
            continue
        roots = {rec["global_root"] for rec in member_records}
        if len(roots) <= 1:
            continue
        by_root: dict[Any, list[dict[str, Any]]] = {}
        for rec in member_records:
            by_root.setdefault(rec["global_root"], []).append(rec)
        first = sorted(
            member_records,
            key=lambda r: (r["sheet_path"], r["ref"], r["pin"], r["unit"]),
        )[0]
        sheet_files = sorted({rec["sheet_file"] for rec in member_records})
        unconnected.append(
            {
                "rule": "cross_sheet_unconnected",
                "type": "cross_sheet_unconnected",
                "kind": "logical_net_not_realized",
                "net": raw_name,
                "canonical_net": _canonical_net(raw_name),
                "sheet_path": first["sheet_path"],
                "sheet_file": first["sheet_file"],
                "sheet_paths": sheet_paths,
                "sheet_files": sheet_files,
                "refs": sorted({rec["ref"] for rec in member_records}),
                "pins": [
                    {
                        "sheet_path": rec["sheet_path"],
                        "sheet_file": rec["sheet_file"],
                        "ref": rec["ref"],
                        "unit": rec["unit"],
                        "pin": rec["pin"],
                        "x_mm": rec["x_mm"],
                        "y_mm": rec["y_mm"],
                    }
                    for rec in sorted(
                        member_records,
                        key=lambda r: (r["sheet_path"], r["ref"], r["pin"], r["unit"]),
                    )
                ],
                "disconnected_group_count": len(by_root),
                "x_mm": first["x_mm"],
                "y_mm": first["y_mm"],
                "message": (
                    f"logical net {raw_name!r} spans {len(sheet_paths)} sheets but its "
                    f"pins form {len(by_root)} disconnected geometric/link groups"
                ),
            }
        )

    # Actual cross-sheet link joins pins whose logical netlist names differ.
    if logical_nets:
        root_groups: dict[Any, list[dict[str, Any]]] = {}
        for rec in records:
            root_groups.setdefault(rec["global_root"], []).append(rec)
        for _root, recs in sorted(root_groups.items(), key=lambda item: str(item[0])):
            sheet_paths = sorted({rec["sheet_path"] for rec in recs})
            if len(sheet_paths) <= 1:
                continue
            mapped: list[tuple[dict[str, Any], str]] = []
            ambiguous = False
            for rec in recs:
                candidates = member_nets.get((rec["ref"], rec["pin"]), set())
                if len(candidates) == 1:
                    mapped.append((rec, next(iter(candidates))))
                elif len(candidates) > 1:
                    ambiguous = True
            if ambiguous:
                continue
            names = sorted({name for _rec, name in mapped})
            if len(names) <= 1:
                continue
            first_rec = sorted(
                (rec for rec, _name in mapped),
                key=lambda r: (r["sheet_path"], r["ref"], r["pin"], r["unit"]),
            )[0]
            extras.append(
                {
                    "rule": "cross_sheet_extra_connection",
                    "type": "cross_sheet_extra_connection",
                    "kind": "logical_nets_short",
                    "nets": names,
                    "sheet_path": first_rec["sheet_path"],
                    "sheet_file": first_rec["sheet_file"],
                    "sheet_paths": sheet_paths,
                    "sheet_files": sorted({rec["sheet_file"] for rec in recs}),
                    "refs": sorted({rec["ref"] for rec in recs}),
                    "pins": [
                        {
                            "sheet_path": rec["sheet_path"],
                            "sheet_file": rec["sheet_file"],
                            "ref": rec["ref"],
                            "unit": rec["unit"],
                            "pin": rec["pin"],
                            "x_mm": rec["x_mm"],
                            "y_mm": rec["y_mm"],
                            "logical_net": name,
                        }
                        for rec, name in sorted(
                            mapped,
                            key=lambda pair: (
                                pair[0]["sheet_path"],
                                pair[0]["ref"],
                                pair[0]["pin"],
                                pair[0]["unit"],
                            ),
                        )
                    ],
                    "x_mm": first_rec["x_mm"],
                    "y_mm": first_rec["y_mm"],
                    "message": (
                        "actual global/hierarchical wiring joins pins from distinct logical "
                        f"nets {names} across sheets"
                    ),
                }
            )

    unconnected.sort(
        key=lambda item: (
            str(item.get("sheet_path") or ""),
            str(item.get("kind") or ""),
            str(item.get("net") or ""),
            str(item.get("message") or ""),
        )
    )
    extras.sort(
        key=lambda item: (
            str(item.get("sheet_path") or ""),
            str(item.get("kind") or ""),
            json.dumps(item.get("nets") or [], sort_keys=True),
            str(item.get("message") or ""),
        )
    )
    return unconnected, extras


def _hierarchy_review_metadata(
    hierarchy: SchematicHierarchy,
    reports_by_path: dict[str, dict[str, Any]],
    raw_trees: dict[str, list],
    full_raw: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Attach hierarchical-label/sheet-pin checks and return hierarchy metadata."""
    issues: list[dict[str, Any]] = []
    connections: list[dict[str, Any]] = []
    global_labels: dict[str, dict[str, Any]] = {}
    local_label_scopes: dict[str, list[dict[str, str]]] = {}

    for entry in hierarchy.sheets:
        tree = raw_trees.get(entry.sheet_path) or []
        labels = _extract_labels_full(tree)
        for lbl in labels:
            text = str(lbl.get("text") or "")
            if not text:
                continue
            if lbl.get("kind") == "global_label":
                bucket = global_labels.setdefault(
                    text,
                    {"text": text, "sheet_paths": [], "sheet_files": [], "count": 0},
                )
                if entry.sheet_path not in bucket["sheet_paths"]:
                    bucket["sheet_paths"].append(entry.sheet_path)
                    bucket["sheet_files"].append(entry.sheet_file)
                bucket["count"] += 1
            elif lbl.get("kind") == "label":
                scope = local_label_scopes.setdefault(text, [])
                if not any(s["sheet_path"] == entry.sheet_path for s in scope):
                    scope.append({"sheet_path": entry.sheet_path, "sheet_file": entry.sheet_file})

    for entry in hierarchy.sheets:
        if entry.is_root or not entry.parent_sheet_path:
            continue
        child_report = reports_by_path.get(entry.sheet_path)
        parent_report = reports_by_path.get(entry.parent_sheet_path)
        child_labels = [
            lbl
            for lbl in _extract_labels_full(raw_trees.get(entry.sheet_path) or [])
            if lbl.get("kind") == "hierarchical_label"
        ]
        parent_symbols = extract_sheet_symbols(raw_trees.get(entry.parent_sheet_path) or [])
        parent_symbol = next(
            (s for s in parent_symbols if str(s.get("uuid")) == str(entry.sheet_symbol_uuid)),
            None,
        )
        parent_pins = list(parent_symbol.get("pins", [])) if parent_symbol else []
        child_by_name: dict[str, dict[str, Any]] = {}
        for lbl in child_labels:
            child_by_name.setdefault(str(lbl.get("text") or ""), lbl)
        parent_by_name: dict[str, dict[str, Any]] = {}
        for pin in parent_pins:
            parent_by_name.setdefault(str(pin.get("name") or ""), pin)

        for name, lbl in sorted(child_by_name.items()):
            if not name:
                continue
            if name not in parent_by_name:
                issue = {
                    "rule": "hierarchical_label_missing_sheet_pin",
                    "type": "hierarchical_label_missing_sheet_pin",
                    "text": name,
                    "sheet_path": entry.sheet_path,
                    "sheet_file": entry.sheet_file,
                    "parent_sheet_path": entry.parent_sheet_path,
                    "parent_sheet_file": entry.parent_sheet_file,
                    "x_mm": _round4(float(lbl.get("x") or 0.0)),
                    "y_mm": _round4(float(lbl.get("y") or 0.0)),
                    "message": (
                        f"hierarchical label {name!r} on {entry.sheet_file} has no matching "
                        "sheet pin on the parent sheet symbol"
                    ),
                }
                issues.append(issue)
                if child_report is not None:
                    child_report.setdefault("label_issues", []).append(issue)
                    child_report.setdefault("hierarchy_issues", []).append(issue)
            else:
                pin = parent_by_name[name]
                connections.append(
                    {
                        "kind": "hierarchical_label",
                        "parent_sheet_path": entry.parent_sheet_path,
                        "parent_sheet_file": entry.parent_sheet_file,
                        "sheet_pin": name,
                        "child_sheet_path": entry.sheet_path,
                        "child_sheet_file": entry.sheet_file,
                        "hierarchical_label": name,
                        "matched": True,
                    }
                )
                label_shape = str(lbl.get("shape") or "")
                pin_shape = str(pin.get("shape") or "")
                if label_shape and pin_shape and label_shape != pin_shape:
                    issue = {
                        "rule": "hierarchical_label_shape_mismatch",
                        "type": "hierarchical_label_shape_mismatch",
                        "text": name,
                        "hierarchical_shape": label_shape,
                        "sheet_pin_shape": pin_shape,
                        "sheet_path": entry.sheet_path,
                        "sheet_file": entry.sheet_file,
                        "parent_sheet_path": entry.parent_sheet_path,
                        "parent_sheet_file": entry.parent_sheet_file,
                        "x_mm": _round4(float(lbl.get("x") or 0.0)),
                        "y_mm": _round4(float(lbl.get("y") or 0.0)),
                        "message": (
                            f"hierarchical label {name!r} shape {label_shape!r} differs from "
                            f"parent sheet pin shape {pin_shape!r}"
                        ),
                    }
                    issues.append(issue)
                    if child_report is not None:
                        child_report.setdefault("label_issues", []).append(issue)
                        child_report.setdefault("hierarchy_issues", []).append(issue)
        for name, pin in sorted(parent_by_name.items()):
            if not name:
                continue
            if name not in child_by_name:
                issue = {
                    "rule": "sheet_pin_missing_hierarchical_label",
                    "type": "sheet_pin_missing_hierarchical_label",
                    "text": name,
                    "sheet_pin": name,
                    "sheet_path": entry.parent_sheet_path,
                    "sheet_file": entry.parent_sheet_file,
                    "child_sheet_path": entry.sheet_path,
                    "child_sheet_file": entry.sheet_file,
                    "x_mm": _round4(float(pin.get("x") or 0.0)),
                    "y_mm": _round4(float(pin.get("y") or 0.0)),
                    "message": (
                        f"parent sheet pin {name!r} has no matching hierarchical label in "
                        f"{entry.sheet_file}"
                    ),
                }
                issues.append(issue)
                if parent_report is not None:
                    parent_report.setdefault("label_issues", []).append(issue)
                    parent_report.setdefault("hierarchy_issues", []).append(issue)

    for text, bucket in sorted(global_labels.items()):
        bucket["sheet_paths"].sort()
        bucket["sheet_files"].sort()
        bucket["cross_sheet"] = len(bucket["sheet_paths"]) > 1
        if bucket["cross_sheet"]:
            connections.append(
                {
                    "kind": "global_label",
                    "text": text,
                    "sheet_paths": list(bucket["sheet_paths"]),
                    "sheet_files": list(bucket["sheet_files"]),
                    "matched": True,
                }
            )

    cross_unconnected, cross_extra = _hierarchy_cross_sheet_issues(
        hierarchy, raw_trees, full_raw, issues
    )
    for _sheet_path, report in reports_by_path.items():
        sheet_path = report.get("sheet_path")
        sheet_file = report.get("sheet_file")
        touched_unconnected = [
            item
            for item in cross_unconnected
            if sheet_path in (item.get("sheet_paths") or [item.get("sheet_path")])
        ]
        touched_extra = [
            item
            for item in cross_extra
            if sheet_path in (item.get("sheet_paths") or [item.get("sheet_path")])
        ]
        report["cross_sheet_unconnected"] = touched_unconnected
        report["cross_sheet_extra_connections"] = touched_extra
        report["summary"]["cross_sheet_unconnected_count"] = len(touched_unconnected)
        report["summary"]["cross_sheet_extra_connection_count"] = len(touched_extra)
        report.setdefault("hierarchy_issues", [])
        if report["hierarchy_issues"]:
            report["label_issues"] = sorted(
                report.get("label_issues", []),
                key=lambda item: (
                    str(item.get("rule")),
                    float(item.get("x_mm") or 0.0),
                    float(item.get("y_mm") or 0.0),
                    str(item.get("text") or ""),
                ),
            )
            report["summary"]["label_issue_count"] = len(report["label_issues"])
            report["metrics"]["label_issue_count"] = len(report["label_issues"])
        if report.get("success"):
            _finalize_wiring_report(report)
            _tag_sheet_items(report, sheet_path, sheet_file)
        else:
            _tag_sheet_items(report, sheet_path, sheet_file)

    metadata = {
        "sheet_paths": hierarchy.sheet_paths(),
        "sheets": [entry.public_dict() for entry in hierarchy.sheets],
        "cycles": hierarchy.cycles,
        "hierarchical_connections": connections,
        "cross_sheet_connections": connections,
        "hierarchical_issues": issues,
        "global_labels": [global_labels[k] for k in sorted(global_labels)],
        "global_label_scope": {k: global_labels[k] for k in sorted(global_labels)},
        "local_label_scopes": {k: local_label_scopes[k] for k in sorted(local_label_scopes)},
        "local_label_semantics": "local labels connect only within their own sheet",
        "cross_sheet_unconnected": cross_unconnected,
        "cross_sheet_extra_connections": cross_extra,
    }
    return metadata, issues


def _wiring_entry_known_nets(entry: Any, baseline_raw: dict[str, Any] | None) -> set[str]:
    """Known canonical net names on one sheet for hierarchy-wide filter matching."""
    ctx, err = _load_context(entry.abs_path)
    if err is not None or ctx is None:
        return set()
    units = sorted(
        ctx["units"] + _sheet_symbol_units(ctx.get("sheet_symbols") or []),
        key=lambda u: u.key,
    )
    drawing = ctx["drawing"]
    _uf, pin_to_net, _net_pins, power_nets, _named = _build_wiring_connectivity(units, drawing)
    known: set[str] = set()
    known.update(_canonical_net(name) for name in pin_to_net.values())
    known.update(_canonical_net(str(lbl.get("text", ""))) for lbl in ctx.get("full_labels") or [])
    known.update(_canonical_net(name) for name in power_nets)
    if isinstance(baseline_raw, dict) and baseline_raw.get("nets"):
        _logical_pin, logical_nets = _baseline_logical_maps(baseline_raw, units)
        known.update(logical_nets)
    known.discard("")
    return known


def _wiring_aggregate_metrics(sheets: list[dict[str, Any]]) -> dict[str, Any]:
    sum_keys = (
        "estimated_wirelength_mm",
        "wire_count",
        "wire_detour_excess_mm",
        "long_wire_count",
        "wire_crossings",
        "edge_hugging_wire_count",
        "tight_channel_wire_count",
        "unaligned_stub_count",
        "label_issue_count",
        "label_overlap_count",
    )
    metrics: dict[str, Any] = {"sheet_count": len(sheets)}
    for key in sum_keys:
        total = sum(float(s.get("metrics", {}).get(key, 0) or 0) for s in sheets)
        metrics[key] = _round4(total) if isinstance(total, float) else total
    metrics["wire_detour_ratio_max"] = max(
        (float(s.get("metrics", {}).get("wire_detour_ratio_max", 0.0)) for s in sheets),
        default=0.0,
    )
    for key in (
        "long_wires",
        "wire_crossing_items",
        "edge_hugging_wires",
        "tight_channel_wires",
        "unaligned_stubs",
    ):
        metrics[key] = [item for s in sheets for item in s.get("metrics", {}).get(key, [])]
    counts: dict[str, int] = {}
    for sheet in sheets:
        for rule, count in (sheet.get("metrics", {}).get("label_issue_counts") or {}).items():
            counts[rule] = counts.get(rule, 0) + int(count)
    metrics["label_issue_counts"] = counts
    return metrics


def _merge_erc_blocks(sheets: list[dict[str, Any]]) -> dict[str, Any]:
    blocks = [s.get("erc", {}) for s in sheets]
    available = bool(blocks) and all(bool(b.get("available")) for b in blocks)
    success = bool(blocks) and all(bool(b.get("success")) for b in blocks)
    first_error = next((b.get("error") for b in blocks if b.get("error")), None)
    merged: dict[str, Any] = {
        "available": available,
        "success": success,
        "error": first_error,
        "violation_count": sum(int(b.get("violation_count", 0) or 0) for b in blocks),
        "error_count": sum(int(b.get("error_count", 0) or 0) for b in blocks),
        "warning_count": sum(int(b.get("warning_count", 0) or 0) for b in blocks),
        "exclusion_count": sum(int(b.get("exclusion_count", 0) or 0) for b in blocks),
        "counted_count": sum(int(b.get("counted_count", 0) or 0) for b in blocks),
        "violations": [v for b in blocks for v in (b.get("violations") or [])],
        "groups": [g for b in blocks for g in (b.get("groups") or [])],
        "by_net": {},
        "by_ref": {},
    }
    for b in blocks:
        for net, items in (b.get("by_net") or {}).items():
            merged["by_net"].setdefault(net, []).extend(items)
        for ref, items in (b.get("by_ref") or {}).items():
            merged["by_ref"].setdefault(ref, []).extend(items)
    return merged


def _wiring_aggregate_report(
    schematic_path: str,
    hierarchy: SchematicHierarchy,
    sheets: list[dict[str, Any]],
    hierarchy_meta: dict[str, Any],
    requested_paths: list[str] | None,
    unmatched_sheet_paths: list[str],
    sheet_filter_matched: bool,
    global_filter: dict[str, Any] | None = None,
) -> dict[str, Any]:
    def _selected_unique(field: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for sheet in sheets:
            for item in sheet.get(field) or []:
                key = json.dumps(item, sort_keys=True, default=str)
                if key not in seen:
                    seen.add(key)
                    out.append(item)
        return out

    selected_hierarchy_issues = _selected_unique("hierarchy_issues")
    selected_cross_unconnected = _selected_unique("cross_sheet_unconnected")
    selected_cross_extra = _selected_unique("cross_sheet_extra_connections")

    if len(sheets) == 1 and sheets[0].get("success"):
        report = dict(sheets[0])
        report.pop("_abs_path", None)
        report["sheets"] = [dict(sheets[0])]
    else:
        all_conn_keys = (
            "unconnected_pins",
            "unconnected_nets",
            "multi_connections",
            "shorts",
            "dangling_wire_ends",
            "missing_junctions",
            "extra_junctions",
        )
        connectivity: dict[str, Any] = {
            "baseline": {
                "available": bool(sheets)
                and all(
                    s.get("connectivity", {}).get("baseline", {}).get("available") for s in sheets
                ),
                "success": bool(sheets)
                and all(
                    s.get("connectivity", {}).get("baseline", {}).get("success") for s in sheets
                ),
                "error": next(
                    (
                        s.get("connectivity", {}).get("baseline", {}).get("error")
                        for s in sheets
                        if s.get("connectivity", {}).get("baseline", {}).get("error")
                    ),
                    None,
                ),
                "net_count": sum(
                    int(s.get("connectivity", {}).get("baseline", {}).get("net_count", 0))
                    for s in sheets
                ),
                "pin_count": sum(
                    int(s.get("connectivity", {}).get("baseline", {}).get("pin_count", 0))
                    for s in sheets
                ),
            },
            "geometric": {
                "net_count": sum(
                    int(s.get("connectivity", {}).get("geometric", {}).get("net_count", 0))
                    for s in sheets
                ),
                "pin_count": sum(
                    int(s.get("connectivity", {}).get("geometric", {}).get("pin_count", 0))
                    for s in sheets
                ),
            },
        }
        for key in all_conn_keys:
            connectivity[key] = [
                item for s in sheets for item in (s.get("connectivity", {}).get(key) or [])
            ]
        connectivity["shorts"] = connectivity["multi_connections"]
        all_labels = [item for s in sheets for item in (s.get("label_issues") or [])]
        metrics = _wiring_aggregate_metrics(sheets)
        erc = _merge_erc_blocks(sheets)
        if global_filter is not None:
            unmatched_nets = list(global_filter.get("unmatched_nets") or [])
            nets_filter_value = global_filter.get("nets_filter")
            nets_filter_matched = bool(global_filter.get("filter_matched", True))
        else:
            unmatched_nets = sorted(
                {name for s in sheets for name in (s.get("unmatched_nets") or [])}
            )
            nets_filter_values = [
                s.get("nets_filter") for s in sheets if s.get("nets_filter") is not None
            ]
            nets_filter_value = nets_filter_values[0] if nets_filter_values else None
            nets_filter_matched = bool(all(s.get("filter_matched", True) for s in sheets))
        filter_matched = bool(sheet_filter_matched and nets_filter_matched)
        clean = bool(filter_matched and bool(sheets) and all(s.get("clean") for s in sheets))
        summary_keys = (
            "unconnected_pin_count",
            "unconnected_net_count",
            "short_count",
            "dangling_wire_end_count",
            "missing_junction_count",
            "extra_junction_count",
            "label_issue_count",
            "long_wire_count",
            "wire_crossing_count",
            "edge_hugging_wire_count",
            "tight_channel_wire_count",
            "unaligned_stub_count",
            "erc_error_count",
            "erc_warning_count",
            "erc_counted_count",
        )
        summary: dict[str, Any] = {
            "clean": clean,
            "filter_matched": filter_matched,
            "sheet_count": len(sheets),
            "clean_sheet_count": sum(1 for s in sheets if s.get("clean")),
            "baseline_available": bool(sheets)
            and all(s.get("summary", {}).get("baseline_available") for s in sheets),
            "erc_available": bool(sheets)
            and all(s.get("summary", {}).get("erc_available") for s in sheets),
        }
        for key in summary_keys:
            summary[key] = sum(int(s.get("summary", {}).get(key, 0) or 0) for s in sheets)
        affected = sorted(
            {net for s in sheets for net in (s.get("summary", {}).get("affected_nets") or [])}
        )
        summary["affected_nets"] = affected
        summary["cross_sheet_unconnected_count"] = len(selected_cross_unconnected)
        summary["cross_sheet_extra_connection_count"] = len(selected_cross_extra)
        report = {
            "success": True,
            "schematic_path": schematic_path,
            "root_schematic_path": hierarchy.root_path,
            "nets_filter": nets_filter_value,
            "unmatched_nets": unmatched_nets,
            "sheet_paths_filter": requested_paths,
            "unmatched_sheet_paths": unmatched_sheet_paths,
            "filter_matched": filter_matched,
            "clean": clean,
            "summary": summary,
            "connectivity": connectivity,
            "label_issues": all_labels,
            "hierarchy_issues": selected_hierarchy_issues,
            "cross_sheet_unconnected": selected_cross_unconnected,
            "cross_sheet_extra_connections": selected_cross_extra,
            "metrics": metrics,
            "erc": erc,
            "render": {"rendered": False, "output_path": None, "reason": None},
        }
    report["schematic_path"] = schematic_path
    if global_filter is not None:
        report["nets_filter"] = global_filter.get("nets_filter")
        report["unmatched_nets"] = list(global_filter.get("unmatched_nets") or [])
        report["filter_matched"] = bool(
            sheet_filter_matched and global_filter.get("filter_matched", True)
        )
        if not report["filter_matched"]:
            report["clean"] = False
            if isinstance(report.get("summary"), dict):
                report["summary"]["clean"] = False
                report["summary"]["filter_matched"] = False
    report["sheet_paths_filter"] = requested_paths
    report["unmatched_sheet_paths"] = unmatched_sheet_paths
    report["sheet_paths"] = [entry.sheet_path for entry in hierarchy.sheets]
    report["sheet_files"] = [entry.sheet_file for entry in hierarchy.sheets]
    report["hierarchy_sheet_count"] = len(hierarchy.sheets)
    report["hierarchy_cycles"] = hierarchy.cycles
    report["hierarchy"] = hierarchy_meta
    report["hierarchical_issues"] = hierarchy_meta["hierarchical_issues"]
    report["hierarchy_issues"] = selected_hierarchy_issues
    report["cross_sheet_unconnected"] = selected_cross_unconnected
    report["cross_sheet_extra_connections"] = selected_cross_extra
    if isinstance(report.get("summary"), dict):
        report["summary"]["cross_sheet_unconnected_count"] = len(selected_cross_unconnected)
        report["summary"]["cross_sheet_extra_connection_count"] = len(selected_cross_extra)
    report["hierarchical_connections"] = hierarchy_meta["hierarchical_connections"]
    report["global_labels"] = hierarchy_meta["global_labels"]
    report.pop("_abs_path", None)
    report["sheets"] = sheets
    report["sheet_path"] = hierarchy.sheets[0].sheet_path
    report["sheet_file"] = hierarchy.sheets[0].sheet_file
    return _finalize_wiring_aggregate(report, sheets)


async def _wiring_review(
    schematic_path: str,
    nets: list[str] | None,
    sheet_paths: list[str] | None = None,
    sheet_path: str | None = None,
) -> dict[str, Any]:
    if nets is not None:
        if not isinstance(nets, list) or any(
            not isinstance(name, str) or not name.strip() for name in nets
        ):
            return _failure("nets must be a list of non-empty net names", "invalid_argument")
    error = _validate_path(schematic_path)
    if error:
        return _failure(error, "invalid_argument")
    requested_paths: list[str] | None = None
    if sheet_paths is not None or sheet_path is not None:
        raw_paths: list[Any] = []
        if sheet_path is not None:
            if not isinstance(sheet_path, str) or not sheet_path.strip():
                return _failure("sheet_path must be a non-empty string", "invalid_argument")
            raw_paths.append(sheet_path)
        if sheet_paths is not None:
            if not isinstance(sheet_paths, list) or any(
                not isinstance(name, str) or not name.strip() for name in sheet_paths
            ):
                return _failure(
                    "sheet_paths must be a list of non-empty sheet paths", "invalid_argument"
                )
            raw_paths.extend(sheet_paths)
        requested_paths = _dedupe(raw_paths)
    try:
        hierarchy = enumerate_schematic_hierarchy(schematic_path)
    except FileNotFoundError as exc:
        return _failure(str(exc), "schematic_not_found")
    except Exception as exc:  # noqa: BLE001
        return _failure(f"Failed to read schematic hierarchy: {exc}", "invalid_argument")
    for entry in hierarchy.sheets:
        if not entry.readable:
            return _failure(
                f"Failed to read schematic sheet {entry.sheet_path}: {entry.error}",
                "schematic_not_found",
            )
    known_paths = {entry.sheet_path for entry in hierarchy.sheets}
    selected_entries = hierarchy.sheets
    unmatched_sheet_paths: list[str] = []
    sheet_filter_matched = True
    if requested_paths is not None:
        matched = [p for p in requested_paths if p in known_paths]
        unmatched_sheet_paths = [p for p in requested_paths if p not in known_paths]
        sheet_filter_matched = bool(matched)
        selected_entries = [entry for entry in hierarchy.sheets if entry.sheet_path in matched]

    raw_trees = {entry.sheet_path: parse_raw_tree(entry.abs_path) for entry in hierarchy.sheets}

    # Single-sheet path keeps the original single call shape for existing tests.
    if len(selected_entries) == 1 and not requested_paths:
        entry = selected_entries[0]
        report = await _wiring_review_sheet(entry.abs_path, nets)
        if not report.get("success"):
            return report
        report["sheet_path"] = entry.sheet_path
        report["sheet_file"] = entry.sheet_file
        report["sheet_name"] = entry.sheet_name
        report["is_root"] = entry.is_root
        report["parent_sheet_path"] = entry.parent_sheet_path
        report["parent_sheet_file"] = entry.parent_sheet_file
        report["sheet_symbol_uuid"] = entry.sheet_symbol_uuid
        report["hierarchy_issues"] = []
        report["_abs_path"] = entry.abs_path
        _tag_sheet_items(report, entry.sheet_path, entry.sheet_file)
        meta, _issues = _hierarchy_review_metadata(
            hierarchy, {entry.sheet_path: report}, raw_trees, full_raw=None
        )
        return _wiring_aggregate_report(
            schematic_path,
            hierarchy,
            [report],
            meta,
            requested_paths,
            unmatched_sheet_paths,
            sheet_filter_matched,
        )

    # Multi-page: one shared logical baseline + one root ERC pass distributed by sheet.
    full_raw: dict[str, Any] | None = None
    try:
        exported = await asyncio.to_thread(export_kicad_netlist, hierarchy.root_path)
        full_raw = _full_export_to_raw(exported)
    except Exception:  # noqa: BLE001 - fall back to per-sheet extract_netlist
        full_raw = None
    global_counts = _global_pin_counts(full_raw)
    try:
        erc_root = await erc_tools.run_erc_impl(hierarchy.root_path, severity="all")
    except Exception as exc:  # noqa: BLE001
        erc_root = {"success": False, "error": f"ERC failed: {exc}"}

    # Resolve the nets filter once across the selected hierarchy scope so a
    # net present on only one sheet is not reported unmatched on other sheets.
    resolved_net_filter: dict[str, Any] = {
        "active": False,
        "matched_input": [],
        "unmatched_nets": [],
        "selected_canon": set(),
    }
    if nets:
        known_global: set[str] = set()
        for entry in selected_entries:
            known_global.update(_wiring_entry_known_nets(entry, full_raw))
        matched_input: list[str] = []
        unmatched_nets: list[str] = []
        for raw_name in _dedupe(list(nets)):
            canon = _canonical_net(raw_name)
            if canon and (canon in known_global or raw_name in known_global):
                matched_input.append(raw_name)
            else:
                unmatched_nets.append(raw_name)
        resolved_net_filter = {
            "active": True,
            "matched_input": matched_input,
            "unmatched_nets": unmatched_nets,
            "selected_canon": {_canonical_net(name) for name in matched_input},
        }
    global_filter = {
        "filter_matched": bool(
            not resolved_net_filter["active"] or resolved_net_filter["matched_input"]
        ),
        "matched_input": list(resolved_net_filter["matched_input"]),
        "unmatched_nets": list(resolved_net_filter["unmatched_nets"]),
        "nets_filter": (
            list(resolved_net_filter["matched_input"]) if resolved_net_filter["active"] else None
        ),
    }

    sheet_reports: list[dict[str, Any]] = []
    for entry in selected_entries:
        subset_erc = _erc_subset_for_sheet(erc_root, hierarchy, entry.sheet_path)
        report = await _wiring_review_sheet(
            entry.abs_path,
            nets,
            baseline_raw_override=full_raw,
            global_net_pin_counts=global_counts,
            erc_raw_override=subset_erc,
            resolved_net_filter=resolved_net_filter,
        )
        if not report.get("success"):
            return report
        report["sheet_path"] = entry.sheet_path
        report["sheet_file"] = entry.sheet_file
        report["sheet_name"] = entry.sheet_name
        report["is_root"] = entry.is_root
        report["parent_sheet_path"] = entry.parent_sheet_path
        report["parent_sheet_file"] = entry.parent_sheet_file
        report["sheet_symbol_uuid"] = entry.sheet_symbol_uuid
        report["hierarchy_issues"] = []
        report["_abs_path"] = entry.abs_path
        _tag_sheet_items(report, entry.sheet_path, entry.sheet_file)
        sheet_reports.append(report)

    reports_by_path = {s["sheet_path"]: s for s in sheet_reports}
    # Need parent reports for cross-sheet issues even if filtered out.
    all_reports_by_path = dict(reports_by_path)
    meta, _issues = _hierarchy_review_metadata(
        hierarchy, all_reports_by_path, raw_trees, full_raw=full_raw
    )
    return _wiring_aggregate_report(
        schematic_path,
        hierarchy,
        sheet_reports,
        meta,
        requested_paths,
        unmatched_sheet_paths,
        sheet_filter_matched,
        global_filter,
    )


# ---------------------------------------------------------------------------
# Overlay rendering (matplotlib Agg)
# ---------------------------------------------------------------------------


def _draw_schematic_base(
    ax: Any,
    schematic_path: str,
    ctx: dict[str, Any],
    title: str,
) -> None:
    _, width, height, _ = _parse_paper_size(schematic_path)
    ax.set_xlim(0.0, width)
    ax.set_ylim(height, 0.0)
    ax.set_aspect("equal")
    ax.set_facecolor("#FAFAF7")
    ax.add_patch(
        mpatches.Rectangle(
            (0.0, 0.0), width, height, fill=False, edgecolor="#222222", linewidth=1.2
        )
    )
    usable = ctx["usable_area"]
    ax.add_patch(
        mpatches.Rectangle(
            (usable["min_x"], usable["min_y"]),
            max(0.0, usable["max_x"] - usable["min_x"]),
            max(0.0, usable["max_y"] - usable["min_y"]),
            fill=False,
            edgecolor="#9E9E9E",
            linewidth=0.7,
            linestyle=(0, (4, 3)),
        )
    )
    title_block = ctx["title_block"]
    ax.add_patch(
        mpatches.Rectangle(
            (title_block["min_x"], title_block["min_y"]),
            max(0.0, title_block["max_x"] - title_block["min_x"]),
            max(0.0, title_block["max_y"] - title_block["min_y"]),
            fill=False,
            edgecolor="#757575",
            linewidth=0.8,
        )
    )
    drawing = ctx["drawing"]
    for x1, y1, x2, y2 in drawing.get("wires", []):
        ax.plot([x1, x2], [y1, y2], color="#37474F", linewidth=1.1, zorder=3)
    for x, y in drawing.get("junctions", []):
        ax.plot([x], [y], marker="o", markersize=4.0, color="#212121", zorder=4)
    for x, y in drawing.get("no_connects", []):
        ax.plot(
            [x - 0.6, x + 0.6],
            [y - 0.6, y + 0.6],
            color="#455A64",
            linewidth=1.0,
            zorder=4,
        )
        ax.plot(
            [x - 0.6, x + 0.6],
            [y + 0.6, y - 0.6],
            color="#455A64",
            linewidth=1.0,
            zorder=4,
        )
    units = ctx["units"]
    for unit in sorted(units, key=lambda u: u.key):
        box = _current_bbox(unit)
        ax.add_patch(
            mpatches.Rectangle(
                (box.min_x, box.min_y),
                max(box.width, 0.01),
                max(box.height, 0.01),
                fill=False,
                edgecolor="#607D8B",
                linewidth=0.9,
                zorder=5,
            )
        )
        for pin in unit.current_pins:
            ax.plot(
                [float(pin["x"])],
                [float(pin["y"])],
                marker="o",
                markersize=1.8,
                color="#1565C0",
                linestyle="none",
                zorder=6,
            )
        label = unit.ref if unit.unit == 1 else f"{unit.ref}.{unit.unit}"
        ax.text(
            unit.x,
            unit.y,
            label,
            fontsize=5.5,
            ha="center",
            va="center",
            color="#263238",
            zorder=7,
        )
    for lbl in ctx["full_labels"]:
        x, y = float(lbl["x"]), float(lbl["y"])
        ax.plot([x], [y], marker="s", markersize=2.5, color="#8E24AA", zorder=6)
        ax.text(
            x + 0.7,
            y - 0.7,
            str(lbl.get("text", "")),
            fontsize=5.5,
            color="#6A1B9A",
            zorder=7,
        )
    ax.text(
        3.0,
        height - 3.0,
        title,
        fontsize=6.5,
        ha="left",
        va="bottom",
        color="#111111",
        zorder=20,
    )


def _new_schematic_figure(schematic_path: str) -> tuple[Any, Any]:
    _, width, height, _ = _parse_paper_size(schematic_path)
    fig, ax = plt.subplots(figsize=(10.0, max(4.0, 10.0 * height / max(width, 1.0))))
    return fig, ax


@render_locked
def _render_placement_image(schematic_path: str, report: dict[str, Any]) -> bytes:
    """Render the placement review overlay as PNG bytes (read-only)."""
    ctx, err = _load_context(schematic_path)
    if err is not None or ctx is None:
        raise RuntimeError(err.get("error") if err else "Cannot read schematic for render")
    fig, ax = _new_schematic_figure(schematic_path)
    try:
        counts = report.get("summary", {})
        legend = (
            f"Placement review  clean={report.get('clean')}  "
            f"violations={counts.get('violation_count', 0)}  "
            f"alignment={counts.get('alignment_violations', 0)}  "
            f"ungrouped={counts.get('ungrouped_count', 0)}  "
            f"isolated={counts.get('isolated_count', 0)}   "
            "red=hard  amber=ungrouped  orange=unplaced  cyan=isolated  blue=baseline"
        )
        _draw_schematic_base(ax, schematic_path, ctx, legend)
        colors = _PLACEMENT_COLORS
        boxes = {u.key: _current_bbox(u) for u in ctx["units"]}
        by_ref: dict[str, list[Any]] = {}
        for unit in ctx["units"]:
            by_ref.setdefault(unit.ref, []).append(unit)

        group_colors = {
            entry["group"]: _GROUP_PALETTE[idx % len(_GROUP_PALETTE)]
            for idx, entry in enumerate(report.get("metrics", {}).get("groups", []))
        }
        for entry in report.get("metrics", {}).get("groups", []):
            box = entry.get("bbox") or {}
            color = group_colors.get(entry["group"], colors["group"])
            if {"min_x", "min_y", "max_x", "max_y"} <= set(box):
                ax.add_patch(
                    mpatches.Rectangle(
                        (box["min_x"], box["min_y"]),
                        max(box["max_x"] - box["min_x"], 0.01),
                        max(box["max_y"] - box["min_y"], 0.01),
                        fill=False,
                        edgecolor=color,
                        linewidth=1.2,
                        linestyle=(0, (5, 3)),
                        zorder=8,
                    )
                )
                ax.text(
                    box["min_x"],
                    box["min_y"] - 1.0,
                    entry["group"],
                    fontsize=5.5,
                    color=color,
                    zorder=9,
                )
        usable = ctx["usable_area"]
        for baseline in report.get("metrics", {}).get("alignment_baselines", []):
            coordinate = float(baseline["coordinate_mm"])
            if baseline["axis"] == "row":
                ax.plot(
                    [usable["min_x"], usable["max_x"]],
                    [coordinate, coordinate],
                    color=colors["baseline"],
                    linewidth=0.5,
                    linestyle=(0, (2, 4)),
                    alpha=0.55,
                    zorder=1,
                )
            else:
                ax.plot(
                    [coordinate, coordinate],
                    [usable["min_y"], usable["max_y"]],
                    color=colors["baseline"],
                    linewidth=0.5,
                    linestyle=(0, (2, 4)),
                    alpha=0.55,
                    zorder=1,
                )

        def _mark(x: float, y: float, color: str, shape: str = "o") -> None:
            ax.plot(
                [x],
                [y],
                marker=shape,
                markersize=5.0,
                markerfacecolor="none",
                markeredgecolor=color,
                markeredgewidth=1.2,
                linestyle="none",
                zorder=15,
            )

        for violation in report.get("violations", []):
            x = violation.get("x_mm")
            y = violation.get("y_mm")
            if not (isinstance(x, (int, float)) and isinstance(y, (int, float))):
                refs = violation.get("refs") or (
                    [violation.get("ref")] if violation.get("ref") else []
                )
                found = [by_ref[r] for r in refs if r in by_ref]
                if found:
                    box = boxes[found[0][0].key]
                    x, y = _bbox_center(box)
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                _mark(float(x), float(y), colors["hard"], "X")
                ax.text(
                    float(x) + 0.8,
                    float(y) + 0.8,
                    str(violation.get("rule")),
                    fontsize=4.8,
                    color=colors["hard"],
                    zorder=16,
                )
        for entry in report.get("ungrouped", []):
            box = entry.get("bbox") or {}
            if {"min_x", "min_y", "max_x", "max_y"} <= set(box):
                ax.add_patch(
                    mpatches.Rectangle(
                        (box["min_x"], box["min_y"]),
                        max(box["max_x"] - box["min_x"], 0.01),
                        max(box["max_y"] - box["min_y"], 0.01),
                        fill=False,
                        edgecolor=colors["ungrouped"],
                        linewidth=1.4,
                        zorder=12,
                    )
                )
        for entry in report.get("unplaced", []):
            _mark(float(entry["x_mm"]), float(entry["y_mm"]), colors["unplaced"], "s")
        for entry in report.get("metrics", {}).get("isolated_symbols", []):
            _mark(float(entry["x_mm"]), float(entry["y_mm"]), colors["isolated"], "D")
        for entry in report.get("metrics", {}).get("alignment_deviations", []):
            _mark(float(entry["x_mm"]), float(entry["y_mm"]), colors["baseline"], "|")
        for entry in report.get("metrics", {}).get("orientation_inconsistencies", []):
            _mark(float(entry["x_mm"]), float(entry["y_mm"]), colors["unplaced"], "^")
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=130)
        return buf.getvalue()
    finally:
        plt.close(fig)


def _draw_wire_highlight(ax: Any, wire: dict[str, Any], color: str, width: float = 2.0) -> None:
    ax.plot(
        [wire["x1_mm"], wire["x2_mm"]],
        [wire["y1_mm"], wire["y2_mm"]],
        color=color,
        linewidth=width,
        alpha=0.85,
        zorder=10,
        solid_capstyle="round",
    )


@render_locked
def _render_wiring_image(schematic_path: str, report: dict[str, Any]) -> bytes:
    """Render the wiring review overlay as PNG bytes (read-only)."""
    ctx, err = _load_context(schematic_path)
    if err is not None or ctx is None:
        raise RuntimeError(err.get("error") if err else "Cannot read schematic for render")
    fig, ax = _new_schematic_figure(schematic_path)
    try:
        summary = report.get("summary", {})
        legend = (
            f"Wiring review  clean={report.get('clean')}  "
            f"unconnected={summary.get('unconnected_pin_count', 0)}/"
            f"{summary.get('unconnected_net_count', 0)}  "
            f"labels={summary.get('label_issue_count', 0)}  "
            f"erc={summary.get('erc_counted_count', 0)}   "
            "red=unconnected  magenta=dangling  amber=label  purple=edge  cyan=channel"
        )
        _draw_schematic_base(ax, schematic_path, ctx, legend)
        colors = _WIRING_COLORS

        def _mark(x: Any, y: Any, color: str, shape: str = "o", size: float = 5.0) -> None:
            if not (isinstance(x, (int, float)) and isinstance(y, (int, float))):
                return
            ax.plot(
                [float(x)],
                [float(y)],
                marker=shape,
                markersize=size,
                markerfacecolor="none",
                markeredgecolor=color,
                markeredgewidth=1.2,
                linestyle="none",
                zorder=15,
            )

        conn = report.get("connectivity", {})
        for item in conn.get("unconnected_pins", []):
            _mark(item.get("x_mm"), item.get("y_mm"), colors["unconnected"], "o", 6.0)
        for item in conn.get("unconnected_nets", []):
            for cluster in item.get("clusters", []):
                for pin in cluster.get("pins", []):
                    _mark(pin.get("x_mm"), pin.get("y_mm"), colors["unconnected"], "o", 4.5)
        for item in conn.get("multi_connections", []):
            for pin in item.get("pins", []):
                _mark(pin.get("x_mm"), pin.get("y_mm"), "#D81B60", "s", 5.0)
        for item in conn.get("dangling_wire_ends", []):
            _mark(item.get("x_mm"), item.get("y_mm"), colors["dangling"], "X", 6.0)
        for item in conn.get("missing_junctions", []):
            _mark(item.get("x_mm"), item.get("y_mm"), colors["junction"], "D", 6.0)
        for item in conn.get("extra_junctions", []):
            _mark(item.get("x_mm"), item.get("y_mm"), "#757575", "x", 5.0)
        for issue in report.get("label_issues", []):
            _mark(issue.get("x_mm"), issue.get("y_mm"), colors["label"], "^", 5.5)
            for loc in issue.get("locations", []) or []:
                _mark(loc.get("x_mm"), loc.get("y_mm"), colors["label"], "^", 4.0)
        metrics = report.get("metrics", {})
        for item in metrics.get("long_wires", []):
            for wire in item.get("wires", []):
                _draw_wire_highlight(ax, wire, "#FB8C00", 2.2)
        for item in metrics.get("wire_crossing_items", []):
            _mark(item.get("x_mm"), item.get("y_mm"), colors["unconnected"], "x", 5.0)
            for wire in item.get("wires", []):
                _draw_wire_highlight(ax, wire, colors["unconnected"], 1.3)
        for item in metrics.get("edge_hugging_wires", []):
            _draw_wire_highlight(ax, item["wire"], "#8E24AA", 2.0)
        for item in metrics.get("tight_channel_wires", []):
            _draw_wire_highlight(ax, item["wire"], colors["hotspot"], 2.0)
        for item in metrics.get("unaligned_stubs", []):
            _draw_wire_highlight(ax, item["wire"], "#FFB300", 2.0)
            _mark(item.get("x_mm"), item.get("y_mm"), "#FFB300", "o", 4.5)
        erc = report.get("erc", {})
        for violation in erc.get("violations", []):
            color = "#FF3B30" if violation.get("severity") == "error" else "#FFB300"
            for item in violation.get("items", []) or []:
                _mark(item.get("x"), item.get("y"), color, "o", 4.5)
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=130)
        return buf.getvalue()
    finally:
        plt.close(fig)


# ---------------------------------------------------------------------------
# MCP tool registration
# ---------------------------------------------------------------------------


def register_schematic_review_tools(mcp: FastMCP, *, include_wiring: bool = True) -> None:
    """Register read-only schematic review tools.

    ``schematic_review_wiring`` hard-depends on kicad-cli (logical netlist
    baseline + ERC), so the plugin profile registers only the file-only
    placement review and the full profile includes both.
    """

    @mcp.tool()
    async def schematic_review_placement(
        schematic_path: str,
        groups: list[str] | None = None,
        min_clearance_mm: float = DEFAULT_MIN_CLEARANCE_MM,
        include_image: bool = False,
        output_dir: str | None = None,
        sheet_paths: list[str] | None = None,
        sheet_path: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any] | tuple[str, Image]:
        """Read-only schematic placement review report with readability metrics and overlay.

        Strictly read-only: no ``.kicad_sch`` bytes, mtime or backups are
        touched, no lock is acquired and no apply tool is called.  Recursively
        enumerates the root and every reachable child sheet (cycle-safe) and
        reviews each sheet independently with stable ``sheet_path``
        (``/<root_uuid>/<sheet_uuid>...``) and relative ``sheet_file``
        identities; parent pages treat sub-sheet symbols as opaque block
        symbols (bbox/overlap/alignment/spacing as their own class, never
        expanded).  Returns per-sheet ``sheets[]`` (each with ``sheet_path``,
        ``sheet_file``, ``clean``, ``summary``, ``violations``, ``ungrouped``,
        ``unplaced``, ``metrics``, ``render``) plus aggregate ``clean`` /
        counts; single-sheet reports keep the existing top-level fields.

        Reuses the placement-plan geometry and rules on the CURRENT file:
        hard ``violations`` cover usable-page/title-block bounds
        (``out_of_page`` / ``title_block_intrusion``), symbol/multi-unit bbox
        overlap (``symbol_overlap`` / ``multi_unit_overlap``), off-grid
        anchors (1.27 mm ``off_grid``), illegal rotations
        (``illegal_rotation``), clearance below ``min_clearance_mm``
        (``clearance_violation``) and pins landing on another net's wire or
        label, or on a no-connect flag that is not the pin's own intentional
        flag (``pin_wire_collision`` / ``pin_label_collision`` /
        ``pin_no_connect_collision``).  A no-connect flag at the checked pin's
        endpoint is exempt only when that pin already owned it and is the sole
        pin endpoint at that coordinate; a flag shared by multiple pins or
        colliding with a different pin is still reported.  Each item carries
        ``rule``/``type``, ref/refs,
        coordinates or bbox.  ``ungrouped``
        lists symbols without a ``placement_group`` property and ``unplaced``
        lists symbols outside the usable area or overlapping the title block.
        ``metrics`` carries plan-compatible ``alignment_violations`` (with
        per-unit deviations and baselines) using the shared placement-origin
        convention: symbols aligned by their placement origins are not flagged
        for mixed-shape pin-mean/body-center offsets, while genuine origin row/
        column drift beyond tolerance is still reported; same-kind alignment
        keeps its geometry check.  It also carries
        ``orientation_inconsistency_count``,
        same-kind alignment, group bbox/density/blank ratio, page fill/blank
        ratio, 4x4 coverage uniformity, pairwise symbol spacing distribution
        (min/median/p90/max), isolated symbols, and estimated crossings and
        wirelength.  Findings are tiered: each keeps its existing fields and
        gains ``severity: "blocking" | "advisory"``; report and per-sheet
        summaries add ``blocking_count``/``advisory_count`` and
        ``blocking_findings``/``advisory_findings`` arrays alongside the
        existing ``violations``/``ungrouped``/``unplaced``/metrics fields.
        Blocking findings are any hard ``violations`` entry, ``unplaced``,
        ``ungrouped``, filter mismatch and ``success: false``.  Isolated
        symbols (power symbols exempt), orientation inconsistencies,
        alignment deviations and same-kind misalignment are advisory: they
        remain visible with severity/counts but do not fail ``clean``.
        ``clean`` is true only when the filter matched (if given) and there
        are no blocking findings.  ``groups``
        limits the report to matching group names; unmatched names are
        listed in ``unmatched_groups`` and a non-empty filter matching
        nothing sets ``filter_matched``/``clean`` false with empty sections.

        With ``include_image=True`` per-sheet Agg PNG overlays (page, symbol
        bboxes, refs/pins, wires/labels, group boxes, alignment baselines,
        violation and ungrouped/unplaced/isolated markers, sheet symbols) are
        returned as ``(json_text, Image)`` with the first sheet image; a
        render failure per sheet keeps every structured field and sets that
        sheet's ``render`` ``{rendered, output_path, reason}``.  With
        ``output_dir`` (only when ``include_image=True``) each sheet PNG is
        written as ``review_placement_<sheet_token>_<stem>.png`` (one-sheet
        designs keep ``review_placement_<stem>.png``).  ``include_image=False``
        writes no files.

        Args:
            schematic_path: Root or child .kicad_sch path.
            groups: Optional placement_group names to filter the report to.
            min_clearance_mm: Minimum edge-to-edge symbol clearance in mm
                (default 2.54, must be >= 1.27 and finite).
            include_image: Return ``(json_text, Image)`` with overlays.
            output_dir: Optional directory for overlay PNGs.
            sheet_paths: Optional hierarchy sheet_path filter list.
            sheet_path: Optional single hierarchy sheet_path filter.
            ctx: MCP context (unused).

        Returns:
            ``{success, schematic_path, sheet_paths, sheet_files,
            hierarchy_sheet_count, sheets, groups_filter, unmatched_groups,
            unmatched_sheet_paths, filter_matched, clean, summary,
            blocking_findings, advisory_findings, violations, ungrouped,
            unplaced, metrics, render, parameters}`` (single-sheet also
            exposes those fields at top level).
        """
        del ctx
        report = _placement_review(
            schematic_path, groups, min_clearance_mm, sheet_paths, sheet_path
        )
        if not report.get("success"):
            return report
        return await _render_hierarchy_maybe(
            report,
            include_image,
            output_dir,
            "review_placement",
            _render_placement_image,
        )

    if include_wiring:

        @mcp.tool()
        async def schematic_review_wiring(
            schematic_path: str,
            nets: list[str] | None = None,
            include_image: bool = False,
            output_dir: str | None = None,
            sheet_paths: list[str] | None = None,
            sheet_path: str | None = None,
            ctx: Context | None = None,
        ) -> dict[str, Any] | tuple[str, Image]:
            """Read-only schematic wiring review report with ERC summary and overlay.

            Strictly read-only: no ``.kicad_sch`` bytes, mtime or backups are
            touched, no lock is acquired and no apply tool is called.
            Recursively reviews every reachable sheet with
            ``sheet_path``/``sheet_file`` attribution.  Local labels are
            per-sheet scoped (same-name local labels in different child sheets
            are never reported connected); cross-page connectivity uses global
            labels and hierarchical label ↔ parent sheet-pin pairs.  Missing/
            mismatched hierarchical-label ↔ sheet-pin issues, global label
            scope, local label scopes and cross-sheet connections are in
            ``hierarchy`` (and per-sheet ``label_issues``).  Per-sheet ERC and
            clean are returned in ``sheets[]`` with aggregate fields.

            Compares the KiCad logical baseline netlist (existing
            ``extract_netlist``) with the pure-Python geometric connectivity
            (reusing #497's ``_build_wiring_connectivity``) and reports located
            ``connectivity`` items: ``unconnected_pins``, ``unconnected_nets``
            (logical net split across geometric clusters), ``multi_connections``
            (geometric net merging pins of different logical nets),
            ``dangling_wire_ends``, ``missing_junctions`` (wire branch without a
            junction dot, reusing #497's detector) and ``extra_junctions``.
            ``label_issues`` reports invalid/unattached labels, stacked
            same-point duplicates, conflicting names on one node, hierarchy
            sheet-pin mismatches, and labels overlapping symbol bodies, other
            label text or wires (same-text labels at distinct positions are
            valid connectivity and are not flagged).  ``metrics``
            carries wire detour excess/ratio over the Manhattan MST baseline,
            wire crossings, edge-hugging wires, tight-channel wires, unaligned
            (diagonal/off-grid) label stubs, estimated wirelength and label
            overlap counts.  ``erc`` wraps existing ``run_erc`` (severity "all",
            classification unchanged) with ``available`` / ``success`` / counts /
            ``error`` and groups by type, net and ref; ERC unavailability keeps
            the report usable with ``clean`` false.  Findings are tiered: each
            keeps existing fields and gains ``severity: "blocking" |
            "advisory"``; report and per-sheet summaries add
            ``blocking_count``/``advisory_count`` and
            ``blocking_findings``/``advisory_findings`` arrays alongside the
            existing arrays/counts.  Blocking findings cover connectivity
            issues, cross-sheet/hierarchy issues, ``label_unattached``,
            ``stacked_label``, ``conflicting_label_names``,
            ``invalid_label_name``, ``label_overlap_wire``, ERC
            unavailable/non-zero counted findings, unavailable baseline and
            filter mismatch.  ``label_overlap_symbol``, ``label_overlap_text``,
            ``long_wire``, ``wire_crossing``, ``edge_hugging_wire``,
            ``tight_channel_wire`` and ``unaligned_stub`` are advisory: they
            remain visible with severity/counts but do not fail ``clean``.
            ``erc.violations`` keeps KiCad's original ``severity``
            (``error``/``warning``); normalized blocking copies use
            ``severity: "blocking"`` with the original in ``source_severity``.
            Top-level normalized arrays deduplicate identical full-field
            findings across sheets (distinct findings/synthetic preconditions
            are retained) and omit legacy ``cross_sheet_unconnected`` mirrors
            of ``hierarchy_issues`` while keeping genuine
            ``logical_net_not_realized`` and ``cross_sheet_extra_connection``
            blockers; per-sheet counts stay local and legacy detailed arrays
            keep mirrors/touched-sheet views. ``clean`` is true only when the
            filter matched (if given), the
            baseline netlist and ERC were available with zero counted
            non-excluded ERC findings, and there are no blocking findings.
            ``nets`` limits
            connectivity, label items, metrics, ERC groups and summary to matching
            nets; unmatched names are listed in ``unmatched_nets`` and a non-empty
            filter matching nothing sets ``filter_matched``/``clean`` false with
            empty sections.

            With ``include_image=True`` per-sheet Agg PNG overlays (base
            schematic plus unconnected/short/dangling/junction/label/ERC
            markers and highlighted wires) are returned as
            ``(json_text, Image)`` with the first sheet image; render failure
            per sheet keeps the structured report with that sheet's ``render``
            ``{rendered, output_path, reason}``.  With ``output_dir`` (only
            when ``include_image=True``) each sheet PNG is written as
            ``review_wiring_<sheet_token>_<stem>.png`` (one-sheet designs keep
            ``review_wiring_<stem>.png``).  ``include_image=False`` writes no
            files.

            Args:
                schematic_path: Root or child .kicad_sch path.
                nets: Optional net names to filter the report to.
                include_image: Return ``(json_text, Image)`` with overlays.
                output_dir: Optional directory for overlay PNGs.
                sheet_paths: Optional hierarchy sheet_path filter list.
                sheet_path: Optional single hierarchy sheet_path filter.
                ctx: MCP context (unused).

            Returns:
                ``{success, schematic_path, sheet_paths, sheet_files,
                hierarchy_sheet_count, sheets, hierarchy, nets_filter,
                unmatched_nets, unmatched_sheet_paths, filter_matched, clean,
                summary, blocking_findings, advisory_findings, connectivity,
                label_issues, metrics, erc, render}``.
            """
            del ctx
            report = await _wiring_review(schematic_path, nets, sheet_paths, sheet_path)
            if not report.get("success"):
                return report
            return await _render_hierarchy_maybe(
                report,
                include_image,
                output_dir,
                "review_wiring",
                _render_wiring_image,
            )
