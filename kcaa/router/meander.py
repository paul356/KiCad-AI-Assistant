"""
Single-net length tuning with arc-based meanders.

The tuner replaces a straight run of an existing track with one or more
**G1-rounded half-ring trombone** units.  Each unit is built from three
tangent arcs and two straight legs::

    baseline ──╮            (entry quarter turn, radius r)
                │  climb
                ╭──╮        (half-ring reversal, radius r)
                │  descend
    baseline ───╯            (exit quarter turn, radius r)

Every arc starts with the previous element's tangent, so the whole unit is
G1 continuous and every corner follows the same tangent-circle rule the
router's arcs use.  No arc fitter is introduced: the arcs are emitted
through the existing :class:`~kcaa.router.path_postprocess.OutputArc`
3-point form.

Exact added length
------------------

A unit consumes ``4 * r`` of baseline.  Its new copper is
``pi*r/2 + climb + pi*r + climb + pi*r/2 = 2*pi*r + 2*climb``.  With the
unit's peak perpendicular extent ``amp = climb + 2*r`` this is

    added = 2*amp + (2*pi - 8) * r

for trombone/accordion (fixed fillet radius ``r``).  ``round`` uses
``r = amp / 2`` (no climb), giving ``added = (pi - 2) * amp``.  The added
length reported by :func:`plan_tuning` is nevertheless recomputed from
the emitted arcs/segments minus the copper they replace — never from this
formula — so it is the geometric delta of the written board.

Styles
------

* ``trombone`` — units all on the roomier side of the track, separated by
  ``spacing_mm``.
* ``accordion`` — units alternate sides around the baseline.
* ``round`` — units alternate sides with the largest fillet the amplitude
  allows (``r = amp/2``), so each bump is a single rounded loop.

Amplitude fitting and clearances
--------------------------------

Before generating geometry the tuner measures how far a unit can reach on
each side: the offset line is walked outward until its copper would come
within the board clearance of foreign copper, leave the board outline or
escape a per-net ``region`` box.  That distance is the amplitude ceiling.
The fitter then chooses the fewest units whose exact added length lands
the net inside its tolerance.  A local clearance audit over the generated
copper runs before the caller writes anything; a refusal reports the
measured ``max_amplitude_mm`` and the ``shortfall_mm``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from shapely.geometry import LineString, Polygon, box
from shapely.ops import unary_union

from kcaa.router.length import CopperSegment, arc_length_mm, net_segments
from kcaa.router.path_postprocess import OutputArc, OutputSegment
from kcaa.router.router import _default_clearance
from kcaa.router.world_model import build_world_model
from kcaa.utils.cancellation import CancelToken, check_cancel
from kcaa.utils.sexp_utils import sym_str as _sym

__all__ = [
    "MeanderError",
    "MeanderPlan",
    "MeanderRefused",
    "TuneItem",
    "apply_plans",
    "plan_tuning",
    "segment_can_host_meander",
]

#: A unit's straight legs must be non-negative: amp >= 2*r.
_MIN_FILLET_MM = 0.05
#: Hard ceiling for fitted amplitude when nothing else bounds it (mm).
_AMPLITUDE_LIMIT_MM = 20.0
#: Keep this much baseline at both ends of a tuned segment.
_END_MARGIN_FACTOR = 2.0
_MIN_END_MARGIN_MM = 0.5
_AUDIT_ARC_SAMPLES = 48
_FIT_STEPS = 28


class MeanderError(Exception):
    """The item cannot be tuned (bad input, geometry, or target)."""


class MeanderRefused(MeanderError):
    """The target needs more copper than the legal window can hold."""

    def __init__(
        self,
        reason: str,
        *,
        max_amplitude_mm: float | None = None,
        shortfall_mm: float | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.max_amplitude_mm = max_amplitude_mm
        self.shortfall_mm = shortfall_mm


@dataclass(frozen=True)
class TuneItem:
    """One homogeneous tuning item."""

    net: str
    target_mm: float  # resolved: an absolute copper length in mm
    tolerance_mm: float
    region: tuple[float, float, float, float] | None = None


@dataclass
class MeanderPlan:
    """Planned copper delta for one net, ready for one atomic write."""

    net: str
    current_mm: float
    target_mm: float
    tolerance_mm: float
    achieved_mm: float
    added_mm: float
    style: str
    amplitude_mm: float
    segments: list[OutputSegment] = field(default_factory=list)
    arcs: list[OutputArc] = field(default_factory=list)
    chain: list[Any] = field(default_factory=list)
    removed: list[CopperSegment] = field(default_factory=list)
    # The exact sub-runs the meanders were fitted into (the guard checks
    # these, not the whole replaced record).
    replacements: list[CopperSegment] = field(default_factory=list)
    points: list[tuple[float, float]] = field(default_factory=list)


@dataclass(frozen=True)
class _Unit:
    radius: float
    climb: float
    added: float
    advance: float


# ---------------------------------------------------------------------------
# Tangent-arc construction
# ---------------------------------------------------------------------------


def _rotate(v: tuple[float, float], angle: float) -> tuple[float, float]:
    c, s = math.cos(angle), math.sin(angle)
    return (v[0] * c - v[1] * s, v[0] * s + v[1] * c)


def _left(u: tuple[float, float]) -> tuple[float, float]:
    return (-u[1], u[0])


def _turn(
    start: tuple[float, float],
    heading: tuple[float, float],
    angle: float,
    radius: float,
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]]:
    """Tangent circular arc from ``start`` along ``heading`` turning *angle*.

    Positive ``angle`` turns left of travel (``left = (-uy, ux)``), negative
    turns right.  Returns ``(mid, end, end_heading)`` for the 3-point arc.
    """
    sign = 1.0 if angle >= 0 else -1.0
    left = _left(heading)
    centre = (
        start[0] + left[0] * radius * sign,
        start[1] + left[1] * radius * sign,
    )
    radial = (start[0] - centre[0], start[1] - centre[1])
    end_radial = _rotate(radial, angle)
    mid_radial = _rotate(radial, angle / 2.0)
    return (
        (centre[0] + mid_radial[0], centre[1] + mid_radial[1]),
        (centre[0] + end_radial[0], centre[1] + end_radial[1]),
        _rotate(heading, angle),
    )


def _require_unit(params: _Unit | None, amp: float, style: str) -> _Unit:
    """Explicit invariant check (assert would vanish under ``python -O``)."""
    if params is None:
        raise MeanderError(f"meander geometry collapsed for style {style!r} at amplitude {amp} mm")
    return params


def _unit_params(style: str, amp: float, width: float) -> _Unit | None:
    """Geometry of one unit at peak amplitude *amp* (``climb >= 0``)."""
    if style == "round":
        radius = amp / 2.0
    else:
        radius = max(width, _MIN_FILLET_MM)
    climb = amp - 2.0 * radius
    if climb < -1e-9:
        return None
    added = 2.0 * amp + (2.0 * math.pi - 8.0) * radius
    return _Unit(radius=radius, climb=max(climb, 0.0), added=added, advance=4.0 * radius)


def _amp_floor(style: str, width: float) -> float:
    if style == "round":
        return 2.0 * max(width / 2.0, _MIN_FILLET_MM)
    return 2.0 * max(width, _MIN_FILLET_MM)


def _amp_for_added(style: str, width: float, added: float) -> float | None:
    """Invert ``_unit_params(...).added`` for a required per-unit addition."""
    if style == "round":
        return added / (math.pi - 2.0)
    radius = max(width, _MIN_FILLET_MM)
    return (added - (2.0 * math.pi - 8.0) * radius) / 2.0


def _build_unit(
    start: tuple[float, float],
    heading: tuple[float, float],
    side: float,
    amp: float,
    style: str,
    width: float,
    layer: str,
    net: str,
) -> tuple[list[OutputSegment], list[OutputArc], tuple[float, float], list[Any]]:
    """Emit one G1 half-ring trombone unit.

    Returns ``(segments, arcs, end, chain)``: the chain preserves the exact
    construction order (arc/straight interleaving) for the G1 check.
    """
    params = _unit_params(style, amp, width)
    if params is None:
        raise MeanderError(f"amplitude {amp} mm is too small for style {style!r}.")
    normal = (
        _left(heading)[0] * side,
        _left(heading)[1] * side,
    )
    segments: list[OutputSegment] = []
    arcs: list[OutputArc] = []
    chain: list[Any] = []

    def line(a: tuple[float, float], b: tuple[float, float]) -> None:
        if math.hypot(b[0] - a[0], b[1] - a[1]) <= 1e-9:
            return
        seg = OutputSegment(x1=a[0], y1=a[1], x2=b[0], y2=b[1], width=width, layer=layer, net=net)
        segments.append(seg)
        chain.append(seg)

    def arc(a: tuple[float, float], mid: tuple[float, float], b: tuple[float, float]) -> None:
        item = OutputArc(start=a, mid=mid, end=b, width=width, layer=layer, net=net)
        arcs.append(item)
        chain.append(item)

    quarter = side * math.pi / 2.0
    p = start
    h = heading
    mid, end, h_new = _turn(p, h, quarter, params.radius)
    arc(p, mid, end)
    p, h = end, h_new
    if params.climb > 1e-9:
        q = (p[0] + normal[0] * params.climb, p[1] + normal[1] * params.climb)
        line(p, q)
        p = q
    mid, end, h_new = _turn(p, h, -side * math.pi, params.radius)
    arc(p, mid, end)
    p, h = end, h_new
    if params.climb > 1e-9:
        q = (p[0] - normal[0] * params.climb, p[1] - normal[1] * params.climb)
        line(p, q)
        p = q
    mid, end, h_new = _turn(p, h, quarter, params.radius)
    arc(p, mid, end)
    return segments, arcs, end, chain


# ---------------------------------------------------------------------------
# Window / clearance helpers
# ---------------------------------------------------------------------------


def _foreign_geometry(pcb_path: str, net: str, data: list | None) -> Any:
    model = build_world_model(pcb_path, net_filter=net, data=data)
    shapes = [
        obs.shape for obs in model.obstacles if obs.shape is not None and not obs.shape.is_empty
    ]
    return (unary_union(shapes) if shapes else None), model.board_outline


def _segment_window(
    segment: CopperSegment,
    region: tuple[float, float, float, float] | None,
    margin: float,
) -> tuple[tuple[float, float], tuple[float, float], float] | None:
    """Legal straight run on *segment* (region-clipped, end-inset)."""
    line = LineString([segment.start, segment.end])
    if region is not None:
        clipped = line.intersection(box(*region))
        candidates = (
            [clipped] if clipped.geom_type == "LineString" else list(getattr(clipped, "geoms", []))
        )
        lines = [
            g
            for g in candidates
            if g.geom_type == "LineString" and not g.is_empty and len(g.coords) >= 2
        ]
        if not lines:
            return None
        line = max(lines, key=lambda g: g.length)
        a = (line.coords[0][0], line.coords[0][1])
        b = (line.coords[-1][0], line.coords[-1][1])
    else:
        a, b = segment.start, segment.end
    if math.hypot(b[0] - a[0], b[1] - a[1]) <= 2.0 * margin:
        return None
    direction = _unit(a, b)
    ws = (a[0] + direction[0] * margin, a[1] + direction[1] * margin)
    we = (b[0] - direction[0] * margin, b[1] - direction[1] * margin)
    return ws, we, math.hypot(we[0] - ws[0], we[1] - ws[1])


def _unit(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    n = math.hypot(b[0] - a[0], b[1] - a[1])
    if n < 1e-12:
        return (1.0, 0.0)
    return ((b[0] - a[0]) / n, (b[1] - a[1]) / n)


def _clear_at(
    p0: tuple[float, float],
    p1: tuple[float, float],
    normal: tuple[float, float],
    distance: float,
    width: float,
    clearance: float,
    foreign: Any,
    outline: Any,
    region_box: Any,
) -> bool:
    # The meander sweeps the whole perpendicular band from the baseline to
    # its amplitude, not just the top line: test the envelope rectangle.
    envelope = Polygon(
        [
            p0,
            p1,
            (p1[0] + normal[0] * distance, p1[1] + normal[1] * distance),
            (p0[0] + normal[0] * distance, p0[1] + normal[1] * distance),
        ]
    )
    if envelope.is_empty:
        envelope = LineString([p0, p1])
    copper = envelope.buffer(width / 2.0, join_style="round")
    if foreign is not None and copper.distance(foreign) < clearance - 1e-9:
        return False
    if region_box is not None and not region_box.covers(copper):
        return False
    if outline is not None:
        limit = outline.buffer(-(width / 2.0))
        if limit.is_empty or not limit.covers(envelope):
            return False
    return True


def _side_space(
    p0: tuple[float, float],
    p1: tuple[float, float],
    normal: tuple[float, float],
    limit: float,
    width: float,
    clearance: float,
    foreign: Any,
    outline: Any,
    region_box: Any,
) -> float:
    """Largest clear offset of the window line along *normal*, in mm."""
    if not _clear_at(p0, p1, normal, 0.0, width, clearance, foreign, outline, region_box):
        return 0.0
    if _clear_at(p0, p1, normal, limit, width, clearance, foreign, outline, region_box):
        return limit
    lo, hi = 0.0, limit
    for _ in range(_FIT_STEPS):
        mid = (lo + hi) / 2.0
        if _clear_at(p0, p1, normal, mid, width, clearance, foreign, outline, region_box):
            lo = mid
        else:
            hi = mid
    return lo


def _audit_elements(
    segments: list[OutputSegment],
    arcs: list[OutputArc],
    width: float,
    clearance: float,
    foreign: Any,
    outline: Any,
    region_box: Any,
) -> bool:
    """Local clearance audit over the generated meander copper."""
    from kcaa.router.pns.direction45 import ArcSeg

    def check(line: LineString) -> bool:
        copper = line.buffer(width / 2.0, cap_style="round")
        if foreign is not None and copper.distance(foreign) < clearance - 1e-9:
            return False
        if region_box is not None and not region_box.covers(copper):
            return False
        if outline is not None:
            limit = outline.buffer(-(width / 2.0))
            if limit.is_empty or not limit.covers(line):
                return False
        return True

    for seg in segments:
        if not check(LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])):
            return False
    for arc in arcs:
        try:
            fit = ArcSeg(start=arc.start, mid=arc.mid, end=arc.end, radius=0.0)
            centre = fit.center()
            radius = math.hypot(arc.start[0] - centre[0], arc.start[1] - centre[1])
            sampled = ArcSeg(start=arc.start, mid=arc.mid, end=arc.end, radius=radius).as_polyline(
                n=_AUDIT_ARC_SAMPLES
            )
        except ValueError:
            sampled = [arc.start, arc.end]
        if not check(LineString(sampled)):
            return False
    return True


# ---------------------------------------------------------------------------
# Fitting
# ---------------------------------------------------------------------------


@dataclass
class _SegmentFit:
    segment: CopperSegment
    window: tuple[tuple[float, float], tuple[float, float], float]
    amp_max: float
    amp_min: float
    n_window: int
    width: float
    spacing: float


def _measure_segment(
    segment: CopperSegment,
    style: str,
    amplitude: float | None,
    spacing: float,
    width: float,
    clearance: float,
    foreign: Any,
    outline: Any,
    region_box: Any,
) -> _SegmentFit:
    """Measure how much amplitude/units this segment can host."""
    seg_width = segment.width if segment.width > 0 else width
    margin = max(_END_MARGIN_FACTOR * seg_width, _MIN_END_MARGIN_MM)
    window = _segment_window(segment, region_box.bounds if region_box is not None else None, margin)
    if window is None:
        raise MeanderRefused("amplitude too small", max_amplitude_mm=0.0, shortfall_mm=0.0)
    ws, we, window_len = window
    heading = _unit(segment.start, segment.end)
    left = _left(heading)
    limit = min(_AMPLITUDE_LIMIT_MM, max(window_len, _MIN_FILLET_MM))
    if amplitude is not None:
        limit = min(limit, amplitude)
    space_left = _side_space(
        ws, we, (-left[0], -left[1]), limit, seg_width, clearance, foreign, outline, region_box
    )
    space_right = _side_space(
        ws, we, (left[0], left[1]), limit, seg_width, clearance, foreign, outline, region_box
    )
    if style == "trombone":
        amp_max = max(space_left, space_right)
    else:
        amp_max = min(space_left, space_right)
    if amplitude is not None:
        amp_max = min(amp_max, amplitude)
    amp_min = _amp_floor(style, seg_width)
    if amp_max < amp_min - 1e-9:
        raise MeanderRefused(
            "insufficient amplitude",
            max_amplitude_mm=round(max(amp_max, 0.0), 6),
            shortfall_mm=0.0,
        )
    params_min = _unit_params(style, amp_min, seg_width)
    if params_min is None:
        raise MeanderRefused("insufficient amplitude", max_amplitude_mm=0.0, shortfall_mm=0.0)
    n_window = int((window_len + spacing) // (params_min.advance + spacing))
    n_window = max(0, min(n_window, 2000))
    if n_window < 1:
        raise MeanderRefused(
            "insufficient amplitude",
            max_amplitude_mm=round(amp_max, 6),
            shortfall_mm=0.0,
        )
    return _SegmentFit(
        segment=segment,
        window=window,
        amp_max=amp_max,
        amp_min=amp_min,
        n_window=n_window,
        width=seg_width,
        spacing=spacing,
    )


def _capacity(fit: _SegmentFit, style: str) -> float:
    """Largest added length this segment can host (any amplitude <= max)."""
    window_len = fit.window[2]
    best = 0.0
    for n in range(1, fit.n_window + 1):
        if style == "round":
            room = window_len - (n - 1) * fit.spacing
            if room <= 0:
                continue
            amp = min(fit.amp_max, room / (2.0 * n))
        else:
            amp = fit.amp_max
        if amp < fit.amp_min - 1e-9:
            continue
        params = _unit_params(style, amp, fit.width)
        if params is None:
            continue
        used = n * params.advance + (n - 1) * fit.spacing
        if used > window_len + 1e-9:
            continue
        best = max(best, n * params.added)
    return best


def _unit_sides(style: str) -> Any:
    if style == "trombone":
        return lambda _i: 1.0
    return lambda i: 1.0 if i % 2 == 0 else -1.0


def _fit_segment(
    fit: _SegmentFit,
    required_added: float,
    tolerance: float,
    style: str,
    amplitude: float | None,
    spacing: float,
    clearance: float,
    foreign: Any,
    outline: Any,
    region_box: Any,
    cancel: CancelToken | None,
) -> MeanderPlan:
    """Fit one segment's units and emit the G1 meander geometry."""
    segment = fit.segment
    full = segment.source or segment
    ws, we, window_len = fit.window
    width = fit.width
    heading = _unit(segment.start, segment.end)
    left = _left(heading)
    if style == "trombone":
        left_space = _side_space(
            ws,
            we,
            (-left[0], -left[1]),
            fit.amp_max + 1e-6,
            width,
            clearance,
            foreign,
            outline,
            region_box,
        )
        right_space = _side_space(
            ws,
            we,
            (left[0], left[1]),
            fit.amp_max + 1e-6,
            width,
            clearance,
            foreign,
            outline,
            region_box,
        )
        side_first = -1.0 if left_space >= right_space else 1.0
        sides = lambda _i: side_first  # noqa: E731
    else:
        sides = _unit_sides(style)

    best: tuple[float, int, float, float] | None = None
    for n in range(1, fit.n_window + 1):
        check_cancel(cancel, "meander-fit")
        if amplitude is not None:
            amp = min(amplitude, fit.amp_max)
        else:
            amp = _amp_for_added(style, width, required_added / n)
            if amp is None:
                continue
            amp = max(fit.amp_min, min(fit.amp_max, amp))
        params = _unit_params(style, amp, width)
        if params is None:
            continue
        used = n * params.advance + (n - 1) * spacing
        if used > window_len + 1e-9:
            continue
        total = n * params.added
        error = abs(total - required_added)
        if best is None or error < best[0]:
            best = (error, n, amp, total)
    if best is None:
        raise MeanderRefused(
            "insufficient amplitude",
            max_amplitude_mm=round(fit.amp_max, 6),
            shortfall_mm=round(max(required_added, 0.0), 6),
        )
    error, n_units, amp_used, total_added = best
    if error > tolerance + 1e-9:
        if total_added < required_added:
            raise MeanderRefused(
                "insufficient amplitude",
                max_amplitude_mm=round(fit.amp_max, 6),
                shortfall_mm=round(required_added - total_added, 6),
            )
        raise MeanderRefused(
            f"the smallest legal meander on this segment adds "
            f"{total_added:.6f} mm; that overshoots the target by "
            f"{total_added - required_added:.6f} mm (tolerance "
            f"{tolerance:.6f} mm)"
        )

    params = _require_unit(_unit_params(style, amp_used, width), amp_used, style)
    used = n_units * params.advance + (n_units - 1) * spacing
    cursor = window_len / 2.0 - used / 2.0
    offset = (ws[0] + heading[0] * cursor, ws[1] + heading[1] * cursor)
    segments: list[OutputSegment] = []
    arcs: list[OutputArc] = []
    chain: list[Any] = []
    points: list[tuple[float, float]] = []
    baseline_start = offset
    unit_segments: list[OutputSegment] = []
    for i in range(n_units):
        check_cancel(cancel, "meander-build")
        built_segments, unit_arcs, end, unit_chain = _build_unit(
            offset,
            heading,
            sides(i),
            amp_used,
            style,
            width,
            segment.layer,
            segment.net,
        )
        unit_segments.extend(built_segments)
        arcs.extend(unit_arcs)
        chain.extend(unit_chain)
        points.extend([offset, end])
        if i + 1 < n_units and spacing > 0.0:
            gap_end = (end[0] + heading[0] * spacing, end[1] + heading[1] * spacing)
            gap = OutputSegment(
                x1=end[0],
                y1=end[1],
                x2=gap_end[0],
                y2=gap_end[1],
                width=width,
                layer=segment.layer,
                net=segment.net,
            )
            unit_segments.append(gap)
            chain.append(gap)
            points.append(gap_end)
            offset = gap_end
        else:
            offset = (end[0] + heading[0] * spacing, end[1] + heading[1] * spacing)
    last_end = end
    prefix = OutputSegment(
        x1=full.start[0],
        y1=full.start[1],
        x2=baseline_start[0],
        y2=baseline_start[1],
        width=width,
        layer=segment.layer,
        net=segment.net,
    )
    suffix = OutputSegment(
        x1=last_end[0],
        y1=last_end[1],
        x2=full.end[0],
        y2=full.end[1],
        width=width,
        layer=segment.layer,
        net=segment.net,
    )
    segments = [prefix, *unit_segments, suffix]
    chain = [prefix, *chain, suffix]

    # Exact geometric delta: new copper minus the original segment.
    new_len = math.fsum(math.hypot(item.x2 - item.x1, item.y2 - item.y1) for item in segments)
    new_len += math.fsum(arc_length_mm(arc.start, arc.mid, arc.end) for arc in arcs)
    added = new_len - full.length_mm

    # Audit only the NEW meander copper: the re-emitted prefix/suffix is the
    # original, already-clean track (and may legitimately lie outside a
    # per-item region).
    if not _audit_elements(unit_segments, arcs, width, clearance, foreign, outline, region_box):
        raise MeanderRefused(
            "insufficient amplitude",
            max_amplitude_mm=round(fit.amp_max, 6),
            shortfall_mm=round(max(required_added - added, 0.0), 6),
        )

    return MeanderPlan(
        net=segment.net,
        current_mm=0.0,
        target_mm=0.0,
        tolerance_mm=tolerance,
        achieved_mm=0.0,
        added_mm=round(added, 6),
        style=style,
        amplitude_mm=round(amp_used, 6),
        segments=segments,
        arcs=arcs,
        chain=chain,
        removed=[full],
        replacements=[segment],
        points=points,
    )


