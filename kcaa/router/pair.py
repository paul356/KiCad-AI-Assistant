"""
Differential-pair routing: one corridor centreline, two coupled offsets.

Construction
------------

1. **One corridor.**  The pair is routed as a single centreline between the
   midpoints of its two pad stations, through the existing
   :func:`kcaa.router.route_engine.route_engine` search with the corridor
   inflated to the pair envelope (``2 * width + gap``).  The pair's own
   nets are removed from the obstacle set — the pair is one copper object —
   and every completed leg is handed to later legs as a single
   :func:`kcaa.router.world_model.pair_corridor_obstacle`.
2. **Two offsets.**  The centreline expands into two traces at
   ``(width + gap) / 2`` from the axis, so the edge-to-edge gap is exactly
   ``gap``.  Interior corners are tangent fillets on the centreline
   (:func:`kcaa.router.router._chain_fillet_arc`); each trace then follows
   a concentric arc about the same fillet centre — true cocircular corners,
   emitted through the existing :class:`OutputArc` 3-point form.  A corner
   too short for a fillet falls back to the constant-gap sharp join (outer
   arc about the vertex, inner miter).
3. **Neck-down.**  Straight fanout segments join each pad centre to its
   offset start/end; the pair is not at the target gap only there.
4. **Paired vias.**  A layer change places both vias at one station,
   separated perpendicular to the pair axis so their edge-to-edge via gap
   is ``via_gap``; both are validated together with
   :func:`kcaa.router.via_check.check_vias`.

Endpoint convention
-------------------

The tool signature names one pad per net: ``ref_p``/``pad_p`` is the P-net
pad on the **start** footprint and ``ref_n``/``pad_n`` the N-net pad on the
**end** footprint.  The partner at each station is the pad on that
footprint carrying the other net, closest to the named pad.  A station
without both nets is a hard failure — no partner is invented.

Failures
--------

:class:`PairRouteFailure` subclasses :class:`RouteFailure` and
:class:`PairCorridorFailure` subclasses the engine's ``PnsFailure``, so a
pair failure joins the existing failure family and the tool layer renders
its evidence.  Cancellation raises ``RouteCancelled``, which is not a
routing failure.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from shapely.geometry import LineString, MultiLineString

from kcaa.router.length import (
    arc_length_mm,
    measure_net,
    net_polylines,
    read_stackup,
)
from kcaa.router.path_postprocess import OutputArc, OutputSegment, OutputVia
from kcaa.router.pns.direction45 import ArcSeg
from kcaa.router.route_engine import PnsFailure, _audit_final_copper, route_engine
from kcaa.router.router import (
    RouteFailure,
    _anchor_pos,
    _chain_fillet_arc,
    _default_clearance,
    _default_track_width,
    _find_footprint,
    _get_net,
    _get_pad_name,
    _node_at3,
    _pad_layers,
    _resolve_via_diameter,
    _resolve_via_drill,
    _rotate,
    _waypoint_soft_end,
)
from kcaa.router.via_check import ProposedVia, check_vias
from kcaa.router.world_model import (
    Obstacle,
    build_world_model,
    pair_corridor_obstacle,
)
from kcaa.utils.cancellation import CancelToken, check_cancel
from kcaa.utils.net_pairs import load_net_settings, resolve_net_classes
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.project_resolution import find_project_file

__all__ = [
    "PairCorridorFailure",
    "PairRouteFailure",
    "PairRouteRequest",
    "PairRouteResult",
    "couple_metrics",
    "pair_anchors",
    "pair_endpoint_pads",
    "pair_skew_from_file",
    "route_diff_pair",
]


class PairRouteFailure(RouteFailure):
    """A differential pair could not be routed.

    Joins the routing failure family: the tool layer renders its evidence
    and writes nothing.  ``last_path`` carries the pair centreline (or the
    offset being built) at the failure point.
    """


class PairCorridorFailure(PnsFailure, RouteFailure):
    """The corridor search (existing PNS engine) failed for the pair.

    Joins both families: it is an engine failure (``PnsFailure``) *and* a
    routing failure the tool layer already renders evidence for
    (``RouteFailure``), so it can never escape as a bare exception.
    """


# Offset corners need a fillet radius larger than the half pair spacing so
# the inner offset radius stays positive even after the leg-length cap.
_FILLET_EXTRA_MM = 0.05
_MIN_OFFSET_RADIUS_MM = 1e-6
# Coupled-sample spacing / distance classification tolerance for the audit.
_COUPLE_SAMPLE_MM = 0.05
_COUPLE_TOL_MM = 0.01
# Arc sampling used for audit/coupling polylines.
_ARC_SAMPLES = 64


@dataclass
class PairRouteRequest:
    """A differential-pair routing request (see the module docstring)."""

    pcb_path: str
    ref_p: str
    pad_p: str
    ref_n: str
    pad_n: str
    net_p: str
    net_n: str
    width: float | None = None
    gap: float | None = None
    via_gap: float | None = None
    max_uncoupled_mm: float | None = None
    layer_hint: str | None = None
    waypoints: list[dict] = field(default_factory=list)


@dataclass
class PairRouteResult:
    """Successful pair route, ready for the tool's single write."""

    segments: list[OutputSegment] = field(default_factory=list)
    arcs: list[OutputArc] = field(default_factory=list)
    vias: list[OutputVia] = field(default_factory=list)
    moved_pairs: list = field(default_factory=list)
    layers_used: list[str] = field(default_factory=list)
    waypoint_violated: bool = False
    violated_waypoints: list[tuple[float, float]] = field(default_factory=list)
    via_sites: list[dict] = field(default_factory=list)
    p_points: list[tuple[float, float]] = field(default_factory=list)
    n_points: list[tuple[float, float]] = field(default_factory=list)
    centre_points: list[tuple[float, float]] = field(default_factory=list)
    anchors: list[tuple[float, float]] = field(default_factory=list)
    start: tuple[float, float] = (0.0, 0.0)
    end: tuple[float, float] = (0.0, 0.0)
    width: float = 0.0
    gap: float = 0.0
    via_gap: float = 0.0
    width_source: str = ""
    gap_source: str = ""
    via_gap_source: str = ""
    length_p_mm: float = 0.0
    length_n_mm: float = 0.0
    skew_mm: float = 0.0
    coupled_mm: float = 0.0
    uncoupled_mm: float = 0.0
    coupled_ratio: float = 0.0
    uncoupled_side: str = "p"
    measured_gap_mm: float | None = None
    max_uncoupled_mm: float | None = None


@dataclass(frozen=True)
class _Pad:
    ref: str
    number: str
    x: float
    y: float
    net: str
    layers: frozenset[str]


@dataclass(frozen=True)
class _Station:
    pos: tuple[float, float]
    layer: str
    kind: str  # "start" | "end" | "waypoint" | "via"
    via_from: str | None = None
    via_to: str | None = None


@dataclass
class _Leg:
    layer: str
    points: list[tuple[float, float]]
    moved_pairs: list = field(default_factory=list)
    moved_ids: set[int] = field(default_factory=set)


@dataclass
class _Offsets:
    layer: str
    p_segments: list[OutputSegment]
    p_arcs: list[OutputArc]
    p_points: list[tuple[float, float]]
    n_segments: list[OutputSegment]
    n_arcs: list[OutputArc]
    n_points: list[tuple[float, float]]


