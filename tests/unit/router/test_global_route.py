"""Unit tests for kcaa.router.global_route (Stage-B guides)."""

from __future__ import annotations

import hashlib
import itertools
import json
from pathlib import Path
import shutil

import pytest
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

from kcaa.router import global_route
from kcaa.router.congestion import build_congestion_map
from kcaa.router.global_route import (
    _collect_pads,
    _find_path,
    _logical_pads,
    _Pad,
    _SearchGraph,
    _select_nets,
    assign_subnets,
    build_subnets,
    guide_to_waypoints,
)
from kcaa.router.router import _find_pad_center
from kcaa.router.world_model import build_world_model
from kcaa.utils.cancellation import CancelToken, RouteCancelled
from kcaa.utils.pcb_sexp_utils import load_pcb

_UNIT_DIR = Path(__file__).resolve().parents[1]
_TESTS_DIR = Path(__file__).resolve().parents[2]
_INTEGRATION_FIXTURE = _TESTS_DIR / "integration" / "fixtures" / "test_routing_board.kicad_pcb"

_PITCH = 1.0
_TRACK_WIDTH = 0.25
_CLEARANCE = 0.2
_VIA_DIAMETER = 0.6
_VIA_PENALTY = 2.0
_WALL_LAYERS = ("F.Cu", "B.Cu", "In1.Cu", "In2.Cu")
_WALL_SEGMENTS = ((20, 40), (43, 44), (45, 60))
_WALL_SEGMENTS_SEALED = ((20, 44), (45, 60))
_CONVERGENCE_NETS = ["CH1", "CH2", "CH3", "CH5", "CH6"]
_RESIDUAL_NETS = ["CH1", "CH2", "CH3", "CH4", "CH5", "CH6"]


def _assign(
    path: Path | str,
    *,
    nets: list[str] | tuple[str, ...] | None = None,
    max_iterations: int = 1,
    **kwargs,
) -> dict:
    return assign_subnets(
        str(path),
        nets=nets,
        pitch_mm=_PITCH,
        track_width_mm=_TRACK_WIDTH,
        clearance_mm=_CLEARANCE,
        max_iterations=max_iterations,
        **kwargs,
    )


def _zone(layer: str, x0: float, y0: float, x1: float, y1: float) -> str:
    return (
        "\t(zone\n"
        f'\t\t(layer "{layer}")\n'
        "\t\t(keepout\n"
        "\t\t\t(tracks not_allowed)\n"
        "\t\t\t(vias not_allowed)\n"
        "\t\t\t(pads allowed)\n"
        "\t\t\t(copperpour not_allowed)\n"
        "\t\t\t(footprints allowed)\n"
        "\t\t)\n"
        "\t\t(polygon\n"
        f"\t\t\t(pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))\n"
        "\t\t)\n"
        "\t)\n"
    )


def _pad(number: int, x: float, y: float, net: str, layer: str = "F.Cu") -> str:
    mask = "F.Mask" if layer == "F.Cu" else "B.Mask"
    paste = "F.Paste" if layer == "F.Cu" else "B.Paste"
    return (
        f'\t\t(pad "{number}" smd rect\n'
        f"\t\t\t(at {x} {y})\n"
        "\t\t\t(size 0.5 0.5)\n"
        f'\t\t\t(layers "{layer}" "{mask}" "{paste}")\n'
        f'\t\t\t(net "{net}")\n'
        "\t\t)\n"
    )


