"""Stage B global routing: subnet decomposition and negotiated assignment.

This module is read-only.  It splits each selected net into two-pin
subnets (a capacity-aware rectilinear Steiner tree over pad centres, with
a Kruskal MST floor) and assigns each subnet a coarse guide through the
Stage-A region graph.  It emits no copper and writes no file.

Negotiated congestion
---------------------

Subnets are routed one at a time in a canonical order.  For a same-layer
region edge ``e`` with capacity ``c(e)`` and integer usage ``u(e)``::

    overflow_self(e) = max(0.0, u(e) + 1 - c(e))
    p(e)             = 1.0 + pres_fac * overflow_self(e)
    base(e)          = pitch_mm
    cost(e)          = (base(e) + history[e]) * p(e)

The ``+ 1`` charges the subnet currently being routed for the share it is
about to add, so it sees the congestion it creates rather than only the
congestion already committed.  A layer transition (a via) substitutes for
a region step: its base is ``via_penalty_mm`` and it is multiplied by the
present factor at that node, derived from the capacity edges incident to
the node (sum of their usage and capacity).  History is added inside the
present multiplier, never outside it.

``pres_fac`` is a schedule, not a constant.  For iteration index ``i``
(starting at 0)::

    pres_fac(i) = min(pres_fac_cap, pres_fac_init * pres_fac_mult ** i)

The loop stops when the sum of over-subscription over all capacity edges
is zero, when ``stagnation_patience`` consecutive iterations fail to
strictly reduce the total overflow, or when ``max_iterations`` full
iterations have run; ``stopped_reason`` reports which condition fired.
After every full iteration (every subnet ripped up and rerouted once),
history is updated
for every capacity-bearing edge::

    history[e] += history_growth * pitch_mm * max(0.0, usage[e] - capacity[e])

``history`` never decreases, is never reset, and is never decayed.  An
edge whose capacity is zero is removed from the search graph entirely: a
fully blocked boundary cannot carry a track, at any price.

Determinism
-----------

The input order of the ``nets`` argument and the order pads appear in the
file must not affect the result.  Instead of trying to make PathFinder
order-insensitive, subnets are canonicalized before the first iteration:
pads are sorted by ``(ref, pad_name)`` (then centre as a duplicate-key
tie-break), the decomposition is built over points sorted by that same
``order_key``, and subnets are sorted by
``(net, min(endpoint_key), max(endpoint_key))``.  Steiner points are
synthetic pads tagged with ``synthetic`` (a real pad named ``#steiner``
stays a real pad), and their ``name`` encodes the centre exactly, so they
slot into the same total order without a second keying scheme.  Each
synthetic branch is a *single-layer* object: :func:`_branch_layer` picks
one copper layer (minimum summed pairwise corridor cost, ties by sorted
layer name) so every incident leg meets there without a via, and dict
insertion order never reaches ``order_key``.  The exact Hanan-grid search
breaks ties by ``(cost, number of Steiner points, sorted centres)``; the
grid-Prim heuristic breaks heap ties by ``(weight, node, parent)`` and
processes grid coordinates in sorted order.  Dijkstra's heap entries are
``(cost, layer_index, col, row)``, so equal-cost paths resolve by the
fixed node key rather than by insertion order.  Neighbour expansion is
fixed: ``+col``, ``-col``, ``+row``, ``-row``, then layer transitions in
board layer-table order.

Stage C support
---------------

:func:`guide_to_waypoints` translates a Stage-B guide into the router's
soft-waypoint / via anchor chain.  :func:`assign_subnets` accepts a
supplied congestion map, carried edge history, per-region present-cost
penalties and a subnet filter; the batch layer uses those to re-assign one
subnet after a corridor violation without resetting the accumulated
history.

A synthetic Steiner endpoint is emitted with its explicit board coordinate
under ``xy``.  Stage C turns that into :class:`kcaa.router.router.RouteRequest`
virtual endpoint fields (``start_xy``/``end_xy`` plus the guide's layer), so
the PNS engine routes to/from the branch coordinate as a real copper
junction instead of looking up a pad that does not exist.  Because the
branch itself is single-layer, every leg lands on that layer and the
written copper meets there; a leg from a real pad on another layer may
still take a via en route.  Real-pad endpoints keep the historical
``{ref, pad}`` payload and pad lookup.

Via legality (coarse, not DRC)
------------------------------

A layer transition at a region centre is allowed only if that centre is at
least ``clearance_mm + via_diameter_mm / 2`` from every obstacle on every
layer the via spans.  It reuses Stage A's clearance-buffered obstacle union
(:func:`kcaa.router.congestion.blocked_area`), so the two stages agree on
what "blocked" means.  This is deliberately **not** the real via DRC
check: :mod:`kcaa.router.via_check` resolves net classes and project rules
and belongs to Stage C.  Stage B only needs a conservative geometric gate
for the guide.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import heapq
import math
from typing import Any

from shapely.geometry import Point, box

from kcaa.router.congestion import (
    DEFAULT_PITCH_MM,
    _positive_float,
    blocked_area,
    build_congestion_map,
)
from kcaa.router.router import _get_pad_name, _pad_layers, _pad_node_center
from kcaa.router.world_model import _footprint_ref, _get_net, build_world_model
from kcaa.utils.cancellation import CancelToken, check_cancel
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str

DEFAULT_VIA_DIAMETER_MM = 0.6
DEFAULT_VIA_PENALTY_MM = 2.0
DEFAULT_HISTORY_GROWTH = 0.5
DEFAULT_MAX_ITERATIONS = 10
DEFAULT_STAGNATION_PATIENCE = 4
DEFAULT_PRES_FAC_INIT = 1.0
DEFAULT_PRES_FAC_MULT = 1.3
DEFAULT_PRES_FAC_CAP = 100.0


@dataclass(frozen=True)
class _Pad:
    """A net-connected pad, or a synthetic Steiner branch point."""

    ref: str
    name: str
    center: tuple[float, float]
    layers: tuple[str, ...]
    net: str
    synthetic: bool = False

    @property
    def endpoint_key(self) -> tuple[str, str]:
        return self.ref, self.name

    @property
    def order_key(self) -> tuple[Any, ...]:
        """Total ordering, including a duplicate-name centre tie-break."""
        return (self.ref, self.name, self.center, self.layers, self.synthetic)


@dataclass(frozen=True)
class _Subnet:
    """One two-pin MST edge."""

    net: str
    a: _Pad
    b: _Pad

    @property
    def order_key(self) -> tuple[Any, ...]:
        return (self.net, self.a.order_key, self.b.order_key)


@dataclass(frozen=True)
class _Path:
    """A committed guide: region nodes, capacity edges used, total cost."""

    nodes: tuple[tuple[int, int, int], ...]
    edges: tuple[tuple[int, tuple[int, int], tuple[int, int]], ...]
    cost: float


class _SearchGraph:
    """3-D region graph plus mutable usage and history."""

    def __init__(
        self,
        map_payload: dict[str, Any],
        model: Any,
        *,
        clearance_mm: float,
        via_diameter_mm: float,
        pitch_mm: float,
        history_growth: float,
        region_penalty: dict[tuple[str, int, int], float] | None = None,
    ) -> None:
        self.layer_names: tuple[str, ...] = tuple(map_payload["layers"])
        self.layer_index = {name: index for index, name in enumerate(self.layer_names)}
        self.pitch_mm = pitch_mm
        # Pad-copper shapes indexed by ``(ref, name)`` so Stage B can give a
        # pad access to every region cell its own copper overlaps when the
        # centre cell is isolated by the pad's own clearance-buffered body.
        self.pad_shapes: dict[tuple[str, str], list[tuple[frozenset[str], Any]]] = {}
        for obstacle in getattr(model, "obstacles", ()):
            if getattr(obstacle, "kind", None) != "pad":
                continue
            ref = getattr(obstacle, "ref", None)
            name = getattr(obstacle, "name", None)
            if ref is None or name is None:
                continue
            self.pad_shapes.setdefault((str(ref), str(name)), []).append(
                (frozenset(obstacle.layers), obstacle.shape)
            )
        self._pad_node_cache: dict[tuple[Any, ...], tuple[tuple[int, int, int], ...]] = {}
        self.history_growth = history_growth
        self.pres_fac = 1.0
        self.region_penalty: dict[tuple[int, int, int], float] = {}
        for (layer, col, row), value in (region_penalty or {}).items():
            layer_index = self.layer_index.get(str(layer))
            if layer_index is None:
                continue
            self.region_penalty[(layer_index, int(col), int(row))] = max(0.0, float(value))

        self.nodes: set[tuple[int, int, int]] = set()
        self.capacity: dict[tuple[int, tuple[int, int], tuple[int, int]], float] = {}
        self.usage: dict[tuple[int, tuple[int, int], tuple[int, int]], int] = {}
        self.history: dict[tuple[int, tuple[int, int], tuple[int, int]], float] = {}
        # Optional region-occupancy negotiation: different nets must not
        # share a cell on the same layer so the dense guide anchor chain
        # stays physically executable in sequential Stage C.  Same-net
        # subnets may share cells (copper is same-net).
        self.avoid_region_conflicts = False
        self.region_net_usage: dict[tuple[int, int, int], dict[str, int]] = {}
        self.region_interior_usage: dict[tuple[int, int, int], dict[str, int]] = {}
        self.region_history: dict[tuple[int, int, int], float] = {}

        for layer_index, layer in enumerate(self.layer_names):
            layer_payload = map_payload["layers"][layer]
            for region in layer_payload["regions"]:
                self.nodes.add((layer_index, region["col"], region["row"]))
            for edge in layer_payload["edges"]:
                if edge["capacity"] <= 0.0:
                    continue
                a = tuple(edge["a"])
                b = tuple(edge["b"])
                if b < a:
                    a, b = b, a
                edge_id = (layer_index, a, b)
                self.capacity[edge_id] = edge["capacity"]
                self.usage[edge_id] = 0
                self.history[edge_id] = 0.0

        self.node_edges: dict[
            tuple[int, int, int], list[tuple[int, tuple[int, int], tuple[int, int]]]
        ] = {node: [] for node in self.nodes}
        for edge_id in self.capacity:
            layer_index, a, b = edge_id
            self.node_edges[(layer_index, a[0], a[1])].append(edge_id)
            self.node_edges[(layer_index, b[0], b[1])].append(edge_id)

        origin_x, origin_y = map_payload["origin"]
        blocked = {layer: blocked_area(model, layer, clearance_mm) for layer in self.layer_names}
        via_radius = via_diameter_mm / 2.0
        cells = {(col, row) for _layer, col, row in self.nodes}
        self.via_targets: dict[tuple[int, int], dict[int, tuple[int, ...]]] = {}
        for col, row in sorted(cells):
            point = Point(
                origin_x + (col + 0.5) * pitch_mm,
                origin_y + (row + 0.5) * pitch_mm,
            )
            legal: list[bool] = []
            for layer in self.layer_names:
                shape = blocked[layer]
                legal.append(shape.is_empty or shape.distance(point) >= via_radius)
            targets: dict[int, list[int]] = {}
            count = len(self.layer_names)
            for lower in range(count):
                for upper in range(lower + 1, count):
                    if all(legal[lower : upper + 1]):
                        targets.setdefault(lower, []).append(upper)
                        targets.setdefault(upper, []).append(lower)
            self.via_targets[(col, row)] = {
                layer: tuple(sorted(peers)) for layer, peers in targets.items()
            }

    def edge_id(
        self, layer_index: int, a: tuple[int, int], b: tuple[int, int]
    ) -> tuple[int, tuple[int, int], tuple[int, int]]:
        if b < a:
            a, b = b, a
        return (layer_index, a, b)

    def _edge_penalty(self, edge_id: tuple[int, tuple[int, int], tuple[int, int]]) -> float:
        layer_index, a, b = edge_id
        return max(
            self.region_penalty.get((layer_index, a[0], a[1]), 0.0),
            self.region_penalty.get((layer_index, b[0], b[1]), 0.0),
        )

    def move_cost(self, edge_id: tuple[int, tuple[int, int], tuple[int, int]]) -> float:
        capacity = self.capacity[edge_id]
        overflow_self = max(0.0, self.usage[edge_id] + 1 - capacity)
        present = (1.0 + self.pres_fac * overflow_self) * (1.0 + self._edge_penalty(edge_id))
        return (self.pitch_mm + self.history[edge_id]) * present

    def add_region_usage(self, nodes: tuple[tuple[int, int, int], ...], net: str) -> None:
        """Record a guide path's cells; endpoints do not create conflicts by themselves.

        Terminal nodes still block *other* nets from traversing the same cell,
        but they are not counted as convergence conflicts when both nets only
        have an endpoint there (different-net pads may share a region cell).
        """
        if not self.avoid_region_conflicts:
            return
        for node in nodes:
            owners = self.region_net_usage.setdefault(node, {})
            owners[net] = owners.get(net, 0) + 1
        for node in nodes[1:-1]:
            owners = self.region_interior_usage.setdefault(node, {})
            owners[net] = owners.get(net, 0) + 1

    def remove_region_usage(self, nodes: tuple[tuple[int, int, int], ...], net: str) -> None:
        if not self.avoid_region_conflicts:
            return
        for node in nodes:
            owners = self.region_net_usage.get(node)
            if owners is None:
                continue
            count = owners.get(net, 0) - 1
            if count <= 0:
                owners.pop(net, None)
            else:
                owners[net] = count
            if not owners:
                self.region_net_usage.pop(node, None)
        for node in nodes[1:-1]:
            owners = self.region_interior_usage.get(node)
            if owners is None:
                continue
            count = owners.get(net, 0) - 1
            if count <= 0:
                owners.pop(net, None)
            else:
                owners[net] = count
            if not owners:
                self.region_interior_usage.pop(node, None)

    def region_conflict_terms(
        self, node: tuple[int, int, int], net: str | None
    ) -> tuple[float, float]:
        """Multiplier and additive step cost for entering ``node`` on ``net``.

        A cell occupied by a different net is strongly penalised while its
        present factor is active; the accumulated region history keeps it
        expensive after the schedule caps out.  Same-net occupancy is free.
        """
        if not self.avoid_region_conflicts or net is None:
            return 1.0, 0.0
        owners = self.region_net_usage.get(node)
        if not owners:
            return 1.0, 0.0
        others = len(owners) - (1 if net in owners else 0)
        if others <= 0:
            return 1.0, 0.0
        factor = 1.0 + 10.0 * self.pres_fac * others
        extra = self.region_history.get(node, 0.0) * self.pitch_mm * others
        return factor, extra

    def region_conflict_count(self) -> int:
        return sum(
            1
            for node, owners in self.region_net_usage.items()
            if len(owners) > 1 and self.region_interior_usage.get(node)
        )

    def bump_region_history(self) -> None:
        if not self.avoid_region_conflicts:
            return
        for node, owners in self.region_net_usage.items():
            if len(owners) <= 1 or not self.region_interior_usage.get(node):
                continue
            overflow = len(owners) - 1
            self.region_history[node] = (
                self.region_history.get(node, 0.0) + self.history_growth * self.pitch_mm * overflow
            )

    def node_present(self, node: tuple[int, int, int]) -> float:
        """Present-sharing factor at a node, from its incident capacity edges.

        A via substitutes for a region step at this node, so it uses the
        node's aggregate over-subscription rather than a flat penalty.
        """
        edges = self.node_edges.get(node, ())
        if not edges:
            return 1.0
        usage = sum(self.usage[edge_id] for edge_id in edges)
        capacity = sum(self.capacity[edge_id] for edge_id in edges)
        overflow = max(0.0, usage - capacity)
        return (1.0 + self.pres_fac * overflow) * (1.0 + self.region_penalty.get(node, 0.0))

    def total_overflow(self) -> float:
        return sum(
            (
                max(0.0, self.usage[edge_id] - capacity)
                for edge_id, capacity in self.capacity.items()
            ),
            0.0,
        )

    def bump_history(self) -> None:
        for edge_id, capacity in self.capacity.items():
            overflow = max(0.0, self.usage[edge_id] - capacity)
            if overflow > 0.0:
                self.history[edge_id] += self.history_growth * self.pitch_mm * overflow


def _non_negative_float(value: Any, name: str) -> float:
    """Validate a finite, non-boolean, non-negative scalar."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a non-negative finite number, got {value!r}")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a non-negative finite number, got {value!r}")
    return result