def segment_can_host_meander(segment: CopperSegment) -> bool:
    """True when the segment is long enough for at least one meander unit."""
    return segment.length_mm > 2.0 * max(
        _END_MARGIN_FACTOR * (segment.width or 0.0), _MIN_END_MARGIN_MM
    )


def _along_record(
    point: tuple[float, float],
    origin: tuple[float, float],
    unit: tuple[float, float],
) -> float:
    """Signed distance of ``point`` along a record's centreline."""
    return (point[0] - origin[0]) * unit[0] + (point[1] - origin[1]) * unit[1]


def _off_record(
    point: tuple[float, float],
    origin: tuple[float, float],
    unit: tuple[float, float],
) -> float:
    """Perpendicular distance of ``point`` from a record's centreline."""
    return abs((point[0] - origin[0]) * unit[1] - (point[1] - origin[1]) * unit[0])


def _merge_pieces(segments: list[CopperSegment]) -> list[CopperSegment]:
    """At most one placement window per source record.

    ``pad_to_pad_segments`` (and the skew uncoupled-window clipper) can
    return several pieces of one file record.  Each piece would otherwise
    become its own plan, and ``apply_plans`` would remove the source record
    twice.  Contiguous pieces on the record's centreline are merged into
    the single on-tree window; non-contiguous pieces keep the longest
    window, so a record still hosts at most one meander plan.
    """
    groups: dict[int, list[CopperSegment]] = {}
    order: list[int] = []
    for segment in segments:
        key = id(segment.source) if segment.source is not None else id(segment)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(segment)
    merged: list[CopperSegment] = []
    for key in order:
        pieces = groups[key]
        if len(pieces) == 1 or pieces[0].source is None:
            merged.extend(pieces)
            continue
        source = pieces[0].source
        unit = _unit(source.start, source.end)
        ordered = [
            piece
            for _, piece in sorted(
                ((_along_record(piece.start, source.start, unit), piece) for piece in pieces),
                key=lambda pair: pair[0],
            )
        ]
        contiguous = all(
            _off_record(piece.start, source.start, unit) <= 1e-6
            and _off_record(piece.end, source.start, unit) <= 1e-6
            for piece in pieces
        )
        if contiguous:
            for first, second in zip(ordered, ordered[1:]):
                if (
                    abs(
                        _along_record(second.start, source.start, unit)
                        - _along_record(first.end, source.start, unit)
                    )
                    > 1e-3
                ):
                    contiguous = False
                    break
        first, last = ordered[0], ordered[-1]
        span = _along_record(last.end, source.start, unit) - _along_record(
            first.start, source.start, unit
        )
        if contiguous and span > 0:
            merged.append(
                CopperSegment(
                    start=first.start,
                    end=last.end,
                    layer=first.layer,
                    net=first.net,
                    length_mm=span,
                    width=max(piece.width for piece in pieces),
                    source=source,
                )
            )
        else:
            merged.append(max(pieces, key=lambda piece: piece.length_mm))
    return merged


