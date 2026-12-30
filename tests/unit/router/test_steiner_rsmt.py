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
    _Path,
    _steiner_pad,
    _steiner_subnets,
    _Subnet,
    _withhold_incomplete_steiner_groups,
    assign_subnets,
    build_subnets,
)
from kcaa.utils.pcb_sexp_utils import load_pcb

_TESTS_DIR = Path(__file__).resolve().parents[2]
_INTEGRATION_FIXTURE = _TESTS_DIR / "integration" / "fixtures" / "test_routing_board.kicad_pcb"

_PITCH = 1.0
_TRACK_WIDTH = 0.25
_CLEARANCE = 0.2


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


def _write_steiner_board(
    tmp_path: Path, *, reverse_pads: bool = False, pad3_layer: str = "F.Cu"
) -> Path:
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
        _pad(3, 40, 40.5, "ST", pad3_layer),
    ]
    if reverse_pads:
        pads.reverse()
    suffix = "_reversed" if reverse_pads else ""
    if pad3_layer != "F.Cu":
        suffix += "_multilayer"
    path = tmp_path / f"steiner{suffix}.kicad_pcb"
    path.write_text(text[:-1] + "\n" + _footprint("XA", pads) + ")\n", encoding="utf-8")
    project = _INTEGRATION_FIXTURE.with_suffix(".kicad_pro")
    if project.exists():
        shutil.copy(project, path.with_suffix(".kicad_pro"))
    return path


def _tht_pad(
    number: int,
    x: float,
    y: float,
    net: str,
    *,
    size: str = "1.74 2.2",
    drill: str = "1.2",
) -> str:
    return (
        f'\t\t(pad "{number}" thru_hole oval\n'
        f"\t\t\t(at {x} {y})\n"
        f"\t\t\t(size {size})\n"
        f"\t\t\t(drill {drill})\n"
        '\t\t\t(layers "*.Cu" "*.Mask")\n'
        f'\t\t\t(net "{net}")\n'
        "\t\t)\n"
    )


def _sized_pad(number: int, x: float, y: float, net: str, size: float = 0.5) -> str:
    return (
        f'\t\t(pad "{number}" smd rect\n'
        f"\t\t\t(at {x} {y})\n"
        f"\t\t\t(size {size} {size})\n"
        '\t\t\t(layers "F.Cu" "F.Mask" "F.Paste")\n'
        f'\t\t\t(net "{net}")\n'
        "\t\t)\n"
    )