# ---------------------------------------------------------------------------
# Small geometry helpers
# ---------------------------------------------------------------------------


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _unit(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = math.hypot(dx, dy)
    if n < 1e-12:
        return (1.0, 0.0)
    return (dx / n, dy / n)


def _normal(u: tuple[float, float], side: float) -> tuple[float, float]:
    """Unit normal on ``side`` (+1 = left of travel, -1 = right)."""
    return (-u[1] * side, u[0] * side)


def _shift(p: tuple[float, float], n: tuple[float, float], distance: float) -> tuple[float, float]:
    return (p[0] + n[0] * distance, p[1] + n[1] * distance)


def _dedupe(points: list[tuple[float, float]], tol: float = 1e-6) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for point in points:
        pt = (float(point[0]), float(point[1]))
        if not out or _dist(out[-1], pt) > tol:
            out.append(pt)
    return out


def _rotate_vec(v: tuple[float, float], angle: float) -> tuple[float, float]:
    c, s = math.cos(angle), math.sin(angle)
    return (v[0] * c - v[1] * s, v[0] * s + v[1] * c)


def _signed_turn(u_in: tuple[float, float], u_out: tuple[float, float]) -> float:
    """Signed angle from ``u_in`` to ``u_out`` in ``(-pi, pi]``."""
    cross = u_in[0] * u_out[1] - u_in[1] * u_out[0]
    dot = u_in[0] * u_out[0] + u_in[1] * u_out[1]
    return math.atan2(cross, dot)


def _arc_sweep_about(
    centre: tuple[float, float], start: tuple[float, float], end: tuple[float, float]
) -> float:
    """Signed sweep from *start* to *end* about *centre* in ``(-pi, pi]``."""
    v0 = (start[0] - centre[0], start[1] - centre[1])
    v1 = (end[0] - centre[0], end[1] - centre[1])
    return math.atan2(v0[0] * v1[1] - v0[1] * v1[0], v0[0] * v1[0] + v0[1] * v1[1])


def _sample_arc(
    centre: tuple[float, float],
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
    samples: int = _ARC_SAMPLES,
) -> list[tuple[float, float]]:
    """Sample an arc through ``mid`` on its real circle (never the chord)."""
    try:
        seg = ArcSeg(start=start, mid=mid, end=end, radius=0.0)
        centre_calc = seg.center()
    except ValueError:
        return [start, end]
    radius = _dist(centre_calc, start)
    if radius <= 0:
        return [start, end]
    seg = ArcSeg(start=start, mid=mid, end=end, radius=radius)
    return seg.as_polyline(n=max(2, samples))


# ---------------------------------------------------------------------------
# Numeric / pad resolution
# ---------------------------------------------------------------------------


def _numeric_param(name: str, value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise PairRouteFailure(f"{name} must be a number, not a boolean.")
    if not isinstance(value, int | float):
        raise PairRouteFailure(f"{name} must be a number, got {type(value).__name__}.")
    number = float(value)
    if not math.isfinite(number):
        raise PairRouteFailure(f"{name} must be a finite number.")
    if number < 0:
        raise PairRouteFailure(f"{name} must not be negative.")
    return number


def _netclass_number(pcb_path: str, net: str, field_name: str) -> float | None:
    """Read one numeric netclass field for *net* (``Default`` fallback)."""
    pro_path = find_project_file(pcb_path)
    if pro_path is None:
        return None
    settings = load_net_settings(pro_path)
    if settings is None:
        return None
    net_to_class = resolve_net_classes(settings, [net])
    class_name = net_to_class.get(net) or "Default"
    for entry in settings.get("classes", []):
        if not isinstance(entry, dict) or entry.get("name") != class_name:
            continue
        value = entry.get(field_name)
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return float(value)
    return None


def _pad_lookup(data: list, ref: str, number: str) -> list[_Pad]:
    fp = _find_footprint(data, ref)
    if fp is None:
        return []
    fp_x, fp_y, fp_rot = _node_at3(fp)
    out: list[_Pad] = []
    for sub in fp:
        if not (isinstance(sub, list) and sub and str(sub[0]) == "pad"):
            continue
        if _get_pad_name(sub) != number:
            continue
        at = None
        for item in sub:
            if isinstance(item, list) and item and str(item[0]) == "at":
                at = item
                break
        if at is None or len(at) < 3:
            continue
        try:
            lx, ly = float(at[1]), float(at[2])
        except (TypeError, ValueError):
            continue
        ox, oy = _rotate(lx, ly, fp_rot)
        net = _get_net(sub)
        layers = frozenset(_pad_layers(sub))
        if net is None or not layers:
            continue
        out.append(
            _Pad(
                ref=ref,
                number=number,
                x=fp_x + ox,
                y=fp_y + oy,
                net=net,
                layers=layers,
            )
        )
    return out


def _pad_at(data: list, ref: str, number: str) -> _Pad:
    matches = _pad_lookup(data, ref, number)
    if not matches:
        raise PairRouteFailure(f"Pad {ref}/{number} not found or has no copper.")
    return matches[0]


def _partner_pad(data: list, ref: str, other_net: str, near: tuple[float, float]) -> _Pad:
    fp = _find_footprint(data, ref)
    if fp is None:
        raise PairRouteFailure(f"Footprint {ref!r} not found.")
    fp_x, fp_y, fp_rot = _node_at3(fp)
    best: _Pad | None = None
    for sub in fp:
        if not (isinstance(sub, list) and sub and str(sub[0]) == "pad"):
            continue
        if _get_net(sub) != other_net:
            continue
        at = None
        for item in sub:
            if isinstance(item, list) and item and str(item[0]) == "at":
                at = item
                break
        if at is None or len(at) < 3:
            continue
        try:
            lx, ly = float(at[1]), float(at[2])
        except (TypeError, ValueError):
            continue
        ox, oy = _rotate(lx, ly, fp_rot)
        layers = frozenset(_pad_layers(sub))
        if not layers:
            continue
        pad = _Pad(
            ref=ref,
            number=_get_pad_name(sub),
            x=fp_x + ox,
            y=fp_y + oy,
            net=other_net,
            layers=layers,
        )
        if best is None or _dist((pad.x, pad.y), near) < _dist((best.x, best.y), near):
            best = pad
    if best is None:
        raise PairRouteFailure(
            f"No pad on net {other_net!r} found on footprint {ref!r}; a "
            "differential-pair station needs both nets on the same footprint."
        )
    return best


def _resolve_pads(data: list, req: PairRouteRequest) -> tuple[_Pad, _Pad, _Pad, _Pad]:
    """Return ``(p_start, p_end, n_start, n_end)``."""
    if req.net_p == req.net_n:
        raise PairRouteFailure(f"net_p and net_n must differ (both are {req.net_p!r}).")
    if req.ref_p == req.ref_n:
        raise PairRouteFailure(
            "ref_p and ref_n name the same footprint; a pair needs two "
            "stations (one P station and one N station)."
        )
    p_start = _pad_at(data, req.ref_p, req.pad_p)
    if p_start.net != req.net_p:
        raise PairRouteFailure(
            f"Pad {req.ref_p}/{req.pad_p} is on net {p_start.net!r}, not net_p {req.net_p!r}."
        )
    n_end = _pad_at(data, req.ref_n, req.pad_n)
    if n_end.net != req.net_n:
        raise PairRouteFailure(
            f"Pad {req.ref_n}/{req.pad_n} is on net {n_end.net!r}, not net_n {req.net_n!r}."
        )
    n_start = _partner_pad(data, req.ref_p, req.net_n, (p_start.x, p_start.y))
    p_end = _partner_pad(data, req.ref_n, req.net_p, (n_end.x, n_end.y))
    return p_start, p_end, n_start, n_end


def pair_endpoint_pads(
    req: PairRouteRequest, *, data: list | None = None
) -> tuple[tuple[str, str], tuple[str, str], tuple[str, str], tuple[str, str]]:
    """Resolve the four endpoint pad keys ``(p_start, p_end, n_start, n_end)``.

    Uses the same station/partner-pad resolution as :func:`route_diff_pair`
    (:func:`_resolve_pads`), so callers outside the pair engine (the
    connectivity/contact guards) never reimplement it.  Each key is
    ``(ref, pad_number)``.  Raises :class:`PairRouteFailure` when a station
    pad or partner pad cannot be resolved, exactly as routing does.
    """
    tree = data if data is not None else load_pcb(req.pcb_path)
    p_start, p_end, n_start, n_end = _resolve_pads(tree, req)
    return (
        (p_start.ref, p_start.number),
        (p_end.ref, p_end.number),
        (n_start.ref, n_start.number),
        (n_end.ref, n_end.number),
    )


def _resolve_width(req: PairRouteRequest, net: str) -> tuple[float, str]:
    explicit = _numeric_param("width", req.width)
    if explicit is not None:
        return explicit, "explicit"
    netclass = _netclass_number(req.pcb_path, net, "diff_pair_width")
    if netclass is not None:
        return netclass, "netclass:diff_pair_width"
    return _default_track_width(req.pcb_path, net), "netclass:track_width"


def _resolve_gap(req: PairRouteRequest, net: str) -> tuple[float, str]:
    explicit = _numeric_param("gap", req.gap)
    if explicit is not None:
        return explicit, "explicit"
    netclass = _netclass_number(req.pcb_path, net, "diff_pair_gap")
    if netclass is not None:
        return netclass, "netclass:diff_pair_gap"
    return _default_clearance(req.pcb_path, net=net), "design_rules:clearance"


def _resolve_via_gap(req: PairRouteRequest, net: str, gap: float) -> tuple[float, str]:
    explicit = _numeric_param("via_gap", req.via_gap)
    if explicit is not None:
        return explicit, "explicit"
    netclass = _netclass_number(req.pcb_path, net, "diff_pair_via_gap")
    if netclass is not None:
        return netclass, "netclass:diff_pair_via_gap"
    return gap, "gap"


def _board_copper_layers(data: list) -> list[str]:
    for item in data:
        if not (isinstance(item, list) and item and str(item[0]) == "layers"):
            continue
        out: list[str] = []
        for entry in item[1:]:
            if isinstance(entry, list) and len(entry) >= 2:
                name = str(entry[1])
                if name.endswith(".Cu") and not name.startswith("*"):
                    out.append(name)
        return out
    return []


def _resolve_working_layer(
    pads: tuple[_Pad, _Pad, _Pad, _Pad], data: list, layer_hint: str | None
) -> str:
    common = set(pads[0].layers)
    for pad in pads[1:]:
        common &= set(pad.layers)
    if not common:
        detail = ", ".join(f"{pad.ref}/{pad.number} on {sorted(pad.layers)}" for pad in pads)
        raise PairRouteFailure(
            "The four pair pads share no copper layer; cannot route a "
            f"single-layer pair corridor: {detail}."
        )
    if layer_hint in common:
        return str(layer_hint)
    for layer in _board_copper_layers(data):
        if layer in common:
            return layer
    return sorted(common)[0]


# ---------------------------------------------------------------------------
# Offset expansion
# ---------------------------------------------------------------------------


def _offset_leg(
    points: list[tuple[float, float]],
    side: float,
    distance: float,
    width: float,
    layer: str,
    net: str,
) -> tuple[list[OutputSegment], list[OutputArc], list[tuple[float, float]]]:
    """Offset one corridor polyline onto one side of the pair axis.

    ``side`` is +1 (left of travel) or -1 (right).  Interior corners use
    tangent fillets on the centreline plus concentric offset arcs (both
    traces turn about the same fillet centre); corners too short for a
    fillet fall back to an outer arc / inner miter at the vertex, which is
    still exact constant-gap geometry on the adjacent straights.
    """
    pts = _dedupe(points)
    segments: list[OutputSegment] = []
    arcs: list[OutputArc] = []
    polyline: list[tuple[float, float]] = []
    if len(pts) < 2:
        return segments, arcs, polyline

    fillet_radius = distance + width + _FILLET_EXTRA_MM

    def push_line(a: tuple[float, float], b: tuple[float, float]) -> None:
        if _dist(a, b) > 1e-9:
            segments.append(
                OutputSegment(x1=a[0], y1=a[1], x2=b[0], y2=b[1], width=width, layer=layer, net=net)
            )
            if not polyline:
                polyline.append(a)
            polyline.append(b)

    def push_arc(
        centre: tuple[float, float],
        start: tuple[float, float],
        mid: tuple[float, float],
        end: tuple[float, float],
    ) -> None:
        arcs.append(OutputArc(start=start, mid=mid, end=end, width=width, layer=layer, net=net))
        if not polyline:
            polyline.append(start)
        polyline.extend(_sample_arc(centre, start, mid, end)[1:])

    cursor = pts[0]
    prev: tuple[float, float] | None = None

    for i in range(1, len(pts) - 1):
        joint = pts[i]
        nxt = pts[i + 1]
        fillet = _chain_fillet_arc(pts[i - 1], joint, nxt, fillet_radius)
        if fillet is not None:
            t1, fm, t2, radius, centre = fillet
            # Inner offset radius must stay positive.
            if radius - distance > _MIN_OFFSET_RADIUS_MM:
                n_in = _normal(_unit(pts[i - 1], t1), side)
                v_in = _shift(t1, n_in, distance)
                push_line(prev if prev is not None else _shift(cursor, n_in, distance), v_in)
                sweep = _arc_sweep_about(centre, t1, fm)
                turn = 1.0 if sweep >= 0 else -1.0
                radius_off = radius - side * turn * distance
                if radius_off <= _MIN_OFFSET_RADIUS_MM:
                    raise PairRouteFailure("pair offset arc radius collapsed.")
                scale = radius_off / radius

                def radial(p, _c=centre, _s=scale):
                    return (_c[0] + (p[0] - _c[0]) * _s, _c[1] + (p[1] - _c[1]) * _s)

                push_arc(centre, radial(t1), radial(fm), radial(t2))
                prev = radial(t2)
                cursor = t2
                continue
        # Sharp joint: constant-gap outer arc / inner miter.
        u_in = _unit(pts[i - 1], joint)
        u_out = _unit(joint, nxt)
        n_in = _normal(u_in, side)
        n_out = _normal(u_out, side)
        v_in = _shift(joint, n_in, distance)
        v_out = _shift(joint, n_out, distance)
        push_line(prev if prev is not None else _shift(cursor, n_in, distance), v_in)
        turn = _signed_turn(u_in, u_out)
        if abs(abs(turn) - math.pi) < 1e-6:
            raise PairRouteFailure(
                "pair corridor contains a near-180 degree reversal; cannot "
                "form a constant-gap offset."
            )
        bis = (n_in[0] + n_out[0], n_in[1] + n_out[1])
        bn = math.hypot(bis[0], bis[1])
        if bn < 1e-9:
            raise PairRouteFailure("pair offset corner bisector collapsed.")
        if side * turn < 0:
            # Outer side of the turn: circular arc about the vertex.
            mid = (
                joint[0] + bis[0] / bn * distance,
                joint[1] + bis[1] / bn * distance,
            )
            push_arc(joint, v_in, mid, v_out)
        else:
            # Inner side of the turn: the shifted lines intersect.
            cos_half = math.cos(abs(turn) / 2.0)
            if cos_half < 1e-6:
                raise PairRouteFailure("pair offset corner is too sharp.")
            miter = (
                joint[0] + bis[0] / bn * distance / cos_half,
                joint[1] + bis[1] / bn * distance / cos_half,
            )
            push_line(v_in, miter)
            push_line(miter, v_out)
        prev = v_out
        cursor = joint

    if prev is None:
        last = pts[-1]
        n = _normal(_unit(pts[0], last), side)
        push_line(_shift(cursor, n, distance), _shift(last, n, distance))
    else:
        n = _normal(_unit(pts[-2], pts[-1]), side)
        push_line(prev, _shift(pts[-1], n, distance))
    return segments, arcs, polyline


# ---------------------------------------------------------------------------
# Stations, corridor legs, paired vias
# ---------------------------------------------------------------------------


def _parse_waypoints(
    req: PairRouteRequest,
    start: _Station,
    end: _Station,
    end_layers: frozenset[str],
) -> list[_Station]:
    """Validate the centreline anchor chain (soft waypoints + via anchors)."""
    stations: list[_Station] = [start]
    layer = start.layer
    for spec in req.waypoints:
        if not isinstance(spec, dict):
            raise PairRouteFailure(f"waypoint must be a dict, got {type(spec).__name__}.")
        kind = spec.get("kind")
        if kind == "waypoint":
            stations.append(
                _Station(pos=_anchor_pos(spec, "waypoint"), layer=layer, kind="waypoint")
            )
        elif kind == "via":
            pos = _anchor_pos(spec, "via")
            to_layer = spec.get("to_layer")
            if not isinstance(to_layer, str) or not to_layer:
                raise PairRouteFailure(
                    f"via anchor at {pos} needs an explicit 'to_layer'; pair "
                    "routing has no automatic layer sequence."
                )
            if to_layer == layer:
                raise PairRouteFailure(
                    f"via anchor at {pos} has to_layer {to_layer!r} equal to "
                    "the current leg layer; a through-via must switch layers."
                )
            stations.append(
                _Station(
                    pos=pos,
                    layer=to_layer,
                    kind="via",
                    via_from=layer,
                    via_to=to_layer,
                )
            )
            layer = to_layer
        else:
            raise PairRouteFailure(
                f"unsupported anchor kind {kind!r}; pair waypoints accept 'waypoint' and 'via'."
            )
    if layer != end.layer:
        if layer in end_layers:
            # Through-hole end pads may terminate on the layer the last via
            # delivered the corridor to.
            end = _Station(pos=end.pos, layer=layer, kind="end")
        else:
            raise PairRouteFailure(
                f"pair ends on layer {end.layer!r} but the last via leaves "
                f"the corridor on {layer!r}; the end pads do not carry "
                f"{layer!r}. Add a via anchor back to {end.layer!r}."
            )
    stations.append(end)
    return stations


def _route_leg(
    start: tuple[float, float],
    end: tuple[float, float],
    layer: str,
    obstacles: list[Obstacle],
    envelope_width: float,
    clearance: float,
    board_outline,
    *,
    cancel: CancelToken | None,
    legs_done: list[_Leg],
    pair_net: str,
) -> _Leg:
    """Route one corridor leg with the existing PNS search."""
    check_cancel(cancel, "pair-leg")
    extra_fixed = [
        pair_corridor_obstacle(done.points, envelope_width, {done.layer}, net=pair_net)
        for done in legs_done
        if done.layer == layer
    ]
    try:
        engine = route_engine(
            start,
            end,
            obstacles,
            track_width=envelope_width,
            clearance=clearance,
            extra_fixed=extra_fixed,
            net=pair_net,
            board_outline=board_outline,
            cancel=cancel,
        )
    except PnsFailure as exc:
        # Engine-family failure: the caller converts it into the pair's
        # RouteFailure subclass so the tool layer renders its evidence.
        raise PairCorridorFailure(
            f"pair corridor search failed from {start} to {end} on {layer}: {exc}",
            last_path=list(exc.last_path or [start, end]),
        ) from exc
    points = _dedupe(list(engine.path))
    if len(points) < 2:
        raise PairRouteFailure(
            f"Pair corridor search returned no geometry from {start} to {end} on {layer}.",
            last_path=[start, end],
        )
    return _Leg(
        layer=layer,
        points=points,
        moved_pairs=list(engine.moved_pairs),
        moved_ids=set(engine.orig_obstacle_ids),
    )


def _edge_gap(half: float, diameter_p: float, diameter_n: float) -> float:
    """Ring-to-ring separation at a paired-via station (never ``-0.0``)."""
    gap = round(2.0 * abs(half) - (diameter_p + diameter_n) / 2.0, 6)
    return 0.0 if gap == 0 else gap


def _place_paired_vias(
    requested: tuple[float, float],
    normal: tuple[float, float],
    from_layer: str,
    to_layer: str,
    req: PairRouteRequest,
    diameter_p: float,
    diameter_n: float,
    drill_p: float,
    drill_n: float,
    via_gap: float,
    tol_mm: float,
    *,
    half: float | None = None,
    cancel: CancelToken | None,
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]]:
    """Pick one station for both vias; returns ``(station, p_via, n_via)``.

    The via centres sit on the station normal, separated by
    ``(d_p + d_n) / 2 + via_gap`` so the edge-to-edge via gap is exactly
    ``via_gap`` (each is half of that from the station).  Candidates
    micro-shift the station inside ``tol_mm``.
    """
    # Centre-to-centre distance that yields an edge-to-edge via gap of
    # ``via_gap`` between the two pad rings; each via sits half of it from
    # the station, on opposite sides.
    if half is None:
        half = ((diameter_p + diameter_n) / 2.0 + via_gap) / 2.0
    offsets: list[tuple[float, float]] = [(0.0, 0.0)]
    max_ring = max(1, int(math.ceil(max(tol_mm, 0.0) / 0.2)))
    for ring in range(1, max_ring + 1):
        step = ring * 0.2
        offsets.extend(
            [
                (step, 0.0),
                (-step, 0.0),
                (0.0, step),
                (0.0, -step),
                (step, step),
                (step, -step),
                (-step, step),
                (-step, -step),
            ]
        )
    for dx, dy in offsets:
        if math.hypot(dx, dy) > tol_mm + 1e-9:
            continue
        station = (requested[0] + dx, requested[1] + dy)
        p_via = _shift(station, normal, half)
        n_via = _shift(station, normal, -half)
        proposed = [
            ProposedVia(
                x=p_via[0],
                y=p_via[1],
                diameter=diameter_p,
                drill=drill_p,
                layers=(from_layer, to_layer),
                net=req.net_p,
            ),
            ProposedVia(
                x=n_via[0],
                y=n_via[1],
                diameter=diameter_n,
                drill=drill_n,
                layers=(from_layer, to_layer),
                net=req.net_n,
            ),
        ]
        violations = check_vias(req.pcb_path, proposed, cancel=cancel)
        hard = next((v for v in violations if v.index < 0), None)
        if hard is not None:
            raise PairRouteFailure(f"cannot DRC-check the paired vias at {station}: {hard.message}")
        if not violations:
            return station, p_via, n_via
    raise PairRouteFailure(
        f"no DRC-clean paired-via station within {tol_mm} mm of {requested} "
        f"for {from_layer} -> {to_layer}.",
        last_path=[requested],
    )


# ---------------------------------------------------------------------------
# Coupling metrics
# ---------------------------------------------------------------------------


def couple_metrics(
    p_lines: list[list[tuple[float, float]]],
    n_lines: list[list[tuple[float, float]]],
    width: float,
    gap: float,
    *,
    sample_mm: float = _COUPLE_SAMPLE_MM,
    tol_mm: float = _COUPLE_TOL_MM,
) -> dict[str, Any]:
    """Measure coupling between two written traces.

    The P trace is sampled; each sample is *coupled* when its centreline
    distance to the N trace equals ``width + gap`` within *tol_mm*.  The
    reported ``measured_gap_mm`` is the mean edge-to-edge gap over those
    samples.  Lengths are measured along the P trace, so
    ``coupled_mm + uncoupled_mm`` is the P trace's copper length.
    """
    p_geoms = [LineString(line) for line in p_lines if len(line) >= 2]
    n_geoms = [LineString(line) for line in n_lines if len(line) >= 2]
    if not p_geoms or not n_geoms:
        return {
            "coupled_mm": 0.0,
            "uncoupled_mm": 0.0,
            "coupled_ratio": 0.0,
            "measured_gap_mm": None,
        }
    n_ref = MultiLineString(n_geoms)
    total = math.fsum(g.length for g in p_geoms)
    coupled = 0.0
    distances: list[float] = []
    for line in p_geoms:
        if line.length <= 1e-12:
            continue
        steps = max(1, int(math.ceil(line.length / sample_mm)))
        step = line.length / steps
        for k in range(steps):
            point = line.interpolate((k + 0.5) * step)
            centre_distance = point.distance(n_ref)
            if abs(centre_distance - width - gap) <= tol_mm:
                coupled += step
                distances.append(centre_distance - width)
    ratio = coupled / total if total > 0 else 0.0
    return {
        "coupled_mm": round(coupled, 6),
        "uncoupled_mm": round(total - coupled, 6),
        "coupled_ratio": round(ratio, 6),
        "measured_gap_mm": (round(math.fsum(distances) / len(distances), 6) if distances else None),
    }


def _pair_coupling_totals(
    p_lines: list[list[tuple[float, float]]],
    n_lines: list[list[tuple[float, float]]],
    width: float,
    gap: float,
) -> dict[str, Any]:
    """Uncoupled accounting for both traces; the ceiling uses the worse one."""
    p_metrics = couple_metrics(p_lines, n_lines, width, gap)
    n_metrics = couple_metrics(n_lines, p_lines, width, gap)
    if (n_metrics["uncoupled_mm"] or 0.0) > (p_metrics["uncoupled_mm"] or 0.0):
        chosen, side = n_metrics, "n"
    else:
        chosen, side = p_metrics, "p"
    return {**chosen, "uncoupled_side": side}


def _sum_trace(segments: list[OutputSegment], arcs: list[OutputArc], via_length_mm: float) -> float:
    arc_len = math.fsum(arc_length_mm(arc.start, arc.mid, arc.end) for arc in arcs)
    return math.fsum(_dist((s.x1, s.y1), (s.x2, s.y2)) for s in segments) + arc_len + via_length_mm


def _copper_by_layer(
    segments: list[OutputSegment],
    arcs: list[OutputArc],
    vias: list[OutputVia],
    width: float,
) -> dict[str, Any]:
    """Buffered copper union per copper layer (segments, sampled arcs, vias)."""
    from shapely.geometry import Point
    from shapely.ops import unary_union

    shapes: dict[str, list[Any]] = {}
    for seg in segments:
        shapes.setdefault(seg.layer, []).append(
            LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)]).buffer(width / 2.0, cap_style="round")
        )
    for arc in arcs:
        sampled = _sample_arc(_arc_centre(arc), arc.start, arc.mid, arc.end)
        shapes.setdefault(arc.layer, []).append(
            LineString(sampled).buffer(width / 2.0, cap_style="round")
        )
    for via in vias:
        for layer in via.layers:
            shapes.setdefault(layer, []).append(Point(via.x, via.y).buffer(via.diameter / 2.0))
    return {layer: unary_union(items) for layer, items in shapes.items()}


