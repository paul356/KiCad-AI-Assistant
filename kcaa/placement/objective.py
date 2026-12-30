"""Single analytic placement objective shared by the score tool and the optimizer.

Every metric in this module has exactly one implementation.  ``score_placement``
reports the metrics for display and :class:`PlacementObjective` feeds the same
unrounded values into the scalar :math:`J`; the optimizer (stage 2) consumes
:class:`PlacementObjective` directly.  Nothing here rounds: rounding happens at
the reporting boundary only, so the optimizer and the report never disagree on
the inputs to ``J``.

Scalar objective::

    J = w_h * HPWL_weighted / HPWL_0 + w_c * peak / peak_0 + w_d * decap / decap_0

``HPWL_weighted`` is ``Σ_net w(netclass(net)) * hpwl(net)`` (issue #434):
the same per-net half-perimeter kernel as :func:`hpwl_mm`, multiplied by a
per-net weight derived from the project's netclasses.  With every net on its
default weight the value is bit-for-bit identical to :func:`hpwl_mm`, so a
board without a readable project file keeps the historical caliber.  The
weight conventions, classification rules, explicit ``hpwl_weight`` override
and differential-pair equalization are documented in ``docs/pcb-placement.md``
and in :func:`resolve_net_hpwl_weights`.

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
    per_net_hpwl,
)
from kcaa.utils.net_pairs import (
    load_net_settings,
    pair_infos,
    resolve_net_classes,
    split_pair_suffix,
)
from kcaa.utils.pcb_footprint_utils import get_fp_at, get_fp_property
from kcaa.utils.project_resolution import find_project_file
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

#: Default HPWL weight per netclass category (issue #434).  These are
#: engineering starting points, not measurements, and every one of them can be
#: overridden by ``ObjectiveWeights.netclass_*`` or by an explicit
#: ``hpwl_weight`` field on the netclass in the project file.
#:
#: * ``power`` = 2.0 -- supply and ground nets should stay short and wide to
#:   limit impedance and IR drop, but they are usually plane/star connections
#:   with more alternative paths, so they rank below timing-critical nets.
#: * ``high_speed`` = 3.0 -- length directly affects timing, skew and loss;
#:   this is the highest priority at the placement stage.
#: * ``differential`` = 2.0 -- the two nets must route as one matched pair, so
#:   the placement should keep them compact and symmetric; same tier as power.
#: * ``default`` = 1.0 -- preserves the historical unweighted caliber, so a
#:   board whose nets are all default scores exactly as it did before.
DEFAULT_NETCLASS_WEIGHTS: dict[str, float] = {
    "power": 2.0,
    "high_speed": 3.0,
    "differential": 2.0,
    "default": 1.0,
}

#: Objective-weight mapping keys for per-category overrides.
_NETCLASS_WEIGHT_KEYS: tuple[str, ...] = (
    "netclass_power",
    "netclass_high_speed",
    "netclass_differential",
    "netclass_default",
)

#: Netclass-name substrings that mark a high-speed class.  Matched on the
#: upper-cased class name.
_HIGH_SPEED_HINTS: tuple[str, ...] = (
    "HIGH_SPEED",
    "HIGHSPEED",
    "HIGH-SPEED",
    "DDR",
    "PCIE",
    "USB3",
    "LVDS",
    "SERDES",
    "MIPI",
    "HDMI",
    "CLOCK",
)

#: Netclass-name substrings that mark a power/ground class.
_POWER_HINTS: tuple[str, ...] = (
    "POWER",
    "PWR",
    "GND",
    "GROUND",
    "SUPPLY",
    "RAIL",
    "VCC",
    "VDD",
    "VSS",
    "VEE",
    "VBAT",
)

#: Single-letter/token high-speed markers.  Token-wise matching keeps ``HSC``
#: (a class name, not an ``HS`` marker) out of the high-speed category.
_HIGH_SPEED_TOKENS: frozenset[str] = frozenset({"HS", "CLK"})
_CLASS_TOKEN_RE = re.compile(r"[^A-Z0-9]+")

#: Voltage-rail names such as ``3V3``, ``5V``, ``12V``, ``1V8`` and ``3.3V``.
#: The boundary groups keep ``5VIA`` from matching.  Case-insensitive input is
#: already upper-cased by :func:`classify_netclass`.
_VOLTAGE_CLASS_RE = re.compile(r"(?:^|[^A-Z0-9])[0-9]+(?:\.[0-9]+)?V[0-9]*(?:$|[^A-Z0-9])")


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
        netclass_power: Per-net HPWL weight for ``power`` netclasses, or
            ``None`` to use the explicit ``hpwl_weight`` (if present) or
            :data:`DEFAULT_NETCLASS_WEIGHTS`.
        netclass_high_speed: Per-net HPWL weight for ``high_speed`` classes,
            or ``None`` for the default fallback.
        netclass_differential: Per-net HPWL weight for ``differential``
            classes, or ``None`` for the default fallback.
        netclass_default: Per-net HPWL weight for every other class and for
            nets the project assigns to no class, or ``None`` for the default
            fallback.

    The four ``netclass_*`` fields override the category convention only when
    they are not ``None``; they do not affect the all-zero check, which still
    looks at ``hpwl``/``density``/``decap`` only.

    Raises:
        ValueError: A weight is negative or non-finite, or all term weights are
            zero.
    """

    hpwl: float = 1.0
    density: float = 0.3
    decap: float = 0.2
    netclass_power: float | None = None
    netclass_high_speed: float | None = None
    netclass_differential: float | None = None
    netclass_default: float | None = None

    def __post_init__(self) -> None:
        for name in ("hpwl", "density", "decap"):
            value = getattr(self, name)
            if not math.isfinite(value):
                raise ValueError(f"Objective weight {name!r} must be finite, got {value!r}")
            if value < 0.0:
                raise ValueError(f"Objective weight {name!r} must be >= 0, got {value!r}")
        for name in _NETCLASS_WEIGHT_KEYS:
            value = getattr(self, name)
            if value is None:
                continue
            if not math.isfinite(value):
                raise ValueError(f"Objective weight {name!r} must be finite, got {value!r}")
            if value < 0.0:
                raise ValueError(f"Objective weight {name!r} must be >= 0, got {value!r}")
        if self.hpwl == 0.0 and self.density == 0.0 and self.decap == 0.0:
            raise ValueError("At least one objective weight must be positive")

    @classmethod
    def from_mapping(cls, weights: Mapping[str, float | None] | None) -> ObjectiveWeights:
        """Build weights from a mapping keyed by the field names.

        Missing keys keep their default.  Unknown keys are rejected so a typo
        cannot silently leave the default in force.  For the four
        ``netclass_*`` keys, a ``None`` value means "no override" and is
        equivalent to omitting the key; any other key's ``None`` is rejected.

        Raises:
            ValueError: Unknown key, non-numeric value, or invalid weights.
        """
        if weights is None:
            return cls()
        known = {"hpwl", "density", "decap", *_NETCLASS_WEIGHT_KEYS}
        unknown = sorted(set(weights) - known)
        if unknown:
            raise ValueError(f"Unknown objective weight key(s): {', '.join(unknown)}")
        values: dict[str, float] = {}
        for key, value in weights.items():
            if value is None and key in _NETCLASS_WEIGHT_KEYS:
                continue
            try:
                values[key] = float(value)
            except (TypeError, ValueError):
                raise ValueError(
                    f"Objective weight {key!r} must be a number, got {value!r}"
                ) from None
        return cls(**values)

    def as_dict(self) -> dict[str, float | None]:
        """Return the weights as a plain dict (``None`` overrides preserved)."""
        return {
            "hpwl": self.hpwl,
            "density": self.density,
            "decap": self.decap,
            "netclass_power": self.netclass_power,
            "netclass_high_speed": self.netclass_high_speed,
            "netclass_differential": self.netclass_differential,
            "netclass_default": self.netclass_default,
        }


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
    def from_board(
        cls,
        data: list[Any],
        net_weights: Mapping[str, float] | None = None,
    ) -> ObjectiveBaseline:
        """Capture the three metrics of *data* as the baseline.

        When *net_weights* is supplied, ``hpwl_mm`` is the **weighted** value
        (``hpwl_weighted_mm``) so the baseline and the optimizer speak the
        same caliber.  :class:`PlacementObjective` must then be evaluated with
        the same mapping; a weighted metric against an unweighted baseline
        makes ``J`` meaningless.  ``None`` keeps the historical unweighted
        value, which is identical to a board whose nets all weigh 1.0.
        """
        return cls(
            hpwl_mm=hpwl_weighted_mm(data, net_weights),
            peak_density=float(peak_density(data).peak),
            decap_proximity_mm=decap_proximity_mm(data),
        )

    @classmethod
    def from_mapping(cls, baseline: Mapping[str, float | None] | None) -> ObjectiveBaseline:
        """Build a baseline from a metric-name mapping.

        Missing keys are treated as ``None`` (the term is omitted).  Unknown
        keys are rejected so a typo cannot silently omit a term the caller
        intended to supply.  ``peak_density`` must be a courtyard area
        fraction (the current caliber); a count-era number is stale.  When
        netclass weighting is active, the ``hpwl_mm`` key must carry the
        weighted value (``score_placement``'s ``hpwl_weighted_mm``); with every
        net on its default weight the two values are identical.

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
        hpwl_mm: Current unweighted HPWL in mm (diagnostic).
        hpwl_weighted_mm: Current netclass-weighted HPWL in mm, the value the
            HPWL term actually normalizes.
        peak_density: Current peak courtyard area fraction of a 5 mm cell.
        mean_density: Mean courtyard area fraction over all grid cells.
        peak_component_count: Legacy diagnostic -- courtyard centres in the
            most crowded cell.
        decap_proximity_mm: Current decap proximity in mm, or ``None`` when the
            board has no decaps or no IC power pads.
        hpwl_term: ``hpwl_weighted_mm / baseline.hpwl_mm``, or ``None`` when
            omitted.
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
    hpwl_weighted_mm: float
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
        net_weights: Optional per-net HPWL multipliers (see
            :func:`resolve_net_hpwl_weights`).  ``None`` means every net weighs
            1.0, preserving the historical unweighted caliber.  The baseline's
            ``hpwl_mm`` must be captured with the *same* mapping (see
            :meth:`ObjectiveBaseline.from_board`).
    """

    weights: ObjectiveWeights
    baseline: ObjectiveBaseline
    net_weights: Mapping[str, float] | None = None

    def evaluate(self, data: list[Any]) -> ObjectiveResult:
        """Compute the metrics of *data* and evaluate ``J`` against the baseline."""
        hpwl_value = hpwl_mm(data)
        hpwl_weighted_value = hpwl_weighted_mm(data, self.net_weights)
        density = peak_density(data)
        decap_value = decap_proximity_mm(data)

        hpwl_term = _normalize(hpwl_weighted_value, self.baseline.hpwl_mm)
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
            hpwl_weighted_mm=hpwl_weighted_value,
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


