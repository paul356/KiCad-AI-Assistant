"""
Closed-form transmission-line impedance over a board's declared stackup.

Every number here is a **transmission-line approximation**, never a field
solution: quasi-static microstrip (Hammerstad-Jensen), embedded microstrip and
symmetric stripline, plus edge-coupled differential impedance over the matching
single-ended model.  The module is pure: it imports no KiCad API, opens no
board file and writes nothing.  :func:`layer_geometry` reads the single stackup
parser of :mod:`kcaa.router.length` (``Stackup.layers``); everything else is
arithmetic.

Models and provenance
---------------------

``microstrip_hj``
    Hammerstad & Jensen (1980), the quasi-static transcription of
    scikit-rf 2.3.0 ``MLine`` (``model="hammerstadjensen"``, Qucs
    compatibility, no dispersion):

    ``a(u) = 1 + ln((u^4 + (u/52)^2)/(u^4 + 0.432))/49
    + ln(1 + (u/18.1)^3)/18.7``, ``b(er) = 0.564 ((er-0.9)/(er+3))^0.053``,
    ``eps_r_eff = (er+1)/2 + (er-1)/2 (1 + 10/u)^(-a b)``,
    ``Z0 = ETA0/(2 pi) ln(f/u + sqrt(1 + (2/u)^2)) / sqrt(eps_r_eff)`` with
    ``f = 6 + (2 pi - 6) exp(-(30.666/u)^0.7528)`` and ``u = w/h``.

    Finite copper thickness follows the same source (``tn = t/h``):

    ``du1 = tn/pi ln(1 + 4 e/tn * tanh(sqrt(6.517 u))^2)``,
    ``dur = du1 (1 + 1/cosh(sqrt(er-1)))/2``, then ``Z0 = Zl(u+dur) /
    sqrt(eps(ur))`` and ``eps_r_eff = eps(ur) (Zl(u+du1)/Zl(u+dur))^2``.
    ``t = 0`` reduces exactly to the zero-thickness core.

``symmetric_stripline``
    IPC-2141A closed form for a centred trace between two planes:
    ``Z0 = 60/sqrt(er) ln(4 b / (0.67 pi (0.8 w + t)))``, ``eps_r_eff = er``.

``embedded_microstrip``
    IPC-2141A section 4.2.3, with ``h`` the substrate height (trace to plane),
    ``cover`` the dielectric above the copper and ``hp = h + cover``:
    ``eps_r_eff = er (1 - exp(-1.55 hp/h))``,
    ``Z0 = 60/sqrt(eps_r_eff) ln(5.98 h / (0.8 w + t))``.

    The published IPC form shipped with an errata and vendors transcribe it
    differently.  This module locks the physically consistent reading
    (AAVICO): the ``ln`` term keeps the fixed substrate height ``h`` and only
    ``eps_r_eff`` rises with the cover, so more cover lowers ``Z0`` and
    ``eps_r_eff`` approaches the bulk ``er`` as the cover grows.  The variant
    that puts ``hp`` in the ``ln`` numerator and ``h/hp`` in the exponent is
    not used: it is non-monotonic in the cover thickness.

Differential pairs
------------------

Edge-coupled ``Zdiff`` multiplies the matching single-ended ``Z0`` by the
IPC-2141A coupling factor, with ``s`` the edge-to-edge gap:

* microstrip: ``Zdiff = 2 Z0 (1 - 0.48 exp(-0.96 s/h))``
* stripline: ``Zdiff = 2 Z0 (1 - 0.374 exp(-2.9 s/b))``

The pair's ``eps_r_eff`` is the single trace's: a quasi-static approximation
that ignores the odd/even mode difference.  A tighter gap lowers ``Zdiff``;
``s`` large enough makes ``Zdiff`` approach ``2 Z0``.  Embedded microstrip has
no differential form here.

Validity and failure policy
---------------------------

:class:`ImpedanceError` reports a **physical** domain violation (``w <= 0``,
``h <= 0``, ``b <= 0``, ``b <= t``, ``er < 1``, ``t < 0``, ``cover < 0``,
``gap <= 0``, missing geometry): no number is returned.  A stripline or
embedded-microstrip width so wide that the closed form's ``ln`` argument falls
to 1 or below has no positive impedance in the model, so it is refused the same
way (``"w_mm is too wide for the ... closed form"``).  A **fit-range**
violation still returns the computed value but sets ``in_range=False`` and
appends a structured warning token (``"w_over_h_out_of_range"`` and friends),
so an out-of-range answer is never silent.  Each result carries its model's
ranges in ``validity``.  ``t/h > 0.1`` only warns
(``"thickness_correction_accuracy_degraded"``): thin prepreg under 1 oz copper
is common and the correction degrades gracefully.  The solvers below bracket
strictly inside the fit ranges, so every width or gap they report is in range.
"""

from __future__ import annotations

from dataclasses import dataclass
import math

from kcaa.router.length import DEFAULT_EPS_R, PS_PER_MM, Stackup

__all__ = [
    "DEFAULT_COPPER_MM",
    "ETA0",
    "ImpedanceError",
    "ImpedanceResult",
    "LayerGeometry",
    "SolveResult",
    "diff_microstrip",
    "diff_stripline",
    "embedded_microstrip",
    "layer_geometry",
    "microstrip_hj",
    "solve_gap_for_zdiff",
    "solve_width_for_z0",
    "solve_width_for_zdiff",
    "symmetric_stripline",
]