def _audit_cross_net(
    p_net: str,
    n_net: str,
    p_segments: list[OutputSegment],
    p_arcs: list[OutputArc],
    n_segments: list[OutputSegment],
    n_arcs: list[OutputArc],
    vias: list[OutputVia],
    width: float,
    clearance: float,
    gap: float,
    last_path: list[tuple[float, float]],
) -> None:
    """Fail loudly when P and N copper touch or violate clearance.

    The per-net audit only sees foreign copper, so a P/N overlap would
    otherwise ship as a shorted board.  A pair must never be written with
    its two nets touching or closer than the intended separation.  Each
    layer's P copper union (tracks, arcs and via rings) is measured
    against the N copper union on the same layer; the coupled run sits
    exactly at ``gap`` edge-to-edge, so a real crossing shows up as a
    distance far below it.
    """
    p_by_layer = _copper_by_layer(p_segments, p_arcs, [v for v in vias if v.net == p_net], width)
    n_by_layer = _copper_by_layer(n_segments, n_arcs, [v for v in vias if v.net == n_net], width)
    # The pair is laid out at its intended edge-to-edge gap; the general
    # clearance only matters when it is tighter than that gap.  Sampled arcs
    # can under-cut their true circle by a few µm, hence the chord slack.
    threshold = min(gap, clearance) - 1e-4
    for layer in sorted(set(p_by_layer) & set(n_by_layer)):
        distance = p_by_layer[layer].distance(n_by_layer[layer])
        if distance <= 1e-6:
            raise PairRouteFailure(
                f"P/N copper overlap on {layer}: clearance {distance:.6f} mm (nets touching)",
                last_path=list(last_path),
                detail={
                    "stage": "pair-cross-net-audit",
                    "layer": layer,
                    "distance_mm": round(distance, 6),
                },
            )
        if distance < threshold:
            raise PairRouteFailure(
                f"P/N copper too close on {layer}: {distance:.6f} mm < "
                f"{threshold:.6f} mm (intended gap {gap} mm, clearance "
                f"{clearance} mm)",
                last_path=list(last_path),
                detail={
                    "stage": "pair-cross-net-audit",
                    "layer": layer,
                    "distance_mm": round(distance, 6),
                },
            )