def hpwl_weighted_mm(
    data: list[Any],
    net_weights: Mapping[str, float] | None = None,
) -> float:
    """Netclass-weighted half-perimeter wirelength in mm, unrounded.

    Sums ``per_net_hpwl(data)[net] * weight`` in the shared net-encounter
    order.  A net missing from *net_weights* weighs 1.0.  With ``None`` or an
    all-1.0 mapping the result is bit-for-bit identical to :func:`hpwl_mm`:
    multiplication by 1.0 is exact and the addition order is unchanged.

    This is the only weighted-HPWL implementation; the analytic solver and the
    placement job consume it instead of re-deriving bounding boxes.
    """
    total = 0.0
    for net, value in per_net_hpwl(data).items():
        weight = 1.0 if net_weights is None else net_weights.get(net, 1.0)
        total += value * weight
    return total


def classify_netclass(class_name: str | None) -> str:
    """Map a netclass name to one of the four HPWL categories.

    The decision is reproducible from the netclass name alone -- never from a
    net name -- and applies the first matching rule below:

    1. ``differential`` -- the upper-cased name contains ``DIFF`` or ``PAIR``.
    2. ``high_speed`` -- it contains one of :data:`_HIGH_SPEED_HINTS`, or a
       token (split on non-alphanumerics) is ``HS`` or ``CLK``.
    3. ``power`` -- it contains one of :data:`_POWER_HINTS`, or matches the
       voltage-rail pattern (``3V3``, ``5V``, ``12V``, ``1V8``, ``3.3V``).
    4. ``default`` -- everything else, including ``None`` and the empty string.

    Confirmed differential pairs are additionally forced to ``differential``
    by :func:`_net_resolution` when the pair has **netclass evidence**
    (``pair_source`` is ``"netclass"`` or ``"name+netclass"``).  A pair
    confirmed by the ``_P``/``_N`` net-name convention alone does **not**
    change the category: with no netclass data the nets stay on their class
    name (unassigned -> ``default``), which keeps an all-default board
    bit-for-bit unweighted.
    """
    if not class_name:
        return "default"
    name = class_name.upper()
    if "DIFF" in name or "PAIR" in name:
        return "differential"
    tokens = {token for token in _CLASS_TOKEN_RE.split(name) if token}
    if any(hint in name for hint in _HIGH_SPEED_HINTS) or (tokens & _HIGH_SPEED_TOKENS):
        return "high_speed"
    if any(hint in name for hint in _POWER_HINTS) or _VOLTAGE_CLASS_RE.search(name):
        return "power"
    return "default"


