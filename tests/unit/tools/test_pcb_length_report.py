"""
Unit tests for kcaa/tools/pcb_length_tools.py — ``pcb_get_length_report``.

Boards are assembled the same way as ``tests/unit/router/test_length.py``:
a minimal hand-written footprint/pad skeleton plus copper emitted by the
product's own node emitters, persisted with ``save_pcb``.
"""

import json
import os

import pytest

from kcaa.router.path_postprocess import OutputSegment, emit_segment_nodes
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

FIXTURE_BOARD = os.path.join(os.path.dirname(__file__), "fixtures", "test_board.kicad_pcb")

_BOARD = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general
\t\t(thickness 1.6)
\t)
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(31 "B.Cu" signal)
\t)
\t(net "N1")
\t(net "N2")
\t(footprint "Test:PAD"
\t\t(layer "F.Cu")
\t\t(at 0 0)
\t\t(property "Reference" "A")
\t\t(pad "1" smd rect
\t\t\t(at 0 0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu")
\t\t\t(net "N1")
\t\t)
\t\t(pad "2" smd rect
\t\t\t(at 10 0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu")
\t\t\t(net "N1")
\t\t)
\t\t(pad "3" smd rect
\t\t\t(at 0 5)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu")
\t\t\t(net "N2")
\t\t)
\t\t(pad "4" smd rect
\t\t\t(at 3 5)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu")
\t\t\t(net "N2")
\t\t)
\t)
)
"""

_PRO = {
    "board": {"design_settings": {"rules": {"min_clearance": 0.2}}},
    "net_settings": {
        "classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.25}],
        "netclass_patterns": [],
    },
}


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
    from kcaa.tools.pcb_length_tools import register_pcb_length_tools

    mock = _MockMCP()
    register_pcb_length_tools(mock)
    return mock.tools


def _segment(x1, y1, x2, y2, layer="F.Cu", net="N1"):
    return OutputSegment(x1=x1, y1=y1, x2=x2, y2=y2, width=0.25, layer=layer, net=net)


def _append(path, nodes):
    data = load_pcb(path)
    data.extend(nodes)
    save_pcb(path, data)


@pytest.fixture
def routed_board(tmp_path):
    """Two N1 pads joined by 10 mm of F.Cu track; N2 pads unrouted."""
    pcb = tmp_path / "routed.kicad_pcb"
    pcb.write_text(_BOARD, encoding="utf-8")
    (tmp_path / "routed.kicad_pro").write_text(json.dumps(_PRO), encoding="utf-8")
    _append(str(pcb), emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0)]))
    return str(pcb)


def _write_dru(pcb_path, body):
    dru = pcb_path.replace(".kicad_pcb", ".kicad_dru")
    with open(dru, "w", encoding="utf-8") as fh:
        fh.write(body)
    return dru


def _length_rule(min_mm=None, max_mm=None, condition="A.Net == 'N1'", name="Length"):
    bounds = ""
    if min_mm is not None:
        bounds += f" (min {min_mm}mm)"
    if max_mm is not None:
        bounds += f" (max {max_mm}mm)"
    return (
        f'(version 1)\n(rule "{name}"\n\t(condition "{condition}")\n'
        f"\t(constraint length{bounds})\n\t(severity error)\n)\n"
    )


class TestScopes:
    def test_net_scope_measures_named_net(self, tools, routed_board):
        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="net", names=["N1"]
        )

        assert result["success"] is True
        assert result["scope"] == "net"
        assert result["count"] == 1
        (net,) = result["nets"]
        assert net["name"] == "N1"
        assert net["unrouted"] is False
        assert net["length_mm"] == pytest.approx(10.0, abs=1e-6)
        assert result["totals"]["length_mm"] == pytest.approx(10.0, abs=1e-6)

    def test_board_scope_measures_every_net(self, tools, routed_board):
        result = tools["pcb_get_length_report"](pcb_path=routed_board, ctx=None, scope="board")

        assert result["success"] is True
        assert result["count"] == 2
        by_name = {net["name"]: net for net in result["nets"]}
        assert by_name["N1"]["length_mm"] == pytest.approx(10.0, abs=1e-6)
        assert by_name["N2"]["unrouted"] is True
        assert by_name["N2"]["length_mm"] is None
        assert result["totals"]["routed_nets"] == 1
        assert result["totals"]["unrouted_nets"] == 1

    def test_pair_scope_requires_a_recognised_pair(self, tools, routed_board):
        """An unpaired net is an error, not an empty success."""
        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="pair", names=["N1"]
        )

        assert result["success"] is False
        assert result["scope"] == "pair"
        assert "differential-pair partner" in result["error"]

    def test_group_scope_requires_names(self, tools, routed_board):
        result = tools["pcb_get_length_report"](pcb_path=routed_board, ctx=None, scope="group")

        assert result["success"] is False
        assert result["scope"] == "group"
        assert "names" in result["error"]

    def test_unknown_scope_is_rejected(self, tools, routed_board):
        result = tools["pcb_get_length_report"](pcb_path=routed_board, ctx=None, scope="everything")

        assert result["success"] is False
        assert "'net', 'pair', 'group' or 'board'" in result["error"]

    def test_board_scope_rejects_names(self, tools, routed_board):
        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="board", names=["N1"]
        )

        assert result["success"] is False
        assert "names" in result["error"]

    def test_net_scope_requires_names(self, tools, routed_board):
        result = tools["pcb_get_length_report"](pcb_path=routed_board, ctx=None, scope="net")

        assert result["success"] is False
        assert "names" in result["error"]

    def test_unknown_net_name_is_an_error(self, tools, routed_board):
        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="net", names=["N1", "NOPE"]
        )

        assert result["success"] is False
        assert "NOPE" in result["error"]

    def test_missing_board_is_an_error(self, tools, tmp_path):
        result = tools["pcb_get_length_report"](
            pcb_path=str(tmp_path / "missing.kicad_pcb"), ctx=None, scope="board"
        )

        assert result["success"] is False
        assert "not found" in result["error"].lower()


class TestOptions:
    def test_defaults_are_echoed(self, tools, routed_board):
        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="net", names=["N1"]
        )

        assert result["options"] == {
            "pad_to_pad": True,
            "per_layer": False,
            "with_rules": True,
            "render": False,
            "max_uncoupled_mm": None,
        }
        assert "per_layer" not in result["nets"][0]

    def test_option_keys_are_validated(self, tools, routed_board):
        result = tools["pcb_get_length_report"](
            pcb_path=routed_board,
            ctx=None,
            scope="net",
            names=["N1"],
            options={"pad2pad": True},
        )

        assert result["success"] is False
        assert "pad2pad" in result["error"]

    def test_option_values_must_be_booleans(self, tools, routed_board):
        result = tools["pcb_get_length_report"](
            pcb_path=routed_board,
            ctx=None,
            scope="net",
            names=["N1"],
            options={"pad_to_pad": 1},
        )

        assert result["success"] is False
        assert "boolean" in result["error"]

    def test_pad_to_pad_false_counts_every_written_track(self, tools, routed_board):
        _append(
            routed_board,
            emit_segment_nodes([_segment(5.0, 0.0, 5.0, 4.0)]),
        )

        result = tools["pcb_get_length_report"](
            pcb_path=routed_board,
            ctx=None,
            scope="net",
            names=["N1"],
            options={"pad_to_pad": False},
        )

        assert result["nets"][0]["length_mm"] == pytest.approx(14.0, abs=1e-6)

    def test_per_layer_option_populates_breakdown(self, tools, routed_board):
        result = tools["pcb_get_length_report"](
            pcb_path=routed_board,
            ctx=None,
            scope="net",
            names=["N1"],
            options={"per_layer": True},
        )

        (layer,) = result["nets"][0]["per_layer"]
        assert layer["layer"] == "F.Cu"
        assert layer["track_mm"] == pytest.approx(10.0, abs=1e-6)
        assert layer["measured_mm"] == pytest.approx(10.0, abs=1e-6)

    def test_render_returns_an_image_content_block(self, tools, routed_board):
        """render=True now really renders and returns (json_text, Image)."""
        from fastmcp.utilities.types import Image

        raw = tools["pcb_get_length_report"](
            pcb_path=routed_board,
            ctx=None,
            scope="net",
            names=["N1"],
            options={"render": True},
        )

        assert isinstance(raw, tuple) and len(raw) == 2
        payload = json.loads(raw[0])
        assert payload["success"] is True
        assert payload["render"]["requested"] is True
        assert payload["render"]["rendered"] is True
        assert payload["render"]["bytes"] > 0
        image = raw[1]
        assert isinstance(image, Image)
        assert image.data[:8] == b"\x89PNG\r\n\x1a\n"

    def test_stackup_reports_where_the_numbers_came_from(self, tools, routed_board):
        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="net", names=["N1"]
        )

        assert result["stackup"]["thickness_mm"] == pytest.approx(1.6)
        assert result["stackup"]["thickness_source"] == "general"
        assert result["stackup"]["eps_source"] == "default"
        assert result["stackup"]["layer_eps_r"]["F.Cu"] == pytest.approx(4.5)


class TestRules:
    def test_length_min_and_max_pass(self, tools, routed_board):
        _write_dru(routed_board, _length_rule(min_mm=9.0, max_mm=11.0))

        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="net", names=["N1"]
        )

        checks = result["nets"][0]["rules"]
        assert [(c["constraint"], c["bound"], c["pass"]) for c in checks] == [
            ("length", "min", True),
            ("length", "max", True),
        ]
        assert checks[0]["limit_mm"] == pytest.approx(9.0)
        assert checks[0]["actual_mm"] == pytest.approx(10.0, abs=1e-6)
        # The emitted JSON key must remain exactly "pass".
        assert "pass" in checks[0]
        from kcaa.tools.pcb_length_tools import _VERDICT_KEY

        assert _VERDICT_KEY == "pass"
        assert result["rules"]["failed"] == 0

    def test_length_violation_fails_the_bound(self, tools, routed_board):
        _write_dru(routed_board, _length_rule(min_mm=12.0))

        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="net", names=["N1"]
        )

        (check,) = result["nets"][0]["rules"]
        assert check["bound"] == "min"
        assert check["pass"] is False
        assert result["rules"]["failed"] == 1

    def test_rule_for_another_net_does_not_apply(self, tools, routed_board):
        _write_dru(
            routed_board,
            _length_rule(min_mm=1.0, max_mm=2.0, condition="A.Net == 'N2'"),
        )

        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="net", names=["N1"]
        )

        assert result["nets"][0]["rules"] == []
        assert result["rules"]["checks"] == 0

    def test_generic_condition_applies_to_every_net(self, tools, routed_board):
        _write_dru(routed_board, _length_rule(min_mm=1.0, condition="A.Type == 'track'"))

        result = tools["pcb_get_length_report"](pcb_path=routed_board, ctx=None, scope="board")

        by_name = {net["name"]: net for net in result["nets"]}
        assert by_name["N1"]["rules"][0]["pass"] is True
        # Unrouted N2 has no length to compare: reported, never guessed.
        n2_check = by_name["N2"]["rules"][0]
        assert n2_check["pass"] is None
        assert n2_check["actual_mm"] is None
        assert result["rules"]["not_evaluated"] == 1

    def test_netclass_condition_matches_via_resolved_class(self, tools, routed_board):
        _write_dru(
            routed_board,
            _length_rule(min_mm=9.0, condition="A.NetClass == 'Default'"),
        )

        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="net", names=["N1"]
        )

        assert result["nets"][0]["rules"][0]["pass"] is True

    def test_skew_is_reported_but_not_faked(self, tools, routed_board):
        dru = (
            '(version 1)\n(rule "Skew"\n\t(condition "A.Net == \'N1\'")\n'
            "\t(constraint skew (max 0.1mm))\n)\n"
        )
        _write_dru(routed_board, dru)

        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="net", names=["N1"]
        )

        (check,) = result["nets"][0]["rules"]
        assert check["constraint"] == "skew"
        assert check["limit_mm"] == pytest.approx(0.1)
        assert check["pass"] is None
        assert "pair" in check["reason"]

    def test_with_rules_false_omits_rules(self, tools, routed_board):
        _write_dru(routed_board, _length_rule(min_mm=9.0))

        result = tools["pcb_get_length_report"](
            pcb_path=routed_board,
            ctx=None,
            scope="net",
            names=["N1"],
            options={"with_rules": False},
        )

        assert "rules" not in result
        assert "rules" not in result["nets"][0]

    def test_missing_project_still_reads_dru_rules(self, tools, tmp_path, isolated_project_search):
        pcb = tmp_path / "no_project.kicad_pcb"
        pcb.write_text(_BOARD, encoding="utf-8")
        _append(str(pcb), emit_segment_nodes([_segment(0.0, 0.0, 10.0, 0.0)]))
        _write_dru(str(pcb), _length_rule(min_mm=9.0))

        result = tools["pcb_get_length_report"](
            pcb_path=str(pcb),
            ctx=None,
            scope="net",
            names=["N1"],
        )

        assert result["success"] is True
        assert result["nets"][0]["rules"][0]["pass"] is True


class TestReadOnly:
    def test_board_file_is_byte_identical_after_report(self, tools, routed_board):
        before = open(routed_board, "rb").read()
        bak = routed_board + ".bak"
        if os.path.exists(bak):
            os.remove(bak)

        tools["pcb_get_length_report"](pcb_path=routed_board, ctx=None, scope="board")
        tools["pcb_get_length_report"](pcb_path=routed_board, ctx=None, scope="net", names=["N1"])

        assert open(routed_board, "rb").read() == before
        assert not os.path.exists(bak)


# ---------------------------------------------------------------------------
# scope="pair"
# ---------------------------------------------------------------------------


def _pair_board(tmp_path, *, name="pair_report", blocker=False):
    """Write a routed differential-pair board (product writers only)."""
    from kcaa.router.pair import PairRouteRequest, route_diff_pair
    from kcaa.router.path_postprocess import emit_arc_nodes, emit_segment_nodes
    from kcaa.utils.net_settings import set_net_class_in_pro

    pcb = tmp_path / f"{name}.kicad_pcb"
    pad = (
        '\t\t(pad "1" smd rect (at 0 -1.6) (size 0.5 0.5) (layers "F.Cu") (net "USB_P"))\n'
        '\t\t(pad "2" smd rect (at 0 1.6) (size 0.5 0.5) (layers "F.Cu") (net "USB_N"))\n'
    )
    board = (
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
        '\t(net "USB_P")\n'
        '\t(net "USB_N")\n'
        '\t(net "GND")\n'
        f'\t(footprint "Test:J1"\n\t\t(layer "F.Cu")\n\t\t(at 0 0)\n'
        f'\t\t(property "Reference" "J1")\n{pad}\t)\n'
        f'\t(footprint "Test:J2"\n\t\t(layer "F.Cu")\n\t\t(at 20 0)\n'
        f'\t\t(property "Reference" "J2")\n{pad}\t)\n'
    )
    if blocker:
        board += (
            '\t(footprint "Test:BLOCK"\n\t\t(layer "F.Cu")\n\t\t(at 10 0)\n'
            '\t\t(property "Reference" "D1")\n'
            '\t\t(pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") '
            '(net "GND"))\n\t)\n'
        )
    board += (
        "\t(gr_rect (start -5 -5) (end 25 5) (stroke (width 0.1) (type solid)) "
        '(fill none) (layer "Edge.Cuts"))\n)\n'
    )
    pcb.write_text(board, encoding="utf-8")
    save_pcb(str(pcb), load_pcb(str(pcb)))
    if os.path.exists(str(pcb) + ".bak"):
        os.remove(str(pcb) + ".bak")

    pro = tmp_path / f"{name}.kicad_pro"
    pro.write_text(
        json.dumps(
            {
                "board": {
                    "design_settings": {
                        "rules": {
                            "min_clearance": 0.2,
                            "min_track_width": 0.15,
                            "min_via_size": 0.5,
                            "min_through_drill": 0.25,
                        }
                    }
                },
                "net_settings": {
                    "classes": [
                        {
                            "name": "Default",
                            "clearance": 0.2,
                            "track_width": 0.2,
                            "via_diameter": 0.6,
                            "via_drill": 0.3,
                        }
                    ],
                    "netclass_patterns": [],
                },
            }
        ),
        encoding="utf-8",
    )
    set_net_class_in_pro(
        str(pro),
        "Default",
        {
            "diff_pair_width": 0.2,
            "diff_pair_gap": 0.2,
            "diff_pair_via_gap": 0.2,
        },
    )

    result = route_diff_pair(
        PairRouteRequest(
            pcb_path=str(pcb),
            ref_p="J1",
            pad_p="1",
            ref_n="J2",
            pad_n="2",
            net_p="USB_P",
            net_n="USB_N",
        )
    )
    data = load_pcb(str(pcb))
    data.extend(emit_segment_nodes(result.segments))
    data.extend(emit_arc_nodes(result.arcs))
    save_pcb(str(pcb), data)
    return str(pcb), result


def _independent_lengths(pcb_path):
    """Recompute per-net copper lengths from the file, without length.py."""
    import math

    from kcaa.utils.sexp_utils import sym_str as _sym

    def _net(item):
        for sub in item:
            if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "net":
                return _sym(sub[1]) if isinstance(sub[1], str) else None
        return None

    def _point(item, tag):
        for sub in item:
            if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == tag:
                return (float(sub[1]), float(sub[2]))
        return None

    totals = {"USB_P": 0.0, "USB_N": 0.0}
    for item in load_pcb(pcb_path):
        if not (isinstance(item, list) and item):
            continue
        tag = _sym(item[0])
        net = _net(item)
        if net not in totals:
            continue
        if tag == "segment":
            (x1, y1), (x2, y2) = _point(item, "start"), _point(item, "end")
            totals[net] += math.hypot(x2 - x1, y2 - y1)
        elif tag == "arc":
            start, mid, end = _point(item, "start"), _point(item, "mid"), _point(item, "end")
            ax, ay = start
            bx, by = mid
            cx, cy = end
            d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
            assert abs(d) > 1e-12
            ux = (
                (ax * ax + ay * ay) * (by - cy)
                + (bx * bx + by * by) * (cy - ay)
                + (cx * cx + cy * cy) * (ay - by)
            ) / d
            uy = (
                (ax * ax + ay * ay) * (cx - bx)
                + (bx * bx + by * by) * (ax - cx)
                + (cx * cx + cy * cy) * (bx - ax)
            ) / d
            radius = math.hypot(ax - ux, ay - uy)
            a0 = math.atan2(ay - uy, ax - ux)
            am = math.atan2(by - uy, bx - ux)
            a1 = math.atan2(cy - uy, cx - ux)
            tau = 2.0 * math.pi
            ccw = (a1 - a0) % tau
            mid_off = (am - a0) % tau
            sweep = ccw if mid_off <= ccw else ccw - tau
            totals[net] += abs(sweep) * radius
    return totals


class TestPairScope:
    def test_reports_skew_from_written_geometry(self, tools, tmp_path):
        """Acceptance 2: skew equals an independent file recomputation."""
        pcb, routed = _pair_board(tmp_path, name="report_detour", blocker=True)

        result = tools["pcb_get_length_report"](
            pcb_path=pcb, ctx=None, scope="pair", names=["USB_P"]
        )

        assert result["success"] is True
        assert result["pair_count"] == 1
        (pair,) = result["pairs"]
        assert pair["name"] == "USB_P/USB_N"
        assert pair["nets"] == ["USB_P", "USB_N"]

        totals = _independent_lengths(pcb)
        independent_skew = abs(totals["USB_P"] - totals["USB_N"])
        assert pair["skew_mm"] == pytest.approx(independent_skew, abs=1e-6)
        assert pair["length_p_mm"] == pytest.approx(totals["USB_P"], abs=1e-6)
        assert pair["length_n_mm"] == pytest.approx(totals["USB_N"], abs=1e-6)
        assert pair["skew_mm"] > 0  # the detour really is asymmetric

    def test_reports_coupling_at_netclass_gap(self, tools, tmp_path):
        pcb, routed = _pair_board(tmp_path, name="report_coupled")

        result = tools["pcb_get_length_report"](
            pcb_path=pcb, ctx=None, scope="pair", names=["USB_P"]
        )

        (pair,) = result["pairs"]
        assert pair["gap_mm"] == pytest.approx(0.2)
        assert pair["width_mm"] == pytest.approx(0.2)
        assert pair["measured_gap_mm"] == pytest.approx(0.2, abs=5e-6)
        assert pair["coupled_mm"] == pytest.approx(20.0, abs=1e-3)
        assert pair["uncoupled_mm"] == pytest.approx(2.8, abs=1e-3)
        assert pair["coupled_ratio"] == pytest.approx(20.0 / 22.8, abs=1e-3)
        assert pair["max_uncoupled_mm"] is None
        assert pair["uncoupled_within_limit"] is None

    def test_uncoupled_limit_option_is_evaluated(self, tools, tmp_path):
        pcb, routed = _pair_board(tmp_path, name="report_limit")

        result = tools["pcb_get_length_report"](
            pcb_path=pcb,
            ctx=None,
            scope="pair",
            names=["USB_P"],
            options={"max_uncoupled_mm": 2.0},
        )

        (pair,) = result["pairs"]
        assert pair["max_uncoupled_mm"] == pytest.approx(2.0)
        assert pair["uncoupled_within_limit"] is False

    def test_slash_form_names_the_same_pair(self, tools, tmp_path):
        pcb, routed = _pair_board(tmp_path, name="report_slash")

        result = tools["pcb_get_length_report"](
            pcb_path=pcb, ctx=None, scope="pair", names=["USB_N/USB_P"]
        )

        (pair,) = result["pairs"]
        assert pair["name"] == "USB_P/USB_N"
        assert pair["skew_mm"] == pytest.approx(0.0, abs=1e-6)

    def test_unknown_or_unpaired_identifiers_are_errors(self, tools, tmp_path):
        pcb, routed = _pair_board(tmp_path, name="report_errors", blocker=True)

        unpaired = tools["pcb_get_length_report"](
            pcb_path=pcb, ctx=None, scope="pair", names=["NOPE"]
        )
        assert unpaired["success"] is False
        assert "Unknown net" in unpaired["error"]

        bogus = tools["pcb_get_length_report"](
            pcb_path=pcb, ctx=None, scope="pair", names=["USB_P/GND"]
        )
        assert bogus["success"] is False
        assert "not a recognised differential pair" in bogus["error"]

    def test_max_uncoupled_is_pair_scope_only(self, tools, tmp_path):
        pcb, routed = _pair_board(tmp_path, name="report_scope_only")

        result = tools["pcb_get_length_report"](
            pcb_path=pcb,
            ctx=None,
            scope="net",
            names=["USB_P"],
            options={"max_uncoupled_mm": 2.0},
        )
        assert result["success"] is False
        assert "only valid with scope='pair'" in result["error"]

    def test_pair_scope_render_returns_image(self, tools, tmp_path):
        from fastmcp.utilities.types import Image

        pcb, routed = _pair_board(tmp_path, name="report_render")

        raw = tools["pcb_get_length_report"](
            pcb_path=pcb,
            ctx=None,
            scope="pair",
            names=["USB_P"],
            options={"render": True},
        )

        assert isinstance(raw, tuple)
        payload = json.loads(raw[0])
        assert payload["render"]["rendered"] is True
        assert isinstance(raw[1], Image)


# ---------------------------------------------------------------------------
# scope="group"
# ---------------------------------------------------------------------------


def _group_board(tmp_path, name="group"):
    """Two routed nets of different lengths (20 mm and 15 mm)."""
    from kcaa.utils.net_settings import set_net_class_in_pro

    pcb = tmp_path / f"{name}.kicad_pcb"
    pcb.write_text(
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
        '\t(net "N1")\n'
        '\t(net "N2")\n'
        '\t(footprint "Test:J1"\n\t\t(layer "F.Cu")\n\t\t(at 0 0)\n'
        '\t\t(property "Reference" "J1")\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))\n\t)\n'
        '\t(footprint "Test:J2"\n\t\t(layer "F.Cu")\n\t\t(at 20 0)\n'
        '\t\t(property "Reference" "J2")\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))\n\t)\n'
        '\t(footprint "Test:K1"\n\t\t(layer "F.Cu")\n\t\t(at 0 5)\n'
        '\t\t(property "Reference" "K1")\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))\n\t)\n'
        '\t(footprint "Test:K2"\n\t\t(layer "F.Cu")\n\t\t(at 15 5)\n'
        '\t\t(property "Reference" "K2")\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))\n\t)\n'
        '\t(segment (start 0 0) (end 20 0) (width 0.2) (layer "F.Cu") (net "N1"))\n'
        '\t(segment (start 0 5) (end 15 5) (width 0.2) (layer "F.Cu") (net "N2"))\n'
        "\t(gr_rect (start -10 -10) (end 30 15) (stroke (width 0.1) (type solid)) "
        '(fill none) (layer "Edge.Cuts"))\n)\n',
        encoding="utf-8",
    )
    save_pcb(str(pcb), load_pcb(str(pcb)))
    if os.path.exists(str(pcb) + ".bak"):
        os.remove(str(pcb) + ".bak")
    pro = tmp_path / f"{name}.kicad_pro"
    pro.write_text(
        json.dumps(
            {
                "board": {"design_settings": {"rules": {"min_clearance": 0.2}}},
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


_POUR_BOARD = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general
\t\t(thickness 1.6)
\t)
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t)
\t(footprint "Test:A"
\t\t(layer "F.Cu")
\t\t(at 0 0)
\t\t(property "Reference" "A")
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "POUR1"))
\t\t(pad "2" smd rect (at 5 0) (size 0.5 0.5) (layers "F.Cu") (net "POUR1"))
\t\t(pad "3" smd rect (at 0 5) (size 0.5 0.5) (layers "F.Cu") (net "POUR2"))
\t\t(pad "4" smd rect (at 5 5) (size 0.5 0.5) (layers "F.Cu") (net "POUR2"))
\t)
\t(zone
\t\t(net "POUR1")
\t\t(layer "F.Cu")
\t\t(hatch edge 0.5)
\t\t(connect_pads yes (clearance 0.2))
\t\t(min_thickness 0.25)
\t\t(fill yes)
\t\t(polygon (pts (xy -1 -1) (xy 6 -1) (xy 6 1) (xy -1 1)))
\t\t(filled_polygon
\t\t\t(layer "F.Cu")
\t\t\t(pts (xy -1 -1) (xy 6 -1) (xy 6 1) (xy -1 1))
\t\t)
\t)
\t(zone
\t\t(net "POUR2")
\t\t(layer "F.Cu")
\t\t(hatch edge 0.5)
\t\t(connect_pads yes (clearance 0.2))
\t\t(min_thickness 0.25)
\t\t(fill yes)
\t\t(polygon (pts (xy -1 4) (xy 6 4) (xy 6 6) (xy -1 6)))
\t\t(filled_polygon
\t\t\t(layer "F.Cu")
\t\t\t(pts (xy -1 4) (xy 6 4) (xy 6 6) (xy -1 6))
\t\t)
\t)
)
"""


def _pour_board(tmp_path, name="pour"):
    """Two nets, each joined only by its own filled zone."""
    pcb = tmp_path / f"{name}.kicad_pcb"
    pcb.write_text(_POUR_BOARD, encoding="utf-8")
    (tmp_path / f"{name}.kicad_pro").write_text(json.dumps(_PRO), encoding="utf-8")
    return str(pcb)


class TestPourOnlyNets:
    """A pour-only net is routed, has no measured length, and says why."""

    def test_group_longest_is_none_when_every_member_is_pour_only(self, tools, tmp_path):
        pcb = _pour_board(tmp_path, name="pour_group")

        result = tools["pcb_get_length_report"](
            pcb_path=pcb, ctx=None, scope="group", names=["POUR1", "POUR2"]
        )

        group = result["group"]
        assert group["lengths"] == {"POUR1": None, "POUR2": None}
        assert group["longest"] is None
        assert group["spread_mm"] is None
        assert group["unrouted"] == []
        assert {net["length_unavailable_reason"] for net in result["nets"]} == {
            "pour_only_connection"
        }

    def test_length_rule_does_not_call_a_pour_only_net_unrouted(self, tools, tmp_path):
        pcb = _pour_board(tmp_path, name="pour_rules")
        _write_dru(
            pcb,
            _length_rule(min_mm=1.0, max_mm=20.0, condition="A.Net == 'POUR1'", name="PourLen"),
        )

        result = tools["pcb_get_length_report"](
            pcb_path=pcb, ctx=None, scope="net", names=["POUR1"]
        )

        (net,) = result["nets"]
        assert net["unrouted"] is False
        assert net["length_mm"] is None
        assert net["length_unavailable_reason"] == "pour_only_connection"
        checks = net["rules"]
        assert [check["bound"] for check in checks] == ["min", "max"]
        assert all(check["actual_mm"] is None for check in checks)
        assert all(check["pass"] is None for check in checks)
        assert {check["reason"] for check in checks} == {
            "net is routed only through a pour; no measured length"
        }

    def test_unrouted_net_rule_keeps_its_reason(self, tools, routed_board):
        _write_dru(
            routed_board,
            _length_rule(min_mm=1.0, max_mm=20.0, condition="A.Net == 'N2'", name="OpenLen"),
        )

        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="net", names=["N2"]
        )

        (net,) = result["nets"]
        assert net["unrouted"] is True
        assert net["length_unavailable_reason"] is None
        checks = net["rules"]
        assert [check["bound"] for check in checks] == ["min", "max"]
        assert all(check["pass"] is None for check in checks)
        assert {check["reason"] for check in checks} == {"net is unrouted; nothing measured"}