def _positive_int(value: Any, name: str) -> int:
    """Validate a positive, non-boolean integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _non_negative_int(value: Any, name: str) -> int:
    """Validate a non-negative, non-boolean integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _pitch_mm(value: Any, name: str = "pitch_mm") -> float:
    """Validate the issue's 0.5--1.0 mm region pitch."""
    result = _positive_float(value, name)
    if not 0.5 <= result <= 1.0:
        raise ValueError(f"{name} must be between 0.5 and 1.0 mm, got {result!r}")
    return result


class PadResolutionError(ValueError):
    """Structured board-pad ambiguity/conflict detected before planning."""

    def __init__(self, reason: str, message: str, details: dict[str, Any]) -> None:
        self.reason = reason
        self.details = dict(details)
        super().__init__(message)


def _collect_pads(data: list[Any], layer_index: dict[str, int]) -> list[_Pad]:
    """Collect one deterministic pad per logical pin from the footprints.

    Deduplication is scoped to one footprint node and only consumes a
    net-connected, correctly positioned, copper-bearing pad.  Empty/blank
    net names are netless (``_get_net`` returns ``None``) and never enter
    collection.  Footprints
    that declare several pads with the same number (mounting-hole thermal
    pads, connector shield pads, edge-connector fingers) therefore collapse
    one logical ``(footprint, pad_name)`` pin to the first valid same-net
    pad *instance*: a netless or malformed first pad never shadows a later
    connected pad, and center/layers come from that exact instance.

    Same-number pads in one footprint assigned to different nets are
    ambiguous for the ``(ref, pad)`` endpoint contract and raise
    :class:`PadResolutionError` instead of silently dropping a net.
    Reference tracking includes every footprint carrying a non-empty
    reference (including padless footprints): a duplicate group is an
    error when any member has a net-connected pad, while all-netless
    duplicate groups remain allowed.  Missing/empty references are
    errors when a footprint has net-connected pads.
    """
    footprints: list[tuple[int, list[Any], str | None, list[Any], bool]] = []
    for board_index, item in enumerate(data):
        if not (isinstance(item, list) and item and sym_str(item[0]) == "footprint"):
            continue
        pad_nodes = [sub for sub in item if isinstance(sub, list) and sub and str(sub[0]) == "pad"]
        ref = _footprint_ref(item)
        has_net_pad = any(_get_net(sub) is not None for sub in pad_nodes)
        footprints.append((board_index, item, ref, pad_nodes, has_net_pad))

    ref_occurrences: dict[str, list[int]] = {}
    for board_index, _item, ref, _pad_nodes, _has_net_pad in footprints:
        if isinstance(ref, str) and ref.strip():
            ref_occurrences.setdefault(ref, []).append(board_index)

    reference_errors: list[dict[str, Any]] = []
    for board_index, _item, ref, _pad_nodes, has_net_pad in footprints:
        if not has_net_pad:
            continue
        if ref is None or not isinstance(ref, str) or not ref.strip():
            code = "missing_reference" if ref is None else "empty_reference"
            reference_errors.append(
                {
                    "code": code,
                    "footprint_index": board_index,
                    "reference": "" if ref is None else ref,
                    "message": (
                        f"footprint at board index {board_index} with net-connected pads "
                        f"has a {code.replace('_', ' ')}; endpoint identity requires a "
                        "non-empty unique reference"
                    ),
                }
            )
    for ref in sorted(ref_occurrences):
        indices = ref_occurrences[ref]
        if len(indices) <= 1:
            continue
        if not any(
            has_net_pad
            for board_index, _item, _ref, _pad_nodes, has_net_pad in footprints
            if board_index in indices
        ):
            continue
        reference_errors.append(
            {
                "code": "duplicate_reference",
                "reference": ref,
                "footprint_indices": list(indices),
                "message": (
                    f"duplicate footprint reference {ref!r} appears in {len(indices)} "
                    f"footprints (indices {indices}); references must be unique for "
                    "deterministic pad resolution"
                ),
            }
        )
    if reference_errors:
        message = "; ".join(str(error["message"]) for error in reference_errors)
        raise PadResolutionError(
            "ambiguous_footprint_reference",
            f"ambiguous footprint reference: {message}",
            {
                "footprint_reference_errors": reference_errors,
                "footprint_reference_error_count": len(reference_errors),
            },
        )

    pads: list[_Pad] = []
    conflicts: list[dict[str, Any]] = []
    for _board_index, item, ref, pad_nodes, has_net_pad in footprints:
        if not has_net_pad or not isinstance(ref, str):
            continue
        by_name: dict[str, list[list[Any]]] = {}
        for sub in pad_nodes:
            if _get_net(sub) is None:
                continue
            by_name.setdefault(_get_pad_name(sub), []).append(sub)
        for name in sorted(by_name):
            candidates = by_name[name]
            nets = sorted({str(_get_net(sub)) for sub in candidates})
            if len(nets) > 1:
                conflicts.append({"ref": ref, "pad": name, "nets": nets})
                continue
            for sub in candidates:
                center = _pad_node_center(item, sub)
                if center is None:
                    continue
                layers = tuple(
                    sorted(
                        {layer for layer in _pad_layers(sub) if layer in layer_index},
                        key=lambda layer: layer_index[layer],
                    )
                )
                if not layers:
                    continue
                pads.append(
                    _Pad(
                        ref=ref,
                        name=name,
                        center=center,
                        layers=layers,
                        net=nets[0],
                    )
                )
                break

    if conflicts:
        conflicts.sort(key=lambda conflict: (conflict["ref"], conflict["pad"]))
        message = "; ".join(
            f"footprint {conflict['ref']} pad {conflict['pad']} has multiple nets "
            f"({', '.join(conflict['nets'])})"
            for conflict in conflicts
        )
        raise PadResolutionError(
            "conflicting_duplicate_pad_numbers",
            "conflicting duplicate pad numbers: "
            f"{message}; same-number pads with different nets are not supported",
            {"conflicts": conflicts, "conflict_count": len(conflicts)},
        )

    pads.sort(key=lambda pad: pad.order_key)
    return pads