def _netclass_overrides(weights: ObjectiveWeights | None) -> dict[str, float | None]:
    """Return the four per-category overrides (``None`` = no override)."""
    if weights is None:
        return dict.fromkeys(DEFAULT_NETCLASS_WEIGHTS)
    return {
        "power": weights.netclass_power,
        "high_speed": weights.netclass_high_speed,
        "differential": weights.netclass_differential,
        "default": weights.netclass_default,
    }


def _explicit_class_weight(fields: Mapping[str, Any]) -> float | None:
    """Read a forward-compatible ``hpwl_weight`` from a netclass dict.

    The current KiCad schema has no such field; when a project file carries one
    it is consumed read-only.  Anything that is not a finite, non-negative
    number (``bool`` included) is ignored so a malformed value silently falls
    back to the category convention instead of failing the whole score.
    """
    value = fields.get("hpwl_weight")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0.0:
        return None
    return float(value)


def _resolve_one_weight(
    net: str,
    category: str,
    net_to_class: Mapping[str, str],
    classes: Mapping[str, Mapping[str, Any]],
    overrides: Mapping[str, float | None],
) -> tuple[float, str]:
    """Resolve one net's weight and its source (override > explicit > convention)."""
    override = overrides.get(category)
    if override is not None:
        return float(override), "override"
    netclass = net_to_class.get(net)
    if netclass is not None:
        explicit = _explicit_class_weight(classes.get(netclass, {}))
        if explicit is not None:
            return explicit, "explicit"
    return DEFAULT_NETCLASS_WEIGHTS[category], "convention"