class TestGroupScope:
    def test_reports_spread_and_longest(self, tools, tmp_path):
        pcb = _group_board(tmp_path)

        result = tools["pcb_get_length_report"](
            pcb_path=pcb, ctx=None, scope="group", names=["N1", "N2"]
        )

        assert result["success"] is True
        group = result["group"]
        assert group["names"] == ["N1", "N2"]
        assert group["lengths"] == {
            "N1": pytest.approx(20.0, abs=1e-6),
            "N2": pytest.approx(15.0, abs=1e-6),
        }
        assert group["longest"] == "N1"
        assert group["spread_mm"] == pytest.approx(5.0, abs=1e-6)
        assert group["unrouted"] == []
        by_name = {net["name"]: net for net in result["nets"]}
        assert by_name["N1"]["length_mm"] == pytest.approx(20.0, abs=1e-6)
        assert by_name["N2"]["length_mm"] == pytest.approx(15.0, abs=1e-6)

    def test_single_member_spread_is_zero(self, tools, tmp_path):
        pcb = _group_board(tmp_path, name="group_single")
        result = tools["pcb_get_length_report"](pcb_path=pcb, ctx=None, scope="group", names=["N2"])
        assert result["group"]["longest"] == "N2"
        assert result["group"]["spread_mm"] == pytest.approx(0.0)

    def test_names_are_required(self, tools, tmp_path):
        pcb = _group_board(tmp_path, name="group_no_names")
        result = tools["pcb_get_length_report"](pcb_path=pcb, ctx=None, scope="group")
        assert result["success"] is False
        assert "names" in result["error"]

    def test_unknown_net_is_an_error(self, tools, tmp_path):
        pcb = _group_board(tmp_path, name="group_unknown")
        result = tools["pcb_get_length_report"](
            pcb_path=pcb, ctx=None, scope="group", names=["N1", "NOPE"]
        )
        assert result["success"] is False
        assert "NOPE" in result["error"]

    def test_group_render_returns_image(self, tools, tmp_path):
        from fastmcp.utilities.types import Image

        pcb = _group_board(tmp_path, name="group_render")
        raw = tools["pcb_get_length_report"](
            pcb_path=pcb,
            ctx=None,
            scope="group",
            names=["N1", "N2"],
            options={"render": True},
        )
        assert isinstance(raw, tuple)
        payload = json.loads(raw[0])
        assert payload["render"]["rendered"] is True
        assert isinstance(raw[1], Image)


