"""Tests for ``pcb_route_points`` (issue #483).

Covers endpoint hard validation and tolerances, internal mid-segment/arc
splits with preview, arbitrary-point routing (pads, vias, vertices, tracks),
repair chains, cross-layer/waypoint routing, the #482 connectivity guards,
and post-write rollback / external-conflict behavior.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from pathlib import Path

import pytest

from kcaa.router.length import (
    arc_length_mm,
    copper_components,
    pads_connected,
    points_connected,
)
from kcaa.router.path_postprocess import OutputSegment
from kcaa.router.router import RouteRequest, RouteResult, auto_route_pair


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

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


def _pad(
    number: str,
    lx: float,
    ly: float,
    net: str,
    *,
    layers: str = '"F.Cu"',
    size: tuple[float, float] = (0.5, 0.5),
) -> str:
    return (
        f'\t\t(pad "{number}" smd rect (at {lx} {ly}) '
        f'(size {size[0]} {size[1]}) (layers {layers}) (net "{net}"))'
    )


def _footprint(ref: str, fx: float, fy: float, pads: list[str]) -> str:
    return (
        '\t(footprint "Test:FP" (layer "F.Cu") '
        f'(at {fx} {fy})\n\t\t(property "Reference" "{ref}")\n' + "\n".join(pads) + "\n\t)"
    )


def _segment(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    net: str,
    *,
    width: float = 0.2,
    layer: str = "F.Cu",
) -> str:
    return (
        f"\t(segment (start {x1} {y1}) (end {x2} {y2}) "
        f'(width {width}) (layer "{layer}") (net "{net}"))'
    )


def _arc(
    x1: float,
    y1: float,
    mx: float,
    my: float,
    x2: float,
    y2: float,
    net: str,
    *,
    width: float = 0.2,
    layer: str = "F.Cu",
) -> str:
    return (
        f"\t(arc (start {x1} {y1}) (mid {mx} {my}) (end {x2} {y2}) "
        f'(width {width}) (layer "{layer}") (net "{net}"))'
    )


def _via(
    x: float,
    y: float,
    net: str,
    *,
    size: float = 0.8,
    drill: float = 0.4,
    layers: tuple[str, ...] = ("F.Cu", "B.Cu"),
) -> str:
    layer_text = " ".join(f'"{layer}"' for layer in layers)
    return f'\t(via (at {x} {y}) (size {size}) (drill {drill}) (layers {layer_text}) (net "{net}"))'


def _zone(net: str, points: list[tuple[float, float]], layer: str = "F.Cu") -> str:
    pts = " ".join(f"(xy {x} {y})" for x, y in points)
    return (
        f'\t(zone (net "{net}") (layer "{layer}") (filled_polygon (layer "{layer}") (pts {pts})))'
    )


def _board(
    tmp_path,
    *,
    nets: list[str],
    body: list[str],
    name: str,
    edge: tuple[float, float, float, float] = (20.0, 20.0, 70.0, 60.0),
    copper_layers: list[str] | None = None,
) -> str:
    from kcaa.utils.net_settings import set_net_class_in_pro

    stack = copper_layers or ["F.Cu", "B.Cu"]
    layer_ids = {"F.Cu": 0, "In1.Cu": 1, "In2.Cu": 2, "B.Cu": 31}
    layer_lines = "\n".join(
        f'\t\t({layer_ids.get(layer, index)} "{layer}" signal)' for index, layer in enumerate(stack)
    )
    net_lines = "\n".join(f'\t(net "{net}")' for net in dict.fromkeys(nets))
    x0, y0, x1, y1 = edge
    text = (
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n'
        "\t(general (thickness 1.6))\n"
        "\t(layers\n"
        f"{layer_lines}\n"
        '\t\t(44 "Edge.Cuts" user)\n'
        "\t)\n"
        f"{net_lines}\n" + "\n".join(body) + "\n"
        f"\t(gr_rect (start {x0} {y0}) (end {x1} {y1}) "
        "(stroke (width 0.1) (type solid)) (fill none) "
        '(layer "Edge.Cuts"))\n'
        ")\n"
    )
    pcb = tmp_path / f"{name}.kicad_pcb"
    pcb.write_text(text, encoding="utf-8")
    pro = tmp_path / f"{name}.kicad_pro"
    pro.write_text(
        json.dumps(
            {
                "board": {
                    "design_settings": {
                        "rules": {
                            "min_clearance": 0.2,
                            "min_track_width": 0.2,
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
        {"diff_pair_width": 0.2, "diff_pair_gap": 0.2, "diff_pair_via_gap": 0.2},
    )
    return str(pcb)


def _two_pad_board(tmp_path, *, extra: list[str] = (), name: str = "board") -> str:
    return _board(
        tmp_path,
        nets=["N"],
        body=[
            _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
            _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
            *extra,
        ],
        name=name,
    )


def _no_pro_two_pad_board(tmp_path, *, name: str) -> str:
    board = _two_pad_board(tmp_path, name=name)
    Path(board).with_suffix(".kicad_pro").unlink()
    return board


_ROUND_CAP_TRACK_START = (40.0, 30.42338834764832)
_ROUND_CAP_TRACK_END = (41.0, 31.42338834764832)


def _round_cap_points_board(tmp_path, *, name: str, wall: bool = False) -> str:
    """No-pro board with a round-capped foreign track endpoint near the
    direct route (or a full-height foreign pad wall when ``wall=True``)."""
    if wall:
        extra = [
            _footprint("WALL", 40.0, 30.0, [_pad("1", 0.0, 0.0, "OBS", size=(2.0, 30.0))]),
        ]
    else:
        extra = [
            _footprint(
                "ANCHOR",
                40.0,
                30.42338834764832,
                [_pad("1", 0.0, 0.0, "OBS", size=(0.02, 0.02))],
            ),
            _segment(
                40.0,
                30.42338834764832,
                41.0,
                31.42338834764832,
                "OBS",
                width=0.25,
            ),
        ]
    board = _board(
        tmp_path,
        nets=[],
        body=[
            _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
            _footprint("B", 50.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
            *extra,
        ],
        name=name,
        edge=(20.0, 20.0, 60.0, 40.0),
    )
    Path(board).with_suffix(".kicad_pro").unlink()
    return board


def _min_clearance_to_round_track(
    result: dict,
    start: tuple[float, float],
    end: tuple[float, float],
    width: float,
) -> float:
    """Edge-to-edge distance from result copper to a round-capped track."""
    from shapely.geometry import LineString

    obstacle = LineString([start, end]).buffer(width / 2.0, cap_style="round", quad_segs=512)
    distances = [
        LineString([(seg["x1"], seg["y1"]), (seg["x2"], seg["y2"])])
        .buffer(seg["width"] / 2.0, cap_style="round", quad_segs=512)
        .distance(obstacle)
        for seg in result["segments"]
    ]
    assert distances
    return min(distances)


def _set_project_clearance(board: str, clearance: float) -> None:
    pro = Path(board).with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"]["rules"]["min_clearance"] = clearance
    for entry in data["net_settings"]["classes"]:
        if entry.get("name") == "Default":
            entry["clearance"] = clearance
    pro.write_text(json.dumps(data), encoding="utf-8")


def _clearance_blocked_points_board(tmp_path, *, name: str, project_clearance: float) -> str:
    board = _board(
        tmp_path,
        nets=["N", "OBS"],
        body=[
            _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
            _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
            _footprint("U", 46.0, 30.0, [_pad("1", 0.0, 0.0, "OBS", size=(4.0, 4.0))]),
        ],
        name=name,
    )
    _set_project_clearance(board, project_clearance)
    return board


def _min_edge_clearance_to_blocker(result: dict) -> float:
    from shapely.geometry import LineString, Point, box

    blocker = box(44.0, 28.0, 48.0, 32.0)
    distances = [
        LineString([(seg["x1"], seg["y1"]), (seg["x2"], seg["y2"])]).distance(blocker)
        - seg["width"] / 2.0
        for seg in result["segments"]
    ]
    distances.extend(
        Point(via["x"], via["y"]).distance(blocker) - via["diameter"] / 2.0
        for via in result.get("vias", [])
    )
    assert distances
    return min(distances)


def _run(raw):
    result = asyncio.run(raw)
    if isinstance(result, tuple):
        result = result[0]
    if isinstance(result, str):
        result = json.loads(result)
    return result


def _call_points(tools, board: str, start: dict, end: dict, **kwargs):
    params = {
        "pcb_path": board,
        "net": "N",
        "start": start,
        "end": end,
        "ctx": None,
        "width": 0.2,
        "algorithm": "pns",
    }
    params.update(kwargs)
    return _run(tools["pcb_route_points"](**params))


def _point(x: float, y: float, layer: str = "F.Cu") -> dict:
    return {"x": x, "y": y, "layer": layer}


def _bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def _sha(path: str) -> str:
    return hashlib.sha256(_bytes(path)).hexdigest()


def _board_tracks(board: str) -> list[dict]:
    from kcaa.utils.pcb_sexp_utils import load_pcb

    data = load_pcb(board)
    out: list[dict] = []
    for node in data:
        if not isinstance(node, list) or not node:
            continue
        kind = node[0].value() if hasattr(node[0], "value") else None
        if kind not in ("segment", "arc"):
            continue
        sub = {
            s[0].value() if hasattr(s[0], "value") else str(s[0]): s
            for s in node[1:]
            if isinstance(s, list) and s
        }
        if not all(k in sub for k in ("start", "end", "width", "layer", "net")):
            continue
        item = {
            "kind": kind,
            "start": (float(sub["start"][1]), float(sub["start"][2])),
            "end": (float(sub["end"][1]), float(sub["end"][2])),
            "width": float(sub["width"][1]),
            "layer": str(sub["layer"][1]),
            "net": str(sub["net"][1]),
        }
        if "mid" in sub:
            item["mid"] = (float(sub["mid"][1]), float(sub["mid"][2]))
        out.append(item)
    return out


_PAD_TO_PAD_KEYS = {
    "segment_count",
    "segments",
    "arc_count",
    "arcs",
    "shoved",
    "corner_mode",
    "algorithm",
    "via_count",
    "vias",
    "layers_used",
    "start",
    "end",
    "via_sites",
    "waypoint_violated",
    "violated_waypoints",
    "strategy",
    "backup_path",
    "pcb_path",
    "dry_run",
}


class TestPadPointRoute:
    @pytest.mark.parametrize("algorithm", ["astar", "pns"])
    def test_routes_between_points_inside_pad_copper(self, tools, tmp_path, algorithm):
        board = _two_pad_board(tmp_path, name=f"pad_points_{algorithm}")
        before = _bytes(board)
        start = _point(30.15, 30.10)
        end = _point(59.90, 29.95)

        result = _call_points(tools, board, start, end, algorithm=algorithm)

        assert "error" not in result, result
        assert "reason" not in result
        assert set(result) >= _PAD_TO_PAD_KEYS
        assert result["split_count"] == 0
        assert result["splits"] == []
        assert result["algorithm"] == algorithm
        assert result["segment_count"] > 0
        if algorithm == "pns":
            assert result["start"] == pytest.approx([30.15, 30.10])
            assert result["end"] == pytest.approx([59.90, 29.95])
        else:
            assert result["start"] == pytest.approx([30.15, 30.10], abs=0.1)
            assert result["end"] == pytest.approx([59.90, 29.95], abs=0.1)
        assert result["backup_path"] is not None
        assert os.path.exists(result["backup_path"])
        assert os.path.exists(board + ".bak")
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True

    def test_default_algorithm_selection(self, tools, tmp_path, monkeypatch):
        from kcaa.tools import pcb_routing_tools as routing_tools

        board = _two_pad_board(tmp_path, name="algo_default")
        monkeypatch.setattr(routing_tools, "model_supports_vision", lambda: False)
        astar = _call_points(
            tools, board, _point(30.0, 30.0), _point(60.0, 30.0), algorithm=None, dry_run=True
        )
        assert "error" not in astar, astar
        assert astar["algorithm"] == "astar"

        monkeypatch.setattr(routing_tools, "model_supports_vision", lambda: True)
        pns = _call_points(
            tools, board, _point(30.0, 30.0), _point(60.0, 30.0), algorithm=None, dry_run=True
        )
        assert "error" not in pns, pns
        assert pns["algorithm"] == "pns"

    @pytest.mark.parametrize("algorithm", ["astar", "pns"])
    def test_router_exempts_same_net_pad_for_virtual_endpoint(self, tmp_path, algorithm):
        """A virtual endpoint inside a same-net pad must not be blocked by it.

        Uses placeholder refs so only the router's geometric virtual-endpoint
        pad exemption can clear the hosting pad from the transit obstacles.
        """
        board = _two_pad_board(tmp_path, name=f"router_virtual_pad_{algorithm}")
        req = RouteRequest(
            pcb_path=board,
            ref_a="#steiner",
            pad_a="start",
            ref_b="#steiner",
            pad_b="end",
            net="N",
            width=0.2,
            algorithm=algorithm,
            start_xy=(30.05, 30.02),
            end_xy=(59.95, 29.98),
            start_layer="F.Cu",
            end_layer="F.Cu",
        )
        result = auto_route_pair(req)
        assert result.segments, result
        if algorithm == "pns":
            assert result.start == pytest.approx((30.05, 30.02))
            assert result.end == pytest.approx((59.95, 29.98))
        else:
            assert result.start == pytest.approx((30.05, 30.02), abs=0.1)
            assert result.end == pytest.approx((59.95, 29.98), abs=0.1)

    @pytest.mark.parametrize("algorithm", ["astar", "pns"])
    def test_router_exempts_pad_within_boundary_tolerance(self, tmp_path, algorithm):
        board = _two_pad_board(tmp_path, name=f"router_pad_edge_{algorithm}")
        req = RouteRequest(
            pcb_path=board,
            ref_a="#steiner",
            pad_a="start",
            ref_b="#steiner",
            pad_b="end",
            net="N",
            width=0.2,
            algorithm=algorithm,
            # 0.005 mm outside pad A's 0.5 mm-wide copper on F.Cu.
            start_xy=(30.255, 30.0),
            end_xy=(60.0, 30.0),
            start_layer="F.Cu",
            end_layer="F.Cu",
        )
        result = auto_route_pair(req)
        assert result.segments, result


def test_route_points_clearance_default_and_explicit_propagation(tools, tmp_path, monkeypatch):
    """Manual points default leaves RouteRequest.clearance None (design-rule
    lookup) and forwards an explicit clearance."""
    board = _two_pad_board(tmp_path, name="manual_clearance")
    calls: list[RouteRequest] = []
    from kcaa.tools import pcb_routing_tools as routing_tools

    real = routing_tools.auto_route_pair

    def spy(req, *args, **kwargs):
        calls.append(req)
        return real(req, *args, **kwargs)

    monkeypatch.setattr(routing_tools, "auto_route_pair", spy)
    default = _call_points(
        tools,
        board,
        _point(30.0, 30.0),
        _point(60.0, 30.0),
        allow_redundant=True,
        dry_run=True,
    )
    assert "error" not in default, default
    assert len(calls) == 1
    assert calls[0].clearance is None

    explicit = _call_points(
        tools,
        board,
        _point(30.0, 30.0),
        _point(60.0, 30.0),
        allow_redundant=True,
        dry_run=True,
        clearance=0.3,
    )
    assert "error" not in explicit, explicit
    assert len(calls) == 2
    assert calls[1].clearance == pytest.approx(0.3)


class TestManualPointsExplicitClearance:
    """Issue #561: pcb_route_points explicit clearance floor/fallback."""

    @pytest.mark.parametrize("algorithm", ["pns", "astar"])
    def test_no_pro_board_routes_with_explicit_clearance(
        self, tools, tmp_path, isolated_project_search, monkeypatch, algorithm
    ):
        from kcaa.tools import pcb_routing_tools as routing_tools

        board = _no_pro_two_pad_board(tmp_path, name=f"points_no_pro_{algorithm}")
        assert not Path(board).with_suffix(".kicad_pro").exists()
        before = _bytes(board)
        calls: list[RouteRequest] = []
        real = routing_tools.auto_route_pair

        def spy(req, *args, **kwargs):
            calls.append(req)
            return real(req, *args, **kwargs)

        monkeypatch.setattr(routing_tools, "auto_route_pair", spy)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0),
            _point(60.0, 30.0),
            algorithm=algorithm,
            clearance=0.2,
        )
        assert "error" not in result, result
        assert result["algorithm"] == algorithm
        assert result["segment_count"] > 0
        assert result["backup_path"] is not None
        assert os.path.exists(result["backup_path"])
        assert len(calls) == 1
        assert calls[0].clearance == pytest.approx(0.2)
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True

    def test_no_pro_board_without_clearance_stays_actionable(
        self, tools, tmp_path, isolated_project_search
    ):
        board = _no_pro_two_pad_board(tmp_path, name="points_no_pro_missing")
        before = _bytes(board)
        result = _call_points(tools, board, _point(30.0, 30.0), _point(60.0, 30.0))
        assert "error" in result, result
        msg = result["error"]
        assert "Cannot determine clearance" in msg
        assert "clearance=" in msg
        assert "pcb_route_points" in msg
        assert "pcb_route_pad_to_pad" in msg
        assert "options.clearance_mm" in msg
        assert "pcb_route_plan" in msg
        assert "pcb_route_replan" in msg
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_missing_design_rules_section_uses_explicit_clearance(self, tools, tmp_path):
        board = _two_pad_board(tmp_path, name="points_missing_rules")
        Path(board).with_suffix(".kicad_pro").write_text(
            json.dumps({"net_settings": {}}), encoding="utf-8"
        )
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0),
            _point(60.0, 30.0),
            clearance=0.2,
        )
        assert "error" not in result, result
        assert result["segment_count"] > 0
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True

    @pytest.mark.parametrize(
        ("project_clearance", "explicit_clearance"),
        [(0.2, 0.3), (0.2, 0.1)],
    )
    def test_project_rules_and_explicit_clearance_use_max(
        self, tools, tmp_path, project_clearance, explicit_clearance
    ):
        board = _clearance_blocked_points_board(
            tmp_path,
            name=f"points_precedence_{explicit_clearance}",
            project_clearance=project_clearance,
        )
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0),
            _point(60.0, 30.0),
            algorithm="astar",
            clearance=explicit_clearance,
        )
        assert "error" not in result, result
        expected = max(project_clearance, explicit_clearance)
        # The grid planner keeps at least one 0.1 mm cell beyond the requested
        # clearance on this fixture; explicit-only (0.1) would land at 0.2.
        assert _min_edge_clearance_to_blocker(result) >= expected + 0.05

    @pytest.mark.parametrize(
        "pro_text",
        [
            "{not valid json",
            json.dumps({"board": {"design_settings": {"rules": {"min_clearance": "oops"}}}}),
        ],
    )
    def test_malformed_project_with_explicit_clearance_fails_loudly(
        self, tools, tmp_path, pro_text
    ):
        board = _two_pad_board(tmp_path, name="points_malformed")
        Path(board).with_suffix(".kicad_pro").write_text(pro_text, encoding="utf-8")
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0),
            _point(60.0, 30.0),
            clearance=0.2,
        )
        assert "error" in result, result
        assert "project file is malformed" in result["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    @pytest.mark.parametrize("bad", [0, -0.1, float("nan"), float("inf"), True, False, "0.2"])
    def test_invalid_clearance_rejected_before_lock_or_write(
        self, tools, tmp_path, monkeypatch, bad
    ):
        from kcaa.tools import pcb_routing_tools as routing_tools

        board = _two_pad_board(tmp_path, name="points_invalid_clearance")
        before = _bytes(board)

        def _fail_lock(*args, **kwargs):
            raise AssertionError("invalid clearance must be rejected before board lock")

        monkeypatch.setattr(routing_tools, "route_lock_for", _fail_lock)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0),
            _point(60.0, 30.0),
            clearance=bad,
        )
        assert "error" in result, result
        assert "clearance must be a positive finite number" in result["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")