def _net_resolution(
    net_names: list[str],
    net_to_class: Mapping[str, str],
    classes: Mapping[str, Mapping[str, Any]],
    weights: ObjectiveWeights | None,
) -> tuple[
    dict[str, str],
    dict[str, float],
    dict[str, str],
    dict[str, dict[str, Any]],
]:
    """Shared per-net resolution used by both the weights and the report.

    Returns ``(categories, unresolved_weights, sources, pair_infos)``.  The
    weights are *before* differential-pair equalization; callers apply that
    final step with :func:`_equalize_pair_weights`.
    """
    net_names = list(net_names)
    infos = pair_infos(net_names, dict(net_to_class), {k: dict(v) for k, v in classes.items()})
    categories: dict[str, str] = {}
    for net in net_names:
        info = infos.get(net, {})
        has_class_pair_evidence = info.get("pair") is not None and info.get("pair_source") in {
            "netclass",
            "name+netclass",
        }
        categories[net] = (
            "differential" if has_class_pair_evidence else classify_netclass(net_to_class.get(net))
        )
    overrides = _netclass_overrides(weights)
    resolved: dict[str, float] = {}
    sources: dict[str, str] = {}
    for net in net_names:
        weight, source = _resolve_one_weight(net, categories[net], net_to_class, classes, overrides)
        resolved[net] = weight
        sources[net] = source
    return categories, resolved, sources, infos


