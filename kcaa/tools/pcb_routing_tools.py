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

Batch routing is split into agent-guided steps:

* ``pcb_route_plan`` is a read-only Stage A/B planner.  It builds the
  congestion map, decomposes each selected net into two-pin subnets and
  negotiates a coarse guide per subnet, returning a plan handle
  (``plan_id``) and an LLM-readable report with soft corridor intent,
  iteration control/trend, taxonomy-classified unroutable reasons and
  hotspot summaries.  Nothing is written.
* ``pcb_route_preflight`` is a read-only **per-entry** PNS dry run for
  selected plan subnets (feasibility, blocking class, gates and evidence,
  no writes).  It does not enforce execute-time Steiner branch-group
  partial-selection/mixed/skip refusals or branch-level atomic
  commit/postcheck parity; ``pcb_route_execute`` owns those rules.
* ``pcb_route_replan`` selectively recomputes remaining/failed subnet
  guides on the current board without writing copper or changing plan
  identity.
* ``pcb_route_execute`` runs Stage C only for a selected subset of a plan:
  each subnet's plan corridor (or a caller-supplied anchor override) is
  translated into the PNS waypoint chain and routed once.  Connected
  synthetic ``#steiner`` Steiner branch groups execute all-or-nothing:
  all group legs are routed sequentially on one in-memory working snapshot
  (earlier staged copper and shove displacements are visible to later
  legs, including via selection/validation), then staged together and
  committed in one save after a combined clearance/overlap audit and a
  branch-level postcheck (staged-leg coverage, copper island partition,
  all resolved plan pad/Steiner endpoints, layer-aware endpoint support,
  and dangling-endpoint rejection).  Complete shared-root Steiner groups
  are valid branch topology: sibling legs that share an initial trunk from
  the same synthetic root on the same net/layer (and, for track copper,
  matching width) have that shared-prefix copper and identical same-net
  vias along the trimmed prefix deduplicated and written once, while
  residual positive-length collinear same-net track/arc overlaps, duplicate
  identical same-net vias, and foreign-net clearance collisions still reject
  the branch atomically; zero-length point contacts (crossings/T-junctions)
  are outside this overlap audit.  Successful subnets are written
  atomically after an automatic pre-execute checkpoint; failures,
  corridor exits and via violations are returned as structured per-subnet
  evidence for the agent to review and repair.

There is no automatic DRC loop or internal re-negotiation/retry: planning,
preflight, review, execution, selective replan and independent DRC review
are separate agent steps.
The Stage A/B/C batch orchestration is kept as an internal helper
(``run_pcb_route_batch``) for evaluation glue, not as an MCP tool.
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
from typing import Annotated, Any
import uuid

from fastmcp import Context, FastMCP
from fastmcp.utilities.types import Image
from pydantic import Field, StrictBool
import sexpdata
from shapely.geometry import LineString, Point, box
from shapely.ops import nearest_points, unary_union

from kcaa.router.congestion import _copper_layers, _positive_float, build_congestion_map
from kcaa.router.global_route import (
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_STAGNATION_PATIENCE,
    PadResolutionError,
    _collect_pads,
    _non_negative_float,
    _pitch_mm,
    _positive_int,
    assign_subnets,
    guide_to_waypoints,
)
from kcaa.router.length import (
    CopperSegment,
    _build_geometry,
    _pad_copper,
    _point_arc_distance,
    _point_segment_distance,
    _pour_shapes,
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
    _resolve_layers,
    auto_route_pair,
    connect_with_via,
    resolve_route_edge_clearance_mm,
)
from kcaa.router.via_check import ProposedVia, check_vias
from kcaa.router.world_model import (
    TRACK_COPPER_QUAD_SEGS,
    _segment_copper_shape,
    build_world_model,
)
from kcaa.tools.pcb_length_tools import _resolve_pairs
from kcaa.tools.render_board_tools import _validate_region, estimate_image_token_cost
from kcaa.tools.render_route_state import render_route_attempt
from kcaa.utils import checkpoint_manager as _checkpoint_manager
from kcaa.utils.atomic_io import atomic_write_with
from kcaa.utils.board_format import (
    board_net_coverage,
    detect_board_format,
    format_issue_payload,
    has_unresolvable_net_refs,
    load_supported_pcb,
    net_coverage_issue,
    read_board_format_issue,
)
from kcaa.utils.board_locks import route_lock_for
from kcaa.utils.cancellation import CancelToken, RouteCancelled, check_cancel
from kcaa.utils.config import (
    model_supports_vision,
    render_route_png_enabled,
    route_frame_budget,
)
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

log = logging.getLogger(__name__)

_ORIGINAL_SAVE_CHECKPOINT = _checkpoint_manager.save_checkpoint
# Module-level alias kept for callers/tests that intercept the checkpoint hook.
save_checkpoint = _ORIGINAL_SAVE_CHECKPOINT