class TestManualPointsExplicitClearanceRoundCap:
    """Issue #568: pcb_route_points explicit clearance covers round caps."""

    def test_no_pro_explicit_clearance_enforced_against_track_round_cap(
        self, tools, tmp_path, isolated_project_search
    ):
        board = _round_cap_points_board(tmp_path, name="points_round_cap")
        assert not Path(board).with_suffix(".kicad_pro").exists()
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0),
            _point(50.0, 30.0),
            width=0.25,
            algorithm="pns",
            clearance=0.2,
        )
        assert "error" not in result, result
        assert result.get("shoved") == []
        clearance = _min_clearance_to_round_track(
            result, _ROUND_CAP_TRACK_START, _ROUND_CAP_TRACK_END, 0.25
        )
        assert clearance >= 0.2 - 1e-6, result
        assert _bytes(board) != before
        assert result["backup_path"] is not None

    def test_impossible_route_fails_structured_and_writes_nothing(
        self, tools, tmp_path, isolated_project_search
    ):
        board = _round_cap_points_board(tmp_path, name="points_round_cap_wall", wall=True)
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0),
            _point(50.0, 30.0),
            width=0.25,
            algorithm="pns",
            clearance=0.2,
        )
        assert "error" in result, result
        assert "No obstacle-avoiding path" in result["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")