def plan_tuning(
    pcb_path: str,
    item: TuneItem,
    current_mm: float,
    *,
    style: str = "trombone",
    amplitude_mm: float | None = None,
    spacing_mm: float = 0.0,
    data: list | None = None,
    segments: list[CopperSegment] | None = None,
    cancel: CancelToken | None = None,
) -> MeanderPlan | None:
    """Plan the meanders for one net.

    Args:
        pcb_path: Board path.
        item: Net, absolute target, tolerance and optional region.
        current_mm: The net's written copper length (from ``length.py``).
        style: ``trombone`` (default), ``accordion`` or ``round``.
        amplitude_mm: Explicit amplitude cap; ``None`` lets the fitter use
            the measured clearance maximum.
        spacing_mm: Straight baseline between units.
        segments: Restrict meander placement to these segments (used by the
            diff-pair skew tuner, which may only touch uncoupled spans).
            ``None`` considers every straight segment of the net.

    Returns:
        A :class:`MeanderPlan`, or ``None`` when the net is already inside
        its tolerance (no-op).

    Raises:
        MeanderRefused: the legal window cannot add the required length.
        MeanderError: invalid target/geometry (e.g. target would shorten).
    """
    check_cancel(cancel, "meander")
    if style not in ("trombone", "accordion", "round"):
        raise MeanderError(f"unknown style {style!r}.")
    if item.tolerance_mm <= 0:
        raise MeanderError("tolerance_mm must be > 0.")
    delta = item.target_mm - current_mm
    if abs(delta) <= item.tolerance_mm:
        return None
    if delta < 0:
        raise MeanderRefused(
            f"target {item.target_mm:.6f} mm is shorter than the net "
            f"({current_mm:.6f} mm); shortening a net by deleting vias is "
            "out of scope for this issue"
        )
    all_segments = (
        list(segments) if segments is not None else net_segments(pcb_path, item.net, data=data)
    )
    if not all_segments:
        raise MeanderRefused(
            f"net {item.net!r} has no eligible segment to tune.",
            max_amplitude_mm=0.0,
            shortfall_mm=round(max(delta, 0.0), 6),
        )
    candidates = [
        seg
        for seg in _merge_pieces(list(all_segments))
        if seg.length_mm > 2.0 * max(_END_MARGIN_FACTOR * (seg.width or 0.0), _MIN_END_MARGIN_MM)
    ]
    if not candidates:
        raise MeanderRefused(
            f"net {item.net!r} has no segment long enough for a meander.",
            max_amplitude_mm=0.0,
            shortfall_mm=round(max(delta, 0.0), 6),
        )
    foreign, outline = _foreign_geometry(pcb_path, item.net, data)
    region_box = box(*item.region) if item.region is not None else None

    width = max((seg.width for seg in candidates if seg.width > 0), default=0.0)
    if width <= 0:
        raise MeanderError(f"net {item.net!r} has no track width on its segments.")
    clearance = _default_clearance(pcb_path, net=item.net)

    measured: list[tuple[float, _SegmentFit]] = []
    best_amp = 0.0
    for seg in candidates:
        check_cancel(cancel, "meander-window")
        try:
            fit = _measure_segment(
                seg,
                style,
                amplitude_mm,
                spacing_mm,
                width,
                clearance,
                foreign,
                outline,
                region_box,
            )
        except MeanderRefused:
            continue
        capacity = _capacity(fit, style)
        if capacity <= 0:
            continue
        best_amp = max(best_amp, fit.amp_max)
        measured.append((capacity, fit))

    if not measured:
        raise MeanderRefused(
            "insufficient amplitude",
            max_amplitude_mm=round(best_amp, 6),
            shortfall_mm=round(delta, 6),
        )
    total_capacity = math.fsum(capacity for capacity, _ in measured)
    if total_capacity + item.tolerance_mm < delta:
        raise MeanderRefused(
            "insufficient amplitude",
            max_amplitude_mm=round(best_amp, 6),
            shortfall_mm=round(delta - total_capacity, 6),
        )

    measured.sort(key=lambda pair: pair[0], reverse=True)
    plans: list[MeanderPlan] = []
    remaining = delta
    for capacity, fit in measured:
        if remaining <= 1e-9:
            break
        take = min(remaining, capacity)
        try:
            plan = _fit_segment(
                fit,
                take,
                item.tolerance_mm,
                style,
                amplitude_mm,
                spacing_mm,
                clearance,
                foreign,
                outline,
                region_box,
                cancel,
            )
        except MeanderRefused:
            continue
        plans.append(plan)
        remaining -= plan.added_mm
    if not plans:
        raise MeanderRefused(
            "insufficient amplitude",
            max_amplitude_mm=round(best_amp, 6),
            shortfall_mm=round(delta, 6),
        )

    added = math.fsum(plan.added_mm for plan in plans)
    achieved = current_mm + added
    if abs(achieved - item.target_mm) > item.tolerance_mm + 1e-9:
        if achieved < item.target_mm:
            raise MeanderRefused(
                "insufficient amplitude",
                max_amplitude_mm=round(best_amp, 6),
                shortfall_mm=round(item.target_mm - achieved, 6),
            )
        raise MeanderRefused(
            f"planned copper reaches {achieved:.6f} mm, outside the target "
            f"{item.target_mm:.6f} +/- {item.tolerance_mm:.6f} mm"
        )

    return MeanderPlan(
        net=item.net,
        current_mm=round(current_mm, 6),
        target_mm=round(item.target_mm, 6),
        tolerance_mm=item.tolerance_mm,
        achieved_mm=round(achieved, 6),
        added_mm=round(added, 6),
        style=style,
        amplitude_mm=round(max(plan.amplitude_mm for plan in plans), 6),
        segments=[seg for plan in plans for seg in plan.segments],
        arcs=[arc for plan in plans for arc in plan.arcs],
        chain=[item for plan in plans for item in plan.chain],
        removed=[seg for plan in plans for seg in plan.removed],
        replacements=[seg for plan in plans for seg in plan.replacements],
        points=[pt for plan in plans for pt in plan.points],
    )


