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

    def test_pair_scope_is_rejected_with_reason(self, tools, routed_board):
        result = tools["pcb_get_length_report"](
            pcb_path=routed_board, ctx=None, scope="pair", names=["N1"]
        )

        assert result["success"] is False
        assert result["scope"] == "pair"
        assert "pair" in result["error"]
        assert "pair routing" in result["error"]
        assert "not available yet" in result["error"]

    def test_group_scope_is_rejected_with_reason(self, tools, routed_board):
        result = tools["pcb_get_length_report"](pcb_path=routed_board, ctx=None, scope="group")

        assert result["success"] is False
        assert result["scope"] == "group"
        assert "length tuning" in result["error"]

    def test_unknown_scope_is_rejected(self, tools, routed_board):
        result = tools["pcb_get_length_report"](pcb_path=routed_board, ctx=None, scope="everything")

        assert result["success"] is False
        assert "'net' or 'board'" in result["error"]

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

    def test_render_flag_is_honest_about_not_rendering(self, tools, routed_board):
        result = tools["pcb_get_length_report"](
            pcb_path=routed_board,
            ctx=None,
            scope="net",
            names=["N1"],
            options={"render": True},
        )

        assert result["success"] is True
        assert result["render"]["requested"] is True
        assert result["render"]["rendered"] is False
        assert "P1" in result["render"]["reason"]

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