class TestMidSegmentSplit:
    def test_same_interior_endpoint_is_already_connected(self, tools, tmp_path):
        board = _board(
            tmp_path,
            nets=["N"],
            name="same_point",
            body=[_segment(30.0, 30.0, 30.0, 50.0, "N")],
        )
        before = _bytes(board)
        result = _call_points(tools, board, _point(30.0, 40.0), _point(30.0, 40.0))
        assert result["reason"] == "already_connected"
        assert result["written"] is False
        assert result["backup_path"] is None
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_mid_segment_split_and_dry_run_preview(self, tools, tmp_path):
        board = _board(
            tmp_path,
            nets=["N"],
            name="mid_track",
            body=[
                _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _footprint("B", 60.0, 37.5, [_pad("1", 0.0, 0.0, "N")]),
                _segment(30.0, 30.0, 30.0, 45.0, "N"),
            ],
        )
        before = _bytes(board)
        start = _point(30.0, 37.5)
        end = _point(60.0, 37.5)

        sha_before = _sha(board)
        dry = _call_points(tools, board, start, end, dry_run=True)
        assert "error" not in dry, dry
        assert dry["dry_run"] is True
        assert dry["backup_path"] is None
        assert _sha(board) == sha_before
        assert not os.path.exists(board + ".bak")
        assert dry["split_count"] == 1
        assert dry["segments"]
        split = dry["splits"][0]
        assert set(split) == {
            "kind",
            "point",
            "net",
            "layer",
            "width",
            "original",
            "parts",
        }
        assert split["kind"] == "segment"
        assert split["point"] == pytest.approx([30.0, 37.5])
        assert split["net"] == "N"
        assert split["layer"] == "F.Cu"
        assert split["width"] == pytest.approx(0.2)
        assert split["original"] == pytest.approx(
            {
                "x1": 30.0,
                "y1": 30.0,
                "x2": 30.0,
                "y2": 45.0,
                "width": 0.2,
                "layer": "F.Cu",
                "net": "N",
            }
        )
        assert split["parts"] == pytest.approx(
            [
                {
                    "x1": 30.0,
                    "y1": 30.0,
                    "x2": 30.0,
                    "y2": 37.5,
                    "width": 0.2,
                    "layer": "F.Cu",
                    "net": "N",
                },
                {
                    "x1": 30.0,
                    "y1": 37.5,
                    "x2": 30.0,
                    "y2": 45.0,
                    "width": 0.2,
                    "layer": "F.Cu",
                    "net": "N",
                },
            ]
        )
        assert dry["start"] == pytest.approx([30.0, 37.5])
        assert any(
            seg["x1"] == pytest.approx(30.0)
            and seg["y1"] == pytest.approx(37.5)
            or seg["x2"] == pytest.approx(30.0)
            and seg["y2"] == pytest.approx(37.5)
            for seg in dry["segments"]
        )
        assert _sha(board) == sha_before
        assert not os.path.exists(board + ".bak")

        wet = _call_points(tools, board, start, end)
        assert "error" not in wet, wet
        assert "reason" not in wet
        assert wet["split_count"] == 1
        assert wet["splits"] == dry["splits"]
        assert wet["backup_path"] is not None
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True
        assert len(copper_components(board, "N")) == 1

        segs = [t for t in _board_tracks(board) if t["kind"] == "segment"]
        assert not any(
            t["start"] == pytest.approx((30.0, 30.0)) and t["end"] == pytest.approx((30.0, 45.0))
            for t in segs
        )
        halves = [
            t
            for t in segs
            if t["start"][0] == pytest.approx(30.0, abs=1e-6)
            and t["end"][0] == pytest.approx(30.0, abs=1e-6)
            and (t["end"][1] - t["start"][1]) <= 15.0 + 1e-6
        ]
        assert any(
            t["start"] == pytest.approx((30.0, 30.0)) and t["end"] == pytest.approx((30.0, 37.5))
            for t in halves
        )
        assert any(
            t["start"] == pytest.approx((30.0, 37.5)) and t["end"] == pytest.approx((30.0, 45.0))
            for t in halves
        )
        # New route copper ends/starts exactly at the split vertex.
        assert any(
            (seg["x1"], seg["y1"]) == pytest.approx((30.0, 37.5))
            or (seg["x2"], seg["y2"]) == pytest.approx((30.0, 37.5))
            for seg in wet["segments"]
        )

    def test_existing_vertex_within_tolerance_snaps_without_split(self, tools, tmp_path):
        board = _board(
            tmp_path,
            nets=["N"],
            name="vertex_snap",
            body=[
                _footprint("B", 60.0, 25.0, [_pad("1", 0.0, 0.0, "N")]),
                _segment(35.0, 30.0, 35.0, 32.0, "N"),
            ],
        )
        before = _bytes(board)
        start = _point(35.005, 30.005)  # 0.0071 mm from vertex (35, 30)
        end = _point(60.0, 25.0)

        result = _call_points(tools, board, start, end)

        assert "error" not in result, result
        assert result["split_count"] == 0
        assert result["splits"] == []
        assert result["start"] == pytest.approx([35.0, 30.0])
        assert result["backup_path"] is not None
        assert _bytes(board) != before
        # The existing segment was not split.
        segs = [t for t in _board_tracks(board) if t["kind"] == "segment"]
        assert any(
            t["start"] == pytest.approx((35.0, 30.0)) and t["end"] == pytest.approx((35.0, 32.0))
            for t in segs
        )

    def test_two_interior_points_on_same_segment_split_sequentially(
        self, tools, tmp_path, monkeypatch
    ):
        board = _board(
            tmp_path,
            nets=["N"],
            name="sequential_split",
            body=[_segment(30.0, 30.0, 30.0, 50.0, "N")],
        )
        calls: list[RouteRequest] = []

        def fake(req, *, cancel=None):
            calls.append(req)
            return RouteResult(
                segments=[
                    OutputSegment(30.0, 35.0, 25.0, 35.0, 0.2, "F.Cu", "N"),
                    OutputSegment(25.0, 35.0, 25.0, 45.0, 0.2, "F.Cu", "N"),
                    OutputSegment(25.0, 45.0, 30.0, 45.0, 0.2, "F.Cu", "N"),
                ],
                start=req.start_xy,
                end=req.end_xy,
                layers_used=["F.Cu"],
                algorithm=req.algorithm,
            )

        from kcaa.tools import pcb_routing_tools as routing_tools

        monkeypatch.setattr(routing_tools, "auto_route_pair", fake)

        result = _call_points(
            tools,
            board,
            _point(30.0, 35.0),
            _point(30.0, 45.0),
            allow_redundant=True,
        )

        assert "error" not in result, result
        assert calls and calls[0].start_xy == pytest.approx((30.0, 35.0))
        assert result["split_count"] == 2
        first, second = result["splits"]
        assert first["point"] == pytest.approx([30.0, 35.0])
        assert first["original"] == pytest.approx(
            {
                "x1": 30.0,
                "y1": 30.0,
                "x2": 30.0,
                "y2": 50.0,
                "width": 0.2,
                "layer": "F.Cu",
                "net": "N",
            }
        )
        assert first["parts"] == pytest.approx(
            [
                {
                    "x1": 30.0,
                    "y1": 30.0,
                    "x2": 30.0,
                    "y2": 35.0,
                    "width": 0.2,
                    "layer": "F.Cu",
                    "net": "N",
                },
                {
                    "x1": 30.0,
                    "y1": 35.0,
                    "x2": 30.0,
                    "y2": 50.0,
                    "width": 0.2,
                    "layer": "F.Cu",
                    "net": "N",
                },
            ]
        )
        # The second split's original is the then-current half.
        assert second["point"] == pytest.approx([30.0, 45.0])
        assert second["original"] == pytest.approx(
            {
                "x1": 30.0,
                "y1": 35.0,
                "x2": 30.0,
                "y2": 50.0,
                "width": 0.2,
                "layer": "F.Cu",
                "net": "N",
            }
        )
        assert second["parts"] == pytest.approx(
            [
                {
                    "x1": 30.0,
                    "y1": 35.0,
                    "x2": 30.0,
                    "y2": 45.0,
                    "width": 0.2,
                    "layer": "F.Cu",
                    "net": "N",
                },
                {
                    "x1": 30.0,
                    "y1": 45.0,
                    "x2": 30.0,
                    "y2": 50.0,
                    "width": 0.2,
                    "layer": "F.Cu",
                    "net": "N",
                },
            ]
        )
        seams = [
            t
            for t in _board_tracks(board)
            if t["kind"] == "segment"
            and t["start"][0] == pytest.approx(30.0, abs=1e-6)
            and t["end"][0] == pytest.approx(30.0, abs=1e-6)
        ]
        assert len(seams) == 3, seams
        assert sum(abs(t["end"][1] - t["start"][1]) for t in seams) == pytest.approx(20.0, abs=1e-6)


