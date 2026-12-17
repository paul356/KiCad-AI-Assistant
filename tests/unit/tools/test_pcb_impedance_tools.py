"""
Tests for ``kcaa/tools/pcb_impedance_tools.py`` — ``pcb_get_impedance`` and
``pcb_solve_impedance``.

Boards are hand-written ``.kicad_pcb`` text (a ``(setup (stackup ...))``
block plus literal ``segment``/``arc`` nodes), so no fixture-writing helper
touches a board and the read-only assertions see exactly what the tools saw.
Expected impedances are hardcoded from the closed forms of
:mod:`kcaa.router.impedance`'s taskbook, evaluated independently.
"""

import asyncio
import hashlib
import json
import os
from pathlib import Path

import pytest

from kcaa.tools.pcb_impedance_tools import register_pcb_impedance_tools
from kicad_plugin.tool_registry import TOOL_POLICIES

_NOTE = "rules are author-controlled; this tool never writes rules"

_PRO = {
    "net_settings": {
        "classes": [
            {"name": "Default", "clearance": 0.2, "track_width": 0.25},
            {
                "name": "RF",
                "track_width": 0.3,
                "diff_pair_width": 0.2,
                "diff_pair_gap": 0.15,
            },
            # The width a grid-limited 60 ohm solve on a 0.1 mm substrate hits.
            {"name": "THIN", "track_width": 0.118954},
        ],
        "netclass_patterns": [
            {"pattern": "N1", "netclass": "RF"},
            {"pattern": "N3", "netclass": "RF"},
        ],
    }
}

_STACKUP_2L = (
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) '
    '(material "FR4") (epsilon_r 4.2))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
)

_STACKUP_MASK = (
    '\t\t\t(layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))\n'
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) (epsilon_r 4.2))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))\n'
)

_STACKUP_4L = (
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "prepreg") (thickness 0.4) (epsilon_r 4.3))\n'
    '\t\t\t(layer "In1.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 2" (type "core") (thickness 0.4) (epsilon_r 4.5))\n'
    '\t\t\t(layer "In2.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 3" (type "prepreg") (thickness 0.6) (epsilon_r 4.3))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
)

_STACKUP_NO_ER = (
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
)

_STACKUP_NO_CU_THICKNESS = (
    '\t\t\t(layer "F.Cu" (type "copper"))\n'
    '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) (epsilon_r 4.2))\n'
    '\t\t\t(layer "B.Cu" (type "copper"))\n'
)

# KiCad <=9 wrote the net as (net <id> "NAME"); the width scan must see it.
_SEGMENTS_NET_ID = (
    "\t(segment\n\t\t(start 0 0)\n\t\t(end 10 0)\n\t\t(width 0.25)\n"
    '\t\t(layer "F.Cu")\n\t\t(net 1 "N1")\n\t)\n'
)

_SEGMENTS_2L = (
    "\t(segment\n\t\t(start 0 0)\n\t\t(end 10 0)\n\t\t(width 0.25)\n"
    '\t\t(layer "F.Cu")\n\t\t(net "N1")\n\t)\n'
    "\t(arc\n\t\t(start 10 0)\n\t\t(mid 12 2)\n\t\t(end 14 0)\n\t\t(width 0.25)\n"
    '\t\t(layer "F.Cu")\n\t\t(net "N1")\n\t)\n'
    # N2 carries two widths: 0.2 mm over 2 mm and 0.4 mm over 8 mm.
    "\t(segment\n\t\t(start 0 5)\n\t\t(end 2 5)\n\t\t(width 0.2)\n"
    '\t\t(layer "F.Cu")\n\t\t(net "N2")\n\t)\n'
    "\t(segment\n\t\t(start 2 5)\n\t\t(end 10 5)\n\t\t(width 0.4)\n"
    '\t\t(layer "F.Cu")\n\t\t(net "N2")\n\t)\n'
)

_SEGMENTS_4L = (
    "\t(segment\n\t\t(start 0 0)\n\t\t(end 10 0)\n\t\t(width 0.15)\n"
    '\t\t(layer "F.Cu")\n\t\t(net "N1")\n\t)\n'
    "\t(segment\n\t\t(start 0 1)\n\t\t(end 10 1)\n\t\t(width 0.15)\n"
    '\t\t(layer "In1.Cu")\n\t\t(net "N1")\n\t)\n'
    "\t(segment\n\t\t(start 0 2)\n\t\t(end 10 2)\n\t\t(width 0.15)\n"
    '\t\t(layer "In2.Cu")\n\t\t(net "N1")\n\t)\n'
    "\t(segment\n\t\t(start 0 3)\n\t\t(end 10 3)\n\t\t(width 0.15)\n"
    '\t\t(layer "B.Cu")\n\t\t(net "N1")\n\t)\n'
)


