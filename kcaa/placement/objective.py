"""Single analytic placement objective shared by the score tool and the optimizer.

Every metric in this module has exactly one implementation.  ``score_placement``
reports the metrics for display and :class:`PlacementObjective` feeds the same
unrounded values into the scalar :math:`J`; the optimizer (stage 2) consumes
:class:`PlacementObjective` directly.  Nothing here rounds: rounding happens at
the reporting boundary only, so the optimizer and the report never disagree on
the inputs to ``J``.

Scalar objective::

    J = w_h * HPWL / HPWL_0 + w_c * peak / peak_0 + w_d * decap / decap_0

A term is omitted (not zeroed) when its current value or its baseline is
``None`` or non-positive: dividing by a zero baseline is undefined, and an
absent decap metric means the board has no decaps or no IC power pads.  The
reported ``effective_weight_sum`` always reflects the terms that actually
contributed, so a caller can reproduce ``J`` from the report alone.

Density caliber
---------------
The density term measures courtyard **area fraction** on a fixed 5 mm
reporting grid anchored at the board bounds minimum::

    density(cell) = sum_fp area(courtyard_bbox(fp) intersect cell) / cell_area

The fraction is dimensionless, so one large part can weigh more than several
small ones -- package size matters.  A value above 1.0 means courtyards
overlap, i.e. the placement is illegal; it is never clamped so the overlap
stays visible.  ``mean`` averages the fraction over **all** ``nx * ny`` cells
(equivalently: total clipped courtyard area / total grid area), not over the
occupied cells only.  ``peak`` is the largest cell fraction and the hotspot
is that cell's centre.  Ties are broken by the lexicographically smallest
``(ix, iy)`` cell index.  Courtyard area outside the grid is clipped and not
counted, and the grid is ``max(1, ceil(board_extent / 5 mm))`` cells per axis,
so it may extend past the board outline.  The 5 mm edge is fixed, not
configurable: it is the reporting grid, while the analytic optimizer measures
the same field on its own finer bin grid
(:data:`kcaa.placement.analytic.DENSITY_BIN_MM`).

:func:`accumulate_courtyard_area` is the single "courtyard area intersect
cell" implementation in the codebase; the analytic solver accumulates its
electrostatic occupancy through the same function.

All inputs are parsed PCB S-expression trees.  The module is deterministic: no
randomness, no clock, no global state.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping, MutableSequence
from dataclasses import dataclass
import math
import re
from typing import Any

import numpy as np

from kcaa.tools.pcb_placement_helpers import (
    _compute_hpwl,
    _get_all_footprint_bboxes,
    _get_board_bounds_or_fallback,
    _get_fp_pads_world,
)
from kcaa.utils.pcb_footprint_utils import get_fp_at, get_fp_property
from kcaa.utils.sexp_utils import sym_str as _sym

#: Fixed density reporting-grid cell edge in mm.  Anchored at the board
#: bounds minimum; reported verbatim by ``score_placement``.  Not configurable.
DENSITY_GRID_MM: float = 5.0

#: Nets that carry a supply rail to decoupling capacitors.
POWER_NET_RE = re.compile(r"VCC|VDD|VEE|VSS|VBAT|3V3|3\.3V|5V|12V|\bPWR\b|AVCC|DVCC", re.IGNORECASE)

#: Ground-return nets.  They connect to a copper plane, so their physical
#: proximity to IC pads is irrelevant for decoupling effectiveness.  VSS and VEE
#: match :data:`POWER_NET_RE` but must be excluded when recording decap supply
#: pads to avoid measuring GND-plane distance instead of supply-trace distance.
#: The pad ordering in the S-expression is not guaranteed, so a ground-pad-first
#: footprint would silently record the wrong pad if :data:`POWER_NET_RE` alone
#: decided which pad is the supply pad.
GROUND_NET_RE = re.compile(r"VSS|VEE|GND|AGND|DGND|PGND", re.IGNORECASE)

#: Footprint references that identify an IC regardless of pad count.
_IC_PREFIXES: frozenset[str] = frozenset({"U", "IC"})

#: Footprints with more pads than this are treated as ICs even without a U/IC
#: prefix (e.g. a connector used as a supply entry point).
_IC_MIN_PAD_COUNT: int = 8

#: A decoupling capacitor is a two-pad (or single-pad) capacitor.
_DECAP_MAX_PAD_COUNT: int = 2


@dataclass(frozen=True)
class DensityResult:
    """Courtyard-area density on the fixed :data:`DENSITY_GRID_MM` grid.

    Attributes:
        peak: Peak courtyard area fraction of a grid cell, dimensionless.
            ``area(courtyard_bbox ∩ cell) / cell_area`` summed over footprints;
            above 1.0 only when courtyards overlap.  Unrounded.
        mean: Mean area fraction over **all** ``nx * ny`` grid cells
            (total clipped courtyard area / total grid area).  Unrounded.
        peak_component_count: Legacy diagnostic -- the number of courtyard-bbox
            centres in the most crowded cell.  Counts, not area: a 0402 and a
            BGA each contribute 1.
        hotspot_x: World X of the area-peak cell's centre in mm (unrounded).
        hotspot_y: World Y of the area-peak cell's centre in mm (unrounded).
        grid_size_mm: Fixed cell edge length in mm.
    """

    peak: float
    mean: float
    peak_component_count: int
    hotspot_x: float
    hotspot_y: float
    grid_size_mm: float = DENSITY_GRID_MM


@dataclass(frozen=True)
class WorstContributor:
    """One footprint's mean distance to the centroids of its connected nets."""

    reference: str
    avg_displacement_mm: float