class TestRepairChain:
    def test_delete_middle_segment_then_route_points_reconnects(self, tools, tmp_path):
        board = _board(
            tmp_path,
            nets=["N"],
            name="repair_chain",
            body=[
                _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _segment(30.0, 30.0, 40.0, 30.0, "N"),
                _segment(40.0, 30.0, 50.0, 30.0, "N"),
                _segment(50.0, 30.0, 60.0, 30.0, "N"),
            ],
        )
        before_islands = len(copper_components(board, "N"))
        assert before_islands == 1
        deleted = _run(
            tools["pcb_delete_tracks"](
                pcb_path=board,
                segments=[
                    {
                        "x1": 40.0,
                        "y1": 30.0,
                        "x2": 50.0,
                        "y2": 30.0,
                        "layer": "F.Cu",
                    }
                ],
                ctx=None,
            )
        )
        assert deleted["deleted_count"] == 1, deleted
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is False

        result = _call_points(tools, board, _point(40.0, 30.0), _point(50.0, 30.0))

        assert "error" not in result, result
        assert "reason" not in result
        assert result["segment_count"] > 0
        assert result["backup_path"] is not None
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True
        assert len(copper_components(board, "N")) == 1

    def test_split_then_delete_half_then_reconnect(self, tools, tmp_path):
        board = _board(
            tmp_path,
            nets=["N"],
            name="split_then_delete",
            body=[
                _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _footprint("B", 40.0, 45.0, [_pad("1", 0.0, 0.0, "N")]),
                _segment(35.0, 30.0, 45.0, 30.0, "N"),
            ],
        )
        split_route = _call_points(tools, board, _point(40.0, 30.0), _point(40.0, 45.0))
        assert "error" not in split_route, split_route
        assert split_route["split_count"] == 1
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is False

        # Split endpoints are visible on the board and deletable.
        deleted = _run(
            tools["pcb_delete_tracks"](
                pcb_path=board,
                segments=[
                    {
                        "x1": 35.0,
                        "y1": 30.0,
                        "x2": 40.0,
                        "y2": 30.0,
                        "layer": "F.Cu",
                    }
                ],
                ctx=None,
            )
        )
        assert deleted["deleted_count"] == 1, deleted
        assert any(
            t["start"] == pytest.approx((40.0, 30.0)) or t["end"] == pytest.approx((40.0, 30.0))
            for t in _board_tracks(board)
            if t["kind"] == "segment"
        )

        repair = _call_points(tools, board, _point(30.0, 30.0), _point(40.0, 30.0))
        assert "error" not in repair, repair
        assert repair["backup_path"] is not None
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True
        assert len(copper_components(board, "N")) == 1