#: Vacuum impedance ``sqrt(mu_0/eps_0)`` in ohm (CODATA), as used by
#: planex2d and scikit-rf.
ETA0 = 376.730313668

#: Copper thickness assumed when the stackup does not declare one (1 oz).
DEFAULT_COPPER_MM = 0.035

#: Fit ranges, reported in every result and enforced as warnings.
_MICROSTRIP_RANGES: dict[str, list[float | None]] = {
    "w_over_h": [0.1, 100.0],
    "er": [1.0, 128.0],
}
_EMBEDDED_RANGES: dict[str, list[float | None]] = {
    "w_over_h": [0.1, 2.0],
    "er": [1.0, 15.0],
    "cover_mm": [0.0, None],
}
_STRIPLINE_RANGES: dict[str, list[float | None]] = {
    "w_over_b_minus_t": [0.0, 0.35],
    "t_over_b": [0.0, 0.25],
    "er": [1.0, 15.0],
}
_DIFF_MICROSTRIP_RANGES: dict[str, list[float | None]] = {"s_over_h": [0.1, 3.0]}
_DIFF_STRIPLINE_RANGES: dict[str, list[float | None]] = {"s_over_b": [0.1, 3.0]}

_SINGLE_MODELS = frozenset({"microstrip_hj", "embedded_microstrip", "symmetric_stripline"})

#: Two permittivities closer than this are the same dielectric, so the
#: stripline er-averaging warning is not raised for float noise.
_ER_EPS = 1e-9

#: The stripline closed form has no lower width bound.  A width below this
#: fraction of the plane spacing is electrically zero, so the solver's bracket
#: starts here rather than crawling through denormal floats.
_STRIPLINE_MIN_W_RATIO = 1e-6


class ImpedanceError(ValueError):
    """The requested geometry is outside the model's physical domain."""


@dataclass(frozen=True)
class ImpedanceResult:
    """One impedance computation, with its validity and echoed geometry."""

    model: str  # "microstrip_hj"|"embedded_microstrip"|"symmetric_stripline"
    z0_ohm: float  # single-ended characteristic impedance of ONE trace
    eps_r_eff: float
    delay_ps_per_mm: float
    in_range: bool
    warnings: tuple[str, ...]
    validity: dict  # e.g. {"w_over_h": [0.1, 100.0], "er": [1.0, 128.0]}
    geometry: dict  # echoed inputs (w_mm, h_mm/b_mm, er, t_mm, cover_mm, gap_mm)
    zdiff_ohm: float | None = None  # set for differential calls
    gap_mm: float | None = None


@dataclass(frozen=True)
class LayerGeometry:
    """The transmission-line geometry derived from one copper layer."""

    model: str
    h_mm: float | None  # microstrip/embedded substrate height
    b_mm: float | None  # stripline plane-to-plane spacing
    cover_mm: float | None  # embedded cover thickness
    er: float
    t_mm: float
    geometry_source: str  # "stackup"|"default"|"explicit"
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class SolveResult:
    """Outcome of a width/gap solve.

    ``solved=False`` always carries a ``reason``:

    * ``"invalid_constraints"`` — the bounds are contradictory, empty once
      intersected with the model's fit range, or the fixed geometry is a
      physical-domain violation.  No dimension is reported.
    * ``"unreachable"`` — the target lies outside the impedance span the
      allowed dimensions produce; ``reachable_ohm`` reports that span.
    * ``"tolerance_not_met"`` — the bracket is valid and the closest
      geometry is reported (``solved_width_mm``/``solved_gap_mm``,
      ``achieved_ohm``, ``residual_ohm``), but ``residual_ohm`` exceeds
      ``tol_ohm``: the 1e-6 mm output grid cannot express a dimension that
      lands closer.  Treat the reported dimension as the achievable answer
      and the residual as its accuracy.

    ``reason`` is ``None`` exactly when ``solved`` is ``True``.
    """

    solved: bool
    solved_width_mm: float | None
    solved_gap_mm: float | None
    achieved_ohm: float | None
    residual_ohm: float | None  # achieved - target (signed)
    reachable_ohm: tuple[float, float] | None  # (Z at hi-x, Z at lo-x)
    reason: str | None  # "unreachable"|"invalid_constraints"|"tolerance_not_met"|None
    iterations: int


# ---------------------------------------------------------------------------
# Model cores (full precision; the public functions round at the boundary)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Model:
    """A model evaluation before rounding."""

    z0_ohm: float
    eps_r_eff: float
    validity: dict
    warnings: tuple[str, ...]
    in_range: bool


def _positive(name: str, value: float | None) -> float:
    if value is None or not math.isfinite(value) or value <= 0:
        raise ImpedanceError(f"{name} must be a positive finite number")
    return float(value)


def _non_negative(name: str, value: float | None) -> float:
    if value is None or not math.isfinite(value) or value < 0:
        raise ImpedanceError(f"{name} must be a finite number >= 0")
    return float(value)


def _permittivity(er: float) -> float:
    if not math.isfinite(er) or er < 1.0:
        raise ImpedanceError("er must be a finite number >= 1")
    return float(er)