def _corridor_tables(
    congestion_map: dict[str, Any],
) -> tuple[
    float,
    float,
    float,
    dict[str, dict[tuple[tuple[int, int], tuple[int, int]], float]],
]:
    """Pitch, origin and per-layer capacity lookup for a Stage-A payload."""
    pitch_mm = float(congestion_map["pitch_mm"])
    origin_x, origin_y = congestion_map["origin"]
    edges_by_layer: dict[str, dict[tuple[tuple[int, int], tuple[int, int]], float]] = {}
    for layer, payload in congestion_map["layers"].items():
        edges: dict[tuple[tuple[int, int], tuple[int, int]], float] = {}
        for edge in payload["edges"]:
            capacity = float(edge["capacity"])
            if capacity <= 0.0:
                continue
            a = tuple(edge["a"])
            b = tuple(edge["b"])
            if b < a:
                a, b = b, a
            edges[(a, b)] = capacity
        edges_by_layer[layer] = edges
    return pitch_mm, origin_x, origin_y, edges_by_layer


def _l_path_cost(
    pad_a: _Pad,
    pad_b: _Pad,
    layer: str,
    pitch_mm: float,
    origin_x: float,
    origin_y: float,
    edges_by_layer: dict[str, dict[tuple[tuple[int, int], tuple[int, int]], float]],
) -> float:
    """Cheapest of the two L-shaped rectilinear corridors on one layer."""
    edges = edges_by_layer.get(layer)
    if edges is None:
        return abs(pad_a.center[0] - pad_b.center[0]) + abs(pad_a.center[1] - pad_b.center[1])

    def step_cost(a: tuple[int, int], b: tuple[int, int]) -> float:
        key = (a, b) if a < b else (b, a)
        capacity = edges.get(key)
        if capacity is None:
            return pitch_mm * 1_000_000.0
        return pitch_mm * (1.0 + 1.0 / capacity)

    col_a = math.floor((pad_a.center[0] - origin_x) / pitch_mm)
    row_a = math.floor((pad_a.center[1] - origin_y) / pitch_mm)
    col_b = math.floor((pad_b.center[0] - origin_x) / pitch_mm)
    row_b = math.floor((pad_b.center[1] - origin_y) / pitch_mm)

    def l_path(horizontal_first: bool) -> float:
        total = 0.0
        col, row = col_a, row_a
        if horizontal_first:
            while col != col_b:
                next_col = col + (1 if col_b > col else -1)
                total += step_cost((col, row), (next_col, row))
                col = next_col
            while row != row_b:
                next_row = row + (1 if row_b > row else -1)
                total += step_cost((col, row), (col, next_row))
                row = next_row
        else:
            while row != row_b:
                next_row = row + (1 if row_b > row else -1)
                total += step_cost((col, row), (col, next_row))
                row = next_row
            while col != col_b:
                next_col = col + (1 if col_b > col else -1)
                total += step_cost((col, row), (next_col, row))
                col = next_col
        return total

    return min(l_path(True), l_path(False))


def _corridor_cost(congestion_map: dict[str, Any]) -> Callable[[_Pad, _Pad], float]:
    """Build the capacity-aware rectilinear corridor cost for Steiner edges.

    The Stage-A payload has no usage yet, so the static congestion signal is
    capacity: a step costs ``pitch * (1 + 1/capacity)``; a missing or
    zero-capacity boundary is prohibitively expensive.  The cheapest of the
    two L-shaped rectilinear corridors is used over every pad layer that is
    present in the map (shared layers first; otherwise all layers of either
    pad), so a multi-layer/THT candidate is not judged by one layer only.

    An edge incident to a synthetic Steiner point is evaluated on that
    point's single branch layer: the synthetic pad carries exactly one
    layer (see :func:`_branch_layer`), so the cost and the routed guide
    agree on where the junction sits.
    """
    pitch_mm, origin_x, origin_y, edges_by_layer = _corridor_tables(congestion_map)

    def corridor_cost(pad_a: _Pad, pad_b: _Pad) -> float:
        forced = sorted(
            {
                layer
                for pad in (pad_a, pad_b)
                if pad.synthetic
                for layer in pad.layers
                if layer in edges_by_layer
            }
        )
        if forced:
            candidates = forced
        else:
            shared = [
                layer for layer in pad_a.layers if layer in pad_b.layers and layer in edges_by_layer
            ]
            candidates = shared or [
                layer for layer in edges_by_layer if layer in pad_a.layers or layer in pad_b.layers
            ]
        if not candidates:
            return abs(pad_a.center[0] - pad_b.center[0]) + abs(pad_a.center[1] - pad_b.center[1])
        return min(
            _l_path_cost(pad_a, pad_b, layer, pitch_mm, origin_x, origin_y, edges_by_layer)
            for layer in candidates
        )

    return corridor_cost


def _mst_edges(
    pads: list[_Pad],
    cost: Callable[[_Pad, _Pad], float] | None = None,
) -> list[tuple[int, int]]:
    """Kruskal MST over rectilinear pad-centre distances or corridor cost."""
    count = len(pads)
    candidates: list[tuple[float, tuple[Any, ...], tuple[Any, ...], int, int]] = []
    for left in range(count):
        for right in range(left + 1, count):
            if pads[left].endpoint_key == pads[right].endpoint_key:
                # One logical pin cannot connect to itself; duplicate pad
                # instances must never produce a degenerate self-pair edge.
                continue
            if cost is not None:
                weight = cost(pads[left], pads[right])
            else:
                dx = pads[left].center[0] - pads[right].center[0]
                dy = pads[left].center[1] - pads[right].center[1]
                weight = abs(dx) + abs(dy)
            key_left = pads[left].order_key
            key_right = pads[right].order_key
            if key_right < key_left:
                key_left, key_right = key_right, key_left
            candidates.append((weight, key_left, key_right, left, right))
    candidates.sort()

    parent = list(range(count))

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    selected: list[tuple[int, int]] = []
    for _weight, _key_left, _key_right, left, right in candidates:
        root_left = find(left)
        root_right = find(right)
        if root_left == root_right:
            continue
        parent[root_right] = root_left
        selected.append((left, right))
        if len(selected) == count - 1:
            break
    return selected


# Steiner points are internal: synthetic ``_Pad`` instances on the Hanan
# grid, identified by the explicit ``synthetic`` flag -- never by the
# ``ref`` string, because a real footprint may legitimately be named
# "#steiner".  ``_Subnet`` therefore stays two-pin and ``assign_subnets``
# and ``_pad_nodes`` keep consuming it unchanged.  The reserved ``ref`` is
# only a readable label and ``name`` encodes the centre exactly, so a
# synthetic point's ``order_key`` is unique and totally ordered against
# real pads and other synthetic points.
_STEINER_REF = "#steiner"

# Exact Hanan-grid subset enumeration is 2**(n*n - n) trees: at four pins
# at most 4*4 - 4 = 12 candidates -> 2**12 = 4096 trees; at five pins at
# most 5*5 - 5 = 20 -> 2**20 = 1_048_576, a 256x jump for at most one more
# degree-3 branch point.  The bounded grid-Prim heuristic below covers that
# degree anyway, so the exact search stops at four pins.
_STEINER_EXACT_MAX_PINS = 4

# Worst-case Hanan grid for the high-degree heuristic (m x k nodes).
# Board-scale nets fit comfortably; a pathological thousand-pad net falls
# back to the Kruskal MST instead of making Stage B quadratic in pad count.
_STEINER_GRID_MAX_CELLS = 4096


def _pair_cost(
    cost: Callable[[_Pad, _Pad], float] | None,
) -> Callable[[_Pad, _Pad], float]:
    """Return ``cost``, or the bare rectilinear distance when absent."""
    if cost is not None:
        return cost

    def manhattan(pad_a: _Pad, pad_b: _Pad) -> float:
        return abs(pad_a.center[0] - pad_b.center[0]) + abs(pad_a.center[1] - pad_b.center[1])

    return manhattan