class TestEndpointValidation:
    @pytest.mark.parametrize(
        ("start", "end", "reason", "needle"),
        [
            (
                _point(45.0, 35.0),
                _point(60.0, 30.0),
                "endpoint_not_on_copper",
                "not on existing copper",
            ),
            (_point(30.0, 30.0), _point(60.0, 30.0, "B.Cu"), "endpoint_layer_mismatch", "B.Cu"),
            (
                _point(30.0, 30.0, "Edge.Cuts"),
                _point(60.0, 30.0),
                "endpoint_layer_mismatch",
                "copper layer",
            ),
            (
                {"x": "no", "y": 30.0, "layer": "F.Cu"},
                _point(60.0, 30.0),
                "invalid_endpoint",
                "finite numbers",
            ),
            (
                {"x": True, "y": 30.0, "layer": "F.Cu"},
                _point(60.0, 30.0),
                "invalid_endpoint",
                "finite numbers",
            ),
            (
                {"x": 30.0, "y": float("nan"), "layer": "F.Cu"},
                _point(60.0, 30.0),
                "invalid_endpoint",
                "finite numbers",
            ),
            (
                {"x": 30.0, "y": float("inf"), "layer": "F.Cu"},
                _point(60.0, 30.0),
                "invalid_endpoint",
                "finite numbers",
            ),
            (
                {"x": 30.0, "y": 30.0},
                _point(60.0, 30.0),
                "invalid_endpoint",
                "missing required key",
            ),
            ({"x": 30.0, "y": 30.0, "layer": ""}, _point(60.0, 30.0), "invalid_endpoint", "layer"),
            (["not", "a", "dict"], _point(60.0, 30.0), "invalid_endpoint", "dict"),
            (_point(30.0, 30.0), {"x": 60.0, "y": 30.0, "layer": 5}, "invalid_endpoint", "layer"),
        ],
    )
    def test_bad_endpoint_rejected_without_write(self, tools, tmp_path, start, end, reason, needle):
        board = _two_pad_board(tmp_path, name="bad_endpoint")
        before = _bytes(board)
        for dry_run in (False, True):
            result = _call_points(tools, board, start, end, dry_run=dry_run)
            assert "error" in result, result
            assert result["reason"] == reason
            assert needle in result["error"]
            assert result["written"] is False
            assert result["backup_path"] is None
            assert _bytes(board) == before
            assert not os.path.exists(board + ".bak")

    def test_unknown_net_and_wrong_net_copper_rejected(self, tools, tmp_path):
        board = _two_pad_board(tmp_path, name="unknown_net")
        before = _bytes(board)
        result = _call_points(tools, board, _point(30.0, 30.0), _point(60.0, 30.0), net="MISSING")
        assert result["reason"] == "unknown_net"
        assert "MISSING" in result["error"]
        assert result["written"] is False
        assert result["backup_path"] is None
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

        other = _board(
            tmp_path,
            nets=["N", "GND"],
            name="other_net_copper",
            body=[
                _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _segment(40.0, 35.0, 50.0, 35.0, "GND"),
            ],
        )
        before_other = _bytes(other)
        rejected = _call_points(tools, other, _point(45.0, 35.0), _point(60.0, 30.0))
        assert rejected["reason"] == "endpoint_not_on_copper"
        assert "net 'N'" in rejected["error"]
        assert _bytes(other) == before_other
        assert not os.path.exists(other + ".bak")

    def test_off_centreline_segment_and_arc_rejected(self, tools, tmp_path):
        board = _board(
            tmp_path,
            nets=["N"],
            name="off_centreline_seg",
            body=[
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _segment(35.0, 30.0, 50.0, 30.0, "N", width=1.0),
            ],
        )
        before = _bytes(board)
        result = _call_points(tools, board, _point(40.0, 30.2), _point(60.0, 30.0))
        assert "error" in result, result
        assert result["reason"] == "endpoint_off_centreline"
        assert "start" in result["error"]
        assert "segment" in result["error"]
        assert "N" in result["error"]
        assert "F.Cu" in result["error"]
        assert "0.2" in result["error"]
        assert "centreline" in result["error"]
        assert result["written"] is False
        assert result["backup_path"] is None
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

        dry = _call_points(tools, board, _point(40.0, 30.2), _point(60.0, 30.0), dry_run=True)
        assert dry["reason"] == "endpoint_off_centreline"
        assert _bytes(board) == before

        arc_board = _board(
            tmp_path,
            nets=["N"],
            name="off_centreline_arc",
            body=[
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _arc(30.0, 40.0, 35.0, 35.0, 40.0, 40.0, "N", width=1.0),
            ],
        )
        before_arc = _bytes(arc_board)
        arc_result = _call_points(tools, arc_board, _point(35.0, 35.1), _point(60.0, 30.0))
        assert "error" in arc_result, arc_result
        assert arc_result["reason"] == "endpoint_off_centreline"
        assert "arc" in arc_result["error"]
        assert "centreline" in arc_result["error"]
        assert "N" in arc_result["error"]
        assert "F.Cu" in arc_result["error"]
        assert "0.1" in arc_result["error"]
        assert _bytes(arc_board) == before_arc
        assert not os.path.exists(arc_board + ".bak")

    @pytest.mark.parametrize("value", ["yes", 1, 0, None])
    def test_non_bool_opt_ins_rejected(self, tools, tmp_path, value):
        board = _two_pad_board(tmp_path, name="bad_opt")
        before = _bytes(board)
        for key in ("allow_redundant", "allow_same_net_contact"):
            result = _call_points(
                tools,
                board,
                _point(30.0, 30.0),
                _point(60.0, 30.0),
                dry_run=True,
                **{key: value},
            )
            assert result == {"error": f"{key} must be a bool"}
            assert _bytes(board) == before
            assert not os.path.exists(board + ".bak")

    def test_pad_edge_tolerance_boundary(self, tools, tmp_path):
        # Pad A has size 0.5 -> edge at x = 30.25.
        accepted_board = _two_pad_board(tmp_path, name="pad_edge_ok")
        before = _bytes(accepted_board)
        accepted = _call_points(
            tools,
            accepted_board,
            _point(30.255, 30.0),  # 0.005 mm outside the pad edge
            _point(60.0, 30.0),
        )
        assert "error" not in accepted, accepted
        assert accepted["start"] == pytest.approx([30.25, 30.0])
        assert accepted["backup_path"] is not None
        assert _bytes(accepted_board) != before
        assert pads_connected(accepted_board, "N", ("A", "1"), ("B", "1")) is True

        rejected_board = _two_pad_board(tmp_path, name="pad_edge_bad")
        before = _bytes(rejected_board)
        rejected = _call_points(
            tools,
            rejected_board,
            _point(30.28, 30.0),  # 0.03 mm outside the pad edge
            _point(60.0, 30.0),
        )
        assert rejected["reason"] == "endpoint_not_on_copper"
        assert rejected["written"] is False
        assert rejected["backup_path"] is None
        assert _bytes(rejected_board) == before
        assert not os.path.exists(rejected_board + ".bak")

    def test_via_disc_tolerance_snaps_to_centre(self, tools, tmp_path):
        # Via diameter 0.8 -> radius 0.4 at (45, 30).
        accepted_board = _board(
            tmp_path,
            nets=["N"],
            name="via_edge_ok",
            body=[
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _via(45.0, 30.0, "N", size=0.8),
            ],
        )
        before = _bytes(accepted_board)
        accepted = _call_points(
            tools,
            accepted_board,
            _point(45.1, 30.0),  # inside the via disc, off-centre
            _point(60.0, 30.0),
        )
        assert "error" not in accepted, accepted
        assert accepted["start"] == pytest.approx([45.0, 30.0])
        assert accepted["split_count"] == 0
        assert accepted["backup_path"] is not None
        assert _bytes(accepted_board) != before

        edge_ok_board = _board(
            tmp_path,
            nets=["N"],
            name="via_edge_005",
            body=[
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _via(45.0, 30.0, "N", size=0.8),
            ],
        )
        edge_ok = _call_points(
            tools,
            edge_ok_board,
            _point(45.405, 30.0),  # 0.005 mm outside the via disc
            _point(60.0, 30.0),
        )
        assert "error" not in edge_ok, edge_ok
        assert edge_ok["start"] == pytest.approx([45.0, 30.0])

        edge_bad_board = _board(
            tmp_path,
            nets=["N"],
            name="via_edge_003",
            body=[
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _via(45.0, 30.0, "N", size=0.8),
            ],
        )
        before_bad = _bytes(edge_bad_board)
        edge_bad = _call_points(
            tools,
            edge_bad_board,
            _point(45.43, 30.0),  # 0.03 mm outside the via disc
            _point(60.0, 30.0),
        )
        assert edge_bad["reason"] == "endpoint_not_on_copper"
        assert _bytes(edge_bad_board) == before_bad
        assert not os.path.exists(edge_bad_board + ".bak")