def _footprint(ref: str, pads: list[str]) -> str:
    return (
        '\t(footprint "Test:Pad"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        f'\t\t(property "Reference" "{ref}" (at 0 0 0) '
        '(layer "F.SilkS") (effects (font (size 1 1))))\n' + "".join(pads) + "\t)\n"
    )


def _write_oversubscribed(
    tmp_path: Path, *, reverse_pads: bool = False, wide_gap: bool = True
) -> Path:
    """Real routing board plus a wall, gaps, pads and a sealed pad.

    The wall is ``x in [44, 45]`` on all four copper layers.  With
    ``wide_gap=True`` it has a one-row (1 mm) gap at ``y in [44, 45]``
    and a three-row gap at ``y in [40, 43]``; with ``wide_gap=False`` the
    wide gap is sealed and only the narrow one remains.  The sealed
    target sits inside a keepout window ``(64,54)-(66,56)`` on all
    layers.
    """
    text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")

    groups: list[tuple[str, list[str]]] = [
        ("X1", [_pad(1, 30, 44, "CH1"), _pad(2, 60, 44, "CH1")]),
        ("X2", [_pad(1, 30, 46, "CH2"), _pad(2, 60, 46, "CH2")]),
        ("X3", [_pad(1, 30, 48, "CH3"), _pad(2, 60, 48, "CH3")]),
        (
            "X4",
            [
                _pad(1, 30, 52, "CH4"),
                _pad(2, 40, 52, "CH4"),
                _pad(3, 60, 52, "CH4"),
            ],
        ),
        ("X5", [_pad(1, 30, 56, "SINGLE")]),
        ("X6", [_pad(1, 30, 50, "ML"), _pad(2, 60, 50, "ML", "B.Cu")]),
        ("X7", [_pad(1, 30, 58, "SEALED"), _pad(2, 65, 55, "SEALED")]),
        ("X8", [_pad(1, 30, 54, "CH5"), _pad(2, 60, 54, "CH5")]),
        ("X9", [_pad(1, 30, 34, "CH6"), _pad(2, 60, 34, "CH6")]),
    ]
    if reverse_pads:
        groups = [(ref, list(reversed(pads))) for ref, pads in reversed(groups)]

    nodes: list[str] = []
    segments = _WALL_SEGMENTS if wide_gap else _WALL_SEGMENTS_SEALED
    for layer in _WALL_LAYERS:
        for y0, y1 in segments:
            nodes.append(_zone(layer, 44, y0, 45, y1))
    nodes.extend(_footprint(ref, pads) for ref, pads in groups)
    for layer in _WALL_LAYERS:
        nodes.append(_zone(layer, 64, 54, 66, 56))

    if reverse_pads:
        name = "oversubscribed_reversed.kicad_pcb"
    elif wide_gap:
        name = "oversubscribed.kicad_pcb"
    else:
        name = "residual.kicad_pcb"
    path = tmp_path / name
    path.write_text(text[:-1] + "\n" + "".join(nodes) + ")\n", encoding="utf-8")
    project = _INTEGRATION_FIXTURE.with_suffix(".kicad_pro")
    if project.exists():
        shutil.copy(project, path.with_suffix(".kicad_pro"))
    return path


@pytest.fixture(scope="module")
def oversubscribed_board(tmp_path_factory) -> Path:
    return _write_oversubscribed(tmp_path_factory.mktemp("oversubscribed"))


@pytest.fixture(scope="module")
def convergence_assignment(oversubscribed_board: Path) -> dict:
    return _assign(oversubscribed_board, nets=_CONVERGENCE_NETS, max_iterations=30)


@pytest.fixture(scope="module")
def residual_board(tmp_path_factory) -> Path:
    return _write_oversubscribed(tmp_path_factory.mktemp("residual"), wide_gap=False)


@pytest.fixture(scope="module")
def residual_assignment(residual_board: Path) -> dict:
    return _assign(residual_board, nets=_RESIDUAL_NETS, max_iterations=30, stagnation_patience=30)


@pytest.fixture(scope="module")
def multilayer_assignment(oversubscribed_board: Path) -> dict:
    return _assign(oversubscribed_board, nets=["ML"], max_iterations=3)


@pytest.fixture(scope="module")
def sealed_assignment(oversubscribed_board: Path) -> dict:
    return _assign(oversubscribed_board, nets=["SEALED"], max_iterations=3)


def _capacity_map(map_payload: dict) -> dict[tuple[str, tuple[int, int], tuple[int, int]], float]:
    capacities: dict[tuple[str, tuple[int, int], tuple[int, int]], float] = {}
    for layer, layer_payload in map_payload["layers"].items():
        for edge in layer_payload["edges"]:
            a = tuple(edge["a"])
            b = tuple(edge["b"])
            capacities[(layer, a, b)] = edge["capacity"]
    return capacities


def _region_bboxes(map_payload: dict) -> dict[tuple[str, int, int], tuple[float, ...]]:
    bboxes: dict[tuple[str, int, int], tuple[float, ...]] = {}
    for layer, layer_payload in map_payload["layers"].items():
        for region in layer_payload["regions"]:
            bboxes[(layer, region["col"], region["row"])] = tuple(region["bbox"])
    return bboxes


# ---------------------------------------------------------------------------
# Criterion 1 — shuffle invariance
# ---------------------------------------------------------------------------


class TestShuffleInvariance:
    def test_net_order_and_pad_file_order_do_not_change_the_payload(
        self, oversubscribed_board: Path, tmp_path: Path
    ):
        orders = [
            list(order) for order in itertools.islice(itertools.permutations(_CONVERGENCE_NETS), 5)
        ]
        assert len(orders) == 5
        baseline = _assign(oversubscribed_board, nets=orders[0], max_iterations=30)
        baseline_blob = json.dumps(baseline, sort_keys=True)
        for order in orders[1:]:
            candidate = _assign(oversubscribed_board, nets=order, max_iterations=30)
            assert json.dumps(candidate, sort_keys=True) == baseline_blob

        reversed_board = _write_oversubscribed(tmp_path, reverse_pads=True)
        reversed_payload = _assign(reversed_board, nets=orders[0], max_iterations=30)
        assert json.dumps(reversed_payload, sort_keys=True) == baseline_blob


# ---------------------------------------------------------------------------
# Criterion 1 — convergence to zero overflow
# ---------------------------------------------------------------------------


class TestConvergence:
    def test_negotiation_reaches_zero_overflow_and_uses_wide_gap(
        self, convergence_assignment: dict
    ):
        payload = convergence_assignment
        assert payload["converged"] is True
        assert payload["total_overflow"] == 0.0
        assert payload["overflow_edges"] == []
        assert payload["all_routed"] is True
        # Read from a real run: iteration 0 uses p=1.0, iteration 1 p=1.3
        # and clears the contention.
        assert payload["iterations"] == 2
        assert payload["pres_fac_final"] == pytest.approx(1.3, rel=1e-12)
        assert payload["iterations"] > 1

        # Wide gap: y in [40,43] is region rows 20..22 (origin y=20,
        # pitch 1).  Require the guide to use the wall cell there, not
        # merely touch a row on one side.
        wide_rows = {20, 21, 22}
        assert any(
            node["row"] in wide_rows and 23 <= node["col"] <= 25
            for subnet in payload["subnets"]
            for node in subnet["path"]
        )


class TestSequentialVersusNegotiated:
    def test_sequential_greedy_overflows_where_negotiated_converges(
        self, oversubscribed_board: Path
    ):
        negotiated = _assign(oversubscribed_board, nets=_CONVERGENCE_NETS, max_iterations=30)
        sequential = _assign(
            oversubscribed_board,
            nets=_CONVERGENCE_NETS,
            max_iterations=1,
            history_growth=0.0,
            pres_fac_init=0.0,
            pres_fac_mult=1.0,
        )
        assert negotiated["converged"] is True
        assert negotiated["total_overflow"] == 0.0
        assert sequential["iterations"] == 1
        assert sequential["converged"] is False
        # Read from a real run on the same board object.
        assert sequential["total_overflow"] == pytest.approx(34.666666666666714, rel=1e-9)


# ---------------------------------------------------------------------------
# Criterion 4 — residual on a provably infeasible fixture
# ---------------------------------------------------------------------------


class TestResidual:
    def test_sealed_wide_gap_residual_names_every_offending_edge(self, residual_assignment: dict):
        payload = residual_assignment
        assert payload["converged"] is False
        assert payload["iterations"] == 30
        assert payload["pres_fac_final"] == pytest.approx(100.0, rel=1e-12)
        assert payload["total_overflow"] == pytest.approx(4 * (2 - 4 / 3), rel=1e-9)

        offending = {
            (edge["layer"], tuple(edge["a"]), tuple(edge["b"]))
            for edge in payload["overflow_edges"]
        }
        assert offending == {
            ("B.Cu", (23, 24), (24, 24)),
            ("B.Cu", (24, 24), (25, 24)),
            ("F.Cu", (23, 24), (24, 24)),
            ("F.Cu", (24, 24), (25, 24)),
        }
        assert len(payload["overflow_edges"]) == 4
        for edge in payload["overflow_edges"]:
            assert edge["usage"] == 2
            assert edge["capacity"] == pytest.approx(4 / 3, rel=1e-9)
            assert edge["overflow"] == pytest.approx(2 - 4 / 3, rel=1e-9)
        assert sum(edge["overflow"] for edge in payload["overflow_edges"]) == pytest.approx(
            payload["total_overflow"], rel=1e-12
        )


# ---------------------------------------------------------------------------
# Iteration control: default budget, stopped_reason, trend, stagnation
# ---------------------------------------------------------------------------


class TestIterationControl:
    def test_default_budget_and_stagnation_patience(self):
        assert global_route.DEFAULT_MAX_ITERATIONS == 10
        assert global_route.DEFAULT_STAGNATION_PATIENCE == 4

    def test_converged_reports_reason_trend_and_history(self, convergence_assignment: dict):
        payload = convergence_assignment
        assert payload["converged"] is True
        assert payload["stopped_reason"] == "converged"
        assert payload["overflow_trend"][-1] == 0.0
        assert len(payload["overflow_trend"]) == payload["iterations"]
        assert len(payload["iteration_history"]) == payload["iterations"]
        assert payload["iteration_history"][0]["iteration"] == 0
        assert payload["iteration_history"][0]["pres_fac"] == pytest.approx(1.0)
        assert payload["iteration_history"][-1]["total_overflow"] == 0.0
        assert payload["iteration_history"][-1]["subnets_total"] == (
            len(payload["subnets"]) + len(payload["unrouted"])
        )

    def test_max_iterations_stop_reason(self, oversubscribed_board: Path):
        payload = _assign(
            oversubscribed_board,
            nets=_CONVERGENCE_NETS,
            max_iterations=1,
            history_growth=0.0,
            pres_fac_init=0.0,
            pres_fac_mult=1.0,
        )
        assert payload["converged"] is False
        assert payload["iterations"] == 1
        assert payload["stopped_reason"] == "max_iterations"
        assert len(payload["overflow_trend"]) == 1
        assert payload["overflow_trend"][0] == pytest.approx(payload["total_overflow"])
        assert len(payload["iteration_history"]) == 1

    def test_default_stagnation_stops_before_max_iterations(self, residual_board: Path):
        payload = _assign(residual_board, nets=_RESIDUAL_NETS, max_iterations=30)
        assert payload["converged"] is False
        assert payload["stopped_reason"] == "stagnant"
        assert payload["iterations"] == 6
        assert payload["iterations"] < 30
        assert len(payload["overflow_trend"]) == payload["iterations"]
        assert len(payload["iteration_history"]) == payload["iterations"]
        # No strict improvement across the final stagnation_patience iterations.
        best_before_tail = min(payload["overflow_trend"][:-4])
        assert all(value >= best_before_tail for value in payload["overflow_trend"][-4:])
        assert payload["iteration_history"][-1]["iteration"] == payload["iterations"] - 1

    def test_stagnation_patience_is_configurable(self, residual_board: Path):
        payload = _assign(
            residual_board,
            nets=_RESIDUAL_NETS,
            max_iterations=30,
            stagnation_patience=2,
        )
        assert payload["stopped_reason"] == "stagnant"
        assert payload["iterations"] == 4
        assert len(payload["overflow_trend"]) == 4

    def test_no_subnets_is_converged_with_empty_trend(self):
        payload = _assign(_INTEGRATION_FIXTURE, nets=["NET_A"], max_iterations=1)
        assert payload["converged"] is True
        assert payload["stopped_reason"] == "converged"
        assert payload["overflow_trend"] == []
        assert payload["iteration_history"] == []

    @pytest.mark.parametrize("value", [0, -1, True, False, 1.5, "3", None])
    def test_stagnation_patience_rejects_invalid_values(self, value):
        with pytest.raises(ValueError, match="stagnation_patience"):
            assign_subnets(
                str(_INTEGRATION_FIXTURE),
                track_width_mm=0.25,
                clearance_mm=0.2,
                stagnation_patience=value,
            )


# ---------------------------------------------------------------------------
# Schedule observability
# ---------------------------------------------------------------------------


class TestSchedule:
    def test_constant_multiplier_keeps_pres_fac_at_init(self, residual_board: Path):
        payload = _assign(
            residual_board,
            nets=_RESIDUAL_NETS,
            max_iterations=5,
            pres_fac_init=1.0,
            pres_fac_mult=1.0,
        )
        assert payload["iterations"] == 5
        assert payload["pres_fac_final"] == pytest.approx(1.0, rel=1e-12)

    def test_default_schedule_hits_the_cap(self, residual_assignment: dict):
        assert residual_assignment["pres_fac_final"] == pytest.approx(100.0, rel=1e-12)

    def test_one_iteration_uses_pres_fac_init(self, oversubscribed_board: Path):
        payload = _assign(oversubscribed_board, nets=_CONVERGENCE_NETS, max_iterations=1)
        assert payload["iterations"] == 1
        assert payload["pres_fac_final"] == pytest.approx(1.0, rel=1e-12)

    def test_constant_small_init_does_not_converge_where_defaults_do(
        self, oversubscribed_board: Path
    ):
        default = _assign(oversubscribed_board, nets=_CONVERGENCE_NETS, max_iterations=2)
        constant = _assign(
            oversubscribed_board,
            nets=_CONVERGENCE_NETS,
            max_iterations=2,
            pres_fac_init=0.0,
            pres_fac_mult=1.0,
        )
        assert default["converged"] is True
        assert default["total_overflow"] == 0.0
        assert default["pres_fac_final"] == pytest.approx(1.3, rel=1e-12)
        assert constant["converged"] is False
        assert constant["total_overflow"] > 0.0
        assert constant["pres_fac_final"] == 0.0


# ---------------------------------------------------------------------------
# Criterion 3 — zero-capacity edges are never used
# ---------------------------------------------------------------------------


class TestZeroCapacity:
    def test_no_guide_uses_a_zero_capacity_edge(
        self, convergence_assignment: dict, oversubscribed_board: Path
    ):
        payload = convergence_assignment
        capacities = _capacity_map(payload["congestion_map"])
        assert any(capacity <= 0.0 for capacity in capacities.values())

        model = build_world_model(str(oversubscribed_board))
        graph = _SearchGraph(
            payload["congestion_map"],
            model,
            clearance_mm=_CLEARANCE,
            via_diameter_mm=_VIA_DIAMETER,
            pitch_mm=_PITCH,
            history_growth=0.5,
        )
        assert all(capacity > 0.0 for capacity in graph.capacity.values())

        for subnet in payload["subnets"]:
            path = subnet["path"]
            for before, after in zip(path, path[1:]):
                if before["layer"] != after["layer"]:
                    continue
                a = (before["col"], before["row"])
                b = (after["col"], after["row"])
                if b < a:
                    a, b = b, a
                assert capacities[(before["layer"], a, b)] > 0.0


# ---------------------------------------------------------------------------
# Criterion 4 — via legality re-checked independently
# ---------------------------------------------------------------------------


class TestViaLegality:
    def test_every_emitted_via_satisfies_the_coarse_clearance(
        self, multilayer_assignment: dict, oversubscribed_board: Path
    ):
        payload = multilayer_assignment
        vias = [via for subnet in payload["subnets"] for via in subnet["vias"]]
        assert vias, "the multi-layer net must emit at least one via"

        congestion = payload["congestion_map"]
        layers = list(congestion["layers"])
        layer_index = {layer: index for index, layer in enumerate(layers)}
        origin_x, origin_y = congestion["origin"]
        pitch = congestion["pitch_mm"]
        model = build_world_model(str(oversubscribed_board))

        for via in vias:
            lower = min(layer_index[via["from_layer"]], layer_index[via["to_layer"]])
            upper = max(layer_index[via["from_layer"]], layer_index[via["to_layer"]])
            x = origin_x + (via["col"] + 0.5) * pitch
            y = origin_y + (via["row"] + 0.5) * pitch
            for layer in layers[lower : upper + 1]:
                shapes = [obstacle.shape.buffer(_CLEARANCE) for obstacle in model.on_layer(layer)]
                blocked = unary_union(shapes) if shapes else Polygon()
                if blocked.is_empty:
                    continue
                assert blocked.distance(Point(x, y)) >= _VIA_DIAMETER / 2.0 - 1e-9


# ---------------------------------------------------------------------------
# Criterion 5 — path contiguity and endpoint regions
# ---------------------------------------------------------------------------


class TestPathInvariants:
    @pytest.mark.parametrize("fixture_name", ["multilayer", "convergence"])
    def test_paths_are_contiguous_and_land_in_endpoint_regions(
        self,
        fixture_name: str,
        request: pytest.FixtureRequest,
        oversubscribed_board: Path,
    ):
        payload = request.getfixturevalue(f"{fixture_name}_assignment")
        congestion = payload["congestion_map"]
        bboxes = _region_bboxes(congestion)
        data = load_pcb(str(oversubscribed_board))

        for subnet in payload["subnets"]:
            path = subnet["path"]
            assert path
            for before, after in zip(path, path[1:]):
                if before["layer"] == after["layer"]:
                    distance = abs(after["col"] - before["col"]) + abs(after["row"] - before["row"])
                    assert distance == 1
                    continue
                assert (before["col"], before["row"]) == (
                    after["col"],
                    after["row"],
                )
                assert any(
                    via["col"] == after["col"]
                    and via["row"] == after["row"]
                    and via["from_layer"] == before["layer"]
                    and via["to_layer"] == after["layer"]
                    for via in subnet["vias"]
                )

            for endpoint, node in (("from", path[0]), ("to", path[-1])):
                center = _find_pad_center(data, subnet[endpoint]["ref"], subnet[endpoint]["pad"])
                assert center is not None
                bbox = bboxes[(node["layer"], node["col"], node["row"])]
                assert bbox[0] <= center[0] <= bbox[2]
                assert bbox[1] <= center[1] <= bbox[3]

        if fixture_name == "multilayer":
            assert any(subnet["vias"] for subnet in payload["subnets"])


# ---------------------------------------------------------------------------
# Cost model — zero-usage path cost is hand-computable from the payload
# ---------------------------------------------------------------------------


class TestCostModel:
    def test_vcc_base_cost_with_present_factor_disabled_is_32(self):
        payload = _assign(
            _INTEGRATION_FIXTURE,
            nets=["VCC"],
            max_iterations=1,
            pres_fac_init=0.0,
        )
        subnet = payload["subnets"][0]
        moves = len(subnet["path"]) - 1
        expected = moves * _PITCH + len(subnet["vias"]) * _VIA_PENALTY
        assert moves == 32
        assert subnet["cost"] == pytest.approx(32.0, rel=1e-12)
        assert subnet["cost"] == pytest.approx(expected, rel=1e-12)

    def test_vcc_default_cost_charges_its_low_capacity_pad_edge(self):
        payload = _assign(_INTEGRATION_FIXTURE, nets=["VCC"], max_iterations=1)
        subnet = payload["subnets"][0]
        capacities = _capacity_map(payload["congestion_map"])
        expected = 0.0
        for before, after in zip(subnet["path"], subnet["path"][1:]):
            if before["layer"] != after["layer"]:
                expected += _VIA_PENALTY
                continue
            a = (before["col"], before["row"])
            b = (after["col"], after["row"])
            if b < a:
                a, b = b, a
            capacity = capacities[(before["layer"], a, b)]
            # Usage is zero and history is zero on this single first pass.
            overflow_self = max(0.0, 1.0 - capacity)
            expected += _PITCH * (1.0 + overflow_self)
        assert len(subnet["path"]) - 1 == 32
        # One pad-adjacent boundary has capacity 0.2222..., so the new
        # `+ 1` makes its present factor 1.7777... and the total 32.7777...
        # (read from the capacity map and hand-checked).
        assert expected == pytest.approx(32.77777777777777, rel=1e-12)
        assert subnet["cost"] == pytest.approx(expected, rel=1e-12)

    def test_gnd_uncongested_path_stays_at_one_pitch_per_step(self):
        payload = _assign(_INTEGRATION_FIXTURE, nets=["GND"], max_iterations=1)
        subnet = payload["subnets"][0]
        capacities = _capacity_map(payload["congestion_map"])
        region_moves = 0
        vias = 0
        for before, after in zip(subnet["path"], subnet["path"][1:]):
            if before["layer"] != after["layer"]:
                vias += 1
                continue
            region_moves += 1
            a = (before["col"], before["row"])
            b = (after["col"], after["row"])
            if b < a:
                a, b = b, a
            assert capacities[(before["layer"], a, b)] > 1.0
        assert subnet["cost"] == pytest.approx(
            region_moves * _PITCH + vias * _VIA_PENALTY, rel=1e-12
        )
        assert subnet["cost"] == pytest.approx(51.0, rel=1e-12)


class TestProgressCallback:
    def test_progress_none_matches_noop_callback(self):
        without = _assign(_INTEGRATION_FIXTURE, nets=["VCC"], max_iterations=1)
        with_noop = _assign(
            _INTEGRATION_FIXTURE,
            nets=["VCC"],
            max_iterations=1,
            progress=lambda _update: None,
        )
        assert json.dumps(without, sort_keys=True) == json.dumps(with_noop, sort_keys=True)

    def test_progress_sequence_and_unrouted_definition(self, oversubscribed_board: Path):
        updates: list[dict] = []
        payload = _assign(
            oversubscribed_board,
            nets=["SEALED"],
            max_iterations=1,
            progress=updates.append,
        )
        assert updates[0] == {
            "iteration": -1,
            "total_overflow": 0.0,
            "subnets_done": 0,
            "subnets_total": 1,
        }
        assert [update["iteration"] for update in updates] == [-1, 0]
        assert updates[-1]["subnets_done"] == 0
        assert updates[-1]["subnets_total"] == 1
        assert payload["subnets"] == []
        assert len(payload["unrouted"]) == 1

    def test_progress_once_pre_iteration_and_once_per_iteration(self):
        updates: list[dict] = []
        payload = _assign(
            _INTEGRATION_FIXTURE,
            nets=["VCC"],
            max_iterations=3,
            progress=updates.append,
        )
        assert len(updates) == payload["iterations"] + 1
        assert [update["iteration"] for update in updates] == [-1] + list(
            range(payload["iterations"])
        )
        assert all(update["subnets_total"] == 1 for update in updates)
        assert updates[-1]["subnets_done"] == 1


class TestSuppliedCongestionMap:
    @pytest.mark.parametrize(
        ("key", "mismatch"),
        [
            ("pitch_mm", 2.0),
            ("track_width_mm", 0.3),
            ("clearance_mm", 0.3),
        ],
    )
    def test_mismatch_is_rejected_naming_key_and_values(self, key, mismatch):
        congestion_map = {
            "pitch_mm": 1.0,
            "track_width_mm": 0.25,
            "clearance_mm": 0.2,
        }
        kwargs = {
            "pitch_mm": 1.0,
            "track_width_mm": 0.25,
            "clearance_mm": 0.2,
            "congestion_map": congestion_map,
        }
        kwargs[key] = mismatch
        with pytest.raises(ValueError) as excinfo:
            assign_subnets("unused", **kwargs)
        message = str(excinfo.value)
        assert key in message
        assert str(congestion_map[key]) in message
        assert str(mismatch) in message

    def test_supplied_map_is_used_without_rebuild(self, monkeypatch):
        from kcaa.router import global_route

        congestion_map = build_congestion_map(
            str(_INTEGRATION_FIXTURE),
            track_width_mm=0.25,
            clearance_mm=0.2,
        )
        monkeypatch.setattr(
            global_route,
            "build_congestion_map",
            lambda *args, **kwargs: pytest.fail(
                "assign_subnets rebuilt the supplied congestion map"
            ),
        )
        payload = assign_subnets(
            str(_INTEGRATION_FIXTURE),
            nets=["VCC"],
            track_width_mm=0.25,
            clearance_mm=0.2,
            congestion_map=congestion_map,
            max_iterations=1,
        )
        assert payload["congestion_map"] is congestion_map


class TestRegionConflictAvoidance:
    def test_crossing_nets_are_routed_to_distinct_region_cells(self, tmp_path: Path):
        text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
        body = [
            _footprint("X20", [_pad(1, 30, 24, "XA"), _pad(2, 50, 24, "XA")]),
            _footprint("X21", [_pad(1, 40, 22, "XB"), _pad(2, 40, 26, "XB")]),
        ]
        board = tmp_path / "crossing.kicad_pcb"
        board.write_text(text[:-1] + "\n" + "\n".join(body) + "\n)\n", encoding="utf-8")
        shutil.copy(
            _INTEGRATION_FIXTURE.with_suffix(".kicad_pro"),
            board.with_suffix(".kicad_pro"),
        )
        payload = assign_subnets(
            str(board),
            nets=["XA", "XB"],
            pitch_mm=_PITCH,
            track_width_mm=_TRACK_WIDTH,
            clearance_mm=_CLEARANCE,
            max_iterations=10,
            avoid_region_conflicts=True,
        )
        assert payload["all_routed"] is True
        assert payload["unrouted"] == []
        assert len(payload["subnets"]) == 2
        cells_by_net: dict[str, set[tuple[str, int, int]]] = {}
        for subnet in payload["subnets"]:
            cells_by_net[subnet["net"]] = {
                (node["layer"], node["col"], node["row"]) for node in subnet["path"]
            }
        assert cells_by_net["XA"].isdisjoint(cells_by_net["XB"])

    def test_shared_endpoint_region_cell_does_not_block_convergence(self, tmp_path: Path):
        text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
        body = [
            _footprint("X30", [_pad(1, 40.0, 24.0, "XC"), _pad(2, 50.0, 24.0, "XC")]),
            _footprint("X31", [_pad(1, 40.4, 24.4, "XD"), _pad(2, 50.0, 26.0, "XD")]),
        ]
        board = tmp_path / "shared_endpoint.kicad_pcb"
        board.write_text(text[:-1] + "\n" + "\n".join(body) + "\n)\n", encoding="utf-8")
        shutil.copy(
            _INTEGRATION_FIXTURE.with_suffix(".kicad_pro"),
            board.with_suffix(".kicad_pro"),
        )
        payload = assign_subnets(
            str(board),
            nets=["XC", "XD"],
            pitch_mm=_PITCH,
            track_width_mm=_TRACK_WIDTH,
            clearance_mm=_CLEARANCE,
            max_iterations=10,
            avoid_region_conflicts=True,
        )
        assert payload["all_routed"] is True
        assert payload["unrouted"] == []
        assert len(payload["subnets"]) == 2
        assert payload["total_overflow"] == 0.0
        assert payload["converged"] is True
        assert payload["iterations"] == 1

    def test_other_net_interior_traversal_of_endpoint_cell_is_avoided(self, tmp_path: Path):
        text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
        body = [
            _footprint("X40", [_pad(1, 40.5, 24.5, "XA"), _pad(2, 40.5, 30.5, "XA")]),
            _footprint("X41", [_pad(1, 35.5, 24.5, "XB"), _pad(2, 45.5, 24.5, "XB")]),
        ]
        board = tmp_path / "endpoint_block.kicad_pcb"
        board.write_text(text[:-1] + "\n" + "\n".join(body) + "\n)\n", encoding="utf-8")
        shutil.copy(
            _INTEGRATION_FIXTURE.with_suffix(".kicad_pro"),
            board.with_suffix(".kicad_pro"),
        )

        def path_cells(payload: dict, net: str) -> list[tuple[str, int, int]]:
            subnet = next(item for item in payload["subnets"] if item["net"] == net)
            return [(node["layer"], node["col"], node["row"]) for node in subnet["path"]]

        endpoint_cell = ("F.Cu", 20, 4)
        baseline = assign_subnets(
            str(board),
            nets=["XA", "XB"],
            pitch_mm=_PITCH,
            track_width_mm=_TRACK_WIDTH,
            clearance_mm=_CLEARANCE,
            max_iterations=1,
        )
        assert endpoint_cell in path_cells(baseline, "XA")
        assert endpoint_cell in path_cells(baseline, "XB")[1:-1]

        negotiated = assign_subnets(
            str(board),
            nets=["XA", "XB"],
            pitch_mm=_PITCH,
            track_width_mm=_TRACK_WIDTH,
            clearance_mm=_CLEARANCE,
            max_iterations=10,
            avoid_region_conflicts=True,
        )
        assert negotiated["all_routed"] is True
        assert negotiated["unrouted"] == []
        assert negotiated["total_overflow"] == 0.0
        assert negotiated["converged"] is True
        xa_cells = path_cells(negotiated, "XA")
        xb_cells = path_cells(negotiated, "XB")
        assert endpoint_cell in xa_cells
        assert endpoint_cell not in xb_cells
        assert set(xa_cells).isdisjoint(xb_cells)

    def test_avoid_region_conflicts_rejects_non_bool(self):
        with pytest.raises(ValueError, match="avoid_region_conflicts"):
            assign_subnets(
                str(_INTEGRATION_FIXTURE),
                track_width_mm=0.25,
                clearance_mm=0.2,
                avoid_region_conflicts="yes",
            )


class TestGuideTranslation:
    def test_mm_anchors_are_hand_derived_from_origin_and_pitch(self):
        congestion_map = {"origin": [20.0, 20.0], "pitch_mm": 1.0}
        subnet = {
            "path": [
                {"layer": "F.Cu", "col": 0, "row": 0},
                {"layer": "F.Cu", "col": 1, "row": 0},
                {"layer": "B.Cu", "col": 1, "row": 0},
                {"layer": "B.Cu", "col": 1, "row": 1},
                {"layer": "B.Cu", "col": 2, "row": 1},
            ]
        }
        assert guide_to_waypoints(subnet, congestion_map) == [
            {
                "kind": "via",
                "pos": [21.5, 20.5],
                "to_layer": "B.Cu",
                "tol_mm": 0.25,
            },
            {
                "kind": "waypoint",
                "pos": [21.5, 21.5],
                "tol_mm": 0.25,
            },
        ]

    def test_straight_run_is_anchored_at_every_interior_region(self):
        congestion_map = {"origin": [20.0, 20.0], "pitch_mm": 1.0}
        subnet = {
            "path": [
                {"layer": "F.Cu", "col": 0, "row": 0},
                {"layer": "F.Cu", "col": 1, "row": 0},
                {"layer": "F.Cu", "col": 2, "row": 0},
                {"layer": "F.Cu", "col": 3, "row": 0},
            ]
        }
        assert guide_to_waypoints(subnet, congestion_map) == [
            {"kind": "waypoint", "pos": [21.5, 20.5], "tol_mm": 0.25},
            {"kind": "waypoint", "pos": [22.5, 20.5], "tol_mm": 0.25},
        ]

    def test_two_node_guide_has_no_waypoints(self):
        congestion_map = {"origin": [20.0, 20.0], "pitch_mm": 1.0}
        subnet = {
            "path": [
                {"layer": "F.Cu", "col": 0, "row": 0},
                {"layer": "F.Cu", "col": 1, "row": 0},
            ]
        }
        assert guide_to_waypoints(subnet, congestion_map) == []

    def test_two_node_cross_layer_guide_has_one_via(self):
        congestion_map = {"origin": [20.0, 20.0], "pitch_mm": 1.0}
        subnet = {
            "path": [
                {"layer": "F.Cu", "col": 0, "row": 0},
                {"layer": "In1.Cu", "col": 1, "row": 0},
            ]
        }
        assert guide_to_waypoints(subnet, congestion_map) == [
            {
                "kind": "via",
                "pos": [21.5, 20.5],
                "to_layer": "In1.Cu",
                "tol_mm": 0.25,
            }
        ]

    def test_zero_tolerance_pins_the_same_anchors(self):
        congestion_map = {"origin": [20.0, 20.0], "pitch_mm": 1.0}
        subnet = {
            "path": [
                {"layer": "F.Cu", "col": 0, "row": 0},
                {"layer": "F.Cu", "col": 1, "row": 0},
                {"layer": "F.Cu", "col": 1, "row": 1},
                {"layer": "F.Cu", "col": 2, "row": 1},
            ]
        }
        assert guide_to_waypoints(subnet, congestion_map, tol_mm=0.0) == [
            {
                "kind": "waypoint",
                "pos": [21.5, 20.5],
                "tol_mm": 0.0,
            },
            {
                "kind": "waypoint",
                "pos": [21.5, 21.5],
                "tol_mm": 0.0,
            },
        ]


class TestHistoryCarryOver:
    def test_supplied_history_is_preserved_in_the_result(self):
        congestion_map = build_congestion_map(
            str(_INTEGRATION_FIXTURE),
            track_width_mm=0.25,
            clearance_mm=0.2,
        )
        layer = next(iter(congestion_map["layers"]))
        edge = next(
            edge for edge in congestion_map["layers"][layer]["edges"] if edge["capacity"] > 0.0
        )
        carried = {
            "layer": layer,
            "a": edge["a"],
            "b": edge["b"],
            "value": 123.0,
        }
        payload = assign_subnets(
            str(_INTEGRATION_FIXTURE),
            nets=["VCC"],
            track_width_mm=0.25,
            clearance_mm=0.2,
            congestion_map=congestion_map,
            history=[carried],
            max_iterations=1,
        )
        matching = [
            entry
            for entry in payload["history"]
            if entry["layer"] == layer and entry["a"] == edge["a"] and entry["b"] == edge["b"]
        ]
        assert matching
        assert matching[0]["value"] >= 123.0


class TestCongestionAwareDecomposition:
    def test_congested_corridor_changes_the_mst_edges(self, tmp_path: Path, monkeypatch):
        # Disable the Steiner step: this test proves capacity-aware *MST*
        # edge selection, so a synthetic endpoint must not be what differs.
        monkeypatch.setattr(global_route, "_steiner_subnets", lambda *args, **kwargs: None)
        text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
        pads = [
            _pad(index, x, y, "GRID")
            for index, (x, y) in enumerate(((30, 30), (40, 30), (30, 40), (40, 40)), 1)
        ]
        board = tmp_path / "decomposition.kicad_pcb"
        board.write_text(
            text[:-1] + "\n" + _footprint("X10", pads) + _zone("F.Cu", 34, 29.5, 36, 30.5) + ")\n",
            encoding="utf-8",
        )
        shutil.copy(
            _INTEGRATION_FIXTURE.with_suffix(".kicad_pro"),
            board.with_suffix(".kicad_pro"),
        )
        congestion_map = build_congestion_map(str(board), track_width_mm=0.25, clearance_mm=0.2)
        data = load_pcb(str(board))
        layers = list(congestion_map["layers"])
        all_pads = _collect_pads(data, {name: index for index, name in enumerate(layers)})
        grid_pads = [pad for pad in all_pads if pad.net == "GRID"]
        assert len(grid_pads) == 4

        plain = build_subnets(grid_pads, ["GRID"])
        aware = build_subnets(grid_pads, ["GRID"], congestion_map)
        assert all(not pad.synthetic for subnet in plain + aware for pad in (subnet.a, subnet.b))
        plain_keys = {(subnet.a.name, subnet.b.name) for subnet in plain}
        aware_keys = {(subnet.a.name, subnet.b.name) for subnet in aware}
        assert plain_keys != aware_keys

        reversed_aware = build_subnets(list(reversed(grid_pads)), ["GRID"], congestion_map)
        assert {(subnet.a.name, subnet.b.name) for subnet in reversed_aware} == aware_keys

    def test_partial_capacity_flips_the_kruskal_order(self, tmp_path: Path, monkeypatch):
        # Same MST-only proof as above: the flips are Kruskal's, not Steiner's.
        monkeypatch.setattr(global_route, "_steiner_subnets", lambda *args, **kwargs: None)
        text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
        pads = [
            _pad(index, x, y, "GRID")
            for index, (x, y) in enumerate(((30, 30), (40, 30), (30, 40), (40, 40)), 1)
        ]
        board = tmp_path / "partial.kicad_pcb"
        board.write_text(
            text[:-1]
            + "\n"
            + _footprint("X11", pads)
            + _zone("F.Cu", 34.5, 29.8, 35.5, 30.2)
            + ")\n",
            encoding="utf-8",
        )
        congestion_map = build_congestion_map(str(board), track_width_mm=0.25, clearance_mm=0.2)
        data = load_pcb(str(board))
        layers = list(congestion_map["layers"])
        all_pads = _collect_pads(data, {name: index for index, name in enumerate(layers)})
        grid_pads = [pad for pad in all_pads if pad.net == "GRID"]

        affected = [
            edge
            for edge in congestion_map["layers"]["F.Cu"]["edges"]
            if edge["a"] == [14, 10] and edge["b"] == [15, 10]
        ]
        assert affected
        capacity = affected[0]["capacity"]
        assert 0.0 < capacity < 2.0

        plain = build_subnets(grid_pads, ["GRID"])
        aware = build_subnets(grid_pads, ["GRID"], congestion_map)
        assert all(not pad.synthetic for subnet in plain + aware for pad in (subnet.a, subnet.b))
        assert {(subnet.a.name, subnet.b.name) for subnet in plain} != {
            (subnet.a.name, subnet.b.name) for subnet in aware
        }


# ---------------------------------------------------------------------------
# Criterion 6 — subnet decomposition
# ---------------------------------------------------------------------------


class TestSubnetCount:
    def test_same_number_pads_collapse_to_one_logical_pin_and_never_self_pair(self):
        fixture = (
            Path(__file__).resolve().parents[1]
            / "tools"
            / "fixtures"
            / "global_route_self_pair.kicad_pcb"
        )
        data = load_pcb(str(fixture))
        pads = _collect_pads(data, {"F.Cu": 0, "B.Cu": 1})
        keys = [(pad.ref, pad.name) for pad in pads]
        assert len(keys) == len(set(keys))
        assert keys.count(("H1", "1")) == 1
        assert keys.count(("J11", "6")) == 1
        assert ("H1", "1") in keys
        assert {pad.net for pad in pads if pad.ref == "H1"} == {"GND"}

        duplicate_a = _Pad("X", "1", (10.0, 10.0), ("F.Cu",), "N")
        duplicate_b = _Pad("X", "1", (10.0, 10.0), ("F.Cu",), "N")
        other = _Pad("Y", "1", (20.0, 10.0), ("F.Cu",), "N")
        subnets = build_subnets([duplicate_a, duplicate_b, other], ["N"])
        assert len(subnets) == 1
        assert all(subnet.a.endpoint_key != subnet.b.endpoint_key for subnet in subnets)

    def test_nets_none_covers_every_multi_pad_net(self):
        payload = _assign(_INTEGRATION_FIXTURE, nets=None, max_iterations=1)
        routed = {subnet["net"] for subnet in payload["subnets"]}
        unrouted = {subnet["net"] for subnet in payload["unrouted"]}
        assert routed | unrouted == {"GND", "VCC"}
        assert len(payload["subnets"]) + len(payload["unrouted"]) == 2
        assert payload["net_selection"] == "all_multi_pad_nets"

    def test_netless_npth_pads_are_ignored_by_collection_and_selection(self):
        fixture = _UNIT_DIR / "tools" / "fixtures" / "global_route_netless_npth.kicad_pcb"
        data = load_pcb(str(fixture))
        pads = _collect_pads(data, {"F.Cu": 0, "B.Cu": 1})
        assert {pad.ref for pad in pads} == {"R1", "R2"}
        assert all(pad.net.strip() for pad in pads)
        assert _select_nets(pads, None) == ["GND", "SIG"]
        with pytest.raises(ValueError, match=r"unknown net ''"):
            _select_nets(pads, [""])

    def test_blank_net_pads_are_defensively_skipped(self):
        blank = [
            _Pad("H1", "", (5.0, 5.0), ("F.Cu",), ""),
            _Pad("H2", "", (45.0, 5.0), ("F.Cu",), ""),
            _Pad("H3", "", (5.0, 25.0), ("F.Cu",), "   "),
            _Pad("H4", "", (45.0, 25.0), ("F.Cu",), "\t"),
        ]
        real = [
            _Pad("R1", "1", (20.0, 10.0), ("F.Cu",), "SIG"),
            _Pad("R2", "1", (30.0, 10.0), ("F.Cu",), "SIG"),
        ]
        assert _select_nets(blank, None) == []
        assert _logical_pads(blank) == []
        assert build_subnets(blank, [""]) == []
        assert build_subnets(blank + real, ["", "SIG"]) == build_subnets(real, ["SIG"])
        with pytest.raises(ValueError, match=r"unknown net ''"):
            _select_nets(blank + real, [""])
        assert _select_nets(blank + real, None) == ["SIG"]

    def test_one_pad_net_yields_no_subnet(self):
        payload = _assign(_INTEGRATION_FIXTURE, nets=["NET_A"], max_iterations=1)
        assert payload["subnets"] == []
        assert payload["unrouted"] == []
        assert payload["converged"] is True
        assert payload["total_overflow"] == 0.0
        assert payload["iterations"] == 0
        assert payload["pres_fac_final"] == pytest.approx(1.0, rel=1e-12)
        assert payload["net_selection"] == "explicit"

    def test_collinear_three_pad_net_yields_two_mst_subnets(self, oversubscribed_board: Path):
        # CH4's pads share one row, so the Hanan grid collapses onto that
        # line and no Steiner point can exist: the count is the MST n-1.
        payload = _assign(oversubscribed_board, nets=["CH4"], max_iterations=1)
        assert len(payload["subnets"]) + len(payload["unrouted"]) == 2
        assert {subnet["net"] for subnet in payload["subnets"]} <= {"CH4"}
        assert {subnet["net"] for subnet in payload["unrouted"]} <= {"CH4"}
        assert all(
            subnet[side]["ref"] != "#steiner"
            for subnet in payload["subnets"]
            for side in ("from", "to")
        )


class _TinyGraph:
    """Minimal graph for the Dijkstra tie-break test: two equal-cost routes."""

    def __init__(self) -> None:
        self.nodes = {
            (0, 0, 0),
            (0, 1, 0),
            (0, 0, 1),
            (0, 1, 1),
        }
        self.capacity = {}
        for a, b in (
            ((0, 0), (1, 0)),
            ((0, 1), (1, 1)),
            ((0, 0), (0, 1)),
            ((1, 0), (1, 1)),
        ):
            self.capacity[(0, a, b)] = 1.0
        self.usage = dict.fromkeys(self.capacity, 0)
        self.history = dict.fromkeys(self.capacity, 0.0)
        self.via_targets = {}
        self.layer_names = ("F.Cu",)

    def edge_id(self, layer_index, a, b):
        if b < a:
            a, b = b, a
        return (layer_index, a, b)

    def move_cost(self, edge_id):
        return 1.0

    def node_present(self, node):
        return 1.0


# ---------------------------------------------------------------------------
# Criterion 7 — determinism
# ---------------------------------------------------------------------------


class TestDeterminism:
    def test_two_identical_runs_are_byte_identical(self, oversubscribed_board: Path):
        first = _assign(oversubscribed_board, nets=_CONVERGENCE_NETS, max_iterations=2)
        second = _assign(oversubscribed_board, nets=_CONVERGENCE_NETS, max_iterations=2)
        assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)

        edge_keys = [
            (edge["layer"], tuple(edge["a"]), tuple(edge["b"])) for edge in first["overflow_edges"]
        ]
        assert edge_keys == sorted(edge_keys)

    def test_equal_cost_paths_resolve_by_the_node_key(self):
        graph = _TinyGraph()
        path = _find_path(
            graph,
            ((0, 0, 0),),
            frozenset({(0, 1, 1)}),
            None,
            via_penalty_mm=2.0,
        )
        assert path is not None
        assert [(col, row) for _layer, col, row in path.nodes] == [
            (0, 0),
            (0, 1),
            (1, 1),
        ]