def _ranges(ranges: dict[str, list[float | None]]) -> dict:
    """A fresh validity dict (never share a mutable default across results)."""
    return {key: list(bounds) for key, bounds in ranges.items()}


def _hj_a(u: float) -> float:
    return (
        1.0
        + math.log((u**4 + (u / 52.0) ** 2) / (u**4 + 0.432)) / 49.0
        + math.log(1.0 + (u / 18.1) ** 3) / 18.7
    )


def _hj_b(er: float) -> float:
    return 0.564 * ((er - 0.9) / (er + 3.0)) ** 0.053


def _hj_eps(u: float, er: float) -> float:
    return (er + 1.0) / 2.0 + (er - 1.0) / 2.0 * (1.0 + 10.0 / u) ** (-_hj_a(u) * _hj_b(er))


def _hj_zl(u: float) -> float:
    f = 6.0 + (2.0 * math.pi - 6.0) * math.exp(-((30.666 / u) ** 0.7528))
    return ETA0 / (2.0 * math.pi) * math.log(f / u + math.sqrt(1.0 + (2.0 / u) ** 2))


def _microstrip(w_mm: float, h_mm: float, er: float, t_mm: float) -> _Model:
    """Hammerstad-Jensen quasi-static microstrip (see the module docstring)."""
    w = _positive("w_mm", w_mm)
    h = _positive("h_mm", h_mm)
    er = _permittivity(er)
    t = _non_negative("t_mm", t_mm)

    u = w / h
    zero_thickness_z0 = _hj_zl(u) / math.sqrt(_hj_eps(u, er))
    zero_thickness_eps = _hj_eps(u, er)

    if t > 0:
        tn = t / h
        du1 = (
            tn / math.pi * math.log(1.0 + 4.0 * math.e / tn * math.tanh(math.sqrt(6.517 * u)) ** 2)
        )
        dur = du1 * (1.0 + 1.0 / math.cosh(math.sqrt(er - 1.0))) / 2.0
        u1 = u + du1
        ur = u + dur
        zr = _hj_zl(ur)
        z1 = _hj_zl(u1)
        e_ur = _hj_eps(ur, er)
        z0 = zr / math.sqrt(e_ur)
        eps = e_ur * (z1 / zr) ** 2
    else:
        z0 = zero_thickness_z0
        eps = zero_thickness_eps

    warnings: list[str] = []
    in_range = 0.1 <= u <= 100.0 and 1.0 <= er <= 128.0
    if not 0.1 <= u <= 100.0:
        warnings.append("w_over_h_out_of_range")
    if not 1.0 <= er <= 128.0:
        warnings.append("er_out_of_range")
    if t / h > 0.1:
        warnings.append("thickness_correction_accuracy_degraded")
    return _Model(z0, eps, _ranges(_MICROSTRIP_RANGES), tuple(warnings), in_range)


def _stripline(w_mm: float, b_mm: float, er: float, t_mm: float) -> _Model:
    """IPC-2141A symmetric stripline (see the module docstring)."""
    w = _positive("w_mm", w_mm)
    b = _positive("b_mm", b_mm)
    er = _permittivity(er)
    t = _non_negative("t_mm", t_mm)
    if b <= t:
        raise ImpedanceError("b_mm must exceed t_mm")

    w_bt = w / (b - t)
    t_b = t / b
    argument = 4.0 * b / (0.67 * math.pi * (0.8 * w + t))
    if argument <= 1.0:
        raise ImpedanceError("w_mm is too wide for the stripline closed form")
    z0 = 60.0 / math.sqrt(er) * math.log(argument)

    warnings: list[str] = []
    in_range = w_bt < 0.35 and t_b < 0.25 and 1.0 <= er <= 15.0
    if not w_bt < 0.35:
        warnings.append("w_over_b_minus_t_out_of_range")
    if not t_b < 0.25:
        warnings.append("t_over_b_out_of_range")
    if not 1.0 <= er <= 15.0:
        warnings.append("er_out_of_range")
    return _Model(z0, er, _ranges(_STRIPLINE_RANGES), tuple(warnings), in_range)


def _embedded(w_mm: float, h_mm: float, cover_mm: float, er: float, t_mm: float) -> _Model:
    """IPC-2141A 4.2.3 embedded microstrip, physically-consistent reading."""
    w = _positive("w_mm", w_mm)
    h = _positive("h_mm", h_mm)
    cover = _non_negative("cover_mm", cover_mm)
    er = _permittivity(er)
    t = _non_negative("t_mm", t_mm)

    hp = h + cover
    if hp < h:
        raise ImpedanceError("hp must not be below h_mm")
    eps = er * (1.0 - math.exp(-1.55 * hp / h))
    argument = 5.98 * h / (0.8 * w + t)
    if argument <= 1.0:
        raise ImpedanceError("w_mm is too wide for the embedded-microstrip closed form")
    z0 = 60.0 / math.sqrt(eps) * math.log(argument)

    u = w / h
    warnings: list[str] = []
    in_range = 0.1 <= u <= 2.0 and 1.0 <= er <= 15.0
    if not 0.1 <= u <= 2.0:
        warnings.append("w_over_h_out_of_range")
    if not 1.0 <= er <= 15.0:
        warnings.append("er_out_of_range")
    if cover == 0:
        warnings.append("no_cover_use_bare_microstrip")
    return _Model(z0, eps, _ranges(_EMBEDDED_RANGES), tuple(warnings), in_range)


