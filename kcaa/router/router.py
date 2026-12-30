"""
High-level router orchestration: turn a user request into a list of
``OutputSegment`` + ``OutputVia`` ready to be written into a .kicad_pcb.

Pipeline
--------

1. **Load PCB & DRC**: parse the S-expression, read the matching ``.kicad_pro``
   for net class rules.
2. **Build world model**: hand the PCB to :func:`kcaa.router.world_model.
   build_world_model` so we know where all obstacles sit.
3. **Find pad centers**: locate the two pads to connect and read their copper
   pad shape's center.
4. **Pick exit points**: choose one or two candidate exit points on the pad
   edge for each end (axis-aligned first, 45 deg  if needed).
5. **Grid search + A\\***: build a walkability grid from inflated obstacles
   and run 8-direction A*.  Multi-layer routes insert via edges at legal
   (x, y) positions between layers in ``via_pairs``.
6. **Postprocess**: simplify collinear runs, miter corners, emit segments
   and vias at layer transitions.

Multi-layer routing
-------------------

When ``start_layer != end_layer`` the router builds one GridMap per
routing layer and runs a multi-layer A* that can insert via edges.
Via edges cost 2.0 mm (configurable) -- this penalises vias so A* prefers
routing on a single layer when possible.

With ``algorithm="pns"`` multi-layer routes decompose into one
walkaround + shove leg per layer (shortest layer path through
``via_pairs``), joined by through-vias placed along the direct
pad-to-pad line and DRC-validated (same-net pad faces, existing
copper, board edge, hole-to-hole).  Corner shape is fixed: every PNS
leg emits straight 0/45/90 segments — the corner mode is not a request
knob anymore, and a multi-layer leg never emits arcs (its skeleton
fillet arcs are linearized).  The only arc a route can still emit is
the single covering arc of a cocircular waypoint chain (see
``auto_route_pair``); via junctions themselves stay straight-through
connections.

No shove
--------

The A* planner is the **no-shove** variant: if a route is blocked it
raises :class:`RouteFailure` rather than displacing existing tracks.
That is enough for ~80% of "connect A to B" requests; the remaining
cases need the user to move a track or add a via first -- or hand the
request to the ``pns`` engine, which walks around fixed solids and
shoves movable tracks of other nets instead of failing.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
import json
import logging
import math
import os
from typing import Any

from shapely.geometry import LineString, Point, Polygon
from shapely.geometry import box as _shapely_box
from shapely.ops import unary_union

from kcaa.router.grid_a_star import (
    GRID_RESOLUTION,
    hierarchical_a_star,
    multi_layer_a_star,
    path_to_nodes,
    shortcut_path,
    simplify_path,
    snap_to_45_path_safe,
)
from kcaa.router.path_postprocess import (
    OutputArc,
    OutputSegment,
    OutputVia,
    postprocess_path,
)
from kcaa.router.pns.direction45 import CornerMode
from kcaa.router.pns.shove import TrackObstacle
from kcaa.router.route_engine import (
    PnsFailure,
    _audit_final_copper,
    _dedupe,
    _merge_family_chain,
    family_hulls,
    merge_parallel_diagonals,
    moved_pairs_for_layer,
    route_engine,
)
from kcaa.router.via_check import ProposedVia, check_vias
from kcaa.router.visibility_graph import RouteNode
from kcaa.router.world_model import (
    Obstacle,
    WorldModel,
    _arc_to_line,
    _footprint_ref,
    _get_net,
    build_world_model,
)
from kcaa.utils.cancellation import CancelToken, check_cancel
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

logger = logging.getLogger(__name__)


class RouteFailure(RuntimeError):
    """Raised when no valid route can be found.

    ``last_path`` carries the polyline the engine/router had at the
    failure point (the failed audit's geometry when the failure is a
    post-adjustment DRC violation), so a caller can inspect *where* the
    route died instead of only reading a message.  ``detail`` is an
    optional free-form diagnostic bag (stage, displaced tracks, ...).
    Nothing here is written to the board file on failure.
    """

    def __init__(
        self,
        message: str,
        *,
        last_path: Sequence[tuple[float, float]] | None = None,
        detail: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.last_path = list(last_path) if last_path is not None else None
        self.detail = detail


class ProFileMissing(RuntimeError):
    """No ``.kicad_pro`` found in or above the ``.kicad_pcb``.

    The router needs the project file to look up netclass settings for
    width/clearance. Either create the project file in KiCad, or pass
    ``width=`` and ``clearance=`` explicitly in :class:`RouteRequest`.
    """


class ProFileMalformed(RuntimeError):
    """The ``.kicad_pro`` exists but cannot be read or parsed.

    This is almost always a sign of file corruption. Fix the project file
    in KiCad before re-running.
    """


class NetClassUnresolved(RuntimeError):
    """A net did not match any ``netclass_patterns`` entry, and the project
    has no ``Default`` netclass to fall back to.

    Either add the net to a netclass, add a ``Default`` netclass, or pass
    ``width=`` explicitly in :class:`RouteRequest`.
    """


class DesignRulesUnavailable(RuntimeError):
    """The board's design rules cannot be read, or ``min_clearance`` is
    missing.
    """


#: KiCad's default ``min_copper_edge_clearance`` in mm.  Used only when
#: neither the project design rules nor an explicit request value is
#: available (for example a reference board copied without its
#: ``.kicad_pro``).
DEFAULT_EDGE_CLEARANCE_MM = 0.5


def resolve_route_edge_clearance_mm(
    pcb_path: str,
    explicit: float | None = None,
) -> float:
    """Resolve the effective board-edge copper clearance for one route.

    Precedence is deliberately monotonic (never weaker than either source):

    * project design rules available and explicit value given ->
      ``max(project_copper_edge_clearance, explicit)``;
    * project design rules available and no explicit value -> project value;
    * project design rules unavailable (no ``.kicad_pro``, no design-rules
      section, or no edge-clearance key) and explicit value given ->
      explicit value;
    * both unavailable -> :data:`DEFAULT_EDGE_CLEARANCE_MM` (0.5 mm).

    A malformed/corrupt ``.kicad_pro`` is never silently bypassed: it raises
    :class:`RouteFailure` exactly like the clearance lookup (#552).  The
    explicit value must be a non-negative finite non-boolean number.
    """
    value: float | None = None
    if explicit is not None:
        if isinstance(explicit, bool) or not isinstance(explicit, int | float):
            raise RouteFailure(
                f"edge_clearance must be a non-negative finite number, got {explicit!r}"
            )
        value = float(explicit)
        if not math.isfinite(value) or value < 0.0:
            raise RouteFailure(
                f"edge_clearance must be a non-negative finite number, got {explicit!r}"
            )
    malformed = _project_file_parse_error(pcb_path)
    if malformed is not None:
        raise RouteFailure(
            "Cannot determine edge clearance: the project file is malformed "
            f"({malformed}); fix or remove the .kicad_pro instead of "
            "bypassing its design rules."
        )
    project_edge: float | None = None
    try:
        from kcaa.utils.pcb_design_rules import get_effective_design_rules_from_file

        result = get_effective_design_rules_from_file(pcb_path)
    except Exception:  # noqa: BLE001 - unavailable rules fall back below
        result = {"success": False}
    if isinstance(result, dict) and result.get("success"):
        rules = result.get("design_rules")
        if isinstance(rules, dict):
            raw = rules.get("copper_edge_clearance")
            if raw is None:
                raw = rules.get("min_copper_edge_clearance")
            if (
                isinstance(raw, int | float)
                and not isinstance(raw, bool)
                and math.isfinite(float(raw))
                and float(raw) >= 0.0
            ):
                project_edge = float(raw)
    if project_edge is None:
        return value if value is not None else DEFAULT_EDGE_CLEARANCE_MM
    if value is None:
        return project_edge
    return max(project_edge, value)


@dataclass
class RouteRequest:
    """A request to connect two pads with a track.

    The pads may live on different copper layers; in that case the router
    will insert one or more vias to switch layers.

    Layer selection is automatic: the router inspects each pad's type and
    copper layers.  For SMD/connect pads the layer is fixed by the pad
    itself.  For thru-hole pads (``*.Cu``) the router picks the best
    shared copper layer, preferring ``layer_hint`` when it is valid.

    Attributes:
        pcb_path: Absolute path to the ``.kicad_pcb`` file.
        ref_a / pad_a: Reference designator and pad number for one end.
        ref_b / pad_b: Reference designator and pad number for the other end.
        net: Net name shared by both pads.
        layer_hint: Preferred copper layer for thru-hole pads.  When
            ``None`` (default) the router picks the best layer
            automatically.  Ignored for SMD pads whose layer is fixed.
        via_pairs: Allowed (top, bottom) layer pairs that may carry a
            through-via. Default is ``(("F.Cu", "B.Cu"),)``. Pass an
            explicit tuple to restrict transitions (e.g. to forbid inner-
            layer vias on a 4-layer board).
        width: Track width; ``None`` -> resolve from netclass.
        clearance: Optional explicit minimum clearance (mm).  When
            ``None`` (default) clearance resolves only from the board's
            effective design rules, preserving the historical fail-loud
            behavior.  When provided and project rules resolve, the
            effective clearance is ``max(project_clearance, clearance)``
            (never smaller than either source).  When project rules are
            missing/unavailable (for example a reference board copied
            without its ``.kicad_pro``, or a project with no design-rules
            section), the explicit value is used directly.  A malformed or
            corrupt ``.kicad_pro`` still fails loudly rather than falling
            back.  Must be a positive finite non-boolean number.
        edge_clearance: Optional explicit minimum board-edge copper
            clearance (mm).  When ``None`` (default) the effective value
            resolves from the project's ``copper_edge_clearance``
            (``min_copper_edge_clearance`` in ``.kicad_pro``) or falls back
            to KiCad's default ``0.5`` mm when that rule is unavailable.
            When both project rules and this explicit value exist, the
            effective value is ``max(project_edge, edge_clearance)`` --
            never weaker than either source; when project rules are
            unavailable the explicit value is used directly.  A malformed
            ``.kicad_pro`` still fails loudly.  Must be a non-negative
            finite non-boolean number (0 is legal).
        via_cost: Distance-equivalent penalty for taking a via edge in
            multi-layer A*.  Higher values discourage unnecessary stack
            vias.  Default 2.0 mm.
        turn_penalty: Distance-equivalent cost added when the path
            changes direction.  0 disables (pure shortest path).
            Default 0.3 mm ~ 3 cells at 0.1 mm resolution.
        algorithm: Routing algorithm to use: ``pns`` (walkaround + shove
            engine) or ``astar`` (grid-based A*).  Defaults to ``astar``
            here; the tool layer picks ``pns`` for vision-capable models
            unless an explicit value is given.  A single route always
            uses exactly one algorithm.
        waypoints: Anchor-chain control surface for the ``pns`` algorithm
            (ignored by ``astar``); each entry is a dict with a ``kind``:
            ``"waypoint"`` (``pos``, optional ``tol_mm``) forces the route
            through a soft pass-through point on the current leg layer.
            With ``tol_mm > 0`` the leg endpoint may float to a DRC-clean
            spot inside the ``tol_mm``-radius circle around ``pos`` when
            the exact anchor is blocked; omitting ``tol_mm`` (or 0) pins
            the exact anchor (kept while DRC-clean, skipped when
            unreachable).  Unreachable waypoints are recorded in
            ``RouteResult.violated_waypoints`` and skipped, the route
            continues; ``"via"`` (``pos``, ``to_layer``) switches the leg
            layer at a DRC-validated through-via site near ``pos``
            (micro-shifted within ``tol_mm``).  Any other kind (incl.
            ``"pad"``) is rejected with ``RouteFailure`` "unsupported
            anchor kind".  Waypoints consume one leg each: N waypoints
            split the route into N+1 legs.
        dry_run: Route and return the result without writing anything to
            the PCB file.  The router never writes; this flag lets the
            tool layer skip its ``save_pcb`` step.
        start_xy / end_xy: Optional virtual endpoint coordinates.  When
            set, that end is NOT a pad: ``ref_*``/``pad_*`` are ignored for
            it and the router uses the coordinate directly, with no pad
            size, rotation, net lookup or pad-shape replacement.  The
            matching ``start_layer``/``end_layer`` must name the copper
            layer to route on.  Stage C uses this for the synthetic
            Steiner branch points emitted by Stage B, whose ``ref`` is
            ``#steiner``; real-pad endpoints leave these ``None`` and keep
            the historical lookup path exactly.
        start_layer / end_layer: Copper layer of a virtual endpoint
            (required with the matching ``*_xy``; invalid without it).
            The route's ``via_pairs`` still govern layer transitions.

        Via sizing and corner shape are not request knobs: they resolve
        from the board's design rules and netclasses
        (``via_diameter``/``via_drill``) or fixed engine defaults
        (mitered45 corners, default grid, shove enabled).  Track width
        resolves from the netclass when ``width`` is ``None``; clearance
        resolves from the design rules or the explicit ``clearance``
        field with ``max(project, explicit)`` precedence.
    """

    pcb_path: str
    ref_a: str
    pad_a: str
    ref_b: str
    pad_b: str
    net: str
    layer_hint: str | None = None
    via_pairs: tuple[tuple[str, str], ...] = (("F.Cu", "B.Cu"),)
    width: float | None = None  # if None, use DRC default for the net
    clearance: float | None = None  # explicit min clearance (mm); None = DRC only
    edge_clearance: float | None = (
        None  # explicit min board-edge clearance (mm); None = DRC/default
    )
    via_cost: float = 2.0  # mm penalty per via edge
    turn_penalty: float = 0.3  # mm penalty per direction change; 0 disables
    algorithm: str = "astar"  # astar (grid A*) | pns (walkaround + shove); tool layer picks pns for vision models
    waypoints: list[dict] = field(default_factory=list)
    dry_run: bool = False  # tool-layer hint: skip save_pcb (router never writes)
    start_xy: tuple[float, float] | None = None  # virtual start point (no pad lookup)
    end_xy: tuple[float, float] | None = None  # virtual end point (no pad lookup)
    start_layer: str | None = None  # copper layer for start_xy
    end_layer: str | None = None  # copper layer for end_xy

    pad_b_override: (
        tuple[
            tuple[float, float],  # pad_b center (world xy)
            tuple[float, float] | None,  # pad_b size (w, h); None = custom pad w/o (size ...)
            str | None,  # pad_b net
            frozenset[str],  # pad_b copper layers
            float,  # pad_b own absolute board-space rotation (KiCad 10)
        ]
        | None
    ) = None  # internal: candidate pad for auto-retry; not a user knob
    # Optional soft corridor guide: ordered coarse region cells plus allowed /
    # preferred layers and via preference.  The PNS router translates it into
    # sparse tolerant waypoint gates plus one required via gate per corridor
    # layer change; the geometry engine owns local path geometry, detours and
    # the via-site micro-shift within tolerance (the corridor layer sequence
    # and via count stay fixed in P0).
    soft_corridor: dict | None = None


@dataclass
class RouteResult:
    """The output of a successful routing attempt.

    Attributes:
        segments: Track segments, all carrying the same ``layer`` as their
            corresponding path run. A route that crosses layers has
            multiple runs (one per layer), separated by vias.
        vias: Through-vias inserted at layer transitions. Empty for a
            single-layer route.
        start / end: The pad centres the route connected.
        layers_used: The copper layers the route actually traversed, in
            order. Useful for callers that want to know whether a via
            was inserted (``len(layers_used) > 1``).
        algorithm: The routing algorithm that produced this route.
        waypoint_violated: True when at least one waypoint anchor was
            unreachable and got skipped (the route still reached pad_b).
        violated_waypoints: (x, y) of every skipped waypoint anchor.
        via_sites: Emitted via sites in request order: one dict per
            explicit via waypoint with ``{"pos": [x, y], "to_layer": ...}``
            (the DRC-clean site actually used, possibly micro-shifted).
        strategy: Echo of the fixed PNS strategy (always ``"shove"``).
        corner_mode: Echo of the fixed corner mode (always
            ``"mitered45"``).
        route_png: PNG bytes of a best-effort rendered image of the
            routed track (single route; ``None`` unless rendering was
            explicitly enabled — text-only model always none, and
            vision models opt in with ``KICAD_MCP_RENDER_ROUTE_PNG=1``,
            default off).  In memory only — the tool layer attaches it
            as an image content block; no temp file is written.
        edge_clearance: Effective board-edge copper clearance (mm) enforced
            for this route, after ``max(project, explicit)`` / fallback
            resolution.  Track/arc copper edges stay at least this far
            from Edge.Cuts (plus half the track width), and vias keep their
            copper edge at least this far inside.
    """

    segments: list[OutputSegment] = field(default_factory=list)
    vias: list[OutputVia] = field(default_factory=list)
    arcs: list[OutputArc] = field(default_factory=list)
    shoved_tracks: list[TrackObstacle] = field(default_factory=list)
    corner_mode: str = "mitered45"
    algorithm: str = "astar"
    start: tuple[float, float] = (0.0, 0.0)
    end: tuple[float, float] = (0.0, 0.0)
    layers_used: list[str] = field(default_factory=list)
    waypoint_violated: bool = False
    violated_waypoints: list[tuple[float, float]] = field(default_factory=list)
    via_sites: list[dict] = field(default_factory=list)
    strategy: str = "shove"  # echo of the requested strategy knob
    route_png: bytes | None = None  # best-effort single-route render bytes
    # (original, displaced) shove pairs: the pre-shove track as it exists
    # in the PCB file and the pushed replacement.  The tool layer deletes
    # the original file segment(s) and writes the displaced polyline.
    moved_pairs: list[tuple[TrackObstacle, TrackObstacle]] = field(default_factory=list)
    edge_clearance: float = DEFAULT_EDGE_CLEARANCE_MM


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _merge_run_replacement(
    old_nodes: Sequence[RouteNode],
    merged: Sequence[tuple[float, float]],
    layer: str,
    next_node_id: int,
) -> tuple[list[RouteNode], int]:
    """Build the replacement nodes for a merged same-layer run.

    ``merge_parallel_diagonals(..., keep_anchor_vertices=True)`` can return
    *more* vertices than the original run because it re-inserts anchors as
    collinear split points.  Preserve existing node ids positionally and
    allocate fresh ids for the added anchor vertices so every node remains
    uniquely identified for downstream postprocessing.  Returns the
    replacement nodes and the next free node id.
    """
    replacement: list[RouteNode] = []
    for k, (x, y) in enumerate(merged):
        if k < len(old_nodes):
            nid = old_nodes[k].node_id
        else:
            nid = next_node_id
            next_node_id += 1
        replacement.append(RouteNode(x=x, y=y, layer=layer, node_id=nid))
    return replacement, next_node_id


def auto_route_pair(
    req: RouteRequest,
    data: list | None = None,
    *,
    cancel: CancelToken | None = None,
) -> RouteResult:
    """Connect pad ``req.pad_a`` on ``req.ref_a`` to pad ``req.pad_b`` on
    ``req.ref_b`` on the same net ``req.net``.

    Layers are auto-resolved from pad types: SMD pads use their fixed
    layer; thru-hole pads use a shared copper layer (preferring
    ``req.layer_hint``).

    *data* is an optional pre-parsed PCB S-expression tree.  When given it
    is used instead of the router's own ``load_pcb`` of ``req.pcb_path``;
    when omitted the board is parsed here as before.  Nested
    multi-candidate retry calls reuse the outer frame's tree, and the
    world model is built from that same tree, so a multi-pad footprint
    costs exactly ONE router-level board parse for the whole retry instead
    of one per candidate.  Scope of the sharing: only the router's own PCB
    parse (``load_pcb`` + the world model derived from it) is reused —
    the .kicad_pro DRC loads (track width / clearance / via size) still
    re-read their files per candidate, exactly as before.  The tree is
    read-only across the router: every consumer is a pure lookup and the
    engines operate on separately-built obstacle grids, so sharing it
    across the retry candidates cannot contaminate one candidate with
    another's attempt (the file is never written during routing).

    Candidate selection for multi-pad footprints: when ``req.ref_b``
    declares several pads named ``req.pad_b`` (e.g. edge-connector
    fingers sharing a net, or a THT pad next to SMD fingers), the
    first-declared pad may sit in a dead zone while a later member is
    trivially routable.  Each same-named candidate on the resolved
    ``end_layer`` is tried in turn, closest-to-``pad_a`` first; the
    first routing attempt that succeeds wins.  The per-candidate result
    is identical to what a single-pad request would produce.

    *cancel* is an optional cooperative cancellation token.  When set,
    the router raises :class:`~kcaa.utils.cancellation.RouteCancelled`
    at the next checkpoint (candidate selection, world-model build,
    A* expansion batches, walkaround iterations, shove rounds,
    visibility-graph chunks).  ``None`` keeps the historical
    behaviour and results unchanged.

    Returns:
        A :class:`RouteResult` containing the segments and (optionally) vias.

    Raises:
        RouteFailure: If no path is found or inputs are invalid.  When
            every same-named candidate fails, the message aggregates
            each candidate's own failure.
        RouteCancelled: If *cancel* was set at a checkpoint.
    """
    # Validate the explicit clearance before any board/project lookup.
    _validate_request_clearance(req)
    _validate_request_edge_clearance(req)
    # A virtual endpoint is a coordinate, not a pad: it carries no
    # ``ref``/``pad`` lookup and must name its layer explicitly.
    _validate_virtual_endpoints(req)
    # A nested retry call carries the candidate resolved by the outer
    # frame; it must not re-enumerate (that would loop forever).
    if req.pad_b_override is None:
        check_cancel(cancel, "candidate")
        data0 = data if data is not None else load_pcb(req.pcb_path)
        start_layer0, end_layer0 = _resolve_layers(data0, req)
        pad_a0 = (
            req.start_xy
            if req.start_xy is not None
            else _find_pad_center(data0, req.ref_a, req.pad_a, start_layer0, net=req.net)
        )
        # A virtual end has exactly one landing point; there is no
        # same-named real-pad candidate to retry.
        candidates = (
            []
            if req.end_xy is not None
            else _collect_pad_candidates(data0, req.ref_b, req.pad_b, end_layer0, net=req.net)
        )
        if len(candidates) > 1:
            ranked = _rank_pad_candidates(candidates, pad_a0)
            failures: list[str] = []
            seen_msgs: set[str] = set()
            for cand in ranked:
                check_cancel(cancel, "candidate")
                center, size, net, layers, rot = cand
                sub = replace(
                    req,
                    pad_b_override=(center, size, net, layers, rot),
                )
                try:
                    return auto_route_pair(sub, data=data0, cancel=cancel)
                except RouteFailure as exc:
                    # One line per candidate: engine failure texts can
                    # run several sentences, and several candidates all
                    # failing the same way would blow up the message.
                    first_line = str(exc).splitlines()[0] if str(exc) else "route failed"
                    msg = f"pad at ({center[0]:.3f}, {center[1]:.3f}): {first_line}"
                    if msg not in seen_msgs:
                        seen_msgs.add(msg)
                        failures.append(msg)
                check_cancel(cancel, "candidate")
            raise RouteFailure(
                f"None of the {len(ranked)} pads named {req.pad_b!r} on "
                f"{req.ref_b} routed to {req.ref_a}/{req.pad_a}: " + " ; ".join(failures)
            )
        # Single-pad (or first-of-multi, no retry) path: reuse the board
        # already parsed above instead of loading it a second time.
        data = data0
    else:
        data = data if data is not None else load_pcb(req.pcb_path)

    _validate_virtual_endpoint_layers(data, req)

    # Validate the routing algorithm selector early.
    if req.algorithm not in ("astar", "pns"):
        raise RouteFailure(
            f"algorithm={req.algorithm!r} is invalid; supported values are "
            f"'pns' (walkaround + shove) and 'astar' (grid-based)."
        )

    # Waypoints are the PNS waypoint-chain control surface; the A* planner
    # must not silently ignore them.
    if req.waypoints and req.algorithm != "pns":
        raise RouteFailure(
            f"waypoints are only supported with algorithm='pns' (got "
            f"algorithm={req.algorithm!r}); route {req.ref_a}/{req.pad_a} -> "
            f"{req.ref_b}/{req.pad_b} needs to drop the waypoints or use the "
            "PNS engine"
        )
    if req.soft_corridor is not None and req.algorithm != "pns":
        raise RouteFailure(
            f"soft_corridor is only supported with algorithm='pns' (got "
            f"algorithm={req.algorithm!r}); route {req.ref_a}/{req.pad_a} -> "
            f"{req.ref_b}/{req.pad_b} needs to drop the corridor or use the "
            "PNS engine"
        )

    # Corner shape is fixed: mitered45 corners with the default shove depth.
    corner_mode = CornerMode.MITERED_45
    shove_depth: float | None = None  # None = default MAX_SHOVE_DEPTH

    # Validate via_pairs against the PCB layers early.
    pcb_layers = _pcb_layer_names(data)
    for top, bot in req.via_pairs:
        if top not in pcb_layers:
            raise RouteFailure(
                f"via_pairs contains top layer {top!r} which is not in PCB "
                f"{req.pcb_path}; PCB layers are {pcb_layers}."
            )
        if bot not in pcb_layers:
            raise RouteFailure(
                f"via_pairs contains bottom layer {bot!r} which is not in PCB "
                f"{req.pcb_path}; PCB layers are {pcb_layers}."
            )

    # Auto-resolve start/end layers from pad types + layer_hint.
    start_layer, end_layer = _resolve_layers(data, req)
    for layer in (start_layer, end_layer):
        if layer not in pcb_layers:
            raise RouteFailure(
                f"Layer {layer!r} is not present in PCB {req.pcb_path}; "
                f"PCB layers are {pcb_layers}."
            )

    # DRC defaults from the .kicad_pro / board file. Fail loudly if the
    # project file is missing/malformed rather than silently guessing.
    width = req.width
    if width is None:
        try:
            width = _default_track_width(req.pcb_path, req.net)
        except (ProFileMissing, ProFileMalformed, NetClassUnresolved) as exc:
            raise RouteFailure(
                f"Cannot determine track width for net {req.net!r}: {exc}. "
                f"Pass width= explicitly in RouteRequest to skip DRC lookup."
            ) from exc
    explicit_clearance = float(req.clearance) if req.clearance is not None else None
    malformed = _project_file_parse_error(req.pcb_path)
    if malformed is not None:
        raise RouteFailure(
            "Cannot determine clearance: the project file is malformed "
            f"({malformed}); fix or remove the .kicad_pro instead of "
            "bypassing its design rules."
        )
    try:
        project_clearance = _default_clearance(req.pcb_path, net=req.net)
    except (ProFileMissing, ProFileMalformed, DesignRulesUnavailable) as exc:
        if explicit_clearance is None:
            raise RouteFailure(
                f"Cannot determine clearance: {exc}. "
                "Pass clearance= on pcb_route_pad_to_pad/pcb_route_points, set "
                "options.clearance_mm when creating a route plan with "
                "pcb_route_plan (pcb_route_preflight/pcb_route_execute use the "
                "plan's stored options, and pcb_route_replan cannot change "
                "Stage-A options), or set RouteRequest.clearance for direct "
                "router use to route without project design rules."
            ) from exc
        clearance = explicit_clearance
    else:
        clearance = (
            project_clearance
            if explicit_clearance is None
            else max(project_clearance, explicit_clearance)
        )
    edge_clearance = resolve_route_edge_clearance_mm(req.pcb_path, req.edge_clearance)
    via_diameter = _resolve_via_diameter(req.pcb_path, net=req.net)
    via_drill = _resolve_via_drill(req.pcb_path, net=req.net)

    # Pad center coordinates. The layer keeps center and size on the SAME
    # pad when a footprint declares several pads with one name.  A virtual
    # endpoint (Steiner branch point) is its coordinate; no pad lookup.
    if req.start_xy is not None:
        pad_a_xy: tuple[float, float] | None = req.start_xy
    else:
        pad_a_xy = _find_pad_center(data, req.ref_a, req.pad_a, start_layer, net=req.net)
    if req.end_xy is not None:
        pad_b_xy: tuple[float, float] | None = req.end_xy
        pad_b_size_override = None
        pad_b_net_override = None
        pad_b_layers_override = None
        pad_b_rot_override = None
    elif req.pad_b_override is not None:
        # Nested retry call: the candidate pad is pinned -- its center,
        # size, net and layers are the resolved ones, so every lookup
        # below must use them instead of re-resolving the first
        # same-named pad.
        pad_b_xy = req.pad_b_override[0]
        pad_b_size_override = req.pad_b_override[1]
        pad_b_net_override = req.pad_b_override[2]
        pad_b_layers_override = req.pad_b_override[3]
        pad_b_rot_override = req.pad_b_override[4]
    else:
        # Regular (single-pad or first-of-multi) resolution.
        pad_b_xy = _find_pad_center(data, req.ref_b, req.pad_b, end_layer, net=req.net)
        pad_b_size_override = None
        pad_b_net_override = None
        pad_b_layers_override = None
        pad_b_rot_override = None
    if pad_a_xy is None:
        if _find_pad_center(data, req.ref_a, req.pad_a, net=req.net) is None:
            raise RouteFailure(f"Pad {req.ref_a}/{req.pad_a} not found")
        raise RouteFailure(
            f"Pad {req.ref_a}/{req.pad_a} has no copper shape on layer "
            f"{start_layer!r}; cannot route from there."
        )
    if pad_b_xy is None:
        if _find_pad_center(data, req.ref_b, req.pad_b, net=req.net) is None:
            raise RouteFailure(f"Pad {req.ref_b}/{req.pad_b} not found")
        raise RouteFailure(
            f"Pad {req.ref_b}/{req.pad_b} has no copper shape on layer "
            f"{end_layer!r}; cannot route to there."
        )

    # Validate pads exist on the resolved copper layers before doing
    # anything else (gives a clear error, not a confusing A* failure).
    # A virtual endpoint has no pad shape: it is a point anchor, so the
    # track starts/ends exactly at its coordinate (size None).
    if req.start_xy is None:
        pad_a_size_from_board = _find_pad_size(data, req.ref_a, req.pad_a, start_layer, net=req.net)
        if pad_a_size_from_board is None:
            raise RouteFailure(
                f"Pad {req.ref_a}/{req.pad_a} has no copper shape on layer "
                f"{start_layer!r}; cannot route from there."
            )
    else:
        pad_a_size_from_board = None
    if req.end_xy is not None:
        pad_b_size_from_board = None
        pad_b_size = None
    else:
        pad_b_size_from_board = _find_pad_size(data, req.ref_b, req.pad_b, end_layer, net=req.net)
        if req.pad_b_override is not None:
            if pad_b_size_override is None:
                # Candidate pinned by retry: it must carry its OWN size.  A
                # custom pad without a (size ...) node cannot be resolved to
                # a concrete pad shape -- fail this candidate honestly
                # instead of silently borrowing a sibling pad's size (which
                # would pad-AABB-clear the wrong footprint area).
                raise RouteFailure(
                    f"Pad {req.ref_b}/{req.pad_b} candidate at "
                    f"({pad_b_xy[0]:.3f}, {pad_b_xy[1]:.3f}) declares no pad size; "
                    "cannot route to it."
                )
            pad_b_size = pad_b_size_override
        else:
            if pad_b_size_from_board is None:
                raise RouteFailure(
                    f"Pad {req.ref_b}/{req.pad_b} has no copper shape on layer "
                    f"{end_layer!r}; cannot route to there."
                )
            pad_b_size = pad_b_size_from_board

    # Early net check: pads on different nets must not be routed together.
    # A foreign-net pad is an obstacle -- past the net check the world model
    # would dutifully treat it as one and fail deep inside A*, so fail fast
    # with the actual cause.  A virtual endpoint has no pad net; it belongs
    # to ``req.net`` by construction.
    for ref, pad, layer, override_net, virtual in (
        (req.ref_a, req.pad_a, start_layer, None, req.start_xy is not None),
        (
            req.ref_b,
            req.pad_b,
            end_layer,
            pad_b_net_override,
            req.end_xy is not None,
        ),
    ):
        if virtual:
            continue
        pad_net = (
            override_net
            if override_net is not None
            else _find_pad_net(data, ref, pad, layer, net=req.net)
        )
        if pad_net is not None and pad_net != req.net:
            raise RouteFailure(
                f"Pad {ref}/{pad} is on net {pad_net!r}, not the requested "
                f"net {req.net!r}; cannot route between different nets."
            )

    # World model: only existing copper (tracks, vias, keepouts) blocks the
    # route.  Footprint courtyards are NOT obstacles -- they're a DRC spacing
    # concept, not a hard copper boundary, and treating them as forbidden
    # forces pointless detours around parts.  Start/end footprints would be
    # excluded anyway, but we skip the whole footprint layer.
    #
    # World model.  PNS (walkaround + shove) needs two views:
    # * ``model`` (route view) keeps the exact old ``net_filter=req.net``
    #   semantics -- route-net copper is absent so the route may touch it;
    # * ``same_net_fixed`` is that route-net copper.  A track *shoved* by
    #   this route is foreign to it and must keep DRC clearance, so the PNS
    #   stages receive it as fixed copper (see run_leg / the single-layer
    #   branch).
    # One unfiltered build supplies both (split in memory), avoiding a
    # second full build per route and per multi-pad retry.  A* never shoves,
    # so it skips the route-net view entirely and keeps the cheaper filtered
    # build (no per-obstacle partition, no unfiltered geometry for route-net
    # copper).
    check_cancel(cancel, "world-model")
    if req.algorithm == "pns":
        model_all = build_world_model(
            req.pcb_path,
            # Same tree the geometry lookups above use: identical content by
            # construction (the file is not written during routing) and it
            # keeps the multi-candidate retry at one board parse total.
            data=data,
            cancel=cancel,
        )
        same_net_fixed: list[Obstacle] = [
            o for o in model_all.obstacles if req.net is not None and o.net == req.net
        ]
        model = WorldModel(
            obstacles=[o for o in model_all.obstacles if req.net is None or o.net != req.net],
            board_bbox=model_all.board_bbox,
            board_outline=model_all.board_outline,
            board_shape=model_all.board_shape,
        )
    else:
        model = build_world_model(req.pcb_path, net_filter=req.net, data=data, cancel=cancel)
        same_net_fixed = []
    check_cancel(cancel, "world-model")

    # Edge.Cuts cutouts are physical board edges too: a track's copper edge
    # must keep the same effective edge clearance from an opening as from the
    # outer outline (net clearance may be smaller than the edge rule).  The
    # raw opening polygons are kept for the final board-edge audit; routing
    # obstacles are pre-grown by the extra edge margin so every PNS/A* pass
    # enforces it along with the normal copper clearance.
    opening_clearance = max(0.0, edge_clearance - clearance)
    openings_raw: list[Polygon] = [
        o.shape for o in model.obstacles if o.kind == "opening" and not o.shape.is_empty
    ]
    if opening_clearance > 0.0 and openings_raw:
        grown_obstacles: list[Obstacle] = []
        for obs in model.obstacles:
            if obs.kind == "opening":
                grown = obs.shape.buffer(opening_clearance)
                if grown.is_empty:
                    continue
                obs = Obstacle(
                    shape=grown,
                    layers=obs.layers,
                    net=obs.net,
                    kind=obs.kind,
                    ref=obs.ref,
                    name=obs.name,
                )
            grown_obstacles.append(obs)
        model.obstacles = grown_obstacles

    # Shrink obstacles by half the trace width (so the track is centered on
    # the line) and inflate by clearance. Remaining: forbidden region.
    buffered = _inflate_obstacles(model.obstacles, width / 2.0 + clearance, cancel=cancel)

    # Group inflated obstacles by layer for multi-layer routing.
    routing_layers = _routing_layers(req, start_layer, end_layer)
    obstacles_by_layer: dict[str, list] = {}
    for rl in routing_layers:
        obstacles_by_layer[rl] = [o for o in buffered if rl in o.layers]

    # Detect rectangular pads to replace A* path inside them.
    # A pad is "rectangular" when its width and height differ by >= 20%.
    def _is_rect(size: tuple[float, float] | None) -> bool:
        if size is None:
            return False
        w, h = size
        return w > 0 and h > 0 and abs(w - h) / max(w, h) >= 0.2

    def _world_size(local_w: float, local_h: float, fp_rot: float) -> tuple[float, float]:
        """Return (world_w, world_h) accounting for +/-90 degree footprint rotation."""
        if abs(fp_rot % 180.0 - 90.0) < 0.1:
            return local_h, local_w
        return local_w, local_h

    pad_a_size = pad_a_size_from_board
    # pad_b_size was resolved by the guard above (virtual point, override
    # candidate's own size, or the first same-named pad's when no retry).
    pad_a_world_size = (
        _world_size(pad_a_size[0], pad_a_size[1], _fp_rotation(data, req.ref_a))
        if pad_a_size
        else None
    )
    pad_b_world_size = (
        _world_size(pad_b_size[0], pad_b_size[1], _fp_rotation(data, req.ref_b))
        if pad_b_size
        else None
    )
    pad_a_size = pad_a_world_size if pad_a_world_size and _is_rect(pad_a_world_size) else None
    pad_b_size = pad_b_world_size if pad_b_world_size and _is_rect(pad_b_world_size) else None

    # Pad's own absolute board-space rotation (KiCad 10: a pad's ``at``
    # rotation is an absolute angle, so it rotates the pad rectangle
    # directly -- never fp_rot + pad_rot).  Threaded into the exit-wire
    # builders so the wire is computed against the rotated pad rect
    # instead of its world AABB.  Matching follows the SIZE resolution
    # exactly: first same-named pad on the copper layer, or the pinned
    # retry candidate's OWN rotation.  A virtual endpoint has no pad rect,
    # so it carries no rotation.
    pad_a_rot = (
        0.0
        if req.start_xy is not None
        else _find_pad_rotation(data, req.ref_a, req.pad_a, start_layer, net=req.net)
    )
    if req.end_xy is not None:
        pad_b_rot = 0.0
    elif req.pad_b_override is not None:
        pad_b_rot = pad_b_rot_override
    else:
        pad_b_rot = _find_pad_rotation(data, req.ref_b, req.pad_b, end_layer, net=req.net)

    # For multi-layer routing, clear the start/end pad areas from the
    # obstacle grid so A* can start from / end at the pad centres.
    # Existing copper (e.g. a track from another net) may occupy the pad.
    if start_layer != end_layer:
        if pad_a_world_size is not None:
            obstacles_by_layer[start_layer] = _subtract_pad_aabb(
                obstacles_by_layer[start_layer],
                pad_a_xy,
                pad_a_world_size,
            )
        if pad_b_world_size is not None:
            obstacles_by_layer[end_layer] = _subtract_pad_aabb(
                obstacles_by_layer[end_layer],
                pad_b_xy,
                pad_b_world_size,
            )

    # The world model drops same-net pad copper entirely (the route must
    # land on its own endpoint pads).  Re-add every same-net pad as a
    # transit obstacle on the copper layers it covers so the track never
    # overlaps other same-net pad copper -- it terminates on the endpoint
    # pad only and connects to other same-net pads by separate tracks
    # later.  Buffer by ``width / 2 + clearance``: the track edge must
    # keep a clearance gap from the pad copper, same as for any other
    # obstacle.  If this makes the route impossible at the requested
    # width, that is the correct answer -- the user should try a
    # narrower track.  The two endpoint pads are exempt on their own
    # terminal layers so the track can start/end at their centres.
    pad_half = width / 2.0 + clearance
    _sn_shapes: list = []
    _same_net = _same_net_pad_polygons(data, req.net, cancel=cancel)
    _end_a_bbox = _endpoint_union_bbox(_same_net, req.ref_a, req.pad_a, pad_a_xy)
    _end_b_bbox = _endpoint_union_bbox(_same_net, req.ref_b, req.pad_b, pad_b_xy)
    for poly, players, _ref, _pname, center in _same_net:
        # Endpoint exemption is geometric, not center-based: a THT custom
        # terminal pad declared as main + ``connect`` sub-shapes has
        # sub-shape centers that differ from the terminal center, so a
        # center-equality test would treat the route's own landing pad
        # sub-shapes (which overlap the primary pad bbox) as transit
        # obstacles and block the A* start/end cell.  Same-named
        # edge-connector fingers elsewhere never overlap the endpoint
        # bbox and stay genuine obstacles.
        is_end = _same_net_part_of_endpoint(
            _ref, _pname, poly, req.ref_a, req.pad_a, _end_a_bbox
        ) or _same_net_part_of_endpoint(_ref, _pname, poly, req.ref_b, req.pad_b, _end_b_bbox)
        if not is_end:
            is_end = _virtual_endpoint_on_pad(poly, req.start_xy) or _virtual_endpoint_on_pad(
                poly, req.end_xy
            )
        buf = poly.buffer(pad_half)
        if buf.is_empty or not buf.is_valid:
            continue
        _sn_shapes.append(buf)
        for layer in players:
            if layer not in obstacles_by_layer:
                continue
            if is_end and layer in (start_layer, end_layer):
                continue
            obstacles_by_layer[layer].append(
                Obstacle(
                    shape=buf,
                    layers=frozenset({layer}),
                    net=req.net,
                    kind="pad",
                    ref=_ref,
                    name=_pname,
                )
            )

    # Board-edge clearance rule: track/arc copper edges must stay at least
    # ``edge_clearance`` from Edge.Cuts, so centerlines are confined to the
    # board outline (or bbox when the outline is open/absent) shrunk by
    # ``width / 2 + edge_clearance``.  Endpoint pads that legitimately
    # straddle the edge (edge connectors) get their pad rectangle expanded by
    # the edge clearance as a legal exemption zone -- the same exemption the
    # final postcheck applies.  Cutout openings are handled as obstacles
    # pre-grown above.
    pad_zones: list[tuple[float, float, float, float]] = []
    pad_zone_polys: list[Polygon] = []
    for pxy, psize in ((pad_a_xy, pad_a_world_size), (pad_b_xy, pad_b_world_size)):
        if psize is None:
            continue
        hw = psize[0] / 2.0
        hh = psize[1] / 2.0
        pad_zones.append((pxy[0], pxy[1], hw, hh))
        ehw = hw + edge_clearance
        ehh = hh + edge_clearance
        pad_zone_polys.append(_shapely_box(pxy[0] - ehw, pxy[1] - ehh, pxy[0] + ehw, pxy[1] + ehh))
    if model.board_shape is not None and not model.board_shape.is_empty:
        board_shape: Polygon | None = model.board_shape
    elif model.board_outline is not None and not model.board_outline.is_empty:
        board_shape = model.board_outline
    elif model.board_bbox is not None:
        board_shape = _shapely_box(*model.board_bbox)
    else:
        board_shape = None
    board_fence: Polygon | None = None
    if board_shape is not None:
        base_limit = board_shape.buffer(-(width / 2.0 + edge_clearance))
        if base_limit.is_empty:
            raise RouteFailure(
                f"Track width {width} mm plus edge clearance {edge_clearance} mm "
                "does not fit inside the Edge.Cuts board outline.",
                detail={
                    "failure_kind": "board-edge",
                    "constraint": "board_edge",
                    "stage": "board-edge-limit",
                    "edge_clearance": edge_clearance,
                    "track_width": width,
                },
            )
        board_fence = base_limit
        if pad_zone_polys:
            board_fence = board_fence.union(unary_union(pad_zone_polys))
    engine_board_outline = board_shape

    # Route bounding box must cover the endpoint pads and every same-net
    # pad obstacle: a detour around a wide pad cluster can extend past
    # the +/-5 mm endpoint margin.
    _hb = [s.bounds for s in _sn_shapes]
    _hx0 = min((b[0] for b in _hb), default=pad_a_xy[0])
    _hy0 = min((b[1] for b in _hb), default=pad_a_xy[1])
    _hx1 = max((b[2] for b in _hb), default=pad_a_xy[0])
    _hy1 = max((b[3] for b in _hb), default=pad_b_xy[1])
    route_bbox = (
        min(pad_a_xy[0], pad_b_xy[0], _hx0) - 5.0,
        min(pad_a_xy[1], pad_b_xy[1], _hy0) - 5.0,
        max(pad_a_xy[0], pad_b_xy[0], _hx1) + 5.0,
        max(pad_a_xy[1], pad_b_xy[1], _hy1) + 5.0,
    )
    # The A* search area is clipped to route_bbox; an obstacle that spans
    # the whole box (e.g. an Edge.Cuts opening the two pads sit on either
    # side of) then looks like an impassable wall even though a detour
    # around it exists outside the box.  Extend the box to cover the
    # bounds of every obstacle that intersects it (iterated to closure so
    # obstacles discovered on the second ring are included too), giving
    # the search enough room to route around them.
    _routing = set(routing_layers)
    _x0, _y0, _x1, _y1 = route_bbox
    _grew = True
    while _grew:
        check_cancel(cancel, "world-model")
        _grew = False
        for _o in buffered:
            if not (_routing & _o.layers):
                continue
            _b = _o.shape.bounds
            if _b[2] < _x0 or _b[0] > _x1 or _b[3] < _y0 or _b[1] > _y1:
                continue  # no overlap with the current search box
            _nx0, _ny0, _nx1, _ny1 = (
                min(_x0, _b[0]),
                min(_y0, _b[1]),
                max(_x1, _b[2]),
                max(_y1, _b[3]),
            )
            if (_nx0, _ny0, _nx1, _ny1) != (_x0, _y0, _x1, _y1):
                _x0, _y0, _x1, _y1 = _nx0, _ny0, _nx1, _ny1
                _grew = True
    route_bbox = (_x0, _y0, _x1, _y1)
    grid_res = GRID_RESOLUTION

    # Board-outline context for A* failure messages (empty when the board
    # has no Edge.Cuts outline).  The same bbox fences the A* search so it
    # cannot step outside the board.
    _board_note = f" within board {model.board_bbox}" if model.board_bbox is not None else ""

    # ---- A* directly from pad centre to pad centre ----
    _ax, _ay = pad_a_xy
    _bx, _by = pad_b_xy
    print(
        f"  [route] {req.ref_a}/{req.pad_a} ({_ax:.3f},{_ay:.3f})"
        f" -> {req.ref_b}/{req.pad_b} ({_bx:.3f},{_by:.3f})"
        f"  size_a={pad_a_size} size_b={pad_b_size}"
    )
    # Build pad-rectangle descriptors early (used by postprocess_path in
    # both single-layer and multi-layer branches).
    _pad_rects: list[tuple[float, float, float, float]] = []
    for psize, pcenter in [(pad_a_size, pad_a_xy), (pad_b_size, pad_b_xy)]:
        if psize is not None:
            w, h = psize
            _pad_rects.append((pcenter[0], pcenter[1], w / 2.0, h / 2.0))

    # Build viz context: pad rects (all pads, not just rectangular).
    _pad_viz: list[tuple[str, tuple[float, float, float, float]]] = []
    for name, psize, pcenter in [
        (f"{req.ref_a}/{req.pad_a}", pad_a_world_size, pad_a_xy),
        (f"{req.ref_b}/{req.pad_b}", pad_b_world_size, pad_b_xy),
    ]:
        if psize is not None:
            w, h = psize
            _pad_viz.append(
                (
                    name,
                    (
                        pcenter[0] - w / 2,
                        pcenter[1] - h / 2,
                        pcenter[0] + w / 2,
                        pcenter[1] + h / 2,
                    ),
                )
            )

    # Anchor-chain results; populated by the PNS waypoints path and echoed
    # back as defaults everywhere else.
    waypoint_violated = False
    violated_waypoints: list[tuple[float, float]] = []
    via_sites: list[dict] = []
    # Anchor chain actually used, for the success render (A* has none):
    # the PNS waypoints path overwrites this with the real chain.
    used_chain: list[tuple[float, float]] = [pad_a_xy]
    route_png: bytes | None = None  # best-effort render of the routed track
    # (original, displaced) shove pairs collected from the engine; the
    # write path persists them (A* has no shove -> stays empty).
    moved_pairs: list[tuple[TrackObstacle, TrackObstacle]] = []

    if req.algorithm == "astar":
        # -- Grid A* ---------------------------------------------
        if start_layer != end_layer:
            # -- Multi-layer: grid A* with via edges ------------------
            # Via-forbidden zones cover EVERY same-net pad, not just the two
            # endpoint pads: a via on any same-net pad face is a DFM defect
            # (solder wicking, annular-ring breakout).  Same-net pads are
            # absent from the obstacle grid (the route must land on its own
            # pads), so without this the via search would happily drop a via
            # on a finger pad.
            via_forbidden: list = []
            for poly, _players, _ref, _pname, _center in _same_net_pad_polygons(
                data, req.net, cancel=cancel
            ):
                via_forbidden.append(poly)
            ml_result = multi_layer_a_star(
                obstacles_by_layer,
                pad_a_xy,
                pad_b_xy,
                start_layer,
                end_layer,
                req.via_pairs,
                route_bbox,
                grid_res,
                via_cost=req.via_cost,
                via_forbidden_zones=via_forbidden or None,
                turn_penalty=req.turn_penalty,
                fence_bbox=model.board_bbox,
                fence_polygon=board_fence,
                cancel=cancel,
            )
            if ml_result.path is None:
                # Dump the failure state so the blockage can be inspected.
                _dump_viz("fail-multi-astar", [], _pad_viz, buffered, route_bbox)
                msg = (
                    f"No obstacle-avoiding multi-layer path from "
                    f"{req.ref_a}/{req.pad_a} to {req.ref_b}/{req.pad_b} at "
                    f"{width}mm track width ({start_layer} -> {end_layer})"
                    f"{_board_note}."
                )
                raise RouteFailure(msg)
            print(
                f"  [route] multi-layer A*: {len(ml_result.path)} pts"
                f"  cells_visited={ml_result.cells_visited}"
            )

            # Group GridNode by layer, run per-segment postprocess.
            from itertools import groupby

            groups = [
                (layer, list(grp)) for layer, grp in groupby(ml_result.path, key=lambda n: n.layer)
            ]
            all_nodes: list[RouteNode] = []
            node_id = 0
            for gi, (layer, nodes) in enumerate(groups):
                pts = [(n.x, n.y) for n in nodes]
                if len(pts) < 2:
                    # Single-point segment (e.g. layer transition without
                    # meaningful path on the layer).  Keep the point for
                    # via continuity but skip postprocessing.
                    for n in nodes:
                        all_nodes.append(RouteNode(x=n.x, y=n.y, layer=layer, node_id=node_id))
                        node_id += 1
                    continue
                obs = obstacles_by_layer.get(layer, [])
                prefix = f"layer-{layer}"
                is_first = gi == 0
                is_last = gi == len(groups) - 1

                _dump_viz(f"{prefix}-0-astar", pts, _pad_viz, obs, route_bbox)

                # Pad replacement (start/end segments only).
                if is_first and pad_a_size is not None:
                    n_before = len(pts)
                    pts = _replace_pad_path(
                        pts, pad_a_xy, pad_a_size, from_center=True, rot=pad_a_rot
                    )
                    _log_path(f"{prefix}-pad-replace", pts, n_before)
                elif is_last and pad_b_size is not None:
                    n_before = len(pts)
                    pts = _replace_pad_path(
                        pts, pad_b_xy, pad_b_size, from_center=False, rot=pad_b_rot
                    )
                    _log_path(f"{prefix}-pad-replace", pts, n_before)
                _dump_viz(f"{prefix}-1-pad-replace", pts, _pad_viz, obs, route_bbox)

                # Simplify -> shortcut -> snap45.
                pts = _postprocess_layer_segment(
                    pts,
                    obs,
                    route_bbox,
                    grid_res,
                    prefix,
                    _pad_viz,
                    fence_polygon=board_fence,
                    cancel=cancel,
                )

                # Align endpoint to pad centre (start/end segments only).
                if is_first and pad_a_size is not None:
                    pts = _align_single_endpoint(
                        pts,
                        pad_a_xy,
                        obs,
                        route_bbox,
                        grid_res,
                        pad_a_size,
                        from_center=True,
                        fence_polygon=board_fence,
                    )
                elif is_last and pad_b_size is not None:
                    pts = _align_single_endpoint(
                        pts,
                        pad_b_xy,
                        obs,
                        route_bbox,
                        grid_res,
                        pad_b_size,
                        from_center=False,
                        fence_polygon=board_fence,
                    )
                _dump_viz(f"{prefix}-6-align", pts, _pad_viz, obs, route_bbox)

                # The alignment step can snap the endpoint into a
                # sub-width tap-in (a leg shorter than the track width) —
                # merge such stubs away before the final audit.
                pts = _drop_subwidth_points(pts, width, clearance, obs, req.net)
                _dump_viz(f"{prefix}-7-no-subwidth", pts, _pad_viz, obs, route_bbox)

                # No adjustment escapes DRC: re-audit this layer's final
                # polyline after pad replacement + alignment (the A*
                # grid check ran before these steps, on cell data).
                _final_path_drc(
                    pts,
                    width,
                    clearance,
                    req.net,
                    [o for o in model.obstacles if layer in o.layers],
                    [],
                    [],
                    set(),
                    req,
                    layer,
                    _pad_viz,
                    obs,
                    route_bbox,
                    cancel=cancel,
                )

                for x, y in pts:
                    all_nodes.append(RouteNode(x=x, y=y, layer=layer, node_id=node_id))
                    node_id += 1

            segs, vias = postprocess_path(
                all_nodes,
                width=width,
                net=req.net,
                max_miter_mm=1.0,
                via_diameter_mm=via_diameter,
                via_drill_mm=via_drill,
                _obstacles=buffered,
                _pad_rects=_pad_rects or None,
                cancel=cancel,
            )
            segs = [s for s in segs if abs(s.x1 - s.x2) > 1e-6 or abs(s.y1 - s.y2) > 1e-6]
            _log_output_segments("final", segs)
            _dump_viz_segments("7-final", segs, _pad_viz, buffered, route_bbox)

            # Multi-layer routing emits straight segments only; rounded
            # corner arcs are a single-layer skeleton feature.
            arcs_out: list[OutputArc] = []
            pushed: list[TrackObstacle] = []

            start_xy = (all_nodes[0].x, all_nodes[0].y)
            end_xy = (all_nodes[-1].x, all_nodes[-1].y)
            layers_used = _layers_used(all_nodes)
        else:
            # -- Single-layer: hierarchical A* ------------------------
            # Only copper on the routing layer can block the track; other
            # layers are parallel physical planes and must not poison the
            # grid (the multi-layer branch groups by layer for the same
            # reason).
            layer_obstacles = obstacles_by_layer[start_layer]
            result = hierarchical_a_star(
                layer_obstacles,
                pad_a_xy,
                pad_b_xy,
                fine_resolution=grid_res,
                route_bbox=route_bbox,
                turn_penalty=req.turn_penalty,
                fence_bbox=model.board_bbox,
                fence_polygon=board_fence,
                cancel=cancel,
            )
            if result.path is None:
                _dump_viz("fail-astar", [], _pad_viz, layer_obstacles, route_bbox)
                msg = (
                    f"No obstacle-avoiding path from {req.ref_a}/{req.pad_a} to "
                    f"{req.ref_b}/{req.pad_b} at {width}mm track width on layer "
                    f"{start_layer}{_board_note}."
                )
                raise RouteFailure(msg)
            print(
                f"  [route] single-layer A*: {len(result.path)} pts"
                f"  cells_visited={result.cells_visited}"
            )

            # Strip layer_idx from the unified A* result.
            raw_pts = [(x, y) for x, y, _ in result.path]
            _dump_viz("0-astar", raw_pts, _pad_viz, buffered, route_bbox)

            # ---- Discard A* path inside rectangular pads and replace
            #      with axis-aligned wire (fence -> centre). ----
            best_path_pts = raw_pts
            if pad_a_size is not None:
                n_before = len(best_path_pts)
                best_path_pts = _replace_pad_path(
                    best_path_pts, pad_a_xy, pad_a_size, from_center=True, rot=pad_a_rot
                )
                _log_path("pad_a-replace", best_path_pts, n_before)
            if pad_b_size is not None:
                n_before = len(best_path_pts)
                best_path_pts = _replace_pad_path(
                    best_path_pts, pad_b_xy, pad_b_size, from_center=False, rot=pad_b_rot
                )
                _log_path("pad_b-replace", best_path_pts, n_before)
            _dump_viz("1-pad-replace", best_path_pts, _pad_viz, buffered, route_bbox)

            # ---- Post-process: simplify -> shortcut -> snap45 ----
            best_path_pts = _postprocess_layer_segment(
                best_path_pts,
                buffered,
                route_bbox,
                grid_res,
                "",
                _pad_viz,
                fence_polygon=board_fence,
                cancel=cancel,
            )

            # ---- Align path endpoints with exact pad centres ----
            best_path_pts = _align_path_endpoints(
                best_path_pts,
                pad_a_xy,
                pad_b_xy,
                buffered,
                route_bbox,
                grid_res,
                pad_a_size=pad_a_size,
                pad_b_size=pad_b_size,
                fence_polygon=board_fence,
            )
            _log_path("align-endpoints", best_path_pts)
            _dump_viz("6-align-endpoints", best_path_pts, _pad_viz, buffered, route_bbox)

            # The alignment step can snap the endpoint into a sub-width
            # tap-in (a leg shorter than the track width) — merge such
            # stubs away before the final audit.
            best_path_pts = _drop_subwidth_points(
                best_path_pts,
                width,
                clearance,
                [o for o in model.obstacles if start_layer in o.layers],
                req.net,
            )
            _dump_viz("7-no-subwidth", best_path_pts, _pad_viz, buffered, route_bbox)

            # No adjustment escapes DRC: re-audit the final polyline
            # after pad replacement + alignment (which the engine audit,
            # if any, ran before these steps).
            _final_path_drc(
                best_path_pts,
                width,
                clearance,
                req.net,
                [o for o in model.obstacles if start_layer in o.layers],
                [],
                [],
                set(),
                req,
                start_layer,
                _pad_viz,
                buffered,
                route_bbox,
                cancel=cancel,
            )

            path_nodes = path_to_nodes(best_path_pts, start_layer)
            segs, vias = postprocess_path(
                path_nodes,
                width=width,
                net=req.net,
                max_miter_mm=1.0,
                _obstacles=buffered,
                _pad_rects=_pad_rects or None,
                cancel=cancel,
            )
            segs = [s for s in segs if abs(s.x1 - s.x2) > 1e-6 or abs(s.y1 - s.y2) > 1e-6]
            _log_output_segments("final", segs)
            _dump_viz_segments("7-final", segs, _pad_viz, buffered, route_bbox)

            # Single-layer A* emits straight segments only; rounded
            # corner arcs are a PNS-skeleton feature.
            arcs_out: list[OutputArc] = []
            pushed: list[TrackObstacle] = []

            start_xy = (path_nodes[0].x, path_nodes[0].y)
            end_xy = (path_nodes[-1].x, path_nodes[-1].y)
            layers_used = _layers_used(path_nodes)
    else:
        # -- PNS engine (walkaround + shove) ----------------------------
        # Only copper on the routing layer can block the track; other
        # layers are parallel physical planes and must not poison the
        # engine.  Every same-net pad polygon becomes a transit obstacle
        # the route may overlay (it is already connected).  The engine
        # walks the BuildInitialTrace skeleton around fixed solids, then
        # shoves movable tracks of other nets; it never uses the grid.
        # Single-layer routes may emit rounded-corner arcs only when a
        # rounded corner mode is active (fixed mitered45 leaves the
        # skeleton arc-free); multi-layer routes decompose into per-layer
        # legs joined by through-vias placed along the direct pad-to-pad
        # line (see below).
        #
        # -- Per-leg machinery shared by the multi-layer path and the
        #    anchor-chain path below (a leg is a leg in both): run_leg
        #    routes one skeleton pair and feeds the shared node pipeline;
        #    finalize_legs postprocesses the emitted nodes into the final
        #    segment/arc/via lists.
        # -- Shove depth: fixed default MAX_SHOVE_DEPTH (shove enabled).
        used_chain: list[tuple[float, float]] = [pad_a_xy]
        all_nodes: list[RouteNode] = []
        node_id = 0
        pushed = []
        # Multi-leg shove safety: every leg's final polyline (and every
        # through-via site) is handed to the LATER legs' shove stage as
        # fixed copper — same net as the route (the route may touch it),
        # foreign to every shoved track.  Without this, a track displaced
        # by leg k can be re-landed onto leg 1..k-1 copper by a later leg,
        # or the write path would fork the track (see _collapse_moved_pairs).
        prev_leg_polylines: list[tuple[str, list[tuple[float, float]]]] = []
        # Obstacle ids whose copper was displaced (the engine exempts
        # their stale file positions from the audit); the post-leg merge
        # audit needs the same exemption.
        moved_origin_ids: set[int] = set()
        # Per-leg direct emission: None -> the leg keeps the postprocess
        # (mitered straight) output below; otherwise the skeleton
        # segments / arcs emitted straight from eng.trace.
        direct_segs: list[list[OutputSegment] | None] = []
        direct_arcs: list[list[OutputArc] | None] = []
        leg_layers: list[str] = []
        # Arc joints: a rounded skeleton fillet never ends on a via/waypoint
        # joint (the joint is rounded afterwards by the chain tangent fillet,
        # which needs clean segment/segment joins).  Via anchors additionally
        # stay straight-through (KiCad behavior): never filleted.
        via_anchors: set[tuple[float, float]] = set()
        fillet_excluded: set[tuple[float, float]] = set()
        # Soft corridor execution: the plan guide is a sparse, soft gate
        # chain, never a dense pinned anchor chain.  An explicit ``waypoints``
        # request always owns the chain (manual/edit override contract).
        soft_mode = req.soft_corridor is not None and not req.waypoints
        chain_specs = (
            _soft_corridor_waypoints(req.soft_corridor) if soft_mode else list(req.waypoints)
        )

        # ``same_net_fixed`` (built once above, with the unfiltered world)
        # is the route's own copper: same-net to the route, but hard copper
        # for every *shoved* foreign track.  It covers pads -- including
        # route endpoint pads, which are exempted from ``engine_obstacles``
        # entirely -- plus route-net tracks and vias.

        def run_leg(
            start_pt: tuple[float, float],
            end_pt: tuple[float, float],
            layer: str,
            *,
            li: int,
            n_legs: int,
        ) -> None:
            """Route one PNS leg (walkaround + shove) and feed its nodes
            into the shared postprocess pipeline.  ``li``/``n_legs`` are
            only used in diagnostic messages; the ``shove_depth`` cell
            (fixed default shove depth) selects the engine variant."""
            nonlocal node_id
            leg_layers.append(layer)
            if math.hypot(end_pt[0] - start_pt[0], end_pt[1] - start_pt[1]) < 1e-6:
                raise RouteFailure(
                    f"PNS leg {li + 1}/{n_legs} on {layer} is too deep for the "
                    f"pad span ({pad_a_xy} -> {pad_b_xy}); reduce via "
                    "transitions or split the route with waypoints."
                )
            engine_obstacles = _layer_engine_obstacles(
                model,
                data,
                req,
                start_layer,
                end_layer,
                layer,
                pad_a_xy,
                pad_b_xy,
                cancel=cancel,
            )
            # Earlier legs' copper is fixed for the shove stage of this
            # leg (buffered by the route half-width, mirroring track
            # obstacle shapes).  Same-net to the route — the route walks
            # right over it — but foreign to every shoved track, which
            # must keep full DRC margin from it.
            extra_fixed: list[Obstacle] = [
                Obstacle(
                    shape=LineString(pts).buffer(width / 2.0, cap_style="round"),
                    layers=frozenset({layer}),
                    net=req.net,
                    kind="track",
                )
                for prev_layer, pts in prev_leg_polylines
                if prev_layer == layer and len(pts) >= 2
            ]
            for va in via_anchors:
                extra_fixed.append(
                    Obstacle(
                        shape=Point(va[0], va[1]).buffer(via_diameter / 2.0),
                        layers=frozenset({layer}),
                        net=req.net,
                        kind="via",
                    )
                )
            # Route-net copper (pads incl. endpoint pads, tracks, vias) is
            # filtered out of ``engine_obstacles`` so the route may touch
            # it; it is still real copper that every *shoved* foreign track
            # must clear (the audit exempts same-net pairs, so the route
            # line itself is unaffected).
            extra_fixed.extend(o for o in same_net_fixed if layer in o.layers)
            try:
                eng = route_engine(
                    start_pt,
                    end_pt,
                    engine_obstacles,
                    track_width=width,
                    clearance=clearance,
                    corner_mode=corner_mode,
                    max_shove_depth=shove_depth,
                    extra_fixed=extra_fixed,
                    net=req.net,
                    board_outline=engine_board_outline,
                    edge_clearance=edge_clearance,
                    edge_pad_zones=pad_zone_polys,
                    cancel=cancel,
                )
            except PnsFailure as exc:
                _dump_viz(
                    "fail-pns",
                    exc.last_path or [],
                    _pad_viz,
                    buffered,
                    route_bbox,
                    shoved=[
                        {"net": orig.net, "from": orig.points, "to": disp.points}
                        for orig, disp in exc.shoved_pairs
                    ]
                    if exc.shoved_pairs
                    else None,
                )
                msg = (
                    f"No obstacle-avoiding path from {req.ref_a}/{req.pad_a} to "
                    f"{req.ref_b}/{req.pad_b} at {width}mm track width on layer "
                    f"{layer} (leg {li + 1}/{n_legs}): {exc}"
                )
                raise RouteFailure(
                    msg,
                    last_path=exc.last_path,
                    detail=_pns_failure_detail(exc),
                ) from exc
            print(
                f"  [route] PNS leg {li + 1}/{n_legs} on {layer}: "
                f"{len(eng.path)} pts  shoved={len(eng.shoved_tracks)}"
            )
            pushed.extend(eng.shoved_tracks)
            moved_pairs.extend(eng.moved_pairs)
            moved_origin_ids.update(eng.orig_obstacle_ids)
            pts = list(eng.path)
            if li == 0 and pad_a_size is not None:
                pts = _replace_pad_path(pts, pad_a_xy, pad_a_size, from_center=True, rot=pad_a_rot)
            elif li == n_legs - 1 and pad_b_size is not None:
                pts = _replace_pad_path(pts, pad_b_xy, pad_b_size, from_center=False, rot=pad_b_rot)

            # Per-leg rounded-corner arcs (rounded corner modes only —
            # mitered45 skeletons carry no trace arcs, so emit_leg
            # stays False and legs fall through to the straight
            # postprocess below).  A leg emits its skeleton
            # fillets + straight legs straight from the trace — skipping
            # the postprocess miter, which would cut into the arc ends —
            # when walkaround/shove and the pad cleanup left the skeleton
            # anchors in place (the same rule as the single-layer
            # emit_arcs check).  The via junction itself stays a
            # straight-through connection (KiCad behavior): a leg whose
            # fillet arc would end on a via/waypoint anchor degrades to
            # the mitered/straight postprocess path below.
            emit_leg = False
            if eng.trace is not None:
                leg_pts = list(eng.trace.points)
                if li == 0 and pad_a_size is not None:
                    leg_pts = _replace_pad_path(
                        leg_pts, pad_a_xy, pad_a_size, from_center=True, rot=pad_a_rot
                    )
                elif li == n_legs - 1 and pad_b_size is not None:
                    leg_pts = _replace_pad_path(
                        leg_pts, pad_b_xy, pad_b_size, from_center=False, rot=pad_b_rot
                    )
                emit_leg = (
                    len(leg_pts) == len(eng.trace.points)
                    and all(_pt_eq(p, q) for p, q in zip(leg_pts, eng.trace.points))
                    and any(a is not None for a in eng.trace.arcs)
                )
                if emit_leg:
                    for arc in eng.trace.arcs:
                        if arc is None:
                            continue
                        for a_pt in (arc.start, arc.mid, arc.end):
                            if any(_pt_eq(a_pt, va) for va in via_anchors):
                                emit_leg = False
                                break
                        if not emit_leg:
                            break
            else:
                leg_pts = pts
            if emit_leg:
                segs_li: list[OutputSegment] = []
                arcs_li: list[OutputArc] = []
                for i in range(len(leg_pts) - 1):
                    arc_i = eng.trace.arcs[i] if i < len(eng.trace.arcs) else None
                    if arc_i is not None:
                        arcs_li.append(
                            OutputArc(
                                start=arc_i.start,
                                mid=arc_i.mid,
                                end=arc_i.end,
                                width=width,
                                layer=layer,
                                net=req.net,
                            )
                        )
                    else:
                        x1, y1 = leg_pts[i]
                        x2, y2 = leg_pts[i + 1]
                        if abs(x1 - x2) > 1e-6 or abs(y1 - y2) > 1e-6:
                            segs_li.append(
                                OutputSegment(
                                    x1=x1,
                                    y1=y1,
                                    x2=x2,
                                    y2=y2,
                                    width=width,
                                    layer=layer,
                                    net=req.net,
                                )
                            )
                direct_segs.append(segs_li)
                direct_arcs.append(arcs_li)
                node_pts = leg_pts
            else:
                direct_segs.append(None)
                direct_arcs.append(None)
                node_pts = pts
            for pi, (x, y) in enumerate(node_pts):
                if li > 0 and pi == 0:
                    continue  # shared via anchor, already emitted
                all_nodes.append(RouteNode(x=x, y=y, layer=layer, node_id=node_id))
                node_id += 1
            # No adjustment escapes DRC: re-audit this leg's final
            # polyline after pad replacement (the engine audit ran on
            # ``eng.path`` before that step, and the later legs are not
            # routed yet — the earlier ones are fixed copper via
            # ``extra_fixed`` and audited against this leg).  Merge any
            # sub-width tap-in stubs first (legs shorter than the track
            # width would be classified as fixed solids by a later
            # shove pass).
            node_pts = _drop_subwidth_points(node_pts, width, clearance, engine_obstacles, req.net)
            _final_path_drc(
                node_pts,
                width,
                clearance,
                req.net,
                engine_obstacles,
                extra_fixed,
                moved_pairs,
                eng.orig_obstacle_ids,
                req,
                layer,
                _pad_viz,
                buffered,
                route_bbox,
                cancel=cancel,
            )
            # This leg's final geometry becomes fixed copper for the shove
            # stage of every later leg (see the extra_fixed block above).
            prev_leg_polylines.append((layer, list(node_pts)))

        def merge_concatenated_legs() -> None:
            """Merge 45-family staircases across leg boundaries (#217).

            Each leg is optimized by the engine's own passes, but the
            waypoint stair #217 reports spans a leg boundary: leg N ends
            at the waypoint, leg N+1 starts from it, and the walkaround
            bridges the pad corner with a sub-width z-step split over
            both legs.  Per-leg merging cannot see it, so the same
            module-level pass runs once on the concatenated centerline.

            Leg-boundary vertices are merge candidates, not hard
            constraints: a waypoint that survives as an interior point
            of a merged segment still lies on the path (distance 0), and
            the acceptance gate rejects any candidate that would push a
            waypoint farther than its ``tol_mm``.  Via anchors stay
            pinned automatically (they end one layer run and start the
            next, and run endpoints are never merged away), as do the
            pad centres that terminate the chain.

            Obstacles and hulls are built exactly as the engine builds
            them for that layer (``family_hulls``), and every candidate
            is judged by the same ``_audit_final_copper`` the engine
            applies, so a merge can never trade segments for a DRC
            error.
            """
            nonlocal all_nodes, node_id
            if corner_mode not in (CornerMode.MITERED_45, CornerMode.ROUNDED_45):
                return
            anchors = [
                (_anchor_pos(spec, "waypoint"), float(spec.get("tol_mm", 0.0)))
                for spec in chain_specs
                if spec.get("kind") == "waypoint"
                and _anchor_pos(spec, "waypoint") not in violated_waypoints
            ]
            board_limit = board_fence
            nodes = list(all_nodes)
            changed = False
            start = 0
            while start < len(nodes):
                layer = nodes[start].layer
                stop = start
                while stop + 1 < len(nodes) and nodes[stop + 1].layer == layer:
                    stop += 1
                pts = _merge_family_chain(_dedupe([(nd.x, nd.y) for nd in nodes[start : stop + 1]]))
                if len(pts) >= 4:
                    run_obstacles = _layer_engine_obstacles(
                        model,
                        data,
                        req,
                        start_layer,
                        end_layer,
                        layer,
                        pad_a_xy,
                        pad_b_xy,
                        cancel=cancel,
                    )

                    # The hull set and audit are single-layer: only this
                    # layer's foreign-net displaced tracks may veto.
                    layer_moved = moved_pairs_for_layer(moved_pairs, layer, req.net)
                    layer_extra = [o for o in same_net_fixed if layer in o.layers]

                    def audit_candidate(
                        cand: list[tuple[float, float]],
                        obstacles=run_obstacles,
                        moved=layer_moved,
                        extra=layer_extra,
                    ) -> bool:
                        try:
                            _audit_final_copper(
                                out_path=cand,
                                width=width,
                                net=req.net,
                                obstacles=obstacles,
                                extra_fixed=extra,
                                moved_pairs=moved,
                                orig_obstacle_ids=moved_origin_ids,
                                clearance=clearance,
                                cancel=cancel,
                            )
                        except PnsFailure:
                            return False
                        return True

                    merged = merge_parallel_diagonals(
                        pts,
                        family_hulls(
                            [o for o in run_obstacles if o.net != req.net],
                            clearance,
                            width,
                            layer_moved,
                            cancel=cancel,
                        ),
                        width,
                        board_limit=board_limit,
                        audit=audit_candidate,
                        cancel=cancel,
                        anchors=anchors,
                        # A waypoint is an anchor, not just a tolerance
                        # circle: keep its projection as a vertex so the
                        # downstream miter/snap stages cannot slide the
                        # emitted chain off it.
                        keep_anchor_vertices=True,
                    )
                    if merged != pts:
                        changed = True
                        # ``keep_anchor_vertices`` can split merged segments
                        # at anchors, so ``merged`` may contain MORE points
                        # than this layer run: splice the whole replacement
                        # instead of indexing into the old slice, preserving
                        # existing node ids and allocating fresh ones for the
                        # added anchor vertices.
                        replacement, node_id = _merge_run_replacement(
                            nodes[start : stop + 1], merged, layer, node_id
                        )
                        nodes[start : stop + 1] = replacement
                        stop = start + len(replacement) - 1
                start = stop + 1
            all_nodes = nodes
            if changed and anchors:
                merged_line = LineString([(nd.x, nd.y) for nd in all_nodes])
                for wpt, tol in anchors:
                    print(
                        f"  [route] merged leg boundary: waypoint "
                        f"({wpt[0]:.3f}, {wpt[1]:.3f}) is "
                        f"{float(merged_line.distance(Point(*wpt))):.4f} mm "
                        f"from the centerline (tol {tol:.3f})"
                    )

        def finalize_legs() -> None:
            """Postprocess the emitted leg nodes and re-assemble per-leg
            direct (skeleton) emission on top of the mitered output."""
            nonlocal segs, vias, arcs_out, start_xy, end_xy, layers_used
            merge_concatenated_legs()
            segs, vias = postprocess_path(
                all_nodes,
                width=width,
                net=req.net,
                max_miter_mm=1.0,
                via_diameter_mm=via_diameter,
                via_drill_mm=via_drill,
                _obstacles=buffered,
                _pad_rects=_pad_rects or None,
                cancel=cancel,
            )
            segs = [s_ for s_ in segs if abs(s_.x1 - s_.x2) > 1e-6 or abs(s_.y1 - s_.y2) > 1e-6]
            # Per-leg assembly: legs with an intact rounded skeleton keep
            # their direct skeleton segments + arcs; the rest keep the
            # postprocess output (mitered straight segments on their layer).
            if any(ls is not None for ls in direct_segs):
                post_by_layer: dict[str, list[OutputSegment]] = {}
                for s_ in segs:
                    post_by_layer.setdefault(s_.layer, []).append(s_)
                final_segs: list[OutputSegment] = []
                arcs_out = []
                # Each layer's postprocess output covers the whole chain on
                # that layer, so it must be consumed by exactly one non-direct
                # leg — otherwise every same-layer non-direct leg extends a
                # full copy of the track (N duplicate chains).
                post_used: set[str] = set()
                for li in range(len(direct_segs)):
                    layer = leg_layers[li]
                    if direct_segs[li] is not None:
                        final_segs.extend(direct_segs[li])
                        arcs_out.extend(direct_arcs[li])
                    elif layer not in post_used:
                        final_segs.extend(post_by_layer.get(layer, []))
                        post_used.add(layer)
                segs = final_segs
            else:
                # No leg emitted arcs: exactly the pre-existing multi-layer
                # output (all postprocess segments, no arcs).
                arcs_out = []
            start_xy = (all_nodes[0].x, all_nodes[0].y)
            end_xy = (all_nodes[-1].x, all_nodes[-1].y)
            layers_used = _layers_used(all_nodes)

        def apply_chain_fillets() -> None:
            """Round the FINAL waypoint-chain output into a G1 chain
            ("straight segment -> tangent arc -> straight ...") in the
            rounded corner modes.

            Every interior corner formed by two straight segments on the
            same layer -- waypoint joints and residual postprocess
            corners -- gets a tangent fillet arc whose endpoints sit
            exactly on the two edges.  Corners already carrying a per-leg
            skeleton arc are left alone (no double rounding), via joints
            stay straight-through, and each fillet is DRC-checked against
            the layer obstacles: the radius halves until the sampled arc
            centerline keeps ``clearance + width/2`` from every obstacle,
            and below the minimum radius the corner keeps its original
            sharp geometry instead of risking a DRC conflict."""
            nonlocal segs, arcs_out
            if corner_mode not in (CornerMode.ROUNDED_45, CornerMode.ROUNDED_90):
                return
            if len(segs) < 2:
                return
            obstacles_cache: dict[str, list] = {}

            def layer_obstacles(layer: str) -> list:
                if layer not in obstacles_cache:
                    obstacles_cache[layer] = _layer_engine_obstacles(
                        model,
                        data,
                        req,
                        start_layer,
                        end_layer,
                        layer,
                        pad_a_xy,
                        pad_b_xy,
                        cancel=cancel,
                    )
                return obstacles_cache[layer]

            def arc_clear(t1, mid, t2, r, c, layer: str) -> bool:
                """True when the sampled fillet arc centerline keeps
                clearance + width/2 from every obstacle on ``layer``."""
                cx, cy = c
                tau = 2.0 * math.pi
                a0 = math.atan2(t1[1] - cy, t1[0] - cx)
                am = math.atan2(mid[1] - cy, mid[0] - cx)
                a1 = math.atan2(t2[1] - cy, t2[0] - cx)
                span = (a1 - a0) % tau
                if ((am - a0) % tau) > span:
                    span -= tau
                pts = [t1]
                for k in range(1, 32):
                    ang = a0 + span * k / 32.0
                    pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
                pts.append(t2)
                arc_line = LineString(pts)
                if board_fence is not None and not board_fence.covers(arc_line):
                    return False
                margin = clearance + width / 2.0
                return all(
                    float(o.shape.distance(arc_line)) >= margin - 1e-4
                    for o in layer_obstacles(layer)
                )

            out: list[OutputSegment] = []
            new_arcs: list[OutputArc] = []
            tol = 1e-6
            i = 0
            pending: OutputSegment | None = None
            while i < len(segs):
                # ``pending`` is the trimmed tail of a previous fillet: its
                # end coincides with the next segment's start, so it must be
                # re-examined against that segment (a postprocessed waypoint
                # joint produces TWO miter vertices; both need rounding).
                s1 = pending if pending is not None else segs[i]
                if pending is not None:
                    pending = None
                    s2_idx = i
                else:
                    s2_idx = i + 1
                was_pending = s1 is not segs[i]
                if s2_idx >= len(segs):
                    if not was_pending:
                        out.append(s1)
                    break
                s2 = segs[s2_idx]
                if s1.layer != s2.layer:
                    if was_pending:
                        i += 1
                    else:
                        out.append(s1)
                        i += 1
                    continue
                s1_pts = ((s1.x1, s1.y1), (s1.x2, s1.y2))
                s2_pts = ((s2.x1, s2.y1), (s2.x2, s2.y2))
                shared = [p for p in s1_pts if any(_pt_eq(p, q, tol) for q in s2_pts)]
                if len(shared) != 1:
                    # Not a clean segment/segment join (zero, duplicate or
                    # arc-bridged): leave the corner untouched.
                    if was_pending:
                        i += 1
                    else:
                        out.append(s1)
                        i += 1
                    continue
                jp = shared[0]
                if any(_pt_eq(jp, va, tol) for va in fillet_excluded):
                    # Via joint: straight-through.
                    if was_pending:
                        i += 1
                    else:
                        out.append(s1)
                        i += 1
                    continue
                if any(_pt_eq(jp, ap, tol) for a in arcs_out for ap in (a.start, a.mid, a.end)):
                    # The corner coincides with an already-emitted skeleton
                    # arc (its endpoint or midpoint): that arc already
                    # rounds the joint, so rounding again would create a
                    # double fillet overlapping the emitted curve (e.g. a
                    # direct leg's collapsed chord re-rounding the corner
                    # its own skeleton arc already covers).
                    if was_pending:
                        i += 1
                    else:
                        out.append(s1)
                        i += 1
                    continue
                a_pt = (s1.x2, s1.y2) if _pt_eq((s1.x1, s1.y1), jp, tol) else (s1.x1, s1.y1)
                b_pt = (s2.x1, s2.y1) if _pt_eq((s2.x2, s2.y2), jp, tol) else (s2.x2, s2.y2)
                first = _chain_fillet_arc(a_pt, jp, b_pt, _CHAIN_FILLET_RADIUS_MM)
                if first is None:
                    if was_pending:
                        i += 1
                    else:
                        out.append(s1)
                        i += 1
                    continue
                # DRC shrink: halve the radius until the arc clears the
                # layer obstacles; below the minimum radius keep the
                # sharp corner (never emit a violating arc).
                accepted = None
                r_probe = first[3]
                while r_probe >= _CHAIN_FILLET_MIN_RADIUS_MM - 1e-12:
                    res = _chain_fillet_arc(a_pt, jp, b_pt, r_probe)
                    if res is None:
                        break
                    _t1, _mid, _t2, _r, _c = res
                    if arc_clear(_t1, _mid, _t2, _r, _c, s1.layer):
                        accepted = res
                        break
                    r_probe = _r / 2.0
                if accepted is None:
                    if was_pending:
                        i += 1
                    else:
                        out.append(s1)
                        i += 1
                    continue
                t1, mid, t2, _r_use, _c_use = accepted
                if was_pending:
                    # The pending segment was the previous fillet's
                    # trimmed tail; the new fillet re-trims it, so the
                    # stale copy must be replaced by the trim below.
                    out.pop()
                if not _pt_eq(a_pt, t1, tol):
                    out.append(
                        OutputSegment(
                            x1=a_pt[0],
                            y1=a_pt[1],
                            x2=t1[0],
                            y2=t1[1],
                            width=width,
                            layer=s1.layer,
                            net=req.net,
                        )
                    )
                new_arcs.append(
                    OutputArc(
                        start=t1,
                        mid=mid,
                        end=t2,
                        width=width,
                        layer=s1.layer,
                        net=req.net,
                    )
                )
                if not _pt_eq(t2, b_pt, tol):
                    out.append(
                        OutputSegment(
                            x1=t2[0],
                            y1=t2[1],
                            x2=b_pt[0],
                            y2=b_pt[1],
                            width=width,
                            layer=s2.layer,
                            net=req.net,
                        )
                    )
                # Advance past the consumed pair but keep the trimmed tail
                # (T2->b_pt) as ``pending``: its end meets the next segment
                # at b_pt and may form another corner that needs rounding.
                i = s2_idx + 1 if not was_pending else i + 1
                pending = out[-1] if not _pt_eq(t2, b_pt, tol) else None
            segs = out
            # Rebuild arcs_out in path order: existing (per-leg skeleton)
            # arcs merged with the new fillet arcs, each anchored at the
            # segment whose end its start point sits on (stable sort keeps
            # the original relative order of the skeleton arcs).
            anchored: list[tuple[int, int, OutputArc]] = []
            for ai, a in enumerate(list(arcs_out) + new_arcs):
                anchor = None
                for si, s_ in enumerate(segs):
                    if _pt_eq((s_.x2, s_.y2), a.start, tol):
                        anchor = si
                        break
                if anchor is None:
                    anchor = len(segs) + ai
                anchored.append((anchor, ai, a))
            anchored.sort(key=lambda t: (t[0], t[1]))
            arcs_out = [a for _, _, a in anchored]

        if chain_specs:
            # -- Anchor chain (waypoints / via anchors) ----------------
            # Each anchor consumes one leg boundary: waypoints split the
            # current leg layer, via anchors switch the leg layer at a
            # DRC-validated through-via site.  The A* planner rejects
            # waypoints at entry.  A plan's soft corridor uses a sparse,
            # tolerant waypoint-gate subset plus required via gates from this
            # same mechanism (see ``_soft_corridor_waypoints``); missed
            # waypoint gates are skipped in soft mode, while via gates remain
            # mandatory layer transitions.
            via_forbidden = [
                poly
                for poly, _pl, _rf, _pn, _ctr in _same_net_pad_polygons(
                    data, req.net, cancel=cancel
                )
            ]
            pending_pos = pad_a_xy
            pending_layer = start_layer
            base_seq = (
                _resolve_layer_sequence(start_layer, end_layer, req.via_pairs)
                if start_layer != end_layer
                else [start_layer]
            )
            n_legs = len(chain_specs) + 1
            chain: list[tuple[float, float]] = [pad_a_xy]
            # -- Cocircular chain fast path ----------------------------
            # A soft-anchored single-layer waypoint chain whose anchors
            # all sit on one circle is a single continuous arc: emit one
            # 3-point OutputArc covering the whole chain (pad lead-out ->
            # waypoints -> pad lead-out) instead of the per-leg straight
            # skeletons + fillet joints, which on a ring layout render as
            # scalloped chord waves with arc/chord self-intersection leaf
            # eyes.  Falls back to the per-leg path below on any doubt:
            # fewer than 4 waypoints (any three anchors fit some circle,
            # so cocircularity is not a real signal), a non-cocircular
            # chain, an anchor outside the arc sweep, or an obstacle
            # closer than clearance + width/2 to the emitted centerline
            # -- the legacy behavior is preserved untouched.
            cocircular = None
            if (
                not soft_mode
                and start_layer == end_layer
                and len(chain_specs) >= 4
                and all(
                    spec.get("kind") == "waypoint" and float(spec.get("tol_mm", 0.0)) > 0.0
                    for spec in chain_specs
                )
            ):
                wpt_pts = [_anchor_pos(spec, "waypoint") for spec in chain_specs]
                chain_pts = [pad_a_xy, *wpt_pts, pad_b_xy]
                chain = list(chain_pts)  # exact-anchor chain for the render
                tol_fit = max(float(spec["tol_mm"]) for spec in chain_specs)
                cocircular = _chain_cocircular_arc(chain_pts, tol_mm=tol_fit)
            arc_emitted = False
            if cocircular is not None:
                arc_start, arc_mid, arc_end, (cxc, cyc, rad, a0, span) = cocircular
                # DRC: the full centerline (pad lead-outs + densely
                # sampled arc) must keep clearance + width/2 from every
                # foreign obstacle on the layer -- model.obstacles is
                # already net-filtered, so only foreign copper blocks.
                # Same-net pads along the sweep are connection targets
                # of this single continuous track, not obstacles (KiCad
                # DRC never space-checks same-net copper), and are
                # excluded here.  Forbidden: blocking the arc.
                n_samples = max(256, int(math.ceil(abs(span) / (2.0 * math.pi) * 4096.0)))
                centerline: list[tuple[float, float]] = [pad_a_xy, arc_start]
                for k in range(1, n_samples):
                    ang = a0 + span * k / n_samples
                    centerline.append((cxc + rad * math.cos(ang), cyc + rad * math.sin(ang)))
                centerline.append(arc_end)
                centerline.append(pad_b_xy)
                arc_line = LineString(centerline)
                arc_obstacles = _layer_engine_obstacles(
                    model,
                    data,
                    req,
                    start_layer,
                    end_layer,
                    start_layer,
                    pad_a_xy,
                    pad_b_xy,
                    cancel=cancel,
                    # Cocircular chain = one continuous track; same-net
                    # pads (mid-chain pads included) are its connection
                    # targets, not obstacles.  Foreign net copper still
                    # blocks via model.obstacles above.
                    include_same_net_pads=False,
                )
                margin = clearance + width / 2.0
                if (board_fence is None or board_fence.covers(arc_line)) and all(
                    float(o.shape.distance(arc_line)) >= margin - 1e-4 for o in arc_obstacles
                ):
                    # Chain sweep is clear: emit the lead-out segments
                    # (only where the pad anchor floats off the circle)
                    # plus the single covering arc.
                    segs = []
                    if not _pt_eq(arc_start, pad_a_xy):
                        segs.append(
                            OutputSegment(
                                x1=pad_a_xy[0],
                                y1=pad_a_xy[1],
                                x2=arc_start[0],
                                y2=arc_start[1],
                                width=width,
                                layer=start_layer,
                                net=req.net,
                            )
                        )
                    if not _pt_eq(arc_end, pad_b_xy):
                        segs.append(
                            OutputSegment(
                                x1=arc_end[0],
                                y1=arc_end[1],
                                x2=pad_b_xy[0],
                                y2=pad_b_xy[1],
                                width=width,
                                layer=start_layer,
                                net=req.net,
                            )
                        )
                    vias = []
                    arcs_out = [
                        OutputArc(
                            start=arc_start,
                            mid=arc_mid,
                            end=arc_end,
                            width=width,
                            layer=start_layer,
                            net=req.net,
                        )
                    ]
                    pushed = []
                    used_chain = list(chain)
                    start_xy = pad_a_xy
                    end_xy = pad_b_xy
                    layers_used = [start_layer]
                    print(
                        f"  [route] cocircular chain: {len(chain_pts)} anchors on "
                        f"r={rad:.3f} circle, span {abs(math.degrees(span)):.1f} deg "
                        "-> single OutputArc"
                    )
                    arc_emitted = True
            if not arc_emitted:
                for li, spec in enumerate(chain_specs):
                    kind = spec.get("kind")
                    if kind == "waypoint":
                        wpt = _anchor_pos(spec, "waypoint")
                        # Keep waypoint joints as clean segment/segment
                        # joins: a per-leg skeleton fillet may not END on
                        # the joint (its arc is built without the next
                        # leg's direction, so a joint-pinned arc would
                        # kink).  The joint itself is rounded afterwards
                        # by the chain tangent fillet (apply_chain_fillets).
                        via_anchors.add(wpt)
                        # Soft anchor: with an explicit tol_mm > 0 the leg
                        # endpoint floats to a DRC-clean spot inside the
                        # tolerance circle around wpt, so the leg's fillet
                        # arcs are no longer pinned onto the joint and the
                        # corner renders rounded.  A blocked circle (or no /
                        # zero tol_mm) falls back to the exact anchor:
                        # the chain is pinned through the waypoint and the
                        # chain tangent fillet rounds the joint in place.
                        end_pt = wpt
                        if "tol_mm" in spec and float(spec["tol_mm"]) > 0.0:
                            wpt_obstacles = _layer_engine_obstacles(
                                model,
                                data,
                                req,
                                start_layer,
                                end_layer,
                                pending_layer,
                                pad_a_xy,
                                pad_b_xy,
                                cancel=cancel,
                            )
                            # Soft-anchor drift is a rounded-corner-mode
                            # feature: it frees the per-leg fillet arcs
                            # from the waypoint joint so the corner can
                            # round.  In the mitered modes the drift has
                            # no benefit and is visibly harmful: the leg
                            # endpoint leaves the exact waypoint (and the
                            # pad axis), and the walkaround bridges the
                            # offset with a sub-width 45° tap-in (a
                            # "spike" z-step) that the post-miter keeps
                            # because its diagonal ≥ width.  Keep the
                            # exact anchor while it is DRC-clean; fall
                            # back to the drift only when the waypoint
                            # itself is blocked (tolerance still honored,
                            # route still succeeds).
                            need_drift = corner_mode in (
                                CornerMode.ROUNDED_45,
                                CornerMode.ROUNDED_90,
                            )
                            if not need_drift:
                                margin = clearance + width / 2.0
                                wpt_pt = Point(wpt)
                                need_drift = not all(
                                    float(o.shape.distance(wpt_pt)) >= margin - 1e-9
                                    for o in wpt_obstacles
                                ) or (board_fence is not None and not board_fence.covers(wpt_pt))
                            if need_drift:
                                soft = _waypoint_soft_end(
                                    wpt,
                                    tol_mm=float(spec["tol_mm"]),
                                    obstacles=wpt_obstacles,
                                    track_width=width,
                                    clearance=clearance,
                                    board_limit=board_fence,
                                )
                                if soft is not None:
                                    end_pt = soft
                        try:
                            run_leg(pending_pos, end_pt, pending_layer, li=li, n_legs=n_legs)
                        except RouteFailure:
                            # Soft stop: record + skip the waypoint, keep going.
                            # A missed soft-corridor waypoint gate is
                            # informational, not a route failure: the geometry
                            # engine owns local detours and the tool enforces
                            # the corridor tube.  (Via gates below are mandatory
                            # layer transitions and are not skipped.)
                            violated_waypoints.append(wpt)
                            if not soft_mode:
                                waypoint_violated = True
                            continue
                        pending_pos = end_pt
                        continue
                    if kind == "via":
                        site_req = _anchor_pos(spec, "via")
                        if spec.get("to_layer") is None:
                            to_layer = _auto_via_target(base_seq, pending_layer, site_req)
                        else:
                            to_layer = str(spec["to_layer"])
                        _validate_via_transition(pending_layer, to_layer, site_req, req, pcb_layers)
                        try:
                            site = _pick_explicit_via_site(
                                pcb_path=req.pcb_path,
                                requested=site_req,
                                from_layer=pending_layer,
                                to_layer=to_layer,
                                via_diameter=via_diameter,
                                via_drill=via_drill,
                                clearance=clearance,
                                net=req.net,
                                via_forbidden=via_forbidden,
                                tol_mm=float(spec.get("tol_mm", 1.0)),
                                edge_clearance=edge_clearance,
                                cancel=cancel,
                                data=data,
                            )
                        except RouteFailure as exc:
                            # No DRC-clean site: render the blocking copper
                            # around the request into the failure message.
                            msg = str(exc)
                            raise RouteFailure(
                                msg,
                                last_path=exc.last_path,
                                detail=exc.detail,
                            ) from exc
                        via_anchors.add(site)
                        # A via junction stays a straight-through connection
                        # (KiCad behavior): never rounded by the chain
                        # tangent fillet.
                        fillet_excluded.add(site)
                        via_sites.append({"pos": [site[0], site[1]], "to_layer": to_layer})
                        chain.append(site)
                        run_leg(
                            pending_pos,
                            site,
                            pending_layer,
                            li=li,
                            n_legs=n_legs,
                        )
                        pending_pos = site
                        pending_layer = to_layer
                        continue
                    raise RouteFailure(
                        f"unsupported anchor kind {kind!r}; expected 'waypoint' or 'via'"
                    )
                if pending_layer != end_layer:
                    # A thru-hole terminal pad carries copper on every
                    # layer, so an anchor chain ending on ANY of its
                    # copper layers is a valid terminus -- only an SMD
                    # pad (fixed to one layer) must match ``end_layer``
                    # exactly.
                    if pad_b_layers_override is not None:
                        # Candidate pad pinned by retry: judge the
                        # candidate's own copper layers.
                        pad_b_has_pending = pending_layer in pad_b_layers_override
                    elif req.end_xy is not None:
                        # A virtual endpoint exists only on its declared layer.
                        pad_b_has_pending = pending_layer == end_layer
                    else:
                        pad_b_has_pending = (
                            _find_pad_center(data, req.ref_b, req.pad_b, pending_layer, net=req.net)
                            is not None
                        )
                    if not pad_b_has_pending:
                        raise RouteFailure(
                            f"anchor chain ends on layer {pending_layer!r} but pad "
                            f"{req.ref_b}/{req.pad_b} is on {end_layer!r}; add a via "
                            "anchor that reaches the target layer (allowed via_pairs "
                            f"{list(req.via_pairs)})"
                        )
                run_leg(
                    pending_pos,
                    pad_b_xy,
                    pending_layer,
                    li=len(chain_specs),
                    n_legs=n_legs,
                )
                used_chain = list(chain)
                finalize_legs()
                # G1 chain tangent fillet on the final output: rounds the
                # waypoint joints (and any residual leg corners) with
                # tangent arcs in the rounded corner modes.
                apply_chain_fillets()
        elif start_layer == end_layer:
            engine_obstacles: list[Obstacle] = [
                o for o in model.obstacles if start_layer in o.layers
            ]
            same_net_pads = _same_net_pad_polygons(data, req.net, cancel=cancel)
            end_a_bbox = _endpoint_union_bbox(same_net_pads, req.ref_a, req.pad_a, pad_a_xy)
            end_b_bbox = _endpoint_union_bbox(same_net_pads, req.ref_b, req.pad_b, pad_b_xy)
            for poly, players, _ref, _pname, _center in same_net_pads:
                is_end = _same_net_part_of_endpoint(
                    _ref, _pname, poly, req.ref_a, req.pad_a, end_a_bbox
                ) or _same_net_part_of_endpoint(
                    _ref, _pname, poly, req.ref_b, req.pad_b, end_b_bbox
                )
                if not is_end:
                    is_end = _virtual_endpoint_on_pad(
                        poly, req.start_xy
                    ) or _virtual_endpoint_on_pad(poly, req.end_xy)
                if is_end and start_layer in players:
                    continue  # the route terminates on the endpoint pad
                if start_layer in players:
                    engine_obstacles.append(
                        Obstacle(
                            shape=poly,
                            layers=frozenset({start_layer}),
                            net=req.net,
                            kind="pad",
                            ref=_ref,
                            name=_pname,
                        )
                    )
            # corner_mode fixed at entry: mitered45.
            # Route-net copper (see ``same_net_fixed``): same-net to the
            # route (the audit waives the route line against it) but hard
            # copper for every shoved foreign track.
            same_net_layer_fixed = [o for o in same_net_fixed if start_layer in o.layers]
            try:
                eng = route_engine(
                    pad_a_xy,
                    pad_b_xy,
                    engine_obstacles,
                    track_width=width,
                    clearance=clearance,
                    corner_mode=corner_mode,
                    max_shove_depth=shove_depth,
                    extra_fixed=same_net_layer_fixed,
                    net=req.net,
                    board_outline=engine_board_outline,
                    edge_clearance=edge_clearance,
                    edge_pad_zones=pad_zone_polys,
                    cancel=cancel,
                )
            except PnsFailure as exc:
                # Dump the failure PROCESS so the blockage can be
                # inspected — one viz stage per walkaround iteration /
                # shove hit / promote round (``fail-pns-000`` through
                # ``fail-pns-NNN``), plus the final state.  ``last_path``
                # carries the walkaround/shove line as it stood at
                # failure — a real polyline, not an empty placeholder —
                # and ``shoved_pairs`` the tracks already displaced.  A
                # study of the failure reads the frames in order: how
                # the path crept, which track stopped the shove, and
                # which of its endpoints were pinned by pads.
                fail_frames = list(exc.frames or [])
                if fail_frames:
                    for fi, fr in enumerate(fail_frames):
                        _dump_viz(
                            f"fail-pns-{fi:03d}",
                            fr.get("path") or [],
                            _pad_viz,
                            # The engine's ACTUAL walk set at this frame
                            # (movable tracks excluded after promote
                            # rounds), not the static board model — so a
                            # hit renders against the obstacles the
                            # engine consulted.
                            fr.get("obstacles") or buffered,
                            route_bbox,
                            pinned=fr.get("pinned"),
                            note=fr.get("note"),
                            hit=fr.get("hit"),
                        )
                _dump_viz(
                    "fail-pns-final",
                    exc.last_path or [],
                    _pad_viz,
                    fail_frames[-1].get("obstacles") or buffered if fail_frames else buffered,
                    route_bbox,
                    shoved=[
                        {"net": orig.net, "from": orig.points, "to": disp.points}
                        for orig, disp in exc.shoved_pairs
                    ]
                    if exc.shoved_pairs
                    else None,
                )
                raise RouteFailure(
                    f"No obstacle-avoiding path from {req.ref_a}/{req.pad_a} to "
                    f"{req.ref_b}/{req.pad_b} at {width}mm track width on layer "
                    f"{start_layer}: {exc}",
                    last_path=exc.last_path,
                    detail=_pns_failure_detail(exc),
                ) from exc
            print(
                f"  [route] PNS: {len(eng.path)} pts"
                f"  shoved={len(eng.shoved_tracks)}  arcs={len(eng.arcs)}"
            )
            pushed: list[TrackObstacle] = eng.shoved_tracks
            moved_pairs.extend(eng.moved_pairs)

            if eng.trace is not None:
                # Embargo-free skeleton: emit anchor points and arcs straight
                # from the trace (KiCad emits the skeleton for a clear route).
                best_path_pts = eng.trace.points
            else:
                best_path_pts = eng.path

            _dump_viz(
                "0-pns",
                best_path_pts,
                _pad_viz,
                buffered,
                route_bbox,
                shoved=[
                    {"net": orig.net, "from": orig.points, "to": disp.points}
                    for orig, disp in eng.moved_pairs
                ],
            )

            # ---- Replace scheme inside rectangular pads with an
            #      axis-aligned wire (fence -> centre) ----
            if pad_a_size is not None:
                n_before = len(best_path_pts)
                best_path_pts = _replace_pad_path(
                    best_path_pts, pad_a_xy, pad_a_size, from_center=True, rot=pad_a_rot
                )
                _log_path("pad_a-replace", best_path_pts, n_before)
            if pad_b_size is not None:
                n_before = len(best_path_pts)
                best_path_pts = _replace_pad_path(
                    best_path_pts, pad_b_xy, pad_b_size, from_center=False, rot=pad_b_rot
                )
                _log_path("pad_b-replace", best_path_pts, n_before)
            _dump_viz("1-pad-replace", best_path_pts, _pad_viz, buffered, route_bbox)

            # ---- Align path endpoints with exact pad centres ----
            best_path_pts = _align_path_endpoints(
                best_path_pts,
                pad_a_xy,
                pad_b_xy,
                buffered,
                route_bbox,
                grid_res,
                pad_a_size=pad_a_size,
                pad_b_size=pad_b_size,
                fence_polygon=board_fence,
            )
            _log_path("align-endpoints", best_path_pts)
            _dump_viz("6-align-endpoints", best_path_pts, _pad_viz, buffered, route_bbox)

            # The alignment step can snap the endpoint into a sub-width
            # tap-in (a leg shorter than the track width) — merge such
            # stubs away before the final audit.
            best_path_pts = _drop_subwidth_points(
                best_path_pts,
                width,
                clearance,
                engine_obstacles,
                req.net,
            )
            _dump_viz("7-no-subwidth", best_path_pts, _pad_viz, buffered, route_bbox)

            # No adjustment escapes DRC: re-audit the final polyline
            # after pad replacement + alignment (the engine audit ran on
            # ``eng.path`` before these steps).
            _final_path_drc(
                best_path_pts,
                width,
                clearance,
                req.net,
                engine_obstacles,
                same_net_layer_fixed,
                moved_pairs,
                eng.orig_obstacle_ids,
                req,
                start_layer,
                _pad_viz,
                buffered,
                route_bbox,
                cancel=cancel,
            )

            path_nodes = path_to_nodes(best_path_pts, start_layer)
            segs, vias = postprocess_path(
                path_nodes,
                width=width,
                net=req.net,
                max_miter_mm=1.0,
                _obstacles=buffered,
                _pad_rects=_pad_rects or None,
                cancel=cancel,
            )
            segs = [s for s in segs if abs(s.x1 - s.x2) > 1e-6 or abs(s.y1 - s.y2) > 1e-6]

            # Rounded skeleton arcs -> OutputArc nodes.  Valid only when
            # walkaround/shove/pad-cleanup left the original skeleton anchors
            # in place.  When arcs are emitted, skip mitering on the legs
            # they join (postprocess miter would cut into the arc end).
            arcs_out: list[OutputArc] = []
            emit_arcs = (
                eng.trace is not None
                and len(best_path_pts) == len(eng.trace.points)
                and all(_pt_eq(p, q) for p, q in zip(best_path_pts, eng.trace.points))
            )
            if emit_arcs:
                if any(a is not None for a in eng.trace.arcs):
                    # Skeleton with arcs: emit straight legs + arcs directly,
                    # no mitering (the rounded corner already smooths the join).
                    segs = []
                    pts = eng.trace.points
                    for i in range(len(pts) - 1):
                        arc_i = eng.trace.arcs[i] if i < len(eng.trace.arcs) else None
                        if arc_i is not None:
                            arcs_out.append(
                                OutputArc(
                                    start=arc_i.start,
                                    mid=arc_i.mid,
                                    end=arc_i.end,
                                    width=width,
                                    layer=start_layer,
                                    net=req.net,
                                )
                            )
                        else:
                            x1, y1 = pts[i]
                            x2, y2 = pts[i + 1]
                            if abs(x1 - x2) > 1e-6 or abs(y1 - y2) > 1e-6:
                                segs.append(
                                    OutputSegment(
                                        x1=x1,
                                        y1=y1,
                                        x2=x2,
                                        y2=y2,
                                        width=width,
                                        layer=start_layer,
                                        net=req.net,
                                    )
                                )
                else:
                    # Mitered skeleton (no arcs): keep the mitered postprocess
                    # output; nothing further to emit.
                    pass

            _log_output_segments("final", segs)
            _dump_viz_segments("7-final", segs, _pad_viz, buffered, route_bbox)

            start_xy = (path_nodes[0].x, path_nodes[0].y)
            end_xy = (path_nodes[-1].x, path_nodes[-1].y)
            layers_used = _layers_used(path_nodes)
        else:
            # -- Multi-layer: per-leg walkaround + shove, vias on the
            #    direct pad-to-pad line ---------------------------------
            layer_seq = _resolve_layer_sequence(start_layer, end_layer, req.via_pairs)
            n_trans = len(layer_seq) - 1
            via_forbidden = [
                poly
                for poly, _pl, _rf, _pn, _ctr in _same_net_pad_polygons(
                    data, req.net, cancel=cancel
                )
            ]
            via_positions = _pick_via_positions(
                pcb_path=req.pcb_path,
                layer_seq=layer_seq,
                start=pad_a_xy,
                end=pad_b_xy,
                via_forbidden=via_forbidden,
                via_diameter=via_diameter,
                via_drill=via_drill,
                clearance=clearance,
                edge_clearance=edge_clearance,
                net=req.net,
                cancel=cancel,
                data=data,
            )
            anchors = [pad_a_xy, *via_positions, pad_b_xy]
            via_anchors = set(anchors[1:-1])
            for li in range(n_trans + 1):
                run_leg(anchors[li], anchors[li + 1], layer_seq[li], li=li, n_legs=n_trans + 1)
            finalize_legs()

    # Verify every emitted segment stays inside the board (Edge.Cuts).
    # We use a board polygon that is shrunk by width/2 on each side so the
    # track's copper edge is what we check against, not its centerline.
    #
    # Edge.Cuts is a workflow artifact: the user may legitimately be
    # routing before the board outline is drawn, so a missing board is
    # a warning, not a failure. A *present* board with segments that
    # cross it, on the other hand, is a router bug we must surface.
    if model.board_bbox is None:
        logger.warning(
            "No Edge.Cuts items in %s; skipping board-bounds check. "
            "Add an Edge.Cuts outline to verify segments stay within the board.",
            req.pcb_path,
        )
    else:
        _check_segments_in_board(
            segs,
            model.board_bbox,
            pad_zones=pad_zones or None,
            edge_clearance=edge_clearance,
            board_outline=model.board_shape or model.board_outline,
            openings=openings_raw or None,
            arcs=arcs_out or None,
        )
        if vias:
            _check_vias_in_board(
                vias,
                model.board_bbox,
                edge_clearance=edge_clearance,
                board_outline=model.board_shape or model.board_outline,
                openings=openings_raw or None,
            )

    # Best-effort single-route render (VLM feedback): recompose the
    # final polyline from the emitted geometry and render it on the
    # board.  Failure to render must never mask the route result.
    route_png = _render_route_png(
        req.pcb_path, pts=_route_polyline(segs, arcs_out), anchors=used_chain
    )

    # A foreign track shoved by two legs (all PNS legs shove against the
    # same model snapshot) has one authoritative displacement: the LAST.
    # Earlier displaced polylines must never reach the file — the write
    # path deletes the original segment once and would otherwise append
    # both forks, doubling/disconnecting the physical track.
    moved_pairs = _collapse_moved_pairs(moved_pairs)
    pushed = [disp for _orig, disp in moved_pairs]

    return RouteResult(
        segments=segs,
        vias=vias,
        arcs=arcs_out,
        shoved_tracks=pushed,
        corner_mode="mitered45",
        algorithm=req.algorithm,
        start=start_xy,
        end=end_xy,
        layers_used=layers_used,
        waypoint_violated=waypoint_violated,
        violated_waypoints=violated_waypoints,
        via_sites=via_sites,
        strategy="shove",
        route_png=route_png,
        moved_pairs=moved_pairs,
        edge_clearance=edge_clearance,
    )


def _collapse_moved_pairs(
    moved_pairs: Sequence[tuple[TrackObstacle, TrackObstacle]],
) -> list[tuple[TrackObstacle, TrackObstacle]]:
    """Collapse repeated shoves of the same original track to the last.

    Multi-leg PNS routes run every leg against one board snapshot, so a
    track displaced by an early leg can be re-displaced by a later leg
    starting from its ORIGINAL position.  Each original therefore appears
    in ``moved_pairs`` once per leg that hit it; only its LAST
    displacement is authoritative.  The write path deletes the original
    file segment once and would otherwise append every displaced
    polyline — a forked, disconnected track.
    """
    last: dict[tuple, tuple[TrackObstacle, TrackObstacle]] = {}
    for orig, disp in moved_pairs:
        key = (orig.start, orig.end, orig.width, orig.layer, orig.net)
        last[key] = (orig, disp)
    return list(last.values())


def connect_with_via(
    seg_a: OutputSegment,
    seg_b: OutputSegment,
    net: str,
    diameter: float,
    drill: float,
    layer_a: str,
    layer_b: str,
) -> OutputVia:
    """Helper to build a through-via connecting two segments on different layers.

    The via is placed at the (x, y) of seg_a end. Both segments are
    expected to end at the same point.
    """
    return OutputVia(
        x=seg_a.x2,
        y=seg_a.y2,
        diameter=diameter,
        drill=drill,
        layers=(layer_a, layer_b),
        net=net,
    )


# ---------------------------------------------------------------------------
# Debug logging
# ---------------------------------------------------------------------------


def _seg_angle(x1: float, y1: float, x2: float, y2: float) -> float:
    """Segment angle in degrees, screen geometry (0=right, 90=down).

    Debug-log only; this is the raw atan2 angle in Y-down screen
    coordinates, NOT the KiCad CCW file-angle convention (90=up).
    """
    return math.degrees(math.atan2(y2 - y1, x2 - x1)) % 360


def _pt_eq(a: tuple[float, float], b: tuple[float, float], tol: float = 1e-6) -> bool:
    """Point comparison within tolerance."""
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def _drop_subwidth_points(
    pts: list[tuple[float, float]],
    width: float,
    clearance: float,
    obstacles: Sequence[Obstacle],
    net: str | None,
) -> list[tuple[float, float]]:
    """Merge endpoint tap-in stubs shorter than the track width.

    The planner (A* endpoint alignment, PNS pad alignment) can emit a
    tap-in leg of length <= ``width`` (a "sub-width" segment) when it
    pulls the endpoint toward a pad centre.  Such a segment is a
    degenerate stub: it prints poorly and would be classified as a
    *fixed* (non-shovable) obstacle by a later shove pass.

    Only the FIRST and LAST legs are candidates — a middle leg that
    happens to be short is usually a walkaround sampling point hugging
    an obstacle hull, and must not be merged away (the merged line
    would cut into the obstacle's clearance).  A candidate merge is
    applied only when the merged leg keeps ``clearance`` from every
    obstacle itself; otherwise the original stub is kept — it is the
    geometry the engine deliberately produced to stay clear, and a
    DRC-clean short leg beats a merged one that the final audit would
    reject.  The caller re-audits the final polyline regardless (no
    adjustment escapes it).
    """
    if len(pts) < 3:
        return list(pts)
    out = list(pts)

    def _merge_clear(a: tuple[float, float], b: tuple[float, float]) -> bool:
        from shapely.geometry import LineString
        from shapely.strtree import STRtree

        hulls = [o.shape for o in obstacles if o.shape is not None and not o.shape.is_empty]
        if not hulls:
            return True
        copper = LineString([a, b]).buffer(width / 2.0, cap_style="round", quad_segs=512)
        tree = STRtree(hulls)
        for gi in tree.query(copper.buffer(clearance)):
            other = hulls[gi]
            other_net = obstacles[gi].net
            if net is not None and other_net is not None and net == other_net:
                continue  # same net: no DRC gap required
            if copper.distance(other) < clearance - 1e-9:
                return False
        return True

    # Head: merge away leading stubs while the merged leg stays clear.
    while len(out) >= 3:
        a = out[0]
        b = out[2]
        if math.hypot(out[1][0] - a[0], out[1][1] - a[1]) > width:
            break
        if not _merge_clear(a, b):
            break
        del out[1]

    # Tail: merge away trailing stubs while the merged leg stays clear.
    while len(out) >= 3:
        a = out[-3]
        b = out[-1]
        if math.hypot(out[-2][0] - b[0], out[-2][1] - b[1]) > width:
            break
        if not _merge_clear(a, b):
            break
        del out[-2]

    return out


def _log_path(label: str, pts: list[tuple[float, float]], prev_n: int | None = None) -> None:
    """Log a polyline step: point count, endpoints, segment breakdown."""
    n = len(pts)
    delta = f" (was {prev_n})" if prev_n is not None else ""
    if n < 2:
        print(f"  [{label}] {n} pts{delta}")
        return
    segs = []
    for i in range(n - 1):
        x1, y1, x2, y2 = pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]
        ang = _seg_angle(x1, y1, x2, y2)
        # Classify
        if abs(x1 - x2) < 1e-6:
            kind = "vert"
        elif abs(y1 - y2) < 1e-6:
            kind = "horiz"
        elif abs(abs(x2 - x1) - abs(y2 - y1)) < 1e-6:
            kind = "45diag"
        else:
            kind = f"{ang:.0f}deg"
        segs.append(f"({x1:.3f},{y1:.3f})->({x2:.3f},{y2:.3f}){kind}")
    print(f"  [{label}] {n} pts{delta}: {segs[0]}{'  ...  ' + segs[-1] if len(segs) > 1 else ''}")
    if len(segs) <= 6:
        for s in segs:
            print(f"           {s}")


def _log_output_segments(label: str, segs: list) -> None:
    """Log final OutputSegments with angles."""
    for i, s in enumerate(segs):
        ang = _seg_angle(s.x1, s.y1, s.x2, s.y2)
        kind = (
            "horiz"
            if abs(s.y1 - s.y2) < 1e-6
            else "vert"
            if abs(s.x1 - s.x2) < 1e-6
            else "diag"
            if abs(abs(s.x2 - s.x1) - abs(s.y2 - s.y1)) < 1e-6
            else f"{ang:.0f}deg"
        )
        print(f"  [{label}] seg{i}: ({s.x1:.3f},{s.y1:.3f})->({s.x2:.3f},{s.y2:.3f}) {kind}")


# ---------------------------------------------------------------------------
# Visualization dump
# ---------------------------------------------------------------------------

import os as _os
import time as _time


def _viz_dir() -> str:
    """Return the PCB viz dump directory under the kcaa data dir kcaa_viz/pcb_viz."""
    from kcaa.utils.config import config

    return _os.path.join(config.get_kcaa_data_dir(), "kcaa_viz", "pcb_viz")


def _dump_viz(
    stage: str,
    pts: list[tuple[float, float]],
    pad_viz: list[tuple[str, tuple[float, float, float, float]]],
    obstacles: list,
    route_bbox: tuple[float, float, float, float],
    *,
    shoved: list[dict] | None = None,
    pinned: list[dict] | None = None,
    note: str | None = None,
    hit: dict | None = None,
) -> None:
    """Dump path, pad rects, and obstacles to a JSON file for rendering.

    ``shoved`` optionally carries the PNS shove displacements as a list
    of ``{"net": str, "from": [[x, y], ...], "to": [[x, y], ...]}`` —
    each moved track's original and final polyline.  ``render_viz.py``
    draws those in a distinct color next to the route's current line.

    ``pinned`` optionally carries the endpoints of the hit track that
    sit inside fixed pads — ``[{"x", "y", "pad"}]`` — so the renderer
    can mark the locked points (the reason the shove could not move the
    track) on the failure frames.

    ``note`` optionally carries the frame's stage note (e.g. which
    segments were promoted in a promote round); ``hit`` carries the
    shove hit obstacle's description.  Both are written verbatim for
    the renderer/forensics.

    Only writes when ``config.viz_dump_enabled`` is ``True`` (set via
    ``KCAA_DUMP_ROUTE_PIPELINE=1`` in ``.env``).
    """
    from kcaa.utils.config import config

    if not config.viz_dump_enabled:
        return
    d = _viz_dir()
    _os.makedirs(d, exist_ok=True)
    ts = _time.strftime("%H%M%S")
    fname = _os.path.join(d, f"{ts}_{stage}.json")
    data = {
        "stage": stage,
        "path": [(x, y) for x, y in pts],
        "pads": [(name, list(aabb)) for name, aabb in pad_viz],
        "obstacles": [
            (list(o.shape.exterior.coords), o.kind, o.ref or "")
            for o in obstacles[:500]  # cap to avoid huge files
        ],
        "route_bbox": list(route_bbox),
    }
    if note:
        data["note"] = note
    if hit:
        data["hit"] = hit
    if shoved:
        data["shoved"] = [
            {
                "net": d.get("net", ""),
                "from": [(x, y) for x, y in d["from"]],
                "to": [(x, y) for x, y in d["to"]],
            }
            for d in shoved
        ]
    with open(fname, "w", encoding="utf-8") as f:
        json.dump(data, f)
    print(f"  [viz] dumped {fname}")


def _dump_viz_segments(
    stage: str,
    segs: list,
    pad_viz: list[tuple[str, tuple[float, float, float, float]]],
    obstacles: list,
    route_bbox: tuple[float, float, float, float],
) -> None:
    """Dump OutputSegments as a path for rendering.

    Only writes when ``config.viz_dump_enabled`` is ``True`` (set via
    ``KCAA_DUMP_ROUTE_PIPELINE=1`` in ``.env``).
    """
    from kcaa.utils.config import config

    if not config.viz_dump_enabled:
        return
    d = _viz_dir()
    _os.makedirs(d, exist_ok=True)
    ts = _time.strftime("%H%M%S")
    fname = _os.path.join(d, f"{ts}_{stage}.json")
    pts: list[tuple[float, float]] = []
    for s in segs:
        pts.append((s.x1, s.y1))
        pts.append((s.x2, s.y2))
    # deduplicate consecutive dups
    dedup = []
    for p in pts:
        if not dedup or abs(p[0] - dedup[-1][0]) > 1e-6 or abs(p[1] - dedup[-1][1]) > 1e-6:
            dedup.append(p)
    data = {
        "stage": stage,
        "path": dedup,
        "pads": [(name, list(aabb)) for name, aabb in pad_viz],
        "obstacles": [
            (list(o.shape.exterior.coords), o.kind, o.ref or "") for o in obstacles[:500]
        ],
        "route_bbox": list(route_bbox),
    }
    with open(fname, "w", encoding="utf-8") as f:
        json.dump(data, f)
    print(f"  [viz] dumped {fname}")


# ---------------------------------------------------------------------------
# Pad area clearing (for multi-layer A* start/end cells)
# ---------------------------------------------------------------------------


def _subtract_pad_aabb(
    obstacles: list[Obstacle],
    pad_center: tuple[float, float],
    pad_size: tuple[float, float],
) -> list[Obstacle]:
    """Subtract a pad's AABB from each obstacle, returning only non-empty results.

    Called before multi-layer A* to unblock the grid cells at the start
    and end pad centres (existing copper from other nets may occupy the pad
    area on the same layer).
    """
    pad_rect = _shapely_box(
        pad_center[0] - pad_size[0] / 2.0,
        pad_center[1] - pad_size[1] / 2.0,
        pad_center[0] + pad_size[0] / 2.0,
        pad_center[1] + pad_size[1] / 2.0,
    )
    out: list[Obstacle] = []
    for o in obstacles:
        diff = o.shape.difference(pad_rect)
        if not diff.is_empty:
            out.append(
                Obstacle(
                    shape=diff,
                    layers=o.layers,
                    net=o.net,
                    kind=o.kind,
                    ref=o.ref,
                    name=o.name,
                )
            )
    return out


# ---------------------------------------------------------------------------
# Obstacle buffering
# ---------------------------------------------------------------------------


def _inflate_obstacles(
    obstacles: list[Obstacle], delta: float, *, cancel: CancelToken | None = None
) -> list[Obstacle]:
    """Grow each obstacle's polygon by ``delta`` (negative shrinks it).

    Returns new Obstacle instances (shapely Polygon buffers are immutable).
    Tracks and vias are widened/shrunk by half the track width and clearance;
    footprints and keepouts are inflated by clearance alone (the track width
    is already implicit in their AABB extent, but clearance is not).
    """
    if delta == 0:
        return list(obstacles)
    out: list[Obstacle] = []
    for i, o in enumerate(obstacles):
        if i % 64 == 0:
            check_cancel(cancel, "world-model")
        new_shape = o.shape.buffer(delta)
        if new_shape.is_empty:
            continue
        out.append(
            Obstacle(
                shape=new_shape,
                layers=o.layers,
                net=o.net,
                kind=o.kind,
                ref=o.ref,
                name=o.name,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Postprocess pipeline (shared by single-layer and multi-layer)
# ---------------------------------------------------------------------------


def _postprocess_layer_segment(
    pts: list[tuple[float, float]],
    obstacles: list,
    route_bbox: tuple[float, float, float, float],
    grid_res: float,
    stage_prefix: str,
    pad_viz: list[tuple[str, tuple[float, float, float, float]]],
    *,
    fence_polygon: Polygon | None = None,
    cancel: CancelToken | None = None,
) -> list[tuple[float, float]]:
    """Run simplify -> shortcut -> snap45 on a single layer's path.

    Each step dumps a viz file with ``stage_prefix`` prepended, so
    multi-layer dumps carry the layer name (e.g. ``layer-F.Cu-2-simplify``)
    while single-layer dumps use empty prefix (``2-simplify``).

    Called identically by single-layer and multi-layer branches.
    """
    pts = simplify_path(pts)
    _log_path(f"{stage_prefix}simplify", pts)
    _dump_viz(f"{stage_prefix}2-simplify", pts, pad_viz, obstacles, route_bbox)

    pts = shortcut_path(
        pts,
        obstacles,
        route_bbox,
        resolution=grid_res,
        fence_polygon=fence_polygon,
        cancel=cancel,
    )
    _log_path(f"{stage_prefix}shortcut", pts)
    _dump_viz(f"{stage_prefix}3-shortcut", pts, pad_viz, obstacles, route_bbox)
    pts = snap_to_45_path_safe(
        pts,
        obstacles,
        route_bbox,
        resolution=grid_res,
        fence_polygon=fence_polygon,
        cancel=cancel,
    )
    _log_path(f"{stage_prefix}snap45", pts)
    _dump_viz(f"{stage_prefix}4-snap45", pts, pad_viz, obstacles, route_bbox)

    # Re-simplify: snap45 may create new collinear points.
    pts = simplify_path(pts)
    _log_path(f"{stage_prefix}resimplify", pts)
    _dump_viz(f"{stage_prefix}5-resimplify", pts, pad_viz, obstacles, route_bbox)

    return pts


def _align_single_endpoint(
    path: list[tuple[float, float]],
    pad_center: tuple[float, float],
    obstacles: list | None,
    bbox: tuple[float, float, float, float],
    resolution: float,
    pad_size: tuple[float, float],
    from_center: bool,
    *,
    fence_polygon: Polygon | None = None,
) -> list[tuple[float, float]]:
    """Align one endpoint to a pad centre via X->Y iterative translation.

    ``from_center=True`` aligns the start of *path*; ``False`` aligns
    the end.  See :func:`_align_path_endpoints` for the detailed algorithm.
    """
    if len(path) < 2:
        return path

    def _fits(candidate: list[tuple[float, float]]) -> bool:
        if fence_polygon is None or fence_polygon.is_empty or len(candidate) < 2:
            return True
        return fence_polygon.covers(LineString(candidate))

    original = list(path)
    pcx, pcy = pad_center
    if from_center:
        # -- Start pad -----------------------------------------------
        dx = pcx - path[0][0]
        if abs(dx) > 1e-9:
            orig = list(path)
            k = 0
            while k < len(path) and abs(orig[k][0] - orig[0][0]) < 1e-9:
                path[k] = (path[k][0] + dx, path[k][1])
                k += 1
            while k < len(path):
                if abs(orig[k][1] - orig[k - 1][1]) < 1e-9:
                    break
                path[k] = (path[k][0] + dx, path[k][1])
                k += 1

        dy = pcy - path[0][1]
        if abs(dy) > 1e-9:
            orig = list(path)
            k = 0
            while k < len(path) and abs(orig[k][1] - orig[0][1]) < 1e-9:
                path[k] = (path[k][0], path[k][1] + dy)
                k += 1
            while k < len(path):
                if abs(orig[k][0] - orig[k - 1][0]) < 1e-9:
                    break
                path[k] = (path[k][0], path[k][1] + dy)
                k += 1
    else:
        # -- End pad -------------------------------------------------
        dx = pcx - path[-1][0]
        if abs(dx) > 1e-9:
            orig = list(path)
            k = len(path) - 1
            while k >= 0 and abs(orig[k][0] - orig[-1][0]) < 1e-9:
                path[k] = (path[k][0] + dx, path[k][1])
                k -= 1
            while k >= 0:
                if abs(orig[k + 1][1] - orig[k][1]) < 1e-9:
                    break
                path[k] = (path[k][0] + dx, path[k][1])
                k -= 1

        dy = pcy - path[-1][1]
        if abs(dy) > 1e-9:
            orig = list(path)
            k = len(path) - 1
            while k >= 0 and abs(orig[k][1] - orig[-1][1]) < 1e-9:
                path[k] = (path[k][0], path[k][1] + dy)
                k -= 1
            while k >= 0:
                if abs(orig[k + 1][0] - orig[k][0]) < 1e-9:
                    break
                path[k] = (path[k][0], path[k][1] + dy)
                k -= 1

    if not _fits(path):
        # Alignment can translate the first corner toward a near-edge pad
        # and drop the route outside the fence.  Prefer pinning only the
        # endpoint (the grid cell centre stays put) and fall back to the
        # pre-alignment path when even that leaves the fence.
        if from_center:
            pinned = [(pcx, pcy), *original[1:]]
        else:
            pinned = [*original[:-1], (pcx, pcy)]
        return pinned if _fits(pinned) else original
    return path


def _align_path_endpoints(
    path: list[tuple[float, float]],
    start_center: tuple[float, float],
    end_center: tuple[float, float],
    obstacles: list,
    bbox: tuple[float, float, float, float],
    resolution: float,
    pad_a_size: tuple[float, float] | None = None,
    pad_b_size: tuple[float, float] | None = None,
    *,
    fence_polygon: Polygon | None = None,
) -> list[tuple[float, float]]:
    """Align both endpoints to pad centres via X->Y translation.

    See :func:`_align_single_endpoint` for the per-endpoint algorithm.
    """
    if len(path) < 2:
        return path
    path = _align_single_endpoint(
        path,
        start_center,
        obstacles,
        bbox,
        resolution,
        pad_a_size or (1.0, 1.0),
        from_center=True,
        fence_polygon=fence_polygon,
    )
    path = _align_single_endpoint(
        path,
        end_center,
        obstacles,
        bbox,
        resolution,
        pad_b_size or (1.0, 1.0),
        from_center=False,
        fence_polygon=fence_polygon,
    )
    return path


def _final_path_drc(
    pts: list[tuple[float, float]],
    width: float,
    clearance: float,
    net: str | None,
    obstacles: Sequence[Obstacle],
    extra_fixed: Sequence[Obstacle],
    moved_pairs: Sequence[tuple[TrackObstacle, TrackObstacle]],
    orig_obstacle_ids: set[int],
    req: RouteRequest,
    layer: str,
    pad_viz: list,
    buffered: list,
    route_bbox: tuple[float, float, float, float],
    *,
    cancel: CancelToken | None = None,
) -> None:
    """Audit the FINAL polyline — after every post-engine adjustment —
    against the world model.

    The engine audits its own output, but the ``_replace_pad_path`` /
    ``_align_*`` steps run afterwards and are exempt from it; their
    endpoint segments are exactly what can be pushed onto a neighbouring
    pad (e.g. a dense connector's pad).  Re-running the audit here closes
    that gap: adjusted geometry that violates DRC fails the route instead
    of being written to the board.  No adjustment escapes a final check.
    """
    try:
        _audit_final_copper(
            out_path=pts,
            width=width,
            net=net,
            obstacles=obstacles,
            extra_fixed=extra_fixed,
            moved_pairs=moved_pairs,
            orig_obstacle_ids=orig_obstacle_ids,
            clearance=clearance,
            terminal_pads=((req.ref_a, req.pad_a), (req.ref_b, req.pad_b)),
            cancel=cancel,
        )
    except PnsFailure as exc:
        _dump_viz("fail-final-drc", pts, pad_viz, buffered, route_bbox)
        raise RouteFailure(
            f"Final DRC check failed for {req.ref_a}/{req.pad_a} -> "
            f"{req.ref_b}/{req.pad_b} on {layer}: {exc}",
            last_path=list(pts),
            detail={"stage": "final-drc", "layer": layer},
        ) from exc


def _replace_pad_path(
    path: list[tuple[float, float]],
    center: tuple[float, float],
    size: tuple[float, float],
    from_center: bool,
    rot: float = 0.0,
) -> list[tuple[float, float]]:
    """Drop the A* path inside a rectangular pad and replace it with a
    single exit wire.  Direction (horizontal vs vertical) is determined
    by which edge of the pad's world AABB the first outside point is on,
    EXCEPT that ``rot`` (the pad's own absolute board-space rotation,
    KiCad 10 convention) rotates the exit geometry: for pads that are
    axis-aligned in world space (rotation effectively 0/90/180/270) the
    wire stays the legacy axis-aligned pair; for pads rotated at
    arbitrary angles the wire's fence is the intersection of the outward
    direction with the ROTATED pad rect (the real copper edge), so the
    track stays on copper until the actual boundary."""

    w, h = size
    cx, cy = center
    hw, hh = w / 2.0, h / 2.0
    minx, maxx = cx - hw, cx + hw
    miny, maxy = cy - hh, cy + hh

    if from_center:
        for k in range(1, len(path)):
            if not _inside_rect(path[k], center, hw, hh):
                fx, fy = path[k - 1]
                ox, oy = path[k]
                keep = _build_pad_wire(cx, cy, fx, fy, ox, oy, minx, maxx, miny, maxy, rot)
                # keep = [projection, fence].  The caller keeps the pad
                # centre: the wire must start exactly at the centre, so a
                # subsequent endpoint alignment has no X/Y translation to
                # do.  Without this the whole leading leg gets translated
                # and can be pushed onto copper the engine already shoved
                # around (see _build_pad_wire docstring).
                wire = [(cx, cy)]
                if not _pt_eq(keep[0], center):
                    wire.append(keep[0])
                wire.append(keep[1])
                return wire + path[k:]
        return path
    else:
        for k in range(len(path) - 2, -1, -1):
            if not _inside_rect(path[k], center, hw, hh):
                fx, fy = path[k + 1]
                ox, oy = path[k]
                # Same (center, fence) order -- reverse so path reads [fence, projection].
                keep = _build_pad_wire(cx, cy, fx, fy, ox, oy, minx, maxx, miny, maxy, rot)
                # Symmetric: pad wire must end exactly at the pad centre.
                wire = keep[::-1]
                if not _pt_eq(wire[-1], center):
                    wire.append((cx, cy))
                return path[: k + 1] + wire
        return path


def _inside_rect(
    pt: tuple[float, float],
    center: tuple[float, float],
    hw: float,
    hh: float,
) -> bool:
    cx, cy = center
    return cx - hw <= pt[0] <= cx + hw and cy - hh <= pt[1] <= cy + hh


def _build_pad_wire(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    ox: float,
    oy: float,
    minx: float,
    maxx: float,
    miny: float,
    maxy: float,
    rot: float = 0.0,
) -> list[tuple[float, float]]:
    """Return ``[projection, fence]`` for the pad exit wire.

    ``(x1, y1)`` is the pad centre, ``(x2, y2)`` the last point inside
    the pad (first for the entry side), ``(ox, oy)`` the first outside
    point, and the min/max extents bound the pad's world AABB.  ``rot``
    is the pad's own absolute board-space rotation (KiCad 10: an
    absolute angle --- never fp_rot + pad_rot).

    Pads axis-aligned in world space (rotation effectively 0/90/180/270)
    keep the legacy single axis-aligned pair ending on the AABB edge the
    outside point leaves from (byte-identical output).  Pads rotated at
    arbitrary angles get the fence at the intersection of the outward
    ray (centre -> outside point) with the ROTATED pad rect -- the real
    copper edge -- so the wire stays on copper until the boundary
    instead of leaving it at the oversized AABB edge.

    The centre is kept by the caller (``_replace_pad_path``), and the
    whole chain is translated by ``_align_path_endpoints``."""

    # Centre and last-inside point already share an axis: nothing to
    # bend -- keep the direct pair (legacy behaviour).  For a rotated
    # pad this point may sit off the copper, so the ray intersection
    # below is used instead.
    if abs(x1 - x2) < 1e-6 or abs(y1 - y2) < 1e-6:
        if abs(rot % 90.0) < 1e-6:
            return [(x1, y1), (x2, y2)]

    if abs(rot % 90.0) < 1e-6:
        h_exit = ox <= minx or ox >= maxx
        v_exit = oy <= miny or oy >= maxy
        if h_exit and not v_exit:
            horizontal = True
        elif v_exit and not h_exit:
            horizontal = False
        else:
            horizontal = abs(ox - x1) >= abs(oy - y1)

        if horizontal:
            # fence on left/right edge -> horizontal wire at fence_y
            return [(x1, y2), (x2, y2)]
        else:
            # fence on top/bottom edge -> vertical wire at fence_x
            return [(x2, y1), (x2, y2)]

    # Rotated pad: the copper is the pad rect (half-extents hw/hh)
    # rotated by ``rot`` about the centre, inscribed in the world AABB.
    # Work in the pad's local frame (rotate the outward ray by -rot),
    # where the rect is axis-aligned: the ray exits through the first
    # face it meets, at distance t.  The centre is inside the rect and
    # the outside point is outside it, so the ray always meets a face
    # (t is finite).  On an exact corner tie (tx == ty) the exit is
    # taken on the local x face -- deterministic.
    hw, hh = (maxx - minx) / 2.0, (maxy - miny) / 2.0
    rad = math.radians(rot)
    c, s = math.cos(rad), math.sin(rad)
    dx, dy = ox - x1, oy - y1
    ldx, ldy = c * dx - s * dy, s * dx + c * dy
    tx = hw / abs(ldx) if abs(ldx) > 1e-12 else math.inf
    ty = hh / abs(ldy) if abs(ldy) > 1e-12 else math.inf
    t = min(tx, ty)
    lex, ley = t * ldx, t * ldy
    wex, wey = _rotate(lex, ley, rot)
    fence = (x1 + wex, y1 + wey)
    if tx <= ty:
        # Exits through the rect's local left/right face: the projection
        # keeps the local x of the centre (mirrors the axis-aligned
        # horizontal-wire case).
        pwx, pwy = _rotate(0.0, ley, rot)
        projection = (x1 + pwx, y1 + pwy)
    else:
        # Exits through the rect's local top/bottom face.
        pwx, pwy = _rotate(lex, 0.0, rot)
        projection = (x1 + pwx, y1 + pwy)
    return [projection, fence]


# ---------------------------------------------------------------------------
# Board-bounds check
# ---------------------------------------------------------------------------


def _check_segments_in_board(
    segs: list[OutputSegment],
    board_bbox: tuple[float, float, float, float],
    pad_zones: list[tuple[float, float, float, float]] | None = None,
    *,
    edge_clearance: float = 0.0,
    board_outline: Polygon | None = None,
    openings: Sequence[Polygon] | None = None,
    arcs: Sequence[OutputArc] | None = None,
) -> None:
    """Raise :class:`RouteFailure` if track copper leaves the Edge.Cuts board.

    Every emitted segment/arc centerline must stay inside the board shape
    (the true Edge.Cuts outline polygon when available, otherwise the
    Edge.Cuts AABB) *shrunk* by ``width / 2 + edge_clearance``, so the
    track's copper edge keeps the full board-edge clearance.  Outline
    cutouts are subtracted with the same inset.  A boundary-contact
    centerline is allowed; a centerline on the wrong side fails.

    ``pad_zones`` relaxes the fence around the route's endpoint pads:
    footprints mounted on the board edge (edge connectors) legitimately
    straddle the outline, so copper running onto those pads must not be
    rejected.  Each zone is ``(cx, cy, half_w, half_h)`` in world coords
    and is expanded by ``edge_clearance`` and unioned into the allowed
    region (the same exemption routing gates use).

    Args:
        segs: The segments produced by :func:`postprocess`.
        board_bbox: ``(minx, miny, maxx, maxy)`` from
            :func:`kcaa.router.world_model._board_bbox`.
        pad_zones: Optional endpoint-pad rectangles to exempt.
        edge_clearance: Effective board-edge clearance (mm).
        board_outline: Optional Edge.Cuts outer polygon.
        openings: Optional Edge.Cuts cutout polygons.
        arcs: Optional output arcs audited with the same rule.

    Raises:
        RouteFailure: The first segment/arc that would leave the board.
    """
    minx, miny, maxx, maxy = board_bbox
    if minx >= maxx or miny >= maxy:
        raise RouteFailure(
            f"Board bbox is degenerate ({board_bbox}); cannot verify "
            f"segments stay within the board."
        )

    def _edge_failure_detail() -> dict:
        return {
            "failure_kind": "board-edge",
            "constraint": "board_edge",
            "stage": "board-edge-check",
            "edge_clearance": edge_clearance,
            "board_bbox": list(board_bbox),
        }

    def _allowed(width: float) -> Polygon | None:
        inset = width / 2.0 + edge_clearance
        if board_outline is not None and not board_outline.is_empty:
            allowed = board_outline.buffer(-inset)
            if allowed is None or allowed.is_empty:
                return None
        else:
            shrunk_bbox = (minx + inset, miny + inset, maxx - inset, maxy - inset)
            if shrunk_bbox[0] >= shrunk_bbox[2] or shrunk_bbox[1] >= shrunk_bbox[3]:
                raise RouteFailure(
                    f"Track width {width} mm is wider than the board "
                    f"(shrunk bbox {shrunk_bbox} is degenerate)."
                )
            allowed = _shapely_box(*shrunk_bbox)
        if openings:
            cuts = [op.buffer(inset) for op in openings if op is not None and not op.is_empty]
            if cuts:
                allowed = allowed.difference(unary_union(cuts))
        if pad_zones:
            for cx, cy, hw, hh in pad_zones:
                allowed = allowed.union(
                    _shapely_box(
                        cx - hw - edge_clearance,
                        cy - hh - edge_clearance,
                        cx + hw + edge_clearance,
                        cy + hh + edge_clearance,
                    )
                )
        return allowed

    for i, seg in enumerate(segs):
        allowed = _allowed(seg.width)
        if allowed is None:
            raise RouteFailure(
                f"Track width {seg.width} mm with edge clearance "
                f"{edge_clearance} mm is wider than the board (shrunk "
                "outline is empty).",
                last_path=[(seg.x1, seg.y1), (seg.x2, seg.y2)],
                detail=_edge_failure_detail(),
            )
        line = LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])
        if not allowed.covers(line):
            raise RouteFailure(
                f"Segment {i} from ({seg.x1:.3f},{seg.y1:.3f}) to "
                f"({seg.x2:.3f},{seg.y2:.3f}) would extend outside the "
                f"Edge.Cuts boundary (board {board_bbox}, track width "
                f"{seg.width} mm, edge clearance {edge_clearance} mm).",
                last_path=[(seg.x1, seg.y1), (seg.x2, seg.y2)],
                detail=_edge_failure_detail(),
            )

    if arcs:
        for i, arc in enumerate(arcs):
            allowed = _allowed(arc.width)
            if allowed is None:
                raise RouteFailure(
                    f"Arc width {arc.width} mm with edge clearance "
                    f"{edge_clearance} mm is wider than the board (shrunk "
                    "outline is empty).",
                    last_path=[arc.start, arc.mid, arc.end],
                    detail=_edge_failure_detail(),
                )
            line = _arc_to_line(
                arc.start,
                arc.mid,
                arc.end,
                max_sagitta=1e-4,
            )
            if not allowed.covers(line):
                raise RouteFailure(
                    f"Arc {i} from ({arc.start[0]:.3f},{arc.start[1]:.3f}) to "
                    f"({arc.end[0]:.3f},{arc.end[1]:.3f}) would extend outside the "
                    f"Edge.Cuts boundary (board {board_bbox}, track width "
                    f"{arc.width} mm, edge clearance {edge_clearance} mm).",
                    last_path=[arc.start, arc.mid, arc.end],
                    detail=_edge_failure_detail(),
                )


def _check_vias_in_board(
    vias: list[OutputVia],
    board_bbox: tuple[float, float, float, float],
    *,
    edge_clearance: float = 0.0,
    board_outline: Polygon | None = None,
    openings: Sequence[Polygon] | None = None,
) -> None:
    """Raise :class:`RouteFailure` if any via copper leaves the board edge.

    The via pad is a circle of radius ``diameter / 2``; its copper edge
    must keep ``edge_clearance`` from the Edge.Cuts outline (or AABB when
    no outline polygon exists) and from any outline cutout.  Equal-distance
    contact is allowed.
    """
    minx, miny, maxx, maxy = board_bbox
    if minx >= maxx or miny >= maxy:
        raise RouteFailure(
            f"Board bbox is degenerate ({board_bbox}); cannot verify vias stay within the board."
        )
    detail = {
        "failure_kind": "board-edge",
        "constraint": "board_edge",
        "stage": "board-edge-check",
        "edge_clearance": edge_clearance,
        "board_bbox": list(board_bbox),
    }
    for i, via in enumerate(vias):
        radius = via.diameter / 2.0
        inset = radius + edge_clearance
        if board_outline is not None and not board_outline.is_empty:
            allowed = board_outline.buffer(-inset)
            if allowed is not None and not allowed.is_empty and openings:
                cuts = [op.buffer(inset) for op in openings if op is not None and not op.is_empty]
                if cuts:
                    allowed = allowed.difference(unary_union(cuts))
            inside = (
                allowed is not None and not allowed.is_empty and allowed.covers(Point(via.x, via.y))
            )
        else:
            shrunk_bbox = (minx + inset, miny + inset, maxx - inset, maxy - inset)
            if shrunk_bbox[0] >= shrunk_bbox[2] or shrunk_bbox[1] >= shrunk_bbox[3]:
                raise RouteFailure(
                    f"Via diameter {via.diameter} mm with edge clearance "
                    f"{edge_clearance} mm is wider than the board "
                    f"(shrunk bbox {shrunk_bbox} is degenerate)."
                )
            if openings:
                cut = unary_union([op.buffer(inset) for op in openings if not op.is_empty])
                inside = (
                    shrunk_bbox[0] <= via.x <= shrunk_bbox[2]
                    and shrunk_bbox[1] <= via.y <= shrunk_bbox[3]
                    and not cut.covers(Point(via.x, via.y))
                )
            else:
                inside = shrunk_bbox[0] <= via.x <= shrunk_bbox[2] and (
                    shrunk_bbox[1] <= via.y <= shrunk_bbox[3]
                )
        if not inside:
            raise RouteFailure(
                f"Via {i} at ({via.x:.3f},{via.y:.3f}) with diameter "
                f"{via.diameter} mm would extend outside the Edge.Cuts "
                f"boundary (board {board_bbox}, edge clearance "
                f"{edge_clearance} mm).",
                detail=detail,
            )


# ---------------------------------------------------------------------------
# Exit-point selection
# ---------------------------------------------------------------------------


def _routing_layers(
    req: RouteRequest,
    start_layer: str,
    end_layer: str,
) -> list[str]:
    """Return the ordered list of layers the router must consider.

    Includes ``start_layer`` and ``end_layer`` and every layer referenced
    by ``via_pairs``. Order is preserved with duplicates removed.
    """
    seen: set[str] = set()
    out: list[str] = []
    for layer in (start_layer, end_layer):
        if layer not in seen:
            out.append(layer)
            seen.add(layer)
    for top, bot in req.via_pairs:
        for layer in (top, bot):
            if layer not in seen:
                out.append(layer)
                seen.add(layer)
    return out


def _layers_used(path: list) -> list[str]:
    """Return the ordered, deduplicated list of layers touched by ``path``."""
    seen: set[str] = set()
    out: list[str] = []
    for node in path:
        layer = getattr(node, "layer", None)
        if layer is not None and layer not in seen:
            out.append(layer)
            seen.add(layer)
    return out


def _resolve_layer_sequence(
    start_layer: str,
    end_layer: str,
    via_pairs: tuple[tuple[str, str], ...],
) -> list[str]:
    """Shortest start -> end layer path through the via-pair graph.

    Every ``via_pairs`` (top, bottom) edge is traversable in both
    directions and costs exactly one through-via.  Returns the layer
    sequence that needs the fewest vias, ties broken by layer name.
    """
    if start_layer == end_layer:
        return [start_layer]
    graph: dict[str, list[str]] = {}
    for top, bot in via_pairs:
        graph.setdefault(top, [])
        graph.setdefault(bot, [])
        for a, b in ((top, bot), (bot, top)):
            if b not in graph[a]:
                graph[a].append(b)
    for adj in graph.values():
        adj.sort()  # deterministic tie-break
    prev: dict[str, str] = {start_layer: ""}
    queue: deque[str] = deque([start_layer])
    while queue:
        cur = queue.popleft()
        if cur == end_layer:
            break
        for nxt in graph.get(cur, []):
            if nxt not in prev:
                prev[nxt] = cur
                queue.append(nxt)
    if end_layer not in prev:
        raise RouteFailure(
            f"no PNS layer path from {start_layer!r} to {end_layer!r} through "
            f"via_pairs {via_pairs}; allow a via pair for the missing stack "
            "transition (or switch to algorithm='astar')."
        )
    seq = [end_layer]
    while seq[-1] != start_layer:
        seq.append(prev[seq[-1]])
    seq.reverse()
    return seq


def _via_board_edge_detail(
    violation: Any,
    *,
    stage: str,
    edge_clearance: float,
    via_diameter: float,
) -> dict[str, Any]:
    """Build structured RouteFailure detail for a board-edge via rejection."""
    raw = violation.detail if isinstance(violation.detail, dict) else {}
    return {
        "failure_kind": "board-edge",
        "constraint": "board_edge",
        "stage": stage,
        "edge_clearance": raw.get("edge_clearance", edge_clearance),
        "via_radius": raw.get("via_radius", via_diameter / 2.0),
        "board_bbox": raw.get("board_bbox"),
        "x": raw.get("x"),
        "y": raw.get("y"),
        "violation_kind": violation.kind,
        "violation_message": violation.message,
        "violation_detail": dict(raw),
    }


def _pick_via_positions(
    pcb_path: str,
    layer_seq: list[str],
    start: tuple[float, float],
    end: tuple[float, float],
    via_forbidden: list,
    via_diameter: float,
    via_drill: float,
    clearance: float,
    net: str,
    *,
    edge_clearance: float = 0.0,
    cancel: CancelToken | None = None,
    data: list | None = None,
) -> list[tuple[float, float]]:
    """Pick one through-via position per layer transition.

    Base candidates are equally spaced along the direct start -> end
    line; the first and last via sit at least ``1 / (n + 1)`` of the
    span from either pad, so vias never land on the endpoint pads.
    Candidates that fail DRC (same-net pad faces, existing copper, board
    edge, hole-to-hole) are dodged with small offsets perpendicular and
    parallel to the pad span.  Raises :class:`RouteFailure` when no
    DRC-clean spot can be found on the corridor, or when the checks
    cannot run at all (missing/malformed ``.kicad_pro`` — the via DRC
    never silently degrades).  ``data`` optionally supplies the in-memory
    board snapshot used for via obstacle checks instead of reading disk.
    """
    n_trans = len(layer_seq) - 1
    if n_trans < 1:
        return []
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    span = math.hypot(dx, dy)
    if span < 1e-6:
        raise RouteFailure("cannot place PNS vias: the two pads coincide")
    ux, uy = dx / span, dy / span  # unit direction
    px, py = -uy, ux  # unit perpendicular
    step = via_diameter + max(clearance, 0.0) + 0.05
    offsets = [
        (0.0, 0.0),
        (1.0, 0.0),
        (-1.0, 0.0),
        (0.0, 1.0),
        (0.0, -1.0),
        (1.0, 1.0),
        (1.0, -1.0),
        (-1.0, 1.0),
        (-1.0, -1.0),
        (2.0, 0.0),
        (-2.0, 0.0),
        (0.0, 2.0),
        (0.0, -2.0),
    ]
    n_offsets = len(offsets)
    proposed = [
        ProposedVia(
            x=start[0] + (t + 1) * dx / (n_trans + 1) + o[0] * step * px + o[1] * step * ux,
            y=start[1] + (t + 1) * dy / (n_trans + 1) + o[0] * step * py + o[1] * step * uy,
            diameter=via_diameter,
            drill=via_drill,
            layers=(layer_seq[t], layer_seq[t + 1]),
            net=net,
        )
        for t in range(n_trans)
        for o in offsets
    ]
    violations = check_vias(
        pcb_path,
        proposed,
        edge_clearance_mm=edge_clearance,
        cancel=cancel,
        data=data,
    )
    hard = next((v for v in violations if v.index < 0), None)
    if hard is not None:
        # Project-level failure (missing/malformed .kicad_pro): check_vias
        # reports it once at index -1, which no candidate matches.  Fail
        # loudly instead of silently routing with unvalidated vias.
        raise RouteFailure(f"cannot DRC-check PNS vias on net {net!r}: {hard.message}")
    bad = {v.index for v in violations}
    if via_forbidden:
        from shapely.geometry import Point

        for i, pv in enumerate(proposed):
            pt = Point(pv.x, pv.y)
            if any(poly.contains(pt) or poly.touches(pt) for poly in via_forbidden):
                bad.add(i)
    out: list[tuple[float, float]] = []
    edge_bad = {v.index for v in violations if v.kind == "board_edge"}
    for t in range(n_trans):
        base = t * n_offsets
        chosen = next(
            (
                (proposed[base + k].x, proposed[base + k].y)
                for k in range(n_offsets)
                if base + k not in bad
            ),
            None,
        )
        if chosen is None:
            msg = (
                f"no DRC-clean via spot on the direct pad-to-pad corridor for "
                f"transition {layer_seq[t]} -> {layer_seq[t + 1]} on net "
                f"{net!r}; move a track or split the route with waypoints."
            )
            if all(base + k in edge_bad for k in range(n_offsets)):
                edge_violation = next(
                    v for v in violations if v.kind == "board_edge" and v.index == base
                )
                msg += f" Board-edge clearance failed: {edge_violation.message}."
                raise RouteFailure(
                    msg,
                    detail=_via_board_edge_detail(
                        edge_violation,
                        stage="via-site",
                        edge_clearance=edge_clearance,
                        via_diameter=via_diameter,
                    ),
                )
            raise RouteFailure(msg)
        out.append(chosen)
    return out


def _layer_engine_obstacles(
    model,  # WorldModel
    data: list,
    req: RouteRequest,
    start_layer: str,
    end_layer: str,
    layer: str,
    pad_a_xy: tuple[float, float],
    pad_b_xy: tuple[float, float],
    *,
    include_same_net_pads: bool = True,
    cancel: CancelToken | None = None,
) -> list[Obstacle]:
    """PNS obstacles for one leg: copper on ``layer`` plus same-net pads
    the route may transit on that layer (endpoint pads exempted on their
    own terminal layers).

    ``include_same_net_pads=False`` skips the same-net pad set entirely:
    the cocircular fast path emits one continuous track of which the
    same-net pads (mid-chain pads included) are connection targets, not
    obstacles -- KiCad DRC never space-checks same-net copper.  Foreign
    copper (``model.obstacles``, already net-filtered to exclude this
    net) still blocks either way."""
    engine_obstacles: list[Obstacle] = [o for o in model.obstacles if layer in o.layers]
    if not include_same_net_pads:
        return engine_obstacles
    same_net_pads = _same_net_pad_polygons(data, req.net, cancel=cancel)
    end_a_bbox = _endpoint_union_bbox(same_net_pads, req.ref_a, req.pad_a, pad_a_xy)
    end_b_bbox = _endpoint_union_bbox(same_net_pads, req.ref_b, req.pad_b, pad_b_xy)
    for poly, players, p_ref, pname, center in same_net_pads:
        if layer not in players:
            continue
        is_end_a = _same_net_part_of_endpoint(
            p_ref, pname, poly, req.ref_a, req.pad_a, end_a_bbox
        ) or _virtual_endpoint_on_pad(poly, req.start_xy)
        is_end_b = _same_net_part_of_endpoint(
            p_ref, pname, poly, req.ref_b, req.pad_b, end_b_bbox
        ) or _virtual_endpoint_on_pad(poly, req.end_xy)
        # A thru-hole terminal pad carries copper on every layer (the
        # ``layer in players`` filter above already passed), so an
        # anchor chain may terminate on it from ANY of its copper
        # layers -- not only the layer ``_resolve_layers`` picked as
        # the nominal end.  An SMD pad only ever reaches this point on
        # its single fixed layer, so the exemption stays precise.
        # The exemption is geometric, not name-based: a THT terminal
        # pad declared as several sub-shapes (main + ``connect``) is
        # exempted as a whole via bbox overlap, while a same-named
        # edge-connector finger elsewhere stays a real obstacle.
        if is_end_a or is_end_b:
            continue  # the route terminates on this pad
        engine_obstacles.append(
            Obstacle(
                shape=poly,
                layers=frozenset({layer}),
                net=req.net,
                kind="pad",
                ref=p_ref,
                name=pname,
            )
        )
    return engine_obstacles


# ---------------------------------------------------------------------------
# Anchor chain (waypoints / via anchors)
# ---------------------------------------------------------------------------

# Built-in micro-shift step for DRC-clean via site search.  Candidates
# walk outward ring by ring (0 -> axes -> diagonal, then the next ring),
# so the DRC-clean site closest to the request is always preferred.
_ANCHOR_SHIFT_STEP_MM = 0.2

# A soft-corridor gate chain is deliberately sparse: corners, layer changes
# and roughly every 3 mm along straight runs.  Between waypoint gates the PNS
# engine owns local path geometry, detours and via-site tolerance; corridor
# layer changes remain required via gates in P0.
_SOFT_GATE_SPACING_MM = 3.0


def _soft_corridor_waypoints(corridor: dict[str, Any]) -> list[dict[str, Any]]:
    """Translate a soft region corridor into sparse tolerant PNS gates.

    The corridor is an ordered coarse region path (``layer``/``col``/``row``
    on a ``pitch_mm`` grid rooted at ``origin_mm``).  Only corner cells,
    layer-change cells and periodic straight-run cells become gates; each
    waypoint gate carries soft tolerance, while a layer-change cell emits a
    required via gate with a wider site tolerance so PNS can micro-shift the
    via site within tolerance.  A missed waypoint gate is informational in
    soft mode; via gates are mandatory layer transitions and can fail the
    route when no DRC-clean site exists.  The terminal same-layer cell is
    not emitted as a periodic gate: the target pad already owns the
    closing leg, and a gate at its cell centre would duplicate the pad
    endpoint and can create a zero-length final leg.
    """
    path = corridor.get("regions") or []
    if len(path) < 2:
        return []
    try:
        pitch = float(corridor["pitch_mm"])
        origin = corridor.get("origin_mm", corridor.get("origin"))
        origin_x, origin_y = float(origin[0]), float(origin[1])
    except (KeyError, TypeError, ValueError, IndexError):
        return []
    if not math.isfinite(pitch) or pitch <= 0.0:
        return []
    waypoint_tol = round(max(pitch, 0.5), 6)
    via_tol = round(max(pitch * 1.5, 0.75), 6)
    stride = max(2, int(round(_SOFT_GATE_SPACING_MM / max(pitch, 0.5))))
    waypoints: list[dict[str, Any]] = []
    last_gate = 0
    for index in range(1, len(path)):
        node = path[index]
        previous = path[index - 1]
        layer = str(node["layer"])
        col = int(node["col"])
        row = int(node["row"])
        x = origin_x + (col + 0.5) * pitch
        y = origin_y + (row + 0.5) * pitch
        if layer != str(previous["layer"]):
            waypoints.append(
                {
                    "kind": "via",
                    "pos": [x, y],
                    "to_layer": layer,
                    "tol_mm": via_tol,
                }
            )
            last_gate = index
            continue
        next_node = path[index + 1] if index + 1 < len(path) else None
        if next_node is None and layer == str(previous["layer"]):
            # The terminal cell contains the target pad, and the router's
            # closing leg already ends exactly on pad_b_xy.  A periodic gate
            # at that cell centre duplicates the endpoint and, when the pad
            # sits on the cell centre (the THT/SMD fixture case), produces a
            # zero-length final leg.  Keep a terminal layer-change via gate
            # below/above: that transition is still required.
            continue
        if next_node is not None:
            next_layer = str(next_node["layer"])
            next_col = int(next_node["col"])
            next_row = int(next_node["row"])
            if next_layer == layer:
                if next_col == col and next_row == row:
                    continue  # redundant duplicate cell
            elif next_col == col and next_row == row:
                continue  # via gate at index + 1 covers this cell
        corner = False
        if next_node is not None and str(next_node["layer"]) == layer:
            if str(previous["layer"]) == layer:
                d1 = (col - int(previous["col"]), row - int(previous["row"]))
                d2 = (int(next_node["col"]) - col, int(next_node["row"]) - row)
                corner = d1 != (0, 0) and d2 != (0, 0) and d1 != d2
        periodic = (index - last_gate) >= stride
        if corner or periodic:
            waypoints.append(
                {
                    "kind": "waypoint",
                    "pos": [x, y],
                    "tol_mm": waypoint_tol,
                }
            )
            last_gate = index
    return waypoints


def _anchor_pos(spec: dict, kind: str) -> tuple[float, float]:
    """Validate + return the ``pos`` of an anchor spec as (x, y)."""
    pos = spec.get("pos")
    if pos is None:
        raise RouteFailure(f"{kind} anchor is missing 'pos' (expected [x, y])")
    try:
        x, y = float(pos[0]), float(pos[1])
    except (TypeError, ValueError, IndexError):
        raise RouteFailure(f"{kind} anchor 'pos' must be a [x, y] pair, got {pos!r}") from None
    return (x, y)


def _waypoint_soft_end(
    wpt: tuple[float, float],
    tol_mm: float,
    obstacles: list[Obstacle],
    track_width: float,
    clearance: float,
    *,
    board_limit: Polygon | None = None,
) -> tuple[float, float] | None:
    """Pick a DRC-clean floating endpoint for a soft waypoint anchor.

    The leg endpoint drifts off ``wpt`` to ``wpt`` + a small offset inside
    the ``tol_mm``-radius tolerance circle, so the per-leg skeleton fillet
    arcs are no longer pinned onto the waypoint joint and the corner can
    round.  Candidates walk outward ring by ring (axes first, diagonals
    after, same order as the via-site search, so the closest clean spot
    wins) and must keep the track centerline at least ``clearance +
    track_width / 2`` away from every leg obstacle.  ``None`` when the
    whole tolerance circle is blocked -- the caller falls back to the
    exact waypoint anchor (legacy behavior)."""
    if tol_mm <= 0.0:
        return None
    from shapely.geometry import Point

    margin = clearance + track_width / 2.0
    max_ring = max(1, int(math.ceil(tol_mm / _ANCHOR_SHIFT_STEP_MM)))
    for ring in range(1, max_ring + 1):
        off = ring * _ANCHOR_SHIFT_STEP_MM
        candidates = (
            [(dx, 0.0) for dx in (-off, off)]
            + [(0.0, dy) for dy in (-off, off)]
            + [(dx, dy) for dx in (-off, off) for dy in (-off, off)]
        )
        for dx, dy in candidates:
            if math.hypot(dx, dy) > tol_mm + 1e-9:
                continue  # keep every endpoint strictly inside the circle
            cand = (wpt[0] + dx, wpt[1] + dy)
            pt = Point(cand)
            if board_limit is not None and not board_limit.covers(pt):
                continue
            if all(float(o.shape.distance(pt)) >= margin for o in obstacles):
                return cand
    return None


def _fit_circle(pts: list[tuple[float, float]]) -> tuple[float, float, float] | None:
    """Least-squares (Kasa) circle fit over ``pts``.

    Returns ``(cx, cy, r)`` of the best-fit circle.  Points that lie
    exactly on one circle recover its exact center and radius up to
    floating-point noise; fewer than 3 points, collinear runs, and
    coincident points return ``None`` (no circle is defined).
    """
    n = len(pts)
    if n < 3:
        return None
    nf = float(n)
    sx = sy = sxx = syy = sxy = 0.0
    for x, y in pts:
        sx += x
        sy += y
        sxx += x * x
        syy += y * y
        sxy += x * y
    mx, my = sx / nf, sy / nf
    suu = sxx - 2.0 * mx * sx + nf * mx * mx
    svv = syy - 2.0 * my * sy + nf * my * my
    suv = sxy - mx * sy - my * sx + nf * mx * my
    det = suu * svv - suv * suv
    if abs(det) < 1e-12:
        return None
    suuu = suuv = suvv2 = svvv = 0.0
    for x, y in pts:
        u = x - mx
        v = y - my
        u2 = u * u
        v2 = v * v
        suuu += u * u2
        suuv += u2 * v
        suvv2 += u * v2
        svvv += v * v2
    b = (suuu + suvv2) / 2.0
    c = (svvv + suuv) / 2.0
    cxc = mx + (b * svv - suv * c) / det
    cyc = my + (suu * c - suv * b) / det
    r = sum(math.hypot(x - cxc, y - cyc) for x, y in pts) / nf
    if r < 1e-9:
        return None
    return cxc, cyc, r


def _chain_cocircular_arc(
    chain_pts: list[tuple[float, float]],
    tol_mm: float,
) -> (
    tuple[
        tuple[float, float],
        tuple[float, float],
        tuple[float, float],
        tuple[float, float, float, float, float],
    ]
    | None
):
    """Covering 3-point arc for a cocircular waypoint chain.

    ``chain_pts`` is the anchor chain in route order (start pad anchor,
    waypoints, end pad anchor).  Fits a least-squares circle and, when
    every anchor is within ``tol_mm`` of it and the start->end sweep
    through the chain's middle anchor contains every interior anchor,
    returns ``(arc_start, arc_mid, arc_end, (cx, cy, r, a0, span))``:
    ``arc_start``/``arc_end`` are the on-circle lead-out anchors (radial
    projections of the endpoint pad anchors), ``arc_mid`` the chain's
    middle anchor, and ``span`` the signed angular sweep from ``a0`` that
    the emitted arc covers (the direction chosen so it passes through
    ``arc_mid``, matching the renderer's start/mid/end convention).
    Returns ``None`` for degenerate or non-cocircular chains -- the
    caller falls back to the per-leg polygon path untouched.
    """
    if len(chain_pts) < 4:
        # Fewer than 4 anchors always fit some circle; not a meaningful
        # cocircularity signal.
        return None
    fitted = _fit_circle(chain_pts)
    if fitted is None:
        return None
    cxc, cyc, rad = fitted
    for x, y in chain_pts:
        if abs(math.hypot(x - cxc, y - cyc) - rad) > tol_mm + 1e-9:
            return None
    tau = 2.0 * math.pi
    start_pt, end_pt = chain_pts[0], chain_pts[-1]
    mid_pt = chain_pts[len(chain_pts) // 2]  # middle anchor: on the circle
    a0 = math.atan2(start_pt[1] - cyc, start_pt[0] - cxc)
    am = math.atan2(mid_pt[1] - cyc, mid_pt[0] - cxc)
    a1 = math.atan2(end_pt[1] - cyc, end_pt[0] - cxc)
    span = (a1 - a0) % tau
    mid_off = (am - a0) % tau
    if abs(span) < 1e-9:
        return None  # endpoints on the same ray: no arc direction
    if mid_off > span:
        span -= tau  # sweep the other way so the arc passes through mid
    # Endpoint anchors are the arc endpoints by construction (their
    # radial projections sit at a0/a1); every interior anchor must lie
    # inside the sweep or the arc would not cover the whole chain.
    for x, y in chain_pts[1:-1]:
        off = (math.atan2(y - cyc, x - cxc) - a0) % tau
        if span >= 0.0:
            if off > span + 1e-9:
                return None  # an anchor sits outside the sweep: invalid arc
        elif off < tau + span - 1e-9:
            return None
    arc_start = (cxc + rad * math.cos(a0), cyc + rad * math.sin(a0))
    arc_end = (cxc + rad * math.cos(a1), cyc + rad * math.sin(a1))
    return arc_start, mid_pt, arc_end, (cxc, cyc, rad, a0, span)


# ---------------------------------------------------------------------------
# Chain tangent fillets (G1): round every interior corner of a waypoint
# chain with an arc tangent to both adjacent legs
# ---------------------------------------------------------------------------

# Desired radius (mm) for the G1 chain fillet arcs.  A fillet replaces an
# interior corner of a waypoint chain by a tangent arc whose endpoints sit
# on the two legs; the radius is capped by the shorter leg (so the tangent
# points always stay on the edges) and halves on DRC conflict.
_CHAIN_FILLET_RADIUS_MM = 1.2
# Corner angles above this (degrees) count as straight: no fillet.
_CHAIN_FILLET_STRAIGHT_DEG = 170.0
# Below this radius (mm) a fillet is refused and the corner keeps its
# original sharp geometry rather than risking a DRC conflict.
_CHAIN_FILLET_MIN_RADIUS_MM = 0.01


def _chain_fillet_arc(
    a: tuple[float, float],
    joint: tuple[float, float],
    b: tuple[float, float],
    radius: float,
) -> (
    tuple[
        tuple[float, float],
        tuple[float, float],
        tuple[float, float],
        float,
        tuple[float, float],
    ]
    | None
):
    """Tangent fillet arc for the corner ``a -> joint -> b``.

    Returns ``(arc_start, arc_mid, arc_end, r, center)``: the arc starts
    and ends exactly on the two legs at distance ``r * cot(theta/2)``
    from the joint (so it is tangent to both -- G1 continuous with the
    surrounding straight segments), ``arc_mid`` is the 3-point arc's mid
    (the circle point nearest the joint), ``r`` the used radius
    ``min(radius, short-leg cap)`` and ``center`` the curvature center.
    ``None`` when the corner is (near-)straight, degenerate, or too
    sharp for the requested radius -- the caller keeps the sharp corner.
    """
    la = math.hypot(a[0] - joint[0], a[1] - joint[1])
    lb = math.hypot(b[0] - joint[0], b[1] - joint[1])
    if la < 1e-9 or lb < 1e-9:
        return None
    ua = ((a[0] - joint[0]) / la, (a[1] - joint[1]) / la)
    ub = ((b[0] - joint[0]) / lb, (b[1] - joint[1]) / lb)
    cos_t = max(-1.0, min(1.0, ua[0] * ub[0] + ua[1] * ub[1]))
    theta = math.acos(cos_t)
    if math.degrees(theta) > _CHAIN_FILLET_STRAIGHT_DEG:
        return None  # near-straight: nothing to round
    half = theta / 2.0
    if math.sin(half) < 1e-12:
        return None  # (near-)backtracking: no sane tangent circle
    # Tangent offset L = r * cot(theta/2) must fit BOTH legs.
    r_cap = min(la, lb) * math.tan(half) * 0.999
    r = min(radius, r_cap)
    if r < _CHAIN_FILLET_MIN_RADIUS_MM:
        return None  # would round to a sliver: keep the sharp corner
    l_off = r * math.cos(half) / math.sin(half)
    t1 = (joint[0] + ua[0] * l_off, joint[1] + ua[1] * l_off)
    t2 = (joint[0] + ub[0] * l_off, joint[1] + ub[1] * l_off)
    # Center on the interior bisector, tangent to both legs.
    bis = (ua[0] + ub[0], ua[1] + ub[1])
    n = math.hypot(bis[0], bis[1])
    if n < 1e-12:
        return None
    bis = (bis[0] / n, bis[1] / n)
    dist = r / math.sin(half)
    c = (joint[0] + bis[0] * dist, joint[1] + bis[1] * dist)
    # Arc mid: the point on the arc closest to the joint (bisector of the
    # short arc between the two tangent points, which is the corner-side
    # arc; the radius vectors are < 180 deg apart, so the sum is nonzero).
    v1 = (t1[0] - c[0], t1[1] - c[1])
    v2 = (t2[0] - c[0], t2[1] - c[1])
    mv = (v1[0] + v2[0], v1[1] + v2[1])
    mn = math.hypot(mv[0], mv[1])
    if mn < 1e-12:
        return None
    mid = (c[0] + mv[0] * r / mn, c[1] + mv[1] * r / mn)
    return t1, mid, t2, r, c


def _auto_via_target(
    base_seq: list[str],
    pending_layer: str,
    site_req: tuple[float, float],
) -> str:
    """Pick the next layer of the resolved layer sequence after the
    current leg layer (the anchor-declared auto layer transition)."""
    if len(base_seq) < 2:
        raise RouteFailure(
            f"via anchor at {site_req} has no to_layer and the layer "
            f"sequence {base_seq} has no transition to auto-pick; pass "
            "to_layer explicitly"
        )
    if pending_layer not in base_seq:
        raise RouteFailure(
            f"via anchor at {site_req} cannot auto-pick a target layer: "
            f"current layer {pending_layer!r} is not on the layer sequence "
            f"{base_seq}; pass to_layer explicitly"
        )
    nxt = base_seq.index(pending_layer) + 1
    if nxt >= len(base_seq):
        raise RouteFailure(
            f"via anchor at {site_req} cannot auto-pick a target layer "
            f"after {pending_layer!r} on {base_seq}; pass to_layer explicitly"
        )
    return base_seq[nxt]


def _validate_via_transition(
    pending_layer: str,
    to_layer: str,
    site_req: tuple[float, float],
    req: RouteRequest,
    pcb_layers: list[str],
) -> None:
    """Reject via transitions that are not copper or not in via_pairs."""
    if to_layer not in pcb_layers:
        raise RouteFailure(
            f"via anchor at {site_req} to_layer {to_layer!r} is not a "
            f"declared PCB layer; layers are {pcb_layers}"
        )
    if to_layer == pending_layer:
        raise RouteFailure(
            f"via anchor at {site_req} has to_layer {to_layer!r} equal to the "
            "leg layer; a through-via must switch layers"
        )
    pair = (pending_layer, to_layer)
    allowed = any(pair == vp or pair[::-1] == vp for vp in req.via_pairs)
    if not allowed:
        raise RouteFailure(
            f"via anchor at {site_req} layer transition {pending_layer!r} -> "
            f"{to_layer!r} is not in via_pairs {list(req.via_pairs)}"
        )


def _pick_explicit_via_site(
    *,
    pcb_path: str,
    requested: tuple[float, float],
    from_layer: str,
    to_layer: str,
    via_diameter: float,
    via_drill: float,
    clearance: float,
    net: str,
    via_forbidden: list,
    tol_mm: float,
    edge_clearance: float = 0.0,
    cancel: CancelToken | None = None,
    data: list | None = None,
) -> tuple[float, float]:
    """DRC-clean an explicit via anchor site.

    Checks the requested spot first (plus same-net pad faces, which the
    DRC alone does not see); when it is not clean, micro-shifts along the
    ``_pick_via_positions`` offset order, outward ring by ring, up to
    ``tol_mm``.  Raises :class:`RouteFailure` when no spot inside the
    tolerance is clean -- the caller renders the blocking copper.
    ``data`` optionally supplies the in-memory board snapshot used for
    obstacle checks instead of reading disk.
    """
    candidates: list[tuple[float, float]] = [(0.0, 0.0)]
    max_ring = max(1, int(math.ceil(tol_mm / _ANCHOR_SHIFT_STEP_MM)))
    for ring in range(1, max_ring + 1):
        off = ring * _ANCHOR_SHIFT_STEP_MM
        for dx in (-off, off):
            candidates.append((dx, 0.0))
        for dy in (-off, off):
            candidates.append((0.0, dy))
        for dx in (-off, off):
            for dy in (-off, off):
                candidates.append((dx, dy))
    from shapely.geometry import Point

    batch = [
        ProposedVia(
            x=requested[0] + dx,
            y=requested[1] + dy,
            diameter=via_diameter,
            drill=via_drill,
            layers=(from_layer, to_layer),
            net=net,
        )
        for dx, dy in candidates
    ]
    violations = check_vias(
        pcb_path,
        batch,
        edge_clearance_mm=edge_clearance,
        cancel=cancel,
        data=data,
    )
    bad = {v.index for v in violations}
    edge_bad = {v.index for v in violations if v.kind == "board_edge"}
    for idx, (dx, dy) in enumerate(candidates):
        if idx in bad:
            continue
        pt = Point(requested[0] + dx, requested[1] + dy)
        if any(poly.contains(pt) or poly.touches(pt) for poly in via_forbidden):
            continue
        return (float(pt.x), float(pt.y))
    msg = (
        f"no DRC-clean via spot near requested ({requested[0]:.3f}, "
        f"{requested[1]:.3f}) within tolerance {tol_mm}mm on {from_layer} -> "
        f"{to_layer}; move the via anchor or raise its tol_mm"
    )
    if all(idx in edge_bad for idx in range(len(candidates))):
        edge_violation = next(v for v in violations if v.kind == "board_edge")
        msg += f" Board-edge clearance failed: {edge_violation.message}."
        raise RouteFailure(
            msg,
            detail=_via_board_edge_detail(
                edge_violation,
                stage="explicit-via-site",
                edge_clearance=edge_clearance,
                via_diameter=via_diameter,
            ),
        )
    raise RouteFailure(msg)


def _route_polyline(
    segs: list[OutputSegment],
    arcs: list[OutputArc],
) -> list[tuple[float, float]]:
    """Recompose the routed polyline from emitted output geometry.

    Output segments carry the polyline in route order; rounded-corner
    arcs (``OutputArc`` start/mid/end) sit at segment joints.  Arcs whose
    start coincides with the current chain head (or the current segment
    start) are threaded through their mid point so the render shows the
    fillet rather than a chord.  Without arcs (A*, mitered) this is a
    straight segment chain.
    """
    tol = 1e-3  # arc endpoints are aligned to the skeleton grid, not exact
    pts: list[tuple[float, float]] = []
    unused = list(arcs)
    for s in segs:
        if not pts:
            pts.append((s.x1, s.y1))
        pts.append((s.x2, s.y2))
        while unused and _pt_eq((unused[0].start[0], unused[0].start[1]), pts[-1], tol):
            a = unused.pop(0)
            pts.append((a.mid[0], a.mid[1]))
            pts.append((a.end[0], a.end[1]))
    for a in unused:  # stragglers (should not happen; keep the geometry)
        pts.append((a.start[0], a.start[1]))
        pts.append((a.mid[0], a.mid[1]))
        pts.append((a.end[0], a.end[1]))
    return pts


def _render_route_png(
    pcb_path: str,
    *,
    pts: list[tuple[float, float]],
    anchors: list[tuple[float, float]],
) -> bytes | None:
    """Best-effort single-route render for the VLM feedback loop.

    Renders the routed polyline on the board (grey track + green anchor
    dots) and returns the PNG bytes; ``None`` when rendering fails or
    route rendering is disabled — off by default for vision models too
    (``KICAD_MCP_RENDER_ROUTE_PNG=1`` opts in, ``=0``/unset skips for
    speed; a text-only model is always off via
    ``KICAD_MCP_SUPPORTS_VISION``) — success rendering must never mask
    the route result.

    The feedback image downscales to ~1024 px wide by default (issue
    #170): route-loop frames are context cost, and 1024 px is enough for
    the VLM to read pad labels and trace geometry.  Full-resolution 1600
    px stays the default of the standalone ``render_board`` /
    ``export_pcb_layer_image`` path.

    Bytes only, no temp file: the tool layer attaches them to the
    result as an image content block and nothing lingers on disk.
    """
    from kcaa.utils.config import render_route_png_enabled

    if not render_route_png_enabled():
        return None
    try:
        from kcaa.tools.render_route_state import render_route_attempt

        _lines, png, _report = render_route_attempt(
            pcb_path,
            attempted_path=pts,
            blocking_items=[],
            anchors=anchors,
            min_width_px=1024,
        )
        return png
    except Exception:  # rendering must never mask the route result
        return None


def _pcb_layer_names(data: list) -> list[str]:
    """Return the ordered list of layer names declared in the PCB.

    Reads the PCB root's ``(layers (idx "name" type) ...)`` section and
    returns just the names in their declared order. Returns an empty list
    if the section is missing.
    """
    for item in data:
        if not _is_list(item) or str(item[0]) != "layers":
            continue
        names: list[str] = []
        for sub in item[1:]:
            if not _is_list(sub) or len(sub) < 2:
                continue
            v = sub[1]
            names.append(_sym(v))
        return names
    return []


def _matching_pad_nodes(
    fp: list,
    pad_name: str,
    *,
    layer: str | None = None,
    net: str | None = None,
) -> list[list]:
    """Valid same-named pads in *fp*, optionally narrowed by net and layer.

    A footprint may declare several pads with one number/name (mounting
    holes, connector shields, edge-connector fingers, jumper pads).  Net
    preference is applied across ALL same-named pads before the layer
    filter: when *net* is supplied and at least one same-named pad carries
    that net, only net-matching pads remain, so a netless/foreign pad on
    the requested layer can never shadow the real net pad on another
    layer.  The fallback to all same-named pads keeps legacy manual
    lookups working when the requested net is absent from the footprint.
    Malformed pads without a resolvable center are skipped consistently so
    center, size, rotation, net and raw-node lookups all resolve the SAME
    physical pad instance.
    """
    nodes = [
        sub
        for sub in fp
        if _is_list(sub) and str(sub[0]) == "pad" and _get_pad_name(sub) == pad_name
    ]
    if net is not None:
        matching_net = [sub for sub in nodes if _get_net(sub) == net]
        if matching_net:
            nodes = matching_net
    if layer is not None:
        nodes = [sub for sub in nodes if layer in _pad_layers(sub)]
    return [sub for sub in nodes if _pad_node_center(fp, sub) is not None]


def _pad_node_center(fp: list, pad_node: list) -> tuple[float, float] | None:
    """World-space center of one exact pad node (footprint local -> world)."""
    fp_x, fp_y, fp_rot = _node_at3(fp)
    at = _get_sub(pad_node, "at")
    if at is None or len(at) < 3:
        return None
    try:
        px, py = float(at[1]), float(at[2])
    except (TypeError, ValueError):
        return None
    wx, wy = _rotate(px, py, fp_rot)
    return fp_x + wx, fp_y + wy


def _find_pad_net(
    data: list,
    ref: str,
    pad_name: str,
    layer: str | None = None,
    *,
    net: str | None = None,
) -> str | None:
    """Return the net name of the named pad on the given footprint ref.

    When ``layer`` is given, only pads whose copper covers that layer are
    considered, matching :func:`_find_pad_center` semantics for footprints
    that declare several pads with the same name.  When ``net`` is given,
    same-named pads on that net are preferred over netless/foreign pads.
    """
    fp = _find_footprint(data, ref)
    if fp is None:
        return None
    for sub in _matching_pad_nodes(fp, pad_name, layer=layer, net=net):
        return _get_net(sub)
    return None


def _find_pad_center(
    data: list,
    ref: str,
    pad_name: str,
    layer: str | None = None,
    *,
    net: str | None = None,
) -> tuple[float, float] | None:
    """Return the (x, y) center of the named pad on the given footprint ref.

    When ``layer`` is given, only pads whose copper covers that layer are
    considered -- a footprint may declare several pads with the same name
    (e.g. edge-connector fingers sharing a net), and the center must match
    the pad whose shape :func:`_find_pad_size` would return.  When ``net``
    is given, pads carrying that net are preferred so a netless or foreign
    same-number pad cannot shadow the planned endpoint; malformed pads are
    skipped deterministically.
    """
    fp = _find_footprint(data, ref)
    if fp is None:
        return None
    for sub in _matching_pad_nodes(fp, pad_name, layer=layer, net=net):
        center = _pad_node_center(fp, sub)
        if center is not None:
            return center
    return None


def _find_pad_size(
    data: list,
    ref: str,
    pad_name: str,
    layer: str,
    *,
    net: str | None = None,
) -> tuple[float, float] | None:
    """Return the (w, h) of the pad shape, for the requested copper layer.

    A footprint may declare several pads with the same name (e.g. edge-
    connector fingers sharing a net). Returns the first valid pad whose
    copper covers ``layer`` after net preference (same-named pads on
    ``net`` win across all layers), and ``None`` only if no valid
    same-named pad is on it.
    """
    fp = _find_footprint(data, ref)
    if fp is None:
        return None
    for sub in _matching_pad_nodes(fp, pad_name, layer=layer, net=net):
        size_sub = _get_sub(sub, "size")
        if size_sub is None or len(size_sub) < 3:
            continue
        try:
            return float(size_sub[1]), float(size_sub[2])
        except (TypeError, ValueError):
            continue
    return None


def _find_pad_rotation(
    data: list,
    ref: str,
    pad_name: str,
    layer: str,
    *,
    net: str | None = None,
) -> float:
    """Return the named pad's own absolute board-space rotation (``at`` rot).

    KiCad 10 stores a pad's ``at`` rotation as an *absolute* board-space
    angle (CCW-positive, same convention as the footprint's own file
    rotation; see ``pcb_footprint_utils.py``), so this value rotates the
    pad's rectangle directly -- the footprint rotation is NOT added.
    ``0.0`` when the pad's ``at`` node has no explicit rotation.

    Matching mirrors :func:`_find_pad_size`: the first valid same-named
    pad surviving net preference and the ``layer`` filter wins, so size
    and rotation always come from the SAME pad.
    """
    fp = _find_footprint(data, ref)
    if fp is None:
        return 0.0
    for sub in _matching_pad_nodes(fp, pad_name, layer=layer, net=net):
        _, _, rot = _node_at3(sub)
        return rot
    return 0.0


def _fp_rotation(data: list, ref: str) -> float:
    """Return the footprint's rotation angle, or 0.0 if not found."""
    fp = _find_footprint(data, ref)
    if fp is None:
        return 0.0
    _, _, rot = _node_at3(fp)
    return rot


def _find_footprint(data: list, ref: str) -> list | None:
    """Return the footprint node for *ref*, preferring one with pads.

    A padless footprint carrying the same reference must not shadow the
    actual component during pad lookup; if every match is padless, keep
    the historical first-match fallback.
    """
    first_match = None
    for item in data:
        if not _is_list(item) or str(item[0]) != "footprint":
            continue
        for sub in item:
            if not _is_list(sub):
                continue
            if str(sub[0]) != "property":
                continue
            if len(sub) >= 3 and str(sub[1]) == "Reference":
                v = sub[2]
                val = _sym(v)
                if val == ref:
                    if first_match is None:
                        first_match = item
                    if any(_is_list(child) and str(child[0]) == "pad" for child in item):
                        return item
                    break
    return first_match


def _get_pad_name(pad_node: list) -> str:
    if len(pad_node) >= 2:
        v = pad_node[1]
        return _sym(v)
    return ""


def _pad_type(pad_node: list) -> str:
    """Return the pad type: ``thru_hole``, ``smd``, or ``connect``."""
    if len(pad_node) > 2:
        return str(pad_node[2])
    return ""


def _find_pad_node(
    data: list,
    ref: str,
    pad_name: str,
    layer: str | None = None,
    *,
    net: str | None = None,
) -> list | None:
    """Return the raw pad node for ``ref``/``pad_name``.

    When ``layer`` is given, only pads whose copper covers that layer
    are considered; when ``net`` is given, pads carrying that net are
    preferred (same logic as :func:`_find_pad_center`).
    """
    fp = _find_footprint(data, ref)
    if fp is None:
        return None
    nodes = _matching_pad_nodes(fp, pad_name, layer=layer, net=net)
    return nodes[0] if nodes else None


_ALL_COPPER = ("F.Cu", "B.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu")


def _pad_layers(pad_node: list) -> list[str]:
    """Return the list of layer names this pad is on, expanding ``*.Cu``."""
    layers: list[str] = []
    for sub in pad_node:
        if _is_list(sub) and str(sub[0]) == "layers" and len(sub) >= 2:
            for v in sub[1:]:
                name = _sym(v)
                if name == "*.Cu":
                    layers.extend(_ALL_COPPER)
                else:
                    layers.append(name)
    return layers


def _bbox_overlaps(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> bool:
    """True when two axis-aligned bboxes (minx, miny, maxx, maxy) overlap."""
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def _virtual_endpoint_on_pad(poly, xy: tuple[float, float] | None) -> bool:
    """True when a virtual endpoint lies on (or within 0.01 mm of) pad copper.

    Virtual endpoints have no real ``(ref, pad)`` identity the endpoint-pad
    exemption can match, so the same-net transit-pad exemption falls back to
    the endpoint coordinate and the pad polygon.  The 0.01 mm tolerance
    matches endpoint snapping onto the pad boundary.
    """
    if xy is None:
        return False
    try:
        x, y = float(xy[0]), float(xy[1])
        return float(poly.distance(Point(x, y))) <= 0.01
    except (TypeError, ValueError, IndexError):
        return False


def _same_net_part_of_endpoint(
    p_ref: str,
    pname: str,
    poly,
    req_ref: str,
    req_pad: str,
    end_bbox: tuple[float, float, float, float] | None,
) -> bool:
    """True when (``p_ref``, ``pname``, ``poly``) is part of the endpoint
    pad instance the route lands on.

    A THT custom terminal pad is declared as several sub-shapes (main
    pad + ``connect`` pad) whose centers differ, so a center-equality
    exemption misses the connect sub-shape and the router treats its own
    landing pad as an obstacle.  Sub-shapes of the same pad overlap the
    primary pad's bbox; a same-named edge-connector finger elsewhere on
    the board never overlaps it and stays a genuine obstacle.
    """
    if p_ref != req_ref or pname != req_pad:
        return False
    return end_bbox is not None and _bbox_overlaps(poly.bounds, end_bbox)


def _endpoint_union_bbox(
    same_net_pads: list,
    ref: str,
    pad_name: str,
    xy: tuple[float, float],
) -> tuple[float, float, float, float] | None:
    """Union bbox of every same-(``ref``, ``pad_name``) pad sub-shape
    covering the terminal point ``xy``.  The primary pad always contains
    its own center; its overlapping ``connect`` sibling joins the union
    (shares a bbox boundary), so the union covers the whole terminal
    instance and the sibling is exempted together with it."""
    parts = [
        poly.bounds
        for poly, _pl, r, n, _c in same_net_pads
        if r == ref
        and n == pad_name
        and poly.bounds[0] - 1e-6 <= xy[0] <= poly.bounds[2] + 1e-6
        and poly.bounds[1] - 1e-6 <= xy[1] <= poly.bounds[3] + 1e-6
    ]
    if not parts:
        return None
    return (
        min(b[0] for b in parts),
        min(b[1] for b in parts),
        max(b[2] for b in parts),
        max(b[3] for b in parts),
    )


def _validate_request_clearance(req: RouteRequest) -> None:
    """Validate an optional explicit clearance before any DRC lookup."""
    value = req.clearance
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RouteFailure(f"clearance must be a positive finite number, got {value!r}")
    if not math.isfinite(value) or value <= 0.0:
        raise RouteFailure(f"clearance must be a positive finite number, got {value!r}")


def _validate_request_edge_clearance(req: RouteRequest) -> None:
    """Validate an optional explicit board-edge clearance (0 is legal)."""
    value = req.edge_clearance
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RouteFailure(f"edge_clearance must be a non-negative finite number, got {value!r}")
    if not math.isfinite(value) or value < 0.0:
        raise RouteFailure(f"edge_clearance must be a non-negative finite number, got {value!r}")


def _pns_failure_detail(exc: PnsFailure) -> dict | None:
    """Structured detail for a PNS failure; marks board-edge exits."""
    text = str(exc).lower()
    if "edge.cuts" in text or "board outline" in text or "board shrunk" in text:
        return {
            "failure_kind": "board-edge",
            "constraint": "board_edge",
            "stage": "pns-board-edge",
        }
    return None


def _validate_virtual_endpoints(req: RouteRequest) -> None:
    """Validate the coordinate/layer pairing of virtual endpoints."""
    for label, xy, layer in (
        ("start", req.start_xy, req.start_layer),
        ("end", req.end_xy, req.end_layer),
    ):
        if xy is not None and layer is None:
            raise RouteFailure(f"{label}_layer is required when {label}_xy is set")
        if xy is None and layer is not None:
            raise RouteFailure(f"{label}_layer is only valid when {label}_xy is set")
        if xy is not None:
            if not isinstance(xy, (tuple, list)) or len(xy) != 2:
                raise RouteFailure(f"{label}_xy must be a 2-element [x, y] pair, got {xy!r}")
            try:
                values = tuple(float(value) for value in xy)
            except (TypeError, ValueError):
                raise RouteFailure(f"{label}_xy must be a finite [x, y] pair, got {xy!r}") from None
            if not all(math.isfinite(value) for value in values):
                raise RouteFailure(f"{label}_xy must be a finite [x, y] pair, got {xy!r}")


def _validate_virtual_endpoint_layers(data: list, req: RouteRequest) -> None:
    """Reject a virtual endpoint on a non-copper layer (silk, edge, ...)."""
    copper = {layer for layer in _pcb_layer_names(data) if layer.endswith(".Cu")}
    for label, xy, layer in (
        ("start", req.start_xy, req.start_layer),
        ("end", req.end_xy, req.end_layer),
    ):
        if xy is not None and layer not in copper:
            raise RouteFailure(
                f"{label}_layer {layer!r} is not a copper layer; copper layers are {sorted(copper)}"
            )


def _pad_layer_choice(
    data: list,
    ref: str,
    pad_name: str,
    layer_hint: str | None,
    *,
    net: str | None = None,
) -> str:
    """Copper layer for one real pad paired with a virtual endpoint.

    Mirrors the per-pad half of :func:`_resolve_layers`: an SMD/connect
    pad uses its fixed layer; a thru-hole pad prefers ``layer_hint`` and
    otherwise falls back to its first copper layer.  The pad-vs-pad
    shared-layer negotiation is irrelevant here because the other end is
    a coordinate that accepts any copper layer.  Net preference matches
    :func:`_matching_pad_nodes`, so a virtual/Steiner endpoint lands on a
    pad carrying the routed net rather than a netless/foreign same-name
    pad on another layer.
    """
    fp = _find_footprint(data, ref)
    if fp is None:
        raise RouteFailure(f"Pad {ref}/{pad_name} not found")
    nodes = _matching_pad_nodes(fp, pad_name, net=net)
    if not nodes:
        raise RouteFailure(f"Pad {ref}/{pad_name} not found")
    pcb_copper = [layer for layer in _pcb_layer_names(data) if layer.endswith(".Cu")]
    layers: list[str] = []
    has_tht = False
    for node in nodes:
        if _pad_type(node) == "thru_hole":
            has_tht = True
        for layer in _pad_layers(node):
            if layer.endswith(".Cu") and ".Mask" not in layer and layer not in layers:
                layers.append(layer)
    if has_tht:
        layers = [layer for layer in layers if layer in pcb_copper]
    if not layers:
        raise RouteFailure(f"Pad {ref}/{pad_name} has no copper layer")
    if not has_tht:
        return layers[0]
    if layer_hint and layer_hint in layers:
        return layer_hint
    return layers[0]


def _resolve_layers(
    data: list,
    req: RouteRequest,
) -> tuple[str, str]:
    """Auto-pick start/end copper layers from pad types and ``layer_hint``.

    For SMD/connect pads the layer is fixed by the pad itself (it has
    copper on exactly one copper layer).  For thru-hole pads (``*.Cu``)
    the router picks the best shared copper layer, preferring
    ``layer_hint`` when it is among the pad's copper layers.

    When a footprint declares several pads with the same name (edge
    connectors), the union of the net-matching (or, when no pad carries
    the request net, all valid) same-named pads' copper layers is used --
    a THT pad named ``3v3`` makes the pad flexible across all copper
    layers even if the first same-named pad is SMD.

    A virtual endpoint (``start_xy``/``end_xy``) is not a pad: its layer
    comes from the explicit ``start_layer``/``end_layer`` and the real
    end is resolved with :func:`_pad_layer_choice`.

    Returns ``(start_layer, end_layer)``.

    Raises :class:`RouteFailure` if either pad has no copper on any layer.
    When the two pads share no copper layer and ``layer_hint`` is neither
    pad's preferred layer, each pad falls back to its first available
    copper layer; the returned layers may then differ (staggered).
    """
    if req.start_xy is not None or req.end_xy is not None:
        if req.start_xy is not None:
            if req.start_layer is None:
                raise RouteFailure("start_layer is required when start_xy is set")
            start_layer = req.start_layer
        else:
            start_layer = _pad_layer_choice(data, req.ref_a, req.pad_a, req.layer_hint, net=req.net)
        if req.end_xy is not None:
            if req.end_layer is None:
                raise RouteFailure("end_layer is required when end_xy is set")
            end_layer = req.end_layer
        else:
            end_layer = _pad_layer_choice(data, req.ref_b, req.pad_b, req.layer_hint, net=req.net)
        return start_layer, end_layer

    fp_a = _find_footprint(data, req.ref_a)
    fp_b = _find_footprint(data, req.ref_b)
    if fp_a is None:
        raise RouteFailure(f"Pad {req.ref_a}/{req.pad_a} not found")
    if fp_b is None:
        raise RouteFailure(f"Pad {req.ref_b}/{req.pad_b} not found")

    # Collect same-named pad nodes (a footprint may declare several pads
    # with one name -- edge-connector fingers + a THT pad).  When one of
    # them carries the requested net, prefer only net-matching pads so a
    # netless/foreign same-number pad cannot dictate the route layer.
    a_nodes = _matching_pad_nodes(fp_a, req.pad_a, net=req.net)
    b_nodes = _matching_pad_nodes(fp_b, req.pad_b, net=req.net)
    if not a_nodes:
        raise RouteFailure(f"Pad {req.ref_a}/{req.pad_a} not found")
    if not b_nodes:
        raise RouteFailure(f"Pad {req.ref_b}/{req.pad_b} not found")

    # Union of copper layers across all same-named pads, and detect
    # whether any pad is THT (flexible) vs all SMD/connect (fixed).
    pcb_copper = [l for l in _pcb_layer_names(data) if l.endswith(".Cu")]
    a_layers: list[str] = []
    b_layers: list[str] = []
    a_has_tht = b_has_tht = False
    for node in a_nodes:
        if _pad_type(node) == "thru_hole":
            a_has_tht = True
        for l in _pad_layers(node):
            if l.endswith(".Cu") and ".Mask" not in l and l not in a_layers:
                a_layers.append(l)
    for node in b_nodes:
        if _pad_type(node) == "thru_hole":
            b_has_tht = True
        for l in _pad_layers(node):
            if l.endswith(".Cu") and ".Mask" not in l and l not in b_layers:
                b_layers.append(l)
    # Filter THT layers to PCB's actual copper layers.
    if a_has_tht:
        a_layers = [l for l in a_layers if l in pcb_copper]
    if b_has_tht:
        b_layers = [l for l in b_layers if l in pcb_copper]
    if not a_layers:
        raise RouteFailure(f"Pad {req.ref_a}/{req.pad_a} has no copper layer")
    if not b_layers:
        raise RouteFailure(f"Pad {req.ref_b}/{req.pad_b} has no copper layer")

    # A pad is "fixed" only when ALL same-named pads are SMD/connect.
    a_fixed = not a_has_tht
    b_fixed = not b_has_tht

    # Determine start layer.
    if a_fixed:
        start_layer = a_layers[0]
    elif req.layer_hint and req.layer_hint in a_layers:
        start_layer = req.layer_hint
    else:
        start_layer = None

    # Determine end layer.
    if b_fixed:
        end_layer = b_layers[0]
    elif req.layer_hint and req.layer_hint in b_layers:
        end_layer = req.layer_hint
    else:
        end_layer = None

    # For THT pads without a fixed layer, pick a shared copper layer.
    if start_layer is None or end_layer is None:
        shared = [l for l in a_layers if l in b_layers]
        if not shared:
            if start_layer is None:
                start_layer = (
                    req.layer_hint
                    if (req.layer_hint and req.layer_hint in a_layers)
                    else a_layers[0]
                )
            if end_layer is None:
                end_layer = (
                    req.layer_hint
                    if (req.layer_hint and req.layer_hint in b_layers)
                    else b_layers[0]
                )
        else:
            chosen = None
            if req.layer_hint and req.layer_hint in shared:
                chosen = req.layer_hint
            else:
                chosen = shared[0]
            if start_layer is None:
                start_layer = chosen
            if end_layer is None:
                end_layer = chosen

    return start_layer, end_layer


def _collect_pad_candidates(
    data: list,
    ref: str,
    pad_name: str,
    layer: str,
    *,
    net: str | None = None,
) -> list[
    tuple[
        tuple[float, float],  # world center (x, y)
        tuple[float, float],  # pad size (w, h)
        str | None,  # net
        frozenset[str],  # copper layers
        float,  # pad's own absolute board-space rotation (KiCad 10)
    ]
]:
    """Same-named pads on ``ref`` whose copper covers ``layer``.

    A footprint may declare several pads with one name (edge-connector
    fingers sharing a net, or a THT pad next to SMD fingers).  The
    first-declared pad may sit in a dead zone while a later one is
    trivially routable, so candidate routing tries every member; this
    helper lists them (order = declaration order, so the caller can
    rank by proximity itself).  When ``net`` is supplied and any
    same-named pad carries it, only valid net-matching pads remain (net
    preference is applied before the layer filter), so a route for
    ``net`` can never land on a different, unassigned or wrong-layer pad.
    """
    fp = _find_footprint(data, ref)
    if fp is None:
        return []
    fp_x, fp_y, fp_rot = _node_at3(fp)
    out: list[
        tuple[tuple[float, float], tuple[float, float], str | None, frozenset[str], float]
    ] = []
    for sub in _matching_pad_nodes(fp, pad_name, layer=layer, net=net):
        copper = frozenset(_pad_layers(sub))
        at = _get_sub(sub, "at")
        if at is None or len(at) < 3:
            continue
        try:
            px, py = float(at[1]), float(at[2])
        except (TypeError, ValueError):
            continue
        wx, wy = _rotate(px, py, fp_rot)
        # Per-candidate size: the candidate's OWN ``size`` node, NOT the
        # first same-named pad's (that is what _find_pad_size returns).
        size: tuple[float, float] | None = None
        size_sub = _get_sub(sub, "size")
        if size_sub is not None and len(size_sub) >= 3:
            try:
                size = (float(size_sub[1]), float(size_sub[2]))
            except (TypeError, ValueError):
                size = None
        # Per-candidate rotation: the candidate's OWN ``at[3]`` (absolute
        # board-space in KiCad 10), matching its own size above.
        _, _, rot = _node_at3(sub)
        out.append(((fp_x + wx, fp_y + wy), size, _get_net(sub), copper, rot))
    return out


def _rank_pad_candidates(
    candidates: list[
        tuple[tuple[float, float], tuple[float, float], str | None, frozenset[str], float]
    ],
    near: tuple[float, float] | None,
) -> list[tuple[tuple[float, float], tuple[float, float], str | None, frozenset[str], float]]:
    """Same-named pad candidates, closest-to-``near`` first.

    ``near`` is the opposite endpoint's world center.  Pads closer to
    the counterpart need less track and generally route more easily
    (a THT pad next to the connector wins over a far SMD finger).
    Ties keep declaration order (stable sort).
    """
    return sorted(
        candidates,
        key=lambda c: (
            (c[0][0] - near[0]) ** 2 + (c[0][1] - near[1]) ** 2 if near is not None else 0.0
        ),
    )


def _same_net_pad_polygons(
    data: list,
    net: str,
    *,
    cancel: CancelToken | None = None,
) -> list[tuple[object, frozenset[str], str, str, tuple[float, float]]]:
    """Return ``(world polygon, copper layers, ref, pad name, world center)``
    for every pad carrying ``net``.

    The world model drops same-net copper so the route can land on its
    own endpoint pads; the router re-adds those pads here as *transit*
    obstacles -- a track may terminate on a pad, never run across its
    copper (a track through a thru-hole pad's hole is cut by the drill,
    and a via on a pad face is a DFM defect).  Geometry mirrors
    :func:`kcaa.router.world_model._pad_obstacle`.

    The world center lets callers distinguish the *endpoint pad instance*
    from other same-named pads by geometry -- two pads on the same net
    can share ``(ref, pad name)`` (edge connectors with multiple
    ``3v3`` fingers), so name-based skip would wrongly exempt every
    same-named pad.
    """
    out: list[tuple[object, frozenset[str], str, str, tuple[float, float]]] = []
    pads = 0
    for item in data:
        check_cancel(cancel, "world-model")
        if not _is_list(item) or str(item[0]) != "footprint":
            continue
        fp_x, fp_y, fp_rot = _node_at3(item)
        # Footprint identity comes from the ``(property "Reference" ...)``
        # node, the form KiCad 10 writes.
        ref = _footprint_ref(item) or ""
        for sub in item:
            if not _is_list(sub) or str(sub[0]) != "pad":
                continue
            pads += 1
            if pads % 64 == 0:
                check_cancel(cancel, "world-model")
            if _get_net(sub) != net:
                continue
            if len(sub) > 2 and str(sub[2]) == "np_thru_hole":
                continue  # bare mechanical hole -- no copper to protect
            players = _pad_layers(sub)
            if not players:
                continue
            size = _get_sub(sub, "size")
            if size is None or len(size) < 3:
                continue
            try:
                pw, ph = float(size[1]), float(size[2])
            except (TypeError, ValueError):
                continue
            at = _get_sub(sub, "at")
            if at is None or len(at) < 3:
                continue
            try:
                lx, ly = float(at[1]), float(at[2])
            except (TypeError, ValueError):
                continue
            wx_off, wy_off = _rotate(lx, ly, fp_rot)
            wx, wy = fp_x + wx_off, fp_y + wy_off
            hw, hh = pw / 2.0, ph / 2.0
            rad = math.radians(fp_rot)
            c, s = math.cos(rad), math.sin(rad)
            corners = [
                (c * -hw + s * -hh, -s * -hw + c * -hh),
                (c * hw + s * -hh, -s * hw + c * -hh),
                (c * hw + s * hh, -s * hw + c * hh),
                (c * -hw + s * hh, -s * -hw + c * hh),
            ]
            poly = Polygon([(wx + cx, wy + cy) for cx, cy in corners])
            if poly.is_empty or not poly.is_valid:
                continue
            out.append((poly, frozenset(players), ref, _get_pad_name(sub), (wx, wy)))
    return out


# ---------------------------------------------------------------------------
# DRC defaults (lightweight: read the netclass table from the .kicad_pro)
# ---------------------------------------------------------------------------


def _default_track_width(pcb_path: str, net: str) -> float:
    """Resolve track width for ``net`` from the project's netclass settings.

    Reads the matching ``.kicad_pro`` and looks up the netclass that
    ``net`` belongs to (via ``netclass_patterns``). Returns that netclass's
    ``track_width``.

    Raises:
        ProFileMissing: No ``.kicad_pro`` in or above ``pcb_path`` -- pass
            ``RouteRequest(width=...)`` explicitly to skip DRC lookup.
        ProFileMalformed: The ``.kicad_pro`` exists but cannot be parsed or
            lacks the expected structure.
        NetClassUnresolved: The net does not match any netclass pattern and
            there is no ``Default`` netclass to fall back to.
    """
    import json

    pro_path = _project_file_for(pcb_path)
    if pro_path is None or not os.path.exists(pro_path):
        raise ProFileMissing(pcb_path)
    try:
        with open(pro_path, encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        raise ProFileMalformed(pro_path, f"invalid JSON: {exc}") from exc
    except OSError as exc:
        raise ProFileMalformed(pro_path, f"cannot read: {exc}") from exc
    if not isinstance(data, dict):
        raise ProFileMalformed(pro_path, "top-level JSON is not an object")
    nc_widths = _netclass_track_widths(data)
    assignments = _net_to_netclass(data)
    nc = _resolve_netclass(net, assignments)
    if nc is not None and nc in nc_widths:
        return nc_widths[nc]
    if "Default" in nc_widths:
        return nc_widths["Default"]
    raise NetClassUnresolved(net, pro_path)


def _invalid_design_rule_value(rules: dict, pro_path: str) -> str | None:
    """Return a malformed-project description for an invalid numeric rule."""
    from kcaa.utils.pcb_design_rules import _DESIGN_RULE_FIELD_MAP

    for key in _DESIGN_RULE_FIELD_MAP.values():
        if key not in rules:
            continue
        value = rules[key]
        valid = not isinstance(value, bool) and (
            (isinstance(value, int) and value >= 0)
            or (isinstance(value, float) and math.isfinite(value) and value >= 0)
        )
        if not valid:
            return (
                f"{pro_path}: board.design_settings.rules.{key} "
                f"is not a non-negative finite number: {value!r}"
            )
    return None


def _project_file_parse_error(pcb_path: str) -> str | None:
    """Describe an unreadable/malformed existing ``.kicad_pro``.

    Returns ``None`` only when no project file exists, or when the project
    parses as a JSON object with absent or well-formed nested board sections.
    Explicitly ``null``/non-object nested sections and non-numeric known
    design-rule values are malformed and must fail loudly instead of falling
    back to explicit clearance.
    """
    pro_path = _project_file_for(pcb_path)
    if pro_path is None or not os.path.exists(pro_path):
        return None
    try:
        with open(pro_path, encoding="utf-8") as f:
            data = json.load(f)
    except UnicodeDecodeError as exc:
        return f"{pro_path}: invalid UTF-8: {exc}"
    except json.JSONDecodeError as exc:
        return f"{pro_path}: invalid JSON: {exc}"
    except OSError as exc:
        return f"{pro_path}: cannot read: {exc}"
    if not isinstance(data, dict):
        return f"{pro_path}: top-level JSON is not an object"
    if "board" not in data:
        return None
    board = data["board"]
    if not isinstance(board, dict):
        return f"{pro_path}: board is not an object"
    if "design_settings" not in board:
        return None
    design_settings = board["design_settings"]
    if not isinstance(design_settings, dict):
        return f"{pro_path}: board.design_settings is not an object"
    if "rules" not in design_settings:
        return None
    rules = design_settings["rules"]
    if not isinstance(rules, dict):
        return f"{pro_path}: board.design_settings.rules is not an object"
    return _invalid_design_rule_value(rules, pro_path)


def _default_clearance(pcb_path: str, net: str | None = None) -> float:
    """Resolve minimum clearance from the board's effective design rules.

    When the board's ``min_clearance`` is 0.0 (which is common -- KiCad
    leaves it at 0 and relies on net class rules) this falls back to the
    clearance of the matching net class.  If no net class matches, uses
    the Default net class clearance (0.2 mm fallback).

    Raises:
        DesignRulesUnavailable: Rules cannot be read; ``min_clearance`` is
            not set.
    """
    try:
        from kcaa.utils.pcb_design_rules import get_effective_design_rules_from_file
    except ImportError as exc:
        raise DesignRulesUnavailable(f"pcb_design_rules module not importable: {exc}") from exc
    try:
        rules = get_effective_design_rules_from_file(pcb_path)
    except Exception as exc:
        raise DesignRulesUnavailable(f"failed to read design rules from {pcb_path}: {exc}") from exc
    design_rules = rules.get("design_rules") if isinstance(rules, dict) else None
    if not isinstance(design_rules, dict):
        raise DesignRulesUnavailable("design rules response is missing the design_rules section")
    v = design_rules.get("min_clearance")
    if v is None:
        raise DesignRulesUnavailable("design rules do not contain min_clearance")
    try:
        clr = float(v)
    except (TypeError, ValueError) as exc:
        raise DesignRulesUnavailable(f"min_clearance is not numeric: {v!r}") from exc

    # When the board's global min_clearance is 0.0, fall back to
    # the net class clearance for the requested net.
    if clr < 0.001 and net is not None:
        net_clr = _netclass_clearance(pcb_path, net)
        if net_clr > 0.0:
            clr = net_clr
    return clr


def _project_file_for(pcb_path: str) -> str | None:
    """Return the owning ``.kicad_pro`` for *pcb_path*, or ``None``.

    Uses the canonical upward search so boards nested below the project
    root resolve to the real project instead of a sibling-stem guess.
    """
    from kcaa.utils.project_resolution import find_project_file

    return find_project_file(pcb_path)


def _netclass_track_widths(data: dict) -> dict[str, float]:
    """Read netclass track widths from the JSON project file.

    Returns ``{netclass_name: track_width}``.
    """
    out: dict[str, float] = {}
    ns = data.get("net_settings", {}) if isinstance(data, dict) else {}
    classes = ns.get("classes", []) if isinstance(ns, dict) else []
    for c in classes:
        if not isinstance(c, dict):
            continue
        name = c.get("name")
        tw = c.get("track_width")
        if isinstance(name, str) and isinstance(tw, int | float):
            out[name] = float(tw)
    return out


def _netclass_clearances(data: dict) -> dict[str, float]:
    """Read netclass clearances from the JSON project file.

    Returns ``{netclass_name: clearance}``.
    """
    out: dict[str, float] = {}
    ns = data.get("net_settings", {}) if isinstance(data, dict) else {}
    classes = ns.get("classes", []) if isinstance(ns, dict) else []
    for c in classes:
        if not isinstance(c, dict):
            continue
        name = c.get("name")
        clr = c.get("clearance")
        if isinstance(name, str) and isinstance(clr, int | float):
            out[name] = float(clr)
    return out


def _netclass_clearance(pcb_path: str, net: str) -> float:
    """Resolve clearance for ``net`` from the project's netclass settings.

    Falls back to the Default netclass clearance (0.2 mm) if the net
    cannot be matched to a specific netclass.
    """
    import json

    pro_path = _project_file_for(pcb_path)
    if pro_path is None or not os.path.exists(pro_path):
        return 0.2
    try:
        with open(pro_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return 0.2
    if not isinstance(data, dict):
        return 0.2
    clrs = _netclass_clearances(data)
    assignments = _net_to_netclass(data)
    nc = _resolve_netclass(net, assignments)
    if nc is not None and nc in clrs:
        return clrs[nc]
    if "Default" in clrs:
        return clrs["Default"]
    return 0.2


def _default_via_params(data: dict, net: str) -> tuple[float, float]:
    """Read via_diameter and via_drill from ``net``'s netclass.

    Falls back to Default netclass, then ``(0.6, 0.3)``.
    """
    ns = data.get("net_settings", {}) if isinstance(data, dict) else {}
    classes = ns.get("classes", []) if isinstance(ns, dict) else []
    assignments = _net_to_netclass(data)
    nc_name = _resolve_netclass(net, assignments)

    # Read via params from all classes, indexed by name.
    via_params: dict[str, tuple[float, float]] = {}
    for c in classes:
        if not isinstance(c, dict):
            continue
        name = c.get("name")
        if not isinstance(name, str):
            continue
        vd = c.get("via_diameter")
        vr = c.get("via_drill")
        if vd is not None and vr is not None:
            try:
                via_params[name] = (float(vd), float(vr))
            except (TypeError, ValueError):
                continue

    if nc_name is not None and nc_name in via_params:
        return via_params[nc_name]
    if "Default" in via_params:
        return via_params["Default"]
    return 0.6, 0.3


def _resolve_via_diameter(pcb_path: str, net: str) -> float:
    """Resolve via diameter from ``net``'s netclass.

    If the ``.kicad_pro`` is missing or unreadable, returns 0.6 mm.
    """
    import json

    pro_path = _project_file_for(pcb_path)
    if pro_path is None or not os.path.exists(pro_path):
        return 0.6
    try:
        with open(pro_path, encoding="utf-8") as f:
            data = json.load(f)
        vd, _ = _default_via_params(data, net)
        return vd
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return 0.6


def _resolve_via_drill(pcb_path: str, net: str) -> float:
    """Resolve via drill from ``net``'s netclass.

    If the ``.kicad_pro`` is missing or unreadable, returns 0.3 mm.
    """
    import json

    pro_path = _project_file_for(pcb_path)
    if pro_path is None or not os.path.exists(pro_path):
        return 0.3
    try:
        with open(pro_path, encoding="utf-8") as f:
            data = json.load(f)
        _, vr = _default_via_params(data, net)
        return vr
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return 0.3
        return 0.3
    try:
        with open(pro_path, encoding="utf-8") as f:
            data = json.load(f)
        _, vr = _default_via_params(data)
        return vr
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return 0.3


def _net_to_netclass(data: dict) -> dict[str, str]:
    """Read net->netclass assignments from the JSON project file.

    KiCad's project file uses ``netclass_patterns`` with a ``pattern`` glob --
    a net belongs to the first matching pattern's netclass. This is a
    glob-style match (we use ``fnmatch`` for ``*`` and ``?`` wildcards).
    """

    out: dict[str, str] = {}
    ns = data.get("net_settings", {}) if isinstance(data, dict) else {}
    patterns = ns.get("netclass_patterns", []) if isinstance(ns, dict) else []
    # Build list of (pattern, netclass).
    pat_list: list[tuple[str, str]] = []
    for p in patterns:
        if not isinstance(p, dict):
            continue
        nc = p.get("netclass")
        pat = p.get("pattern")
        if isinstance(nc, str) and isinstance(pat, str):
            pat_list.append((pat, nc))
    # We also support an explicit "nets" table if present (newer KiCad).
    nets = ns.get("nets", []) if isinstance(ns, dict) else []
    for n in nets:
        if not isinstance(n, dict):
            continue
        name = n.get("name")
        nc = n.get("netclass") or n.get("class")
        if isinstance(name, str) and isinstance(nc, str):
            out[name] = nc
    # Resolve patterns into explicit per-net entries.
    # (Net names that are not in the explicit table are resolved here.)
    # The caller will look up by net name; for resolution we need to know
    # the set of net names -- but for our purposes (looking up a single
    # net by name) the explicit table is enough. We expose the patterns
    # so a higher layer can resolve ambiguous names. For now, expose
    # ``out`` as the per-net map and also a fallback: if the net is not
    # in ``out``, the caller checks the patterns directly. To keep the
    # API simple, we store the pattern list globally in this function's
    # closure via a small cache on the returned dict.
    if pat_list:
        out.setdefault("__patterns__", None)  # sentinel
        out["__patterns__"] = pat_list  # type: ignore[assignment]
    return out


def _resolve_netclass(net: str, assignments: dict[str, str]) -> str | None:
    """Return the netclass for ``net`` (explicit assignment or pattern)."""
    if net in assignments and net != "__patterns__":
        return assignments[net]
    patterns = assignments.get("__patterns__")
    if patterns:
        import fnmatch

        for pat, nc in patterns:
            if fnmatch.fnmatchcase(net, pat):
                return nc
    return None


# ---------------------------------------------------------------------------
# Local S-expression helpers (mirror world_model.py style)
# ---------------------------------------------------------------------------


def _is_list(v) -> bool:
    return isinstance(v, list) and len(v) > 0


def _get_sub(node: list, tag: str):
    for sub in node:
        if _is_list(sub) and str(sub[0]) == tag:
            return sub
    return None


def _find_section(data: list, tag: str) -> list:
    """Return all subnodes whose head is ``tag``."""
    out = []
    for item in data:
        if _is_list(item) and str(item[0]) == tag:
            out.append(item)
    return out


def _node_at3(node: list) -> tuple[float, float, float]:
    sub = _get_sub(node, "at")
    if sub is None or len(sub) < 3:
        return 0.0, 0.0, 0.0
    try:
        x, y = float(sub[1]), float(sub[2])
        rot = float(sub[3]) if len(sub) >= 4 else 0.0
    except (TypeError, ValueError):
        return 0.0, 0.0, 0.0
    return x, y, rot


def _rotate(x: float, y: float, deg: float) -> tuple[float, float]:
    """Rotate (x, y) by ``deg`` (CCW-positive on screen, KiCad PCB convention).

    A positive KiCad file rotation is counter-clockwise on screen
    (0=right, 90=up, 180=left, 270=down), i.e. the -deg rotation in y-up
    math.  Substituting cos(-d) = cos(d), sin(-d) = -sin(d) into the
    standard CCW matrix gives:

        x' =  x*cos(d) + y*sin(d)
        y' = -x*sin(d) + y*cos(d)

    This matches the formula used by
    :func:`kcaa.utils.pcb_board_utils.get_fp_courtyard_bbox` and other
    PCB geometry helpers in the codebase.
    """
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    return c * x + s * y, -s * x + c * y
