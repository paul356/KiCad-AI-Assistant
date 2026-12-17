"""Acceptance tests for delay-ps (``target_ps`` / ``max_skew_ps``) tuning.

Every expected number is derived independently from the documented model
``delay_ps = 3.3356 * length_mm * sqrt(eps_r)``: per copper layer from the
stackup, and the via barrel at the mean dielectric er.  Nothing is read back
from the tuned implementation.
"""

import asyncio
import hashlib
import json
import math
import os
from pathlib import Path

import pytest
from sexpdata import Symbol
import test_pcb_tune_diff_pair_skew as skew_tests
import test_pcb_tune_length as tune_tests

from kcaa.router.length import PS_PER_MM, measure_net, measure_nets, parse_stackup
from kcaa.router.pair import pair_skew_from_file
from kcaa.router.path_postprocess import (
    OutputSegment,
    OutputVia,
    emit_segment_nodes,
    emit_via_nodes,
)
from kcaa.utils.net_settings import set_net_class_in_pro
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

_ER_F = 4.5
_ER_B = 2.2
_ER_VIA = 3.35
_THICKNESS_MM = 1.47


def _rate(eps_r):
    return PS_PER_MM * math.sqrt(eps_r)


_RATE_F = _rate(_ER_F)
_RATE_B = _rate(_ER_B)
_RATE_VIA = _rate(_ER_VIA)

_PS_KEYS = {
    "current_ps",
    "target_ps",
    "tolerance_ps",
    "achieved_ps",
    "added_ps",
    "planned_added_ps",
    "written_delay_ps",
    "shortfall_ps",
    "total_added_ps",
    "max_skew_ps",
    "skew_before_ps",
    "skew_after_ps",
    "written_skew_ps",
    "delay_p_ps",
    "delay_n_ps",
    "skew_ps",
}

_STACKUP = (
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "core") (thickness 0.7) (epsilon_r 4.5))\n'
    '\t\t\t(layer "dielectric 2" (type "core") (thickness 0.7) (epsilon_r 2.2))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
)

_STACKUP_NODE = [
    Symbol("setup"),
    [
        Symbol("stackup"),
        [
            Symbol("layer"),
            "F.Cu",
            [Symbol("type"), "copper"],
            [Symbol("thickness"), 0.035],
        ],
        [
            Symbol("layer"),
            "dielectric 1",
            [Symbol("type"), "core"],
            [Symbol("thickness"), 0.7],
            [Symbol("epsilon_r"), 4.5],
        ],
        [
            Symbol("layer"),
            "dielectric 2",
            [Symbol("type"), "core"],
            [Symbol("thickness"), 0.7],
            [Symbol("epsilon_r"), 2.2],
        ],
        [
            Symbol("layer"),
            "B.Cu",
            [Symbol("type"), "copper"],
            [Symbol("thickness"), 0.035],
        ],
    ],
]


class _MockMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def tools():
    from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools

    mock = _MockMCP()
    register_pcb_routing_tools(mock)
    return mock.tools


def _call_length(tools, board, items, **kwargs):
    return tune_tests._call(tools, board, items, **kwargs)


def _call_skew(tools, board, items, **kwargs):
    return skew_tests._call(tools, board, items, **kwargs)


def _run(raw):
    return tune_tests._run(raw)