class TestCrossLayerViaWaypoints:
    @pytest.mark.parametrize("algorithm", ["astar", "pns"])
    def test_cross_layer_points_route_with_via(self, tools, tmp_path, algorithm):
        board = _board(
            tmp_path,
            nets=["N"],
            name=f"cross_layer_{algorithm}",
            body=[
                _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N", layers='"F.Cu"')]),
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N", layers='"B.Cu"')]),
            ],
        )
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0, "F.Cu"),
            _point(60.0, 30.0, "B.Cu"),
            algorithm=algorithm,
        )
        assert "error" not in result, result
        assert result["via_count"] >= 1
        assert {"F.Cu", "B.Cu"} <= set(result["layers_used"])
        assert result["backup_path"] is not None
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True
        assert (
            points_connected(
                board,
                "N",
                (30.0, 30.0),
                (60.0, 30.0),
                start_layer="F.Cu",
                end_layer="B.Cu",
            )
            is True
        )

    def test_via_endpoint_snaps_to_centre_and_routes_to_other_layer(self, tools, tmp_path):
        board = _board(
            tmp_path,
            nets=["N"],
            name="via_endpoint",
            body=[
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N", layers='"B.Cu"')]),
                _via(45.0, 30.0, "N", size=0.8),
            ],
        )
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(45.1, 30.0, "F.Cu"),
            _point(60.0, 30.0, "B.Cu"),
        )
        assert "error" not in result, result
        assert "reason" not in result
        assert result["start"] == pytest.approx([45.0, 30.0])
        assert result["split_count"] == 0
        assert result["splits"] == []
        assert result["backup_path"] is not None
        assert _bytes(board) != before
        assert (
            points_connected(
                board,
                "N",
                (45.0, 30.0),
                (60.0, 30.0),
                start_layer="F.Cu",
                end_layer="B.Cu",
            )
            is True
        )

    def test_pns_soft_waypoint_with_virtual_end(self, tools, tmp_path):
        board = _two_pad_board(tmp_path, name="soft_waypoint")
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0),
            _point(60.0, 30.0),
            algorithm="pns",
            waypoints=[{"kind": "waypoint", "pos": [45.0, 30.0], "tol_mm": 1.0}],
        )
        assert "error" not in result, result
        assert result["waypoint_violated"] is False
        assert result["violated_waypoints"] == []
        assert result["layers_used"] == ["F.Cu"]
        assert result["backup_path"] is not None
        assert _bytes(board) != before

    def test_pns_via_waypoint_anchor_ending_on_virtual_end(self, tools, tmp_path):
        board = _board(
            tmp_path,
            nets=["N"],
            name="via_waypoint_virtual_end",
            body=[
                _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N", layers='"F.Cu"')]),
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N", layers='"B.Cu"')]),
            ],
        )
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0, "F.Cu"),
            _point(60.0, 30.0, "B.Cu"),
            algorithm="pns",
            waypoints=[{"kind": "via", "pos": [45.0, 30.0], "to_layer": "B.Cu"}],
        )
        assert "error" not in result, result
        assert result["waypoint_violated"] is False
        assert len(result["via_sites"]) == 1
        assert result["via_sites"][0]["to_layer"] == "B.Cu"
        assert result["via_sites"][0]["pos"] == pytest.approx([45.0, 30.0], abs=1.0)
        assert "B.Cu" in result["layers_used"]
        assert result["backup_path"] is not None
        assert _bytes(board) != before
        assert (
            points_connected(
                board,
                "N",
                (30.0, 30.0),
                (60.0, 30.0),
                start_layer="F.Cu",
                end_layer="B.Cu",
            )
            is True
        )

    def test_pns_waypoint_chain_layer_mismatch_rejected(self, tools, tmp_path):
        # Pad B is THT (exists on B.Cu too): without the explicit virtual-end
        # layer check the legacy pad lookup would accept arriving on B.Cu.
        board = _board(
            tmp_path,
            nets=["N"],
            name="waypoint_layer_mismatch",
            body=[
                _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N", layers='"*.Cu"')]),
            ],
        )
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0, "F.Cu"),
            _point(60.0, 30.0, "F.Cu"),
            algorithm="pns",
            waypoints=[{"kind": "via", "pos": [45.0, 30.0], "to_layer": "B.Cu"}],
        )
        assert "error" in result, result
        assert "anchor chain ends on layer" in result["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_astar_with_waypoints_rejected(self, tools, tmp_path):
        board = _two_pad_board(tmp_path, name="astar_waypoints")
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0),
            _point(60.0, 30.0),
            algorithm="astar",
            waypoints=[{"kind": "waypoint", "pos": [45.0, 30.0]}],
        )
        assert "error" in result, result
        assert "waypoints are only supported with algorithm='pns'" in result["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")