@dataclass(frozen=True)
class DecapPair:
    """One decap supply pad paired with its nearest same-net IC power pad.

    ``cap_x``/``cap_y`` are the supply pad's world position when the pair was
    captured; ``cap_offset_x``/``cap_offset_y`` give the same pad relative to
    the capacitor's anchor so a placement optimizer can follow the anchor when
    it moves the capacitor.
    """

    cap_reference: str
    net: str
    cap_x: float
    cap_y: float
    cap_offset_x: float
    cap_offset_y: float
    ic_x: float
    ic_y: float


@dataclass(frozen=True)
class ObjectiveWeights:
    """Relative importance of each normalized objective term.

    Args:
        hpwl: Weight of the HPWL term.
        density: Weight of the peak-density term.
        decap: Weight of the decap-proximity term.

    Raises:
        ValueError: A weight is negative or non-finite, or all weights are zero.
    """

    hpwl: float = 1.0
    density: float = 0.3
    decap: float = 0.2

    def __post_init__(self) -> None:
        for name in ("hpwl", "density", "decap"):
            value = getattr(self, name)
            if not math.isfinite(value):
                raise ValueError(f"Objective weight {name!r} must be finite, got {value!r}")
            if value < 0.0:
                raise ValueError(f"Objective weight {name!r} must be >= 0, got {value!r}")
        if self.hpwl == 0.0 and self.density == 0.0 and self.decap == 0.0:
            raise ValueError("At least one objective weight must be positive")

    @classmethod
    def from_mapping(cls, weights: Mapping[str, float] | None) -> ObjectiveWeights:
        """Build weights from a ``{"hpwl": ..., "density": ..., "decap": ...}`` mapping.

        Missing keys keep their default.  Unknown keys are rejected so a typo
        cannot silently leave the default in force.

        Raises:
            ValueError: Unknown key, non-numeric value, or invalid weights.
        """
        if weights is None:
            return cls()
        known = {"hpwl", "density", "decap"}
        unknown = sorted(set(weights) - known)
        if unknown:
            raise ValueError(f"Unknown objective weight key(s): {', '.join(unknown)}")
        values: dict[str, float] = {}
        for key, value in weights.items():
            try:
                values[key] = float(value)
            except (TypeError, ValueError):
                raise ValueError(
                    f"Objective weight {key!r} must be a number, got {value!r}"
                ) from None
        return cls(**values)

    def as_dict(self) -> dict[str, float]:
        """Return the weights as a plain dict."""
        return {"hpwl": self.hpwl, "density": self.density, "decap": self.decap}