def _board_text(*, layers, stackup=None, segments="", nets=("N1", "N2", "N3")):
    layer_lines = "".join(f'\t\t({index} "{name}" signal)\n' for index, name in layers)
    net_lines = "".join(f'\t(net "{net}")\n' for net in nets)
    setup = f"\t(setup\n\t\t(stackup\n{stackup}\t\t)\n\t)\n" if stackup else ""
    return (
        '(kicad_pcb\n\t(version 20260206)\n\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n\t(general\n\t\t(thickness 1.6)\n\t)\n'
        f"\t(layers\n{layer_lines}\t)\n{setup}{net_lines}{segments})\n"
    )


_LAYERS_2L = ((0, "F.Cu"), (31, "B.Cu"))
_LAYERS_4L = ((0, "F.Cu"), (1, "In1.Cu"), (2, "In2.Cu"), (31, "B.Cu"))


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
    mock = _MockMCP()
    register_pcb_impedance_tools(mock)
    return mock.tools


def _write_board(directory, text, *, name="board", project=None):
    directory.mkdir(parents=True, exist_ok=True)
    pcb = directory / f"{name}.kicad_pcb"
    pcb.write_text(text, encoding="utf-8")
    if project is not None:
        (directory / f"{name}.kicad_pro").write_text(json.dumps(project), encoding="utf-8")
    return str(pcb)


@pytest.fixture
def stackup_board(tmp_path):
    return _write_board(
        tmp_path / "stackup",
        _board_text(layers=_LAYERS_2L, stackup=_STACKUP_2L, segments=_SEGMENTS_2L),
        project=_PRO,
    )


@pytest.fixture
def mask_board(tmp_path):
    return _write_board(
        tmp_path / "mask",
        _board_text(layers=_LAYERS_2L, stackup=_STACKUP_MASK, segments=_SEGMENTS_2L),
        project=_PRO,
    )


@pytest.fixture
def four_layer_board(tmp_path):
    return _write_board(
        tmp_path / "four",
        _board_text(layers=_LAYERS_4L, stackup=_STACKUP_4L, segments=_SEGMENTS_4L),
        project=_PRO,
    )


@pytest.fixture
def no_er_board(tmp_path):
    return _write_board(
        tmp_path / "no_er",
        _board_text(layers=_LAYERS_2L, stackup=_STACKUP_NO_ER, segments=_SEGMENTS_2L),
    )


@pytest.fixture
def no_cu_thickness_board(tmp_path):
    return _write_board(
        tmp_path / "no_cu_thickness",
        _board_text(layers=_LAYERS_2L, stackup=_STACKUP_NO_CU_THICKNESS, segments=_SEGMENTS_2L),
    )


@pytest.fixture
def net_id_board(tmp_path):
    return _write_board(
        tmp_path / "net_id",
        _board_text(layers=_LAYERS_2L, stackup=_STACKUP_2L, segments=_SEGMENTS_NET_ID),
    )


@pytest.fixture
def plain_board(tmp_path):
    """Two copper layers, no stackup and no project file."""
    return _write_board(
        tmp_path / "plain",
        _board_text(layers=_LAYERS_2L, segments=_SEGMENTS_2L),
    )


def _get(tools, *args, **kwargs):
    return asyncio.run(tools["pcb_get_impedance"](*args, **kwargs))


def _solve(tools, *args, **kwargs):
    return asyncio.run(tools["pcb_solve_impedance"](*args, **kwargs))