class TestArcEndpoint:
    def test_arc_interior_split_and_connectivity(self, tools, tmp_path):
        board = _board(
            tmp_path,
            nets=["N"],
            name="arc_split",
            body=[
                _footprint("B", 35.0, 25.0, [_pad("1", 0.0, 0.0, "N")]),
                _arc(30.0, 40.0, 35.0, 35.0, 40.0, 40.0, "N"),
            ],
        )
        original_length = arc_length_mm((30.0, 40.0), (35.0, 35.0), (40.0, 40.0))
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(35.0, 35.0),
            _point(35.0, 25.0),
        )
        assert "error" not in result, result
        assert "reason" not in result
        assert result["split_count"] == 1
        split = result["splits"][0]
        assert set(split) == {
            "kind",
            "point",
            "net",
            "layer",
            "width",
            "original",
            "parts",
        }
        assert split["kind"] == "arc"
        assert split["point"] == pytest.approx([35.0, 35.0])
        assert split["net"] == "N"
        assert split["layer"] == "F.Cu"
        assert split["width"] == pytest.approx(0.2)
        assert split["original"]["start"] == pytest.approx([30.0, 40.0])
        assert split["original"]["mid"] == pytest.approx([35.0, 35.0])
        assert split["original"]["end"] == pytest.approx([40.0, 40.0])
        assert len(split["parts"]) == 2
        assert split["parts"][0]["start"] == pytest.approx([30.0, 40.0])
        assert split["parts"][0]["end"] == pytest.approx([35.0, 35.0])
        assert split["parts"][1]["start"] == pytest.approx([35.0, 35.0])
        assert split["parts"][1]["end"] == pytest.approx([40.0, 40.0])
        assert result["start"] == pytest.approx([35.0, 35.0])
        assert _bytes(board) != before
        assert result["backup_path"] is not None

        arcs = [t for t in _board_tracks(board) if t["kind"] == "arc"]
        assert len(arcs) == 2, arcs
        assert all(
            a["layer"] == "F.Cu" and a["net"] == "N" and a["width"] == pytest.approx(0.2)
            for a in arcs
        )
        # Both halves lie on the original circle (center (35, 40), radius 5).
        for arc in arcs:
            for key in ("start", "mid", "end"):
                px, py = arc[key]
                assert math.hypot(px - 35.0, py - 40.0) == pytest.approx(5.0, abs=1e-5)
        total = sum(arc_length_mm(a["start"], a["mid"], a["end"]) for a in arcs)
        assert total == pytest.approx(original_length, abs=1e-6)
        assert any(
            a["start"] == pytest.approx((35.0, 35.0), abs=1e-5)
            or a["end"] == pytest.approx((35.0, 35.0), abs=1e-5)
            for a in arcs
        )
        assert any(
            (seg["x1"], seg["y1"]) == pytest.approx((35.0, 35.0))
            or (seg["x2"], seg["y2"]) == pytest.approx((35.0, 35.0))
            for seg in result["segments"]
        )
        assert pads_connected(board, "N", ("B", "1"), ("B", "1")) is True
        assert (
            points_connected(
                board,
                "N",
                (35.0, 35.0),
                (35.0, 25.0),
                start_layer="F.Cu",
                end_layer="F.Cu",
            )
            is True
        )

    def test_degenerate_arc_rejected_without_write(self, tools, tmp_path):
        board = _board(
            tmp_path,
            nets=["N"],
            name="arc_degenerate",
            body=[
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _arc(30.0, 30.0, 35.0, 30.0, 40.0, 30.0, "N"),
            ],
        )
        before = _bytes(board)
        for dry_run in (False, True):
            result = _call_points(
                tools,
                board,
                _point(35.0, 30.0),
                _point(60.0, 30.0),
                dry_run=dry_run,
            )
            assert "error" in result, result
            assert result["reason"] == "unsplittable_arc"
            assert "cannot split arc" in result["error"]
            assert "N" in result["error"]
            assert "F.Cu" in result["error"]
            assert "35.0000" in result["error"] and "30.0000" in result["error"]
            assert result["written"] is False
            assert result["backup_path"] is None
            assert _bytes(board) == before
            assert not os.path.exists(board + ".bak")