@dataclass(frozen=True)
class ObjectiveBaseline:
    """Reference metric values captured from the board before optimization.

    A ``None`` reference makes the corresponding objective term inapplicable —
    either the metric is absent on the board (decap proximity) or no basis was
    recorded.  A zero or negative reference likewise omits the term because the
    normalization would be undefined.

    ``peak_density`` is a courtyard **area fraction** (issue #433), not a
    component count.  A caller-supplied count-era value (e.g. ``4``) is
    semantically stale and cannot be compared with the current metric.

    Use :meth:`from_board` to capture the current board state, or
    :meth:`from_mapping` to accept a caller-supplied basis.
    """

    hpwl_mm: float | None
    peak_density: float | None
    decap_proximity_mm: float | None

    @classmethod
    def from_board(cls, data: list[Any]) -> ObjectiveBaseline:
        """Capture the three metrics of *data* as the baseline."""
        return cls(
            hpwl_mm=hpwl_mm(data),
            peak_density=float(peak_density(data).peak),
            decap_proximity_mm=decap_proximity_mm(data),
        )

    @classmethod
    def from_mapping(cls, baseline: Mapping[str, float | None] | None) -> ObjectiveBaseline:
        """Build a baseline from a metric-name mapping.

        Missing keys are treated as ``None`` (the term is omitted).  Unknown
        keys are rejected so a typo cannot silently omit a term the caller
        intended to supply.  ``peak_density`` must be a courtyard area
        fraction (the current caliber); a count-era number is stale.

        Raises:
            ValueError: Unknown key or a non-numeric value.
        """
        if baseline is None:
            return cls(hpwl_mm=None, peak_density=None, decap_proximity_mm=None)
        known = {"hpwl_mm", "peak_density", "decap_proximity_mm"}
        unknown = sorted(set(baseline) - known)
        if unknown:
            raise ValueError(f"Unknown baseline key(s): {', '.join(unknown)}")
        values: dict[str, float | None] = {}
        for key, value in baseline.items():
            if value is None:
                values[key] = None
                continue
            try:
                values[key] = float(value)
            except (TypeError, ValueError):
                raise ValueError(
                    f"Baseline {key!r} must be a number or None, got {value!r}"
                ) from None
        return cls(
            hpwl_mm=values.get("hpwl_mm"),
            peak_density=values.get("peak_density"),
            decap_proximity_mm=values.get("decap_proximity_mm"),
        )

    def as_dict(self) -> dict[str, float | None]:
        """Return the baseline as a plain dict keyed by metric name."""
        return {
            "hpwl_mm": self.hpwl_mm,
            "peak_density": self.peak_density,
            "decap_proximity_mm": self.decap_proximity_mm,
        }


@dataclass(frozen=True)
class ObjectiveResult:
    """Unrounded metrics, normalized terms and the scalar objective.

    Attributes:
        hpwl_mm: Current HPWL in mm.
        peak_density: Current peak courtyard area fraction of a 5 mm cell.
        mean_density: Mean courtyard area fraction over all grid cells.
        peak_component_count: Legacy diagnostic -- courtyard centres in the
            most crowded cell.
        decap_proximity_mm: Current decap proximity in mm, or ``None`` when the
            board has no decaps or no IC power pads.
        hpwl_term: ``hpwl_mm / baseline.hpwl_mm``, or ``None`` when omitted.
        density_term: ``peak_density / baseline.peak_density``, or ``None``.
        decap_term: ``decap_proximity_mm / baseline.decap_proximity_mm``, or
            ``None``.
        j: Weighted sum of the contributing terms, or ``None`` when no term
            contributes (every term omitted or every weight zero).  An
            undefined objective is never reported as ``0.0``.
        effective_weight_sum: Sum of the weights of the contributing terms, so
            a caller can reproduce ``j`` from the reported basis.  ``0.0``
            means nothing contributed and ``j`` is ``None``.
    """

    hpwl_mm: float
    peak_density: float
    mean_density: float
    peak_component_count: int
    decap_proximity_mm: float | None
    hpwl_term: float | None
    density_term: float | None
    decap_term: float | None
    j: float | None
    effective_weight_sum: float


@dataclass(frozen=True)
class PlacementObjective:
    """Scalar placement objective ``J`` over a captured baseline.

    Args:
        weights: Term weights.
        baseline: Reference values captured before optimization.
    """

    weights: ObjectiveWeights
    baseline: ObjectiveBaseline

    def evaluate(self, data: list[Any]) -> ObjectiveResult:
        """Compute the metrics of *data* and evaluate ``J`` against the baseline."""
        hpwl_value = hpwl_mm(data)
        density = peak_density(data)
        decap_value = decap_proximity_mm(data)

        hpwl_term = _normalize(hpwl_value, self.baseline.hpwl_mm)
        density_term = _normalize(density.peak, self.baseline.peak_density)
        decap_term = _normalize(decap_value, self.baseline.decap_proximity_mm)

        j_value = 0.0
        effective_weight_sum = 0.0
        for weight, term in (
            (self.weights.hpwl, hpwl_term),
            (self.weights.density, density_term),
            (self.weights.decap, decap_term),
        ):
            if term is None:
                continue
            j_value += weight * term
            effective_weight_sum += weight
        j = None if effective_weight_sum == 0.0 else j_value

        return ObjectiveResult(
            hpwl_mm=hpwl_value,
            peak_density=density.peak,
            mean_density=density.mean,
            peak_component_count=density.peak_component_count,
            decap_proximity_mm=decap_value,
            hpwl_term=hpwl_term,
            density_term=density_term,
            decap_term=decap_term,
            j=j,
            effective_weight_sum=effective_weight_sum,
        )


