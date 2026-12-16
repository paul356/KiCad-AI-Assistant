"""Stage B global routing: subnet decomposition and negotiated assignment.

This module is read-only.  It splits each selected net into two-pin
subnets (a rectilinear minimum spanning tree over pad centres) and assigns
each subnet a coarse guide through the Stage-A region graph.  It emits no
copper and writes no file.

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
is zero or ``max_iterations`` full iterations have run.  After every full
iteration (every subnet ripped up and rerouted once), history is updated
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
tie-break), the MST is built by Kruskal over edges sorted by
``(weight, endpoint_key_pair, indices)``, and subnets are sorted by
``(net, min(endpoint_key), max(endpoint_key))``.  Dijkstra's heap entries
are ``(cost, layer_index, col, row)``, so equal-cost paths resolve by the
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

from shapely.geometry import Point

from kcaa.router.congestion import (
    DEFAULT_PITCH_MM,
    _positive_float,
    blocked_area,
    build_congestion_map,
)
from kcaa.router.router import _find_pad_center, _get_pad_name, _pad_layers
from kcaa.router.world_model import _footprint_ref, _get_net, build_world_model
from kcaa.utils.cancellation import CancelToken, check_cancel
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str

DEFAULT_VIA_DIAMETER_MM = 0.6
DEFAULT_VIA_PENALTY_MM = 2.0
DEFAULT_HISTORY_GROWTH = 0.5
DEFAULT_MAX_ITERATIONS = 30
DEFAULT_PRES_FAC_INIT = 1.0
DEFAULT_PRES_FAC_MULT = 1.3
DEFAULT_PRES_FAC_CAP = 100.0


@dataclass(frozen=True)
class _Pad:
    """A net-connected pad used as a subnet endpoint."""

    ref: str
    name: str
    center: tuple[float, float]
    layers: tuple[str, ...]
    net: str

    @property
    def endpoint_key(self) -> tuple[str, str]:
        return self.ref, self.name

    @property
    def order_key(self) -> tuple[Any, ...]:
        """Total ordering, including a duplicate-name centre tie-break."""
        return (self.ref, self.name, self.center, self.layers)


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


def _collect_pads(data: list[Any], layer_index: dict[str, int]) -> list[_Pad]:
    """Collect net-connected pads from the board's footprints."""
    pads: list[_Pad] = []
    for item in data:
        if not (isinstance(item, list) and item and sym_str(item[0]) == "footprint"):
            continue
        ref = _footprint_ref(item)
        if ref is None:
            continue
        for sub in item:
            if not (isinstance(sub, list) and sub and str(sub[0]) == "pad"):
                continue
            net = _get_net(sub)
            if net is None:
                continue
            name = _get_pad_name(sub)
            center = _find_pad_center(data, ref, name)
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
                    net=net,
                )
            )
    pads.sort(key=lambda pad: pad.order_key)
    return pads