class TestConnectivityGuards:
    def test_already_connected_points_refused_then_allow_redundant(self, tools, tmp_path):
        board = _two_pad_board(
            tmp_path,
            extra=[_segment(30.0, 30.0, 60.0, 30.0, "N")],
            name="already_connected",
        )
        before = _bytes(board)
        start, end = _point(30.0, 30.0), _point(60.0, 30.0)
        for dry_run in (False, True):
            result = _call_points(tools, board, start, end, dry_run=dry_run)
            assert result["reason"] == "already_connected"
            assert result["net"] == "N"
            assert result["error"]
            assert result["written"] is False
            assert result["backup_path"] is None
            assert _bytes(board) == before
            assert not os.path.exists(board + ".bak")

        allowed = _call_points(tools, board, start, end, allow_redundant=True)
        assert "error" not in allowed, allowed
        assert "reason" not in allowed
        assert allowed["backup_path"] is not None
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True

    def test_already_connected_via_track_and_pour(self, tools, tmp_path):
        via_board = _board(
            tmp_path,
            nets=["N"],
            name="already_via_track",
            body=[
                _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N", layers='"F.Cu"')]),
                _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N", layers='"B.Cu"')]),
                _via(45.0, 30.0, "N"),
                _segment(30.0, 30.0, 45.0, 30.0, "N", layer="F.Cu"),
                _segment(45.0, 30.0, 60.0, 30.0, "N", layer="B.Cu"),
            ],
        )
        before = _bytes(via_board)
        result = _call_points(
            tools,
            via_board,
            _point(30.0, 30.0, "F.Cu"),
            _point(60.0, 30.0, "B.Cu"),
        )
        assert result["reason"] == "already_connected"
        assert result["net"] == "N"
        assert _bytes(via_board) == before

        pour_board = _two_pad_board(
            tmp_path,
            extra=[_zone("N", [(25.0, 25.0), (65.0, 25.0), (65.0, 35.0), (25.0, 35.0)])],
            name="already_pour",
        )
        before_pour = _bytes(pour_board)
        pour_result = _call_points(tools, pour_board, _point(30.0, 30.0), _point(60.0, 30.0))
        assert pour_result["reason"] == "already_connected"
        assert _bytes(pour_board) == before_pour

    def test_same_net_contact_rejected_then_opt_in(self, tools, tmp_path):
        board = _two_pad_board(
            tmp_path,
            extra=[_segment(45.0, 25.0, 45.0, 35.0, "N")],
            name="same_net_contact",
        )
        before = _bytes(board)
        start, end = _point(30.0, 30.0), _point(60.0, 30.0)
        for dry_run in (False, True):
            result = _call_points(tools, board, start, end, dry_run=dry_run)
            assert result["reason"] == "same_net_contact"
            assert result["net"] == "N"
            assert result["written"] is False
            assert result["backup_path"] is None
            collision = result["collision"]
            assert collision["kind"] == "track"
            assert collision["layer"] == "F.Cu"
            assert collision["location"] == pytest.approx([45.0, 30.0], abs=1.0)
            assert _bytes(board) == before
            assert not os.path.exists(board + ".bak")

        allowed = _call_points(tools, board, start, end, allow_same_net_contact=True)
        assert "error" not in allowed, allowed
        assert "reason" not in allowed
        assert allowed["backup_path"] is not None
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True

    def test_same_net_arc_contact_rejected(self, tools, tmp_path):
        board = _two_pad_board(
            tmp_path,
            extra=[_arc(42.0, 26.0, 47.0, 30.0, 52.0, 26.0, "N")],
            name="same_net_arc_contact",
        )
        before = _bytes(board)
        result = _call_points(tools, board, _point(30.0, 30.0), _point(60.0, 30.0))
        assert result["reason"] == "same_net_contact"
        assert result["collision"]["kind"] == "track"
        assert result["collision"]["layer"] == "F.Cu"
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_allow_redundant_alone_still_rejects_contact(self, tools, tmp_path):
        board = _two_pad_board(
            tmp_path,
            extra=[_segment(45.0, 25.0, 45.0, 35.0, "N")],
            name="redundant_contact",
        )
        before = _bytes(board)
        result = _call_points(
            tools,
            board,
            _point(30.0, 30.0),
            _point(60.0, 30.0),
            allow_redundant=True,
        )
        assert result["reason"] == "same_net_contact"
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_postwrite_regression_rolls_back_without_backup(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(tmp_path, name="rollback_nobak")
        before = _bytes(board)
        from kcaa.tools import pcb_routing_tools as routing_tools

        monkeypatch.setattr(
            routing_tools,
            "auto_route_pair",
            lambda req, *, cancel=None: RouteResult(
                segments=[],
                vias=[],
                arcs=[],
                start=req.start_xy or (0.0, 0.0),
                end=req.end_xy or (0.0, 0.0),
                layers_used=["F.Cu"],
                algorithm=req.algorithm,
            ),
        )
        result = _call_points(tools, board, _point(30.0, 30.0), _point(60.0, 30.0))
        assert result["reason"] == "connectivity_regression"
        assert "not attached and connected" in result["error"]
        assert result["written"] is False
        assert result["restored"] is True
        assert result["backup_path"] is None
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_postwrite_regression_restores_preexisting_backup(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(tmp_path, name="rollback_bak")
        before = _bytes(board)
        old_bak = b"OLD BACKUP BYTES\n"
        with open(board + ".bak", "wb") as fh:
            fh.write(old_bak)
        from kcaa.tools import pcb_routing_tools as routing_tools

        monkeypatch.setattr(
            routing_tools,
            "auto_route_pair",
            lambda req, *, cancel=None: RouteResult(
                segments=[],
                vias=[],
                arcs=[],
                start=req.start_xy or (0.0, 0.0),
                end=req.end_xy or (0.0, 0.0),
                layers_used=["F.Cu"],
                algorithm=req.algorithm,
            ),
        )
        result = _call_points(tools, board, _point(30.0, 30.0), _point(60.0, 30.0))
        assert result["reason"] == "connectivity_regression"
        assert result["written"] is False
        assert result["restored"] is True
        assert result["backup_path"] == board + ".bak"
        assert _bytes(board) == before
        assert _bytes(board + ".bak") == old_bak

    def test_split_rollback_restores_preexisting_backup_then_success_commits_split(
        self, tools, tmp_path, monkeypatch
    ):
        board = _board(
            tmp_path,
            nets=["N"],
            name="split_rollback",
            body=[
                _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N")]),
                _footprint("B", 60.0, 37.5, [_pad("1", 0.0, 0.0, "N")]),
                _segment(30.0, 30.0, 30.0, 45.0, "N"),
            ],
        )
        before = _bytes(board)
        old_bak = b"PRE-EXISTING SPLIT BACKUP\n"
        with open(board + ".bak", "wb") as fh:
            fh.write(old_bak)
        from kcaa.tools import pcb_routing_tools as routing_tools

        original_route = routing_tools.auto_route_pair
        monkeypatch.setattr(
            routing_tools,
            "auto_route_pair",
            lambda req, *, cancel=None: RouteResult(
                segments=[],
                vias=[],
                arcs=[],
                start=req.start_xy or (0.0, 0.0),
                end=req.end_xy or (0.0, 0.0),
                layers_used=["F.Cu"],
                algorithm=req.algorithm,
            ),
        )
        start, end = _point(30.0, 37.5), _point(60.0, 37.5)
        failed = _call_points(tools, board, start, end)
        assert failed["reason"] == "connectivity_regression"
        assert failed["written"] is False
        assert failed["restored"] is True
        assert failed["backup_path"] == board + ".bak"
        assert "not attached and connected" in failed["error"]
        assert _bytes(board) == before
        assert _bytes(board + ".bak") == old_bak

        monkeypatch.setattr(routing_tools, "auto_route_pair", original_route)
        success = _call_points(tools, board, start, end)
        assert "error" not in success, success
        assert success["split_count"] == 1
        assert success["splits"][0]["kind"] == "segment"
        assert success["splits"][0]["point"] == pytest.approx([30.0, 37.5])
        assert success["backup_path"] == board + ".bak"
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True
        segments = [t for t in _board_tracks(board) if t["kind"] == "segment"]
        assert any(
            t["start"] == pytest.approx((30.0, 30.0)) and t["end"] == pytest.approx((30.0, 37.5))
            for t in segments
        )
        assert any(
            t["start"] == pytest.approx((30.0, 37.5)) and t["end"] == pytest.approx((30.0, 45.0))
            for t in segments
        )
        assert not any(
            t["start"] == pytest.approx((30.0, 30.0)) and t["end"] == pytest.approx((30.0, 45.0))
            for t in segments
        )

    def test_external_board_change_during_routing_writes_nothing(
        self, tools, tmp_path, monkeypatch
    ):
        board = _two_pad_board(tmp_path, name="external_change")
        from kcaa.tools import pcb_routing_tools as routing_tools

        external = b"\n"

        def mutate(req, *, cancel=None):
            with open(board, "ab") as fh:
                fh.write(external)
            return RouteResult(
                segments=[OutputSegment(30.0, 30.0, 60.0, 30.0, 0.2, "F.Cu", "N")],
                start=(30.0, 30.0),
                end=(60.0, 30.0),
                layers_used=["F.Cu"],
                algorithm=req.algorithm,
            )

        monkeypatch.setattr(routing_tools, "auto_route_pair", mutate)
        result = _call_points(tools, board, _point(30.0, 30.0), _point(60.0, 30.0))
        assert result == {"error": "board changed during routing; nothing written"}
        assert _bytes(board).endswith(external)
        assert not os.path.exists(board + ".bak")