def _normalize(value: float | None, baseline: float | None) -> float | None:
    """Divide *value* by *baseline*, or return ``None`` when the term is undefined."""
    if value is None or baseline is None or baseline <= 0.0:
        return None
    return value / baseline


def _iter_footprints(data: list[Any]) -> Iterator[list[Any]]:
    """Yield every footprint node in *data*."""
    for item in data:
        if isinstance(item, list) and len(item) > 0 and _sym(item[0]) == "footprint":
            yield item


def hpwl_mm(data: list[Any]) -> float:
    """Total half-perimeter wirelength in mm, unrounded.

    Delegates to the shared placement-helper implementation so there is exactly
    one HPWL definition in the codebase.
    """
    return _compute_hpwl(data)


def accumulate_courtyard_area(
    occupancy: MutableSequence[MutableSequence[float]] | np.ndarray,
    box: tuple[float, float, float, float],
    origin_x: float,
    origin_y: float,
    cell_w: float,
    cell_h: float,
) -> None:
    """Add the box's overlap area with every grid cell it touches.

    This is the single courtyard-area overlap implementation in the codebase:
    the 5 mm reporting grid below and the analytic solver's electrostatic bin
    grid both accumulate through it.

    Args:
        occupancy: Row-major ``[ny][nx]`` accumulator in mm².  A NumPy array or
            any mutable sequence of mutable float rows; modified in place.
        box: World-coordinate box ``(min_x, min_y, max_x, max_y)`` in mm.
        origin_x: World X of the grid's left edge.
        origin_y: World Y of the grid's top edge.
        cell_w: Cell width in mm.
        cell_h: Cell height in mm.

    The accumulator's bounds clip the box: only the part of *box* that lies
    inside the grid is added.  A degenerate or inverted box adds nothing.

    Raises:
        ValueError: *cell_w* or *cell_h* is non-positive.
    """
    if cell_w <= 0.0 or cell_h <= 0.0:
        raise ValueError(f"Grid cell size must be positive, got {cell_w!r} x {cell_h!r}")
    ny = len(occupancy)
    if ny == 0:
        return
    nx = len(occupancy[0])
    if nx == 0:
        return
    min_x, min_y, max_x, max_y = box
    if max_x <= min_x or max_y <= min_y:
        return

    i0 = max(0, int(math.floor((min_x - origin_x) / cell_w)))
    i1 = min(nx - 1, int(math.ceil((max_x - origin_x) / cell_w)) - 1)
    j0 = max(0, int(math.floor((min_y - origin_y) / cell_h)))
    j1 = min(ny - 1, int(math.ceil((max_y - origin_y) / cell_h)) - 1)
    for j in range(j0, j1 + 1):
        top = origin_y + j * cell_h
        overlap_y = min(max_y, top + cell_h) - max(min_y, top)
        if overlap_y <= 0.0:
            continue
        for i in range(i0, i1 + 1):
            left = origin_x + i * cell_w
            overlap_x = min(max_x, left + cell_w) - max(min_x, left)
            if overlap_x > 0.0:
                occupancy[j][i] += overlap_x * overlap_y