def _trace_polylines(
    segments: list[OutputSegment], arcs: list[OutputArc]
) -> list[list[tuple[float, float]]]:
    out: list[list[tuple[float, float]]] = [[(s.x1, s.y1), (s.x2, s.y2)] for s in segments]
    for arc in arcs:
        out.append(_sample_arc(_arc_centre(arc), arc.start, arc.mid, arc.end))
    return out


def _arc_centre(arc: OutputArc) -> tuple[float, float]:
    try:
        return ArcSeg(start=arc.start, mid=arc.mid, end=arc.end, radius=0.0).center()
    except ValueError:
        return ((arc.start[0] + arc.end[0]) / 2.0, (arc.start[1] + arc.end[1]) / 2.0)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def route_diff_pair(
    req: PairRouteRequest,
    data: list | None = None,
    *,
    cancel: CancelToken | None = None,
) -> PairRouteResult:
    """Route a differential pair as one corridor plus two coupled offsets.

    Raises:
        PairRouteFailure: invalid inputs, corridor failure, DRC audit
            failure, or an uncoupled length above ``max_uncoupled_mm``.
        RouteCancelled: a checkpoint observed cancellation (nothing is
            written by this function in any case).
    """
    check_cancel(cancel, "pair")
    board = data if data is not None else load_pcb(req.pcb_path)

    if req.net_p == req.net_n:
        raise PairRouteFailure(f"net_p and net_n must differ (both are {req.net_p!r}).")

    max_uncoupled = _numeric_param("max_uncoupled_mm", req.max_uncoupled_mm)
    p_start, p_end, n_start, n_end = _resolve_pads(board, req)
    pads = (p_start, p_end, n_start, n_end)

    width, width_source = _resolve_width(req, req.net_p)
    gap, gap_source = _resolve_gap(req, req.net_p)
    via_gap, via_gap_source = _resolve_via_gap(req, req.net_p, gap)
    envelope_width = 2.0 * width + gap
    distance = (width + gap) / 2.0
    clearance = _default_clearance(req.pcb_path, net=req.net_p)
    layer0 = _resolve_working_layer(pads, board, req.layer_hint)

    via_diameter_p = _resolve_via_diameter(req.pcb_path, net=req.net_p)
    via_drill_p = _resolve_via_drill(req.pcb_path, net=req.net_p)
    via_diameter_n = _resolve_via_diameter(req.pcb_path, net=req.net_n)
    via_drill_n = _resolve_via_drill(req.pcb_path, net=req.net_n)

    a_station = _Station(
        pos=((p_start.x + n_start.x) / 2.0, (p_start.y + n_start.y) / 2.0),
        layer=layer0,
        kind="start",
    )
    b_station = _Station(
        pos=((p_end.x + n_end.x) / 2.0, (p_end.y + n_end.y) / 2.0),
        layer=layer0,
        kind="end",
    )
    stations = _parse_waypoints(req, a_station, b_station, frozenset(p_end.layers & n_end.layers))

    model = build_world_model(req.pcb_path, data=board)
    board_outline = model.board_outline
    foreign = [obs for obs in model.obstacles if obs.net not in (req.net_p, req.net_n)]

    # Which travel side the P trace walks on.  Derived from the pad geometry
    # and the pair axis *before* any leg or via is placed, so the paired
    # vias can sit on their own traces' sides.  (The travel-relative sign
    # then applies to every leg's offset direction.)
    axis_dir = _unit(a_station.pos, b_station.pos)
    p_side = (
        1.0
        if (
            axis_dir[0] * (p_start.y - a_station.pos[1])
            - axis_dir[1] * (p_start.x - a_station.pos[0])
        )
        >= 0
        else -1.0
    )

    # --- corridor legs ----------------------------------------------------
    legs: list[_Leg] = []
    pos = a_station.pos
    layer = layer0
    violated: list[tuple[float, float]] = []
    via_sites: list[dict] = []
    # What separates consecutive legs: an explicit via station or a soft
    # waypoint (same layer, no via).
    boundaries: list[dict] = []
    layer_sequence = [layer0]
    for index in range(1, len(stations)):
        station = stations[index]
        if station.kind == "waypoint":
            tol = 0.0
            for spec in req.waypoints:
                if spec.get("kind") != "waypoint":
                    continue
                if tuple(float(v) for v in spec.get("pos", [0, 0])) == station.pos:
                    tol = float(spec.get("tol_mm", 0.0) or 0.0)
                    break
            target = station.pos
            if tol > 0:
                clean = _waypoint_soft_end(station.pos, tol, foreign, envelope_width, clearance)
                if clean is not None:
                    target = clean
            try:
                leg = _route_leg(
                    pos,
                    target,
                    layer,
                    foreign,
                    envelope_width,
                    clearance,
                    board_outline,
                    cancel=cancel,
                    legs_done=legs,
                    pair_net=req.net_p,
                )
            except PairRouteFailure:
                violated.append(station.pos)
                continue
            legs.append(leg)
            boundaries.append({"kind": "waypoint", "pos": target})
            pos = target
        elif station.kind == "via":
            # The station is chosen here; the final via orientation is
            # computed after both adjacent legs exist (see below), because
            # a corner needs the outgoing direction too.
            u_hint = _unit(pos, station.pos)
            if _dist(pos, station.pos) < 1e-12:
                u_hint = _unit(legs[-1].points[-2], legs[-1].points[-1]) if legs else axis_dir
            tol = 0.2
            for spec in req.waypoints:
                if spec.get("kind") != "via":
                    continue
                try:
                    spec_pos = _anchor_pos(spec, "via")
                except RouteFailure:
                    continue
                if spec_pos == station.pos:
                    tol = float(spec.get("tol_mm", 0.2) or 0.2)
                    break
            station_pos, _p_via, _n_via = _place_paired_vias(
                station.pos,
                _normal(u_hint, p_side),
                station.via_from or layer,
                station.via_to or layer,
                req,
                via_diameter_p,
                via_diameter_n,
                via_drill_p,
                via_drill_n,
                via_gap,
                tol,
                cancel=cancel,
            )
            leg = _route_leg(
                pos,
                station_pos,
                layer,
                foreign,
                envelope_width,
                clearance,
                board_outline,
                cancel=cancel,
                legs_done=legs,
                pair_net=req.net_p,
            )
            legs.append(leg)
            stations[index] = _Station(
                pos=station_pos,
                layer=station.via_to or layer,
                kind="via",
                via_from=station.via_from or layer,
                via_to=station.via_to or layer,
            )
            layer_sequence.append(station.via_to or layer)
            boundaries.append(
                {
                    "kind": "via",
                    "station": station_pos,
                    "from_layer": station.via_from or layer,
                    "to_layer": station.via_to or layer,
                    "leg_index": len(legs) - 1,
                }
            )
            pos = station_pos
            layer = station.via_to or layer
        else:  # end
            leg = _route_leg(
                pos,
                station.pos,
                layer,
                foreign,
                envelope_width,
                clearance,
                board_outline,
                cancel=cancel,
                legs_done=legs,
                pair_net=req.net_p,
            )
            legs.append(leg)
            pos = station.pos

    if not legs:
        raise PairRouteFailure("pair corridor produced no legs.")

    # --- end-side consistency --------------------------------------------
    last_dir = _unit(legs[-1].points[-2], legs[-1].points[-1])
    p_side_end = (
        1.0
        if (
            last_dir[0] * (p_end.y - legs[-1].points[-1][1])
            - last_dir[1] * (p_end.x - legs[-1].points[-1][0])
        )
        >= 0
        else -1.0
    )
    if p_side != p_side_end:
        raise PairRouteFailure(
            "P pads lie on opposite sides of the pair axis between the two "
            "stations; the pair cannot keep a constant side assignment."
        )

    # --- offset expansion -------------------------------------------------
    # Consecutive same-layer legs (soft waypoints) are ONE centreline: the
    # offset builder then fillets every interior corner, which is the only
    # way both traces can turn about the same circle and keep the gap.  A
    # via boundary starts a new group (new layer).
    groups: list[list[_Leg]] = []
    group_boundaries: list[dict] = []
    current_group: list[_Leg] = []
    for leg_index, leg in enumerate(legs):
        if leg_index > 0:
            boundary = boundaries[leg_index - 1]
            if boundary["kind"] == "via":
                groups.append(current_group)
                current_group = []
                group_boundaries.append(boundary)
        current_group.append(leg)
    groups.append(current_group)

    def _joined_points(group: list[_Leg]) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for leg in group:
            pts = leg.points
            if not out:
                out.extend(pts)
            elif _dist(out[-1], pts[0]) <= 1e-6:
                out.extend(pts[1:])
            else:
                out.extend(pts)
        return _dedupe(out)

    offsets: list[_Offsets] = []
    for group in groups:
        centreline = _joined_points(group)
        layer = group[0].layer
        p_seg, p_arc, p_poly = _offset_leg(centreline, p_side, distance, width, layer, req.net_p)
        n_seg, n_arc, n_poly = _offset_leg(centreline, -p_side, distance, width, layer, req.net_n)
        offsets.append(
            _Offsets(
                layer=layer,
                p_segments=p_seg,
                p_arcs=p_arc,
                p_points=p_poly,
                n_segments=n_seg,
                n_arcs=n_arc,
                n_points=n_poly,
            )
        )

    via_len = read_stackup(req.pcb_path, data=board)["thickness_mm"]

    def assemble(
        segment_key: str,
        arc_key: str,
        points_key: str,
        net: str,
        pad_a: _Pad,
        pad_b: _Pad,
    ) -> tuple[list[OutputSegment], list[OutputArc], list[tuple[float, float]]]:
        segments: list[OutputSegment] = []
        arcs: list[OutputArc] = []
        points: list[tuple[float, float]] = [(pad_a.x, pad_a.y)]
        for group_index, off in enumerate(offsets):
            trace_points = getattr(off, points_key)
            if len(trace_points) < 2:
                raise PairRouteFailure("pair offset produced no geometry.")
            if group_index > 0:
                boundary = group_boundaries[group_index - 1]
                via = boundary["p" if net == req.net_p else "n"]
                via_pt = (float(via[0]), float(via[1]))
                jog = _emit_line(points[-1], via_pt, width, offsets[group_index - 1].layer, net)
                if jog is not None:
                    segments.append(jog)
                points.append(via_pt)
                jog = _emit_line(via_pt, trace_points[0], width, off.layer, net)
                if jog is not None:
                    segments.append(jog)
            else:
                jog = _emit_line(points[-1], trace_points[0], width, off.layer, net)
                if jog is not None:
                    segments.append(jog)
            segments.extend(getattr(off, segment_key))
            arcs.extend(getattr(off, arc_key))
            points.extend(trace_points)
        end_jog = _emit_line(points[-1], (pad_b.x, pad_b.y), width, offsets[-1].layer, net)
        if end_jog is not None:
            segments.append(end_jog)
        points.append((pad_b.x, pad_b.y))
        return segments, arcs, points

    # --- paired-via layout (after both adjacent legs are known) -----------
    via_boundaries = [b for b in boundaries if b["kind"] == "via"]
    for boundary in via_boundaries:
        leg_in = legs[boundary["leg_index"]]
        leg_out = legs[boundary["leg_index"] + 1]
        u_in = _unit(leg_in.points[-2], leg_in.points[-1])
        u_out = _unit(leg_out.points[0], leg_out.points[1])
        n_in = _normal(u_in, p_side)
        n_out = _normal(u_out, p_side)
        bis = (n_in[0] + n_out[0], n_in[1] + n_out[1])
        bis_norm = math.hypot(bis[0], bis[1])
        if bis_norm < 1e-9:
            raise PairRouteFailure(
                f"paired vias at {boundary['station']} cannot clear both traces: "
                "the pair reverses direction at the station",
                last_path=[boundary["station"]],
            )
        side_normal = (bis[0] / bis_norm, bis[1] / bis_norm)
        cos_half = side_normal[0] * n_in[0] + side_normal[1] * n_in[1]
        if cos_half <= 1e-6:
            raise PairRouteFailure(
                f"paired vias at {boundary['station']} cannot clear both traces: "
                "the corner is too sharp for a paired via station",
                last_path=[boundary["station"]],
            )
        via_radius = max(via_diameter_p, via_diameter_n) / 2.0
        required = min(gap, clearance) + via_radius + width / 2.0 - distance
        boundary["side_normal"] = side_normal
        boundary["requested_half"] = ((via_diameter_p + via_diameter_n) / 2.0 + via_gap) / 2.0
        boundary["required_half"] = max(0.0, required) / cos_half

    def build_via_sites(scale: float) -> list[dict]:
        sites: list[dict] = []
        for boundary in via_boundaries:
            half = max(boundary["requested_half"], boundary["required_half"]) * scale
            normal = boundary["side_normal"]
            centre = boundary["station"]
            p_via = (centre[0] + normal[0] * half, centre[1] + normal[1] * half)
            n_via = (centre[0] - normal[0] * half, centre[1] - normal[1] * half)
            boundary["p"] = p_via
            boundary["n"] = n_via
            sites.append(
                {
                    "pos": [centre[0], centre[1]],
                    "p": [p_via[0], p_via[1]],
                    "n": [n_via[0], n_via[1]],
                    "from_layer": boundary["from_layer"],
                    "to_layer": boundary["to_layer"],
                    # Actual separation at this scale; ``via_gap`` is the
                    # requested lower bound, widened when the rings need room
                    # to clear the opposite trace.
                    "edge_gap_mm": _edge_gap(half, via_diameter_p, via_diameter_n),
                }
            )
        return sites

    # At a direction change the requested via_gap may be too narrow for both
    # via rings to clear the opposite trace; widen the pair until the
    # cross-net audit passes (via_gap is a lower bound, never relaxed).
    last_failure: PairRouteFailure | None = None
    p_segments: list[OutputSegment] = []
    p_arcs: list[OutputArc] = []
    p_points: list[tuple[float, float]] = []
    n_segments: list[OutputSegment] = []
    n_arcs: list[OutputArc] = []
    n_points: list[tuple[float, float]] = []
    vias: list[OutputVia] = []
    p_via_len = 0.0
    n_via_len = 0.0
    for scale in (1.0, 1.05, 1.1, 1.2, 1.35, 1.55, 1.8, 2.2):
        check_cancel(cancel, "pair-via-layout")
        via_sites = build_via_sites(scale)
        p_segments, p_arcs, p_points = assemble(
            "p_segments", "p_arcs", "p_points", req.net_p, p_start, p_end
        )
        n_segments, n_arcs, n_points = assemble(
            "n_segments", "n_arcs", "n_points", req.net_n, n_start, n_end
        )
        vias = []
        p_via_len = 0.0
        n_via_len = 0.0
        for site in via_sites:
            for net, diameter, drill, key in (
                (req.net_p, via_diameter_p, via_drill_p, "p"),
                (req.net_n, via_diameter_n, via_drill_n, "n"),
            ):
                x, y = site[key]
                vias.append(
                    OutputVia(
                        x=float(x),
                        y=float(y),
                        diameter=diameter,
                        drill=drill,
                        layers=(site["from_layer"], site["to_layer"]),
                        net=net,
                    )
                )
                if net == req.net_p:
                    p_via_len += via_len
                else:
                    n_via_len += via_len
        try:
            _audit_cross_net(
                req.net_p,
                req.net_n,
                p_segments,
                p_arcs,
                n_segments,
                n_arcs,
                vias,
                width,
                clearance,
                gap,
                [point for leg in legs for point in leg.points],
            )
        except PairRouteFailure as exc:
            last_failure = exc
            if not via_boundaries:
                raise
            continue
        # Foreign obstacles take part in the scale choice: a widened via that
        # clears the partner trace but hits a third net tries the next scale
        # instead of refusing the whole call.
        proposed = [
            ProposedVia(
                x=via.x,
                y=via.y,
                diameter=via.diameter,
                drill=via.drill,
                layers=via.layers,
                net=via.net,
            )
            for via in vias
        ]
        violations = check_vias(req.pcb_path, proposed, cancel=cancel)
        hard = next((v for v in violations if v.index < 0), None)
        if hard is not None:
            raise PairRouteFailure(f"cannot DRC-check the paired vias: {hard.message}")
        if violations:
            last_failure = PairRouteFailure(
                "paired vias are not DRC-clean at "
                f"{[site['pos'] for site in via_sites]}: "
                + "; ".join(v.message for v in violations[:3]),
                last_path=[point for leg in legs for point in leg.points],
            )
            if not via_boundaries:
                raise last_failure
            continue
        break
    else:
        if last_failure is not None:
            if via_boundaries and "nets touching" in str(last_failure):
                stations = [
                    [round(boundary["station"][0], 6), round(boundary["station"][1], 6)]
                    for boundary in via_boundaries
                ]
                raise PairRouteFailure(
                    f"paired vias at {stations} cannot clear both traces: the "
                    "corner is too sharp for a paired via station (the widened "
                    "jogs cross the opposite trace)",
                    last_path=[point for leg in legs for point in leg.points],
                ) from last_failure
            raise last_failure
        raise PairRouteFailure("paired via layout could not be validated.")

    # --- engine DRC audit on both traces ----------------------------------
    moved_pairs = [pair for leg in legs for pair in leg.moved_pairs]
    moved_ids: set[int] = set()
    for leg in legs:
        moved_ids |= leg.moved_ids
    for net, points, pad_a, pad_b in (
        (req.net_p, p_points, p_start, p_end),
        (req.net_n, n_points, n_start, n_end),
    ):
        if len(points) < 2:
            raise PairRouteFailure(
                f"Pair trace for net {net!r} has no geometry.",
                last_path=list(points),
            )
        try:
            _audit_final_copper(
                out_path=points,
                width=width,
                net=net,
                obstacles=foreign,
                extra_fixed=[],
                moved_pairs=moved_pairs,
                orig_obstacle_ids=moved_ids,
                clearance=clearance,
                terminal_pads=((pad_a.ref, pad_a.number), (pad_b.ref, pad_b.number)),
                cancel=cancel,
            )
        except PnsFailure as exc:
            raise PairRouteFailure(
                f"Pair final DRC audit failed for net {net!r}: {exc}",
                last_path=list(points),
                detail={"stage": "pair-final-drc", "net": net},
            ) from exc

    p_length = _sum_trace(p_segments, p_arcs, p_via_len)
    n_length = _sum_trace(n_segments, n_arcs, n_via_len)
    p_polylines = _trace_polylines(p_segments, p_arcs)
    n_polylines = _trace_polylines(n_segments, n_arcs)
    # The audit ceiling must see the worse side: measuring only P would let
    # a long uncoupled run on N pass.
    coupling = _pair_coupling_totals(p_polylines, n_polylines, width, gap)
    if max_uncoupled is not None and coupling["uncoupled_mm"] > max_uncoupled:
        raise PairRouteFailure(
            f"uncoupled length {coupling['uncoupled_mm']} mm exceeds "
            f"max_uncoupled_mm {max_uncoupled} mm.",
            last_path=[point for leg in legs for point in leg.points],
            detail={
                "stage": "uncoupled-limit",
                "uncoupled_mm": coupling["uncoupled_mm"],
                "max_uncoupled_mm": max_uncoupled,
            },
        )

    layers_used: list[str] = []
    for layer_name in layer_sequence:
        if layer_name not in layers_used:
            layers_used.append(layer_name)

    return PairRouteResult(
        segments=p_segments + n_segments,
        arcs=p_arcs + n_arcs,
        vias=vias,
        moved_pairs=moved_pairs,
        layers_used=layers_used,
        waypoint_violated=bool(violated),
        violated_waypoints=violated,
        via_sites=via_sites,
        p_points=p_points,
        n_points=n_points,
        centre_points=[point for leg in legs for point in leg.points],
        anchors=[
            (p_start.x, p_start.y),
            (p_end.x, p_end.y),
            (n_start.x, n_start.y),
            (n_end.x, n_end.y),
        ],
        start=a_station.pos,
        end=b_station.pos,
        width=width,
        gap=gap,
        via_gap=via_gap,
        width_source=width_source,
        gap_source=gap_source,
        via_gap_source=via_gap_source,
        length_p_mm=round(p_length, 6),
        length_n_mm=round(n_length, 6),
        skew_mm=round(abs(p_length - n_length), 6),
        coupled_mm=coupling["coupled_mm"],
        uncoupled_mm=coupling["uncoupled_mm"],
        uncoupled_side=coupling["uncoupled_side"],
        coupled_ratio=coupling["coupled_ratio"],
        measured_gap_mm=coupling["measured_gap_mm"],
        max_uncoupled_mm=max_uncoupled,
    )


