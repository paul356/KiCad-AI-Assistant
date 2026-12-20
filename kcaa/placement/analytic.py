"""Global analytic placement in the ePlace family.

This module solves the continuous placement problem that precedes
legalization.  It minimizes a *smooth surrogate*::

    F(x) = WL_lse(x) / WL_lse(x0) + w_density * U(x) / U(x0) + w_decap * D(x) / D(x0)

* ``WL_lse`` is a log-sum-exp approximation of the exact half-perimeter
  wirelength.  HPWL is non-smooth (min/max), so it cannot drive a gradient
  descent directly; the surrogate is used **for the gradient only**.  Each
  net's term is multiplied by its netclass HPWL weight (issue #434), the same
  mapping the exact objective consumes, so the surrogate and ``J`` agree on
  which nets matter.  The scalar ``weights.hpwl`` still does not appear in
  ``F`` (the wirelength term is normalized by its own weighted initial value
  with unit coefficient); only the per-net multipliers do.
* ``U`` is the electrostatic density energy: footprint courtyards are spread
  over a fine bin grid, the bin density in excess of the uniform target is
  treated as charge, and the potential is obtained with an FFT (DCT) Poisson
  solve.  The gradient of ``U`` is the electric field integrated over each
  footprint's courtyard box.
* ``D`` is the mean distance from each decoupling capacitor's supply pad to the
  nearest same-net IC power pad -- the same cap-to-IC pair definition the exact
  objective uses -- normalized by its baseline ``D(x0)``.  Its negative
  gradient is the unit vector from each movable capacitor toward the (fixed)
  pad it serves, so the descent step acts as a spring pulling the capacitor
  onto the IC it decouples.  It is omitted, like ``J``'s decap term, when the
  board yields no such pairs.
* The solver is Nesterov-accelerated projected gradient with Armijo
  backtracking; the projection keeps every movable courtyard inside the
  board's Edge.Cuts bounding box.

The accepted, reported and compared objective is **always** the exact shared
:class:`kcaa.placement.objective.PlacementObjective`.  This module never
re-implements HPWL, peak density, decap proximity or ``J``; it reads the same
pad/courtyard geometry through the shared placement helpers and returns
continuous positions.  The exact objective is evaluated by the caller on the
resulting board.

Density caliber, stated plainly
-------------------------------
Both this module and :mod:`kcaa.placement.objective` measure courtyard **area
fraction**.  ``objective.accumulate_courtyard_area`` is the single courtyard
overlap implementation in the codebase, and both accumulators go through it:
each footprint with courtyard geometry spreads unit *areal* mass over its
courtyard box, so occupancy is covered area and ``rho = occupancy / bin_area``
is the dimensionless fraction of a bin covered by courtyards.  Exactly the
quantity ``PlacementObjective`` reports as the peak 5 mm cell fraction in
``J``.

The two views differ in functional and resolution, not in caliber: ``U`` is a
smooth electrostatic energy of that field on a fine bin grid
(:data:`DENSITY_BIN_MM` = 2 mm), while ``J``'s density term is the peak cell
fraction on the fixed 5 mm reporting grid.  The optimizer minimizes ``F``
above; it does **not** minimize ``J`` exactly.  A decrease in ``J`` is
demonstrated empirically by the benchmark test, not assumed.  The
decap-proximity term **is** part of ``F``: it enters as a spring penalty
pulling each decoupling capacitor toward the IC power pad it serves, mirroring
``J``'s decap term, so the two agree on what that term rewards.

Anchors and semi-fixed footprints
---------------------------------
Tiers 1 (anchor: connectors, mounting holes, test points) and 2 (semi-fixed:
ICs, transistors, regulators, relays) from
:func:`kcaa.tools.pcb_placement_helpers._classify_footprint` are held fixed.
Tiers 3 and 4 are movable; relays are tier 2 (pinned).  A footprint carrying ``(locked yes)``, or named in
the caller's ``locked_refs``, is always fixed regardless of tier, and
footprints without usable courtyard geometry are fixed because neither density
nor legalization can reason about them.

The solver calls :func:`kcaa.utils.cancellation.check_cancel` at every
iteration boundary when a token is supplied, so a cancelled job unwinds before
any board write.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
import copy
from dataclasses import dataclass
import math
from typing import Any

import numpy as np
from scipy.fft import dctn, idctn

from kcaa.placement.objective import (
    DecapPair,
    ObjectiveWeights,
    accumulate_courtyard_area,
    decap_pairs,
    hpwl_weighted_mm,
)
from kcaa.tools.pcb_placement_helpers import (
    _classify_footprint,
    _get_board_bounds_or_fallback,
    _get_fp_pads_world,
)
from kcaa.utils.cancellation import CancelToken, check_cancel
from kcaa.utils.pcb_board_utils import get_fp_courtyard_bbox
from kcaa.utils.pcb_footprint_utils import (
    get_fp_at,
    get_fp_locked,
    get_fp_property,
    set_fp_at,
)
from kcaa.utils.sexp_utils import sym_str as _sym

#: Side length of the electrostatic bin grid in mm.
DENSITY_BIN_MM: float = 2.0

#: Log-sum-exp smoothing parameter in mm.  Smaller is closer to exact HPWL but
#: has a sharper gradient; 0.5 mm is stable across the supported boards.
LSE_GAMMA_MM: float = 0.5

#: Default number of Nesterov iterations.
DEFAULT_ITERATIONS: int = 120

#: Largest anchor displacement per iteration in mm.  The gradient is
#: normalized to this step so convergence does not depend on the absolute
#: scale of the (normalized) smooth objective.
MAX_STEP_MM: float = 2.0

#: Weights below this value contribute no gradient (avoids dividing by an
#: empty density field).
_MIN_ENERGY: float = 1e-9


@dataclass(frozen=True)
class FootprintCell:
    """One footprint participating in the analytic solve.

    Attributes:
        reference: Reference designator.
        x: Current anchor X in mm.
        y: Current anchor Y in mm.
        rotation: Footprint rotation in degrees (CCW-positive on screen).
        tier: Placement tier from ``_classify_footprint``.
        locked: ``(locked yes)`` on the footprint.
        movable: True when the analytic solve may move this footprint.
        bbox_off: Courtyard offsets ``(min_x, min_y, max_x, max_y)`` at the
            footprint's rotation, anchored at the origin, or ``None`` when the
            footprint has no courtyard geometry.
        pads: ``(net, dx, dy)`` pad offsets from the anchor.
    """

    reference: str
    x: float
    y: float
    rotation: float
    tier: int
    locked: bool
    movable: bool
    bbox_off: tuple[float, float, float, float] | None
    pads: tuple[tuple[str, float, float], ...]


@dataclass(frozen=True)
class AnalyticResult:
    """Continuous placement produced by the analytic solve.

    Attributes:
        positions: Reference -> ``(x, y)`` for every footprint.  Fixed
            footprints carry their original position.
        movable: References the solver was allowed to move.
        iterations: Iterations actually executed.
        smooth_wirelength: Final log-sum-exp wirelength in mm.
        smooth_wirelength_initial: Initial log-sum-exp wirelength in mm.
        hpwl_weighted_initial: Exact netclass-weighted HPWL of the input
            board in mm (the shared kernel, unrounded).
        hpwl_weighted: Exact netclass-weighted HPWL of the solved positions
            in mm (the shared kernel on a placed copy, unrounded).
        density_energy: Final electrostatic energy.
        density_energy_initial: Initial electrostatic energy.
        smooth_objective: Final value of ``F``.
        smooth_objective_initial: Initial value of ``F``.
        decap_distance: Final mean decap-to-IC power pad distance in mm.
        decap_distance_initial: Initial mean decap-to-IC power pad distance.
    """

    positions: dict[str, tuple[float, float]]
    movable: frozenset[str]
    iterations: int
    smooth_wirelength: float
    smooth_wirelength_initial: float
    hpwl_weighted_initial: float
    hpwl_weighted: float
    density_energy: float
    density_energy_initial: float
    smooth_objective: float
    smooth_objective_initial: float
    decap_distance: float | None
    decap_distance_initial: float | None


def apply_positions(
    data: list[Any],
    positions: dict[str, tuple[float, float]],
    *,
    rotations: Mapping[str, float] | None = None,
) -> None:
    """Write *positions* (and optional *rotations*) into the parsed board tree.

    References absent from *positions* are left untouched.  When *rotations*
    is supplied, a footprint whose anchor and rotation are both unchanged is
    not rewritten at all, preserving its original S-expression byte shape
    (for example ``(at 10 20)`` keeps no trailing ``0``).  A reference in
    *rotations* whose angle differs from the node's current rotation by more
    than ``1e-9`` degrees is written through :func:`set_fp_at`, which
    propagates the delta to pads and text children; references missing from
    *rotations* keep their current board rotation.  With ``rotations=None``
    the legacy rewrite-every-referenced-footprint path is kept for byte-level
    compatibility with the legalized-only golden output.
    """
    for node in _iter_footprints(data):
        ref = get_fp_property(node, "Reference") or ""
        if ref not in positions:
            continue
        x, y, rotation = get_fp_at(node)
        new_x, new_y = positions[ref]
        if rotations is None:
            # Legacy path: historically every referenced footprint was
            # rewritten through ``set_fp_at``.  Keeping that behavior when no
            # rotation map is supplied preserves the byte-level golden output
            # of the legalized-only planner path.
            set_fp_at(node, new_x, new_y, rotation)
            continue
        new_rot = rotation
        if ref in rotations:
            candidate_rot = float(rotations[ref])
            if abs(candidate_rot - rotation) > 1e-9:
                new_rot = candidate_rot
        if new_x != x or new_y != y or new_rot != rotation:
            set_fp_at(node, new_x, new_y, new_rot)


def solve_analytic_placement(
    data: list[Any],
    *,
    iterations: int = DEFAULT_ITERATIONS,
    weights: ObjectiveWeights | None = None,
    locked_refs: Collection[str] = (),
    cancel: CancelToken | None = None,
    progress: Callable[[int], None] | None = None,
    net_weights: Mapping[str, float] | None = None,
) -> AnalyticResult:
    """Solve continuous placement for *data* without mutating it.

    Args:
        data: Parsed PCB S-expression tree.
        iterations: Maximum Nesterov iterations; must be positive.
        weights: Objective weights.  ``density`` and ``decap`` enter the
            smooth surrogate; ``hpwl`` does not, because the wirelength term
            is normalized by its own initial value with unit coefficient.
            The ``hpwl`` weight still affects the exact ``J`` reported by
            the caller.
        locked_refs: References treated as fixed in addition to the KiCad
            ``locked`` flag.  Unknown references are ignored here; the
            planner validates them.
        cancel: Optional cooperative cancellation token checked at every
            iteration boundary.
        progress: Optional callback receiving the number of completed
            iterations after each accepted step.
        net_weights: Optional per-net HPWL multipliers (issue #434).  They
            scale each net's log-sum-exp term and gradient, so they do enter
            the smooth surrogate (unlike ``weights.hpwl``).  ``None`` means
            every net weighs 1.0.

    Returns:
        The continuous placement and diagnostics.

    Raises:
        ValueError: *iterations* is not positive.
        kcaa.utils.cancellation.RouteCancelled: *cancel* was set.
    """
    if iterations <= 0:
        raise ValueError(f"iterations must be positive, got {iterations!r}")

    weights = weights or ObjectiveWeights()
    cells = _build_cells(data, locked_refs)
    if not cells:
        return _empty_result()

    bounds = _get_board_bounds_or_fallback(data)
    problem = _Problem(cells, bounds, decap_pairs(data), net_weights)

    movable_cells = [c for c in cells if c.movable]
    pos = problem.x0.copy()
    wirelength0, _ = problem.wirelength(pos)
    energy0, _ = problem.density(pos, with_gradient=False)
    decap0, _ = problem.decap(pos)
    problem.decap0 = decap0
    density_weight = weights.density if energy0 > _MIN_ENERGY else 0.0
    decap_weight = weights.decap if decap0 is not None and decap0 > _MIN_ENERGY else 0.0
    smooth_initial = 1.0 + density_weight + decap_weight
    if not movable_cells:
        return _result_from(
            problem,
            pos,
            0,
            wirelength0,
            energy0,
            data=data,
            net_weights=net_weights,
            smooth_initial=smooth_initial,
        )

    def objective(candidate: np.ndarray) -> tuple[float, float, float]:
        wl, _ = problem.wirelength(candidate)
        energy, _ = problem.density(candidate, with_gradient=False)
        value = wl / wirelength0
        if density_weight > 0.0:
            value += density_weight * (energy / energy0)
        if decap_weight > 0.0:
            distance, _ = problem.decap(candidate)
            value += decap_weight * (distance / decap0) if distance is not None else 0.0
        return value, wl, energy

    def gradient(candidate: np.ndarray) -> np.ndarray:
        _, wl_grad = problem.wirelength(candidate)
        grad = wl_grad / wirelength0
        if density_weight > 0.0:
            _, energy_grad = problem.density(candidate, with_gradient=True)
            grad = grad + density_weight * (energy_grad / energy0)
        if decap_weight > 0.0:
            _, decap_grad = problem.decap(candidate)
            grad = grad + decap_weight * (decap_grad / decap0)
        return grad

    x = pos
    y = pos.copy()
    x_prev = pos.copy()
    t = 1.0
    value, wl_value, energy_value = objective(x)
    executed = 0

    for _ in range(iterations):
        check_cancel(cancel, "analytic-placement")
        executed += 1
        grad = gradient(y)
        grad_max = float(np.max(np.abs(grad)))
        if grad_max <= 0.0:
            break

        current, _, _ = objective(y)
        # Restart momentum when the accelerated point is worse than the
        # incumbent; this keeps the accelerated method monotone.
        if current > value:
            t = 1.0
            y = x.copy()
            grad = gradient(y)
            grad_max = float(np.max(np.abs(grad)))
            if grad_max <= 0.0:
                break
            current, _, _ = objective(y)

        # Normalize the gradient to a bounded step, then backtrack on the
        # smooth objective (Armijo).  A normalized gradient is still a
        # descent direction; only its scale changes.
        direction = -grad * (MAX_STEP_MM / grad_max)
        slope = float(np.sum(grad * direction))
        alpha = 1.0
        accepted = False
        for _ in range(30):
            candidate = problem.project(y + alpha * direction)
            candidate_value, candidate_wl, candidate_energy = objective(candidate)
            if candidate_value <= current + 1e-4 * alpha * slope:
                accepted = True
                break
            alpha *= 0.5
        if not accepted:
            break

        x_new = candidate
        displacement = float(np.max(np.abs(x_new - x)))
        t_new = 0.5 * (1.0 + math.sqrt(1.0 + 4.0 * t * t))
        y = x_new + ((t - 1.0) / t_new) * (x_new - x_prev)
        x_prev = x
        x = x_new
        t = t_new
        value, wl_value, energy_value = candidate_value, candidate_wl, candidate_energy
        if progress is not None:
            progress(executed)

        if displacement < 1e-3:
            break

    return _result_from(
        problem,
        x,
        executed,
        wirelength0,
        energy0,
        data=data,
        net_weights=net_weights,
        smooth_initial=smooth_initial,
        smooth=value,
        wirelength=wl_value,
        energy=energy_value,
    )


def _empty_result() -> AnalyticResult:
    return AnalyticResult(
        positions={},
        movable=frozenset(),
        iterations=0,
        smooth_wirelength=0.0,
        smooth_wirelength_initial=0.0,
        hpwl_weighted_initial=0.0,
        hpwl_weighted=0.0,
        density_energy=0.0,
        density_energy_initial=0.0,
        smooth_objective=0.0,
        smooth_objective_initial=0.0,
        decap_distance=None,
        decap_distance_initial=None,
    )


def _result_from(
    problem: _Problem,
    pos: np.ndarray,
    iterations: int,
    wirelength0: float,
    energy0: float,
    *,
    data: list[Any],
    net_weights: Mapping[str, float] | None,
    smooth_initial: float,
    smooth: float | None = None,
    wirelength: float | None = None,
    energy: float | None = None,
) -> AnalyticResult:
    if smooth is None:
        wirelength, _ = problem.wirelength(pos)
        energy, _ = problem.density(pos, with_gradient=False)
        smooth = wirelength / wirelength0 if wirelength0 else 0.0
    decap_distance, _ = problem.decap(pos)
    positions = {
        c.reference: (float(pos[i, 0]), float(pos[i, 1])) for i, c in enumerate(problem.cells)
    }
    # Exact weighted HPWL: initial on the input tree, final on a placed copy.
    # ``apply_positions`` mutates, so the input tree is never touched.
    placed = copy.deepcopy(data)
    apply_positions(placed, positions)
    return AnalyticResult(
        positions=positions,
        movable=frozenset(c.reference for c in problem.cells if c.movable),
        iterations=iterations,
        smooth_wirelength=float(wirelength if wirelength is not None else 0.0),
        smooth_wirelength_initial=float(wirelength0),
        hpwl_weighted_initial=hpwl_weighted_mm(data, net_weights),
        hpwl_weighted=hpwl_weighted_mm(placed, net_weights),
        density_energy=float(energy if energy is not None else 0.0),
        density_energy_initial=float(energy0),
        smooth_objective=float(smooth),
        smooth_objective_initial=float(smooth_initial),
        decap_distance=decap_distance,
        decap_distance_initial=problem.decap0,
    )


def _iter_footprints(data: list[Any]):
    for item in data:
        if isinstance(item, list) and len(item) > 0 and _sym(item[0]) == "footprint":
            yield item


def _build_cells(data: list[Any], locked_refs: Collection[str] = ()) -> list[FootprintCell]:
    """Read footprint anchors, tiers, courtyards and pad offsets from *data*.

    *locked_refs* is an extra lock set on top of the KiCad ``(locked yes)``
    flag; it is applied per footprint while the cells are built.
    """
    extra_locks = set(locked_refs)
    cells: list[FootprintCell] = []
    for node in _iter_footprints(data):
        ref = get_fp_property(node, "Reference") or ""
        value = get_fp_property(node, "Value") or ""
        x, y, rotation = get_fp_at(node)
        pad_nodes = [
            sub for sub in node if isinstance(sub, list) and len(sub) >= 4 and _sym(sub[0]) == "pad"
        ]
        tier = _classify_footprint(ref, len(pad_nodes), value)
        locked = get_fp_locked(node) or ref in extra_locks
        bbox = get_fp_courtyard_bbox(node, 0.0, 0.0, rotation)
        bbox_off = (
            (bbox["min_x"], bbox["min_y"], bbox["max_x"], bbox["max_y"])
            if bbox is not None
            else None
        )
        pads = tuple(
            (pad["net"], pad["x"] - x, pad["y"] - y)
            for pad in _get_fp_pads_world(node)
            if pad["net"]
        )
        # Tiers 1-2 are anchors/semi-fixed; locked and geometry-less footprints
        # cannot be moved safely.  Everything else is free to move.
        movable = (not locked) and tier >= 3 and bbox_off is not None
        cells.append(
            FootprintCell(
                reference=ref,
                x=x,
                y=y,
                rotation=rotation,
                tier=tier,
                locked=locked,
                movable=movable,
                bbox_off=bbox_off,
                pads=pads,
            )
        )
    return cells


class _Problem:
    """Numeric view of the placement problem used by the solver."""

    def __init__(
        self,
        cells: list[FootprintCell],
        bounds: dict[str, float],
        decap_pairs_found: list[DecapPair],
        net_weights: Mapping[str, float] | None = None,
    ) -> None:
        self.cells = cells
        self.bounds = bounds
        self.n = len(cells)
        self.x0 = np.array([[c.x, c.y] for c in cells], dtype=float)
        self.movable_mask = np.array([c.movable for c in cells], dtype=bool)

        # Board occupancy grid.
        width = bounds["max_x"] - bounds["min_x"]
        height = bounds["max_y"] - bounds["min_y"]
        if width <= 0.0 or height <= 0.0:
            raise ValueError("Board bounds are degenerate; cannot place footprints")
        self.nx = max(2, int(math.ceil(width / DENSITY_BIN_MM)))
        self.ny = max(2, int(math.ceil(height / DENSITY_BIN_MM)))
        self.bin_w = width / self.nx
        self.bin_h = height / self.ny
        self.bin_area = self.bin_w * self.bin_h

        # Density is courtyard AREA FRACTION: each footprint with courtyard
        # geometry contributes unit areal mass spread over its courtyard box,
        # so the occupancy grid accumulates covered courtyard area in mm^2 and
        # ``rho = occupancy / bin_area`` is the dimensionless fraction of the
        # bin covered by courtyards.  That is the same physical quantity the
        # shared objective reports as its 5 mm peak cell fraction (issue #433);
        # the two grids share one overlap implementation.
        courtyard_area = 0.0
        for cell in cells:
            if cell.bbox_off is None:
                continue
            area = (cell.bbox_off[2] - cell.bbox_off[0]) * (cell.bbox_off[3] - cell.bbox_off[1])
            if area > 0.0:
                courtyard_area += area
        self.target_density = courtyard_area / (width * height)

        # Nets: flattened pad arrays with a slice per multi-pad net.
        net_pads: dict[str, list[tuple[int, float, float]]] = {}
        for index, cell in enumerate(cells):
            for net, dx, dy in cell.pads:
                net_pads.setdefault(net, []).append((index, dx, dy))
        self.pad_cell = np.array(
            [index for pads in net_pads.values() for index, _, _ in pads], dtype=int
        )
        self.pad_dx = np.array([dx for pads in net_pads.values() for _, dx, _ in pads], dtype=float)
        self.pad_dy = np.array([dy for pads in net_pads.values() for _, _, dy in pads], dtype=float)
        self.net_slices: list[tuple[int, int]] = []
        # One weight per entry of ``net_slices``, in the same insertion order.
        # Missing nets and a ``None`` mapping weigh 1.0.
        self.net_weights: list[float] = []
        offset = 0
        for net, pads in net_pads.items():
            count = len(pads)
            if count >= 2:
                self.net_slices.append((offset, offset + count))
                self.net_weights.append(1.0 if net_weights is None else net_weights.get(net, 1.0))
            offset += count

        # Decap proximity pairs: the capacitor pad follows the capacitor's
        # anchor, the IC pad is fixed.  Pair identification is shared with
        # ``objective.decap_pairs`` so there is one definition of which pads
        # the metric measures.
        index_by_ref = {cell.reference: index for index, cell in enumerate(cells)}
        pairs = [pair for pair in decap_pairs_found if pair.cap_reference in index_by_ref]
        self.decap_cap_index = np.array(
            [index_by_ref[pair.cap_reference] for pair in pairs], dtype=int
        )
        self.decap_off_x = np.array([pair.cap_offset_x for pair in pairs], dtype=float)
        self.decap_off_y = np.array([pair.cap_offset_y for pair in pairs], dtype=float)
        self.decap_ic_x = np.array([pair.ic_x for pair in pairs], dtype=float)
        self.decap_ic_y = np.array([pair.ic_y for pair in pairs], dtype=float)
        self.decap0: float | None = None

        # Precomputed Poisson eigenvalues for the Neumann Laplacian.
        ky = np.arange(self.ny)
        kx = np.arange(self.nx)
        self.laplace = (2.0 * np.cos(np.pi * ky / self.ny) - 2.0)[:, None] / (
            self.bin_h * self.bin_h
        ) + (2.0 * np.cos(np.pi * kx / self.nx) - 2.0)[None, :] / (self.bin_w * self.bin_w)
        # The k = l = 0 mode is the null space of the Neumann Laplacian; the
        # corresponding potential mode is pinned to zero below, so any
        # non-zero placeholder avoids dividing by zero.
        self.laplace[0, 0] = -1.0

        self.lo = np.array(
            [
                [
                    bounds["min_x"] - (c.bbox_off[0] if c.bbox_off else 0.0),
                    bounds["min_y"] - (c.bbox_off[1] if c.bbox_off else 0.0),
                ]
                for c in cells
            ],
            dtype=float,
        )
        self.hi = np.array(
            [
                [
                    bounds["max_x"] - (c.bbox_off[2] if c.bbox_off else 0.0),
                    bounds["max_y"] - (c.bbox_off[3] if c.bbox_off else 0.0),
                ]
                for c in cells
            ],
            dtype=float,
        )

    def project(self, pos: np.ndarray) -> np.ndarray:
        """Clamp movable anchors so their courtyards stay inside the board."""
        projected = pos.copy()
        projected[self.movable_mask] = np.clip(
            projected[self.movable_mask], self.lo[self.movable_mask], self.hi[self.movable_mask]
        )
        return projected

    def wirelength(self, pos: np.ndarray) -> tuple[float, np.ndarray]:
        """Weighted log-sum-exp wirelength and its gradient with respect to anchors."""
        gamma = LSE_GAMMA_MM
        grad = np.zeros_like(pos)
        total = 0.0
        for (start, stop), net_weight in zip(self.net_slices, self.net_weights):
            cells = self.pad_cell[start:stop]
            xs = pos[cells, 0] + self.pad_dx[start:stop]
            ys = pos[cells, 1] + self.pad_dy[start:stop]

            wx_pos = np.exp((xs - xs.max()) / gamma)
            wx_neg = np.exp((-xs - (-xs).max()) / gamma)
            wy_pos = np.exp((ys - ys.max()) / gamma)
            wy_neg = np.exp((-ys - (-ys).max()) / gamma)
            total += net_weight * (
                gamma
                * (
                    math.log(wx_pos.sum())
                    + math.log(wx_neg.sum())
                    + math.log(wy_pos.sum())
                    + math.log(wy_neg.sum())
                )
                + float(xs.max() + (-xs).max() + ys.max() + (-ys).max())
            )

            gx = net_weight * (wx_pos / wx_pos.sum() - wx_neg / wx_neg.sum())
            gy = net_weight * (wy_pos / wy_pos.sum() - wy_neg / wy_neg.sum())
            np.add.at(grad[:, 0], cells, gx)
            np.add.at(grad[:, 1], cells, gy)
        grad[~self.movable_mask] = 0.0
        return total, grad

    def decap(self, pos: np.ndarray) -> tuple[float | None, np.ndarray]:
        """Mean decap-to-nearest-IC-power-pad distance and its gradient.

        Matches :func:`kcaa.placement.objective.decap_proximity_mm`: the mean
        runs over the pairs that share a supply net.  The IC pad is fixed, so
        each capacitor's gradient is the unit vector towards its paired pad.
        """
        grad = np.zeros_like(pos)
        count = len(self.decap_cap_index)
        if count == 0:
            return None, grad
        total = 0.0
        for k in range(count):
            index = self.decap_cap_index[k]
            dx = pos[index, 0] + self.decap_off_x[k] - self.decap_ic_x[k]
            dy = pos[index, 1] + self.decap_off_y[k] - self.decap_ic_y[k]
            distance = math.hypot(dx, dy)
            total += distance
            if distance > 0.0:
                grad[index, 0] += dx / distance / count
                grad[index, 1] += dy / distance / count
        grad[~self.movable_mask] = 0.0
        return total / count, grad

    def _boxes(self, pos: np.ndarray) -> list[tuple[int, float, float, float, float] | None]:
        """World-coordinate courtyard boxes ``(index, min_x, min_y, max_x, max_y)``."""
        boxes: list[tuple[int, float, float, float, float] | None] = []
        for index, cell in enumerate(self.cells):
            if cell.bbox_off is None:
                boxes.append(None)
                continue
            min_x = pos[index, 0] + cell.bbox_off[0]
            min_y = pos[index, 1] + cell.bbox_off[1]
            max_x = pos[index, 0] + cell.bbox_off[2]
            max_y = pos[index, 1] + cell.bbox_off[3]
            if max_x <= min_x or max_y <= min_y:
                boxes.append(None)
                continue
            boxes.append((index, min_x, min_y, max_x, max_y))
        return boxes

    def occupancy(self, pos: np.ndarray) -> np.ndarray:
        """Covered courtyard area in mm² per bin at *pos*.

        Delegates every box overlap to
        :func:`kcaa.placement.objective.accumulate_courtyard_area` -- the one
        implementation shared with the 5 mm reporting grid.
        """
        return self._occupancy(self._boxes(pos))

    def _occupancy(self, boxes: list[tuple[int, float, float, float, float] | None]) -> np.ndarray:
        occupancy = np.zeros((self.ny, self.nx), dtype=float)
        for box in boxes:
            if box is None:
                continue
            _, min_x, min_y, max_x, max_y = box
            accumulate_courtyard_area(
                occupancy,
                (min_x, min_y, max_x, max_y),
                self.bounds["min_x"],
                self.bounds["min_y"],
                self.bin_w,
                self.bin_h,
            )
        return occupancy

    def density(self, pos: np.ndarray, *, with_gradient: bool) -> tuple[float, np.ndarray]:
        """Electrostatic density energy and its gradient with respect to anchors."""
        boxes = self._boxes(pos)
        rho = self._occupancy(boxes) / self.bin_area
        charge = rho - self.target_density
        charge -= charge.mean()

        # Solve -L phi = charge (positive-definite Neumann Laplacian), so
        # phi = G charge with G positive semidefinite and U >= 0.
        phi_hat = dctn(charge, type=2, norm="ortho") / (-self.laplace)
        phi_hat[0, 0] = 0.0
        phi = idctn(phi_hat, type=2, norm="ortho")
        energy = 0.5 * self.bin_area * float(np.sum(charge * phi))

        grad = np.zeros_like(pos)
        if with_gradient:
            for box in boxes:
                if box is None:
                    continue
                index, min_x, min_y, max_x, max_y = box
                cx = 0.5 * (min_x + max_x)
                cy = 0.5 * (min_y + max_y)
                height = max_y - min_y
                width = max_x - min_x
                # Uniform unit areal mass over the box: dU/dx is the edge
                # potential integral (phi_r - phi_l) * h over the box area
                # w * h, i.e. (phi_r - phi_l) * h.  (With unit *total* mass
                # per footprint the box area would cancel and the old /w form
                # would be correct; area-mass calibration keeps the explicit
                # factor, otherwise the gradient would not match the energy.)
                grad[index, 0] = (
                    self._sample(phi, max_x, cy) - self._sample(phi, min_x, cy)
                ) * height
                grad[index, 1] = (
                    self._sample(phi, cx, max_y) - self._sample(phi, cx, min_y)
                ) * width
            grad[~self.movable_mask] = 0.0
        return energy, grad

    def _sample(self, field: np.ndarray, x: float, y: float) -> float:
        """Bilinearly sample the bin-centred field; values outside the board are zero."""
        fx = (x - self.bounds["min_x"]) / self.bin_w - 0.5
        fy = (y - self.bounds["min_y"]) / self.bin_h - 0.5
        if fx < 0.0 or fy < 0.0 or fx > self.nx - 1 or fy > self.ny - 1:
            clamped_x = min(max(fx, 0.0), self.nx - 1)
            clamped_y = min(max(fy, 0.0), self.ny - 1)
            fx, fy = clamped_x, clamped_y
        i0 = int(math.floor(fx))
        j0 = int(math.floor(fy))
        i1 = min(i0 + 1, self.nx - 1)
        j1 = min(j0 + 1, self.ny - 1)
        tx = fx - i0
        ty = fy - j0
        top = field[j0, i0] * (1.0 - tx) + field[j0, i1] * tx
        bottom = field[j1, i0] * (1.0 - tx) + field[j1, i1] * tx
        return float(top * (1.0 - ty) + bottom * ty)