# ---------------------------------------------------------------------------
# Tree mutation (delete replaced segments, append new copper)
# ---------------------------------------------------------------------------


def _point(node: list, tag: str) -> tuple[float, float] | None:
    for sub in node:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == tag:
            try:
                return (float(sub[1]), float(sub[2]))
            except (TypeError, ValueError):
                return None
    return None


def _matches(node: list, segment: CopperSegment) -> bool:
    start = _point(node, "start")
    end = _point(node, "end")
    if start is None or end is None:
        return False
    forward = (
        abs(start[0] - segment.start[0]) <= 1e-6
        and abs(start[1] - segment.start[1]) <= 1e-6
        and abs(end[0] - segment.end[0]) <= 1e-6
        and abs(end[1] - segment.end[1]) <= 1e-6
    )
    backward = (
        abs(start[0] - segment.end[0]) <= 1e-6
        and abs(start[1] - segment.end[1]) <= 1e-6
        and abs(end[0] - segment.start[0]) <= 1e-6
        and abs(end[1] - segment.start[1]) <= 1e-6
    )
    if not (forward or backward):
        return False
    layer = None
    for sub in node:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "layer":
            layer = _sym(sub[1])
            break
    return layer == segment.layer


def _segment_node(segment: OutputSegment) -> list[Any]:
    from sexpdata import Symbol

    return [
        Symbol("segment"),
        [Symbol("start"), segment.x1, segment.y1],
        [Symbol("end"), segment.x2, segment.y2],
        [Symbol("width"), segment.width],
        [Symbol("layer"), segment.layer],
        [Symbol("net"), segment.net],
    ]