# ---------------------------------------------------------------------------
# Criterion 8 — read-only
# ---------------------------------------------------------------------------


class TestReadOnly:
    def test_board_hash_mtime_and_siblings_are_unchanged(self):
        board = _INTEGRATION_FIXTURE
        before_hash = hashlib.sha256(board.read_bytes()).hexdigest()
        before_mtime = board.stat().st_mtime_ns
        before_names = {path.name for path in board.parent.iterdir()}

        _assign(board, nets=["VCC"], max_iterations=1)

        assert hashlib.sha256(board.read_bytes()).hexdigest() == before_hash
        assert board.stat().st_mtime_ns == before_mtime
        assert {path.name for path in board.parent.iterdir()} == before_names
        assert not list(board.parent.glob(board.name + ".*"))


# ---------------------------------------------------------------------------
# Criterion 9 — cancellation
# ---------------------------------------------------------------------------


class _CancelAtIteration(CancelToken):
    """Raise on the Nth iteration-loop checkpoint (not the map checkpoints)."""

    def __init__(self, iteration: int) -> None:
        super().__init__()
        self._iteration = iteration
        self._seen = 0

    def check(self, where: str = "") -> None:
        self._checks += 1
        if where != "global-route":
            return
        self._seen += 1
        if self._seen >= self._iteration:
            raise RouteCancelled(where)