def _equalize_pair_weights(
    net_names: list[str],
    resolved: Mapping[str, float],
    infos: Mapping[str, Mapping[str, Any]],
) -> dict[str, float]:
    """Give both nets of a confirmed differential pair the same weight.

    The canonical weight is the resolved weight of the lexicographically
    smaller net name, so the choice is deterministic and independent of input
    order.
    """
    equalized = {net: resolved[net] for net in net_names}
    for net in net_names:
        partner = infos.get(net, {}).get("pair")
        if partner is None or partner not in resolved:
            continue
        equalized[net] = resolved[min(net, partner)]
    return equalized


def resolve_net_hpwl_weights(
    net_names: list[str],
    net_to_class: Mapping[str, str],
    classes: Mapping[str, Mapping[str, Any]],
    weights: ObjectiveWeights | None = None,
) -> dict[str, float]:
    """Resolve the HPWL weight of every net in *net_names*.

    Per-net priority, highest first:

    1. **override** -- the ``netclass_*`` field of *weights* for the net's
       category, when not ``None``.
    2. **explicit** -- the net's netclass ``hpwl_weight`` field when it is a
       finite non-negative number (``bool`` rejected).  This is a
       forward-compatible read of a field the current KiCad schema does not
       emit; invalid values fall back silently.
    3. **convention** -- :data:`DEFAULT_NETCLASS_WEIGHTS` for the category.

    Categories come from :func:`classify_netclass` on the **netclass name**.
    A confirmed differential pair is forced to ``differential`` only when the
    pair has netclass evidence (``pair_infos`` reports ``pair_source``
    ``"netclass"`` or ``"name+netclass"``).  A pair confirmed by the
    ``_P``/``_N`` name convention alone is still equalized below but keeps the
    category implied by its class name, so a board with no netclass data stays
    on default weight.  The two nets of every confirmed pair are equalized to
    the weight of the lexicographically smaller net name.

    Unassigned nets (absent from *net_to_class*) use the ``default`` category.
    The returned mapping contains every input net, including single-pad nets.
    """
    net_names = list(net_names)
    _, resolved, _, infos = _net_resolution(net_names, net_to_class, classes, weights)
    return _equalize_pair_weights(net_names, resolved, infos)


