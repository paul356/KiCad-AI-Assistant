"""Unit tests for the read-only routing and placement review tools (#487)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil

from fastmcp.utilities.types import Image
import pytest

from kcaa.tools import review_tools

PLACEMENT_FIXTURES = Path(__file__).parent.parent / "placement" / "fixtures"
CLEAN_PLACEMENT_BOARD = PLACEMENT_FIXTURES / "board_keepout_L.kicad_pcb"
VIOLATION_PLACEMENT_BOARD = PLACEMENT_FIXTURES / "board_mozc_dial.kicad_pcb"


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def tools() -> dict:
    from kcaa.tools.review_tools import register_review_tools

    mock = _MockMCP()
    register_review_tools(mock)
    return mock.tools


@pytest.fixture
def query_tools() -> dict:
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools


def _drc_result(
    violations: list[dict] | None = None,
    *,
    success: bool = True,
    error: str | None = None,
) -> dict:
    if not success:
        return {"success": False, "error": error or "DRC unavailable"}
    return {
        "success": True,
        "violations": violations or [],
        "violation_count": len(violations or []),
        "error_count": 0,
        "warning_count": 0,
        "exclusion_count": 0,
        "kicad_version": "10.0.8",
    }


def _patch_routing_drc(monkeypatch, result: dict) -> None:
    calls: list[dict] = []

    def _fake(pcb_path, **kwargs):
        calls.append({"pcb_path": pcb_path, **kwargs})
        return result

    monkeypatch.setattr(review_tools, "run_drc_headless", _fake)


def _patch_indicators_drc(monkeypatch) -> None:
    async def _fake(*args, **kwargs):
        return _drc_result(success=False, error="indicator stub")

    monkeypatch.setattr("kcaa.tools.drc_tools.run_drc_check_impl", _fake)


def _routing_board_text() -> str:
    return """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general
\t\t(thickness 1.6)
\t)
\t(paper "A4")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t\t(5 "F.SilkS" user)
\t\t(25 "Edge.Cuts" user)
\t\t(31 "F.CrtYd" user)
\t)
\t(net 0 "")
\t(net 1 "N1")
\t(net 2 "N2")
\t(gr_rect
\t\t(start -5 -5)
\t\t(end 25 5)
\t\t(stroke (width 0.1) (type solid))
\t\t(fill no)
\t\t(layer "Edge.Cuts")
\t)
\t(footprint "Test:R1"
\t\t(layer "F.Cu")
\t\t(uuid "fp-r1")
\t\t(at 0 0)
\t\t(property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1") (uuid "pad-r1-1"))
\t\t(pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net "N2") (uuid "pad-r1-2"))
\t\t(fp_rect (start -1 -1) (end 3 1) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))
\t)
\t(footprint "Test:R2"
\t\t(layer "F.Cu")
\t\t(uuid "fp-r2")
\t\t(at 10 0)
\t\t(property "Reference" "R2" (at 0 0 0) (layer "F.SilkS"))
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1") (uuid "pad-r2-1"))
\t\t(pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net "N2") (uuid "pad-r2-2"))
\t\t(fp_rect (start -1 -1) (end 3 1) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))
\t)
\t(segment (start 0 0) (end 10 0) (width 0.25) (layer "F.Cu") (net "N1") (uuid "seg-n1"))
\t(arc (start 5 0) (mid 5 -1) (end 5 -2) (width 0.25) (layer "B.Cu") (net "N1") (uuid "arc-n1"))
\t(via (at 10 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "N1") (uuid "via-n1"))
\t(segment (start 4 4) (end 5 4) (width 0.25) (layer "F.Cu") (net "N2") (uuid "seg-n2"))
)
"""


def _write_routing_board(tmp_path: Path, name: str = "review.kicad_pcb") -> Path:
    path = tmp_path / name
    path.write_text(_routing_board_text(), encoding="utf-8")
    return path


def _write_clean_routing_board(tmp_path: Path, name: str = "clean.kicad_pcb") -> Path:
    path = tmp_path / name
    path.write_text(
        """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general
\t\t(thickness 1.6)
\t)
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t\t(25 "Edge.Cuts" user)
\t)
\t(net 0 "")
\t(net 1 "N1")
\t(gr_rect
\t\t(start -5 -5)
\t\t(end 25 5)
\t\t(stroke (width 0.1) (type solid))
\t\t(fill no)
\t\t(layer "Edge.Cuts")
\t)
\t(footprint "Test:R1"
\t\t(layer "F.Cu")
\t\t(at 0 0)
\t\t(property "Reference" "R1")
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1") (uuid "clean-pad-1"))
\t\t(pad "2" smd rect (at 10 0) (size 0.5 0.5) (layers "F.Cu") (net "N1") (uuid "clean-pad-2"))
\t)
\t(segment (start 0 0) (end 10 0) (width 0.25) (layer "F.Cu") (net "N1"))
)
""",
        encoding="utf-8",
    )
    return path


def _write_pair_board(tmp_path: Path, name: str = "pair_review.kicad_pcb") -> Path:
    path = tmp_path / name
    path.write_text(
        """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general