def _diff_factor(z0: float, gap: float, scale: float, coeff: float, decay: float) -> float:
    return 2.0 * z0 * (1.0 - coeff * math.exp(-decay * gap / scale))


def _diff_pair(
    single: _Model,
    gap: float,
    scale: float,
    coeff: float,
    decay: float,
    ratio_key: str,
    ranges: dict[str, list[float | None]],
    model: str,
    geometry: dict,
) -> ImpedanceResult:
    ratio = gap / scale
    warnings = list(single.warnings)
    in_range = single.in_range and 0.1 <= ratio <= 3.0
    if not 0.1 <= ratio <= 3.0:
        warnings.append(f"{ratio_key}_out_of_range")
    validity = dict(single.validity)
    validity.update(_ranges(ranges))
    zdiff = _diff_factor(single.z0_ohm, gap, scale, coeff, decay)
    return _result(
        model,
        single,
        geometry,
        zdiff=zdiff,
        gap=gap,
        validity=validity,
        warnings=tuple(warnings),
        in_range=in_range,
    )


def _result(
    model: str,
    single: _Model,
    geometry: dict,
    *,
    zdiff: float | None = None,
    gap: float | None = None,
    validity: dict | None = None,
    warnings: tuple[str, ...] | None = None,
    in_range: bool | None = None,
) -> ImpedanceResult:
    """Round a model evaluation at the API boundary."""
    eps = round(single.eps_r_eff, 6)
    return ImpedanceResult(
        model=model,
        z0_ohm=round(single.z0_ohm, 4),
        eps_r_eff=eps,
        delay_ps_per_mm=round(PS_PER_MM * math.sqrt(eps), 6),
        in_range=single.in_range if in_range is None else in_range,
        warnings=single.warnings if warnings is None else warnings,
        validity=single.validity if validity is None else validity,
        geometry={
            key: (None if value is None else round(float(value), 6))
            for key, value in geometry.items()
        },
        zdiff_ohm=None if zdiff is None else round(zdiff, 4),
        gap_mm=None if gap is None else round(gap, 6),
    )


# ---------------------------------------------------------------------------
# Public single-ended models
# ---------------------------------------------------------------------------


def microstrip_hj(w_mm: float, h_mm: float, er: float, t_mm: float = 0.0) -> ImpedanceResult:
    """Microstrip ``Z0`` over a substrate of height *h_mm* (Hammerstad-Jensen).

    Args:
        w_mm: Trace width.
        h_mm: Substrate height (trace to the reference plane).
        er: Substrate relative permittivity.
        t_mm: Copper thickness; ``0`` is the zero-thickness form.

    Raises:
        ImpedanceError: ``w_mm``/``h_mm`` not positive, ``er < 1`` or
            ``t_mm < 0``.
    """
    model = _microstrip(w_mm, h_mm, er, t_mm)
    return _result(
        "microstrip_hj",
        model,
        {"w_mm": w_mm, "h_mm": h_mm, "er": er, "t_mm": t_mm},
    )


def embedded_microstrip(
    w_mm: float, h_mm: float, cover_mm: float, er: float, t_mm: float = 0.0
) -> ImpedanceResult:
    """Embedded microstrip ``Z0``: covered trace over a plane.

    Args:
        w_mm: Trace width.
        h_mm: Substrate height below the trace.
        cover_mm: Dielectric thickness above the trace (``>= 0``).
        er: Bulk relative permittivity of the surrounding dielectric.
        t_mm: Copper thickness.

    Raises:
        ImpedanceError: a non-positive ``w_mm``/``h_mm``, ``er < 1`` or a
            negative ``cover_mm``/``t_mm``.
    """
    model = _embedded(w_mm, h_mm, cover_mm, er, t_mm)
    return _result(
        "embedded_microstrip",
        model,
        {"w_mm": w_mm, "h_mm": h_mm, "cover_mm": cover_mm, "er": er, "t_mm": t_mm},
    )


def symmetric_stripline(w_mm: float, b_mm: float, er: float, t_mm: float = 0.0) -> ImpedanceResult:
    """Symmetric stripline ``Z0`` between two planes *b_mm* apart.

    Args:
        w_mm: Trace width.
        b_mm: Plane-to-plane spacing (the trace is centred).
        er: Dielectric relative permittivity (homogeneous).
        t_mm: Copper thickness.

    Raises:
        ImpedanceError: a non-positive ``w_mm``/``b_mm``, ``er < 1``,
            ``t_mm < 0`` or ``b_mm <= t_mm``.
    """
    model = _stripline(w_mm, b_mm, er, t_mm)
    return _result(
        "symmetric_stripline",
        model,
        {"w_mm": w_mm, "b_mm": b_mm, "er": er, "t_mm": t_mm},
    )


# ---------------------------------------------------------------------------
# Public differential models
# ---------------------------------------------------------------------------