class TestGetImpedanceSources:
    def test_explicit_geometry_matches_the_published_anchor(self, tools, plain_board):
        """er=4.4, h=1.6, w=0.5, t=0: 112.4238 ohm (planex2d table)."""
        result = _get(tools, plain_board, "F.Cu", width_mm=0.5, h_mm=1.6, er=4.4, t_mm=0.0)

        assert result["success"] is True
        assert result["model"] == "microstrip_hj"
        assert result["z0_ohm"] == pytest.approx(112.4238, abs=0.05)
        assert result["eps_r_eff"] == pytest.approx(2.996269, abs=5e-4)
        assert result["geometry_source"] == "explicit"
        assert result["width_source"] == "explicit"
        assert result["zdiff_ohm"] is None
        assert result["geometry"]["w_mm"] == 0.5
        assert result["delay_ps_per_mm"] == pytest.approx(3.3356 * (2.996269**0.5), abs=1e-3)

    def test_net_mode_uses_the_written_width_and_the_stackup(self, tools, stackup_board):
        """w=0.25, h=1.53, er=4.2, t=0.035: 132.9922 ohm (H-J closed form)."""
        result = _get(tools, stackup_board, "F.Cu", net="N1")

        assert result["success"] is True
        assert result["z0_ohm"] == pytest.approx(132.9922, abs=0.01)
        assert result["geometry"]["w_mm"] == 0.25
        assert result["geometry"]["h_mm"] == 1.53
        assert result["geometry"]["er"] == 4.2
        assert result["geometry"]["t_mm"] == 0.035
        assert result["geometry_source"] == "stackup"
        assert result["width_source"] == "written"
        assert "reference_plane_assumed" in result["warnings"]
        # The written width (0.25) beats the netclass track_width (0.3).
        assert result["netclass_context"]["name"] == "RF"

    def test_netclass_mode_uses_its_track_width(self, tools, stackup_board):
        """w=0.3, h=1.53, er=4.2, t=0.035: 127.0450 ohm."""
        result = _get(tools, stackup_board, "F.Cu", netclass="RF")

        assert result["success"] is True
        assert result["geometry"]["w_mm"] == 0.3
        assert result["z0_ohm"] == pytest.approx(127.0450, abs=0.01)
        assert result["width_source"] == "netclass:track_width"
        assert result["netclass_context"] == {
            "name": "RF",
            "fields": {
                "track_width": 0.3,
                "diff_pair_width": 0.2,
                "diff_pair_gap": 0.15,
            },
        }

    def test_mixed_written_widths_use_the_dominant_one_and_warn(self, tools, stackup_board):
        """N2: 0.4 mm over 8 mm beats 0.2 mm over 2 mm; 117.4712 ohm."""
        result = _get(tools, stackup_board, "F.Cu", net="N2")

        assert result["success"] is True
        assert result["geometry"]["w_mm"] == 0.4
        assert result["z0_ohm"] == pytest.approx(117.4712, abs=0.01)
        assert "multiple_widths" in result["warnings"]

    def test_no_stackup_board_reports_the_documented_defaults(self, tools, plain_board):
        """h = 1.6 - 2*0.035, er 4.5, w 0.25: 129.2500 ohm."""
        result = _get(tools, plain_board, "F.Cu", width_mm=0.25)

        assert result["success"] is True
        assert result["geometry_source"] == "default"
        assert result["geometry"]["h_mm"] == pytest.approx(1.53)
        assert result["geometry"]["er"] == 4.5
        assert result["geometry"]["t_mm"] == pytest.approx(0.035)
        assert result["z0_ohm"] == pytest.approx(129.2500, abs=0.01)
        assert "no_stackup_default_geometry" in result["warnings"]
        assert "copper_thickness_defaulted" in result["warnings"]
        assert "thickness_source_general" in result["warnings"]

    def test_bottom_copper_uses_the_dielectric_above_it(self, tools, four_layer_board):
        """B.Cu substrate = 0.6 mm above it; F.Cu substrate = 0.4 mm below."""
        bottom = _get(tools, four_layer_board, "B.Cu", width_mm=0.15)
        top = _get(tools, four_layer_board, "F.Cu", width_mm=0.15)

        assert bottom["geometry"]["h_mm"] == pytest.approx(0.6)
        assert bottom["geometry"]["er"] == pytest.approx(4.3)
        assert bottom["z0_ohm"] == pytest.approx(113.8061, abs=0.01)
        assert top["geometry"]["h_mm"] == pytest.approx(0.4)
        assert top["z0_ohm"] == pytest.approx(99.3974, abs=0.01)

    def test_inner_copper_is_a_stripline(self, tools, four_layer_board):
        """b = 0.4 + 0.035 + 0.4, er = (0.4*4.3 + 0.4*4.5)/0.8 = 4.4."""
        result = _get(tools, four_layer_board, "In1.Cu", width_mm=0.15)

        assert result["success"] is True
        assert result["model"] == "symmetric_stripline"
        assert result["geometry"]["b_mm"] == pytest.approx(0.835)
        assert result["geometry"]["er"] == pytest.approx(4.4)
        assert result["z0_ohm"] == pytest.approx(66.5340, abs=0.01)
        assert "asymmetric_er_averaged" in result["warnings"]

    def test_asymmetric_inner_copper_is_a_structured_error(self, tools, four_layer_board):
        result = _get(tools, four_layer_board, "In2.Cu", width_mm=0.15)

        assert result["success"] is False
        assert "asymmetric_stripline_unsupported" in result["reason"]

    def test_declared_mask_cover_makes_the_top_layer_embedded(self, tools, mask_board):
        """cover = 0.01 mm; hp = 1.54 -> eps 3.3175, Z0 120.6270 ohm."""
        result = _get(tools, mask_board, "F.Cu", net="N1")

        assert result["success"] is True
        assert result["model"] == "embedded_microstrip"
        assert result["geometry"]["cover_mm"] == pytest.approx(0.01)
        assert result["eps_r_eff"] == pytest.approx(3.317544, abs=1e-4)
        assert result["z0_ohm"] == pytest.approx(120.6270, abs=0.01)