def _hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _write_delay_board(
    tmp_path,
    *,
    name,
    pads,
    segments,
    vias=(),
    outline=(-10.0, -10.0, 40.0, 20.0),
):
    """Two-layer board with the 4.5/2.2 stackup; pads sit at footprint origins."""
    nets = sorted({pad[4] for pad in pads} | {seg[5] for seg in segments})
    net_sexps = "".join(f'\t(net "{net}")\n' for net in nets)
    footprints = ""
    for ref, x, y, layer, net in pads:
        footprints += (
            f'\t(footprint "Test:{ref}"\n'
            f'\t\t(layer "{layer}")\n'
            f"\t\t(at {x} {y})\n"
            f'\t\t(property "Reference" "{ref}")\n'
            f'\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) '
            f'(layers "{layer}") (net "{net}"))\n'
            "\t)\n"
        )
    seg_sexps = "".join(
        f"\t(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.2) "
        f'(layer "{layer}") (net "{net}"))\n'
        for x1, y1, x2, y2, layer, net in segments
    )
    via_sexps = "".join(
        f'\t(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "{net}"))\n'
        for x, y, net in vias
    )
    x0, y0, x1, y1 = outline
    text = (
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n'
        "\t(general\n\t\t(thickness 1.6)\n\t)\n"
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(31 "B.Cu" signal)\n'
        '\t\t(44 "Edge.Cuts" user)\n'
        "\t)\n"
        "\t(setup\n\t\t(stackup\n" + _STACKUP + "\t\t)\n\t)\n"
        f"{net_sexps}{footprints}{seg_sexps}{via_sexps}"
        f"\t(gr_rect (start {x0} {y0}) (end {x1} {y1}) "
        '(stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))\n'
        ")\n"
    )
    pcb = tmp_path / f"{name}.kicad_pcb"
    pcb.write_text(text, encoding="utf-8")
    save_pcb(str(pcb), load_pcb(str(pcb)))
    if os.path.exists(str(pcb) + ".bak"):
        os.remove(str(pcb) + ".bak")

    pro = tmp_path / f"{name}.kicad_pro"
    pro.write_text(
        json.dumps(
            {
                "board": {
                    "design_settings": {"rules": {"min_clearance": 0.2, "min_track_width": 0.15}}
                },
                "net_settings": {
                    "classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.2}],
                    "netclass_patterns": [],
                },
            }
        ),
        encoding="utf-8",
    )
    set_net_class_in_pro(str(pro), "Default", {"track_width": 0.2})
    return str(pcb)


def _cross_layer_board(tmp_path, *, name="cross"):
    """N1 20 mm on F.Cu (er 4.5); N2 20 mm on B.Cu (er 2.2)."""
    return _write_delay_board(
        tmp_path,
        name=name,
        pads=[
            ("J1", 0.0, 0.0, "F.Cu", "N1"),
            ("J2", 20.0, 0.0, "F.Cu", "N1"),
            ("K1", 0.0, 5.0, "B.Cu", "N2"),
            ("K2", 20.0, 5.0, "B.Cu", "N2"),
        ],
        segments=[
            (0.0, 0.0, 20.0, 0.0, "F.Cu", "N1"),
            (0.0, 5.0, 20.0, 5.0, "B.Cu", "N2"),
        ],
    )


def _via_count_board(tmp_path, *, name="vias"):
    """N1: 20 mm F.Cu, no via.  N2: 20 mm split F/B with two through-vias."""
    return _write_delay_board(
        tmp_path,
        name=name,
        pads=[
            ("J1", 0.0, 0.0, "F.Cu", "N1"),
            ("J2", 20.0, 0.0, "F.Cu", "N1"),
            ("K1", 0.0, 5.0, "F.Cu", "N2"),
            ("K2", 20.0, 5.0, "F.Cu", "N2"),
        ],
        segments=[
            (0.0, 0.0, 20.0, 0.0, "F.Cu", "N1"),
            (0.0, 5.0, 5.0, 5.0, "F.Cu", "N2"),
            (5.0, 5.0, 10.0, 5.0, "B.Cu", "N2"),
            (10.0, 5.0, 20.0, 5.0, "F.Cu", "N2"),
        ],
        vias=[(5.0, 5.0, "N2"), (10.0, 5.0, "N2")],
    )


def _items_by_net(payload):
    return {item["net"]: item for item in payload["items"]}


def _records(pcb_path, net):
    """Serialized segment/arc/via records of one net."""
    import sexpdata

    out = []
    for node in load_pcb(pcb_path):
        if not (isinstance(node, list) and node):
            continue
        if _sym(node[0]) not in ("segment", "arc", "via"):
            continue
        name = None
        for sub in node:
            if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "net":
                name = _sym(sub[1])
        if name == net:
            out.append(sexpdata.dumps(node))
    return out