def _branch_layer(net_pads: list[_Pad], congestion_map: dict[str, Any] | None) -> tuple[str, ...]:
    """One deterministic copper layer for every synthetic branch on a net.

    A branch point is a single-layer object: ``_pad_nodes`` then yields
    exactly one node for it, every incident leg is forced onto that layer,
    and the written copper meets there without a via.  The layer minimises
    the summed corridor cost over a Manhattan Kruskal MST's edges (the
    cheapest place for the tree), ties broken by sorted layer name so dict
    insertion order can never leak into ``_Pad.order_key``.  Real pads keep
    their own layers; a leg between a real pad on another layer and the
    branch may still use a via en route.
    """
    if congestion_map is None:
        return tuple(sorted({layer for pad in net_pads for layer in pad.layers}))[:1]
    pitch_mm, origin_x, origin_y, edges_by_layer = _corridor_tables(congestion_map)
    # A branch on a layer no pad carries would need a via on every leg.
    # Consider the pad copper layers the map knows, and only fall back to
    # every map layer when the pads share none with it.
    pad_layers = {layer for pad in net_pads for layer in pad.layers if layer in edges_by_layer}
    layers = sorted(pad_layers) or sorted(edges_by_layer)
    if not layers:
        return ()
    # Price only the p-1 Kruskal MST edges instead of every pad pair on
    # every layer: the full quadratic sweep doubles the expensive L-path
    # evaluation for no selection benefit.  The Manhattan MST is one cheap
    # arithmetic pass and is deterministic (order_key tie-break inside
    # _mst_edges).
    mst_edges = _mst_edges(net_pads, None)
    best_layer = layers[0]
    best_total = math.inf
    for layer in layers:
        total = sum(
            _l_path_cost(
                net_pads[left],
                net_pads[right],
                layer,
                pitch_mm,
                origin_x,
                origin_y,
                edges_by_layer,
            )
            for left, right in mst_edges
        )
        if total < best_total:
            best_total = total
            best_layer = layer
    return (best_layer,)


def _steiner_pad(net: str, center: tuple[float, float], layers: tuple[str, ...]) -> _Pad:
    """Synthetic ``_Pad`` for a Hanan-grid branch point."""
    x, y = center
    return _Pad(
        ref=_STEINER_REF,
        name=f"{x!r},{y!r}",
        center=(x, y),
        layers=layers,
        net=net,
        synthetic=True,
    )


def _hanan_centers(net_pads: list[_Pad]) -> list[tuple[float, float]]:
    """Every Hanan-grid intersection not already occupied by a pad."""
    xs = sorted({pad.center[0] for pad in net_pads})
    ys = sorted({pad.center[1] for pad in net_pads})
    occupied = {pad.center for pad in net_pads}
    return [(x, y) for x in xs for y in ys if (x, y) not in occupied]


def _layer_region_cells(congestion_map: dict[str, Any], layer: str) -> set[tuple[int, int]]:
    """Region cells present on one layer of the map."""
    payload = congestion_map["layers"].get(layer)
    if payload is None:
        return set()
    return {(int(region["col"]), int(region["row"])) for region in payload["regions"]}


def _cell_of(congestion_map: dict[str, Any], center: tuple[float, float]) -> tuple[int, int]:
    """Region cell containing ``center``."""
    pitch_mm = float(congestion_map["pitch_mm"])
    origin_x, origin_y = congestion_map["origin"]
    return (
        math.floor((center[0] - origin_x) / pitch_mm),
        math.floor((center[1] - origin_y) / pitch_mm),
    )


def _pair_weights(points: list[_Pad], cost: Callable[[_Pad, _Pad], float]) -> list[list[float]]:
    """Symmetric dense weight matrix over ``points``."""
    count = len(points)
    weights = [[0.0] * count for _ in range(count)]
    for left in range(count):
        for right in range(left + 1, count):
            weight = cost(points[left], points[right])
            weights[left][right] = weight
            weights[right][left] = weight
    return weights


def _kruskal_tree(weights: list[list[float]]) -> list[tuple[int, int]]:
    """Kruskal over a dense weight matrix.

    Points are supplied in ``order_key`` order, so sorting by
    ``(weight, left, right)`` is the same canonical tie-break as
    :func:`_mst_edges`.
    """
    count = len(weights)
    candidates = sorted(
        (weights[left][right], left, right)
        for left in range(count)
        for right in range(left + 1, count)
    )
    parent = list(range(count))

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    selected: list[tuple[int, int]] = []
    for _weight, left, right in candidates:
        root_left = find(left)
        root_right = find(right)
        if root_left == root_right:
            continue
        parent[root_right] = root_left
        selected.append((left, right))
        if len(selected) == count - 1:
            break
    return selected


def _degrees(count: int, edges: list[tuple[int, int]]) -> list[int]:
    """Vertex degrees of an edge list."""
    degree = [0] * count
    for left, right in edges:
        degree[left] += 1
        degree[right] += 1
    return degree


def _tree_subnets(net: str, points: list[_Pad], edges: list[tuple[int, int]]) -> list[_Subnet]:
    """Canonical two-pin subnets for a tree's edges."""
    subnets: list[_Subnet] = []
    for left, right in edges:
        first, second = points[left], points[right]
        if first.endpoint_key == second.endpoint_key:
            continue
        if second.order_key < first.order_key:
            first, second = second, first
        subnets.append(_Subnet(net=net, a=first, b=second))
    return subnets


def _exact_steiner_subnets(
    net_pads: list[_Pad],
    cost: Callable[[_Pad, _Pad], float],
    layers: tuple[str, ...],
    congestion_map: dict[str, Any] | None,
) -> list[_Subnet] | None:
    """Exact Hanan-grid Steiner tree for a small net, or ``None``.

    Hanan's theorem puts an optimal rectilinear Steiner point on the grid
    of pin x/y coordinates, so enumerating every subset of grid points and
    taking the cheapest MST over pins plus that subset is exact for the
    rectilinear objective.  Under ``cost`` it optimizes the capacity-aware
    objective instead, which is what lets a branch point move to where
    capacity is available rather than merely where geometry is shortest.

    Subsets leaving a synthetic point at degree <= 2 are rejected: such a
    point is a relay, not a branch, and would add a subnet without changing
    the tree's shape.  Mask 0 is the plain Kruskal MST and wins ties via
    the ``(cost, point count, centres)`` key, so the result is only
    returned when a Steiner topology is strictly cheaper.
    """
    net = net_pads[0].net
    if congestion_map is not None:
        # The branch is single-layer: a candidate must sit on a region of
        # the branch layer itself, not merely on some layer.
        cells = set().union(*(_layer_region_cells(congestion_map, layer) for layer in layers))
    else:
        cells = None
    synthetic: list[_Pad] = []
    for center in _hanan_centers(net_pads):
        if cells is not None and _cell_of(congestion_map, center) not in cells:
            continue
        synthetic.append(_steiner_pad(net, center, layers))
    if not synthetic:
        return None

    points = sorted([*net_pads, *synthetic], key=lambda pad: pad.order_key)
    weights = _pair_weights(points, cost)
    synthetic_indices = [index for index, pad in enumerate(points) if pad.synthetic]
    terminal_indices = [index for index, pad in enumerate(points) if not pad.synthetic]

    best_key: tuple[float, int, tuple[tuple[float, float], ...]] | None = None
    best_active: list[int] | None = None
    best_edges: list[tuple[int, int]] | None = None
    for mask in range(1 << len(synthetic_indices)):
        chosen = [index for bit, index in enumerate(synthetic_indices) if mask & (1 << bit)]
        active = sorted([*terminal_indices, *chosen])
        local_weights = [[weights[left][right] for right in active] for left in active]
        local_edges = _kruskal_tree(local_weights)
        local_degree = _degrees(len(active), local_edges)
        chosen_here = {position for position, index in enumerate(active) if index in chosen}
        if any(local_degree[position] <= 2 for position in chosen_here):
            continue
        total = sum(local_weights[left][right] for left, right in local_edges)
        centers = tuple(sorted(points[index].center for index in chosen))
        key = (total, len(chosen), centers)
        if best_key is None or key < best_key:
            best_key = key
            best_active = active
            best_edges = local_edges

    if best_key is None or best_key[1] == 0 or best_active is None or best_edges is None:
        return None
    edges = [(best_active[left], best_active[right]) for left, right in best_edges]
    return _tree_subnets(net, points, edges)