class TestGetImpedanceDifferential:
    def test_netclass_gap_and_width_drive_the_pair(self, tools, stackup_board):
        """w=0.2, h=0.2, gap=0.15, er=4.4, t=0.035: Z0 66.2805, Zdiff 101.5894."""
        result = _get(
            tools,
            stackup_board,
            "F.Cu",
            netclass="RF",
            differential=True,
            h_mm=0.2,
            er=4.4,
        )

        assert result["success"] is True
        assert result["model"] == "diff_microstrip"
        assert result["z0_ohm"] == pytest.approx(66.2805, abs=0.01)
        assert result["zdiff_ohm"] == pytest.approx(101.5894, abs=0.02)
        assert result["geometry"]["gap_mm"] == pytest.approx(0.15)
        assert result["geometry"]["w_mm"] == pytest.approx(0.2)
        assert result["in_range"] is True

    def test_explicit_gap_wins_and_pair_range_is_reported(self, tools, stackup_board):
        """A 1.53 mm substrate with a 0.15 mm gap is out of the s/h fit range."""
        result = _get(
            tools,
            stackup_board,
            "F.Cu",
            net="N1",
            differential=True,
            gap_mm=0.15,
        )

        assert result["success"] is True
        assert result["model"] == "diff_microstrip"
        assert result["in_range"] is False
        assert "s_over_h_out_of_range" in result["warnings"]
        assert result["zdiff_ohm"] > result["z0_ohm"]

    def test_missing_gap_is_a_structured_error(self, tools, plain_board):
        result = _get(
            tools,
            plain_board,
            "F.Cu",
            width_mm=0.25,
            differential=True,
            h_mm=0.2,
            er=4.4,
        )

        assert result["success"] is False
        assert result["reason"] == "gap_required_for_differential"

    def test_embedded_differential_is_refused(self, tools, mask_board):
        result = _get(
            tools,
            mask_board,
            "F.Cu",
            width_mm=0.25,
            gap_mm=0.15,
            differential=True,
        )

        assert result["success"] is False
        assert result["reason"] == "embedded_differential_unsupported"

    def test_unresolvable_width_is_a_structured_error(self, tools, plain_board):
        result = _get(tools, plain_board, "F.Cu", net="N3")

        assert result["success"] is False
        assert result["reason"] == "width_required"


