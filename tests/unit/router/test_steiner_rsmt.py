"""Steiner / RSMT subnet decomposition tests (issue #414).

The fixture is the integration routing board plus one three-pad net.  The
board is real, so the Stage-A capacities are the ones a board actually
produces; the pads themselves (clearance-buffered) create the narrow
boundary the over-subscription test needs.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
import shutil

import pytest

from kcaa.router import global_route
from kcaa.router.congestion import build_congestion_map
from kcaa.router.global_route import (
    _collect_pads,
    _corridor_cost,
    _mst_edges,
    _Pad,
    assign_subnets,
    build_subnets,
)
from kcaa.utils.pcb_sexp_utils import load_pcb

_TESTS_DIR = Path(__file__).resolve().parents[2]
_INTEGRATION_FIXTURE = _TESTS_DIR / "integration" / "fixtures" / "test_routing_board.kicad_pcb"

_PITCH = 1.0
_TRACK_WIDTH = 0.25
_CLEARANCE = 0.2


def _pad(number: int, x: float, y: float, net: str) -> str:
    return (
        f'\t\t(pad "{number}" smd rect\n'
        f"\t\t\t(at {x} {y})\n"
        "\t\t\t(size 0.5 0.5)\n"
        '\t\t\t(layers "F.Cu" "F.Mask" "F.Paste")\n'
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


def _write_steiner_board(tmp_path: Path, *, reverse_pads: bool = False) -> Path:
    """Real routing board plus a three-pad T net ``ST``.

    ``ST.1`` is at (65, 45), ``ST.2`` at (40, 50) and ``ST.3`` at
    (40, 40.5).  ``ST.2`` sits in the lower-left corner of region
    ``(20, 30)``, so its own clearance-buffered copper blocks part of the
    region boundary below it: that boundary fits ``11/9`` tracks.  A
    Kruskal MST connects ``ST.2`` to both other pads, so two guides stack
    on that boundary; a Steiner point at ``(40, 45)`` makes ``ST.2`` a
    leaf and only one guide uses it.

    ``ST.3`` is at y=40.5 rather than exactly y=40 because the real board
    carries a ``tracks not_allowed`` keepout at (38,36)-(42,40) on F.Cu.
    Its clearance-buffered area reaches y=40.325, so a pad centre at
    (40,40) is unreachable for a real track; 0.5 mm above the keepout
    keeps the fixture Stage-B-equivalent (same 7/9 overflow, same
    ``(40,45)`` branch) while Stage C can route it for real.
    """
    text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    pads = [
        _pad(1, 65, 45, "ST"),
        _pad(2, 40, 50, "ST"),
        _pad(3, 40, 40.5, "ST"),
    ]
    if reverse_pads:
        pads.reverse()
    suffix = "_reversed" if reverse_pads else ""
    path = tmp_path / f"steiner{suffix}.kicad_pcb"
    path.write_text(text[:-1] + "\n" + _footprint("XA", pads) + ")\n", encoding="utf-8")
    project = _INTEGRATION_FIXTURE.with_suffix(".kicad_pro")
    if project.exists():
        shutil.copy(project, path.with_suffix(".kicad_pro"))
    return path


def _assign(path: Path, *, nets: list[str] | None = None, max_iterations: int = 30) -> dict:
    return assign_subnets(
        str(path),
        nets=nets,
        pitch_mm=_PITCH,
        track_width_mm=_TRACK_WIDTH,
        clearance_mm=_CLEARANCE,
        max_iterations=max_iterations,
    )


def _board_pads(path: Path):
    congestion_map = build_congestion_map(
        str(path), pitch_mm=_PITCH, track_width_mm=_TRACK_WIDTH, clearance_mm=_CLEARANCE
    )
    data = load_pcb(str(path))
    layers = list(congestion_map["layers"])
    pads = _collect_pads(data, {name: index for index, name in enumerate(layers)})
    return congestion_map, pads


def _manhattan(pad_a: _Pad, pad_b: _Pad) -> float:
    return abs(pad_a.center[0] - pad_b.center[0]) + abs(pad_a.center[1] - pad_b.center[1])


@pytest.fixture(scope="module")
def steiner_board(tmp_path_factory) -> Path:
    return _write_steiner_board(tmp_path_factory.mktemp("steiner"))


@pytest.fixture(scope="module")
def steiner_payload(steiner_board: Path) -> dict:
    return _assign(steiner_board, nets=["ST"])


@pytest.fixture(scope="module")
def mst_payload(steiner_board: Path) -> dict:
    """Same net with the Steiner step disabled: the old MST decomposition."""
    original = global_route._steiner_subnets
    global_route._steiner_subnets = lambda *args, **kwargs: None
    try:
        return _assign(steiner_board, nets=["ST"], max_iterations=1)
    finally:
        global_route._steiner_subnets = original


class TestSteinerTopology:
    def test_exact_steiner_replaces_the_mst_for_a_three_pad_t_net(self, steiner_board: Path):
        congestion_map, pads = _board_pads(steiner_board)
        net_pads = [pad for pad in pads if pad.net == "ST"]
        assert len(net_pads) == 3
        cost = _corridor_cost(congestion_map)
        mst_cost = sum(
            cost(net_pads[left], net_pads[right]) for left, right in _mst_edges(net_pads, cost)
        )

        subnets = build_subnets(net_pads, ["ST"], congestion_map)

        # Three pinned pads with one degree-3 branch point yield three
        # two-pin subnets; an MST would yield two.
        assert len(subnets) == 3
        synthetic = {
            pad.center
            for subnet in subnets
            for pad in (subnet.a, subnet.b)
            if pad.ref == "#steiner"
        }
        assert synthetic == {(40.0, 45.0)}
        assert sum(cost(subnet.a, subnet.b) for subnet in subnets) < mst_cost

        # Canonical ordering survives the synthetic points.
        assert subnets == sorted(subnets, key=lambda subnet: subnet.order_key)
        for subnet in subnets:
            assert subnet.a.order_key <= subnet.b.order_key
            assert subnet.a.net == subnet.b.net == "ST"

    def test_mst_decomposition_oversubscribes_where_steiner_does_not(
        self, mst_payload: dict, steiner_payload: dict
    ):
        # ST.2's pad-blocked boundary fits 11/9 tracks.  The MST has ST.2
        # at degree 2, so both of its guides use that boundary:
        # usage 2, overflow 2 - 11/9 = 7/9.  The Steiner tree makes ST.2 a
        # leaf, so only one guide uses it and nothing overflows.
        assert mst_payload["total_overflow"] == pytest.approx(7 / 9, rel=1e-9)
        assert len(mst_payload["overflow_edges"]) == 1
        edge = mst_payload["overflow_edges"][0]
        assert edge["layer"] == "F.Cu"
        assert edge["a"] == [20, 29]
        assert edge["b"] == [20, 30]
        assert edge["usage"] == 2
        assert edge["capacity"] == pytest.approx(11 / 9, rel=1e-9)
        assert edge["overflow"] == pytest.approx(7 / 9, rel=1e-9)
        assert mst_payload["converged"] is False

        assert steiner_payload["total_overflow"] == 0.0
        assert steiner_payload["overflow_edges"] == []
        assert steiner_payload["converged"] is True
        assert steiner_payload["iterations"] == 1

        # Guide length drops as well: 40 region steps (MST) -> 35.
        assert sum(len(subnet["path"]) - 1 for subnet in mst_payload["subnets"]) == 40
        assert sum(len(subnet["path"]) - 1 for subnet in steiner_payload["subnets"]) == 35

    def test_subnet_filter_reassigns_a_synthetic_branch_endpoint(self, steiner_board: Path):
        # Stage C re-assigns one subnet by its canonical key; a Steiner
        # endpoint must round-trip through that key unchanged.
        baseline = _assign(steiner_board, nets=["ST"], max_iterations=1)
        target = baseline["subnets"][0]
        assert target["from"]["ref"] == "#steiner"
        filtered = assign_subnets(
            str(steiner_board),
            nets=["ST"],
            pitch_mm=_PITCH,
            track_width_mm=_TRACK_WIDTH,
            clearance_mm=_CLEARANCE,
            max_iterations=1,
            subnet_filter=[{"net": target["net"], "from": target["from"], "to": target["to"]}],
        )
        assert len(filtered["subnets"]) == 1
        assert filtered["subnets"][0]["from"] == target["from"]
        assert filtered["subnets"][0]["to"] == target["to"]

    def test_six_pin_net_uses_the_rsmt_heuristic(self):
        # Six pads in 3+ distinct rows/columns; Hanan-grid Prim beats the
        # Kruskal MST by 6 mm and emits a branch point (six subnets, not
        # n-1 = five).  No congestion map: the decomposition falls back to
        # bare rectilinear distance, so the numbers are hand-checkable.
        points = [
            (33.0, 24.0),
            (64.0, 46.0),
            (40.0, 21.0),
            (34.0, 60.0),
            (50.0, 23.0),
            (50.0, 21.0),
        ]
        pads = [
            _Pad(
                ref=f"P{index}",
                name=str(index),
                center=point,
                layers=("F.Cu",),
                net="RSMT",
            )
            for index, point in enumerate(points)
        ]
        mst_cost = sum(_manhattan(pads[left], pads[right]) for left, right in _mst_edges(pads))
        assert mst_cost == pytest.approx(96.0)

        subnets = build_subnets(pads, ["RSMT"])
        assert len(subnets) == 6
        assert any(pad.ref == "#steiner" for subnet in subnets for pad in (subnet.a, subnet.b))
        assert sum(_manhattan(subnet.a, subnet.b) for subnet in subnets) < mst_cost

        # Reversing the input order must not change the tree.
        reversed_subnets = build_subnets(list(reversed(pads)), ["RSMT"])
        assert [subnet.order_key for subnet in reversed_subnets] == [
            subnet.order_key for subnet in subnets
        ]


class TestSteinerOrderIndependence:
    def test_net_order_and_pad_file_order_do_not_change_the_payload(
        self, steiner_board: Path, tmp_path: Path
    ):
        nets = ["ST", "VCC", "GND"]
        orders = [list(order) for order in itertools.islice(itertools.permutations(nets), 3)]
        assert len(orders) == 3
        # Default iteration budget, not max_iterations=1.
        baseline = _assign(steiner_board, nets=orders[0])
        baseline_blob = json.dumps(baseline, sort_keys=True)
        assert any(subnet["from"]["ref"] == "#steiner" for subnet in baseline["subnets"])
        for order in orders[1:]:
            candidate = _assign(steiner_board, nets=order)
            assert json.dumps(candidate, sort_keys=True) == baseline_blob

        reversed_board = _write_steiner_board(tmp_path, reverse_pads=True)
        reversed_payload = _assign(reversed_board, nets=orders[0])
        assert json.dumps(reversed_payload, sort_keys=True) == baseline_blob

    def test_two_identical_runs_are_byte_identical(self, steiner_board: Path):
        first = _assign(steiner_board, nets=["ST", "VCC", "GND"])
        second = _assign(steiner_board, nets=["ST", "VCC", "GND"])
        assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