def _shortest_arm_reversal_pair(tmp_path, *, name="reversal"):
    """Routed pair whose mm-long arm is rerouted through B.Cu (ps-short).

    The long straight coupled record of USB_P is replaced by the same
    endpoints on B.Cu plus a through-via at each end: the 2D coupled
    geometry is unchanged, mm grows by two board thicknesses, and the
    larger ps/mm drop flips the delay order.
    """
    board = skew_tests.make_pair_board(tmp_path, name=name)
    data = load_pcb(board)
    data.append(_STACKUP_NODE)
    best = None
    for index, node in enumerate(data):
        if not (isinstance(node, list) and node and _sym(node[0]) == "segment"):
            continue
        fields = {}
        for sub in node:
            if isinstance(sub, list) and len(sub) >= 2:
                fields[_sym(sub[0])] = sub
        net = _sym(fields["net"][1]) if "net" in fields else None
        layer = _sym(fields["layer"][1]) if "layer" in fields else None
        if net != "USB_P" or layer != "F.Cu":
            continue
        start = (float(fields["start"][1]), float(fields["start"][2]))
        end = (float(fields["end"][1]), float(fields["end"][2]))
        length = math.hypot(end[0] - start[0], end[1] - start[1])
        if best is None or length > best[0]:
            best = (length, index, start, end)
    assert best is not None, "fixture must route USB_P"
    _, index, start, end = best
    data.pop(index)
    data.extend(
        emit_segment_nodes(
            [
                OutputSegment(
                    x1=start[0],
                    y1=start[1],
                    x2=end[0],
                    y2=end[1],
                    width=skew_tests._WIDTH,
                    layer="B.Cu",
                    net="USB_P",
                )
            ]
        )
    )
    data.extend(
        emit_via_nodes(
            [
                OutputVia(
                    x=start[0],
                    y=start[1],
                    diameter=0.6,
                    drill=0.3,
                    layers=("F.Cu", "B.Cu"),
                    net="USB_P",
                ),
                OutputVia(
                    x=end[0],
                    y=end[1],
                    diameter=0.6,
                    drill=0.3,
                    layers=("F.Cu", "B.Cu"),
                    net="USB_P",
                ),
            ]
        )
    )
    save_pcb(board, data)
    if os.path.exists(board + ".bak"):
        os.remove(board + ".bak")
    return board


class TestStackupSanity:
    def test_two_layer_stackup_er_and_via_mean(self, tmp_path):
        board = _cross_layer_board(tmp_path)
        stackup = parse_stackup(board)
        assert stackup.eps_for("F.Cu") == pytest.approx(_ER_F)
        assert stackup.eps_for("B.Cu") == pytest.approx(_ER_B)
        assert stackup.via_eps_r == pytest.approx(_ER_VIA)
        assert stackup.thickness_mm == pytest.approx(_THICKNESS_MM)