def _call_save_checkpoint(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Call the active checkpoint hook, honoring either patch point."""
    if save_checkpoint is not _ORIGINAL_SAVE_CHECKPOINT:
        return save_checkpoint(*args, **kwargs)
    return _checkpoint_manager.save_checkpoint(*args, **kwargs)


def _discard_checkpoint_file(checkpoint_meta: dict[str, Any]) -> None:
    """Best-effort removal of a just-created checkpoint that cannot be used."""
    path = checkpoint_meta.get("checkpoint_path")
    if isinstance(path, str) and path:
        try:
            os.unlink(path)
        except OSError:
            pass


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
# Route options, internal batch job, and shared Stage C helpers
# ---------------------------------------------------------------------------


_STAGE_A_OPTION_KEYS = frozenset(
    {
        "pitch_mm",
        "track_width_mm",
        "clearance_mm",
        "via_diameter_mm",
    }
)
_REPLAN_OPTION_KEYS = frozenset(
    {
        "via_penalty_mm",
        "history_growth",
        "max_iterations",
        "stagnation_patience",
        "pres_fac_init",
        "pres_fac_mult",
        "pres_fac_cap",
        "edge_clearance_mm",
    }
)
_ROUTE_OPTION_KEYS = _STAGE_A_OPTION_KEYS | _REPLAN_OPTION_KEYS


def _stage_b_options(options: dict[str, Any]) -> dict[str, Any]:
    """Stage-A/B knobs only; Stage-C-only keys are stripped before assignment."""
    return {key: value for key, value in options.items() if key != "edge_clearance_mm"}


# The internal batch helper keeps the historical bounded Stage-C corridor
# re-assignment; the public pcb_route_execute tool never retries.
_INTERNAL_GUIDE_RETRY_LIMIT = 2

# Public execute treats the plan corridor as a soft tube: local PNS detours
# may leave the exact region cells by up to this many grid pitches, while a
# whole-board shortcut is still reported as a corridor violation.
_SOFT_CORRIDOR_MARGIN_PITCHES = 1.0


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
    error_reason: str | None = None
    error_details: dict[str, Any] | None = None
    created_at: float = field(default_factory=time.time)
    final_identity: tuple[int, str] | None = None


class _GlobalRouteConflict(RuntimeError):
    """The board changed underneath the write; do not roll back over it."""


def _validate_route_options(options: dict | None) -> dict[str, Any]:
    """Validate the board-stable route options, returning normalised values."""
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise ValueError("options must be a dict")
    unknown = sorted(set(options) - _ROUTE_OPTION_KEYS)
    if unknown:
        names = ", ".join(repr(key) for key in unknown)
        raise ValueError(f"unknown route option key(s): {names}")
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
    if "stagnation_patience" in options:
        validated["stagnation_patience"] = _positive_int(
            options["stagnation_patience"], "stagnation_patience"
        )
    if "pres_fac_init" in options:
        validated["pres_fac_init"] = _non_negative_float(options["pres_fac_init"], "pres_fac_init")
    if "pres_fac_mult" in options:
        value = _non_negative_float(options["pres_fac_mult"], "pres_fac_mult")
        if value < 1.0:
            raise ValueError(f"pres_fac_mult must be >= 1.0, got {value!r}")
        validated["pres_fac_mult"] = value
    if "pres_fac_cap" in options:
        validated["pres_fac_cap"] = _non_negative_float(options["pres_fac_cap"], "pres_fac_cap")
    if "edge_clearance_mm" in options:
        validated["edge_clearance_mm"] = _non_negative_float(
            options["edge_clearance_mm"], "edge_clearance_mm"
        )
    return validated


def _batch_route_status_payload(job: _GlobalRouteJob) -> dict[str, Any]:
    """Terminal status dict of the internal batch route helper."""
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
        if job.error_reason:
            payload["reason"] = job.error_reason
        if job.error_details:
            for key, value in job.error_details.items():
                payload.setdefault(key, value)
    return payload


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
    pad-lookup path.  Malformed coordinates return ``None`` instead of
    raising an index error from a truncated pair.
    """
    if not isinstance(entry, dict):
        return None
    xy = entry.get("xy")
    if not isinstance(xy, (list, tuple)) or len(xy) < 2:
        return None
    try:
        return float(xy[0]), float(xy[1])
    except (TypeError, ValueError, OverflowError):
        return None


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
        clearance=float(job.options["clearance_mm"]),
        edge_clearance=(
            float(job.options["edge_clearance_mm"]) if "edge_clearance_mm" in job.options else None
        ),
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

    Only leg-index, via-site and via-transition (``via_pairs``) messages are
    reclassified as corridor failures; every other ``RouteFailure`` remains
    ``route-failure`` in the caller.  The original router message is
    preserved in the reason.
    """
    message = str(exc)
    detail = exc.detail if isinstance(exc.detail, dict) else None
    if detail is not None and detail.get("failure_kind"):
        return [], str(detail["failure_kind"])
    via_transition = re.search(r"via anchor at\s*\(([-0-9.]+)\s*,\s*([-0-9.]+)\)", message)
    if via_transition is not None and "not in via_pairs" in message:
        return [
            (float(via_transition.group(1)), float(via_transition.group(2)))
        ], "via-transition failure"
    if "via_pairs" in message and (
        "through via_pairs" in message or "anchor chain ends on layer" in message
    ):
        return [], "via-transition failure"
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
        **_stage_b_options(assign_options),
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
    *,
    margin_mm: float | None = None,
) -> tuple[float, float] | None:
    """Return a routed centreline point outside the guide's region cells.

    Dense waypoint anchors pin the interior regions.  This safety net also
    checks the pad-to-first-anchor and last-anchor-to-pad legs (and a
    two-node guide with no anchors).  By default cells are buffered by
    ``pitch / 4`` on each side -- the same tolerance dense waypoint anchors
    use -- to allow normal 45-degree corner rounding.  Public soft-corridor
    execution passes a wider ``margin_mm`` (one grid pitch) so local PNS
    detours around obstacles are accepted while a route that abandons the
    corridor is still reported.  This is a geometric centreline audit, not a
    DRC-verified clearance result.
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
    margin = pitch * 0.25 if margin_mm is None else float(margin_mm)
    polygons = {layer: unary_union(boxes).buffer(margin) for layer, boxes in cells.items()}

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

    job.phase = "refine"
    job.subnets_total = total
    job.subnets_done = finalized
    job.per_subnet = [dict(record) for record in records]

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
                effective_edge = resolve_route_edge_clearance_mm(
                    pcb_path, job.options.get("edge_clearance_mm")
                )
                violations = (
                    check_vias(
                        pcb_path,
                        proposed,
                        edge_clearance_mm=effective_edge,
                        cancel=cancel,
                    )
                    if proposed
                    else []
                )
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
            job.per_subnet = [dict(item) for item in records]
            job.subnets_done = finalized
            job.subnets_total = total

        check_cancel(cancel, "global-route-refine")
        result = dict(assignment)
        result["subnets"] = successful
        result["unrouted"] = failed
        result["all_routed"] = not failed
        result["history"] = history
        job.final_identity = expected_identity
        job.per_subnet = [dict(item) for item in records]
        job.subnets_done = finalized
        job.subnets_total = total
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


def _run_global_route_job(job: _GlobalRouteJob) -> None:
    """Internal worker: run Stage A/B (and optionally C) under the board lock."""
    board_lock = route_lock_for(job.pcb_path)
    cancel = job.cancel

    # Acquire the per-board lock without blocking cancellation.
    while not board_lock.acquire(blocking=False):
        if cancel.is_set():
            job.state = "cancelled"
            job.cancel_requested = True
            return
        time.sleep(0.005)

    try:
        if cancel.is_set():
            job.state = "cancelled"
            job.cancel_requested = True
            return
        job.state = "running"
        job.phase = "map"

        try:
            tree, issue = load_supported_pcb(job.pcb_path)
        except (OSError, ValueError) as exc:
            job.state = "failed"
            job.error = f"Cannot read PCB: {exc}"
            return
        if issue is not None:
            _fail_route_job_for_issue(job, issue)
            return
        pre_job_identity = _board_identity(job.pcb_path)
        if pre_job_identity is None:
            raise RuntimeError("could not fingerprint the board at the assignment read")
        coverage_issue = _route_coverage_issue(tree)
        if coverage_issue is not None:
            _fail_route_job_for_issue(job, coverage_issue)
            return

        map_options = {
            key: job.options[key]
            for key in ("pitch_mm", "track_width_mm", "clearance_mm")
            if key in job.options
        }
        map_payload = build_congestion_map(job.pcb_path, data=tree, cancel=cancel, **map_options)

        check_cancel(cancel, "batch-route-job")

        def _progress(update: dict[str, Any]) -> None:
            if int(update["iteration"]) == -1:
                job.phase = "assign"
            job.iteration = max(0, int(update["iteration"]) + 1)
            job.total_overflow = float(update["total_overflow"])
            job.subnets_done = int(update["subnets_done"])
            job.subnets_total = int(update["subnets_total"])

        job.phase = "assign"
        result = assign_subnets(
            job.pcb_path,
            nets=job.nets,
            data=tree,
            cancel=cancel,
            congestion_map=map_payload,
            progress=_progress,
            avoid_region_conflicts=True,
            **_stage_b_options(job.options),
        )

        if job.dry_run:
            per_subnet = [{**entry, "status": "routed"} for entry in result.get("subnets", [])] + [
                {**entry, "status": "unrouted"} for entry in result.get("unrouted", [])
            ]
            subnets_done = len(result.get("subnets", []))
            subnets_total = len(per_subnet)
        else:
            result, per_subnet = _refine_global_route(
                job,
                pre_job_tree=tree,
                pre_job_identity=pre_job_identity,
                map_payload=map_payload,
                assignment=result,
                guide_retry_limit=_INTERNAL_GUIDE_RETRY_LIMIT,
                assign_options=dict(job.options),
                cancel=cancel,
            )
            subnets_done = len(per_subnet)
            subnets_total = len(per_subnet)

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
        job.state = "cancelled"
        job.cancel_requested = True
    except Exception as exc:  # noqa: BLE001 - job failures are reported, not raised
        log.exception("batch route job failed")
        job.state = "failed"
        job.error = str(exc)
    finally:
        board_lock.release()


async def run_pcb_route_batch(
    pcb_path: str,
    *,
    nets: list[str] | None = None,
    dry_run: bool = False,
    options: dict | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Internal Stage A/B/C batch helper for evaluation glue.

    Not registered as an MCP tool.  It preserves the retired background
    global-route job's terminal status-dict shape (``state``, ``phase``,
    ``iteration``, ``total_overflow``, ``subnets_done`` /
    ``subnets_total``, ``per_subnet``, ``result`` / ``error``) so the
    placement-truth record pipeline keeps its routing fields unchanged.
    Stage B uses the same region-conflict negotiation as
    ``pcb_route_plan``.  ``timeout_s`` cancels the worker and returns
    ``state="timeout"`` with the progress snapshot.
    """
    try:
        validated = _validate_route_options(options)
    except ValueError as exc:
        return {
            "job_id": uuid.uuid4().hex,
            "state": "failed",
            "phase": "map",
            "iteration": 0,
            "total_overflow": 0.0,
            "subnets_done": 0,
            "subnets_total": 0,
            "cancel_requested": False,
            "dry_run": dry_run,
            "pcb_path": pcb_path,
            "net_selection": "all_multi_pad_nets" if nets is None else "explicit",
            "per_subnet": [],
            "error": str(exc),
        }
    job = _GlobalRouteJob(
        job_id=uuid.uuid4().hex,
        pcb_path=pcb_path,
        nets=nets,
        dry_run=dry_run,
        options=validated,
        net_selection="all_multi_pad_nets" if nets is None else "explicit",
    )
    future = asyncio.ensure_future(_to_thread(_run_global_route_job, job))
    try:
        if timeout_s is None:
            await asyncio.shield(future)
        else:
            await asyncio.wait_for(asyncio.shield(future), timeout=timeout_s)
    except TimeoutError:
        job.cancel_requested = True
        job.cancel.cancel()
        try:
            await future
        except Exception:  # noqa: BLE001 - timeout reporting must not mask the timeout
            pass  # nosec B110 -- timeout reporting must not mask the timeout
        payload = _batch_route_status_payload(job)
        payload["state"] = "timeout"
        payload["error"] = f"global routing timed out after {timeout_s:g}s"
        return payload
    except asyncio.CancelledError:
        job.cancel_requested = True
        job.cancel.cancel()
        raise
    return _batch_route_status_payload(job)


# ---------------------------------------------------------------------------
# Coarse route plan (Stage A/B) and agent-guided detail execution (Stage C)
# ---------------------------------------------------------------------------

_ROUTE_PLANS: dict[str, _RoutePlan] = {}
_ROUTE_PLANS_LOCK = threading.Lock()
_ROUTE_PLAN_TTL_SECONDS = 3600.0
_ROUTE_PLAN_LIMIT = 32


@dataclass
class _RoutePlan:
    plan_id: str
    pcb_path: str
    identity: tuple[int, str]
    options: dict[str, Any]
    nets: list[str] | None
    net_selection: str
    assignment: dict[str, Any]
    map_payload: dict[str, Any]
    entries: list[dict[str, Any]]
    edge_clearance_mm: float = 0.5
    created_at: float = field(default_factory=time.time)
    executed: set[str] = field(default_factory=set)


def _canonical_board_path(path: str) -> str:
    return os.path.realpath(os.path.abspath(path))


def _prune_route_plans(now: float | None = None) -> None:
    current_time = time.time() if now is None else now
    with _ROUTE_PLANS_LOCK:
        for plan_id, plan in list(_ROUTE_PLANS.items()):
            if current_time - plan.created_at > _ROUTE_PLAN_TTL_SECONDS:
                _ROUTE_PLANS.pop(plan_id, None)
        while len(_ROUTE_PLANS) > _ROUTE_PLAN_LIMIT:
            oldest = min(_ROUTE_PLANS.items(), key=lambda item: item[1].created_at)[0]
            _ROUTE_PLANS.pop(oldest, None)


def _live_route_plan(plan_id: str, now: float | None = None) -> _RoutePlan | None:
    """Return a non-expired plan without mutating the registry."""
    current_time = time.time() if now is None else now
    with _ROUTE_PLANS_LOCK:
        plan = _ROUTE_PLANS.get(plan_id)
    if plan is None:
        return None
    if current_time - plan.created_at > _ROUTE_PLAN_TTL_SECONDS:
        return None
    return plan


def _plan_subnet_id(entry: dict[str, Any]) -> str:
    from_entry = entry["from"]
    to_entry = entry["to"]
    return (
        f"{entry['net']}:{from_entry['ref']}.{from_entry['pad']}"
        f"->{to_entry['ref']}.{to_entry['pad']}"
    )


_MAX_PLAN_NUMERIC_ABS = 1e9


def _is_finite_plan_number(value: Any) -> bool:
    """Return True for a finite, usable non-bool number in a plan record."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(number) and abs(number) <= _MAX_PLAN_NUMERIC_ABS


def _endpoint_validation_issues(endpoint: Any, label: str) -> list[str]:
    """Return structural problems for one plan endpoint record."""
    if not isinstance(endpoint, dict):
        return [f"missing {label} endpoint"]
    issues: list[str] = []
    ref = endpoint.get("ref")
    if not isinstance(ref, str) or not ref:
        issues.append(f"{label} endpoint missing ref")
    if not isinstance(endpoint.get("pad"), str):
        issues.append(f"{label} endpoint missing pad")
    if "xy" in endpoint and endpoint.get("xy") is not None:
        xy = endpoint["xy"]
        if not isinstance(xy, (list, tuple)) or len(xy) < 2:
            issues.append(f"{label} endpoint xy must be a 2-element [x, y] pair")
        else:
            values = xy[:2]
            if not all(_is_finite_plan_number(value) for value in values):
                issues.append(f"{label} endpoint xy must be a finite [x, y] pair")
    return issues


def _plan_entry_validation_issues(entry: Any) -> list[str]:
    """Validate the entry fields used by preflight/execute lookup.

    Plan entries are internal registry records, but they are persisted for
    an hour and copied through replan/Steiner normalization.  Checking the
    fields before indexing prevents malformed entries from surfacing as a
    raw ``IndexError``/``KeyError`` or aborting a selected batch.
    """
    if not isinstance(entry, dict):
        return ["plan entry is not a dict"]
    issues: list[str] = []
    if not isinstance(entry.get("subnet_id"), str) or not entry.get("subnet_id"):
        issues.append("missing subnet_id")
    if not isinstance(entry.get("net"), str) or not entry.get("net"):
        issues.append("missing net")
    issues.extend(_endpoint_validation_issues(entry.get("from"), "from"))
    issues.extend(_endpoint_validation_issues(entry.get("to"), "to"))
    status = entry.get("status")
    if status not in ("planned", "unrouted"):
        issues.append(f"invalid status {status!r}")
    elif status == "planned":
        path = entry.get("path")
        if not isinstance(path, list) or not path:
            issues.append("planned entry missing path")
        else:
            for index, node in enumerate(path):
                if not isinstance(node, dict):
                    issues.append(f"path[{index}] is not a dict")
                    break
                layer = node.get("layer")
                if not isinstance(layer, str) or not layer:
                    issues.append(f"path[{index}] missing layer")
                    break
                invalid_key = next(
                    (key for key in ("col", "row") if not _is_finite_plan_number(node.get(key))),
                    None,
                )
                if invalid_key is not None:
                    issues.append(f"path[{index}] invalid {invalid_key}")
                    break
        vias = entry.get("vias")
        if not isinstance(vias, list):
            issues.append("planned entry missing vias list")
        else:
            for index, via in enumerate(vias):
                if not isinstance(via, dict):
                    issues.append(f"vias[{index}] is not a dict")
                    break
                invalid_key = next(
                    (key for key in ("col", "row") if not _is_finite_plan_number(via.get(key))),
                    None,
                )
                if invalid_key is not None:
                    issues.append(f"vias[{index}] invalid {invalid_key}")
                    break
        if not _is_finite_plan_number(entry.get("cost")):
            issues.append("planned entry invalid cost")
    return issues


class _PlanValidationError(ValueError):
    """Structured validation failure for route-plan entry lists."""

    def __init__(self, errors: list[dict[str, Any]], *, context: str) -> None:
        self.errors = errors
        self.reason = (
            "duplicate_subnet_id"
            if any(error.get("code") == "duplicate_subnet_id" for error in errors)
            else "invalid_plan_entry"
        )
        messages = "; ".join(str(error.get("message", "")) for error in errors)
        super().__init__(f"{context}: {messages}")


def _plan_duplicate_subnet_id_errors(entries: list[Any]) -> list[dict[str, Any]]:
    """Return structured duplicate-``subnet_id`` errors without dict collapse."""
    counts: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        subnet_id = entry.get("subnet_id")
        if isinstance(subnet_id, str) and subnet_id:
            counts[subnet_id] = counts.get(subnet_id, 0) + 1
    errors: list[dict[str, Any]] = []
    for subnet_id in sorted(counts):
        count = counts[subnet_id]
        if count <= 1:
            continue
        errors.append(
            {
                "code": "duplicate_subnet_id",
                "subnet_id": subnet_id,
                "count": count,
                "message": (
                    f"duplicate subnet_id {subnet_id!r} appears {count} times "
                    f"({count - 1} duplicate entry/entries); each plan entry must have a "
                    "unique subnet_id"
                ),
            }
        )
    return errors


def _plan_entry_list_errors(entries: list[Any]) -> list[dict[str, Any]]:
    """Validate a plan entry list and report structured issues in order."""
    errors: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        issues = _plan_entry_validation_issues(entry)
        if not issues:
            continue
        subnet_id = entry.get("subnet_id") if isinstance(entry, dict) else None
        label = subnet_id if isinstance(subnet_id, str) and subnet_id else f"entry[{index}]"
        errors.append(
            {
                "code": "invalid_plan_entry",
                "index": index,
                "subnet_id": subnet_id if isinstance(subnet_id, str) and subnet_id else None,
                "issues": issues,
                "message": f"{label}: {'; '.join(issues)}",
            }
        )
    errors.extend(_plan_duplicate_subnet_id_errors(entries))
    return errors


def _pad_resolution_error_payload(exc: PadResolutionError, *, context: str) -> dict[str, Any]:
    """Return a structured, actionable payload for a pad-resolution error."""
    payload: dict[str, Any] = {
        "success": False,
        "reason": exc.reason,
        "error": f"{exc}; {context}",
        "validation_errors": [{"code": exc.reason, "message": str(exc)}],
    }
    payload.update(exc.details)
    return payload


def _plan_validation_payload_fields(errors: list[dict[str, Any]]) -> dict[str, Any]:
    """JSON-safe structured fields describing plan validation issues."""
    duplicate_counts = {
        str(error["subnet_id"]): int(error["count"])
        for error in errors
        if error.get("code") == "duplicate_subnet_id" and isinstance(error.get("subnet_id"), str)
    }
    return {
        "validation_errors": errors,
        "duplicate_subnet_ids": sorted(duplicate_counts),
        "duplicate_subnet_id_counts": duplicate_counts,
        "duplicate_entry_count": sum(count - 1 for count in duplicate_counts.values()),
    }


def _plan_sort_key(entry: dict[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        str(entry["net"]),
        str(entry["from"]["ref"]),
        str(entry["from"]["pad"]),
        str(entry["to"]["ref"]),
        str(entry["to"]["pad"]),
    )


def _raw_assignment_entry_issues(entry: Any) -> list[str]:
    """Return structural issues needed before ``subnet_id``/sort derivation."""
    if not isinstance(entry, dict):
        return ["plan assignment entry is not a dict"]
    issues: list[str] = []
    if not isinstance(entry.get("net"), str) or not entry.get("net"):
        issues.append("missing net")
    issues.extend(_endpoint_validation_issues(entry.get("from"), "from"))
    issues.extend(_endpoint_validation_issues(entry.get("to"), "to"))
    return issues


def _plan_entries(assignment: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(assignment, dict):
        raise _PlanValidationError(
            [
                {
                    "code": "invalid_plan_entry",
                    "issues": ["assignment is not a dict"],
                    "message": "assignment is not a dict",
                }
            ],
            context="route plan assignment failed validation",
        )
    raw_errors: list[dict[str, Any]] = []
    for section in ("subnets", "unrouted"):
        raw_entries = assignment.get(section, []) or []
        if not isinstance(raw_entries, list):
            raw_errors.append(
                {
                    "code": "invalid_plan_entry",
                    "section": section,
                    "index": None,
                    "issues": ["assignment section must be a list"],
                    "message": f"{section} must be a list of plan entries",
                }
            )
            continue
        for index, entry in enumerate(raw_entries):
            issues = _raw_assignment_entry_issues(entry)
            if not issues:
                continue
            raw_errors.append(
                {
                    "code": "invalid_plan_entry",
                    "section": section,
                    "index": index,
                    "issues": issues,
                    "message": f"{section}[{index}]: {'; '.join(issues)}",
                }
            )
    if raw_errors:
        raise _PlanValidationError(
            raw_errors,
            context="route plan assignment contains malformed entry/entries",
        )
    entries: list[dict[str, Any]] = []
    for entry in assignment.get("subnets", []) or []:
        item = {**entry, "status": "planned"}
        item["subnet_id"] = _plan_subnet_id(item)
        entries.append(item)
    for entry in assignment.get("unrouted", []) or []:
        item = {**entry, "status": "unrouted"}
        item["subnet_id"] = _plan_subnet_id(item)
        entries.append(item)
    entries.sort(key=_plan_sort_key)
    duplicate_errors = _plan_duplicate_subnet_id_errors(entries)
    if duplicate_errors:
        raise _PlanValidationError(
            duplicate_errors,
            context="route plan contains duplicate subnet_id entries",
        )
    return entries


def _synthetic_endpoint_xy(endpoint: Any) -> tuple[float, float] | None:
    """Return a synthetic Steiner endpoint coordinate when present."""
    if not isinstance(endpoint, dict) or str(endpoint.get("ref")) != "#steiner":
        return None
    xy = endpoint.get("xy")
    if not isinstance(xy, (list, tuple)) or len(xy) < 2:
        return None
    try:
        x = float(xy[0])
        y = float(xy[1])
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(x) or not math.isfinite(y):
        return None
    return (x, y)


def _plan_steiner_groups(entries: list[dict[str, Any]]) -> list[list[str]]:
    """Group plan subnet ids by connected synthetic Steiner branch points."""
    parent: dict[tuple[str, float, float], tuple[str, float, float]] = {}
    incident: dict[tuple[str, float, float], list[str]] = {}

    def find(point: tuple[str, float, float]) -> tuple[str, float, float]:
        while parent[point] != point:
            parent[point] = parent[parent[point]]
            point = parent[point]
        return point

    def union(left: tuple[str, float, float], right: tuple[str, float, float]) -> None:
        root_left = find(left)
        root_right = find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        net = str(entry.get("net", ""))
        try:
            subnet_id = str(entry.get("subnet_id") or _plan_subnet_id(entry))
        except (KeyError, TypeError):
            continue
        synthetic: list[tuple[str, float, float]] = []
        for endpoint_key in ("from", "to"):
            xy = _synthetic_endpoint_xy(entry.get(endpoint_key))
            if xy is not None:
                synthetic.append((net, round(xy[0], 6), round(xy[1], 6)))
        if not synthetic:
            continue
        for point in synthetic:
            parent.setdefault(point, point)
            incident.setdefault(point, []).append(subnet_id)
        if len(synthetic) == 2:
            union(synthetic[0], synthetic[1])

    grouped: dict[tuple[str, float, float], set[str]] = {}
    for point, subnet_ids in incident.items():
        grouped.setdefault(find(point), set()).update(subnet_ids)
    ordered = [sorted(subnet_ids) for subnet_ids in grouped.values()]
    ordered.sort()
    return ordered


def _entry_steiner_complete(entry: dict[str, Any]) -> bool:
    return (
        entry.get("status") == "planned"
        and bool(entry.get("path"))
        and not bool(entry.get("withheld"))
    )


def _steiner_group_complete(entries_by_id: dict[str, dict[str, Any]], group_ids: list[str]) -> bool:
    return all(
        sid in entries_by_id and _entry_steiner_complete(entries_by_id[sid]) for sid in group_ids
    )


def _steiner_group_incomplete_reason(
    entries_by_id: dict[str, dict[str, Any]], group_ids: list[str]
) -> str:
    """Return the #545 group reason for an incomplete Steiner branch."""
    for sid in group_ids:
        entry = entries_by_id.get(sid) or {}
        if str(entry.get("reason_code", "")) == "steiner_branch_incomplete" and entry.get("reason"):
            return str(entry["reason"])

    points: set[tuple[float, float]] = set()
    for sid in group_ids:
        entry = entries_by_id.get(sid) or {}
        for endpoint_key in ("from", "to"):
            xy = _synthetic_endpoint_xy(entry.get(endpoint_key))
            if xy is not None:
                points.add((round(xy[0], 6), round(xy[1], 6)))
    point_list = sorted(points)
    branch_text = ", ".join(f"({x:g}, {y:g})" for x, y in point_list) if point_list else "unknown"
    missing = [
        sid
        for sid in group_ids
        if sid not in entries_by_id or not _entry_steiner_complete(entries_by_id[sid])
    ]
    details: list[str] = []
    for sid in missing:
        entry = entries_by_id.get(sid) or {}
        from_entry = entry.get("from")
        to_entry = entry.get("to")
        from_xy = _synthetic_endpoint_xy(from_entry)
        to_xy = _synthetic_endpoint_xy(to_entry)
        if from_xy is not None and to_xy is not None:
            peer = f"branch ({to_xy[0]:g}, {to_xy[1]:g})"
        elif from_xy is not None and isinstance(to_entry, dict):
            peer = f"{to_entry.get('ref')}.{to_entry.get('pad')}"
        elif isinstance(from_entry, dict):
            peer = f"{from_entry.get('ref')}.{from_entry.get('pad')}"
        else:
            peer = sid
        details.append(f"{peer}: {entry.get('reason') or 'unrouted'}")
    detail_text = "; ".join(details) if details else "unrouted"
    return (
        f"Steiner branch at {branch_text} is incomplete "
        f"({len(missing)} of {len(group_ids)} legs unrouted; {detail_text}); "
        "all sibling legs withheld to avoid writing a dangling partial branch"
    )


def _plan_steiner_group_index(
    entries: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    entries_by_id = {
        str(entry["subnet_id"]): entry
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("subnet_id"), str)
    }
    groups = _plan_steiner_groups(entries)
    group_by_id = {sid: group for group in groups for sid in group}
    return entries_by_id, group_by_id


def _incomplete_steiner_group_reason(
    entry: dict[str, Any],
    entries_by_id: dict[str, dict[str, Any]],
    group_by_id: dict[str, list[str]],
) -> str | None:
    group_ids = group_by_id.get(str(entry.get("subnet_id", "")))
    if not group_ids:
        return None
    if _steiner_group_complete(entries_by_id, group_ids):
        return None
    return _steiner_group_incomplete_reason(entries_by_id, group_ids)


def _normalize_incomplete_steiner_assignment(
    subnets: list[dict[str, Any]], unrouted: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Enforce all-or-nothing Steiner groups on a merged raw assignment."""
    planned_entries = [dict(entry, status="planned") for entry in subnets]
    unrouted_entries = [dict(entry, status="unrouted") for entry in unrouted]
    entries_by_id: dict[str, dict[str, Any]] = {}
    planned_ids: set[str] = set()
    for entry in planned_entries:
        sid = _plan_subnet_id(entry)
        entry["subnet_id"] = sid
        entries_by_id[sid] = entry
        planned_ids.add(sid)
    for entry in unrouted_entries:
        sid = _plan_subnet_id(entry)
        entry["subnet_id"] = sid
        entries_by_id[sid] = entry

    normalized_unrouted = {_plan_subnet_id(entry): dict(entry) for entry in unrouted_entries}
    converted_ids: set[str] = set()
    groups = _plan_steiner_groups(planned_entries + unrouted_entries)
    for group_ids in groups:
        if _steiner_group_complete(entries_by_id, group_ids):
            continue
        reason = _steiner_group_incomplete_reason(entries_by_id, group_ids)
        for sid in group_ids:
            if sid in planned_ids:
                old = entries_by_id[sid]
                normalized_unrouted[sid] = {
                    "net": old["net"],
                    "from": dict(old["from"]),
                    "to": dict(old["to"]),
                    "subnet_id": sid,
                    "status": "unrouted",
                    "reason": reason,
                    "reason_code": "steiner_branch_incomplete",
                }
                converted_ids.add(sid)
            else:
                item = normalized_unrouted.get(sid, dict(entries_by_id[sid]))
                item["reason"] = reason
                item["reason_code"] = "steiner_branch_incomplete"
                normalized_unrouted[sid] = item

    new_subnets = [dict(entry) for entry in subnets if _plan_subnet_id(entry) not in converted_ids]
    new_unrouted: list[dict[str, Any]] = []
    emitted: set[str] = set()
    for entry in unrouted:
        sid = _plan_subnet_id(entry)
        new_unrouted.append(normalized_unrouted[sid])
        emitted.add(sid)
    extra = [
        normalized_unrouted[sid]
        for sid in converted_ids
        if sid not in emitted and sid in normalized_unrouted
    ]
    extra.sort(key=_plan_sort_key)
    new_unrouted.extend(extra)
    return new_subnets, new_unrouted


def _guide_anchor_report(
    entry: dict[str, Any], map_payload: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    """Convert a region-grid guide into millimetre anchors, layers and vias."""
    path = entry.get("path") or []
    if len(path) < 2:
        return [], [], []
    pitch = float(map_payload["pitch_mm"])
    origin_x, origin_y = map_payload["origin"]
    tolerance = pitch / 4.0
    anchors: list[dict[str, Any]] = []
    layer_sequence: list[str] = []
    for node in path:
        layer = str(node["layer"])
        if not layer_sequence or layer_sequence[-1] != layer:
            layer_sequence.append(layer)
    for index in range(1, len(path)):
        node = path[index]
        previous = path[index - 1]
        layer_change = node["layer"] != previous["layer"]
        if not layer_change and index == len(path) - 1:
            continue
        if (
            not layer_change
            and index + 1 < len(path)
            and path[index + 1]["layer"] != node["layer"]
            and path[index + 1]["col"] == node["col"]
            and path[index + 1]["row"] == node["row"]
        ):
            continue
        x = round(origin_x + (int(node["col"]) + 0.5) * pitch, 6)
        y = round(origin_y + (int(node["row"]) + 0.5) * pitch, 6)
        if layer_change:
            anchors.append(
                {
                    "kind": "via",
                    "pos": [x, y],
                    "from_layer": str(previous["layer"]),
                    "to_layer": str(node["layer"]),
                    "tol_mm": round(tolerance, 6),
                }
            )
        else:
            anchors.append(
                {
                    "kind": "waypoint",
                    "pos": [x, y],
                    "layer": str(node["layer"]),
                    "tol_mm": round(tolerance, 6),
                }
            )
    via_points: list[dict[str, Any]] = []
    for via in entry.get("vias") or []:
        col = int(via["col"])
        row = int(via["row"])
        via_points.append(
            {
                "pos": [
                    round(origin_x + (col + 0.5) * pitch, 6),
                    round(origin_y + (row + 0.5) * pitch, 6),
                ],
                "region": [col, row],
                "from_layer": str(via["from_layer"]),
                "to_layer": str(via["to_layer"]),
            }
        )
    return anchors, layer_sequence, via_points


def _safe_soft_corridor_payload(
    entry: dict[str, Any], map_payload: dict[str, Any]
) -> dict[str, Any]:
    """Corridor payload fallback for malformed/unusable plan entries."""
    try:
        return _soft_corridor_payload(entry if isinstance(entry, dict) else {}, map_payload)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError):
        origin = map_payload.get("origin") or [0.0, 0.0]
        try:
            pitch = float(map_payload.get("pitch_mm", 0.0) or 0.0)
            origin_xy = [float(origin[0]), float(origin[1])]
        except (TypeError, ValueError, IndexError, OverflowError):
            pitch = 0.0
            origin_xy = [0.0, 0.0]
        return {
            "pitch_mm": pitch,
            "origin_mm": origin_xy,
            "regions": [],
            "allowed_layers": [],
            "preferred_layers": [],
            "via_budget": 0,
            "via_preference": "minimize",
            "soft_margin_mm": round(pitch * _SOFT_CORRIDOR_MARGIN_PITCHES, 6),
        }


def _soft_corridor_payload(entry: dict[str, Any], map_payload: dict[str, Any]) -> dict[str, Any]:
    """Coarse soft corridor payload shared by the plan report and execute.

    The corridor's layer coverage is the real layer constraint: ``allowed_layers``
    is the ordered board-stack subset used by the corridor, and
    ``preferred_layers`` is the traversal order of the same layers.
    ``via_budget`` is the number of planned corridor layer transitions (P0
    fixes that transition sequence; PNS owns local path geometry, detours and
    via-site tolerance).
    """
    path = entry.get("path") or []
    origin_x, origin_y = map_payload["origin"]
    pitch = float(map_payload["pitch_mm"])
    preferred_layers: list[str] = []
    regions: list[dict[str, Any]] = []
    for node in path:
        layer = str(node["layer"])
        if layer not in preferred_layers:
            preferred_layers.append(layer)
        regions.append(
            {
                "layer": layer,
                "col": int(node["col"]),
                "row": int(node["row"]),
            }
        )
    if len(path) < 2:
        preferred_layers = []
        regions = []
    board_layers = [str(layer) for layer in map_payload["layers"]]
    allowed_layers = [layer for layer in board_layers if layer in preferred_layers]
    return {
        "pitch_mm": pitch,
        "origin_mm": [float(origin_x), float(origin_y)],
        "regions": regions,
        "allowed_layers": allowed_layers,
        "preferred_layers": preferred_layers,
        "via_budget": len(entry.get("vias") or []),
        "via_preference": "minimize",
        "soft_margin_mm": round(pitch * _SOFT_CORRIDOR_MARGIN_PITCHES, 6),
    }


def _pad_descriptor(pad: Any) -> dict[str, Any]:
    return {
        "ref": str(pad.ref),
        "pad": str(pad.name),
        "net": str(pad.net),
        "mm": [round(float(pad.center[0]), 6), round(float(pad.center[1]), 6)],
        "layers": [str(layer) for layer in pad.layers],
    }


def _endpoint_descriptor(
    endpoint: dict[str, Any], pads: list[Any]
) -> tuple[dict[str, Any], tuple[float, float] | None]:
    ref = str(endpoint.get("ref", ""))
    pad_name = str(endpoint.get("pad", ""))
    xy = endpoint.get("xy")
    center: tuple[float, float] | None = None
    if xy is not None:
        center = (float(xy[0]), float(xy[1]))
    else:
        for pad in pads:
            if str(pad.ref) == ref and str(pad.name) == pad_name:
                center = (float(pad.center[0]), float(pad.center[1]))
                break
    descriptor: dict[str, Any] = {"ref": ref, "pad": pad_name}
    if center is not None:
        descriptor["mm"] = [round(center[0], 6), round(center[1], 6)]
    return descriptor, center


def _hotspot_report(
    assignment: dict[str, Any],
    map_payload: dict[str, Any],
    limit: int | None,
    *,
    entries: list[dict[str, Any]] | None = None,
    pads: list[Any] | None = None,
) -> list[dict[str, Any]]:
    origin_x, origin_y = map_payload["origin"]
    pitch = float(map_payload["pitch_mm"])
    pad_list = pads or []
    nets_by_edge: dict[tuple[str, tuple[int, int], tuple[int, int]], set[str]] = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        net = str(entry.get("net", ""))
        if not net:
            continue
        path = entry.get("path")
        if not isinstance(path, list):
            continue
        try:
            for before, after in zip(path, path[1:]):
                if not isinstance(before, dict) or not isinstance(after, dict):
                    continue
                layer = str(before.get("layer"))
                if layer != str(after.get("layer")):
                    continue
                ca = (int(before["col"]), int(before["row"]))
                cb = (int(after["col"]), int(after["row"]))
                key = (layer, min(ca, cb), max(ca, cb))
                nets_by_edge.setdefault(key, set()).add(net)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    hotspots: list[dict[str, Any]] = []
    near_radius = max(2.0 * pitch, 1e-6)
    for edge in assignment.get("overflow_edges", []) or []:
        try:
            overflow = float(edge.get("overflow", 0.0))
        except (TypeError, ValueError):
            continue
        if overflow <= 0.0:
            continue
        try:
            layer = str(edge["layer"])
            a = [int(edge["a"][0]), int(edge["a"][1])]
            b = [int(edge["b"][0]), int(edge["b"][1])]
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            continue
        ax = origin_x + (a[0] + 0.5) * pitch
        ay = origin_y + (a[1] + 0.5) * pitch
        bx = origin_x + (b[0] + 0.5) * pitch
        by = origin_y + (b[1] + 0.5) * pitch
        mid = ((ax + bx) / 2.0, (ay + by) / 2.0)
        key = (layer, min(tuple(a), tuple(b)), max(tuple(a), tuple(b)))
        affected_nets = set(nets_by_edge.get(key, set()))
        nearby = sorted(
            (
                pad
                for pad in pad_list
                if (float(pad.center[0]) - mid[0]) ** 2 + (float(pad.center[1]) - mid[1]) ** 2
                <= near_radius**2
            ),
            key=lambda pad: (str(pad.ref), str(pad.name), str(pad.net)),
        )
        for pad in nearby:
            cell = (
                int(math.floor((float(pad.center[0]) - origin_x) / pitch)),
                int(math.floor((float(pad.center[1]) - origin_y) / pitch)),
            )
            if cell in (tuple(a), tuple(b)) and layer in {str(x) for x in pad.layers}:
                affected_nets.add(str(pad.net))
        hotspots.append(
            {
                "layer": layer,
                "region": {"a": a, "b": b},
                "mm": [round(mid[0], 6), round(mid[1], 6)],
                "overflow": round(overflow, 6),
                "usage": round(float(edge.get("usage", 0.0)), 6),
                "capacity": round(float(edge.get("capacity", 0.0)), 6),
                "affected_nets": sorted(affected_nets),
                "pads": [_pad_descriptor(pad) for pad in nearby],
                "nearby_refs": sorted({str(pad.ref) for pad in nearby}),
            }
        )
    hotspots.sort(
        key=lambda item: (
            -item["overflow"],
            item["layer"],
            tuple(item["region"]["a"]),
            tuple(item["region"]["b"]),
        )
    )
    return hotspots if limit is None else hotspots[:limit]


def _entry_difficulty(entry: dict[str, Any]) -> float:
    path = entry.get("path") or []
    steps = max(1, (len(path) - 1) + len(entry.get("vias") or []))
    return round(float(entry.get("cost", 0.0)) / float(steps), 6)


_FAILURE_GROUPS = (
    "pad_escape_blocked",
    "planner_region_graph_gap",
    "obstacle_blocked",
    "clearance_violation",
    "layer_via_restriction",
    "corridor_exhausted",
)

# Deterministic mapping from every emitted failure_category to the normalized
# failure_group taxonomy.  Only evidence-backed geometric/routing failures map
# to one of the six groups; operational failures keep failure_group null.
_FAILURE_GROUP_BY_CATEGORY: dict[str, str | None] = {
    "pad_escape_blocked": "pad_escape_blocked",
    "planner_region_graph_gap": "planner_region_graph_gap",
    "obstacle_blocked": "obstacle_blocked",
    "clearance_violation": "clearance_violation",
    "board_edge": "clearance_violation",
    "layer_via_restriction": "layer_via_restriction",
    "corridor_exhausted": "corridor_exhausted",
    "planning_unrouted": "planning_unrouted",
    "route_failure": "route_failure",
    "outside_corridor": "corridor_exhausted",
    "waypoint_violation": "corridor_exhausted",
    "postcheck_failed": None,
    "invalid_plan_entry": None,
    "write_failed": None,
    "external_conflict": None,
    "cancelled": None,
    "layer_not_allowed": "layer_via_restriction",
    "via_budget_exceeded": "layer_via_restriction",
    "via_violation": "layer_via_restriction",
    "via_site_unavailable": "layer_via_restriction",
    "via_transition_not_allowed": "layer_via_restriction",
}

_FAILURE_SUGGESTIONS = {
    "pad_escape_blocked": (
        "free the copper/footprint blocking the pad escape (or move the footprint), then "
        "replan the blocked subnet with pcb_route_replan or route the pair manually with "
        "pcb_route_pad_to_pad"
    ),
    "planner_region_graph_gap": (
        "clear or move the obstacle sealing the planner region graph, then replan with "
        "pcb_route_replan; if the guide stays disconnected, create a new plan with "
        "pcb_route_plan or route manually with pcb_route_pad_to_pad / pcb_route_points"
    ),
    "obstacle_blocked": (
        "clear or move the blocking copper/keepout/footprint near the linked hotspots, "
        "then replan or retry; for a local repair route manually with "
        "pcb_route_pad_to_pad / pcb_route_points"
    ),
    "clearance_violation": (
        "increase clearance room or adjust placement/track width/clearance options, then "
        "replan with pcb_route_replan or retry; repair locally with pcb_route_pad_to_pad"
    ),
    "board_edge": (
        "move the affected route/pads inward from the board edge or reduce the track "
        "width, then replan; board-edge clearance cannot be weakened below the project "
        "design rules (options.edge_clearance_mm can only increase it)"
    ),
    "layer_via_restriction": (
        "adjust the layer/via policy (layer_hint, via_pairs or options) or free the "
        "blocked via site, then retry/replan; use explicit waypoints with "
        "pcb_route_pad_to_pad if the corridor layer transition is unavailable"
    ),
    "corridor_exhausted": (
        "replan the subnet with pcb_route_replan (adjust options/placement), supply "
        "explicit waypoint overrides, or route manually with pcb_route_pad_to_pad / "
        "pcb_route_points"
    ),
    "planning_unrouted": (
        "inspect the listed hotspots and nearby footprints, then replan with "
        "pcb_route_replan or create a new plan with pcb_route_plan, or route manually "
        "with pcb_route_pad_to_pad / pcb_route_points"
    ),
    "route_failure": (
        "inspect route.failed_path and the plan corridor/hotspots, then adjust explicit "
        "waypoint overrides, free the blockage and replan with pcb_route_replan, or "
        "route manually with pcb_route_pad_to_pad / pcb_route_points"
    ),
    "waypoint_violation": (
        "adjust the override waypoints or omit the waypoint override to fall back to "
        "the soft corridor guide, then retry"
    ),
    "outside_corridor": (
        "review the plan corridor and obstacles, supply explicit waypoint overrides, "
        "replan with pcb_route_replan, or route manually with pcb_route_pad_to_pad"
    ),
    "layer_not_allowed": (
        "use the plan allowed_layers or supply explicit waypoint overrides / replan, then retry"
    ),
    "via_budget_exceeded": (
        "keep the route within the planned corridor layer sequence or supply explicit "
        "waypoints / replan, then retry"
    ),
    "via_site_unavailable": (
        "free copper around the corridor's planned layer-change cell or replan; PNS "
        "only micro-shifts the via site within the gate tolerance"
    ),
    "via_transition_not_allowed": (
        "allow the corridor's required layer transition in via_pairs, supply explicit "
        "waypoints, or replan"
    ),
    "via_violation": ("free space around the via site, adjust the corridor/override, then retry"),
    "postcheck_failed": (
        "review the post-write connectivity failure and retry; if the board was left "
        "partially written, restore the pre-execute checkpoint with restore_pcb_checkpoint"
    ),
    "invalid_plan_entry": (
        "the route plan entry is malformed or incomplete; replan the subnet with "
        "pcb_route_replan or create a fresh plan with pcb_route_plan and retry"
    ),
    "write_failed": "check board file permissions/locking and retry",
    "external_conflict": (
        "review the external board change first (never auto-restore over it) and "
        "create a new plan with pcb_route_plan"
    ),
    "cancelled": "retry after reviewing the cancellation or error cause",
}


def _failure_group_for(category: str) -> str | None:
    """Normalize a failure category into the documented failure_group taxonomy."""
    if category in _FAILURE_GROUP_BY_CATEGORY:
        return _FAILURE_GROUP_BY_CATEGORY[category]
    return category if category in _FAILURE_GROUPS else None


def _classify_failure_text(text: str) -> str | None:
    """Classify free-form failure evidence; returns None when there is no signal."""
    lowered = text.lower()
    if not lowered.strip():
        return None
    if any(
        token in lowered
        for token in (
            "no region contains",
            "pad escape",
            "cannot escape",
            "escape the pad",
            "blocked pad",
            "pad centre",
            "pad center",
        )
    ):
        return "pad_escape_blocked"
    if any(
        token in lowered
        for token in (
            "region graph",
            "planner graph",
            "disconnected graph",
            "sealed region",
            "sealed target",
        )
    ):
        return "planner_region_graph_gap"
    if any(
        token in lowered
        for token in (
            "edge.cuts",
            "edge clearance",
            "outside the board outline",
        )
    ):
        return "board_edge"
    if any(
        token in lowered
        for token in (
            "outside_corridor",
            "outside corridor",
            "outside the corridor",
            "soft corridor",
            "corridor",
            "waypoint",
        )
    ):
        return "corridor_exhausted"
    if any(
        token in lowered
        for token in (
            "clearance",
            "spacing",
            "final drc audit",
            "drc audit",
            "drc check",
            "design rule",
            "too close",
        )
    ):
        return "clearance_violation"
    if any(
        token in lowered
        for token in (
            "no obstacle-avoiding path",
            "obstacle",
            "keepout",
            "keep-out",
            "board edge",
            "blocked",
            "existing copper",
            "footprint",
            "shove",
            "congest",
        )
    ):
        return "obstacle_blocked"
    if _has_layer_via_restriction_evidence(lowered):
        return "layer_via_restriction"
    return None


def _has_layer_via_restriction_evidence(lowered: str) -> bool:
    """True only for explicit layer/via restriction evidence, not layer names."""
    if any(
        token in lowered
        for token in (
            "layer_hint",
            "layer_not_allowed",
            "disallowed_layers",
            "allowed_layers",
            "via_site",
            "via-site",
            "via_pair",
            "via-pair",
            "via_transition",
            "via-transition",
            "via_budget",
            "via-budget",
            "via_check",
            "via-check",
        )
    ):
        return True
    if re.search(
        r"\blayers?\b[^.;\n]{0,40}\b(?:not allowed|restricted|restriction|disallowed|policy)\b"
        r"|\b(?:disallowed|restricted|not allowed)\s+layers?\b",
        lowered,
    ):
        return True
    if re.search(
        r"\b(?:via|vias)\b[^.;\n]{0,60}\b(?:site|sites|spot|pair|pairs|transition|"
        r"transitions|budget|policy|restriction|restricted|unavailable|not allowed|"
        r"anchor|anchors|tolerance)\b"
        r"|\b(?:site|pair|transition|budget|policy|restriction|restricted|unavailable|"
        r"not allowed|anchor|anchors)\b[^.;\n]{0,60}\b(?:via|vias)\b",
        lowered,
    ):
        return True
    return False


def _failure_evidence_text(reason: str, failure_kind: str | None, detail: Any) -> str:
    parts = [str(reason or "")]
    if failure_kind:
        parts.append(str(failure_kind))
    if isinstance(detail, dict):
        parts.extend(f"{key}={value}" for key, value in detail.items())
    elif detail:
        parts.append(str(detail))
    return " ".join(parts)


_PAD_ACCESS_REASON_CODES = frozenset({"no_region", "pad_isolated"})


def _classify_unrouted_category(reason: str, reason_code: str | None = None) -> str:
    """Classify an unrouted entry, preferring the #545 machine-readable code."""
    code = str(reason_code or "")
    if code in _PAD_ACCESS_REASON_CODES:
        return "pad_escape_blocked"
    if code == "steiner_branch_incomplete":
        return _classify_failure_text(reason) or "planner_region_graph_gap"
    if code == "no_path":
        return _classify_failure_text(reason) or "planner_region_graph_gap"
    return _classify_failure_text(reason) or "planning_unrouted"


def _classify_failure(
    status: str,
    *,
    reason: str = "",
    reason_code: str | None = None,
    category: str | None = None,
    failure_kind: str | None = None,
    detail: Any = None,
) -> tuple[str, str | None, str]:
    """Return deterministic ``(failure_category, failure_group, suggested_action)``.

    Clearance and obstacle evidence is checked before layer/via heuristics;
    ``failure_group`` is ``None`` for operational/non-geometric categories.
    Unrouted entries prioritize the #545 ``reason_code`` over text hints.
    """
    if category is None:
        if status == "unrouted":
            category = _classify_unrouted_category(str(reason), reason_code)
        elif status == "route-failure":
            kind = str(failure_kind or "").lower()
            detail_kind = ""
            if isinstance(detail, dict):
                detail_kind = str(detail.get("failure_kind") or "").lower()
            if (
                "board-edge" in kind
                or "board_edge" in kind
                or detail_kind in ("board-edge", "board_edge")
            ):
                category = "board_edge"
            elif "via-site" in kind or "via_site" in kind:
                category = "via_site_unavailable"
            elif "via-transition" in kind or "via_transition" in kind:
                category = "via_transition_not_allowed"
            else:
                category = (
                    _classify_failure_text(_failure_evidence_text(reason, failure_kind, detail))
                    or "route_failure"
                )
        elif status == "waypoint-violation":
            category = "waypoint_violation"
        elif status == "corridor-violation":
            category = "corridor_exhausted"
        elif status == "via-violation":
            category = "via_violation"
        elif status == "postcheck-failed":
            category = "postcheck_failed"
        elif status == "write-failed":
            category = "write_failed"
        elif status == "external-conflict":
            category = "external_conflict"
        elif status == "rolled-back":
            category = "cancelled"
        else:
            category = status.replace("-", "_")
    if status == "unrouted":
        suggestion = _unrouted_hint(str(reason), reason_code)
    else:
        suggestion = _FAILURE_SUGGESTIONS.get(category) or (
            "inspect the result evidence before deciding the next action"
        )
    return category, _failure_group_for(category), suggestion


def _unrouted_hint(reason: str, reason_code: str | None = None) -> str:
    code = reason_code or ""
    if code == "no_region" or "no region contains" in reason:
        return (
            "move the affected pad onto the board region grid or clear the blocking "
            "copper around it, then create a new plan"
        )
    if code == "steiner_branch_incomplete" or "Steiner branch at" in reason:
        return (
            "one or more sibling legs of this synthetic Steiner branch are unroutable; "
            "clear the blocking copper/keepout around the failed leg or route that pad "
            "pair manually with pcb_route_pad_to_pad / pcb_route_points, then replan — "
            "all sibling legs were withheld to avoid a dangling partial branch"
        )
    if code == "pad_isolated" or "is isolated in the region graph" in reason:
        return (
            "clear copper/keepout around the isolated pad so its region cell regains "
            "a usable edge or legal via site, then replan or route it manually with "
            "pcb_route_pad_to_pad / pcb_route_points"
        )
    if code == "no_path" or "no path" in reason:
        return (
            "clear or move blocking copper/footprints near the listed hotspots or "
            "reduce congestion, then replan or route manually with "
            "pcb_route_pad_to_pad / pcb_route_points"
        )
    category = _classify_unrouted_category(reason, reason_code)
    return _FAILURE_SUGGESTIONS.get(category) or (
        "inspect the result evidence before deciding the next action"
    )


def _build_plan_report(
    assignment: dict[str, Any],
    map_payload: dict[str, Any],
    max_hotspots: int,
    *,
    tree: list[Any] | None = None,
    include_detailed_guide: bool = False,
    options: dict[str, Any] | None = None,
    edge_clearance_mm: float | None = None,
) -> tuple[
    dict[str, Any],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    entries = _plan_entries(assignment)
    entry_errors = _plan_entry_list_errors(entries)
    if entry_errors:
        raise _PlanValidationError(entry_errors, context="route plan entries failed validation")
    layer_names = [str(name) for name in map_payload["layers"]]
    pads = (
        _collect_pads(tree, {name: index for index, name in enumerate(layer_names)})
        if tree is not None
        else []
    )
    all_hotspots = _hotspot_report(assignment, map_payload, None, entries=entries, pads=pads)
    hotspots = all_hotspots[:max_hotspots]
    metrics: dict[str, tuple[float, float]] = {}
    for entry in entries:
        if entry["status"] != "unrouted":
            cost = round(float(entry.get("cost", 0.0)), 6)
            metrics[entry["subnet_id"]] = (cost, _entry_difficulty(entry))
    priority_order = sorted(
        metrics,
        key=lambda subnet_id: (
            -metrics[subnet_id][1],
            -metrics[subnet_id][0],
            subnet_id,
        ),
    )
    priority_by_id = {subnet_id: index + 1 for index, subnet_id in enumerate(priority_order)}
    origin_x, origin_y = map_payload["origin"]
    pitch = float(map_payload["pitch_mm"])
    subnets: list[dict[str, Any]] = []
    unrouted: list[dict[str, Any]] = []
    for entry in entries:
        subnet_id = entry["subnet_id"]
        from_payload = dict(entry["from"])
        to_payload = dict(entry["to"])
        corridor = _soft_corridor_payload(entry, map_payload)
        base: dict[str, Any] = {
            "subnet_id": subnet_id,
            "net": entry["net"],
            "from": from_payload,
            "to": to_payload,
            "status": entry["status"],
            "priority": None,
            "difficulty": None,
            "estimated_cost": None,
            "corridor": corridor,
            "allowed_layers": list(corridor["allowed_layers"]),
            "preferred_layers": list(corridor["preferred_layers"]),
            "via_budget": int(corridor["via_budget"]),
            "via_preference": corridor["via_preference"],
            "steiner_branch": (
                str(from_payload.get("ref")) == "#steiner"
                or str(to_payload.get("ref")) == "#steiner"
            ),
        }
        if entry["status"] == "unrouted":
            reason = str(entry.get("reason", "unrouted"))
            reason_code = str(entry.get("reason_code", "unrouted"))
            endpoint_descriptors: list[dict[str, Any]] = []
            endpoint_centers: list[tuple[float, float]] = []
            for endpoint in (from_payload, to_payload):
                descriptor, center = _endpoint_descriptor(endpoint, pads)
                endpoint_descriptors.append(descriptor)
                if center is not None:
                    endpoint_centers.append(center)
            nearby: list[Any] = []
            for pad in pads:
                center = (float(pad.center[0]), float(pad.center[1]))
                if any(
                    (center[0] - ex) ** 2 + (center[1] - ey) ** 2 <= (2.0 * pitch) ** 2
                    for ex, ey in endpoint_centers
                ):
                    nearby.append(pad)
            nearby.sort(key=lambda pad: (str(pad.ref), str(pad.name), str(pad.net)))
            nearby_refs = sorted(
                {
                    str(ref)
                    for ref in (
                        [d["ref"] for d in endpoint_descriptors] + [str(pad.ref) for pad in nearby]
                    )
                    if ref and not str(ref).startswith("#")
                }
            )
            relevant_hotspots = [
                hotspot
                for hotspot in all_hotspots
                if str(entry["net"]) in hotspot["affected_nets"]
                or any(
                    (hotspot["mm"][0] - ex) ** 2 + (hotspot["mm"][1] - ey) ** 2
                    <= (2.0 * pitch) ** 2
                    for ex, ey in endpoint_centers
                )
            ]
            failure_category, failure_group, _ = _classify_failure(
                "unrouted", reason=reason, reason_code=reason_code
            )
            failure_pads = list(endpoint_descriptors)
            seen_pad_keys = {(str(item.get("ref")), str(item.get("pad"))) for item in failure_pads}
            for pad in nearby:
                key = (str(pad.ref), str(pad.name))
                if key not in seen_pad_keys:
                    seen_pad_keys.add(key)
                    failure_pads.append(_pad_descriptor(pad))
            payload: dict[str, Any] = {
                **base,
                "status": "unrouted",
                "reason": reason,
                "reason_code": reason_code,
                "pads": endpoint_descriptors,
                "nearby_pads": [_pad_descriptor(pad) for pad in nearby],
                "nearby_refs": nearby_refs,
                "hotspots": relevant_hotspots,
                "failure_category": failure_category,
                "failure_group": failure_group,
                "suggested_action": _unrouted_hint(reason, reason_code),
                "failure_context": {
                    "nets": [str(entry["net"])],
                    "pads": failure_pads,
                    "refs": nearby_refs,
                    "hotspots": relevant_hotspots,
                },
            }
            if include_detailed_guide:
                anchors, layer_sequence, via_points = _guide_anchor_report(entry, map_payload)
                payload.update(
                    {
                        "anchors": anchors,
                        "layer_sequence": layer_sequence,
                        "via_points": via_points,
                        "cost": None,
                    }
                )
            unrouted.append(payload)
            continue
        cost, difficulty = metrics[subnet_id]
        payload = {
            **base,
            "status": "planned",
            "priority": priority_by_id[subnet_id],
            "difficulty": difficulty,
            "estimated_cost": cost,
        }
        if include_detailed_guide:
            anchors, layer_sequence, via_points = _guide_anchor_report(entry, map_payload)
            payload.update(
                {
                    "anchors": anchors,
                    "layer_sequence": layer_sequence,
                    "via_points": via_points,
                    "cost": cost,
                }
            )
        subnets.append(payload)

    net_intents: list[dict[str, Any]] = []
    by_net: dict[str, list[dict[str, Any]]] = {}
    for payload in [*subnets, *unrouted]:
        by_net.setdefault(str(payload["net"]), []).append(payload)
    for net in sorted(by_net):
        items = by_net[net]
        planned = [item for item in items if item["status"] == "planned"]
        unrouted_items = [item for item in items if item["status"] == "unrouted"]
        preferred_layers: list[str] = []
        allowed_layers_set: set[str] = set()
        for item in planned:
            for layer in item["preferred_layers"]:
                if layer not in preferred_layers:
                    preferred_layers.append(layer)
            allowed_layers_set.update(str(layer) for layer in item["allowed_layers"])
        net_allowed_layers = [layer for layer in layer_names if layer in allowed_layers_set]
        steiner_points: list[list[float]] = []
        seen_points: set[tuple[float, float]] = set()
        edges: list[dict[str, Any]] = []
        pad_labels: set[str] = set()
        for item in sorted(items, key=lambda value: str(value["subnet_id"])):
            edges.append(
                {
                    "subnet_id": item["subnet_id"],
                    "from": item["from"],
                    "to": item["to"],
                }
            )
            for endpoint in (item["from"], item["to"]):
                if str(endpoint.get("ref")) == "#steiner" and endpoint.get("xy") is not None:
                    point = (
                        round(float(endpoint["xy"][0]), 6),
                        round(float(endpoint["xy"][1]), 6),
                    )
                    if point not in seen_points:
                        seen_points.add(point)
                        steiner_points.append([point[0], point[1]])
                elif endpoint.get("ref") is not None and endpoint.get("pad") is not None:
                    ref = str(endpoint["ref"])
                    if not ref.startswith("#"):
                        pad_labels.add(f"{ref}.{endpoint['pad']}")
        steiner_points.sort()
        costs = [float(item["estimated_cost"]) for item in planned]
        difficulties = [float(item["difficulty"]) for item in planned]
        priorities = [int(item["priority"]) for item in planned]
        net_intents.append(
            {
                "net": net,
                "status": (
                    "planned"
                    if planned and not unrouted_items
                    else ("unrouted" if not planned else "partial")
                ),
                "priority": min(priorities) if priorities else None,
                "difficulty": round(max(difficulties), 6) if difficulties else None,
                "estimated_cost": round(sum(costs), 6) if costs else None,
                "allowed_layers": net_allowed_layers,
                "preferred_layers": preferred_layers,
                "via_budget": sum(int(item["via_budget"]) for item in planned),
                "via_preference": "minimize",
                "subnets": sorted(str(item["subnet_id"]) for item in items),
                "pads": sorted(pad_labels),
                "topology": {"edges": edges, "steiner_points": steiner_points},
                "corridors": [
                    {
                        "subnet_id": item["subnet_id"],
                        "regions": item["corridor"]["regions"],
                    }
                    for item in sorted(planned, key=lambda value: str(value["subnet_id"]))
                ],
                "unrouted": [
                    {
                        "subnet_id": item["subnet_id"],
                        "reason": item["reason"],
                        "reason_code": item["reason_code"],
                        "pads": item["pads"],
                        "nearby_pads": item["nearby_pads"],
                        "nearby_refs": item["nearby_refs"],
                        "hotspots": item["hotspots"],
                        "failure_category": item["failure_category"],
                        "failure_group": item["failure_group"],
                        "suggested_action": item["suggested_action"],
                        "failure_context": item["failure_context"],
                    }
                    for item in sorted(unrouted_items, key=lambda value: str(value["subnet_id"]))
                ],
                "hotspots": [
                    hotspot for hotspot in all_hotspots if net in hotspot["affected_nets"]
                ],
            }
        )

    effective_options = dict(options or {})
    effective_options.setdefault("max_iterations", DEFAULT_MAX_ITERATIONS)
    effective_options.setdefault("stagnation_patience", DEFAULT_STAGNATION_PATIENCE)
    converged_value = bool(assignment.get("converged", False))
    stopped_reason = str(
        assignment.get("stopped_reason") or ("converged" if converged_value else "max_iterations")
    )
    overflow_trend = [float(value) for value in (assignment.get("overflow_trend") or [])]
    iteration_history = [dict(item) for item in (assignment.get("iteration_history") or [])]
    summary = {
        "iterations": int(assignment.get("iterations", 0)),
        "converged": converged_value,
        "stopped_reason": stopped_reason,
        "overflow_trend": overflow_trend,
        "iteration_history": iteration_history,
        "max_iterations": int(effective_options.get("max_iterations", DEFAULT_MAX_ITERATIONS)),
        "stagnation_patience": int(
            effective_options.get("stagnation_patience", DEFAULT_STAGNATION_PATIENCE)
        ),
        "options": effective_options,
        "total_overflow": float(assignment.get("total_overflow", 0.0)),
        "assigned": len(subnets),
        "unassigned": len(unrouted),
        "all_routed": not unrouted,
        "nets": sorted({entry["net"] for entry in entries}),
        "pitch_mm": pitch,
        "origin_mm": [float(origin_x), float(origin_y)],
        "layers": list(map_payload["layers"]),
        "hotspots": hotspots,
        "routing_order": priority_order,
    }
    if edge_clearance_mm is not None:
        summary["edge_clearance_mm"] = float(edge_clearance_mm)
    return summary, net_intents, subnets, unrouted, entries


def _route_coverage_issue(tree: list[Any]) -> dict[str, Any] | None:
    """Return a structured issue when coverage would yield a vacuous plan."""
    coverage = board_net_coverage(tree)
    if not has_unresolvable_net_refs(coverage):
        return None
    if coverage["malformed_net_refs"] > 0 or coverage["numbered_net_refs"] > 0:
        return net_coverage_issue(tree)
    layer_names = _copper_layers(tree)
    try:
        extracted = [
            pad
            for pad in _collect_pads(tree, {name: index for index, name in enumerate(layer_names)})
            if pad.net
        ]
    except PadResolutionError:
        return None
    if not extracted:
        return net_coverage_issue(tree)
    return None


def _fail_route_job_for_issue(job: _GlobalRouteJob, issue: dict[str, Any]) -> None:
    job.state = "failed"
    job.error_reason = str(issue.get("reason") or "unsupported_board_format")
    job.error = str(issue.get("error") or "unsupported board format")
    job.error_details = dict(issue)


def _build_route_plan_sync(
    pcb_path: str,
    nets: list[str] | None,
    options: dict[str, Any],
    include_congestion_map: bool,
    include_detailed_guide: bool,
    max_hotspots: int,
    cancel: CancelToken,
) -> dict[str, Any]:
    try:
        tree, issue = load_supported_pcb(pcb_path)
    except (OSError, ValueError) as exc:
        return {"error": f"Cannot read PCB: {exc}"}
    if issue is not None:
        return format_issue_payload(issue)
    identity = _board_identity(pcb_path)
    if identity is None:
        return {"error": f"could not read board {pcb_path!r}"}
    coverage_issue = _route_coverage_issue(tree)
    if coverage_issue is not None:
        return format_issue_payload(coverage_issue)
    try:
        effective_edge_clearance = resolve_route_edge_clearance_mm(
            pcb_path, options.get("edge_clearance_mm")
        )
    except RouteFailure as exc:
        return {"error": str(exc)}
    map_options = {
        key: options[key]
        for key in ("pitch_mm", "track_width_mm", "clearance_mm")
        if key in options
    }
    try:
        map_payload = build_congestion_map(pcb_path, data=tree, cancel=cancel, **map_options)
        check_cancel(cancel, "route-plan")
        assignment = assign_subnets(
            pcb_path,
            nets=nets,
            data=tree,
            cancel=cancel,
            congestion_map=map_payload,
            progress=None,
            avoid_region_conflicts=True,
            **_stage_b_options(options),
        )
        check_cancel(cancel, "route-plan")
    except RouteCancelled:
        return {"error": "route planning cancelled", "cancelled": True}
    except PadResolutionError as exc:
        return _pad_resolution_error_payload(exc, context="no plan was created")
    except (ValueError, RouteFailure) as exc:
        return {"error": str(exc)}
    if _board_identity(pcb_path) != identity:
        return {"error": "board changed during route planning; no plan created"}
    try:
        summary, net_intents, subnets, unrouted, entries = _build_plan_report(
            assignment,
            map_payload,
            max_hotspots,
            tree=tree,
            include_detailed_guide=include_detailed_guide,
            options=options,
            edge_clearance_mm=effective_edge_clearance,
        )
    except PadResolutionError as exc:
        return _pad_resolution_error_payload(exc, context="no plan was created")
    except _PlanValidationError as exc:
        payload: dict[str, Any] = {
            "success": False,
            "reason": exc.reason,
            "error": f"{exc}; no plan was created",
        }
        payload.update(_plan_validation_payload_fields(exc.errors))
        return payload
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        message = f"route plan assignment is malformed ({exc})"
        error = {
            "code": "invalid_plan_entry",
            "issues": [str(exc)],
            "message": message,
        }
        payload = {
            "success": False,
            "reason": "invalid_plan_entry",
            "error": f"{message}; no plan was created",
        }
        payload.update(_plan_validation_payload_fields([error]))
        return payload
    plan_id = uuid.uuid4().hex
    plan = _RoutePlan(
        plan_id=plan_id,
        pcb_path=pcb_path,
        identity=identity,
        options=dict(options),
        nets=nets,
        net_selection=str(assignment.get("net_selection", "explicit")),
        assignment=assignment,
        map_payload=map_payload,
        entries=entries,
        edge_clearance_mm=effective_edge_clearance,
    )
    _prune_route_plans()
    with _ROUTE_PLANS_LOCK:
        _ROUTE_PLANS[plan_id] = plan
    payload: dict[str, Any] = {
        "success": True,
        "plan_id": plan_id,
        "pcb_path": pcb_path,
        "net_selection": plan.net_selection,
        "options": dict(options),
        "edge_clearance_mm": effective_edge_clearance,
        "detail": "full" if include_detailed_guide else "soft",
        "summary": summary,
        "nets": net_intents,
        "subnets": subnets,
        "unrouted": unrouted,
    }
    if include_congestion_map:
        payload["congestion_map"] = map_payload
    return payload


def _validate_plan_selector(
    plan: _RoutePlan, selector: dict | None
) -> tuple[list[dict[str, Any]] | None, str | None]:
    entries = plan.entries
    if selector is None:
        return list(entries), None
    if not isinstance(selector, dict):
        return None, "'selector' must be a dict with optional 'nets' and 'subnet_ids'"
    unknown_keys = sorted(set(selector) - {"nets", "subnet_ids"})
    if unknown_keys:
        names = ", ".join(repr(key) for key in unknown_keys)
        return None, f"unknown selector key(s): {names}"
    known_ids = {
        entry["subnet_id"]
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("subnet_id"), str)
    }
    known_nets = {
        entry["net"]
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("net"), str)
    }
    nets = selector.get("nets")
    subnet_ids = selector.get("subnet_ids")
    if nets is not None:
        if not isinstance(nets, list) or not all(isinstance(net, str) for net in nets):
            return None, "selector.nets must be a list of net names"
        unknown_nets = sorted(set(nets) - known_nets)
        if unknown_nets:
            return None, f"unknown net(s) in selector: {', '.join(unknown_nets)}"
    if subnet_ids is not None:
        if not isinstance(subnet_ids, list) or not all(
            isinstance(subnet_id, str) for subnet_id in subnet_ids
        ):
            return None, "selector.subnet_ids must be a list of subnet ids"
        unknown_ids = sorted(set(subnet_ids) - known_ids)
        if unknown_ids:
            return None, f"unknown subnet_id(s) in selector: {', '.join(unknown_ids)}"
    net_set = set(nets) if nets is not None else None
    id_set = set(subnet_ids) if subnet_ids is not None else None
    selected = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and (net_set is None or entry.get("net") in net_set)
        and (id_set is None or entry.get("subnet_id") in id_set)
    ]
    if not selected:
        return None, "selector matched no subnets in the plan"
    return selected, None


def _override_finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def _normalize_route_overrides(plan: _RoutePlan, raw: Any) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("'overrides' must be a dict keyed by subnet_id")
    known_ids = {
        entry["subnet_id"]
        for entry in plan.entries
        if isinstance(entry, dict) and isinstance(entry.get("subnet_id"), str)
    }
    normalized: dict[str, dict[str, Any]] = {}
    for subnet_id, spec in raw.items():
        if not isinstance(subnet_id, str) or subnet_id not in known_ids:
            raise ValueError(f"unknown override subnet_id {subnet_id!r}")
        if not isinstance(spec, dict):
            raise ValueError(f"override for {subnet_id!r} must be a dict")
        unknown_keys = sorted(set(spec) - {"skip", "waypoints", "layer_hint", "via_pairs"})
        if unknown_keys:
            names = ", ".join(repr(key) for key in unknown_keys)
            raise ValueError(f"unknown override key(s) for {subnet_id!r}: {names}")
        item: dict[str, Any] = {}
        skip = spec.get("skip", False)
        if not isinstance(skip, bool):
            raise ValueError(f"override skip for {subnet_id!r} must be a bool")
        item["skip"] = skip
        if "waypoints" in spec:
            waypoints = spec["waypoints"]
            if not isinstance(waypoints, list):
                raise ValueError(f"override waypoints for {subnet_id!r} must be a list")
            clean_waypoints: list[dict[str, Any]] = []
            for index, waypoint in enumerate(waypoints):
                label = f"override waypoints[{index}] for {subnet_id!r}"
                if not isinstance(waypoint, dict):
                    raise ValueError(f"{label} must be a dict")
                unknown_w = sorted(
                    set(waypoint) - {"kind", "pos", "tol_mm", "to_layer", "layer", "from_layer"}
                )
                if unknown_w:
                    names = ", ".join(repr(key) for key in unknown_w)
                    raise ValueError(f"unknown anchor key(s) in {label}: {names}")
                for layer_key in ("layer", "from_layer"):
                    if layer_key in waypoint:
                        layer_value = waypoint[layer_key]
                        if layer_value is not None and (
                            not isinstance(layer_value, str) or not layer_value
                        ):
                            raise ValueError(f"{label} {layer_key!r} must be a layer name")
                kind = waypoint.get("kind")
                if kind not in ("waypoint", "via"):
                    raise ValueError(
                        f"unsupported anchor kind {kind!r} in {label}; expected 'waypoint' or 'via'"
                    )
                pos = waypoint.get("pos")
                if (
                    not isinstance(pos, (list, tuple))
                    or len(pos) != 2
                    or any(isinstance(v, bool) for v in pos)
                ):
                    raise ValueError(f"{label} 'pos' must be a [x, y] pair")
                clean: dict[str, Any] = {
                    "kind": kind,
                    "pos": [
                        _override_finite_number(pos[0], f"{label} pos[0]"),
                        _override_finite_number(pos[1], f"{label} pos[1]"),
                    ],
                }
                if "tol_mm" in waypoint:
                    tol = _override_finite_number(waypoint["tol_mm"], f"{label} tol_mm")
                    if tol < 0.0:
                        raise ValueError(f"{label} tol_mm must be >= 0")
                    clean["tol_mm"] = tol
                if "to_layer" in waypoint:
                    to_layer = waypoint["to_layer"]
                    if to_layer is not None and (not isinstance(to_layer, str) or not to_layer):
                        raise ValueError(f"{label} 'to_layer' must be a layer name")
                    clean["to_layer"] = to_layer
                clean_waypoints.append(clean)
            item["waypoints"] = clean_waypoints
        if "layer_hint" in spec:
            if "waypoints" not in spec:
                raise ValueError(
                    f"override layer_hint for {subnet_id!r} requires explicit 'waypoints'; "
                    "the default soft corridor fixes the layer sequence"
                )
            layer_hint = spec["layer_hint"]
            if layer_hint is not None and (not isinstance(layer_hint, str) or not layer_hint):
                raise ValueError(f"override layer_hint for {subnet_id!r} must be a layer name")
            item["layer_hint"] = layer_hint
        if "via_pairs" in spec:
            via_pairs = spec["via_pairs"]
            if not isinstance(via_pairs, (list, tuple)) or not via_pairs:
                raise ValueError(f"override via_pairs for {subnet_id!r} must be a non-empty list")
            pairs: list[tuple[str, str]] = []
            for pair in via_pairs:
                if (
                    not isinstance(pair, (list, tuple))
                    or len(pair) != 2
                    or any(not isinstance(layer, str) or not layer for layer in pair)
                ):
                    raise ValueError(
                        f"override via_pairs for {subnet_id!r} must contain [from, to] layer pairs"
                    )
                pairs.append((pair[0], pair[1]))
            item["via_pairs"] = tuple(pairs)
        normalized[subnet_id] = item
    return normalized


def _execute_route_request(
    plan: _RoutePlan,
    entry: dict[str, Any],
    override: dict[str, Any] | None,
    waypoints: list[dict[str, Any]],
    *,
    soft_corridor: dict[str, Any] | None = None,
) -> RouteRequest:
    path = entry.get("path") if isinstance(entry, dict) else []
    if not isinstance(path, list):
        path = []
    from_entry = entry.get("from") if isinstance(entry, dict) else None
    to_entry = entry.get("to") if isinstance(entry, dict) else None
    if not isinstance(from_entry, dict) or not isinstance(to_entry, dict):
        raise ValueError("malformed plan entry: missing endpoint")
    if not isinstance(path[0] if path else None, dict) and path:
        raise ValueError("malformed plan entry: invalid path node")
    start_xy = _virtual_endpoint(from_entry)
    end_xy = _virtual_endpoint(to_entry)
    override_layer_hint = override.get("layer_hint") if override else None
    layer_hint = override_layer_hint

    def _path_layer(index: int) -> str | None:
        node = path[index] if path and -len(path) <= index < len(path) else None
        if not isinstance(node, dict):
            return None
        layer = node.get("layer")
        return str(layer) if layer is not None else None

    if layer_hint is None:
        if start_xy is not None and end_xy is None:
            layer_hint = _path_layer(-1)
        else:
            layer_hint = _path_layer(0)
    if override is not None and "via_pairs" in override:
        via_pairs = tuple(override["via_pairs"])
    else:
        via_pairs = _stage_c_via_pairs(plan.map_payload)
    start_layer = None
    if start_xy is not None:
        start_layer = _path_layer(0) or override_layer_hint
    end_layer = None
    if end_xy is not None:
        end_layer = _path_layer(-1) or override_layer_hint
    return RouteRequest(
        pcb_path=plan.pcb_path,
        ref_a=str(from_entry["ref"]),
        pad_a=str(from_entry["pad"]),
        ref_b=str(to_entry["ref"]),
        pad_b=str(to_entry["pad"]),
        net=str(entry["net"]),
        layer_hint=layer_hint,
        via_pairs=via_pairs,
        width=float(plan.options["track_width_mm"]),
        clearance=float(plan.options["clearance_mm"]),
        edge_clearance=(
            float(plan.options["edge_clearance_mm"])
            if "edge_clearance_mm" in plan.options
            else None
        ),
        algorithm="pns",
        waypoints=[dict(item) for item in waypoints],
        dry_run=True,
        start_xy=start_xy,
        end_xy=end_xy,
        start_layer=start_layer,
        end_layer=end_layer,
        soft_corridor=soft_corridor,
    )


def _route_result_evidence(result: Any) -> dict[str, Any]:
    return {
        "segments": [
            {
                "x1": round(float(seg.x1), 6),
                "y1": round(float(seg.y1), 6),
                "x2": round(float(seg.x2), 6),
                "y2": round(float(seg.y2), 6),
                "width": seg.width,
                "layer": seg.layer,
                "net": seg.net,
            }
            for seg in result.segments
        ],
        "arcs": [
            {
                "start": [round(float(arc.start[0]), 6), round(float(arc.start[1]), 6)],
                "mid": [round(float(arc.mid[0]), 6), round(float(arc.mid[1]), 6)],
                "end": [round(float(arc.end[0]), 6), round(float(arc.end[1]), 6)],
                "width": arc.width,
                "layer": arc.layer,
                "net": arc.net,
            }
            for arc in result.arcs
        ],
        "vias": [
            {
                "x": round(float(via.x), 6),
                "y": round(float(via.y), 6),
                "diameter": via.diameter,
                "drill": via.drill,
                "layers": list(via.layers),
                "net": via.net,
            }
            for via in result.vias
        ],
        "layers_used": list(result.layers_used),
        "waypoint_violated": bool(result.waypoint_violated),
        "violated_waypoints": [
            [round(float(x), 6), round(float(y), 6)] for x, y in result.violated_waypoints
        ],
        "via_sites": [
            {
                "pos": [round(float(site["pos"][0]), 6), round(float(site["pos"][1]), 6)],
                "to_layer": site.get("to_layer"),
            }
            for site in result.via_sites
        ],
    }


_ACTIONABLE_FAILURE_STATUSES = frozenset(
    {
        "unrouted",
        "route-failure",
        "waypoint-violation",
        "corridor-violation",
        "via-violation",
        "postcheck-failed",
        "write-failed",
        "external-conflict",
        "rolled-back",
    }
)


def _entry_failure_context(
    entry: dict[str, Any],
    *,
    hotspots: list[dict[str, Any]] | None = None,
    pads: list[dict[str, Any]] | None = None,
    refs: list[str] | None = None,
) -> dict[str, Any]:
    """Build linked nets/pads/refs/hotspots evidence for an entry or result."""
    net = str(entry.get("net", ""))
    nets: set[str] = {net} if net else set()
    context_pads: list[dict[str, Any]] = []
    seen_pads: set[tuple[str, str]] = set()
    context_refs: set[str] = {str(ref) for ref in (refs or []) if str(ref)}
    for value in pads or []:
        key = (str(value.get("ref", "")), str(value.get("pad", "")))
        if key in seen_pads:
            continue
        seen_pads.add(key)
        context_pads.append(dict(value))
        if key[0] and not key[0].startswith("#"):
            context_refs.add(key[0])
    for endpoint_key in ("from", "to"):
        endpoint = entry.get(endpoint_key)
        if not isinstance(endpoint, dict):
            continue
        descriptor: dict[str, Any] = {
            "ref": str(endpoint.get("ref", "")),
            "pad": str(endpoint.get("pad", "")),
        }
        xy = endpoint.get("xy")
        if isinstance(xy, (list, tuple)):
            descriptor["xy"] = list(xy)
        key = (descriptor["ref"], descriptor["pad"])
        if key not in seen_pads:
            seen_pads.add(key)
            context_pads.append(descriptor)
        if descriptor["ref"] and not descriptor["ref"].startswith("#"):
            context_refs.add(descriptor["ref"])
    context_hotspots = [dict(item) for item in (hotspots or [])]
    for hotspot in context_hotspots:
        for affected in hotspot.get("affected_nets") or []:
            if affected:
                nets.add(str(affected))
        for ref in hotspot.get("nearby_refs") or []:
            if ref and not str(ref).startswith("#"):
                context_refs.add(str(ref))
    return {
        "nets": sorted(nets),
        "pads": context_pads,
        "refs": sorted(context_refs),
        "hotspots": context_hotspots,
    }


def _failure_action(
    status: str,
    *,
    category: str | None = None,
    suggestion: str | None = None,
    reason: str = "",
    reason_code: str | None = None,
    failure_kind: str | None = None,
    detail: Any = None,
) -> dict[str, str]:
    """Deterministic actionable classification for a non-written subnet result."""
    resolved_category, failure_group, default_suggestion = _classify_failure(
        status,
        reason=reason,
        reason_code=reason_code,
        category=category,
        failure_kind=failure_kind,
        detail=detail,
    )
    return {
        "failure_category": resolved_category,
        "failure_group": failure_group,
        "suggested_action": suggestion or default_suggestion,
    }


def _execution_result_stub(entry: dict[str, Any], status: str, **extra: Any) -> dict[str, Any]:
    detail = extra.pop("detail", None)
    source = entry if isinstance(entry, dict) else {}
    record: dict[str, Any] = {
        "subnet_id": source.get("subnet_id", ""),
        "net": source.get("net", ""),
        "status": status,
    }
    if status in _ACTIONABLE_FAILURE_STATUSES:
        record.update(
            _failure_action(
                status,
                category=extra.get("failure_category"),
                reason=str(extra.get("reason", "")),
                reason_code=extra.get("reason_code"),
                failure_kind=extra.get("failure_kind"),
                detail=detail,
            )
        )
        if "failure_context" not in extra:
            record["failure_context"] = _entry_failure_context(source)
    record.update(extra)
    return record


def _not_attempted_results(
    selected: list[dict[str, Any]], results: list[dict[str, Any]], reason: str
) -> list[dict[str, Any]]:
    done = {record.get("subnet_id") for record in results}
    return [
        _execution_result_stub(entry, "not-attempted", reason=reason)
        for entry in selected
        if entry.get("subnet_id") not in done
    ]


def _snapshot_board_state(pcb_path: str) -> tuple[bytes, bytes | None]:
    with open(pcb_path, "rb") as handle:
        pre_bytes = handle.read()
    bak_path = pcb_path + ".bak"
    pre_bak_bytes: bytes | None = None
    if os.path.exists(bak_path):
        with open(bak_path, "rb") as handle:
            pre_bak_bytes = handle.read()
    return pre_bytes, pre_bak_bytes


def _board_backup_path(pcb_path: str) -> str | None:
    bak_path = pcb_path + ".bak"
    return bak_path if os.path.exists(bak_path) else None


def _rollback_execute_call(
    pcb_path: str,
    pre_bytes: bytes,
    pre_bak_bytes: bytes | None,
    expected_identity: tuple[int, str] | None,
    committed_any: bool,
) -> str | None:
    if not committed_any:
        return None
    if _board_identity(pcb_path) != expected_identity:
        return _external_conflict_message(
            _GlobalRouteConflict(
                "board changed externally during execution rollback; board left untouched"
            ),
            pcb_path,
        )
    try:
        _rollback_stage_c(pcb_path, pre_bytes, pre_bak_bytes)
    except Exception as exc:  # noqa: BLE001 - rollback failure is reported
        return f"failed to rollback route execution: {exc}"
    return None


def _current_board_sha(pcb_path: str | None) -> str | None:
    if not pcb_path:
        return None
    identity = _board_identity(pcb_path)
    return identity[1] if identity is not None else None


def _execution_remaining_ids(plan: _RoutePlan | None, executed_ids: list[str]) -> list[str]:
    if plan is None:
        return []
    executed = set(executed_ids)
    return [
        entry["subnet_id"]
        for entry in plan.entries
        if isinstance(entry, dict)
        and isinstance(entry.get("subnet_id"), str)
        and entry["subnet_id"] not in executed
    ]


def _restore_guidance(
    checkpoint_id: str | None,
    pcb_path: str | None,
    *,
    status: str,
    remaining_ids: list[str] | None = None,
) -> str:
    if not checkpoint_id:
        message = (
            "no checkpoint was created because no copper write occurred; "
            "the board and .bak state are unchanged"
        )
        if status == "external_conflict":
            return (
                message + "; an external board save was detected, so review that save first "
                "and never auto-restore over it"
            )
        return message
    guidance = (
        "rollback available: call restore_pcb_checkpoint("
        f"checkpoint_id={checkpoint_id!r}, pcb_path={pcb_path!r}) to restore the "
        "pre-execute board bytes"
    )
    if status == "external_conflict":
        return (
            guidance + "; an external board save was detected, so review that save first and never "
            "auto-restore over it"
        )
    if status in ("cancelled", "error"):
        return guidance + "; review the cancellation/error evidence before retrying"
    if remaining_ids:
        return guidance + f"; {len(remaining_ids)} subnet(s) remain pending: {remaining_ids}"
    return guidance


def _checkpoint_fields(
    *,
    checkpoint_id: str | None,
    checkpoint_sha256: str | None,
    board_sha256_before: str | None,
    board_sha256_after: str | None,
    pcb_path: str | None,
    status: str,
    remaining_ids: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "checkpoint_id": checkpoint_id,
        "checkpoint_sha256": checkpoint_sha256,
        "board_sha256_before": board_sha256_before,
        "board_sha256_after": board_sha256_after,
        "board_hash_before": board_sha256_before,
        "board_hash_after": board_sha256_after,
        "restore_tool": "restore_pcb_checkpoint",
        "restore_guidance": _restore_guidance(
            checkpoint_id,
            pcb_path,
            status=status,
            remaining_ids=remaining_ids,
        ),
    }


def _no_checkpoint_fields(
    pcb_path: str | None = None, *, status: str = "validation_error"
) -> dict[str, Any]:
    current = _current_board_sha(pcb_path)
    return _checkpoint_fields(
        checkpoint_id=None,
        checkpoint_sha256=None,
        board_sha256_before=current,
        board_sha256_after=current,
        pcb_path=pcb_path,
        status=status,
    )


def _execute_early_payload(
    reason: str,
    error: str,
    *,
    plan_id: Any = None,
    pcb_path: str | None = None,
    plan: _RoutePlan | None = None,
) -> dict[str, Any]:
    executed_ids = sorted(plan.executed) if plan is not None else []
    remaining_ids = _execution_remaining_ids(plan, executed_ids)
    payload: dict[str, Any] = {
        "success": False,
        "error": error,
        "reason": reason,
        "written": False,
        "results": [],
    }
    if plan_id is not None:
        payload["plan_id"] = plan_id
    if pcb_path is not None:
        payload["pcb_path"] = pcb_path
    if plan is not None:
        payload["edge_clearance_mm"] = float(plan.edge_clearance_mm)
    payload.update(_no_checkpoint_fields(pcb_path, status=reason))
    payload.update(
        _execution_id_aliases(
            written_ids=[],
            failed_ids=[],
            skipped_ids=[],
            executed_ids=executed_ids,
            remaining_ids=remaining_ids,
        )
    )
    return payload


def _execution_id_aliases(
    *,
    written_ids: list[str],
    failed_ids: list[str],
    skipped_ids: list[str],
    executed_ids: list[str],
    remaining_ids: list[str],
) -> dict[str, Any]:
    return {
        "written_subnets": list(written_ids),
        "failed_subnets": list(failed_ids),
        "skipped_subnets": list(skipped_ids),
        "written_ids": list(written_ids),
        "failed_ids": list(failed_ids),
        "skipped_ids": list(skipped_ids),
        "executed_subnet_ids": list(executed_ids),
        "remaining_subnet_ids": list(remaining_ids),
        "remaining_ids": list(remaining_ids),
    }


def _enrich_execution_results(
    plan: _RoutePlan, results: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Attach linked plan hotspots/pads/refs to actionable failure results."""
    if not any(record.get("status") in _ACTIONABLE_FAILURE_STATUSES for record in results):
        return results
    entries_by_id = {
        str(entry["subnet_id"]): entry
        for entry in plan.entries
        if isinstance(entry, dict) and isinstance(entry.get("subnet_id"), str)
    }
    try:
        all_hotspots = _hotspot_report(
            plan.assignment, plan.map_payload, None, entries=plan.entries
        )
    except Exception:  # noqa: BLE001 - evidence enrichment must not mask the result
        all_hotspots = []
    for record in results:
        if record.get("status") not in _ACTIONABLE_FAILURE_STATUSES:
            continue
        entry = entries_by_id.get(str(record.get("subnet_id", "")))
        if entry is None:
            continue
        net = str(record.get("net", entry.get("net", "")))
        refs: set[str] = set()
        for endpoint_key in ("from", "to"):
            endpoint = entry.get(endpoint_key)
            if isinstance(endpoint, dict):
                ref = str(endpoint.get("ref", ""))
                if ref and not ref.startswith("#"):
                    refs.add(ref)
        linked = [
            hotspot
            for hotspot in all_hotspots
            if net in hotspot.get("affected_nets", [])
            or bool(refs & set(hotspot.get("nearby_refs", [])))
        ]
        context = _entry_failure_context(entry, hotspots=linked)
        record["failure_context"] = context
        record["hotspots"] = context["hotspots"]
        record["pads"] = context["pads"]
        record["refs"] = context["refs"]
    return results


def _execute_conflict_payload(
    plan_id: str,
    pcb_path: str,
    results: list[dict[str, Any]],
    written_ids: list[str],
    failed_ids: list[str],
    skipped_ids: list[str],
    committed_any: bool,
    error: str,
    *,
    plan: _RoutePlan | None = None,
    checkpoint_id: str | None = None,
    checkpoint_sha256: str | None = None,
    board_sha256_before: str | None = None,
) -> dict[str, Any]:
    if plan is not None:
        _enrich_execution_results(plan, results)
    after_sha = _current_board_sha(pcb_path)
    executed_ids = sorted(set(plan.executed) | set(written_ids)) if plan is not None else []
    remaining_ids = _execution_remaining_ids(plan, executed_ids)
    payload: dict[str, Any] = {
        "success": False,
        "plan_id": plan_id,
        "pcb_path": pcb_path,
        "written": committed_any,
        "backup_path": _board_backup_path(pcb_path),
        "reason": "external_conflict",
        "error": error,
        "results": results,
    }
    if plan is not None:
        payload["edge_clearance_mm"] = float(plan.edge_clearance_mm)
    payload.update(
        _checkpoint_fields(
            checkpoint_id=checkpoint_id,
            checkpoint_sha256=checkpoint_sha256,
            board_sha256_before=board_sha256_before,
            board_sha256_after=after_sha,
            pcb_path=pcb_path,
            status="external_conflict",
            remaining_ids=remaining_ids,
        )
    )
    payload.update(
        _execution_id_aliases(
            written_ids=written_ids,
            failed_ids=failed_ids,
            skipped_ids=skipped_ids,
            executed_ids=executed_ids,
            remaining_ids=remaining_ids,
        )
    )
    return payload


@dataclass
class _StagedRouteLeg:
    """One routed plan leg validated against the pre-commit base board."""

    entry: dict[str, Any]
    sid: str
    net: str
    route_result: Any
    request: RouteRequest
    start_xy: tuple[float, float] | None
    end_xy: tuple[float, float] | None
    start_layer: str
    end_layer: str
    layers_used: list[str]


_STEINER_GROUP_RETRY_SUGGESTION = (
    "no leg of the synthetic Steiner branch was written; resolve the blocked/failed leg "
    "or override and retry the whole Steiner branch group together (all legs execute "
    "atomically), or replan with pcb_route_replan"
)


def _steiner_group_failure_result(
    entry: dict[str, Any],
    *,
    status: str,
    reason: str,
    reason_code: str,
    failure_kind: str,
    suggestion: str,
) -> dict[str, Any]:
    """Structured non-written result for a group-level Steiner refusal."""
    record = _execution_result_stub(
        entry,
        status,
        reason=reason,
        reason_code=reason_code,
        failure_kind=failure_kind,
        failure_category=reason_code,
    )
    record.update(
        _failure_action(
            status,
            category=reason_code,
            suggestion=suggestion,
            reason=reason,
            reason_code=reason_code,
            failure_kind=failure_kind,
        )
    )
    return record


def _steiner_group_aborted_result(
    entry: dict[str, Any],
    *,
    failing_sid: str,
    failing_status: str,
    failing_reason: str,
) -> dict[str, Any]:
    """Non-written sibling result for an aborted atomic Steiner branch."""
    reason = (
        "Steiner branch group aborted: no leg of this branch was written because sibling "
        f"{failing_sid!r} failed ({failing_status}: {failing_reason})"
    )
    return _steiner_group_failure_result(
        entry,
        status="route-failure",
        reason=reason,
        reason_code="steiner_branch_aborted",
        failure_kind="steiner-branch-aborted",
        suggestion=_STEINER_GROUP_RETRY_SUGGESTION,
    )


_STEINER_GROUP_OVERLAP_TOL_MM = 1e-3
_STEINER_GROUP_ENDPOINT_TOL_MM = 0.01
_STEINER_SHARED_TRUNK_TOL_MM = 1e-3


@dataclass
class _SteinerRouteStep:
    """One oriented copper step along a staged Steiner leg's route."""

    kind: str
    obj: Any
    p0: tuple[float, float] | None = None
    p1: tuple[float, float] | None = None
    layer: str | None = None
    to_layer: str | None = None
    length: float = 0.0


def _steiner_endpoint_layer(entry: dict[str, Any], role: str) -> str | None:
    """Return the planned copper layer of a plan entry endpoint."""
    path = entry.get("path")
    if not isinstance(path, list) or not path:
        return None
    node = path[0] if role == "from" else path[-1]
    if not isinstance(node, dict):
        return None
    layer = node.get("layer")
    return str(layer) if layer else None


def _steiner_group_shared_roots(
    entries: Sequence[dict[str, Any]],
) -> tuple[
    dict[str, list[tuple[tuple[str, str, float, float], str]]],
    dict[tuple[str, str, float, float], set[str]],
]:
    """Find synthetic ``#steiner`` roots shared by multiple branch legs.

    A shared root is a synthetic endpoint coordinate on the same net and
    endpoint layer used by at least two legs of the group.  The returned
    mapping is deliberately topology-derived from plan entries, never from
    geometry coincidences, so same-net copper that merely overlaps away from
    a common root is not exempted from the clearance audit.
    """
    root_legs: dict[tuple[str, str, float, float], set[str]] = {}
    rows: list[tuple[str, tuple[str, str, float, float], str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sid = str(entry.get("subnet_id", ""))
        net = str(entry.get("net", ""))
        for role in ("from", "to"):
            xy = _synthetic_endpoint_xy(entry.get(role))
            if xy is None:
                continue
            layer = _steiner_endpoint_layer(entry, role)
            if layer is None:
                continue
            key = (net, layer, round(float(xy[0]), 6), round(float(xy[1]), 6))
            root_legs.setdefault(key, set()).add(sid)
            rows.append((sid, key, role))
    shared_keys = {key for key, sids in root_legs.items() if len(sids) >= 2}
    by_sid: dict[str, list[tuple[tuple[str, str, float, float], str]]] = {}
    for sid, key, role in rows:
        if key in shared_keys:
            by_sid.setdefault(sid, []).append((key, role))
    return by_sid, {key: root_legs[key] for key in shared_keys}


def _steiner_arc_geometry(
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
) -> tuple[tuple[float, float], float, float, float] | None:
    """Return ``(center, radius, start_angle, signed_sweep)`` for an arc."""
    try:
        center = ArcSeg(start=start, mid=mid, end=end, radius=0.0).center()
        radius = math.hypot(start[0] - center[0], start[1] - center[1])
        if radius < 1e-9:
            return None
        sweep = ArcSeg(start=start, mid=mid, end=end, radius=radius).total_sweep()
    except (ValueError, ZeroDivisionError):
        return None
    if abs(sweep) <= 1e-12:
        return None
    angle = math.atan2(start[1] - center[1], start[0] - center[0])
    return center, radius, angle, sweep


def _steiner_route_path_steps(
    route_result: Any,
    start_xy: tuple[float, float] | None,
    end_xy: tuple[float, float] | None,
    start_layer: str,
    end_layer: str,
) -> list[_SteinerRouteStep] | None:
    """Linearize one route result from its start endpoint to its end endpoint.

    Degenerate zero-length/sub-tolerance tracks and arcs are skipped rather
    than disabling trimming for the whole leg.  Returns ``None`` for
    disconnected, branched, ambiguous, self-overlapping or all-degenerate
    route geometry; those shapes are left untouched so the combined clearance
    audit can reject residual positive-length same-net overlaps.
    """
    if start_xy is None or end_xy is None:
        return None
    tol = _STEINER_SHARED_TRUNK_TOL_MM
    nodes: list[tuple[str, float, float]] = []
    adjacency: list[list[tuple[str, int]]] = []

    def add_node(layer: str, x: float, y: float) -> int:
        for index, (node_layer, nx, ny) in enumerate(nodes):
            if node_layer == layer and math.hypot(nx - x, ny - y) <= tol:
                return index
        index = len(nodes)
        nodes.append((layer, float(x), float(y)))
        adjacency.append([])
        return index

    track_items: list[tuple[str, Any, int, int, float]] = []
    via_items: list[tuple[Any, int, int]] = []

    def add_track(
        kind: str,
        obj: Any,
        start: tuple[float, float],
        end: tuple[float, float],
        layer: str,
        length: float,
    ) -> bool:
        """Add one usable track; return ``False`` for a degenerate skip."""
        if length <= tol:
            return False
        a = add_node(layer, start[0], start[1])
        b = add_node(layer, end[0], end[1])
        if a == b:
            return False
        index = len(track_items)
        track_items.append((kind, obj, a, b, length))
        adjacency[a].append(("track", index))
        adjacency[b].append(("track", index))
        return True

    for segment in route_result.segments:
        if segment.width <= 0:
            return None
        length = math.hypot(segment.x2 - segment.x1, segment.y2 - segment.y1)
        if not add_track(
            "segment",
            segment,
            (segment.x1, segment.y1),
            (segment.x2, segment.y2),
            str(segment.layer),
            length,
        ):
            continue
    for arc in route_result.arcs:
        if arc.width <= 0:
            return None
        arc_start = (float(arc.start[0]), float(arc.start[1]))
        arc_mid = (float(arc.mid[0]), float(arc.mid[1]))
        arc_end = (float(arc.end[0]), float(arc.end[1]))
        geom = _steiner_arc_geometry(arc_start, arc_mid, arc_end)
        if geom is None:
            if (
                math.hypot(arc_mid[0] - arc_start[0], arc_mid[1] - arc_start[1]) <= tol
                and math.hypot(arc_end[0] - arc_start[0], arc_end[1] - arc_start[1]) <= tol
            ):
                continue
            return None
        _center, radius, _angle, sweep = geom
        length = abs(sweep) * radius
        if not add_track(
            "arc",
            arc,
            arc_start,
            arc_end,
            str(arc.layer),
            length,
        ):
            continue
    for via in route_result.vias:
        layers = [str(layer) for layer in dict.fromkeys(via.layers)]
        if via.diameter <= 0 or len(layers) < 2:
            return None
        a = add_node(layers[0], via.x, via.y)
        b = add_node(layers[1], via.x, via.y)
        if a == b:
            return None
        index = len(via_items)
        via_items.append((via, a, b))
        adjacency[a].append(("via", index))
        adjacency[b].append(("via", index))

    def node_at(layer: str, xy: tuple[float, float] | None) -> int | None:
        if xy is None:
            return None
        for index, (node_layer, nx, ny) in enumerate(nodes):
            if node_layer == layer and math.hypot(nx - xy[0], ny - xy[1]) <= tol:
                return index
        return None

    start_node = node_at(start_layer, start_xy)
    end_node = node_at(end_layer, end_xy)
    if start_node is None or end_node is None or start_node == end_node:
        return None

    visited_tracks: set[int] = set()
    visited_vias: set[int] = set()
    steps: list[_SteinerRouteStep] = []
    current = start_node
    while current != end_node:
        choices = [
            (kind, index)
            for kind, index in adjacency[current]
            if (kind == "track" and index not in visited_tracks)
            or (kind == "via" and index not in visited_vias)
        ]
        if len(choices) != 1:
            return None
        kind, index = choices[0]
        if kind == "track":
            visited_tracks.add(index)
            step_kind, obj, a, b, length = track_items[index]
            other = b if a == current else a
            p0 = (nodes[current][1], nodes[current][2])
            p1 = (nodes[other][1], nodes[other][2])
            steps.append(
                _SteinerRouteStep(
                    kind=step_kind,
                    obj=obj,
                    p0=p0,
                    p1=p1,
                    layer=nodes[current][0],
                    length=length,
                )
            )
            current = other
        else:
            visited_vias.add(index)
            obj, a, b = via_items[index]
            other = b if a == current else a
            steps.append(
                _SteinerRouteStep(
                    kind="via",
                    obj=obj,
                    layer=nodes[current][0],
                    to_layer=nodes[other][0],
                )
            )
            current = other

    for kind, index in adjacency[current]:
        if kind == "track" and index not in visited_tracks:
            return None
        if kind == "via" and index not in visited_vias:
            return None
    if len(visited_tracks) != len(track_items) or len(visited_vias) != len(via_items):
        return None
    return steps


def _prune_degenerate_steiner_route_copper(route_result: Any) -> None:
    """Drop degenerate/sub-tolerance segments and arcs from staged copper.

    Zero-length or numerically tiny route pieces contribute no path coverage;
    removing them keeps path linearization working and keeps them out of the
    committed board and per-leg written result metadata.  Non-degenerate
    invalid geometry is left in place for the clearance/validation audits.
    """
    tol = _STEINER_SHARED_TRUNK_TOL_MM
    route_result.segments = [
        segment
        for segment in route_result.segments
        if math.hypot(segment.x2 - segment.x1, segment.y2 - segment.y1) > tol
    ]
    arcs: list[Any] = []
    for arc in route_result.arcs:
        arc_start = (float(arc.start[0]), float(arc.start[1]))
        arc_mid = (float(arc.mid[0]), float(arc.mid[1]))
        arc_end = (float(arc.end[0]), float(arc.end[1]))
        if (
            math.hypot(arc_mid[0] - arc_start[0], arc_mid[1] - arc_start[1]) <= tol
            and math.hypot(arc_end[0] - arc_start[0], arc_end[1] - arc_start[1]) <= tol
        ):
            continue
        geom = _steiner_arc_geometry(arc_start, arc_mid, arc_end)
        if geom is not None:
            _center, radius, _angle, sweep = geom
            if abs(sweep) * radius <= tol:
                continue
        arcs.append(arc)
    route_result.arcs = arcs


def _reverse_steiner_route_steps(
    steps: Sequence[_SteinerRouteStep],
) -> list[_SteinerRouteStep]:
    """Return the same copper steps oriented from the route end to its start."""
    reversed_steps: list[_SteinerRouteStep] = []
    for step in reversed(steps):
        if step.kind == "via":
            reversed_steps.append(
                _SteinerRouteStep(
                    kind="via",
                    obj=step.obj,
                    layer=step.to_layer,
                    to_layer=step.layer,
                )
            )
        else:
            reversed_steps.append(
                _SteinerRouteStep(
                    kind=step.kind,
                    obj=step.obj,
                    p0=step.p1,
                    p1=step.p0,
                    layer=step.layer,
                    length=step.length,
                )
            )
    return reversed_steps


def _steiner_vias_identical(first: Any, second: Any) -> bool:
    """Return True when two staged vias have identical same-net geometry."""
    tol = _STEINER_SHARED_TRUNK_TOL_MM
    return (
        first.net == second.net
        and math.hypot(float(first.x) - float(second.x), float(first.y) - float(second.y)) <= tol
        and abs(float(first.diameter) - float(second.diameter)) <= tol
        and abs(float(first.drill) - float(second.drill)) <= tol
        and set(first.layers) == set(second.layers)
    )


def _covered_straight_step_length(
    step: _SteinerRouteStep,
    existing_segments: Sequence[Any],
) -> float:
    """Return the prefix length of a straight step covered by existing copper."""
    tol = _STEINER_SHARED_TRUNK_TOL_MM
    seg = step.obj
    if step.p0 is None or step.p1 is None:
        return 0.0
    x1, y1 = step.p0
    x2, y2 = step.p1
    length = step.length
    if length <= tol:
        return 0.0
    ux = (x2 - x1) / length
    uy = (y2 - y1) / length
    intervals: list[tuple[float, float]] = []
    for existing in existing_segments:
        if (
            existing.net != seg.net
            or existing.layer != seg.layer
            or abs(float(existing.width) - float(seg.width)) > tol
        ):
            continue
        existing_length = math.hypot(existing.x2 - existing.x1, existing.y2 - existing.y1)
        if existing_length <= tol:
            continue
        perp_a = abs((existing.x1 - x1) * uy - (existing.y1 - y1) * ux)
        perp_b = abs((existing.x2 - x1) * uy - (existing.y2 - y1) * ux)
        if max(perp_a, perp_b) > tol:
            continue
        t1 = (existing.x1 - x1) * ux + (existing.y1 - y1) * uy
        t2 = (existing.x2 - x1) * ux + (existing.y2 - y1) * uy
        lo = max(0.0, min(t1, t2))
        hi = min(length, max(t1, t2))
        if hi - lo > 1e-9:
            intervals.append((lo, hi))
    if not intervals:
        return 0.0
    intervals.sort()
    covered = 0.0
    for lo, hi in intervals:
        if lo > covered + tol:
            break
        if hi > covered:
            covered = hi
    return min(covered, length)


def _covered_arc_step_length(
    step: _SteinerRouteStep,
    existing_arcs: Sequence[Any],
) -> float:
    """Return the prefix length of an arc step covered by existing copper."""
    tol = _STEINER_SHARED_TRUNK_TOL_MM
    arc = step.obj
    if step.p0 is None or step.p1 is None:
        return 0.0
    geom = _steiner_arc_geometry(step.p0, arc.mid, step.p1)
    if geom is None:
        return 0.0
    center, radius, start_angle, sweep = geom
    sign = 1.0 if sweep >= 0 else -1.0
    length = step.length
    circumference = 2.0 * math.pi * radius
    intervals: list[tuple[float, float]] = []
    for existing in existing_arcs:
        if (
            existing.net != arc.net
            or existing.layer != arc.layer
            or abs(float(existing.width) - float(arc.width)) > tol
        ):
            continue
        egeom = _steiner_arc_geometry(existing.start, existing.mid, existing.end)
        if egeom is None:
            continue
        ecenter, eradius, estart, esweep = egeom
        if math.hypot(ecenter[0] - center[0], ecenter[1] - center[1]) > tol:
            continue
        if abs(eradius - radius) > tol:
            continue
        esign = 1.0 if esweep >= 0 else -1.0
        existing_length = abs(esweep) * radius
        delta = ((estart - start_angle) * sign) % (2.0 * math.pi)
        t_start = delta / (2.0 * math.pi) * circumference
        if esign * sign > 0:
            lo = t_start
            hi = t_start + existing_length
        else:
            lo = t_start - existing_length
            hi = t_start
        for shift in (-circumference, 0.0, circumference):
            ilo = max(0.0, lo + shift)
            ihi = min(length, hi + shift)
            if ihi - ilo > 1e-9:
                intervals.append((ilo, ihi))
    if not intervals:
        return 0.0
    intervals.sort()
    covered = 0.0
    for lo, hi in intervals:
        if lo > covered + tol:
            break
        if hi > covered:
            covered = hi
    return min(covered, length)


def _steiner_shared_trunk_prefix(
    steps: Sequence[_SteinerRouteStep],
    existing_segments: Sequence[Any],
    existing_arcs: Sequence[Any],
    existing_vias: Sequence[Any],
) -> tuple[float, set[int]]:
    """Covered prefix length and duplicate-via identities from one root."""
    tol = _STEINER_SHARED_TRUNK_TOL_MM
    covered = 0.0
    removed_vias: set[int] = set()
    for step in steps:
        if step.kind == "via":
            if any(_steiner_vias_identical(step.obj, other) for other in existing_vias):
                removed_vias.add(id(step.obj))
                continue
            break
        if step.kind == "segment":
            step_covered = _covered_straight_step_length(step, existing_segments)
        else:
            step_covered = _covered_arc_step_length(step, existing_arcs)
        if step_covered <= 1e-9:
            break
        if step_covered < step.length - tol:
            covered += step_covered
            break
        covered += step.length
    return covered, removed_vias


def _crop_steiner_route_step(
    step: _SteinerRouteStep,
    local_start: float,
    local_end: float,
) -> Any:
    """Return a segment/arc cropped to ``[local_start, local_end]`` along it."""
    tol = _STEINER_SHARED_TRUNK_TOL_MM
    obj = step.obj
    length = step.length
    if step.p0 is None or step.p1 is None:
        return None
    if step.kind == "segment":
        x1, y1 = step.p0
        x2, y2 = step.p1
        ux = (x2 - x1) / length
        uy = (y2 - y1) / length
        a = max(0.0, min(length, local_start))
        b = max(0.0, min(length, local_end))
        sx, sy = (x1, y1) if a <= tol else (x1 + ux * a, y1 + uy * a)
        ex, ey = (x2, y2) if b >= length - tol else (x1 + ux * b, y1 + uy * b)
        return OutputSegment(
            x1=sx,
            y1=sy,
            x2=ex,
            y2=ey,
            width=obj.width,
            layer=obj.layer,
            net=obj.net,
        )
    geom = _steiner_arc_geometry(step.p0, obj.mid, step.p1)
    if geom is None:
        return None
    center, radius, start_angle, sweep = geom
    sign = 1.0 if sweep >= 0 else -1.0
    a = max(0.0, min(length, local_start))
    b = max(0.0, min(length, local_end))

    def point_at(distance: float) -> tuple[float, float]:
        if distance <= tol:
            return step.p0
        if distance >= length - tol:
            return step.p1
        angle = start_angle + sign * (distance / radius)
        return (
            center[0] + radius * math.cos(angle),
            center[1] + radius * math.sin(angle),
        )

    return OutputArc(
        start=point_at(a),
        mid=point_at((a + b) / 2.0),
        end=point_at(b),
        width=obj.width,
        layer=obj.layer,
        net=obj.net,
    )


def _steiner_via_sites_for_retained_vias(
    via_sites: Any,
    original_vias: Sequence[Any],
    retained_vias: Sequence[Any],
) -> list[Any]:
    """Filter ``via_sites`` to sites matching retained vias after trim.

    Sites are matched deterministically to original vias by position, then
    matching ``to_layer``, then original order.  Sites that match a removed
    via are dropped; retained sites and unrecognised sites (for example
    pair-route boundary metadata whose position is not a via centre) are
    preserved.  Missing/empty ``via_sites`` yields an empty list.
    """
    sites = list(via_sites or ())
    if not sites:
        return []
    retained_ids = {id(via) for via in retained_vias}
    matched: set[int] = set()
    filtered: list[Any] = []
    for site in sites:
        matched_index: int | None = None
        pos = site.get("pos") if isinstance(site, dict) else None
        if isinstance(pos, (list, tuple)) and len(pos) >= 2:
            sx = round(float(pos[0]), 6)
            sy = round(float(pos[1]), 6)
            to_layer = site.get("to_layer")
            candidates = [
                index
                for index, via in enumerate(original_vias)
                if index not in matched
                and round(float(via.x), 6) == sx
                and round(float(via.y), 6) == sy
            ]
            if candidates and to_layer is not None:
                layer_matches = [
                    index
                    for index in candidates
                    if str(to_layer) in {str(layer) for layer in original_vias[index].layers}
                ]
                if layer_matches:
                    candidates = layer_matches
            if candidates:
                matched_index = candidates[0]
                matched.add(matched_index)
        if matched_index is not None and id(original_vias[matched_index]) not in retained_ids:
            continue
        filtered.append(site)
    return filtered


def _trim_steiner_group_shared_root_copper(
    staged: _StagedRouteLeg,
    prior_legs: Sequence[_StagedRouteLeg],
    shared_roots_by_sid: dict[str, list[tuple[tuple[str, str, float, float], str]]],
    root_legs: dict[tuple[str, str, float, float], set[str]],
) -> None:
    """Trim duplicate shared-root trunk copper from one newly staged leg.

    Only a prefix starting at a synthetic ``#steiner`` root shared by
    distinct group legs (same net and layer) is removed, and only while
    previously staged sibling track copper on the same net/layer/width
    covers it from that root.  Any overlap beyond the divergence point,
    within one leg, with base-board copper, or between legs without a shared
    root stays in place for ``_steiner_group_clearance_error`` to reject.
    Identical same-net vias (same position, diameter, drill and layer set)
    along the trimmed shared prefix are dropped from the later leg too, and
    the leg's ``via_sites``/``layers_used`` metadata is updated to describe
    only its remaining copper.
    """
    if not prior_legs:
        return
    roots = shared_roots_by_sid.get(staged.sid, [])
    if not roots:
        return
    tol = _STEINER_SHARED_TRUNK_TOL_MM
    steps = _steiner_route_path_steps(
        staged.route_result,
        staged.start_xy,
        staged.end_xy,
        staged.start_layer,
        staged.end_layer,
    )
    if steps is None:
        return
    total_length = sum(step.length for step in steps if step.kind != "via")
    if total_length <= tol:
        return

    cut_start = 0.0
    cut_end = 0.0
    removed_vias: set[int] = set()
    endpoint_tol = _STEINER_GROUP_ENDPOINT_TOL_MM
    for key, role in roots:
        prior_sids = root_legs.get(key, set()) - {staged.sid}
        relevant = [leg for leg in prior_legs if leg.sid in prior_sids]
        if not relevant:
            continue
        if role == "from":
            if (
                staged.start_xy is None
                or math.hypot(
                    float(staged.start_xy[0]) - float(key[2]),
                    float(staged.start_xy[1]) - float(key[3]),
                )
                > endpoint_tol
            ):
                continue
            oriented = steps
        else:
            if (
                staged.end_xy is None
                or math.hypot(
                    float(staged.end_xy[0]) - float(key[2]),
                    float(staged.end_xy[1]) - float(key[3]),
                )
                > endpoint_tol
            ):
                continue
            oriented = _reverse_steiner_route_steps(steps)
        existing_segments = [segment for leg in relevant for segment in leg.route_result.segments]
        existing_arcs = [arc for leg in relevant for arc in leg.route_result.arcs]
        existing_vias = [via for leg in relevant for via in leg.route_result.vias]
        covered, duplicate_vias = _steiner_shared_trunk_prefix(
            oriented,
            existing_segments,
            existing_arcs,
            existing_vias,
        )
        if role == "from":
            cut_start = max(cut_start, covered)
        else:
            cut_end = max(cut_end, covered)
        removed_vias.update(duplicate_vias)

    if cut_start <= tol and cut_end <= tol and not removed_vias:
        return
    if cut_start + cut_end >= total_length - tol:
        # The whole new leg duplicates sibling copper; leave it untouched so
        # the combined clearance audit reports it as a genuine overlap.
        return

    keep_start = cut_start
    keep_end = total_length - cut_end
    new_segments: list[OutputSegment] = []
    new_arcs: list[OutputArc] = []
    new_vias: list[OutputVia] = []
    new_layers: list[str] = []
    remaining_track = 0.0
    cursor = 0.0

    def _record_layer(layer: Any) -> None:
        text = str(layer) if layer else ""
        if text and text not in new_layers:
            new_layers.append(text)

    for step in steps:
        if step.kind == "via":
            if id(step.obj) in removed_vias:
                continue
            new_vias.append(step.obj)
            _record_layer(step.layer)
            _record_layer(step.to_layer)
            continue
        length = step.length
        step_start = cursor
        cursor += length
        local_start = max(0.0, keep_start - step_start)
        local_end = min(length, keep_end - step_start)
        if local_end - local_start <= tol:
            continue
        remaining_track += local_end - local_start
        if local_start <= tol and local_end >= length - tol:
            cropped = step.obj
        else:
            cropped = _crop_steiner_route_step(step, local_start, local_end)
            if cropped is None:
                return
        if step.kind == "segment":
            new_segments.append(cropped)
        else:
            new_arcs.append(cropped)
        _record_layer(step.layer)
    if remaining_track <= tol:
        return
    original_vias = list(staged.route_result.vias)
    staged.route_result.segments = new_segments
    staged.route_result.arcs = new_arcs
    staged.route_result.vias = new_vias
    staged.route_result.via_sites = _steiner_via_sites_for_retained_vias(
        getattr(staged.route_result, "via_sites", None),
        original_vias,
        new_vias,
    )
    staged.layers_used = list(new_layers)
    staged.route_result.layers_used = list(new_layers)


def _apply_route_result_to_data(data: list, route_result: Any) -> None:
    """Append one staged route's copper and shove displacements in place."""
    for segment in route_result.segments:
        data.append(_segment_to_sexp(segment))
    for arc in route_result.arcs:
        data.append(_arc_to_sexp(arc))
    for via in route_result.vias:
        data.append(_via_to_sexp(via))
    _apply_shoved_tracks(data, route_result.moved_pairs)


def _stage_steiner_group_legs(
    plan: _RoutePlan,
    group_selected: list[dict[str, Any]],
    overrides: dict[str, dict[str, Any]],
    current_data: list,
    cancel: CancelToken,
) -> tuple[list[_StagedRouteLeg], list, dict[str, Any] | None, str]:
    """Route and stage a Steiner group sequentially on a working snapshot.

    Every leg sees the copper and shove displacements staged by the
    previous legs in the same in-memory board snapshot.  Nothing is saved
    here; the caller commits the accumulated ``working_data`` once.  A leg
    whose synthetic ``#steiner`` root is shared with sibling legs has its
    duplicated initial trunk copper trimmed/deduplicated before it is
    applied, so the shared trunk is written exactly once while genuine
    same-net overlaps remain for the combined clearance audit.  A leg that
    has no usable copper left after degenerate/sub-tolerance geometry is
    pruned is rejected atomically before any write, even if existing
    same-net copper already connects its endpoints.
    """
    working_data = list(current_data)
    staged_legs: list[_StagedRouteLeg] = []
    shared_roots_by_sid, root_legs = _steiner_group_shared_roots(group_selected)
    for member in group_selected:
        member_sid = str(member.get("subnet_id", ""))
        staged, leg_failure = _route_plan_entry_stage(
            plan,
            member,
            overrides.get(member_sid),
            working_data,
            cancel,
            snapshot_vias=True,
        )
        if leg_failure is None and staged is None:
            leg_failure = _execution_result_stub(
                member,
                "route-failure",
                reason="routing stage returned no staged result for a Steiner branch leg",
                failure_kind="internal-error",
            )
        if leg_failure is not None:
            return staged_legs, working_data, leg_failure, member_sid
        if staged is None:  # pragma: no cover - guarded above; explicit for type narrowing
            return staged_legs, working_data, None, member_sid
        _prune_degenerate_steiner_route_copper(staged.route_result)
        _trim_steiner_group_shared_root_copper(
            staged,
            staged_legs,
            shared_roots_by_sid,
            root_legs,
        )
        if (
            not staged.route_result.segments
            and not staged.route_result.arcs
            and not staged.route_result.vias
        ):
            leg_failure = _steiner_group_failure_result(
                member,
                status="route-failure",
                reason=(
                    f"Steiner branch leg {member_sid!r} produced no usable copper "
                    "after dropping zero-length/sub-tolerance geometry; "
                    "no leg of this branch was written"
                ),
                reason_code="steiner_branch_aborted",
                failure_kind="steiner-branch-empty-leg",
                suggestion=_STEINER_GROUP_RETRY_SUGGESTION,
            )
            return staged_legs, working_data, leg_failure, member_sid
        staged_legs.append(staged)
        _apply_route_result_to_data(working_data, staged.route_result)
    return staged_legs, working_data, None, ""


def _steiner_group_staged_ids_error(
    expected_sids: Sequence[str], staged_legs: Sequence[_StagedRouteLeg]
) -> str | None:
    """Require the staged legs to match the expected group legs exactly."""
    expected = [str(sid) for sid in expected_sids]
    expected_set = set(expected)
    staged = [str(leg.sid) for leg in staged_legs]
    counts: dict[str, int] = {}
    for sid in staged:
        counts[sid] = counts.get(sid, 0) + 1
    duplicates = sorted(sid for sid, count in counts.items() if count > 1)
    missing = [sid for sid in expected if sid not in counts]
    extra = [sid for sid in staged if sid not in expected_set]
    if not duplicates and not missing and not extra:
        return None
    parts: list[str] = []
    if missing:
        parts.append(f"missing staged leg(s): {', '.join(missing)}")
    if extra:
        parts.append(f"unexpected staged leg(s): {', '.join(sorted(set(extra)))}")
    if duplicates:
        parts.append(f"duplicate staged leg(s): {', '.join(duplicates)}")
    return (
        "Steiner branch staging does not cover the complete group: "
        + "; ".join(parts)
        + "; no leg of this branch was written"
    )


def _steiner_group_plan_points(
    pcb_path: str,
    data: list,
    entries: Sequence[dict[str, Any]],
) -> tuple[dict[str, list[tuple[float, float, str, frozenset[str], str]]], str | None]:
    """Resolve plan group endpoints with their anchor and allowed copper layers.

    Each point is ``(x, y, path_layer, allowed_layers, label)``.  Real pads
    use every copper layer their resolved pad carries (for example all
    copper layers of a through-hole pad), while synthetic ``#steiner``
    points use the path endpoint's layer.  A via at the point can still
    join another layer through the separate same-net via support check.
    """
    points_by_net: dict[str, list[tuple[float, float, str, frozenset[str], str]]] = {}
    geom: Any = None
    for entry in entries:
        if not isinstance(entry, dict):
            return {}, "Steiner branch plan entry is not a dict"
        sid = str(entry.get("subnet_id", ""))
        net = str(entry.get("net", ""))
        path = entry.get("path") if isinstance(entry.get("path"), list) else []
        for key, path_index in (("from", 0), ("to", -1)):
            endpoint = entry.get(key)
            if not isinstance(endpoint, dict):
                return {}, f"Steiner branch plan entry {sid!r} is missing its {key} endpoint"
            layer: str | None = None
            node = path[path_index] if path and -len(path) <= path_index < len(path) else None
            if isinstance(node, dict) and node.get("layer"):
                layer = str(node["layer"])
            xy = _virtual_endpoint(endpoint)
            if xy is None:
                ref = str(endpoint.get("ref", ""))
                pad_name = str(endpoint.get("pad", ""))
                center = _find_pad_center(data, ref, pad_name, layer, net=net)
                if center is None and layer is not None:
                    center = _find_pad_center(data, ref, pad_name, net=net)
                if center is None:
                    return (
                        {},
                        f"Steiner branch plan endpoint {ref}/{pad_name} for {sid!r} "
                        "cannot be resolved on the final board",
                    )
                xy = (float(center[0]), float(center[1]))
                if geom is None:
                    geom = _build_geometry(pcb_path, data)
                pad_layers: set[str] = set()
                for pad in geom.pads.get(net, ()):
                    if (
                        pad.ref == ref
                        and pad.number == pad_name
                        and math.hypot(pad.x - xy[0], pad.y - xy[1])
                        <= _STEINER_GROUP_ENDPOINT_TOL_MM
                    ):
                        pad_layers.update(pad.layers)
                allowed_layers = frozenset(pad_layers) if pad_layers else frozenset({layer})
            else:
                allowed_layers = frozenset({layer})
            if layer is None:
                return (
                    {},
                    f"Steiner branch plan endpoint {key} for {sid!r} has no copper layer",
                )
            points_by_net.setdefault(net, []).append(
                (float(xy[0]), float(xy[1]), layer, allowed_layers, f"{sid}:{key}")
            )
    return points_by_net, None


def _route_arc_line(
    start: tuple[float, float], mid: tuple[float, float], end: tuple[float, float]
) -> Any:
    try:
        center = ArcSeg(start=start, mid=mid, end=end, radius=0.0).center()
        radius = math.hypot(start[0] - center[0], start[1] - center[1])
        if radius < 1e-9:
            return None
        points = ArcSeg(start=start, mid=mid, end=end, radius=radius).as_polyline(n=16)
    except (ValueError, ZeroDivisionError):
        return None
    if len(points) < 2:
        return None
    return LineString(points)


def _steiner_group_clearance_error(
    pcb_path: str,
    staged_legs: Sequence[_StagedRouteLeg],
    final_data: list,
    base_data: list | None,
    clearance_mm: float,
) -> str | None:
    """Defense-in-depth combined clearance/overlap audit of group copper.

    Shared-root trunk copper was already trimmed/deduplicated from later
    sibling legs during staging, so residual positive-length collinear
    same-net track/arc overlap here is a genuine defect (self-overlap or
    doubling-back, overlap after divergence, duplicate injected copper, or
    overlap with base-board copper) and is rejected atomically.  Duplicate
    identical same-net vias in staged group copper are rejected too.
    Zero-length point contacts (perpendicular crossings or T-junctions) are
    not positive-length overlaps and are outside this overlap audit.
    Foreign-net clearance obstacles are audited unchanged.
    """
    segments: list[Any] = []
    arcs: list[Any] = []
    vias: list[Any] = []
    for leg in staged_legs:
        segments.extend(leg.route_result.segments)
        arcs.extend(leg.route_result.arcs)
        vias.extend(leg.route_result.vias)
    if not segments and not arcs and not vias:
        return None

    geom = _build_geometry(pcb_path, final_data)
    copper_layers = geom.copper_layers
    world = build_world_model(pcb_path, data=final_data)

    via_layers_by_key: dict[tuple[str, float, float], frozenset[str]] = {}
    for net_vias in geom.vias.values():
        for via in net_vias:
            via_layers_by_key[(via.net, round(via.x, 6), round(via.y, 6))] = _via_contact_layers(
                via.layers, copper_layers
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
        return _via_contact_layers(tuple(obs.layers), copper_layers)

    obstacles_by_layer: dict[str, list[Any]] = {}
    for obs in world.obstacles:
        for layer in _obstacle_layers(obs):
            obstacles_by_layer.setdefault(layer, []).append(obs)

    new_shapes = _new_copper_shapes(segments, arcs, vias, copper_layers)
    for net, layer, kind, shape in new_shapes:
        for obs in obstacles_by_layer.get(layer, ()):
            if net and obs.net == net:
                continue
            distance = float(shape.distance(obs.shape))
            intersects = bool(shape.intersects(obs.shape))
            if not intersects and distance >= float(clearance_mm) - 1e-9:
                continue
            if intersects and not shape.intersection(obs.shape).is_empty:
                point = shape.intersection(obs.shape).representative_point()
                x, y = float(point.x), float(point.y)
            else:
                p_new, _ = nearest_points(shape, obs.shape)
                x, y = float(p_new.x), float(p_new.y)
            obs_desc = obs.kind if obs.net is None else f"{obs.kind} (net {obs.net})"
            return (
                "combined group clearance check failed: "
                f"net {net!r} new {kind} overlaps or comes within {distance:.4f} mm of "
                f"foreign {obs_desc} at ({round(x, 4)}, {round(y, 4)}) on {layer} "
                f"(requires {clearance_mm} mm clearance); no leg of this branch was written"
            )

    new_lines: list[tuple[str, str, Any]] = []
    for seg in segments:
        if seg.width <= 0 or math.hypot(seg.x2 - seg.x1, seg.y2 - seg.y1) <= 1e-9:
            continue
        new_lines.append((seg.net, seg.layer, LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])))
    for arc in arcs:
        if arc.width <= 0:
            continue
        line = _route_arc_line(arc.start, arc.mid, arc.end)
        if line is not None:
            new_lines.append((arc.net, arc.layer, line))

    def _overlap_error(net: str, layer: str, first: Any, second: Any, source: str) -> str | None:
        if first.is_empty or second.is_empty:
            return None
        intersection = first.intersection(second)
        if intersection.is_empty:
            return None
        overlap = float(intersection.length)
        if overlap <= _STEINER_GROUP_OVERLAP_TOL_MM:
            return None
        point = intersection.representative_point()
        return (
            "combined group clearance check failed: "
            f"net {net!r} has duplicate/overlapping same-net track copper on {layer} "
            f"({source}, overlap {overlap:.4f} mm at "
            f"({round(float(point.x), 4)}, {round(float(point.y), 4)})); "
            "no leg of this branch was written"
        )

    for i, (net_a, layer_a, line_a) in enumerate(new_lines):
        for j in range(i + 1, len(new_lines)):
            net_b, layer_b, line_b = new_lines[j]
            if net_a != net_b or layer_a != layer_b:
                continue
            err = _overlap_error(net_a, layer_a, line_a, line_b, "group legs")
            if err is not None:
                return err

    for i, via in enumerate(vias):
        if via.diameter <= 0:
            continue
        for other in vias[i + 1 :]:
            if not _steiner_vias_identical(via, other):
                continue
            layers_text = "/".join(str(layer) for layer in via.layers)
            return (
                "combined group clearance check failed: "
                f"net {via.net!r} has duplicate same-net via copper at "
                f"({round(float(via.x), 4)}, {round(float(via.y), 4)}) "
                f"on {layers_text}; no leg of this branch was written"
            )

    if base_data is not None:
        base_geom = _build_geometry(pcb_path, base_data)
        base_lines: dict[tuple[str, str], list[Any]] = {}
        for net, net_segments in base_geom.segments.items():
            for seg in net_segments:
                if (
                    seg.width <= 0
                    or math.hypot(seg.end[0] - seg.start[0], seg.end[1] - seg.start[1]) <= 1e-9
                ):
                    continue
                base_lines.setdefault((net, seg.layer), []).append(LineString([seg.start, seg.end]))
        for net, net_arcs in base_geom.arcs.items():
            for arc in net_arcs:
                if arc.width <= 0:
                    continue
                line = _route_arc_line(arc.start, arc.mid, arc.end)
                if line is not None:
                    base_lines.setdefault((net, arc.layer), []).append(line)
        for net, layer, line in new_lines:
            for existing in base_lines.get((net, layer), ()):
                err = _overlap_error(net, layer, line, existing, "group leg vs existing copper")
                if err is not None:
                    return err

    return None


def _steiner_group_dangling_error(
    pcb_path: str,
    staged_legs: Sequence[_StagedRouteLeg],
    final_data: list,
    plan_entries: Sequence[dict[str, Any]],
    *,
    wrong_layer_only: bool = False,
) -> str | None:
    """Reject any free end on newly staged group track/arc copper.

    Expected plan endpoints carry their allowed copper layers.  A generated
    segment/arc endpoint is only accepted at a planned point when its own
    layer is allowed there (or it is otherwise supported by same-net copper
    on that layer, including a via that legitimately joins layers).
    ``wrong_layer_only`` restricts the scan to endpoints that coincide with
    a planned point but use a disallowed layer, allowing the group precommit
    check to reject the wrong-layer anchor before any checkpoint/write while
    keeping ordinary dangling detection in the branch-level postcheck.
    """
    points_by_net, err = _steiner_group_plan_points(pcb_path, final_data, plan_entries)
    if err is not None:
        return f"post-write connectivity check failed: {err}"
    geom = _build_geometry(pcb_path, final_data)

    def _round_xy(xy: tuple[float, float]) -> tuple[float, float]:
        return (round(float(xy[0]), 6), round(float(xy[1]), 6))

    def _supported(
        net: str,
        layer: str,
        x: float,
        y: float,
        expected: Sequence[tuple[float, float, frozenset[str], str]],
        *,
        skip_segment: tuple[str, str, tuple[float, float], tuple[float, float], float]
        | None = None,
        skip_arc: tuple[
            str, str, tuple[float, float], tuple[float, float], tuple[float, float], float
        ]
        | None = None,
    ) -> bool:
        for ex, ey, allowed_layers, _label in expected:
            if (
                layer in allowed_layers
                and math.hypot(x - ex, y - ey) <= _STEINER_GROUP_ENDPOINT_TOL_MM
            ):
                return True
        point = Point(x, y)
        for pad in geom.pads.get(net, ()):
            if layer not in pad.layers:
                continue
            if pad.contains(x, y):
                return True
            copper = _pad_copper(pad)
            if copper is not None and copper.distance(point) <= _STEINER_GROUP_ENDPOINT_TOL_MM:
                return True
        for via in geom.vias.get(net, ()):
            span = _via_span_layers(via.layers, geom.copper_layers)
            if layer not in span or via.diameter <= 0:
                continue
            if (
                math.hypot(x - via.x, y - via.y)
                <= via.diameter / 2.0 + _STEINER_GROUP_ENDPOINT_TOL_MM
            ):
                return True
        for pour_layer, shape in _pour_shapes(geom.pours.get(net, [])):
            if pour_layer == layer and shape.distance(point) <= _STEINER_GROUP_ENDPOINT_TOL_MM:
                return True
        for other in geom.segments.get(net, ()):
            if other.layer != layer:
                continue
            key = (
                other.net,
                other.layer,
                _round_xy(other.start),
                _round_xy(other.end),
                round(float(other.width), 6),
            )
            if skip_segment is not None and key == skip_segment:
                continue
            if (
                _point_segment_distance(x, y, other.start, other.end)
                <= other.width / 2.0 + _STEINER_GROUP_ENDPOINT_TOL_MM
            ):
                return True
        for other in geom.arcs.get(net, ()):
            if other.layer != layer:
                continue
            key = (
                other.net,
                other.layer,
                _round_xy(other.start),
                _round_xy(other.mid),
                _round_xy(other.end),
                round(float(other.width), 6),
            )
            if skip_arc is not None and key == skip_arc:
                continue
            if (
                _point_arc_distance(other, x, y)
                <= other.width / 2.0 + _STEINER_GROUP_ENDPOINT_TOL_MM
            ):
                return True
        return False

    def _planned_layers_note(
        expected: Sequence[tuple[float, float, frozenset[str], str]], x: float, y: float
    ) -> str:
        planned = sorted(
            {
                allowed
                for ex, ey, allowed_layers, _label in expected
                if math.hypot(x - ex, y - ey) <= _STEINER_GROUP_ENDPOINT_TOL_MM
                for allowed in allowed_layers
            }
        )
        if not planned:
            return ""
        return f"; planned endpoint layer(s): {', '.join(planned)}"

    def _wrong_layer_anchor(
        layer: str,
        x: float,
        y: float,
        expected: Sequence[tuple[float, float, frozenset[str], str]],
    ) -> bool:
        near = [
            allowed_layers
            for ex, ey, allowed_layers, _label in expected
            if math.hypot(x - ex, y - ey) <= _STEINER_GROUP_ENDPOINT_TOL_MM
        ]
        return bool(near) and not any(layer in allowed for allowed in near)

    for leg in staged_legs:
        net = leg.net
        expected = [
            (x, y, allowed_layers, label)
            for x, y, _layer, allowed_layers, label in points_by_net.get(net, [])
        ]
        for seg in leg.route_result.segments:
            skip_segment = (
                seg.net,
                seg.layer,
                _round_xy((seg.x1, seg.y1)),
                _round_xy((seg.x2, seg.y2)),
                round(float(seg.width), 6),
            )
            for x, y in ((seg.x1, seg.y1), (seg.x2, seg.y2)):
                fx, fy = float(x), float(y)
                if wrong_layer_only and not _wrong_layer_anchor(seg.layer, fx, fy, expected):
                    continue
                if not _supported(net, seg.layer, fx, fy, expected, skip_segment=skip_segment):
                    return (
                        "post-write connectivity check failed: "
                        f"net {net!r} has a dangling group track endpoint at "
                        f"({round(fx, 4)}, {round(fy, 4)}) on {seg.layer}"
                        f"{_planned_layers_note(expected, fx, fy)}"
                    )
        for arc in leg.route_result.arcs:
            skip_arc = (
                arc.net,
                arc.layer,
                _round_xy(arc.start),
                _round_xy(arc.mid),
                _round_xy(arc.end),
                round(float(arc.width), 6),
            )
            for x, y in (arc.start, arc.end):
                fx, fy = float(x), float(y)
                if wrong_layer_only and not _wrong_layer_anchor(arc.layer, fx, fy, expected):
                    continue
                if not _supported(net, arc.layer, fx, fy, expected, skip_arc=skip_arc):
                    return (
                        "post-write connectivity check failed: "
                        f"net {net!r} has a dangling group arc endpoint at "
                        f"({round(fx, 4)}, {round(fy, 4)}) on {arc.layer}"
                        f"{_planned_layers_note(expected, fx, fy)}"
                    )
    return None


def _steiner_group_connectivity_error(
    pcb_path: str,
    staged_legs: Sequence[_StagedRouteLeg],
    final_data: list,
    plan_entries: Sequence[dict[str, Any]],
    group_nets: Sequence[str],
    islands_before_by_net: dict[str, list[frozenset[tuple[str, float, float]]]],
) -> str | None:
    """Validate island partitions and all real/synthetic plan endpoints."""
    points_by_net, err = _steiner_group_plan_points(pcb_path, final_data, plan_entries)
    if err is not None:
        return f"post-write connectivity check failed: {err}"
    nets = sorted(set(group_nets) | set(points_by_net))
    for net in nets:
        islands_before = islands_before_by_net.get(net, [])
        islands_after = copper_components(pcb_path, net, data=final_data)
        if islands_before:
            split = _connectivity_error(islands_before, islands_after, net)
            if split is not None:
                return split
            before_nodes = {node for island in islands_before for node in island}
            if any(island.isdisjoint(before_nodes) for island in islands_after):
                return (
                    "post-write connectivity check failed: net "
                    f"{net!r} has an isolated new copper island detached from the "
                    "Steiner branch"
                )
        elif len(islands_after) > 1:
            return (
                "post-write connectivity check failed: net "
                f"{net!r} has {len(islands_after)} copper islands after adding the "
                "Steiner branch, was 0; the complete branch must form one copper island"
            )

    for leg in staged_legs:
        if (
            leg.start_xy is not None
            and leg.end_xy is not None
            and not points_connected(
                pcb_path,
                leg.net,
                leg.start_xy,
                leg.end_xy,
                start_layer=leg.start_layer,
                end_layer=leg.end_layer,
                data=final_data,
            )
        ):
            return (
                "post-write connectivity check failed: net "
                f"{leg.net!r} route endpoints are not connected"
            )
        for point, layer in (
            (leg.start_xy, leg.start_layer),
            (leg.end_xy, leg.end_layer),
        ):
            if point is None:
                continue
            if not any(
                points_connected(
                    pcb_path,
                    leg.net,
                    point,
                    (px, py),
                    start_layer=layer,
                    end_layer=player,
                    data=final_data,
                )
                for px, py, player, _allowed, _label in points_by_net.get(leg.net, [])
            ):
                return (
                    "post-write connectivity check failed: net "
                    f"{leg.net!r} staged endpoint at "
                    f"({round(float(point[0]), 4)}, {round(float(point[1]), 4)}) on "
                    f"{layer} is not connected to any planned branch endpoint"
                )

    for net, points in points_by_net.items():
        if len(points) < 2:
            continue
        ax, ay, alayer, _aallowed, alabel = points[0]
        for px, py, player, _pallowed, plabel in points[1:]:
            if not points_connected(
                pcb_path,
                net,
                (ax, ay),
                (px, py),
                start_layer=alayer,
                end_layer=player,
                data=final_data,
                tol=_STEINER_GROUP_ENDPOINT_TOL_MM,
            ):
                return (
                    "post-write connectivity check failed: "
                    f"net {net!r} branch endpoints {alabel} at "
                    f"({round(ax, 4)}, {round(ay, 4)}) and {plabel} at "
                    f"({round(px, 4)}, {round(py, 4)}) are not connected "
                    "(missing/disconnected Steiner branch)"
                )
    return None


def _steiner_group_validation_error(
    pcb_path: str,
    staged_legs: Sequence[_StagedRouteLeg],
    final_data: list,
    base_data: list,
    plan_entries: Sequence[dict[str, Any]],
    group_nets: Sequence[str],
    islands_before_by_net: dict[str, list[frozenset[tuple[str, float, float]]]],
    clearance_mm: float,
) -> str | None:
    """Complete branch validation: staged coverage, connectivity, dangling, clearance.

    Shared-root branch topology is valid: the shared trunk appears once in
    the staged geometry (trimmed before commit), while residual positive-length
    collinear same-net track/arc overlaps, duplicate identical same-net vias
    and foreign-net clearance failures still reject the branch; zero-length
    point contacts are outside the combined overlap audit.
    """
    expected_sids = [str(entry.get("subnet_id", "")) for entry in plan_entries]
    coverage = _steiner_group_staged_ids_error(expected_sids, staged_legs)
    if coverage is not None:
        return coverage
    connectivity = _steiner_group_connectivity_error(
        pcb_path,
        staged_legs,
        final_data,
        plan_entries,
        group_nets,
        islands_before_by_net,
    )
    if connectivity is not None:
        return connectivity
    dangling = _steiner_group_dangling_error(pcb_path, staged_legs, final_data, plan_entries)
    if dangling is not None:
        return dangling
    return _steiner_group_clearance_error(
        pcb_path, staged_legs, final_data, base_data, clearance_mm
    )


def _route_plan_entry_stage(
    plan: _RoutePlan,
    entry: dict[str, Any],
    override: dict[str, Any] | None,
    current_data: list,
    cancel: CancelToken,
    *,
    snapshot_vias: bool = False,
) -> tuple[_StagedRouteLeg | None, dict[str, Any] | None]:
    """Route and pre-validate one plan leg against the base board data.

    Returns ``(staged, None)`` on success, or ``(None, failure_record)``
    when routing, corridor, waypoint or via gates reject the leg.  The
    caller commits (or, for a Steiner branch group, stages together) only
    after every selected leg succeeds.

    ``snapshot_vias`` is set by sequential Steiner branch staging so the
    post-route proposed-via validation uses the working in-memory snapshot
    (earlier staged copper/shoves); the non-group/preflight path keeps the
    historical disk-based via validation.
    """
    sid = str(entry.get("subnet_id", ""))
    soft_corridor: dict[str, Any] | None = None
    if override is not None and "waypoints" in override:
        waypoints = [dict(w) for w in override["waypoints"]]
        use_soft_corridor = False
    else:
        waypoints = []
        soft_corridor = _safe_soft_corridor_payload(entry, plan.map_payload)
        use_soft_corridor = True

    check_cancel(cancel, "pcb-route-execute")
    try:
        request = _execute_route_request(
            plan,
            entry,
            override,
            waypoints,
            soft_corridor=soft_corridor,
        )
        route_result = auto_route_pair(request, data=current_data, cancel=cancel)
    except RouteCancelled:
        raise
    except RouteFailure as exc:
        violated, failure_kind = _failure_violation(exc, request, entry, plan.map_payload)
        record = _execution_result_stub(
            entry,
            "route-failure",
            reason=str(exc),
            failure_kind=failure_kind,
            detail=exc.detail,
        )
        if record.get("failure_category") == "board_edge":
            record["constraint"] = "board_edge"
        if failure_kind == "via-site failure":
            record.update(
                _failure_action(
                    "route-failure",
                    category="via_site_unavailable",
                    suggestion=(
                        "free copper around the corridor's planned layer-change cell or "
                        "replan; PNS only micro-shifts the via site within the gate tolerance"
                    ),
                )
            )
        elif failure_kind == "via-transition failure":
            record.update(
                _failure_action(
                    "route-failure",
                    category="via_transition_not_allowed",
                    suggestion=(
                        "allow the corridor's required layer transition in via_pairs, "
                        "supply explicit waypoints, or replan"
                    ),
                )
            )
        if violated:
            record["violated_waypoints"] = [
                [round(float(x), 6), round(float(y), 6)] for x, y in violated
            ]
        route_evidence: dict[str, Any] = {"waypoints": waypoints}
        if exc.last_path:
            route_evidence["failed_path"] = [
                [round(float(x), 6), round(float(y), 6)] for x, y in exc.last_path
            ]
        record["route"] = route_evidence
        return None, record
    except (FileNotFoundError, ValueError) as exc:
        return None, _execution_result_stub(
            entry,
            "route-failure",
            reason=f"Routing input error: {exc}",
            failure_kind="input-error",
            route={"waypoints": waypoints},
        )
    except Exception as exc:
        return None, _execution_result_stub(
            entry,
            "route-failure",
            reason=f"Unexpected routing failure ({type(exc).__name__}): {exc}",
            failure_kind="internal-error",
            route={"waypoints": waypoints},
        )

    if route_result.waypoint_violated and not use_soft_corridor:
        return None, _execution_result_stub(
            entry,
            "waypoint-violation",
            reason="route skipped one or more anchor waypoints",
            violated_waypoints=[
                [round(float(x), 6), round(float(y), 6)] for x, y in route_result.violated_waypoints
            ],
            route=_route_result_evidence(route_result),
        )

    if use_soft_corridor and soft_corridor is not None:
        used_layers = {str(layer) for layer in route_result.layers_used}
        used_layers.update(str(seg.layer) for seg in route_result.segments)
        used_layers.update(str(arc.layer) for arc in route_result.arcs)
        allowed_layers = {str(layer) for layer in soft_corridor["allowed_layers"]}
        disallowed_layers = sorted(used_layers - allowed_layers)
        if disallowed_layers:
            record = _execution_result_stub(
                entry,
                "corridor-violation",
                reason="routed copper uses a layer outside the plan allowed layers",
                disallowed_layers=disallowed_layers,
                allowed_layers=sorted(allowed_layers),
                route=_route_result_evidence(route_result),
            )
            record.update(
                _failure_action(
                    "corridor-violation",
                    category="layer_not_allowed",
                    suggestion=(
                        "use the plan allowed_layers or supply explicit waypoint "
                        "overrides / replan, then retry"
                    ),
                )
            )
            return None, record
        via_budget = int(soft_corridor["via_budget"])
        if len(route_result.vias) > via_budget:
            record = _execution_result_stub(
                entry,
                "corridor-violation",
                reason=(
                    f"route used {len(route_result.vias)} via(s), exceeding the "
                    f"plan via_budget {via_budget}"
                ),
                via_count=len(route_result.vias),
                via_budget=via_budget,
                route=_route_result_evidence(route_result),
            )
            record.update(
                _failure_action(
                    "corridor-violation",
                    category="via_budget_exceeded",
                    suggestion=(
                        "keep the route within the planned corridor layer sequence or "
                        "supply explicit waypoints / replan"
                    ),
                )
            )
            return None, record
        outside = _route_outside_guide(
            route_result,
            entry,
            plan.map_payload,
            margin_mm=float(soft_corridor["soft_margin_mm"]),
        )
        if outside is not None:
            record = _execution_result_stub(
                entry,
                "corridor-violation",
                reason="routed centreline leaves the soft plan corridor",
                outside_point=[
                    round(float(outside[0]), 6),
                    round(float(outside[1]), 6),
                ],
                soft_margin_mm=float(soft_corridor["soft_margin_mm"]),
                route=_route_result_evidence(route_result),
            )
            record.update(
                _failure_action(
                    "corridor-violation",
                    category="outside_corridor",
                )
            )
            return None, record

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
    if proposed:
        try:
            if snapshot_vias:
                violations = check_vias(
                    plan.pcb_path,
                    proposed,
                    edge_clearance_mm=plan.edge_clearance_mm,
                    cancel=cancel,
                    data=current_data,
                )
            else:
                violations = check_vias(
                    plan.pcb_path,
                    proposed,
                    edge_clearance_mm=plan.edge_clearance_mm,
                    cancel=cancel,
                )
        except RouteCancelled:
            raise
        if violations:
            edge_via = next((v for v in violations if v.kind == "board_edge"), None)
            if edge_via is not None:
                return None, _execution_result_stub(
                    entry,
                    "via-violation",
                    reason="via_check rejected the route",
                    failure_kind="board-edge",
                    failure_category="board_edge",
                    constraint="board_edge",
                    via_violations=[
                        {
                            "kind": violation.kind,
                            "message": violation.message,
                            "detail": violation.detail,
                        }
                        for violation in violations
                    ],
                    route=_route_result_evidence(route_result),
                )
            return None, _execution_result_stub(
                entry,
                "via-violation",
                reason="via_check rejected the route",
                via_violations=[
                    {
                        "kind": violation.kind,
                        "message": violation.message,
                        "detail": violation.detail,
                    }
                    for violation in violations
                ],
                route=_route_result_evidence(route_result),
            )

    check_cancel(cancel, "pcb-route-execute")
    net = str(entry["net"])
    start_xy = tuple(route_result.start) if route_result.start is not None else None
    end_xy = tuple(route_result.end) if route_result.end is not None else None
    layers_used = list(route_result.layers_used) or [request.layer_hint or "F.Cu"]
    # ``layers_used`` is deduplicated, so a route that returns to its start
    # layer (e.g. F.Cu -> B.Cu -> F.Cu) cannot use its last entry as the
    # endpoint layer; resolve the terminal pad layers directly (virtual
    # endpoints carry their explicit start_layer/end_layer).
    start_layer, end_layer = _resolve_layers(current_data, request)
    return (
        _StagedRouteLeg(
            entry=entry,
            sid=sid,
            net=net,
            route_result=route_result,
            request=request,
            start_xy=start_xy,
            end_xy=end_xy,
            start_layer=start_layer,
            end_layer=end_layer,
            layers_used=layers_used,
        ),
        None,
    )


def _execute_route_plan_sync(
    plan_id: str,
    selected_ids: list[str],
    overrides: dict[str, dict[str, Any]],
    cancel: CancelToken,
) -> dict[str, Any]:
    with _ROUTE_PLANS_LOCK:
        plan = _ROUTE_PLANS.get(plan_id)
    if plan is None:
        payload: dict[str, Any] = {
            "success": False,
            "error": f"unknown route plan {plan_id!r}; create a new plan with pcb_route_plan",
            "reason": "plan_not_found",
            "plan_id": plan_id,
            "written": False,
            "results": [],
        }
        payload.update(_no_checkpoint_fields(None))
        payload.update(
            _execution_id_aliases(
                written_ids=[],
                failed_ids=[],
                skipped_ids=[],
                executed_ids=[],
                remaining_ids=[],
            )
        )
        return payload
    pcb_path = plan.pcb_path
    entry_by_id = {
        str(entry["subnet_id"]): entry
        for entry in plan.entries
        if isinstance(entry, dict) and isinstance(entry.get("subnet_id"), str)
    }
    _, steiner_group_by_id = _plan_steiner_group_index(plan.entries)
    selected = [entry_by_id.get(sid, {"subnet_id": sid}) for sid in selected_ids]
    if _board_identity(pcb_path) != plan.identity:
        executed_ids = sorted(plan.executed)
        remaining_ids = _execution_remaining_ids(plan, executed_ids)
        payload = {
            "success": False,
            "error": "route plan is stale: board changed since plan; create a new plan",
            "reason": "stale_plan",
            "plan_id": plan_id,
            "pcb_path": pcb_path,
            "written": False,
            "results": [],
        }
        payload.update(_no_checkpoint_fields(pcb_path, status="stale_plan"))
        payload.update(
            _execution_id_aliases(
                written_ids=[],
                failed_ids=[],
                skipped_ids=[],
                executed_ids=executed_ids,
                remaining_ids=remaining_ids,
            )
        )
        return payload
    pre_bytes, pre_bak_bytes = _snapshot_board_state(pcb_path)
    board_sha256_before = hashlib.sha256(pre_bytes).hexdigest()
    expected_identity = plan.identity
    results: list[dict[str, Any]] = []
    written_ids: list[str] = []
    failed_ids: list[str] = []
    skipped_ids: list[str] = []
    committed_any = False
    executed_ids_before = sorted(plan.executed)
    remaining_before = _execution_remaining_ids(plan, executed_ids_before)
    checkpoint_id: str | None = None
    checkpoint_sha256: str | None = None

    def ensure_checkpoint() -> dict[str, Any] | None:
        """Create the byte-exact pre-write checkpoint on first real write."""
        nonlocal checkpoint_id, checkpoint_sha256
        if checkpoint_id is not None:
            return None
        checkpoint_meta = _call_save_checkpoint(
            pcb_path,
            label="pcb_route_execute",
            note=(
                f"automatic pre-execute checkpoint for plan {plan_id}; "
                f"selected={len(selected)} iteration={len(plan.executed)}"
            ),
            iteration=len(plan.executed),
        )
        checkpoint_id = str(checkpoint_meta.get("checkpoint_id"))
        checkpoint_sha256 = str(checkpoint_meta.get("sha256"))
        return checkpoint_meta

    selected_order = {
        str(entry.get("subnet_id", "")): index for index, entry in enumerate(selected)
    }

    def canonical_results() -> None:
        results.sort(
            key=lambda record: selected_order.get(str(record.get("subnet_id", "")), len(selected))
        )

    def record_group(
        group_selected: list[dict[str, Any]],
        records: dict[str, tuple[dict[str, Any], str]],
    ) -> None:
        for member in group_selected:
            member_sid = str(member.get("subnet_id", ""))
            record, bucket = records[member_sid]
            results.append(record)
            if bucket == "failed":
                failed_ids.append(member_sid)
            elif bucket == "skipped":
                skipped_ids.append(member_sid)

    def conflict_payload(error: str, *, clear_checkpoint: bool = False) -> dict[str, Any]:
        nonlocal checkpoint_id, checkpoint_sha256
        if clear_checkpoint:
            checkpoint_id = None
            checkpoint_sha256 = None
        canonical_results()
        return _execute_conflict_payload(
            plan_id,
            pcb_path,
            results,
            written_ids,
            failed_ids,
            skipped_ids,
            committed_any,
            error,
            plan=plan,
            checkpoint_id=checkpoint_id,
            checkpoint_sha256=checkpoint_sha256,
            board_sha256_before=board_sha256_before,
        )

    def run_steiner_group(
        group_ids: list[str],
        group_selected: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Execute one synthetic Steiner branch group atomically.

        Returns an early-return payload for external conflicts or checkpoint
        failures; otherwise appends one structured result per selected leg
        and returns ``None`` so the main loop continues with later entries.
        """
        nonlocal expected_identity, committed_any
        # Existing #545 behavior: withheld/unrouted siblings block the whole
        # group with the shared `steiner_branch_incomplete` reason.
        if not _steiner_group_complete(entry_by_id, group_ids):
            records: dict[str, tuple[dict[str, Any], str]] = {}
            for member in group_selected:
                member_sid = str(member.get("subnet_id", ""))
                member_override = overrides.get(member_sid)
                if member_override is not None and member_override.get("skip"):
                    records[member_sid] = (
                        _execution_result_stub(member, "skipped", reason="skipped_by_override"),
                        "skipped",
                    )
                elif member_sid in plan.executed:
                    records[member_sid] = (
                        _execution_result_stub(member, "skipped", reason="already_executed"),
                        "skipped",
                    )
                else:
                    member_issues = _plan_entry_validation_issues(member)
                    if member_issues:
                        records[member_sid] = (
                            _execution_result_stub(
                                member,
                                "route-failure",
                                reason="malformed plan entry: " + "; ".join(member_issues),
                                reason_code="invalid_plan_entry",
                                failure_kind="invalid-plan-entry",
                                failure_category="invalid_plan_entry",
                            ),
                            "failed",
                        )
                    else:
                        reason = _incomplete_steiner_group_reason(
                            member, entry_by_id, steiner_group_by_id
                        ) or _steiner_group_incomplete_reason(entry_by_id, group_ids)
                        records[member_sid] = (
                            _execution_result_stub(
                                member,
                                "unrouted",
                                reason=reason,
                                reason_code="steiner_branch_incomplete",
                            ),
                            "failed",
                        )
            record_group(group_selected, records)
            return None

        # A skipped leg (selected or an unselected sibling override) must
        # never leave the rest of the branch partially written.
        skipped_group_sids = [
            gid
            for gid in group_ids
            if overrides.get(gid) is not None and overrides[gid].get("skip")
        ]
        if skipped_group_sids:
            primary = skipped_group_sids[0]
            records = {}
            for member in group_selected:
                member_sid = str(member.get("subnet_id", ""))
                if member_sid in skipped_group_sids:
                    records[member_sid] = (
                        _execution_result_stub(member, "skipped", reason="skipped_by_override"),
                        "skipped",
                    )
                else:
                    records[member_sid] = (
                        _steiner_group_aborted_result(
                            member,
                            failing_sid=primary,
                            failing_status="skipped",
                            failing_reason="skipped_by_override",
                        ),
                        "failed",
                    )
            record_group(group_selected, records)
            return None

        executed_in_group = [gid for gid in group_ids if gid in plan.executed]
        remaining_in_group = [gid for gid in group_ids if gid not in plan.executed]
        if executed_in_group and remaining_in_group:
            mixed_reason = (
                f"Steiner branch group [{', '.join(group_ids)}] has executed legs mixed "
                f"with non-executed siblings (executed: {', '.join(executed_in_group)}); "
                "refusing to execute a partial branch; no leg was written"
            )
            records = {}
            for member in group_selected:
                member_sid = str(member.get("subnet_id", ""))
                if member_sid in plan.executed:
                    records[member_sid] = (
                        _execution_result_stub(member, "skipped", reason="already_executed"),
                        "skipped",
                    )
                else:
                    records[member_sid] = (
                        _steiner_group_failure_result(
                            member,
                            status="route-failure",
                            reason=mixed_reason,
                            reason_code="steiner_branch_mixed_executed",
                            failure_kind="steiner-branch-mixed-executed",
                            suggestion=(
                                "create a fresh plan with pcb_route_plan after review; a partial "
                                "Steiner branch group cannot be executed leg-by-leg"
                            ),
                        ),
                        "failed",
                    )
            record_group(group_selected, records)
            return None
        if not remaining_in_group:
            records = {}
            for member in group_selected:
                member_sid = str(member.get("subnet_id", ""))
                records[member_sid] = (
                    _execution_result_stub(member, "skipped", reason="already_executed"),
                    "skipped",
                )
            record_group(group_selected, records)
            return None

        malformed: list[tuple[dict[str, Any], list[str]]] = []
        for member in group_selected:
            member_issues = _plan_entry_validation_issues(member)
            if member_issues:
                malformed.append((member, member_issues))
        if malformed:
            first_member, first_issues = malformed[0]
            primary_sid = str(first_member.get("subnet_id", ""))
            primary_reason = "malformed plan entry: " + "; ".join(first_issues)
            records = {}
            for member in group_selected:
                member_sid = str(member.get("subnet_id", ""))
                member_issues = _plan_entry_validation_issues(member)
                if member_issues:
                    records[member_sid] = (
                        _execution_result_stub(
                            member,
                            "route-failure",
                            reason="malformed plan entry: " + "; ".join(member_issues),
                            reason_code="invalid_plan_entry",
                            failure_kind="invalid-plan-entry",
                            failure_category="invalid_plan_entry",
                        ),
                        "failed",
                    )
                else:
                    records[member_sid] = (
                        _steiner_group_aborted_result(
                            member,
                            failing_sid=primary_sid,
                            failing_status="route-failure (invalid_plan_entry)",
                            failing_reason=primary_reason,
                        ),
                        "failed",
                    )
            record_group(group_selected, records)
            return None

        selected_group_ids = {str(member.get("subnet_id", "")) for member in group_selected}
        missing_siblings = [gid for gid in group_ids if gid not in selected_group_ids]
        if missing_siblings:
            partial_reason = (
                "Steiner branch group is all-or-nothing; execution selection includes only "
                f"{len(selected_group_ids)} of {len(group_ids)} legs (missing siblings: "
                f"{', '.join(missing_siblings)}); no leg of this branch was written"
            )
            records = {}
            for member in group_selected:
                member_sid = str(member.get("subnet_id", ""))
                records[member_sid] = (
                    _steiner_group_failure_result(
                        member,
                        status="route-failure",
                        reason=partial_reason,
                        reason_code="steiner_branch_partial_selection",
                        failure_kind="steiner-branch-partial-selection",
                        suggestion=(
                            "select all sibling legs of the Steiner branch group together "
                            "(avoid partial subnet_ids/nets selectors) and retry, or replan "
                            "with pcb_route_replan; no partial branch copper was written"
                        ),
                    ),
                    "failed",
                )
            record_group(group_selected, records)
            return None

        current_data, digest = _load_with_identity_sync(pcb_path)
        if digest != expected_identity:
            for member in group_selected:
                results.append(
                    _execution_result_stub(
                        member,
                        "external-conflict",
                        reason="board changed externally; refusing to write",
                    )
                )
            results.extend(_not_attempted_results(selected, results, "board changed externally"))
            return conflict_payload(
                "board changed externally during route execution; refusing to write"
            )
        check_cancel(cancel, "pcb-route-execute")

        staged_legs, new_data, failure_record, failing_sid = _stage_steiner_group_legs(
            plan,
            group_selected,
            overrides,
            current_data,
            cancel,
        )

        if failure_record is not None:
            records = {}
            for member in group_selected:
                member_sid = str(member.get("subnet_id", ""))
                if member_sid == failing_sid:
                    records[member_sid] = (failure_record, "failed")
                else:
                    records[member_sid] = (
                        _steiner_group_aborted_result(
                            member,
                            failing_sid=failing_sid,
                            failing_status=str(failure_record.get("status", "route-failure")),
                            failing_reason=str(failure_record.get("reason", "route failed")),
                        ),
                        "failed",
                    )
            record_group(group_selected, records)
            return None

        expected_group_entries = [entry_by_id[gid] for gid in group_ids if gid in entry_by_id]
        group_nets = sorted(
            {
                str(entry.get("net", ""))
                for entry in expected_group_entries
                if str(entry.get("net", ""))
            }
        )
        islands_before_by_net = {
            net: copper_components(pcb_path, net, data=current_data) for net in group_nets
        }
        clearance_mm = float(plan.options["clearance_mm"])

        def _validate_group() -> tuple[bool, str]:
            error = _steiner_group_validation_error(
                pcb_path,
                staged_legs,
                new_data,
                current_data,
                expected_group_entries,
                group_nets,
                islands_before_by_net,
                clearance_mm,
            )
            return (error is None), (error or "")

        if _board_identity(pcb_path) != expected_identity:
            for member in group_selected:
                results.append(
                    _execution_result_stub(
                        member,
                        "external-conflict",
                        reason="board changed externally; refusing to write",
                    )
                )
            results.extend(_not_attempted_results(selected, results, "board changed externally"))
            return conflict_payload(
                "board changed externally during route execution; refusing to write"
            )

        coverage_error = _steiner_group_staged_ids_error(group_ids, staged_legs)
        clearance_error = (
            None
            if coverage_error is not None
            else _steiner_group_clearance_error(
                pcb_path,
                staged_legs,
                new_data,
                current_data,
                clearance_mm,
            )
        )
        wrong_layer_error = (
            None
            if coverage_error is not None or clearance_error is not None
            else _steiner_group_dangling_error(
                pcb_path,
                staged_legs,
                new_data,
                expected_group_entries,
                wrong_layer_only=True,
            )
        )
        precommit_error = coverage_error or clearance_error or wrong_layer_error
        if precommit_error is not None:
            records = {}
            for member in group_selected:
                member_sid = str(member.get("subnet_id", ""))
                if coverage_error is not None:
                    record = _steiner_group_failure_result(
                        member,
                        status="route-failure",
                        reason=coverage_error,
                        reason_code="steiner_branch_aborted",
                        failure_kind="steiner-branch-staging-incomplete",
                        suggestion=_STEINER_GROUP_RETRY_SUGGESTION,
                    )
                elif clearance_error is not None:
                    record = _steiner_group_failure_result(
                        member,
                        status="route-failure",
                        reason=clearance_error or "combined group clearance check failed",
                        reason_code="clearance_violation",
                        failure_kind="group-clearance-violation",
                        suggestion=(
                            "resolve the overlapping/colliding Steiner branch copper "
                            "(replan or route manually), then retry the complete branch; "
                            "no leg was written"
                        ),
                    )
                else:
                    record = _steiner_group_failure_result(
                        member,
                        status="route-failure",
                        reason=wrong_layer_error or "group endpoint has a disallowed layer",
                        reason_code="steiner_branch_aborted",
                        failure_kind="steiner-branch-invalid-endpoint-layer",
                        suggestion=_STEINER_GROUP_RETRY_SUGGESTION,
                    )
                records[member_sid] = (record, "failed")
            record_group(group_selected, records)
            return None

        try:
            checkpoint_meta = ensure_checkpoint()
        except Exception as exc:
            canonical_results()
            payload: dict[str, Any] = {
                "success": False,
                "error": f"failed to save pre-execute checkpoint: {exc}",
                "reason": "checkpoint_failed",
                "plan_id": plan_id,
                "pcb_path": pcb_path,
                "written": False,
                "backup_path": _board_backup_path(pcb_path),
                "results": list(results),
            }
            payload.update(
                _checkpoint_fields(
                    checkpoint_id=None,
                    checkpoint_sha256=None,
                    board_sha256_before=board_sha256_before,
                    board_sha256_after=board_sha256_before,
                    pcb_path=pcb_path,
                    status="checkpoint_failed",
                    remaining_ids=remaining_before,
                )
            )
            payload.update(
                _execution_id_aliases(
                    written_ids=[],
                    failed_ids=failed_ids,
                    skipped_ids=skipped_ids,
                    executed_ids=executed_ids_before,
                    remaining_ids=remaining_before,
                )
            )
            return payload

        if checkpoint_meta is not None and checkpoint_sha256 != board_sha256_before:
            _discard_checkpoint_file(checkpoint_meta)
            for member in group_selected:
                results.append(
                    _execution_result_stub(
                        member,
                        "external-conflict",
                        reason="board changed externally; refusing to write",
                    )
                )
            results.extend(_not_attempted_results(selected, results, "board changed externally"))
            return conflict_payload(
                "board changed externally during route execution; refusing to write",
                clear_checkpoint=True,
            )

        commit = _commit_board_with_postcheck(
            pcb_path,
            new_data,
            expected_identity,
            _validate_group,
            conflict_message=("board changed externally during route execution; refusing to write"),
        )
        if commit["written"] and commit["error"] is None:
            new_identity = _board_identity(pcb_path)
            if new_identity is None:
                raise RuntimeError("failed to fingerprint the board after writing")
            expected_identity = new_identity
            committed_any = True
            for leg in staged_legs:
                written_ids.append(leg.sid)
                evidence = _route_result_evidence(leg.route_result)
                results.append(
                    _execution_result_stub(
                        leg.entry,
                        "written",
                        segments=evidence["segments"],
                        arcs=evidence["arcs"],
                        vias=evidence["vias"],
                        start=[
                            round(float(leg.route_result.start[0]), 6),
                            round(float(leg.route_result.start[1]), 6),
                        ],
                        end=[
                            round(float(leg.route_result.end[0]), 6),
                            round(float(leg.route_result.end[1]), 6),
                        ],
                        layers_used=leg.layers_used,
                        via_sites=leg.route_result.via_sites,
                        backup_path=commit["backup_path"],
                    )
                )
        elif commit["written"]:
            # Group validation failed and restoring the pre-call bytes
            # raised OSError: the whole group's copper remains written.
            new_identity = _board_identity(pcb_path)
            if new_identity is not None:
                expected_identity = new_identity
            committed_any = True
            for leg in staged_legs:
                failed_ids.append(leg.sid)
                results.append(
                    _execution_result_stub(
                        leg.entry,
                        "postcheck-failed",
                        reason=commit["error"] or "post-write validation failed",
                        warning=commit["warning"],
                        backup_path=commit["backup_path"],
                        restored=False,
                        partial_write=True,
                    )
                )
        elif commit["restored"]:
            for leg in staged_legs:
                failed_ids.append(leg.sid)
                results.append(
                    _execution_result_stub(
                        leg.entry,
                        "postcheck-failed",
                        reason=commit["error"] or "post-write validation failed",
                        warning=commit["warning"],
                    )
                )
        else:
            reason = commit["error"] or "write failed"
            if "board changed" in reason:
                for member in group_selected:
                    results.append(
                        _execution_result_stub(member, "external-conflict", reason=reason)
                    )
                results.extend(
                    _not_attempted_results(selected, results, "aborted after external conflict")
                )
                return conflict_payload(reason)
            for leg in staged_legs:
                failed_ids.append(leg.sid)
                results.append(_execution_result_stub(leg.entry, "write-failed", reason=reason))
        return None

    processed_steiner_groups: set[tuple[str, ...]] = set()
    try:
        for entry in selected:
            check_cancel(cancel, "pcb-route-execute")
            sid = str(entry.get("subnet_id", "")) if isinstance(entry, dict) else ""
            group_ids = steiner_group_by_id.get(sid)
            if group_ids:
                group_key = tuple(group_ids)
                if group_key in processed_steiner_groups:
                    continue
                processed_steiner_groups.add(group_key)
                group_member_ids = set(group_ids)
                group_selected = [
                    member
                    for member in selected
                    if str(member.get("subnet_id", "")) in group_member_ids
                ]
                early = run_steiner_group(group_ids, group_selected)
                if early is not None:
                    return early
                continue
            override = overrides.get(sid)
            if override is not None and override.get("skip"):
                results.append(
                    _execution_result_stub(entry, "skipped", reason="skipped_by_override")
                )
                skipped_ids.append(sid)
                continue
            if sid in plan.executed:
                results.append(_execution_result_stub(entry, "skipped", reason="already_executed"))
                skipped_ids.append(sid)
                continue
            entry_issues = _plan_entry_validation_issues(entry)
            if entry_issues:
                results.append(
                    _execution_result_stub(
                        entry,
                        "route-failure",
                        reason="malformed plan entry: " + "; ".join(entry_issues),
                        reason_code="invalid_plan_entry",
                        failure_kind="invalid-plan-entry",
                        failure_category="invalid_plan_entry",
                    )
                )
                failed_ids.append(sid)
                continue
            # Withheld/unrouted entries have no route guide and must never
            # be routed, including through an explicit waypoint override:
            # e.g. the sibling legs of a `steiner_branch_incomplete` group
            # are withheld together to avoid writing a dangling partial
            # branch.  Keep the guard ahead of override handling so the
            # execution contract is the same with and without overrides.
            # Incomplete Steiner groups also block an individually planned
            # leg when a sibling is withheld/unrouted.
            incomplete_reason = _incomplete_steiner_group_reason(
                entry, entry_by_id, steiner_group_by_id
            )
            if incomplete_reason is not None:
                results.append(
                    _execution_result_stub(
                        entry,
                        "unrouted",
                        reason=incomplete_reason,
                        reason_code="steiner_branch_incomplete",
                    )
                )
                failed_ids.append(sid)
                continue
            if entry.get("status") == "unrouted" or not entry.get("path"):
                results.append(
                    _execution_result_stub(
                        entry,
                        "unrouted",
                        reason=str(entry.get("reason", "unrouted")),
                        reason_code=str(entry.get("reason_code", "unrouted")),
                    )
                )
                failed_ids.append(sid)
                continue
            current_data, digest = _load_with_identity_sync(pcb_path)
            if digest != expected_identity:
                results.append(
                    _execution_result_stub(
                        entry,
                        "external-conflict",
                        reason="board changed externally; refusing to write",
                    )
                )
                results.extend(
                    _not_attempted_results(selected, results, "board changed externally")
                )
                return conflict_payload(
                    "board changed externally during route execution; refusing to write"
                )
            staged, failure_record = _route_plan_entry_stage(
                plan, entry, override, current_data, cancel
            )
            if failure_record is None and staged is None:
                failure_record = _execution_result_stub(
                    entry,
                    "route-failure",
                    reason="routing stage returned no staged result",
                    failure_kind="internal-error",
                )
            if failure_record is not None:
                results.append(failure_record)
                failed_ids.append(sid)
                continue
            if staged is None:  # pragma: no cover - guarded above for type narrowing
                results.append(
                    _execution_result_stub(
                        entry,
                        "route-failure",
                        reason="routing stage returned no staged result",
                        failure_kind="internal-error",
                    )
                )
                failed_ids.append(sid)
                continue
            route_result = staged.route_result
            net = staged.net
            islands_before = copper_components(pcb_path, net, data=current_data)
            start_xy = staged.start_xy
            end_xy = staged.end_xy
            layers_used = staged.layers_used
            start_layer = staged.start_layer
            end_layer = staged.end_layer

            def _validate(
                islands_before=islands_before,
                net=net,
                start_xy=start_xy,
                end_xy=end_xy,
                start_layer=start_layer,
                end_layer=end_layer,
            ) -> tuple[bool, str]:
                split = _connectivity_error(islands_before, copper_components(pcb_path, net), net)
                if split is not None:
                    return False, split
                if (
                    start_xy is not None
                    and end_xy is not None
                    and not points_connected(
                        pcb_path,
                        net,
                        start_xy,
                        end_xy,
                        start_layer=start_layer,
                        end_layer=end_layer,
                    )
                ):
                    return (
                        False,
                        f"post-write connectivity check failed: net {net!r} "
                        "route endpoints are not connected",
                    )
                return True, ""

            new_data = current_data
            for segment in route_result.segments:
                new_data.append(_segment_to_sexp(segment))
            for arc in route_result.arcs:
                new_data.append(_arc_to_sexp(arc))
            for via in route_result.vias:
                new_data.append(_via_to_sexp(via))
            _apply_shoved_tracks(new_data, route_result.moved_pairs)

            # Final identity check immediately before creating the lazy
            # checkpoint: a foreign save during path computation must return
            # external_conflict without capturing the external board bytes.
            if _board_identity(pcb_path) != expected_identity:
                results.append(
                    _execution_result_stub(
                        entry,
                        "external-conflict",
                        reason="board changed externally; refusing to write",
                    )
                )
                results.extend(
                    _not_attempted_results(selected, results, "board changed externally")
                )
                return conflict_payload(
                    "board changed externally during route execution; refusing to write"
                )

            # Lazy byte-exact checkpoint: created under the route lock right
            # before the first actual board write so failed/skipped/no-write
            # calls leave no checkpoint behind.  A checkpoint failure still
            # aborts before any board byte is written.
            try:
                checkpoint_meta = ensure_checkpoint()
            except Exception as exc:
                canonical_results()
                payload = {
                    "success": False,
                    "error": f"failed to save pre-execute checkpoint: {exc}",
                    "reason": "checkpoint_failed",
                    "plan_id": plan_id,
                    "pcb_path": pcb_path,
                    "written": False,
                    "backup_path": _board_backup_path(pcb_path),
                    "results": list(results),
                }
                payload.update(
                    _checkpoint_fields(
                        checkpoint_id=None,
                        checkpoint_sha256=None,
                        board_sha256_before=board_sha256_before,
                        board_sha256_after=board_sha256_before,
                        pcb_path=pcb_path,
                        status="checkpoint_failed",
                        remaining_ids=remaining_before,
                    )
                )
                payload.update(
                    _execution_id_aliases(
                        written_ids=[],
                        failed_ids=failed_ids,
                        skipped_ids=skipped_ids,
                        executed_ids=executed_ids_before,
                        remaining_ids=remaining_before,
                    )
                )
                return payload

            if checkpoint_meta is not None and checkpoint_sha256 != board_sha256_before:
                # A foreign save landed between the identity check and the
                # checkpoint read: discard the orphan checkpoint and report
                # external_conflict with no rollback checkpoint.
                _discard_checkpoint_file(checkpoint_meta)
                results.append(
                    _execution_result_stub(
                        entry,
                        "external-conflict",
                        reason="board changed externally; refusing to write",
                    )
                )
                results.extend(
                    _not_attempted_results(selected, results, "board changed externally")
                )
                return conflict_payload(
                    "board changed externally during route execution; refusing to write",
                    clear_checkpoint=True,
                )

            commit = _commit_board_with_postcheck(
                pcb_path,
                new_data,
                expected_identity,
                _validate,
                conflict_message=(
                    "board changed externally during route execution; refusing to write"
                ),
            )
            if commit["written"] and commit["error"] is None:
                new_identity = _board_identity(pcb_path)
                if new_identity is None:
                    raise RuntimeError("failed to fingerprint the board after writing")
                expected_identity = new_identity
                committed_any = True
                written_ids.append(sid)
                evidence = _route_result_evidence(route_result)
                results.append(
                    _execution_result_stub(
                        entry,
                        "written",
                        segments=evidence["segments"],
                        arcs=evidence["arcs"],
                        vias=evidence["vias"],
                        start=[
                            round(float(route_result.start[0]), 6),
                            round(float(route_result.start[1]), 6),
                        ],
                        end=[
                            round(float(route_result.end[0]), 6),
                            round(float(route_result.end[1]), 6),
                        ],
                        layers_used=layers_used,
                        via_sites=route_result.via_sites,
                        backup_path=commit["backup_path"],
                    )
                )
            elif commit["written"]:
                # Validation failed and restoring the pre-call bytes raised
                # OSError: the board remains in the written state.  Report it
                # as a failed partial write, not as a written subnet.
                new_identity = _board_identity(pcb_path)
                if new_identity is not None:
                    expected_identity = new_identity
                committed_any = True
                results.append(
                    _execution_result_stub(
                        entry,
                        "postcheck-failed",
                        reason=commit["error"] or "post-write validation failed",
                        warning=commit["warning"],
                        backup_path=commit["backup_path"],
                        restored=False,
                        partial_write=True,
                    )
                )
                failed_ids.append(sid)
            elif commit["restored"]:
                results.append(
                    _execution_result_stub(
                        entry,
                        "postcheck-failed",
                        reason=commit["error"] or "post-write validation failed",
                        warning=commit["warning"],
                    )
                )
                failed_ids.append(sid)
            else:
                reason = commit["error"] or "write failed"
                if "board changed" in reason:
                    results.append(
                        _execution_result_stub(entry, "external-conflict", reason=reason)
                    )
                    results.extend(
                        _not_attempted_results(selected, results, "aborted after external conflict")
                    )
                    return conflict_payload(reason)
                results.append(_execution_result_stub(entry, "write-failed", reason=reason))
                failed_ids.append(sid)
    except RouteCancelled:
        rollback_error = _rollback_execute_call(
            pcb_path, pre_bytes, pre_bak_bytes, expected_identity, committed_any
        )
        results.extend(_not_attempted_results(selected, results, "cancelled"))
        if rollback_error is not None:
            return conflict_payload(rollback_error)
        canonical_results()
        for record in results:
            if record.get("status") == "written":
                record["status"] = "rolled-back"
                record.update(_failure_action("rolled-back"))
        executed_ids = sorted(plan.executed)
        remaining_ids = _execution_remaining_ids(plan, executed_ids)
        _enrich_execution_results(plan, results)
        board_sha256_after = _current_board_sha(pcb_path)
        payload = {
            "success": False,
            "cancelled": True,
            "reason": "cancelled",
            "error": "route execution cancelled",
            "plan_id": plan_id,
            "pcb_path": pcb_path,
            "written": False,
            "backup_path": _board_backup_path(pcb_path),
            "results": results,
        }
        payload.update(
            _checkpoint_fields(
                checkpoint_id=checkpoint_id,
                checkpoint_sha256=checkpoint_sha256,
                board_sha256_before=board_sha256_before,
                board_sha256_after=board_sha256_after,
                pcb_path=pcb_path,
                status="cancelled",
                remaining_ids=remaining_ids,
            )
        )
        payload.update(
            _execution_id_aliases(
                written_ids=[],
                failed_ids=failed_ids,
                skipped_ids=skipped_ids,
                executed_ids=executed_ids,
                remaining_ids=remaining_ids,
            )
        )
        return payload
    except Exception as exc:  # noqa: BLE001 - structured failure result
        rollback_error = _rollback_execute_call(
            pcb_path, pre_bytes, pre_bak_bytes, expected_identity, committed_any
        )
        results.extend(_not_attempted_results(selected, results, "aborted after error"))
        canonical_results()
        executed_ids = sorted(plan.executed)
        remaining_ids = _execution_remaining_ids(plan, executed_ids)
        _enrich_execution_results(plan, results)
        board_sha256_after = _current_board_sha(pcb_path)
        payload = {
            "success": False,
            "error": rollback_error or str(exc),
            "reason": "error",
            "plan_id": plan_id,
            "pcb_path": pcb_path,
            "written": False if rollback_error is None else committed_any,
            "backup_path": _board_backup_path(pcb_path),
            "results": results,
        }
        payload.update(
            _checkpoint_fields(
                checkpoint_id=checkpoint_id,
                checkpoint_sha256=checkpoint_sha256,
                board_sha256_before=board_sha256_before,
                board_sha256_after=board_sha256_after,
                pcb_path=pcb_path,
                status="error",
                remaining_ids=remaining_ids,
            )
        )
        payload.update(
            _execution_id_aliases(
                written_ids=[],
                failed_ids=failed_ids,
                skipped_ids=skipped_ids,
                executed_ids=executed_ids,
                remaining_ids=remaining_ids,
            )
        )
        return payload

    with _ROUTE_PLANS_LOCK:
        current = _ROUTE_PLANS.get(plan_id)
        if current is plan:
            current.identity = expected_identity
            current.executed.update(written_ids)
    executed_ids = sorted(set(plan.executed) | set(written_ids))
    remaining_ids = _execution_remaining_ids(plan, executed_ids)
    canonical_results()
    _enrich_execution_results(plan, results)
    board_sha256_after = _current_board_sha(pcb_path)
    payload = {
        "success": not failed_ids,
        "plan_id": plan_id,
        "pcb_path": pcb_path,
        "written": committed_any,
        "backup_path": _board_backup_path(pcb_path) if committed_any else None,
        "edge_clearance_mm": float(plan.edge_clearance_mm),
        "results": results,
    }
    payload.update(
        _checkpoint_fields(
            checkpoint_id=checkpoint_id,
            checkpoint_sha256=checkpoint_sha256,
            board_sha256_before=board_sha256_before,
            board_sha256_after=board_sha256_after,
            pcb_path=pcb_path,
            status="success" if not failed_ids else "partial",
            remaining_ids=remaining_ids,
        )
    )
    payload.update(
        _execution_id_aliases(
            written_ids=written_ids,
            failed_ids=failed_ids,
            skipped_ids=skipped_ids,
            executed_ids=executed_ids,
            remaining_ids=remaining_ids,
        )
    )
    return payload


def _execute_route_plan_worker(
    plan_id: str,
    selected_ids: list[str],
    overrides: dict[str, dict[str, Any]],
    cancel: CancelToken,
    owner: _RouteLockOwner,
) -> dict[str, Any]:
    try:
        return _execute_route_plan_sync(plan_id, selected_ids, overrides, cancel)
    finally:
        owner.worker_finished()


def _empty_preflight_summary() -> dict[str, int]:
    return {
        "total": 0,
        "feasible": 0,
        "blocked": 0,
        "skipped": 0,
        "planning_unrouted": 0,
        "not_realizable_by_pns": 0,
        "actionable_constraint": 0,
    }


def _preflight_error_payload(
    plan_id: str,
    reason: str,
    error: str,
    pcb_path: str | None = None,
) -> dict[str, Any]:
    sha = _current_board_sha(pcb_path)
    return {
        "success": False,
        "reason": reason,
        "error": error,
        "plan_id": plan_id,
        "pcb_path": pcb_path,
        "dry_run": True,
        "written": False,
        "board_sha256_before": sha,
        "board_sha256_after": sha,
        "board_unchanged": True if sha is not None else None,
        "summary": _empty_preflight_summary(),
        "results": [],
    }


def _preflight_cancelled_payload(
    plan_id: str,
    pcb_path: str | None,
    board_sha256_before: str | None = None,
) -> dict[str, Any]:
    after_sha = _current_board_sha(pcb_path)
    before_sha = board_sha256_before if board_sha256_before is not None else after_sha
    unchanged: bool | None = None
    if before_sha is not None and after_sha is not None:
        unchanged = before_sha == after_sha
    return {
        "success": False,
        "reason": "cancelled",
        "error": "route preflight cancelled",
        "plan_id": plan_id,
        "pcb_path": pcb_path,
        "dry_run": True,
        "written": False,
        "board_sha256_before": before_sha,
        "board_sha256_after": after_sha,
        "board_unchanged": unchanged,
        "summary": _empty_preflight_summary(),
        "results": [],
    }


def _preflight_route_plan_evaluate(
    plan_id: str,
    selected_ids: list[str],
    overrides: dict[str, dict[str, Any]],
    cancel: CancelToken,
) -> dict[str, Any]:
    """Evaluate selected plan subnets without writing copper or mutating state."""
    plan = _live_route_plan(plan_id)
    if plan is None:
        return _preflight_error_payload(
            plan_id,
            "plan_not_found",
            f"unknown route plan {plan_id!r}; create a new plan with pcb_route_plan",
        )
    pcb_path = plan.pcb_path
    if _board_identity(pcb_path) != plan.identity:
        return _preflight_error_payload(
            plan_id,
            "stale_plan",
            "route plan is stale: board changed since plan; create a new plan",
            pcb_path,
        )
    try:
        current_data, digest = _load_with_identity_sync(pcb_path)
    except (OSError, ValueError) as exc:
        return _preflight_error_payload(plan_id, "read_failed", f"Cannot read PCB: {exc}", pcb_path)
    format_issue = detect_board_format(current_data)
    if format_issue is not None:
        payload = _preflight_error_payload(
            plan_id, "unsupported_board_format", format_issue["error"], pcb_path
        )
        payload.update(format_issue)
        return payload
    if digest != plan.identity:
        return _preflight_error_payload(
            plan_id,
            "stale_plan",
            "route plan is stale: board changed since plan; create a new plan",
            pcb_path,
        )
    board_sha256_before = digest[1]
    entry_by_id = {
        str(entry["subnet_id"]): entry
        for entry in plan.entries
        if isinstance(entry, dict) and isinstance(entry.get("subnet_id"), str)
    }
    _, steiner_group_by_id = _plan_steiner_group_index(plan.entries)
    selected = [entry_by_id.get(sid, {"subnet_id": sid}) for sid in selected_ids]
    layer_names = [str(name) for name in plan.map_payload["layers"]]
    board_pads = _collect_pads(
        current_data, {name: index for index, name in enumerate(layer_names)}
    )
    all_hotspots = _hotspot_report(
        plan.assignment, plan.map_payload, None, entries=plan.entries, pads=board_pads
    )

    def linked_hotspots(entry: dict[str, Any]) -> list[dict[str, Any]]:
        net = str(entry.get("net", ""))
        refs: set[str] = set()
        for endpoint_key in ("from", "to"):
            endpoint = entry.get(endpoint_key)
            if isinstance(endpoint, dict):
                ref = str(endpoint.get("ref", ""))
                if ref and not ref.startswith("#"):
                    refs.add(ref)
        return [
            hotspot
            for hotspot in all_hotspots
            if net in hotspot.get("affected_nets", [])
            or bool(refs & set(hotspot.get("nearby_refs", [])))
        ]

    def base_result(entry: dict[str, Any], *, include_path: bool = True) -> dict[str, Any]:
        linked = linked_hotspots(entry)
        extra_pads: list[dict[str, Any]] = []
        for hotspot in linked:
            extra_pads.extend(hotspot.get("pads") or [])
        context = _entry_failure_context(entry, hotspots=linked, pads=extra_pads)
        corridor = _safe_soft_corridor_payload(entry if include_path else {}, plan.map_payload)
        return {
            "subnet_id": str(entry.get("subnet_id", "")),
            "net": str(entry.get("net", "")),
            "edge_clearance_mm": float(plan.edge_clearance_mm),
            "feasible": False,
            "status": "blocked",
            "blocking_class": None,
            "blocking_reason": None,
            "reason_code": None,
            "failure_category": None,
            "failure_group": None,
            "suggested_action": None,
            "corridor": corridor,
            "allowed_layers": list(corridor["allowed_layers"]),
            "preferred_layers": list(corridor["preferred_layers"]),
            "via_budget": int(corridor["via_budget"]),
            "pads": context["pads"],
            "refs": context["refs"],
            "nearby_refs": context["refs"],
            "hotspots": linked,
            "failure_context": context,
        }

    results: list[dict[str, Any]] = []
    for entry in selected:
        check_cancel(cancel, "pcb-route-preflight")
        sid = str(entry.get("subnet_id", "")) if isinstance(entry, dict) else ""
        override = overrides.get(sid)
        entry_issues = _plan_entry_validation_issues(entry)
        record = base_result(
            entry if isinstance(entry, dict) else {},
            include_path=not entry_issues,
        )
        if override is not None and override.get("skip"):
            record.update(
                {
                    "status": "skipped",
                    "blocking_reason": "skipped_by_override",
                }
            )
            results.append(record)
            continue
        if sid in plan.executed:
            record.update(
                {
                    "status": "skipped",
                    "blocking_reason": "already_executed",
                }
            )
            results.append(record)
            continue
        if entry_issues:
            reason = "malformed plan entry: " + "; ".join(entry_issues)
            category, group, suggestion = _classify_failure(
                "route-failure",
                reason=reason,
                reason_code="invalid_plan_entry",
                category="invalid_plan_entry",
            )
            record.update(
                {
                    "blocking_class": "planning_unrouted",
                    "blocking_reason": reason,
                    "reason_code": "invalid_plan_entry",
                    "failure_category": category,
                    "failure_group": group,
                    "suggested_action": suggestion,
                }
            )
            results.append(record)
            continue
        incomplete_reason = _incomplete_steiner_group_reason(
            entry, entry_by_id, steiner_group_by_id
        )
        if incomplete_reason is not None:
            category, group, suggestion = _classify_failure(
                "unrouted",
                reason=incomplete_reason,
                reason_code="steiner_branch_incomplete",
            )
            record.update(
                {
                    "blocking_class": "planning_unrouted",
                    "blocking_reason": incomplete_reason,
                    "reason_code": "steiner_branch_incomplete",
                    "failure_category": category,
                    "failure_group": group,
                    "suggested_action": suggestion,
                }
            )
            results.append(record)
            continue
        if entry.get("status") == "unrouted" or not entry.get("path"):
            reason = str(entry.get("reason", "unrouted"))
            reason_code = str(entry.get("reason_code", "unrouted"))
            category, group, suggestion = _classify_failure(
                "unrouted", reason=reason, reason_code=reason_code
            )
            record.update(
                {
                    "blocking_class": "planning_unrouted",
                    "blocking_reason": reason,
                    "reason_code": reason_code,
                    "failure_category": category,
                    "failure_group": group,
                    "suggested_action": suggestion,
                }
            )
            results.append(record)
            continue
        soft_corridor: dict[str, Any] | None = None
        if override is not None and "waypoints" in override:
            waypoints = [dict(w) for w in override["waypoints"]]
            use_soft_corridor = False
        else:
            waypoints = []
            soft_corridor = _safe_soft_corridor_payload(entry, plan.map_payload)
            use_soft_corridor = True

        check_cancel(cancel, "pcb-route-preflight")
        try:
            request = _execute_route_request(
                plan,
                entry,
                override,
                waypoints,
                soft_corridor=soft_corridor,
            )
            route_result = auto_route_pair(request, data=current_data, cancel=cancel)
        except RouteCancelled:
            raise
        except RouteFailure as exc:
            violated, failure_kind = _failure_violation(exc, request, entry, plan.map_payload)
            category, group, suggestion = _classify_failure(
                "route-failure",
                reason=str(exc),
                failure_kind=failure_kind,
                detail=exc.detail,
            )
            route_evidence: dict[str, Any] = {"waypoints": waypoints}
            if exc.last_path:
                route_evidence["failed_path"] = [
                    [round(float(x), 6), round(float(y), 6)] for x, y in exc.last_path
                ]
            record.update(
                {
                    "blocking_class": (
                        "actionable_constraint"
                        if category == "board_edge"
                        else "not_realizable_by_pns"
                    ),
                    "blocking_reason": str(exc),
                    "failure_category": category,
                    "failure_group": group,
                    "suggested_action": suggestion,
                    "failure_kind": failure_kind,
                    "route": route_evidence,
                }
            )
            if category == "board_edge":
                record["constraint"] = "board_edge"
            if violated:
                record["violated_waypoints"] = [
                    [round(float(x), 6), round(float(y), 6)] for x, y in violated
                ]
            results.append(record)
            continue
        except (FileNotFoundError, ValueError) as exc:
            reason = f"Routing input error: {exc}"
            category, group, suggestion = _classify_failure(
                "route-failure", reason=reason, failure_kind="input-error"
            )
            record.update(
                {
                    "blocking_class": "not_realizable_by_pns",
                    "blocking_reason": reason,
                    "failure_category": category,
                    "failure_group": group,
                    "suggested_action": suggestion,
                    "failure_kind": "input-error",
                    "route": {"waypoints": waypoints},
                }
            )
            results.append(record)
            continue
        except Exception as exc:
            reason = f"Unexpected routing failure ({type(exc).__name__}): {exc}"
            category, group, suggestion = _classify_failure(
                "route-failure", reason=reason, failure_kind="internal-error"
            )
            record.update(
                {
                    "blocking_class": "not_realizable_by_pns",
                    "blocking_reason": reason,
                    "failure_category": category,
                    "failure_group": group,
                    "suggested_action": suggestion,
                    "failure_kind": "internal-error",
                    "route": {"waypoints": waypoints},
                }
            )
            results.append(record)
            continue

        if route_result.waypoint_violated and not use_soft_corridor:
            category, group, suggestion = _classify_failure("waypoint-violation")
            record.update(
                {
                    "blocking_class": "actionable_constraint",
                    "blocking_reason": "route skipped one or more anchor waypoints",
                    "failure_category": category,
                    "failure_group": group,
                    "suggested_action": suggestion,
                    "violated_waypoints": [
                        [round(float(x), 6), round(float(y), 6)]
                        for x, y in route_result.violated_waypoints
                    ],
                    "route": _route_result_evidence(route_result),
                }
            )
            results.append(record)
            continue

        if use_soft_corridor and soft_corridor is not None:
            used_layers = {str(layer) for layer in route_result.layers_used}
            used_layers.update(str(seg.layer) for seg in route_result.segments)
            used_layers.update(str(arc.layer) for arc in route_result.arcs)
            allowed_layers = {str(layer) for layer in soft_corridor["allowed_layers"]}
            disallowed_layers = sorted(used_layers - allowed_layers)
            if disallowed_layers:
                category, group, suggestion = _classify_failure(
                    "corridor-violation", category="layer_not_allowed"
                )
                record.update(
                    {
                        "blocking_class": "actionable_constraint",
                        "blocking_reason": (
                            "routed copper uses a layer outside the plan allowed layers"
                        ),
                        "failure_category": category,
                        "failure_group": group,
                        "suggested_action": suggestion,
                        "disallowed_layers": disallowed_layers,
                        "allowed_layers": sorted(allowed_layers),
                        "route": _route_result_evidence(route_result),
                    }
                )
                results.append(record)
                continue
            via_budget = int(soft_corridor["via_budget"])
            if len(route_result.vias) > via_budget:
                category, group, suggestion = _classify_failure(
                    "corridor-violation", category="via_budget_exceeded"
                )
                record.update(
                    {
                        "blocking_class": "actionable_constraint",
                        "blocking_reason": (
                            f"route used {len(route_result.vias)} via(s), exceeding the "
                            f"plan via_budget {via_budget}"
                        ),
                        "failure_category": category,
                        "failure_group": group,
                        "suggested_action": suggestion,
                        "via_count": len(route_result.vias),
                        "via_budget": via_budget,
                        "route": _route_result_evidence(route_result),
                    }
                )
                results.append(record)
                continue
            outside = _route_outside_guide(
                route_result,
                entry,
                plan.map_payload,
                margin_mm=float(soft_corridor["soft_margin_mm"]),
            )
            if outside is not None:
                category, group, suggestion = _classify_failure(
                    "corridor-violation", category="outside_corridor"
                )
                record.update(
                    {
                        "blocking_class": "actionable_constraint",
                        "blocking_reason": "routed centreline leaves the soft plan corridor",
                        "failure_category": category,
                        "failure_group": group,
                        "suggested_action": suggestion,
                        "outside_point": [
                            round(float(outside[0]), 6),
                            round(float(outside[1]), 6),
                        ],
                        "soft_margin_mm": float(soft_corridor["soft_margin_mm"]),
                        "route": _route_result_evidence(route_result),
                    }
                )
                results.append(record)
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
        if proposed:
            try:
                violations = check_vias(
                    pcb_path,
                    proposed,
                    edge_clearance_mm=plan.edge_clearance_mm,
                    cancel=cancel,
                )
            except RouteCancelled:
                raise
            if violations:
                edge_via = next((v for v in violations if v.kind == "board_edge"), None)
                if edge_via is not None:
                    category, group, suggestion = _classify_failure(
                        "via-violation", category="board_edge"
                    )
                    record.update(
                        {
                            "blocking_class": "actionable_constraint",
                            "blocking_reason": "via_check rejected the route",
                            "failure_category": category,
                            "failure_group": group,
                            "suggested_action": suggestion,
                            "failure_kind": "board-edge",
                            "constraint": "board_edge",
                            "via_violations": [
                                {
                                    "kind": violation.kind,
                                    "message": violation.message,
                                    "detail": violation.detail,
                                }
                                for violation in violations
                            ],
                            "route": _route_result_evidence(route_result),
                        }
                    )
                else:
                    category, group, suggestion = _classify_failure("via-violation")
                    record.update(
                        {
                            "blocking_class": "actionable_constraint",
                            "blocking_reason": "via_check rejected the route",
                            "failure_category": category,
                            "failure_group": group,
                            "suggested_action": suggestion,
                            "via_violations": [
                                {
                                    "kind": violation.kind,
                                    "message": violation.message,
                                    "detail": violation.detail,
                                }
                                for violation in violations
                            ],
                            "route": _route_result_evidence(route_result),
                        }
                    )
                results.append(record)
                continue

        record.update(
            {
                "feasible": True,
                "status": "feasible",
                "route": _route_result_evidence(route_result),
                "via_count": len(route_result.vias),
            }
        )
        results.append(record)

    after_identity = _board_identity(pcb_path)
    after_sha = after_identity[1] if after_identity is not None else None
    if after_identity != plan.identity:
        payload = _preflight_error_payload(
            plan_id,
            "board_changed",
            "board changed during preflight; refusing to report stale feasibility",
            pcb_path,
        )
        payload["board_sha256_before"] = board_sha256_before
        payload["board_sha256_after"] = after_sha
        payload["board_unchanged"] = False
        return payload

    summary = _empty_preflight_summary()
    for record in results:
        summary["total"] += 1
        status = record.get("status")
        if status == "feasible":
            summary["feasible"] += 1
        elif status == "blocked":
            summary["blocked"] += 1
            blocking_class = record.get("blocking_class")
            if blocking_class in (
                "planning_unrouted",
                "not_realizable_by_pns",
                "actionable_constraint",
            ):
                summary[blocking_class] += 1
        elif status == "skipped":
            summary["skipped"] += 1
    return {
        "success": True,
        "plan_id": plan_id,
        "pcb_path": pcb_path,
        "dry_run": True,
        "written": False,
        "edge_clearance_mm": float(plan.edge_clearance_mm),
        "board_sha256_before": board_sha256_before,
        "board_sha256_after": after_sha,
        "board_unchanged": True,
        "summary": summary,
        "results": results,
    }


def _preflight_route_plan_sync(
    plan_id: str,
    selected_ids: list[str],
    overrides: dict[str, dict[str, Any]],
    cancel: CancelToken,
) -> dict[str, Any]:
    """Run preflight evaluation, returning a structured payload on errors."""
    try:
        return _preflight_route_plan_evaluate(plan_id, selected_ids, overrides, cancel)
    except RouteCancelled:
        plan = _live_route_plan(plan_id)
        if plan is None:
            return _preflight_cancelled_payload(plan_id, None)
        return _preflight_cancelled_payload(plan_id, plan.pcb_path, plan.identity[1])
    except Exception as exc:
        plan = _live_route_plan(plan_id)
        return _preflight_error_payload(
            plan_id,
            "error",
            f"route preflight failed: {type(exc).__name__}: {exc}",
            plan.pcb_path if plan is not None else None,
        )


def _replan_error_payload(
    plan_id: str,
    pcb_path: str | None,
    reason: str,
    error: str,
) -> dict[str, Any]:
    return {
        "success": False,
        "plan_id": plan_id,
        "pcb_path": pcb_path,
        "reason": reason,
        "error": error,
        "written": False,
        "written_ids": [],
        "failed_ids": [],
        "remaining_ids": [],
        "written_subnets": [],
        "failed_subnets": [],
        "remaining_subnet_ids": [],
    }


def _replan_route_plan_sync(
    plan_id: str,
    requested_subnet_ids: Any,
    raw_options: Any,
    cancel: CancelToken,
) -> dict[str, Any]:
    """Recompute selected remaining/failed subnets without touching copper."""
    plan = _live_route_plan(plan_id)
    if plan is None:
        return _replan_error_payload(
            plan_id,
            None,
            "plan_not_found",
            f"unknown route plan {plan_id!r}; create a new plan with pcb_route_plan",
        )
    pcb_path = plan.pcb_path
    if _board_identity(pcb_path) != plan.identity:
        return _replan_error_payload(
            plan_id,
            pcb_path,
            "stale_plan",
            "route plan is stale: board changed since plan; create a new plan",
        )

    existing_errors = _plan_entry_list_errors(plan.entries)
    if existing_errors:
        payload = _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            "existing plan entry/entries are malformed: "
            + "; ".join(str(error["message"]) for error in existing_errors)
            + "; plan unchanged (create a new plan with pcb_route_plan)",
        )
        payload.update(_plan_validation_payload_fields(existing_errors))
        return payload

    if requested_subnet_ids is None:
        selected_entries = [
            entry
            for entry in plan.entries
            if isinstance(entry, dict)
            and isinstance(entry.get("subnet_id"), str)
            and entry["subnet_id"] not in plan.executed
        ]
        if not selected_entries:
            return _replan_error_payload(
                plan_id,
                pcb_path,
                "invalid_argument",
                "no remaining (non-executed) subnets to replan",
            )
    else:
        if not isinstance(requested_subnet_ids, list) or not requested_subnet_ids:
            return _replan_error_payload(
                plan_id,
                pcb_path,
                "invalid_argument",
                "subnet_ids must be a non-empty list of subnet ids when provided",
            )
        if not all(isinstance(item, str) for item in requested_subnet_ids):
            return _replan_error_payload(
                plan_id,
                pcb_path,
                "invalid_argument",
                "subnet_ids must contain only strings",
            )
        known_ids = {
            entry["subnet_id"]
            for entry in plan.entries
            if isinstance(entry, dict) and isinstance(entry.get("subnet_id"), str)
        }
        unknown = sorted(set(requested_subnet_ids) - known_ids)
        if unknown:
            return _replan_error_payload(
                plan_id,
                pcb_path,
                "invalid_argument",
                f"unknown subnet_id(s): {', '.join(unknown)}",
            )
        requested_set = set(requested_subnet_ids)
        for group_ids in _plan_steiner_groups(plan.entries):
            if not requested_set.intersection(group_ids):
                continue
            executed_in_group = [sid for sid in group_ids if sid in plan.executed]
            remaining_in_group = [sid for sid in group_ids if sid not in plan.executed]
            if executed_in_group and remaining_in_group:
                return _replan_error_payload(
                    plan_id,
                    pcb_path,
                    "invalid_argument",
                    "Steiner branch group ["
                    f"{', '.join(group_ids)}] has executed legs mixed with non-executed "
                    "siblings; no partial Steiner group can be replanned; create a fresh "
                    "plan with pcb_route_plan after review",
                )
        executed_requested = sorted(set(requested_subnet_ids) & plan.executed)
        if executed_requested:
            return _replan_error_payload(
                plan_id,
                pcb_path,
                "invalid_argument",
                f"cannot replan already-executed subnet_id(s): {', '.join(executed_requested)}",
            )
        wanted = set(requested_subnet_ids)
        selected_entries = [
            entry
            for entry in plan.entries
            if isinstance(entry, dict) and entry.get("subnet_id") in wanted
        ]

    selected_id_set = {entry["subnet_id"] for entry in selected_entries}
    for group_ids in _plan_steiner_groups(plan.entries):
        selected_in_group = [sid for sid in group_ids if sid in selected_id_set]
        if not selected_in_group:
            continue
        executed_in_group = [sid for sid in group_ids if sid in plan.executed]
        remaining_in_group = [sid for sid in group_ids if sid not in plan.executed]
        group_label = ", ".join(group_ids)
        if executed_in_group and remaining_in_group:
            return _replan_error_payload(
                plan_id,
                pcb_path,
                "invalid_argument",
                "Steiner branch group ["
                f"{group_label}] has executed legs mixed with non-executed siblings; "
                "no partial Steiner group can be replanned; create a fresh plan with "
                "pcb_route_plan after review",
            )
        missing_siblings = [sid for sid in remaining_in_group if sid not in selected_id_set]
        if missing_siblings:
            return _replan_error_payload(
                plan_id,
                pcb_path,
                "invalid_argument",
                "Steiner branch group is all-or-nothing; select all sibling legs together: "
                f"{group_label} (missing siblings: {', '.join(missing_siblings)})",
            )

    if raw_options is not None and not isinstance(raw_options, dict):
        return _replan_error_payload(
            plan_id, pcb_path, "invalid_argument", "options must be a dict"
        )
    if raw_options:
        unknown = sorted(set(raw_options) - _ROUTE_OPTION_KEYS)
        if unknown:
            names = ", ".join(repr(key) for key in unknown)
            return _replan_error_payload(
                plan_id,
                pcb_path,
                "invalid_argument",
                f"unknown route option key(s): {names}",
            )
        structural = sorted(set(raw_options) & _STAGE_A_OPTION_KEYS)
        if structural:
            names = ", ".join(repr(key) for key in structural)
            return _replan_error_payload(
                plan_id,
                pcb_path,
                "invalid_argument",
                "pcb_route_replan cannot change Stage A structural option(s): "
                f"{names}; create a fresh plan with pcb_route_plan",
            )
    merged_options = dict(plan.options)
    if raw_options:
        merged_options.update(raw_options)
    try:
        validated_options = _validate_route_options(merged_options)
    except ValueError as exc:
        return _replan_error_payload(plan_id, pcb_path, "invalid_argument", str(exc))

    try:
        tree, identity = _load_with_identity_sync(pcb_path)
    except (OSError, ValueError) as exc:
        return _replan_error_payload(plan_id, pcb_path, "read_failed", f"Cannot read PCB: {exc}")
    format_issue = detect_board_format(tree)
    if format_issue is not None:
        payload = _replan_error_payload(
            plan_id, pcb_path, "unsupported_board_format", format_issue["error"]
        )
        payload.update(format_issue)
        return payload
    if identity != plan.identity:
        return _replan_error_payload(
            plan_id,
            pcb_path,
            "stale_plan",
            "route plan is stale: board changed since plan; create a new plan",
        )
    subnet_filter = [
        {
            "net": entry["net"],
            "from": entry["from"],
            "to": entry["to"],
        }
        for entry in selected_entries
    ]
    try:
        effective_edge = resolve_route_edge_clearance_mm(
            pcb_path, validated_options.get("edge_clearance_mm")
        )
    except RouteFailure as exc:
        return _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            f"{exc}; plan unchanged (create a new plan with pcb_route_plan)",
        )
    try:
        # Structural Stage A options cannot change during replan, so the
        # existing map grid stays authoritative for unselected entries.
        new_map = plan.map_payload
        check_cancel(cancel, "pcb-route-replan")
        new_assignment = assign_subnets(
            pcb_path,
            nets=plan.nets,
            data=tree,
            cancel=cancel,
            congestion_map=new_map,
            progress=None,
            avoid_region_conflicts=True,
            subnet_filter=subnet_filter,
            **_stage_b_options(validated_options),
        )
        check_cancel(cancel, "pcb-route-replan")
    except RouteCancelled:
        return _replan_error_payload(plan_id, pcb_path, "cancelled", "route replan cancelled")
    except PadResolutionError as exc:
        payload = _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            f"{exc}; plan unchanged (create a new plan with pcb_route_plan)",
        )
        payload["cause_reason"] = exc.reason
        payload["validation_errors"] = [{"code": exc.reason, "message": str(exc)}]
        payload.update(exc.details)
        return payload
    except ValueError as exc:
        return _replan_error_payload(plan_id, pcb_path, "invalid_argument", str(exc))

    try:
        new_plan_entries = _plan_entries(new_assignment)
    except _PlanValidationError as exc:
        payload = _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            f"replan produced invalid plan entries ({exc}); "
            "plan unchanged (create a new plan with pcb_route_plan)",
        )
        payload.update(_plan_validation_payload_fields(exc.errors))
        return payload
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        return _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            f"replan produced malformed plan entries ({exc}); "
            "plan unchanged (create a new plan with pcb_route_plan)",
        )
    new_plan_entry_errors = _plan_entry_list_errors(new_plan_entries)
    if new_plan_entry_errors:
        payload = _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            "replan produced malformed/invalid plan entry/entries: "
            + "; ".join(str(error["message"]) for error in new_plan_entry_errors)
            + "; plan unchanged (create a new plan with pcb_route_plan)",
        )
        payload.update(_plan_validation_payload_fields(new_plan_entry_errors))
        return payload
    new_entries_by_id = {str(entry["subnet_id"]): entry for entry in new_plan_entries}
    selected_ids = [entry["subnet_id"] for entry in selected_entries]
    missing = [sid for sid in selected_ids if sid not in new_entries_by_id]
    if missing:
        return _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            "replan decomposition no longer matches subnet_id(s): "
            + ", ".join(missing)
            + "; plan unchanged (create a new plan with pcb_route_plan)",
        )
    malformed_new = [
        f"{sid}: {', '.join(_plan_entry_validation_issues(new_entries_by_id[sid]))}"
        for sid in selected_ids
        if _plan_entry_validation_issues(new_entries_by_id[sid])
    ]
    if malformed_new:
        return _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            "replan produced malformed plan entry/entries: "
            + "; ".join(malformed_new)
            + "; plan unchanged (create a new plan with pcb_route_plan)",
        )
    if _board_identity(pcb_path) != plan.identity:
        return _replan_error_payload(
            plan_id,
            pcb_path,
            "board_changed",
            "board changed during replan; plan unchanged",
        )

    try:
        old_assignment = plan.assignment
        selected_set = set(selected_ids)
        merged_subnets = [
            entry
            for entry in (old_assignment.get("subnets") or [])
            if _plan_subnet_id(entry) not in selected_set
        ] + [
            entry
            for entry in (new_assignment.get("subnets") or [])
            if _plan_subnet_id(entry) in selected_set
        ]
        merged_unrouted = [
            entry
            for entry in (old_assignment.get("unrouted") or [])
            if _plan_subnet_id(entry) not in selected_set
        ] + [
            entry
            for entry in (new_assignment.get("unrouted") or [])
            if _plan_subnet_id(entry) in selected_set
        ]
        merged_subnets, merged_unrouted = _normalize_incomplete_steiner_assignment(
            merged_subnets, merged_unrouted
        )
        merged_assignment = dict(old_assignment)
        merged_assignment["congestion_map"] = new_map
        merged_assignment["subnets"] = merged_subnets
        merged_assignment["unrouted"] = merged_unrouted
        for key in (
            "iterations",
            "converged",
            "stopped_reason",
            "overflow_trend",
            "iteration_history",
            "total_overflow",
            "overflow_edges",
            "pres_fac_final",
            "history",
            "net_selection",
        ):
            if key in new_assignment:
                merged_assignment[key] = new_assignment[key]
        merged_assignment["all_routed"] = not merged_unrouted

        summary, net_intents, all_subnets, all_unrouted, merged_entries = _build_plan_report(
            merged_assignment,
            new_map,
            5,
            tree=tree,
            include_detailed_guide=False,
            options=validated_options,
            edge_clearance_mm=effective_edge,
        )
    except PadResolutionError as exc:
        payload = _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            f"replan could not rebuild complete plan entries ({exc}); "
            "plan unchanged (create a new plan with pcb_route_plan)",
        )
        payload["cause_reason"] = exc.reason
        payload["validation_errors"] = [{"code": exc.reason, "message": str(exc)}]
        payload.update(exc.details)
        return payload
    except _PlanValidationError as exc:
        payload = _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            f"replan could not rebuild complete plan entries ({exc}); "
            "plan unchanged (create a new plan with pcb_route_plan)",
        )
        payload.update(_plan_validation_payload_fields(exc.errors))
        return payload
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        return _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            f"replan could not rebuild complete plan entries ({exc}); "
            "plan unchanged (create a new plan with pcb_route_plan)",
        )
    merged_entry_errors = _plan_entry_list_errors(merged_entries)
    if merged_entry_errors:
        payload = _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            "replan produced duplicate/invalid plan entry/entries: "
            + "; ".join(str(error["message"]) for error in merged_entry_errors)
            + "; plan unchanged (create a new plan with pcb_route_plan)",
        )
        payload.update(_plan_validation_payload_fields(merged_entry_errors))
        return payload
    final_entries_by_id = {
        entry["subnet_id"]: entry
        for entry in merged_entries
        if isinstance(entry, dict) and isinstance(entry.get("subnet_id"), str)
    }
    expected_ids = {
        entry["subnet_id"]
        for entry in plan.entries
        if isinstance(entry, dict) and isinstance(entry.get("subnet_id"), str)
    }
    missing_final = [sid for sid in selected_ids if sid not in final_entries_by_id]
    missing_existing = sorted(expected_ids - set(final_entries_by_id))
    malformed_final = [
        f"{sid}: {', '.join(_plan_entry_validation_issues(final_entries_by_id[sid]))}"
        for sid in sorted(final_entries_by_id)
        if _plan_entry_validation_issues(final_entries_by_id[sid])
    ]
    if len(final_entries_by_id) != len(merged_entries) or missing_final or missing_existing:
        missing_ids = [*missing_final, *missing_existing]
        detail = (
            "missing: " + ", ".join(missing_ids)
            if missing_ids
            else f"entry count mismatch ({len(final_entries_by_id)} unique vs "
            f"{len(merged_entries)} entries)"
        )
        return _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            f"replan produced an inconsistent entry set ({detail}); "
            "plan unchanged (create a new plan with pcb_route_plan)",
        )
    if malformed_final:
        return _replan_error_payload(
            plan_id,
            pcb_path,
            "replan_failed",
            "replan produced incomplete plan entry/entries: "
            + "; ".join(malformed_final)
            + "; plan unchanged (create a new plan with pcb_route_plan)",
        )
    selected_subnet_reports = [item for item in all_subnets if item["subnet_id"] in selected_set]
    selected_unrouted_reports = [item for item in all_unrouted if item["subnet_id"] in selected_set]
    superseded_entries: list[dict[str, Any]] = []
    for old_entry in selected_entries:
        sid = old_entry["subnet_id"]
        new_entry = final_entries_by_id[sid]
        old_status = str(old_entry.get("status", "unrouted"))
        new_status = str(new_entry.get("status", "unrouted"))
        old_category = old_entry.get("failure_category")
        if old_category is None and old_status == "unrouted":
            old_category = _classify_failure(
                "unrouted",
                reason=str(old_entry.get("reason", "unrouted")),
                reason_code=str(old_entry.get("reason_code", "unrouted")),
            )[0]
        new_category = new_entry.get("failure_category")
        if new_category is None and new_status == "unrouted":
            new_category = _classify_failure(
                "unrouted",
                reason=str(new_entry.get("reason", "unrouted")),
                reason_code=str(new_entry.get("reason_code", "unrouted")),
            )[0]
        superseded_entries.append(
            {
                "subnet_id": sid,
                "old_status": old_status,
                "new_status": new_status,
                "old_failure_category": old_category,
                "new_failure_category": new_category,
            }
        )
    failed_ids = [
        sid for sid in selected_ids if final_entries_by_id[sid].get("status") == "unrouted"
    ]
    executed_ids = sorted(plan.executed)
    remaining_ids = [
        entry["subnet_id"] for entry in merged_entries if entry["subnet_id"] not in plan.executed
    ]

    with _ROUTE_PLANS_LOCK:
        current = _ROUTE_PLANS.get(plan_id)
        expired = current is not None and (
            time.time() - current.created_at > _ROUTE_PLAN_TTL_SECONDS
        )
        if current is not plan or expired:
            return _replan_error_payload(
                plan_id,
                pcb_path,
                "plan_not_found",
                f"unknown route plan {plan_id!r}; create a new plan with pcb_route_plan",
            )
        plan.options = validated_options
        plan.assignment = merged_assignment
        plan.map_payload = new_map
        plan.entries = merged_entries
        plan.edge_clearance_mm = effective_edge

    return {
        "success": True,
        "plan_id": plan_id,
        "pcb_path": pcb_path,
        "replanned_subnet_ids": selected_ids,
        "superseded_subnet_ids": selected_ids,
        "superseded_entries": superseded_entries,
        "options": dict(validated_options),
        "edge_clearance_mm": effective_edge,
        "summary": summary,
        "nets": net_intents,
        "subnets": selected_subnet_reports,
        "unrouted": selected_unrouted_reports,
        "executed_subnet_ids": executed_ids,
        "written": False,
        "written_ids": [],
        "failed_ids": failed_ids,
        "remaining_ids": remaining_ids,
        "written_subnets": [],
        "failed_subnets": failed_ids,
        "remaining_subnet_ids": remaining_ids,
    }


def _preflight_route_plan_worker(
    plan_id: str,
    selected_ids: list[str],
    overrides: dict[str, dict[str, Any]],
    cancel: CancelToken,
    owner: _RouteLockOwner,
) -> dict[str, Any]:
    try:
        try:
            return _preflight_route_plan_sync(plan_id, selected_ids, overrides, cancel)
        except RouteCancelled:
            plan = _live_route_plan(plan_id)
            if plan is None:
                return _preflight_cancelled_payload(plan_id, None)
            return _preflight_cancelled_payload(plan_id, plan.pcb_path, plan.identity[1])
    finally:
        owner.worker_finished()


def _replan_route_plan_worker(
    plan_id: str,
    subnet_ids: Any,
    options: Any,
    cancel: CancelToken,
    owner: _RouteLockOwner,
) -> dict[str, Any]:
    try:
        return _replan_route_plan_sync(plan_id, subnet_ids, options, cancel)
    finally:
        owner.worker_finished()


def _backup_status_phrase(pcb_path: str) -> str:
    """Describe whether the board's ``.bak`` backup exists."""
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
        clearance: Annotated[float, Field(strict=True)] | None = None,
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
        ``{}``) for defaults.  Board-stable config lives here; via sizing,
        corner shape, and shove depth are NOT knobs — they come from the
        board's design rules and netclasses.  Clearance resolves from the
        board's design rules; the optional top-level ``clearance`` is an
        explicit minimum/fallback, not an unrestrained knob (see below).

        Interface v3: the VLM control surface — ``waypoints``, ``dry_run``
        — lives at the TOP LEVEL (the caller touches these often);
        board-stable config and rare tweaks stay in ``options``
        (``via_pairs``, ``turn_penalty``, ``layer_hint``).

        PCB coordinates: mm, +X right, **+Y down**, rotation
        **CCW-positive on screen** (KiCad PCB convention).

        The track's width defaults to the net's netclass ``track_width`` from
        the matching ``.kicad_pro`` (or 0.25 mm if no project file is
        found).  Clearance is taken from the board's effective design rules
        (see :mod:`kcaa.utils.pcb_design_rules`) unless an explicit
        top-level ``clearance`` is supplied: with resolvable project rules
        the effective clearance is ``max(project_clearance, clearance)``;
        when project rules are unavailable (no ``.kicad_pro`` or no
        design-rules section) the explicit value is used directly; a
        malformed/corrupt ``.kicad_pro`` still fails loudly.  ``None``
        (default) preserves the design-rule-only behavior and the existing
        actionable error when rules are missing.  Board-edge copper
        clearance is resolved through the same router rule as Stage-C
        (project ``copper_edge_clearance`` when present, otherwise KiCad's
        default 0.5 mm) and enforced for tracks/arcs/vias; malformed project
        files fail loudly as well.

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
            clearance: Optional explicit minimum clearance (mm).  ``None``
                (default) uses the board's design rules only.  When project
                design rules resolve, effective clearance is
                ``max(project_clearance, clearance)`` (never smaller than
                either); when rules are unavailable (for example a reference
                board copied without its ``.kicad_pro``, or a project with
                no design-rules section) the explicit value is used
                directly.  A malformed/corrupt ``.kicad_pro`` is never
                bypassed.  Must be a positive finite non-boolean number.
                MCP schema validation rejects boolean/string values before
                this handler; admitted non-positive numbers and invalid
                direct-call values (including NaN/inf) return the structured
                ``clearance must be a positive finite number`` error before
                any board lock/lookup/write.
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
        if clearance is not None:
            try:
                clearance = _positive_float(clearance, "clearance")
            except ValueError as exc:
                return {"error": str(exc)}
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
            clearance=clearance,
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
        clearance: Annotated[float, Field(strict=True)] | None = None,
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

        An invalid top-level ``clearance`` is rejected before any board
        lock/lookup or write (nothing is written, no ``.bak``): MCP schema
        validation rejects boolean/string values before this handler, while
        admitted non-positive numbers and invalid direct-call values
        (including NaN/inf) return the structured ``clearance must be a
        positive finite number`` error.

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
        ``pcb_route_pad_to_pad`` machinery.  Clearance resolves like
        ``pcb_route_pad_to_pad``: design rules by default, optional explicit
        top-level floor/fallback (``max(project, explicit)`` with rules,
        explicit directly when rules are unavailable, malformed project still
        loud).  Board-edge clearance resolves and enforces the same effective
        rule as ``pcb_route_pad_to_pad`` (project rule or default 0.5 mm).
        ``dry_run=True`` computes the same route and split preview in memory
        (including the guards) but never writes the board and never creates a
        ``.bak``.

        Args:
            pcb_path: Absolute path to the ``.kicad_pcb`` file.
            net: Net name whose existing copper carries both endpoints.
            start: Start endpoint ``{"x": mm, "y": mm, "layer": "F.Cu"}``.
                mm, +Y down, CCW-positive rotation on screen.
            end: End endpoint in the same ``{x, y, layer}`` form.
            ctx: MCP context (unused).
            width: Override the netclass track width (mm); ``None``
                resolves from the netclass/default like
                ``pcb_route_pad_to_pad``.  Via sizing resolves from the
                board's design rules/netclasses.
            clearance: Optional explicit minimum clearance (mm), with the
                same validation and precedence/fallback contract as
                ``pcb_route_pad_to_pad``: ``None`` (default) uses the design
                rules only; with resolvable project rules the effective
                clearance is ``max(project_clearance, clearance)``; when
                project rules are unavailable (no ``.kicad_pro`` or no
                design-rules section) the explicit value is used directly;
                a malformed/corrupt ``.kicad_pro`` still fails loudly.  Must
                be a positive finite non-boolean number.  MCP schema
                validation rejects boolean/string values before this
                handler; admitted non-positive numbers and invalid direct-call
                values (including NaN/inf) return the structured ``clearance
                must be a positive finite number`` error before any board
                lock/lookup/write.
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
            the router reports one).  Invalid ``clearance`` or opt-in flags
            are rejected before any board lock/lookup: MCP schema validation
            rejects boolean/string ``clearance`` before the handler, while
            admitted non-positive numbers and direct-call invalid values
            return structured ``{"error": ...}``; direct calls also return
            ``{"error": ...}`` for invalid opt-in flags.  Endpoint validation
            errors return a structured ``{"error": ..., "reason": ...,
            "net": ..., "written": false, "backup_path": null}`` payload
            before any routing, and the connectivity guards return the #482
            shape (``already_connected`` / ``same_net_contact`` /
            ``connectivity_regression``).
        """
        if clearance is not None:
            try:
                clearance = _positive_float(clearance, "clearance")
            except ValueError as exc:
                return {"error": str(exc)}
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
                clearance=clearance,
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
        nothing is written until the whole pair validates.  ``gap`` and
        ``via_gap`` are coupled pair spacing, not board clearance: board
        clearance still resolves from the project design rules only (no
        explicit clearance override), so a board without project design
        rules still fails loudly for pair routing.

        Edge-clearance scope (#560): ``pcb_route_diff_pair`` is currently
        out of Stage-C board-edge clearance scope.  The corridor is
        confined only by the pair envelope against the board outline (no
        extra project/default edge clearance), and paired-via validation
        applies the project ``copper_edge_clearance`` only (no explicit
        option or 0.5 mm fallback).  Use ``pcb_route_pad_to_pad`` /
        ``pcb_route_points`` or Stage-C ``pcb_route_plan``/``execute`` when
        strict board-edge clearance is required; paired via/trace edge
        clearance is a tracked follow-up.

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
    async def pcb_route_plan(
        pcb_path: str,
        nets: list[str] | None = None,
        options: dict | None = None,
        include_congestion_map: StrictBool = False,
        include_detailed_guide: StrictBool = False,
        max_hotspots: int = 5,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Build a read-only coarse routing plan (Stage A/B) and return an LLM report.

        Runs only Stage A (the per-layer congestion map) and Stage B (subnet
        decomposition and negotiated assignment).  It is strictly read-only:
        the board bytes and mtime are unchanged and no ``.bak`` is created.
        The returned opaque ``plan_id`` binds the board file fingerprint,
        the validated request options and the current assignment state; pass
        it to ``pcb_route_execute`` to write selected subnets.

        Default report (``detail: "soft"``; concise net/subnet intent, no
        dense per-node anchor chains; raw ``congestion_map`` is omitted
        unless ``include_congestion_map=True``):

        * ``summary``: ``iterations``, ``converged``, ``stopped_reason``
          (``converged`` / ``max_iterations`` / ``stagnant``),
          ``overflow_trend``, ``iteration_history``, effective
          ``max_iterations`` / ``stagnation_patience`` / ``options``,
          ``total_overflow``, ``assigned`` / ``unassigned`` counts,
          ``all_routed``, selected
          ``nets``, grid ``pitch_mm`` / ``origin_mm`` / ``layers``,
          ``routing_order`` (subnet ids by routing priority),
          ``hotspots`` (top overflow edges limited by ``max_hotspots``:
          layer, region ``a``/``b`` grid coordinates, millimetre midpoint
          ``mm``, ``overflow``, ``usage``, ``capacity``, ``affected_nets``,
          ``pads`` and ``nearby_refs``) and ``edge_clearance_mm`` (the
          effective board-edge copper clearance).  The top-level report
          also carries ``edge_clearance_mm``.
        * ``nets``: one coarse intent per selected net with ``status``,
          ``priority`` / ``difficulty`` / ``estimated_cost``,
          ``allowed_layers`` (ordered board-stack union of planned corridor
          layers), ``preferred_layers`` (corridor traversal order),
          ``via_budget`` (planned corridor layer transitions) /
          ``via_preference``, ``subnets`` ids, ``pads``, ``topology``
          (subnet edges + Steiner branch points), per-subnet ``corridors``,
          net-scoped ``hotspots`` (all matching overflow edges, not limited
          by ``max_hotspots``) and any ``unrouted`` reasons.
        * ``subnets``: one soft intent per assigned subnet with
          ``subnet_id``, ``net``, ``from`` / ``to`` (``ref.pad`` or a
          synthetic Steiner branch point with ``xy``),
          ``priority`` / ``difficulty`` / ``estimated_cost``,
          ``steiner_branch``, ``corridor`` (ordered coarse regions
          ``{layer, col, row}`` on the plan grid plus ``pitch_mm``,
          ``origin_mm`` and ``soft_margin_mm``), ``allowed_layers``
          (ordered board-stack subset covered by the corridor; empty when
          unrouted), ``preferred_layers`` (corridor traversal order),
          ``via_budget`` (number of planned corridor layer transitions) and
          ``via_preference``.
        * ``unrouted``: one entry per unassigned subnet with ``subnet_id``,
          ``net``, ``from`` / ``to``, the same soft intent fields (empty
          corridor/allowed/preferred layers and zero via budget), a
          structured ``reason`` plus machine-readable ``reason_code``
          (``no_region``, ``pad_isolated``, ``steiner_branch_incomplete``,
          ``no_path`` or ``unrouted``), ``pads``, ``nearby_pads``,
          ``nearby_refs``, linked ``hotspots`` (all matching overflow edges),
          ``failure_category``, ``failure_group``, ``suggested_action`` and
          ``failure_context``.

        Synthetic Steiner branch legs are planned all-or-nothing per connected
        branch point: if any leg is unrouted, every sibling leg is reported as
        unrouted with ``reason_code="steiner_branch_incomplete"`` and no
        partial dangling branch is writable.  Pad-region access uses every
        region cell overlapped by a pad's own copper when the pad-centre cell
        is isolated by the pad's clearance-buffered obstacle (common for large
        SMD and THT connector pads on a grid line).

        Plan subnet IDs are unique (#553): deduplication is scoped per
        footprint, and one logical ``(footprint, pad_number)`` pin collapses
        only to the first valid net-connected center/copper-bearing pad
        instance.  Empty/blank net names (``(net "")``, e.g. netless NPTH
        mounting-hole pads) are netless and excluded from default plan scope
        and decomposition; explicit blank/unknown ``nets`` are rejected with
        the unknown-net error and create no plan.  A netless or malformed
        first same-number pad never shadows a later connected pad; its exact
        center/layers are used by
        Stage B and net-aware Stage C lookups, so multi-pad same-number
        footprints never emit self-pair subnets or duplicate IDs, and a net
        collapsing to one logical pin is not planned.  ``assigned``/
        ``unassigned`` and per-net ``subnets``/``pads`` count unique
        logical subnets/pins.  Same-number pads assigned to different nets
        in one footprint are not disambiguated: the call returns
        ``success: false``, ``reason: "conflicting_duplicate_pad_numbers"``,
        ``conflicts`` (``ref``/``pad``/``nets``), ``conflict_count`` and
        ``validation_errors`` without silently dropping a net.  Reference
        tracking covers all footprints with non-empty references, including
        padless footprints: duplicate references fail when any group member
        has a net-connected pad (all-netless groups remain allowed), and
        missing/empty references fail for net-connected footprints, returning
        ``success: false``, ``reason: "ambiguous_footprint_reference"``,
        ``footprint_reference_errors`` and
        ``footprint_reference_error_count``.  Duplicate ``subnet_id``
        assignment entries return ``success: false``,
        ``reason: "duplicate_subnet_id"``, ``validation_errors``,
        ``duplicate_subnet_ids``, ``duplicate_subnet_id_counts`` and
        ``duplicate_entry_count``; malformed raw assignment entries return
        ``success: false``, ``reason: "invalid_plan_entry"`` with
        section/index/issues validation details.  Every error creates no
        plan and leaves the board untouched.

        Dense legacy detail is opt-in with ``include_detailed_guide=True``
        (``detail: "full"``): it adds millimetre ``anchors`` (guide anchor
        chain), ``layer_sequence``, ``via_points`` and legacy ``cost`` to
        each subnet/unrouted entry for debugging and backward inspection.

        ``options`` are the board-stable Stage A/B knobs: ``track_width_mm``
        and ``clearance_mm`` are required; optional keys are ``pitch_mm``,
        ``via_diameter_mm``, ``via_penalty_mm``, ``history_growth``,
        ``max_iterations`` (default 10), ``stagnation_patience`` (default
        4), ``pres_fac_init``, ``pres_fac_mult``, ``pres_fac_cap`` and
        ``edge_clearance_mm`` (finite non-negative non-boolean).  Effective
        board-edge clearance resolves from the project
        ``copper_edge_clearance`` plus ``edge_clearance_mm`` as
        ``max(project, explicit)``; when project rules are unavailable the
        explicit value is used, otherwise KiCad's default 0.5 mm applies.
        Malformed project files fail loudly and explicit can never weaken
        project rules.  Unknown keys or invalid values return
        ``{"error": ...}``.  The
        result is deterministic: the input order of
        ``nets`` does not affect the report.  No ``kicad-cli`` is needed and
        no router or PNS geometry is changed here.

        Args:
            pcb_path: Absolute path to the ``.kicad_pcb`` file.
            nets: Net names to plan, or ``None`` for every net with at least
                two pads.  Empty/blank net names (for example netless NPTH
                ``(net "")`` pads) are treated as netless and excluded from
                plan scope and decomposition; an explicit blank or unknown
                net is rejected with the unknown-net error.
            options: Board-stable plan options (see above).
            include_congestion_map: Strict JSON boolean (``true``/``false``;
                strings such as ``"yes"``/``"true"`` and numbers such as
                ``1``/``0`` are rejected at the MCP schema boundary and by
                the direct guard).  Include the raw Stage-A map under
                ``congestion_map`` (default ``False``; the report normally
                omits this large payload).
            include_detailed_guide: Strict JSON boolean (``true``/``false``;
                non-booleans are rejected).  Include the legacy dense
                anchor/layer/via guide fields under ``anchors``,
                ``layer_sequence``, ``via_points`` and ``cost`` and set
                ``detail="full"`` (default ``False``; soft intent only).
            max_hotspots: Maximum number of top congestion hotspots to
                include in ``summary.hotspots`` (int >= 1, default 5).
            ctx: MCP context (unused).

        Returns:
            On success: ``{"success": True, "plan_id", "pcb_path",
            "net_selection", "options", "edge_clearance_mm", "detail",
            "summary", "nets", "subnets", "unrouted"}`` plus optional
            ``"congestion_map"``.
            Invalid arguments return ``{"error": ...}``.  If the board
            changes during planning no plan is stored and an error is
            returned.
        """
        if nets is not None and (
            not isinstance(nets, list) or not all(isinstance(net, str) for net in nets)
        ):
            return {"error": "nets must be a list of net names"}
        if not isinstance(include_congestion_map, bool):
            return {
                "error": (
                    "include_congestion_map must be a JSON boolean (true/false); "
                    "strings and numbers are not accepted"
                )
            }
        if not isinstance(include_detailed_guide, bool):
            return {
                "error": (
                    "include_detailed_guide must be a JSON boolean (true/false); "
                    "strings and numbers are not accepted"
                )
            }
        if isinstance(max_hotspots, bool) or not isinstance(max_hotspots, int) or max_hotspots < 1:
            return {"error": "max_hotspots must be an int >= 1"}
        try:
            validated = _validate_route_options(options)
        except ValueError as exc:
            return {"error": str(exc)}
        cancel = CancelToken()
        try:
            return await _to_thread(
                _build_route_plan_sync,
                pcb_path,
                nets,
                validated,
                include_congestion_map,
                include_detailed_guide,
                max_hotspots,
                cancel,
            )
        except asyncio.CancelledError:
            cancel.cancel()
            raise

    @mcp.tool()
    async def pcb_route_execute(
        plan_id: str,
        pcb_path: str,
        selector: dict | None = None,
        overrides: dict | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Execute selected subnets of a route plan through PNS (Stage C only).

        ``plan_id`` comes from ``pcb_route_plan`` and ``pcb_path`` must name
        the same board (compared after canonical path normalization).
        Only Stage C is run: by default each selected subnet's **soft
        region corridor** is handed to the PNS engine as sparse, tolerant
        waypoint gates plus one required via gate per corridor layer
        change.  PNS owns the actual path geometry, local detours, waypoint
        gate tolerance and micro-shift of the via site within the gate
        tolerance; P0 keeps the corridor layer sequence and via count fixed
        (``allowed_layers`` is the corridor layer set and ``via_budget`` is
        the planned transition count).  Missed waypoint gates are
        informational; a via gate with no DRC-clean site within tolerance
        or a transition rejected by ``via_pairs`` returns ``route-failure``
        with an actionable ``failure_category``.  There is **no automatic
        re-negotiation, corridor retry or rework**; corridor/layer/
        via-budget exits, via-check rejections and router failures are
        returned as structured per-subnet evidence (reason, category,
        suggested action, violated or out-of-bounds positions, routed
        segments/vias) for the agent to review and repair.  Board-edge
        failures enforce the plan's effective ``edge_clearance_mm``
        (project ``copper_edge_clearance`` combined as ``max`` with the
        optional plan option; 0.5 mm default when no project rules) and
        return structured ``failure_category: "board_edge"`` /
        ``failure_group: "clearance_violation"`` /
        ``failure_kind: "board-edge"`` / ``constraint: "board_edge"``
        with no violating copper written; the top-level result carries the
        effective ``edge_clearance_mm``.

        Selection and overrides:

        * ``selector`` (optional dict): ``{"nets": [...], "subnet_ids":
          [...]}`` restricts execution to the matching subnets (intersection
          when both are given).  Unknown nets/subnet ids are rejected; a
          selector matching nothing is an error.  With ``None`` every plan
          subnet is selected in canonical order.
        * ``overrides`` (optional dict keyed by ``subnet_id``): per-subnet
          edits with keys ``skip`` (bool, skip the subnet),
          ``waypoints`` (a ``pcb_route_pad_to_pad``-style explicit anchor
          chain: ``{"kind": "waypoint", "pos": [x, y], "tol_mm"?}`` or
          ``{"kind": "via", "pos": [x, y], "to_layer", "tol_mm"?}``;
          supplying it replaces the soft plan guide for that subnet and
          re-enables the explicit anchor-chain/corridor behavior;
          ``include_detailed_guide=True`` report ``anchors`` entries are
          accepted directly, with their report-only ``layer`` /
          ``from_layer`` keys ignored),
          ``layer_hint`` (preferred layer; only valid together with
          explicit ``waypoints`` -- rejected with ``invalid_argument``
          without them because the soft corridor fixes the layer sequence)
          and ``via_pairs`` (allowed ``[from_layer, to_layer]`` transitions;
          with the soft corridor it can only restrict the corridor's
          required transitions, not rewrite its layer sequence).  Unknown
          keys, unknown subnet ids, unknown anchor kinds and invalid values
          are rejected with ``{"error", "reason": "invalid_argument", ...}``.
          Subnets without a waypoint override use the soft plan corridor:
          route copper must stay in the corridor tube (cells buffered by
          ``soft_margin_mm`` = one grid pitch), use only ``allowed_layers``
          and stay within ``via_budget``; explicit ``waypoints`` overrides
          replace the corridor check and keep the historical dense-chain
          contract.

        Write semantics: after validation and the stale check, under the
        route lock execute captures ``board_sha256_before`` from the
        pre-call board bytes and lazily saves a byte-exact automatic
        checkpoint through the checkpoint manager
        (``label="pcb_route_execute"``, default storage outside the project)
        immediately before the first actual board write.  Calls that write
        no copper (all selected subnets skipped, unrouted, malformed,
        pre-write route-failure/corridor-violation, partial/skipped/mixed
        Steiner group refusals or no-write batches) create no checkpoint and
        report ``checkpoint_id: null`` with no-checkpoint
        ``restore_guidance``.  The board identity is re-checked immediately
        before checkpoint creation; a foreign change before/during the
        checkpoint read discards any just-created checkpoint file and
        returns ``success: false``, ``reason: "external_conflict"`` with
        ``checkpoint_id: null`` and no-checkpoint/external-save guidance.
        A checkpoint failure aborts the call before the write with
        ``success: false``, ``reason: "checkpoint_failed"``, no board/
        ``.bak`` change and no checkpoint file.  Each successful non-Steiner
        subnet is committed atomically in selection order under the
        per-board single-writer route lock, with a pre-write identity check,
        a ``.bak`` backup, post-write copper island/connectivity validation
        (restored on failure) and the shared
        ``_commit_board_with_postcheck`` rollback semantics.

        Synthetic Steiner branch groups (the same connected ``#steiner``
        groups used by plan/replan) execute atomically: all selected legs of
        a group are routed sequentially against one working in-memory board
        snapshot (base board plus earlier legs' staged copper and shove
        displacements, visible to later-leg via placement/validation), their
        new copper (segments/arcs/vias and displaced tracks) is staged
        together, and the whole branch is committed in
        **one** ``_commit_board_with_postcheck`` call (one save, one
        pre-write identity check, one branch-level postcheck).  Intermediate
        ``#steiner->#steiner`` legs are never written or connectivity-checked
        alone.  Before commit a combined-board audit checks the final staged
        copper against final-board foreign-net obstacles using the plan
        clearance and rejects positive-length collinear same-net track/arc
        overlap and duplicate identical same-net vias (zero-length point
        contacts are outside this overlap audit); clearance failure returns
        ``route-failure`` with
        ``reason_code``/``failure_category``/``failure_group``
        ``"clearance_violation"`` and staged-leg coverage failure returns
        ``route-failure``/``steiner_branch_aborted``, both writing nothing.
        The branch-level postcheck verifies staged leg coverage equals the
        complete group, every involved net keeps its copper-island partition
        (no split, no increase, no isolated new island; zero-initial-copper
        nets may form one island), every resolved plan pad centre and
        synthetic Steiner point connects to one common anchor per net, and
        no new track/arc endpoint is dangling with allowed-layer-aware plan
        endpoints (multilayer pads accept their copper layers, a via may
        join a layer it spans, and a wrong-layer free endpoint at a planned
        point is rejected precommit); per-leg corridor/layer/via/waypoint
        checks still run before staging.  A group is all-or-nothing:
        * a selector omitting some legs returns ``route-failure`` with
          ``reason_code: "steiner_branch_partial_selection"`` for each
          selected leg and writes nothing;
        * ``skip: true`` on any group leg returns ``status: "skipped"``
          (``reason: "skipped_by_override"``) for that leg and
          ``route-failure``/``reason_code: "steiner_branch_aborted"`` for
          its selected siblings;
        * malformed legs carry ``invalid_plan_entry`` while their siblings
          carry ``steiner_branch_aborted``;
        * a mixed executed/non-executed group returns ``skipped``/
          ``already_executed`` for selected executed legs and
          ``route-failure``/``steiner_branch_mixed_executed`` for selected
          non-executed legs (create a fresh plan; no partial branch);
        * withheld/unrouted incomplete groups keep the existing
          ``unrouted``/``steiner_branch_incomplete`` results and write
          nothing;
        * a routing/corridor/via failure on any leg keeps that leg's real
          failure status/reason and marks the other selected legs
          ``route-failure``/``steiner_branch_aborted``; a group commit or
          postcheck failure restores the pre-branch board state and reports
          every selected group leg as ``postcheck-failed`` (or
          ``write-failed``), never ``written``.
        No leg of a rolled-back/aborted branch remains on disk and no
        checkpoint is created when failure occurs before a commit.  A
        failed group does not undo previously committed non-group entries
        and later selected entries still run (report-and-continue).  A
        successful group commit records every group leg in ``written_ids``
        and ``plan.executed`` and advances the board identity once.
        Unselected subnets and all existing copper not displaced by the
        PNS shove stay untouched.  A failed subnet writes no copper and the
        remaining selected subnets still run (report-and-continue).
        Malformed or
        incomplete plan entries (including non-finite/huge numeric path/via
        cells or endpoints) never raise a raw exception or abort the
        batch: each affected selected subnet returns a structured
        ``route-failure`` result with ``failure_category:
        "invalid_plan_entry"``, ``reason_code: "invalid_plan_entry"``,
        ``failure_group: null`` and actionable ``suggested_action``, while
        sibling subnets continue.  Unexpected router errors are likewise
        converted to per-subnet ``route-failure`` records with
        ``failure_kind: "internal-error"``.  Cancellation
        rolls the whole call back to its pre-call bytes and ``.bak`` state
        and returns ``cancelled: True``.  If an external writer changes the
        board during execution, that save is never overwritten or rolled
        back: the call stops with ``reason: "external_conflict"`` and
        reports the per-subnet results obtained so far.  Rollback/restore
        is always explicit via ``restore_pcb_checkpoint``; nothing restores
        automatically.

        Plan lifecycle / re-entrancy: the plan is stale when the board file
        no longer matches the plan's recorded fingerprint (external edit or
        any write outside this plan); stale plans are refused with
        ``reason: "stale_plan"`` and write nothing.  After a completed
        execution the plan's fingerprint advances to the new board
        identity and the written subnets are recorded as executed, so the
        remaining subnets can be executed later with the same ``plan_id``
        against the evolving board as long as no external edit intervenes.
        Re-selecting an executed subnet returns ``status: "skipped"`` with
        ``reason: "already_executed"`` (no duplicate copper); failed
        subnets are not marked executed and may be retried, possibly with
        new overrides.  Plans expire after one hour.  No ``kicad-cli`` is
        needed.

        Returns:
            ``{"success", "plan_id", "pcb_path", "written", "backup_path",
            "results", "checkpoint_id", "checkpoint_sha256",
            "board_sha256_before", "board_sha256_after", "restore_tool",
            "restore_guidance", "written_subnets", "failed_subnets",
            "skipped_subnets", "executed_subnet_ids",
            "remaining_subnet_ids", "written_ids", "failed_ids",
            "skipped_ids", "remaining_ids"}`` on a completed call (aliases
            consistent on
            all return paths, including early validation with
            ``checkpoint_id: null`` and no-checkpoint guidance); each result
            has ``subnet_id``, ``net``, ``status`` (``written``,
            ``rolled-back``, ``skipped``, ``unrouted``, ``route-failure``,
            ``waypoint-violation``, ``corridor-violation``,
            ``via-violation``, ``postcheck-failed``, ``write-failed``,
            ``external-conflict`` or ``not-attempted``) and status-specific
            evidence.  ``written`` results carry ``segments``, ``arcs``,
            ``vias``, ``start``, ``end``, ``layers_used``, ``via_sites`` and
            ``backup_path``; actionable failures carry
            ``failure_category``, ``failure_group``, ``suggested_action``,
            ``failure_context`` and linked ``hotspots``; ``unrouted`` results
            carry the plan's ``reason`` and ``reason_code`` (including
            ``steiner_branch_incomplete`` for withheld Steiner siblings);
            corridor/layer/via-budget failures carry ``outside_point`` or
            ``disallowed_layers`` / ``via_count`` / ``via_budget`` plus
            ``route``; via failures carry ``via_violations`` plus
            ``route``; route failures carry
            ``failure_kind``/``violated_waypoints``/``route`` evidence and
            via-gate failures use ``failure_category`` values
            ``via_site_unavailable`` or ``via_transition_not_allowed``;
            board-edge failures use ``failure_category: "board_edge"``,
            ``failure_group: "clearance_violation"``,
            ``failure_kind: "board-edge"`` and ``constraint: "board_edge"``,
            and the top-level result includes the effective
            ``edge_clearance_mm``.  Steiner branch results additionally use
            ``reason_code``/``failure_category`` values
            ``steiner_branch_partial_selection``,
            ``steiner_branch_mixed_executed`` and
            ``steiner_branch_aborted`` (operational,
            ``failure_group: null``) with actionable ``suggested_action``;
            results are returned in canonical selection/plan order with
            exactly one record per selected entry.
            Argument/plan errors return ``{"success": False, "error",
            "reason", ...}`` without writing or creating a checkpoint.

        Args:
            plan_id: Opaque id returned by ``pcb_route_plan``.
            pcb_path: Board path the plan was created for (required for the
                plugin's snapshot/dirty policy and path verification).
            selector: Optional net/subnet subset selector.
            overrides: Optional per-subnet overrides keyed by ``subnet_id``.
            ctx: MCP context (unused).
        """
        if not isinstance(plan_id, str) or not plan_id:
            return _execute_early_payload("invalid_argument", "plan_id must be a non-empty string")
        if not isinstance(pcb_path, str) or not pcb_path:
            return _execute_early_payload(
                "invalid_argument",
                "pcb_path must be a non-empty string",
                plan_id=plan_id,
            )
        format_issue = await _board_format_issue_async(pcb_path)
        if format_issue is not None:
            payload = _execute_early_payload(
                "unsupported_board_format",
                format_issue["error"],
                plan_id=plan_id,
                pcb_path=pcb_path,
            )
            payload.update(format_issue)
            return payload
        _prune_route_plans()
        with _ROUTE_PLANS_LOCK:
            plan = _ROUTE_PLANS.get(plan_id)
        if plan is None:
            return _execute_early_payload(
                "plan_not_found",
                f"unknown route plan {plan_id!r}; create a new plan with pcb_route_plan",
                plan_id=plan_id,
                pcb_path=pcb_path,
            )
        if _canonical_board_path(pcb_path) != _canonical_board_path(plan.pcb_path):
            return _execute_early_payload(
                "invalid_argument",
                "pcb_path does not match the board the plan was created for",
                plan_id=plan_id,
                pcb_path=plan.pcb_path,
                plan=plan,
            )
        selected, selection_error = _validate_plan_selector(plan, selector)
        if selection_error is not None:
            return _execute_early_payload(
                "invalid_argument",
                selection_error,
                plan_id=plan_id,
                pcb_path=plan.pcb_path,
                plan=plan,
            )
        try:
            normalized_overrides = _normalize_route_overrides(plan, overrides)
        except ValueError as exc:
            return _execute_early_payload(
                "invalid_argument",
                str(exc),
                plan_id=plan_id,
                pcb_path=plan.pcb_path,
                plan=plan,
            )
        if selected is None:
            return _execute_early_payload(
                "invalid_argument",
                "selector matched no subnets in the plan",
                plan_id=plan_id,
                pcb_path=plan.pcb_path,
                plan=plan,
            )
        selected_ids = [
            str(entry["subnet_id"])
            for entry in selected
            if isinstance(entry, dict) and isinstance(entry.get("subnet_id"), str)
        ]

        lock = route_lock_for(plan.pcb_path)
        cancel = CancelToken()
        owner = _RouteLockOwner(lock)
        acquired = False
        try:
            await _acquire_route_lock(lock)
            acquired = True
            with _ROUTE_PLANS_LOCK:
                plan = _ROUTE_PLANS.get(plan_id)
            if plan is None:
                return _execute_early_payload(
                    "plan_not_found",
                    f"unknown route plan {plan_id!r}; create a new plan with pcb_route_plan",
                    plan_id=plan_id,
                    pcb_path=pcb_path,
                )
            if await _identify_board(plan.pcb_path) != plan.identity:
                return _execute_early_payload(
                    "stale_plan",
                    "route plan is stale: board changed since plan; create a new plan",
                    plan_id=plan_id,
                    pcb_path=plan.pcb_path,
                    plan=plan,
                )
            worker_future = asyncio.ensure_future(
                _to_thread(
                    _execute_route_plan_worker,
                    plan_id,
                    selected_ids,
                    normalized_overrides,
                    cancel,
                    owner,
                )
            )
            worker_future.add_done_callback(_consume_future_exception)
            try:
                return await asyncio.shield(worker_future)
            except asyncio.CancelledError:
                cancel.cancel()
                owner.handoff_to_worker()
                raise
        finally:
            if acquired:
                owner.release_from_loop()

    @mcp.tool()
    async def pcb_route_preflight(
        plan_id: str,
        pcb_path: str,
        selector: dict | None = None,
        overrides: dict | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Dry-run selected route plan subnets against the board without writing copper.

        Reads the existing plan from the plan registry and performs a
        **per-entry** dry run: each selected subnet is evaluated with the
        same request, soft-corridor and override semantics as
        ``pcb_route_execute``, including the same waypoint, allowed-layer,
        via-budget, outside-corridor and via-check gates.  It does not
        enforce execute's Steiner branch-group all-or-nothing rules
        (partial selection, group-leg ``skip``, mixed executed/non-executed
        groups) and does not run the branch-level atomic commit/postcheck,
        so a single leg of a complete branch may preflight ``feasible``
        while execute refuses that partial selection or stages the whole
        group atomically; execute enforces those group rules.  Nothing is
        written: board bytes/mtime stay unchanged, no
        ``.bak`` and no checkpoint are created, and the plan registry is not
        mutated or pruned (identity, options and executed ids are untouched;
        expired plans are reported unavailable without eviction).
        Cancellation during the PNS dry-run or a gate returns a structured
        ``reason: "cancelled"`` payload with unchanged board hashes and
        empty results; protocol ``asyncio.CancelledError`` still propagates.
        The per-board route lock is held for the duration so concurrent
        writers cannot race the dry-run.

        Each result carries ``subnet_id``, ``net``, ``feasible``, ``status``
        (``feasible`` / ``blocked`` / ``skipped``), ``blocking_class``
        (``planning_unrouted`` / ``not_realizable_by_pns`` /
        ``actionable_constraint`` or ``None``), ``blocking_reason``,
        ``failure_category`` / ``failure_group`` / ``suggested_action``,
        ``edge_clearance_mm`` (the effective board-edge clearance),
        corridor fields, pads/refs/hotspots and route evidence when
        available.  Board-edge failures are ``actionable_constraint`` with
        ``failure_category: "board_edge"``,
        ``failure_group: "clearance_violation"``,
        ``failure_kind: "board-edge"`` and ``constraint: "board_edge"``.
        Malformed/incomplete plan entries (including
        non-finite/huge numeric path/via cells or endpoints) return a
        structured ``blocked`` record with
        ``blocking_class: "planning_unrouted"``,
        ``reason_code``/``failure_category: "invalid_plan_entry"``,
        ``failure_group: null`` and actionable ``suggested_action`` without
        aborting sibling results; unexpected router exceptions become
        ``blocked`` records with ``failure_kind: "internal-error"`` rather
        than leaking raw exceptions/tracebacks.  The top-level ``summary``
        counts total/feasible/blocked/
        skipped/planning_unrouted/not_realizable_by_pns/
        actionable_constraint; top-level ``board_sha256_before`` /
        ``board_sha256_after`` prove the dry-run did not mutate the board,
        and top-level ``edge_clearance_mm`` reports the effective board-edge
        clearance.

        Args:
            plan_id: Opaque id returned by ``pcb_route_plan``.
            pcb_path: Board path the plan was created for.
            selector: Optional net/subnet subset selector.
            overrides: Optional per-subnet overrides keyed by ``subnet_id``.
            ctx: MCP context (unused).
        """
        if not isinstance(plan_id, str) or not plan_id:
            return _preflight_error_payload(
                plan_id if isinstance(plan_id, str) else "",
                "invalid_argument",
                "plan_id must be a non-empty string",
            )
        if not isinstance(pcb_path, str) or not pcb_path:
            return _preflight_error_payload(
                plan_id,
                "invalid_argument",
                "pcb_path must be a non-empty string",
            )
        format_issue = await _board_format_issue_async(pcb_path)
        if format_issue is not None:
            payload = _preflight_error_payload(
                plan_id,
                "unsupported_board_format",
                format_issue["error"],
                pcb_path,
            )
            payload.update(format_issue)
            return payload
        plan = _live_route_plan(plan_id)
        if plan is None:
            return _preflight_error_payload(
                plan_id,
                "plan_not_found",
                f"unknown route plan {plan_id!r}; create a new plan with pcb_route_plan",
                pcb_path,
            )
        if _canonical_board_path(pcb_path) != _canonical_board_path(plan.pcb_path):
            return _preflight_error_payload(
                plan_id,
                "invalid_argument",
                "pcb_path does not match the board the plan was created for",
                plan.pcb_path,
            )
        selected, selection_error = _validate_plan_selector(plan, selector)
        if selection_error is not None:
            return _preflight_error_payload(
                plan_id, "invalid_argument", selection_error, plan.pcb_path
            )
        try:
            normalized_overrides = _normalize_route_overrides(plan, overrides)
        except ValueError as exc:
            return _preflight_error_payload(plan_id, "invalid_argument", str(exc), plan.pcb_path)
        if selected is None:
            return _preflight_error_payload(
                plan_id,
                "invalid_argument",
                "selector matched no subnets in the plan",
                plan.pcb_path,
            )
        selected_ids = [
            str(entry["subnet_id"])
            for entry in selected
            if isinstance(entry, dict) and isinstance(entry.get("subnet_id"), str)
        ]
        lock = route_lock_for(plan.pcb_path)
        cancel = CancelToken()
        owner = _RouteLockOwner(lock)
        acquired = False
        try:
            await _acquire_route_lock(lock)
            acquired = True
            plan = _live_route_plan(plan_id)
            if plan is None:
                return _preflight_error_payload(
                    plan_id,
                    "plan_not_found",
                    f"unknown route plan {plan_id!r}; create a new plan with pcb_route_plan",
                    pcb_path,
                )
            if await _identify_board(plan.pcb_path) != plan.identity:
                return _preflight_error_payload(
                    plan_id,
                    "stale_plan",
                    "route plan is stale: board changed since plan; create a new plan",
                    plan.pcb_path,
                )
            worker_future = asyncio.ensure_future(
                _to_thread(
                    _preflight_route_plan_worker,
                    plan_id,
                    selected_ids,
                    normalized_overrides,
                    cancel,
                    owner,
                )
            )
            worker_future.add_done_callback(_consume_future_exception)
            try:
                return await asyncio.shield(worker_future)
            except asyncio.CancelledError:
                cancel.cancel()
                owner.handoff_to_worker()
                raise
        finally:
            if acquired:
                owner.release_from_loop()

    @mcp.tool()
    async def pcb_route_replan(
        plan_id: str,
        pcb_path: str,
        subnet_ids: list[str] | None = None,
        options: dict | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Selectively replan remaining or failed route plan subnets without writing copper.

        Recomputes Stage B for only the requested non-executed subnet ids
        (``subnet_ids=None`` selects every remaining non-executed entry,
        including previously failed/unrouted entries) using the existing
        plan grid map.  Existing executed copper, the plan id, board binding,
        ``created_at`` and ``executed`` set are preserved; only the selected
        plan entries are replaced and superseded entries are reported.  The
        board is read-only: no copper, ``.bak`` or checkpoint is written,
        the plan registry is not pruned, and no automatic execute or
        DRC-to-rework loop runs.  Existing plan entries, raw assignment
        entries and rebuilt entries are validated before selection/filter
        building and dict conversion, including explicit duplicate
        ``subnet_id`` detection (structured ``validation_errors``/
        ``duplicate_subnet_ids``/``duplicate_subnet_id_counts``/
        ``duplicate_entry_count``; never an empty ``missing:``
        inconsistency) and structural assignment issues (section/index/
        issues) instead of raw key errors.  If an existing entry is
        malformed, duplicate, the new decomposition no longer matches
        selected/old subnet ids, is incomplete/malformed, or the rebuilt
        entry set is inconsistent, the
        call fails with ``success: false``, ``reason: "replan_failed"`` and
        leaves the plan unchanged (entries, options, executed set,
        assignment, map payload, ``created_at`` and identity; create a fresh
        plan with ``pcb_route_plan``).  Optional
        partial ``options`` are merged
        over ``plan.options`` and validated; Stage-B negotiation keys and
        the Stage-C ``edge_clearance_mm`` option may change (structural
        Stage-A keys such as ``pitch_mm``, ``track_width_mm``,
        ``clearance_mm`` or ``via_diameter_mm`` require a fresh
        ``pcb_route_plan``), and invalid/structural options or
        already-executed ids are rejected with ``invalid_argument`` leaving
        the plan unchanged.

        Steiner branch groups are all-or-nothing for replan as well: an
        explicit selection intersecting a group must include all
        non-executed sibling legs together and a group mixing executed and
        non-executed legs is refused with ``invalid_argument`` (plan and
        board unchanged; create a fresh plan after review).  After an atomic
        execute commits a full Steiner branch group, every group leg is
        recorded as executed, so replanning remaining non-group entries
        proceeds normally without a false mixed-group refusal.

        Returns ``success``, ``plan_id``, ``pcb_path``,
        ``replanned_subnet_ids``, ``superseded_subnet_ids``,
        ``superseded_entries``, updated ``options`` / ``edge_clearance_mm``
        / ``summary`` / ``nets`` and the selected ``subnets`` /
        ``unrouted`` reports, plus
        ``executed_subnet_ids``, ``written_ids`` (always ``[]``),
        ``failed_ids``, ``remaining_ids`` and the matching
        ``written_subnets`` / ``failed_subnets`` /
        ``remaining_subnet_ids`` aliases.

        Args:
            plan_id: Opaque id returned by ``pcb_route_plan``.
            pcb_path: Board path the plan was created for.
            subnet_ids: Optional list of non-executed subnet ids to replan;
                ``None`` selects all remaining entries.
            options: Optional partial Stage-B negotiation option overrides
                merged over the plan's options (validated before use;
                structural Stage-A options are rejected).
            ctx: MCP context (unused).
        """
        if not isinstance(plan_id, str) or not plan_id:
            return _replan_error_payload(
                plan_id if isinstance(plan_id, str) else "",
                None,
                "invalid_argument",
                "plan_id must be a non-empty string",
            )
        if not isinstance(pcb_path, str) or not pcb_path:
            return _replan_error_payload(
                plan_id,
                None,
                "invalid_argument",
                "pcb_path must be a non-empty string",
            )
        format_issue = await _board_format_issue_async(pcb_path)
        if format_issue is not None:
            payload = _replan_error_payload(
                plan_id,
                pcb_path,
                "unsupported_board_format",
                format_issue["error"],
            )
            payload.update(format_issue)
            return payload
        plan = _live_route_plan(plan_id)
        if plan is None:
            return _replan_error_payload(
                plan_id,
                pcb_path,
                "plan_not_found",
                f"unknown route plan {plan_id!r}; create a new plan with pcb_route_plan",
            )
        if _canonical_board_path(pcb_path) != _canonical_board_path(plan.pcb_path):
            return _replan_error_payload(
                plan_id,
                plan.pcb_path,
                "invalid_argument",
                "pcb_path does not match the board the plan was created for",
            )
        lock = route_lock_for(plan.pcb_path)
        cancel = CancelToken()
        owner = _RouteLockOwner(lock)
        acquired = False
        try:
            await _acquire_route_lock(lock)
            acquired = True
            plan = _live_route_plan(plan_id)
            if plan is None:
                return _replan_error_payload(
                    plan_id,
                    pcb_path,
                    "plan_not_found",
                    f"unknown route plan {plan_id!r}; create a new plan with pcb_route_plan",
                )
            if await _identify_board(plan.pcb_path) != plan.identity:
                return _replan_error_payload(
                    plan_id,
                    plan.pcb_path,
                    "stale_plan",
                    "route plan is stale: board changed since plan; create a new plan",
                )
            worker_future = asyncio.ensure_future(
                _to_thread(
                    _replan_route_plan_worker,
                    plan_id,
                    subnet_ids,
                    options,
                    cancel,
                    owner,
                )
            )
            worker_future.add_done_callback(_consume_future_exception)
            try:
                return await asyncio.shield(worker_future)
            except asyncio.CancelledError:
                cancel.cancel()
                owner.handoff_to_worker()
                raise
        finally:
            if acquired:
                owner.release_from_loop()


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
            center = _find_pad_center(data, ref, pad, net=req.net)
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


async def _board_format_issue_async(pcb_path: str) -> dict[str, Any] | None:
    """Run the read-only board format scan in the dedicated board-I/O pool."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_BOARD_IO_EXECUTOR, read_board_format_issue, pcb_path)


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
    """Round-capped track copper matching ``world_model._segment_obstacle``."""
    return _segment_copper_shape(x1, y1, x2, y2, width)


def _new_copper_shapes(
    segments: Sequence[OutputSegment],
    arcs: Sequence[OutputArc],
    vias: Sequence[OutputVia],
    copper_layers: Sequence[str],
) -> list[tuple[str, str, str, Any]]:
    """New route copper as ``(net, layer, kind, shapely shape)``.

    Straight segments use the same round-capped stadium as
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
            (
                arc.net,
                arc.layer,
                "track",
                line.buffer(
                    arc.width / 2.0,
                    cap_style="round",
                    quad_segs=TRACK_COPPER_QUAD_SEGS,
                ),
            )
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
    *,
    conflict_message: str | None = None,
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
            "error": conflict_message or "board changed during tuning; nothing written",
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