def _emit_line(
    a: tuple[float, float],
    b: tuple[float, float],
    width: float,
    layer: str,
    net: str,
) -> OutputSegment | None:
    if _dist(a, b) <= 1e-9:
        return None
    return OutputSegment(x1=a[0], y1=a[1], x2=b[0], y2=b[1], width=width, layer=layer, net=net)


def pair_anchors(req: PairRouteRequest, data: list | None = None) -> list[tuple[float, float]]:
    """Best-effort four pad centres for render evidence.

    Never raises: failure evidence must not mask the routing failure.
    """
    try:
        board = data if data is not None else load_pcb(req.pcb_path)
        p_start, p_end, n_start, n_end = _resolve_pads(board, req)
    except Exception:  # noqa: BLE001 - evidence must not mask the failure
        return []
    return [
        (p_start.x, p_start.y),
        (p_end.x, p_end.y),
        (n_start.x, n_start.y),
        (n_end.x, n_end.y),
    ]


def pair_skew_from_file(
    pcb_path: str,
    net_p: str,
    net_n: str,
    *,
    data: list | None = None,
    pad_to_pad: bool = True,
    include_delay: bool = False,
) -> dict[str, Any]:
    """Report-side skew/uncoupled metrics from the written board.

    Uses :mod:`kcaa.router.length` exclusively: per-net lengths come from
    :func:`~kcaa.router.length.measure_net`, coupling from the same
    module's :func:`~kcaa.router.length.net_polylines` fed into
    :func:`couple_metrics`.

    Args:
        pcb_path: Board path.
        net_p: Positive net.
        net_n: Negative net.
        data: Optional pre-parsed board tree.
        pad_to_pad: Measure the pad-to-pad tree (default), not raw copper.
        include_delay: Also return ``delay_p_ps``/``delay_n_ps`` and
            ``skew_ps`` — the same ``measure_net`` delay values the length
            report uses, or ``None`` for an unrouted side.  Off by default
            so the existing response shape is unchanged.
    """
    p_measure = measure_net(pcb_path, net_p, pad_to_pad=pad_to_pad, data=data)
    n_measure = measure_net(pcb_path, net_n, pad_to_pad=pad_to_pad, data=data)
    length_p = p_measure.get("length_mm")
    length_n = n_measure.get("length_mm")
    skew = None
    if length_p is not None and length_n is not None:
        skew = round(abs(length_p - length_n), 6)
    delay_p = p_measure.get("delay_ps")
    delay_n = n_measure.get("delay_ps")
    skew_ps = None
    if delay_p is not None and delay_n is not None:
        skew_ps = round(abs(delay_p - delay_n), 6)
    width = _netclass_number(pcb_path, net_p, "diff_pair_width")
    if width is None:
        width = _netclass_number(pcb_path, net_n, "diff_pair_width")
    gap = _netclass_number(pcb_path, net_p, "diff_pair_gap")
    if gap is None:
        gap = _netclass_number(pcb_path, net_n, "diff_pair_gap")
    coupling: dict[str, Any] | None = None
    if width is not None and gap is not None:
        coupling = couple_metrics(
            net_polylines(pcb_path, net_p, data=data),
            net_polylines(pcb_path, net_n, data=data),
            width,
            gap,
        )
    metrics = {
        "length_p_mm": length_p,
        "length_n_mm": length_n,
        "skew_mm": skew,
        "width_mm": width,
        "gap_mm": gap,
        **(
            coupling
            or {
                "coupled_mm": None,
                "uncoupled_mm": None,
                "coupled_ratio": None,
                "measured_gap_mm": None,
            }
        ),
    }
    if include_delay:
        metrics["delay_p_ps"] = delay_p
        metrics["delay_n_ps"] = delay_n
        metrics["skew_ps"] = skew_ps
    return metrics