def diff_microstrip(
    w_mm: float, h_mm: float, gap_mm: float, er: float, t_mm: float = 0.0
) -> ImpedanceResult:
    """Edge-coupled microstrip pair: ``Zdiff = 2 Z0 (1 - 0.48 exp(-0.96 s/h))``.

    Args:
        w_mm: Width of one trace.
        h_mm: Substrate height.
        gap_mm: Edge-to-edge gap ``s``.
        er: Substrate relative permittivity.
        t_mm: Copper thickness.

    Raises:
        ImpedanceError: any physical-domain violation of the single-ended
            model, or ``gap_mm <= 0``.
    """
    gap = _positive("gap_mm", gap_mm)
    single = _microstrip(w_mm, h_mm, er, t_mm)
    return _diff_pair(
        single,
        gap,
        scale=h_mm,
        coeff=0.48,
        decay=0.96,
        ratio_key="s_over_h",
        ranges=_DIFF_MICROSTRIP_RANGES,
        model="diff_microstrip",
        geometry={
            "w_mm": w_mm,
            "h_mm": h_mm,
            "gap_mm": gap,
            "er": er,
            "t_mm": t_mm,
        },
    )


def diff_stripline(
    w_mm: float, b_mm: float, gap_mm: float, er: float, t_mm: float = 0.0
) -> ImpedanceResult:
    """Edge-coupled stripline pair: ``Zdiff = 2 Z0 (1 - 0.374 exp(-2.9 s/b))``.

    Args:
        w_mm: Width of one trace.
        b_mm: Plane-to-plane spacing.
        gap_mm: Edge-to-edge gap ``s``.
        er: Dielectric relative permittivity.
        t_mm: Copper thickness.

    Raises:
        ImpedanceError: any physical-domain violation of the single-ended
            model, or ``gap_mm <= 0``.
    """
    gap = _positive("gap_mm", gap_mm)
    single = _stripline(w_mm, b_mm, er, t_mm)
    return _diff_pair(
        single,
        gap,
        scale=b_mm,
        coeff=0.374,
        decay=2.9,
        ratio_key="s_over_b",
        ranges=_DIFF_STRIPLINE_RANGES,
        model="diff_stripline",
        geometry={
            "w_mm": w_mm,
            "b_mm": b_mm,
            "gap_mm": gap,
            "er": er,
            "t_mm": t_mm,
        },
    )


# ---------------------------------------------------------------------------
# Stackup geometry
# ---------------------------------------------------------------------------


def _dielectric_thickness(records: list) -> float:
    total = 0.0
    for record in records:
        if record.thickness_mm is not None and record.thickness_mm > 0:
            total += record.thickness_mm
    return total


def _dielectric_eps(records: list) -> tuple[float | None, bool]:
    """Thickness-weighted mean ``epsilon_r`` and whether a value was missing."""
    weighted = 0.0
    weight = 0.0
    missing = False
    for record in records:
        if record.thickness_mm is None or record.thickness_mm <= 0:
            continue
        eps = record.epsilon_r
        if eps is None:
            missing = True
            eps = DEFAULT_EPS_R
        weighted += record.thickness_mm * eps
        weight += record.thickness_mm
    if weight <= 0:
        return None, missing
    return weighted / weight, missing


def _default_geometry(stackup: Stackup, layer: str, copper_layers: list[str]) -> LayerGeometry:
    """Two copper layers and no stackup: split the board thickness by copper."""
    if len(copper_layers) != 2:
        raise ImpedanceError("stackup_required_for_multilayer")
    t = DEFAULT_COPPER_MM
    h = stackup.thickness_mm - 2.0 * t
    if h <= 0:
        raise ImpedanceError("missing_substrate_height")
    warnings = [
        "no_stackup_default_geometry",
        "copper_thickness_defaulted",
        f"thickness_source_{stackup.thickness_source}",
        f"eps_source_{stackup.eps_source}",
    ]
    return LayerGeometry(
        model="microstrip_hj",
        h_mm=h,
        b_mm=None,
        cover_mm=None,
        er=DEFAULT_EPS_R,
        t_mm=t,
        geometry_source="default",
        warnings=tuple(warnings),
    )