\t\t(thickness 1.6)
\t)
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t\t(25 "Edge.Cuts" user)
\t)
\t(net 0 "")
\t(net 1 "USB_P")
\t(net 2 "USB_N")
\t(gr_rect
\t\t(start -5 -5)
\t\t(end 25 5)
\t\t(stroke (width 0.1) (type solid))
\t\t(fill no)
\t\t(layer "Edge.Cuts")
\t)
\t(footprint "Test:J1"
\t\t(layer "F.Cu")
\t\t(at 0 0)
\t\t(property "Reference" "J1")
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "USB_P") (uuid "p1"))
\t\t(pad "2" smd rect (at 0 2) (size 0.5 0.5) (layers "F.Cu") (net "USB_N") (uuid "n1"))
\t)
\t(footprint "Test:J2"
\t\t(layer "F.Cu")
\t\t(at 10 0)
\t\t(property "Reference" "J2")
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "USB_P") (uuid "p2"))
\t\t(pad "2" smd rect (at -1 2) (size 0.5 0.5) (layers "F.Cu") (net "USB_N") (uuid "n2"))
\t)
\t(segment (start 0 0) (end 10 0) (width 0.25) (layer "F.Cu") (net "USB_P"))
\t(segment (start 0 2) (end 9 2) (width 0.25) (layer "F.Cu") (net "USB_N"))
)
""",
        encoding="utf-8",
    )
    return path


def _write_dru(pcb_path: Path, body: str) -> Path:
    dru = pcb_path.with_suffix(".kicad_dru")
    dru.write_text(body, encoding="utf-8")
    return dru


_LENGTH_AND_SKEW_RULES = """(version 1)
(rule "LenMin"
\t(condition "A.Net == 'USB_P'")
\t(constraint length (min 12mm))
\t(severity error)
)
(rule "SkewMax"
\t(condition "A.Net == 'USB_P'")
\t(constraint skew (max 0.5mm))
\t(severity warning)
)
"""


def _drc_merge_violations() -> list[dict]:
    return [
        {
            "type": "clearance",
            "severity": "error",
            "excluded": False,
            "category": "violations",
            "layer": "F.Cu",
            "description": "Clearance violation",
            "pos": None,
            "items": [
                {
                    "description": "Pad 1 [N1] of R1 on F.Cu",
                    "x": 0.0,
                    "y": 0.0,
                    "uuid": "pad-r1-1",
                },
                {
                    "description": "Track [N1] [BOGUS] on F.Cu",
                    "x": 1.0,
                    "y": 0.0,
                    "uuid": "unknown-track",
                },
            ],
        },
        {
            "type": "track_width",
            "severity": "warning",
            "excluded": False,
            "category": "violations",
            "layer": "B.Cu",
            "description": "Track width",
            "pos": {"x": 5.5, "y": 5.5},
            "items": [
                {
                    "description": "Track [N2] on B.Cu",
                    "x": 5.0,
                    "y": 5.0,
                    "uuid": "unknown-track-2",
                }
            ],
        },
        {
            "type": "silk_overlap",
            "severity": "warning",
            "excluded": False,
            "category": "violations",
            "layer": "F.SilkS",
            "description": "Silk overlap",
            "pos": None,
            "items": [
                {
                    "description": "Pad 1 [N2] of R2 on F.SilkS",
                    "x": 10.0,
                    "y": 0.0,
                    "uuid": "pad-r2-1",
                }
            ],
        },
        {
            "type": "courtyard_overlap",
            "severity": "error",
            "excluded": False,
            "category": "violations",
            "layer": "F.CrtYd",
            "description": "Courtyard overlap",
            "pos": None,
            "items": [
                {
                    "description": "Footprint R1 on F.CrtYd",
                    "x": 2.0,
                    "y": 1.0,
                    "uuid": "unknown-courtyard",
                }
            ],
        },
        {
            "type": "clearance",
            "severity": "error",
            "excluded": True,
            "category": "violations",
            "layer": "F.Cu",
            "description": "Excluded clearance",
            "pos": None,
            "items": [],
        },
    ]


# ---------------------------------------------------------------------------
# Routing: DRC merging and attribution
# ---------------------------------------------------------------------------


class TestRoutingDrcMerge:
    def test_drc_groups_counts_and_attribution(self, tools, tmp_path, monkeypatch):
        board = _write_routing_board(tmp_path)
        _patch_routing_drc(monkeypatch, _drc_result(_drc_merge_violations()))

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        assert result["success"] is True
        assert result["nets_filter"] is None
        assert result["unmatched_nets"] == []
        assert result["clean"] is False

        drc = result["drc"]
        assert drc["available"] is True
        assert drc["success"] is True
        assert drc["error"] is None
        assert drc["kicad_version"] == "10.0.8"
        assert drc["total_count"] == 4
        assert drc["error_count"] == 2
        assert drc["warning_count"] == 2
        assert drc["exclusion_count"] == 1
        assert drc["by_type"] == {
            "clearance": 1,
            "courtyard_overlap": 1,
            "silk_overlap": 1,
            "track_width": 1,
        }
        assert drc["by_category"] == {
            "violations": 4,
            "unconnected_items": 0,
            "schematic_parity": 0,
        }
        assert drc["non_copper_counts"] == {"courtyard_overlap": 1, "silk_overlap": 1}

        groups = {group["type"]: group for group in drc["groups"]}
        assert len(drc["groups"]) == 4
        assert groups["clearance"]["count"] == 1
        assert groups["clearance"]["severity"] == "error"
        assert groups["clearance"]["category"] == "violations"
        clearance_violations = groups["clearance"]["violations"]
        assert [v["description"] for v in clearance_violations] == ["Clearance violation"]

        first = clearance_violations[0]
        assert set(first) == {
            "type",
            "severity",
            "category",
            "layer",
            "description",
            "position",
            "bbox",
            "nets",
            "refs",
            "items",
            "excluded",
        }
        assert first["excluded"] is False
        assert first["nets"] == ["N1"]
        assert first["refs"] == ["R1"]
        assert first["position"] == {"x": 0.0, "y": 0.0}
        assert first["bbox"] == {"x_min": 0.0, "y_min": 0.0, "x_max": 1.0, "y_max": 0.0}
        assert first["items"][0] == {
            "description": "Pad 1 [N1] of R1 on F.Cu",
            "uuid": "pad-r1-1",
            "x": 0.0,
            "y": 0.0,
            "ref": "R1",
        }
        assert first["items"][1]["ref"] is None

        track_width = groups["track_width"]["violations"][0]
        assert track_width["nets"] == ["N2"]
        assert track_width["refs"] == []
        assert track_width["position"] == {"x": 5.5, "y": 5.5}
        assert track_width["bbox"] == {
            "x_min": 5.0,
            "y_min": 5.0,
            "x_max": 5.0,
            "y_max": 5.0,
        }

        silk = groups["silk_overlap"]["violations"][0]
        assert silk["nets"] == ["N2"]
        assert silk["refs"] == ["R2"]

        courtyard = groups["courtyard_overlap"]["violations"][0]
        assert courtyard["nets"] == []
        assert courtyard["refs"] == ["R1"]

        summary = result["summary"]
        assert summary["drc_violation_count"] == 4
        assert summary["drc_error_count"] == 2
        assert summary["drc_warning_count"] == 2
        assert summary["copper_violation_count"] == 2
        assert summary["non_copper_violation_count"] == 2
        assert summary["filter_matched"] is True
        assert summary["affected_nets"] == ["N1", "N2"]
        assert summary["affected_refs"] == ["R1", "R2"]

    def test_only_excluded_drc_finding_is_not_counted_and_stays_clean(
        self, tools, tmp_path, monkeypatch
    ):
        board = _write_clean_routing_board(tmp_path, "excluded_clearance.kicad_pcb")
        excluded = {
            "type": "clearance",
            "severity": "error",
            "excluded": True,
            "category": "violations",
            "layer": "F.Cu",
            "description": "Excluded clearance",
            "pos": None,
            "items": [
                {
                    "description": "Pad 1 [N1] of R1 on F.Cu",
                    "x": 0.0,
                    "y": 0.0,
                    "uuid": "clean-pad-1",
                }
            ],
        }
        _patch_routing_drc(monkeypatch, _drc_result([excluded]))

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        assert result["success"] is True
        drc = result["drc"]
        assert drc["total_count"] == 0
        assert drc["exclusion_count"] == 1
        assert drc["error_count"] == 0
        assert drc["warning_count"] == 0
        assert drc["groups"] == []
        assert drc["by_type"] == {}
        assert drc["by_category"] == {
            "violations": 0,
            "unconnected_items": 0,
            "schematic_parity": 0,
        }
        assert drc["non_copper_counts"] == {}
        summary = result["summary"]
        assert summary["drc_violation_count"] == 0
        assert summary["drc_error_count"] == 0
        assert summary["drc_warning_count"] == 0
        assert summary["copper_violation_count"] == 0
        assert summary["non_copper_violation_count"] == 0
        assert summary["affected_nets"] == []
        assert summary["affected_refs"] == []
        assert result["net_summary"]["N1"]["drc_violation_count"] == 0
        assert result["clean"] is True
        assert summary["pass"] is True

    def test_excluded_unconnected_drc_not_in_drc_unconnected_by_net(
        self, tools, tmp_path, monkeypatch
    ):
        board = _write_clean_routing_board(tmp_path, "excluded_unconnected.kicad_pcb")
        excluded = {
            "type": "unconnected_items",
            "severity": "error",
            "excluded": True,
            "category": "unconnected_items",
            "layer": "",
            "description": "Excluded unconnected",
            "pos": None,
            "items": [
                {
                    "description": "Pad 2 [N1] of R1 on F.Cu",
                    "x": 10.0,
                    "y": 0.0,
                    "uuid": "clean-pad-2",
                }
            ],
        }
        _patch_routing_drc(monkeypatch, _drc_result([excluded]))

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        assert result["drc"]["total_count"] == 0
        assert result["drc"]["exclusion_count"] == 1
        assert result["drc"]["by_category"]["unconnected_items"] == 0
        assert result["connectivity"]["drc_unconnected_count"] == 0
        assert result["connectivity"]["drc_unconnected_by_net"] == {}
        assert result["clean"] is True

    def test_ref_of_description_fallback_when_uuid_unresolved(self, tools, tmp_path, monkeypatch):
        board = _write_clean_routing_board(tmp_path, "ref_fallback.kicad_pcb")
        violation = {
            "type": "clearance",
            "severity": "error",
            "excluded": False,
            "category": "violations",
            "layer": "F.Cu",
            "description": "Clearance violation",
            "pos": None,
            "items": [
                {
                    "description": "Pad 1 [N1] of R1 on F.Cu",
                    "x": 1.0,
                    "y": 2.0,
                    "uuid": "unknown-uuid",
                }
            ],
        }
        _patch_routing_drc(monkeypatch, _drc_result([violation]))

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        reported = result["drc"]["groups"][0]["violations"][0]
        assert reported["refs"] == ["R1"]
        assert reported["nets"] == ["N1"]
        assert reported["items"][0]["ref"] == "R1"


# ---------------------------------------------------------------------------
# Routing: connectivity, DRC unconnected bucket, net summary
# ---------------------------------------------------------------------------


class TestRoutingConnectivity:
    def test_ratsnest_and_drc_unconnected_are_reported_separately(
        self, tools, tmp_path, monkeypatch
    ):
        board = _write_routing_board(tmp_path)
        unconnected_violations = [
            {
                "type": "unconnected_items",
                "severity": "error",
                "excluded": False,
                "category": "unconnected_items",
                "layer": "",
                "description": "Missing connection",
                "pos": None,
                "items": [
                    {
                        "description": "Pad 1 [N1] of R1 on F.Cu",
                        "x": 0.0,
                        "y": 0.0,
                        "uuid": "pad-r1-1",
                    },
                    {
                        "description": "Pad 1 [N1] of R2 on F.Cu",
                        "x": 10.0,
                        "y": 0.0,
                        "uuid": "pad-r2-1",
                    },
                ],
            },
            {
                "type": "unconnected_items",
                "severity": "error",
                "excluded": False,
                "category": "unconnected_items",
                "layer": "",
                "description": "Missing connection",
                "pos": None,
                "items": [
                    {
                        "description": "Pad 2 [N2] of R1 on F.Cu",
                        "x": 2.0,
                        "y": 0.0,
                        "uuid": "pad-r1-2",
                    },
                    {
                        "description": "Pad 2 [N2] of R2 on F.Cu",
                        "x": 12.0,
                        "y": 0.0,
                        "uuid": "pad-r2-2",
                    },
                ],
            },
        ]
        _patch_routing_drc(monkeypatch, _drc_result(unconnected_violations))

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        connectivity = result["connectivity"]
        assert connectivity["fully_routed"] is False
        assert connectivity["unconnected_count"] == 2
        assert set(connectivity["by_net"]) == {"N2"}
        assert connectivity["by_net"]["N2"]["count"] == 2
        pairs = connectivity["by_net"]["N2"]["pairs"]
        assert pairs == [
            {
                "from": {"ref": "R1", "pad": "2", "x": 2.0, "y": 0.0},
                "to": {"ref": "R2", "pad": "2", "x": 12.0, "y": 0.0},
            },
            {
                "from": {"ref": "R2", "pad": "2", "x": 12.0, "y": 0.0},
                "to": {"ref": "R1", "pad": "2", "x": 2.0, "y": 0.0},
            },
        ]
        assert connectivity["drc_unconnected_count"] == 2
        assert connectivity["drc_unconnected_by_net"] == {"N1": 1, "N2": 1}
        assert result["summary"]["unconnected_count"] == 2
        assert result["summary"]["unconnected_net_count"] == 1

    def test_net_summary_counts_geometry_drc_and_length(self, tools, tmp_path, monkeypatch):
        board = _write_routing_board(tmp_path)
        _patch_routing_drc(monkeypatch, _drc_result(_drc_merge_violations()))

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        summary = result["net_summary"]
        assert set(summary) == {"N1", "N2"}
        assert summary["N1"] == {
            "segments": 1,
            "arcs": 1,
            "vias": 1,
            "layers": ["B.Cu", "F.Cu"],
            "drc_violation_count": 1,
            "drc_by_type": {"clearance": 1},
            "unconnected_count": 0,
            "length_violations": 0,
            "length_mm": pytest.approx(10.0, abs=1e-6),
        }
        assert summary["N2"] == {
            "segments": 1,
            "arcs": 0,
            "vias": 0,
            "layers": ["F.Cu"],
            "drc_violation_count": 2,
            "drc_by_type": {"silk_overlap": 1, "track_width": 1},
            "unconnected_count": 2,
            "length_violations": 0,
            "length_mm": None,
        }


# ---------------------------------------------------------------------------
# Routing: clean board, nets filter, DRC unavailable
# ---------------------------------------------------------------------------


class TestRoutingCleanAndFilters:
    def test_clean_board_returns_empty_problem_collections(self, tools, tmp_path, monkeypatch):
        board = _write_clean_routing_board(tmp_path)
        _patch_routing_drc(monkeypatch, _drc_result([]))

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        assert result["success"] is True
        assert result["clean"] is True
        assert result["summary"]["clean"] is True
        assert result["summary"]["pass"] is True
        assert result["summary"]["filter_matched"] is True
        assert result["summary"]["drc_available"] is True
        assert result["summary"]["drc_violation_count"] == 0
        assert result["summary"]["unconnected_count"] == 0
        assert result["summary"]["length_violation_count"] == 0
        assert result["summary"]["skew_violation_count"] == 0
        assert result["summary"]["affected_nets"] == []
        assert result["summary"]["affected_refs"] == []
        assert result["drc"]["groups"] == []
        assert result["drc"]["by_type"] == {}
        assert result["drc"]["by_category"] == {
            "violations": 0,
            "unconnected_items": 0,
            "schematic_parity": 0,
        }
        assert result["drc"]["non_copper_counts"] == {}
        assert result["connectivity"]["fully_routed"] is True
        assert result["connectivity"]["unconnected_count"] == 0
        assert result["connectivity"]["by_net"] == {}
        assert result["connectivity"]["drc_unconnected_count"] == 0
        assert result["connectivity"]["drc_unconnected_by_net"] == {}
        assert result["length"]["violations"] == []
        assert result["length"]["nets_over"] == []
        assert result["length"]["pairs_over"] == []
        assert result["length"]["available"] is True
        assert result["length"]["error"] is None
        assert result["net_summary"]["N1"]["unconnected_count"] == 0
        assert result["net_summary"]["N1"]["drc_violation_count"] == 0
        assert result["render"] == {"rendered": False, "output_path": None, "reason": None}

    def test_nets_filter_and_unmatched_names(self, tools, tmp_path, monkeypatch):
        board = _write_routing_board(tmp_path)
        _patch_routing_drc(monkeypatch, _drc_result(_drc_merge_violations()))

        result = _run(
            tools["pcb_review_routing"](
                pcb_path=str(board),
                nets=["N1", "BOGUS"],
            )
        )

        assert result["nets_filter"] == ["N1"]
        assert result["unmatched_nets"] == ["BOGUS"]
        assert result["drc"]["total_count"] == 1
        assert result["drc"]["error_count"] == 1
        assert result["drc"]["warning_count"] == 0
        assert result["drc"]["exclusion_count"] == 0
        assert result["drc"]["by_type"] == {"clearance": 1}
        assert result["drc"]["by_category"] == {
            "violations": 1,
            "unconnected_items": 0,
            "schematic_parity": 0,
        }
        assert result["drc"]["non_copper_counts"] == {}
        assert len(result["drc"]["groups"]) == 1
        violation = result["drc"]["groups"][0]["violations"][0]
        assert violation["nets"] == ["N1"]
        assert violation["refs"] == ["R1"]
        assert result["connectivity"]["fully_routed"] is True
        assert result["connectivity"]["by_net"] == {}
        assert result["connectivity"]["unconnected_count"] == 0
        assert set(result["net_summary"]) == {"N1"}
        assert result["summary"]["unconnected_count"] == 0
        assert result["summary"]["unconnected_net_count"] == 0
        assert result["summary"]["filter_matched"] is True
        assert result["summary"]["affected_nets"] == ["N1"]
        assert result["summary"]["affected_refs"] == ["R1"]
        assert result["clean"] is False

    def test_nets_empty_list_reports_whole_board(self, tools, tmp_path, monkeypatch):
        board = _write_routing_board(tmp_path, "whole_board.kicad_pcb")
        _patch_routing_drc(monkeypatch, _drc_result(_drc_merge_violations()))

        whole = _run(tools["pcb_review_routing"](pcb_path=str(board)))
        empty = _run(tools["pcb_review_routing"](pcb_path=str(board), nets=[]))

        assert empty["nets_filter"] is None
        assert empty["unmatched_nets"] == []
        assert empty["summary"]["filter_matched"] is True
        assert empty["drc"] == whole["drc"]
        assert empty["connectivity"] == whole["connectivity"]
        assert empty["length"]["violations"] == whole["length"]["violations"]
        assert empty["net_summary"] == whole["net_summary"]
        assert empty["clean"] == whole["clean"]
        assert empty["clean"] is False

    def test_all_unknown_nets_not_vacuously_clean(self, tools, tmp_path, monkeypatch):
        board = _write_routing_board(tmp_path, "unknown_nets.kicad_pcb")
        _patch_routing_drc(monkeypatch, _drc_result(_drc_merge_violations()))

        result = _run(
            tools["pcb_review_routing"](
                pcb_path=str(board),
                nets=["BOGUS", "MISSING"],
            )
        )

        assert result["success"] is True
        assert result["nets_filter"] == []
        assert result["unmatched_nets"] == ["BOGUS", "MISSING"]
        summary = result["summary"]
        assert summary["filter_matched"] is False
        assert result["clean"] is False
        assert summary["pass"] is False
        assert result["drc"]["total_count"] == 0
        assert result["drc"]["groups"] == []
        assert result["drc"]["by_type"] == {}
        assert result["drc"]["by_category"] == {
            "violations": 0,
            "unconnected_items": 0,
            "schematic_parity": 0,
        }
        assert result["connectivity"]["by_net"] == {}
        assert result["connectivity"]["unconnected_count"] == 0
        assert result["connectivity"]["drc_unconnected_by_net"] == {}
        assert result["length"]["violations"] == []
        assert result["net_summary"] == {}
        assert summary["affected_nets"] == []
        assert summary["affected_refs"] == []

    def test_top_level_net_declaration_collected_and_filtered(self, tools, tmp_path, monkeypatch):
        board = _write_clean_routing_board(tmp_path, "floatnet.kicad_pcb")
        text = board.read_text(encoding="utf-8").replace(
            '(net 1 "N1")',
            '(net 1 "N1")\n\t(net 2 "FLOATNET")',
        )
        board.write_text(text, encoding="utf-8")
        violation = {
            "type": "clearance",
            "severity": "error",
            "excluded": False,
            "category": "violations",
            "layer": "F.Cu",
            "description": "Clearance violation",
            "pos": None,
            "items": [
                {
                    "description": "Track [FLOATNET] on F.Cu",
                    "x": 3.0,
                    "y": 4.0,
                    "uuid": "unknown-track",
                }
            ],
        }
        _patch_routing_drc(monkeypatch, _drc_result([violation]))

        whole = _run(tools["pcb_review_routing"](pcb_path=str(board)))
        assert "FLOATNET" in whole["net_summary"]

        filtered = _run(
            tools["pcb_review_routing"](
                pcb_path=str(board),
                nets=["FLOATNET"],
            )
        )

        assert filtered["nets_filter"] == ["FLOATNET"]
        assert filtered["unmatched_nets"] == []
        assert filtered["summary"]["filter_matched"] is True
        assert filtered["clean"] is False
        assert filtered["drc"]["total_count"] == 1
        assert set(filtered["net_summary"]) == {"FLOATNET"}
        assert filtered["net_summary"]["FLOATNET"]["drc_violation_count"] == 1
        assert filtered["summary"]["affected_nets"] == ["FLOATNET"]

    def test_drc_unavailable_still_returns_other_blocks(self, tools, tmp_path, monkeypatch):
        board = _write_routing_board(tmp_path)
        _patch_routing_drc(
            monkeypatch,
            _drc_result(success=False, error="DRC engine unavailable"),
        )

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        assert result["success"] is True
        assert result["clean"] is False
        assert result["summary"]["clean"] is False
        assert result["summary"]["pass"] is False
        assert result["summary"]["drc_available"] is False
        drc = result["drc"]
        assert drc["available"] is False
        assert drc["success"] is False
        assert drc["error"] == "DRC engine unavailable"
        assert drc["kicad_version"] == ""
        assert drc["total_count"] == 0
        assert drc["error_count"] == 0
        assert drc["warning_count"] == 0
        assert drc["exclusion_count"] == 0
        assert drc["by_type"] == {}
        assert drc["by_category"] == {
            "violations": 0,
            "unconnected_items": 0,
            "schematic_parity": 0,
        }
        assert drc["non_copper_counts"] == {}
        assert drc["groups"] == []
        assert result["connectivity"]["unconnected_count"] == 2
        assert result["length"]["available"] is True
        assert set(result["net_summary"]) == {"N1", "N2"}


# ---------------------------------------------------------------------------
# Routing: length/skew rules
# ---------------------------------------------------------------------------


class TestRoutingLengthAndSkew:
    def test_length_and_skew_violations_are_reported(
        self, tools, tmp_path, monkeypatch, isolated_project_search
    ):
        board = _write_pair_board(tmp_path)
        _write_dru(board, _LENGTH_AND_SKEW_RULES)
        _patch_routing_drc(monkeypatch, _drc_result([]))

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        length = result["length"]
        assert length["available"] is True
        assert length["error"] is None
        assert len(length["violations"]) == 2
        by_kind = {violation["kind"]: violation for violation in length["violations"]}
        assert set(by_kind) == {"length", "skew"}

        length_violation = by_kind["length"]
        assert length_violation["net"] == "USB_P"
        assert length_violation["pair"] is None
        assert length_violation["rule"] == "LenMin"
        assert length_violation["actual"] == pytest.approx(10.0, abs=1e-6)
        assert length_violation["limit"] == pytest.approx(12.0)
        assert length_violation["detail"]["constraint"] == "length"
        assert length_violation["detail"]["pass"] is False

        skew_violation = by_kind["skew"]
        assert skew_violation["net"] is None
        assert skew_violation["pair"] == ["USB_P", "USB_N"]
        assert skew_violation["rule"] == "SkewMax"
        assert skew_violation["actual"] == pytest.approx(1.0, abs=1e-6)
        assert skew_violation["limit"] == pytest.approx(0.5)
        assert skew_violation["detail"]["constraint"] == "skew"
        assert skew_violation["detail"]["bound"] == "max"
        assert skew_violation["detail"]["pass"] is False

        assert length["nets_over"] == ["USB_P"]
        assert length["pairs_over"] == [["USB_P", "USB_N"]]
        assert length["evaluated_nets"] == 1
        assert length["evaluated_pairs"] == 1
        assert result["summary"]["length_violation_count"] == 1
        assert result["summary"]["skew_violation_count"] == 1
        assert result["summary"]["affected_nets"] == ["USB_N", "USB_P"]
        assert result["net_summary"]["USB_P"]["length_violations"] == 2
        assert result["net_summary"]["USB_N"]["length_violations"] == 1
        assert result["clean"] is False

    def test_no_rules_produces_no_length_violations(
        self, tools, tmp_path, monkeypatch, isolated_project_search
    ):
        board = _write_pair_board(tmp_path)
        _patch_routing_drc(monkeypatch, _drc_result([]))

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        length = result["length"]
        assert length["available"] is True
        assert length["violations"] == []
        assert length["nets_over"] == []
        assert length["pairs_over"] == []
        assert length["evaluated_nets"] == 0
        assert length["evaluated_pairs"] == 0
        assert result["summary"]["length_violation_count"] == 0
        assert result["summary"]["skew_violation_count"] == 0

    def test_corrupt_dru_marks_length_unavailable_and_not_clean(
        self, tools, tmp_path, monkeypatch, isolated_project_search
    ):
        board = _write_clean_routing_board(tmp_path, "corrupt_rules.kicad_pcb")
        board.with_suffix(".kicad_dru").write_text(
            '(version 1)\n(rule "Broken"\n',
            encoding="utf-8",
        )
        _patch_routing_drc(monkeypatch, _drc_result([]))

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        assert result["success"] is True
        length = result["length"]
        assert length["available"] is False
        assert length["error"] is not None
        assert "custom rules unavailable" in length["error"]
        assert length["violations"] == []
        assert length["nets_over"] == []
        assert length["pairs_over"] == []
        assert length["evaluated_nets"] == 0
        assert length["evaluated_pairs"] == 0
        summary = result["summary"]
        assert summary["length_violation_count"] == 0
        assert summary["skew_violation_count"] == 0
        assert result["clean"] is False
        assert summary["pass"] is False
        assert result["drc"]["available"] is True
        assert result["connectivity"]["fully_routed"] is True
        assert set(result["net_summary"]) == {"N1"}
        assert result["render"]["rendered"] is False

    def test_pair_custom_rules_failure_marks_length_unavailable(
        self, tools, tmp_path, monkeypatch, isolated_project_search
    ):
        board = _write_pair_board(tmp_path, "pair_rules_fail.kicad_pcb")
        _patch_routing_drc(monkeypatch, _drc_result([]))
        monkeypatch.setattr(
            review_tools,
            "get_custom_rules_from_file",
            lambda pcb_path: {"success": False, "error": "pair custom boom"},
        )

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        length = result["length"]
        assert length["available"] is False
        assert length["error"] is not None
        assert "custom rules unavailable" in length["error"]
        assert "pair custom boom" in length["error"]
        assert length["violations"] == []
        assert result["clean"] is False
        assert result["summary"]["pass"] is False

    def test_length_report_exception_marks_length_unavailable(self, tools, tmp_path, monkeypatch):
        board = _write_clean_routing_board(tmp_path, "length_boom.kicad_pcb")
        _patch_routing_drc(monkeypatch, _drc_result([]))

        def _boom(*args, **kwargs):
            raise RuntimeError("length report exploded")

        monkeypatch.setattr(review_tools, "compute_length_report", _boom)

        result = _run(tools["pcb_review_routing"](pcb_path=str(board)))

        assert result["success"] is True
        length = result["length"]
        assert length["available"] is False
        assert length["error"] is not None
        assert "length report exploded" in length["error"]
        assert length["violations"] == []
        assert result["summary"]["length_violation_count"] == 0
        assert result["summary"]["skew_violation_count"] == 0
        assert result["clean"] is False
        assert result["summary"]["pass"] is False
        assert result["drc"]["available"] is True
        assert result["connectivity"]["fully_routed"] is True
        assert set(result["net_summary"]) == {"N1"}


# ---------------------------------------------------------------------------
# Rendering and read-only behaviour
# ---------------------------------------------------------------------------


class TestRoutingRenderingAndReadOnly:
    def test_render_returns_image_and_writes_png_with_output_dir(
        self, tools, tmp_path, monkeypatch
    ):
        board = _write_clean_routing_board(tmp_path)
        _patch_routing_drc(monkeypatch, _drc_result([]))
        out_dir = tmp_path / "renders"

        raw = _run(
            tools["pcb_review_routing"](
                pcb_path=str(board),
                include_image=True,
                output_dir=str(out_dir),
            )
        )

        assert isinstance(raw, tuple)
        payload = json.loads(raw[0])
        assert payload["success"] is True
        assert payload["render"]["rendered"] is True
        expected = out_dir / "review_routing_clean.png"
        assert payload["render"]["output_path"] == str(expected)
        assert payload["render"]["reason"] is None
        assert expected.is_file()
        assert expected.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        assert isinstance(raw[1], Image)
        assert raw[1].data[:8] == b"\x89PNG\r\n\x1a\n"

    def test_render_with_drc_violation_and_ratsnest(self, tools, tmp_path, monkeypatch):
        board = _write_routing_board(tmp_path, "issues.kicad_pcb")
        _patch_routing_drc(monkeypatch, _drc_result(_drc_merge_violations()))
        out_dir = tmp_path / "issue_renders"

        raw = _run(
            tools["pcb_review_routing"](
                pcb_path=str(board),
                include_image=True,
                output_dir=str(out_dir),
            )
        )

        assert isinstance(raw, tuple)
        payload = json.loads(raw[0])
        assert payload["drc"]["groups"]
        assert payload["connectivity"]["unconnected_count"] > 0
        assert payload["render"]["rendered"] is True
        expected = out_dir / "review_routing_issues.png"
        assert payload["render"]["output_path"] == str(expected)
        assert payload["render"]["reason"] is None
        assert expected.is_file()
        assert expected.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        assert isinstance(raw[1], Image)
        assert raw[1].data[:8] == b"\x89PNG\r\n\x1a\n"

    def test_render_failure_returns_dict_with_reason(self, tools, tmp_path, monkeypatch):
        board = _write_clean_routing_board(tmp_path)
        _patch_routing_drc(monkeypatch, _drc_result([]))

        def _boom(pcb_path, report):
            raise RuntimeError("overlay boom")

        monkeypatch.setattr(review_tools, "_render_routing_image", _boom)
        out_dir = tmp_path / "failed_renders"

        result = _run(
            tools["pcb_review_routing"](
                pcb_path=str(board),
                include_image=True,
                output_dir=str(out_dir),
            )
        )

        assert isinstance(result, dict)
        assert result["success"] is True
        assert result["render"]["rendered"] is False
        assert result["render"]["output_path"] is None
        assert "overlay boom" in result["render"]["reason"]
        assert not out_dir.exists()
        for key in ("summary", "drc", "connectivity", "length", "net_summary"):
            assert key in result

    def test_read_only_and_no_files_without_include_image(self, tools, tmp_path, monkeypatch):
        board = _write_clean_routing_board(tmp_path)
        _patch_routing_drc(monkeypatch, _drc_result([]))
        before_bytes = board.read_bytes()
        before_mtime = board.stat().st_mtime_ns
        before_files = set(os.listdir(tmp_path))
        out_dir = tmp_path / "not_created"

        result = _run(
            tools["pcb_review_routing"](
                pcb_path=str(board),
                include_image=False,
                output_dir=str(out_dir),
            )
        )

        assert isinstance(result, dict)
        assert result["render"] == {
            "rendered": False,
            "output_path": None,
            "reason": None,
        }
        assert not out_dir.exists()
        assert board.read_bytes() == before_bytes
        assert board.stat().st_mtime_ns == before_mtime
        assert set(os.listdir(tmp_path)) == before_files
        assert not Path(f"{board}.bak").exists()


# ---------------------------------------------------------------------------
# Placement review
# ---------------------------------------------------------------------------


class TestPlacementReview:
    def test_clean_fixture_matches_score_placement(self, tools, query_tools, monkeypatch):
        _patch_indicators_drc(monkeypatch)
        pcb = str(CLEAN_PLACEMENT_BOARD)
        baseline = {"hpwl_mm": 100.0, "peak_density": 1.0, "decap_proximity_mm": 10.0}

        score = _run(
            query_tools["score_placement"](
                pcb_path=pcb,
                baseline=baseline,
                edge_clearance_mm=0.3,
                include_indicators=True,
            )
        )
        review = _run(
            tools["pcb_review_placement"](
                pcb_path=pcb,
                top_n=2,
                edge_clearance_mm=0.3,
                baseline=baseline,
            )
        )

        assert review["success"] is True
        assert review["pcb_path"] == pcb
        assert review["objective"] == score["objective"]
        assert review["objective_terms"] == score["objective_terms"]
        assert review["objective_basis"] == score["objective_basis"]
        assert review["legality"] == score["legality"]
        assert review["indicators"] == score["indicators"]
        assert review["metrics"] == {
            "hpwl_mm": score["hpwl_mm"],
            "hpwl_weighted_mm": score["hpwl_weighted_mm"],
            "peak_density": score["congestion"]["peak_density"],
            "mean_density": score["congestion"]["mean_density"],
            "decap_proximity_mm": score["decap_proximity_mm"],
            "grid_size_mm": score["congestion"]["grid_size_mm"],
            "hotspot_x": score["congestion"]["hotspot_x"],
            "hotspot_y": score["congestion"]["hotspot_y"],
        }
        assert review["hotspots"]["density"] == {
            "peak_density": score["congestion"]["peak_density"],
            "mean_density": score["congestion"]["mean_density"],
            "x": score["congestion"]["hotspot_x"],
            "y": score["congestion"]["hotspot_y"],
            "grid_size_mm": score["congestion"]["grid_size_mm"],
        }
        assert review["hotspots"]["hpwl_contributors"] == score["worst_contributors"][:2]
        assert review["clean"] is True
        assert review["violations"] == []
        assert review["blocking_violations"] == []
        assert review["diagnostic_violations"] == []
        assert review["legality"]["violation_count"] == 0
        assert review["legality"]["gate_passed"] is True

        narrowed = _run(tools["pcb_review_placement"](pcb_path=pcb, top_n=1))
        assert len(narrowed["hotspots"]["hpwl_contributors"]) <= 1
        assert narrowed["hotspots"]["hpwl_contributors"] == score["worst_contributors"][:1]

    def test_violation_fixture_classifies_blocking_and_diagnostic(self, tools, monkeypatch):
        _patch_indicators_drc(monkeypatch)
        pcb = str(VIOLATION_PLACEMENT_BOARD)
        monkeypatch.setattr(
            "kcaa.eval.placement_gate.run_gate",
            lambda *args, **kwargs: pytest.fail("review must not call run_placement_gate"),
        )

        review = _run(tools["pcb_review_placement"](pcb_path=pcb))

        assert review["success"] is True
        assert review["clean"] is False
        assert review["legality"]["gate_passed"] is False
        violations = review["violations"]
        assert len(violations) == review["legality"]["violation_count"]
        assert violations
        assert violations == sorted(
            violations,
            key=lambda violation: (
                violation["reference"],
                violation["rule"],
                violation["value"],
            ),
        )
        blocking_rules = {
            "courtyard_overlap",
            "outline_violation",
            "keepout_violation",
            "opening_violation",
        }
        assert review["blocking_violations"] == [
            violation for violation in violations if violation["rule"] in blocking_rules
        ]
        assert review["diagnostic_violations"] == [
            violation for violation in violations if violation["rule"] not in blocking_rules
        ]
        assert review["blocking_violations"], "fixture must have blocking violations"
        assert review["diagnostic_violations"], "fixture must have diagnostic violations"
        assert {violation["rule"] for violation in review["diagnostic_violations"]} == {
            "edge_clearance"
        }
        assert {violation["rule"] for violation in review["blocking_violations"]} == {
            "outline_violation"
        }

    @pytest.mark.parametrize("bad_top_n", [0, 21, True, "5", 1.5, None])
    def test_invalid_top_n_raises(self, tools, bad_top_n):
        with pytest.raises(ValueError, match="top_n"):
            _run(
                tools["pcb_review_placement"](
                    pcb_path=str(CLEAN_PLACEMENT_BOARD),
                    top_n=bad_top_n,
                )
            )

    def test_placement_render_returns_image_and_failure_returns_dict(
        self, tools, tmp_path, monkeypatch
    ):
        _patch_indicators_drc(monkeypatch)
        out_dir = tmp_path / "placement_renders"

        raw = _run(
            tools["pcb_review_placement"](
                pcb_path=str(CLEAN_PLACEMENT_BOARD),
                top_n=2,
                include_image=True,
                output_dir=str(out_dir),
            )
        )

        assert isinstance(raw, tuple)
        payload = json.loads(raw[0])
        assert payload["render"]["rendered"] is True
        expected = out_dir / "review_placement_board_keepout_L.png"
        assert payload["render"]["output_path"] == str(expected)
        assert payload["render"]["reason"] is None
        assert expected.is_file()
        assert expected.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        assert isinstance(raw[1], Image)
        assert raw[1].data[:8] == b"\x89PNG\r\n\x1a\n"

        def _boom(pcb_path, report):
            raise RuntimeError("placement overlay boom")

        monkeypatch.setattr(review_tools, "_render_placement_image", _boom)
        failed = _run(
            tools["pcb_review_placement"](
                pcb_path=str(CLEAN_PLACEMENT_BOARD),
                top_n=2,
                include_image=True,
            )
        )
        assert isinstance(failed, dict)
        assert failed["success"] is True
        assert failed["render"]["rendered"] is False
        assert failed["render"]["output_path"] is None
        assert "placement overlay boom" in failed["render"]["reason"]
        for key in (
            "metrics",
            "indicators",
            "legality",
            "violations",
            "hotspots",
        ):
            assert key in failed

    def test_placement_violation_overlay_render(self, tools, tmp_path, monkeypatch):
        _patch_indicators_drc(monkeypatch)
        out_dir = tmp_path / "violation_renders"

        raw = _run(
            tools["pcb_review_placement"](
                pcb_path=str(VIOLATION_PLACEMENT_BOARD),
                top_n=2,
                include_image=True,
                output_dir=str(out_dir),
            )
        )

        assert isinstance(raw, tuple)
        payload = json.loads(raw[0])
        assert payload["violations"]
        assert payload["blocking_violations"]
        assert payload["diagnostic_violations"]
        assert payload["render"]["rendered"] is True
        expected = out_dir / "review_placement_board_mozc_dial.png"
        assert payload["render"]["output_path"] == str(expected)
        assert payload["render"]["reason"] is None
        assert expected.is_file()
        assert expected.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        assert isinstance(raw[1], Image)
        assert raw[1].data[:8] == b"\x89PNG\r\n\x1a\n"

    def test_placement_read_only_and_no_files_without_include_image(
        self, tools, tmp_path, monkeypatch
    ):
        _patch_indicators_drc(monkeypatch)
        board = tmp_path / "keepout.kicad_pcb"
        shutil.copy(CLEAN_PLACEMENT_BOARD, board)
        before_bytes = board.read_bytes()
        before_mtime = board.stat().st_mtime_ns
        before_files = set(os.listdir(tmp_path))
        out_dir = tmp_path / "not_created"

        result = _run(
            tools["pcb_review_placement"](
                pcb_path=str(board),
                include_image=False,
                output_dir=str(out_dir),
            )
        )

        assert isinstance(result, dict)
        assert result["render"] == {
            "rendered": False,
            "output_path": None,
            "reason": None,
        }
        assert not out_dir.exists()
        assert board.read_bytes() == before_bytes
        assert board.stat().st_mtime_ns == before_mtime
        assert set(os.listdir(tmp_path)) == before_files
        assert not Path(f"{board}.bak").exists()


# ---------------------------------------------------------------------------
# Error paths, registration, skills
# ---------------------------------------------------------------------------


class TestRoutingAndPlacementErrors:
    def test_missing_and_non_board_paths(self, tools, tmp_path):
        missing = tmp_path / "missing.kicad_pcb"
        non_board = tmp_path / "not_board.kicad_pcb"
        non_board.write_text("(foo bar)\n", encoding="utf-8")

        for tool_name in ("pcb_review_routing", "pcb_review_placement"):
            missing_result = _run(tools[tool_name](pcb_path=str(missing)))
            assert missing_result["success"] is False
            assert "PCB not found" in missing_result["error"]

            non_board_result = _run(tools[tool_name](pcb_path=str(non_board)))
            assert non_board_result["success"] is False
            assert "Not a KiCad PCB file" in non_board_result["error"]

    def test_merged_footprint_board_errors_instead_of_clean(self, tools, query_tools, tmp_path):
        merged = tmp_path / "merged.kicad_pcb"
        merged.write_text(
            "(kicad_pcb\n"
            "\t(version 20260206)\n"
            '\t(footprint "parts:A"\n'
            '\t\t(layer "F.Cu")\n'
            "\t\t(at 0 0)\n"
            '\t\t(property "Reference" "A" (at 0 0) (layer "F.SilkS"))\n'
            '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu"))\n'
            '\t\t(footprint "parts:B"\n'
            '\t\t\t(layer "F.Cu")\n'
            "\t\t\t(at 10 10)\n"
            '\t\t\t(property "Reference" "B" (at 0 0) (layer "F.SilkS"))\n'
            '\t\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu"))\n'
            "\t\t)\n"
            "\t)\n"
            ")\n",
            encoding="utf-8",
        )

        for tool_name in ("pcb_review_routing", "pcb_review_placement"):
            result = _run(tools[tool_name](pcb_path=str(merged)))
            assert result["success"] is False, result
            assert "error" in result
            assert "nested" in result["error"]

        for tool_name, kwargs in (
            ("get_board_info", {}),
            ("list_footprints", {}),
            ("get_ratsnest", {}),
        ):
            with pytest.raises(ValueError, match="nested"):
                _run(query_tools[tool_name](pcb_path=str(merged), ctx=None, **kwargs))

        truncated = tmp_path / "truncated.kicad_pcb"
        truncated.write_text(
            '(kicad_pcb (version 20260206) (footprint "parts:A" (layer "F.Cu")',
            encoding="utf-8",
        )
        for tool_name in ("pcb_review_routing", "pcb_review_placement"):
            result = _run(tools[tool_name](pcb_path=str(truncated)))
            assert result["success"] is False, result
            assert "error" in result


class TestReviewRegistration:
    def test_tools_registered_with_query_policies_and_skill_mapping(self, tools):
        assert set(tools) == {"pcb_review_routing", "pcb_review_placement"}
        for name in tools:
            docstring = tools[name].__doc__ or ""
            first_line = next(line.strip() for line in docstring.splitlines() if line.strip())
            assert len(first_line) <= 100

        from kicad_plugin import llm_client
        from kicad_plugin.tool_registry import TOOL_POLICIES

        for name in ("pcb_review_routing", "pcb_review_placement"):
            assert TOOL_POLICIES[name].kind == "query"
            assert name not in llm_client.MUTATION_RIPPLES

        assert llm_client.QUERY_CATEGORY["pcb_review_routing"] == "pcb_nets"
        assert llm_client.QUERY_CATEGORY["pcb_review_placement"] == "pcb_placement"

        skills_dir = Path(llm_client.__file__).resolve().parent / "skills"
        routing_meta = llm_client._parse_skill_front_matter(
            (skills_dir / "pcb-routing.md").read_text(encoding="utf-8")
        )
        placement_meta = llm_client._parse_skill_front_matter(
            (skills_dir / "pcb_placement.md").read_text(encoding="utf-8")
        )
        assert "pcb_review_routing" in routing_meta["tools"]
        assert "pcb_review_placement" in placement_meta["tools"]

        mapping = llm_client._load_skill_tool_mapping()
        assert mapping["pcb_review_routing"].name == "pcb-routing"
        assert mapping["pcb_review_placement"].name == "pcb-placement"