class TestCrossLayerDelay:
    def test_equal_mm_leaves_a_ps_gap_then_target_ps_closes_it(self, tools, tmp_path):
        board = _cross_layer_board(tmp_path, name="t1")
        payload, _image = _run(
            _call_length(
                tools,
                board,
                [
                    {"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.05},
                    {"net": "N2", "target_mm": 25.0, "tolerance_mm": 0.05},
                ],
            )
        )
        assert payload["success"] is True
        assert payload["written"] is True
        items = _items_by_net(payload)
        assert items["N1"]["achieved_mm"] == pytest.approx(25.0, abs=1e-6)
        assert items["N2"]["achieved_mm"] == pytest.approx(25.0, abs=1e-6)
        assert items["N1"]["achieved_mm"] == pytest.approx(items["N2"]["achieved_mm"], abs=1e-6)

        measured = {entry["name"]: entry for entry in measure_nets(board, ["N1", "N2"])}
        gap_ps = measured["N1"]["delay_ps"] - measured["N2"]["delay_ps"]
        assert gap_ps == pytest.approx(
            PS_PER_MM * 25.0 * (math.sqrt(_ER_F) - math.sqrt(_ER_B)), abs=1e-5
        )

        delay_n1 = measured["N1"]["delay_ps"]
        delay_n2 = measured["N2"]["delay_ps"]
        payload, _image = _run(
            _call_length(
                tools,
                board,
                [
                    {"net": "N1", "target_ps": delay_n1, "tolerance_ps": 0.05},
                    {"net": "N2", "target_ps": delay_n1, "tolerance_ps": 0.05},
                ],
            )
        )
        assert payload["success"] is True
        items = _items_by_net(payload)
        assert items["N1"]["status"] == "noop"
        assert items["N2"]["status"] == "tuned"
        assert items["N2"]["current_ps"] == pytest.approx(delay_n2, abs=1e-9)
        assert items["N2"]["achieved_ps"] == pytest.approx(delay_n1, abs=0.05)
        assert items["N2"]["added_ps"] == pytest.approx(delay_n1 - delay_n2, abs=0.05)
        assert items["N2"]["added_ps"] == pytest.approx(_RATE_B * items["N2"]["added_mm"], abs=1e-5)
        assert items["N2"]["achieved_mm"] == pytest.approx(
            items["N2"]["current_mm"] + items["N2"]["added_mm"], abs=1e-6
        )
        after = {entry["name"]: entry for entry in measure_nets(board, ["N1", "N2"])}
        assert abs(after["N1"]["delay_ps"] - after["N2"]["delay_ps"]) <= 0.05 + 1e-6
        assert after["N2"]["length_mm"] > 25.0


class TestGroupLongestPs:
    def test_longest_target_equalizes_delay_and_leaves_it_untouched(self, tools, tmp_path):
        board = _cross_layer_board(tmp_path, name="t2")
        before = {entry["name"]: entry for entry in measure_nets(board, ["N1", "N2"])}
        assert before["N1"]["delay_ps"] > before["N2"]["delay_ps"]
        n1_records = _records(board, "N1")

        payload, _image = _run(
            _call_length(
                tools,
                board,
                [
                    {"net": "N1", "target_ps": "longest", "tolerance_ps": 0.05},
                    {"net": "N2", "target_ps": "longest", "tolerance_ps": 0.05},
                ],
            )
        )
        assert payload["success"] is True
        items = _items_by_net(payload)
        assert items["N1"]["status"] == "noop"
        assert items["N1"]["target_ps"] == pytest.approx(before["N1"]["delay_ps"], abs=1e-6)
        assert items["N2"]["status"] == "tuned"
        assert items["N2"]["target_ps"] == pytest.approx(before["N1"]["delay_ps"], abs=1e-6)
        assert items["N2"]["achieved_ps"] == pytest.approx(before["N1"]["delay_ps"], abs=0.05)
        after = {entry["name"]: entry for entry in measure_nets(board, ["N1", "N2"])}
        assert abs(after["N1"]["delay_ps"] - after["N2"]["delay_ps"]) <= 0.05 + 1e-6
        assert _records(board, "N1") == n1_records


class TestViaBarrelDelay:
    def test_current_ps_includes_the_via_barrel_mean(self, tools, tmp_path):
        board = _via_count_board(tmp_path, name="t3")
        thickness = parse_stackup(board).thickness_mm
        assert thickness == pytest.approx(_THICKNESS_MM)
        delay_n2 = PS_PER_MM * (
            15.0 * math.sqrt(_ER_F) + 5.0 * math.sqrt(_ER_B) + 2.0 * thickness * math.sqrt(_ER_VIA)
        )
        copper_only = PS_PER_MM * 20.0 * math.sqrt(_ER_F)
        via_and_layer = PS_PER_MM * (
            2.0 * thickness * math.sqrt(_ER_VIA) + 5.0 * (math.sqrt(_ER_B) - math.sqrt(_ER_F))
        )

        target_ps = delay_n2 + 5.0
        payload, _image = _run(
            _call_length(
                tools,
                board,
                [{"net": "N2", "target_ps": target_ps, "tolerance_ps": 0.05}],
            )
        )
        assert payload["success"] is True
        (item,) = payload["items"]
        assert item["status"] == "tuned"
        assert item["current_ps"] == pytest.approx(delay_n2, abs=1e-5)
        assert item["current_ps"] - copper_only == pytest.approx(via_and_layer, abs=1e-5)
        assert item["added_ps"] == pytest.approx(5.0, abs=0.05)
        assert item["achieved_ps"] == pytest.approx(target_ps, abs=0.05)
        assert item["added_ps"] == pytest.approx(_RATE_F * item["added_mm"], abs=1e-5)
        written = measure_net(board, "N2")
        assert written["delay_ps"] == pytest.approx(target_ps, abs=0.06)
        assert written["via_count"] == 2


class TestPsNoop:
    def test_inside_the_band_writes_nothing_and_leaves_no_bak(self, tools, tmp_path):
        board = _cross_layer_board(tmp_path, name="t4")
        current_ps = measure_net(board, "N1")["delay_ps"]
        before = _hash(board)
        payload, _image = _run(
            _call_length(
                tools,
                board,
                [{"net": "N1", "target_ps": current_ps + 0.5, "tolerance_ps": 1.0}],
            )
        )
        assert payload["success"] is True
        assert payload["written"] is False
        (item,) = payload["items"]
        assert item["status"] == "noop"
        assert item["added_mm"] == 0.0
        assert item["added_ps"] == 0.0
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")


class TestUnitFamilyErrors:
    def test_mixed_or_missing_families_are_structured_errors(self, tools, tmp_path):
        board = _cross_layer_board(tmp_path, name="t5")
        before = _hash(board)
        cases = [
            (
                {
                    "net": "N1",
                    "target_mm": 25.0,
                    "tolerance_mm": 0.05,
                    "target_ps": 100.0,
                    "tolerance_ps": 0.05,
                },
                {"target_mm", "tolerance_mm", "target_ps", "tolerance_ps"},
            ),
            (
                {"net": "N1", "target_mm": 25.0, "tolerance_ps": 0.05},
                {"target_mm", "tolerance_ps"},
            ),
            (
                {"net": "N1", "target_ps": 100.0, "tolerance_mm": 0.05},
                {"target_ps", "tolerance_mm"},
            ),
            (
                {"net": "N1"},
                {"unit family"},
            ),
        ]
        for raw, needles in cases:
            payload, _image = _run(_call_length(tools, board, [raw]))
            assert payload["success"] is False
            assert payload["written"] is False
            (item,) = payload["items"]
            assert item["status"] == "error"
            for needle in needles:
                assert needle in item["error"]
            assert _hash(board) == before
            assert not os.path.exists(board + ".bak")


class TestPsRefusals:
    def test_insufficient_amplitude_reports_shortfall_ps_only(self, tools, tmp_path):
        board = _cross_layer_board(tmp_path, name="t6a")
        current_ps = measure_net(board, "N2")["delay_ps"]
        before = _hash(board)
        payload, _image = _run(
            _call_length(
                tools,
                board,
                [{"net": "N2", "target_ps": current_ps + 50.0, "tolerance_ps": 0.05}],
                options={"amplitude_mm": 0.05},
            )
        )
        assert payload["success"] is False
        assert payload["written"] is False
        assert payload["reason"] == "insufficient amplitude"
        assert payload["shortfall_ps"] == pytest.approx(50.0, abs=1e-6)
        assert "shortfall_mm" not in payload
        (item,) = payload["items"]
        assert item["status"] == "refused"
        assert item["shortfall_ps"] == pytest.approx(50.0, abs=1e-6)
        assert "shortfall_mm" not in item
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    def test_mixed_units_report_both_shortfalls_and_write_nothing(self, tools, tmp_path):
        board = _cross_layer_board(tmp_path, name="t6b")
        current_ps = measure_net(board, "N2")["delay_ps"]
        before = _hash(board)
        payload, _image = _run(
            _call_length(
                tools,
                board,
                [
                    {"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.05},
                    {"net": "N2", "target_ps": current_ps + 50.0, "tolerance_ps": 0.05},
                ],
                options={"amplitude_mm": 0.05},
            )
        )
        assert payload["success"] is False
        assert payload["written"] is False
        assert payload["reason"] == "insufficient amplitude"
        assert payload["shortfall_mm"] == pytest.approx(5.0, abs=1e-6)
        assert payload["shortfall_ps"] == pytest.approx(50.0, abs=1e-6)
        assert _hash(board) == before


class TestSkewPsSideSelection:
    def test_delay_short_side_wins_over_mm_short_side(self, tools, tmp_path):
        board = _shortest_arm_reversal_pair(tmp_path, name="t7")
        before = pair_skew_from_file(board, "USB_P", "USB_N", include_delay=True)
        mm_short = "USB_P" if before["length_p_mm"] < before["length_n_mm"] else "USB_N"
        ps_short = "USB_P" if before["delay_p_ps"] < before["delay_n_ps"] else "USB_N"
        # The whole point of the fixture: the mm-short side is the ps-long side.
        assert mm_short != ps_short
        assert before["skew_ps"] > 2.0
        untouched = [record for record in skew_tests._records(board) if record[1] == mm_short]
        coupled_before = skew_tests._coupled_records(board)

        payload, _image = _run(
            _call_skew(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_ps": 0.05}],
                options={"max_uncoupled_mm": 50.0},
            )
        )
        (item,) = payload["items"]
        assert item["short_net"] == ps_short
        assert item["long_net"] == mm_short
        assert payload["success"] is True
        assert payload["written"] is True
        after = pair_skew_from_file(board, "USB_P", "USB_N", include_delay=True)
        assert item["max_skew_ps"] == pytest.approx(0.05)
        assert item["skew_before_ps"] == pytest.approx(before["skew_ps"], abs=1e-6)
        # The reported delays describe the board that remains (like skew_after).
        assert item["delay_p_ps"] == pytest.approx(after["delay_p_ps"], abs=1e-6)
        assert item["delay_n_ps"] == pytest.approx(after["delay_n_ps"], abs=1e-6)
        assert item["added_ps"] == pytest.approx(before["skew_ps"], abs=0.05)
        assert item["skew_after_ps"] <= 0.05 + 1e-9
        assert item["skew_after_ps"] == pytest.approx(after["skew_ps"], abs=1e-6)

        assert after["skew_ps"] <= 0.05 + 1e-6
        assert abs(after["delay_p_ps"] - after["delay_n_ps"]) <= 0.05 + 1e-6
        # The ps-long side (mm-short) is never touched; coupled copper is fixed.
        assert [
            record for record in skew_tests._records(board) if record[1] == mm_short
        ] == untouched
        assert skew_tests._coupled_records(board) == coupled_before

    def test_uncoupled_cap_still_refuses_and_writes_nothing(self, tools, tmp_path):
        board = _shortest_arm_reversal_pair(tmp_path, name="t7cap")
        before = _hash(board)
        payload, _image = _run(
            _call_skew(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_ps": 0.05}],
                options={"max_uncoupled_mm": 0.01},
            )
        )
        assert payload["success"] is False
        assert payload["written"] is False
        (item,) = payload["items"]
        assert item["status"] == "refused"
        assert item["reason"] == "uncoupled limit exceeded"
        assert item["uncoupled_mm"] > 0.01
        assert item["max_uncoupled_mm"] == pytest.approx(0.01)
        assert _hash(board) == before


class TestPsAcceptanceGaps:
    def test_cross_family_keys_are_rejected_both_ways(self, tools, tmp_path):
        board = _cross_layer_board(tmp_path, name="g1")
        before = _hash(board)
        for raw in (
            {"net": "N1", "target_mm": 25.0, "tolerance_ps": 0.5},
            {"net": "N1", "target_ps": 200.0, "tolerance_mm": 0.05},
        ):
            payload, _image = _run(_call_length(tools, board, [raw]))
            assert payload["success"] is False
            assert payload["written"] is False
            (item,) = payload["items"]
            assert item["status"] == "error"
            assert "mutually exclusive" in item["error"]
            assert _hash(board) == before
            assert not os.path.exists(board + ".bak")

    def test_mixed_units_one_refusal_blocks_the_tunable_mm_item(self, tools, tmp_path):
        board = _cross_layer_board(tmp_path, name="g2")
        current_ps = measure_net(board, "N2")["delay_ps"]
        before = _hash(board)
        payload, _image = _run(
            _call_length(
                tools,
                board,
                [
                    {"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.05},
                    {"net": "N2", "target_ps": current_ps + 100000.0, "tolerance_ps": 0.05},
                ],
            )
        )
        assert payload["success"] is False
        assert payload["written"] is False
        assert payload["reason"] == "insufficient amplitude"
        assert payload["shortfall_ps"] > 0
        items = _items_by_net(payload)
        assert items["N1"]["status"] == "tuned"
        assert items["N1"]["added_mm"] > 0
        assert items["N2"]["status"] == "refused"
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    def test_non_positive_tolerance_ps_is_a_structured_error(self, tools, tmp_path):
        board = _cross_layer_board(tmp_path, name="g3")
        before = _hash(board)
        for tolerance in (0.0, -0.5):
            payload, _image = _run(
                _call_length(
                    tools,
                    board,
                    [{"net": "N1", "target_ps": 200.0, "tolerance_ps": tolerance}],
                )
            )
            assert payload["success"] is False
            assert payload["written"] is False
            (item,) = payload["items"]
            assert item["status"] == "error"
            assert "tolerance_ps" in item["error"]
            assert _hash(board) == before

    def test_boolean_target_ps_is_rejected(self, tools, tmp_path):
        board = _cross_layer_board(tmp_path, name="g4")
        before = _hash(board)
        payload, _image = _run(
            _call_length(
                tools,
                board,
                [{"net": "N1", "target_ps": True, "tolerance_ps": 0.5}],
            )
        )
        assert payload["success"] is False
        assert payload["written"] is False
        (item,) = payload["items"]
        assert item["status"] == "error"
        assert "target_ps" in item["error"]
        assert _hash(board) == before

    def test_refusal_envelope_shortfall_ps_is_the_full_unmet_delta(self, tools, tmp_path):
        board = _cross_layer_board(tmp_path, name="g5")
        current_ps = measure_net(board, "N2")["delay_ps"]
        before = _hash(board)
        payload, _image = _run(
            _call_length(
                tools,
                board,
                [{"net": "N2", "target_ps": current_ps + 12.5, "tolerance_ps": 0.05}],
                options={"amplitude_mm": 0.05},
            )
        )
        assert payload["success"] is False
        assert payload["written"] is False
        assert payload["reason"] == "insufficient amplitude"
        assert payload["shortfall_ps"] == pytest.approx(12.5, abs=1e-6)
        (item,) = payload["items"]
        assert item["shortfall_ps"] == pytest.approx(12.5, abs=1e-6)
        assert _hash(board) == before


class TestPsPostWriteRollback:
    def test_written_delay_mismatch_rolls_back_and_zeroes_ps(self, tools, tmp_path, monkeypatch):
        import kcaa.tools.pcb_routing_tools as routing_tools

        board = _cross_layer_board(tmp_path, name="ps_rollback")
        current_ps = measure_net(board, "N2")["delay_ps"]
        before = _hash(board)
        real_save = routing_tools.save_pcb
        real_measure = routing_tools.measure_net
        armed = {"on": False}

        def save_then_arm(path, data):
            written = real_save(path, data)
            armed["on"] = True
            return written

        def delay_off_by_one(path, net, **kwargs):
            result = dict(real_measure(path, net, **kwargs))
            if armed["on"] and net == "N2" and result.get("delay_ps") is not None:
                result["delay_ps"] = result["delay_ps"] + 1.0
            return result

        monkeypatch.setattr(routing_tools, "save_pcb", save_then_arm)
        monkeypatch.setattr(routing_tools, "measure_net", delay_off_by_one)

        payload, _image = _run(
            _call_length(
                tools,
                board,
                [{"net": "N2", "target_ps": current_ps + 5.0, "tolerance_ps": 0.05}],
            )
        )

        assert payload["success"] is False
        assert payload["written"] is False
        (item,) = payload["items"]
        assert item["status"] == "error"
        assert "post-write delay" in item["error"]
        # The rollback/zeroing branch ran: the plan is kept, the measured
        # added delay no longer claims to be on the board.
        assert item["planned_added_ps"] > 0.0
        assert item["added_ps"] == 0.0
        assert payload["total_added_ps"] == 0.0
        # written_* keeps the discarded write's measurement.  For ps items
        # the length field is informational; delay is authoritative.
        assert item["written_delay_ps"] is not None
        assert item["written_length_mm"] is not None
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")


class TestSkewUnitFamilyErrors:
    def test_mm_and_ps_bands_are_mutually_exclusive(self, tools, tmp_path):
        board = skew_tests.make_pair_board(tmp_path, name="t9")
        before = _hash(board)
        payload, _image = _run(
            _call_skew(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01, "max_skew_ps": 1.0}],
            )
        )
        assert payload["success"] is False
        assert payload["written"] is False
        (item,) = payload["items"]
        assert item["status"] == "error"
        assert "max_skew_mm" in item["error"]
        assert "max_skew_ps" in item["error"]
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")


_GOLDENS = Path(__file__).parent / "fixtures" / "tuning_goldens.json"


def _strip_render(value):
    if isinstance(value, dict):
        return {key: _strip_render(item) for key, item in value.items() if key != "render_image"}
    if isinstance(value, list):
        return [_strip_render(item) for item in value]
    return value


def _normalize(value, board):
    bak = board + ".bak"
    if isinstance(value, dict):
        return {key: _normalize(item, board) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize(item, board) for item in value]
    if isinstance(value, str):
        if value == bak:
            return "<BACKUP_PATH>"
        if value == board:
            return "<PCB_PATH>"
        return value.replace(bak, "<BACKUP_PATH>").replace(board, "<PCB_PATH>")
    return value


class TestGoldenRegression:
    def test_mm_only_requests_replay_byte_identically(self, tools, tmp_path, monkeypatch):
        # Rendering off: the golden locks the exact _route_payload text of the
        # response itself, so serialization format (separators/indent) is part
        # of the contract, not just the parsed object.
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "0")
        document = json.loads(_GOLDENS.read_text(encoding="utf-8"))
        assert len(document["cases"]) == 12
        assert document["provenance"]["base_sha"] == "cc83da26c2adfacccffe5c2b5d034f5d9bd822ac"
        for case in document["cases"]:
            workdir = tmp_path / case["name"]
            workdir.mkdir()
            request = case["request"]
            kwargs = {key: value for key, value in request.items() if key != "items"}
            if case["tool"] == "pcb_tune_length":
                board = tune_tests.make_board(workdir)
                raw = _call_length(tools, board, request["items"], **kwargs)
            else:
                board = skew_tests.make_pair_board(workdir, name=case["name"])
                raw = _call_skew(tools, board, request["items"], **kwargs)
            result = asyncio.run(raw)
            raw_text, _image = result if isinstance(result, tuple) else (result, None)
            normalized_text = raw_text.replace(board + ".bak", "<BACKUP_PATH>").replace(
                board, "<PCB_PATH>"
            )
            # True byte identity of the response: the exact serialized text,
            # not a re-serialized parse.  Serialization-format drift (spaces,
            # indentation, ensure_ascii) fails here.
            assert normalized_text == case["raw_text"], case["name"]

            payload = _normalize(json.loads(raw_text), board)

            assert not (_PS_KEYS & set(payload)), case["name"]
            for item in payload.get("items", []):
                assert not (_PS_KEYS & set(item)), case["name"]
            # Keep the structural lock too: key order and int/float spelling.
            assert json.dumps(payload) == json.dumps(case["payload"]), case["name"]
            assert _hash(board) == case["board_sha256"], case["name"]
            bak = board + ".bak"
            assert (
                hashlib.sha256(Path(bak).read_bytes()).hexdigest() if os.path.exists(bak) else None
            ) == case["bak_sha256_or_null"], case["name"]