def _grid_steiner_subnets(
    net_pads: list[_Pad],
    cost: Callable[[_Pad, _Pad], float],
    layers: tuple[str, ...],
    congestion_map: dict[str, Any] | None,
) -> list[_Subnet] | None:
    """Bounded Hanan-grid Prim heuristic for a high-degree net, or ``None``.

    Prim runs on the Hanan grid graph -- one node per grid intersection,
    one edge per adjacent pair -- with corridor-cost weights.  Non-terminal
    leaves are pruned and degree-2 non-terminals are contracted, leaving a
    rectilinear Steiner tree whose branch points are Hanan intersections.
    That is ``O(m*k log(m*k))`` for an ``m x k`` grid: cheap enough for
    board-spanning power/ground nets, unlike a batched 1-Steiner pass whose
    per-round gain evaluation is quadratic in the grid size.

    The result is accepted only when its corridor cost strictly beats the
    Kruskal MST, so the heuristic can never make the decomposition more
    expensive; ties keep the MST (fewer subnets).
    """
    net = net_pads[0].net
    xs = sorted({pad.center[0] for pad in net_pads})
    ys = sorted({pad.center[1] for pad in net_pads})
    if len(xs) * len(ys) > _STEINER_GRID_MAX_CELLS:
        return None

    by_center: dict[tuple[float, float], _Pad] = {}
    for pad in net_pads:
        by_center.setdefault(pad.center, pad)

    grid: list[_Pad] = []
    for y in ys:
        for x in xs:
            pad = by_center.get((x, y))
            grid.append(pad if pad is not None else _steiner_pad(net, (x, y), layers))

    points = list(grid)
    representative = {pad.center: index for index, pad in enumerate(grid)}
    forced: list[tuple[int, int]] = []
    for pad in net_pads:
        index = representative[pad.center]
        if points[index] is pad:
            continue
        points.append(pad)
        forced.append((index, len(points) - 1))

    count = len(points)
    adjacency: list[list[tuple[float, int]]] = [[] for _ in range(count)]
    for row in range(len(ys)):
        for col in range(len(xs)):
            node = row * len(xs) + col
            neighbours = []
            if col + 1 < len(xs):
                neighbours.append(node + 1)
            if row + 1 < len(ys):
                neighbours.append(node + len(xs))
            for neighbour in neighbours:
                weight = cost(points[node], points[neighbour])
                adjacency[node].append((weight, neighbour))
                adjacency[neighbour].append((weight, node))

    terminals = [index for index, pad in enumerate(points) if not pad.synthetic]
    if not terminals:
        return None
    start = min(terminals, key=lambda index: points[index].order_key)
    in_tree = [False] * count
    tree_edges: list[tuple[int, int]] = []
    heap: list[tuple[float, int, int]] = [(0.0, start, start)]
    while heap:
        _weight, node, parent = heapq.heappop(heap)
        if in_tree[node]:
            continue
        in_tree[node] = True
        if node != parent:
            tree_edges.append((parent, node))
        for edge_weight, neighbour in adjacency[node]:
            if not in_tree[neighbour]:
                heapq.heappush(heap, (edge_weight, neighbour, node))
    tree_edges.extend(forced)

    links: dict[int, set[int]] = {index: set() for index in range(count)}
    for left, right in tree_edges:
        links[left].add(right)
        links[right].add(left)

    terminal = {index for index, pad in enumerate(points) if not pad.synthetic}
    pruned: set[int] = set()
    stack = [index for index in sorted(links) if index not in terminal and len(links[index]) <= 1]
    while stack:
        node = stack.pop()
        if node in pruned or node in terminal or len(links[node]) > 1:
            continue
        pruned.add(node)
        for neighbour in sorted(links[node]):
            links[neighbour].discard(node)
            if neighbour not in terminal and len(links[neighbour]) <= 1:
                stack.append(neighbour)
        links[node].clear()

    while True:
        target = next(
            (
                node
                for node in sorted(links)
                if node not in terminal and node not in pruned and len(links[node]) == 2
            ),
            None,
        )
        if target is None:
            break
        left, right = sorted(links[target])
        links[left].discard(target)
        links[right].discard(target)
        links[left].add(right)
        links[right].add(left)
        links[target].clear()
        pruned.add(target)

    if congestion_map is not None:
        cells = set().union(*(_layer_region_cells(congestion_map, layer) for layer in layers))
        # A leaf-pruned or contracted node keeps an empty neighbour set; it
        # is no longer part of the tree, so its cell being absent from the
        # map must not veto a valid surviving branch.
        for node, neighbours in links.items():
            if not neighbours:
                continue
            pad = points[node]
            if pad.synthetic and _cell_of(congestion_map, pad.center) not in cells:
                return None

    final_edges = sorted(
        (node, neighbour)
        for node, neighbours in links.items()
        for neighbour in neighbours
        if node < neighbour
    )
    if not final_edges:
        return None
    steiner_cost = sum(cost(points[left], points[right]) for left, right in final_edges)
    mst_cost = sum(
        cost(net_pads[left], net_pads[right]) for left, right in _mst_edges(net_pads, cost)
    )
    if steiner_cost >= mst_cost:
        return None
    return _tree_subnets(net, points, final_edges)


def _steiner_subnets(
    net_pads: list[_Pad],
    cost: Callable[[_Pad, _Pad], float] | None,
    congestion_map: dict[str, Any] | None,
) -> list[_Subnet] | None:
    """Steiner/RSMT decomposition for one net, or ``None`` for the MST."""
    bounded_cost = _pair_cost(cost)
    if len(net_pads) <= _STEINER_EXACT_MAX_PINS:
        layers = _branch_layer(net_pads, congestion_map)
        if not layers:
            return None
        return _exact_steiner_subnets(net_pads, bounded_cost, layers, congestion_map)
    # Bail before the branch-layer pass when the Hanan grid already exceeds
    # the heuristic budget: _grid_steiner_subnets would return None anyway.
    xs = {pad.center[0] for pad in net_pads}
    ys = {pad.center[1] for pad in net_pads}
    if len(xs) * len(ys) > _STEINER_GRID_MAX_CELLS:
        return None
    layers = _branch_layer(net_pads, congestion_map)
    if not layers:
        return None
    return _grid_steiner_subnets(net_pads, bounded_cost, layers, congestion_map)


def _logical_pads(pads: list[_Pad]) -> list[_Pad]:
    """Collapse duplicate logical pins deterministically (sorted order).

    Real pads are identified by ``(ref, pad_name)``; synthetic Steiner points
    each have a unique centre-encoded name and pass through untouched.
    Defensively skips pads with an empty/blank net so a netless pad can
    never enter decomposition.
    """
    unique: list[_Pad] = []
    seen: set[tuple[str, str]] = set()
    for pad in sorted(pads, key=lambda point: point.order_key):
        if not isinstance(pad.net, str) or not pad.net.strip():
            continue
        if pad.endpoint_key in seen:
            continue
        seen.add(pad.endpoint_key)
        unique.append(pad)
    return unique


def _decompose_net(
    net_pads: list[_Pad],
    cost: Callable[[_Pad, _Pad], float] | None,
    congestion_map: dict[str, Any] | None,
) -> list[_Subnet]:
    """Decompose one net, preferring Steiner and falling back to the MST."""
    logical_pads = _logical_pads(net_pads)
    if len(logical_pads) < 2:
        return []
    steiner = _steiner_subnets(logical_pads, cost, congestion_map)
    if steiner is not None:
        return steiner
    net = logical_pads[0].net
    subnets: list[_Subnet] = []
    for left, right in _mst_edges(logical_pads, cost):
        first, second = logical_pads[left], logical_pads[right]
        if first.endpoint_key == second.endpoint_key:
            continue
        if second.order_key < first.order_key:
            first, second = second, first
        subnets.append(_Subnet(net=net, a=first, b=second))
    return subnets


def _select_nets(pads: list[_Pad], nets: list[str] | tuple[str, ...] | None) -> list[str]:
    """Return the selected net names, sorted, or raise for unknown names.

    Pads with an empty/blank net are netless and are excluded from both the
    default selection and the known-net table, so an explicit blank net is
    rejected as unknown instead of selecting netless pads.
    """
    by_net: dict[str, list[_Pad]] = {}
    for pad in pads:
        if not isinstance(pad.net, str) or not pad.net.strip():
            continue
        by_net.setdefault(pad.net, []).append(pad)

    if nets is None:
        return sorted(net for net, net_pads in by_net.items() if len(net_pads) >= 2)

    if isinstance(nets, str):
        raise ValueError("nets must be a sequence of net names, not a string")
    requested: set[str] = set()
    for net in nets:
        if not isinstance(net, str):
            raise ValueError(f"nets must contain strings, got {net!r}")
        requested.add(net)
    for net in sorted(requested):
        if net not in by_net:
            raise ValueError(f"unknown net {net!r}")
    return sorted(requested)


def build_subnets(
    pads: list[_Pad],
    selected_nets: list[str],
    congestion_map: dict[str, Any] | None = None,
) -> list[_Subnet]:
    """Build canonical two-pin subnets for the selected nets.

    Multi-pin nets are decomposed with a capacity-aware rectilinear
    Steiner tree: nets of up to :data:`_STEINER_EXACT_MAX_PINS` pads use an
    exact Hanan-grid subset search, larger nets a bounded Hanan-grid Prim
    heuristic.  Steiner points are synthetic pads, so every returned subnet
    stays two-pin.  When a Steiner tree costs no less than the plain
    Kruskal MST over the pads, the MST is kept, so the decomposition never
    becomes more expensive than the old MST-only one.

    When ``congestion_map`` is supplied, both Steiner edges and the MST
    fallback are weighted by the capacity-aware rectilinear corridor cost
    instead of bare Manhattan distance.  Canonical ordering is preserved:
    pads sort by ``order_key`` (a synthetic point's ``ref`` and
    centre-encoding ``name`` give it a unique, total key), and returned
    subnets sort by ``(net, a.order_key, b.order_key)``.

    A synthetic endpoint is surfaced by :func:`assign_subnets` with an
    explicit ``xy`` coordinate; Stage C's router consumes that as a virtual
    endpoint and joins the leg copper at the branch point, while real pads
    keep the normal pad lookup.  Each synthetic branch carries exactly one
    copper layer (:func:`_branch_layer`), so the junction is a
    single-layer object and its incident legs meet without a via there.
    """
    by_net: dict[str, list[_Pad]] = {}
    for pad in pads:
        if not isinstance(pad.net, str) or not pad.net.strip():
            continue
        by_net.setdefault(pad.net, []).append(pad)
    cost = _corridor_cost(congestion_map) if congestion_map is not None else None

    subnets: list[_Subnet] = []
    for net in selected_nets:
        if not isinstance(net, str) or not net.strip():
            continue
        net_pads = _logical_pads(by_net[net])
        if len(net_pads) < 2:
            continue
        subnets.extend(_decompose_net(net_pads, cost, congestion_map))
    subnets.sort(key=lambda subnet: subnet.order_key)
    return subnets


def _node_has_exit(graph: _SearchGraph, node: tuple[int, int, int]) -> bool:
    """Whether a region node can leave through a capacity edge or legal via."""
    if graph.node_edges.get(node):
        # ``node_edges`` only stores edges with capacity > 0.
        return True
    layer_index, col, row = node
    for target_layer in graph.via_targets.get((col, row), {}).get(layer_index, ()):
        if (target_layer, col, row) in graph.nodes:
            return True
    return False


def _pad_overlap_nodes(
    pad: _Pad,
    layer: str,
    graph: _SearchGraph,
    origin_x: float,
    origin_y: float,
    pitch_mm: float,
) -> set[tuple[int, int, int]]:
    """Region nodes on ``layer`` whose cell overlaps the pad's own copper."""
    layer_index = graph.layer_index.get(layer)
    if layer_index is None:
        return set()
    shapes = [
        shape
        for layers, shape in graph.pad_shapes.get((pad.ref, pad.name), ())
        if layer in layers and shape is not None
    ]
    if not shapes:
        return set()
    center_point = Point(pad.center)
    own = [shape for shape in shapes if shape.distance(center_point) <= 1e-6]
    if not own:
        own = [min(shapes, key=lambda shape: shape.distance(center_point))]
    nodes: set[tuple[int, int, int]] = set()
    for shape in own:
        minx, miny, maxx, maxy = shape.bounds
        col_start = math.floor((minx - origin_x) / pitch_mm)
        col_end = math.floor((maxx - origin_x) / pitch_mm)
        row_start = math.floor((miny - origin_y) / pitch_mm)
        row_end = math.floor((maxy - origin_y) / pitch_mm)
        for col in range(col_start, col_end + 1):
            for row in range(row_start, row_end + 1):
                node = (layer_index, col, row)
                if node not in graph.nodes:
                    continue
                cell = box(
                    origin_x + col * pitch_mm,
                    origin_y + row * pitch_mm,
                    origin_x + (col + 1) * pitch_mm,
                    origin_y + (row + 1) * pitch_mm,
                )
                if shape.intersects(cell) and shape.intersection(cell).area > 1e-12:
                    nodes.add(node)
    return nodes