def _keepout_zone(
    layer: str, x0: float, y0: float, x1: float, y1: float, *, uuid: str | None = None
) -> str:
    uuid_line = f'\t\t(uuid "{uuid}")\n' if uuid else ""
    return (
        "\t(zone\n"
        f'\t\t(layer "{layer}")\n'
        f"{uuid_line}"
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


def _write_tht_steiner_board(tmp_path: Path) -> Path:
    """Deterministic fixture reproducing #544 THT-pad and Steiner gaps.

    * ``THT_A`` / ``THT_B`` pair a large ``1.74 x 2.2`` mm THT connector pad
      sitting on a 1 mm grid line (two cell boundaries) with a small SMD
      pad.  The pad's clearance-buffered obstacle covers every boundary of
      its centre cell, so the old centre-cell-only lookup isolated it.
    * ``TREE`` is a three-pad T net whose branch point is a Hanan
      intersection; its THT leg becomes routable after the pad-access fix.
    * ``SEALEDTREE`` is a three-pad T net with one SMD pad sealed by a
      four-layer keepout.  Before #544 the other two sibling legs were
      planned (partial branch); after #544 all three legs are withheld.
    """
    text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    groups = [
        ("JA", [_tht_pad(1, 25, 45, "THT_A")]),
        ("TA", [_sized_pad(1, 35.5, 45.5, "THT_A")]),
        ("JB", [_tht_pad(1, 45, 45, "THT_B")]),
        ("TB", [_sized_pad(1, 54.5, 45.5, "THT_B")]),
        ("KA", [_tht_pad(1, 25, 50, "TREE")]),
        ("KB", [_sized_pad(1, 25, 56, "TREE")]),
        ("KC", [_sized_pad(1, 33, 53, "TREE")]),
        ("SA", [_sized_pad(1, 55, 55, "SEALEDTREE")]),
        ("SB", [_sized_pad(1, 55, 57, "SEALEDTREE")]),
        ("SC", [_sized_pad(1, 63.5, 56, "SEALEDTREE")]),
    ]
    nodes = [_footprint(ref, pads) for ref, pads in groups]
    for layer in ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu"):
        nodes.append(_keepout_zone(layer, 61, 54, 65, 58))
    path = tmp_path / "tht_steiner.kicad_pcb"
    path.write_text(text[:-1] + "\n" + "".join(nodes) + ")\n", encoding="utf-8")
    project = _INTEGRATION_FIXTURE.with_suffix(".kicad_pro")
    if project.exists():
        shutil.copy(project, path.with_suffix(".kicad_pro"))
    return path


def _write_branch_steiner_board(tmp_path: Path, *, solo_nets: bool = False) -> Path:
    """Four-pad net ``BR`` with two branch points (#559 atomic group fixture).

    ``Q1``..``Q4`` at ``(48,44), (50,42), (50,48), (52,46)`` decompose into
    the exact rectilinear Steiner tree with branch points ``S1=(50,44)`` and
    ``S2=(50,46)``.  Its canonical plan order puts the synthetic
    ``#steiner->#steiner`` leg first, so a per-leg commit fails the first
    intermediate leg's island check while the full branch connects all four
    pads into one copper island.  ``solo_nets`` adds non-Steiner ``AA_SOLO``
    and ``ZZ_SOLO`` pairs before/after the branch in canonical plan order.
    """
    text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    nodes = [
        _footprint("Q1", [_pad(1, 48, 44, "BR")]),
        _footprint("Q2", [_pad(1, 50, 42, "BR")]),
        _footprint("Q3", [_pad(1, 50, 48, "BR")]),
        _footprint("Q4", [_pad(1, 52, 46, "BR")]),
    ]
    if solo_nets:
        nodes.extend(
            [
                _footprint("SA1", [_pad(1, 36, 54, "AA_SOLO")]),
                _footprint("SA2", [_pad(1, 40, 54, "AA_SOLO")]),
                _footprint("SZ1", [_pad(1, 58, 54, "ZZ_SOLO")]),
                _footprint("SZ2", [_pad(1, 62, 54, "ZZ_SOLO")]),
            ]
        )
    name = "branch_steiner_solo.kicad_pcb" if solo_nets else "branch_steiner.kicad_pcb"
    path = tmp_path / name
    path.write_text(text[:-1] + "\n" + "".join(nodes) + ")\n", encoding="utf-8")
    project = _INTEGRATION_FIXTURE.with_suffix(".kicad_pro")
    if project.exists():
        shutil.copy(project, path.with_suffix(".kicad_pro"))
    return path


def _write_shared_root_steiner_board(tmp_path: Path, *, solo_nets: bool = False) -> Path:
    """Three-pad net ``TH1_SENSE`` with one shared Steiner root trunk (#567).

    ``J1.2`` at ``(62.7, 30)``, ``J2.6`` at ``(60, 25)`` and ``TH1.2`` at
    ``(68.7, 22)`` decompose to the exact Steiner root
    ``#steiner.68.7,25.0``.  The F.Cu keepout over ``(60, 26)-(63, 29)``
    keeps the J1 leg's corridor westbound from the root, so PNS routes both
    the J1 and J2 legs along the same 2.7 mm root trunk
    ``(68.7, 25.0) -> (66.0, 25.0)`` before diverging; the third leg runs
    straight south to TH1.2.  Before #567 the combined same-net overlap
    audit rejected the complete branch with ``group-clearance-violation``.
    ``solo_nets`` adds non-Steiner ``AA_SOLO`` and ``ZZ_SOLO`` pairs before
    and after the branch in canonical plan order.
    """
    text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    nodes = [
        _footprint("J1", [_pad(2, 62.7, 30, "TH1_SENSE")]),
        _footprint("J2", [_pad(6, 60, 25, "TH1_SENSE")]),
        _footprint("TH1", [_pad(2, 68.7, 22, "TH1_SENSE")]),
        _keepout_zone(
            "F.Cu",
            60,
            26,
            63,
            29,
            uuid="00000000-0000-0000-0000-000000000567",
        ),
    ]
    if solo_nets:
        nodes.extend(
            [
                _footprint("SA1", [_pad(1, 36, 54, "AA_SOLO")]),
                _footprint("SA2", [_pad(1, 40, 54, "AA_SOLO")]),
                _footprint("SZ1", [_pad(1, 58, 54, "ZZ_SOLO")]),
                _footprint("SZ2", [_pad(1, 62, 54, "ZZ_SOLO")]),
            ]
        )
    name = "shared_root_solo.kicad_pcb" if solo_nets else "shared_root.kicad_pcb"
    path = tmp_path / name
    path.write_text(text[:-1] + "\n" + "".join(nodes) + ")\n", encoding="utf-8")
    project = _INTEGRATION_FIXTURE.with_suffix(".kicad_pro")
    if project.exists():
        shutil.copy(project, path.with_suffix(".kicad_pro"))
    return path


def _write_shove_branch_steiner_board(tmp_path: Path) -> Path:
    """Branch fixture plus a parallel foreign track leg 1 shoves into leg 5.

    The FOREIGN track at x=50.25 (y 44.35..45.65) sits alongside the first
    synthetic->synthetic trunk at x=50.0.  Its endpoints keep the
    round-cap plus clearance footprint inside the two Hanan-grid cell rows
    so Stage A keeps the five-leg Steiner topology.  PNS shoves it clear of
    leg 1 toward +x, into the clearance envelope of the later ``S2->Q4``
    leg; sequential staging makes that later leg see the displaced copper,
    while base-snapshot staging leaves a clearance collision in the
    combined board.
    """
    path = _write_branch_steiner_board(tmp_path)
    text = path.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    foreign = (
        "\t(segment (start 50.25 44.35) (end 50.25 45.65) "
        '(width 0.25) (layer "F.Cu") (net "FOREIGN"))\n'
    )
    path.write_text(text[:-1] + foreign + ")\n", encoding="utf-8")
    return path


def _write_multilayer_branch_steiner_board(tmp_path: Path) -> Path:
    """Branch fixture whose ``Q4.1`` pad is on B.Cu (forces a via on that leg)."""
    path = _write_branch_steiner_board(tmp_path)
    text = path.read_text(encoding="utf-8")
    old = _footprint("Q4", [_pad(1, 52, 46, "BR")])
    new = _footprint("Q4", [_pad(1, 52, 46, "BR", layer="B.Cu")])
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")
    return path


def _write_shove_before_via_branch_steiner_board(tmp_path: Path) -> Path:
    """Multilayer branch whose trunk shove clears a later leg's via site.

    A B.Cu FOREIGN track at x=49.75 (y 45.4..46.2) initially overlaps the
    ``S2->Q3`` automatic via site at (50.3, 46.3).  The first group leg
    ``S1->S2`` on B.Cu shoves that track left to x~49.54, clearing the site
    once later legs use the same working snapshot for via placement/checks.
    """
    path = _write_multilayer_branch_steiner_board(tmp_path)
    text = path.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    foreign = (
        "\t(segment (start 49.75 45.4) (end 49.75 46.2) "
        '(width 0.25) (layer "B.Cu") (net "FOREIGN"))\n'
    )
    path.write_text(text[:-1] + foreign + ")\n", encoding="utf-8")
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


class TestThTAndSteinerBranchWithholding:
    def test_tht_pads_on_grid_lines_are_planned(self, tmp_path: Path):
        board = _write_tht_steiner_board(tmp_path)
        payload = _assign(board, nets=["THT_A", "THT_B"], max_iterations=30)
        assert payload["unrouted"] == []
        assert {entry["net"] for entry in payload["subnets"]} == {"THT_A", "THT_B"}
        assert len(payload["subnets"]) == 2

    def test_fixture_coverage_and_steiner_branch_all_or_nothing(self, tmp_path: Path):
        board = _write_tht_steiner_board(tmp_path)
        before = board.read_bytes()
        payload = _assign(
            board,
            nets=["THT_A", "THT_B", "TREE", "SEALEDTREE"],
            max_iterations=30,
        )
        # Before #544 this fixture assigned 4/8 subnets: THT_A 0/1,
        # THT_B 0/1, TREE 2/3 (partial) and SEALEDTREE 2/3 (partial).
        # After: 5/8 assigned; all 5 routable subnets are planned
        # (THT_A 1/1, THT_B 1/1, TREE 3/3) and SEALEDTREE is withheld
        # 0/3, never a partial branch.
        assert len(payload["subnets"]) == 5
        assert len(payload["unrouted"]) == 3
        routed_by_net = {}
        for entry in payload["subnets"]:
            routed_by_net.setdefault(entry["net"], []).append(entry)
        assert set(routed_by_net) == {"THT_A", "THT_B", "TREE"}
        assert len(routed_by_net["TREE"]) == 3
        branch_points = {
            tuple(endpoint["xy"])
            for entry in routed_by_net["TREE"]
            for endpoint in (entry["from"], entry["to"])
            if endpoint.get("ref") == "#steiner"
        }
        assert branch_points == {(25.0, 53.0)}
        assert {entry["net"] for entry in payload["unrouted"]} == {"SEALEDTREE"}
        reasons = {entry["reason"] for entry in payload["unrouted"]}
        assert len(reasons) == 1
        reason = next(iter(reasons))
        assert "(55, 56)" in reason
        assert "1 of 3 legs unrouted" in reason
        assert "withheld" in reason and "dangling" in reason
        assert all(
            entry["reason_code"] == "steiner_branch_incomplete" for entry in payload["unrouted"]
        )
        assert board.read_bytes() == before

    def test_fixture_assignment_is_deterministic(self, tmp_path: Path):
        board = _write_tht_steiner_board(tmp_path)
        nets = ["THT_A", "THT_B", "TREE", "SEALEDTREE"]
        first = _assign(board, nets=nets, max_iterations=10)
        second = _assign(board, nets=list(reversed(nets)), max_iterations=10)
        assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)

    def test_shared_root_steiner_fixture_is_kicad10_and_one_three_leg_group(self, tmp_path: Path):
        board = _write_shared_root_steiner_board(tmp_path)
        text = board.read_text(encoding="utf-8")
        assert "(version 20260206)" in text
        assert '(net "TH1_SENSE")' in text
        payload = _assign(board, nets=["TH1_SENSE"], max_iterations=5)
        assert payload["unrouted"] == []
        entries = payload["subnets"]
        assert len(entries) == 3
        roots = {
            tuple(endpoint["xy"])
            for entry in entries
            for endpoint in (entry["from"], entry["to"])
            if endpoint.get("ref") == "#steiner"
        }
        assert roots == {(68.7, 25.0)}
        assert all(entry["from"]["ref"] == "#steiner" for entry in entries)

    def test_withheld_steiner_reason_is_stable_across_iterations(self):
        branch = _steiner_pad("N", (40.0, 45.0), ("F.Cu",))
        pads = [
            _Pad(ref=ref, name="1", center=center, layers=("F.Cu",), net="N")
            for ref, center in (("A", (30.0, 45.0)), ("B", (50.0, 45.0)), ("C", (40.0, 55.0)))
        ]
        subnets = [_Subnet(net="N", a=branch, b=pad) for pad in pads]

        class _Graph:
            usage: dict = {}

            def remove_region_usage(self, nodes, net):
                return None

        paths = {
            0: _Path(nodes=(), edges=(), cost=1.0),
            1: _Path(nodes=(), edges=(), cost=1.0),
        }
        unrouted_reasons = {2: "no path from branch to C.1 through the region graph"}
        failure_reasons = {2: "no path from branch to C.1 through the region graph"}
        withheld: dict[int, str] = {}
        updates = _withhold_incomplete_steiner_groups(
            subnets,
            paths,
            unrouted_reasons,
            failure_reasons,
            withheld,
            _Graph(),
        )
        assert set(updates) == {0, 1, 2}
        first_reason = unrouted_reasons[0]
        assert first_reason.count("Steiner branch at") == 1
        assert "1 of 3 legs unrouted" in first_reason
        withheld.update(updates)
        second = _withhold_incomplete_steiner_groups(
            subnets,
            {},
            unrouted_reasons,
            failure_reasons,
            withheld,
            _Graph(),
        )
        assert second == {}
        assert unrouted_reasons[0] == first_reason