class TestPairScopeLengthBasis:
    def test_pair_lengths_honour_pad_to_pad(self, tools, tmp_path):
        """Pair rows and per-net rows must use the same basis."""
        pcb, _routed = _pair_board(tmp_path, name="pair_basis")
        from kcaa.router.path_postprocess import emit_segment_nodes

        data = load_pcb(pcb)
        data.extend(
            emit_segment_nodes(
                [
                    OutputSegment(
                        x1=10.0,
                        y1=-0.2,
                        x2=10.0,
                        y2=-3.0,
                        width=0.2,
                        layer="F.Cu",
                        net="USB_P",
                    )
                ]
            )
        )
        save_pcb(pcb, data)

        for pad_to_pad in (True, False):
            result = tools["pcb_get_length_report"](
                pcb_path=pcb,
                ctx=None,
                scope="pair",
                names=["USB_P"],
                options={"pad_to_pad": pad_to_pad},
            )
            (pair,) = result["pairs"]
            rows = {net["name"]: net for net in result["nets"]}
            assert pair["length_p_mm"] == pytest.approx(rows["USB_P"]["length_mm"], abs=1e-6)
            assert pair["length_n_mm"] == pytest.approx(rows["USB_N"]["length_mm"], abs=1e-6)

    def test_pad_to_pad_false_includes_the_stub(self, tools, tmp_path):
        pcb, _routed = _pair_board(tmp_path, name="pair_basis_stub")
        from kcaa.router.path_postprocess import emit_segment_nodes

        data = load_pcb(pcb)
        data.extend(
            emit_segment_nodes(
                [
                    OutputSegment(
                        x1=10.0,
                        y1=-0.2,
                        x2=10.0,
                        y2=-3.0,
                        width=0.2,
                        layer="F.Cu",
                        net="USB_P",
                    )
                ]
            )
        )
        save_pcb(pcb, data)

        pad_result = tools["pcb_get_length_report"](
            pcb_path=pcb,
            ctx=None,
            scope="pair",
            names=["USB_P"],
            options={"pad_to_pad": True},
        )
        copper_result = tools["pcb_get_length_report"](
            pcb_path=pcb,
            ctx=None,
            scope="pair",
            names=["USB_P"],
            options={"pad_to_pad": False},
        )
        pad_pair = pad_result["pairs"][0]
        copper_pair = copper_result["pairs"][0]
        assert copper_pair["length_p_mm"] == pytest.approx(pad_pair["length_p_mm"] + 2.8, abs=1e-6)