def layer_geometry(stackup: Stackup, layer: str, *, copper_layers: list[str]) -> LayerGeometry:
    """Derive the transmission-line geometry of one copper layer.

    The target copper's own thickness becomes ``t_mm``; the consecutive
    non-copper records below it become the substrate (height and
    thickness-weighted ``er``), and the records above it the cover (first
    copper) or the substrate (bottom copper mirrors the delay model: the
    dielectric *above* the bottom copper is its substrate).  An inner copper
    layer is a symmetric stripline ``b = h_above + t + h_below``.

    The nearest copper above and below is assumed to be a reference plane —
    a KiCad stackup does not mark planes — so every stackup-derived result
    carries ``"reference_plane_assumed"``.

    Args:
        stackup: From :func:`kcaa.router.length.parse_stackup`.
        layer: Copper layer name, e.g. ``"F.Cu"`` or ``"In1.Cu"``.
        copper_layers: The board's copper layer names in stack order.

    Returns:
        A :class:`LayerGeometry`; ``geometry_source`` is ``"stackup"`` or
        ``"default"`` (no stackup, two copper layers).

    Raises:
        ImpedanceError: *layer* is not a copper layer, the stackup is
            required but missing, a substrate height is missing, an inner
            layer is asymmetric (``"asymmetric_stripline_unsupported"``), or
            no reference plane can exist.
    """
    if layer not in copper_layers:
        raise ImpedanceError(f"{layer!r} is not a copper layer of this board")

    records = [record for record in stackup.layers if record.kind == "copper"]
    if not stackup.layers or not records:
        return _default_geometry(stackup, layer, copper_layers)

    names = [record.name for record in records]
    if layer not in names:
        raise ImpedanceError(f"{layer!r} is not declared in the stackup")
    if len(records) < 2:
        raise ImpedanceError("reference_plane_required")

    copper = records[names.index(layer)]
    position = next(index for index, record in enumerate(stackup.layers) if record is copper)

    above_records: list = []
    for record in reversed(stackup.layers[:position]):
        if record.kind == "copper":
            break
        above_records.append(record)
    above_records.reverse()
    below_records: list = []
    for record in stackup.layers[position + 1 :]:
        if record.kind == "copper":
            break
        below_records.append(record)

    warnings: list[str] = ["reference_plane_assumed"]
    if copper.thickness_mm is None or copper.thickness_mm <= 0:
        t = DEFAULT_COPPER_MM
        warnings.append("copper_thickness_defaulted")
    else:
        t = copper.thickness_mm

    h_above = _dielectric_thickness(above_records)
    h_below = _dielectric_thickness(below_records)
    er_above, missing_above = _dielectric_eps(above_records)
    er_below, missing_below = _dielectric_eps(below_records)
    index = names.index(layer)

    if index == 0 and index == len(records) - 1:
        raise ImpedanceError("reference_plane_required")

    if index == 0:
        # Top copper: the substrate is below it; a declared cover above it
        # (solder mask, a prepreg skin) makes it embedded microstrip.
        if h_below <= 0 or er_below is None:
            raise ImpedanceError("missing_substrate_height")
        if missing_below:
            warnings.append("eps_defaulted")
        cover = h_above if h_above > 0 else None
        return LayerGeometry(
            model="embedded_microstrip" if cover is not None else "microstrip_hj",
            h_mm=h_below,
            b_mm=None,
            cover_mm=cover,
            er=er_below,
            t_mm=t,
            geometry_source="stackup",
            warnings=tuple(warnings),
        )

    if index == len(records) - 1:
        # Bottom copper: mirror the delay model — its substrate is above it.
        if h_above <= 0 or er_above is None:
            raise ImpedanceError("missing_substrate_height")
        if missing_above:
            warnings.append("eps_defaulted")
        cover = h_below if h_below > 0 else None
        return LayerGeometry(
            model="embedded_microstrip" if cover is not None else "microstrip_hj",
            h_mm=h_above,
            b_mm=None,
            cover_mm=cover,
            er=er_above,
            t_mm=t,
            geometry_source="stackup",
            warnings=tuple(warnings),
        )

    # Inner copper: symmetric stripline between the dielectric above and below.
    if h_above <= 0 or h_below <= 0 or er_above is None or er_below is None:
        raise ImpedanceError("missing_substrate_height")
    if abs(h_above - h_below) > 0.05 * (h_above + h_below):
        raise ImpedanceError("asymmetric_stripline_unsupported")
    if missing_above or missing_below:
        warnings.append("eps_defaulted")
    er = (h_above * er_above + h_below * er_below) / (h_above + h_below)
    if abs(er_above - er_below) > _ER_EPS:
        warnings.append("asymmetric_er_averaged")
    return LayerGeometry(
        model="symmetric_stripline",
        h_mm=None,
        b_mm=h_above + t + h_below,
        cover_mm=None,
        er=er,
        t_mm=t,
        geometry_source="stackup",
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------------
# Solvers (pure bisection over a monotonic model)
# ---------------------------------------------------------------------------


def _parameter(geometry: dict, key: str) -> float | None:
    value = geometry.get(key)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ImpedanceError(f"{key} must be a number") from exc


def _required(geometry: dict, key: str) -> float:
    value = _parameter(geometry, key)
    if value is None:
        raise ImpedanceError(f"missing {key}")
    return value


def _thickness(geometry: dict) -> float:
    value = _parameter(geometry, "t_mm")
    return 0.0 if value is None else value


def _evaluate(model: str, geometry: dict, width_mm: float) -> _Model:
    er = _required(geometry, "er")
    t = _thickness(geometry)
    if model == "microstrip_hj":
        return _microstrip(width_mm, _required(geometry, "h_mm"), er, t)
    if model == "embedded_microstrip":
        return _embedded(
            width_mm, _required(geometry, "h_mm"), _required(geometry, "cover_mm"), er, t
        )
    if model == "symmetric_stripline":
        return _stripline(width_mm, _required(geometry, "b_mm"), er, t)
    raise ImpedanceError(f"unknown model {model!r}")


def _ratio_scaled(ratio: float, scale: float, *, upper: bool) -> float:
    """``ratio * scale`` stepped strictly inside the fit range.

    The ratio is stepped first and the product is then verified: a width whose
    recomputed ratio still sits on the fit boundary is walked inward.  That is
    what keeps a solved width from being reported at (or past) a strict bound
    such as ``w/(b-t) < 0.35``.
    """
    value = math.nextafter(ratio, 0.0 if upper else math.inf) * scale
    if upper:
        while value > 0 and value / scale >= ratio:
            value = math.nextafter(value, 0.0)
    else:
        while value / scale <= ratio:
            value = math.nextafter(value, math.inf)
    return value


def _width_bounds(model: str, geometry: dict) -> tuple[float, float]:
    """The model's valid width interval, strictly interior at both ends.

    The substrate height/spacing is validated here as well: the model cores
    check it too, but this helper is reached first by the solvers, and a
    zero or negative height must be a physical-domain violation rather than a
    division inside :func:`_ratio_scaled`.
    """
    er = _required(geometry, "er")
    t = _thickness(geometry)
    if model == "microstrip_hj":
        if not 1.0 <= er <= 128.0:
            raise ImpedanceError("er_out_of_range")
        h = _positive("h_mm", _required(geometry, "h_mm"))
        low = _ratio_scaled(0.1, h, upper=False)
        high = _ratio_scaled(100.0, h, upper=True)
    elif model == "embedded_microstrip":
        if not 1.0 <= er <= 15.0:
            raise ImpedanceError("er_out_of_range")
        h = _positive("h_mm", _required(geometry, "h_mm"))
        low = _ratio_scaled(0.1, h, upper=False)
        high = _ratio_scaled(2.0, h, upper=True)
    elif model == "symmetric_stripline":
        if not 1.0 <= er <= 15.0:
            raise ImpedanceError("er_out_of_range")
        b = _positive("b_mm", _required(geometry, "b_mm"))
        if b <= t:
            raise ImpedanceError("b_mm must exceed t_mm")
        if t / b >= 0.25:
            raise ImpedanceError("t_over_b_out_of_range")
        low = _ratio_scaled(_STRIPLINE_MIN_W_RATIO, b - t, upper=False)
        high = _ratio_scaled(0.35, b - t, upper=True)
    else:
        raise ImpedanceError(f"unknown model {model!r}")
    return low, high


def _gap_bounds(model: str, geometry: dict) -> tuple[float, float]:
    key = "b_mm" if model == "symmetric_stripline" else "h_mm"
    scale = _positive(key, _required(geometry, key))
    return _ratio_scaled(0.1, scale, upper=False), _ratio_scaled(3.0, scale, upper=True)


def _zdiff_at(model: str, z0: float, gap: float, geometry: dict) -> float:
    if model == "symmetric_stripline":
        return _diff_factor(z0, gap, _required(geometry, "b_mm"), 0.374, 2.9)
    return _diff_factor(z0, gap, _required(geometry, "h_mm"), 0.48, 0.96)


def _invalid() -> SolveResult:
    return SolveResult(False, None, None, None, None, None, "invalid_constraints", 0)


def _quantize(value: float, low: float, high: float) -> float:
    """*value* on the 1e-6 mm grid, kept strictly inside ``[low, high]``.

    Rounding up can leave a width at (or past) a strict fit bound, so the
    result is floored toward the bracket and re-checked.  The bracket ends are
    themselves strictly interior, so the answer is never an extrapolation.
    """
    quantized = round(value, 6)
    if quantized > high:
        quantized = math.floor(high * 1e6) / 1e6
    if quantized < low:
        quantized = math.ceil(low * 1e6) / 1e6
    if not low <= quantized <= high:
        quantized = high
    return quantized


def _bisect(
    target: float,
    evaluate,
    low: float,
    high: float,
    tol_ohm: float,
    max_iter: int,
    *,
    field: str,
) -> SolveResult:
    """Bisect the monotonic map *evaluate* on ``[low, high]`` for *target*.

    ``field`` says which solved value the result reports (``"width"`` or
    ``"gap"``).  The bracket is always strictly inside the model's fit range,
    so a bracketed geometry is never an extrapolation.  ``solved`` means the
    rounded answer met ``tol_ohm``; a bracketed answer that missed the
    tolerance still reports its width/gap, ``achieved_ohm`` and
    ``residual_ohm`` with ``solved=False`` and
    ``reason="tolerance_not_met"``.
    """
    if not math.isfinite(target) or tol_ohm <= 0 or max_iter < 1:
        return _invalid()
    if not (math.isfinite(low) and math.isfinite(high) and low < high):
        return _invalid()
    try:
        z_low = evaluate(low)
        z_high = evaluate(high)
    except ImpedanceError:
        return _invalid()
    low_z, high_z = (z_low, z_high) if z_low <= z_high else (z_high, z_low)
    reachable = (z_high, z_low)
    if target < low_z or target > high_z:
        return SolveResult(False, None, None, None, None, reachable, "unreachable", 0)

    decreasing = z_high < z_low
    bracket_low, bracket_high = low, high
    x = 0.5 * (low + high)
    iterations = 0
    while iterations < max_iter:
        mid = 0.5 * (low + high)
        x = mid
        if not low < mid < high:
            break
        z_mid = evaluate(mid)
        if abs(z_mid - target) <= tol_ohm:
            break
        if decreasing:
            if z_mid > target:
                low = mid
            else:
                high = mid
        else:
            if z_mid < target:
                low = mid
            else:
                high = mid
        iterations += 1

    solved_x = _quantize(x, bracket_low, bracket_high)
    achieved = evaluate(solved_x)
    # The solved value is reported on a 1e-6 mm grid.  Rounding can move the
    # answer just outside the tolerance band the bisection just met, so refine
    # on that grid while iterations remain.  Never leaves the bracket.
    while abs(achieved - target) > tol_ohm and iterations < max_iter:
        if decreasing:
            if achieved > target:
                low = x
            else:
                high = x
        else:
            if achieved < target:
                low = x
            else:
                high = x
        mid = 0.5 * (low + high)
        if not low < mid < high:
            break
        x = mid
        candidate = _quantize(x, bracket_low, bracket_high)
        if candidate == solved_x:
            break
        solved_x = candidate
        achieved = evaluate(solved_x)
        iterations += 1
    residual = achieved - target
    solved = abs(residual) <= tol_ohm
    return SolveResult(
        solved,
        solved_x if field == "width" else None,
        solved_x if field == "gap" else None,
        achieved,
        residual,
        None,
        None if solved else "tolerance_not_met",
        iterations,
    )


def solve_width_for_z0(
    target_ohm: float,
    *,
    geometry: dict,
    w_min_mm: float,
    w_max_mm: float,
    tol_ohm: float = 1e-4,
    max_iter: int = 80,
) -> SolveResult:
    """Solve the trace width that gives *target_ohm* single-ended ``Z0``.

    Args:
        target_ohm: Desired characteristic impedance.
        geometry: ``{"model": <single-ended model>, "h_mm"/"b_mm", "er",
            "t_mm", optional "cover_mm"}``.
        w_min_mm: Lower width bound (inclusive).
        w_max_mm: Upper width bound (inclusive).
        tol_ohm: Absolute impedance tolerance.
        max_iter: Bisection iterations.

    Returns:
        A :class:`SolveResult`; the search bracket is the intersection of
        ``[w_min_mm, w_max_mm]`` and the model's fit range, so an
        out-of-range width is never returned.
    """
    model = geometry.get("model")
    if model not in _SINGLE_MODELS:
        return _invalid()
    try:
        valid_low, valid_high = _width_bounds(model, geometry)
        low = max(_positive("w_min_mm", w_min_mm), valid_low)
        high = min(_positive("w_max_mm", w_max_mm), valid_high)
        if low >= high:
            return _invalid()
        return _bisect(
            float(target_ohm),
            lambda width: _evaluate(model, geometry, width).z0_ohm,
            low,
            high,
            tol_ohm,
            max_iter,
            field="width",
        )
    except ImpedanceError:
        return _invalid()


def solve_gap_for_zdiff(
    target_ohm: float,
    *,
    geometry: dict,
    w_mm: float,
    gap_min_mm: float,
    gap_max_mm: float,
    tol_ohm: float = 1e-4,
    max_iter: int = 80,
) -> SolveResult:
    """Solve the edge-to-edge gap that gives *target_ohm* ``Zdiff``.

    The width is fixed by the caller; only the gap is searched, inside the
    pair model's ``s/h`` (or ``s/b``) fit range.

    Args:
        target_ohm: Desired differential impedance.
        geometry: Single-ended model geometry (see
            :func:`solve_width_for_z0`).
        w_mm: Fixed trace width.
        gap_min_mm: Lower gap bound (inclusive).
        gap_max_mm: Upper gap bound (inclusive).
        tol_ohm: Absolute impedance tolerance.
        max_iter: Bisection iterations.
    """
    model = geometry.get("model")
    if model not in _SINGLE_MODELS or model == "embedded_microstrip":
        return _invalid()
    try:
        width = _positive("w_mm", w_mm)
        valid_low, valid_high = _width_bounds(model, geometry)
        if not valid_low <= width <= valid_high:
            return _invalid()
        if not _evaluate(model, geometry, width).in_range:
            return _invalid()
        gap_low, gap_high = _gap_bounds(model, geometry)
        low = max(_positive("gap_min_mm", gap_min_mm), gap_low)
        high = min(_positive("gap_max_mm", gap_max_mm), gap_high)
        if low >= high:
            return _invalid()
        single = _evaluate(model, geometry, width)

        def evaluate(gap: float) -> float:
            return _zdiff_at(model, single.z0_ohm, gap, geometry)

        return _bisect(
            float(target_ohm),
            evaluate,
            low,
            high,
            tol_ohm,
            max_iter,
            field="gap",
        )
    except ImpedanceError:
        return _invalid()


def solve_width_for_zdiff(
    target_ohm: float,
    *,
    geometry: dict,
    gap_mm: float,
    w_min_mm: float,
    w_max_mm: float,
    tol_ohm: float = 1e-4,
    max_iter: int = 80,
) -> SolveResult:
    """Solve the trace width that gives *target_ohm* ``Zdiff`` at fixed gap.

    Args:
        target_ohm: Desired differential impedance.
        geometry: Single-ended model geometry (see
            :func:`solve_width_for_z0`).
        gap_mm: Fixed edge-to-edge gap.
        w_min_mm: Lower width bound (inclusive).
        w_max_mm: Upper width bound (inclusive).
        tol_ohm: Absolute impedance tolerance.
        max_iter: Bisection iterations.
    """
    model = geometry.get("model")
    if model not in _SINGLE_MODELS or model == "embedded_microstrip":
        return _invalid()
    try:
        gap = _positive("gap_mm", gap_mm)
        valid_low, valid_high = _width_bounds(model, geometry)
        low = max(_positive("w_min_mm", w_min_mm), valid_low)
        high = min(_positive("w_max_mm", w_max_mm), valid_high)
        if low >= high:
            return _invalid()

        def evaluate(width: float) -> float:
            return _zdiff_at(model, _evaluate(model, geometry, width).z0_ohm, gap, geometry)

        return _bisect(float(target_ohm), evaluate, low, high, tol_ohm, max_iter, field="width")
    except ImpedanceError:
        return _invalid()