def _pad_nodes(
    pad: _Pad,
    graph: _SearchGraph,
    origin_x: float,
    origin_y: float,
    pitch_mm: float,
) -> tuple[tuple[int, int, int], ...]:
    """Region nodes on the pad's layers that can access the pad.

    Normally this is the one region cell containing the pad centre.  A
    clearance-buffered pad obstacle can cover every boundary of that cell
    (common for larger SMD pads and THT connector pads sitting on a grid
    line), leaving the cell node with no positive-capacity edge and no
    legal via site.  In that case the pad copper itself crosses into
    neighbouring cells, so every region cell overlapped by the pad's own
    copper becomes a valid access node.  Synthetic Steiner points fall back
    to the closed cell neighbourhood of their coordinate when their floor
    cell is isolated.
    """
    cached = graph._pad_node_cache.get(pad.order_key)
    if cached is not None:
        return cached
    col = math.floor((pad.center[0] - origin_x) / pitch_mm)
    row = math.floor((pad.center[1] - origin_y) / pitch_mm)
    nodes: list[tuple[int, int, int]] = []
    for layer in pad.layers:
        layer_index = graph.layer_index.get(layer)
        if layer_index is None:
            continue
        node = (layer_index, col, row)
        if node not in graph.nodes:
            continue
        if _node_has_exit(graph, node):
            nodes.append(node)
            continue
        if pad.synthetic:
            fx = (pad.center[0] - origin_x) / pitch_mm
            fy = (pad.center[1] - origin_y) / pitch_mm
            cols = {math.floor(fx)}
            rows = {math.floor(fy)}
            if abs(fx - round(fx)) <= 1e-9:
                cols.add(int(round(fx)) - 1)
            if abs(fy - round(fy)) <= 1e-9:
                rows.add(int(round(fy)) - 1)
            candidates = {
                (layer_index, cell_col, cell_row)
                for cell_col in cols
                for cell_row in rows
                if (layer_index, cell_col, cell_row) in graph.nodes
            }
        else:
            candidates = _pad_overlap_nodes(pad, layer, graph, origin_x, origin_y, pitch_mm)
        if not candidates:
            nodes.append(node)
            continue
        accessible = {candidate for candidate in candidates if _node_has_exit(graph, candidate)}
        if accessible:
            nodes.extend(sorted(accessible))
        else:
            nodes.extend(sorted(candidates))
    result = tuple(sorted(set(nodes)))
    graph._pad_node_cache[pad.order_key] = result
    return result


def _pad_is_isolated(graph: _SearchGraph, nodes: tuple[tuple[int, int, int], ...]) -> bool:
    """Whether every candidate region node for a pad is graph-isolated."""
    return bool(nodes) and not any(_node_has_exit(graph, node) for node in nodes)


def _no_path_reason(
    subnet: _Subnet,
    starts: tuple[tuple[int, int, int], ...],
    targets: frozenset[tuple[int, int, int]],
    graph: _SearchGraph,
) -> tuple[str, str]:
    """Precise Stage-B failure reason and machine-readable code."""
    if _pad_is_isolated(graph, starts):
        return (
            f"no path from {subnet.a.ref}.{subnet.a.name} to {subnet.b.ref}.{subnet.b.name}: "
            f"source pad {subnet.a.ref}.{subnet.a.name} is isolated in the region graph "
            "because surrounding copper/keepout blocks every touched region boundary and "
            "via site; clear obstacles around the pad or route manually",
            "pad_isolated",
        )
    if _pad_is_isolated(graph, targets):
        return (
            f"no path from {subnet.a.ref}.{subnet.a.name} to {subnet.b.ref}.{subnet.b.name}: "
            f"target pad {subnet.b.ref}.{subnet.b.name} is isolated in the region graph "
            "because surrounding copper/keepout blocks every touched region boundary and "
            "via site; clear obstacles around the pad or route manually",
            "pad_isolated",
        )
    return (
        f"no path from {subnet.a.ref}.{subnet.a.name} to {subnet.b.ref}.{subnet.b.name} "
        "through the region graph: positive-capacity region edges do not connect the "
        "source and target cells (blocked by copper/keepout or board outline); clear or "
        "move blocking copper/footprints or route manually",
        "no_path",
    )


def _steiner_groups(subnets: list[_Subnet]) -> list[list[int]]:
    """Group subnet indices by connected synthetic Steiner branch points."""
    parent: dict[_Pad, _Pad] = {}
    incident: dict[_Pad, list[int]] = {}

    def find(pad: _Pad) -> _Pad:
        while parent[pad] != pad:
            parent[pad] = parent[parent[pad]]
            pad = parent[pad]
        return pad

    def union(left: _Pad, right: _Pad) -> None:
        root_left = find(left)
        root_right = find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for index, subnet in enumerate(subnets):
        synthetic = [pad for pad in (subnet.a, subnet.b) if pad.synthetic]
        if not synthetic:
            continue
        for pad in synthetic:
            parent.setdefault(pad, pad)
            incident.setdefault(pad, []).append(index)
        if len(synthetic) == 2:
            union(synthetic[0], synthetic[1])

    groups: dict[_Pad, set[int]] = {}
    for pad, indices in incident.items():
        groups.setdefault(find(pad), set()).update(indices)
    ordered = [sorted(indices) for indices in groups.values()]
    ordered.sort()
    return ordered


def _withhold_incomplete_steiner_groups(
    subnets: list[_Subnet],
    paths: dict[int, _Path],
    unrouted_reasons: dict[int, str],
    failure_reasons: dict[int, str],
    withheld_reasons: dict[int, str],
    graph: _SearchGraph,
) -> dict[int, str]:
    """Withhold all legs of any synthetic Steiner branch with an unrouted leg.

    A synthetic branch point is internal copper: writing only some of its
    incident legs leaves a dangling stub at the branch coordinate.  Every
    connected synthetic branch group is therefore all-or-nothing: if any
    leg is unrouted, all sibling legs are removed from ``paths`` (and their
    usage accounting) and marked unrouted with one explicit group reason.
    """
    updates: dict[int, str] = {}
    for group in _steiner_groups(subnets):
        if any(index in withheld_reasons for index in group):
            continue
        missing = [index for index in group if index not in paths]
        if not missing:
            continue
        points = sorted(
            {
                pad.center
                for index in group
                for pad in (subnets[index].a, subnets[index].b)
                if pad.synthetic
            }
        )
        branch_text = ", ".join(f"({x:g}, {y:g})" for x, y in points)
        details: list[str] = []
        for index in missing:
            subnet = subnets[index]
            if subnet.a.synthetic and subnet.b.synthetic:
                peer = f"branch ({subnet.b.center[0]:g}, {subnet.b.center[1]:g})"
            elif subnet.a.synthetic:
                peer = f"{subnet.b.ref}.{subnet.b.name}"
            else:
                peer = f"{subnet.a.ref}.{subnet.a.name}"
            details.append(
                f"{peer}: {failure_reasons.get(index) or unrouted_reasons.get(index, 'unrouted')}"
            )
        group_reason = (
            f"Steiner branch at {branch_text} is incomplete "
            f"({len(missing)} of {len(group)} legs unrouted; "
            + "; ".join(details)
            + "); all sibling legs withheld to avoid writing a dangling partial branch"
        )
        for index in group:
            path = paths.pop(index, None)
            if path is not None:
                subnet = subnets[index]
                for edge_id in path.edges:
                    graph.usage[edge_id] -= 1
                graph.remove_region_usage(path.nodes, subnet.net)
            unrouted_reasons[index] = group_reason
            updates[index] = group_reason
    return updates


def _find_path(
    graph: _SearchGraph,
    starts: tuple[tuple[int, int, int], ...],
    targets: frozenset[tuple[int, int, int]],
    cancel: CancelToken | None,
    *,
    via_penalty_mm: float,
    net: str | None = None,
) -> _Path | None:
    """Dijkstra with a total ``(cost, layer, col, row)`` tie-break."""
    if not starts or not targets:
        return None
    heap: list[tuple[float, int, int, int]] = []
    distance: dict[tuple[int, int, int], float] = {}
    previous: dict[
        tuple[int, int, int],
        tuple[tuple[int, int, int], tuple[int, tuple[int, int], tuple[int, int]] | None],
    ] = {}
    endpoints = set(starts)
    endpoints.update(targets)
    for start in starts:
        distance[start] = 0.0
        heapq.heappush(heap, (0.0, start[0], start[1], start[2]))

    while heap:
        check_cancel(cancel, "global-route-dijkstra")
        cost, layer_index, col, row = heapq.heappop(heap)
        node = (layer_index, col, row)
        if cost != distance.get(node):
            continue
        if node in targets:
            nodes = [node]
            edges: list[tuple[int, tuple[int, int], tuple[int, int]]] = []
            while node in previous:
                parent, edge_id = previous[node]
                if edge_id is not None:
                    edges.append(edge_id)
                nodes.append(parent)
                node = parent
            nodes.reverse()
            edges.reverse()
            return _Path(nodes=tuple(nodes), edges=tuple(edges), cost=cost)

        for next_col, next_row in (
            (col + 1, row),
            (col - 1, row),
            (col, row + 1),
            (col, row - 1),
        ):
            neighbour = (layer_index, next_col, next_row)
            if neighbour not in graph.nodes:
                continue
            edge_id = graph.edge_id(layer_index, (col, row), (next_col, next_row))
            capacity = graph.capacity.get(edge_id)
            if capacity is None or capacity <= 0.0:
                continue
            factor, extra = (1.0, 0.0)
            terms = getattr(graph, "region_conflict_terms", None)
            if terms is not None and net is not None and neighbour not in endpoints:
                factor, extra = terms(neighbour, net)
            new_cost = cost + graph.move_cost(edge_id) * factor + extra
            if new_cost < distance.get(neighbour, math.inf):
                distance[neighbour] = new_cost
                previous[neighbour] = (node, edge_id)
                heapq.heappush(heap, (new_cost, neighbour[0], neighbour[1], neighbour[2]))

        for target_layer in graph.via_targets.get((col, row), {}).get(layer_index, ()):
            neighbour = (target_layer, col, row)
            if neighbour not in graph.nodes:
                continue
            factor, extra = (1.0, 0.0)
            terms = getattr(graph, "region_conflict_terms", None)
            if terms is not None and net is not None and neighbour not in endpoints:
                factor, extra = terms(neighbour, net)
            new_cost = cost + via_penalty_mm * graph.node_present(node) * factor + extra
            if new_cost < distance.get(neighbour, math.inf):
                distance[neighbour] = new_cost
                previous[neighbour] = (node, None)
                heapq.heappush(heap, (new_cost, neighbour[0], neighbour[1], neighbour[2]))
    return None