class TestReportRenderPaths:
    def test_each_net_is_its_own_polyline(self, tools, tmp_path, monkeypatch):
        import kcaa.tools.pcb_length_tools as length_tools

        captured: dict = {}

        def fake_render(pcb_path, **kwargs):
            captured.update(kwargs)
            return ["fake"], b"\x89PNG\r\n\x1a\n", {"render_width_px": 1}

        monkeypatch.setattr(length_tools, "render_route_attempt", fake_render)
        pcb = _group_board(tmp_path, name="render_paths")

        raw = tools["pcb_get_length_report"](
            pcb_path=pcb,
            ctx=None,
            scope="group",
            names=["N1", "N2"],
            options={"render": True},
        )

        assert isinstance(raw, tuple)
        paths = captured["attempted_paths"]
        assert len(paths) == 2
        # No path may jump between the two nets (N1 at y=0, N2 at y=5).
        for path in paths:
            ys = {round(point[1], 3) for point in path}
            assert len(ys) == 1
        assert {next(iter({round(pt[1], 3) for pt in path})) for path in paths} == {
            0.0,
            5.0,
        }

    def test_render_failure_for_one_net_is_recorded(self, tools, tmp_path, monkeypatch):
        import kcaa.tools.pcb_length_tools as length_tools

        real_polylines = length_tools.net_polylines
        captured: dict = {}

        def fake_polylines(pcb_path, net, **kwargs):
            if net == "N2":
                raise RuntimeError("boom")
            return real_polylines(pcb_path, net, **kwargs)

        def fake_render(pcb_path, **kwargs):
            captured.update(kwargs)
            return ["fake"], b"\x89PNG\r\n\x1a\n", {"render_width_px": 1}

        monkeypatch.setattr(length_tools, "net_polylines", fake_polylines)
        monkeypatch.setattr(length_tools, "render_route_attempt", fake_render)
        pcb = _group_board(tmp_path, name="render_degraded")

        raw = tools["pcb_get_length_report"](
            pcb_path=pcb,
            ctx=None,
            scope="group",
            names=["N1", "N2"],
            options={"render": True},
        )

        assert isinstance(raw, tuple)
        payload = json.loads(raw[0])
        assert payload["success"] is True
        assert payload["render"]["rendered"] is True
        assert payload["render"]["paths"] == 1
        assert payload["render"]["errors"] == [{"net": "N2", "error": "boom"}]
        assert len(captured["attempted_paths"]) == 1