def netclass_weight_report(
    net_names: list[str],
    net_to_class: Mapping[str, str],
    classes: Mapping[str, Mapping[str, Any]],
    weights: ObjectiveWeights | None = None,
) -> dict[str, Any]:
    """Build an auditable per-netclass weight report.

    The shape is::

        {
          "category_weights": {"power": ..., "high_speed": ...,
                               "differential": ..., "default": ...},
          "classes": [{"netclass", "category", "weight", "weight_source",
                       "nets"}],
          "unassigned": {"category", "weight", "weight_source", "nets"},
          "pairs": [{"pair", "nets", "weight"}],
          "net_weights": {net: weight},
        }

    ``classes`` is sorted by netclass name and lists only classes that own at
    least one net; ``unassigned`` appears only when a net has no class;
    ``pairs`` appears only for confirmed differential pairs -- including
    name-only pairs, whose ``weight`` is the equalized weight (all ``1.0`` when
    no netclass data exists).  ``net_weights``
    holds the post-equalization truth for every input net, sorted by net name.
    ``classes[*].weight`` is the class-level **pre-equalization** resolved
    weight.  ``pairs[*].weight`` and ``net_weights`` carry the
    **post-equalization** weight actually applied.  ``unassigned["weight"]``
    is one representative scalar for the whole unassigned group (the
    alphabetically first unassigned net): it cannot express divergent
    post-equalization weights within that group, so ``net_weights`` is the
    authoritative per-net view.
    ``weight_source`` is ``"override"``, ``"explicit"`` or ``"convention"``.
    """
    net_names = list(net_names)
    categories, resolved, sources, infos = _net_resolution(
        net_names, net_to_class, classes, weights
    )
    equalized = _equalize_pair_weights(net_names, resolved, infos)
    overrides = _netclass_overrides(weights)

    by_class: dict[str, list[str]] = {}
    unassigned: list[str] = []
    for net in net_names:
        netclass = net_to_class.get(net)
        if netclass is None:
            unassigned.append(net)
        else:
            by_class.setdefault(netclass, []).append(net)

    class_entries: list[dict[str, Any]] = []
    for netclass in sorted(by_class):
        nets = sorted(by_class[netclass])
        first = nets[0]
        class_entries.append(
            {
                "netclass": netclass,
                "category": categories[first],
                "weight": resolved[first],
                "weight_source": sources[first],
                "nets": nets,
            }
        )

    report: dict[str, Any] = {
        "category_weights": {
            category: (
                float(overrides[category])
                if overrides[category] is not None
                else DEFAULT_NETCLASS_WEIGHTS[category]
            )
            for category in DEFAULT_NETCLASS_WEIGHTS
        },
        "classes": class_entries,
    }
    if unassigned:
        nets = sorted(unassigned)
        first = nets[0]
        report["unassigned"] = {
            "category": "default",
            "weight": equalized[first],
            "weight_source": sources[first],
            "nets": nets,
        }

    pair_entries: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for net in sorted(net_names):
        partner = infos.get(net, {}).get("pair")
        if partner is None:
            continue
        key = tuple(sorted((net, partner)))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        net_split = split_pair_suffix(net)
        partner_split = split_pair_suffix(partner)
        if net_split is not None and partner_split is not None and net_split[0] == partner_split[0]:
            base = net_split[0]
        else:
            base = min(net, partner)
        pair_entries.append(
            {
                "pair": base,
                "nets": sorted((net, partner)),
                "weight": equalized[net],
            }
        )
    if pair_entries:
        report["pairs"] = sorted(pair_entries, key=lambda entry: (entry["pair"], entry["nets"]))

    report["net_weights"] = {net: equalized[net] for net in sorted(net_names)}
    return report


def _board_netclasses(
    pcb_path: str,
    net_names: list[str],
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """Read the project's netclasses for *pcb_path*, read-only.

    Missing/unreadable project files and missing ``net_settings`` yield empty
    mappings, which makes every net default and keeps the historical caliber.
    This is the same resolution the query tools use: explicit ``nets`` entries
    first, then the first matching ``netclass_patterns`` glob.
    """
    pro_path = find_project_file(pcb_path)
    if pro_path is None:
        return {}, {}
    net_settings = load_net_settings(pro_path)
    if net_settings is None:
        return {}, {}
    net_to_class = resolve_net_classes(net_settings, net_names)
    classes = {
        entry["name"]: entry
        for entry in net_settings.get("classes", [])
        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
    }
    return net_to_class, classes


def net_weights_for_board(
    pcb_path: str,
    net_names: list[str],
    weights: ObjectiveWeights | None = None,
) -> dict[str, float]:
    """Resolve every net's HPWL weight from the board's project netclasses."""
    net_to_class, classes = _board_netclasses(pcb_path, net_names)
    return resolve_net_hpwl_weights(net_names, net_to_class, classes, weights)


def netclass_report_for_board(
    pcb_path: str,
    net_names: list[str],
    weights: ObjectiveWeights | None = None,
) -> dict[str, Any]:
    """Build the auditable netclass weight report from the project file."""
    net_to_class, classes = _board_netclasses(pcb_path, net_names)
    return netclass_weight_report(net_names, net_to_class, classes, weights)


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