def peak_density(data: list[Any]) -> DensityResult:
    """Courtyard area-fraction density on the fixed :data:`DENSITY_GRID_MM` grid.

    Each footprint contributes ``area(courtyard_bbox ∩ cell)`` to every cell
    its bounding box touches (see :func:`accumulate_courtyard_area`); dividing
    by the cell area gives a dimensionless fraction, so package size matters
    and a 0402 no longer weighs as much as a BGA.  The grid is anchored at the
    board bounds minimum with ``max(1, ceil(extent / 5 mm))`` cells per axis;
    courtyard parts outside it are clipped (the fixture's two overhanging
    connectors make this observable).

    ``mean`` is the average over all ``nx * ny`` cells, ``peak`` is the largest
    cell fraction, and the hotspot is that cell's centre (ties resolved to the
    lexicographically smallest ``(ix, iy)``).  ``peak_component_count`` keeps
    the legacy count caliber as a diagnostic.

    A board with no courtyard geometry yields ``peak == 0.0``, ``mean == 0.0``,
    ``peak_component_count == 0`` and a ``(0.0, 0.0)`` hotspot.  The same
    hotspot applies when geometry exists but every courtyard is clipped out
    of the grid (no cell has positive coverage).
    """
    if DENSITY_GRID_MM <= 0.0:
        raise ValueError(f"DENSITY_GRID_MM must be positive, got {DENSITY_GRID_MM!r}")

    bounds = _get_board_bounds_or_fallback(data)
    bboxes = _get_all_footprint_bboxes(data)
    if not bboxes:
        return DensityResult(
            peak=0.0,
            mean=0.0,
            peak_component_count=0,
            hotspot_x=0.0,
            hotspot_y=0.0,
        )

    origin_x = bounds["min_x"]
    origin_y = bounds["min_y"]
    width = bounds["max_x"] - origin_x
    height = bounds["max_y"] - origin_y
    nx = max(1, int(math.ceil(width / DENSITY_GRID_MM)))
    ny = max(1, int(math.ceil(height / DENSITY_GRID_MM)))
    grid = [[0.0] * nx for _ in range(ny)]

    # Legacy count diagnostic: courtyard-bbox centres per cell, exactly the
    # pre-#433 definition.  It is not clipped to the grid, so it reproduces
    # the old peak value bit-for-bit on any board.
    cell_counts: dict[tuple[int, int], int] = defaultdict(int)
    for fp_bbox in bboxes:
        accumulate_courtyard_area(
            grid,
            (fp_bbox["min_x"], fp_bbox["min_y"], fp_bbox["max_x"], fp_bbox["max_y"]),
            origin_x,
            origin_y,
            DENSITY_GRID_MM,
            DENSITY_GRID_MM,
        )
        cx = (fp_bbox["min_x"] + fp_bbox["max_x"]) / 2
        cy = (fp_bbox["min_y"] + fp_bbox["max_y"]) / 2
        cell = (
            int((cx - origin_x) / DENSITY_GRID_MM),
            int((cy - origin_y) / DENSITY_GRID_MM),
        )
        cell_counts[cell] += 1

    cell_area = DENSITY_GRID_MM * DENSITY_GRID_MM
    peak = 0.0
    peak_ix = 0
    peak_iy = 0
    total = 0.0
    # Column-major scan (ix outer, iy inner) visits cells in lexicographic
    # (ix, iy) order, so ``>`` keeps the lexicographically smallest maximum.
    for ix in range(nx):
        for iy in range(ny):
            fraction = grid[iy][ix] / cell_area
            total += fraction
            if fraction > peak:
                peak = fraction
                peak_ix = ix
                peak_iy = iy

    if peak > 0.0:
        hotspot_x = origin_x + (peak_ix + 0.5) * DENSITY_GRID_MM
        hotspot_y = origin_y + (peak_iy + 0.5) * DENSITY_GRID_MM
    else:
        hotspot_x = 0.0
        hotspot_y = 0.0

    return DensityResult(
        peak=peak,
        mean=total / (nx * ny),
        peak_component_count=max(cell_counts.values()),
        hotspot_x=hotspot_x,
        hotspot_y=hotspot_y,
    )


def _collect_decap_metrics(
    data: list[Any],
) -> tuple[list[tuple[str, str, float, float]], list[tuple[str, str, float, float, float, float]]]:
    """Return ``(ic_power_pads, decap_supply_pads)`` in world coordinates.

    ICs are footprints with a ``U``/``IC`` prefix or more than
    :data:`_IC_MIN_PAD_COUNT` pads; their power pads are recorded per net.
    Decaps are ``C`` footprints with at most :data:`_DECAP_MAX_PAD_COUNT` pads;
    only the first supply-rail pad is recorded, skipping ground-return nets.

    Each decap entry is ``(ref, net, x, y, offset_x, offset_y)`` where the
    offset is the supply pad relative to the capacitor's anchor.
    """
    ic_power_pads: list[tuple[str, str, float, float]] = []  # (ref, net, x, y)
    decap_positions: list[tuple[str, str, float, float, float, float]] = []

    for item in _iter_footprints(data):
        ref = get_fp_property(item, "Reference") or ""
        match = re.match(r"[A-Za-z]+", ref)
        prefix = match.group(0).upper() if match else ""
        pads = _get_fp_pads_world(item)
        pad_count = len(pads)

        if prefix in _IC_PREFIXES or pad_count > _IC_MIN_PAD_COUNT:
            for pad in pads:
                if pad["net"] and POWER_NET_RE.search(pad["net"]):
                    ic_power_pads.append((ref, pad["net"], pad["x"], pad["y"]))
        elif prefix == "C" and pad_count <= _DECAP_MAX_PAD_COUNT:
            anchor_x, anchor_y, _ = get_fp_at(item)
            # Record the supply-rail pad of the decoupling cap (not the GND
            # return pad).  break after the first supply pad because a decap
            # typically has exactly one supply net.
            for pad in pads:
                if (
                    pad["net"]
                    and POWER_NET_RE.search(pad["net"])
                    and not GROUND_NET_RE.search(pad["net"])
                ):
                    decap_positions.append(
                        (
                            ref,
                            pad["net"],
                            pad["x"],
                            pad["y"],
                            pad["x"] - anchor_x,
                            pad["y"] - anchor_y,
                        )
                    )
                    break

    return ic_power_pads, decap_positions