class TestCancellation:
    def test_pre_cancelled_token_raises(self, oversubscribed_board: Path):
        token = CancelToken()
        token.cancel()
        with pytest.raises(RouteCancelled):
            _assign(oversubscribed_board, nets=["CH1"], cancel=token)

    def test_token_cancelled_after_first_iteration_raises(self, oversubscribed_board: Path):
        token = _CancelAtIteration(2)
        with pytest.raises(RouteCancelled):
            _assign(
                oversubscribed_board,
                nets=_CONVERGENCE_NETS,
                max_iterations=10,
                cancel=token,
            )
        assert token._seen == 2


# ---------------------------------------------------------------------------
# Criterion 10 — validation
# ---------------------------------------------------------------------------

_INVALID_POSITIVE = [0, -1.0, True, "1.0", float("nan"), float("inf")]
_INVALID_NON_NEGATIVE = [-1.0, True, "1.0", float("nan"), float("inf")]


class TestValidation:
    @pytest.mark.parametrize(
        "name",
        [
            "pitch_mm",
            "track_width_mm",
            "clearance_mm",
            "via_diameter_mm",
            "via_penalty_mm",
        ],
    )
    @pytest.mark.parametrize("value", _INVALID_POSITIVE)
    def test_positive_float_knobs_reject_invalid_values(self, name, value):
        kwargs = {
            "pitch_mm": 1.0,
            "track_width_mm": 0.25,
            "clearance_mm": 0.2,
            "via_diameter_mm": 0.6,
            "via_penalty_mm": 2.0,
        }
        kwargs[name] = value
        with pytest.raises(ValueError, match=name):
            assign_subnets(str(_INTEGRATION_FIXTURE), **kwargs)

    @pytest.mark.parametrize("name", ["history_growth", "pres_fac_init", "pres_fac_cap"])
    @pytest.mark.parametrize("value", _INVALID_NON_NEGATIVE)
    def test_non_negative_float_knobs_reject_invalid_values(self, name, value):
        kwargs = {"track_width_mm": 0.25, "clearance_mm": 0.2}
        kwargs[name] = value
        with pytest.raises(ValueError, match=name):
            assign_subnets(str(_INTEGRATION_FIXTURE), **kwargs)

    @pytest.mark.parametrize("value", [0.0, 0.5, -1.0, True, "1.3", float("nan"), float("inf")])
    def test_pres_fac_mult_rejects_values_below_one(self, value):
        with pytest.raises(ValueError, match="pres_fac_mult"):
            assign_subnets(
                str(_INTEGRATION_FIXTURE),
                track_width_mm=0.25,
                clearance_mm=0.2,
                pres_fac_mult=value,
            )

    @pytest.mark.parametrize("value", [0.4, 1.1])
    def test_pitch_outside_issue_range_is_rejected(self, value):
        with pytest.raises(ValueError, match="pitch_mm"):
            assign_subnets(
                str(_INTEGRATION_FIXTURE),
                pitch_mm=value,
                track_width_mm=0.25,
                clearance_mm=0.2,
            )

    @pytest.mark.parametrize("value", [0, -1, True, 1.5, "3"])
    def test_max_iterations_rejects_invalid_values(self, value):
        with pytest.raises(ValueError, match="max_iterations"):
            assign_subnets(
                str(_INTEGRATION_FIXTURE),
                track_width_mm=0.25,
                clearance_mm=0.2,
                max_iterations=value,
            )

    def test_unknown_net_is_an_error_naming_the_net(self):
        with pytest.raises(ValueError, match="NOPE"):
            assign_subnets(
                str(_INTEGRATION_FIXTURE),
                nets=["NOPE"],
                track_width_mm=0.25,
                clearance_mm=0.2,
                max_iterations=1,
            )

    def test_zero_schedule_and_history_are_accepted(self):
        payload = _assign(
            _INTEGRATION_FIXTURE,
            nets=["VCC"],
            max_iterations=1,
            pres_fac_init=0.0,
            pres_fac_mult=1.0,
            pres_fac_cap=0.0,
            history_growth=0.0,
        )
        assert len(payload["subnets"]) + len(payload["unrouted"]) == 1
        assert payload["pres_fac_final"] == 0.0


# ---------------------------------------------------------------------------
# Criterion 11 — honest unroutable
# ---------------------------------------------------------------------------


class TestUnroutable:
    def test_sealed_target_is_reported_not_routed(self, sealed_assignment: dict):
        payload = sealed_assignment
        assert payload["subnets"] == []
        assert len(payload["unrouted"]) == 1
        entry = payload["unrouted"][0]
        assert entry["net"] == "SEALED"
        assert entry["from"] == {"ref": "X7", "pad": "1"}
        assert entry["to"] == {"ref": "X7", "pad": "2"}
        assert entry["reason"]
        assert payload["total_overflow"] == 0.0
        assert payload["overflow_edges"] == []
        assert payload["converged"] is True
        assert payload["all_routed"] is False
