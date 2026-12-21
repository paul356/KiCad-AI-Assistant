"""Tests for the opt-in deterministic indicators block of ``score_placement``.

Covers issue #474: default path unchanged (no keys, no extra work), the four
indicator blocks with applicability, null handling for no pairs, DRC exclusion
counts, failure recording without failing the panel, and absence of
fabricated metrics (plan §2.5/§3.3).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kcaa.router.path_postprocess import OutputSegment, emit_segment_nodes
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

_FIXTURE_DIR = Path(__file__).resolve().parent.parent / "tools" / "fixtures"
BOARD_FIXTURE = _FIXTURE_DIR / "test_board.kicad_pcb"

_DRC_REPORT = {
    "source": "/board/board.kicad_pcb",
    "kicad_version": "10.0.8",
    "coordinate_units": "mm",
    "violations": [
        {
            "type": "clearance",
            "description": "excluded marker",
            "severity": "error",
            "excluded": True,
            "comment": "known false positive",
            "items": [],
        },
        {
            "type": "clearance",
            "description": "live error",
            "severity": "error",
            "excluded": False,
            "items": [],
        },
        {
            "type": "silk_over_copper",
            "description": "live warning",
            "severity": "warning",
            "items": [],
        },
    ],
    "unconnected_items": [],
    "schematic_parity": [],
}

_BASE_KEYS = {
    "hpwl_mm",
    "hpwl_weighted_mm",
    "netclass_hpwl",
    "congestion",
    "decap_proximity_mm",
    "worst_contributors",
    "objective",
    "objective_terms",
    "objective_basis",
    "legality",
}

_DRC_KEYS = {
    "success",
    "violation_count",
    "error_count",
    "warning_count",
    "exclusion_count",
    "kicad_version",
    "refill_applied",
    "board_written",
}
_ROUTING_KEYS = {
    "unconnected_count",
    "fully_routed",
    "connected_count",
    "applicability",
}
_COPPER_KEYS = {
    "via_count",
    "length_mm",
    "copper_length_mm",
    "track_length_mm",
    "arc_length_mm",
    "via_length_mm",
    "delay_ps",
    "routed_nets",
    "unrouted_nets",
    "applicability",
}
_PAIR_KEYS = {
    "applicability",
    "skew_mm",
    "uncoupled_mm",
    "coupled_ratio",
    "pair_count",
    "measured_pair_count",
}


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def score_placement():
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools["score_placement"]


def _fake_drc_cli(report: dict, *, captured: dict | None = None):
    async def _fake(command, input_files=None, output_files=None, timeout=None):
        if captured is not None:
            captured["command"] = command
            captured["input_files"] = input_files
        target = Path(output_files[0])
        target.write_text(json.dumps(report), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return _fake


def _patch_drc_ok(captured: dict | None = None):
    return (
        patch("kcaa.tools.drc_tools.get_kicad_version", return_value="10.0.8"),
        patch(
            "kcaa.tools.drc_tools.run_kicad_command_async",
            new=_fake_drc_cli(_DRC_REPORT, captured=captured),
        ),
    )


def _single_footprint_board(tmp_path: Path) -> str:
    path = tmp_path / "empty_nets.kicad_pcb"
    path.write_text(
        """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (layers
        (0 "F.Cu" signal)
        (31 "B.Cu" signal)
    )
    (footprint "Test:U1"
        (layer "F.Cu")
        (at 0 0)
        (property "Reference" "U1")
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu"))
    )
)
""",
        encoding="utf-8",
    )
    return str(path)


def _pair_board(tmp_path: Path) -> str:
    pcb = tmp_path / "pair.kicad_pcb"
    pcb.write_text(
        """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (general (thickness 1.6))
    (layers
        (0 "F.Cu" signal)
        (31 "B.Cu" signal)
    )
    (net "USB_P")
    (net "USB_N")
    (footprint "Test:J1"
        (layer "F.Cu")
        (at 0 0)
        (property "Reference" "J1")
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "USB_P"))
        (pad "2" smd rect (at 10 0) (size 0.5 0.5) (layers "F.Cu") (net "USB_P"))
        (pad "3" smd rect (at 0 0.4) (size 0.5 0.5) (layers "F.Cu") (net "USB_N"))
        (pad "4" smd rect (at 8 0.4) (size 0.5 0.5) (layers "F.Cu") (net "USB_N"))
    )
)
""",
        encoding="utf-8",
    )
    data = load_pcb(str(pcb))
    data.extend(
        emit_segment_nodes(
            [
                OutputSegment(
                    x1=0.0, y1=0.0, x2=10.0, y2=0.0, width=0.2, layer="F.Cu", net="USB_P"
                ),
                OutputSegment(x1=0.0, y1=0.4, x2=8.0, y2=0.4, width=0.2, layer="F.Cu", net="USB_N"),
            ]
        )
    )
    save_pcb(str(pcb), data)
    (tmp_path / "pair.kicad_pro").write_text(
        json.dumps(
            {
                "net_settings": {
                    "classes": [
                        {
                            "name": "Default",
                            "clearance": 0.2,
                            "track_width": 0.2,
                            "diff_pair_width": 0.2,
                            "diff_pair_gap": 0.2,
                        }
                    ],
                    "netclass_patterns": [],
                }
            }
        ),
        encoding="utf-8",
    )
    return str(pcb)


def test_default_path_has_no_indicators_and_runs_no_extra_work(score_placement, monkeypatch):
    """``include_indicators=False`` (default) returns only legacy keys and does no extra work."""

    async def _boom(*args, **kwargs):
        raise AssertionError("indicator measurement must not run by default")

    def _boom_sync(*args, **kwargs):
        raise AssertionError("indicator measurement must not run by default")

    import kcaa.tools.drc_tools as drc_tools
    import kcaa.tools.pcb_length_tools as pcb_length_tools
    import kcaa.tools.pcb_query_tools as pcb_query_tools

    monkeypatch.setattr(drc_tools, "run_drc_check_impl", _boom)
    monkeypatch.setattr(pcb_length_tools, "compute_length_report", _boom_sync)
    monkeypatch.setattr(pcb_length_tools, "detect_board_pairs", _boom_sync)
    monkeypatch.setattr(pcb_query_tools, "compute_ratsnest", _boom_sync)

    default_result = asyncio.run(score_placement(str(BOARD_FIXTURE)))
    explicit_false = asyncio.run(score_placement(str(BOARD_FIXTURE), include_indicators=False))

    assert "indicators" not in default_result
    assert default_result == explicit_false
    assert set(default_result) == _BASE_KEYS


def test_include_indicators_returns_all_blocks_with_applicability(score_placement):
    captured: dict = {}
    version_patch, cli_patch = _patch_drc_ok(captured)
    with version_patch, cli_patch:
        result = asyncio.run(score_placement(str(BOARD_FIXTURE), include_indicators=True))

    assert set(result) == _BASE_KEYS | {"indicators"}
    indicators = result["indicators"]
    assert set(indicators) == {"drc", "routing_completion", "copper_quantity", "pairs"}

    drc = indicators["drc"]
    assert set(drc) == _DRC_KEYS
    assert drc["success"] is True
    assert drc["violation_count"] == 3
    assert drc["error_count"] == 1  # excluded error is not a live error
    assert drc["warning_count"] == 1
    assert drc["exclusion_count"] == 1
    assert drc["kicad_version"] == "10.0.8"
    assert drc["refill_applied"] is True
    assert drc["board_written"] is False
    # Pinned plan §2.2 stage-4 argument policy reached kicad-cli.
    command = captured["command"]
    assert "--severity-all" in command
    assert "--all-track-errors" in command
    assert "--refill-zones" in command
    assert "--save-board" not in command
    assert "--schematic-parity" not in command

    routing = indicators["routing_completion"]
    assert set(routing) == _ROUTING_KEYS
    assert routing["applicability"] == "measured"
    assert isinstance(routing["unconnected_count"], int)
    assert isinstance(routing["fully_routed"], bool)
    assert isinstance(routing["connected_count"], int)

    copper = indicators["copper_quantity"]
    assert set(copper) == _COPPER_KEYS
    assert copper["applicability"] == "measured"
    assert isinstance(copper["via_count"], int)
    assert isinstance(copper["routed_nets"], int)
    assert isinstance(copper["unrouted_nets"], int)
    assert copper["routed_nets"] == 0
    assert copper["unrouted_nets"] == 3
    assert copper["length_mm"] is not None

    pairs = indicators["pairs"]
    assert set(pairs) == _PAIR_KEYS
    assert pairs["applicability"] == "no_pairs"
    assert pairs["skew_mm"] is None
    assert pairs["uncoupled_mm"] is None
    assert pairs["coupled_ratio"] is None
    assert pairs["pair_count"] == 0
    assert pairs["measured_pair_count"] == 0


def test_board_with_no_nets_records_tool_values(score_placement, tmp_path):
    board = _single_footprint_board(tmp_path)
    version_patch, cli_patch = _patch_drc_ok()
    with version_patch, cli_patch:
        result = asyncio.run(score_placement(board, include_indicators=True))

    assert result["decap_proximity_mm"] is None
    indicators = result["indicators"]
    routing = indicators["routing_completion"]
    assert routing == {
        "unconnected_count": 0,
        "fully_routed": True,
        "connected_count": 0,
        "applicability": "measured",
    }
    copper = indicators["copper_quantity"]
    assert copper["applicability"] == "measured"
    assert copper["via_count"] == 0
    assert copper["routed_nets"] == 0
    assert copper["unrouted_nets"] == 0
    pairs = indicators["pairs"]
    assert pairs["applicability"] == "no_pairs"
    assert pairs["skew_mm"] is None
    assert pairs["uncoupled_mm"] is None
    assert pairs["coupled_ratio"] is None


def test_pairs_block_measures_detected_pair(score_placement, tmp_path):
    board = _pair_board(tmp_path)
    version_patch, cli_patch = _patch_drc_ok()
    with version_patch, cli_patch:
        result = asyncio.run(score_placement(board, include_indicators=True))

    pairs = result["indicators"]["pairs"]
    assert pairs["applicability"] == "measured"
    assert pairs["pair_count"] == 1
    assert pairs["measured_pair_count"] == 1
    assert pairs["skew_mm"] == pytest.approx(2.0, abs=1e-3)
    # Coupling was measured (width/gap present in the project netclass).
    assert pairs["uncoupled_mm"] is not None
    assert pairs["coupled_ratio"] is not None


def _multi_pair_board(tmp_path: Path, *, bases: tuple[str, ...], routed: set[str]) -> str:
    """Board with detected ``_P``/``_N`` pairs; only ``routed`` bases have copper."""
    nets = []
    pads = []
    for index, base in enumerate(bases):
        y = index * 5.0
        nets.append(f'    (net "{base}_P")')
        nets.append(f'    (net "{base}_N")')
        for offset, (label, x, dy, side) in enumerate(
            (
                ("1", 0, 0.0, "P"),
                ("2", 10, 0.0, "P"),
                ("3", 0, 0.4, "N"),
                ("4", 8, 0.4, "N"),
            )
        ):
            pads.append(
                f'        (pad "{index * 4 + offset + 1}" smd rect '
                f'(at {x} {y + dy}) (size 0.5 0.5) (layers "F.Cu") '
                f'(net "{base}_{side}"))'
            )
    pcb = tmp_path / "multi_pair.kicad_pcb"
    pcb.write_text(
        f"""(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (general (thickness 1.6))
    (layers
        (0 "F.Cu" signal)
        (31 "B.Cu" signal)
    )
{chr(10).join(nets)}
    (footprint "Test:J1"
        (layer "F.Cu")
        (at 0 0)
        (property "Reference" "J1")
{chr(10).join(pads)}
    )
)
""",
        encoding="utf-8",
    )
    data = load_pcb(str(pcb))
    segments = []
    for index, base in enumerate(bases):
        if base not in routed:
            continue
        y = index * 5.0
        segments.extend(
            [
                OutputSegment(
                    x1=0.0,
                    y1=y,
                    x2=10.0,
                    y2=y,
                    width=0.2,
                    layer="F.Cu",
                    net=f"{base}_P",
                ),
                OutputSegment(
                    x1=0.0,
                    y1=y + 0.4,
                    x2=8.0,
                    y2=y + 0.4,
                    width=0.2,
                    layer="F.Cu",
                    net=f"{base}_N",
                ),
            ]
        )
    if segments:
        data.extend(emit_segment_nodes(segments))
    save_pcb(str(pcb), data)
    (tmp_path / "multi_pair.kicad_pro").write_text(
        json.dumps(
            {
                "net_settings": {
                    "classes": [
                        {
                            "name": "Default",
                            "clearance": 0.2,
                            "track_width": 0.2,
                            "diff_pair_width": 0.2,
                            "diff_pair_gap": 0.2,
                        }
                    ],
                    "netclass_patterns": [],
                }
            }
        ),
        encoding="utf-8",
    )
    return str(pcb)


def test_pairs_block_unrouted_pair_reports_null_not_zero(score_placement, tmp_path):
    board = _multi_pair_board(tmp_path, bases=("USB",), routed=set())
    version_patch, cli_patch = _patch_drc_ok()
    with version_patch, cli_patch:
        result = asyncio.run(score_placement(board, include_indicators=True))

    pairs = result["indicators"]["pairs"]
    assert set(pairs) == _PAIR_KEYS
    assert pairs["applicability"] == "unrouted"
    assert pairs["skew_mm"] is None
    assert pairs["uncoupled_mm"] is None
    assert pairs["coupled_ratio"] is None
    assert pairs["pair_count"] == 1
    assert pairs["measured_pair_count"] == 0


def test_pairs_block_mixed_routed_and_unrouted(score_placement, tmp_path):
    board = _multi_pair_board(tmp_path, bases=("USB", "ETH"), routed={"USB"})
    version_patch, cli_patch = _patch_drc_ok()
    with version_patch, cli_patch:
        result = asyncio.run(score_placement(board, include_indicators=True))

    pairs = result["indicators"]["pairs"]
    assert set(pairs) == _PAIR_KEYS
    assert pairs["applicability"] == "measured"
    assert pairs["pair_count"] == 2
    assert pairs["measured_pair_count"] == 1
    assert pairs["skew_mm"] == pytest.approx(2.0, abs=1e-3)
    # The unrouted ETH row's 0.0 coupling is not mixed in as the minimum.
    assert pairs["uncoupled_mm"] is not None
    assert pairs["coupled_ratio"] is not None
    assert pairs["coupled_ratio"] > 0.0


def test_failure_path_records_honestly_without_failing_call(score_placement, monkeypatch):
    import kcaa.tools.pcb_length_tools as pcb_length_tools
    import kcaa.tools.pcb_query_tools as pcb_query_tools

    async def _drc_down(*args, **kwargs):
        return {"success": False, "error": "kicad-cli unavailable"}

    def _length_down(*args, **kwargs):
        raise RuntimeError("length measurement failed")

    def _pairs_down(*args, **kwargs):
        raise RuntimeError("pair detection failed")

    def _ratsnest_down(*args, **kwargs):
        raise RuntimeError("ratsnest failed")

    monkeypatch.setattr("kcaa.tools.drc_tools.run_drc_check_impl", _drc_down)
    monkeypatch.setattr(pcb_length_tools, "compute_length_report", _length_down)
    monkeypatch.setattr(pcb_length_tools, "detect_board_pairs", _pairs_down)
    monkeypatch.setattr(pcb_query_tools, "compute_ratsnest", _ratsnest_down)

    result = asyncio.run(score_placement(str(BOARD_FIXTURE), include_indicators=True))

    # Placement metrics still returned.
    assert set(_BASE_KEYS).issubset(result)
    indicators = result["indicators"]
    assert indicators["drc"] == {"success": False, "error": "kicad-cli unavailable"}
    assert indicators["routing_completion"]["applicability"] == "unavailable"
    assert indicators["routing_completion"]["unconnected_count"] is None
    assert indicators["routing_completion"]["fully_routed"] is None
    assert "error" in indicators["routing_completion"]
    assert indicators["copper_quantity"]["applicability"] == "unavailable"
    assert indicators["copper_quantity"]["via_count"] is None
    assert indicators["copper_quantity"]["length_mm"] is None
    assert indicators["pairs"]["applicability"] == "unavailable"
    assert indicators["pairs"]["skew_mm"] is None
    assert indicators["pairs"]["pair_count"] is None


def test_no_fabricated_metric_keys(score_placement):
    version_patch, cli_patch = _patch_drc_ok()
    with version_patch, cli_patch:
        result = asyncio.run(score_placement(str(BOARD_FIXTURE), include_indicators=True))

    forbidden = {
        "copper_area",
        "copper_area_mm2",
        "insertion_loss",
        "eye_height",
        "crosstalk",
        "emi",
        "emc",
        "ir_drop",
        "loop_inductance",
        "thermal",
        "temperature",
        "assembly_accessibility",
        "test_accessibility",
    }
    indicators = result["indicators"]

    def _keys(value):
        if isinstance(value, dict):
            for key, child in value.items():
                yield key
                yield from _keys(child)

    keys = set(_keys(indicators))
    assert keys.isdisjoint(forbidden)
    assert set(indicators["drc"]) == _DRC_KEYS
    assert set(indicators["routing_completion"]) == _ROUTING_KEYS
    assert set(indicators["copper_quantity"]) == _COPPER_KEYS
    assert set(indicators["pairs"]) == _PAIR_KEYS