class TestWarningProvenance:
    def test_partial_override_keeps_unrelated_defaulting_warnings(self, tools, no_er_board):
        plain = _get(tools, no_er_board, "F.Cu", width_mm=0.25)
        overridden = _get(tools, no_er_board, "F.Cu", width_mm=0.25, t_mm=0.05)
        fixed = _get(tools, no_er_board, "F.Cu", width_mm=0.25, er=4.2)

        assert plain["geometry_source"] == "stackup"
        assert "eps_defaulted" in plain["warnings"]
        # Overriding the copper thickness must not silence the er default.
        assert overridden["geometry_source"] == "explicit"
        assert "eps_defaulted" in overridden["warnings"]
        assert overridden["geometry"]["t_mm"] == pytest.approx(0.05)
        assert fixed["success"] is True
        assert "eps_defaulted" not in fixed["warnings"]

    def test_partial_override_keeps_the_copper_thickness_default(
        self, tools, no_cu_thickness_board
    ):
        plain = _get(tools, no_cu_thickness_board, "F.Cu", width_mm=0.25)
        overridden = _get(tools, no_cu_thickness_board, "F.Cu", width_mm=0.25, er=4.0)
        fixed = _get(tools, no_cu_thickness_board, "F.Cu", width_mm=0.25, t_mm=0.035)

        assert "copper_thickness_defaulted" in plain["warnings"]
        # Overriding er must not silence the copper default.
        assert "copper_thickness_defaulted" in overridden["warnings"]
        assert overridden["geometry"]["er"] == pytest.approx(4.0)
        assert fixed["success"] is True
        assert "copper_thickness_defaulted" not in fixed["warnings"]

    def test_height_override_keeps_the_no_stackup_er_default(self, tools, plain_board):
        """The no-stackup er default is signalled only by eps_source_default."""
        plain = _get(tools, plain_board, "F.Cu", width_mm=0.25)
        overridden = _get(tools, plain_board, "F.Cu", width_mm=0.25, h_mm=1.4)
        fixed = _get(tools, plain_board, "F.Cu", width_mm=0.25, h_mm=1.4, er=4.0)

        assert "eps_source_default" in plain["warnings"]
        assert "eps_source_default" in overridden["warnings"]
        assert overridden["geometry"]["h_mm"] == pytest.approx(1.4)
        assert overridden["geometry"]["er"] == 4.5
        assert "eps_source_default" not in fixed["warnings"]

    def test_fully_explicit_geometry_drops_stackup_assumptions(self, tools, stackup_board):
        """Nothing comes from the stackup, so nothing stackup-shaped is warned."""
        result = _get(tools, stackup_board, "F.Cu", width_mm=0.3, h_mm=1.6, er=4.4, t_mm=0.035)
        partial = _get(tools, stackup_board, "F.Cu", width_mm=0.3, t_mm=0.05)

        assert result["success"] is True
        assert result["geometry_source"] == "explicit"
        assert result["warnings"] == []
        # One field still derived => the reference-plane assumption stands.
        assert "reference_plane_assumed" in partial["warnings"]


class TestInputValidation:
    def test_non_copper_layer_is_refused_even_with_explicit_geometry(self, tools, stackup_board):
        result = _get(tools, stackup_board, "F.SilkS", width_mm=0.25, h_mm=1.6, er=4.4)
        solved = _solve(tools, stackup_board, "F.SilkS", 50.0, h_mm=1.6, er=4.4)

        assert result["success"] is False
        assert "not a copper layer" in result["reason"]
        assert solved["success"] is False
        assert "not a copper layer" in solved["reason"]

    def test_unknown_netclass_is_an_error(self, tools, stackup_board):
        result = _get(tools, stackup_board, "F.Cu", netclass="NOPE")
        solved = _solve(tools, stackup_board, "F.Cu", 50.0, netclass="NOPE")

        assert result["success"] is False
        assert result["reason"] == "unknown_netclass: NOPE"
        assert solved["success"] is False
        assert solved["reason"] == "unknown_netclass: NOPE"

    def test_net_id_dialect_resolves_the_written_width(self, tools, net_id_board):
        result = _get(tools, net_id_board, "F.Cu", net="N1")

        assert result["success"] is True
        assert result["width_source"] == "written"
        assert result["geometry"]["w_mm"] == pytest.approx(0.25)
        assert result["z0_ohm"] == pytest.approx(132.9922, abs=0.01)

    def test_non_positive_substrate_is_a_structured_failure(self, tools, stackup_board):
        """A zero height must not escape the tool as an exception."""
        solved = _solve(tools, stackup_board, "F.Cu", 50.0, h_mm=0.0, er=4.4)
        negative = _solve(tools, stackup_board, "F.Cu", 50.0, h_mm=-0.2, er=4.4)
        forward = _get(tools, stackup_board, "F.Cu", width_mm=0.3, h_mm=0.0, er=4.4)

        assert solved["success"] is False
        assert solved["reason"] == "invalid_constraints"
        assert negative["success"] is False
        assert negative["reason"] == "invalid_constraints"
        assert forward["success"] is False
        assert "h_mm" in forward["reason"]

    def test_no_project_read_without_a_net_or_netclass(self, tools, plain_board, monkeypatch):
        """Neither net nor netclass named: the netclass resolver is never entered."""
        from kcaa.tools import pcb_impedance_tools

        def boom(_path):
            raise AssertionError("project file read without net/netclass")

        monkeypatch.setattr(pcb_impedance_tools, "find_project_file", boom)

        result = _get(tools, plain_board, "F.Cu", width_mm=0.25)

        assert result["success"] is True
        assert result["netclass_context"] is None