def _corridor_cost(congestion_map: dict[str, Any]) -> Callable[[_Pad, _Pad], float]:
    """Build the capacity-aware rectilinear corridor cost for MST edges.

    The Stage-A payload has no usage yet, so the static congestion signal is
    capacity: a step costs ``pitch * (1 + 1/capacity)``; a missing or
    zero-capacity boundary is prohibitively expensive.  The cheapest of the
    two L-shaped rectilinear corridors is used over every pad layer that is
    present in the map (shared layers first; otherwise all layers of either
    pad), so a multi-layer/THT candidate is not judged by one layer only.
    """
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

    def step_cost(layer: str, a: tuple[int, int], b: tuple[int, int]) -> float:
        key = (a, b) if a < b else (b, a)
        capacity = edges_by_layer[layer].get(key)
        if capacity is None:
            return pitch_mm * 1_000_000.0
        return pitch_mm * (1.0 + 1.0 / capacity)

    def corridor_cost(pad_a: _Pad, pad_b: _Pad) -> float:
        shared = [
            layer for layer in pad_a.layers if layer in pad_b.layers and layer in edges_by_layer
        ]
        candidates = shared or [
            layer for layer in edges_by_layer if layer in pad_a.layers or layer in pad_b.layers
        ]
        if not candidates:
            return abs(pad_a.center[0] - pad_b.center[0]) + abs(pad_a.center[1] - pad_b.center[1])
        col_a = math.floor((pad_a.center[0] - origin_x) / pitch_mm)
        row_a = math.floor((pad_a.center[1] - origin_y) / pitch_mm)
        col_b = math.floor((pad_b.center[0] - origin_x) / pitch_mm)
        row_b = math.floor((pad_b.center[1] - origin_y) / pitch_mm)

        def l_path(layer: str, horizontal_first: bool) -> float:
            total = 0.0
            col, row = col_a, row_a
            if horizontal_first:
                while col != col_b:
                    next_col = col + (1 if col_b > col else -1)
                    total += step_cost(layer, (col, row), (next_col, row))
                    col = next_col
                while row != row_b:
                    next_row = row + (1 if row_b > row else -1)
                    total += step_cost(layer, (col, row), (col, next_row))
                    row = next_row
            else:
                while row != row_b:
                    next_row = row + (1 if row_b > row else -1)
                    total += step_cost(layer, (col, row), (col, next_row))
                    row = next_row
                while col != col_b:
                    next_col = col + (1 if col_b > col else -1)
                    total += step_cost(layer, (col, row), (next_col, row))
                    col = next_col
            return total

        return min(
            l_path(layer, horizontal_first)
            for layer in candidates
            for horizontal_first in (True, False)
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


def _select_nets(pads: list[_Pad], nets: list[str] | tuple[str, ...] | None) -> list[str]:
    """Return the selected net names, sorted, or raise for unknown names."""
    by_net: dict[str, list[_Pad]] = {}
    for pad in pads:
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

    When ``congestion_map`` is supplied, MST candidates are weighted by the
    capacity-aware rectilinear corridor cost instead of bare Manhattan
    distance.  The structure remains a Kruskal MST (no Steiner points).
    """
    by_net: dict[str, list[_Pad]] = {}
    for pad in pads:
        by_net.setdefault(pad.net, []).append(pad)
    cost = _corridor_cost(congestion_map) if congestion_map is not None else None

    subnets: list[_Subnet] = []
    for net in selected_nets:
        net_pads = sorted(by_net[net], key=lambda pad: pad.order_key)
        if len(net_pads) < 2:
            continue
        for left, right in _mst_edges(net_pads, cost):
            first, second = net_pads[left], net_pads[right]
            if second.order_key < first.order_key:
                first, second = second, first
            subnets.append(_Subnet(net=net, a=first, b=second))
    subnets.sort(key=lambda subnet: subnet.order_key)
    return subnets


def _pad_nodes(
    pad: _Pad,
    graph: _SearchGraph,
    origin_x: float,
    origin_y: float,
    pitch_mm: float,
) -> tuple[tuple[int, int, int], ...]:
    """Region nodes on the pad's layers that contain the pad centre."""
    col = math.floor((pad.center[0] - origin_x) / pitch_mm)
    row = math.floor((pad.center[1] - origin_y) / pitch_mm)
    nodes: list[tuple[int, int, int]] = []
    for layer in pad.layers:
        layer_index = graph.layer_index.get(layer)
        if layer_index is None:
            continue
        node = (layer_index, col, row)
        if node in graph.nodes:
            nodes.append(node)
    nodes.sort()
    return tuple(nodes)


def _find_path(
    graph: _SearchGraph,
    starts: tuple[tuple[int, int, int], ...],
    targets: frozenset[tuple[int, int, int]],
    cancel: CancelToken | None,
    *,
    via_penalty_mm: float,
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
            new_cost = cost + graph.move_cost(edge_id)
            if new_cost < distance.get(neighbour, math.inf):
                distance[neighbour] = new_cost
                previous[neighbour] = (node, edge_id)
                heapq.heappush(heap, (new_cost, neighbour[0], neighbour[1], neighbour[2]))

        for target_layer in graph.via_targets.get((col, row), {}).get(layer_index, ()):
            neighbour = (target_layer, col, row)
            if neighbour not in graph.nodes:
                continue
            new_cost = cost + via_penalty_mm * graph.node_present(node)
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
) -> dict[str, Any]:
    """Assign a coarse guide to every two-pin subnet of the selected nets.

    The result is a plain ``dict`` that ``json.dumps(payload,
    sort_keys=True)`` can encode.  It contains the unchanged Stage-A
    ``congestion_map`` plus ``iterations``, ``converged``,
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
    pres_fac_init = _non_negative_float(pres_fac_init, "pres_fac_init")
    pres_fac_mult = _non_negative_float(pres_fac_mult, "pres_fac_mult")
    if pres_fac_mult < 1.0:
        raise ValueError(f"pres_fac_mult must be >= 1.0, got {pres_fac_mult!r}")
    pres_fac_cap = _non_negative_float(pres_fac_cap, "pres_fac_cap")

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
            _Subnet, tuple[tuple[int, int, int], ...], frozenset[tuple[int, int, int]], str | None
        ]
    ] = []
    for subnet in subnets:
        starts = _pad_nodes(subnet.a, graph, origin_x, origin_y, pitch_mm)
        targets = frozenset(_pad_nodes(subnet.b, graph, origin_x, origin_y, pitch_mm))
        reason: str | None = None
        if not starts:
            reason = f"no region contains source pad {subnet.a.ref}.{subnet.a.name} centre"
        elif not targets:
            reason = f"no region contains target pad {subnet.b.ref}.{subnet.b.name} centre"
        start_targets.append((subnet, starts, targets, reason))

    paths: dict[int, _Path] = {}
    unrouted_reasons: dict[int, str] = {}
    iterations = 0
    converged = not subnets
    pres_fac_final = pres_fac_init

    if subnets:
        for iteration in range(max_iterations):
            graph.pres_fac = min(pres_fac_cap, pres_fac_init * (pres_fac_mult**iteration))
            pres_fac_final = graph.pres_fac
            check_cancel(cancel, "global-route")
            for index, (subnet, starts, targets, static_reason) in enumerate(start_targets):
                previous_path = paths.pop(index, None)
                if previous_path is not None:
                    for edge_id in previous_path.edges:
                        graph.usage[edge_id] -= 1
                if static_reason is not None:
                    unrouted_reasons[index] = static_reason
                    continue
                path = _find_path(
                    graph,
                    starts,
                    targets,
                    cancel,
                    via_penalty_mm=via_penalty_mm,
                )
                if path is None:
                    unrouted_reasons[index] = (
                        f"no path from {subnet.a.ref}.{subnet.a.name} to "
                        f"{subnet.b.ref}.{subnet.b.name} through the region graph"
                    )
                    continue
                unrouted_reasons.pop(index, None)
                paths[index] = path
                for edge_id in path.edges:
                    graph.usage[edge_id] += 1
            iterations += 1
            graph.bump_history()
            iteration_overflow = graph.total_overflow()
            if progress is not None:
                progress(
                    {
                        "iteration": iteration,
                        "total_overflow": iteration_overflow,
                        "subnets_done": len(paths),
                        "subnets_total": len(subnets),
                    }
                )
            if iteration_overflow == 0.0:
                converged = True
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
    for index, (subnet, _starts, _targets, _static_reason) in enumerate(start_targets):
        path = paths.get(index)
        if path is None:
            unrouted.append(
                {
                    "net": subnet.net,
                    "from": {"ref": subnet.a.ref, "pad": subnet.a.name},
                    "to": {"ref": subnet.b.ref, "pad": subnet.b.name},
                    "reason": unrouted_reasons.get(index, "unrouted"),
                }
            )
            continue
        region_path, vias = _path_payload(graph, path)
        routed_subnets.append(
            {
                "net": subnet.net,
                "from": {"ref": subnet.a.ref, "pad": subnet.a.name},
                "to": {"ref": subnet.b.ref, "pad": subnet.b.name},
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
        "total_overflow": total_overflow,
        "overflow_edges": overflow_edges,
        "subnets": routed_subnets,
        "unrouted": unrouted,
        "pres_fac_final": pres_fac_final,
        "net_selection": "all_multi_pad_nets" if nets is None else "explicit",
        "all_routed": not unrouted,
        "history": history_payload,
    }