def _arc_node(arc: OutputArc) -> list[Any]:
    from sexpdata import Symbol

    return [
        Symbol("arc"),
        [Symbol("start"), arc.start[0], arc.start[1]],
        [Symbol("mid"), arc.mid[0], arc.mid[1]],
        [Symbol("end"), arc.end[0], arc.end[1]],
        [Symbol("width"), arc.width],
        [Symbol("layer"), arc.layer],
        [Symbol("net"), arc.net],
    ]


def apply_plans(data: list, plans: list[MeanderPlan]) -> dict[str, int]:
    """Delete each plan's replaced segments and append its copper in place.

    Raises:
        MeanderError: a replaced segment is no longer present (the board
            changed since planning).  The caller must then write nothing.
    """
    removed_count = 0
    for plan in plans:
        for original in plan.removed:
            matched = False
            for index, item in enumerate(data):
                if not (isinstance(item, list) and item and _sym(item[0]) == "segment"):
                    continue
                if _matches(item, original):
                    data.pop(index)
                    matched = True
                    removed_count += 1
                    break
            if not matched:
                raise MeanderError(
                    f"segment {original.start} -> {original.end} on "
                    f"{original.layer} is no longer on the board; nothing written"
                )
        for segment in plan.segments:
            data.append(_segment_node(segment))
        for arc in plan.arcs:
            data.append(_arc_node(arc))
    return {"removed": removed_count, "added": sum(len(p.segments) + len(p.arcs) for p in plans)}