class TestSteinerRegressions:
    def test_map_layer_insertion_order_does_not_change_the_decomposition(self, steiner_board: Path):
        congestion_map, pads = _board_pads(steiner_board)
        net_pads = [pad for pad in pads if pad.net == "ST"]
        reversed_map = dict(congestion_map)
        reversed_map["layers"] = dict(reversed(list(congestion_map["layers"].items())))

        baseline = build_subnets(net_pads, ["ST"], congestion_map)
        candidate = build_subnets(net_pads, ["ST"], reversed_map)

        assert [subnet.order_key for subnet in candidate] == [
            subnet.order_key for subnet in baseline
        ]
        # The branch is a single-layer object, not a copy of map insertion order.
        assert {
            pad.layers for subnet in baseline for pad in (subnet.a, subnet.b) if pad.synthetic
        } == {("F.Cu",)}

    def test_rsmt_survives_a_pruned_grid_cell_absent_from_the_map(self):
        # Six-pin Hanan grid.  (13, 1) is the cell of Hanan point (33, 21),
        # which the grid-Prim heuristic prunes away; the surviving branch is
        # (33, 46).  The map covers every cell except that pruned one.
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
        origin_x, origin_y = 20.0, 20.0
        cols = int(max(x for x, _ in points) - origin_x) + 2
        rows = int(max(y for _, y in points) - origin_y) + 2
        missing = (13, 1)
        regions = []
        present = set()
        for row in range(rows):
            for col in range(cols):
                if (col, row) == missing:
                    continue
                regions.append(
                    {
                        "col": col,
                        "row": row,
                        "bbox": [
                            origin_x + col,
                            origin_y + row,
                            origin_x + col + 1,
                            origin_y + row + 1,
                        ],
                        "free_fraction": 1.0,
                    }
                )
                present.add((col, row))
        edges = []
        for col, row in sorted(present):
            for neighbour in ((col + 1, row), (col, row + 1)):
                if neighbour not in present:
                    continue
                left, right = (col, row), neighbour
                if right < left:
                    left, right = right, left
                edges.append(
                    {
                        "a": [left[0], left[1]],
                        "b": [right[0], right[1]],
                        "usable_mm": 1.0,
                        "capacity": 3.0,
                    }
                )
        congestion_map = {
            "pitch_mm": 1.0,
            "origin": [origin_x, origin_y],
            "layers": {
                "F.Cu": {
                    "cols": cols,
                    "rows": rows,
                    "regions": regions,
                    "edges": edges,
                }
            },
        }

        subnets = _steiner_subnets(pads, _corridor_cost(congestion_map), congestion_map)

        assert subnets is not None
        assert sorted(
            {pad.center for subnet in subnets for pad in (subnet.a, subnet.b) if pad.synthetic}
        ) == [(33.0, 46.0)]

    def test_real_footprint_named_steiner_is_not_treated_as_synthetic(self, tmp_path: Path):
        text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
        board = tmp_path / "collision.kicad_pcb"
        board.write_text(
            text[:-1]
            + "\n"
            + _footprint("#steiner", [_pad(1, 30, 45, "COL"), _pad(2, 50, 45, "COL")])
            + _footprint("XB", [_pad(1, 40, 55, "COL")])
            + ")\n",
            encoding="utf-8",
        )
        shutil.copy(
            _INTEGRATION_FIXTURE.with_suffix(".kicad_pro"),
            board.with_suffix(".kicad_pro"),
        )

        payload = _assign(board, nets=["COL"], max_iterations=1)
        sides = [
            entry[side]
            for entry in (*payload["subnets"], *payload["unrouted"])
            for side in ("from", "to")
        ]
        real = [side for side in sides if side["ref"] == "#steiner" and side["pad"] in {"1", "2"}]
        assert real
        assert all("xy" not in side for side in real)
        # The synthetic branch (same reserved ref) *does* carry its coordinate,
        # so the two are not confused.
        assert any("xy" in side for side in sides if side["ref"] == "#steiner")

    def test_grid_heuristic_without_real_terminals_returns_none(self):
        pads = [_steiner_pad("N", (30.0 + index, 40.0 + index), ("F.Cu",)) for index in range(5)]
        assert _steiner_subnets(pads, None, None) is None