def _path_payload(
    graph: _SearchGraph, path: _Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Convert a path to payload ``path`` and ``vias`` lists."""
    region_path = [
        {
            "layer": graph.layer_names[layer_index],
            "col": col,
            "row": row,
        }
        for layer_index, col, row in path.nodes
    ]
    vias: list[dict[str, Any]] = []
    for before, after in zip(path.nodes, path.nodes[1:]):
        if before[0] == after[0]:
            continue
        vias.append(
            {
                "col": after[1],
                "row": after[2],
                "from_layer": graph.layer_names[before[0]],
                "to_layer": graph.layer_names[after[0]],
            }
        )
    return region_path, vias


def _validate_supplied_congestion_map(
    congestion_map: dict[str, Any],
    *,
    pitch_mm: float,
    track_width_mm: float,
    clearance_mm: float,
) -> None:
    """Reject a supplied map built with different board-stable parameters."""
    if not isinstance(congestion_map, dict):
        raise ValueError("congestion_map must be a dict")
    for key, expected in (
        ("pitch_mm", pitch_mm),
        ("track_width_mm", track_width_mm),
        ("clearance_mm", clearance_mm),
    ):
        if key not in congestion_map:
            raise ValueError(f"congestion_map is missing {key!r}")
        actual = congestion_map[key]
        if actual != expected:
            raise ValueError(f"congestion_map {key}={actual!r} does not match {key}={expected!r}")


def guide_to_waypoints(
    subnet: dict[str, Any],
    congestion_map: dict[str, Any],
    *,
    tol_mm: float | None = None,
) -> list[dict[str, Any]]:
    """Translate a Stage-B subnet guide into the router's waypoint chain.

    The anchor position is the centre of each guide region:
    ``x = origin_x + (col + 0.5) * pitch_mm`` and likewise for ``y``.
    A layer change between consecutive path nodes becomes a ``via`` anchor
    at the new node; every other intermediate node becomes a soft
    ``waypoint`` anchor.  The first and last path nodes are the pad
    regions and are not anchored.  ``tol_mm`` defaults to
    ``pitch_mm / 4.0``; pass ``0.0`` to pin soft anchors exactly.
    """
    path = subnet.get("path") or []
    if len(path) < 2:
        return []
    pitch_mm = float(congestion_map["pitch_mm"])
    origin_x, origin_y = congestion_map["origin"]
    if tol_mm is None:
        tolerance = pitch_mm / 4.0
    else:
        tolerance = _non_negative_float(tol_mm, "tol_mm")

    waypoints: list[dict[str, Any]] = []
    for index in range(1, len(path)):
        node = path[index]
        previous = path[index - 1]
        layer_change = node["layer"] != previous["layer"]
        # Dense chain: every non-target region is anchored, including
        # interior straight-run nodes.  The node immediately before a
        # same-cell layer change is the via site; the via anchor covers it,
        # so a duplicate soft anchor there is skipped.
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
        x = origin_x + (int(node["col"]) + 0.5) * pitch_mm
        y = origin_y + (int(node["row"]) + 0.5) * pitch_mm
        if layer_change:
            waypoints.append(
                {
                    "kind": "via",
                    "pos": [x, y],
                    "to_layer": node["layer"],
                    "tol_mm": tolerance,
                }
            )
        else:
            waypoints.append(
                {
                    "kind": "waypoint",
                    "pos": [x, y],
                    "tol_mm": tolerance,
                }
            )
    return waypoints


def _endpoint_payload(pad: _Pad) -> dict[str, Any]:
    """Serializable subnet endpoint.

    A synthetic Steiner point also carries its explicit board coordinate
    under ``xy``.  Stage C feeds that coordinate to the router as a
    virtual endpoint, so it never has to parse the repr-encoded pad name
    or look up a pad that does not exist.  Real pads keep the historical
    ``{ref, pad}`` shape exactly.
    """
    entry: dict[str, Any] = {"ref": pad.ref, "pad": pad.name}
    if pad.synthetic:
        entry["xy"] = [pad.center[0], pad.center[1]]
    return entry


def assign_subnets(
    pcb_path: str,
    *,
    nets: list[str] | tuple[str, ...] | None = None,
    pitch_mm: float = DEFAULT_PITCH_MM,
    track_width_mm: float,
    clearance_mm: float,
    via_diameter_mm: float = DEFAULT_VIA_DIAMETER_MM,
    via_penalty_mm: float = DEFAULT_VIA_PENALTY_MM,
    history_growth: float = DEFAULT_HISTORY_GROWTH,
    max_iterations: int = DEFAULT_MAX_ITERATIONS,
    stagnation_patience: int = DEFAULT_STAGNATION_PATIENCE,
    pres_fac_init: float = DEFAULT_PRES_FAC_INIT,
    pres_fac_mult: float = DEFAULT_PRES_FAC_MULT,
    pres_fac_cap: float = DEFAULT_PRES_FAC_CAP,
    data: list[Any] | None = None,
    cancel: CancelToken | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    congestion_map: dict[str, Any] | None = None,
    history: list[dict[str, Any]] | None = None,
    region_penalty: dict[tuple[str, int, int], float] | None = None,
    subnet_filter: list[dict[str, Any]] | None = None,
    avoid_region_conflicts: bool = False,
) -> dict[str, Any]:
    """Assign a coarse guide to every two-pin subnet of the selected nets.

    The result is a plain ``dict`` that ``json.dumps(payload,
    sort_keys=True)`` can encode.  It contains the unchanged Stage-A
    ``congestion_map`` plus ``iterations``, ``converged``,
    ``stopped_reason``, ``overflow_trend``, ``iteration_history``,
    ``total_overflow``, ``overflow_edges``, ``subnets``, ``unrouted``,
    ``pres_fac_final``, ``net_selection``, ``all_routed`` and ``history``.

    Args:
        pcb_path: Path to the ``.kicad_pcb`` file.
        nets: Net names to assign.  ``None`` means every net with at least
            two pads.  An explicit unknown name raises ``ValueError``.
        pitch_mm: Region pitch; forwarded to the congestion map.
        track_width_mm: Planned track width for capacity.
        clearance_mm: Clearance buffered around copper and used in the
            coarse via-legality distance.
        via_diameter_mm: Coarse via diameter; the via centre must be at
            least ``clearance_mm + via_diameter_mm / 2`` from obstacles.
        via_penalty_mm: Base cost of a layer transition; multiplied by the
            present factor at the transition node.
        history_growth: Multiplier on accumulated history per iteration.
        max_iterations: Maximum number of full negotiation iterations.
        stagnation_patience: Stop early after this many consecutive completed
            iterations fail to strictly reduce ``total_overflow``.  Must be a
            positive integer; convergence always takes precedence.
        pres_fac_init: Initial present-sharing factor (iteration 0).
        pres_fac_mult: Per-iteration growth multiplier, ``>= 1.0``.
            Exactly ``1.0`` is a constant schedule.
        pres_fac_cap: Upper bound on the present-sharing factor.
        data: Optional pre-parsed S-expression tree.
        cancel: Optional cooperative cancellation token.
        progress: Optional callback invoked once with ``iteration=-1``
            after the subnet list is built and once per negotiation
            iteration after that iteration's usage/overflow are computed.
            The callback receives a JSON-encodable dict with
            ``iteration`` (0-based index of the iteration just finished;
            ``-1`` for the pre-iteration call), ``total_overflow``,
            ``subnets_done`` and ``subnets_total``.  ``subnets_total`` is
            the full decomposition size.  ``subnets_done`` is the number
            of subnets that currently have a committed guide after that
            iteration (unrouted subnets count in ``subnets_total`` but not
            in ``subnets_done``).  If the callback raises, the exception
            propagates; the caller owns that risk.
        congestion_map: Optional prebuilt Stage-A payload.  When supplied
            it is used instead of building a new map; its ``pitch_mm``,
            ``track_width_mm`` and ``clearance_mm`` must match the
            corresponding arguments or ``ValueError`` is raised.
        history: Optional accumulated edge history from an earlier run,
            as the ``history`` list from that run's payload.  Matching
            edges start at the carried value (never lower); this keeps
            ``h_n`` monotone across Stage-C re-assignment retries.
        region_penalty: Optional extra present-cost multiplier keyed by
            ``(layer, col, row)``.  Edges incident to a penalised region
            and vias at that node are multiplied by ``1 + penalty``;
            Stage C uses this to push a re-assigned subnet out of an
            offending corridor.
        subnet_filter: Optional list of ``{net, from, to}`` records.  When
            supplied only the matching canonical subnets are assigned;
            Stage C uses this to re-assign one subnet.
        avoid_region_conflicts: When ``True`` negotiate different nets out
            of shared interior region cells on the same layer (same-net
            sharing stays allowed) so the dense guide anchor chain remains
            executable in sequential Stage C.  Endpoint-only coexistence
            between different nets does not count as a conflict because
            different-net pads may legitimately share a region cell, while
            other nets are still discouraged from traversing such an
            endpoint cell as interior copper.  Edge overflow reporting is
            unchanged.

    Returns:
        The Stage-B assignment payload.  ``pres_fac_final`` is the present
        factor used on the last iteration actually run, or
        ``pres_fac_init`` when no iteration ran.

    Raises:
        ValueError: For invalid arguments, an unknown net, or a non-string
            net name.
        RouteCancelled: If ``cancel`` is set.
    """
    pitch_mm = _pitch_mm(pitch_mm, "pitch_mm")
    track_width_mm = _positive_float(track_width_mm, "track_width_mm")
    clearance_mm = _positive_float(clearance_mm, "clearance_mm")
    via_diameter_mm = _positive_float(via_diameter_mm, "via_diameter_mm")
    via_penalty_mm = _positive_float(via_penalty_mm, "via_penalty_mm")
    history_growth = _non_negative_float(history_growth, "history_growth")
    max_iterations = _positive_int(max_iterations, "max_iterations")
    stagnation_patience = _positive_int(stagnation_patience, "stagnation_patience")
    pres_fac_init = _non_negative_float(pres_fac_init, "pres_fac_init")
    pres_fac_mult = _non_negative_float(pres_fac_mult, "pres_fac_mult")
    if pres_fac_mult < 1.0:
        raise ValueError(f"pres_fac_mult must be >= 1.0, got {pres_fac_mult!r}")
    pres_fac_cap = _non_negative_float(pres_fac_cap, "pres_fac_cap")
    if not isinstance(avoid_region_conflicts, bool):
        raise ValueError("avoid_region_conflicts must be a bool")

    if congestion_map is not None:
        _validate_supplied_congestion_map(
            congestion_map,
            pitch_mm=pitch_mm,
            track_width_mm=track_width_mm,
            clearance_mm=clearance_mm,
        )

    tree = data if data is not None else load_pcb(pcb_path)
    model = build_world_model(pcb_path, data=tree, cancel=cancel)
    if congestion_map is None:
        congestion_map = build_congestion_map(
            pcb_path,
            pitch_mm=pitch_mm,
            track_width_mm=track_width_mm,
            clearance_mm=clearance_mm,
            data=tree,
            cancel=cancel,
        )
    layer_names = list(congestion_map["layers"])
    pads = _collect_pads(tree, {name: i for i, name in enumerate(layer_names)})
    selected_nets = _select_nets(pads, nets)
    subnets = build_subnets(pads, selected_nets, congestion_map)
    if subnet_filter is not None:
        wanted = {
            (
                str(entry["net"]),
                str(entry["from"]["ref"]),
                str(entry["from"]["pad"]),
                str(entry["to"]["ref"]),
                str(entry["to"]["pad"]),
            )
            for entry in subnet_filter
        }
        subnets = [
            subnet
            for subnet in subnets
            if (
                subnet.net,
                subnet.a.ref,
                subnet.a.name,
                subnet.b.ref,
                subnet.b.name,
            )
            in wanted
        ]

    if progress is not None:
        progress(
            {
                "iteration": -1,
                "total_overflow": 0.0,
                "subnets_done": 0,
                "subnets_total": len(subnets),
            }
        )

    graph = _SearchGraph(
        congestion_map,
        model,
        clearance_mm=clearance_mm,
        via_diameter_mm=via_diameter_mm,
        pitch_mm=pitch_mm,
        history_growth=history_growth,
        region_penalty=region_penalty,
    )
    graph.avoid_region_conflicts = avoid_region_conflicts
    if history:
        for entry in history:
            try:
                layer_index = graph.layer_index[str(entry["layer"])]
                a = (int(entry["a"][0]), int(entry["a"][1]))
                b = (int(entry["b"][0]), int(entry["b"][1]))
                value = float(entry["value"])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            edge_id = graph.edge_id(layer_index, a, b)
            if edge_id in graph.history:
                graph.history[edge_id] = max(graph.history[edge_id], value)
    origin_x, origin_y = congestion_map["origin"]

    start_targets: list[
        tuple[
            _Subnet,
            tuple[tuple[int, int, int], ...],
            frozenset[tuple[int, int, int]],
            str | None,
            str | None,
        ]
    ] = []
    for subnet in subnets:
        starts = _pad_nodes(subnet.a, graph, origin_x, origin_y, pitch_mm)
        targets = frozenset(_pad_nodes(subnet.b, graph, origin_x, origin_y, pitch_mm))
        reason: str | None = None
        code: str | None = None
        if not starts:
            reason = f"no region contains source pad {subnet.a.ref}.{subnet.a.name} centre"
            code = "no_region"
        elif not targets:
            reason = f"no region contains target pad {subnet.b.ref}.{subnet.b.name} centre"
            code = "no_region"
        start_targets.append((subnet, starts, targets, reason, code))

    paths: dict[int, _Path] = {}
    unrouted_reasons: dict[int, str] = {}
    unrouted_codes: dict[int, str] = {}
    failure_reasons: dict[int, str] = {}
    withheld_reasons: dict[int, str] = {}
    iterations = 0
    converged = not subnets
    pres_fac_final = pres_fac_init
    stopped_reason = "converged" if converged else "max_iterations"
    overflow_trend: list[float] = []
    iteration_history: list[dict[str, Any]] = []
    best_overflow: float | None = None
    stagnant_iterations = 0

    if subnets:
        for iteration in range(max_iterations):
            graph.pres_fac = min(pres_fac_cap, pres_fac_init * (pres_fac_mult**iteration))
            pres_fac_final = graph.pres_fac
            check_cancel(cancel, "global-route")
            for index, (subnet, starts, targets, static_reason, static_code) in enumerate(
                start_targets
            ):
                previous_path = paths.pop(index, None)
                if previous_path is not None:
                    for edge_id in previous_path.edges:
                        graph.usage[edge_id] -= 1
                    graph.remove_region_usage(previous_path.nodes, subnet.net)
                if index in withheld_reasons:
                    unrouted_reasons[index] = withheld_reasons[index]
                    unrouted_codes[index] = "steiner_branch_incomplete"
                    continue
                if static_reason is not None:
                    unrouted_reasons[index] = static_reason
                    failure_reasons[index] = static_reason
                    unrouted_codes[index] = static_code or "unrouted"
                    continue
                path = _find_path(
                    graph,
                    starts,
                    targets,
                    cancel,
                    via_penalty_mm=via_penalty_mm,
                    net=subnet.net if avoid_region_conflicts else None,
                )
                if path is None:
                    reason, code = _no_path_reason(subnet, starts, targets, graph)
                    unrouted_reasons[index] = reason
                    failure_reasons[index] = reason
                    unrouted_codes[index] = code
                    continue
                unrouted_reasons.pop(index, None)
                unrouted_codes.pop(index, None)
                failure_reasons.pop(index, None)
                paths[index] = path
                for edge_id in path.edges:
                    graph.usage[edge_id] += 1
                graph.add_region_usage(path.nodes, subnet.net)
            updates = _withhold_incomplete_steiner_groups(
                subnets,
                paths,
                unrouted_reasons,
                failure_reasons,
                withheld_reasons,
                graph,
            )
            for index, reason in updates.items():
                withheld_reasons[index] = reason
                unrouted_codes[index] = "steiner_branch_incomplete"
            iterations += 1
            graph.bump_history()
            if avoid_region_conflicts:
                graph.bump_region_history()
            iteration_overflow = graph.total_overflow()
            overflow_trend.append(float(iteration_overflow))
            iteration_history.append(
                {
                    "iteration": iteration,
                    "total_overflow": float(iteration_overflow),
                    "pres_fac": float(graph.pres_fac),
                    "subnets_done": len(paths),
                    "subnets_total": len(subnets),
                }
            )
            if progress is not None:
                progress(
                    {
                        "iteration": iteration,
                        "total_overflow": iteration_overflow,
                        "subnets_done": len(paths),
                        "subnets_total": len(subnets),
                    }
                )
            if iteration_overflow == 0.0 and (
                not avoid_region_conflicts or graph.region_conflict_count() == 0
            ):
                converged = True
                stopped_reason = "converged"
                break
            if best_overflow is None or iteration_overflow < best_overflow:
                best_overflow = iteration_overflow
                stagnant_iterations = 0
            else:
                stagnant_iterations += 1
            if stagnant_iterations >= stagnation_patience:
                stopped_reason = "stagnant"
                break

    total_overflow = graph.total_overflow()
    overflow_edges: list[dict[str, Any]] = []
    for edge_id, capacity in graph.capacity.items():
        usage = graph.usage[edge_id]
        overflow = max(0.0, usage - capacity)
        if overflow <= 0.0:
            continue
        layer_index, a, b = edge_id
        overflow_edges.append(
            {
                "layer": graph.layer_names[layer_index],
                "a": [a[0], a[1]],
                "b": [b[0], b[1]],
                "usage": usage,
                "capacity": capacity,
                "overflow": overflow,
            }
        )
    overflow_edges.sort(key=lambda entry: (entry["layer"], tuple(entry["a"]), tuple(entry["b"])))

    routed_subnets: list[dict[str, Any]] = []
    unrouted: list[dict[str, Any]] = []
    for index, (subnet, _starts, _targets, _static_reason, _static_code) in enumerate(
        start_targets
    ):
        path = paths.get(index)
        if path is None:
            unrouted.append(
                {
                    "net": subnet.net,
                    "from": _endpoint_payload(subnet.a),
                    "to": _endpoint_payload(subnet.b),
                    "reason": unrouted_reasons.get(index, "unrouted"),
                    "reason_code": unrouted_codes.get(index, "unrouted"),
                }
            )
            continue
        region_path, vias = _path_payload(graph, path)
        routed_subnets.append(
            {
                "net": subnet.net,
                "from": _endpoint_payload(subnet.a),
                "to": _endpoint_payload(subnet.b),
                "path": region_path,
                "vias": vias,
                "cost": path.cost,
            }
        )

    history_payload: list[dict[str, Any]] = []
    for (layer_index, a, b), value in graph.history.items():
        if value == 0.0:
            continue
        history_payload.append(
            {
                "layer": graph.layer_names[layer_index],
                "a": [a[0], a[1]],
                "b": [b[0], b[1]],
                "value": value,
            }
        )
    history_payload.sort(key=lambda entry: (entry["layer"], tuple(entry["a"]), tuple(entry["b"])))

    return {
        "congestion_map": congestion_map,
        "iterations": iterations,
        "converged": converged,
        "stopped_reason": stopped_reason,
        "overflow_trend": overflow_trend,
        "iteration_history": iteration_history,
        "total_overflow": total_overflow,
        "overflow_edges": overflow_edges,
        "subnets": routed_subnets,
        "unrouted": unrouted,
        "pres_fac_final": pres_fac_final,
        "net_selection": "all_multi_pad_nets" if nets is None else "explicit",
        "all_routed": not unrouted,
        "history": history_payload,
    }