def decap_pairs(data: list[Any]) -> list[DecapPair]:
    """Pair every decap supply pad with its nearest same-net IC power pad.

    Only capacitors that share a supply net with an IC power pad produce a
    pair, which is exactly the set that contributes to
    :func:`decap_proximity_mm`.
    """
    ic_power_pads, decap_positions = _collect_decap_metrics(data)
    if not ic_power_pads:
        return []

    pairs: list[DecapPair] = []
    for cap_ref, cap_net, cap_x, cap_y, off_x, off_y in decap_positions:
        same_net_pads = [(px, py) for _, pnet, px, py in ic_power_pads if pnet == cap_net]
        if not same_net_pads:
            continue
        ic_x, ic_y = min(
            same_net_pads, key=lambda point: math.hypot(cap_x - point[0], cap_y - point[1])
        )
        pairs.append(
            DecapPair(
                cap_reference=cap_ref,
                net=cap_net,
                cap_x=cap_x,
                cap_y=cap_y,
                cap_offset_x=off_x,
                cap_offset_y=off_y,
                ic_x=ic_x,
                ic_y=ic_y,
            )
        )
    return pairs


def decap_proximity_mm(data: list[Any]) -> float | None:
    """Mean distance from each decap supply pad to the nearest same-net IC power pad.

    Returns ``None`` when the board has no decoupling capacitors, no IC power
    pads, or no decap shares a supply net with an IC power pad.  Unrounded.
    """
    pairs = decap_pairs(data)
    if not pairs:
        return None
    return sum(math.hypot(pair.cap_x - pair.ic_x, pair.cap_y - pair.ic_y) for pair in pairs) / len(
        pairs
    )


def worst_contributors(data: list[Any], limit: int = 5) -> list[WorstContributor]:
    """Footprints whose mean distance to their nets' centroids is largest.

    Diagnostic only — this is not a term in the scalar objective.  Results are
    ordered by decreasing displacement and truncated to *limit*; unrounded.

    Raises:
        ValueError: *limit* is negative.
    """
    if limit < 0:
        raise ValueError(f"limit must be >= 0, got {limit!r}")
    if limit == 0:
        return []

    net_pads: dict[str, list[tuple[str, float, float]]] = defaultdict(list)
    fp_position: dict[str, tuple[float, float]] = {}

    for item in _iter_footprints(data):
        ref = get_fp_property(item, "Reference") or ""
        x, y, _ = get_fp_at(item)
        fp_position[ref] = (x, y)
        for pad in _get_fp_pads_world(item):
            if pad["net"]:
                net_pads[pad["net"]].append((ref, pad["x"], pad["y"]))

    # Nets each footprint touches, in net insertion order.
    fp_nets: dict[str, list[str]] = defaultdict(list)
    for net_name, pads in net_pads.items():
        seen_refs: set[str] = set()
        for ref, _, _ in pads:
            if ref not in seen_refs:
                seen_refs.add(ref)
                fp_nets[ref].append(net_name)

    displacements: dict[str, float] = {}
    for ref, (fx, fy) in fp_position.items():
        connected_nets = fp_nets.get(ref, [])
        if not connected_nets:
            continue
        total_dist = 0.0
        for net_name in connected_nets:
            pads = net_pads[net_name]
            cx = sum(p[1] for p in pads) / len(pads)
            cy = sum(p[2] for p in pads) / len(pads)
            total_dist += math.hypot(fx - cx, fy - cy)
        displacements[ref] = total_dist / len(connected_nets)

    ranked = sorted(displacements.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return [WorstContributor(reference=ref, avg_displacement_mm=dist) for ref, dist in ranked]