class TestSolveImpedance:
    def test_z0_round_trip_through_the_tool(self, tools, plain_board):
        """h=1.53, er=4.5, t=0.035 -> 50 ohm at w = 2.834506 mm."""
        solved = _solve(tools, plain_board, "F.Cu", 50.0, w_min_mm=0.1, w_max_mm=10.0)

        assert solved["success"] is True
        assert solved["solved"] is True
        assert solved["solved_width_mm"] == pytest.approx(2.834506, abs=1e-5)
        assert solved["achieved_ohm"] == pytest.approx(50.0, abs=1e-4)
        assert solved["residual_ohm"] == pytest.approx(0.0, abs=1e-4)
        assert solved["model"] == "microstrip_hj"
        assert solved["geometry"]["geometry_source"] == "default"
        assert solved["note"] == _NOTE

        recomputed = _get(tools, plain_board, "F.Cu", width_mm=solved["solved_width_mm"])
        assert recomputed["z0_ohm"] == pytest.approx(50.0, abs=1e-3)

    def test_zdiff_gap_round_trip_through_the_tool(self, tools, stackup_board):
        solved = _solve(
            tools,
            stackup_board,
            "F.Cu",
            90.0,
            mode="zdiff",
            width_mm=0.3,
            h_mm=0.2,
            er=4.4,
            t_mm=0.035,
        )

        assert solved["success"] is True
        assert solved["model"] == "diff_microstrip"
        assert solved["solved_gap_mm"] == pytest.approx(0.210443, abs=1e-5)
        assert solved["solved_width_mm"] is None
        assert solved["geometry"]["width_mm"] == pytest.approx(0.3)
        assert solved["geometry"]["gap_mm"] == pytest.approx(0.210443, abs=1e-5)

        recomputed = _get(
            tools,
            stackup_board,
            "F.Cu",
            width_mm=0.3,
            gap_mm=solved["solved_gap_mm"],
            differential=True,
            h_mm=0.2,
            er=4.4,
            t_mm=0.035,
        )
        assert recomputed["zdiff_ohm"] == pytest.approx(90.0, abs=1e-3)

    def test_zdiff_width_solve_at_a_fixed_gap(self, tools, stackup_board):
        solved = _solve(
            tools,
            stackup_board,
            "F.Cu",
            90.0,
            mode="zdiff",
            solve_for="width",
            gap_mm=0.2,
            h_mm=0.2,
            er=4.4,
            t_mm=0.035,
        )

        assert solved["success"] is True
        assert solved["solved_width_mm"] == pytest.approx(0.293738, abs=1e-5)
        assert solved["solved_gap_mm"] is None

    def test_unreachable_target_reports_the_reachable_span(self, tools, plain_board):
        result = _solve(tools, plain_board, "F.Cu", 5.0, w_max_mm=1.0)

        assert result["success"] is False
        assert result["solved"] is False
        assert result["reason"] == "unreachable"
        assert result["solved_width_mm"] is None
        assert result["reachable_ohm"] is not None
        assert len(result["reachable_ohm"]) == 2
        assert result["note"] == _NOTE

    def test_tolerance_limited_solve_reports_the_achievable_width(self, tools, plain_board):
        """h=0.1 mm: the 1e-6 grid misses 1e-4 ohm, and the reason says so."""
        result = _solve(tools, plain_board, "F.Cu", 60.0, h_mm=0.1, er=4.2, t_mm=0.035)

        assert result["success"] is False
        assert result["solved"] is False
        assert result["reason"] == "tolerance_not_met"
        assert result["solved_width_mm"] == pytest.approx(0.118954, abs=1e-6)
        assert result["achieved_ohm"] == pytest.approx(60.0, abs=1e-2)
        assert result["residual_ohm"] is not None

    def test_tolerance_limited_width_counts_for_netclass_expressibility(self, tools, stackup_board):
        """A reported (if tolerance-limited) dimension is compared, not dropped."""
        result = _solve(
            tools,
            stackup_board,
            "F.Cu",
            60.0,
            netclass="THIN",
            h_mm=0.1,
            er=4.2,
            t_mm=0.035,
        )

        assert result["reason"] == "tolerance_not_met"
        assert result["solved_width_mm"] == pytest.approx(0.118954, abs=1e-6)
        expressible = result["netclass_expressible"]
        assert expressible["solved_values"]["track_width"] == pytest.approx(0.118954)
        assert expressible["matches_current"] is True

    def test_unreachable_solve_reports_no_solved_values(self, tools, stackup_board):
        result = _solve(tools, stackup_board, "F.Cu", 5.0, netclass="RF", w_max_mm=1.0)

        assert result["reason"] == "unreachable"
        expressible = result["netclass_expressible"]
        assert expressible["solved_values"] == {}
        assert expressible["matches_current"] is False

    def test_fixed_dimension_is_required(self, tools, plain_board):
        no_width = _solve(tools, plain_board, "F.Cu", 90.0, mode="zdiff", h_mm=0.2, er=4.4)
        no_gap = _solve(
            tools,
            plain_board,
            "F.Cu",
            90.0,
            mode="zdiff",
            solve_for="width",
            width_mm=0.3,
            h_mm=0.2,
            er=4.4,
        )

        assert no_width["reason"] == "width_required"
        assert no_gap["reason"] == "gap_required"

    def test_netclass_expressible_compares_current_and_solved(self, tools, stackup_board):
        # The RF class already carries this exact width.
        matching = _solve(
            tools,
            stackup_board,
            "F.Cu",
            127.04503239528177,
            net="N1",
            tol_ohm=1e-7,
        )

        assert matching["success"] is True
        assert matching["solved_width_mm"] == pytest.approx(0.3, abs=1e-6)
        expressible = matching["netclass_expressible"]
        assert expressible["name"] == "RF"
        assert expressible["current_fields"]["track_width"] == 0.3
        assert expressible["solved_values"]["track_width"] == pytest.approx(0.3)
        assert expressible["matches_current"] is True

        different = _solve(tools, stackup_board, "F.Cu", 60.0, net="N1")
        assert different["netclass_expressible"]["matches_current"] is False

    def test_netclass_expressible_for_a_pair_gap(self, tools, stackup_board):
        solved = _solve(
            tools,
            stackup_board,
            "F.Cu",
            90.0,
            mode="zdiff",
            netclass="RF",
            h_mm=0.2,
            er=4.4,
            t_mm=0.035,
        )

        expressible = solved["netclass_expressible"]
        assert expressible["name"] == "RF"
        assert expressible["current_fields"] == {
            "track_width": 0.3,
            "diff_pair_width": 0.2,
            "diff_pair_gap": 0.15,
        }
        # The class width (0.2) is the fixed dimension: Z0 = 66.2805, so
        # 90 = 2*66.2805*(1 - 0.48 exp(-0.96 s/0.2)) -> s = 0.083778 mm.
        assert expressible["solved_values"] == {
            "diff_pair_width": 0.2,
            "diff_pair_gap": pytest.approx(0.083778, abs=1e-5),
        }
        assert expressible["matches_current"] is False


class TestReadOnly:
    def test_board_bytes_and_directory_are_untouched(self, tools, stackup_board):
        path = Path(stackup_board)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        listing = sorted(os.listdir(path.parent))

        _get(tools, stackup_board, "F.Cu", net="N1")
        _get(tools, stackup_board, "F.Cu", netclass="RF", differential=True, h_mm=0.2)
        _solve(tools, stackup_board, "F.Cu", 50.0)
        _solve(tools, stackup_board, "F.Cu", 90.0, mode="zdiff", netclass="RF", h_mm=0.2)

        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        assert sorted(os.listdir(path.parent)) == listing
        assert not any(name.endswith(".bak") for name in listing)

    def test_both_tools_are_plugin_query_tools(self, monkeypatch):
        monkeypatch.delenv("KICAD_MCP_PROFILE", raising=False)
        from kcaa.server import create_server

        names = {tool.name for tool in asyncio.run(create_server(profile="plugin").list_tools())}

        assert {"pcb_get_impedance", "pcb_solve_impedance"} <= names
        assert TOOL_POLICIES["pcb_get_impedance"].kind == "query"
        assert TOOL_POLICIES["pcb_solve_impedance"].kind == "query"
