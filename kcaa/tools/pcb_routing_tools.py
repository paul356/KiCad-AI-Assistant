"""
PCB routing tools for the KiCad MCP server.

Exposes the router as an MCP tool that connects two pads with a track,
optionally across layers (through-vias on the direct pad-to-pad line).
The tool writes the resulting segments and vias back to the .kicad_pcb
file, with the usual ``.bak`` backup.

The ``pns`` engine walks around fixed solids and shoves movable tracks
out of the way; if a route is blocked, the tool fails rather than
guessing.  Use the placement / edit tools to clear the path first, or
call with a different layer.

The module also exposes the batch global-routing job
(``pcb_route_global``): a background worker builds the congestion map,
negotiates per-subnet guides, and — when ``dry_run`` is false — refines each
guide through the same PNS router, enforces the corridor, checks every via
with :mod:`kcaa.router.via_check`, and writes the copper subnet by subnet.
The job streams progress through ``get_global_route_status`` and rolls the
board back to its exact pre-job bytes on cancellation.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from typing import Any
import uuid

from fastmcp import Context, FastMCP
from fastmcp.utilities.types import Image
import sexpdata
from shapely.geometry import LineString, Point, box
from shapely.ops import nearest_points, unary_union

from kcaa.router.congestion import DEFAULT_PITCH_MM, _positive_float, build_congestion_map
from kcaa.router.global_route import (
    DEFAULT_PRES_FAC_CAP,
    DEFAULT_PRES_FAC_INIT,
    DEFAULT_PRES_FAC_MULT,
    _non_negative_float,
    _non_negative_int,
    _pitch_mm,
    _positive_int,
    assign_subnets,
    guide_to_waypoints,
)
from kcaa.router.length import (
    CopperSegment,
    _build_geometry,
    _pad_copper,
    _via_span_layers,
    arc_length_mm,
    board_nets,
    copper_components,
    measure_net,
    measure_nets,
    net_polylines,
    net_segments,
    pad_to_pad_segments,
    pads_connected,
    parse_stackup,
    points_connected,
)
from kcaa.router.meander import (
    MeanderError,
    MeanderRefused,
    TuneItem,
    apply_plans,
    plan_tuning,
    segment_can_host_meander,
)
from kcaa.router.pair import (
    PairRouteFailure,
    PairRouteRequest,
    couple_metrics,
    pair_anchors,
    pair_skew_from_file,
    resolve_pair_pads,
    route_diff_pair,
)
from kcaa.router.path_postprocess import OutputArc, OutputSegment, OutputVia
from kcaa.router.pns.direction45 import ArcSeg
from kcaa.router.pns.shove import TrackObstacle
from kcaa.router.router import (
    RouteFailure,
    RouteRequest,
    _find_pad_center,
    auto_route_pair,
    connect_with_via,
)
from kcaa.router.via_check import ProposedVia, check_vias
from kcaa.router.world_model import _oriented_rect, build_world_model
from kcaa.tools.drc_tools import run_drc_headless
from kcaa.tools.pcb_length_tools import _resolve_pairs
from kcaa.tools.render_board_tools import _validate_region, estimate_image_token_cost
from kcaa.tools.render_route_state import render_route_attempt
from kcaa.utils.atomic_io import atomic_write_with
from kcaa.utils.board_locks import route_lock_for
from kcaa.utils.cancellation import CancelToken, RouteCancelled, check_cancel
from kcaa.utils.config import (
    model_supports_vision,
    render_route_png_enabled,
    route_frame_budget,
)
from kcaa.utils.kicad_cli import get_kicad_version
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

log = logging.getLogger(__name__)

# Stable rejection reasons for the pre-routing / post-routing connectivity
# guards.  Callers branch on these instead of parsing the human message.
REASON_ALREADY_CONNECTED = "already_connected"
REASON_SAME_NET_CONTACT = "same_net_contact"
REASON_CONNECTIVITY_REGRESSION = "connectivity_regression"

# Board I/O (load + fingerprint) must not queue behind long routing jobs in
# the asyncio default executor.  Four slots allow four concurrent board I/O
# operations; further requests queue.  A typical load is sub-second, but a
# node-dense board can take seconds, so four 1 s loads make a fifth
# fingerprint wait ~1 s (same-board retry ~2.2 s); this is the deliberate
# cap, not an unbounded pool.
_BOARD_IO_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="board-io")

# Module-level indirection so tests can intercept routing offloads without
# replacing the global ``asyncio.to_thread``.
_to_thread = asyncio.to_thread


# ---------------------------------------------------------------------------
# Global-route background jobs
# ---------------------------------------------------------------------------


_GLOBAL_ROUTE_OPTION_KEYS = frozenset(
    {
        "pitch_mm",
        "track_width_mm",
        "clearance_mm",
        "via_diameter_mm",
        "via_penalty_mm",
        "history_growth",
        "max_iterations",
        "pres_fac_init",
        "pres_fac_mult",
        "pres_fac_cap",
        "guide_retry_limit",
    }
)

DEFAULT_GUIDE_RETRY_LIMIT = 2


@dataclass
class _GlobalRouteJob:
    job_id: str
    pcb_path: str
    nets: list[str] | None
    dry_run: bool
    options: dict[str, Any]
    net_selection: str
    cancel: CancelToken = field(default_factory=CancelToken)
    state: str = "queued"
    phase: str = "map"
    iteration: int = 0
    total_overflow: float = 0.0
    subnets_done: int = 0
    subnets_total: int = 0
    per_subnet: list[dict[str, Any]] = field(default_factory=list)
    cancel_requested: bool = False
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    final_identity: tuple[int, str] | None = None


class _GlobalRouteConflict(RuntimeError):
    """The board changed underneath the job; do not roll back over it."""


_GLOBAL_ROUTE_JOBS: dict[str, _GlobalRouteJob] = {}
_GLOBAL_ROUTE_JOBS_LOCK = threading.Lock()
_GLOBAL_ROUTE_TASKS: set[Any] = set()

# Terminal jobs are retained for status polling, then pruned.  The cap is
# deliberately small: each result keeps the full per-layer congestion map.
_GLOBAL_ROUTE_JOB_LIMIT = 64
_GLOBAL_ROUTE_JOB_TTL_SECONDS = 3600.0
_GLOBAL_ROUTE_TERMINAL_STATES = frozenset({"done", "cancelled", "failed"})


def _prune_global_route_jobs(now: float | None = None) -> None:
    """Drop old terminal jobs; never evict queued/running work."""
    current_time = time.time() if now is None else now
    with _GLOBAL_ROUTE_JOBS_LOCK:
        for job_id, job in list(_GLOBAL_ROUTE_JOBS.items()):
            if (
                job.state in _GLOBAL_ROUTE_TERMINAL_STATES
                and current_time - job.created_at > _GLOBAL_ROUTE_JOB_TTL_SECONDS
            ):
                _GLOBAL_ROUTE_JOBS.pop(job_id, None)
        while len(_GLOBAL_ROUTE_JOBS) > _GLOBAL_ROUTE_JOB_LIMIT:
            candidates = [
                (job.created_at, job_id)
                for job_id, job in _GLOBAL_ROUTE_JOBS.items()
                if job.state in _GLOBAL_ROUTE_TERMINAL_STATES
            ]
            if not candidates:
                break
            _, oldest = min(candidates)
            _GLOBAL_ROUTE_JOBS.pop(oldest, None)


def _validate_global_route_options(options: dict | None) -> dict[str, Any]:
    """Validate the board-stable global-route options, returning normalised values."""
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise ValueError("options must be a dict")
    unknown = sorted(set(options) - _GLOBAL_ROUTE_OPTION_KEYS)
    if unknown:
        names = ", ".join(repr(key) for key in unknown)
        raise ValueError(f"unknown global-route option key(s): {names}")
    for required in ("track_width_mm", "clearance_mm"):
        if required not in options:
            raise ValueError(f"options.{required} is required")

    validated: dict[str, Any] = {}
    if "pitch_mm" in options:
        validated["pitch_mm"] = _pitch_mm(options["pitch_mm"], "pitch_mm")
    validated["track_width_mm"] = _positive_float(options["track_width_mm"], "track_width_mm")
    validated["clearance_mm"] = _positive_float(options["clearance_mm"], "clearance_mm")
    if "via_diameter_mm" in options:
        validated["via_diameter_mm"] = _positive_float(
            options["via_diameter_mm"], "via_diameter_mm"
        )
    if "via_penalty_mm" in options:
        validated["via_penalty_mm"] = _positive_float(options["via_penalty_mm"], "via_penalty_mm")
    if "history_growth" in options:
        validated["history_growth"] = _non_negative_float(
            options["history_growth"], "history_growth"
        )
    if "max_iterations" in options:
        validated["max_iterations"] = _positive_int(options["max_iterations"], "max_iterations")
    if "pres_fac_init" in options:
        validated["pres_fac_init"] = _non_negative_float(options["pres_fac_init"], "pres_fac_init")
    if "pres_fac_mult" in options:
        value = _non_negative_float(options["pres_fac_mult"], "pres_fac_mult")
        if value < 1.0:
            raise ValueError(f"pres_fac_mult must be >= 1.0, got {value!r}")
        validated["pres_fac_mult"] = value
    if "pres_fac_cap" in options:
        validated["pres_fac_cap"] = _non_negative_float(options["pres_fac_cap"], "pres_fac_cap")
    if "guide_retry_limit" in options:
        validated["guide_retry_limit"] = _non_negative_int(
            options["guide_retry_limit"], "guide_retry_limit"
        )
    return validated


def _global_route_status_payload(job: _GlobalRouteJob) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "job_id": job.job_id,
        "state": job.state,
        "phase": job.phase,
        "iteration": job.iteration,
        "total_overflow": job.total_overflow,
        "subnets_done": job.subnets_done,
        "subnets_total": job.subnets_total,
        "cancel_requested": job.cancel_requested,
        "dry_run": job.dry_run,
        "pcb_path": job.pcb_path,
        "net_selection": job.net_selection,
        "per_subnet": list(job.per_subnet),
    }
    if job.state == "done" and job.result is not None:
        payload["result"] = job.result
    if job.state == "failed":
        payload["error"] = job.error or "global route job failed"
    return payload


def _set_global_route_state(job_id: str, **fields: Any) -> None:
    with _GLOBAL_ROUTE_JOBS_LOCK:
        job = _GLOBAL_ROUTE_JOBS.get(job_id)
        if job is None:
            return
        for key, value in fields.items():
            setattr(job, key, value)


def _stage_c_via_pairs(map_payload: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    layers = list(map_payload["layers"])
    return tuple(
        (top, bottom) for index, top in enumerate(layers) for bottom in layers[index + 1 :]
    )


def _subnet_key(entry: dict[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        str(entry["net"]),
        str(entry["from"]["ref"]),
        str(entry["from"]["pad"]),
        str(entry["to"]["ref"]),
        str(entry["to"]["pad"]),
    )


def _guide_anchor_regions(
    subnet: dict[str, Any], map_payload: dict[str, Any]
) -> dict[tuple[float, float], tuple[str, int, int]]:
    """Anchor position -> guide region, using the same convention as translation."""
    path = subnet.get("path") or []
    if len(path) < 2:
        return {}
    pitch_mm = float(map_payload["pitch_mm"])
    origin_x, origin_y = map_payload["origin"]
    regions: dict[tuple[float, float], tuple[str, int, int]] = {}
    for index in range(1, len(path)):
        node = path[index]
        if node["layer"] == path[index - 1]["layer"] and index == len(path) - 1:
            continue
        x = origin_x + (int(node["col"]) + 0.5) * pitch_mm
        y = origin_y + (int(node["row"]) + 0.5) * pitch_mm
        regions[(x, y)] = (
            str(node["layer"]),
            int(node["col"]),
            int(node["row"]),
        )
    return regions


def _violated_regions(
    subnet: dict[str, Any],
    map_payload: dict[str, Any],
    violated: list[tuple[float, float]],
) -> set[tuple[str, int, int]]:
    mapping = _guide_anchor_regions(subnet, map_payload)
    fallback = mapping
    if not fallback:
        path = subnet.get("path") or []
        pitch = float(map_payload["pitch_mm"])
        origin_x, origin_y = map_payload["origin"]
        fallback = {
            (
                origin_x + (int(node["col"]) + 0.5) * pitch,
                origin_y + (int(node["row"]) + 0.5) * pitch,
            ): (str(node["layer"]), int(node["col"]), int(node["row"]))
            for node in path
        }
    offending: set[tuple[str, int, int]] = set()
    for point in violated:
        key = (float(point[0]), float(point[1]))
        region = mapping.get(key)
        if region is None and fallback:
            nearest = min(
                fallback,
                key=lambda candidate: (candidate[0] - key[0]) ** 2 + (candidate[1] - key[1]) ** 2,
            )
            region = fallback[nearest]
        if region is not None:
            offending.add(region)
    return offending


def _virtual_endpoint(entry: dict[str, Any]) -> tuple[float, float] | None:
    """Explicit coordinate of a synthetic Steiner endpoint, if any.

    Stage B carries it as ``xy``; a real pad has no such key and keeps the
    pad-lookup path.
    """
    xy = entry.get("xy")
    if xy is None:
        return None
    return float(xy[0]), float(xy[1])


def _stage_c_route_request(
    job: _GlobalRouteJob,
    subnet: dict[str, Any],
    map_payload: dict[str, Any],
) -> RouteRequest:
    path = subnet.get("path") or []
    start_xy = _virtual_endpoint(subnet["from"])
    end_xy = _virtual_endpoint(subnet["to"])
    # A real start paired with a virtual end keeps the historical hint
    # (the guide's first layer).  A virtual start paired with a real end
    # must hint the real pad's layer, which is the guide's last layer.
    if start_xy is not None and end_xy is None:
        layer_hint = str(path[-1]["layer"]) if path else None
    else:
        layer_hint = str(path[0]["layer"]) if path else None
    return RouteRequest(
        pcb_path=job.pcb_path,
        ref_a=str(subnet["from"]["ref"]),
        pad_a=str(subnet["from"]["pad"]),
        ref_b=str(subnet["to"]["ref"]),
        pad_b=str(subnet["to"]["pad"]),
        net=str(subnet["net"]),
        layer_hint=layer_hint,
        via_pairs=_stage_c_via_pairs(map_payload),
        width=float(job.options["track_width_mm"]),
        algorithm="pns",
        waypoints=guide_to_waypoints(subnet, map_payload),
        dry_run=True,
        start_xy=start_xy,
        end_xy=end_xy,
        start_layer=str(path[0]["layer"]) if start_xy is not None and path else None,
        end_layer=str(path[-1]["layer"]) if end_xy is not None and path else None,
    )


def _commit_stage_c_route(
    pcb_path: str, result: Any, expected_identity: tuple[int, str] | None
) -> tuple[int, str] | None:
    data, digest = _load_with_identity_sync(pcb_path)
    if digest != expected_identity:
        raise _GlobalRouteConflict(
            "board changed externally during global route; refusing to write"
        )
    for segment in result.segments:
        data.append(_segment_to_sexp(segment))
    for arc in result.arcs:
        data.append(_arc_to_sexp(arc))
    for via in result.vias:
        data.append(_via_to_sexp(via))
    _apply_shoved_tracks(data, result.moved_pairs)
    if _board_identity(pcb_path) != expected_identity:
        raise _GlobalRouteConflict(
            "board changed externally during global route; refusing to write"
        )
    save_pcb(pcb_path, data)
    new_identity = _board_identity(pcb_path)
    if new_identity is None:
        raise RuntimeError("failed to fingerprint the board after writing")
    return new_identity


def _rollback_stage_c(pcb_path: str, pre_bytes: bytes, pre_bak_bytes: bytes | None) -> None:
    _atomic_write_bytes(pcb_path, pre_bytes)
    bak_path = pcb_path + ".bak"
    if pre_bak_bytes is None:
        try:
            os.remove(bak_path)
        except FileNotFoundError:
            pass
    else:
        _atomic_write_bytes(bak_path, pre_bak_bytes)


def _failure_violation(
    exc: RouteFailure,
    request: RouteRequest,
    guide: dict[str, Any],
    map_payload: dict[str, Any],
) -> tuple[list[tuple[float, float]], str]:
    """Map a router failure to the anchor/region whose corridor failed.

    Only leg-index and via-site messages are reclassified as corridor
    failures; every other ``RouteFailure`` remains ``route-failure`` in the
    caller.  The original router message is preserved in the reason.
    """
    message = str(exc)
    via = re.search(r"requested\s*\(([-0-9.]+)\s*,\s*([-0-9.]+)\)", message)
    if via is not None:
        return [(float(via.group(1)), float(via.group(2)))], "via-site failure"
    leg = re.search(r"leg (\d+)/", message)
    if leg is not None and request.waypoints:
        index = int(leg.group(1)) - 1
        if 0 <= index < len(request.waypoints):
            return [tuple(request.waypoints[index]["pos"])], "waypoint-leg failure"
        if index >= len(request.waypoints):
            return [tuple(request.waypoints[-1]["pos"])], "final-leg failure"
    path = guide.get("path") or []
    if leg is not None and path:
        pitch = float(map_payload["pitch_mm"])
        origin_x, origin_y = map_payload["origin"]
        node = path[-1]
        return (
            [
                (
                    origin_x + (int(node["col"]) + 0.5) * pitch,
                    origin_y + (int(node["row"]) + 0.5) * pitch,
                )
            ],
            "final-leg failure",
        )
    return [], "route failure"


def _reassign_for_corridor(
    pcb_path: str,
    *,
    guide: dict[str, Any],
    key: tuple[str, str, str, str, str],
    map_payload: dict[str, Any],
    pre_job_tree: list[Any],
    penalties: dict[tuple[str, int, int], float],
    history: list[dict[str, Any]],
    retries: int,
    violated: list[tuple[float, float]],
    guide_retry_limit: int,
    assign_options: dict[str, Any],
    cancel: CancelToken,
    reason: str,
) -> tuple[
    dict[str, Any] | None,
    list[dict[str, Any]],
    int,
    dict[str, Any] | None,
]:
    """Raise present cost on the offending regions and re-assign one subnet."""
    violated_payload = [list(point) for point in violated]
    if retries >= guide_retry_limit:
        return (
            None,
            history,
            retries,
            {
                "status": "unrouted-in-guide",
                "reason": f"{reason} after {retries} re-assignment(s): {violated}",
                "violated_waypoints": violated_payload,
            },
        )
    offending = _violated_regions(guide, map_payload, violated)
    for region in offending:
        penalties[region] = max(penalties.get(region, 0.0), float(retries + 1))
    reassigned = assign_subnets(
        pcb_path,
        nets=[str(guide["net"])],
        data=pre_job_tree,
        cancel=cancel,
        congestion_map=map_payload,
        history=history,
        region_penalty=penalties,
        subnet_filter=[
            {
                "net": guide["net"],
                "from": guide["from"],
                "to": guide["to"],
            }
        ],
        progress=None,
        **assign_options,
    )
    new_history = list(reassigned.get("history", history))
    new_guide = next(
        (entry for entry in reassigned.get("subnets", []) if _subnet_key(entry) == key),
        None,
    )
    if new_guide is None:
        return (
            None,
            new_history,
            retries,
            {
                "status": "unrouted-in-guide",
                "reason": "re-assignment produced no guide",
                "violated_waypoints": violated_payload,
            },
        )
    return {**new_guide}, new_history, retries + 1, None


def _route_outside_guide(
    route_result: Any,
    guide: dict[str, Any],
    map_payload: dict[str, Any],
) -> tuple[float, float] | None:
    """Return a routed centreline point outside the guide's region cells.

    Dense waypoint anchors pin the interior regions.  This safety net also
    checks the pad-to-first-anchor and last-anchor-to-pad legs (and a
    two-node guide with no anchors).  Cells are buffered by ``pitch / 4`` on
    each side -- the same tolerance the soft waypoint anchors use -- to allow
    normal 45-degree corner rounding.  At the default pitch the accepted
    corridor is therefore about 1.5 cells wide; a whole-cell offset is four
    times the band and is rejected.  This is a geometric centreline audit,
    not a DRC-verified clearance result.
    """
    path = guide.get("path") or []
    if not path:
        return None
    pitch = float(map_payload["pitch_mm"])
    origin_x, origin_y = map_payload["origin"]
    cells: dict[str, list[Any]] = {}
    for node in path:
        layer = str(node["layer"])
        col = int(node["col"])
        row = int(node["row"])
        x0 = origin_x + col * pitch
        y0 = origin_y + row * pitch
        cells.setdefault(layer, []).append(box(x0, y0, x0 + pitch, y0 + pitch))
    polygons = {layer: unary_union(boxes).buffer(pitch * 0.25) for layer, boxes in cells.items()}

    def outside(x: float, y: float, layer: str) -> tuple[float, float] | None:
        polygon = polygons.get(layer)
        if polygon is None or not polygon.covers(Point(x, y)):
            return (x, y)
        return None

    for segment in route_result.segments:
        length = math.hypot(segment.x2 - segment.x1, segment.y2 - segment.y1)
        steps = max(2, int(math.ceil(length / (pitch / 4.0))))
        for index in range(steps + 1):
            t = index / steps
            point = outside(
                segment.x1 + (segment.x2 - segment.x1) * t,
                segment.y1 + (segment.y2 - segment.y1) * t,
                segment.layer,
            )
            if point is not None:
                return point

    for arc in route_result.arcs:
        for index in range(33):
            t = index / 32.0
            x = (
                (1.0 - t) ** 2 * arc.start[0]
                + 2.0 * (1.0 - t) * t * arc.mid[0]
                + t * t * arc.end[0]
            )
            y = (
                (1.0 - t) ** 2 * arc.start[1]
                + 2.0 * (1.0 - t) * t * arc.mid[1]
                + t * t * arc.end[1]
            )
            point = outside(x, y, arc.layer)
            if point is not None:
                return point
    return None


def _refine_global_route(
    job_id: str,
    job: _GlobalRouteJob,
    *,
    pre_job_tree: list[Any],
    pre_job_identity: tuple[int, str] | None,
    map_payload: dict[str, Any],
    assignment: dict[str, Any],
    guide_retry_limit: int,
    assign_options: dict[str, Any],
    cancel: CancelToken,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Route each assignment guide, enforce the corridor, and write copper."""
    pcb_path = job.pcb_path
    current_identity = _board_identity(pcb_path)
    if current_identity != pre_job_identity:
        raise _GlobalRouteConflict(
            "board changed between assignment and refinement; nothing written"
        )
    with open(pcb_path, "rb") as handle:
        pre_bytes = handle.read()
    bak_path = pcb_path + ".bak"
    pre_bak_bytes = None
    if os.path.exists(bak_path):
        with open(bak_path, "rb") as handle:
            pre_bak_bytes = handle.read()
    expected_identity = pre_job_identity

    routed = [dict(entry) for entry in assignment.get("subnets", [])]
    stage_b_unrouted = [
        {**entry, "status": entry.get("status", "unrouted")}
        for entry in assignment.get("unrouted", [])
    ]
    records: list[dict[str, Any]] = [
        {**entry, "status": "pending-refine", "retries": 0} for entry in routed
    ] + [dict(entry) for entry in stage_b_unrouted]
    record_index = {_subnet_key(entry): index for index, entry in enumerate(records)}
    history = list(assignment.get("history", []))
    successful: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = list(stage_b_unrouted)
    committed_any = False
    finalized = len(stage_b_unrouted)
    total = len(records)

    with _GLOBAL_ROUTE_JOBS_LOCK:
        current = _GLOBAL_ROUTE_JOBS.get(job_id)
        if current is not None:
            current.phase = "refine"
            current.subnets_total = total
            current.subnets_done = finalized
            current.per_subnet = [dict(record) for record in records]

    try:
        for subnet in routed:
            check_cancel(cancel, "global-route-refine")
            key = _subnet_key(subnet)
            current_data, digest = _load_with_identity_sync(pcb_path)
            if digest != expected_identity:
                raise _GlobalRouteConflict(
                    "board changed externally during refinement; no rollback performed"
                )

            guide = {**subnet}
            penalties: dict[tuple[str, int, int], float] = {}
            retries = 0
            failure: dict[str, Any] | None = None
            route_result: Any = None
            while True:
                check_cancel(cancel, "global-route-refine")
                request = _stage_c_route_request(job, guide, map_payload)
                try:
                    route_result = auto_route_pair(request, data=current_data, cancel=cancel)
                except RouteFailure as exc:
                    violated, reason = _failure_violation(exc, request, guide, map_payload)
                    if not violated:
                        failure = {
                            "status": "route-failure",
                            "reason": str(exc),
                        }
                        break
                    new_guide, history, retries, failure = _reassign_for_corridor(
                        pcb_path,
                        guide=guide,
                        key=key,
                        map_payload=map_payload,
                        pre_job_tree=pre_job_tree,
                        penalties=penalties,
                        history=history,
                        retries=retries,
                        violated=violated,
                        guide_retry_limit=guide_retry_limit,
                        assign_options=assign_options,
                        cancel=cancel,
                        reason=f"{reason}: {exc}",
                    )
                    if failure is not None:
                        break
                    guide = new_guide
                    continue

                if route_result.waypoint_violated:
                    violated = list(route_result.violated_waypoints)
                    new_guide, history, retries, failure = _reassign_for_corridor(
                        pcb_path,
                        guide=guide,
                        key=key,
                        map_payload=map_payload,
                        pre_job_tree=pre_job_tree,
                        penalties=penalties,
                        history=history,
                        retries=retries,
                        violated=violated,
                        guide_retry_limit=guide_retry_limit,
                        assign_options=assign_options,
                        cancel=cancel,
                        reason="waypoint violation",
                    )
                    if failure is not None:
                        break
                    guide = new_guide
                    continue

                outside = _route_outside_guide(route_result, guide, map_payload)
                if outside is not None:
                    new_guide, history, retries, failure = _reassign_for_corridor(
                        pcb_path,
                        guide=guide,
                        key=key,
                        map_payload=map_payload,
                        pre_job_tree=pre_job_tree,
                        penalties=penalties,
                        history=history,
                        retries=retries,
                        violated=[outside],
                        guide_retry_limit=guide_retry_limit,
                        assign_options=assign_options,
                        cancel=cancel,
                        reason="region-corridor failure",
                    )
                    if failure is not None:
                        break
                    guide = new_guide
                    continue

                proposed = [
                    ProposedVia(
                        x=via.x,
                        y=via.y,
                        diameter=via.diameter,
                        drill=via.drill,
                        layers=(via.layers[0], via.layers[1]),
                        net=via.net,
                    )
                    for via in route_result.vias
                ]
                violations = check_vias(pcb_path, proposed, cancel=cancel) if proposed else []
                if violations:
                    failure = {
                        "status": "via-violation",
                        "reason": "via_check rejected the route",
                        "via_violations": [
                            {
                                "kind": violation.kind,
                                "message": violation.message,
                                "detail": violation.detail,
                            }
                            for violation in violations
                        ],
                    }
                    break

                expected_identity = _commit_stage_c_route(pcb_path, route_result, expected_identity)
                committed_any = True
                break

            if failure is not None:
                record = {
                    **subnet,
                    "status": failure["status"],
                    "retries": retries,
                }
                record.update({name: value for name, value in failure.items() if name != "status"})
                failed.append(record)
            else:
                refined = {
                    **guide,
                    "status": "refined",
                    "retries": retries,
                    "refine": {
                        "status": "refined",
                        "retries": retries,
                        "via_sites": list(route_result.via_sites)
                        if route_result is not None
                        else [],
                    },
                }
                successful.append(refined)
                record = dict(refined)

            index = record_index[key]
            records[index] = record
            finalized += 1
            with _GLOBAL_ROUTE_JOBS_LOCK:
                current = _GLOBAL_ROUTE_JOBS.get(job_id)
                if current is not None:
                    current.per_subnet = [dict(item) for item in records]
                    current.subnets_done = finalized
                    current.subnets_total = total

        check_cancel(cancel, "global-route-refine")
        result = dict(assignment)
        result["subnets"] = successful
        result["unrouted"] = failed
        result["all_routed"] = not failed
        result["history"] = history
        job.final_identity = expected_identity
        with _GLOBAL_ROUTE_JOBS_LOCK:
            current = _GLOBAL_ROUTE_JOBS.get(job_id)
            if current is not None:
                current.per_subnet = [dict(item) for item in records]
                current.subnets_done = finalized
                current.subnets_total = total
        return result, records
    except _GlobalRouteConflict:
        # An external writer changed the board.  Restoring the pre-job bytes
        # here would destroy that writer's save; leave the board and its
        # backup alone and report the conflict.
        raise
    except RouteCancelled:
        if committed_any:
            if _board_identity(pcb_path) == expected_identity:
                _rollback_stage_c(pcb_path, pre_bytes, pre_bak_bytes)
            else:
                raise RuntimeError(
                    "board changed externally during cancellation; board left "
                    f"untouched; {_backup_status_phrase(pcb_path)}"
                ) from None
        raise
    except Exception:
        if committed_any:
            if _board_identity(pcb_path) == expected_identity:
                _rollback_stage_c(pcb_path, pre_bytes, pre_bak_bytes)
            else:
                raise RuntimeError(
                    "board changed externally during refinement; board left "
                    f"untouched; {_backup_status_phrase(pcb_path)}"
                ) from None
        raise


def _run_global_route_job(job_id: str) -> None:
    """Worker-thread target: map then assign while holding the board lock."""
    with _GLOBAL_ROUTE_JOBS_LOCK:
        job = _GLOBAL_ROUTE_JOBS.get(job_id)
        if job is None:
            return
        board_lock = route_lock_for(job.pcb_path)
        cancel = job.cancel

    # Acquire the per-board lock without blocking cancellation.  While the
    # lock is held by an earlier job this one stays ``queued``.
    while not board_lock.acquire(blocking=False):
        if cancel.is_set():
            _set_global_route_state(job_id, state="cancelled", cancel_requested=True)
            return
        time.sleep(0.005)

    try:
        with _GLOBAL_ROUTE_JOBS_LOCK:
            job = _GLOBAL_ROUTE_JOBS.get(job_id)
            if job is None:
                return
            if cancel.is_set():
                job.state = "cancelled"
                job.cancel_requested = True
                return
            job.state = "running"
            job.phase = "map"

        tree, pre_job_identity = _load_with_identity_sync(job.pcb_path)
        if pre_job_identity is None:
            raise RuntimeError("could not fingerprint the board at the assignment read")

        # Stage A phase.  Its payload is passed into the assignment so the
        # map is built exactly once.
        map_options = {
            key: job.options[key]
            for key in ("pitch_mm", "track_width_mm", "clearance_mm")
            if key in job.options
        }
        map_payload = build_congestion_map(job.pcb_path, data=tree, cancel=cancel, **map_options)

        check_cancel(cancel, "global-route-job")

        def _progress(update: dict[str, Any]) -> None:
            with _GLOBAL_ROUTE_JOBS_LOCK:
                current = _GLOBAL_ROUTE_JOBS.get(job_id)
                if current is None:
                    return
                if int(update["iteration"]) == -1:
                    # The subnet list exists now; assignment is beginning.
                    current.phase = "assign"
                # Contract uses a 0-based iteration index with -1 before
                # iteration 0; status reports completed iterations.
                current.iteration = max(0, int(update["iteration"]) + 1)
                current.total_overflow = float(update["total_overflow"])
                current.subnets_done = int(update["subnets_done"])
                current.subnets_total = int(update["subnets_total"])

        guide_retry_limit = int(job.options.get("guide_retry_limit", DEFAULT_GUIDE_RETRY_LIMIT))
        assign_options = {
            key: value for key, value in job.options.items() if key != "guide_retry_limit"
        }
        _set_global_route_state(job_id, phase="assign")
        result = assign_subnets(
            job.pcb_path,
            nets=job.nets,
            data=tree,
            cancel=cancel,
            congestion_map=map_payload,
            progress=_progress,
            **assign_options,
        )

        if job.dry_run:
            per_subnet = [{**entry, "status": "routed"} for entry in result.get("subnets", [])] + [
                {**entry, "status": "unrouted"} for entry in result.get("unrouted", [])
            ]
            subnets_done = len(result.get("subnets", []))
            subnets_total = len(per_subnet)
        else:
            result, per_subnet = _refine_global_route(
                job_id,
                job,
                pre_job_tree=tree,
                pre_job_identity=pre_job_identity,
                map_payload=map_payload,
                assignment=result,
                guide_retry_limit=guide_retry_limit,
                assign_options=assign_options,
                cancel=cancel,
            )
            subnets_done = len(per_subnet)
            subnets_total = len(per_subnet)

        with _GLOBAL_ROUTE_JOBS_LOCK:
            job = _GLOBAL_ROUTE_JOBS.get(job_id)
            if job is None:
                return
            if cancel.is_set() and job.dry_run:
                job.state = "cancelled"
                job.cancel_requested = True
                return
            job.result = result
            job.state = "done"
            job.iteration = int(result.get("iterations", 0))
            job.total_overflow = float(result.get("total_overflow", 0.0))
            job.subnets_done = subnets_done
            job.subnets_total = subnets_total
            job.per_subnet = per_subnet
    except RouteCancelled:
        with _GLOBAL_ROUTE_JOBS_LOCK:
            job = _GLOBAL_ROUTE_JOBS.get(job_id)
            if job is not None:
                job.state = "cancelled"
                job.cancel_requested = True
    except Exception as exc:  # noqa: BLE001 - job failures are reported, not raised
        log.exception("global route job %s failed", job_id)
        with _GLOBAL_ROUTE_JOBS_LOCK:
            job = _GLOBAL_ROUTE_JOBS.get(job_id)
            if job is not None:
                job.state = "failed"
                job.error = str(exc)
    finally:
        board_lock.release()


async def _run_global_route_job_async(job_id: str) -> None:
    """Run the blocking job on a worker thread via ``_to_thread``."""
    try:
        await _to_thread(_run_global_route_job, job_id)
    except asyncio.CancelledError:
        with _GLOBAL_ROUTE_JOBS_LOCK:
            job = _GLOBAL_ROUTE_JOBS.get(job_id)
            if job is not None:
                job.cancel_requested = True
                job.cancel.cancel()
        raise


# ---------------------------------------------------------------------------
# DRC-driven route feedback loop (#468)
# ---------------------------------------------------------------------------

_COPPER_VIOLATION_TYPES = frozenset(
    {
        "shorting_items",
        "clearance",
        "track_width",
        "track_dangling",
        "via_diameter",
        "via_hole",
        "via_dangling",
        "hole_clearance",
        "tracks_crossing",
        "unconnected_items",
    }
)

_NET_BRACKET_RE = re.compile(r"\[([^\[\]]+)\]")
_IGNORED_NET_TOKENS = frozenset({"<no net>", "<invalid>", ""})
_ON_EXHAUSTED_POLICIES = frozenset({"best", "last", "initial"})
_COPPER_NODE_KINDS = frozenset({"segment", "arc", "via"})


def _violation_nets(violation: dict[str, Any]) -> list[str]:
    """Extract de-duplicated net names from a violation's item descriptions.

    kicad-cli describes items like ``Track [VCC] on F.Cu`` or
    ``Pad 1 [GND] of D1 on In1.Cu``.  Only the first bracketed token in each
    item description is considered; sentinel names are ignored and the
    original case is preserved.
    """
    nets: list[str] = []
    seen: set[str] = set()
    for item in violation.get("items") or []:
        if not isinstance(item, dict):
            continue
        description = item.get("description")
        if not isinstance(description, str):
            continue
        match = _NET_BRACKET_RE.search(description)
        if match is None:
            continue
        name = match.group(1)
        if name.strip().lower() in _IGNORED_NET_TOKENS:
            continue
        if name in seen:
            continue
        seen.add(name)
        nets.append(name)
    return nets


def classify_copper_violations(violations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only live copper/route violations (type whitelist) and tag nets.

    A violation qualifies when it is not excluded and its ``type`` is in
    the copper whitelist: ``shorting_items``, ``clearance``,
    ``track_width``, ``track_dangling``, ``via_diameter``, ``via_hole``,
    ``via_dangling``, ``hole_clearance``, ``tracks_crossing`` or
    ``unconnected_items``.  Everything else (silkscreen, outline, library,
    footprint, courtyard, padstack, schematic parity, zones, text, ...) is
    non-routing and is dropped here.

    Each returned entry is a shallow copy of the original violation with an
    added ``"nets"`` list (de-duplicated, in first-seen order).
    """
    classified: list[dict[str, Any]] = []
    for violation in violations or []:
        if not isinstance(violation, dict):
            continue
        if violation.get("excluded") or violation.get("type") not in _COPPER_VIOLATION_TYPES:
            continue
        entry = dict(violation)
        entry["nets"] = _violation_nets(violation)
        classified.append(entry)
    return classified


def _initial_net_order(nets: list[str] | None, assignment_result: dict[str, Any]) -> list[str]:
    """Order of the nets this loop is allowed to rework.

    Explicit ``nets`` keep the caller's order (deduplicated).  ``None``
    uses the same multi-pad net selection as Stage B, ordered
    alphabetically as ``assign_subnets`` selects them.
    """
    if nets is not None:
        ordered: list[str] = []
        seen: set[str] = set()
        for net in nets:
            if net not in seen:
                seen.add(net)
                ordered.append(net)
        return ordered
    selected: set[str] = set()
    for bucket in ("subnets", "unrouted"):
        for entry in assignment_result.get(bucket, []) or []:
            name = entry.get("net")
            if isinstance(name, str):
                selected.add(name)
    return sorted(selected)


def _reworked_nets_for(
    violations: list[dict[str, Any]], routable_order: Sequence[str]
) -> list[str]:
    """Intersect classified violation nets with the routable net set."""
    conflict_nets: set[str] = set()
    for violation in violations:
        conflict_nets.update(violation.get("nets") or [])
    routable = set(routable_order)
    conflict_nets &= routable
    ordered = [net for net in routable_order if net in conflict_nets]
    leftover = sorted(conflict_nets - set(ordered))
    return ordered + leftover


def _kicad_cli_unavailable_reason() -> str | None:
    """Return why kicad-cli cannot be used, or ``None`` when available."""
    try:
        version = get_kicad_version()
    except Exception as exc:  # noqa: BLE001 - preflight reports the failure
        return f"kicad-cli is not available: {exc}"
    if not version:
        return "kicad-cli is not available (executable missing or --version check failed)"
    return None


def _pres_fac_for_round(options: dict[str, Any], rework_index: int) -> float:
    """Stage-B initial present-sharing factor for a round.

    The first route (index 0) keeps the user's base value.  Rework round
    ``n`` starts at ``min(cap, base * mult ** n)``.
    """
    base = float(options.get("pres_fac_init", DEFAULT_PRES_FAC_INIT))
    if rework_index <= 0:
        return base
    mult = float(options.get("pres_fac_mult", DEFAULT_PRES_FAC_MULT))
    cap = float(options.get("pres_fac_cap", DEFAULT_PRES_FAC_CAP))
    return min(cap, base * (mult**rework_index))


def _snapshot_round_snapshot(pcb_path: str) -> tuple[bytes, bytes | None]:
    """Exact board bytes and ``.bak`` bytes (or None) at a round boundary."""
    with open(pcb_path, "rb") as handle:
        pre_bytes = handle.read()
    bak_path = pcb_path + ".bak"
    pre_bak_bytes: bytes | None = None
    if os.path.exists(bak_path):
        with open(bak_path, "rb") as handle:
            pre_bak_bytes = handle.read()
    return pre_bytes, pre_bak_bytes


def _require_board_identity(
    pcb_path: str, expected_identity: tuple[int, str] | None, context: str
) -> None:
    """Raise a conflict when the board differs from our last written state."""
    if _board_identity(pcb_path) != expected_identity:
        raise _GlobalRouteConflict(f"board changed externally ({context}); refusing to write")


def _backup_status_phrase(pcb_path: str) -> str:
    """Describe whether the loop's ``.bak`` backup actually exists."""
    bak_path = pcb_path + ".bak"
    if os.path.exists(bak_path):
        return f"backup preserved at {bak_path!r}"
    return f"no backup exists at {bak_path!r}"


def _external_conflict_message(exc: BaseException, pcb_path: str) -> str:
    detail = str(exc) or exc.__class__.__name__
    backup_status = _backup_status_phrase(pcb_path)
    if "board changed externally" in detail:
        return f"{detail}; refusing to overwrite the external save; {backup_status}"
    return (
        f"board changed externally: {detail}; refusing to overwrite the "
        f"external save; {backup_status}"
    )


def _node_net_name(node: Any) -> str | None:
    """Net name of a top-level copper node, or ``None`` when absent."""
    if not isinstance(node, list) or not node:
        return None
    for sub in node[1:]:
        if isinstance(sub, list) and len(sub) >= 2 and _is_sym(sub[0], "net"):
            return _get_net_name(sub)
    return None


def _delete_copper_for_nets_sync(
    pcb_path: str,
    nets: Sequence[str],
    *,
    expected_identity: tuple[int, str] | None,
    cancel: CancelToken,
) -> tuple[tuple[int, str] | None, int, int, str | None]:
    """Remove all track/arc/via copper belonging to *nets* (atomic save).

    Returns ``(new_identity, deleted_tracks, deleted_vias, backup_path)``.
    When no copper matched nothing is written and ``backup_path`` is None.
    """
    targets = set(nets)
    check_cancel(cancel, "drc-route-loop-delete")
    data, digest = _load_with_identity_sync(pcb_path)
    if digest != expected_identity:
        raise _GlobalRouteConflict(
            "board changed externally before copper removal; refusing to write"
        )
    kept: list[Any] = []
    deleted_tracks = 0
    deleted_vias = 0
    for node in data:
        kind = None
        if isinstance(node, list) and node and isinstance(node[0], sexpdata.Symbol):
            kind = str(node[0])
        if kind in ("segment", "arc", "via") and _node_net_name(node) in targets:
            if kind == "via":
                deleted_vias += 1
            else:
                deleted_tracks += 1
            continue
        kept.append(node)
    if deleted_tracks == 0 and deleted_vias == 0:
        return expected_identity, 0, 0, None
    check_cancel(cancel, "drc-route-loop-delete")
    data[:] = kept
    if _board_identity(pcb_path) != expected_identity:
        raise _GlobalRouteConflict(
            "board changed externally before copper removal write; refusing to write"
        )
    backup_path = save_pcb(pcb_path, data)
    new_identity = _board_identity(pcb_path)
    if new_identity is None:
        raise RuntimeError("failed to fingerprint the board after writing")
    return new_identity, deleted_tracks, deleted_vias, backup_path


def _copper_node_kind(node: Any) -> str | None:
    """Return the copper-node kind (``segment``/``arc``/``via``) or ``None``."""
    if not isinstance(node, list) or not node or not isinstance(node[0], sexpdata.Symbol):
        return None
    kind = str(node[0])
    return kind if kind in _COPPER_NODE_KINDS else None


def _node_xy_pair(node: list, tag: str) -> tuple[float, float] | None:
    """Parse a ``(tag X Y)`` child of a board copper node."""
    sub = _find_sub(node, tag)
    if sub is None or len(sub) < 3:
        return None
    try:
        return (float(sub[1]), float(sub[2]))
    except (TypeError, ValueError):
        return None


def _node_layer(node: list) -> str | None:
    """Parse a copper node's ``(layer "...")`` child, if present."""
    sub = _find_sub(node, "layer")
    if sub is None or len(sub) < 2:
        return None
    return _sym(sub[1])


def _node_uuid(node: list) -> str | None:
    """Parse a copper node's ``(uuid "...")`` child, if present."""
    sub = _find_sub(node, "uuid")
    if sub is None or len(sub) < 2 or not isinstance(sub[1], str):
        return None
    return _sym(sub[1])


def _copper_node_geometry(node: Any) -> dict[str, Any] | None:
    """Geometry of a top-level ``segment``/``arc``/``via`` node.

    Returns ``None`` for non-copper nodes, nodes without a net, and
    malformed coordinate fields.  ``lines`` holds point-to-point chords used
    for point-distance tests (arcs are approximated by start-mid-end);
    ``samples`` holds representative points used for corridor tests.
    """
    kind = _copper_node_kind(node)
    if kind is None:
        return None
    net = _node_net_name(node)
    if net is None:
        return None
    geometry: dict[str, Any] = {
        "kind": kind,
        "net": net,
        "uuid": _node_uuid(node),
        "layer": None,
        "lines": [],
        "samples": [],
    }
    if kind == "segment":
        start = _node_xy_pair(node, "start")
        end = _node_xy_pair(node, "end")
        if start is None or end is None:
            return None
        geometry["layer"] = _node_layer(node)
        geometry["start"] = start
        geometry["end"] = end
        geometry["samples"] = [
            start,
            ((start[0] + end[0]) / 2.0, (start[1] + end[1]) / 2.0),
            end,
        ]
        geometry["lines"] = [(start, end)]
    elif kind == "arc":
        start = _node_xy_pair(node, "start")
        mid = _node_xy_pair(node, "mid")
        end = _node_xy_pair(node, "end")
        if start is None or mid is None or end is None:
            return None
        geometry["layer"] = _node_layer(node)
        geometry["start"] = start
        geometry["mid"] = mid
        geometry["end"] = end
        geometry["samples"] = [start, mid, end]
        geometry["lines"] = [(start, mid), (mid, end)]
    else:
        at = _node_xy_pair(node, "at")
        if at is None:
            return None
        geometry["at"] = at
        geometry["samples"] = [at]
    return geometry


def _copper_nodes(data: list[Any]) -> list[dict[str, Any]]:
    """All parseable copper nodes in *data*, with their top-level index."""
    nodes: list[dict[str, Any]] = []
    for index, node in enumerate(data):
        geometry = _copper_node_geometry(node)
        if geometry is None:
            continue
        geometry["index"] = index
        geometry["node"] = node
        nodes.append(geometry)
    return nodes


def _copper_counts_by_net(data: list[Any]) -> dict[str, int]:
    """Count copper nodes (segment/arc/via) per net."""
    counts: dict[str, int] = {}
    for node in _copper_nodes(data):
        net = node["net"]
        counts[net] = counts.get(net, 0) + 1
    return counts


def _point_segment_distance_sq(
    point: tuple[float, float], a: tuple[float, float], b: tuple[float, float]
) -> float:
    """Squared distance from *point* to the line segment ``a-b``."""
    px, py = point
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    if denom <= 1e-18:
        return (px - ax) ** 2 + (py - ay) ** 2
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
    qx, qy = ax + t * dx, ay + t * dy
    return (px - qx) ** 2 + (py - qy) ** 2


def _geometry_point_distance(geometry: dict[str, Any], point: tuple[float, float]) -> float:
    """Distance from a copper node geometry to a point."""
    best = min(((point[0] - x) ** 2 + (point[1] - y) ** 2) for x, y in geometry["samples"])
    for a, b in geometry["lines"]:
        best = min(best, _point_segment_distance_sq(point, a, b))
    return math.sqrt(best)


def _guide_cells(
    guide: dict[str, Any], map_payload: dict[str, Any] | None
) -> list[tuple[str | None, float, float, float, float]]:
    """Guide path cells as axis-aligned boxes in board millimetres."""
    if not isinstance(map_payload, dict):
        return []
    try:
        pitch = float(map_payload.get("pitch_mm", DEFAULT_PITCH_MM))
        origin = map_payload.get("origin") or [0.0, 0.0]
        origin_x, origin_y = float(origin[0]), float(origin[1])
    except (TypeError, ValueError, IndexError):
        return []
    if not math.isfinite(pitch) or pitch <= 0.0:
        return []
    cells: list[tuple[str | None, float, float, float, float]] = []
    for node in guide.get("path") or []:
        if not isinstance(node, dict):
            continue
        try:
            col = int(node["col"])
            row = int(node["row"])
        except (KeyError, TypeError, ValueError):
            continue
        layer = node.get("layer")
        layer = str(layer) if isinstance(layer, str) else None
        x0 = origin_x + col * pitch
        y0 = origin_y + row * pitch
        cells.append((layer, x0, y0, x0 + pitch, y0 + pitch))
    return cells


def _point_to_cells_distance(
    point: tuple[float, float],
    layer: str | None,
    cells: list[tuple[str | None, float, float, float, float]],
    pitch: float,
) -> float:
    """Euclidean distance from a point to the nearest guide cell box."""
    best = math.inf
    px, py = point
    for cell_layer, x0, y0, x1, y1 in cells:
        dx = max(x0 - px, 0.0, px - x1)
        dy = max(y0 - py, 0.0, py - y1)
        distance = math.hypot(dx, dy)
        if layer is not None and cell_layer is not None and layer != cell_layer:
            distance += pitch * 0.01
        best = min(best, distance)
    return best


def _geometry_to_cells_distance(
    geometry: dict[str, Any],
    cells: list[tuple[str | None, float, float, float, float]],
    pitch: float,
) -> float:
    """Distance from a copper node to a guide corridor."""
    layer = geometry.get("layer")
    return min(
        _point_to_cells_distance(point, layer, cells, pitch) for point in geometry["samples"]
    )


def _as_finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _violation_geometry_points(
    violation: dict[str, Any], net: str
) -> tuple[list[tuple[float, float]], list[str]]:
    """Extract geometry points and item UUIDs belonging to *net*."""
    points: list[tuple[float, float]] = []
    uuids: list[str] = []
    for item in violation.get("items") or []:
        if not isinstance(item, dict):
            continue
        description = item.get("description")
        if isinstance(description, str):
            match = _NET_BRACKET_RE.search(description)
            if match is not None:
                item_net = match.group(1)
                if item_net.strip().lower() not in _IGNORED_NET_TOKENS and item_net != net:
                    continue
        uuid_value = item.get("uuid")
        if isinstance(uuid_value, str) and uuid_value:
            uuids.append(uuid_value)
        x = _as_finite_number(item.get("x"))
        y = _as_finite_number(item.get("y"))
        if x is not None and y is not None:
            points.append((x, y))
    pos = violation.get("pos")
    if isinstance(pos, dict):
        x = _as_finite_number(pos.get("x"))
        y = _as_finite_number(pos.get("y"))
        if x is not None and y is not None:
            points.append((x, y))
    elif isinstance(pos, (list, tuple)) and len(pos) >= 2:
        x = _as_finite_number(pos[0])
        y = _as_finite_number(pos[1])
        if x is not None and y is not None:
            points.append((x, y))
    return points, uuids


def _parse_board_bytes(payload: bytes) -> list[Any]:
    """Parse snapshot bytes with the same parser as the board file loader."""
    return sexpdata.loads(payload.decode("utf-8"))


def _retained_copper_evidence(
    copper_nodes: list[dict[str, Any]],
    nets: Sequence[str],
    deleted_indices: set[int],
) -> dict[str, Any]:
    """Counts and node descriptors for copper kept on reworked nets."""
    target_nets = set(nets)
    by_net = {net: {"segments": 0, "arcs": 0, "vias": 0} for net in sorted(target_nets)}
    counts = {"segments": 0, "arcs": 0, "vias": 0}
    nodes: list[str] = []
    for geometry in copper_nodes:
        if geometry["net"] not in target_nets or geometry["index"] in deleted_indices:
            continue
        kind = geometry["kind"]
        key = "vias" if kind == "via" else ("arcs" if kind == "arc" else "segments")
        counts[key] += 1
        by_net[geometry["net"]][key] += 1
        nodes.append(sexpdata.dumps(geometry["node"]))
    return {
        "segments": counts["segments"],
        "arcs": counts["arcs"],
        "vias": counts["vias"],
        "by_net": by_net,
        "nodes": nodes,
    }


def _guide_key(guide: dict[str, Any]) -> tuple[str, str, str, str, str]:
    """Canonical key for a Stage-B subnet guide entry."""
    from_entry = guide.get("from") if isinstance(guide.get("from"), dict) else {}
    to_entry = guide.get("to") if isinstance(guide.get("to"), dict) else {}
    return (
        str(guide.get("net")),
        str(from_entry.get("ref")),
        str(from_entry.get("pad")),
        str(to_entry.get("ref")),
        str(to_entry.get("pad")),
    )


def _guides_by_net(result: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Group successful subnet guides from a route result by net."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in result.get("subnets", []) or []:
        if not isinstance(entry, dict):
            continue
        net = entry.get("net")
        if not isinstance(net, str):
            continue
        if not isinstance(entry.get("from"), dict) or not isinstance(entry.get("to"), dict):
            continue
        grouped.setdefault(net, []).append(entry)
    return grouped


def _attribute_net_rework(
    net: str,
    net_nodes: list[dict[str, Any]],
    violations: list[dict[str, Any]],
    guides: list[dict[str, Any]],
    map_payload: dict[str, Any] | None,
    options: dict[str, Any],
) -> tuple[list[dict[str, Any]] | None, set[int] | None, str | None]:
    """Attribute *net*'s violations to canonical branches/subnets.

    Returns ``(subnet_filter, delete_indices, reason)``.  When the
    attribution is reliable the first two are populated and ``reason`` is
    ``None``; otherwise both are ``None`` and ``reason`` explains the
    fallback to full-net rework.
    """
    if not net_nodes:
        return None, None, "no copper found for the net"
    if not guides:
        return None, None, "no subnet guide to attribute the violation"
    pitch = (
        float(map_payload.get("pitch_mm", DEFAULT_PITCH_MM))
        if isinstance(map_payload, dict)
        else DEFAULT_PITCH_MM
    )
    if not math.isfinite(pitch) or pitch <= 0.0:
        pitch = DEFAULT_PITCH_MM
    track_width = float(options.get("track_width_mm", 0.25))
    clearance = float(options.get("clearance_mm", 0.2))
    point_tol = max(pitch, clearance * 2.0, track_width * 2.0)
    subnet_tol = max(pitch * 2.0, clearance * 4.0, track_width * 4.0)

    points: list[tuple[float, float]] = []
    uuids: list[str] = []
    for violation in violations:
        if net not in (violation.get("nets") or []):
            continue
        violation_points, violation_uuids = _violation_geometry_points(violation, net)
        points.extend(violation_points)
        uuids.extend(violation_uuids)
    if not points and not uuids:
        return None, None, "violation has no geometry for the net"

    node_by_index = {geometry["index"]: geometry for geometry in net_nodes}
    uuid_map = {
        geometry["uuid"]: geometry
        for geometry in net_nodes
        if isinstance(geometry.get("uuid"), str) and geometry["uuid"]
    }
    offending: set[int] = set()
    for uuid_value in uuids:
        matched = uuid_map.get(uuid_value)
        if matched is not None:
            offending.add(matched["index"])
    for point in points:
        nearest = min(net_nodes, key=lambda geometry: _geometry_point_distance(geometry, point))
        if _geometry_point_distance(nearest, point) <= point_tol:
            offending.add(nearest["index"])
    if not offending:
        return None, None, "violation geometry did not match the net's copper"

    guide_entries: list[
        tuple[dict[str, Any], list[tuple[str | None, float, float, float, float]]]
    ] = []
    for guide in guides:
        cells = _guide_cells(guide, map_payload)
        if cells:
            guide_entries.append((guide, cells))
    if not guide_entries:
        return None, None, "no usable subnet guide corridor"

    offending_guides: set[int] = set()
    for index in offending:
        geometry = node_by_index[index]
        distances = [
            _geometry_to_cells_distance(geometry, cells, pitch) for _guide, cells in guide_entries
        ]
        best_index = min(range(len(distances)), key=lambda i: (distances[i], i))
        if distances[best_index] > subnet_tol:
            return None, None, "violation copper is not near a subnet corridor"
        offending_guides.add(best_index)

    delete_indices: set[int] = set(offending)
    for geometry in net_nodes:
        if geometry["index"] in delete_indices:
            continue
        distances = [
            _geometry_to_cells_distance(geometry, cells, pitch) for _guide, cells in guide_entries
        ]
        minimum = min(distances)
        nearest = [i for i, distance in enumerate(distances) if distance <= minimum + 1e-9]
        clean_nearest = [i for i in nearest if i not in offending_guides]
        chosen = clean_nearest[0] if clean_nearest else nearest[0]
        if chosen in offending_guides and minimum <= subnet_tol:
            delete_indices.add(geometry["index"])

    subnet_filter: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str, str, str]] = set()
    for guide_index in sorted(offending_guides):
        guide = guide_entries[guide_index][0]
        key = _guide_key(guide)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        subnet_filter.append(
            {
                "net": net,
                "from": dict(guide["from"]),
                "to": dict(guide["to"]),
            }
        )
    return subnet_filter, delete_indices, None


def _plan_rework_scope(
    round_data: list[Any],
    reworked: Sequence[str],
    violations: list[dict[str, Any]],
    guides_by_net: dict[str, list[dict[str, Any]]],
    map_payload: dict[str, Any] | None,
    options: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Plan subnet/branch-scoped rework for *reworked* nets, or fall back."""
    copper_nodes = _copper_nodes(round_data)
    all_delete: set[int] = set()
    subnet_filter: list[dict[str, Any]] = []
    for net in reworked:
        net_nodes = [geometry for geometry in copper_nodes if geometry["net"] == net]
        filters, delete_indices, reason = _attribute_net_rework(
            net,
            net_nodes,
            violations,
            guides_by_net.get(net, []),
            map_payload,
            options,
        )
        if reason is not None:
            return None, f"net {net!r}: {reason}"
        if filters is None or delete_indices is None:
            return None, f"net {net!r}: subnet attribution produced no copper plan"
        subnet_filter.extend(filters)
        all_delete.update(delete_indices)
    return (
        {
            "subnet_filter": subnet_filter,
            "delete_indices": sorted(all_delete),
            "retained_copper": _retained_copper_evidence(copper_nodes, reworked, all_delete),
        },
        None,
    )


def _delete_copper_indices_sync(
    pcb_path: str,
    indices: Sequence[int],
    *,
    expected_identity: tuple[int, str] | None,
    cancel: CancelToken,
) -> tuple[tuple[int, str] | None, int, int, str | None]:
    """Remove the top-level copper nodes at *indices* (atomic save)."""
    targets = set(indices)
    check_cancel(cancel, "drc-route-loop-delete")
    data, digest = _load_with_identity_sync(pcb_path)
    if digest != expected_identity:
        raise _GlobalRouteConflict(
            "board changed externally before copper removal; refusing to write"
        )
    kept: list[Any] = []
    deleted_tracks = 0
    deleted_vias = 0
    for index, node in enumerate(data):
        if index in targets and _copper_node_kind(node) is not None:
            kind = _copper_node_kind(node)
            if kind == "via":
                deleted_vias += 1
            else:
                deleted_tracks += 1
            continue
        kept.append(node)
    if deleted_tracks == 0 and deleted_vias == 0:
        return expected_identity, 0, 0, None
    check_cancel(cancel, "drc-route-loop-delete")
    data[:] = kept
    if _board_identity(pcb_path) != expected_identity:
        raise _GlobalRouteConflict(
            "board changed externally before copper removal write; refusing to write"
        )
    backup_path = save_pcb(pcb_path, data)
    new_identity = _board_identity(pcb_path)
    if new_identity is None:
        raise RuntimeError("failed to fingerprint the board after writing")
    return new_identity, deleted_tracks, deleted_vias, backup_path


def _restore_copper_for_nets_sync(
    pcb_path: str,
    nets: Sequence[str],
    *,
    source_bytes: bytes,
    expected_identity: tuple[int, str] | None,
    cancel: CancelToken,
) -> tuple[tuple[int, str] | None, int, int, str | None]:
    """Restore *nets*' copper from a snapshot, replacing current copper.

    Used when a rework round leaves a previously routed net unrouted or
    copper-less.  Only the named nets' copper is replaced; all other board
    content (including other nets' copper, footprints and zones) is kept.
    """
    targets = set(nets)
    check_cancel(cancel, "drc-route-loop-restore")
    data, digest = _load_with_identity_sync(pcb_path)
    if digest != expected_identity:
        raise _GlobalRouteConflict(
            "board changed externally before failed-net restore; refusing to write"
        )
    source_data = _parse_board_bytes(source_bytes)
    source_nodes = [
        node
        for node in source_data
        if _copper_node_kind(node) is not None and _node_net_name(node) in targets
    ]
    required: dict[str, int] = {}
    for node in source_nodes:
        signature = sexpdata.dumps(node)
        required[signature] = required.get(signature, 0) + 1
    kept: list[Any] = []
    dropped = 0
    for node in data:
        if _copper_node_kind(node) is not None and _node_net_name(node) in targets:
            signature = sexpdata.dumps(node)
            if required.get(signature, 0) > 0:
                required[signature] -= 1
                kept.append(node)
            else:
                dropped += 1
            continue
        kept.append(node)
    appended: list[Any] = []
    for node in source_nodes:
        signature = sexpdata.dumps(node)
        if required.get(signature, 0) > 0:
            appended.append(node)
            required[signature] -= 1
    if dropped == 0 and not appended:
        return expected_identity, 0, 0, None
    kept.extend(appended)
    restored_tracks = sum(1 for node in appended if _copper_node_kind(node) != "via")
    restored_vias = sum(1 for node in appended if _copper_node_kind(node) == "via")
    check_cancel(cancel, "drc-route-loop-restore")
    data[:] = kept
    if _board_identity(pcb_path) != expected_identity:
        raise _GlobalRouteConflict(
            "board changed externally before failed-net restore write; refusing to write"
        )
    backup_path = save_pcb(pcb_path, data)
    new_identity = _board_identity(pcb_path)
    if new_identity is None:
        raise RuntimeError("failed to fingerprint the board after writing")
    return new_identity, restored_tracks, restored_vias, backup_path


def _failed_rework_nets(
    current_data: list[Any],
    reworked: Sequence[str],
    rework_result: dict[str, Any],
    routed_baseline: set[str],
) -> set[str]:
    """Nets whose round re-route failed or that ended copper-less."""
    failed: set[str] = set()
    for entry in rework_result.get("unrouted", []) or []:
        if isinstance(entry, dict) and isinstance(entry.get("net"), str):
            failed.add(entry["net"])
    successful = {
        entry.get("net")
        for entry in rework_result.get("subnets", []) or []
        if isinstance(entry, dict) and isinstance(entry.get("net"), str)
    }
    for net in reworked:
        if net not in successful:
            failed.add(net)
    counts = _copper_counts_by_net(current_data)
    for net in routed_baseline:
        if counts.get(net, 0) <= 0:
            failed.add(net)
    return failed


def _update_guides_after_round(
    current_guides: dict[str, list[dict[str, Any]]],
    reworked: Sequence[str],
    rework_result: dict[str, Any],
    failed_nets: set[str],
    scope: str,
    subnet_filter: list[dict[str, Any]] | None,
) -> None:
    """Merge newly routed subnet guides into the loop's guide state."""
    new_by_net = _guides_by_net(rework_result)
    filter_keys = {_guide_key(entry) for entry in (subnet_filter or []) if isinstance(entry, dict)}
    for net in reworked:
        if net in failed_nets:
            continue
        new_entries = new_by_net.get(net, [])
        if scope == "net":
            if new_entries:
                current_guides[net] = new_entries
            continue
        existing = current_guides.get(net, [])
        new_keys = {_guide_key(entry) for entry in new_entries}
        kept = [
            entry
            for entry in existing
            if _guide_key(entry) not in filter_keys and _guide_key(entry) not in new_keys
        ]
        current_guides[net] = kept + new_entries


def _choose_final_state(states: list[dict[str, Any]], on_exhausted: str) -> dict[str, Any]:
    """Pick the state to write back at loop end.

    Clean eligible states always win (earliest first).  Otherwise the
    exhaustion policy applies: ``best`` picks fewest classified violations
    with earlier-round tie-break, ``last`` picks the last eligible completed
    state, and ``initial`` picks the initial routed state (round 0).
    """
    eligible = [state for state in states if state.get("eligible", True)]
    if not eligible:
        eligible = [states[0]]
    clean = [state for state in eligible if not state.get("violations")]
    if clean:
        return min(clean, key=lambda state: state["round"])
    if on_exhausted == "initial":
        return min(eligible, key=lambda state: state["round"])
    if on_exhausted == "last":
        return max(eligible, key=lambda state: state["round"])
    return min(eligible, key=lambda state: (len(state.get("violations", [])), state["round"]))


def _route_subset_sync(
    pcb_path: str,
    *,
    nets: list[str] | None,
    job_options: dict[str, Any],
    guide_retry_limit: int,
    expected_identity: tuple[int, str] | None,
    pres_fac_init: float,
    history: list[dict[str, Any]] | None,
    cancel: CancelToken,
    subnet_filter: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], tuple[int, str] | None]:
    """Run Stage A/B/C for *nets* against the current board contents.

    When *subnet_filter* is given, only those canonical subnet(s) are
    assigned and refined; the rest of the board's copper is untouched.
    """
    check_cancel(cancel, "drc-route-loop-route")
    tree, digest = _load_with_identity_sync(pcb_path)
    if digest != expected_identity:
        raise _GlobalRouteConflict(
            "board changed externally before routing round; refusing to write"
        )
    map_options = {
        key: job_options[key]
        for key in ("pitch_mm", "track_width_mm", "clearance_mm")
        if key in job_options
    }
    map_payload = build_congestion_map(pcb_path, data=tree, cancel=cancel, **map_options)
    check_cancel(cancel, "drc-route-loop-route")
    assign_options = {
        key: value for key, value in job_options.items() if key != "guide_retry_limit"
    }
    assign_options["pres_fac_init"] = pres_fac_init
    job = _GlobalRouteJob(
        job_id=uuid.uuid4().hex,
        pcb_path=pcb_path,
        nets=nets,
        dry_run=False,
        options=job_options,
        net_selection="all_multi_pad_nets" if nets is None else "explicit",
        final_identity=expected_identity,
    )
    assign_kwargs = dict(assign_options)
    if subnet_filter is not None:
        assign_kwargs["subnet_filter"] = subnet_filter
    assignment = assign_subnets(
        pcb_path,
        nets=nets,
        data=tree,
        cancel=cancel,
        congestion_map=map_payload,
        progress=None,
        history=history,
        **assign_kwargs,
    )
    check_cancel(cancel, "drc-route-loop-route")
    result, records = _refine_global_route(
        job.job_id,
        job,
        pre_job_tree=tree,
        pre_job_identity=expected_identity,
        map_payload=map_payload,
        assignment=assignment,
        guide_retry_limit=guide_retry_limit,
        assign_options=assign_options,
        cancel=cancel,
    )
    new_identity = job.final_identity if job.final_identity is not None else expected_identity
    return result, records, new_identity


def _run_drc_classified(pcb_path: str, cancel: CancelToken) -> list[dict[str, Any]]:
    check_cancel(cancel, "drc-route-loop-drc")
    drc = run_drc_headless(pcb_path)
    check_cancel(cancel, "drc-route-loop-drc-after")
    if not drc.get("success"):
        raise RuntimeError(f"DRC failed: {drc.get('error', 'unknown error')}")
    return classify_copper_violations(drc.get("violations", []))


def _loop_result(
    pcb_path: str,
    *,
    drc_clean: bool,
    halted_reason: str,
    halted_detail: str | None,
    rounds: list[dict[str, Any]],
    remaining_violations: list[dict[str, Any]],
    backup_path: str | None,
    error: str | None,
    max_rework_rounds: int,
    max_seconds: float,
    started: float,
    initial_route: dict[str, Any] | None = None,
    selected_round: int | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "pcb_path": pcb_path,
        "drc_clean": drc_clean,
        "halted_reason": halted_reason,
        "halted_detail": halted_detail,
        "rounds": rounds,
        "remaining_violations": remaining_violations,
        "selected_round": selected_round,
        "backup_path": backup_path,
        "error": error,
        "max_rework_rounds": max_rework_rounds,
        "max_seconds": max_seconds,
        "elapsed_seconds": max(0.0, time.monotonic() - started),
    }
    if initial_route is not None:
        result["initial_route"] = initial_route
    return result


def _rollback_round(
    pcb_path: str,
    *,
    pre_bytes: bytes,
    pre_bak_bytes: bytes | None,
    current_identity: tuple[int, str] | None,
    wrote: bool,
) -> str | None:
    """Restore the round-start snapshot; return conflict/error text on failure.

    When nothing was written the board is left untouched.  If an external
    writer changed the board since our last write, no rollback is performed
    and a conflict description is returned.
    """
    if not wrote:
        return None
    if _board_identity(pcb_path) != current_identity:
        return _external_conflict_message(
            _GlobalRouteConflict("board changed externally during rollback; board left untouched"),
            pcb_path,
        )
    try:
        _rollback_stage_c(pcb_path, pre_bytes, pre_bak_bytes)
    except Exception as exc:  # noqa: BLE001 - report rollback failure
        return f"failed to rollback the current round: {exc}"
    return None


def _run_drc_route_loop_sync(
    pcb_path: str,
    nets: list[str] | None,
    options: dict[str, Any],
    max_rework_rounds: int,
    max_seconds: float,
    *,
    cancel: CancelToken | None = None,
    cli_preflight_done: bool = False,
    started: float | None = None,
    on_exhausted: str = "best",
) -> dict[str, Any]:
    """Synchronous worker for ``pcb_route_drc_loop``.

    Called from a worker thread while the per-board route lock is held.
    Returns the structured loop result; cancellation via ``cancel`` and
    failures are returned structurally (never raised).  The current round
    is rolled back to its exact start bytes and ``.bak`` state; completed
    earlier rounds are kept.  ``started`` is the tool call's
    ``time.monotonic()`` timestamp (recorded before preflight and lock
    wait); when omitted the worker starts its own clock.

    ``on_exhausted`` selects the state written back when the round/time
    budget is exhausted without a clean DRC: ``"best"`` (default) picks the
    fewest classified copper violations with earlier-round tie-break,
    ``"last"`` picks the last eligible completed state, and ``"initial"``
    picks the initial routed state (round 0).  A clean eligible state is
    always selected regardless of the policy.
    """
    token = cancel or CancelToken()
    if started is None:
        started = time.monotonic()
    rounds: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    last_backup: str | None = None
    current_history: list[dict[str, Any]] = []
    current_guides: dict[str, list[dict[str, Any]]] = {}
    current_map_payload: dict[str, Any] | None = None
    routed_baseline: set[str] = set()
    states: list[dict[str, Any]] = []

    if not isinstance(on_exhausted, str) or on_exhausted not in _ON_EXHAUSTED_POLICIES:
        return _loop_result(
            pcb_path,
            drc_clean=False,
            halted_reason="error",
            halted_detail="invalid_arguments",
            rounds=[],
            remaining_violations=[],
            backup_path=None,
            error="on_exhausted must be one of 'best', 'last', or 'initial'",
            max_rework_rounds=max_rework_rounds,
            max_seconds=max_seconds,
            started=started,
        )

    if not cli_preflight_done:
        unavailable = _kicad_cli_unavailable_reason()
        if unavailable:
            return _loop_result(
                pcb_path,
                drc_clean=False,
                halted_reason="error",
                halted_detail="kicad_cli_unavailable",
                rounds=[],
                remaining_violations=[],
                backup_path=None,
                error=unavailable,
                max_rework_rounds=max_rework_rounds,
                max_seconds=max_seconds,
                started=started,
            )

    try:
        validated = _validate_global_route_options(options)
    except ValueError as exc:
        return _loop_result(
            pcb_path,
            drc_clean=False,
            halted_reason="error",
            halted_detail="invalid_options",
            rounds=[],
            remaining_violations=[],
            backup_path=None,
            error=str(exc),
            max_rework_rounds=max_rework_rounds,
            max_seconds=max_seconds,
            started=started,
        )

    guide_retry_limit = int(validated.get("guide_retry_limit", DEFAULT_GUIDE_RETRY_LIMIT))
    initial_route_summary: dict[str, Any] | None = None
    current_identity: tuple[int, str] | None = None
    try:
        init_pre_bytes, init_pre_bak = _snapshot_round_snapshot(pcb_path)
        init_wrote = False
        init_identity: tuple[int, str] | None = None
        try:
            check_cancel(token, "drc-route-loop")
            _, init_identity = _load_with_identity_sync(pcb_path)
            if init_identity is None:
                raise RuntimeError("could not fingerprint the board before routing")
            current_identity = init_identity
            result, _records, routed_identity = _route_subset_sync(
                pcb_path,
                nets=nets,
                job_options=validated,
                guide_retry_limit=guide_retry_limit,
                expected_identity=current_identity,
                pres_fac_init=_pres_fac_for_round(validated, 0),
                history=current_history,
                cancel=token,
            )
            routable_order = _initial_net_order(nets, result)
            initial_route_summary = {
                "selected_nets": routable_order,
                "subnets": len(result.get("subnets", []) or []),
                "unrouted": len(result.get("unrouted", []) or []),
                "iterations": result.get("iterations", 0),
                "converged": result.get("converged", False),
                "all_routed": result.get("all_routed", False),
            }
            current_identity = routed_identity
            if current_identity != init_identity:
                init_wrote = True
                last_backup = pcb_path + ".bak"
            if isinstance(result.get("history"), list):
                current_history = result["history"]
            current_guides = _guides_by_net(result)
            if isinstance(result.get("congestion_map"), dict):
                current_map_payload = result["congestion_map"]
            _require_board_identity(pcb_path, current_identity, "after initial routing")
            initial_data, initial_digest = _load_with_identity_sync(pcb_path)
            if initial_digest != current_identity:
                raise _GlobalRouteConflict(
                    "board changed externally after initial routing; refusing to continue"
                )
            initial_unrouted = {
                entry["net"]
                for entry in result.get("unrouted", []) or []
                if isinstance(entry, dict) and isinstance(entry.get("net"), str)
            }
            initial_copper_nets = set(_copper_counts_by_net(initial_data))
            routed_baseline = {
                net
                for net in routable_order
                if net in initial_copper_nets and net not in initial_unrouted
            }
            check_cancel(token, "drc-route-loop")
            violations = _run_drc_classified(pcb_path, token)
            remaining = violations
            _require_board_identity(pcb_path, current_identity, "after initial DRC")
        except RouteCancelled:
            rollback_error = _rollback_round(
                pcb_path,
                pre_bytes=init_pre_bytes,
                pre_bak_bytes=init_pre_bak,
                current_identity=current_identity,
                wrote=init_wrote,
            )
            if rollback_error is not None:
                return _loop_result(
                    pcb_path,
                    drc_clean=False,
                    halted_reason="error",
                    halted_detail="external_conflict_or_rollback_failed",
                    rounds=[],
                    remaining_violations=remaining,
                    backup_path=last_backup if init_wrote else None,
                    error=rollback_error,
                    max_rework_rounds=max_rework_rounds,
                    max_seconds=max_seconds,
                    started=started,
                    initial_route=initial_route_summary,
                )
            return _loop_result(
                pcb_path,
                drc_clean=False,
                halted_reason="cancelled",
                halted_detail="cancelled",
                rounds=[],
                remaining_violations=remaining,
                backup_path=None if init_wrote else last_backup,
                error=None,
                max_rework_rounds=max_rework_rounds,
                max_seconds=max_seconds,
                started=started,
                initial_route=initial_route_summary,
            )
        except _GlobalRouteConflict as exc:
            return _loop_result(
                pcb_path,
                drc_clean=False,
                halted_reason="error",
                halted_detail="external_conflict",
                rounds=[],
                remaining_violations=remaining,
                backup_path=last_backup,
                error=_external_conflict_message(exc, pcb_path),
                max_rework_rounds=max_rework_rounds,
                max_seconds=max_seconds,
                started=started,
                initial_route=initial_route_summary,
            )
        except Exception as exc:  # noqa: BLE001 - structured failure result
            rollback_error = _rollback_round(
                pcb_path,
                pre_bytes=init_pre_bytes,
                pre_bak_bytes=init_pre_bak,
                current_identity=current_identity,
                wrote=init_wrote,
            )
            message = rollback_error or str(exc)
            return _loop_result(
                pcb_path,
                drc_clean=False,
                halted_reason="error",
                halted_detail="initial_route_failed",
                rounds=[],
                remaining_violations=remaining,
                backup_path=None if (init_wrote and rollback_error is None) else last_backup,
                error=message,
                max_rework_rounds=max_rework_rounds,
                max_seconds=max_seconds,
                started=started,
                initial_route=initial_route_summary,
            )

        states.append(
            {
                "round": 0,
                "violations": violations,
                "bytes": None,
                "bak": None,
                "eligible": True,
            }
        )
        if not violations:
            return _loop_result(
                pcb_path,
                drc_clean=True,
                halted_reason="clean",
                halted_detail=None,
                rounds=[],
                remaining_violations=[],
                backup_path=last_backup,
                error=None,
                max_rework_rounds=max_rework_rounds,
                max_seconds=max_seconds,
                started=started,
                initial_route=initial_route_summary,
                selected_round=0,
            )

        halted_reason = "max_rounds"
        halted_detail: str | None = "round_budget"
        for rework_index in range(1, max_rework_rounds + 1):
            if time.monotonic() - started >= max_seconds:
                halted_reason = "max_rounds"
                halted_detail = "time_budget"
                break
            reworked = _reworked_nets_for(violations, routable_order)
            if not reworked:
                halted_reason = "max_rounds"
                halted_detail = "no_actionable_violations"
                break
            pre_bytes, pre_bak_bytes = _snapshot_round_snapshot(pcb_path)
            backup_before_round = last_backup
            round_wrote = False
            deleted_tracks = 0
            deleted_vias = 0
            pres_fac_used = _pres_fac_for_round(validated, rework_index)
            scope = "net"
            scope_reason: str | None = None
            retained_copper: dict[str, Any] = {
                "segments": 0,
                "arcs": 0,
                "vias": 0,
                "by_net": {net: {"segments": 0, "arcs": 0, "vias": 0} for net in sorted(reworked)},
                "nodes": [],
            }
            rework_subnet_filter: list[dict[str, Any]] | None = None
            failed_nets: set[str] = set()
            restored_nets: set[str] = set()
            restored_tracks = 0
            restored_vias = 0
            round_eligible = True
            try:
                _require_board_identity(pcb_path, current_identity, "before rework round")
                if states and states[-1]["bytes"] is None:
                    states[-1]["bytes"] = pre_bytes
                    states[-1]["bak"] = pre_bak_bytes
                check_cancel(token, "drc-route-loop")
                round_data = _parse_board_bytes(pre_bytes)
                plan, reason = _plan_rework_scope(
                    round_data,
                    reworked,
                    violations,
                    current_guides,
                    current_map_payload,
                    validated,
                )
                if plan is not None:
                    scope = "subnet"
                    scope_reason = None
                    rework_subnet_filter = plan["subnet_filter"]
                    retained_copper = plan["retained_copper"]
                    (
                        current_identity,
                        deleted_tracks,
                        deleted_vias,
                        delete_backup,
                    ) = _delete_copper_indices_sync(
                        pcb_path,
                        plan["delete_indices"],
                        expected_identity=current_identity,
                        cancel=token,
                    )
                else:
                    scope = "net"
                    scope_reason = reason
                    round_nodes = _copper_nodes(round_data)
                    all_round_deleted = {
                        geometry["index"]
                        for geometry in round_nodes
                        if geometry["net"] in set(reworked)
                    }
                    retained_copper = _retained_copper_evidence(
                        round_nodes, reworked, all_round_deleted
                    )
                    (
                        current_identity,
                        deleted_tracks,
                        deleted_vias,
                        delete_backup,
                    ) = _delete_copper_for_nets_sync(
                        pcb_path,
                        reworked,
                        expected_identity=current_identity,
                        cancel=token,
                    )
                if delete_backup is not None:
                    round_wrote = True
                    last_backup = delete_backup
                _require_board_identity(pcb_path, current_identity, "after copper removal")
                check_cancel(token, "drc-route-loop")
                pre_refine_identity = current_identity
                route_kwargs: dict[str, Any] = {
                    "nets": list(reworked),
                    "job_options": validated,
                    "guide_retry_limit": guide_retry_limit,
                    "expected_identity": current_identity,
                    "pres_fac_init": pres_fac_used,
                    "history": current_history,
                    "cancel": token,
                }
                if rework_subnet_filter is not None:
                    route_kwargs["subnet_filter"] = rework_subnet_filter
                rework_result, _rework_records, new_identity = _route_subset_sync(
                    pcb_path,
                    **route_kwargs,
                )
                if new_identity != pre_refine_identity:
                    round_wrote = True
                    last_backup = pcb_path + ".bak"
                current_identity = new_identity
                if isinstance(rework_result.get("history"), list):
                    current_history = rework_result["history"]
                _require_board_identity(pcb_path, current_identity, "after rework routing")
                current_data, current_digest = _load_with_identity_sync(pcb_path)
                if current_digest != current_identity:
                    raise _GlobalRouteConflict(
                        "board changed externally after rework routing; refusing to continue"
                    )
                failed_nets = _failed_rework_nets(
                    current_data, reworked, rework_result, routed_baseline
                )
                if failed_nets:
                    (
                        current_identity,
                        restored_tracks,
                        restored_vias,
                        restore_backup,
                    ) = _restore_copper_for_nets_sync(
                        pcb_path,
                        sorted(failed_nets),
                        source_bytes=pre_bytes,
                        expected_identity=current_identity,
                        cancel=token,
                    )
                    if restore_backup is not None:
                        round_wrote = True
                        last_backup = restore_backup
                    restored_nets = set(failed_nets)
                    _require_board_identity(pcb_path, current_identity, "after failed-net restore")
                _update_guides_after_round(
                    current_guides,
                    reworked,
                    rework_result,
                    failed_nets,
                    scope,
                    rework_subnet_filter,
                )
                if isinstance(rework_result.get("congestion_map"), dict):
                    current_map_payload = rework_result["congestion_map"]
                check_cancel(token, "drc-route-loop")
                violations_after = _run_drc_classified(pcb_path, token)
                remaining = violations_after
                _require_board_identity(pcb_path, current_identity, "after rework DRC")
                post_data, post_digest = _load_with_identity_sync(pcb_path)
                if post_digest != current_identity:
                    raise _GlobalRouteConflict(
                        "board changed externally after rework DRC; refusing to continue"
                    )
                post_counts = _copper_counts_by_net(post_data)
                round_eligible = not failed_nets and all(
                    post_counts.get(net, 0) > 0 for net in routed_baseline
                )
                routed_baseline.update(
                    net
                    for net in reworked
                    if net not in failed_nets and post_counts.get(net, 0) > 0
                )
            except RouteCancelled:
                rollback_error = _rollback_round(
                    pcb_path,
                    pre_bytes=pre_bytes,
                    pre_bak_bytes=pre_bak_bytes,
                    current_identity=current_identity,
                    wrote=round_wrote,
                )
                if rollback_error is not None:
                    return _loop_result(
                        pcb_path,
                        drc_clean=False,
                        halted_reason="error",
                        halted_detail="external_conflict_or_rollback_failed",
                        rounds=rounds,
                        remaining_violations=remaining,
                        backup_path=last_backup,
                        error=rollback_error,
                        max_rework_rounds=max_rework_rounds,
                        max_seconds=max_seconds,
                        started=started,
                        initial_route=initial_route_summary,
                    )
                if round_wrote:
                    last_backup = backup_before_round
                return _loop_result(
                    pcb_path,
                    drc_clean=False,
                    halted_reason="cancelled",
                    halted_detail="cancelled",
                    rounds=rounds,
                    remaining_violations=remaining,
                    backup_path=last_backup,
                    error=None,
                    max_rework_rounds=max_rework_rounds,
                    max_seconds=max_seconds,
                    started=started,
                    initial_route=initial_route_summary,
                )
            except _GlobalRouteConflict as exc:
                return _loop_result(
                    pcb_path,
                    drc_clean=False,
                    halted_reason="error",
                    halted_detail="external_conflict",
                    rounds=rounds,
                    remaining_violations=remaining,
                    backup_path=last_backup,
                    error=_external_conflict_message(exc, pcb_path),
                    max_rework_rounds=max_rework_rounds,
                    max_seconds=max_seconds,
                    started=started,
                    initial_route=initial_route_summary,
                )
            except Exception as exc:  # noqa: BLE001 - structured failure result
                rollback_error = _rollback_round(
                    pcb_path,
                    pre_bytes=pre_bytes,
                    pre_bak_bytes=pre_bak_bytes,
                    current_identity=current_identity,
                    wrote=round_wrote,
                )
                if rollback_error is None and round_wrote:
                    last_backup = backup_before_round
                return _loop_result(
                    pcb_path,
                    drc_clean=False,
                    halted_reason="error",
                    halted_detail="rework_round_failed",
                    rounds=rounds,
                    remaining_violations=remaining,
                    backup_path=last_backup,
                    error=rollback_error or str(exc),
                    max_rework_rounds=max_rework_rounds,
                    max_seconds=max_seconds,
                    started=started,
                    initial_route=initial_route_summary,
                )

            round_entry: dict[str, Any] = {
                "round": rework_index,
                "violations_before": violations,
                "violations_after": violations_after,
                "reworked_nets": reworked,
                "deleted_tracks": deleted_tracks,
                "deleted_vias": deleted_vias,
                "pres_fac_used": pres_fac_used,
                "rework_scope": scope,
                "rework_scope_reason": scope_reason,
                "retained_copper": retained_copper,
                "failed_nets": sorted(failed_nets),
                "restored_nets": sorted(restored_nets),
            }
            if restored_tracks or restored_vias:
                round_entry["restored_tracks"] = restored_tracks
                round_entry["restored_vias"] = restored_vias
            if rework_subnet_filter is not None:
                round_entry["reworked_subnets"] = [
                    {
                        "net": entry["net"],
                        "from": dict(entry["from"]),
                        "to": dict(entry["to"]),
                    }
                    for entry in rework_subnet_filter
                ]
            rounds.append(round_entry)
            states.append(
                {
                    "round": rework_index,
                    "violations": violations_after,
                    "bytes": None,
                    "bak": None,
                    "eligible": round_eligible,
                }
            )
            violations = violations_after
            if not violations and round_eligible:
                halted_reason = "clean"
                halted_detail = None
                break
        else:
            halted_reason = "max_rounds"
            halted_detail = "round_budget"

        selected = _choose_final_state(states, on_exhausted)
        selected_round = selected["round"]
        selected_violations = selected["violations"]
        if selected_round != states[-1]["round"]:
            if _board_identity(pcb_path) != current_identity:
                return _loop_result(
                    pcb_path,
                    drc_clean=False,
                    halted_reason="error",
                    halted_detail="external_conflict",
                    rounds=rounds,
                    remaining_violations=remaining,
                    backup_path=last_backup,
                    error=_external_conflict_message(
                        _GlobalRouteConflict(
                            "board changed externally before restoring the selected round; "
                            "refusing to write"
                        ),
                        pcb_path,
                    ),
                    max_rework_rounds=max_rework_rounds,
                    max_seconds=max_seconds,
                    started=started,
                    initial_route=initial_route_summary,
                )
            if selected.get("bytes") is None:
                return _loop_result(
                    pcb_path,
                    drc_clean=False,
                    halted_reason="error",
                    halted_detail="restore_failed",
                    rounds=rounds,
                    remaining_violations=remaining,
                    backup_path=last_backup,
                    error="selected round snapshot is unavailable",
                    max_rework_rounds=max_rework_rounds,
                    max_seconds=max_seconds,
                    started=started,
                    initial_route=initial_route_summary,
                )
            try:
                _rollback_stage_c(pcb_path, selected["bytes"], selected["bak"])
            except Exception as exc:  # noqa: BLE001 - structured failure result
                return _loop_result(
                    pcb_path,
                    drc_clean=False,
                    halted_reason="error",
                    halted_detail="restore_failed",
                    rounds=rounds,
                    remaining_violations=remaining,
                    backup_path=last_backup,
                    error=f"failed to restore the selected round: {exc}",
                    max_rework_rounds=max_rework_rounds,
                    max_seconds=max_seconds,
                    started=started,
                    initial_route=initial_route_summary,
                )
            last_backup = pcb_path + ".bak" if selected.get("bak") is not None else None
            current_identity = _board_identity(pcb_path)
            if current_identity is None:
                return _loop_result(
                    pcb_path,
                    drc_clean=False,
                    halted_reason="error",
                    halted_detail="restore_failed",
                    rounds=rounds,
                    remaining_violations=remaining,
                    backup_path=last_backup,
                    error="failed to fingerprint the board after restoring the selected round",
                    max_rework_rounds=max_rework_rounds,
                    max_seconds=max_seconds,
                    started=started,
                    initial_route=initial_route_summary,
                )
        if not selected_violations:
            halted_reason = "clean"
            halted_detail = None
        remaining = selected_violations
        return _loop_result(
            pcb_path,
            drc_clean=not selected_violations,
            halted_reason=halted_reason,
            halted_detail=halted_detail,
            rounds=rounds,
            remaining_violations=remaining,
            backup_path=last_backup,
            error=None,
            max_rework_rounds=max_rework_rounds,
            max_seconds=max_seconds,
            started=started,
            initial_route=initial_route_summary,
            selected_round=selected_round,
        )
    except RouteCancelled:
        return _loop_result(
            pcb_path,
            drc_clean=False,
            halted_reason="cancelled",
            halted_detail="cancelled",
            rounds=rounds,
            remaining_violations=remaining,
            backup_path=last_backup,
            error=None,
            max_rework_rounds=max_rework_rounds,
            max_seconds=max_seconds,
            started=started,
            initial_route=initial_route_summary,
        )
    except _GlobalRouteConflict as exc:
        return _loop_result(
            pcb_path,
            drc_clean=False,
            halted_reason="error",
            halted_detail="external_conflict",
            rounds=rounds,
            remaining_violations=remaining,
            backup_path=last_backup,
            error=_external_conflict_message(exc, pcb_path),
            max_rework_rounds=max_rework_rounds,
            max_seconds=max_seconds,
            started=started,
            initial_route=initial_route_summary,
        )
    except Exception as exc:  # noqa: BLE001 - never raise out of the worker
        return _loop_result(
            pcb_path,
            drc_clean=False,
            halted_reason="error",
            halted_detail="loop_failed",
            rounds=rounds,
            remaining_violations=remaining,
            backup_path=last_backup,
            error=str(exc),
            max_rework_rounds=max_rework_rounds,
            max_seconds=max_seconds,
            started=started,
            initial_route=initial_route_summary,
        )


def _drc_route_loop_worker(
    pcb_path: str,
    nets: list[str] | None,
    options: dict[str, Any],
    max_rework_rounds: int,
    max_seconds: float,
    cancel: CancelToken,
    owner: _RouteLockOwner,
    started: float | None = None,
    on_exhausted: str = "best",
) -> dict[str, Any]:
    """Worker-thread target; releases lock ownership when the work stops."""
    try:
        return _run_drc_route_loop_sync(
            pcb_path,
            nets,
            options,
            max_rework_rounds,
            max_seconds,
            cancel=cancel,
            cli_preflight_done=True,
            started=started,
            on_exhausted=on_exhausted,
        )
    finally:
        owner.worker_finished()


def register_pcb_routing_tools(mcp: FastMCP) -> None:
    """Register PCB routing tools with the MCP server."""

    @mcp.tool()
    async def pcb_route_pad_to_pad(
        pcb_path: str,
        ref_a: str,
        pad_a: str,
        ref_b: str,
        pad_b: str,
        net: str,
        ctx: Context | None,
        width: float | None = None,
        algorithm: str | None = None,
        waypoints: list[dict] | None = None,
        dry_run: bool = False,
        options: dict | None = None,
        allow_redundant: bool = False,
        allow_same_net_contact: bool = False,
    ) -> tuple[str, Image] | str:
        """Connect two pads with an obstacle-avoiding track, optionally across layers.

        Uses ``algorithm`` to route: omitted, it auto-selects by model —
        ``pns`` (walkaround + shove engine) for vision-capable models,
        ``astar`` (grid A* planner) for text-only models (see
        ``KICAD_MCP_SUPPORTS_VISION``).  Passing an explicit value always
        wins.  A multi-layer ``pns`` route decomposes into one
        walkaround + shove leg per layer (shortest layer path through
        ``via_pairs``), joined by through-vias DRC-validated along the
        direct pad-to-pad line.  Corner shape is fixed (mitered45) —
        the engine always uses its default shove depth.  A pns route
        normally writes only straight 0/45/90 segments; the single
        exception is a cocircular waypoint chain (≥4 soft waypoints on
        one circle), which the engine emits as one covering arc
        (reported in ``arc_count``/``arcs``) when DRC-clear.  A
        multi-layer leg never emits arcs — its skeleton arcs are
        linearized (see plan §3.3).

        ``options`` bundles the optional tuning knobs; omit it (or pass
        ``{}``) for defaults.  Board-stable config lives here;
        clearing, via sizing, corner shape, and shove depth are NOT
        knobs — they come from the board's design rules and netclasses.

        Interface v3: the VLM control surface — ``waypoints``, ``dry_run``
        — lives at the TOP LEVEL (the caller touches these often);
        board-stable config and rare tweaks stay in ``options``
        (``via_pairs``, ``turn_penalty``, ``layer_hint``).

        PCB coordinates: mm, +X right, **+Y down**, rotation
        **CCW-positive on screen** (KiCad PCB convention).

        The track's width defaults to the net's netclass ``track_width`` from
        the matching ``.kicad_pro`` (or 0.25 mm if no project file is
        found).  Clearance is taken from the board's effective design rules
        (see :mod:`kcaa.utils.pcb_design_rules`).

        Layer selection is automatic: SMD pads use their fixed layer;
        thru-hole pads pick a shared copper layer, preferring the
        ``layer_hint`` option (see ``options`` below).

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            ref_a: Reference designator of the first footprint (e.g. ``"R1"``).
            pad_a: Pad number on ``ref_a`` (e.g. ``"1"``).
            ref_b: Reference designator of the second footprint.
            pad_b: Pad number on ``ref_b``.
            net: Net name to assign to the new segments.
            ctx: MCP context (unused).
            width: Override the netclass track width (mm).  ``None`` uses the
                DRC default for the net.
            algorithm: ``pns`` (walkaround + shove engine) or ``astar``
                (grid-based A* planner); ``None`` (default) auto-selects:
                ``pns`` for vision-capable models, ``astar`` for
                text-only models.  A route always uses exactly one
                algorithm.
            waypoints: Anchor-chain control surface for the ``pns``
                algorithm (a list of dicts): either
                ``{"kind": "waypoint", "pos": [x, y], "tol_mm": 1.0}``
                — route through a soft pass-through point on the current
                layer (unreachable waypoints are recorded in
                ``waypoint_violated`` and skipped, never a failure) — or
                ``{"kind": "via", "pos": [x, y], "to_layer": "B.Cu"}`` —
                insert a DRC-validated through-via near ``pos``,
                micro-shifted within ``tol_mm`` when the exact spot is
                blocked.  N waypoints split the route into N+1 legs.
                Any other ``kind`` (incl. ``"pad"``) is rejected with
                "unsupported anchor kind".
            dry_run: True -> route and return the full result without
                writing anything to the PCB file (no reload, no .bak;
                the file stays byte-identical).  Route renders fire only
                when enabled (``KICAD_MCP_RENDER_ROUTE_PNG=1``; default
                off) — in memory, nothing written to disk.  The
                connectivity guards still run: an ``already_connected``
                or ``same_net_contact`` rejection writes nothing.
            allow_redundant: If ``False`` (default), refuse to route when
                the two endpoint pads are already electrically connected
                on ``net`` (direct track, multi-hop through another pad,
                or a filled zone/pour) and return ``reason:
                "already_connected"``.  ``True`` skips that pre-check
                and restores the old force-reroute behavior.  Must be a
                bool.
            allow_same_net_contact: If ``False`` (default), refuse to
                write new copper that touches existing same-net copper
                (track, arc, via or pad) away from the endpoint pads and
                return ``reason: "same_net_contact"`` with a
                ``collision`` record.  ``True`` allows intentional
                branches/merges onto existing copper.  Must be a bool.

            options: Optional dict of advanced options, all optional:
                ``via_pairs``: tuple of ``(from_layer, to_layer)`` pairs;
                    each pair is one allowed through-via layer transition
                    edge, traversable in both directions.  Default
                    ``(("F.Cu", "B.Cu"),)`` when the resolved layers
                    differ; ignored otherwise.  On a 4-layer board
                    (F.Cu / In1.Cu / In2.Cu / B.Cu) the default forbids
                    landing on the inner layers; pass
                    ``(("F.Cu", "In1.Cu"), ("In1.Cu", "In2.Cu"),
                    ("In2.Cu", "B.Cu"))`` to force a step through the
                    inner stack, or ``((("F.Cu", "B.Cu"),))`` alone to
                    keep every transition a straight outer-to-outer jump.
                ``turn_penalty``: cost added when the path changes
                    direction (mm); default 0.3.  Set to 0 for pure
                    shortest-path routing (more zigzag).
                ``layer_hint``: Preferred copper layer for thru-hole
                    pads.  ``None`` (default) lets the router pick
                    automatically.  Ignored for SMD pads whose layer is
                    fixed by the pad itself.

        Returns:
            dict with:
                segment_count / segments: track segments written.
                arc_count / arcs: rounded-corner arcs written
                    (``{start, mid, end, width, layer, net}`` each).
                shoved: list of tracks that were pushed out of the way
                    into clear space (``{net, layer, width, points,
                    source_points}`` each; endpoints stay pinned, and
                    every displacement keeps DRC clearance from
                    pads/vias/keepouts).  ``points`` is the exact chain
                    persisted to the board file — straight legs, and the
                    circular corners re-emitted as 45-degree-family
                    segments, never arc nodes — while ``source_points``
                    is the un-collapsed walkaround polyline the shove
                    returned.
                corner_mode: echo of the fixed corner mode
                    (``mitered45``).
                algorithm: echoed algorithm (``astar`` | ``pns``).
                via_count / vias: vias written (0 for single-layer).
                via_sites: emitted via sites, one dict per waypoint:
                    ``{"pos": [x, y], "to_layer": ...}`` (the actual
                    DRC-clean site used, possibly micro-shifted).
                waypoint_violated / violated_waypoints: True plus the
                    ``(x, y)`` list when any waypoint anchor was
                    unreachable and got skipped (the route still
                    completed).
                layers_used: ordered list of layers touched by the path.
                start: ``(x, y)`` exit point of pad_a.
                end: ``(x, y)`` entry point of pad_b.
                strategy: echo of the fixed PNS strategy (``"shove"``).
                backup_path: path to the ``.bak`` created before writing
                    (``None`` with ``dry_run``).
                pcb_path: echo of the input path.
                dry_run: echo of the ``dry_run`` option.

            The rendered route image is delivered as the image content
            block the model inspects (bytes in memory; no temp file on
            disk) — the JSON envelope never carries a ``route_png`` key.
            Rendering is off by default and enabled with
            ``KICAD_MCP_RENDER_ROUTE_PNG=1`` (a text-only model gets no
            render regardless).

            Connectivity guards: both rejection payloads carry
            ``error``, ``reason``, ``net``, ``written: false`` and
            ``backup_path: null``; a same-net contact rejection also
            carries ``collision: {kind, layer, location: [x, y]}``.  A
            failed post-write connectivity/attachment check restores the
            pre-write board and returns ``reason: "connectivity_regression"``
            with ``written``, ``restored``, ``backup_path`` and
            ``warning``.  A successful write response keeps its original
            shape (no ``reason`` key).

            VLM flow: preview with ``dry_run=True``, then commit the
            same request with ``dry_run=False``.

            Or ``{"error": "<message>"}`` on failure: the error message
            plus a best-effort PNG of the current board with the failed
            route's endpoint pads marked (the render rides the image
            content block; the JSON envelope has no ``route_png`` key,
            and the error is never masked by the render).  When the
            router reports the failed polyline, the envelope also carries
            ``failed_path`` (``[{"x": ..., "y": ...}, ...]``) for
            inspection; the failure path is never written to the board
            and never creates a ``.bak``.

            The tool result is an MCP text + image pair: the JSON envelope
            described above is the text block, and the rendered route PNG
            (success) or failure-evidence PNG (error) is an image content
            block the plugin relays to the model as the ``_image`` field
            — same convention as ``export_pcb_layer_image``.  When the
            render is unavailable the result is the bare JSON text.
        """
        if not isinstance(allow_redundant, bool):
            return {"error": "allow_redundant must be a bool"}
        if not isinstance(allow_same_net_contact, bool):
            return {"error": "allow_same_net_contact must be a bool"}
        via_pairs: tuple[tuple[str, str], ...] = (("F.Cu", "B.Cu"),)
        turn_penalty = 0.3
        layer_hint: str | None = None
        if options:
            via_pairs = options.get("via_pairs", via_pairs)
            turn_penalty = options.get("turn_penalty", turn_penalty)
            layer_hint = options.get("layer_hint", layer_hint)
        waypoints = list(waypoints or [])
        if algorithm is None:
            # Vision-capable models drive the visual routing loop (PNS
            # walkaround + shove, render feedback); text-only models get
            # the deterministic grid A* planner.  The plugin sets
            # KICAD_MCP_SUPPORTS_VISION when spawning the server.
            algorithm = "pns" if model_supports_vision() else "astar"
        req = RouteRequest(
            pcb_path=pcb_path,
            ref_a=ref_a,
            pad_a=pad_a,
            ref_b=ref_b,
            pad_b=pad_b,
            net=net,
            layer_hint=layer_hint,
            width=width,
            via_pairs=via_pairs,
            turn_penalty=turn_penalty,
            algorithm=algorithm,
            waypoints=waypoints,
            dry_run=dry_run,
        )

        lock = route_lock_for(pcb_path)
        cancel = CancelToken()
        owner = _RouteLockOwner(lock)
        acquired = False
        try:
            await _acquire_route_lock(lock)
            acquired = True
            redundant_nets: set[str] = set()
            precheck_data = await _load_board_for_check(pcb_path)
            if precheck_data is not None and pads_connected(
                pcb_path,
                net,
                (ref_a, pad_a),
                (ref_b, pad_b),
                data=precheck_data,
            ):
                if not allow_redundant:
                    return _already_connected_payload(net, ref_a, pad_a, ref_b, pad_b)
                redundant_nets.add(net)
            # Snapshot identity only after the per-board lock is held: an
            # earlier route on this board may have written while we waited.
            identity = await _identify_board(pcb_path)
            try:
                # CPU-bound routing (and failure-evidence rendering) runs on
                # a worker thread so a long route cannot stall the event
                # loop.  The write path below reads the board and hashes it
                # in the board-io pool, but save_pcb still runs on the loop
                # and blocks it (tens of ms on small boards; seconds on a
                # node-dense board) — the pre-existing single-threaded
                # write serialization for every board-writing tool.
                route_future = asyncio.ensure_future(
                    _to_thread(_route_with_lock, req, cancel, owner)
                )
                # The worker may still be queued when the request is
                # cancelled.  Shield keeps the inner future alive so the
                # worker eventually starts, observes the token at its first
                # checkpoint, and releases the lock in ``_route_with_lock``.
                route_future.add_done_callback(_consume_future_exception)
                result, failure = await asyncio.shield(route_future)
            except asyncio.CancelledError:
                # Tell the worker to stop at its next checkpoint.  The lock
                # is handed to the worker: its ``finally`` releases it only
                # when the abandoned route actually stops, so a second
                # same-board route cannot start computing underneath it.
                cancel.cancel()
                owner.handoff_to_worker()
                raise
            if result is None:
                return failure

            # ---- Write path: dry_run short-circuits before reloading
            #      (auto_route_pair already parsed the board) and never
            #      creates the .bak or mutates the file.
            backup_path: str | None = None
            net_endpoints = [(net, {(ref_a, pad_a), (ref_b, pad_b)})]
            if dry_run and not allow_same_net_contact and net not in redundant_nets:
                contact_data = await _load_board_for_check(pcb_path)
                if contact_data is not None:
                    contact = _same_net_contact_payload(
                        pcb_path,
                        contact_data,
                        segments=result.segments,
                        arcs=result.arcs,
                        vias=result.vias,
                        net_endpoints=net_endpoints,
                    )
                    if contact is not None:
                        return contact
            if not dry_run:
                # The route was computed against the snapshot read at
                # request start.  Refuse to write if the file changed
                # underneath us (another tool does not take our lock).
                if await _identify_board(pcb_path) != identity:
                    return {"error": "board changed during routing; nothing written"}
                # These awaits are early-exit checks only.  Either one is a
                # point where another coroutine on this loop may write the
                # board; the load worker's digest can only reject edits it
                # actually observes.  Correctness comes from the synchronous
                # final check after assembly (below), immediately before
                # ``save_pcb`` with no await in between.
                data, digest = await _load_with_identity(pcb_path)
                if digest != identity:
                    return {"error": "board changed during routing; nothing written"}
                if not allow_same_net_contact and net not in redundant_nets:
                    contact = _same_net_contact_payload(
                        pcb_path,
                        data,
                        segments=result.segments,
                        arcs=result.arcs,
                        vias=result.vias,
                        net_endpoints=net_endpoints,
                    )
                    if contact is not None:
                        return contact
                before_islands = {net: copper_components(pcb_path, net, data=data)}
                for seg in result.segments:
                    data.append(_segment_to_sexp(seg))
                for arc in result.arcs:
                    data.append(_arc_to_sexp(arc))
                for via in result.vias:
                    data.append(_via_to_sexp(via))
                # Persist shoved-track displacements: delete the original
                # file segment(s), append the displaced polyline as new
                # segments (same width/layer/net).  Never touches the file
                # under dry_run (short-circuited above).
                _apply_shoved_tracks(data, result.moved_pairs)
                # ``_commit_board_with_postcheck`` runs its final identity
                # check on this thread with no await before ``save_pcb``:
                # another coroutine on the loop cannot interleave a write
                # after that hash.  Cross-process writers still have the
                # hash-to-save window.
                validation_failed = False

                def _validate_route() -> tuple[bool, str]:
                    nonlocal validation_failed
                    try:
                        errors: list[str] = []
                        split = _connectivity_error(
                            before_islands[net],
                            copper_components(pcb_path, net),
                            net,
                        )
                        if split is not None:
                            errors.append(split)
                        if not pads_connected(pcb_path, net, (ref_a, pad_a), (ref_b, pad_b)):
                            errors.append(
                                "post-write connectivity check failed: net "
                                f"{net!r} endpoints {ref_a}/{pad_a} and "
                                f"{ref_b}/{pad_b} are not connected"
                            )
                    except Exception:
                        validation_failed = True
                        raise
                    if errors:
                        validation_failed = True
                        return False, "; ".join(errors)
                    return True, ""

                commit = _commit_board_with_postcheck(pcb_path, data, identity, _validate_route)
                if validation_failed:
                    return {
                        "error": commit["error"] or "post-write connectivity check failed",
                        "reason": REASON_CONNECTIVITY_REGRESSION,
                        "written": commit["written"],
                        "restored": commit["restored"],
                        "backup_path": commit["backup_path"],
                        "warning": commit["warning"],
                    }
                if commit["error"] is not None:
                    error = commit["error"]
                    if error == "board changed during tuning; nothing written":
                        error = "board changed during routing; nothing written"
                    return {"error": error}
                backup_path = commit["backup_path"]

            resp = {
                "segment_count": len(result.segments),
                "segments": [
                    {
                        "x1": s.x1,
                        "y1": s.y1,
                        "x2": s.x2,
                        "y2": s.y2,
                        "width": s.width,
                        "layer": s.layer,
                        "net": s.net,
                    }
                    for s in result.segments
                ],
                "arc_count": len(result.arcs),
                "arcs": [
                    {
                        "start": list(a.start),
                        "mid": list(a.mid),
                        "end": list(a.end),
                        "width": a.width,
                        "layer": a.layer,
                        "net": a.net,
                    }
                    for a in result.arcs
                ],
                "shoved": [
                    {
                        "net": disp.net,
                        "layer": disp.layer,
                        "width": disp.width,
                        # The exact chain the write path persists (45-degree
                        # family segments for the circular corners) — NOT the
                        # dense walkaround polyline.  `source_points` keeps
                        # the un-collapsed displacement for inspection.
                        "points": [
                            [float(x), float(y)] for x, y in _displaced_chain_points(orig, disp)
                        ],
                        "source_points": [list(pt) for pt in disp.points],
                    }
                    for orig, disp in result.moved_pairs
                ],
                "corner_mode": result.corner_mode,
                "algorithm": result.algorithm,
                "via_count": len(result.vias),
                "vias": [
                    {
                        "x": v.x,
                        "y": v.y,
                        "diameter": v.diameter,
                        "drill": v.drill,
                        "layers": [v.layers[0], v.layers[1]],
                        "net": v.net,
                    }
                    for v in result.vias
                ],
                "layers_used": list(result.layers_used),
                "start": list(result.start),
                "end": list(result.end),
                "via_sites": [
                    {
                        "pos": list(site["pos"]),
                        "to_layer": site["to_layer"],
                    }
                    for site in result.via_sites
                ],
                "waypoint_violated": result.waypoint_violated,
                "violated_waypoints": [list(pt) for pt in result.violated_waypoints],
                "strategy": result.strategy,
                "backup_path": backup_path,
                "pcb_path": pcb_path,
                "dry_run": dry_run,
            }
            png_bytes = result.route_png
            return _route_payload(resp, png_bytes)
        finally:
            if acquired:
                owner.release_from_loop()

    @mcp.tool()
    async def pcb_route_points(
        pcb_path: str,
        net: str,
        start: dict,
        end: dict,
        ctx: Context | None,
        width: float | None = None,
        algorithm: str | None = None,
        waypoints: list[dict] | None = None,
        dry_run: bool = False,
        options: dict | None = None,
        allow_redundant: bool = False,
        allow_same_net_contact: bool = False,
    ) -> tuple[str, Image] | str:
        """Route a track between two arbitrary points on a net's existing copper.

        Repairs a broken net locally without requiring both endpoints to be
        footprint pads.  This is **not an automatic repair tool**: the caller
        decides which existing copper is bad, which segment to delete, and
        which two points to reconnect.  ``start`` and ``end`` are passed to
        the router as virtual endpoints (``RouteRequest.start_xy``/``end_xy``
        with explicit ``start_layer``/``end_layer``) after hard endpoint
        validation; no free-floating point is accepted.

        PCB coordinates: mm, +X right, **+Y down**, rotation
        **CCW-positive on screen** (KiCad PCB convention; no rotation math is
        applied in this tool).

        Endpoint validation (before routing and under the per-board lock;
        nothing is written and no ``.bak`` is created on rejection):

        * ``net`` must exist on the board (declared ``(net ...)`` table or
          geometry nets).
        * ``start`` / ``end`` must each be a dict with finite numeric ``x``,
          ``y`` (not bool/str/NaN/inf) and a non-empty string ``layer``
          naming a copper layer present on the board.  A non-copper or
          missing layer is rejected; malformed endpoint dicts are rejected
          with a ``start`` / ``end`` field error.
        * The point must lie on existing copper of ``net`` on ``layer``
          within **0.01 mm** (``ENDPOINT_TOL_MM``):
          - **pad copper**: any same-net pad on the layer whose real copper
            outline buffered by 0.01 mm covers the point.  Inside the pad
            shape the requested point is kept; within 0.01 mm outside it the
            route anchor snaps to the nearest point of the pad copper
            boundary.  The real ``(ref, pad)`` is passed to the router.
          - **via copper**: any same-net via whose barrel spans the layer
            and whose copper disk reaches within 0.01 mm of the point.
            The route anchor snaps to the **via centre**.
          - **track/arc copper**: a same-net segment or arc on the layer
            whose copper (distance to the segment or true circular arc
            curve, never the chord, ``<= width / 2 + 0.01``) covers the
            point.  A point within 0.01 mm of an existing same-net vertex
            (segment/arc endpoint on that layer) snaps to that exact vertex
            with no split.  Otherwise the point must be within 0.01 mm of
            the segment/arc **centreline**; it snaps to the projection and
            plans an internal split there.  A point on track/arc copper but
            more than 0.01 mm from the centreline (e.g. on the flank of a
            wide track) is rejected with an error naming the endpoint, kind,
            net, layer and distance from the centreline.
          - Precedence when several candidates match: pad > via > existing
            same-net vertex (nearest, lexicographic tie-break by ``(x, y)``)
            > segment/arc interior.  A point on no same-net copper on the
            declared layer is rejected with a message naming the endpoint,
            coordinates, net and layer.

        Endpoint-validation rejections return the structured payload
        ``{"error": ..., "reason": ..., "net": ..., "written": false,
        "backup_path": null}`` (plus ``"endpoint": "start" | "end"`` when
        one endpoint failed).  The ``reason`` values are:

        * ``"invalid_endpoint"`` — malformed endpoint dict/coordinate/layer
          value, or an internal split geometry error.
        * ``"unknown_net"`` — ``net`` is neither declared nor present in
          board geometry.
        * ``"endpoint_layer_mismatch"`` — declared ``layer`` is not a copper
          layer of the board, or the point lies on ``net`` copper only on a
          different layer.
        * ``"endpoint_not_on_copper"`` — no same-net copper on the declared
          layer within 0.01 mm.
        * ``"endpoint_off_centreline"`` — on same-net track/arc copper but
          more than 0.01 mm from its centreline.
        * ``"unsplittable_arc"`` — point resolves inside a degenerate or
          geometrically unsplittable arc.

        Internal split behavior (not a public split tool): when an endpoint
        resolves to the interior of an existing same-net ``(segment ...)``
        or ``(arc ...)``, the exact record (matched by net/layer/width and
        endpoints, first in document order) is replaced in memory with two
        pieces split at the snapped point.  Segment halves keep total
        length; arc halves stay on the original circle in the original
        sweep direction, with each sub-arc midpoint at half the sweep and
        total arc length preserved (verified within 1e-6 mm).  A degenerate
        or unsplittable arc is rejected with a clear error naming the arc,
        net, layer and point.  Splits are applied sequentially (start
        endpoint first, then end endpoint); the second split's original is
        the then-current half when both fall on the same original record.
        For a real write the splits are applied to the freshly loaded board
        before the route copper is appended, so split and route commit in
        one atomic write.  The split records are reported in ``splits``.

        Connectivity guards (same #482 parity, also for ``dry_run=True``):
        before routing, ``points_connected`` checks whether the two snapped
        endpoint anchors are already electrically connected on ``net``
        (tracks, arcs, vias, pads and filled pours).  If so the call is
        refused with ``reason: "already_connected"`` unless
        ``allow_redundant=True``; for an already-connected net,
        ``allow_redundant=True`` also exempts that net from the same-net
        contact guard for this call.  After routing and before writing,
        new route copper (segments/arcs/vias) touching existing same-net
        copper away from the endpoint copper is refused with
        ``reason: "same_net_contact"`` and a deterministic
        ``collision: {kind, layer, location}`` record unless
        ``allow_same_net_contact=True`` (endpoint pad copper, via copper
        discs and a small track/arc endpoint cap around the snapped anchor
        are exempt).  After a real write, ``validate()`` re-reads the board
        and checks the copper-island partition did not split or increase,
        and ``points_connected`` is True for the two endpoint anchors; any
        failure restores the exact pre-write board bytes and pre-existing
        ``.bak`` state and returns ``reason: "connectivity_regression"``.
        Both opt-in flags must be strict booleans.

        Locking, atomic write, ``.bak`` backup, cancellation, external-change
        conflict detection and PNS shove semantics reuse the exact
        ``pcb_route_pad_to_pad`` machinery.  ``dry_run=True`` computes the
        same route and split preview in memory (including the guards) but
        never writes the board and never creates a ``.bak``.

        Args:
            pcb_path: Absolute path to the ``.kicad_pcb`` file.
            net: Net name whose existing copper carries both endpoints.
            start: Start endpoint ``{"x": mm, "y": mm, "layer": "F.Cu"}``.
                mm, +Y down, CCW-positive rotation on screen.
            end: End endpoint in the same ``{x, y, layer}`` form.
            ctx: MCP context (unused).
            width: Override the netclass track width (mm); ``None``
                resolves from the netclass/default like
                ``pcb_route_pad_to_pad``.  Clearance and via sizing always
                come from the board's design rules.
            algorithm: ``pns`` (walkaround + shove) or ``astar`` (grid
                planner); ``None`` (default) auto-selects ``pns`` for
                vision-capable models and ``astar`` otherwise.
            waypoints: Optional anchor chain for ``pns`` only, same schema
                and rules as ``pcb_route_pad_to_pad``: soft
                ``{"kind": "waypoint", "pos": [x, y], "tol_mm": ...}`` and
                ``{"kind": "via", "pos": [x, y], "to_layer": "B.Cu"}``
                anchors.  ``astar`` with waypoints is rejected with the
                existing ``waypoints are only supported with
                algorithm='pns'`` error.
            dry_run: ``True`` routes and returns the full result and split
                preview without writing the board (no split persisted, no
                ``.bak``; file stays byte-identical).  The connectivity
                guards still run.
            options: Optional dict with the same keys/defaults as
                ``pcb_route_pad_to_pad``: ``via_pairs``,
                ``turn_penalty`` and ``layer_hint`` (accepted for interface
                parity; it has no effect because both endpoint layers are
                explicit).
            allow_redundant: If ``False`` (default), refuse already connected
                endpoints with ``reason: "already_connected"``.  ``True``
                skips that pre-check and, for a net found connected, also
                exempts it from the same-net contact guard for this call.
                Must be a bool.
            allow_same_net_contact: If ``False`` (default), refuse new copper
                touching existing same-net copper off the endpoint regions
                with ``reason: "same_net_contact"``.  ``True`` allows
                intentional branches/merges.  Must be a bool.

        Returns:
            A dict with the ``pcb_route_pad_to_pad`` success fields:
            ``segment_count`` / ``segments`` (``{x1, y1, x2, y2, width,
            layer, net}``), ``arc_count`` / ``arcs`` (``{start, mid, end,
            width, layer, net}``), ``shoved``, ``corner_mode``,
            ``algorithm``, ``via_count`` / ``vias``, ``layers_used``,
            ``start`` / ``end`` (actual route endpoints used, as ``[x, y]``
            lists, including any snapping), ``via_sites``,
            ``waypoint_violated``, ``violated_waypoints``, ``strategy``,
            ``backup_path``, ``pcb_path`` and ``dry_run``, **plus**:

            * ``split_count``: number of existing records split (``int``).
            * ``splits``: list of split records in application order (start
              endpoint first, then end endpoint; sequential if both split
              the same original record).  Each record is ``{"kind":
              "segment" | "arc", "point": [x, y], "net": ..., "layer": ...,
              "width": ..., "original": {...}, "parts": [{...}, {...}]}``.
              ``original`` and ``parts`` use the response ``segments`` dict
              shape for a segment and the response ``arcs`` dict shape for
              an arc; ``parts[0]`` is original-start -> point and
              ``parts[1]`` is point -> original-end.  Empty list when no
              endpoint split a track.

            A rendered route image rides the image content block when
            rendering is enabled (JSON envelope has no ``route_png`` key).
            Failures return ``{"error": ...}`` (with ``failed_path`` when
            the router reports one), endpoint/parameter validation errors
            return a structured ``{"error": ..., "reason": ..., "net": ...,
            "written": false, "backup_path": null}`` payload before any
            routing, and the connectivity guards return the #482 shape
            (``already_connected`` / ``same_net_contact`` /
            ``connectivity_regression``).
        """
        if not isinstance(allow_redundant, bool):
            return {"error": "allow_redundant must be a bool"}
        if not isinstance(allow_same_net_contact, bool):
            return {"error": "allow_same_net_contact must be a bool"}
        del ctx
        try:
            start_spec = _parse_route_point(start, "start")
            end_spec = _parse_route_point(end, "end")
        except _EndpointError as exc:
            return _endpoint_error_payload(exc, net)
        via_pairs: tuple[tuple[str, str], ...] = (("F.Cu", "B.Cu"),)
        turn_penalty = 0.3
        layer_hint: str | None = None
        if options:
            via_pairs = options.get("via_pairs", via_pairs)
            turn_penalty = options.get("turn_penalty", turn_penalty)
            layer_hint = options.get("layer_hint", layer_hint)
        waypoints = list(waypoints or [])
        if algorithm is None:
            algorithm = "pns" if model_supports_vision() else "astar"

        lock = route_lock_for(pcb_path)
        cancel = CancelToken()
        owner = _RouteLockOwner(lock)
        acquired = False
        try:
            await _acquire_route_lock(lock)
            acquired = True
            data = await _load_board_for_check(pcb_path)
            if data is None:
                return {"error": f"Cannot read PCB file: {pcb_path}"}
            loop = asyncio.get_running_loop()
            try:
                prepared = await loop.run_in_executor(
                    _BOARD_IO_EXECUTOR,
                    _prepare_route_points_sync,
                    pcb_path,
                    data,
                    net,
                    start_spec,
                    end_spec,
                )
            except _EndpointError as exc:
                return _endpoint_error_payload(exc, net)
            start_res = prepared.start
            end_res = prepared.end
            redundant_nets: set[str] = set()
            if prepared.connected:
                if not allow_redundant:
                    return _route_points_already_connected_payload(
                        net, start_res.anchor, end_res.anchor
                    )
                redundant_nets.add(net)
            ref_a, pad_a = start_res.pad_id if start_res.pad_id is not None else ("#point", "start")
            ref_b, pad_b = end_res.pad_id if end_res.pad_id is not None else ("#point", "end")
            req = RouteRequest(
                pcb_path=pcb_path,
                ref_a=ref_a,
                pad_a=pad_a,
                ref_b=ref_b,
                pad_b=pad_b,
                net=net,
                layer_hint=layer_hint,
                width=width,
                via_pairs=via_pairs,
                turn_penalty=turn_penalty,
                algorithm=algorithm,
                waypoints=waypoints,
                dry_run=dry_run,
                start_xy=start_res.anchor,
                end_xy=end_res.anchor,
                start_layer=start_res.layer,
                end_layer=end_res.layer,
            )
            identity = await _identify_board(pcb_path)
            try:
                route_future = asyncio.ensure_future(
                    _to_thread(_route_with_lock, req, cancel, owner)
                )
                route_future.add_done_callback(_consume_future_exception)
                result, failure = await asyncio.shield(route_future)
            except asyncio.CancelledError:
                cancel.cancel()
                owner.handoff_to_worker()
                raise
            if result is None:
                return failure

            backup_path: str | None = None
            start_pads = {start_res.pad_id} if start_res.pad_id is not None else set()
            end_pads = {end_res.pad_id} if end_res.pad_id is not None else set()
            net_endpoints = [(net, start_pads | end_pads)]
            new_width = max(
                [seg.width for seg in result.segments] + [arc.width for arc in result.arcs],
                default=0.0,
            )
            local_exemptions = _endpoint_local_exemptions(net, (start_res, end_res), new_width)
            split_reports = prepared.split_reports
            if dry_run:
                if not allow_same_net_contact and net not in redundant_nets:
                    contact_data = await _load_board_for_check(pcb_path)
                    if contact_data is not None:
                        try:
                            preview_reports = _apply_planned_splits(
                                contact_data, prepared.split_plans
                            )
                        except _EndpointError as exc:
                            return _endpoint_error_payload(exc, net)
                        split_reports = preview_reports
                        contact = _same_net_contact_payload(
                            pcb_path,
                            contact_data,
                            segments=result.segments,
                            arcs=result.arcs,
                            vias=result.vias,
                            net_endpoints=net_endpoints,
                            local_exemptions=local_exemptions,
                        )
                        if contact is not None:
                            return contact
            else:
                if await _identify_board(pcb_path) != identity:
                    return {"error": "board changed during routing; nothing written"}
                data2, digest = await _load_with_identity(pcb_path)
                if digest != identity:
                    return {"error": "board changed during routing; nothing written"}
                before_islands = {net: copper_components(pcb_path, net, data=data2)}
                try:
                    split_reports = _apply_planned_splits(data2, prepared.split_plans)
                except _EndpointError as exc:
                    return _endpoint_error_payload(exc, net)
                if not allow_same_net_contact and net not in redundant_nets:
                    contact = _same_net_contact_payload(
                        pcb_path,
                        data2,
                        segments=result.segments,
                        arcs=result.arcs,
                        vias=result.vias,
                        net_endpoints=net_endpoints,
                        local_exemptions=local_exemptions,
                    )
                    if contact is not None:
                        return contact
                for seg in result.segments:
                    data2.append(_segment_to_sexp(seg))
                for arc in result.arcs:
                    data2.append(_arc_to_sexp(arc))
                for via in result.vias:
                    data2.append(_via_to_sexp(via))
                _apply_shoved_tracks(data2, result.moved_pairs)
                validation_failed = False

                def _validate_route() -> tuple[bool, str]:
                    nonlocal validation_failed
                    try:
                        errors: list[str] = []
                        split_err = _connectivity_error(
                            before_islands[net],
                            copper_components(pcb_path, net),
                            net,
                        )
                        if split_err is not None:
                            errors.append(split_err)
                        if not points_connected(
                            pcb_path,
                            net,
                            start_res.anchor,
                            end_res.anchor,
                            start_layer=start_res.layer,
                            end_layer=end_res.layer,
                        ):
                            errors.append(
                                "post-write connectivity check failed: net "
                                f"{net!r} endpoints "
                                f"({start_res.anchor[0]:.4f}, {start_res.anchor[1]:.4f}) "
                                f"and ({end_res.anchor[0]:.4f}, {end_res.anchor[1]:.4f}) "
                                "are not attached and connected"
                            )
                    except Exception:
                        validation_failed = True
                        raise
                    if errors:
                        validation_failed = True
                        return False, "; ".join(errors)
                    return True, ""

                commit = _commit_board_with_postcheck(pcb_path, data2, identity, _validate_route)
                if validation_failed:
                    return {
                        "error": commit["error"] or "post-write connectivity check failed",
                        "reason": REASON_CONNECTIVITY_REGRESSION,
                        "written": commit["written"],
                        "restored": commit["restored"],
                        "backup_path": commit["backup_path"],
                        "warning": commit["warning"],
                    }
                if commit["error"] is not None:
                    error = commit["error"]
                    if error == "board changed during tuning; nothing written":
                        error = "board changed during routing; nothing written"
                    return {"error": error}
                backup_path = commit["backup_path"]

            resp = {
                "segment_count": len(result.segments),
                "segments": [
                    {
                        "x1": s.x1,
                        "y1": s.y1,
                        "x2": s.x2,
                        "y2": s.y2,
                        "width": s.width,
                        "layer": s.layer,
                        "net": s.net,
                    }
                    for s in result.segments
                ],
                "arc_count": len(result.arcs),
                "arcs": [
                    {
                        "start": list(a.start),
                        "mid": list(a.mid),
                        "end": list(a.end),
                        "width": a.width,
                        "layer": a.layer,
                        "net": a.net,
                    }
                    for a in result.arcs
                ],
                "shoved": [
                    {
                        "net": disp.net,
                        "layer": disp.layer,
                        "width": disp.width,
                        "points": [
                            [float(x), float(y)] for x, y in _displaced_chain_points(orig, disp)
                        ],
                        "source_points": [list(pt) for pt in disp.points],
                    }
                    for orig, disp in result.moved_pairs
                ],
                "corner_mode": result.corner_mode,
                "algorithm": result.algorithm,
                "via_count": len(result.vias),
                "vias": [
                    {
                        "x": v.x,
                        "y": v.y,
                        "diameter": v.diameter,
                        "drill": v.drill,
                        "layers": [v.layers[0], v.layers[1]],
                        "net": v.net,
                    }
                    for v in result.vias
                ],
                "layers_used": list(result.layers_used),
                "start": list(result.start),
                "end": list(result.end),
                "via_sites": [
                    {
                        "pos": list(site["pos"]),
                        "to_layer": site["to_layer"],
                    }
                    for site in result.via_sites
                ],
                "waypoint_violated": result.waypoint_violated,
                "violated_waypoints": [list(pt) for pt in result.violated_waypoints],
                "strategy": result.strategy,
                "split_count": len(split_reports),
                "splits": split_reports,
                "backup_path": backup_path,
                "pcb_path": pcb_path,
                "dry_run": dry_run,
            }
            png_bytes = result.route_png
            return _route_payload(resp, png_bytes)
        finally:
            if acquired:
                owner.release_from_loop()

    @mcp.tool()
    async def pcb_route_diff_pair(
        pcb_path: str,
        ref_p: str,
        pad_p: str,
        ref_n: str,
        pad_n: str,
        net_p: str,
        net_n: str,
        ctx: Context | None,
        width: float | None = None,
        gap: float | None = None,
        waypoints: list[dict] | None = None,
        dry_run: bool = False,
        options: dict | None = None,
        allow_redundant: bool = False,
        allow_same_net_contact: bool = False,
    ) -> tuple[str, Image] | str:
        """Route a differential pair as one corridor with two coupled traces.

        Endpoint convention: ``ref_p``/``pad_p`` is the P-net pad on the
        **start** footprint and ``ref_n``/``pad_n`` is the N-net pad on the
        **end** footprint.  The partner pad at each station is the pad on
        that footprint carrying the other net, closest to the named pad.
        A station without both nets is a hard failure — the two nets need
        not follow the ``_P``/``_N`` naming convention, and no partner is
        invented.

        Geometry: one centreline is routed between the two pad-station
        midpoints with the pair envelope (``2 * width + gap``) using the
        same PNS search as single-net routing.  The centreline expands into
        two traces at ``(width + gap) / 2`` from the axis, so the
        edge-to-edge coupled gap is exactly ``gap``.  Bends use cocircular
        corners (both traces turn about the same fillet centre).  Straight
        fanouts neck the traces down to the pad centres.  A layer change
        (via waypoint) places both vias at one station at least
        ``via_gap`` apart edge-to-edge, then validates them together
        (hole-to-hole included).  ``via_gap`` is a **lower bound, never a
        cap**: any station whose requested separation is below the
        geometric minimum — a straight run as much as a direction change —
        is widened until both rings clear the opposite trace.  The response
        echoes the requested ``via_gap`` and reports each station's
        achieved ring-to-ring separation as ``via_sites[].edge_gap_mm``.
        Routing the two nets separately is not offered — that would destroy
        the coupling.

        Read-only inputs otherwise: netclass values are author-owned, and
        nothing is written until the whole pair validates.

        ``options``:

        * ``max_uncoupled_mm``: audit limit.  When the measured uncoupled
          length exceeds it the call **fails**, returns the render and
          writes nothing; it never relaxes the geometry.  ``None`` (default)
          measures and reports uncoupled length without a limit.
        * ``via_gap``: **minimum** edge-to-edge via gap; ``None`` resolves
          ``diff_pair_via_gap`` from the netclass, else the resolved pair
          ``gap``.  The written separation may be larger (see
          ``via_sites[].edge_gap_mm``).
        * ``layer_hint``: preferred copper layer, same meaning as the
          single-net tool.  Ignored when the pads do not carry it.

        ``width=None`` resolves the netclass ``diff_pair_width``, falling
        back to the same track width single-net routing would use;
        ``gap=None`` resolves ``diff_pair_gap``, falling back to the same
        clearance single-net routing would use.  The response reports
        ``width_source`` / ``gap_source`` / ``via_gap_source``.  An explicit
        ``width``/``gap`` always wins.  ``True``/``False`` is rejected in
        every numeric slot.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            ref_p: Reference of the start footprint.
            pad_p: P-net pad number on ``ref_p``.
            ref_n: Reference of the end footprint.
            pad_n: N-net pad number on ``ref_n``.
            net_p: P net name.
            net_n: N net name.
            ctx: MCP context (unused).
            width: Explicit track width (mm), overriding the netclass.
            gap: Explicit edge-to-edge pair gap (mm), overriding netclass.
            waypoints: Centreline anchor chain, same schema as
                ``pcb_route_pad_to_pad``: ``{"kind": "waypoint", "pos":
                [x, y], "tol_mm": ...}`` (soft, unreachable anchors are
                reported and skipped) or ``{"kind": "via", "pos": [x, y],
                "to_layer": "B.Cu"}`` (paired vias at that station).
            dry_run: Route and return geometry/metrics/render without
                writing; the board stays byte-identical.  The connectivity
                guards still run: an ``already_connected`` or
                ``same_net_contact`` rejection writes nothing.
            options: Optional dict (``max_uncoupled_mm``, ``via_gap``,
                ``layer_hint``).
            allow_redundant: If ``False`` (default), refuse to route when
                either member net (``net_p`` or ``net_n``) already has its
                two endpoint pads connected, returning ``reason:
                "already_connected"`` with the offending ``net``.  ``True``
                skips that pre-check and restores force-rerouting.  Must be
                a bool.
            allow_same_net_contact: If ``False`` (default), refuse to write
                new copper that touches existing same-net copper (track,
                arc, via or pad) away from the pair's endpoint pads and
                return ``reason: "same_net_contact"`` with a ``collision``
                record.  ``True`` allows intentional branches/merges.  Must
                be a bool.

        Returns:
            JSON text plus (when rendering is enabled) a PNG image block,
            on success and on a handled failure.  The envelope carries the
            pair names, resolved width/gap sources, segments/arcs/vias,
            layers, per-net lengths, ``skew_mm``, ``coupled_mm``,
            ``uncoupled_mm``, ``coupled_ratio`` and ``measured_gap_mm``
            (edge-to-edge, from the written geometry).  A handled failure
            carries ``error`` (plus ``failed_path`` when the router has
            one) and the same render convention.  The board either gains
            the complete pair or is byte-identical.

            Connectivity guards: an ``already_connected`` rejection names
            the offending member ``net``; a ``same_net_contact`` rejection
            names the ``net`` and carries ``collision: {kind, layer,
            location: [x, y]}``.  Both carry ``written: false`` and
            ``backup_path: null``.  A failed post-write connectivity /
            attachment check restores the pre-write board and returns
            ``reason: "connectivity_regression"`` with ``written``,
            ``restored``, ``backup_path`` and ``warning``.  A successful
            write keeps its original response shape (no ``reason`` key).
        """
        if not isinstance(allow_redundant, bool):
            return {"error": "allow_redundant must be a bool"}
        if not isinstance(allow_same_net_contact, bool):
            return {"error": "allow_same_net_contact must be a bool"}
        del ctx  # synchronous routing worker; no progress reporting
        opts: dict[str, Any] = {
            "max_uncoupled_mm": None,
            "via_gap": None,
            "layer_hint": None,
        }
        if options is not None:
            if not isinstance(options, dict):
                return {"error": "'options' must be a dict."}
            unknown = sorted(set(options) - set(opts))
            if unknown:
                return {
                    "error": (
                        f"Unknown option(s): {', '.join(unknown)}. "
                        f"Valid options: {', '.join(sorted(opts))}."
                    )
                }
            opts.update(options)
        req = PairRouteRequest(
            pcb_path=pcb_path,
            ref_p=ref_p,
            pad_p=pad_p,
            ref_n=ref_n,
            pad_n=pad_n,
            net_p=net_p,
            net_n=net_n,
            width=width,
            gap=gap,
            via_gap=opts["via_gap"],
            max_uncoupled_mm=opts["max_uncoupled_mm"],
            layer_hint=opts["layer_hint"],
            waypoints=list(waypoints or []),
        )

        lock = route_lock_for(pcb_path)
        cancel = CancelToken()
        owner = _RouteLockOwner(lock)
        acquired = False
        try:
            await _acquire_route_lock(lock)
            acquired = True
            redundant_nets: set[str] = set()
            precheck_data = await _load_board_for_check(pcb_path)
            if precheck_data is not None:
                try:
                    p_start, p_end, n_start, n_end = resolve_pair_pads(precheck_data, req)
                except PairRouteFailure:
                    pass
                else:
                    for net, start_pad, end_pad in (
                        (net_p, p_start, p_end),
                        (net_n, n_start, n_end),
                    ):
                        if pads_connected(
                            pcb_path,
                            net,
                            (start_pad.ref, start_pad.number),
                            (end_pad.ref, end_pad.number),
                            data=precheck_data,
                        ):
                            if not allow_redundant:
                                return _already_connected_payload(
                                    net,
                                    start_pad.ref,
                                    start_pad.number,
                                    end_pad.ref,
                                    end_pad.number,
                                )
                            redundant_nets.add(net)
            identity = await _identify_board(pcb_path)
            try:
                route_future = asyncio.ensure_future(
                    _to_thread(_pair_route_with_lock, req, cancel, owner)
                )
                route_future.add_done_callback(_consume_future_exception)
                result, rendered = await asyncio.shield(route_future)
            except asyncio.CancelledError:
                cancel.cancel()
                owner.handoff_to_worker()
                raise
            if result is None:
                return rendered

            backup_path: str | None = None
            if dry_run and not allow_same_net_contact and redundant_nets != {net_p, net_n}:
                dry_data = await _load_board_for_check(pcb_path)
                if dry_data is not None:
                    try:
                        p_start, p_end, n_start, n_end = resolve_pair_pads(dry_data, req)
                    except PairRouteFailure:
                        pass
                    else:
                        dry_endpoints = [
                            (
                                net_p,
                                {
                                    (p_start.ref, p_start.number),
                                    (p_end.ref, p_end.number),
                                },
                            ),
                            (
                                net_n,
                                {
                                    (n_start.ref, n_start.number),
                                    (n_end.ref, n_end.number),
                                },
                            ),
                        ]
                        contact = _same_net_contact_payload(
                            pcb_path,
                            dry_data,
                            segments=result.segments,
                            arcs=result.arcs,
                            vias=result.vias,
                            net_endpoints=[
                                entry for entry in dry_endpoints if entry[0] not in redundant_nets
                            ],
                        )
                        if contact is not None:
                            return contact
            if not dry_run:
                if await _identify_board(pcb_path) != identity:
                    return {"error": "board changed during routing; nothing written"}
                data, digest = await _load_with_identity(pcb_path)
                if digest != identity:
                    return {"error": "board changed during routing; nothing written"}
                try:
                    p_start, p_end, n_start, n_end = resolve_pair_pads(data, req)
                except PairRouteFailure as exc:
                    return {"error": str(exc)}
                net_endpoints = [
                    (
                        net_p,
                        {(p_start.ref, p_start.number), (p_end.ref, p_end.number)},
                    ),
                    (
                        net_n,
                        {(n_start.ref, n_start.number), (n_end.ref, n_end.number)},
                    ),
                ]
                if not allow_same_net_contact:
                    contact = _same_net_contact_payload(
                        pcb_path,
                        data,
                        segments=result.segments,
                        arcs=result.arcs,
                        vias=result.vias,
                        net_endpoints=[
                            entry for entry in net_endpoints if entry[0] not in redundant_nets
                        ],
                    )
                    if contact is not None:
                        return contact
                before_islands = {
                    net: copper_components(pcb_path, net, data=data) for net in (net_p, net_n)
                }
                for seg in result.segments:
                    data.append(_segment_to_sexp(seg))
                for arc in result.arcs:
                    data.append(_arc_to_sexp(arc))
                for via in result.vias:
                    data.append(_via_to_sexp(via))
                _apply_shoved_tracks(data, result.moved_pairs)
                # ``_commit_board_with_postcheck`` performs the synchronous
                # final identity check immediately before save_pcb.
                validation_failed = False

                def _validate_pair() -> tuple[bool, str]:
                    nonlocal validation_failed
                    try:
                        errors: list[str] = []
                        for net, start_pad, end_pad in (
                            (net_p, p_start, p_end),
                            (net_n, n_start, n_end),
                        ):
                            split = _connectivity_error(
                                before_islands[net],
                                copper_components(pcb_path, net),
                                net,
                            )
                            if split is not None:
                                errors.append(split)
                            if not pads_connected(
                                pcb_path,
                                net,
                                (start_pad.ref, start_pad.number),
                                (end_pad.ref, end_pad.number),
                            ):
                                errors.append(
                                    "post-write connectivity check failed: net "
                                    f"{net!r} endpoints {start_pad.ref}/"
                                    f"{start_pad.number} and {end_pad.ref}/"
                                    f"{end_pad.number} are not connected"
                                )
                    except Exception:
                        validation_failed = True
                        raise
                    if errors:
                        validation_failed = True
                        return False, "; ".join(errors)
                    return True, ""

                commit = _commit_board_with_postcheck(pcb_path, data, identity, _validate_pair)
                if validation_failed:
                    return {
                        "error": commit["error"] or "post-write connectivity check failed",
                        "reason": REASON_CONNECTIVITY_REGRESSION,
                        "written": commit["written"],
                        "restored": commit["restored"],
                        "backup_path": commit["backup_path"],
                        "warning": commit["warning"],
                    }
                if commit["error"] is not None:
                    error = commit["error"]
                    if error == "board changed during tuning; nothing written":
                        error = "board changed during routing; nothing written"
                    return {"error": error}
                backup_path = commit["backup_path"]

            resp = {
                "pair": {"p": net_p, "n": net_n},
                "width": result.width,
                "width_source": result.width_source,
                "gap": result.gap,
                "gap_source": result.gap_source,
                "via_gap": result.via_gap,
                "via_gap_source": result.via_gap_source,
                "segment_count": len(result.segments),
                "segments": [
                    {
                        "x1": s.x1,
                        "y1": s.y1,
                        "x2": s.x2,
                        "y2": s.y2,
                        "width": s.width,
                        "layer": s.layer,
                        "net": s.net,
                    }
                    for s in result.segments
                ],
                "arc_count": len(result.arcs),
                "arcs": [
                    {
                        "start": list(a.start),
                        "mid": list(a.mid),
                        "end": list(a.end),
                        "width": a.width,
                        "layer": a.layer,
                        "net": a.net,
                    }
                    for a in result.arcs
                ],
                "via_count": len(result.vias),
                "vias": [
                    {
                        "x": v.x,
                        "y": v.y,
                        "diameter": v.diameter,
                        "drill": v.drill,
                        "layers": [v.layers[0], v.layers[1]],
                        "net": v.net,
                    }
                    for v in result.vias
                ],
                "via_sites": result.via_sites,
                "layers_used": list(result.layers_used),
                "start": list(result.start),
                "end": list(result.end),
                "length_p_mm": result.length_p_mm,
                "length_n_mm": result.length_n_mm,
                "skew_mm": result.skew_mm,
                "coupled_mm": result.coupled_mm,
                "uncoupled_mm": result.uncoupled_mm,
                "uncoupled_side": result.uncoupled_side,
                "coupled_ratio": result.coupled_ratio,
                "measured_gap_mm": result.measured_gap_mm,
                "max_uncoupled_mm": result.max_uncoupled_mm,
                "waypoint_violated": result.waypoint_violated,
                "violated_waypoints": [list(pt) for pt in result.violated_waypoints],
                "backup_path": backup_path,
                "pcb_path": pcb_path,
                "dry_run": dry_run,
            }
            return _route_payload(resp, rendered)
        finally:
            if acquired:
                owner.release_from_loop()

    @mcp.tool()
    async def pcb_tune_length(
        pcb_path: str,
        nets: list[dict],
        ctx: Context | None,
        dry_run: bool = False,
        options: dict | None = None,
    ) -> tuple[str, Image] | str:
        """Tune single-net copper length with arc-based meanders.

        One homogeneous item schema (no ``kind`` discriminator)::

            {"net": "CLK", "target_mm": 55.0, "tolerance_mm": 0.05,
             "region": [x_min, y_min, x_max, y_max]}

        The delay variant replaces the length family with a ps family::

            {"net": "CLK", "target_ps": 390.0, "tolerance_ps": 0.5,
             "region": [x_min, y_min, x_max, y_max]}

        ``target_mm`` is an absolute copper length or the literal
        ``"longest"``.  ``"longest"`` turns the call into group matching:
        the target is the longest net **in the submitted list** measured
        from written geometry, and every other item is tuned to it (the
        longest itself is a no-op; a single-item ``"longest"`` is a no-op
        success).  ``tolerance_mm`` is the acceptance band around the
        target and is required (> 0); there is no invented default.
        ``region`` is optional, **per item**, ``[x_min, y_min, x_max,
        y_max]`` in board mm (+Y down) — the same box shape the render
        tools use; meanders are placed inside it.

        **Units are mutually exclusive.**  Supply exactly one family:
        ``target_mm`` + ``tolerance_mm``, or ``target_ps`` +
        ``tolerance_ps``.  Mixing families (for example ``target_mm`` with
        ``tolerance_ps``) or omitting both is a structured per-item error
        that names the conflicting keys and writes nothing; there is no
        silent precedence.  ``target_ps`` accepts an absolute delay or
        ``"longest"``; a ps ``"longest"`` resolves against the submitted
        items' measured delays, independently of any mm ``"longest"`` in
        the same call.  The delay model is the length report's:
        ``3.3356 * length_mm * sqrt(eps_r)`` with each copper layer's
        stackup er and a via barrel at the mean dielectric er.  A
        meander's added delay uses the er of the layer it actually lands
        on, so on a board whose layers differ in er an equal-mm target
        does not equal equal delay — use ``target_ps`` for that.
        ``current_ps`` comes from the same measurement as the length
        report; an unrouted/pour-only net keeps the existing error path.

        Geometry: each meander is a G1-rounded half-ring trombone — a
        tangent entry quarter, a half-ring reversal, an exit quarter and
        straight legs, emitted as the router's existing 3-point arcs.
        Added length is recomputed from the generated copper minus the
        track it replaces, so it is the geometric delta of the write.  The
        tuner measures the available amplitude against the board's
        clearance before generating anything; when the legal window cannot
        add enough it refuses with exactly
        ``{"success": false, "reason": "insufficient amplitude",
        "max_amplitude_mm": ..., "shortfall_mm": ...}`` plus the render and
        writes nothing.  A ps item reports ``shortfall_ps`` instead;
        ``shortfall_mm`` and ``shortfall_ps`` may both appear when a
        mixed-unit call refuses items of both families (each is the worst
        shortfall among its family, and ``max_amplitude_mm`` is the largest
        ceiling among all refused items).

        Lengths are **pad-to-pad** — the same basis as
        ``pcb_get_length_report``'s default — for ``current_mm``,
        ``target_mm`` and ``achieved_mm``; each item also reports
        ``copper_length_mm`` (all written copper, stubs included).  A ps
        item reports the delay family alongside the geometry:
        ``current_ps``, the resolved ``target_ps``, ``tolerance_ps``,
        ``achieved_ps`` and ``added_ps``, while ``achieved_mm`` /
        ``added_mm`` keep describing the copper actually added.  After
        the write the pad-to-pad length is measured again (and for a ps
        item the delay, with ``written_delay_ps`` mirroring
        ``written_length_mm``): if it did not grow by the planned
        ``added_mm``/``added_ps`` within the item's tolerance, or if
        the net's copper islands split — a cut branch adds an island, or one
        island's nodes end up in more than one — the pre-call bytes are
        restored, the item reports ``error`` and ``written: false``.
        On that failure ``achieved_mm`` (and ``achieved_ps``) describes the
        restored board and
        ``written_length_mm`` keeps the discarded write's measurement (the
        same rule as the skew tool's
        ``skew_after_mm`` / ``written_skew_mm``); every item of a call that
        wrote nothing becomes ``error`` with ``added_mm: 0.0`` (and
        ``added_ps: 0.0``) and its plan's copper in ``planned_added_mm``
        (``planned_added_ps``).  A rollback that itself
        fails reports ``written: true`` plus a ``warning`` naming where the
        pre-call bytes are.  A pad pair may reach one file record along
        several branches; the tuner keeps **one window per record** (the
        longest piece) and refuses with a ``hint`` when that rule is the
        reason the target is out of reach.
        Meanders are placed only on straight segments that lie on the
        pad-to-pad tree; if only off-tree copper could host the needed
        meander the item is refused with
        ``reason: "segment_not_on_pad_to_pad_path"`` (adding copper on a
        stub cannot change the pad-to-pad length).

        **All-or-nothing per call:** if any item cannot reach its target
        (refused, invalid, unrouted, or asked to shorten), the whole call
        writes nothing and reports every item's status.  A net already
        inside its tolerance is a no-op, so a second identical call changes
        nothing (byte-identical board).

        ``options``: ``style`` (``trombone`` default, ``accordion``,
        ``round``), ``amplitude_mm`` (cap; an explicit value wins but must
        still pass the clearance audit), ``spacing_mm`` (straight baseline
        between units; default 0).

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            nets: One or more tuning items (schema above).
            ctx: MCP context (unused).
            dry_run: Plan and render without writing.
            options: Optional style/amplitude/spacing overrides.

        Returns:
            JSON text plus (when rendering is enabled) a PNG image block,
            on success and on a handled failure.  The envelope carries
            per-item status (``tuned``/``noop``/``refused``/``error``),
            ``current_mm``/``target_mm``/``achieved_mm``/``added_mm``, and
            ``written``; a call containing at least one ps item also sums
            ``total_added_ps`` (its mm items keep the identical response
            shape).  Cancellation raises ``RouteCancelled`` and writes
            nothing.
        """
        del ctx  # synchronous planning worker; no progress reporting

        opts: dict[str, Any] = {"style": "trombone", "amplitude_mm": None, "spacing_mm": None}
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
            opts.update(options)
        style = opts["style"]
        if style not in ("trombone", "accordion", "round"):
            return {
                "success": False,
                "error": (f"style must be 'trombone', 'accordion' or 'round', got {style!r}."),
            }
        for key in ("amplitude_mm", "spacing_mm"):
            value = opts[key]
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int | float):
                return {"success": False, "error": f"Option '{key}' must be a number."}
            if value < 0 or value != value or value in (float("inf"), float("-inf")):
                return {
                    "success": False,
                    "error": f"Option '{key}' must be a finite non-negative number.",
                }
            opts[key] = float(value)
        spacing = opts["spacing_mm"] if opts["spacing_mm"] is not None else 0.0
        amplitude = opts["amplitude_mm"]

        if not isinstance(nets, list) or not nets:
            return {"success": False, "error": "'nets' must be a non-empty list of items."}

        items: list[dict[str, Any]] = []
        for index, raw in enumerate(nets):
            item: dict[str, Any] = {"index": index, "errors": []}
            items.append(item)
            if not isinstance(raw, dict):
                item["errors"].append(f"item {index} must be a dict")
                continue
            unknown = sorted(
                set(raw)
                - {"net", "target_mm", "tolerance_mm", "target_ps", "tolerance_ps", "region"}
            )
            if unknown:
                item["errors"].append(f"unknown key(s): {', '.join(unknown)}")
            net = raw.get("net")
            if not isinstance(net, str) or not net:
                item["errors"].append("'net' must be a non-empty string")
            item["net"] = net if isinstance(net, str) else None
            mm_keys = [key for key in ("target_mm", "tolerance_mm") if key in raw]
            ps_keys = [key for key in ("target_ps", "tolerance_ps") if key in raw]
            if mm_keys and ps_keys:
                item["errors"].append(
                    f"mm key(s) {', '.join(mm_keys)} and ps key(s) "
                    f"{', '.join(ps_keys)} are mutually exclusive; supply exactly "
                    "one unit family"
                )
                unit = None
            elif mm_keys:
                unit = "mm"
            elif ps_keys:
                unit = "ps"
            else:
                item["errors"].append(
                    "exactly one unit family is required: "
                    "'target_mm'/'tolerance_mm' or 'target_ps'/'tolerance_ps'"
                )
                unit = None
            item["unit"] = unit
            if unit == "mm":
                target = raw.get("target_mm")
                if target == "longest":
                    item["target"] = "longest"
                elif isinstance(target, bool) or not isinstance(target, int | float):
                    item["errors"].append("'target_mm' must be a number or 'longest'")
                    item["target"] = None
                elif not (target == target and abs(float(target)) != float("inf")):
                    item["errors"].append("'target_mm' must be finite")
                    item["target"] = None
                else:
                    item["target"] = float(target)
                tolerance = raw.get("tolerance_mm")
                if isinstance(tolerance, bool) or not isinstance(tolerance, int | float):
                    item["errors"].append("'tolerance_mm' is required and must be a number")
                    item["tolerance"] = None
                elif tolerance <= 0 or tolerance != tolerance or tolerance == float("inf"):
                    item["errors"].append("'tolerance_mm' must be a finite number > 0")
                    item["tolerance"] = None
                else:
                    item["tolerance"] = float(tolerance)
            elif unit == "ps":
                target = raw.get("target_ps")
                if target == "longest":
                    item["target"] = "longest"
                elif isinstance(target, bool) or not isinstance(target, int | float):
                    item["errors"].append("'target_ps' must be a number or 'longest'")
                    item["target"] = None
                elif not (target == target and abs(float(target)) != float("inf")):
                    item["errors"].append("'target_ps' must be finite")
                    item["target"] = None
                else:
                    item["target"] = float(target)
                tolerance = raw.get("tolerance_ps")
                if isinstance(tolerance, bool) or not isinstance(tolerance, int | float):
                    item["errors"].append("'tolerance_ps' is required and must be a number")
                    item["tolerance"] = None
                elif tolerance <= 0 or tolerance != tolerance or tolerance == float("inf"):
                    item["errors"].append("'tolerance_ps' must be a finite number > 0")
                    item["tolerance"] = None
                else:
                    item["tolerance"] = float(tolerance)
            else:
                item["target"] = None
                item["tolerance"] = None
            region = raw.get("region")
            if region is None:
                item["region"] = None
            else:
                try:
                    if isinstance(region, list) and any(
                        isinstance(v, bool) or not isinstance(v, int | float) for v in region
                    ):
                        raise ValueError("region entries must be numbers")
                    item["region"] = _validate_region(region)
                except (TypeError, ValueError) as exc:
                    item["errors"].append(str(exc))
                    item["region"] = None
            if item["errors"]:
                item["status"] = "error"
                item["error"] = "; ".join(item["errors"])

        seen_nets: set[str] = set()
        for item in items:
            if item.get("status") == "error":
                continue
            net = item.get("net")
            if not isinstance(net, str) or not net:
                continue
            if net in seen_nets:
                item["status"] = "error"
                item["error"] = f"duplicate tuning item for net {net!r}"
            else:
                seen_nets.add(net)

        lock = route_lock_for(pcb_path)
        cancel = CancelToken()
        owner = _RouteLockOwner(lock)
        acquired = False
        try:
            await _acquire_route_lock(lock)
            acquired = True
            identity = await _identify_board(pcb_path)
            try:
                future = asyncio.ensure_future(
                    _to_thread(
                        _tune_with_lock,
                        pcb_path,
                        items,
                        style,
                        amplitude,
                        spacing,
                        cancel,
                        owner,
                    )
                )
                future.add_done_callback(_consume_future_exception)
                outcome, rendered = await asyncio.shield(future)
            except asyncio.CancelledError:
                cancel.cancel()
                owner.handoff_to_worker()
                raise
            if outcome is None:
                return rendered

            backup_path: str | None = None
            commit_error: str | None = None
            warning: str | None = None
            wrote = False
            if outcome.plans and not dry_run:
                if await _identify_board(pcb_path) != identity:
                    return {"error": "board changed during tuning; nothing written"}
                data, digest = await _load_with_identity(pcb_path)
                if digest != identity:
                    return {"error": "board changed during tuning; nothing written"}
                try:
                    apply_plans(data, outcome.plans)
                except MeanderError as exc:
                    return {"error": str(exc), "written": False}
                tuned_items = [item for item in outcome.items if item.get("status") == "tuned"]
                for item in tuned_items:
                    # Stable field: null means the write never happened.
                    item.setdefault("written_length_mm", None)
                    if item.get("unit") == "ps":
                        item.setdefault("written_delay_ps", None)
                # Pad-to-pad length alone cannot see a same-net branch that
                # is not on the tree: the tuner could cut it and still measure
                # the target.  Compare the copper partitions so that fails.
                islands_before = {
                    item["net"]: copper_components(pcb_path, item["net"]) for item in tuned_items
                }

                def _validate_tuned_lengths() -> tuple[bool, str]:
                    failures: list[str] = []
                    for item in tuned_items:
                        measured = measure_net(pcb_path, item["net"], pad_to_pad=True)
                        actual = measured["length_mm"]
                        expected = item["current_mm"] + item["added_mm"]
                        item["written_length_mm"] = (
                            None if actual is None else round(float(actual), 6)
                        )
                        if item.get("unit") == "ps":
                            # Delay is authoritative for a ps item, so the
                            # length growth check below (the mm ``elif``) is
                            # skipped; ``written_length_mm`` set just above is
                            # informational only, mirroring the mm field.
                            actual_ps = measured["delay_ps"]
                            expected_ps = item["current_ps"] + item["added_ps"]
                            item["written_delay_ps"] = (
                                None if actual_ps is None else round(float(actual_ps), 6)
                            )
                            # ps targets compose round6 added_mm with each
                            # host's rate (<= ~6e-6 ps); the band absorbs
                            # that, the mm branch below keeps 1e-9.
                            if (
                                actual_ps is None
                                or abs(actual_ps - expected_ps) > item["tolerance_ps"] + 1e-5
                            ):
                                item["status"] = "error"
                                item["error"] = (
                                    "post-write delay "
                                    f"{actual_ps} ps does not match the reported achieved "
                                    f"{expected_ps} ps (tolerance "
                                    f"{item['tolerance_ps']} ps)"
                                )
                                failures.append(f"{item['net']}: {item['error']}")
                                continue
                        elif actual is None or abs(actual - expected) > item["tolerance"] + 1e-9:
                            item["status"] = "error"
                            item["error"] = (
                                "post-write pad-to-pad length "
                                f"{actual} mm does not match the reported achieved "
                                f"{expected} mm (tolerance {item['tolerance']} mm)"
                            )
                            failures.append(f"{item['net']}: {item['error']}")
                            continue
                        split = _connectivity_error(
                            islands_before[item["net"]],
                            copper_components(pcb_path, item["net"]),
                            item["net"],
                        )
                        if split is not None:
                            item["status"] = "error"
                            item["error"] = split
                            failures.append(f"{item['net']}: {item['error']}")
                    return (not failures, "; ".join(failures))

                commit = _commit_board_with_postcheck(
                    pcb_path, data, identity, _validate_tuned_lengths
                )
                wrote = commit["written"]
                backup_path = commit["backup_path"]
                warning = commit["warning"]
                commit_message = commit["error"]
                commit_error = commit_message
                if commit_message is not None and commit["restored"]:
                    commit_error = (
                        "post-write validation failed; the board was restored "
                        f"to its pre-call bytes: {commit_message}"
                    )
                if commit_message is not None and not commit["written"]:
                    # Nothing was written: the plan is not a result.  Every
                    # item that had been tuned is rolled back, and added_mm
                    # stops describing copper that is not on the board.
                    for item in tuned_items:
                        item["planned_added_mm"] = item.get("added_mm")
                        item["added_mm"] = 0.0
                        if item.get("unit") == "ps":
                            item["planned_added_ps"] = item.get("added_ps")
                            item["added_ps"] = 0.0
                        item["status"] = "error"
                        if not item.get("error"):
                            item["error"] = f"rolled back; nothing written: {commit_message}"
                # Report the board that actually exists: after a rollback the
                # achieved value is the restored length, while
                # written_length_mm keeps the discarded write.
                for item in tuned_items:
                    measured_pad = measure_net(pcb_path, item["net"], pad_to_pad=True)
                    item["achieved_mm"] = measured_pad["length_mm"]
                    if item.get("unit") == "ps":
                        item["achieved_ps"] = measured_pad["delay_ps"]

            payload = {
                "success": commit_error is None,
                "written": wrote,
                "dry_run": dry_run,
                "style": style,
                "items": outcome.items,
                "total_added_mm": round(
                    sum(item.get("added_mm") or 0.0 for item in outcome.items), 6
                ),
                "backup_path": backup_path,
                "pcb_path": pcb_path,
            }
            ps_items = [item for item in outcome.items if item.get("unit") == "ps"]
            if ps_items:
                payload["total_added_ps"] = round(
                    sum(item.get("added_ps") or 0.0 for item in ps_items), 6
                )
            _strip_item_unit(outcome.items)
            if commit_error is not None:
                payload["error"] = commit_error
            if warning is not None:
                payload["warning"] = warning
            return _route_payload(payload, rendered)
        finally:
            if acquired:
                owner.release_from_loop()

    @mcp.tool()
    async def pcb_tune_diff_pair_skew(
        pcb_path: str,
        pairs: list[dict],
        ctx: Context | None,
        dry_run: bool = False,
        options: dict | None = None,
    ) -> tuple[str, Image] | str:
        """Lengthen the short side of a differential pair to bound skew.

        Item schema::

            {"pair": "USB_P", "max_skew_mm": 0.05,
             "region": [x_min, y_min, x_max, y_max]}

        The delay variant replaces the band with a ps band::

            {"pair": "USB_P", "max_skew_ps": 0.5,
             "region": [x_min, y_min, x_max, y_max]}

        ``max_skew_mm`` and ``max_skew_ps`` are mutually exclusive: supply
        exactly one, otherwise the item is a structured error that names
        both keys and nothing is written.  In ps mode the **short side is
        chosen by measured delay** (not by mm), the target is the long
        side's delay, and the added meander delay is converted with the er
        of the layer it lands on.  Delays use the length report's model:
        ``3.3356 * length_mm * sqrt(eps_r)`` per copper layer with the via
        barrel at the mean dielectric er, so a pair whose sides have equal
        copper mm but different layer/via content is correctly skewed in ps.
        ``max_uncoupled_mm`` remains a hard geometric cap and the coupled
        span stays byte-identical either way.

        ``pair`` accepts the same identifier form as
        ``list_nets(pairs=True)`` / ``pcb_get_length_report(scope="pair")``:
        a net name that participates in a pair (its partner is resolved from
        the ``_P``/``_N`` suffix or explicit netclass marking), or
        ``"<net_a>/<net_b>"`` for two nets that are each other's pair.
        ``region`` is per item, the same ``[x_min, y_min, x_max, y_max]``
        board-mm box the tune/length tools use.

        Invariants, in priority order:

        * **Only the short side is lengthened.**  The long side is never
          shortened, re-routed, or touched, and no via is removed.
        * **Coupled copper stays byte-identical.**  Meanders are fitted only
          into the short side's **uncoupled sub-runs**.  A record counts as
          part of the coupled span when at least 80% of its length sits at
          the target centreline distance (``width + gap``) within 10 µm;
          such a record is never replaced.  A partly coupled record still
          contributes its uncoupled part as the placement window, so a span
          with a long coupled portion stays tunable on its uncoupled run.
          A tuner that re-routes the pair would change the coupled record
          set even with the right total length.
        * ``max_skew_mm`` is the acceptance band: ``|skew| <= max_skew_mm``
          after the write.  A pair already inside it is a no-op.
          ``max_skew_ps`` is the same band in delay; a ps item's written
          delay skew must satisfy ``skew_after_ps <= max_skew_ps``.
        * ``max_uncoupled_mm`` (option) is a hard limit on the short side's
          uncoupled length after tuning.  If the needed meander would push
          it over, the item is refused — the limit is never relaxed.

        ``options`` (same meander knobs as ``pcb_tune_length``):
        ``style`` (``trombone`` default, ``accordion``, ``round``),
        ``amplitude_mm``, ``spacing_mm`` and ``max_uncoupled_mm``.

        **All-or-nothing per call:** if any item cannot meet its invariants
        (unknown pair, unrouted pair, no legal uncoupled window, uncoupled
        limit, unable to land inside the skew band), the whole call writes
        nothing and reports every item's status.  A post-write re-measure
        that violates the band, or that splits either net's copper islands
        (compared as partitions, not counts), restores the pre-call bytes
        and fails the item: ``skew_after_mm``/``skew_after_ps`` describe
        the board that remains (the restored board on failure) while
        ``written_skew_mm``/``written_skew_ps`` keep the discarded write's
        measurement.  Every item of a call that
        wrote nothing becomes ``error`` with ``added_mm: 0.0`` (and
        ``added_ps: 0.0``) and its plan's copper in
        ``planned_added_mm``/``planned_added_ps``; a rollback that itself
        fails reports
        ``written: true`` plus a ``warning`` naming where the pre-call bytes
        are.  A pair inside the band is a no-op.
        No legal window refuses with the P2 insufficient-amplitude shape
        (a ps item carries ``shortfall_ps``).  ``True``/``False`` is
        rejected in every numeric slot.  ``dry_run`` plans, measures and
        renders without writing; cancellation raises ``RouteCancelled`` and
        writes nothing.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            pairs: One or more skew items (schema above).
            ctx: MCP context (unused).
            dry_run: Plan and render without writing.
            options: Optional style/amplitude/spacing/uncoupled overrides.

        Returns:
            JSON text plus (when rendering is enabled) a PNG image block, on
            success and handled failure.  Each item reports its pair, both
            net lengths, ``skew_before_mm``/``skew_after_mm``, ``added_mm``,
            ``uncoupled_mm`` and status (``tuned``/``noop``/``refused``/
            ``error``); ``written`` says whether the board changed.  A ps
            item additionally reports ``max_skew_ps``,
            ``skew_before_ps``/``skew_after_ps``, ``delay_p_ps``/
            ``delay_n_ps`` and ``added_ps``, and a ps-containing call sums
            ``total_added_ps``.
        """
        del ctx  # synchronous planning worker; no progress reporting

        opts: dict[str, Any] = {
            "style": "trombone",
            "amplitude_mm": None,
            "spacing_mm": None,
            "max_uncoupled_mm": None,
        }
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
            opts.update(options)
        style = opts["style"]
        if style not in ("trombone", "accordion", "round"):
            return {
                "success": False,
                "error": (f"style must be 'trombone', 'accordion' or 'round', got {style!r}."),
            }
        for key in ("amplitude_mm", "spacing_mm", "max_uncoupled_mm"):
            value = opts[key]
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int | float):
                return {"success": False, "error": f"Option '{key}' must be a number."}
            if value < 0 or value != value or value == float("inf"):
                return {
                    "success": False,
                    "error": f"Option '{key}' must be a finite non-negative number.",
                }
            opts[key] = float(value)
        spacing = opts["spacing_mm"] if opts["spacing_mm"] is not None else 0.0

        if not isinstance(pairs, list) or not pairs:
            return {"success": False, "error": "'pairs' must be a non-empty list of items."}

        items: list[dict[str, Any]] = []
        for index, raw in enumerate(pairs):
            item: dict[str, Any] = {"index": index, "errors": []}
            items.append(item)
            if not isinstance(raw, dict):
                item["errors"].append(f"item {index} must be a dict")
                item["status"] = "error"
                item["error"] = "; ".join(item["errors"])
                continue
            unknown = sorted(set(raw) - {"pair", "max_skew_mm", "max_skew_ps", "region"})
            if unknown:
                item["errors"].append(f"unknown key(s): {', '.join(unknown)}")
            identifier = raw.get("pair")
            if not isinstance(identifier, str) or not identifier:
                item["errors"].append("'pair' must be a non-empty pair identifier")
                item["pair"] = None
            else:
                item["pair"] = identifier
            has_mm = "max_skew_mm" in raw
            has_ps = "max_skew_ps" in raw
            if has_mm and has_ps:
                item["errors"].append(
                    "'max_skew_mm' and 'max_skew_ps' are mutually exclusive; "
                    "supply exactly one skew band"
                )
                unit = None
            elif has_mm:
                unit = "mm"
            elif has_ps:
                unit = "ps"
            else:
                item["errors"].append("exactly one of 'max_skew_mm' or 'max_skew_ps' is required")
                unit = None
            item["unit"] = unit
            if unit is not None:
                key = "max_skew_ps" if unit == "ps" else "max_skew_mm"
                skew = raw.get(key)
                if isinstance(skew, bool) or not isinstance(skew, int | float):
                    item["errors"].append(f"'{key}' is required and must be a number")
                    item["max_skew"] = None
                elif skew <= 0 or skew != skew or skew == float("inf"):
                    item["errors"].append(f"'{key}' must be a finite number > 0")
                    item["max_skew"] = None
                else:
                    item["max_skew"] = float(skew)
            else:
                item["max_skew"] = None
            region = raw.get("region")
            if region is None:
                item["region"] = None
            else:
                try:
                    if isinstance(region, list) and any(
                        isinstance(v, bool) or not isinstance(v, int | float) for v in region
                    ):
                        raise ValueError("region entries must be numbers")
                    item["region"] = _validate_region(region)
                except (TypeError, ValueError) as exc:
                    item["errors"].append(str(exc))
                    item["region"] = None
            if item["errors"]:
                item["status"] = "error"
                item["error"] = "; ".join(item["errors"])

        # Duplicate detection runs on the resolved pair, not the raw
        # identifier: ``USB_P`` and ``USB_N/USB_P`` name the same pair.
        seen_pairs: set[frozenset[str]] = set()
        for item in items:
            if item.get("status") == "error":
                continue
            pair = item.get("pair")
            if not isinstance(pair, str) or not pair:
                continue
            resolved, _error = _resolve_pairs(pcb_path, [pair])
            if len(resolved) != 1:
                continue  # the worker reports the identifier error per item
            _label, net_p, net_n = resolved[0]
            key = frozenset((net_p, net_n))
            if key in seen_pairs:
                item["status"] = "error"
                item["error"] = (
                    f"duplicate pair item for {pair!r} (already requested as {net_p}/{net_n})"
                )
            else:
                seen_pairs.add(key)

        lock = route_lock_for(pcb_path)
        cancel = CancelToken()
        owner = _RouteLockOwner(lock)
        acquired = False
        try:
            await _acquire_route_lock(lock)
            acquired = True
            identity = await _identify_board(pcb_path)
            try:
                future = asyncio.ensure_future(
                    _to_thread(
                        _skew_with_lock,
                        pcb_path,
                        items,
                        style,
                        opts["amplitude_mm"],
                        spacing,
                        opts["max_uncoupled_mm"],
                        cancel,
                        owner,
                    )
                )
                future.add_done_callback(_consume_future_exception)
                outcome, rendered = await asyncio.shield(future)
            except asyncio.CancelledError:
                cancel.cancel()
                owner.handoff_to_worker()
                raise
            if outcome is None:
                return rendered

            backup_path: str | None = None
            commit_error: str | None = None
            warning: str | None = None
            wrote = False
            if outcome.plans and not dry_run:
                if await _identify_board(pcb_path) != identity:
                    return {"error": "board changed during tuning; nothing written"}
                data, digest = await _load_with_identity(pcb_path)
                if digest != identity:
                    return {"error": "board changed during tuning; nothing written"}
                try:
                    apply_plans(data, outcome.plans)
                except MeanderError as exc:
                    return {"error": str(exc), "written": False}
                tuned_items = [item for item in outcome.items if item.get("status") == "tuned"]
                islands_before = {
                    net: copper_components(pcb_path, net)
                    for item in tuned_items
                    for net in (item.get("net_p"), item.get("net_n"))
                    if isinstance(net, str)
                }

                def _validate_skew() -> tuple[bool, str]:
                    failures: list[str] = []
                    for item in _measure_written_skew(pcb_path, tuned_items):
                        failures.append(f"{item.get('pair')}: {item.get('error')}")
                    for item in tuned_items:
                        if item.get("status") == "error":
                            continue
                        for net in (item.get("net_p"), item.get("net_n")):
                            if not isinstance(net, str):
                                continue
                            split = _connectivity_error(
                                islands_before[net],
                                copper_components(pcb_path, net),
                                net,
                            )
                            if split is not None:
                                item["status"] = "error"
                                item["error"] = split
                                failures.append(f"{item.get('pair')}: {item['error']}")
                                break
                    return (not failures, "; ".join(failures))

                commit = _commit_board_with_postcheck(pcb_path, data, identity, _validate_skew)
                wrote = commit["written"]
                backup_path = commit["backup_path"]
                warning = commit["warning"]
                commit_message = commit["error"]
                commit_error = commit_message
                if commit_message is not None and commit["restored"]:
                    commit_error = (
                        "post-write validation failed; the board was restored "
                        f"to its pre-call bytes: {commit_message}"
                    )
                if commit_message is not None and not commit["written"]:
                    for item in tuned_items:
                        item["planned_added_mm"] = item.get("added_mm")
                        item["added_mm"] = 0.0
                        if item.get("unit") == "ps":
                            item["planned_added_ps"] = item.get("added_ps")
                            item["added_ps"] = 0.0
                        item["status"] = "error"
                        if not item.get("error"):
                            item["error"] = f"rolled back; nothing written: {commit_message}"
                # skew_after_mm describes the board that remains; a rolled-back
                # call keeps its discarded measurement in written_skew_mm.
                _finalize_skew_metrics(pcb_path, outcome.items)

            payload = {
                "success": commit_error is None,
                "written": wrote,
                "dry_run": dry_run,
                "style": style,
                "items": outcome.items,
                "total_added_mm": round(
                    sum(item.get("added_mm") or 0.0 for item in outcome.items), 6
                ),
                "backup_path": backup_path,
                "pcb_path": pcb_path,
            }
            ps_items = [item for item in outcome.items if item.get("unit") == "ps"]
            if ps_items:
                payload["total_added_ps"] = round(
                    sum(item.get("added_ps") or 0.0 for item in ps_items), 6
                )
            _strip_item_unit(outcome.items)
            if commit_error is not None:
                payload["error"] = commit_error
            if warning is not None:
                payload["warning"] = warning
            return _route_payload(payload, rendered)
        finally:
            if acquired:
                owner.release_from_loop()

    @mcp.tool()
    async def pcb_add_vias(
        pcb_path: str,
        vias: list[dict[str, Any]],
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Add one or more through-hole vias to the PCB in a single write.

        Each element of ``vias`` is a dict with the keys ``x``, ``y``,
        ``net`` plus optional ``diameter`` (default 0.8), ``drill``
        (default 0.4), ``layers`` (default ``("F.Cu", "B.Cu")``).  Pass a
        single-element list for a one-off via, or many for ground-plane
        stitching / fan-out.  All vias are written in one PCB rewrite so
        a single ``.bak`` covers the whole batch.

        Before writing, the tool checks each via against:

        * the matching ``.kicad_pro`` netclass rules — ``via_diameter``
          and ``via_drill`` must match the net's netclass (within
          1 micron); the project file must exist and the net must
          resolve to a class (or ``Default``).
        * the existing board geometry — the via's pad ring must not
          overlap any footprint courtyard, other-net track/via, or
          zone keepout, and must stay inside the board outline with
          the configured ``min_copper_edge_clearance``.

        Any violation rejects the whole batch; the file is left
        untouched.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            vias: List of via descriptor dicts (1 or more).
            ctx: MCP context (unused).

        Returns:
            dict with ``via_count``, ``vias`` (list of written via
            dicts), and ``backup_path``.  An empty list is a no-op
            (no write, no backup).  An ``{"error": "..."}`` return
            indicates the entire batch was rejected; the file is left
            untouched.
        """
        try:
            out_vias: list[OutputVia] = []
            for spec in vias:
                out_vias.append(
                    OutputVia(
                        x=float(spec["x"]),
                        y=float(spec["y"]),
                        diameter=float(spec.get("diameter", 0.8)),
                        drill=float(spec.get("drill", 0.4)),
                        layers=tuple(spec.get("layers", ("F.Cu", "B.Cu"))),
                        net=str(spec["net"]),
                    )
                )
        except (KeyError, TypeError, ValueError) as exc:
            return {"error": f"Invalid via descriptor: {exc}"}
        if not out_vias:
            return {"via_count": 0, "vias": [], "backup_path": None, "pcb_path": pcb_path}

        # Pre-flight: check netclass rules and position.  Any violation
        # rejects the whole batch; the file is not modified.
        proposed = [
            ProposedVia(
                x=v.x,
                y=v.y,
                diameter=v.diameter,
                drill=v.drill,
                layers=v.layers,
                net=v.net,
            )
            for v in out_vias
        ]
        violations = check_vias(pcb_path, proposed)
        if violations:
            lines = [f"rejected {len(violations)} via violation(s):"]
            for vio in violations:
                idx = vio.index if vio.index >= 0 else "*"
                lines.append(f"  - via #{idx} [{vio.kind}] {vio.message}")
            return {
                "error": "\n".join(lines),
                "violations": [
                    {
                        "index": v.index,
                        "kind": v.kind,
                        "message": v.message,
                        **v.detail,
                    }
                    for v in violations
                ],
            }
        data = load_pcb(pcb_path)
        for via in out_vias:
            data.append(_via_to_sexp(via))
        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}
        return {
            "via_count": len(out_vias),
            "vias": [
                {
                    "x": v.x,
                    "y": v.y,
                    "diameter": v.diameter,
                    "drill": v.drill,
                    "layers": list(v.layers),
                    "net": v.net,
                }
                for v in out_vias
            ],
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }

    @mcp.tool()
    async def pcb_delete_tracks(
        pcb_path: str,
        segments: list[dict[str, Any]],
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Delete specific track segments by their endpoint coordinates.

        Each element of ``segments`` is a dict with ``x1``, ``y1``, ``x2``,
        ``y2`` and optional ``layer``.  A matching ``(segment ...)`` or
        ``(arc ...)`` entry is removed when both endpoints match within
        0.01 mm (either direction) and (if specified) the layer matches.
        Arc tracks match on their start/end endpoints — pass the arc's
        two ends as reported by the router (the mid point is ignored).

        A ``.bak`` backup is created before any modification.  An empty
        match list (``[]``) is a no-op — no backup, no write.  Returns the
        count of segments actually deleted (some may have already been
        removed by a previous call).

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            segments: List of track descriptors, each with
                ``x1``, ``y1``, ``x2``, ``y2`` and optional ``layer``
                (matches straight segments and arc tracks alike).
            ctx: MCP context (unused).

        Returns:
            dict with ``deleted_count``, ``matched_count`` (how many of
            the input descriptors found a match), ``not_found`` (descriptors
            that did not match any segment), ``backup_path``, and
            ``pcb_path``.
        """
        if not segments:
            return {
                "deleted_count": 0,
                "matched_count": 0,
                "not_found": [],
                "backup_path": None,
                "pcb_path": pcb_path,
            }

        data = load_pcb(pcb_path)
        tol = 0.01  # mm

        # Collect existing (segment ...) and (arc ...) items with their
        # endpoint info.  Arc track nodes share the (start) / (end) fields,
        # so endpoint matching is identical; the mid point is not used for
        # lookup (a caller deleting a rounded corner passes the arc's two
        # endpoints, exactly what the router reported as the segment).
        existing: list[tuple[list, float, float, float, float, str | None]] = []
        for item in data:
            if not (isinstance(item, list) and len(item) > 0):
                continue
            if not (_is_sym(item[0], "segment") or _is_sym(item[0], "arc")):
                continue
            start_node = _find_sub(item, "start")
            end_node = _find_sub(item, "end")
            layer_node = _find_sub(item, "layer")
            if start_node is None or end_node is None:
                continue
            sx = (
                float(start_node[1])
                if not isinstance(start_node[1], str)
                else float(str(start_node[1]))
            )
            sy = (
                float(start_node[2])
                if not isinstance(start_node[2], str)
                else float(str(start_node[2]))
            )
            ex = float(end_node[1]) if not isinstance(end_node[1], str) else float(str(end_node[1]))
            ey = float(end_node[2]) if not isinstance(end_node[2], str) else float(str(end_node[2]))
            item_layer = str(layer_node[1]) if layer_node and len(layer_node) >= 2 else None
            existing.append((item, sx, sy, ex, ey, item_layer))

        to_remove: set[int] = set()
        not_found: list[dict[str, Any]] = []

        for desc in segments:
            try:
                dx1 = float(desc["x1"])
                dy1 = float(desc["y1"])
                dx2 = float(desc["x2"])
                dy2 = float(desc["y2"])
                d_layer = desc.get("layer")
            except (KeyError, TypeError, ValueError) as exc:
                not_found.append(
                    {
                        "x1": desc.get("x1"),
                        "y1": desc.get("y1"),
                        "x2": desc.get("x2"),
                        "y2": desc.get("y2"),
                        "error": str(exc),
                    }
                )
                continue

            matched = False
            for idx, (item, sx, sy, ex, ey, item_layer) in enumerate(existing):
                if idx in to_remove:
                    continue
                # Check endpoint match (either direction)
                forward = (
                    abs(sx - dx1) < tol
                    and abs(sy - dy1) < tol
                    and abs(ex - dx2) < tol
                    and abs(ey - dy2) < tol
                )
                backward = (
                    abs(sx - dx2) < tol
                    and abs(sy - dy2) < tol
                    and abs(ex - dx1) < tol
                    and abs(ey - dy1) < tol
                )
                if not forward and not backward:
                    continue
                # Optional layer filter
                if d_layer is not None and item_layer is not None and item_layer != d_layer:
                    continue
                to_remove.add(idx)
                matched = True
                break

            if not matched:
                not_found.append({"x1": dx1, "y1": dy1, "x2": dx2, "y2": dy2})

        if not to_remove:
            return {
                "deleted_count": 0,
                "matched_count": 0,
                "not_found": not_found,
                "backup_path": None,
                "pcb_path": pcb_path,
            }

        # Remove in reverse index order to preserve positions.
        for idx in sorted(to_remove, reverse=True):
            data.remove(existing[idx][0])

        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}

        return {
            "deleted_count": len(to_remove),
            "matched_count": len(segments) - len(not_found),
            "not_found": not_found,
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }

    @mcp.tool()
    async def pcb_delete_vias(
        pcb_path: str,
        vias: list[dict[str, Any]],
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Delete specific through-hole vias by their position.

        Each element of ``vias`` is a dict with ``x`` and ``y``.  A
        matching ``(via ...)`` entry is removed when its position matches
        within 0.01 mm.

        A ``.bak`` backup is created before any modification.  An empty
        list (``[]``) is a no-op — no backup, no write.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            vias: List of via position dicts, each with ``x`` and ``y``.
            ctx: MCP context (unused).

        Returns:
            dict with ``deleted_count``, ``matched_count``,
            ``not_found`` (positions that did not match any via),
            ``backup_path``, and ``pcb_path``.
        """
        if not vias:
            return {
                "deleted_count": 0,
                "matched_count": 0,
                "not_found": [],
                "backup_path": None,
                "pcb_path": pcb_path,
            }

        data = load_pcb(pcb_path)
        tol = 0.01  # mm

        # Collect existing vias with positions.
        existing: list[tuple[list, float, float]] = []
        for item in data:
            if not (isinstance(item, list) and len(item) > 0):
                continue
            if not _is_sym(item[0], "via"):
                continue
            at_node = _find_sub(item, "at")
            if at_node is None or len(at_node) < 3:
                continue
            vx = float(at_node[1]) if not isinstance(at_node[1], str) else float(str(at_node[1]))
            vy = float(at_node[2]) if not isinstance(at_node[2], str) else float(str(at_node[2]))
            existing.append((item, vx, vy))

        to_remove: set[int] = set()
        not_found: list[dict[str, float]] = []

        for desc in vias:
            try:
                dx = float(desc["x"])
                dy = float(desc["y"])
            except (KeyError, TypeError, ValueError) as exc:
                not_found.append({"x": desc.get("x"), "y": desc.get("y"), "error": str(exc)})
                continue

            matched = False
            for idx, (item, vx, vy) in enumerate(existing):
                if idx in to_remove:
                    continue
                if abs(vx - dx) < tol and abs(vy - dy) < tol:
                    to_remove.add(idx)
                    matched = True
                    break

            if not matched:
                not_found.append({"x": dx, "y": dy})

        if not to_remove:
            return {
                "deleted_count": 0,
                "matched_count": 0,
                "not_found": not_found,
                "backup_path": None,
                "pcb_path": pcb_path,
            }

        for idx in sorted(to_remove, reverse=True):
            data.remove(existing[idx][0])

        try:
            backup_path = save_pcb(pcb_path, data)
        except OSError as exc:
            return {"error": f"Failed to write PCB file: {exc}"}

        return {
            "deleted_count": len(to_remove),
            "matched_count": len(vias) - len(not_found),
            "not_found": not_found,
            "backup_path": backup_path,
            "pcb_path": pcb_path,
        }

    @mcp.tool()
    async def pcb_route_global(
        pcb_path: str,
        nets: list[str] | None = None,
        dry_run: bool = True,
        options: dict | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Start a background global-routing job.

        ``dry_run=True`` runs stages A and B only and returns the per-subnet
        guides for inspection; it writes nothing.  ``dry_run=False`` also runs
        Stage C: each guide is translated into the router's ``waypoints``
        chain, refined with the existing PNS router, and the resulting copper
        is written subnet by subnet.

        Stage C enforces the corridor.  Every interior guide region is a
        soft waypoint anchor, and the routed centreline is also checked
        against the guide's region cells with a pitch/4 tolerance for
        normal 45-degree corner rounding.  A waypoint, final-leg, via-site or
        region-check violation triggers a bounded re-assignment of that subnet
        through the same Stage-B negotiation (with a raised present cost on
        the offending regions and carried-over history); the subnet is never
        reported as a successful in-guide route.  If the retry budget is
        exhausted, the subnet is reported as ``unrouted-in-guide`` and the
        other subnets' committed copper is kept (report-and-continue).

        Cancellation during assignment or refinement rolls the whole job back
        to the exact pre-job board bytes and removes the job's ``.bak``.  If
        an external writer changed the board first, the job ends ``failed``,
        leaves that save and its backup untouched, and reports the conflict.

        ``nets=None`` selects every net with two or more pads; the result's
        ``net_selection`` field states the rule that was applied.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            nets: Net names to assign, or ``None`` for all multi-pad nets.
            dry_run: True (default) returns guides only; False refines and
                writes the board.
            options: Board-stable knobs: ``pitch_mm``, ``track_width_mm``,
                ``clearance_mm``, ``via_diameter_mm``, ``via_penalty_mm``,
                ``history_growth``, ``max_iterations``, ``pres_fac_init``,
                ``pres_fac_mult``, ``pres_fac_cap`` and
                ``guide_retry_limit``.  ``track_width_mm`` and
                ``clearance_mm`` are required; unknown keys are rejected.
            ctx: MCP context (unused).
        """
        if nets is not None and (
            not isinstance(nets, list) or not all(isinstance(net, str) for net in nets)
        ):
            return {"error": "nets must be a list of net names"}
        try:
            validated = _validate_global_route_options(options)
        except ValueError as exc:
            return {"error": str(exc)}

        _prune_global_route_jobs()
        job = _GlobalRouteJob(
            job_id=uuid.uuid4().hex,
            pcb_path=pcb_path,
            nets=nets,
            dry_run=dry_run,
            options=validated,
            net_selection="all_multi_pad_nets" if nets is None else "explicit",
        )
        with _GLOBAL_ROUTE_JOBS_LOCK:
            _GLOBAL_ROUTE_JOBS[job.job_id] = job

        task = asyncio.create_task(_run_global_route_job_async(job.job_id))
        _GLOBAL_ROUTE_TASKS.add(task)
        task.add_done_callback(_GLOBAL_ROUTE_TASKS.discard)
        return {
            "job_id": job.job_id,
            "state": job.state,
            "phase": job.phase,
            "dry_run": job.dry_run,
            "pcb_path": job.pcb_path,
            "net_selection": job.net_selection,
        }

    @mcp.tool()
    async def pcb_route_drc_loop(
        pcb_path: str,
        nets: list[str] | None = None,
        options: dict[str, Any] | None = None,
        max_rework_rounds: int = 2,
        max_seconds: float = 600.0,
        on_exhausted: str = "best",
    ) -> dict[str, Any]:
        """Route a batch, check DRC, and rework copper violations synchronously.

        One call runs the deterministic outer feedback loop and returns the
        final structured result (no background job / polling): preflight
        ``kicad-cli`` -> acquire the per-board route lock -> initial Stage
        A/B/C global route of the selected nets (``nets=None`` selects every
        net with at least two pads) -> headless DRC (``kicad-cli pcb drc
        --format json`` via the shared ``run_drc_headless`` helper, default
        severity, no refill, no schematic parity) -> classify copper
        violations -> rework rounds.

        **Classification boundary:** only live copper/route violations whose
        ``type`` is in the whitelist (``shorting_items``, ``clearance``,
        ``track_width``, ``track_dangling``, ``via_diameter``,
        ``via_hole``, ``via_dangling``, ``hole_clearance``,
        ``tracks_crossing``, ``unconnected_items``) count.  Excluded
        violations and all non-routing types (silkscreen, board edge /
        outline, library, footprint, courtyard, padstack, schematic parity,
        zones, text) never trigger rework and never affect ``drc_clean`` or
        ``remaining_violations``.  Net names are parsed from the first
        ``[<name>]`` token in each item description; ``<no net>``,
        ``<invalid>`` and empty tokens are ignored and case is preserved.

        **Rework rounds:** up to ``max_rework_rounds`` (default ``2``).
        Each round snapshots the round-start board and ``.bak`` bytes.
        When the classified violation geometry can be attributed to a
        canonical Stage-B subnet/branch of an offending net, only that
        branch's copper is removed and only those subnets are re-routed
        (``rework_scope="subnet"`` with ``retained_copper`` evidence for
        the same net's untouched clean branches); otherwise the round
        falls back to removing all copper of the offending routable nets
        (``rework_scope="net"`` with ``rework_scope_reason``).  The round
        raises the Stage-B ``pres_fac_init`` for round ``n`` to
        ``min(pres_fac_cap, base * pres_fac_mult ** n)`` while carrying the
        previous Stage-B history over, re-runs Stage A/B/C only for the
        selected nets/subnets, and re-runs DRC.  Other nets' copper,
        footprints and zones are untouched; placement is never modified.
        If a round's per-net re-route fails or leaves a previously routed
        net unconnected / copper-less, the failed net's copper is restored
        from the round-start state before DRC and that round is not
        eligible for final selection.  ``max_seconds`` (default ``600.0``)
        is a wall-clock checkpoint budget checked before each rework round
        starts: once elapsed time reaches it, no further rework round starts
        (``halted_reason="max_rounds"``, ``halted_detail="time_budget"``).
        It does not interrupt the initial route/DRC or a round already in
        progress; those are bounded by the route's ``max_iterations``
        (default ``30``) and the headless DRC subprocess timeout (300 s), so
        wall time can exceed ``max_seconds`` by that work.

        **Best-round retention and exhaustion:** the state after the
        initial route (``selected_round=0``) and after each rework round
        ``k`` (``selected_round=k``) is restorable with its classified
        copper-violation count.  When the loop stops with
        ``"max_rounds"`` (round budget, time budget, or no actionable
        violations), ``on_exhausted`` selects the state written back:
        ``"best"`` (default) picks the fewest classified violations with
        the earlier round winning ties (the initial routed state may win);
        ``"last"`` picks the last eligible completed round; ``"initial"``
        picks the initial routed state.  A clean eligible state is always
        selected regardless of ``on_exhausted`` (a clean state cannot be
        displaced), and ``drc_clean`` is true only when the selected state
        has zero classified violations.  ``remaining_violations`` always
        corresponds to the finally selected state.

        **Convergence:** ``halted_reason`` is one of ``"clean"`` (selected
        state has no classified copper violations; ``drc_clean=True``),
        ``"max_rounds"`` (round budget exhausted, time budget exceeded with
        ``halted_detail="time_budget"``, or no actionable/reroutable nets
        with ``halted_detail="no_actionable_violations"`` selected via
        ``on_exhausted``), ``"cancelled"``, or ``"error"``.

        **Cancellation / conflicts:** runs in a worker thread under the
        single-writer route lock.  Cancellation restores the exact
        round-start board bytes and ``.bak`` state for the current round
        (earlier completed rounds are kept).  If an external writer changed
        the board, the external save is not overwritten or rolled back; the
        loop stops with ``halted_reason="error"`` and a message naming the
        board change and whether a ``.bak`` backup exists (with its path
        when present).  A missing/unusable
        ``kicad-cli`` is reported before any lock or write with
        ``halted_reason="error"``, ``drc_clean=False`` and an error naming
        ``kicad-cli`` (never a silent clean result).

        Args:
            pcb_path: Absolute path to the ``.kicad_pcb`` file.
            nets: Net names to route, or ``None`` for every net with two or
                more pads.
            options: Same 11 board-stable keys as ``pcb_route_global``
                (``track_width_mm`` and ``clearance_mm`` are required;
                unknown keys are rejected with ``{"error": ...}``).
            max_rework_rounds: Maximum rework rounds, int ``>= 0``
                (default ``2``; ``0`` runs only the initial route + DRC).
            max_seconds: Wall-clock checkpoint budget in seconds, finite
                number ``> 0`` (default ``600.0``).  Checked before each
                rework round starts; it never interrupts the initial
                route/DRC or an in-progress round.
            on_exhausted: State selection when the loop exhausts its round
                or time budget without a clean DRC: ``"best"`` (default,
                fewest classified violations with earlier-round tie-break),
                ``"last"`` (last eligible completed round state), or
                ``"initial"`` (initial routed state, round 0).  Any other
                value returns ``{"error": ...}`` without touching the
                board.

        Returns:
            dict with ``pcb_path``, ``drc_clean`` (bool),
            ``halted_reason`` (``"clean"`` / ``"max_rounds"`` /
            ``"cancelled"`` / ``"error"``), ``halted_detail`` (str or
            None), ``rounds`` (one entry per rework round with
            ``round``, ``violations_before``, ``violations_after``,
            ``reworked_nets``, ``rework_scope`` (``"subnet"`` / ``"net"``),
            ``rework_scope_reason``, ``retained_copper``,
            ``failed_nets``, ``restored_nets``, plus optional deletion /
            pres_fac / subnets / restore details),
            ``remaining_violations`` (classified copper violations of the
            finally selected state, each with ``nets``),
            ``selected_round`` (``0`` = initial routed state; ``k`` = state
            after rework round ``k``; None when stopped by cancellation /
            error before selection), ``max_rework_rounds``,
            ``max_seconds``, ``elapsed_seconds`` (monotonic wall time from
            before the preflight and lock wait through the loop worker),
            ``initial_route`` (optional summary present only when the
            initial route ran, including outer fallback returns),
            ``backup_path`` (latest ``.bak`` written, or None), and
            ``error`` (message when halted with ``"error"``, otherwise
            None).  Invalid arguments return ``{"error": ...}``
            without touching the board.
        """
        if nets is not None and (
            not isinstance(nets, list) or not all(isinstance(net, str) for net in nets)
        ):
            return {"error": "nets must be a list of net names"}
        try:
            validated = _validate_global_route_options(options)
        except ValueError as exc:
            return {"error": str(exc)}
        if (
            isinstance(max_rework_rounds, bool)
            or not isinstance(max_rework_rounds, int)
            or max_rework_rounds < 0
        ):
            return {"error": "max_rework_rounds must be an int >= 0"}
        if (
            isinstance(max_seconds, bool)
            or not isinstance(max_seconds, (int, float))
            or not math.isfinite(float(max_seconds))
            or float(max_seconds) <= 0
        ):
            return {"error": "max_seconds must be a finite number > 0"}
        if not isinstance(on_exhausted, str) or on_exhausted not in _ON_EXHAUSTED_POLICIES:
            return {"error": "on_exhausted must be one of 'best', 'last', or 'initial'"}
        max_seconds = float(max_seconds)
        started = time.monotonic()

        unavailable = await _to_thread(_kicad_cli_unavailable_reason)
        if unavailable:
            return _loop_result(
                pcb_path,
                drc_clean=False,
                halted_reason="error",
                halted_detail="kicad_cli_unavailable",
                rounds=[],
                remaining_violations=[],
                backup_path=None,
                error=unavailable,
                max_rework_rounds=max_rework_rounds,
                max_seconds=max_seconds,
                started=started,
            )

        lock = route_lock_for(pcb_path)
        cancel = CancelToken()
        owner = _RouteLockOwner(lock)
        acquired = False
        try:
            await _acquire_route_lock(lock)
            acquired = True
            worker_future = asyncio.ensure_future(
                _to_thread(
                    _drc_route_loop_worker,
                    pcb_path,
                    nets,
                    validated,
                    max_rework_rounds,
                    max_seconds,
                    cancel,
                    owner,
                    started,
                    on_exhausted=on_exhausted,
                )
            )
            worker_future.add_done_callback(_consume_future_exception)
            return await asyncio.shield(worker_future)
        except asyncio.CancelledError:
            cancel.cancel()
            owner.handoff_to_worker()
            raise
        finally:
            if acquired:
                owner.release_from_loop()

    @mcp.tool()
    async def get_global_route_status(job_id: str, ctx: Context | None = None) -> dict[str, Any]:
        """Return the current snapshot of a global-routing job.

        The snapshot carries ``state``, ``phase`` (``map``, ``assign`` or
        ``refine``), ``iteration``, ``total_overflow``, ``subnets_done`` /
        ``subnets_total``, ``cancel_requested``, ``dry_run``, ``pcb_path``
        and ``per_subnet``.  Per-subnet entries use ``routed`` (dry-run
        assignment), ``pending-refine``, ``refined``, ``unrouted``,
        ``unrouted-in-guide``, ``via-violation`` or ``route-failure`` as
        their status.  During assignment ``subnets_done`` counts subnets
        with a currently committed guide (saturating after the first
        iteration; use ``iteration`` / ``total_overflow`` for negotiation
        progress); during refinement it counts finalized subnets.  A done
        job includes the full assignment/refinement payload under
        ``result``; a failed job includes ``error``.
        """
        with _GLOBAL_ROUTE_JOBS_LOCK:
            job = _GLOBAL_ROUTE_JOBS.get(job_id)
            if job is None:
                return {
                    "error": f"unknown job_id {job_id!r}",
                    "job_id": job_id,
                }
            return _global_route_status_payload(job)

    @mcp.tool()
    async def cancel_global_route(job_id: str, ctx: Context | None = None) -> dict[str, Any]:
        """Request cancellation of a global-routing job.

        Sets the job's existing :class:`CancelToken` and returns immediately.
        The worker observes it at the next assignment or refinement
        checkpoint.  If any copper was already committed, the worker restores
        the exact pre-job board bytes and removes the ``.bak`` this job
        created; the terminal state is ``cancelled``, not ``failed``.  If an
        external writer changed the board first, the job ends ``failed`` and
        leaves that save and its backup untouched.
        """
        with _GLOBAL_ROUTE_JOBS_LOCK:
            job = _GLOBAL_ROUTE_JOBS.get(job_id)
            if job is None:
                return {
                    "error": f"unknown job_id {job_id!r}",
                    "job_id": job_id,
                }
            job.cancel_requested = True
            job.cancel.cancel()
            state = job.state
            phase = job.phase
        return {
            "job_id": job_id,
            "cancel_requested": True,
            "state": state,
            "phase": phase,
        }


# ---------------------------------------------------------------------------
# S-expression helpers
# ---------------------------------------------------------------------------


def _is_sym(value: Any, name: str) -> bool:
    """Check if *value* is an sexpdata.Symbol matching *name*."""
    return isinstance(value, sexpdata.Symbol) and str(value) == name


def _find_sub(items: list, name: str) -> list | None:
    """Find the first sub-list whose first element matches *name*."""
    for sub in items:
        if isinstance(sub, list) and len(sub) >= 2 and _is_sym(sub[0], name):
            return sub
    return None


def _get_net_name(net_node: list) -> str | None:
    """Extract the net name from a KiCad 10 ``(net "<name>")`` reference."""
    if len(net_node) >= 2 and isinstance(net_node[1], str):
        return _sym(net_node[1])
    return None


def _segment_fields(node: list) -> dict | None:
    """Extract ``{start, end, width, layer, net}`` from a ``(segment ...)`` node.

    Returns ``None`` for anything that is not a segment node, and for a
    segment whose numeric fields cannot be parsed (malformed coordinates
    in a hand-edited board).  Field order is not assumed (the node is
    scanned); ``net`` is the name from the ``(net "<name>")`` node.
    """
    if not isinstance(node, list) or len(node) < 2 or node[0] != sexpdata.Symbol("segment"):
        return None
    fields: dict = {}
    for sub in node[1:]:
        if not isinstance(sub, list) or len(sub) < 2:
            continue
        key = sub[0]
        try:
            if key == sexpdata.Symbol("start") and len(sub) >= 3:
                fields["start"] = (float(sub[1]), float(sub[2]))
            elif key == sexpdata.Symbol("end") and len(sub) >= 3:
                fields["end"] = (float(sub[1]), float(sub[2]))
            elif key == sexpdata.Symbol("width") and len(sub) >= 2:
                fields["width"] = float(sub[1])
            elif key == sexpdata.Symbol("layer") and len(sub) >= 2:
                fields["layer"] = str(sub[1])
            elif key == sexpdata.Symbol("net") and len(sub) >= 2:
                fields["net"] = _get_net_name(sub)
        except (TypeError, ValueError):
            # Malformed numeric field (hand-edited board): treat the
            # node as unparseable rather than crashing the route write
            # path — the world model tolerates the same and skips.
            return None
    if not all(k in fields for k in ("start", "end", "width", "layer")):
        return None
    return fields


def _node_fingerprint(node: list) -> tuple | None:
    """Deduplication identity for a written ``(segment ...)``/``(arc ...)``.

    ``_segment_fields`` deliberately ignores arc nodes (it describes a
    segment for removal matching).  The write path must dedupe arcs too:
    a shoved corner coalesces into *several* arc nodes and every one
    must survive, while an identical node written twice (multi-leg
    overlap) must collapse.  Fingerprint includes start/end/mid so two
    distinct arc halves are never considered duplicates; ``None`` for
    nodes outside the two track shapes.
    """
    if not isinstance(node, list) or len(node) < 2:
        return None
    # sexpdata.Symbol subclasses ``str`` but overrides equality, so
    # ``node[0] in ("segment", "arc")`` is False for a Symbol; always
    # compare the .value() string.
    kind = node[0].value() if isinstance(node[0], sexpdata.Symbol) else node[0]
    if kind not in ("segment", "arc"):
        return None
    fields: dict = {}
    for sub in node[1:]:
        if not isinstance(sub, list) or len(sub) < 2:
            continue
        key = sub[0]
        if isinstance(key, sexpdata.Symbol):
            key = key.value()
        if key == "start" and len(sub) >= 3:
            fields["start"] = (round(float(sub[1]), 6), round(float(sub[2]), 6))
        elif key == "mid" and len(sub) >= 3:
            fields["mid"] = (round(float(sub[1]), 6), round(float(sub[2]), 6))
        elif key == "end" and len(sub) >= 3:
            fields["end"] = (round(float(sub[1]), 6), round(float(sub[2]), 6))
        elif key == "width" and len(sub) >= 2:
            fields["width"] = round(float(sub[1]), 6)
        elif key == "layer" and len(sub) >= 2:
            fields["layer"] = str(sub[1])
        elif key == "net" and len(sub) >= 2:
            fields["net"] = _get_net_name(sub)
    if not all(k in fields for k in ("start", "end", "width", "layer")):
        return None
    return (
        kind,
        fields.get("start"),
        fields.get("mid"),  # None for segments
        fields.get("end"),
        fields.get("width"),
        fields.get("layer"),
        fields.get("net"),
    )


def _track_matches_segment(track: TrackObstacle, fields: dict, eps: float = 1e-6) -> bool:
    """True when the file segment fields equal a segment of the track.

    The shoved track is a whole LINE (a physical track stored as
    consecutive file segments); ``track.points`` may hold many segments,
    and the file entry matches when its start/end equal ANY consecutive
    point pair (either direction) — the write path then knows exactly
    which file segment was displaced.  Full identity match
    (start/end/width/layer/net) so unrelated same-net tracks sharing
    only the layer are never touched.
    """
    pts = track.points
    for a, b in zip(pts, pts[1:]):
        fwd = (
            abs(a[0] - fields["start"][0]) <= eps
            and abs(a[1] - fields["start"][1]) <= eps
            and abs(b[0] - fields["end"][0]) <= eps
            and abs(b[1] - fields["end"][1]) <= eps
        )
        rev = (
            abs(a[0] - fields["end"][0]) <= eps
            and abs(a[1] - fields["end"][1]) <= eps
            and abs(b[0] - fields["start"][0]) <= eps
            and abs(b[1] - fields["start"][1]) <= eps
        )
        if not (fwd or rev):
            continue
        if abs(track.width - fields["width"]) > eps:
            continue
        if fields["layer"] != track.layer:
            continue
        if track.net is not None and fields["net"] != track.net:
            continue
        return True
    return False


# A walkaround arc's sampled vertices stay within this of one circle.
# The real-board shove arc (r=0.717mm, 69.3deg) fits to <=12um; a 45deg
# chord across it would be ~110um deep and violate the ~9um DRC headroom,
# so the arc must round-trip as a KiCad (arc ...) node, not a straight
# cut or a chain of slivers.
ARC_FIT_TOLERANCE_MM = 25.0 * 1e-3
# Longest collinear run before splitting (guard against giga-vertices).
MAX_STRAIGHT_RUN_PTS = 16
# An arc spanning more than this cannot be faithfully encoded by one
# 3-point (arc ...) node (the three points would be nigh-collinear on a
# ~180deg arc, making the circumcircle degenerate); split such arcs.
MAX_ARC_SPAN_DEG = 165.0
# Minimum vertices a circular run must span to count as an arc (three
# points always define *a* circle; five make the fit meaningful).
MIN_ARC_PTS = 5
# Arc samples from the hull walkaround are densely polygonized: every
# step is <=~0.3mm, typically 10-40um.  A straight shove leg between
# far-apart vertices (1.6mm+) fits *some* big circle (r~2.7mm) with
# residual under ARC_FIT_TOLERANCE_MM, so a bare residual check lets a
# "straight + diagonal + straight" window masquerade as one arc and
# swallow the corner geometry.  One hop of MAX_ARC_STEP_MM or more in
# the window is a leg, not an arc sample.
MAX_ARC_STEP_MM = 0.5


def _collinear_k(
    pts: list[tuple[float, float]],
    i: int,
    k: int,
    eps: float = 1e-6,
) -> bool:
    """True when vertex ``k`` lies on the line through ``pts[i]``..``pts[k-1]``.

    Uses the normalized cross product of the cumulative direction; the
    tolerance is an angle (radians), so long runs of a true line stay
    merged while a 45deg corner (cross ~ 0.7) breaks the run.
    """
    a = pts[i]
    b = pts[k - 1]
    c = pts[k]
    len_ab = math.hypot(b[0] - a[0], b[1] - a[1])
    len_bc = math.hypot(c[0] - b[0], c[1] - b[1])
    denom = max(len_ab * len_bc, 1e-12)
    cross = abs((b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]))
    return cross / denom <= eps


def _circle_from_three(
    a: tuple[float, float],
    b: tuple[float, float],
    c: tuple[float, float],
) -> tuple[tuple[float, float], float] | None:
    """Circumcenter + radius of the circle through ``a``, ``b``, ``c``.

    ``None`` when the three points are (nearly) collinear — their
    circumcircle is degenerate.
    """
    d = 2.0 * (a[0] * (b[1] - c[1]) + b[0] * (c[1] - a[1]) + c[0] * (a[1] - b[1]))
    if abs(d) < 1e-12:
        return None
    a2 = a[0] * a[0] + a[1] * a[1]
    b2 = b[0] * b[0] + b[1] * b[1]
    c2 = c[0] * c[0] + c[1] * c[1]
    ux = (a2 * (b[1] - c[1]) + b2 * (c[1] - a[1]) + c2 * (a[1] - b[1])) / d
    uy = (a2 * (c[0] - b[0]) + b2 * (a[0] - c[0]) + c2 * (b[0] - a[0])) / d
    r = math.hypot(a[0] - ux, a[1] - uy)
    return (ux, uy), r


def _arc_span_deg(
    start: tuple[float, float],
    end: tuple[float, float],
    center: tuple[float, float],
) -> float:
    """Signed angle between ``start`` and ``end`` around ``center``."""
    cx, cy = center
    a1 = math.atan2(start[1] - cy, start[0] - cx)
    a2 = math.atan2(end[1] - cy, end[0] - cx)
    span = (a2 - a1 + math.pi) % (2 * math.pi) - math.pi
    return math.degrees(abs(span))


def _fit_circle_lsq(
    pts: list[tuple[float, float]],
) -> tuple[tuple[float, float], float] | None:
    """Least-squares circle through ``pts`` (center, radius).

    Minimizes the algebraic fit ``x^2+y^2+Dx+Ey+F=0`` via normal
    equations on mean-centered coordinates.  Mean-centering is not
    optional: the raw normal matrix has entries like ``sum x^4 ~ 1e9``
    against a constant row of ``n ~ 1e2`` (condition number ~ 1e12),
    which amplifies round-off into a wrong circle.  In centered
    coordinates every moment is O(span^2) and the fit is stable.

    ``None`` when the points are (nearly) collinear (radius blows up).
    """
    n = len(pts)
    if n < 3:
        return None
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    # Normal equations for a x^2 + b xy + c y^2 + ... on centered points:
    # solve  [Sxx  Sxy  Sx ] [D]   [ -Sx3  ]
    #        [Sxy  Syy  Sy ] [E] = [ -Sy3  ]
    #        [Sx   Sy   n  ] [F]   [ -(Sxx+Syy) ]
    # with Sx3 = sum x*(x^2+y^2), Sy3 = sum y*(x^2+y^2).  The naive
    # split of ``sum x*(x^2+y^2)`` into ``sum x^3 + sum x y^2`` invites
    # double-counting bugs; keep the single rotated moment instead.
    S = {"x": 0.0, "y": 0.0, "xx": 0.0, "yy": 0.0, "xy": 0.0, "x3": 0.0, "y3": 0.0}
    for px, py in pts:
        x = px - mx
        y = py - my
        S["x"] += x
        S["y"] += y
        S["xx"] += x * x
        S["yy"] += y * y
        S["xy"] += x * y
        r2 = x * x + y * y
        S["x3"] += x * r2
        S["y3"] += y * r2
    a = [[S["xx"], S["xy"], S["x"]], [S["xy"], S["yy"], S["y"]], [S["x"], S["y"], float(n)]]
    b = [-S["x3"], -S["y3"], -(S["xx"] + S["yy"])]
    # Gaussian elimination with partial pivoting (3x3).
    for col in range(3):
        piv = max(range(col, 3), key=lambda r: abs(a[r][col]))
        if abs(a[piv][col]) < 1e-12:
            return None
        a[col], a[piv] = a[piv], a[col]
        b[col], b[piv] = b[piv], b[col]
        for r in range(3):
            if r == col:
                continue
            f = a[r][col] / a[col][col]
            for c in range(col, 3):
                a[r][c] -= f * a[col][c]
            b[r] -= f * b[col]
    d = b[0] / a[0][0]
    e = b[1] / a[1][1]
    f = b[2] / a[2][2]
    cx = -d / 2.0 + mx
    cy = -e / 2.0 + my
    radius = math.sqrt(max(d * d / 4.0 + e * e / 4.0 - f, 0.0))
    if radius < 1e-9 or radius > 1e4:
        return None
    return (cx, cy), radius


def _best_arc_run(
    pts: list[tuple[float, float]],
    i: int,
    tolerance: float,
) -> tuple[int, tuple[float, float], float] | None:
    """Longest circular run ``[i..k]`` with ``>= MIN_ARC_PTS`` vertices.

    The circle is fit by least squares over the WHOLE window (not three
    anchor points): a hull arc is polygonized with ~13um of noise per
    vertex, and a 3-point circumcircle is anchor-sensitive at that
    noise, shedding vertices or swallowing a straight leg.  Growing the
    window re-fits over all samples; the first k whose window no longer
    fits one circle stops the run.

    A residual check alone is not enough: two long straight legs joined
    by a short diagonal fit one big circle (r~2.7mm) with every vertex
    inside ARC_FIT_TOLERANCE_MM, swallowing the corner geometry.  The
    step-length gate rejects that: a hull arc never hops
    MAX_ARC_STEP_MM+ in one sample, a shove leg does.

    Returns ``(k, center, radius)`` or ``None``.
    """
    n = len(pts)
    best: tuple[int, tuple[float, float], float] | None = None
    for k in range(i + MIN_ARC_PTS - 1, n):
        # One hop of MAX_ARC_STEP_MM+ anywhere in the window is a
        # straight leg, not an arc sample; stop growing (a later vertex
        # cannot repair the length evidence).
        if any(
            math.hypot(pts[t + 1][0] - pts[t][0], pts[t + 1][1] - pts[t][1]) > MAX_ARC_STEP_MM
            for t in range(i, k)
        ):
            break
        circ = _fit_circle_lsq(pts[i : k + 1])
        if circ is None:
            break
        center, radius = circ
        if all(
            abs(math.hypot(x - center[0], y - center[1]) - radius) <= tolerance
            for x, y in pts[i : k + 1]
        ):
            best = (k, center, radius)
        else:
            break
    return best


def _track_node(
    kind: str,
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float] | None,
    displaced: TrackObstacle,
) -> list:
    """Build a ``(segment ...)`` or ``(arc start mid end ...)`` sexp node."""
    node = [sexpdata.Symbol(kind)]
    node.append([sexpdata.Symbol("start"), p1[0], p1[1]])
    if kind == "arc":
        node.append([sexpdata.Symbol("mid"), p2[0], p2[1]])
        node.append([sexpdata.Symbol("end"), p3[0], p3[1]])  # type: ignore[index]
    else:
        node.append([sexpdata.Symbol("end"), p2[0], p2[1]])
    node.append([sexpdata.Symbol("width"), displaced.width])
    node.append([sexpdata.Symbol("layer"), displaced.layer])
    node.append([sexpdata.Symbol("net"), displaced.net])
    return node


def _quantize_dir45(angle: float) -> float:
    """Nearest 45-degree family direction (0..315) to ``angle``."""
    return round(angle / 45.0) % 8 * 45.0


def _arc_turn_sign(
    start: tuple[float, float],
    end: tuple[float, float],
    center: tuple[float, float],
) -> int:
    """+1 for counter-clockwise travel (math convention) of the arc from
    ``start`` to ``end`` around ``center``, -1 for clockwise."""
    a1 = math.atan2(start[1] - center[1], start[0] - center[0])
    a2 = math.atan2(end[1] - center[1], end[0] - center[0])
    delta = (a2 - a1 + math.pi) % (2 * math.pi) - math.pi
    return 1 if delta >= 0 else -1


def _segment_dir(node: list) -> float | None:
    """Direction (deg, 0..360) of a written ``(segment ...)`` node."""
    if node[0].value() != "segment" or len(node) < 3:
        return None
    s = node[1]
    e = node[2]
    return math.degrees(math.atan2(e[2] - s[2], e[1] - s[1])) % 360.0


def _arc_to_45_nodes(
    start: tuple[float, float],
    end: tuple[float, float],
    center: tuple[float, float],
    radius: float,
    entry_dir: float,
    samples: list[tuple[float, float]],
    displaced: TrackObstacle,
    depth: int = 0,
) -> list[list]:
    """Approximate a circular run as a 45-degree-family segment chain.

    Every emitted leg is quantized to the 45-degree family
    (0/45/90/135/180 — KiCad miter geometry) and consecutive legs differ
    by exactly 45 degrees, the all-45 routing style.  The chain ALWAYS
    stays on or outside the fitted circle: the arc center faces the
    obstacle, so any chord inside the circle bites the shove clearance;
    an outside chain only gains margin (verified on the real board: the
    outer 3-leg chain keeps every sample >= r from the center, i.e. 0um
    intrusion against a 9.4um headroom).

    Leg count follows the span: up to 45 degrees one 45-degree turn (2
    legs, uniquely determined); up to 90 degrees two turns (3 legs, one
    free length scanned); wider runs split at the real sample closest to
    the 90-degree mark (each half again 2-3 legs).  ``entry_dir`` is the
    incoming straight's direction; the first leg snaps it to the 45
    family so the corner itself miteres 45 deg at a time.
    ``start``/``end`` are real window vertices (chain stays locked
    head-to-tail to the walkaround polyline).  Returns ``[]`` when no
    leg solution keeps the chain outside the circle — the caller then
    emits the window verbatim (still continuous, just denser).
    """
    span = _arc_span_deg(start, end, center)
    sgn = _arc_turn_sign(start, end, center)
    if span > 90.0 and len(samples) >= 7 and depth < 4:
        # Split at the ANGULAR midpoint (not a fixed 90-degree turn):
        # a wide run gets cut into two roughly equal halves, each of
        # which then fits 2-3 legs.  Pick the real sample closest to
        # that angle so the mid joint stays locked to the walkaround
        # polyline.
        a0 = math.atan2(start[1] - center[1], start[0] - center[0])
        target = a0 + math.radians(span / 2.0) * sgn
        m = 1
        best_ang = float("inf")
        for q, pt in enumerate(samples[1:-1], start=1):
            ang = (math.atan2(pt[1] - center[1], pt[0] - center[0]) - target) % (2 * math.pi)
            ang = min(ang, 2 * math.pi - ang)
            if ang < best_ang:
                best_ang = ang
                m = q
        mid = samples[m]
        first = _arc_to_45_nodes(
            start, mid, center, radius, entry_dir, samples[: m + 1], displaced, depth + 1
        )
        if not first:
            return []
        last_dir = _segment_dir(first[-1])
        if last_dir is None:
            return []
        second = _arc_to_45_nodes(
            mid, end, center, radius, last_dir, samples[m:], displaced, depth + 1
        )
        if not second:
            return first
        # The split sample may land mid-leg: the first half's last leg
        # and the second half's first leg then continue in the SAME
        # direction (zero turn at the joint).  Collapse them into one
        # segment so the emitted chain turns exactly 45 deg per joint.
        out = list(first)
        d1 = _segment_dir(first[-1])
        d2 = _segment_dir(second[0])
        if d1 is not None and d2 is not None and min(abs(d1 - d2), 360.0 - abs(d1 - d2)) < 1e-6:
            out[-1] = _track_node(
                "segment",
                (first[-1][1][1], first[-1][1][2]),
                (second[0][2][1], second[0][2][2]),
                None,
                displaced,
            )
            out.extend(second[1:])
        else:
            out.extend(second)
        return out

    d0 = _quantize_dir45(entry_dir)
    nlegs = 3 if span > 45.0 else 2
    dirs = [(d0 + 45.0 * sgn * k) % 360.0 for k in range(nlegs)]
    u = [(math.cos(math.radians(a)), math.sin(math.radians(a))) for a in dirs]
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    if math.hypot(dx, dy) < 1e-9:
        return []

    def _candidates() -> list[tuple[float, ...]]:
        if nlegs == 2:
            det = u[0][0] * u[1][1] - u[0][1] * u[1][0]
            if abs(det) < 1e-9:
                return []
            # Solve L0 u0 + L1 u1 = d.
            L0 = (dx * u[1][1] - dy * u[1][0]) / det
            L1 = (u[0][0] * dy - u[0][1] * dx) / det
            return [(L0, L1)]
        det = u[0][0] * u[2][1] - u[0][1] * u[2][0]
        if abs(det) < 1e-9:
            return []
        out: list[tuple[float, ...]] = []
        t_max = 2.0 * math.hypot(dx, dy)
        prev: tuple[float, ...] | None = None
        for kk in range(0, 401):
            t = t_max * kk / 400.0
            bx = dx - t * u[1][0]
            by = dy - t * u[1][1]
            L0 = (bx * u[2][1] - by * u[2][0]) / det
            L2 = (u[0][0] * by - u[0][1] * bx) / det
            if min(L0, t, L2) < -1e-6:
                continue
            cand = (L0, t, L2)
            if prev is not None and abs(cand[1] - prev[1]) < 1e-9:
                continue
            prev = cand
            out.append(cand)
        return out

    # Clearance tolerance = worst fit residual over the real window:
    # the fitted circle can sit a few um inside a sampled vertex (LSQ
    # compromises), so "on/outside the circle" must allow that noise —
    # the chain then never gets closer to the center than the walkaround
    # polyline itself, i.e. the geometry is DRC-equivalent to the arc.
    fit_noise = max(abs(math.hypot(x - center[0], y - center[1]) - radius) for x, y in samples)
    best: tuple[float, tuple[float, ...]] | None = None
    for cand in _candidates():
        pts_s = [start]
        for L, (ux, uy) in zip(cand, u):
            pts_s.append((pts_s[-1][0] + L * ux, pts_s[-1][1] + L * uy))
        if math.hypot(pts_s[-1][0] - end[0], pts_s[-1][1] - end[1]) > 1e-6:
            continue  # numerical endpoint mismatch
        # No degenerate legs (a zero-length leg makes the 45-degree
        # family step invisible).
        if any(L < 1e-4 for L in cand):
            continue
        # Never inside the circle (clearance is on the center side).
        inside = 0.0
        for a, b in zip(pts_s, pts_s[1:]):
            n = max(2, int(math.hypot(b[0] - a[0], b[1] - a[1]) / 0.005))
            for q in range(n + 1):
                p = (a[0] + (b[0] - a[0]) * q / n, a[1] + (b[1] - a[1]) * q / n)
                inside = max(inside, radius - math.hypot(p[0] - center[0], p[1] - center[1]))
        if inside > fit_noise:
            continue
        # Fidelity: how tightly the chain hugs the circle.
        dev = 0.0
        for a, b in zip(pts_s, pts_s[1:]):
            n = max(2, int(math.hypot(b[0] - a[0], b[1] - a[1]) / 0.02))
            for q in range(n + 1):
                p = (a[0] + (b[0] - a[0]) * q / n, a[1] + (b[1] - a[1]) * q / n)
                dev = max(dev, abs(math.hypot(p[0] - center[0], p[1] - center[1]) - radius))
        if best is None or dev < best[0]:
            best = (dev, cand)
    if best is None:
        return []
    cand = best[1]
    pts_s = [start]
    for L, (ux, uy) in zip(cand, u):
        pts_s.append((pts_s[-1][0] + L * ux, pts_s[-1][1] + L * uy))
    nodes: list[list] = []
    for a, b in zip(pts_s, pts_s[1:]):
        if math.hypot(b[0] - a[0], b[1] - a[1]) < 1e-6:
            continue
        nodes.append(_track_node("segment", a, b, None, displaced))
    return nodes


def _displaced_to_segments(orig: TrackObstacle, displaced: TrackObstacle) -> list[list]:
    """Serialize a displaced track as ``(segment ...)`` nodes.

    The shoved polyline comes out of the hull walkaround as a dense
    vertex chain: straight legs carry sub-millimeter intermediate samples
    and a corner becomes ~20-100 vertices on one circle.  Emitting every
    pair as its own ``(segment ...)`` floods the board file with slivers
    (KiCad shows the corner as a mass of tiny tracks).  Instead:

      * maximal collinear runs collapse into one segment,
      * maximal circular runs (every vertex on one circle within
        ``ARC_FIT_TOLERANCE_MM``) collapse into 2-3 short segments of
        the 45-degree family (``_arc_to_45_nodes``) — never an arc node,
        so the written track stays fully shovable by a later route, and
      * leftover isolated pairs emit as before.

    Zero-length hops are skipped (the shove can emit coincident chain
    vertices).
    """
    nodes: list[list] = []
    pts = list(displaced.points)
    n = len(pts)
    i = 0
    while i < n - 1:
        # --- Collinear run: extend while pts[k] stays on the line.
        j = i + 1
        while j < n - 1 and j - i < MAX_STRAIGHT_RUN_PTS and _collinear_k(pts, i, j + 1):
            j += 1
        if j > i + 1:
            nodes.append(_track_node("segment", pts[i], pts[j], None, displaced))
            i = j
            continue

        # --- Circular run from here.  The step-length gate inside
        #     ``_best_arc_run`` already refutes legs: a window that
        #     contains a straight shove leg (one hop >= MAX_ARC_STEP_MM)
        #     fits *some* big circle under the residual tolerance, so
        #     growing the run refuses it.  Whatever survives is a dense
        #     hull-arc polygon and is safe to re-emit as 45-family
        #     segments (never an ``(arc ...)`` node — arcs cannot be
        #     shoved by a later route, so the write path must keep the
        #     track shovable).
        arc = _best_arc_run(pts, i, ARC_FIT_TOLERANCE_MM)
        if arc is not None and arc[0] > i:
            best_k, best_c, best_r = arc
            window = pts[i : best_k + 1]
            entry_dir = _segment_dir(nodes[-1]) if nodes else None
            if entry_dir is None:
                cx, cy = best_c
                entry_dir = math.degrees(math.atan2(pts[i][1] - cy, pts[i][0] - cx)) + 90.0
            sub = _arc_to_45_nodes(
                pts[i], pts[best_k], best_c, best_r, entry_dir, window, displaced
            )
            if sub:
                nodes.extend(sub)
                i = best_k
                continue
            # Fall back: the run refused a 45-family outer chain
            # (degenerate geometry); emit the window as plain pairs.
            for a, b in zip(window, window[1:]):
                if math.hypot(b[0] - a[0], b[1] - a[1]) < 1e-6:
                    continue
                nodes.append(_track_node("segment", a, b, None, displaced))
            i = best_k
            continue

        # --- Isolated pair (straight leg between two far vertices).
        nodes.append(_track_node("segment", pts[i], pts[i + 1], None, displaced))
        i += 1
    return nodes


def _displaced_chain_points(
    orig: TrackObstacle, displaced: TrackObstacle
) -> list[tuple[float, float]]:
    """The persisted vertex chain for a displaced track.

    ``_displaced_to_segments`` collapses the dense walkaround polyline
    (straight legs, 45-degree-family corner chain).  This returns the
    head-to-tail vertex sequence of exactly what the write path persists,
    so the tool response ``shoved[].points`` matches the board file —
    not the un-collapsed source polyline.
    """
    nodes = _displaced_to_segments(orig, displaced)
    if not nodes:
        return list(displaced.points)
    pts: list[tuple[float, float]] = [(nodes[0][1][1], nodes[0][1][2])]
    for node in nodes[1:]:
        pts.append((node[1][1], node[1][2]))
    pts.append((nodes[-1][2][1], nodes[-1][2][2]))
    return pts


def _apply_shoved_tracks(
    data: list,
    moved_pairs: Sequence[tuple[TrackObstacle, TrackObstacle]],
) -> None:
    """Persist shoved-track displacements into the parsed board ``data``.

    For every ``(original, displaced)`` pair: remove every file segment
    identical to the original, then append the displaced polyline as new
    segments.  A displacement whose original is **not present** in the
    freshly loaded board is skipped: the user (or another tool) may have
    deleted that track while the route was computing, and writing the
    displaced polyline would resurrect deleted copper.  This makes the
    function safe against a stale snapshot, not "idempotent per final
    position" — it never re-adds a displacement whose original is gone.

    The same original re-shoved by several legs collapses to its LAST
    displacement (each original's file segment is deleted once; writing
    every displaced polyline would fork/double the physical track).  The
    router already collapses pairs before handing them over — this is
    defense in depth for any other caller.
    """
    collapsed: dict[tuple, tuple[TrackObstacle, TrackObstacle]] = {}
    for orig, displaced in moved_pairs:
        key = (orig.start, orig.end, orig.width, orig.layer, orig.net)
        collapsed[key] = (orig, displaced)
    moved_pairs = list(collapsed.values())

    kept: list = []
    displaced_segs: list[list] = []
    written: set[tuple | None] = set()
    present: set[tuple] = set()
    for node in data:
        fields = _segment_fields(node)
        if fields is not None:
            matched = None
            for orig, _disp in moved_pairs:
                if _track_matches_segment(orig, fields):
                    matched = (orig.start, orig.end, orig.width, orig.layer, orig.net)
                    break
            if matched is not None:
                present.add(matched)
                continue  # original track: replaced by the displaced polyline
        kept.append(node)
    for orig, displaced in moved_pairs:
        key = (orig.start, orig.end, orig.width, orig.layer, orig.net)
        if key not in present:
            continue  # original no longer in the board: do not resurrect it
        for seg in _displaced_to_segments(orig, displaced):
            fp = _node_fingerprint(seg)
            if fp in written:
                continue  # duplicate displacement (multi-leg overlap)
            written.add(fp)
            displaced_segs.append(seg)
    data[:] = kept + displaced_segs


# ---------------------------------------------------------------------------
# Failure evidence render (best-effort)
# ---------------------------------------------------------------------------


def _route_anchors(pcb_path: str, req: RouteRequest) -> list[tuple[float, float]]:
    """Best-effort anchor points for failure evidence.

    Virtual endpoints (``start_xy``/``end_xy``) are used directly without
    a pad lookup; real-pad endpoints resolve their pad centres from the
    board.  A pad that cannot be located is simply skipped — the evidence
    render must never mask the original routing failure.
    """
    anchors: list[tuple[float, float]] = []
    needs_lookup = req.start_xy is None or req.end_xy is None
    data: list | None = None
    if needs_lookup:
        try:
            data = load_pcb(pcb_path)
        except Exception:  # noqa: BLE001 - evidence must not mask the failure
            data = None
    for xy, ref, pad in (
        (req.start_xy, req.ref_a, req.pad_a),
        (req.end_xy, req.ref_b, req.pad_b),
    ):
        if xy is not None:
            anchors.append((float(xy[0]), float(xy[1])))
            continue
        if data is None:
            continue
        try:
            center = _find_pad_center(data, ref, pad)
        except Exception:  # noqa: BLE001
            continue  # nosec B112 — pad lookup failed; skip anchor, evidence must not mask the route failure
        if center is not None:
            anchors.append((float(center[0]), float(center[1])))
    return anchors


def _route_payload(payload: dict, png_bytes: bytes | None = None) -> tuple[str, Image] | str:
    """Serialize a routing-tool payload to MCP content blocks.

    Returns ``(json_text, Image)`` when a render is available AND route
    rendering is explicitly enabled (``KICAD_MCP_RENDER_ROUTE_PNG=1``;
    off by default, and always off for text-only models via
    ``KICAD_MCP_SUPPORTS_VISION``) AND the per-call frame budget allows
    it (``KICAD_MCP_ROUTE_FRAME_BUDGET`` >= 1; default 1) — the text
    block carries the result envelope, the image block carries the
    rendered route/evidence PNG, exactly the shape the plugin's
    ``call_mcp_tool`` splits into the result dict + ``_image`` field
    (same convention as ``export_pcb_layer_image``).  When rendering is
    disabled, the render failed, or the budget is zero the result is the
    bare JSON text (no image block); the payload itself is unchanged.

    With the image attached the envelope gains a ``render_image``
    accounting block (width/height/bytes, estimated text and vision
    token cost, and the in-effect ``frame_budget``) so the vision loop
    can report — and budget — its context cost.  The estimate is taken
    from the exact bytes attached, so the text envelope and the image
    block always agree; the numeric route data stays authoritative in
    the envelope text.
    """
    text = json.dumps(payload, ensure_ascii=False)
    if png_bytes and render_route_png_enabled() and route_frame_budget() >= 1:
        estimate = estimate_image_token_cost(png_bytes)
        estimate["frame_budget"] = route_frame_budget()
        envelope = dict(payload)
        envelope["render_image"] = estimate
        text = json.dumps(envelope, ensure_ascii=False)
        return text, Image(data=png_bytes, format="png")
    return text


def _route_failure_evidence(pcb_path: str, req: RouteRequest) -> bytes | None:
    """Render best-effort failure-evidence PNG bytes; ``None`` when
    unavailable.

    The image shows the current board with the failed route's endpoint
    pads marked.  Bytes only — the tool payload attaches them as an
    image content block; no temp file is written (a persistent server
    would otherwise leave a board-layout PNG in the shared temp dir for
    its lifetime, world-readable).  Rendering must never mask the
    original failure, so any exception collapses to ``None``; skipped
    unless explicitly enabled (``KICAD_MCP_RENDER_ROUTE_PNG=1``, default
    off; a text-only model is always off).
    """
    from kcaa.utils.config import render_route_png_enabled

    if not render_route_png_enabled():
        return None
    try:
        _lines, png_bytes, _report = render_route_attempt(
            pcb_path,
            anchors=_route_anchors(pcb_path, req) or None,
            # Evidence frames are loop context cost like the success PNG:
            # downscale to ~1024 px instead of the 1600 sharpness floor.
            min_width_px=1024,
        )
        return png_bytes
    except Exception:  # noqa: BLE001 - evidence must not mask the failure
        return None


class _RouteLockOwner:
    """Owns the per-board lock across the compute/write hand-off.

    The event loop holds the lock through the write path.  On cancellation
    ownership is handed to the worker, whose ``finally`` releases it when
    the abandoned route actually stops — so the lock is never released
    while the worker is still computing.
    """

    def __init__(self, lock: threading.Lock) -> None:
        self._lock = lock
        self._guard = threading.Lock()
        self._released = False
        self._handed_off = False
        self._worker_done = False

    def _release_once(self) -> None:
        self._lock.release()

    def release_from_loop(self) -> None:
        release = False
        with self._guard:
            if not self._handed_off and not self._released:
                self._released = True
                release = True
        if release:
            self._release_once()

    def handoff_to_worker(self) -> None:
        release = False
        with self._guard:
            if self._released or self._handed_off:
                return
            self._handed_off = True
            if self._worker_done:
                # The worker already returned; there is nobody left to
                # release on our behalf.
                self._released = True
                release = True
        if release:
            self._release_once()

    def worker_finished(self) -> None:
        release = False
        with self._guard:
            self._worker_done = True
            if self._handed_off and not self._released:
                self._released = True
                release = True
        if release:
            self._release_once()


def _load_with_identity_sync(pcb_path: str) -> tuple[list, tuple[int, str] | None]:
    """Load the board and fingerprint the file in the same worker call.

    Order is load-then-hash on purpose: the hash should describe the bytes
    that were parsed.  If the file changes after the load, the hash normally
    sees the new bytes, mismatches the snapshot, and the route is rejected;
    a hash-then-load order would instead accept stale geometry for a newer
    file.  Caveat: an atomic ``os.replace`` that lands after this hash's
    ``open()`` but before its read completes can leave the hash reading the
    old inode, so the digest still matches the pre-edit snapshot.  That is
    the same known final-read window documented in ``docs/pcb-routing.md``.
    """
    data = load_pcb(pcb_path)
    return data, _board_identity(pcb_path)


async def _load_with_identity(pcb_path: str) -> tuple[list, tuple[int, str] | None]:
    """Run load+fingerprint in the dedicated board-I/O pool."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_BOARD_IO_EXECUTOR, _load_with_identity_sync, pcb_path)


async def _identify_board(pcb_path: str) -> tuple[int, str] | None:
    """Compute the board fingerprint in the dedicated board-I/O pool."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_BOARD_IO_EXECUTOR, _board_identity, pcb_path)


def _board_identity(pcb_path: str) -> tuple[int, str] | None:
    """Content fingerprint for the board file: size + SHA-256.

    Timestamp-based identities miss same-size edits written within one
    filesystem mtime tick (ZFS granularity can be milliseconds); hashing
    the bytes closes that gap.  This runs off-loop for early checks and
    synchronously on the event-loop thread as the final check immediately
    before ``save_pcb``; same-loop coroutine writers therefore cannot
    interleave after that check.  Cross-process writers still have the hash-to-save
    window, and other board-writing tools do not take the routing lock.
    """
    digest = hashlib.sha256()
    size = 0
    try:
        with open(pcb_path, "rb") as fh:
            # Chunked reads bound peak memory for large boards.  The final
            # check runs this on the event-loop thread (synchronously,
            # immediately before save_pcb), so chunking does not make that
            # check interruptible; only the early checks run off-loop.
            for chunk in iter(lambda: fh.read(256 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
    except OSError:
        return None
    return (size, digest.hexdigest())


def _consume_future_exception(future: Any) -> None:
    """Retrieve a discarded worker future's exception.

    A cancelled request stops awaiting the shielded future; without this
    callback a worker that later raises ``RouteCancelled`` would log
    "Future exception was never retrieved".
    """
    if future.cancelled():
        return
    try:
        future.exception()
    except BaseException:  # noqa: BLE001 - retrieval is the point
        pass


def _route_with_lock(
    req: RouteRequest, cancel: CancelToken, owner: _RouteLockOwner
) -> tuple[Any, Any]:
    """Run ``_route_sync`` and release the lock when the worker stops."""
    try:
        return _route_sync(req, cancel)
    finally:
        owner.worker_finished()


def _route_sync(req: RouteRequest, cancel: CancelToken) -> tuple[Any, Any]:
    """Run one route plus failure-evidence rendering on a worker thread.

    Returns ``(result, None)`` on success or ``(None, payload)`` for a
    rendered failure.  ``RouteCancelled`` propagates: cancellation never
    renders evidence and never touches the board.
    """
    try:
        return auto_route_pair(req, cancel=cancel), None
    except RouteFailure as exc:
        png_bytes = _route_failure_evidence(req.pcb_path, req)
        payload: dict = {"error": str(exc)}
        # The failed polyline rides back for inspection; it is never
        # written to the board (the write path is not reached).
        if exc.last_path:
            payload["failed_path"] = [{"x": x, "y": y} for x, y in exc.last_path]
        return None, _route_payload(payload, png_bytes)
    except (FileNotFoundError, ValueError) as exc:
        png_bytes = _route_failure_evidence(req.pcb_path, req)
        return None, _route_payload(
            {"error": f"Routing input error: {exc}"},
            png_bytes,
        )


def _pair_success_png(pcb_path: str, result: Any) -> bytes | None:
    """Best-effort success render for the pair (bytes only, no temp file)."""
    if not render_route_png_enabled():
        return None
    try:
        _lines, png, _report = render_route_attempt(
            pcb_path,
            attempted_path=result.p_points or None,
            anchors=result.anchors or None,
            min_width_px=1024,
        )
        return png
    except Exception:  # noqa: BLE001 - rendering must never mask the result
        return None


def _pair_failure_evidence(
    pcb_path: str, req: PairRouteRequest, failed_path: list | None
) -> bytes | None:
    """Best-effort failure-evidence PNG; never raises."""
    if not render_route_png_enabled():
        return None
    try:
        _lines, png, _report = render_route_attempt(
            pcb_path,
            attempted_path=failed_path or None,
            anchors=pair_anchors(req) or None,
            min_width_px=1024,
        )
        return png
    except Exception:  # noqa: BLE001 - evidence must not mask the failure
        return None


def _pair_route_sync(req: PairRouteRequest, cancel: CancelToken) -> tuple[Any, Any]:
    """Run one pair route plus rendering on a worker thread.

    Returns ``(result, png)`` on success or ``(None, payload)`` for a
    rendered failure.  ``RouteCancelled`` propagates: cancellation never
    renders evidence and never touches the board.
    """
    try:
        result = route_diff_pair(req, cancel=cancel)
    except RouteFailure as exc:
        png = _pair_failure_evidence(req.pcb_path, req, exc.last_path)
        payload: dict = {
            "error": str(exc),
            "pair": {"p": req.net_p, "n": req.net_n},
        }
        if exc.last_path:
            payload["failed_path"] = [{"x": x, "y": y} for x, y in exc.last_path]
        return None, _route_payload(payload, png)
    except (FileNotFoundError, ValueError) as exc:
        png = _pair_failure_evidence(req.pcb_path, req, None)
        return None, _route_payload(
            {"error": f"Pair routing input error: {exc}"},
            png,
        )
    return result, _pair_success_png(req.pcb_path, result)


def _pair_route_with_lock(
    req: PairRouteRequest, cancel: CancelToken, owner: _RouteLockOwner
) -> tuple[Any, Any]:
    """Run ``_pair_route_sync`` and release the lock when the worker stops."""
    try:
        return _pair_route_sync(req, cancel)
    finally:
        owner.worker_finished()


@dataclass
class _TuneOutcome:
    plans: list
    items: list[dict]
    points: list[tuple[float, float]]


def _tune_png(pcb_path: str, points: list[tuple[float, float]] | None) -> bytes | None:
    """Best-effort tune render (meanders highlighted); gated like routes."""
    if not render_route_png_enabled():
        return None
    try:
        _lines, png, _report = render_route_attempt(
            pcb_path,
            attempted_path=points or None,
            min_width_px=1024,
        )
        return png
    except Exception:  # noqa: BLE001 - rendering must never mask the result
        return None


def _strip_item_unit(items: list[dict]) -> None:
    """Drop the internal unit discriminator before serializing items."""
    for item in items:
        item.pop("unit", None)


def _tune_sync(
    pcb_path: str,
    items: list[dict],
    style: str,
    amplitude: float | None,
    spacing: float,
    cancel: CancelToken,
) -> tuple[_TuneOutcome | None, Any]:
    """Plan every item; returns ``(outcome, None)`` or ``(None, payload)``."""
    try:
        data = load_pcb(pcb_path)
    except (OSError, ValueError) as exc:
        return None, _route_payload({"error": f"Cannot read PCB: {exc}"}, None)
    known = set(board_nets(pcb_path, data=data))
    names = [item["net"] for item in items if item.get("net")]
    try:
        measured = {
            m["name"]: m
            for m in measure_nets(pcb_path, list(dict.fromkeys(names)), pad_to_pad=True, data=data)
        }
    except (OSError, ValueError) as exc:
        return None, _route_payload({"error": f"Cannot measure PCB: {exc}"}, None)

    has_ps = any(item.get("unit") == "ps" for item in items if item.get("status") != "error")
    stackup = parse_stackup(pcb_path, data=data) if has_ps else None

    for item in items:
        if item.get("status") == "error":
            continue
        net = item["net"]
        if net not in known:
            item["status"] = "error"
            item["error"] = f"net {net!r} does not exist on this board"
            continue
        entry = measured.get(net)
        length = None if entry is None else entry.get("length_mm")
        if length is None:
            item["status"] = "error"
            # A pour-connected net is routed but has no measured path: the
            # refusal is right, the "unrouted" explanation would be wrong.
            item["error"] = (
                f"net {net!r} is routed only through a pour; no measured track length to tune"
                if entry is not None
                and entry.get("length_unavailable_reason") == "pour_only_connection"
                else f"net {net!r} has no routed copper to tune"
            )
            continue
        item["current_mm"] = round(float(length), 6)
        item["copper_length_mm"] = (
            None if entry is None else round(float(entry.get("copper_length_mm") or 0.0), 6)
        )
        if item.get("unit") == "ps":
            delay = entry.get("delay_ps")
            if delay is None:
                item["status"] = "error"
                item["error"] = f"net {net!r} has no measured delay to tune"
                continue
            item["current_ps"] = round(float(delay), 6)

    def _family_longest(unit: str) -> float | None:
        key = "current_ps" if unit == "ps" else "current_mm"
        values = [
            item[key] for item in items if item.get("unit") == unit and item.get(key) is not None
        ]
        return max(values) if values else None

    longest_mm = _family_longest("mm")
    longest_ps = _family_longest("ps")
    for item in items:
        if item.get("status") == "error":
            continue
        unit = item.get("unit")
        target = item.get("target")
        if target == "longest":
            longest = longest_ps if unit == "ps" else longest_mm
            if longest is None:
                item["status"] = "error"
                item["error"] = "no measurable net for target 'longest'"
                continue
            target = longest
        if not isinstance(target, int | float):
            item["status"] = "error"
            item["error"] = "no numeric target"
            continue
        if unit == "ps":
            item["target_ps"] = round(float(target), 6)
            item["tolerance_ps"] = item["tolerance"]
        else:
            item["target_mm"] = round(float(target), 6)

    plans: list = []
    points: list[tuple[float, float]] = []
    for item in items:
        if item.get("status") == "error":
            continue
        check_cancel(cancel, "tune-item")
        is_ps = item.get("unit") == "ps"
        required = max(
            (item["target_ps"] - item["current_ps"])
            if is_ps
            else (item["target_mm"] - item["current_mm"]),
            0.0,
        )
        shortfall = (
            {"shortfall_ps": round(required, 6)} if is_ps else {"shortfall_mm": round(required, 6)}
        )

        tree_segments = pad_to_pad_segments(pcb_path, item["net"], data=data)
        if not tree_segments:
            item["status"] = "refused"
            item["reason"] = "segment_not_on_pad_to_pad_path"
            item.update(shortfall)
            continue
        if not any(segment_can_host_meander(seg) for seg in tree_segments):
            tree_keys = {(tuple(seg.start), tuple(seg.end), seg.layer) for seg in tree_segments}
            off_tree_long = any(
                segment_can_host_meander(seg)
                and (tuple(seg.start), tuple(seg.end), seg.layer) not in tree_keys
                and (tuple(seg.end), tuple(seg.start), seg.layer) not in tree_keys
                for seg in net_segments(pcb_path, item["net"], data=data)
            )
            if off_tree_long:
                item["status"] = "refused"
                item["reason"] = "segment_not_on_pad_to_pad_path"
                item.update(shortfall)
                continue
        tune_item = (
            TuneItem(
                net=item["net"],
                target_ps=item["target_ps"],
                tolerance_ps=item["tolerance_ps"],
                region=item.get("region"),
            )
            if is_ps
            else TuneItem(
                net=item["net"],
                target_mm=item["target_mm"],
                tolerance_mm=item["tolerance"],
                region=item.get("region"),
            )
        )
        try:
            plan = plan_tuning(
                pcb_path,
                tune_item,
                item["current_mm"],
                style=style,
                amplitude_mm=amplitude,
                spacing_mm=spacing,
                data=data,
                segments=tree_segments,
                cancel=cancel,
                current_ps=item.get("current_ps") if is_ps else None,
                stackup=stackup if is_ps else None,
            )
        except MeanderRefused as exc:
            item["status"] = "refused"
            item["reason"] = exc.reason
            item["max_amplitude_mm"] = exc.max_amplitude_mm
            if is_ps:
                item["shortfall_ps"] = exc.shortfall_ps
            else:
                item["shortfall_mm"] = exc.shortfall_mm
            if exc.hint is not None:
                item["hint"] = exc.hint
            continue
        except MeanderError as exc:
            item["status"] = "error"
            item["error"] = str(exc)
            continue
        if plan is None:
            item["status"] = "noop"
            item["achieved_mm"] = item["current_mm"]
            item["added_mm"] = 0.0
            if is_ps:
                item["achieved_ps"] = item["current_ps"]
                item["added_ps"] = 0.0
            continue
        item["status"] = "tuned"
        item["achieved_mm"] = plan.achieved_mm
        item["added_mm"] = plan.added_mm
        if is_ps:
            item["achieved_ps"] = plan.achieved_ps
            item["added_ps"] = plan.added_ps
        item["amplitude_mm"] = plan.amplitude_mm
        item["style"] = style
        plans.append(plan)
        points.extend(plan.points)

    failures = [item for item in items if item.get("status") in ("error", "refused")]
    if failures:
        refused = [item for item in failures if item["status"] == "refused"]
        payload: dict[str, Any] = {
            "success": False,
            "written": False,
            "style": style,
            "items": items,
        }
        amplitude_refusals = [
            item for item in refused if item.get("reason") == "insufficient amplitude"
        ]
        if amplitude_refusals:
            ps_refusals = [it for it in amplitude_refusals if it.get("unit") == "ps"]
            mm_refusals = [it for it in amplitude_refusals if it.get("unit") != "ps"]
            payload["reason"] = "insufficient amplitude"
            if ps_refusals and mm_refusals:
                payload["max_amplitude_mm"] = max(
                    (it.get("max_amplitude_mm") or 0.0) for it in amplitude_refusals
                )
                payload["shortfall_mm"] = max((it.get("shortfall_mm") or 0.0) for it in mm_refusals)
                payload["shortfall_ps"] = max((it.get("shortfall_ps") or 0.0) for it in ps_refusals)
            elif ps_refusals:
                worst = max(ps_refusals, key=lambda it: it.get("shortfall_ps") or 0.0)
                payload["max_amplitude_mm"] = worst.get("max_amplitude_mm")
                payload["shortfall_ps"] = worst.get("shortfall_ps")
            else:
                worst = max(mm_refusals, key=lambda it: it.get("shortfall_mm") or 0.0)
                payload["max_amplitude_mm"] = worst.get("max_amplitude_mm")
                payload["shortfall_mm"] = worst.get("shortfall_mm")
        errors = [item for item in failures if item["status"] == "error"]
        if errors:
            payload["error"] = "; ".join(
                f"{item.get('net')}: {item.get('error')}" for item in errors
            )
        elif refused:
            payload["error"] = "; ".join(
                f"{item.get('net')}: {item.get('reason')}" for item in refused
            )
        _strip_item_unit(items)
        return None, _route_payload(payload, _tune_png(pcb_path, points or None))

    return (
        _TuneOutcome(plans=plans, items=items, points=points),
        _tune_png(pcb_path, points or None),
    )


def _tune_with_lock(
    pcb_path: str,
    items: list[dict],
    style: str,
    amplitude: float | None,
    spacing: float,
    cancel: CancelToken,
    owner: _RouteLockOwner,
) -> tuple[Any, Any]:
    """Run ``_tune_sync`` and release the lock when the worker stops."""
    try:
        return _tune_sync(pcb_path, items, style, amplitude, spacing, cancel)
    finally:
        owner.worker_finished()


# ---------------------------------------------------------------------------
# Differential-pair skew tuning
# ---------------------------------------------------------------------------

# A record is "coupled" when at least this fraction of its length sits at the
# target centreline distance (width + gap) from the other trace.
_COUPLED_RECORD_FRACTION = 0.8
_COUPLED_TOL_MM = 0.01
_COUPLED_SAMPLE_MM = 0.1


def _multi_line(lines: list[list[tuple[float, float]]]):
    from shapely.geometry import MultiLineString

    usable = [line for line in lines if len(line) >= 2]
    if not usable:
        return None
    return MultiLineString(usable)


def _coupled_fraction(segment: Any, other_geom: Any, target_distance: float) -> float:
    """Fraction of a straight segment running at the pair's target gap."""
    from shapely.geometry import LineString

    line = LineString([segment.start, segment.end])
    if other_geom is None or other_geom.is_empty or line.length <= 1e-12:
        return 0.0
    steps = max(4, int(math.ceil(line.length / _COUPLED_SAMPLE_MM)))
    step = line.length / steps
    coupled = 0.0
    for k in range(steps):
        point = line.interpolate((k + 0.5) * step)
        if abs(point.distance(other_geom) - target_distance) <= _COUPLED_TOL_MM:
            coupled += step
    return coupled / line.length


def _uncoupled_segments(
    pcb_path: str,
    short_net: str,
    long_net: str,
    width: float,
    gap: float,
    data: list | None,
) -> list[CopperSegment]:
    """The short net's *uncoupled sub-runs*, clipped out of each record.

    Eligibility is per sample: a record that is partly at the target gap
    (a fanout transitioning into the coupled run) contributes only its
    uncoupled part as a placement window.  Each returned record carries
    ``source`` = the file record the tuner must replace.  The separate
    ``_COUPLED_RECORD_FRACTION`` (0.8) threshold classifies a whole record
    as part of the coupled span for the invariant guard.
    """
    from shapely.geometry import LineString

    long_geom = _multi_line([list(line) for line in net_polylines(pcb_path, long_net, data=data)])
    target = width + gap
    out: list[CopperSegment] = []
    for segment in net_segments(pcb_path, short_net, data=data):
        if long_geom is None or long_geom.is_empty:
            out.append(segment)
            continue
        line = LineString([segment.start, segment.end])
        if line.length <= 1e-9:
            continue
        steps = max(4, int(math.ceil(line.length / _COUPLED_SAMPLE_MM)))
        step = line.length / steps
        uncoupled: list[bool] = []
        for k in range(steps):
            point = line.interpolate((k + 0.5) * step)
            uncoupled.append(abs(point.distance(long_geom) - target) > _COUPLED_TOL_MM)
        run_start: int | None = None
        for k, is_uncoupled in enumerate([*uncoupled, False]):
            if is_uncoupled and run_start is None:
                run_start = k
            elif not is_uncoupled and run_start is not None:
                start_s, end_s = run_start * step, k * step
                if end_s - start_s > 1e-9:
                    p0 = line.interpolate(start_s)
                    p1 = line.interpolate(end_s)
                    out.append(
                        CopperSegment(
                            start=(p0.x, p0.y),
                            end=(p1.x, p1.y),
                            layer=segment.layer,
                            net=segment.net,
                            length_mm=end_s - start_s,
                            width=segment.width,
                            source=segment,
                        )
                    )
                run_start = None
    return out


def _arc_points(arc: Any) -> list[tuple[float, float]]:
    try:
        raw = ArcSeg(start=arc.start, mid=arc.mid, end=arc.end, radius=0.0)
        centre = raw.center()
        radius = math.hypot(arc.start[0] - centre[0], arc.start[1] - centre[1])
        return ArcSeg(start=arc.start, mid=arc.mid, end=arc.end, radius=radius).as_polyline(n=32)
    except ValueError:
        return [arc.start, arc.end]


def _short_after_plan(
    pcb_path: str, short_net: str, plan: Any, data: list | None
) -> list[list[tuple[float, float]]]:
    """Short-side polylines with the plan's replaced segments swapped in."""
    lines = [list(line) for line in net_polylines(pcb_path, short_net, data=data)]
    for removed in plan.removed:
        for index, line in enumerate(lines):
            if len(line) != 2:
                continue
            forward = (
                abs(line[0][0] - removed.start[0]) <= 1e-6
                and abs(line[0][1] - removed.start[1]) <= 1e-6
                and abs(line[1][0] - removed.end[0]) <= 1e-6
                and abs(line[1][1] - removed.end[1]) <= 1e-6
            )
            backward = (
                abs(line[0][0] - removed.end[0]) <= 1e-6
                and abs(line[0][1] - removed.end[1]) <= 1e-6
                and abs(line[1][0] - removed.start[0]) <= 1e-6
                and abs(line[1][1] - removed.start[1]) <= 1e-6
            )
            if forward or backward:
                lines.pop(index)
                break
        else:
            raise MeanderError(
                f"replaced segment {removed.start} -> {removed.end} is not in the measured geometry"
            )
    for segment in plan.segments:
        lines.append([(segment.x1, segment.y1), (segment.x2, segment.y2)])
    for arc in plan.arcs:
        lines.append(_arc_points(arc))
    return lines


def _measure_written_skew(pcb_path: str, items: list[dict]) -> list[dict]:
    """Measure the board just written; return the band violations.

    ``written_skew_mm`` / ``written_uncoupled_mm`` describe that board, so a
    later rollback can still report what the discarded write measured.
    """
    violations: list[dict] = []
    for item in items:
        if item.get("status") != "tuned":
            continue
        net_p, net_n = item.get("net_p"), item.get("net_n")
        if not isinstance(net_p, str) or not isinstance(net_n, str):
            continue
        is_ps = item.get("unit") == "ps"
        metrics = pair_skew_from_file(pcb_path, net_p, net_n, include_delay=is_ps)
        item["written_skew_mm"] = metrics.get("skew_mm")
        if is_ps:
            item["written_skew_ps"] = metrics.get("skew_ps")
        short_net, long_net = item.get("short_net"), item.get("long_net")
        width, gap = item.get("width_mm"), item.get("gap_mm")
        if (
            isinstance(short_net, str)
            and isinstance(long_net, str)
            and width is not None
            and gap is not None
        ):
            item["written_uncoupled_mm"] = couple_metrics(
                [list(line) for line in net_polylines(pcb_path, short_net)],
                [list(line) for line in net_polylines(pcb_path, long_net)],
                width,
                gap,
            )["uncoupled_mm"]
        if is_ps:
            limit_ps = item.get("max_skew_ps")
            after_ps = item.get("written_skew_ps")
            # ps skew is measured on round6 delays; absorb the compose
            # error (<= ~6e-6 ps).  The mm branch below keeps 1e-9.
            if limit_ps is not None and after_ps is not None and after_ps > limit_ps + 1e-5:
                item["status"] = "error"
                item["error"] = (
                    f"post-write skew {after_ps:.6f} ps exceeds max_skew_ps "
                    f"{limit_ps} ps (measured from the written board)"
                )
                violations.append(item)
            continue
        limit = item.get("max_skew_mm")
        after = item.get("written_skew_mm")
        if limit is not None and after is not None and after > limit + 1e-9:
            item["status"] = "error"
            item["error"] = (
                f"post-write skew {after:.6f} mm exceeds max_skew_mm {limit} mm "
                "(measured from the written board)"
            )
            violations.append(item)
    return violations


def _finalize_skew_metrics(pcb_path: str, items: list[dict]) -> None:
    """Report the board that actually remains after the write/rollback."""
    for item in items:
        if item.get("status") not in ("tuned", "error"):
            continue
        net_p, net_n = item.get("net_p"), item.get("net_n")
        if not isinstance(net_p, str) or not isinstance(net_n, str):
            continue
        is_ps = item.get("unit") == "ps"
        metrics = pair_skew_from_file(pcb_path, net_p, net_n, include_delay=is_ps)
        if metrics.get("length_p_mm") is not None:
            item["length_p_mm"] = metrics["length_p_mm"]
        if metrics.get("length_n_mm") is not None:
            item["length_n_mm"] = metrics["length_n_mm"]
        if metrics.get("skew_mm") is not None:
            item["skew_after_mm"] = metrics["skew_mm"]
        if is_ps:
            if metrics.get("delay_p_ps") is not None:
                item["delay_p_ps"] = metrics["delay_p_ps"]
            if metrics.get("delay_n_ps") is not None:
                item["delay_n_ps"] = metrics["delay_n_ps"]
            if metrics.get("skew_ps") is not None:
                item["skew_after_ps"] = metrics["skew_ps"]
        short_net, long_net = item.get("short_net"), item.get("long_net")
        width, gap = item.get("width_mm"), item.get("gap_mm")
        if (
            isinstance(short_net, str)
            and isinstance(long_net, str)
            and width is not None
            and gap is not None
        ):
            item["uncoupled_mm"] = couple_metrics(
                [list(line) for line in net_polylines(pcb_path, short_net)],
                [list(line) for line in net_polylines(pcb_path, long_net)],
                width,
                gap,
            )["uncoupled_mm"]


def _skew_sync(
    pcb_path: str,
    items: list[dict],
    style: str,
    amplitude: float | None,
    spacing: float,
    max_uncoupled: float | None,
    cancel: CancelToken,
) -> tuple[_TuneOutcome | None, Any]:
    """Plan each pair's short-side meander; all-or-nothing per call."""
    try:
        data = load_pcb(pcb_path)
    except (OSError, ValueError) as exc:
        return None, _route_payload({"error": f"Cannot read PCB: {exc}"}, None)

    has_ps = any(item.get("unit") == "ps" for item in items if item.get("status") != "error")
    stackup = parse_stackup(pcb_path, data=data) if has_ps else None

    plans: list = []
    points: list[tuple[float, float]] = []
    for item in items:
        if item.get("status") == "error":
            continue
        check_cancel(cancel, "skew-item")
        is_ps = item.get("unit") == "ps"
        resolved, error = _resolve_pairs(pcb_path, [item["pair"]], data=data)
        if error is not None:
            item["status"] = "error"
            item["error"] = error
            continue
        label, net_p, net_n = resolved[0]
        item["pair_label"] = label
        item["net_p"] = net_p
        item["net_n"] = net_n
        base = pair_skew_from_file(pcb_path, net_p, net_n, data=data, include_delay=is_ps)
        length_p, length_n = base.get("length_p_mm"), base.get("length_n_mm")
        width, gap = base.get("width_mm"), base.get("gap_mm")
        delay_p, delay_n = base.get("delay_p_ps"), base.get("delay_n_ps")
        if length_p is None or length_n is None:
            item["status"] = "error"
            # Same decision, accurate reason: a pour-only member is routed
            # through copper but has no measured length to compare.
            pour_only = any(
                measured.get("length_unavailable_reason") == "pour_only_connection"
                for measured in measure_nets(pcb_path, [net_p, net_n], data=data)
            )
            item["error"] = (
                f"pair {label!r} is routed only through a pour; no measured length to compare"
                if pour_only
                else f"pair {label!r} is not fully routed"
            )
            continue
        if is_ps and (delay_p is None or delay_n is None):
            item["status"] = "error"
            item["error"] = f"pair {label!r} has no measured delay to compare"
            continue
        if width is None or gap is None:
            item["status"] = "error"
            item["error"] = f"pair {label!r} has no netclass diff_pair_width/diff_pair_gap"
            continue
        item["length_p_mm"] = length_p
        item["length_n_mm"] = length_n
        item["width_mm"] = width
        item["gap_mm"] = gap
        if is_ps:
            item["max_skew_ps"] = item["max_skew"]
        else:
            item["max_skew_mm"] = item["max_skew"]
        item["max_uncoupled_mm"] = max_uncoupled
        item["skew_before_mm"] = round(abs(length_p - length_n), 6)
        if is_ps:
            item["delay_p_ps"] = delay_p
            item["delay_n_ps"] = delay_n
            item["skew_before_ps"] = round(abs(delay_p - delay_n), 6)

        band_before = abs(delay_p - delay_n) if is_ps else abs(length_p - length_n)
        if band_before <= item["max_skew"] + 1e-9:
            item["status"] = "noop"
            item["added_mm"] = 0.0
            item["skew_after_mm"] = item["skew_before_mm"]
            if is_ps:
                item["added_ps"] = 0.0
                item["skew_after_ps"] = item["skew_before_ps"]
            item["uncoupled_mm"] = couple_metrics(
                [list(line) for line in net_polylines(pcb_path, net_p, data=data)],
                [list(line) for line in net_polylines(pcb_path, net_n, data=data)],
                width,
                gap,
            )["uncoupled_mm"]
            continue

        if is_ps:
            if delay_p < delay_n:
                short_net, long_net = net_p, net_n
                short_value, long_value = delay_p, delay_n
                short_len, long_len = length_p, length_n
            else:
                short_net, long_net = net_n, net_p
                short_value, long_value = delay_n, delay_p
                short_len, long_len = length_n, length_p
        elif length_p < length_n:
            short_net, long_net, short_len, long_len = net_p, net_n, length_p, length_n
            short_value, long_value = length_p, length_n
        else:
            short_net, long_net, short_len, long_len = net_n, net_p, length_n, length_p
            short_value, long_value = length_n, length_p
        item["short_net"] = short_net
        item["long_net"] = long_net
        long_lines = [list(line) for line in net_polylines(pcb_path, long_net, data=data)]
        short_lines = [list(line) for line in net_polylines(pcb_path, short_net, data=data)]
        item["uncoupled_mm"] = couple_metrics(short_lines, long_lines, width, gap)["uncoupled_mm"]

        eligible = _uncoupled_segments(pcb_path, short_net, long_net, width, gap, data)
        tune_item = (
            TuneItem(
                net=short_net,
                target_ps=long_value,
                tolerance_ps=item["max_skew"],
                region=item.get("region"),
            )
            if is_ps
            else TuneItem(
                net=short_net,
                target_mm=long_value,
                tolerance_mm=item["max_skew"],
                region=item.get("region"),
            )
        )
        try:
            plan = plan_tuning(
                pcb_path,
                tune_item,
                short_len,
                style=style,
                amplitude_mm=amplitude,
                spacing_mm=spacing,
                data=data,
                segments=eligible,
                cancel=cancel,
                current_ps=short_value if is_ps else None,
                stackup=stackup if is_ps else None,
            )
        except MeanderRefused as exc:
            item["status"] = "refused"
            item["reason"] = exc.reason
            item["max_amplitude_mm"] = exc.max_amplitude_mm
            if is_ps:
                item["shortfall_ps"] = exc.shortfall_ps
            else:
                item["shortfall_mm"] = exc.shortfall_mm
            if exc.hint is not None:
                item["hint"] = exc.hint
            continue
        except MeanderError as exc:
            item["status"] = "error"
            item["error"] = str(exc)
            continue
        if plan is None:
            item["status"] = "noop"
            item["added_mm"] = 0.0
            item["skew_after_mm"] = item["skew_before_mm"]
            if is_ps:
                item["added_ps"] = 0.0
                item["skew_after_ps"] = item["skew_before_ps"]
            continue

        # The defining invariant: never meander a coupled span.  The guard
        # checks the exact sub-runs the plan used, not the whole record.
        long_geom = _multi_line(long_lines)
        target_distance = width + gap
        for replaced in plan.replacements:
            if _coupled_fraction(replaced, long_geom, target_distance) >= _COUPLED_RECORD_FRACTION:
                item["status"] = "error"
                item["error"] = "internal: meander placement would replace coupled copper"
                break
        if item.get("status") == "error":
            continue

        new_short = _short_after_plan(pcb_path, short_net, plan, data)
        predicted = couple_metrics(new_short, long_lines, width, gap)
        if max_uncoupled is not None and predicted["uncoupled_mm"] > max_uncoupled + 1e-9:
            item["status"] = "refused"
            item["reason"] = "uncoupled limit exceeded"
            item["uncoupled_mm"] = predicted["uncoupled_mm"]
            item["max_uncoupled_mm"] = max_uncoupled
            continue

        item["status"] = "tuned"
        item["added_mm"] = plan.added_mm
        item["amplitude_mm"] = plan.amplitude_mm
        item["style"] = style
        item["uncoupled_mm"] = predicted["uncoupled_mm"]
        item["skew_after_mm"] = round(abs(long_len - (short_len + plan.added_mm)), 6)
        if is_ps:
            item["added_ps"] = plan.added_ps
            item["skew_after_ps"] = round(abs(long_value - (short_value + plan.added_ps)), 6)
        plans.append(plan)
        points.extend(plan.points)

    failures = [item for item in items if item.get("status") in ("error", "refused")]
    if failures:
        refused = [item for item in failures if item["status"] == "refused"]
        payload: dict[str, Any] = {
            "success": False,
            "written": False,
            "style": style,
            "items": items,
        }
        amplitude_refusals = [
            item for item in refused if item.get("reason") == "insufficient amplitude"
        ]
        if amplitude_refusals:
            ps_refusals = [it for it in amplitude_refusals if it.get("unit") == "ps"]
            mm_refusals = [it for it in amplitude_refusals if it.get("unit") != "ps"]
            payload["reason"] = "insufficient amplitude"
            if ps_refusals and mm_refusals:
                payload["max_amplitude_mm"] = max(
                    (it.get("max_amplitude_mm") or 0.0) for it in amplitude_refusals
                )
                payload["shortfall_mm"] = max((it.get("shortfall_mm") or 0.0) for it in mm_refusals)
                payload["shortfall_ps"] = max((it.get("shortfall_ps") or 0.0) for it in ps_refusals)
            elif ps_refusals:
                worst = max(ps_refusals, key=lambda it: it.get("shortfall_ps") or 0.0)
                payload["max_amplitude_mm"] = worst.get("max_amplitude_mm")
                payload["shortfall_ps"] = worst.get("shortfall_ps")
            else:
                worst = max(mm_refusals, key=lambda it: it.get("shortfall_mm") or 0.0)
                payload["max_amplitude_mm"] = worst.get("max_amplitude_mm")
                payload["shortfall_mm"] = worst.get("shortfall_mm")
        errors = [item for item in failures if item["status"] == "error"]
        if errors:
            payload["error"] = "; ".join(
                f"{item.get('pair')}: {item.get('error')}" for item in errors
            )
        elif refused:
            payload["error"] = "; ".join(
                f"{item.get('pair')}: {item.get('reason')}" for item in refused
            )
        _strip_item_unit(items)
        return None, _route_payload(payload, _tune_png(pcb_path, points or None))

    return (
        _TuneOutcome(plans=plans, items=items, points=points),
        _tune_png(pcb_path, points or None),
    )


def _skew_with_lock(
    pcb_path: str,
    items: list[dict],
    style: str,
    amplitude: float | None,
    spacing: float,
    max_uncoupled: float | None,
    cancel: CancelToken,
    owner: _RouteLockOwner,
) -> tuple[Any, Any]:
    """Run ``_skew_sync`` and release the lock when the worker stops."""
    try:
        return _skew_sync(pcb_path, items, style, amplitude, spacing, max_uncoupled, cancel)
    finally:
        owner.worker_finished()


async def _load_board_for_check(pcb_path: str) -> list | None:
    """Best-effort parsed board for a pre-routing or dry-run guard.

    Runs in the board-I/O pool so a large board does not block the event
    loop.  A read failure returns ``None``: the normal routing path then
    reports the missing/unreadable board with its existing error shape.
    """
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(_BOARD_IO_EXECUTOR, load_pcb, pcb_path)
    except Exception:  # noqa: BLE001 - fall back to the normal error path
        return None


def _already_connected_payload(
    net: str, ref_a: str, pad_a: str, ref_b: str, pad_b: str
) -> dict[str, Any]:
    """Structured rejection for a route whose endpoints already connect."""
    return {
        "error": (
            f"net {net!r} endpoints {ref_a}/{pad_a} \u2194 {ref_b}/{pad_b} "
            "already connected; pass allow_redundant=True to route anyway"
        ),
        "reason": REASON_ALREADY_CONNECTED,
        "net": net,
        "written": False,
        "backup_path": None,
    }


def _via_contact_layers(declared: Sequence[str], copper_layers: Sequence[str]) -> frozenset[str]:
    """Copper layers a via's barrel occupies on this board (shared helper)."""
    return _via_span_layers(declared, copper_layers)


def _segment_contact_shape(x1: float, y1: float, x2: float, y2: float, width: float) -> Any:
    """Flat-ended track rectangle matching ``world_model._segment_obstacle``."""
    half = width / 2.0
    if x1 == x2:
        return box(x1 - half, min(y1, y2), x1 + half, max(y1, y2))
    if y1 == y2:
        return box(min(x1, x2), y1 - half, max(x1, x2), y1 + half)
    return _oriented_rect(x1, y1, x2, y2, width)


def _new_copper_shapes(
    segments: Sequence[OutputSegment],
    arcs: Sequence[OutputArc],
    vias: Sequence[OutputVia],
    copper_layers: Sequence[str],
) -> list[tuple[str, str, str, Any]]:
    """New route copper as ``(net, layer, kind, shapely shape)``.

    Straight segments use the same flat-ended rectangle as
    ``world_model._segment_obstacle``; arcs use the same sampled
    round-buffered polyline as ``world_model._arc_obstacle``; vias use
    their real diameter circle on every copper layer their barrel spans.
    """
    shapes: list[tuple[str, str, str, Any]] = []
    for seg in segments:
        if seg.width <= 0:
            continue
        shape = _segment_contact_shape(seg.x1, seg.y1, seg.x2, seg.y2, seg.width)
        shapes.append((seg.net, seg.layer, "track", shape))
    for arc in arcs:
        if arc.width <= 0:
            continue
        try:
            center = ArcSeg(start=arc.start, mid=arc.mid, end=arc.end, radius=0.0).center()
            radius = math.hypot(arc.start[0] - center[0], arc.start[1] - center[1])
            if radius < 1e-9:
                continue
            points = ArcSeg(start=arc.start, mid=arc.mid, end=arc.end, radius=radius).as_polyline(
                n=16
            )
        except (ValueError, ZeroDivisionError):
            continue
        if len(points) < 2:
            continue
        line = LineString(points)
        shapes.append(
            (arc.net, arc.layer, "track", line.buffer(arc.width / 2.0, cap_style="round"))
        )
    for via in vias:
        if via.diameter <= 0:
            continue
        circle = Point(via.x, via.y).buffer(via.diameter / 2.0)
        for layer in _via_contact_layers(via.layers, copper_layers):
            shapes.append((via.net, layer, "via", circle))
    return shapes


def _same_net_contact_payload(
    pcb_path: str,
    data: list,
    *,
    segments: Sequence[OutputSegment],
    arcs: Sequence[OutputArc],
    vias: Sequence[OutputVia],
    net_endpoints: Sequence[tuple[str, set[tuple[str, str]]]],
    local_exemptions: Sequence[tuple[str, str, float, float, float]] = (),
) -> dict[str, Any] | None:
    """Reject new copper that touches existing same-net copper off-endpoint.

    The endpoint pad copper (given per net as ``(ref, pad_number)`` pairs)
    is subtracted from the new copper and the endpoint pad obstacles are
    skipped, so only contact away from the route's own pads is a collision.
    ``local_exemptions`` optionally carries ``(net, layer, x, y, radius)``
    disks (non-pad endpoint joints: track, arc or via copper) subtracted
    from the new copper at the joint.  A filled zone is not in the world
    model (it is connectivity, not an obstacle), matching the routing rules.
    """
    if not net_endpoints:
        return None
    geom = _build_geometry(pcb_path, data)
    new_shapes = _new_copper_shapes(segments, arcs, vias, geom.copper_layers)
    if not new_shapes:
        return None
    model = build_world_model(pcb_path, data=data)
    via_layers_by_key: dict[tuple[str, float, float], frozenset[str]] = {}
    for net_vias in geom.vias.values():
        for via in net_vias:
            via_layers_by_key[(via.net, round(via.x, 6), round(via.y, 6))] = _via_contact_layers(
                via.layers, geom.copper_layers
            )

    def _obstacle_layers(obs: Any) -> frozenset[str]:
        if obs.kind != "via":
            return obs.layers
        key = (
            obs.net or "",
            round(float(obs.shape.centroid.x), 6),
            round(float(obs.shape.centroid.y), 6),
        )
        found = via_layers_by_key.get(key)
        if found is not None:
            return found
        return _via_contact_layers(tuple(obs.layers), geom.copper_layers)

    for net, endpoints in net_endpoints:
        net_shapes = [
            (layer, new_kind, shape)
            for shape_net, layer, new_kind, shape in new_shapes
            if shape_net == net
        ]
        if not net_shapes:
            continue
        exempt_pads: list[tuple[frozenset[str], Any]] = []
        for pad in geom.pads.get(net, ()):
            if (pad.ref, pad.number) in endpoints:
                copper = _pad_copper(pad)
                if copper is not None and not copper.is_empty:
                    exempt_pads.append((pad.layers, copper))
        obstacles = [
            obs
            for obs in model.obstacles
            if obs.net == net
            and obs.kind in ("track", "via", "pad")
            and not (obs.kind == "pad" and (obs.ref, obs.name) in endpoints)
        ]
        hits: list[tuple[str, float, float, str, str, str]] = []
        for layer, new_kind, raw_shape in net_shapes:
            shape = raw_shape
            for pad_layers, copper in exempt_pads:
                if layer in pad_layers:
                    shape = shape.difference(copper)
                    if shape.is_empty:
                        break
            if shape.is_empty:
                continue
            for ex_net, ex_layer, ex_x, ex_y, ex_radius in local_exemptions:
                if ex_net != net or ex_layer != layer or ex_radius <= 0:
                    continue
                # A tiny margin keeps the subtracted joint from merely
                # touching the endpoint's own copper obstacle at its
                # boundary (which shapely reports as an intersection).
                shape = shape.difference(Point(ex_x, ex_y).buffer(ex_radius + 1e-6))
                if shape.is_empty:
                    break
            if shape.is_empty:
                continue
            for obs in obstacles:
                if layer not in _obstacle_layers(obs):
                    continue
                if not shape.intersects(obs.shape):
                    continue
                intersection = shape.intersection(obs.shape)
                if intersection.is_empty:
                    continue
                point = intersection.representative_point()
                if obs.kind == "via" or new_kind == "via":
                    report_kind = "via"
                elif obs.kind == "pad":
                    report_kind = "pad"
                else:
                    report_kind = "track"
                hits.append(
                    (
                        report_kind,
                        round(float(point.x), 4),
                        round(float(point.y), 4),
                        layer,
                        new_kind,
                        obs.kind,
                    )
                )
        if not hits:
            continue
        kind, x, y, layer, new_kind, obstacle_kind = min(hits)
        return {
            "error": (
                f"net {net!r} new {new_kind} touches existing same-net "
                f"{obstacle_kind} at ({x:.4f}, {y:.4f}) on {layer} "
                f"(collision kind: {kind}); pass "
                "allow_same_net_contact=True for an intentional branch/merge"
            ),
            "reason": REASON_SAME_NET_CONTACT,
            "net": net,
            "collision": {"kind": kind, "layer": layer, "location": [x, y]},
            "written": False,
            "backup_path": None,
        }
    return None


def _connectivity_error(
    before: list[frozenset[tuple[str, float, float]]],
    after: list[frozenset[tuple[str, float, float]]],
    net: str,
) -> str | None:
    """The item error when a pre-write copper island split, else ``None``.

    A rising island count is the plain symptom.  The partition comparison
    is the general rule: one island that a write splits into two must fail
    even when another merge cancels the count, which is why the counts
    alone are not enough.  Nodes that the rewrite removed are absent from
    *after* and simply do not map; every surviving node of one pre-write
    island must stay in one post-write island.
    """
    if len(after) > len(before):
        return (
            "post-write connectivity check failed: net "
            f"{net!r} has {len(after)} copper islands, was {len(before)}; "
            "a same-net branch was cut from the rest of the net"
        )
    target_of = {node: index for index, island in enumerate(after) for node in island}
    for island in before:
        targets = {target_of[node] for node in island if node in target_of}
        if len(targets) > 1:
            return (
                "post-write connectivity check failed: net "
                f"{net!r} had one copper island that is now {len(targets)}; "
                "a same-net branch was cut from the rest of the net"
            )
    return None


REASON_INVALID_ENDPOINT = "invalid_endpoint"
REASON_UNKNOWN_NET = "unknown_net"
REASON_ENDPOINT_LAYER_MISMATCH = "endpoint_layer_mismatch"
REASON_ENDPOINT_NOT_ON_COPPER = "endpoint_not_on_copper"
REASON_ENDPOINT_OFF_CENTRELINE = "endpoint_off_centreline"
REASON_UNSPLITTABLE_ARC = "unsplittable_arc"

# Endpoint attachment tolerance: points must lie on the net's existing
# copper on the declared layer within this distance (mm).
ENDPOINT_TOL_MM = 0.01
SPLIT_CENTRELINE_TOL_MM = 0.01
_SPLIT_EPS_MM = 1e-6


@dataclass(frozen=True)
class _RawTrackRecord:
    """One parsed ``(segment ...)`` or ``(arc ...)`` record of the board."""

    index: int
    kind: str
    net: str
    layer: str
    start: tuple[float, float]
    end: tuple[float, float]
    mid: tuple[float, float] | None
    width: float
    center: tuple[float, float] | None = None
    radius: float = 0.0
    sweep: float = 0.0


@dataclass(frozen=True)
class _RawViaRecord:
    """One parsed ``(via ...)`` record with its copper diameter and layers."""

    index: int
    net: str
    x: float
    y: float
    diameter: float
    layers: frozenset[str]


@dataclass
class _EndpointResolution:
    """Validated endpoint: route anchor, resolved kind and split target."""

    x: float
    y: float
    layer: str
    anchor: tuple[float, float]
    kind: str  # "pad" | "via" | "vertex" | "segment" | "arc"
    label: str
    pad_id: tuple[str, str] | None = None
    via: _RawViaRecord | None = None
    track: _RawTrackRecord | None = None


@dataclass(frozen=True)
class _PlannedSplit:
    """One internal mid-segment/arc split to apply in order."""

    endpoint: str
    kind: str
    net: str
    layer: str
    width: float
    start: tuple[float, float]
    end: tuple[float, float]
    mid: tuple[float, float] | None
    point: tuple[float, float]


@dataclass
class _PreparedRoutePoints:
    """Everything resolved from the board before routing a point-to-point route."""

    start: _EndpointResolution
    end: _EndpointResolution
    connected: bool
    split_plans: list[_PlannedSplit]
    split_reports: list[dict[str, Any]]


class _EndpointError(Exception):
    """Structured endpoint-validation failure for ``pcb_route_points``."""

    def __init__(self, reason: str, message: str, endpoint: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.endpoint = endpoint


def _parse_route_point(spec: Any, label: str) -> tuple[float, float, str]:
    """Parse one ``{x, y, layer}`` endpoint argument."""
    if not isinstance(spec, dict):
        raise _EndpointError(
            REASON_INVALID_ENDPOINT,
            f"{label} must be a dict with x, y and layer keys",
            label,
        )
    missing = [key for key in ("x", "y", "layer") if key not in spec]
    if missing:
        raise _EndpointError(
            REASON_INVALID_ENDPOINT,
            f"{label} is missing required key(s): {', '.join(missing)}",
            label,
        )
    raw_x, raw_y, raw_layer = spec["x"], spec["y"], spec["layer"]
    if (
        isinstance(raw_x, bool)
        or isinstance(raw_y, bool)
        or not isinstance(raw_x, (int, float))
        or not isinstance(raw_y, (int, float))
    ):
        raise _EndpointError(
            REASON_INVALID_ENDPOINT,
            f"{label} x and y must be finite numbers",
            label,
        )
    try:
        x, y = float(raw_x), float(raw_y)
    except (OverflowError, ValueError):
        raise _EndpointError(
            REASON_INVALID_ENDPOINT,
            f"{label} x and y must be finite numbers",
            label,
        ) from None
    if not math.isfinite(x) or not math.isfinite(y):
        raise _EndpointError(
            REASON_INVALID_ENDPOINT,
            f"{label} x and y must be finite numbers",
            label,
        )
    if not isinstance(raw_layer, str) or not raw_layer:
        raise _EndpointError(
            REASON_INVALID_ENDPOINT,
            f"{label} layer must be a non-empty copper layer name",
            label,
        )
    return x, y, raw_layer


def _raw_node_width(node: list) -> float:
    """Track width from a ``(width ...)`` child, or ``0.0`` when malformed."""
    sub = _find_sub(node, "width")
    if sub is None or len(sub) < 2:
        return 0.0
    try:
        value = float(sub[1])
    except (TypeError, ValueError):
        return 0.0
    return value if value > 0 else 0.0


def _raw_via_layers(node: list) -> tuple[str, ...]:
    """Declared layer names from a via's ``(layers ...)`` child."""
    sub = _find_sub(node, "layers")
    if sub is None or len(sub) < 2:
        return ()
    return tuple(_sym(value) for value in sub[1:])


def _raw_track_from_node(index: int, node: Any) -> _RawTrackRecord | None:
    """Parse one ``(segment ...)`` or ``(arc ...)`` node into a raw record."""
    if not isinstance(node, list) or not node:
        return None
    kind = node[0].value() if isinstance(node[0], sexpdata.Symbol) else None
    if kind not in ("segment", "arc"):
        return None
    net = _node_net_name(node)
    if net is None:
        return None
    layer = _node_layer(node)
    if layer is None:
        return None
    start = _node_xy_pair(node, "start")
    end = _node_xy_pair(node, "end")
    if start is None or end is None:
        return None
    if kind == "segment":
        return _RawTrackRecord(
            index=index,
            kind="segment",
            net=net,
            layer=layer,
            start=start,
            end=end,
            mid=None,
            width=_raw_node_width(node),
        )
    mid = _node_xy_pair(node, "mid")
    if mid is None:
        return None
    center: tuple[float, float] | None = None
    radius = 0.0
    sweep = 0.0
    try:
        center = ArcSeg(start=start, mid=mid, end=end, radius=0.0).center()
        radius = math.hypot(start[0] - center[0], start[1] - center[1])
        if radius <= 1e-9:
            raise ValueError("zero radius")
        sweep = ArcSeg(start=start, mid=mid, end=end, radius=radius).total_sweep()
        if abs(sweep) <= 1e-12:
            raise ValueError("zero sweep")
    except (ValueError, ZeroDivisionError):
        center = None
        radius = 0.0
        sweep = 0.0
    return _RawTrackRecord(
        index=index,
        kind="arc",
        net=net,
        layer=layer,
        start=start,
        end=end,
        mid=mid,
        width=_raw_node_width(node),
        center=center,
        radius=radius,
        sweep=sweep,
    )


def _parse_track_records(
    data: list,
    copper_layers: Sequence[str],
) -> tuple[list[_RawTrackRecord], list[_RawViaRecord]]:
    """Parse raw segment/arc/via records needed for endpoint hit testing."""
    tracks: list[_RawTrackRecord] = []
    vias: list[_RawViaRecord] = []
    for index, node in enumerate(data):
        if not isinstance(node, list) or not node:
            continue
        kind = node[0].value() if isinstance(node[0], sexpdata.Symbol) else None
        if kind in ("segment", "arc"):
            record = _raw_track_from_node(index, node)
            if record is not None:
                tracks.append(record)
        elif kind == "via":
            net = _node_net_name(node)
            if net is None:
                continue
            at = _node_xy_pair(node, "at")
            size_sub = _find_sub(node, "size")
            if at is None or size_sub is None or len(size_sub) < 2:
                continue
            try:
                diameter = float(size_sub[1])
            except (TypeError, ValueError):
                continue
            if diameter <= 0:
                continue
            layers = _via_contact_layers(_raw_via_layers(node), copper_layers)
            if not layers:
                continue
            vias.append(
                _RawViaRecord(
                    index=index,
                    net=net,
                    x=at[0],
                    y=at[1],
                    diameter=diameter,
                    layers=layers,
                )
            )
    return tracks, vias


def _segment_projection(
    start: tuple[float, float],
    end: tuple[float, float],
    x: float,
    y: float,
) -> tuple[tuple[float, float], float, float]:
    """Closest point on a straight segment, its parameter and distance."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    denom = dx * dx + dy * dy
    if denom <= 1e-18:
        return start, 0.0, math.hypot(x - start[0], y - start[1])
    t = ((x - start[0]) * dx + (y - start[1]) * dy) / denom
    tc = min(1.0, max(0.0, t))
    q = (start[0] + tc * dx, start[1] + tc * dy)
    return q, tc, math.hypot(x - q[0], y - q[1])


def _arc_projection(
    rec: _RawTrackRecord,
    x: float,
    y: float,
) -> tuple[tuple[float, float], float, bool, float]:
    """Project a point onto an arc's true circular curve.

    Returns ``(closest point, centreline distance, interior, sweep delta)``.
    Degenerate arcs fall back to their chord.
    """
    if rec.center is None or rec.radius <= 0 or abs(rec.sweep) <= 1e-12:
        q, _t, dist = _segment_projection(rec.start, rec.end, x, y)
        interior = (
            math.hypot(q[0] - rec.start[0], q[1] - rec.start[1]) > _SPLIT_EPS_MM
            and math.hypot(q[0] - rec.end[0], q[1] - rec.end[1]) > _SPLIT_EPS_MM
        )
        return q, dist, interior, 0.0
    cx, cy = rec.center
    dx, dy = x - cx, y - cy
    if math.hypot(dx, dy) <= 1e-12:
        return rec.start, rec.radius, False, 0.0
    a0 = math.atan2(rec.start[1] - cy, rec.start[0] - cx)
    angle = math.atan2(dy, dx)
    tau = 2.0 * math.pi
    span = abs(rec.sweep)
    if rec.sweep >= 0:
        delta = (angle - a0) % tau
    else:
        delta = (a0 - angle) % tau
    if delta <= span + 1e-12:
        q = (
            cx + rec.radius * math.cos(angle),
            cy + rec.radius * math.sin(angle),
        )
        dist = abs(math.hypot(dx, dy) - rec.radius)
        interior = (
            math.hypot(q[0] - rec.start[0], q[1] - rec.start[1]) > _SPLIT_EPS_MM
            and math.hypot(q[0] - rec.end[0], q[1] - rec.end[1]) > _SPLIT_EPS_MM
        )
        return q, dist, interior, delta
    ds = math.hypot(x - rec.start[0], y - rec.start[1])
    de = math.hypot(x - rec.end[0], y - rec.end[1])
    q = rec.start if ds <= de else rec.end
    return q, min(ds, de), False, 0.0


def _declared_board_nets(data: list) -> set[str]:
    """Net names declared by top-level ``(net ...)`` table nodes."""
    out: set[str] = set()
    for node in data:
        if not isinstance(node, list) or not node:
            continue
        tag = node[0].value() if isinstance(node[0], sexpdata.Symbol) else node[0]
        if tag != "net":
            continue
        if len(node) >= 3 and isinstance(node[2], str):
            out.add(_sym(node[2]))
        elif len(node) >= 2 and isinstance(node[1], str):
            out.add(_sym(node[1]))
    return out


def _point_on_copper_of_layer(
    geom: Any,
    tracks: Sequence[_RawTrackRecord],
    vias: Sequence[_RawViaRecord],
    net: str,
    layer: str,
    x: float,
    y: float,
) -> bool:
    """True when the point lies within tolerance of net copper on one layer."""
    point = Point(x, y)
    for pad in geom.pads.get(net, ()):
        if layer not in pad.layers:
            continue
        copper = _pad_copper(pad)
        if copper is None or copper.is_empty:
            continue
        try:
            if float(copper.distance(point)) <= ENDPOINT_TOL_MM:
                return True
        except Exception:  # noqa: BLE001 - malformed custom pad geometry
            if pad.contains(x, y):
                return True
    for rec in tracks:
        if rec.net != net or rec.layer != layer:
            continue
        if rec.kind == "segment":
            _q, _tc, dist = _segment_projection(rec.start, rec.end, x, y)
        else:
            _q, dist, _interior, _delta = _arc_projection(rec, x, y)
        if dist <= rec.width / 2.0 + ENDPOINT_TOL_MM:
            return True
    for via in vias:
        if via.net != net or layer not in via.layers:
            continue
        if math.hypot(x - via.x, y - via.y) <= via.diameter / 2.0 + ENDPOINT_TOL_MM:
            return True
    return False


def _resolve_endpoint(
    geom: Any,
    tracks: Sequence[_RawTrackRecord],
    vias: Sequence[_RawViaRecord],
    net: str,
    x: float,
    y: float,
    layer: str,
    label: str,
) -> _EndpointResolution:
    """Validate one endpoint against the net's existing copper.

    Precedence: pad > via > existing same-net vertex > segment/arc interior.
    """
    if layer not in geom.copper_layers:
        raise _EndpointError(
            REASON_ENDPOINT_LAYER_MISMATCH,
            f"{label} layer {layer!r} is not a copper layer of the board; "
            f"copper layers are {geom.copper_layers}",
            label,
        )
    point = Point(x, y)

    # 1) Pad copper: inside keeps the requested anchor; within 0.01 mm
    #    outside snaps to the nearest point of the pad copper boundary.
    for pad in geom.pads.get(net, ()):
        if layer not in pad.layers:
            continue
        copper = _pad_copper(pad)
        if copper is None or copper.is_empty:
            continue
        try:
            distance = float(copper.distance(point))
        except Exception:  # noqa: BLE001 - malformed custom pad geometry
            if not pad.contains(x, y):
                continue
            anchor = (x, y)
        else:
            if distance > ENDPOINT_TOL_MM:
                continue
            if copper.covers(point):
                anchor = (x, y)
            else:
                nearest = nearest_points(point, copper)[1]
                anchor = (float(nearest.x), float(nearest.y))
        return _EndpointResolution(
            x=x,
            y=y,
            layer=layer,
            anchor=anchor,
            kind="pad",
            label=label,
            pad_id=(pad.ref, pad.number),
        )

    # 2) Via copper: snap the anchor to the via centre.
    best_via: tuple[tuple[float, float, float, int], _RawViaRecord] | None = None
    for via in vias:
        if via.net != net or layer not in via.layers:
            continue
        distance = math.hypot(x - via.x, y - via.y)
        if distance > via.diameter / 2.0 + ENDPOINT_TOL_MM:
            continue
        key = (distance, via.x, via.y, via.index)
        if best_via is None or key < best_via[0]:
            best_via = (key, via)
    if best_via is not None:
        via = best_via[1]
        return _EndpointResolution(
            x=x,
            y=y,
            layer=layer,
            anchor=(via.x, via.y),
            kind="via",
            label=label,
            via=via,
        )

    vertex_candidates: list[tuple[float, float, float, int, _RawTrackRecord]] = []
    interior_candidates: list[tuple[float, int, _RawTrackRecord, tuple[float, float]]] = []
    off_centreline: list[tuple[float, str, int, _RawTrackRecord]] = []
    for rec in tracks:
        if rec.net != net or rec.layer != layer:
            continue
        for vx, vy in (rec.start, rec.end):
            distance = math.hypot(x - vx, y - vy)
            if distance <= ENDPOINT_TOL_MM:
                vertex_candidates.append((distance, vx, vy, rec.index, rec))
        if rec.kind == "segment":
            q, _tc, distance = _segment_projection(rec.start, rec.end, x, y)
            if distance <= rec.width / 2.0 + ENDPOINT_TOL_MM:
                if distance <= ENDPOINT_TOL_MM:
                    d_start = math.hypot(q[0] - rec.start[0], q[1] - rec.start[1])
                    d_end = math.hypot(q[0] - rec.end[0], q[1] - rec.end[1])
                    if d_start > _SPLIT_EPS_MM and d_end > _SPLIT_EPS_MM:
                        interior_candidates.append((distance, rec.index, rec, q))
                else:
                    off_centreline.append((distance, rec.kind, rec.index, rec))
            continue
        if rec.center is None or rec.radius <= 0 or abs(rec.sweep) <= 1e-12:
            q, distance, interior, _delta = _arc_projection(rec, x, y)
            if distance <= rec.width / 2.0 + ENDPOINT_TOL_MM:
                if distance <= ENDPOINT_TOL_MM and interior:
                    raise _EndpointError(
                        REASON_UNSPLITTABLE_ARC,
                        f"cannot split arc for {label} point ({x:.4f}, {y:.4f}) on "
                        f"net {net!r} layer {layer!r}: degenerate arc geometry",
                        label,
                    )
                if distance > ENDPOINT_TOL_MM:
                    off_centreline.append((distance, rec.kind, rec.index, rec))
            continue
        q, distance, interior, _delta = _arc_projection(rec, x, y)
        if distance <= rec.width / 2.0 + ENDPOINT_TOL_MM:
            if distance <= ENDPOINT_TOL_MM and interior:
                interior_candidates.append((distance, rec.index, rec, q))
            elif distance > ENDPOINT_TOL_MM:
                off_centreline.append((distance, rec.kind, rec.index, rec))

    # 3) Existing same-net vertex within 0.01 mm: nearest, lexicographic tie-break.
    if vertex_candidates:
        _distance, vx, vy, _index, rec = min(vertex_candidates)
        return _EndpointResolution(
            x=x,
            y=y,
            layer=layer,
            anchor=(vx, vy),
            kind="vertex",
            label=label,
            track=rec,
        )

    # 4) Interior of a segment/arc centreline (internal split planned).
    if interior_candidates:
        _distance, _index, rec, q = min(
            interior_candidates, key=lambda item: (item[0], item[2].index)
        )
        return _EndpointResolution(
            x=x,
            y=y,
            layer=layer,
            anchor=q,
            kind=rec.kind,
            label=label,
            track=rec,
        )

    # 5) On track/arc copper but off its centreline: cannot attach at a vertex
    #    without moving more than the tolerance.
    if off_centreline:
        distance, kind, _index, _rec = min(off_centreline)
        raise _EndpointError(
            REASON_ENDPOINT_OFF_CENTRELINE,
            f"{label} point ({x:.4f}, {y:.4f}) is on existing {kind} copper of "
            f"net {net!r} on layer {layer!r} but {distance:.4f} mm from its "
            f"centreline (tolerance {ENDPOINT_TOL_MM} mm); place the endpoint on "
            "the centreline, on a pad, on a via or at an existing vertex",
            label,
        )

    for other in geom.copper_layers:
        if other == layer:
            continue
        if _point_on_copper_of_layer(geom, tracks, vias, net, other, x, y):
            raise _EndpointError(
                REASON_ENDPOINT_LAYER_MISMATCH,
                f"{label} point ({x:.4f}, {y:.4f}) lies on net {net!r} copper on "
                f"layer {other!r}, not on {layer!r}",
                label,
            )
    raise _EndpointError(
        REASON_ENDPOINT_NOT_ON_COPPER,
        f"{label} point ({x:.4f}, {y:.4f}) is not on existing copper of net "
        f"{net!r} on layer {layer!r} (tolerance {ENDPOINT_TOL_MM} mm)",
        label,
    )


def _point_close(a: tuple[float, float], b: tuple[float, float], eps: float = 1e-6) -> bool:
    return abs(a[0] - b[0]) <= eps and abs(a[1] - b[1]) <= eps


def _match_track_node_index(
    data: list,
    kind: str,
    net: str,
    layer: str,
    width: float,
    start: tuple[float, float],
    end: tuple[float, float],
    mid: tuple[float, float] | None,
) -> int | None:
    """First document-order node matching kind/net/layer/width/endpoints."""
    for index, node in enumerate(data):
        if not isinstance(node, list) or not node:
            continue
        tag = node[0].value() if isinstance(node[0], sexpdata.Symbol) else None
        if tag != kind:
            continue
        if _node_net_name(node) != net or _node_layer(node) != layer:
            continue
        if abs(_raw_node_width(node) - width) > 1e-6:
            continue
        node_start = _node_xy_pair(node, "start")
        node_end = _node_xy_pair(node, "end")
        if node_start is None or node_end is None:
            continue
        if not _point_close(node_start, start) or not _point_close(node_end, end):
            continue
        if kind == "arc" and mid is not None:
            node_mid = _node_xy_pair(node, "mid")
            if node_mid is None or not _point_close(node_mid, mid):
                continue
        return index
    return None


def _find_covering_track_index(
    data: list,
    rec: _RawTrackRecord,
    point: tuple[float, float],
) -> int | None:
    """Current node of the same kind/net/layer/width covering *point*.

    Used when an earlier split replaced the original record, so the second
    endpoint splits the then-current half.
    """
    px, py = point
    best: tuple[tuple[float, int], int] | None = None
    for index, node in enumerate(data):
        current = _raw_track_from_node(index, node)
        if current is None:
            continue
        if (
            current.kind != rec.kind
            or current.net != rec.net
            or current.layer != rec.layer
            or abs(current.width - rec.width) > 1e-6
        ):
            continue
        if current.kind == "segment":
            q, _tc, distance = _segment_projection(current.start, current.end, px, py)
            interior = (
                math.hypot(q[0] - current.start[0], q[1] - current.start[1]) > _SPLIT_EPS_MM
                and math.hypot(q[0] - current.end[0], q[1] - current.end[1]) > _SPLIT_EPS_MM
            )
        else:
            _q, distance, interior, _delta = _arc_projection(current, px, py)
        if distance <= SPLIT_CENTRELINE_TOL_MM and interior:
            key = (distance, index)
            if best is None or key < best[0]:
                best = (key, index)
    return best[1] if best is not None else None


def _segment_dict(
    start: tuple[float, float],
    end: tuple[float, float],
    width: float,
    layer: str,
    net: str,
) -> dict[str, Any]:
    return {
        "x1": start[0],
        "y1": start[1],
        "x2": end[0],
        "y2": end[1],
        "width": width,
        "layer": layer,
        "net": net,
    }


def _arc_dict(
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
    width: float,
    layer: str,
    net: str,
) -> dict[str, Any]:
    return {
        "start": [start[0], start[1]],
        "mid": [mid[0], mid[1]],
        "end": [end[0], end[1]],
        "width": width,
        "layer": layer,
        "net": net,
    }


def _split_track_node_at(
    kind: str,
    net: str,
    layer: str,
    width: float,
    start: tuple[float, float],
    end: tuple[float, float],
    mid: tuple[float, float] | None,
    point: tuple[float, float],
    label: str,
) -> tuple[list, list, dict[str, Any]]:
    """Split one segment/arc record at *point* into two preserving pieces."""
    px, py = point
    if kind == "segment":
        dx, dy = end[0] - start[0], end[1] - start[1]
        length = math.hypot(dx, dy)
        if length <= _SPLIT_EPS_MM:
            raise _EndpointError(
                REASON_INVALID_ENDPOINT,
                f"cannot split zero-length segment for {label} point "
                f"({px:.4f}, {py:.4f}) on net {net!r} layer {layer!r}",
                label,
            )
        ux, uy = dx / length, dy / length
        along = (px - start[0]) * ux + (py - start[1]) * uy
        if along <= _SPLIT_EPS_MM or along >= length - _SPLIT_EPS_MM:
            raise _EndpointError(
                REASON_ENDPOINT_OFF_CENTRELINE,
                f"cannot split segment for {label} point ({px:.4f}, {py:.4f}) "
                f"on net {net!r} layer {layer!r}: projection is at an endpoint",
                label,
            )
        split = (start[0] + ux * along, start[1] + uy * along)
        if math.hypot(split[0] - px, split[1] - py) > ENDPOINT_TOL_MM + 1e-9:
            raise _EndpointError(
                REASON_ENDPOINT_OFF_CENTRELINE,
                f"cannot split segment for {label} point ({px:.4f}, {py:.4f}) "
                f"on net {net!r} layer {layer!r}: point is off the centreline",
                label,
            )
        len1 = math.hypot(split[0] - start[0], split[1] - start[1])
        len2 = math.hypot(end[0] - split[0], end[1] - split[1])
        if abs((len1 + len2) - length) > 1e-6:
            raise _EndpointError(
                REASON_INVALID_ENDPOINT,
                f"segment split for {label} point ({px:.4f}, {py:.4f}) on "
                f"net {net!r} layer {layer!r} did not preserve length",
                label,
            )
        first = _segment_to_sexp(
            OutputSegment(
                x1=start[0],
                y1=start[1],
                x2=split[0],
                y2=split[1],
                width=width,
                layer=layer,
                net=net,
            )
        )
        second = _segment_to_sexp(
            OutputSegment(
                x1=split[0],
                y1=split[1],
                x2=end[0],
                y2=end[1],
                width=width,
                layer=layer,
                net=net,
            )
        )
        report = {
            "kind": "segment",
            "point": [split[0], split[1]],
            "net": net,
            "layer": layer,
            "width": width,
            "original": _segment_dict(start, end, width, layer, net),
            "parts": [
                _segment_dict(start, split, width, layer, net),
                _segment_dict(split, end, width, layer, net),
            ],
        }
        return first, second, report

    # Arc split: keep the exact original circle and sweep direction.
    if mid is None:
        mid = start
    error_prefix = (
        f"cannot split arc for {label} point ({px:.4f}, {py:.4f}) on net {net!r} layer {layer!r}"
    )
    try:
        base = ArcSeg(start=start, mid=mid, end=end, radius=0.0)
        center = base.center()
        radius = math.hypot(start[0] - center[0], start[1] - center[1])
        if radius <= 1e-9:
            raise ValueError("zero radius")
        sweep = ArcSeg(start=start, mid=mid, end=end, radius=radius).total_sweep()
        if abs(sweep) <= 1e-12:
            raise ValueError("zero sweep")
    except (ValueError, ZeroDivisionError):
        raise _EndpointError(
            REASON_UNSPLITTABLE_ARC,
            f"{error_prefix}: degenerate arc geometry",
            label,
        ) from None
    cx, cy = center
    span = abs(sweep)
    sign = 1.0 if sweep > 0 else -1.0
    tau = 2.0 * math.pi
    a0 = math.atan2(start[1] - cy, start[0] - cx)
    angle = math.atan2(py - cy, px - cx)
    if sweep > 0:
        delta = (angle - a0) % tau
    else:
        delta = (a0 - angle) % tau
    delta_eps = _SPLIT_EPS_MM / max(radius, 1e-9)
    if delta <= delta_eps or delta >= span - delta_eps:
        raise _EndpointError(
            REASON_UNSPLITTABLE_ARC,
            f"{error_prefix}: split point is not inside the arc sweep",
            label,
        )
    split = (
        cx + radius * math.cos(a0 + sign * delta),
        cy + radius * math.sin(a0 + sign * delta),
    )
    radial_error = abs(math.hypot(px - cx, py - cy) - radius)
    if math.hypot(split[0] - px, split[1] - py) > ENDPOINT_TOL_MM + 1e-9:
        raise _EndpointError(
            REASON_ENDPOINT_OFF_CENTRELINE,
            f"{error_prefix}: point is {radial_error:.4f} mm from the arc centreline",
            label,
        )
    mid1_ang = a0 + sign * (delta / 2.0)
    mid2_ang = a0 + sign * ((delta + span) / 2.0)
    mid1 = (
        cx + radius * math.cos(mid1_ang),
        cy + radius * math.sin(mid1_ang),
    )
    mid2 = (
        cx + radius * math.cos(mid2_ang),
        cy + radius * math.sin(mid2_ang),
    )
    for s_pt, m_pt, e_pt, expected_span in (
        (start, mid1, split, delta),
        (split, mid2, end, span - delta),
    ):
        if abs(math.hypot(m_pt[0] - cx, m_pt[1] - cy) - radius) > 1e-6:
            raise _EndpointError(
                REASON_UNSPLITTABLE_ARC,
                f"{error_prefix}: split midpoint does not lie on the original circle",
                label,
            )
        try:
            check = ArcSeg(start=s_pt, mid=m_pt, end=e_pt, radius=0.0)
            cc = check.center()
            rr = math.hypot(s_pt[0] - cc[0], s_pt[1] - cc[1])
            ss = ArcSeg(start=s_pt, mid=m_pt, end=e_pt, radius=rr).total_sweep()
        except (ValueError, ZeroDivisionError):
            raise _EndpointError(
                REASON_UNSPLITTABLE_ARC,
                f"{error_prefix}: invalid split arc geometry",
                label,
            ) from None
        if abs(abs(ss) - expected_span) > 1e-6:
            raise _EndpointError(
                REASON_UNSPLITTABLE_ARC,
                f"{error_prefix}: split arc does not preserve its sweep",
                label,
            )
    original_length = arc_length_mm(start, mid, end)
    split_length = arc_length_mm(start, mid1, split) + arc_length_mm(split, mid2, end)
    if abs(split_length - original_length) > 1e-6:
        raise _EndpointError(
            REASON_UNSPLITTABLE_ARC,
            f"{error_prefix}: split does not preserve total arc length",
            label,
        )
    first = _arc_to_sexp(
        OutputArc(
            start=start,
            mid=mid1,
            end=split,
            width=width,
            layer=layer,
            net=net,
        )
    )
    second = _arc_to_sexp(
        OutputArc(
            start=split,
            mid=mid2,
            end=end,
            width=width,
            layer=layer,
            net=net,
        )
    )
    report = {
        "kind": "arc",
        "point": [split[0], split[1]],
        "net": net,
        "layer": layer,
        "width": width,
        "original": _arc_dict(start, mid, end, width, layer, net),
        "parts": [
            _arc_dict(start, mid1, split, width, layer, net),
            _arc_dict(split, mid2, end, width, layer, net),
        ],
    }
    return first, second, report


def _plan_endpoint_splits(
    data: list,
    start_res: _EndpointResolution,
    end_res: _EndpointResolution,
) -> tuple[list[_PlannedSplit], list[dict[str, Any]]]:
    """Plan internal splits in application order (start endpoint, then end)."""
    work = list(data)
    plans: list[_PlannedSplit] = []
    reports: list[dict[str, Any]] = []
    for resolution in (start_res, end_res):
        if resolution.kind not in ("segment", "arc") or resolution.track is None:
            continue
        rec = resolution.track
        if any(
            plan.kind == rec.kind
            and plan.net == rec.net
            and plan.layer == rec.layer
            and abs(plan.width - rec.width) <= 1e-6
            and _point_close(plan.start, rec.start)
            and _point_close(plan.end, rec.end)
            and _point_close(plan.point, resolution.anchor)
            for plan in plans
        ):
            # Both endpoints resolve to the same point of the same record
            # (only reachable as a redundant route): one split is enough.
            continue
        index = _match_track_node_index(
            work,
            rec.kind,
            rec.net,
            rec.layer,
            rec.width,
            rec.start,
            rec.end,
            rec.mid,
        )
        if index is None:
            index = _find_covering_track_index(work, rec, resolution.anchor)
        if index is None:
            raise _EndpointError(
                REASON_INVALID_ENDPOINT,
                f"cannot find the {rec.kind} record to split for "
                f"{resolution.label} point ({resolution.x:.4f}, "
                f"{resolution.y:.4f}) on net {rec.net!r} layer {rec.layer!r}",
                resolution.label,
            )
        current = _raw_track_from_node(index, work[index])
        if current is None:
            raise _EndpointError(
                REASON_INVALID_ENDPOINT,
                f"cannot parse the {rec.kind} record to split for "
                f"{resolution.label} point ({resolution.x:.4f}, "
                f"{resolution.y:.4f}) on net {rec.net!r} layer {rec.layer!r}",
                resolution.label,
            )
        first, second, report = _split_track_node_at(
            current.kind,
            current.net,
            current.layer,
            current.width,
            current.start,
            current.end,
            current.mid,
            resolution.anchor,
            resolution.label,
        )
        work[index] = first
        work.append(second)
        split_point = (report["point"][0], report["point"][1])
        resolution.anchor = split_point
        plans.append(
            _PlannedSplit(
                endpoint=resolution.label,
                kind=current.kind,
                net=current.net,
                layer=current.layer,
                width=current.width,
                start=current.start,
                end=current.end,
                mid=current.mid,
                point=split_point,
            )
        )
        reports.append(report)
    return plans, reports


def _apply_planned_splits(data: list, plans: Sequence[_PlannedSplit]) -> list[dict[str, Any]]:
    """Apply planned internal splits to *data* in order (in place).

    Each split replaces the matched record in place and appends the second
    half, preserving list order for every other node.  A record that cannot
    be found raises ``_EndpointError`` instead of writing broken copper.
    """
    reports: list[dict[str, Any]] = []
    for plan in plans:
        index = _match_track_node_index(
            data,
            plan.kind,
            plan.net,
            plan.layer,
            plan.width,
            plan.start,
            plan.end,
            plan.mid,
        )
        if index is None:
            raise _EndpointError(
                REASON_INVALID_ENDPOINT,
                f"cannot find the {plan.kind} record to split for "
                f"{plan.endpoint} point ({plan.point[0]:.4f}, "
                f"{plan.point[1]:.4f}) on net {plan.net!r} layer {plan.layer!r}",
                plan.endpoint,
            )
        first, second, report = _split_track_node_at(
            plan.kind,
            plan.net,
            plan.layer,
            plan.width,
            plan.start,
            plan.end,
            plan.mid,
            plan.point,
            plan.endpoint,
        )
        data[index] = first
        data.append(second)
        reports.append(report)
    return reports


def _prepare_route_points_sync(
    pcb_path: str,
    data: list,
    net: str,
    start_spec: tuple[float, float, str],
    end_spec: tuple[float, float, str],
) -> _PreparedRoutePoints:
    """Validate endpoints, plan splits and check connectivity on the board."""
    known = set(board_nets(pcb_path, data=data)) | _declared_board_nets(data)
    if net not in known:
        raise _EndpointError(
            REASON_UNKNOWN_NET,
            f"net {net!r} does not exist on this board",
            None,
        )
    geom = _build_geometry(pcb_path, data)
    tracks, vias = _parse_track_records(data, geom.copper_layers)
    start_res = _resolve_endpoint(
        geom,
        tracks,
        vias,
        net,
        start_spec[0],
        start_spec[1],
        start_spec[2],
        "start",
    )
    end_res = _resolve_endpoint(
        geom,
        tracks,
        vias,
        net,
        end_spec[0],
        end_spec[1],
        end_spec[2],
        "end",
    )
    split_plans, split_reports = _plan_endpoint_splits(data, start_res, end_res)
    connected = points_connected(
        pcb_path,
        net,
        start_res.anchor,
        end_res.anchor,
        start_layer=start_res.layer,
        end_layer=end_res.layer,
        data=data,
    )
    return _PreparedRoutePoints(
        start=start_res,
        end=end_res,
        connected=connected,
        split_plans=split_plans,
        split_reports=split_reports,
    )


def _endpoint_local_exemptions(
    net: str,
    resolutions: Sequence[_EndpointResolution],
    new_width: float,
) -> list[tuple[str, str, float, float, float]]:
    """Same-net contact exemptions for non-pad endpoint copper.

    Track/arc/vertex: a cap around the snapped anchor of radius
    ``max(new route width, endpoint copper width) + 0.01``.  Via: its copper
    disc.  Pad endpoints rely on their pad copper shape.
    """
    exemptions: list[tuple[str, str, float, float, float]] = []
    seen: set[tuple[str, str, float, float, float]] = set()
    for res in resolutions:
        entries: list[tuple[str, str, float, float, float]] = []
        if res.kind in ("segment", "arc", "vertex") and res.track is not None:
            radius = max(new_width, res.track.width) + ENDPOINT_TOL_MM
            if radius > 0:
                entries.append((net, res.layer, res.anchor[0], res.anchor[1], radius))
        elif res.kind == "via" and res.via is not None:
            radius = res.via.diameter / 2.0
            if radius > 0:
                for layer in sorted(res.via.layers):
                    entries.append((net, layer, res.via.x, res.via.y, radius))
        for entry in entries:
            if entry not in seen:
                seen.add(entry)
                exemptions.append(entry)
    return exemptions


def _endpoint_error_payload(exc: _EndpointError, net: str) -> dict[str, Any]:
    """Structured rejection for endpoint-validation errors."""
    payload: dict[str, Any] = {
        "error": exc.message,
        "reason": exc.reason,
        "net": net,
        "written": False,
        "backup_path": None,
    }
    if exc.endpoint is not None:
        payload["endpoint"] = exc.endpoint
    return payload


def _route_points_already_connected_payload(
    net: str,
    start_anchor: tuple[float, float],
    end_anchor: tuple[float, float],
) -> dict[str, Any]:
    """Structured rejection for endpoints already joined by existing copper."""
    return {
        "error": (
            f"net {net!r} endpoints ({start_anchor[0]:.4f}, {start_anchor[1]:.4f}) "
            f"and ({end_anchor[0]:.4f}, {end_anchor[1]:.4f}) already connected; "
            "pass allow_redundant=True to route anyway"
        ),
        "reason": REASON_ALREADY_CONNECTED,
        "net": net,
        "written": False,
        "backup_path": None,
    }


def _atomic_write_bytes(path: str, payload: bytes) -> None:
    """Atomically replace *path* with *payload* (no backup)."""

    def _write(tmp: str) -> None:
        with open(tmp, "wb") as fh:
            fh.write(payload)

    atomic_write_with(path, _write, create_backup=False)


def _preserve_recovery(payload: bytes, backup_name: str) -> tuple[str, str | None]:
    """Write *payload* to a free ``<backup>.recovered[.N]`` path.

    An existing recovery file is never replaced: the first free name is
    used and the caller is told when an older recovery was left in place.

    Returns:
        ``(path, note)`` where *note* is a sentence to append to the
        warning when a pre-existing recovery file was not reused.
    """
    base = backup_name + ".recovered"
    target = base
    suffix = 0
    while os.path.exists(target):
        suffix += 1
        target = f"{base}.{suffix}"
    _atomic_write_bytes(target, payload)
    if target == base:
        return target, None
    return target, f"the existing recovery file {base!r} was left in place"


def _commit_board_with_postcheck(
    pcb_path: str,
    data: list,
    identity: Any,
    validate: Callable[[], tuple[bool, str]],
) -> dict[str, Any]:
    """Final identity check, one save, then a caller-supplied post-write check.

    On a validation failure the exact pre-call board bytes are restored
    atomically.  A ``.bak`` that existed before the call is restored
    byte-for-byte; a ``.bak`` this call created is removed.  When the
    rollback of the board fails, the written board stays (the pre-call board
    survives only in the ``.bak`` that ``save_pcb`` wrote), the returned
    ``warning`` always names that file, and a pre-existing ``.bak`` is then
    not restored, because its bytes are the only copy of the pre-call
    board; the caller's older backup bytes are preserved next to it.

    A caller's backup is never silently lost or overwritten: it is written
    to ``<bak>.recovered``, or the first free ``<bak>.recovered.N``, and the
    returned ``warning`` names that path and says when an older recovery
    file was left in place.

    Returns:
        ``{"written", "backup_path", "error", "warning", "restored"}`` —
        ``written`` describes the board that remains on disk.
    """
    if _board_identity(pcb_path) != identity:
        return {
            "written": False,
            "backup_path": None,
            "error": "board changed during tuning; nothing written",
            "warning": None,
            "restored": False,
        }
    backup_name = pcb_path + ".bak"
    backup_existed = os.path.exists(backup_name)
    old_backup: bytes | None = None
    if backup_existed:
        try:
            with open(backup_name, "rb") as fh:
                old_backup = fh.read()
        except OSError:
            old_backup = None
    try:
        with open(pcb_path, "rb") as fh:
            original_bytes = fh.read()
    except OSError as exc:
        return {
            "written": False,
            "backup_path": None,
            "error": f"Failed to read PCB file: {exc}",
            "warning": None,
            "restored": False,
        }
    try:
        backup_path = save_pcb(pcb_path, data)
    except OSError as exc:
        return {
            "written": False,
            "backup_path": None,
            "error": f"Failed to write PCB file: {exc}",
            "warning": None,
            "restored": False,
        }
    try:
        ok, message = validate()
    except Exception as exc:  # noqa: BLE001 - never strand a written board
        ok, message = False, f"post-write validation raised: {exc}"
    if ok:
        return {
            "written": True,
            "backup_path": backup_path,
            "error": None,
            "warning": None,
            "restored": False,
        }

    try:
        _atomic_write_bytes(pcb_path, original_bytes)
    except OSError as exc:
        # The written board stays; the .bak save_pcb wrote is now the only
        # copy of the pre-call board.  A pre-existing .bak held the caller's
        # own backup before this call overwrote it, so preserve those bytes
        # too instead of dropping them with the failed restore.
        parts = [f"{message}; board could not be restored: {exc}"]
        if backup_path is not None:
            parts.append(f"{backup_path!r} now holds the pre-call board")
        if backup_existed:
            if old_backup is None:
                parts.append(
                    f"the pre-existing backup {backup_name!r} could not be read "
                    "before the write, so the caller's backup was lost"
                )
            else:
                try:
                    recovery, note = _preserve_recovery(old_backup, backup_name)
                except OSError as exc2:
                    parts.append(f"the caller's older backup could not be preserved ({exc2})")
                else:
                    parts.append(f"the caller's older backup was preserved at {recovery!r}")
                    if note is not None:
                        parts.append(note)
        return {
            "written": True,
            "backup_path": backup_path,
            "error": f"{message}; board could not be restored: {exc}",
            "warning": "; ".join(parts),
            "restored": False,
        }
    # A rolled-back call must leave a pre-existing backup untouched; a
    # backup this call created must not survive the rollback.
    warning: str | None = None
    if backup_existed:
        if old_backup is None:
            warning = (
                f"the pre-existing backup {backup_name!r} could not be read "
                "before the write, so its contents were not restored"
            )
        else:
            try:
                _atomic_write_bytes(backup_name, old_backup)
            except OSError as exc:
                try:
                    recovery, note = _preserve_recovery(old_backup, backup_name)
                except OSError as exc2:
                    warning = (
                        f"the pre-existing backup {backup_name!r} could not be "
                        f"restored ({exc}) and its bytes could not be preserved "
                        f"({exc2})"
                    )
                else:
                    warning = (
                        f"the pre-existing backup {backup_name!r} could not be "
                        f"restored ({exc}); its bytes were written to {recovery!r}"
                    )
                    if note is not None:
                        warning = f"{warning}; {note}"
    elif os.path.exists(backup_name):
        try:
            os.remove(backup_name)
        except OSError as exc:
            warning = f"the backup {backup_name!r} created by this call could not be removed: {exc}"
    return {
        "written": False,
        "backup_path": backup_name if backup_existed else None,
        "error": message,
        "warning": warning,
        "restored": True,
    }


async def _acquire_route_lock(lock: threading.Lock) -> None:
    """Wait for ``lock`` without blocking the event loop or swallowing cancellation.

    ``lock.acquire(blocking=False)`` never stalls the loop; the short
    ``asyncio.sleep`` between polls keeps other requests (and cancellation)
    flowing while the board is busy.  A cancellation lands in that sleep
    after a poll returned False, so no lock is held and the cancellation
    propagates; the caller's ``finally`` then releases nothing.
    """
    while not lock.acquire(blocking=False):
        # acquire() returned False: nothing is held.  If the cancellation
        # arrives at this await, propagate it.
        await asyncio.sleep(0.005)


# ---------------------------------------------------------------------------
# S-expression emission (board-format strings)
# ---------------------------------------------------------------------------


def _segment_to_sexp(seg: OutputSegment) -> list:
    """Build a (segment ...) node in the standard board format."""
    return [
        sexpdata.Symbol("segment"),
        [sexpdata.Symbol("start"), seg.x1, seg.y1],
        [sexpdata.Symbol("end"), seg.x2, seg.y2],
        [sexpdata.Symbol("width"), seg.width],
        [sexpdata.Symbol("layer"), seg.layer],
        [sexpdata.Symbol("net"), seg.net],
    ]


def _via_to_sexp(via: OutputVia) -> list:
    """Build a (via ...) node in the standard board format."""
    layers_node = [sexpdata.Symbol("layers"), via.layers[0], via.layers[1]]
    return [
        sexpdata.Symbol("via"),
        [sexpdata.Symbol("at"), via.x, via.y],
        [sexpdata.Symbol("size"), via.diameter],
        [sexpdata.Symbol("drill"), via.drill],
        layers_node,
        [sexpdata.Symbol("net"), via.net],
    ]


def _arc_to_sexp(arc: OutputArc) -> list:
    """Build a (arc ...) node in KiCad's 3-point track form."""
    return [
        sexpdata.Symbol("arc"),
        [sexpdata.Symbol("start"), arc.start[0], arc.start[1]],
        [sexpdata.Symbol("mid"), arc.mid[0], arc.mid[1]],
        [sexpdata.Symbol("end"), arc.end[0], arc.end[1]],
        [sexpdata.Symbol("width"), arc.width],
        [sexpdata.Symbol("layer"), arc.layer],
        [sexpdata.Symbol("net"), arc.net],
    ]


# Re-exported for callers that want to assemble multi-layer routes by hand.
__all__ = [
    "register_pcb_routing_tools",
    "connect_with_via",
]
