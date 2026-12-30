"""Tool-level tests for pcb_route_plan / pcb_route_execute (issue #486)."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest
import sexpdata
from shapely.geometry import LineString, box

from kcaa.router.global_route import _collect_pads, guide_to_waypoints
from kcaa.router.path_postprocess import OutputArc, OutputSegment, OutputVia
import kcaa.router.router as router_module
from kcaa.router.router import (
    RouteFailure,
    RouteRequest,
    RouteResult,
    _find_pad_center,
    _resolve_layers,
)
from kcaa.router.via_check import Violation
import kcaa.tools.pcb_routing_tools as routing_tools
from kcaa.utils.board_locks import route_lock_for
from kcaa.utils.cancellation import RouteCancelled
from kcaa.utils.pcb_sexp_utils import load_pcb
from tests.unit.router.test_global_route import _write_oversubscribed
from tests.unit.router.test_steiner_rsmt import (
    _write_branch_steiner_board,
    _write_multilayer_branch_steiner_board,
    _write_shared_root_steiner_board,
    _write_shove_before_via_branch_steiner_board,
    _write_shove_branch_steiner_board,
    _write_steiner_board,
    _write_tht_steiner_board,
)

_TESTS_DIR = Path(__file__).resolve().parents[2]
_TOOL_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
_INTEGRATION_FIXTURE = _TESTS_DIR / "integration" / "fixtures" / "test_routing_board.kicad_pcb"
_ADJACENT_FIXTURE = _TOOL_FIXTURE_DIR / "global_route_adjacent.kicad_pcb"
_SELF_PAIR_FIXTURE = _TOOL_FIXTURE_DIR / "global_route_self_pair.kicad_pcb"
_NETLESS_NPTH_FIXTURE = _TOOL_FIXTURE_DIR / "global_route_netless_npth.kicad_pcb"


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


@pytest.fixture(autouse=True)
def _isolate_route_checkpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("KCAA_PCB_CHECKPOINT_DIR", str(tmp_path / "route-checkpoints"))


@pytest.fixture
def board_copy(tmp_path) -> str:
    dst = tmp_path / "board.kicad_pcb"
    shutil.copy(_INTEGRATION_FIXTURE, dst)
    shutil.copy(_INTEGRATION_FIXTURE.with_suffix(".kicad_pro"), dst.with_suffix(".kicad_pro"))
    return str(dst)


def _adjacent_board(tmp_path) -> str:
    dst = tmp_path / "adjacent.kicad_pcb"
    shutil.copy(_ADJACENT_FIXTURE, dst)
    shutil.copy(_INTEGRATION_FIXTURE.with_suffix(".kicad_pro"), dst.with_suffix(".kicad_pro"))
    return str(dst)


def _self_pair_board(tmp_path, name: str = "self_pair.kicad_pcb") -> str:
    dst = tmp_path / name
    shutil.copy(_SELF_PAIR_FIXTURE, dst)
    return str(dst)


def _custom_pad(
    number: str,
    x: float,
    y: float,
    net: str | None = None,
    *,
    layer: str = "F.Cu",
) -> str:
    net_line = f'\t\t\t(net "{net}")\n' if net is not None else ""
    return (
        f'\t\t(pad "{number}" smd rect\n'
        f"\t\t\t(at {x} {y})\n"
        f"\t\t\t(size 0.5 0.5)\n"
        f'\t\t\t(layers "{layer}" "F.Mask" "F.Paste")\n'
        f"{net_line}"
        "\t\t)\n"
    )


def _custom_footprint(
    ref: str | None,
    x: float,
    y: float,
    pads: list[str],
    *,
    jumpers: bool = False,
) -> str:
    jumper_line = "\t\t(duplicate_pad_numbers_are_jumpers yes)\n" if jumpers else ""
    reference_line = (
        ""
        if ref is None
        else (
            f'\t\t(property "Reference" "{ref}" (at 0 0 0) '
            '(layer "F.SilkS") (effects (font (size 1 1))))\n'
        )
    )
    return (
        '\t(footprint "Test:Custom"\n'
        '\t\t(layer "F.Cu")\n'
        f"\t\t(at {x} {y})\n"
        f"{reference_line}"
        f"{jumper_line}" + "".join(pads) + "\t)\n"
    )


def _custom_board(tmp_path, extra: str, name: str = "custom.kicad_pcb") -> str:
    text = _SELF_PAIR_FIXTURE.read_text(encoding="utf-8")
    anchor = "\t(embedded_fonts no)"
    assert anchor in text
    dst = tmp_path / name
    dst.write_text(text.replace(anchor, extra + anchor), encoding="utf-8")
    return str(dst)


def _soft_corridor_regression_board(tmp_path) -> str:
    """Fixture with an obstacle pad exactly on one region cell centre.

    The Stage-B corridor is the straight ``REG`` row.  The dense per-cell
    guide anchor chain pins a waypoint on the tiny ``OBS`` pad and fails;
    the soft corridor allows the PNS engine to detour locally inside the
    same corridor cell.
    """

    def pad(number: int, x: float, y: float, net: str, size: float = 0.5) -> str:
        return (
            f'\t\t(pad "{number}" smd rect\n'
            f"\t\t\t(at {x} {y})\n"
            f"\t\t\t(size {size} {size})\n"
            '\t\t\t(layers "F.Cu" "F.Mask" "F.Paste")\n'
            f'\t\t\t(net "{net}")\n'
            "\t\t)\n"
        )

    def footprint(ref: str, pads: list[str]) -> str:
        return (
            '\t(footprint "Test:Pad"\n'
            '\t\t(layer "F.Cu")\n'
            "\t\t(at 0 0)\n"
            f'\t\t(property "Reference" "{ref}" (at 0 0 0) '
            '(layer "F.SilkS") (effects (font (size 1 1))))\n' + "".join(pads) + "\t)\n"
        )

    text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    extra = (
        footprint("P1", [pad(1, 25, 50, "REG")])
        + footprint("P2", [pad(1, 55, 50, "REG")])
        + footprint("OBS", [pad(1, 40.5, 50.5, "OBS_NET", 0.4)])
    )
    dst = tmp_path / "soft_corridor.kicad_pcb"
    dst.write_text(text[:-1] + "\n" + extra + ")\n", encoding="utf-8")
    shutil.copy(_INTEGRATION_FIXTURE.with_suffix(".kicad_pro"), dst.with_suffix(".kicad_pro"))
    return str(dst)


def _options(**overrides) -> dict:
    options = {"track_width_mm": 0.25, "clearance_mm": 0.2}
    options.update(overrides)
    return options


def _sha256(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _mtime_ns(path: str) -> int:
    return Path(path).stat().st_mtime_ns


def _copper_nodes_for_net(data: list, net: str) -> list[str]:
    nodes: list[str] = []
    for node in data:
        if not isinstance(node, list) or not node:
            continue
        kind = str(node[0])
        if kind not in ("segment", "arc", "via"):
            continue
        net_node = routing_tools._find_sub(node, "net")
        if net_node is not None and len(net_node) >= 2 and str(net_node[1]) == net:
            nodes.append(sexpdata.dumps(node))
    return nodes


def _non_net_copper_nodes(data: list, excluded_net: str) -> list[str]:
    nodes: list[str] = []
    for node in data:
        if not isinstance(node, list) or not node:
            continue
        kind = str(node[0])
        if kind not in ("segment", "arc", "via"):
            continue
        net_node = routing_tools._find_sub(node, "net")
        net_name = str(net_node[1]) if net_node is not None and len(net_node) >= 2 else None
        if net_name != excluded_net:
            nodes.append(sexpdata.dumps(node))
    return nodes


def _segments_for_net(data: list, net: str) -> list[dict]:
    segments = []
    for node in data:
        fields = routing_tools._segment_fields(node)
        if fields is not None and fields.get("net") == net:
            segments.append(fields)
    return segments


def _vias_for_net(data: list, net: str) -> list[tuple[float, float]]:
    vias = []
    for node in data:
        if not (isinstance(node, list) and node and str(node[0]) == "via"):
            continue
        net_node = routing_tools._find_sub(node, "net")
        at_node = routing_tools._find_sub(node, "at")
        if net_node is None or at_node is None or len(at_node) < 3:
            continue
        if str(net_node[1]) != net:
            continue
        vias.append((float(at_node[1]), float(at_node[2])))
    return vias


def _pad_point(req, data: list) -> tuple[tuple[float, float], str]:
    start_layer, end_layer = _resolve_layers(data, req)
    if req.start_xy is not None:
        return tuple(req.start_xy), req.start_layer or start_layer
    return tuple(_find_pad_center(data, req.ref_a, req.pad_a, start_layer)), start_layer


def _end_point(req, data: list) -> tuple[tuple[float, float], str]:
    _start_layer, end_layer = _resolve_layers(data, req)
    if req.end_xy is not None:
        return tuple(req.end_xy), req.end_layer or end_layer
    return tuple(_find_pad_center(data, req.ref_b, req.pad_b, end_layer)), end_layer


def _soft_corridor_waypoints(req) -> list[dict]:
    """Test fake: derive a dense-but-valid waypoint chain from req.soft_corridor."""
    corridor = req.soft_corridor or {}
    regions = corridor.get("regions") or []
    if not regions:
        return []
    path = [
        {"layer": str(node["layer"]), "col": int(node["col"]), "row": int(node["row"])}
        for node in regions
    ]
    map_payload = {
        "pitch_mm": float(corridor["pitch_mm"]),
        "origin": list(corridor["origin_mm"]),
    }
    return guide_to_waypoints({"path": path}, map_payload)


def _fake_route_follow(req, data, *, waypoint_violated: bool = False, extra_vias=()):
    """Connect the requested pads by following the anchor chain anchors."""
    start_pt, start_layer = _pad_point(req, data)
    end_pt, end_layer = _end_point(req, data)
    width = req.width or 0.25
    segments: list[OutputSegment] = []
    vias: list[OutputVia] = list(extra_vias)
    via_sites: list[dict] = []
    layers_used = [start_layer]
    specs = list(req.waypoints) or _soft_corridor_waypoints(req)

    def add_segment(a, b, layer):
        if math.hypot(b[0] - a[0], b[1] - a[1]) <= 1e-12:
            return
        segments.append(
            OutputSegment(
                x1=a[0],
                y1=a[1],
                x2=b[0],
                y2=b[1],
                width=width,
                layer=layer,
                net=req.net,
            )
        )

    current = start_pt
    layer = start_layer
    for spec in specs:
        pos = (float(spec["pos"][0]), float(spec["pos"][1]))
        add_segment(current, pos, layer)
        if spec["kind"] == "via":
            to_layer = spec.get("to_layer") or (end_layer if layer != end_layer else layer)
            if to_layer != layer:
                vias.append(
                    OutputVia(
                        x=pos[0],
                        y=pos[1],
                        diameter=0.6,
                        drill=0.3,
                        layers=(layer, to_layer),
                        net=req.net,
                    )
                )
                via_sites.append({"pos": [pos[0], pos[1]], "to_layer": to_layer})
                layer = to_layer
                if layers_used[-1] != layer:
                    layers_used.append(layer)
        current = pos
    if layer != end_layer:
        vias.append(
            OutputVia(
                x=current[0],
                y=current[1],
                diameter=0.6,
                drill=0.3,
                layers=(layer, end_layer),
                net=req.net,
            )
        )
        layer = end_layer
        if layers_used[-1] != layer:
            layers_used.append(layer)
    add_segment(current, end_pt, layer)
    return RouteResult(
        segments=segments,
        vias=vias,
        start=start_pt,
        end=end_pt,
        layers_used=layers_used,
        algorithm="pns",
        waypoint_violated=waypoint_violated,
        violated_waypoints=[tuple(specs[0]["pos"])] if waypoint_violated and specs else [],
        via_sites=via_sites,
    )


def _fake_route_outside_guide(req, data):
    """Connect the pads through a spike far outside any plan guide corridor."""
    start_pt, start_layer = _pad_point(req, data)
    end_pt, _end_layer = _end_point(req, data)
    spike = (65.0, 55.0)
    width = req.width or 0.25
    segments = [
        OutputSegment(
            x1=start_pt[0],
            y1=start_pt[1],
            x2=spike[0],
            y2=spike[1],
            width=width,
            layer=start_layer,
            net=req.net,
        ),
        OutputSegment(
            x1=spike[0],
            y1=spike[1],
            x2=end_pt[0],
            y2=end_pt[1],
            width=width,
            layer=start_layer,
            net=req.net,
        ),
    ]
    return RouteResult(
        segments=segments,
        start=start_pt,
        end=end_pt,
        layers_used=[start_layer],
        algorithm="pns",
    )


def _allow_vias(monkeypatch) -> list:
    checked: list = []

    def fake_check(pcb_path, vias, *, edge_clearance_mm=None, cancel=None):
        checked.extend(vias)
        return []

    monkeypatch.setattr(routing_tools, "check_vias", fake_check)
    return checked


def _plan(board: str, **kwargs) -> dict:
    from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools

    mock = _MockMCP()
    register_pcb_routing_tools(mock)
    return asyncio.run(mock.tools["pcb_route_plan"](board, **kwargs))


def _execute(tools, plan_id: str, board: str, **kwargs) -> dict:
    return asyncio.run(tools["pcb_route_execute"](plan_id=plan_id, pcb_path=board, **kwargs))


def _preflight(tools, plan_id: str, board: str, **kwargs) -> dict:
    return asyncio.run(tools["pcb_route_preflight"](plan_id=plan_id, pcb_path=board, **kwargs))


def _replan(tools, plan_id: str, board: str, **kwargs) -> dict:
    return asyncio.run(tools["pcb_route_replan"](plan_id=plan_id, pcb_path=board, **kwargs))


def _workflow_tools() -> dict:
    from kcaa.tools.pcb_workflow_tools import register_pcb_workflow_tools

    mock = _MockMCP()
    register_pcb_workflow_tools(mock)
    return mock.tools


def test_tool_surface_is_plan_and_execute_only(tools):
    assert set(tools) == {
        "pcb_route_pad_to_pad",
        "pcb_route_points",
        "pcb_route_plan",
        "pcb_route_preflight",
        "pcb_route_replan",
        "pcb_route_execute",
        "pcb_route_diff_pair",
        "pcb_add_vias",
        "pcb_delete_tracks",
        "pcb_delete_vias",
        "pcb_tune_length",
        "pcb_tune_diff_pair_skew",
    }
    assert "pcb_route_plan" in tools
    assert "pcb_route_preflight" in tools
    assert "pcb_route_replan" in tools
    assert "pcb_route_execute" in tools


def test_plan_is_read_only_and_reports_soft_intent_and_hotspots(board_copy):
    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)
    before_files = sorted(path.name for path in Path(board_copy).parent.iterdir())
    plan = _plan(
        board_copy,
        nets=None,
        options=_options(max_iterations=1),
    )
    assert plan["success"] is True
    assert plan["plan_id"]
    assert plan["detail"] == "soft"
    assert "congestion_map" not in plan
    assert _sha256(board_copy) == before_hash
    assert _mtime_ns(board_copy) == before_mtime
    assert sorted(path.name for path in Path(board_copy).parent.iterdir()) == before_files
    assert not Path(board_copy + ".bak").exists()

    summary = plan["summary"]
    assert summary["iterations"] == 1
    assert summary["converged"] is False
    assert summary["total_overflow"] > 0.0
    assert summary["assigned"] == 2
    assert summary["unassigned"] == 0
    assert summary["all_routed"] is True
    assert summary["pitch_mm"] == 1.0
    assert summary["origin_mm"] == [20.0, 20.0]
    assert summary["layers"] == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert summary["nets"] == ["GND", "VCC"]
    assert len(summary["routing_order"]) == 2
    hotspots = summary["hotspots"]
    assert hotspots
    for hotspot in hotspots:
        assert set(hotspot) == {
            "layer",
            "region",
            "mm",
            "overflow",
            "usage",
            "capacity",
            "affected_nets",
            "pads",
            "nearby_refs",
        }
        assert isinstance(hotspot["layer"], str)
        assert len(hotspot["mm"]) == 2
        assert hotspot["overflow"] > 0.0
        assert hotspot["capacity"] > 0.0
        assert all(isinstance(value, int) for value in hotspot["region"]["a"])
        assert isinstance(hotspot["affected_nets"], list)
        assert isinstance(hotspot["pads"], list)
        assert isinstance(hotspot["nearby_refs"], list)
        if hotspot["pads"]:
            pad = hotspot["pads"][0]
            assert set(pad) == {"ref", "pad", "net", "mm", "layers"}

    net_intents = {entry["net"]: entry for entry in plan["nets"]}
    assert set(net_intents) == {"GND", "VCC"}
    assert net_intents["GND"]["allowed_layers"] == ["F.Cu", "In1.Cu"]
    assert net_intents["VCC"]["allowed_layers"] == ["F.Cu"]
    for intent in net_intents.values():
        assert intent["via_preference"] == "minimize"
        assert intent["subnets"]
        assert intent["topology"]["edges"]
        assert isinstance(intent["topology"]["steiner_points"], list)
        assert intent["corridors"]
        assert intent["priority"] in (1, 2)
        assert intent["difficulty"] > 0.0
        assert intent["estimated_cost"] > 0.0

    subnets = {entry["net"]: entry for entry in plan["subnets"]}
    assert set(subnets) == {"GND", "VCC"}
    for entry in subnets.values():
        for dense_key in ("anchors", "layer_sequence", "via_points", "cost"):
            assert dense_key not in entry
        assert entry["status"] == "planned"
        assert entry["priority"] in (1, 2)
        assert entry["difficulty"] > 0.0
        assert entry["estimated_cost"] > 0.0
        assert entry["via_preference"] == "minimize"
        assert entry["steiner_branch"] is False
        corridor = entry["corridor"]
        assert corridor["pitch_mm"] == 1.0
        assert corridor["origin_mm"] == [20.0, 20.0]
        assert corridor["soft_margin_mm"] == 1.0
        assert corridor["regions"]
        for region in corridor["regions"]:
            assert set(region) == {"layer", "col", "row"}
            assert isinstance(region["layer"], str)
            assert isinstance(region["col"], int)
            assert isinstance(region["row"], int)
    gnd = subnets["GND"]
    assert gnd["subnet_id"].startswith("GND:")
    assert gnd["from"]["ref"] == "D1"
    assert gnd["to"]["ref"] == "R1"
    assert gnd["preferred_layers"] == ["In1.Cu", "F.Cu"]
    assert gnd["via_budget"] == 1
    assert gnd["allowed_layers"] == ["F.Cu", "In1.Cu"]
    vcc = subnets["VCC"]
    assert vcc["preferred_layers"] == ["F.Cu"]
    assert vcc["via_budget"] == 0
    assert vcc["allowed_layers"] == ["F.Cu"]
    priority_order = sorted(subnets.values(), key=lambda entry: entry["priority"])
    assert summary["routing_order"] == [entry["subnet_id"] for entry in priority_order]

    # Opt-in legacy detail keeps the dense guide/backward inspection surface.
    detailed = _plan(
        board_copy,
        nets=None,
        options=_options(max_iterations=1),
        include_detailed_guide=True,
    )
    assert detailed["detail"] == "full"
    detailed_subnets = {entry["net"]: entry for entry in detailed["subnets"]}
    gnd_d = detailed_subnets["GND"]
    assert gnd_d["cost"] > 0.0
    assert gnd_d["layer_sequence"] == ["In1.Cu", "F.Cu"]
    assert gnd_d["via_points"]
    via_point = gnd_d["via_points"][0]
    assert via_point["from_layer"] == "In1.Cu"
    assert via_point["to_layer"] == "F.Cu"
    col, row = via_point["region"]
    assert via_point["pos"] == [
        pytest.approx(20.0 + (col + 0.5) * 1.0),
        pytest.approx(20.0 + (row + 0.5) * 1.0),
    ]
    assert gnd_d["anchors"]
    kinds = {anchor["kind"] for anchor in gnd_d["anchors"]}
    assert {"waypoint", "via"} <= kinds
    for anchor in gnd_d["anchors"]:
        assert len(anchor["pos"]) == 2
        if anchor["kind"] == "waypoint":
            assert anchor["layer"] in ("F.Cu", "In1.Cu")
        else:
            assert anchor["from_layer"] == "In1.Cu"
            assert anchor["to_layer"] == "F.Cu"
    via_anchor = next(anchor for anchor in gnd_d["anchors"] if anchor["kind"] == "via")
    assert via_anchor["pos"] == via_point["pos"]
    vcc_d = detailed_subnets["VCC"]
    assert vcc_d["layer_sequence"] == ["F.Cu"]
    assert vcc_d["via_points"] == []
    assert vcc_d["anchors"]

    with_map = _plan(
        board_copy,
        nets=["VCC"],
        options=_options(max_iterations=1),
        include_congestion_map=True,
    )
    assert "congestion_map" in with_map
    assert set(with_map["congestion_map"]["layers"]) == {"F.Cu", "In1.Cu", "In2.Cu", "B.Cu"}


def test_plan_reports_missing_and_malformed_board(tools, tmp_path):
    missing = str(tmp_path / "missing.kicad_pcb")
    missing_result = asyncio.run(tools["pcb_route_plan"](missing, options=_options()))
    assert "error" in missing_result
    assert "plan_id" not in missing_result
    assert "Cannot read PCB" in missing_result["error"]

    malformed = tmp_path / "malformed.kicad_pcb"
    malformed.write_text("(kicad_pcb (version", encoding="utf-8")
    malformed_result = asyncio.run(tools["pcb_route_plan"](str(malformed), options=_options()))
    assert "error" in malformed_result
    assert "plan_id" not in malformed_result
    assert "Cannot read PCB" in malformed_result["error"]


def test_plan_is_independent_of_net_input_order(board_copy):
    first = _plan(
        board_copy,
        nets=["VCC", "GND"],
        options=_options(max_iterations=1),
    )
    second = _plan(
        board_copy,
        nets=["GND", "VCC"],
        options=_options(max_iterations=1),
    )
    assert first["plan_id"] != second["plan_id"]
    for key in ("detail", "summary", "nets", "subnets", "unrouted"):
        assert first[key] == second[key]


def test_soft_plan_is_deterministic_and_read_only(board_copy):
    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)
    before_files = sorted(path.name for path in Path(board_copy).parent.iterdir())
    first = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    second = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))

    def normalized(payload: dict) -> str:
        return json.dumps({k: v for k, v in payload.items() if k != "plan_id"}, sort_keys=True)

    assert normalized(first) == normalized(second)
    assert _sha256(board_copy) == before_hash
    assert _mtime_ns(board_copy) == before_mtime
    assert sorted(path.name for path in Path(board_copy).parent.iterdir()) == before_files
    assert not Path(board_copy + ".bak").exists()

    detailed_first = _plan(
        board_copy,
        nets=["GND", "VCC"],
        options=_options(max_iterations=1),
        include_detailed_guide=True,
    )
    detailed_second = _plan(
        board_copy,
        nets=["GND", "VCC"],
        options=_options(max_iterations=1),
        include_detailed_guide=True,
    )
    assert normalized(detailed_first) == normalized(detailed_second)
    assert _sha256(board_copy) == before_hash


def test_soft_corridor_executes_where_dense_anchor_guide_fails(tools, tmp_path):
    board = _soft_corridor_regression_board(tmp_path)
    options = _options(max_iterations=1)
    plan = _plan(board, nets=["REG"], options=options)
    assert plan["success"] is True
    assert len(plan["subnets"]) == 1
    entry = plan["subnets"][0]
    assert entry["preferred_layers"] == ["F.Cu"]
    assert entry["allowed_layers"] == ["F.Cu"]
    assert entry["via_budget"] == 0
    assert {"layer": "F.Cu", "col": 20, "row": 30} in entry["corridor"]["regions"]
    assert "anchors" not in entry
    assert "layer_sequence" not in entry
    assert "via_points" not in entry

    detailed = _plan(board, nets=["REG"], options=options, include_detailed_guide=True)
    dense_anchors = detailed["subnets"][0]["anchors"]
    assert dense_anchors

    before = Path(board).read_bytes()
    dense_result = _execute(
        tools,
        detailed["plan_id"],
        board,
        overrides={entry["subnet_id"]: {"waypoints": dense_anchors}},
    )
    assert dense_result["success"] is False
    assert dense_result["written"] is False
    assert dense_result["results"][0]["status"] in {
        "waypoint-violation",
        "route-failure",
        "corridor-violation",
    }
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()

    soft_result = _execute(tools, plan["plan_id"], board)
    assert soft_result["success"] is True
    assert soft_result["written"] is True
    assert soft_result["failed_subnets"] == []
    record = soft_result["results"][0]
    assert record["status"] == "written"
    assert record["layers_used"] == ["F.Cu"]
    assert record["vias"] == []
    assert record["segments"]
    assert set(record["layers_used"]) <= set(entry["allowed_layers"])
    corridor = entry["corridor"]
    pitch = corridor["pitch_mm"]
    ox, oy = corridor["origin_mm"]
    cols = [int(region["col"]) for region in corridor["regions"]]
    rows = [int(region["row"]) for region in corridor["regions"]]
    margin = corridor["soft_margin_mm"]
    min_x = ox + min(cols) * pitch - margin - 1e-6
    max_x = ox + (max(cols) + 1) * pitch + margin + 1e-6
    min_y = oy + min(rows) * pitch - margin - 1e-6
    max_y = oy + (max(rows) + 1) * pitch + margin + 1e-6
    # The OBS pad is 0.4 mm square at (40.5, 50.5); with 0.25 mm track and
    # 0.2 mm clearance the routed centreline must stay outside the pad's
    # clearance box.  A straight corridor-centre line at y=50.5 intersects it.
    obstacle_clearance_box = box(
        40.5 - 0.2 - 0.125 - 0.2,
        50.5 - 0.2 - 0.125 - 0.2,
        40.5 + 0.2 + 0.125 + 0.2,
        50.5 + 0.2 + 0.125 + 0.2,
    )
    for segment in record["segments"]:
        centerline = LineString(
            [
                (float(segment["x1"]), float(segment["y1"])),
                (float(segment["x2"]), float(segment["y2"])),
            ]
        )
        assert not centerline.intersects(obstacle_clearance_box), (
            "PNS must detour locally around OBS instead of crossing its clearance box"
        )
        for x, y in (
            (segment["x1"], segment["y1"]),
            (segment["x2"], segment["y2"]),
        ):
            assert min_x <= x <= max_x
            assert min_y <= y <= max_y
    after = load_pcb(board)
    assert _segments_for_net(after, "REG")
    assert routing_tools.points_connected(
        board,
        "REG",
        tuple(record["start"]),
        tuple(record["end"]),
        start_layer="F.Cu",
        end_layer="F.Cu",
    )


def test_plan_reports_unrouted_reason_and_steiner_branch_points(tmp_path):
    sealed_board = str(_write_oversubscribed(tmp_path, wide_gap=True))
    plan = _plan(
        sealed_board,
        nets=["SEALED"],
        options=_options(max_iterations=1),
    )
    assert plan["success"] is True
    assert plan["subnets"] == []
    assert len(plan["unrouted"]) == 1
    entry = plan["unrouted"][0]
    assert entry["net"] == "SEALED"
    assert entry["status"] == "unrouted"
    assert entry["reason"]
    assert entry["reason_code"] == "pad_isolated"
    assert "isolated" in entry["reason"]
    assert "anchors" not in entry
    assert "layer_sequence" not in entry
    assert "via_points" not in entry
    assert entry["corridor"]["regions"] == []
    assert entry["allowed_layers"] == []
    assert entry["preferred_layers"] == []
    assert entry["via_budget"] == 0
    assert entry["pads"]
    assert entry["nearby_refs"]
    assert "suggested_action" in entry and entry["suggested_action"]
    assert isinstance(entry["hotspots"], list)
    assert plan["nets"][0]["status"] == "unrouted"
    assert plan["nets"][0]["unrouted"][0]["subnet_id"] == entry["subnet_id"]
    assert plan["summary"]["assigned"] == 0
    assert plan["summary"]["unassigned"] == 1
    assert plan["summary"]["all_routed"] is False
    assert "congestion_map" not in plan
    detailed_unrouted = _plan(
        sealed_board,
        nets=["SEALED"],
        options=_options(max_iterations=1),
        include_detailed_guide=True,
    )["unrouted"][0]
    assert detailed_unrouted["anchors"] == []
    assert detailed_unrouted["layer_sequence"] == []
    assert detailed_unrouted["via_points"] == []
    assert detailed_unrouted["cost"] is None

    steiner_board = str(_write_steiner_board(tmp_path))
    steiner_plan = _plan(
        steiner_board,
        nets=["ST"],
        options=_options(max_iterations=1),
    )
    assert steiner_plan["success"] is True
    assert len(steiner_plan["subnets"]) == 3
    branch_entries = [
        entry
        for entry in steiner_plan["subnets"]
        if entry["from"].get("ref") == "#steiner" or entry["to"].get("ref") == "#steiner"
    ]
    assert len(branch_entries) == 3
    for entry in branch_entries:
        branch = entry["from"] if entry["from"].get("ref") == "#steiner" else entry["to"]
        assert branch["xy"] == [40.0, 45.0]
        assert entry["steiner_branch"] is True
        assert entry["corridor"]["regions"]
        assert "anchors" not in entry
    st_net = steiner_plan["nets"][0]
    assert st_net["topology"]["steiner_points"] == [[40.0, 45.0]]
    detailed_steiner = _plan(
        steiner_board,
        nets=["ST"],
        options=_options(max_iterations=1),
        include_detailed_guide=True,
    )
    for entry in detailed_steiner["subnets"]:
        assert entry["anchors"]
        assert entry["layer_sequence"]


def test_guide_anchor_report_converts_coordinates_and_matches_guide_to_waypoints():
    map_payload = {
        "pitch_mm": 1.0,
        "origin": [10.0, 20.0],
        "layers": {"F.Cu": {}, "B.Cu": {}},
    }
    entry = {
        "net": "N",
        "path": [
            {"layer": "F.Cu", "col": 0, "row": 0},
            {"layer": "F.Cu", "col": 1, "row": 0},
            {"layer": "B.Cu", "col": 1, "row": 0},
            {"layer": "B.Cu", "col": 2, "row": 0},
        ],
        "vias": [{"col": 1, "row": 0, "from_layer": "F.Cu", "to_layer": "B.Cu"}],
    }
    anchors, layer_sequence, via_points = routing_tools._guide_anchor_report(entry, map_payload)
    assert layer_sequence == ["F.Cu", "B.Cu"]
    assert via_points == [
        {
            "pos": [11.5, 20.5],
            "region": [1, 0],
            "from_layer": "F.Cu",
            "to_layer": "B.Cu",
        }
    ]
    assert anchors == [
        {
            "kind": "via",
            "pos": [11.5, 20.5],
            "from_layer": "F.Cu",
            "to_layer": "B.Cu",
            "tol_mm": 0.25,
        }
    ]
    translated = guide_to_waypoints(entry, map_payload)
    assert [(item["kind"], item["pos"], item.get("to_layer")) for item in translated] == [
        ("via", [11.5, 20.5], "B.Cu")
    ]

    assignment = {
        "overflow_edges": [
            {
                "layer": "B.Cu",
                "a": [2, 0],
                "b": [3, 0],
                "usage": 2.0,
                "capacity": 1.0,
                "overflow": 1.0,
            },
            {
                "layer": "F.Cu",
                "a": [0, 0],
                "b": [1, 0],
                "usage": 3.0,
                "capacity": 1.0,
                "overflow": 2.0,
            },
        ]
    }
    hotspots = routing_tools._hotspot_report(assignment, map_payload, 2)
    assert [hotspot["layer"] for hotspot in hotspots] == ["F.Cu", "B.Cu"]
    assert hotspots[0]["region"] == {"a": [0, 0], "b": [1, 0]}
    assert hotspots[0]["mm"] == [11.0, 20.5]
    assert hotspots[0]["overflow"] == 2.0
    assert hotspots[0]["capacity"] == 1.0


def test_per_net_and_unrouted_hotspots_not_truncated_by_summary_limit():
    map_payload = {
        "pitch_mm": 1.0,
        "origin": [10.0, 20.0],
        "layers": ["F.Cu", "B.Cu"],
    }
    assignment = {
        "overflow_edges": [
            {
                "layer": "F.Cu",
                "a": [0, 5],
                "b": [1, 5],
                "usage": 5.0,
                "capacity": 1.0,
                "overflow": 4.0,
            },
            {
                "layer": "B.Cu",
                "a": [2, 0],
                "b": [3, 0],
                "usage": 2.0,
                "capacity": 1.0,
                "overflow": 1.0,
            },
        ],
        "subnets": [
            {
                "net": "N",
                "from": {"ref": "P1", "pad": "1"},
                "to": {"ref": "P2", "pad": "1"},
                "path": [
                    {"layer": "B.Cu", "col": 2, "row": 0},
                    {"layer": "B.Cu", "col": 3, "row": 0},
                ],
                "vias": [],
                "cost": 2.0,
            }
        ],
        "unrouted": [
            {
                "net": "SEALED",
                "from": {"ref": "U1", "pad": "1", "xy": [13.0, 20.5]},
                "to": {"ref": "U2", "pad": "1", "xy": [13.0, 29.5]},
                "reason": "no path found",
            }
        ],
    }
    summary, net_intents, subnets, unrouted, _entries = routing_tools._build_plan_report(
        assignment, map_payload, 1
    )
    assert len(summary["hotspots"]) == 1
    assert summary["hotspots"][0]["layer"] == "F.Cu"
    assert [hotspot["layer"] for hotspot in net_intents[0]["hotspots"]] == ["B.Cu"]
    assert [hotspot["region"] for hotspot in net_intents[0]["hotspots"]] == [
        {"a": [2, 0], "b": [3, 0]}
    ]
    assert subnets[0]["allowed_layers"] == ["B.Cu"]
    assert [hotspot["layer"] for hotspot in unrouted[0]["hotspots"]] == ["B.Cu"]


def test_execute_subset_writes_only_selected_net(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    before_bytes = Path(board_copy).read_bytes()
    before_data = load_pcb(board_copy)
    before_other_copper = _non_net_copper_nodes(before_data, "VCC")
    before_vcc = _segments_for_net(before_data, "VCC")
    requests: list = []

    def fake_route(req, data=None, *, cancel=None):
        requests.append(req)
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    result = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"nets": ["VCC"]},
    )
    assert result["success"] is True
    assert result["written"] is True
    assert result["plan_id"] == plan["plan_id"]
    assert result["written_subnets"] == ["VCC:C1.1->R1.1"]
    assert result["failed_subnets"] == []
    assert len(result["results"]) == 1
    record = result["results"][0]
    assert record["status"] == "written"
    assert record["net"] == "VCC"
    assert record["segments"]
    assert record["vias"] == []
    assert record["layers_used"] == ["F.Cu"]
    assert record["backup_path"] == board_copy + ".bak"
    assert Path(board_copy + ".bak").read_bytes() == before_bytes
    assert len(requests) == 1
    assert requests[0].net == "VCC"

    after_data = load_pcb(board_copy)
    assert len(_segments_for_net(after_data, "VCC")) > len(before_vcc)
    assert _non_net_copper_nodes(after_data, "VCC") == before_other_copper
    assert _segments_for_net(after_data, "GND") == _segments_for_net(before_data, "GND")
    assert _vias_for_net(after_data, "GND") == _vias_for_net(before_data, "GND")


def test_modifying_board_after_plan_makes_execute_refuse_stale(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    external_bytes = Path(board_copy).read_bytes() + b"\n"
    Path(board_copy).write_bytes(external_bytes)

    def forbidden_route(*args, **kwargs):
        raise AssertionError("stale plan must not route or write")

    monkeypatch.setattr(routing_tools, "auto_route_pair", forbidden_route)
    result = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"nets": ["VCC"]},
    )
    assert result["success"] is False
    assert result["reason"] == "stale_plan"
    assert "stale" in result["error"]
    assert result["written"] is False
    assert result["results"] == []
    assert Path(board_copy).read_bytes() == external_bytes
    assert not Path(board_copy + ".bak").exists()


def test_execute_accepts_plan_report_anchor_entries_as_override(monkeypatch, tools, board_copy):
    plan = _plan(
        board_copy,
        nets=None,
        options=_options(max_iterations=1),
        include_detailed_guide=True,
    )
    gnd_entry = next(entry for entry in plan["subnets"] if entry["net"] == "GND")
    report_anchors = gnd_entry["anchors"]
    assert any(anchor["kind"] == "via" and "from_layer" in anchor for anchor in report_anchors)
    assert any(anchor["kind"] == "waypoint" and "layer" in anchor for anchor in report_anchors)
    requests: list = []

    def fake_route(req, data=None, *, cancel=None):
        requests.append(req)
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    result = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [gnd_entry["subnet_id"]]},
        overrides={gnd_entry["subnet_id"]: {"waypoints": report_anchors}},
    )
    assert result["success"] is True
    assert result["written"] is True
    assert len(requests) == 1
    requested = requests[0].waypoints
    assert [(item["kind"], item["pos"], item.get("to_layer")) for item in requested] == [
        (anchor["kind"], anchor["pos"], anchor.get("to_layer")) for anchor in report_anchors
    ]
    assert all("layer" not in item and "from_layer" not in item for item in requested)


def test_execute_override_anchor_chain_is_followed(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    vcc_entry = next(entry for entry in plan["subnets"] if entry["net"] == "VCC")
    subnet_id = vcc_entry["subnet_id"]
    override_waypoints = [
        {"kind": "waypoint", "pos": [50.0, 29.5], "tol_mm": 0.25},
        {"kind": "via", "pos": [48.0, 29.5], "to_layer": "B.Cu", "tol_mm": 0.25},
        {"kind": "waypoint", "pos": [40.0, 29.5], "tol_mm": 0.25},
        {"kind": "via", "pos": [38.0, 29.5], "to_layer": "F.Cu", "tol_mm": 0.25},
    ]
    requests: list = []

    def fake_route(req, data=None, *, cancel=None):
        requests.append(req)
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    result = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [subnet_id]},
        overrides={
            subnet_id: {
                "waypoints": override_waypoints,
                "layer_hint": "F.Cu",
                "via_pairs": [["F.Cu", "B.Cu"]],
            }
        },
    )
    assert result["success"] is True
    assert result["written"] is True
    assert len(requests) == 1
    request = requests[0]
    assert request.net == "VCC"
    assert request.layer_hint == "F.Cu"
    assert request.via_pairs == (("F.Cu", "B.Cu"),)
    assert request.waypoints == [
        {"kind": "waypoint", "pos": [50.0, 29.5], "tol_mm": 0.25},
        {"kind": "via", "pos": [48.0, 29.5], "tol_mm": 0.25, "to_layer": "B.Cu"},
        {"kind": "waypoint", "pos": [40.0, 29.5], "tol_mm": 0.25},
        {"kind": "via", "pos": [38.0, 29.5], "tol_mm": 0.25, "to_layer": "F.Cu"},
    ]
    record = result["results"][0]
    assert record["status"] == "written"
    assert len(record["vias"]) == 2
    assert {segment["layer"] for segment in record["segments"]} == {"F.Cu", "B.Cu"}
    data = load_pcb(board_copy)
    assert _vias_for_net(data, "VCC") == [(48.0, 29.5), (38.0, 29.5)]
    segment_points = {
        (round(segment["start"][0], 6), round(segment["start"][1], 6))
        for segment in _segments_for_net(data, "VCC")
    }
    assert (50.0, 29.5) in segment_points
    assert (40.0, 29.5) in segment_points


def test_execute_without_override_uses_plan_guide_and_remaining_reentrancy(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    subnets = {entry["net"]: entry for entry in plan["subnets"]}
    requests: list = []

    def fake_route(req, data=None, *, cancel=None):
        requests.append(req)
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    first = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["VCC"]})
    assert first["success"] is True
    assert first["written"] is True
    assert len(requests) == 1
    assert requests[0].waypoints == []
    assert requests[0].soft_corridor is not None
    assert requests[0].soft_corridor["regions"] == subnets["VCC"]["corridor"]["regions"]
    assert requests[0].soft_corridor["preferred_layers"] == ["F.Cu"]
    assert requests[0].soft_corridor["via_budget"] == 0
    assert first["remaining_subnet_ids"] == [subnets["GND"]["subnet_id"]]

    after_vcc = load_pcb(board_copy)
    vcc_copper = _copper_nodes_for_net(after_vcc, "VCC")
    requests.clear()
    second = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["GND"]})
    assert second["success"] is True
    assert second["written"] is True
    assert second["written_subnets"] == [subnets["GND"]["subnet_id"]]
    assert second["remaining_subnet_ids"] == []
    assert len(requests) == 1
    assert requests[0].net == "GND"
    assert requests[0].waypoints == []
    assert requests[0].soft_corridor["regions"] == subnets["GND"]["corridor"]["regions"]
    assert requests[0].soft_corridor["preferred_layers"] == ["In1.Cu", "F.Cu"]
    assert requests[0].soft_corridor["via_budget"] == 1
    after_gnd = load_pcb(board_copy)
    assert _copper_nodes_for_net(after_gnd, "VCC") == vcc_copper
    assert _segments_for_net(after_gnd, "GND")

    requests.clear()
    before_third = Path(board_copy).read_bytes()
    third = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["VCC"]})
    assert third["success"] is True
    assert third["written"] is False
    assert third["results"][0]["status"] == "skipped"
    assert third["results"][0]["reason"] == "already_executed"
    assert requests == []
    assert Path(board_copy).read_bytes() == before_third


def test_execute_skip_override_skips_subnet(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    requests: list = []

    def fake_route(req, data=None, *, cancel=None):
        requests.append(req)
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    before = Path(board_copy).read_bytes()
    result = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"nets": ["VCC"]},
        overrides={
            next(entry["subnet_id"] for entry in plan["subnets"] if entry["net"] == "VCC"): {
                "skip": True
            }
        },
    )
    assert result["success"] is True
    assert result["written"] is False
    assert result["results"][0]["status"] == "skipped"
    assert result["results"][0]["reason"] == "skipped_by_override"
    assert requests == []
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_execute_waypoint_violation_returns_evidence_and_writes_no_copper(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    subnet_id = next(entry["subnet_id"] for entry in plan["subnets"] if entry["net"] == "VCC")
    calls: list = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req)
        result = _fake_route_follow(req, data, waypoint_violated=True)
        result.violated_waypoints = [(45.0, 29.5)]
        return result

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    before = Path(board_copy).read_bytes()
    result = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"nets": ["VCC"]},
        overrides={
            subnet_id: {"waypoints": [{"kind": "waypoint", "pos": [45.0, 29.5], "tol_mm": 0.25}]}
        },
    )
    assert result["success"] is False
    assert result["written"] is False
    assert len(calls) == 1, "no internal automatic retry is allowed"
    record = result["results"][0]
    assert record["status"] == "waypoint-violation"
    assert record["failure_category"] == "waypoint_violation"
    assert record["failure_group"] == "corridor_exhausted"
    assert record["suggested_action"]
    assert set(record["failure_context"]) == {"nets", "pads", "refs", "hotspots"}
    assert record["violated_waypoints"] == [[45.0, 29.5]]
    assert record["route"]["segments"]
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_execute_soft_corridor_layer_not_allowed_is_actionable(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=["VCC"], options=_options(max_iterations=1))
    entry = plan["subnets"][0]
    assert entry["allowed_layers"] == ["F.Cu"]
    calls: list = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req)
        result = _fake_route_follow(req, data)
        assert result.segments
        result.segments[0].layer = "B.Cu"
        result.layers_used = ["B.Cu"]
        return result

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    before = Path(board_copy).read_bytes()
    result = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["VCC"]})
    assert result["success"] is False
    assert result["written"] is False
    assert len(calls) == 1, "no internal automatic retry is allowed"
    record = result["results"][0]
    assert record["status"] == "corridor-violation"
    assert record["failure_category"] == "layer_not_allowed"
    assert record["failure_group"] == "layer_via_restriction"
    assert record["disallowed_layers"] == ["B.Cu"]
    assert record["allowed_layers"] == ["F.Cu"]
    assert record["suggested_action"]
    assert record["route"]["segments"]
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_execute_corridor_violation_returns_outside_point_and_writes_no_copper(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    calls: list = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req)
        return _fake_route_outside_guide(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    before = Path(board_copy).read_bytes()
    result = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["VCC"]})
    assert result["success"] is False
    assert result["written"] is False
    assert len(calls) == 1, "no internal automatic retry is allowed"
    record = result["results"][0]
    assert record["status"] == "corridor-violation"
    assert record["failure_category"] == "outside_corridor"
    assert record["failure_group"] == "corridor_exhausted"
    assert record["suggested_action"]
    assert record["failure_context"]["pads"]
    assert len(record["outside_point"]) == 2
    assert record["route"]["segments"]
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_execute_route_failure_returns_structured_evidence_without_retry(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    calls: list = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req)
        raise RouteFailure(
            "PNS leg 2/3 on F.Cu is too deep",
            last_path=[(50.0, 29.5), (52.0, 30.5)],
        )

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    before = Path(board_copy).read_bytes()
    result = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["VCC"]})
    assert result["success"] is False
    assert result["written"] is False
    assert len(calls) == 1, "no internal automatic retry is allowed"
    record = result["results"][0]
    assert record["status"] == "route-failure"
    assert record["failure_category"] == "route_failure"
    assert record["failure_group"] == "route_failure"
    assert record["suggested_action"]
    assert record["failure_context"]["refs"]
    assert "too deep" in record["reason"]
    assert record["route"]["failed_path"] == [[50.0, 29.5], [52.0, 30.5]]
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_execute_soft_corridor_via_site_failure_is_actionable(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=["GND"], options=_options(max_iterations=1))
    calls: list = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req)
        raise RouteFailure(
            "no DRC-clean via spot near requested (40.500, 30.500) within "
            "tolerance 1.5mm on In1.Cu -> F.Cu; move the via anchor or raise its tol_mm"
        )

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    before = Path(board_copy).read_bytes()
    result = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["GND"]})
    assert result["success"] is False
    assert result["written"] is False
    assert len(calls) == 1, "no internal automatic retry is allowed"
    record = result["results"][0]
    assert record["status"] == "route-failure"
    assert record["failure_kind"] == "via-site failure"
    assert record["failure_category"] == "via_site_unavailable"
    assert record["failure_group"] == "layer_via_restriction"
    assert "via" in record["suggested_action"].lower()
    assert record["violated_waypoints"]
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_execute_soft_corridor_via_pairs_restriction_is_reported(tools, board_copy):
    plan = _plan(board_copy, nets=["GND"], options=_options(max_iterations=1))
    subnet_id = plan["subnets"][0]["subnet_id"]
    before = Path(board_copy).read_bytes()
    result = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [subnet_id]},
        overrides={subnet_id: {"via_pairs": [["F.Cu", "B.Cu"]]}},
    )
    assert result["success"] is False
    assert result["written"] is False
    record = result["results"][0]
    assert record["status"] == "route-failure"
    assert record["failure_kind"] == "via-transition failure"
    assert record["failure_category"] == "via_transition_not_allowed"
    assert record["failure_group"] == "layer_via_restriction"
    assert "via_pairs" in record["reason"]
    assert record["suggested_action"]
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_execute_soft_corridor_via_budget_violation_is_actionable(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=["VCC"], options=_options(max_iterations=1))
    calls: list = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req)
        extra = [
            OutputVia(
                x=50.0,
                y=29.5,
                diameter=0.6,
                drill=0.3,
                layers=("F.Cu", "B.Cu"),
                net=req.net,
            )
        ]
        return _fake_route_follow(req, data, extra_vias=extra)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    before = Path(board_copy).read_bytes()
    result = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["VCC"]})
    assert result["success"] is False
    assert result["written"] is False
    assert len(calls) == 1, "no internal automatic retry is allowed"
    record = result["results"][0]
    assert record["status"] == "corridor-violation"
    assert record["failure_category"] == "via_budget_exceeded"
    assert record["failure_group"] == "layer_via_restriction"
    assert record["via_count"] == 1
    assert record["via_budget"] == 0
    assert record["suggested_action"]
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_execute_via_violation_writes_nothing(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    vcc_id = next(entry["subnet_id"] for entry in plan["subnets"] if entry["net"] == "VCC")
    calls: list = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req)
        extra = [
            OutputVia(
                x=50.0,
                y=29.5,
                diameter=0.6,
                drill=0.3,
                layers=("F.Cu", "B.Cu"),
                net=req.net,
            )
        ]
        return _fake_route_follow(req, data, extra_vias=extra)

    def rejecting_check(pcb_path, vias, *, edge_clearance_mm=None, cancel=None):
        return [Violation(0, "via", "blocked by test", {})]

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    monkeypatch.setattr(routing_tools, "check_vias", rejecting_check)
    before = Path(board_copy).read_bytes()
    result = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"nets": ["VCC"]},
        overrides={vcc_id: {"waypoints": []}},
    )
    assert result["success"] is False
    assert result["written"] is False
    assert len(calls) == 1
    record = result["results"][0]
    assert record["status"] == "via-violation"
    assert record["failure_category"] == "via_violation"
    assert record["failure_group"] == "layer_via_restriction"
    assert record["suggested_action"]
    assert record["failure_context"]["nets"]
    assert record["via_violations"]
    assert record["route"]["vias"]
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_execute_postcheck_failure_restores_board_and_backup(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    before_bytes = Path(board_copy).read_bytes()
    sentinel_bak = b"pre-existing-bak-sentinel"
    Path(board_copy + ".bak").write_bytes(sentinel_bak)

    def fake_route(req, data=None, *, cancel=None):
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    monkeypatch.setattr(routing_tools, "points_connected", lambda *args, **kwargs: False)
    _allow_vias(monkeypatch)
    result = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["VCC"]})
    assert result["success"] is False
    assert result["written"] is False
    assert result["results"][0]["status"] == "postcheck-failed"
    assert "connectivity" in result["results"][0]["reason"]
    assert result["results"][0]["failure_category"] == "postcheck_failed"
    assert result["results"][0]["failure_group"] is None
    assert "restore_pcb_checkpoint" in result["results"][0]["suggested_action"]
    assert "obstacle" not in result["results"][0]["suggested_action"].lower()
    assert Path(board_copy).read_bytes() == before_bytes
    assert Path(board_copy + ".bak").read_bytes() == sentinel_bak

    Path(board_copy + ".bak").unlink(missing_ok=True)
    result2 = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["VCC"]})
    assert result2["results"][0]["status"] == "postcheck-failed"
    assert Path(board_copy).read_bytes() == before_bytes
    assert not Path(board_copy + ".bak").exists()


def test_execute_postcheck_restore_failure_reports_partial_write(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    vcc_id = next(entry["subnet_id"] for entry in plan["subnets"] if entry["net"] == "VCC")
    before_bytes = Path(board_copy).read_bytes()

    def fake_route(req, data=None, *, cancel=None):
        return _fake_route_follow(req, data)

    def failing_restore(path, payload):
        raise OSError("simulated disk full during restore")

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    monkeypatch.setattr(routing_tools, "points_connected", lambda *args, **kwargs: False)
    monkeypatch.setattr(routing_tools, "_atomic_write_bytes", failing_restore)
    _allow_vias(monkeypatch)
    result = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["VCC"]})
    assert result["success"] is False
    assert result["written"] is True
    assert result["written_subnets"] == []
    assert result["failed_subnets"] == [vcc_id]
    assert result["backup_path"] == board_copy + ".bak"
    record = result["results"][0]
    assert record["status"] == "postcheck-failed"
    assert record["subnet_id"] == vcc_id
    assert record["restored"] is False
    assert record["partial_write"] is True
    assert "board could not be restored" in record["reason"]
    assert "simulated disk full during restore" in record["reason"]
    assert record["warning"] and board_copy + ".bak" in record["warning"]
    assert record["backup_path"] == board_copy + ".bak"
    after_bytes = Path(board_copy).read_bytes()
    assert after_bytes != before_bytes
    assert Path(board_copy + ".bak").read_bytes() == before_bytes


def test_execute_cancellation_rolls_back_board_and_restores_bak(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    subnets = sorted(plan["subnets"], key=lambda entry: entry["net"])
    assert [entry["net"] for entry in subnets] == ["GND", "VCC"]
    before_bytes = Path(board_copy).read_bytes()
    sentinel_bak = b"pre-existing-bak-sentinel"
    Path(board_copy + ".bak").write_bytes(sentinel_bak)
    calls: list = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req)
        if len(calls) == 1:
            return _fake_route_follow(req, data)
        cancel.cancel()
        raise RouteCancelled("cancel requested by test")

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    result = _execute(tools, plan["plan_id"], board_copy, selector=None)
    assert result["success"] is False
    assert result["cancelled"] is True
    assert result["written"] is False
    assert result["error"] == "route execution cancelled"
    statuses = {record["subnet_id"]: record["status"] for record in result["results"]}
    assert statuses[subnets[0]["subnet_id"]] == "rolled-back"
    assert statuses[subnets[1]["subnet_id"]] == "not-attempted"
    rolled_back = next(
        record for record in result["results"] if record["subnet_id"] == subnets[0]["subnet_id"]
    )
    assert rolled_back["failure_category"] == "cancelled"
    assert rolled_back["failure_group"] is None
    assert "cancellation" in rolled_back["suggested_action"].lower()
    assert result["checkpoint_id"]
    assert result["checkpoint_sha256"] == hashlib.sha256(before_bytes).hexdigest()
    assert result["board_sha256_before"] == hashlib.sha256(before_bytes).hexdigest()
    assert result["board_sha256_after"] == hashlib.sha256(before_bytes).hexdigest()
    assert result["checkpoint_id"] in result["restore_guidance"]
    assert "restore_pcb_checkpoint" in result["restore_guidance"]
    assert result["written_ids"] == []
    assert set(result["remaining_ids"]) == {entry["subnet_id"] for entry in subnets}
    assert Path(board_copy).read_bytes() == before_bytes
    assert Path(board_copy + ".bak").read_bytes() == sentinel_bak

    Path(board_copy + ".bak").unlink()
    calls.clear()
    result2 = _execute(tools, plan["plan_id"], board_copy, selector=None)
    assert result2["cancelled"] is True
    assert Path(board_copy).read_bytes() == before_bytes
    assert not Path(board_copy + ".bak").exists()


def test_execute_external_conflict_mid_call_preserves_external_save(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    subnets = sorted(plan["subnets"], key=lambda entry: entry["net"])
    before_hash = _sha256(board_copy)
    external: list[bytes] = []
    calls: list = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req)
        if len(calls) == 2:
            external.append(Path(board_copy).read_bytes() + b"\n")
            Path(board_copy).write_bytes(external[0])
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    result = _execute(tools, plan["plan_id"], board_copy, selector=None)
    assert result["success"] is False
    assert result["reason"] == "external_conflict"
    assert result["written"] is True
    assert "board changed externally" in result["error"]
    assert external and Path(board_copy).read_bytes() == external[0]
    assert Path(board_copy + ".bak").exists()
    statuses = {record["subnet_id"]: record["status"] for record in result["results"]}
    assert statuses[subnets[0]["subnet_id"]] == "written"
    assert statuses[subnets[1]["subnet_id"]] == "external-conflict"
    conflict_record = next(
        record for record in result["results"] if record["subnet_id"] == subnets[1]["subnet_id"]
    )
    assert conflict_record["failure_category"] == "external_conflict"
    assert conflict_record["failure_group"] is None
    assert "external board change" in conflict_record["suggested_action"].lower()
    assert result["checkpoint_id"]
    assert result["checkpoint_sha256"] == before_hash
    assert result["board_sha256_before"] == before_hash
    assert result["board_sha256_after"] == hashlib.sha256(external[0]).hexdigest()
    assert result["checkpoint_id"] in result["restore_guidance"]
    assert "restore_pcb_checkpoint" in result["restore_guidance"]
    assert "review" in result["restore_guidance"].lower()
    assert "auto-restore" in result["restore_guidance"].lower()
    assert result["written_ids"] == [subnets[0]["subnet_id"]]
    assert result["failed_ids"] == result["failed_subnets"]


def test_execute_waits_for_single_writer_route_lock(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    calls: list = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req)
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    lock = route_lock_for(board_copy)
    assert lock.acquire(blocking=False)
    try:

        async def scenario():
            task = asyncio.create_task(
                tools["pcb_route_execute"](
                    plan_id=plan["plan_id"],
                    pcb_path=board_copy,
                    selector={"nets": ["VCC"]},
                )
            )
            await asyncio.sleep(0.1)
            assert not task.done(), "execute ran while the board lock was held"
            assert calls == []
            started = time.monotonic()
            lock.release()
            result = await task
            return result, time.monotonic() - started

        result, elapsed = asyncio.run(scenario())
    finally:
        if lock.locked():
            lock.release()
    assert result["success"] is True
    assert result["written"] is True
    assert len(calls) == 1
    assert elapsed >= 0.0


def test_plan_and_execute_validation_errors(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    vcc_id = next(entry["subnet_id"] for entry in plan["subnets"] if entry["net"] == "VCC")
    before = Path(board_copy).read_bytes()

    def forbidden_route(*args, **kwargs):
        raise AssertionError("invalid arguments must not route")

    monkeypatch.setattr(routing_tools, "auto_route_pair", forbidden_route)

    invalid_plan_options = asyncio.run(
        tools["pcb_route_plan"](board_copy, options=_options(bogus=1))
    )
    assert "unknown route option" in invalid_plan_options["error"]
    guide_retry = asyncio.run(
        tools["pcb_route_plan"](board_copy, options=_options(guide_retry_limit=2))
    )
    assert "guide_retry_limit" in guide_retry["error"]
    bad_hotspots = asyncio.run(
        tools["pcb_route_plan"](board_copy, max_hotspots=0, options=_options())
    )
    assert "max_hotspots" in bad_hotspots["error"]
    bad_map_flag = asyncio.run(
        tools["pcb_route_plan"](board_copy, include_congestion_map="yes", options=_options())
    )
    assert "include_congestion_map" in bad_map_flag["error"]
    bad_detail_flag = asyncio.run(
        tools["pcb_route_plan"](board_copy, include_detailed_guide="full", options=_options())
    )
    assert "include_detailed_guide" in bad_detail_flag["error"]
    unknown_net = asyncio.run(
        tools["pcb_route_plan"](board_copy, nets=["NOPE"], options=_options())
    )
    assert "NOPE" in unknown_net["error"]

    unknown_plan = _execute(tools, "no-such-plan", board_copy)
    assert unknown_plan["success"] is False
    assert unknown_plan["reason"] == "plan_not_found"
    wrong_path = _execute(
        tools, plan["plan_id"], str(Path(board_copy).with_name("other.kicad_pcb"))
    )
    assert wrong_path["reason"] == "invalid_argument"
    bad_selector_key = _execute(tools, plan["plan_id"], board_copy, selector={"bogus": []})
    assert bad_selector_key["reason"] == "invalid_argument"
    bad_selector_net = _execute(tools, plan["plan_id"], board_copy, selector={"nets": ["NOPE"]})
    assert bad_selector_net["reason"] == "invalid_argument"
    empty_selector = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"nets": ["VCC"], "subnet_ids": ["GND:D1.1->R1.2"]},
    )
    assert empty_selector["reason"] == "invalid_argument"
    bad_override_id = _execute(
        tools, plan["plan_id"], board_copy, overrides={"NOPE": {"skip": True}}
    )
    assert bad_override_id["reason"] == "invalid_argument"
    bad_override_key = _execute(
        tools, plan["plan_id"], board_copy, overrides={vcc_id: {"bogus": 1}}
    )
    assert bad_override_key["reason"] == "invalid_argument"
    bad_anchor_kind = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        overrides={vcc_id: {"waypoints": [{"kind": "pad", "pos": [1, 2]}]}},
    )
    assert bad_anchor_kind["reason"] == "invalid_argument"
    bad_anchor_pos = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        overrides={vcc_id: {"waypoints": [{"kind": "waypoint", "pos": [1]}]}},
    )
    assert bad_anchor_pos["reason"] == "invalid_argument"
    bad_anchor_tol = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        overrides={vcc_id: {"waypoints": [{"kind": "waypoint", "pos": [1, 2], "tol_mm": -1}]}},
    )
    assert bad_anchor_tol["reason"] == "invalid_argument"
    bad_anchor_key = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        overrides={vcc_id: {"waypoints": [{"kind": "waypoint", "pos": [1, 2], "bogus": 1}]}},
    )
    assert bad_anchor_key["reason"] == "invalid_argument"
    bad_via_pairs = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        overrides={vcc_id: {"via_pairs": [["F.Cu"]]}},
    )
    assert bad_via_pairs["reason"] == "invalid_argument"
    bad_layer_hint = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        overrides={vcc_id: {"layer_hint": "F.Cu"}},
    )
    assert bad_layer_hint["reason"] == "invalid_argument"
    assert "waypoints" in bad_layer_hint["error"]
    bad_skip = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        overrides={vcc_id: {"skip": "yes"}},
    )
    assert bad_skip["reason"] == "invalid_argument"
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_internal_batch_route_helper_runs_stage_ab_without_registration(tools, board_copy):
    assert "run_pcb_route_batch" not in tools
    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)
    status = asyncio.run(
        routing_tools.run_pcb_route_batch(
            board_copy,
            nets=["VCC"],
            dry_run=True,
            options=_options(max_iterations=1),
        )
    )
    assert status["state"] == "done"
    assert status["phase"] == "assign"
    assert status["net_selection"] == "explicit"
    assert status["result"]["net_selection"] == "explicit"
    assert status["subnets_total"] == 1
    assert status["subnets_done"] == 1
    assert status["per_subnet"][0]["status"] == "routed"
    assert status["result"]["congestion_map"]["pitch_mm"] == 1.0
    assert _sha256(board_copy) == before_hash
    assert _mtime_ns(board_copy) == before_mtime
    assert not Path(board_copy + ".bak").exists()


def test_internal_batch_route_helper_reports_failure(monkeypatch, board_copy):
    def fake_assign(pcb_path, *, cancel=None, **kwargs):
        raise ValueError("unknown net 'NOPE'")

    monkeypatch.setattr(routing_tools, "build_congestion_map", lambda *a, **k: {})
    monkeypatch.setattr(routing_tools, "assign_subnets", fake_assign)
    status = asyncio.run(
        routing_tools.run_pcb_route_batch(
            board_copy,
            nets=["NOPE"],
            dry_run=True,
            options=_options(),
        )
    )
    assert status["state"] == "failed"
    assert "unknown net" in status["error"]
    assert status["phase"] == "assign"


def test_internal_batch_route_helper_enables_region_conflict_negotiation(monkeypatch, board_copy):
    seen: dict = {}
    real_assign = routing_tools.assign_subnets

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real_assign(*args, **kwargs)

    monkeypatch.setattr(routing_tools, "assign_subnets", spy)
    status = asyncio.run(
        routing_tools.run_pcb_route_batch(
            board_copy,
            nets=["VCC"],
            dry_run=True,
            options=_options(max_iterations=1),
        )
    )
    assert status["state"] == "done"
    assert seen.get("avoid_region_conflicts") is True


def test_real_plan_execute_routes_all_planned_subnets_cleanly(tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=10))
    assert plan["success"] is True
    assert plan["summary"]["assigned"] == 2
    assert plan["summary"]["unassigned"] == 0
    assert plan["summary"]["all_routed"] is True
    assert len(plan["subnets"]) == 2

    result = _execute(tools, plan["plan_id"], board_copy)
    assert result["success"] is True, result
    assert result["written"] is True
    assert result["failed_subnets"] == []
    assert result["remaining_subnet_ids"] == []
    assert len(result["written_subnets"]) == 2
    assert {record["subnet_id"] for record in result["results"]} == {
        subnet["subnet_id"] for subnet in plan["subnets"]
    }
    after = load_pcb(board_copy)
    subnets_by_id = {subnet["subnet_id"]: subnet for subnet in plan["subnets"]}
    for record in result["results"]:
        assert record["status"] == "written"
        assert record["segments"]
        assert _segments_for_net(after, record["net"])
        entry = subnets_by_id[record["subnet_id"]]
        request = RouteRequest(
            pcb_path=board_copy,
            ref_a=str(entry["from"]["ref"]),
            pad_a=str(entry["from"]["pad"]),
            ref_b=str(entry["to"]["ref"]),
            pad_b=str(entry["to"]["pad"]),
            net=record["net"],
        )
        start_layer, end_layer = _resolve_layers(after, request)
        assert routing_tools.points_connected(
            board_copy,
            record["net"],
            tuple(record["start"]),
            tuple(record["end"]),
            start_layer=start_layer,
            end_layer=end_layer,
        )


def test_execute_returning_to_start_layer_validates_actual_endpoint_layer(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=["VCC"], options=_options(max_iterations=1))
    assert plan["success"] is True
    subnet_id = plan["subnets"][0]["subnet_id"]
    calls: list = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req)
        start_pt, start_layer = _pad_point(req, data)
        end_pt, end_layer = _end_point(req, data)
        assert start_layer == "F.Cu"
        assert end_layer == "F.Cu"
        first_via = (50.0, 29.5)
        second_via = (40.0, 29.5)
        width = req.width or 0.25
        segments = [
            OutputSegment(
                x1=start_pt[0],
                y1=start_pt[1],
                x2=first_via[0],
                y2=first_via[1],
                width=width,
                layer="F.Cu",
                net=req.net,
            ),
            OutputSegment(
                x1=first_via[0],
                y1=first_via[1],
                x2=second_via[0],
                y2=second_via[1],
                width=width,
                layer="B.Cu",
                net=req.net,
            ),
            OutputSegment(
                x1=second_via[0],
                y1=second_via[1],
                x2=end_pt[0],
                y2=end_pt[1],
                width=width,
                layer="F.Cu",
                net=req.net,
            ),
        ]
        vias = [
            OutputVia(
                x=first_via[0],
                y=first_via[1],
                diameter=0.6,
                drill=0.3,
                layers=("F.Cu", "B.Cu"),
                net=req.net,
            ),
            OutputVia(
                x=second_via[0],
                y=second_via[1],
                diameter=0.6,
                drill=0.3,
                layers=("F.Cu", "B.Cu"),
                net=req.net,
            ),
        ]
        return RouteResult(
            segments=segments,
            vias=vias,
            start=start_pt,
            end=end_pt,
            layers_used=["F.Cu", "B.Cu"],
            algorithm="pns",
            via_sites=[
                {"pos": [first_via[0], first_via[1]], "to_layer": "B.Cu"},
                {"pos": [second_via[0], second_via[1]], "to_layer": "F.Cu"},
            ],
        )

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    result = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [subnet_id]},
        overrides={
            subnet_id: {
                "waypoints": [],
                "layer_hint": "F.Cu",
                "via_pairs": [["F.Cu", "B.Cu"]],
            }
        },
    )
    assert result["success"] is True, result
    assert result["failed_subnets"] == []
    record = result["results"][0]
    assert record["status"] == "written"
    assert record["layers_used"] == ["F.Cu", "B.Cu"]
    assert len(calls) == 1


def test_real_plan_execute_routes_selected_subnet_and_preserves_other_copper(tools, board_copy):
    plan = _plan(board_copy, nets=None, options=_options(max_iterations=1))
    subnets = {entry["net"]: entry for entry in plan["subnets"]}
    before = load_pcb(board_copy)
    before_vcc_segments = _segments_for_net(before, "VCC")
    before_gnd_copper = _copper_nodes_for_net(before, "GND")
    before_bytes = Path(board_copy).read_bytes()
    result = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [subnets["VCC"]["subnet_id"]]},
    )
    assert result["success"] is True, result
    assert result["written"] is True
    assert result["written_subnets"] == [subnets["VCC"]["subnet_id"]]
    assert result["failed_subnets"] == []
    record = result["results"][0]
    assert record["status"] == "written"
    assert record["segments"]
    assert Path(board_copy + ".bak").read_bytes() == before_bytes
    after = load_pcb(board_copy)
    assert len(_segments_for_net(after, "VCC")) > len(before_vcc_segments)
    assert _copper_nodes_for_net(after, "GND") == before_gnd_copper


def test_internal_batch_route_helper_real_stage_c_writes_copper(tmp_path):
    board = _adjacent_board(tmp_path)
    before = load_pcb(board)
    assert _segments_for_net(before, "ADJ") == []
    status = asyncio.run(
        routing_tools.run_pcb_route_batch(
            board,
            nets=["ADJ"],
            dry_run=False,
            options=_options(max_iterations=1),
        )
    )
    assert status["state"] == "done", status
    assert status["phase"] == "refine"
    entries = [entry for entry in status["per_subnet"] if entry["net"] == "ADJ"]
    assert entries and entries[0]["status"] == "refined", entries
    assert _segments_for_net(load_pcb(board), "ADJ")
    assert Path(board + ".bak").exists()


def test_plan_tht_steiner_fixture_coverage_and_no_partial_branch(tmp_path):
    board = str(_write_tht_steiner_board(tmp_path))
    before = Path(board).read_bytes()
    plan = _plan(
        board,
        nets=["THT_A", "THT_B", "TREE", "SEALEDTREE"],
        options=_options(max_iterations=30),
    )
    assert plan["success"] is True
    # Before #544: 4/8 assigned (THT_A 0/1, THT_B 0/1, TREE 2/3,
    # SEALEDTREE 2/3).  After: 5/8 assigned, all 5 routable subnets
    # planned (THT_A 1/1, THT_B 1/1, TREE 3/3), and SEALEDTREE withheld
    # all-or-nothing 0/3.
    assert plan["summary"]["assigned"] == 5
    assert plan["summary"]["unassigned"] == 3
    assert plan["summary"]["all_routed"] is False
    by_net = {entry["net"]: entry for entry in plan["nets"]}
    assert set(by_net) == {"THT_A", "THT_B", "TREE", "SEALEDTREE"}
    assert by_net["THT_A"]["status"] == "planned"
    assert by_net["THT_B"]["status"] == "planned"
    assert by_net["TREE"]["status"] == "planned"
    assert by_net["SEALEDTREE"]["status"] == "unrouted"
    assert by_net["TREE"]["topology"]["steiner_points"] == [[25.0, 53.0]]
    assert by_net["SEALEDTREE"]["topology"]["steiner_points"] == [[55.0, 56.0]]
    assert by_net["SEALEDTREE"]["unrouted"]
    for item in by_net["SEALEDTREE"]["unrouted"]:
        assert item["reason_code"] == "steiner_branch_incomplete"
        assert "withheld" in item["reason"]
        assert "withheld" in item["suggested_action"]
    assert not any(entry["net"] == "SEALEDTREE" for entry in plan["subnets"])
    for entry in plan["unrouted"]:
        assert entry["reason_code"] == "steiner_branch_incomplete"
        assert entry["corridor"]["regions"] == []
        assert entry["allowed_layers"] == []
        assert entry["via_budget"] == 0
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()


def test_execute_withheld_steiner_branch_writes_no_dangling_copper(monkeypatch, tools, tmp_path):
    board = str(_write_tht_steiner_board(tmp_path))
    plan = _plan(board, nets=["SEALEDTREE"], options=_options(max_iterations=5))
    assert plan["subnets"] == []
    assert len(plan["unrouted"]) == 3
    assert {entry["reason_code"] for entry in plan["unrouted"]} == {"steiner_branch_incomplete"}
    before = Path(board).read_bytes()

    def forbidden_route(*args, **kwargs):
        raise AssertionError("withheld Steiner legs must not be routed")

    monkeypatch.setattr(routing_tools, "auto_route_pair", forbidden_route)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_subnets"] == []
    assert len(result["results"]) == 3
    for record in result["results"]:
        assert record["status"] == "unrouted"
        assert record["reason_code"] == "steiner_branch_incomplete"
        assert "withheld" in record["reason"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()


def test_execute_withheld_steiner_branch_override_cannot_bypass(monkeypatch, tools, tmp_path):
    board = str(_write_tht_steiner_board(tmp_path))
    plan = _plan(board, nets=["SEALEDTREE"], options=_options(max_iterations=5))
    assert plan["subnets"] == []
    assert len(plan["unrouted"]) == 3
    before = Path(board).read_bytes()
    calls = []

    def forbidden_route(*args, **kwargs):
        calls.append(1)
        raise AssertionError("withheld Steiner legs must not be routed")

    monkeypatch.setattr(routing_tools, "auto_route_pair", forbidden_route)
    overrides = {
        entry["subnet_id"]: {
            "waypoints": [{"kind": "waypoint", "pos": [55.0, 56.0], "tol_mm": 0.25}],
            "layer_hint": "F.Cu",
        }
        for entry in plan["unrouted"]
    }
    result = _execute(tools, plan["plan_id"], board, overrides=overrides)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_subnets"] == []
    assert len(result["results"]) == 3
    assert result["failed_subnets"] == [entry["subnet_id"] for entry in plan["unrouted"]]
    for record in result["results"]:
        assert record["status"] == "unrouted"
        assert record["reason_code"] == "steiner_branch_incomplete"
        assert "withheld" in record["reason"]
    assert calls == []
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()


def test_execute_tht_steiner_fixture_routes_without_zero_length_legs(monkeypatch, tools, tmp_path):
    import kcaa.router.router as router_mod

    real_engine = router_mod.route_engine
    leg_lengths: list[float] = []

    def checked_engine(start, end, *args, **kwargs):
        leg_lengths.append(math.hypot(end[0] - start[0], end[1] - start[1]))
        return real_engine(start, end, *args, **kwargs)

    monkeypatch.setattr(router_mod, "route_engine", checked_engine)

    single_dir = tmp_path / "single"
    single_dir.mkdir()
    single_board = str(_write_tht_steiner_board(single_dir))
    single_plan = _plan(single_board, nets=["THT_A"], options=_options(max_iterations=30))
    assert len(single_plan["subnets"]) == 1
    assert single_plan["unrouted"] == []
    leg_lengths.clear()
    single_result = _execute(tools, single_plan["plan_id"], single_board)
    assert single_result["success"] is True
    assert single_result["written"] is True
    assert single_result["failed_subnets"] == []
    assert len(single_result["written_subnets"]) == 1
    single_record = single_result["results"][0]
    assert single_record["status"] == "written"
    assert single_record["segments"]
    assert leg_lengths and all(length > 1e-6 for length in leg_lengths)
    assert all(
        math.hypot(segment["x2"] - segment["x1"], segment["y2"] - segment["y1"]) > 1e-6
        for segment in single_record["segments"]
    )
    assert _segments_for_net(load_pcb(single_board), "THT_A")

    combined_dir = tmp_path / "combined"
    combined_dir.mkdir()
    combined_board = str(_write_tht_steiner_board(combined_dir))
    combined_plan = _plan(
        combined_board,
        nets=["THT_A", "THT_B", "TREE"],
        options=_options(max_iterations=30),
    )
    assert combined_plan["summary"]["assigned"] == 5
    assert combined_plan["unrouted"] == []
    leg_lengths.clear()
    combined_result = _execute(tools, combined_plan["plan_id"], combined_board)
    assert combined_result["success"] is True
    assert combined_result["written"] is True
    assert combined_result["failed_subnets"] == []
    assert len(combined_result["written_subnets"]) == 5
    assert len(combined_result["results"]) == 5
    assert {record["net"] for record in combined_result["results"]} == {
        "THT_A",
        "THT_B",
        "TREE",
    }
    assert all(record["status"] == "written" for record in combined_result["results"])
    assert leg_lengths and all(length > 1e-6 for length in leg_lengths)
    for record in combined_result["results"]:
        assert record["segments"]
        assert all(
            math.hypot(segment["x2"] - segment["x1"], segment["y2"] - segment["y1"]) > 1e-6
            for segment in record["segments"]
        )
    after = load_pcb(combined_board)
    for net in ("THT_A", "THT_B", "TREE"):
        assert _segments_for_net(after, net)


def _branch_group_details(plan_id: str) -> tuple[dict, list[str]]:
    plan_obj = routing_tools._ROUTE_PLANS[plan_id]
    groups = routing_tools._plan_steiner_groups(plan_obj.entries)
    assert len(groups) == 1
    return plan_obj, groups[0]


def _assert_branch_copper_connected(board: str) -> None:
    assert len(routing_tools.copper_components(board, "BR")) == 1
    anchor = (52.0, 46.0)
    for point in (
        (48.0, 44.0),
        (50.0, 42.0),
        (50.0, 48.0),
        (50.0, 44.0),
        (50.0, 46.0),
    ):
        assert routing_tools.points_connected(
            board,
            "BR",
            point,
            anchor,
            start_layer="F.Cu",
            end_layer="F.Cu",
        )
    segments = _segments_for_net(load_pcb(board), "BR")
    assert segments
    pad_points = {(48.0, 44.0), (50.0, 42.0), (50.0, 48.0), (52.0, 46.0)}
    endpoints: list[tuple[float, float]] = []
    for segment in segments:
        for key in ("start", "end"):
            x, y = segment[key]
            endpoints.append((round(float(x), 6), round(float(y), 6)))
    for point in endpoints:
        rounded_pad = (round(point[0], 6), round(point[1], 6))
        if rounded_pad in pad_points:
            continue
        assert endpoints.count(point) >= 2, f"dangling BR segment endpoint at {point}"


def _assert_shared_root_branch_connected(board: str) -> None:
    root = (68.7, 25.0)
    assert len(routing_tools.copper_components(board, "TH1_SENSE")) == 1
    for pad_point in ((62.7, 30.0), (60.0, 25.0), (68.7, 22.0)):
        assert routing_tools.points_connected(
            board,
            "TH1_SENSE",
            root,
            pad_point,
            start_layer="F.Cu",
            end_layer="F.Cu",
        )
    segments = _segments_for_net(load_pcb(board), "TH1_SENSE")
    assert segments
    lines = [
        LineString(
            [
                (float(segment["start"][0]), float(segment["start"][1])),
                (float(segment["end"][0]), float(segment["end"][1])),
            ]
        )
        for segment in segments
    ]
    for index, first in enumerate(lines):
        for second in lines[index + 1 :]:
            assert first.intersection(second).length <= 1e-3, (
                f"duplicate/overlapping TH1_SENSE copper: {first.wkt} vs {second.wkt}"
            )
    trunk_endpoints = {(68.7, 25.0), (66.0, 25.0)}
    trunk_hits = 0
    for segment in segments:
        endpoints = {
            (
                round(float(segment["start"][0]), 6),
                round(float(segment["start"][1]), 6),
            ),
            (
                round(float(segment["end"][0]), 6),
                round(float(segment["end"][1]), 6),
            ),
        }
        if endpoints == trunk_endpoints:
            trunk_hits += 1
    assert trunk_hits == 1


def _stub_staged_leg(
    sid: str,
    *,
    segments=(),
    arcs=(),
    vias=(),
    start=(0.0, 0.0),
    end=(1.0, 0.0),
    start_layer: str = "F.Cu",
    end_layer: str = "F.Cu",
    via_sites=None,
    layers_used=None,
):
    route_result = SimpleNamespace(
        segments=list(segments),
        arcs=list(arcs),
        vias=list(vias),
    )
    if via_sites is not None:
        route_result.via_sites = via_sites
    if layers_used is not None:
        route_result.layers_used = layers_used
    return SimpleNamespace(
        sid=sid,
        route_result=route_result,
        start_xy=start,
        end_xy=end,
        start_layer=start_layer,
        end_layer=end_layer,
        layers_used=list(layers_used or ()),
    )


def _arc_xyz(start_deg: float, sweep_deg: float, radius: float = 1.0):
    def point(angle_deg: float) -> tuple[float, float]:
        angle = math.radians(angle_deg)
        return (radius * math.cos(angle), radius * math.sin(angle))

    return point(start_deg), point(start_deg + sweep_deg / 2.0), point(start_deg + sweep_deg)


def _clean_board_data_with_legs(board: str, legs) -> list:
    data = load_pcb(board)
    clean = [data[0]]
    for item in data[1:]:
        if (
            isinstance(item, list)
            and item
            and str(item[0]) in {"footprint", "segment", "arc", "via", "zone"}
        ):
            continue
        clean.append(item)
    for leg in legs:
        clean.extend(routing_tools._segment_to_sexp(seg) for seg in leg.route_result.segments)
        clean.extend(routing_tools._arc_to_sexp(arc) for arc in leg.route_result.arcs)
        clean.extend(routing_tools._via_to_sexp(via) for via in leg.route_result.vias)
    return clean


def _direct_group_clearance_error(board: str, legs) -> str | None:
    final_data = _clean_board_data_with_legs(board, legs)
    return routing_tools._steiner_group_clearance_error(board, legs, final_data, None, 0.2)


def _remove_hole_to_hole_rule(board: str) -> None:
    project_path = Path(board).with_suffix(".kicad_pro")
    project = json.loads(project_path.read_text(encoding="utf-8"))
    rules = project["board"]["design_settings"]["rules"]
    rules.pop("min_hole_to_hole", None)
    project_path.write_text(json.dumps(project, indent=2) + "\n", encoding="utf-8")


def _append_board_nodes(board: str, nodes: str) -> None:
    path = Path(board)
    text = path.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    path.write_text(text[:-1] + nodes + ")\n", encoding="utf-8")


def _append_board_segment(board: str, segment: str) -> None:
    _append_board_nodes(board, segment)


def _stage_group_against_base(
    board: str, plan_id: str
) -> tuple[dict, list[str], list[dict], list, list, list]:
    """Stage every group leg against the same base snapshot (old behavior)."""
    plan_obj = routing_tools._ROUTE_PLANS[plan_id]
    groups = routing_tools._plan_steiner_groups(plan_obj.entries)
    assert len(groups) == 1
    group_ids = groups[0]
    entries = {
        str(entry["subnet_id"]): entry for entry in plan_obj.entries if isinstance(entry, dict)
    }
    base_data = load_pcb(board)
    staged = []
    for sid in group_ids:
        staged_leg, failure = routing_tools._route_plan_entry_stage(
            plan_obj,
            entries[sid],
            None,
            base_data,
            routing_tools.CancelToken(),
        )
        assert failure is None, failure
        assert staged_leg is not None
        staged.append(staged_leg)
    combined = list(base_data)
    for leg in staged:
        routing_tools._apply_route_result_to_data(combined, leg.route_result)
    return (
        plan_obj,
        group_ids,
        [entries[sid] for sid in group_ids],
        base_data,
        staged,
        combined,
    )


def _kicad_drc_violations(board: str, tmp_path: Path) -> dict[str, list[dict]]:
    exe = shutil.which("kicad-cli")
    if exe is None:
        return {}
    report = tmp_path / "group-drc.json"
    proc = subprocess.run(
        [exe, "pcb", "drc", "--format", "json", "--all-track-errors", "-o", str(report), board],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    grouped: dict[str, list[dict]] = {}
    for violation in data.get("violations", []):
        grouped.setdefault(str(violation.get("type", "")), []).append(violation)
    return grouped


def test_execute_branch_steiner_group_is_atomic_and_connectivity_clean(
    monkeypatch, tools, tmp_path
):
    board = str(_write_branch_steiner_board(tmp_path))
    before_bytes = Path(board).read_bytes()
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    assert plan["unrouted"] == []
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    assert len(group_ids) == 5
    assert group_ids[0] == "BR:#steiner.50.0,44.0->#steiner.50.0,46.0"
    assert [entry["subnet_id"] for entry in plan_obj.entries] == group_ids

    preflight = _preflight(tools, plan["plan_id"], board)
    assert preflight["success"] is True, preflight
    assert preflight["summary"]["total"] == 5
    assert preflight["summary"]["feasible"] == 5
    assert preflight["summary"]["blocked"] == 0
    assert Path(board).read_bytes() == before_bytes
    assert not Path(board + ".bak").exists()

    # Old per-leg behavior: committing the first synthetic->synthetic leg
    # alone turns the four pad islands into five copper islands, so the
    # first-leg island check must reject an intermediate write.
    base_data = load_pcb(board)
    first_entry = plan_obj.entries[0]
    first_corridor = routing_tools._safe_soft_corridor_payload(first_entry, plan_obj.map_payload)
    first_request = routing_tools._execute_route_request(
        plan_obj, first_entry, None, [], soft_corridor=first_corridor
    )
    first_route = routing_tools.auto_route_pair(first_request, data=base_data)
    first_only_data = list(base_data)
    for segment in first_route.segments:
        first_only_data.append(routing_tools._segment_to_sexp(segment))
    for arc in first_route.arcs:
        first_only_data.append(routing_tools._arc_to_sexp(arc))
    for via in first_route.vias:
        first_only_data.append(routing_tools._via_to_sexp(via))
    routing_tools._apply_shoved_tracks(first_only_data, first_route.moved_pairs)
    first_islands_before = routing_tools.copper_components(board, "BR", data=base_data)
    first_islands_after = routing_tools.copper_components(board, "BR", data=first_only_data)
    first_leg_error = routing_tools._connectivity_error(
        first_islands_before, first_islands_after, "BR"
    )
    assert first_leg_error is not None
    assert "has 5 copper islands, was 4" in first_leg_error

    save_calls: list[str] = []
    real_save = routing_tools.save_pcb

    def counted_save(path, data, *args, **kwargs):
        save_calls.append(str(path))
        return real_save(path, data, *args, **kwargs)

    monkeypatch.setattr(routing_tools, "save_pcb", counted_save)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is True, result
    assert result["written"] is True
    assert result["written_ids"] == result["written_subnets"] == group_ids
    assert result["failed_ids"] == result["failed_subnets"] == []
    assert result["skipped_ids"] == result["skipped_subnets"] == []
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    assert all(record["status"] == "written" for record in result["results"])
    assert all(record["segments"] for record in result["results"])
    assert {record["backup_path"] for record in result["results"]} == {board + ".bak"}
    assert save_calls == [board]
    assert plan_obj.executed == set(group_ids)
    assert result["remaining_ids"] == result["remaining_subnet_ids"] == []
    assert result["executed_subnet_ids"] == sorted(group_ids)
    assert result["checkpoint_id"]
    assert result["board_sha256_before"] == hashlib.sha256(before_bytes).hexdigest()
    assert result["board_sha256_after"] == _sha256(board)
    assert result["checkpoint_sha256"] == result["board_sha256_before"]
    checkpoint_files = list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert len(checkpoint_files) == 1
    _assert_branch_copper_connected(board)


def test_execute_steiner_group_partial_selection_writes_nothing(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()

    calls: list = []

    def forbidden_route(*args, **kwargs):
        calls.append(1)
        raise AssertionError("partial Steiner group must not be routed")

    monkeypatch.setattr(routing_tools, "auto_route_pair", forbidden_route)
    result = _execute(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": [group_ids[0]]},
    )
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == [group_ids[0]]
    assert result["skipped_ids"] == result["skipped_subnets"] == []
    assert calls == []
    assert len(result["results"]) == 1
    record = result["results"][0]
    assert record["subnet_id"] == group_ids[0]
    assert record["status"] == "route-failure"
    assert record["reason_code"] == "steiner_branch_partial_selection"
    assert "all-or-nothing" in record["reason"]
    assert "missing siblings" in record["reason"]
    assert record["suggested_action"]
    assert record["failure_category"] == "steiner_branch_partial_selection"
    assert record["failure_context"]["nets"] == ["BR"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert result["checkpoint_sha256"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_steiner_group_skip_override_aborts_siblings(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    skip_sid = group_ids[-1]
    before = Path(board).read_bytes()
    calls: list = []

    def forbidden_route(*args, **kwargs):
        calls.append(1)
        raise AssertionError("skipped Steiner group must not be routed")

    monkeypatch.setattr(routing_tools, "auto_route_pair", forbidden_route)
    result = _execute(
        tools,
        plan["plan_id"],
        board,
        overrides={skip_sid: {"skip": True}},
    )
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["skipped_ids"] == result["skipped_subnets"] == [skip_sid]
    assert result["failed_ids"] == result["failed_subnets"] == group_ids[:-1]
    assert calls == []
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    by_id = {record["subnet_id"]: record for record in result["results"]}
    assert by_id[skip_sid]["status"] == "skipped"
    assert by_id[skip_sid]["reason"] == "skipped_by_override"
    for sid in group_ids[:-1]:
        record = by_id[sid]
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "steiner_branch_aborted"
        assert skip_sid in record["reason"]
        assert "skipped_by_override" in record["reason"]
        assert "no leg of this branch was written" in record["reason"]
        assert record["suggested_action"]
        assert record["failure_context"]["nets"] == ["BR"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_steiner_group_board_edge_failure_leaves_no_partial_copper(tmp_path, tools):
    """Board-edge failure inside a Steiner branch group keeps the structured
    board_edge result on the failing leg and aborts siblings atomically."""
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    assert len(group_ids) >= 2
    failing_sid = group_ids[-1]
    before_bytes = Path(board).read_bytes()
    result = _execute(
        tools,
        plan["plan_id"],
        board,
        overrides={
            failing_sid: {
                "waypoints": [{"kind": "via", "pos": [0.0, 0.0], "to_layer": "B.Cu", "tol_mm": 0.1}]
            }
        },
    )
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert set(result["failed_ids"]) == set(group_ids)
    records = {record["subnet_id"]: record for record in result["results"]}
    failing = records[failing_sid]
    assert failing["status"] == "route-failure"
    assert failing["failure_category"] == "board_edge"
    assert failing["failure_group"] == "clearance_violation"
    assert failing["failure_kind"] == "board-edge"
    assert failing["constraint"] == "board_edge"
    assert "near requested (0.000, 0.000)" in failing["reason"]
    for sid in group_ids:
        if sid == failing_sid:
            continue
        assert records[sid]["status"] == "route-failure"
        assert records[sid]["reason_code"] == "steiner_branch_aborted"
        assert records[sid]["failure_category"] == "steiner_branch_aborted"
    assert Path(board).read_bytes() == before_bytes
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_steiner_group_route_failure_on_last_leg_leaves_no_partial_copper(
    monkeypatch, tools, tmp_path
):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    before_segments = _segments_for_net(load_pcb(board), "BR")
    real_route = routing_tools.auto_route_pair
    calls: list[tuple[str, str]] = []

    def fail_last_leg(req, data=None, *, cancel=None):
        calls.append((str(req.ref_a), str(req.ref_b)))
        if req.ref_b == "Q4" and req.pad_b == "1":
            raise RouteFailure("blocked by test obstacle near Q4")
        return real_route(req, data=data, cancel=cancel)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fail_last_leg)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert result["skipped_ids"] == result["skipped_subnets"] == []
    assert len(calls) == 5
    assert calls[-1] == ("#steiner", "Q4")
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    by_id = {record["subnet_id"]: record for record in result["results"]}
    failing = by_id[group_ids[-1]]
    assert failing["status"] == "route-failure"
    assert "blocked by test obstacle near Q4" in failing["reason"]
    assert failing["suggested_action"]
    for sid in group_ids[:-1]:
        record = by_id[sid]
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "steiner_branch_aborted"
        assert group_ids[-1] in record["reason"]
        assert "no leg of this branch was written" in record["reason"]
        assert record["suggested_action"]
    assert Path(board).read_bytes() == before
    assert _segments_for_net(load_pcb(board), "BR") == before_segments
    assert len(routing_tools.copper_components(board, "BR")) == 4
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_steiner_group_postcheck_failure_rolls_back_whole_branch(
    monkeypatch, tools, tmp_path
):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_route = routing_tools.auto_route_pair

    def truncated_branch_route(req, data=None, *, cancel=None):
        res = real_route(req, data=data, cancel=cancel)
        if req.start_xy is not None and req.end_xy is not None:
            start = tuple(req.start_xy)
            end = tuple(req.end_xy)
            mid = ((start[0] + end[0]) / 2.0, (start[1] + end[1]) / 2.0)
            res.segments = [
                OutputSegment(
                    x1=start[0],
                    y1=start[1],
                    x2=mid[0],
                    y2=mid[1],
                    width=req.width or 0.25,
                    layer=res.layers_used[0],
                    net=req.net,
                )
            ]
            res.arcs = []
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", truncated_branch_route)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert result["skipped_ids"] == result["skipped_subnets"] == []
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    for record in result["results"]:
        assert record["status"] == "postcheck-failed"
        assert "connectivity check failed" in record["reason"]
        assert "route endpoints are not connected" in record["reason"]
        assert record["failure_category"] == "postcheck_failed"
        assert "restore_pcb_checkpoint" in record["suggested_action"]
        assert record["failure_context"]["nets"] == ["BR"]
    assert Path(board).read_bytes() == before
    assert _sha256(board) == result["board_sha256_after"]
    assert not Path(board + ".bak").exists()
    assert _segments_for_net(load_pcb(board), "BR") == []
    assert len(routing_tools.copper_components(board, "BR")) == 4
    assert plan_obj.executed == set()


def test_execute_steiner_group_postcheck_rejects_isolated_dangling_copper(
    monkeypatch, tools, tmp_path
):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_route = routing_tools.auto_route_pair

    def route_with_isolated_dangling(req, data=None, *, cancel=None):
        res = real_route(req, data=data, cancel=cancel)
        if req.ref_b == "Q4" and req.pad_b == "1":
            res.segments = list(res.segments) + [
                OutputSegment(
                    x1=51.0,
                    y1=46.5,
                    x2=51.0,
                    y2=47.0,
                    width=req.width or 0.25,
                    layer="F.Cu",
                    net=req.net,
                )
            ]
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_isolated_dangling)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    for record in result["results"]:
        assert record["status"] == "postcheck-failed"
        assert "isolated new copper island" in record["reason"]
        assert record["failure_category"] == "postcheck_failed"
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert _segments_for_net(load_pcb(board), "BR") == []
    assert len(routing_tools.copper_components(board, "BR")) == 4
    assert plan_obj.executed == set()


def test_execute_mixed_solo_and_failing_steiner_group_preserves_progressive_commits(
    monkeypatch, tools, tmp_path
):
    board = str(_write_branch_steiner_board(tmp_path, solo_nets=True))
    plan = _plan(
        board,
        nets=["BR", "AA_SOLO", "ZZ_SOLO"],
        options=_options(max_iterations=5),
    )
    assert plan["success"] is True, plan
    assert plan["unrouted"] == []
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    aa_id = "AA_SOLO:SA1.1->SA2.1"
    zz_id = "ZZ_SOLO:SZ1.1->SZ2.1"
    expected_order = [aa_id, *group_ids, zz_id]
    assert [entry["subnet_id"] for entry in plan_obj.entries] == expected_order
    before = Path(board).read_bytes()
    before_br_segments = _segments_for_net(load_pcb(board), "BR")
    real_route = routing_tools.auto_route_pair
    calls: list[tuple[str, str]] = []

    def fail_last_branch_leg(req, data=None, *, cancel=None):
        calls.append((str(req.ref_a), str(req.ref_b)))
        if req.ref_b == "Q4" and req.pad_b == "1":
            raise RouteFailure("blocked by test obstacle near Q4")
        return real_route(req, data=data, cancel=cancel)

    save_calls: list[str] = []
    real_save = routing_tools.save_pcb

    def counted_save(path, data, *args, **kwargs):
        save_calls.append(str(path))
        return real_save(path, data, *args, **kwargs)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fail_last_branch_leg)
    monkeypatch.setattr(routing_tools, "save_pcb", counted_save)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is True
    assert result["written_ids"] == result["written_subnets"] == [aa_id, zz_id]
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert result["skipped_ids"] == result["skipped_subnets"] == []
    assert [record["subnet_id"] for record in result["results"]] == expected_order
    by_id = {record["subnet_id"]: record for record in result["results"]}
    assert by_id[aa_id]["status"] == "written"
    assert by_id[zz_id]["status"] == "written"
    assert by_id[group_ids[-1]]["status"] == "route-failure"
    assert "blocked by test obstacle near Q4" in by_id[group_ids[-1]]["reason"]
    for sid in group_ids[:-1]:
        assert by_id[sid]["status"] == "route-failure"
        assert by_id[sid]["reason_code"] == "steiner_branch_aborted"
    assert len(calls) == 7
    assert calls[-2] == ("#steiner", "Q4")
    assert calls[-1] == ("SZ1", "SZ2")
    assert save_calls == [board, board]
    assert Path(board).read_bytes() != before
    after = load_pcb(board)
    assert _segments_for_net(after, "AA_SOLO")
    assert _segments_for_net(after, "ZZ_SOLO")
    assert _segments_for_net(after, "BR") == before_br_segments
    assert len(routing_tools.copper_components(board, "BR")) == 4
    assert Path(board + ".bak").exists()
    assert result["checkpoint_id"]
    assert plan_obj.executed == {aa_id, zz_id}
    assert result["remaining_ids"] == result["remaining_subnet_ids"] == group_ids


def test_execute_mixed_executed_steiner_group_refuses_partial_branch(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    plan_obj.executed.add(group_ids[0])
    before = Path(board).read_bytes()
    calls: list = []

    def forbidden_route(*args, **kwargs):
        calls.append(1)
        raise AssertionError("mixed executed/planned Steiner group must not be routed")

    monkeypatch.setattr(routing_tools, "auto_route_pair", forbidden_route)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["skipped_ids"] == result["skipped_subnets"] == [group_ids[0]]
    assert result["failed_ids"] == result["failed_subnets"] == group_ids[1:]
    assert calls == []
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    by_id = {record["subnet_id"]: record for record in result["results"]}
    assert by_id[group_ids[0]]["status"] == "skipped"
    assert by_id[group_ids[0]]["reason"] == "already_executed"
    for sid in group_ids[1:]:
        record = by_id[sid]
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "steiner_branch_mixed_executed"
        assert "mixed" in record["reason"]
        assert "no leg was written" in record["reason"]
        assert "fresh plan" in record["suggested_action"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == {group_ids[0]}


def test_execute_steiner_group_malformed_leg_aborts_whole_group(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    bad_sid = group_ids[2]
    bad_entry = next(entry for entry in plan_obj.entries if entry["subnet_id"] == bad_sid)
    bad_entry["cost"] = float("nan")
    before = Path(board).read_bytes()
    calls: list = []

    def forbidden_route(*args, **kwargs):
        calls.append(1)
        raise AssertionError("malformed Steiner group must not be routed")

    monkeypatch.setattr(routing_tools, "auto_route_pair", forbidden_route)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert result["skipped_ids"] == result["skipped_subnets"] == []
    assert calls == []
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    by_id = {record["subnet_id"]: record for record in result["results"]}
    assert by_id[bad_sid]["status"] == "route-failure"
    assert by_id[bad_sid]["reason_code"] == "invalid_plan_entry"
    assert "malformed plan entry" in by_id[bad_sid]["reason"]
    assert "invalid cost" in by_id[bad_sid]["reason"]
    for sid in group_ids:
        if sid == bad_sid:
            continue
        record = by_id[sid]
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "steiner_branch_aborted"
        assert bad_sid in record["reason"]
        assert "no leg of this branch was written" in record["reason"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))


def test_execute_group_then_replan_remaining_and_execute_solos(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path, solo_nets=True))
    plan = _plan(
        board,
        nets=["BR", "AA_SOLO", "ZZ_SOLO"],
        options=_options(max_iterations=5),
    )
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    aa_id = "AA_SOLO:SA1.1->SA2.1"
    zz_id = "ZZ_SOLO:SZ1.1->SZ2.1"
    solo_ids = [aa_id, zz_id]

    group_result = _execute(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": list(group_ids)},
    )
    assert group_result["success"] is True, group_result
    assert group_result["written_ids"] == group_result["written_subnets"] == group_ids
    assert group_result["failed_ids"] == []
    assert group_result["remaining_ids"] == group_result["remaining_subnet_ids"] == solo_ids
    assert [record["subnet_id"] for record in group_result["results"]] == group_ids
    assert plan_obj.executed == set(group_ids)
    _assert_branch_copper_connected(board)
    after_group = load_pcb(board)
    assert _segments_for_net(after_group, "AA_SOLO") == []
    assert _segments_for_net(after_group, "ZZ_SOLO") == []
    board_bytes = Path(board).read_bytes()
    board_hash = _sha256(board)
    board_mtime = _mtime_ns(board)
    checkpoint_dir = Path(board).with_name("route-checkpoints")
    checkpoint_files = sorted(checkpoint_dir.rglob("*.json"))

    replanned = _replan(tools, plan["plan_id"], board)
    assert replanned["success"] is True, replanned
    assert replanned["replanned_subnet_ids"] == solo_ids
    assert set(replanned["superseded_subnet_ids"]) == set(solo_ids)
    assert replanned["written_ids"] == replanned["written_subnets"] == []
    assert replanned["failed_ids"] == []
    assert replanned["executed_subnet_ids"] == sorted(group_ids)
    assert replanned["remaining_ids"] == solo_ids
    assert Path(board).read_bytes() == board_bytes
    assert _sha256(board) == board_hash
    assert _mtime_ns(board) == board_mtime
    assert sorted(checkpoint_dir.rglob("*.json")) == checkpoint_files
    assert plan_obj.executed == set(group_ids)
    assert {entry["subnet_id"] for entry in plan_obj.entries if entry["net"] == "BR"} == set(
        group_ids
    )
    assert routing_tools._plan_steiner_groups(plan_obj.entries)[0] == group_ids
    preflight_remaining = _preflight(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": solo_ids},
    )
    assert preflight_remaining["success"] is True
    assert preflight_remaining["summary"]["feasible"] == 2
    assert Path(board).read_bytes() == board_bytes

    remaining = _execute(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": solo_ids},
    )
    assert remaining["success"] is True, remaining
    assert remaining["written_ids"] == remaining["written_subnets"] == solo_ids
    assert remaining["failed_ids"] == []
    assert [record["subnet_id"] for record in remaining["results"]] == solo_ids
    assert plan_obj.executed == set(group_ids) | set(solo_ids)
    assert remaining["remaining_ids"] == remaining["remaining_subnet_ids"] == []
    after_all = load_pcb(board)
    assert _segments_for_net(after_all, "AA_SOLO")
    assert _segments_for_net(after_all, "ZZ_SOLO")


def test_execute_branch_group_sequential_staging_avoids_shoved_foreign_collision(
    monkeypatch, tools, tmp_path
):
    board = str(_write_shove_branch_steiner_board(tmp_path))
    before_bytes = Path(board).read_bytes()
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    assert plan["unrouted"] == []
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    assert len(group_ids) == 5

    # Base-snapshot staging (the old behavior) routes the later S2->Q4 leg
    # against the un-shoved FOREIGN track and leaves a clearance collision.
    _, _, expected_entries, base_data, base_legs, base_combined = _stage_group_against_base(
        board, plan["plan_id"]
    )
    base_error = routing_tools._steiner_group_validation_error(
        board,
        base_legs,
        base_combined,
        base_data,
        expected_entries,
        ["BR"],
        {"BR": routing_tools.copper_components(board, "BR", data=base_data)},
        0.2,
    )
    assert base_error is not None
    assert "combined group clearance check failed" in base_error
    assert "FOREIGN" in base_error
    assert "BR" in base_error

    captured: dict[str, object] = {}
    real_stage = routing_tools._stage_steiner_group_legs

    def capture_stage(plan_arg, members, overrides, current_data, cancel):
        legs, working, failure, failing_sid = real_stage(
            plan_arg, members, overrides, current_data, cancel
        )
        captured["legs"] = legs
        captured["base_data"] = list(current_data)
        captured["working_data"] = working
        return legs, working, failure, failing_sid

    monkeypatch.setattr(routing_tools, "_stage_steiner_group_legs", capture_stage)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is True, result
    assert result["written"] is True
    assert result["written_ids"] == result["written_subnets"] == group_ids
    assert result["failed_ids"] == result["failed_subnets"] == []
    assert all(record["status"] == "written" for record in result["results"])
    assert result["failed_ids"] == []
    final_data = load_pcb(board)
    staged_legs = captured["legs"]
    assert isinstance(staged_legs, list)
    assert (
        routing_tools._steiner_group_clearance_error(
            board, staged_legs, final_data, captured["base_data"], 0.2
        )
        is None
    )
    assert (
        routing_tools._steiner_group_validation_error(
            board,
            staged_legs,
            final_data,
            captured["base_data"],
            expected_entries,
            ["BR"],
            {"BR": routing_tools.copper_components(board, "BR", data=base_data)},
            0.2,
        )
        is None
    )
    assert _segments_for_net(final_data, "FOREIGN") != _segments_for_net(base_data, "FOREIGN")
    assert len(_segments_for_net(final_data, "FOREIGN")) == 1
    _assert_branch_copper_connected(board)
    grouped_drc = _kicad_drc_violations(board, tmp_path)
    if grouped_drc:
        for serious in ("clearance", "shorting_items", "tracks_crossing", "copper_clearance"):
            assert not grouped_drc.get(serious), grouped_drc[serious]
        for violation in grouped_drc.get("track_dangling", []):
            descriptions = " ".join(
                str(item.get("description", "")) for item in violation.get("items", [])
            )
            assert "[BR]" not in descriptions, violation
    assert Path(board).read_bytes() != before_bytes

    dropped_legs = staged_legs[:-1]
    missing_error = routing_tools._steiner_group_staged_ids_error(group_ids, dropped_legs)
    assert missing_error is not None
    assert "missing staged leg" in missing_error
    assert group_ids[-1] in missing_error
    duplicate_error = routing_tools._steiner_group_staged_ids_error(
        group_ids, staged_legs + [staged_legs[-1]]
    )
    assert duplicate_error is not None and "duplicate staged leg" in duplicate_error
    extra_leg = replace(staged_legs[-1], sid="BR:extra-staged-leg")
    extra_error = routing_tools._steiner_group_staged_ids_error(
        group_ids, staged_legs + [extra_leg]
    )
    assert extra_error is not None and "unexpected staged leg" in extra_error
    assert plan_obj.executed == set(group_ids)


def test_steiner_group_clearance_rejects_duplicate_same_net_group_copper(tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    _, _, _, base_data, staged, combined = _stage_group_against_base(board, plan["plan_id"])
    first_segment = staged[0].route_result.segments[0]
    duplicate_route = SimpleNamespace(
        segments=[first_segment, first_segment],
        arcs=[],
        vias=[],
        moved_pairs=[],
    )
    duplicate_leg = replace(staged[0], route_result=duplicate_route)
    error = routing_tools._steiner_group_clearance_error(
        board, [duplicate_leg], combined, base_data, 0.2
    )
    assert error is not None
    assert "duplicate/overlapping same-net track copper" in error
    assert "no leg of this branch was written" in error


def test_execute_steiner_group_dropped_staged_leg_aborts_before_write(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_stage = routing_tools._stage_steiner_group_legs

    def drop_last_stage(plan_arg, members, overrides, current_data, cancel):
        return real_stage(plan_arg, members[:-1], overrides, current_data, cancel)

    monkeypatch.setattr(routing_tools, "_stage_steiner_group_legs", drop_last_stage)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    for record in result["results"]:
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "steiner_branch_aborted"
        assert "missing staged leg" in record["reason"]
        assert group_ids[-1] in record["reason"]
        assert record["suggested_action"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_steiner_group_attached_dangling_stub_rejected(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_route = routing_tools.auto_route_pair

    def route_with_attached_stub(req, data=None, *, cancel=None):
        res = real_route(req, data=data, cancel=cancel)
        if req.ref_b == "Q4" and req.pad_b == "1":
            res.segments = list(res.segments) + [
                OutputSegment(
                    x1=51.0,
                    y1=46.0,
                    x2=51.0,
                    y2=47.0,
                    width=req.width or 0.25,
                    layer="F.Cu",
                    net=req.net,
                )
            ]
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_attached_stub)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    for record in result["results"]:
        assert record["status"] == "postcheck-failed"
        assert "dangling group track endpoint" in record["reason"]
        assert "51.0, 47.0" in record["reason"]
        assert "connectivity check failed" in record["reason"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert _segments_for_net(load_pcb(board), "BR") == []
    assert len(routing_tools.copper_components(board, "BR")) == 4
    assert plan_obj.executed == set()


def test_steiner_group_dangling_accepts_multilayer_pad_and_via_endpoints(tmp_path):
    board = str(_write_multilayer_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    _, _, entries, _, staged, combined = _stage_group_against_base(board, plan["plan_id"])
    assert staged and any(leg.route_result.vias for leg in staged)
    assert routing_tools._steiner_group_dangling_error(board, staged, combined, entries) is None


def test_execute_steiner_group_rejects_wrong_layer_plan_endpoint_stub(monkeypatch, tools, tmp_path):
    board = str(_write_multilayer_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_route = routing_tools.auto_route_pair

    def route_with_wrong_layer_stub(req, data=None, *, cancel=None):
        res = real_route(req, data=data, cancel=cancel)
        if req.ref_b == "Q1" and req.pad_b == "1":
            # The plan's S1 #steiner endpoint (50, 44) is B.Cu-only.  An
            # F.Cu stub from Q1 to that point has no via/pad/F.Cu support.
            res.segments = list(res.segments) + [
                OutputSegment(
                    x1=48.0,
                    y1=44.0,
                    x2=50.0,
                    y2=44.0,
                    width=req.width or 0.25,
                    layer="F.Cu",
                    net=req.net,
                )
            ]
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_wrong_layer_stub)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    for record in result["results"]:
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "steiner_branch_aborted"
        assert record["failure_category"] == "steiner_branch_aborted"
        assert record["failure_group"] is None
        assert "dangling group track endpoint" in record["reason"]
        assert "50.0, 44.0" in record["reason"]
        assert "planned endpoint layer(s): B.Cu" in record["reason"]
        assert record["suggested_action"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    final_data = load_pcb(board)
    assert _segments_for_net(final_data, "BR") == []
    assert _vias_for_net(final_data, "BR") == []
    assert plan_obj.executed == set()


def test_execute_steiner_group_duplicate_same_net_copper_rejected(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_route = routing_tools.auto_route_pair

    def route_with_duplicate_segment(req, data=None, *, cancel=None):
        res = real_route(req, data=data, cancel=cancel)
        if req.ref_b == "Q4" and req.pad_b == "1" and res.segments:
            res.segments = list(res.segments) + [res.segments[0]]
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_duplicate_segment)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    for record in result["results"]:
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "clearance_violation"
        assert record["failure_category"] == "clearance_violation"
        assert record["failure_group"] == "clearance_violation"
        assert "duplicate/overlapping same-net track copper" in record["reason"]
        assert record["suggested_action"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert _segments_for_net(load_pcb(board), "BR") == []
    assert plan_obj.executed == set()


def test_execute_shared_root_steiner_group_writes_trunk_once_and_connects_branch(
    monkeypatch, tools, tmp_path
):
    board = str(_write_shared_root_steiner_board(tmp_path))
    before_bytes = Path(board).read_bytes()
    plan = _plan(board, nets=["TH1_SENSE"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    assert plan["unrouted"] == []
    assert len(plan["subnets"]) == 3
    assert plan["nets"][0]["topology"]["steiner_points"] == [[68.7, 25.0]]
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    expected_ids = [
        "TH1_SENSE:#steiner.68.7,25.0->J1.2",
        "TH1_SENSE:#steiner.68.7,25.0->J2.6",
        "TH1_SENSE:#steiner.68.7,25.0->TH1.2",
    ]
    assert group_ids == expected_ids
    assert [entry["subnet_id"] for entry in plan_obj.entries] == expected_ids

    # The fixture routes two legs through the same 2.7 mm root trunk, which
    # the pre-#567 combined same-net audit rejected as group overlap.
    _, _, _, base_data, raw_legs, raw_combined = _stage_group_against_base(board, plan["plan_id"])
    raw_error = routing_tools._steiner_group_clearance_error(
        board, raw_legs, raw_combined, base_data, 0.2
    )
    assert raw_error is not None
    assert "combined group clearance check failed" in raw_error
    assert "duplicate/overlapping same-net track copper" in raw_error
    assert "overlap 2.7000 mm" in raw_error
    assert "group legs" in raw_error
    assert Path(board).read_bytes() == before_bytes

    preflight = _preflight(tools, plan["plan_id"], board)
    assert preflight["success"] is True, preflight
    assert preflight["summary"]["total"] == 3
    assert preflight["summary"]["feasible"] == 3
    assert preflight["summary"]["blocked"] == 0
    assert Path(board).read_bytes() == before_bytes
    assert not Path(board + ".bak").exists()

    save_calls: list[str] = []
    real_save = routing_tools.save_pcb

    def counted_save(path, data, *args, **kwargs):
        save_calls.append(str(path))
        return real_save(path, data, *args, **kwargs)

    monkeypatch.setattr(routing_tools, "save_pcb", counted_save)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is True, result
    assert result["written"] is True
    assert result["written_ids"] == result["written_subnets"] == group_ids
    assert result["failed_ids"] == result["failed_subnets"] == []
    assert result["skipped_ids"] == result["skipped_subnets"] == []
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    assert all(record["status"] == "written" for record in result["results"])
    assert all(record["segments"] for record in result["results"])
    assert save_calls == [board]
    assert plan_obj.executed == set(group_ids)
    assert result["remaining_ids"] == result["remaining_subnet_ids"] == []
    assert result["executed_subnet_ids"] == sorted(group_ids)
    assert result["checkpoint_id"]
    assert result["board_sha256_before"] == hashlib.sha256(before_bytes).hexdigest()
    assert result["board_sha256_after"] == _sha256(board)
    assert result["checkpoint_sha256"] == result["board_sha256_before"]
    checkpoint_files = list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert len(checkpoint_files) == 1

    _assert_shared_root_branch_connected(board)
    final_data = load_pcb(board)
    final_segments = _segments_for_net(final_data, "TH1_SENSE")
    assert len(final_segments) == 10
    by_id = {record["subnet_id"]: record for record in result["results"]}
    assert len(by_id[group_ids[0]]["segments"]) == 7
    assert len(by_id[group_ids[1]]["segments"]) == 2
    assert len(by_id[group_ids[2]]["segments"]) == 1
    trunk_endpoints = {(68.7, 25.0), (66.0, 25.0)}

    def _segment_endpoints(segment: dict) -> set[tuple[float, float]]:
        return {
            (round(float(segment["x1"]), 6), round(float(segment["y1"]), 6)),
            (round(float(segment["x2"]), 6), round(float(segment["y2"]), 6)),
        }

    assert any(
        _segment_endpoints(segment) == trunk_endpoints
        for segment in by_id[group_ids[0]]["segments"]
    )
    assert all(
        (68.7, 25.0) not in _segment_endpoints(segment)
        for segment in by_id[group_ids[1]]["segments"]
    )
    assert sum(len(record["segments"]) for record in result["results"]) == len(final_segments)
    grouped_drc = _kicad_drc_violations(board, tmp_path)
    if grouped_drc:
        for serious in ("clearance", "shorting_items", "tracks_crossing", "copper_clearance"):
            assert not grouped_drc.get(serious), grouped_drc[serious]
        for violation in grouped_drc.get("track_dangling", []):
            descriptions = " ".join(
                str(item.get("description", "")) for item in violation.get("items", [])
            )
            assert "[TH1_SENSE]" not in descriptions, violation


def test_execute_shared_root_group_replan_group_and_remaining_execute(tools, tmp_path):
    board = str(_write_shared_root_steiner_board(tmp_path, solo_nets=True))
    plan = _plan(
        board,
        nets=["TH1_SENSE", "AA_SOLO", "ZZ_SOLO"],
        options=_options(max_iterations=5),
    )
    assert plan["success"] is True, plan
    assert plan["unrouted"] == []
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    aa_id = "AA_SOLO:SA1.1->SA2.1"
    zz_id = "ZZ_SOLO:SZ1.1->SZ2.1"
    assert [entry["subnet_id"] for entry in plan_obj.entries] == [aa_id, *group_ids, zz_id]

    replanned_group = _replan(tools, plan["plan_id"], board, subnet_ids=list(group_ids))
    assert replanned_group["success"] is True, replanned_group
    assert set(replanned_group["replanned_subnet_ids"]) == set(group_ids)
    assert replanned_group["written_ids"] == []
    assert sorted(replanned_group["remaining_ids"]) == sorted([aa_id, *group_ids, zz_id])
    preflight_group = _preflight(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": list(group_ids)},
    )
    assert preflight_group["success"] is True
    assert preflight_group["summary"]["feasible"] == 3

    group_result = _execute(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": list(group_ids)},
    )
    assert group_result["success"] is True, group_result
    assert group_result["written_ids"] == group_result["written_subnets"] == group_ids
    assert group_result["failed_ids"] == []
    assert group_result["remaining_ids"] == group_result["remaining_subnet_ids"] == [aa_id, zz_id]
    assert plan_obj.executed == set(group_ids)
    _assert_shared_root_branch_connected(board)
    after_group = load_pcb(board)
    assert _segments_for_net(after_group, "AA_SOLO") == []
    assert _segments_for_net(after_group, "ZZ_SOLO") == []
    board_bytes = Path(board).read_bytes()

    replanned_remaining = _replan(tools, plan["plan_id"], board)
    assert replanned_remaining["success"] is True, replanned_remaining
    assert set(replanned_remaining["replanned_subnet_ids"]) == {aa_id, zz_id}
    assert replanned_remaining["written_ids"] == []
    assert Path(board).read_bytes() == board_bytes
    preflight_remaining = _preflight(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": [aa_id, zz_id]},
    )
    assert preflight_remaining["success"] is True
    assert preflight_remaining["summary"]["feasible"] == 2
    remaining = _execute(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": [aa_id, zz_id]},
    )
    assert remaining["success"] is True, remaining
    assert remaining["written_ids"] == remaining["written_subnets"] == [aa_id, zz_id]
    assert remaining["failed_ids"] == []
    assert remaining["remaining_ids"] == remaining["remaining_subnet_ids"] == []
    assert plan_obj.executed == set(group_ids) | {aa_id, zz_id}
    _assert_shared_root_branch_connected(board)
    after_all = load_pcb(board)
    assert _segments_for_net(after_all, "AA_SOLO")
    assert _segments_for_net(after_all, "ZZ_SOLO")


def test_execute_shared_root_group_rejects_doubling_back_same_net_overlap(
    monkeypatch, tools, tmp_path
):
    board = str(_write_shared_root_steiner_board(tmp_path))
    plan = _plan(board, nets=["TH1_SENSE"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_route = routing_tools.auto_route_pair

    def route_with_backtrack(req, data=None, *, cancel=None):
        res = real_route(req, data=data, cancel=cancel)
        if req.ref_b == "J1" and req.pad_b == "2":
            res.segments = list(res.segments) + [
                OutputSegment(
                    x1=66.0,
                    y1=25.0,
                    x2=67.0,
                    y2=25.0,
                    width=req.width or 0.25,
                    layer="F.Cu",
                    net=req.net,
                )
            ]
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_backtrack)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    for record in result["results"]:
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "clearance_violation"
        assert record["failure_category"] == "clearance_violation"
        assert record["failure_group"] == "clearance_violation"
        assert record["failure_kind"] == "group-clearance-violation"
        assert "duplicate/overlapping same-net track copper" in record["reason"]
        assert "no leg of this branch was written" in record["reason"]
        assert record["suggested_action"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_shared_root_group_rejects_injected_duplicate_same_net_copper(
    monkeypatch, tools, tmp_path
):
    board = str(_write_shared_root_steiner_board(tmp_path))
    plan = _plan(board, nets=["TH1_SENSE"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_route = routing_tools.auto_route_pair

    def route_with_duplicate_segment(req, data=None, *, cancel=None):
        res = real_route(req, data=data, cancel=cancel)
        if req.ref_b == "TH1" and req.pad_b == "2" and res.segments:
            res.segments = list(res.segments) + [res.segments[-1]]
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_duplicate_segment)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    for record in result["results"]:
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "clearance_violation"
        assert record["failure_kind"] == "group-clearance-violation"
        assert "duplicate/overlapping same-net track copper" in record["reason"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_shared_root_group_rejects_foreign_net_collision(monkeypatch, tools, tmp_path):
    board = str(_write_shared_root_steiner_board(tmp_path))
    plan = _plan(board, nets=["TH1_SENSE"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_route = routing_tools.auto_route_pair

    def route_with_foreign_collision(req, data=None, *, cancel=None):
        res = real_route(req, data=data, cancel=cancel)
        if req.ref_b == "TH1" and req.pad_b == "2":
            res.segments = list(res.segments) + [
                OutputSegment(
                    x1=68.7,
                    y1=25.0,
                    x2=68.7,
                    y2=22.0,
                    width=0.25,
                    layer="F.Cu",
                    net="FOREIGN_INJECTED",
                )
            ]
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_foreign_collision)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    for record in result["results"]:
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "clearance_violation"
        assert record["failure_kind"] == "group-clearance-violation"
        assert "foreign track (net FOREIGN_INJECTED)" in record["reason"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_shared_root_group_trims_despite_degenerate_route_segments(
    monkeypatch, tools, tmp_path
):
    board = str(_write_shared_root_steiner_board(tmp_path))
    plan = _plan(board, nets=["TH1_SENSE"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    real_route = routing_tools.auto_route_pair

    def route_with_degenerate_segments(req, data=None, *, cancel=None):
        res = real_route(req, data=data, cancel=cancel)
        if (req.ref_b, req.pad_b) in {("J2", "6"), ("TH1", "2")}:
            width = req.width or 0.25
            res.segments = list(res.segments) + [
                OutputSegment(
                    68.7,
                    25.0,
                    68.7,
                    25.0,
                    width,
                    "F.Cu",
                    req.net,
                ),
                OutputSegment(
                    68.7,
                    25.0,
                    68.7005,
                    25.0,
                    width,
                    "F.Cu",
                    req.net,
                ),
            ]
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_degenerate_segments)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is True, result
    assert result["written_ids"] == group_ids
    assert plan_obj.executed == set(group_ids)
    by_id = {record["subnet_id"]: record for record in result["results"]}
    assert len(by_id[group_ids[1]]["segments"]) == 2
    for record in result["results"]:
        for segment in record["segments"]:
            assert (
                math.hypot(
                    float(segment["x2"]) - float(segment["x1"]),
                    float(segment["y2"]) - float(segment["y1"]),
                )
                > 1e-3
            )
    final_segments = _segments_for_net(load_pcb(board), "TH1_SENSE")
    assert len(final_segments) == 10
    for segment in final_segments:
        assert (
            math.hypot(
                float(segment["end"][0]) - float(segment["start"][0]),
                float(segment["end"][1]) - float(segment["start"][1]),
            )
            > 1e-3
        )
    _assert_shared_root_branch_connected(board)


def test_execute_shared_root_group_rejects_duplicate_via_on_shared_trunk(
    monkeypatch, tools, tmp_path
):
    board = str(_write_shared_root_steiner_board(tmp_path))
    _remove_hole_to_hole_rule(board)
    plan = _plan(board, nets=["TH1_SENSE"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    target_sid = group_ids[0]
    real_corridor = routing_tools._safe_soft_corridor_payload

    def allow_two_vias(entry, map_payload):
        payload = real_corridor(entry, map_payload)
        if payload is not None and str(entry.get("subnet_id")) == target_sid:
            payload = dict(payload)
            payload["via_budget"] = 2
        return payload

    monkeypatch.setattr(routing_tools, "_safe_soft_corridor_payload", allow_two_vias)
    real_route = routing_tools.auto_route_pair

    def route_with_duplicate_via(req, data=None, *, cancel=None):
        res = real_route(req, data=data, cancel=cancel)
        if req.ref_b == "J1" and req.pad_b == "2":
            res.vias = [
                OutputVia(
                    x=68.7,
                    y=25.0,
                    diameter=0.6,
                    drill=0.3,
                    layers=("F.Cu", "B.Cu"),
                    net=req.net,
                ),
                OutputVia(
                    x=68.7,
                    y=25.0,
                    diameter=0.6,
                    drill=0.3,
                    layers=("F.Cu", "B.Cu"),
                    net=req.net,
                ),
            ]
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_duplicate_via)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    for record in result["results"]:
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "clearance_violation"
        assert record["failure_kind"] == "group-clearance-violation"
        assert "duplicate same-net via copper" in record["reason"]
        assert "no leg of this branch was written" in record["reason"]
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_shared_root_group_rejects_fully_covered_duplicate_leg(
    monkeypatch, tools, tmp_path
):
    board = str(_write_shared_root_steiner_board(tmp_path))
    plan = _plan(board, nets=["TH1_SENSE"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_route = routing_tools.auto_route_pair

    def route_with_duplicate_leg(req, data=None, *, cancel=None):
        res = real_route(req, data=data, cancel=cancel)
        if req.ref_b == "J2" and req.pad_b == "6":
            width = req.width or 0.25
            res.segments = [
                OutputSegment(
                    68.7,
                    25.0,
                    66.0,
                    25.0,
                    width,
                    "F.Cu",
                    req.net,
                )
            ]
            res.arcs = []
            res.vias = []
            res.start = (68.7, 25.0)
            res.end = (66.0, 25.0)
            res.moved_pairs = []
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_duplicate_leg)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    for record in result["results"]:
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "clearance_violation"
        assert record["failure_kind"] == "group-clearance-violation"
        assert "overlap 2.7000 mm" in record["reason"]
    assert Path(board).read_bytes() == before
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_shared_root_group_rejects_base_same_net_overlap(tools, tmp_path):
    board = str(_write_shared_root_steiner_board(tmp_path))
    _append_board_segment(
        board,
        '\t(segment (start 68.7 23) (end 68.7 24) (width 0.25) (layer "F.Cu") (net "TH1_SENSE"))\n',
    )
    before = Path(board).read_bytes()
    plan = _plan(board, nets=["TH1_SENSE"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    for record in result["results"]:
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "clearance_violation"
        assert record["failure_kind"] == "group-clearance-violation"
        assert "group leg vs existing copper" in record["reason"]
        assert "overlap 1.0000 mm" in record["reason"]
    assert Path(board).read_bytes() == before
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


@pytest.mark.parametrize("with_base_copper", [False, True])
def test_execute_shared_root_group_rejects_leg_emptied_by_degenerate_pruning(
    monkeypatch, tools, tmp_path, with_base_copper
):
    board = str(_write_shared_root_steiner_board(tmp_path))
    if with_base_copper:
        _append_board_nodes(
            board,
            "".join(
                [
                    "\t(segment (start 68.7 25.0) (end 62.7 30.0) (width 0.25) "
                    '(layer "B.Cu") (net "TH1_SENSE"))\n',
                    "\t(via (at 68.7 25.0) (size 0.6) (drill 0.3) "
                    '(layers "F.Cu" "B.Cu") (net "TH1_SENSE"))\n',
                    "\t(via (at 62.7 30.0) (size 0.6) (drill 0.3) "
                    '(layers "F.Cu" "B.Cu") (net "TH1_SENSE"))\n',
                ]
            ),
        )
    before = Path(board).read_bytes()
    plan = _plan(board, nets=["TH1_SENSE"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    real_route = routing_tools.auto_route_pair

    def route_with_empty_j1(req, data=None, *, cancel=None):
        width = req.width or 0.25
        if req.ref_b == "J1" and req.pad_b == "2":
            return RouteResult(
                segments=[
                    OutputSegment(68.7, 25.0, 68.7, 25.0, width, "F.Cu", req.net),
                ],
                start=(68.7, 25.0),
                end=(62.7, 30.0),
                layers_used=["F.Cu"],
                algorithm="pns",
            )
        if req.ref_b == "J2" and req.pad_b == "6":
            return RouteResult(
                segments=[
                    OutputSegment(68.7, 25.0, 60.0, 25.0, width, "F.Cu", req.net),
                ],
                start=(68.7, 25.0),
                end=(60.0, 25.0),
                layers_used=["F.Cu"],
                algorithm="pns",
            )
        if req.ref_b == "TH1" and req.pad_b == "2":
            return RouteResult(
                segments=[
                    OutputSegment(68.7, 25.0, 68.7, 22.0, width, "F.Cu", req.net),
                ],
                start=(68.7, 25.0),
                end=(68.7, 22.0),
                layers_used=["F.Cu"],
                algorithm="pns",
            )
        return real_route(req, data=data, cancel=cancel)

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_empty_j1)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert result["checkpoint_id"] is None
    assert Path(board).read_bytes() == before
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()
    by_id = {record["subnet_id"]: record for record in result["results"]}
    primary = by_id[group_ids[0]]
    assert primary["status"] == "route-failure"
    assert primary["reason_code"] == "steiner_branch_aborted"
    assert primary["failure_kind"] == "steiner-branch-empty-leg"
    assert "produced no usable copper" in primary["reason"]
    assert "no leg of this branch was written" in primary["reason"]
    for sibling_id in group_ids[1:]:
        sibling = by_id[sibling_id]
        assert sibling["status"] == "route-failure"
        assert sibling["reason_code"] == "steiner_branch_aborted"
        assert sibling["failure_kind"] == "steiner-branch-aborted"
        assert group_ids[0] in sibling["reason"]


def test_execute_shared_root_group_trimmed_via_metadata_stays_consistent(
    monkeypatch, tools, tmp_path
):
    board = str(_write_shared_root_steiner_board(tmp_path))
    plan = _plan(board, nets=["TH1_SENSE"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    real_corridor = routing_tools._safe_soft_corridor_payload

    def allow_b_cu(entry, map_payload):
        payload = real_corridor(entry, map_payload)
        if payload is not None:
            payload = dict(payload)
            allowed = list(payload.get("allowed_layers", []))
            if "B.Cu" not in allowed:
                allowed.append("B.Cu")
            payload["allowed_layers"] = allowed
            payload["via_budget"] = max(int(payload.get("via_budget", 0)), 2)
        return payload

    monkeypatch.setattr(routing_tools, "_safe_soft_corridor_payload", allow_b_cu)
    monkeypatch.setattr(routing_tools, "_route_outside_guide", lambda *args, **kwargs: None)

    def fake_check_vias(pcb_path, vias, *, edge_clearance_mm=None, cancel=None, data=None):
        return []

    monkeypatch.setattr(routing_tools, "check_vias", fake_check_vias)
    root = (68.7, 25.0)
    root_via = OutputVia(68.7, 25.0, 0.6, 0.3, ("F.Cu", "B.Cu"), "TH1_SENSE")
    root_site = {"pos": [68.7, 25.0], "to_layer": "B.Cu"}
    real_route = routing_tools.auto_route_pair

    def route_with_root_via(req, data=None, *, cancel=None):
        width = req.width or 0.25
        if req.ref_b == "J1" and req.pad_b == "2":
            return RouteResult(
                segments=[
                    OutputSegment(68.7, 25.0, 66.0, 25.0, width, "B.Cu", req.net),
                    OutputSegment(66.0, 25.0, 65.5, 25.5, width, "B.Cu", req.net),
                    OutputSegment(65.5, 25.5, 64.5, 26.5, width, "B.Cu", req.net),
                    OutputSegment(64.5, 26.5, 63.5, 27.5, width, "F.Cu", req.net),
                    OutputSegment(63.5, 27.5, 63.5, 30.2, width, "F.Cu", req.net),
                    OutputSegment(63.5, 30.2, 63.2, 30.5, width, "F.Cu", req.net),
                    OutputSegment(63.2, 30.5, 62.7, 30.0, width, "F.Cu", req.net),
                ],
                vias=[
                    root_via,
                    OutputVia(64.5, 26.5, 0.6, 0.3, ("F.Cu", "B.Cu"), req.net),
                ],
                via_sites=[
                    root_site,
                    {"pos": [64.5, 26.5], "to_layer": "F.Cu"},
                ],
                start=root,
                end=(62.7, 30.0),
                layers_used=["F.Cu", "B.Cu", "F.Cu"],
                algorithm="pns",
            )
        if req.ref_b == "J2" and req.pad_b == "6":
            return RouteResult(
                segments=[
                    OutputSegment(68.7, 25.0, 66.0, 25.0, width, "B.Cu", req.net),
                    OutputSegment(66.0, 25.0, 65.5, 25.5, width, "B.Cu", req.net),
                    OutputSegment(65.5, 25.5, 60.5, 25.5, width, "B.Cu", req.net),
                    OutputSegment(60.5, 25.5, 60.0, 25.0, width, "F.Cu", req.net),
                ],
                vias=[
                    OutputVia(68.7, 25.0, 0.6, 0.3, ("F.Cu", "B.Cu"), req.net),
                    OutputVia(60.5, 25.5, 0.6, 0.3, ("F.Cu", "B.Cu"), req.net),
                ],
                via_sites=[
                    {"pos": [68.7, 25.0], "to_layer": "B.Cu"},
                    {"pos": [60.5, 25.5], "to_layer": "F.Cu"},
                ],
                start=root,
                end=(60.0, 25.0),
                layers_used=["F.Cu", "B.Cu", "F.Cu"],
                algorithm="pns",
            )
        if req.ref_b == "TH1" and req.pad_b == "2":
            return RouteResult(
                segments=[
                    OutputSegment(68.7, 25.0, 68.7, 22.0, width, "F.Cu", req.net),
                ],
                start=root,
                end=(68.7, 22.0),
                layers_used=["F.Cu"],
                algorithm="pns",
            )
        return real_route(req, data=data, cancel=cancel)

    monkeypatch.setattr(routing_tools, "auto_route_pair", route_with_root_via)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is True, result
    assert result["written_ids"] == result["written_subnets"] == group_ids
    assert plan_obj.executed == set(group_ids)
    by_id = {record["subnet_id"]: record for record in result["results"]}
    j1 = by_id[group_ids[0]]
    j2 = by_id[group_ids[1]]
    th1 = by_id[group_ids[2]]
    assert j1["layers_used"] == ["F.Cu", "B.Cu", "F.Cu"]
    assert len(j1["vias"]) == 2
    assert j1["via_sites"] == [
        {"pos": [68.7, 25.0], "to_layer": "B.Cu"},
        {"pos": [64.5, 26.5], "to_layer": "F.Cu"},
    ]
    assert len(j2["segments"]) == 2
    assert [(via["x"], via["y"]) for via in j2["vias"]] == [(60.5, 25.5)]
    assert j2["via_sites"] == [{"pos": [60.5, 25.5], "to_layer": "F.Cu"}]
    assert j2["layers_used"] == ["B.Cu", "F.Cu"]
    assert th1["layers_used"] == ["F.Cu"]
    assert th1["vias"] == []
    assert th1["via_sites"] == []
    for record in result["results"]:
        assert len(record["vias"]) == len(record["via_sites"])
    assert len(_vias_for_net(load_pcb(board), "TH1_SENSE")) == 3


def test_steiner_route_path_steps_skips_degenerate_steps_and_rejects_ambiguous_graphs():
    route = SimpleNamespace(
        segments=[
            OutputSegment(0.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N"),
            OutputSegment(2.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N"),
            OutputSegment(2.0, 0.0, 2.0005, 0.0, 0.25, "F.Cu", "N"),
            OutputSegment(2.0005, 0.0, 2.0, 2.0, 0.25, "F.Cu", "N"),
        ],
        arcs=[OutputArc((2.0, 2.0), (2.0, 2.0), (2.0, 2.0), 0.25, "F.Cu", "N")],
        vias=[],
    )
    steps = routing_tools._steiner_route_path_steps(route, (0.0, 0.0), (2.0, 2.0), "F.Cu", "F.Cu")
    assert steps is not None
    assert len(steps) == 2
    assert all(step.kind == "segment" and step.length > 1e-3 for step in steps)

    all_degenerate = SimpleNamespace(
        segments=[OutputSegment(0.0, 0.0, 0.0, 0.0, 0.25, "F.Cu", "N")],
        arcs=[OutputArc((0.0, 0.0), (0.0, 0.0), (0.0, 0.0), 0.25, "F.Cu", "N")],
        vias=[],
    )
    assert (
        routing_tools._steiner_route_path_steps(
            all_degenerate, (0.0, 0.0), (4.0, 0.0), "F.Cu", "F.Cu"
        )
        is None
    )

    branched = SimpleNamespace(
        segments=[
            OutputSegment(0.0, 0.0, 1.0, 0.0, 0.25, "F.Cu", "N"),
            OutputSegment(1.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N"),
            OutputSegment(1.0, 0.0, 1.0, 2.0, 0.25, "F.Cu", "N"),
        ],
        arcs=[],
        vias=[],
    )
    assert (
        routing_tools._steiner_route_path_steps(branched, (0.0, 0.0), (2.0, 0.0), "F.Cu", "F.Cu")
        is None
    )

    self_overlap = SimpleNamespace(
        segments=[
            OutputSegment(0.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N"),
            OutputSegment(2.0, 0.0, 1.0, 0.0, 0.25, "F.Cu", "N"),
            OutputSegment(1.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N"),
        ],
        arcs=[],
        vias=[],
    )
    assert (
        routing_tools._steiner_route_path_steps(
            self_overlap, (0.0, 0.0), (2.0, 0.0), "F.Cu", "F.Cu"
        )
        is None
    )

    ambiguous = SimpleNamespace(
        segments=[
            OutputSegment(0.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N"),
            OutputSegment(0.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N"),
        ],
        arcs=[],
        vias=[],
    )
    assert (
        routing_tools._steiner_route_path_steps(ambiguous, (0.0, 0.0), (2.0, 0.0), "F.Cu", "F.Cu")
        is None
    )


def test_shared_root_trimmer_crops_partial_reverse_and_wrapped_arcs():
    new_start, new_mid, new_end = _arc_xyz(0.0, 90.0)
    root = ("N_ARC", "F.Cu", new_start[0], new_start[1])
    existing_start, existing_mid, existing_end = _arc_xyz(45.0, -45.0)
    existing = _stub_staged_leg(
        "existing",
        arcs=[OutputArc(existing_start, existing_mid, existing_end, 0.25, "F.Cu", "N_ARC")],
        start=existing_start,
        end=existing_end,
    )
    new = _stub_staged_leg(
        "new",
        arcs=[OutputArc(new_start, new_mid, new_end, 0.25, "F.Cu", "N_ARC")],
        start=new_start,
        end=new_end,
    )
    routing_tools._trim_steiner_group_shared_root_copper(
        new,
        [existing],
        {"new": [(root, "from")], "existing": [(root, "from")]},
        {root: {"new", "existing"}},
    )
    assert len(new.route_result.arcs) == 1
    cropped = new.route_result.arcs[0]
    expected_start, expected_mid, expected_end = _arc_xyz(45.0, 45.0)
    assert cropped.start == pytest.approx(expected_start, abs=1e-6)
    assert cropped.mid == pytest.approx(expected_mid, abs=1e-6)
    assert cropped.end == pytest.approx(expected_end, abs=1e-6)

    wrap_start, wrap_mid, wrap_end = _arc_xyz(350.0, 60.0)
    wrap_root = ("N_WRAP", "F.Cu", wrap_start[0], wrap_start[1])
    existing_arcs = []
    for arc_start_deg, arc_sweep_deg in ((340.0, 20.0), (0.0, 10.0)):
        arc_start, arc_mid, arc_end = _arc_xyz(arc_start_deg, arc_sweep_deg)
        existing_arcs.append(OutputArc(arc_start, arc_mid, arc_end, 0.25, "F.Cu", "N_WRAP"))
    existing_wrap = _stub_staged_leg(
        "existing_wrap",
        arcs=existing_arcs,
        start=wrap_start,
        end=wrap_end,
    )
    new_wrap = _stub_staged_leg(
        "new_wrap",
        arcs=[OutputArc(wrap_start, wrap_mid, wrap_end, 0.25, "F.Cu", "N_WRAP")],
        start=wrap_start,
        end=wrap_end,
    )
    routing_tools._trim_steiner_group_shared_root_copper(
        new_wrap,
        [existing_wrap],
        {
            "new_wrap": [(wrap_root, "from")],
            "existing_wrap": [(wrap_root, "from")],
        },
        {wrap_root: {"new_wrap", "existing_wrap"}},
    )
    assert len(new_wrap.route_result.arcs) == 1
    cropped_wrap = new_wrap.route_result.arcs[0]
    expected_start, expected_mid, expected_end = _arc_xyz(10.0, 40.0)
    assert cropped_wrap.start == pytest.approx(expected_start, abs=1e-6)
    assert cropped_wrap.mid == pytest.approx(expected_mid, abs=1e-6)
    assert cropped_wrap.end == pytest.approx(expected_end, abs=1e-6)


def test_shared_root_trimmer_does_not_trim_width_mismatch_or_non_shared_roots(tmp_path):
    board = str(_write_shared_root_steiner_board(tmp_path))
    root = ("N_WIDTH", "F.Cu", 0.0, 0.0)
    existing = _stub_staged_leg(
        "existing",
        segments=[OutputSegment(0.0, 0.0, 4.0, 0.0, 0.3, "F.Cu", "N_WIDTH")],
        start=(0.0, 0.0),
        end=(4.0, 0.0),
    )
    new = _stub_staged_leg(
        "new",
        segments=[
            OutputSegment(0.0, 0.0, 4.0, 0.0, 0.25, "F.Cu", "N_WIDTH"),
            OutputSegment(4.0, 0.0, 4.0, 3.0, 0.25, "F.Cu", "N_WIDTH"),
        ],
        start=(0.0, 0.0),
        end=(4.0, 3.0),
    )
    routing_tools._trim_steiner_group_shared_root_copper(
        new,
        [existing],
        {"new": [(root, "from")], "existing": [(root, "from")]},
        {root: {"new", "existing"}},
    )
    assert len(new.route_result.segments) == 2
    error = _direct_group_clearance_error(board, [existing, new])
    assert error is not None
    assert "group legs" in error
    assert "overlap 4.0000 mm" in error

    non_shared_existing = _stub_staged_leg(
        "non_shared_existing",
        segments=[OutputSegment(10.0, 0.0, 14.0, 0.0, 0.25, "F.Cu", "N_NS")],
        start=(10.0, 0.0),
        end=(14.0, 0.0),
    )
    non_shared_new = _stub_staged_leg(
        "non_shared_new",
        segments=[
            OutputSegment(10.0, 0.0, 14.0, 0.0, 0.25, "F.Cu", "N_NS"),
            OutputSegment(14.0, 0.0, 14.0, 3.0, 0.25, "F.Cu", "N_NS"),
        ],
        start=(10.0, 0.0),
        end=(14.0, 3.0),
    )
    routing_tools._trim_steiner_group_shared_root_copper(
        non_shared_new, [non_shared_existing], {}, {}
    )
    assert len(non_shared_new.route_result.segments) == 2
    error = _direct_group_clearance_error(board, [non_shared_existing, non_shared_new])
    assert error is not None
    assert "overlap 4.0000 mm" in error


def test_shared_root_trimmer_rejects_partial_divergence_and_full_duplicate_overlaps(tmp_path):
    board = str(_write_shared_root_steiner_board(tmp_path))

    part_root = ("N_PART", "F.Cu", 0.0, 0.0)
    part_existing = _stub_staged_leg(
        "part_existing",
        segments=[OutputSegment(2.0, 0.0, 5.0, 0.0, 0.25, "F.Cu", "N_PART")],
        start=(2.0, 0.0),
        end=(5.0, 0.0),
    )
    part_new = _stub_staged_leg(
        "part_new",
        segments=[
            OutputSegment(0.0, 0.0, 1.0, 0.0, 0.25, "F.Cu", "N_PART"),
            OutputSegment(1.0, 0.0, 5.0, 0.0, 0.25, "F.Cu", "N_PART"),
        ],
        start=(0.0, 0.0),
        end=(5.0, 0.0),
    )
    routing_tools._trim_steiner_group_shared_root_copper(
        part_new,
        [part_existing],
        {"part_new": [(part_root, "from")], "part_existing": [(part_root, "from")]},
        {part_root: {"part_new", "part_existing"}},
    )
    assert len(part_new.route_result.segments) == 2
    error = _direct_group_clearance_error(board, [part_existing, part_new])
    assert error is not None
    assert "overlap 3.0000 mm" in error

    div_root = ("N_DIV", "F.Cu", 0.0, 0.0)
    div_existing = _stub_staged_leg(
        "div_existing",
        segments=[
            OutputSegment(0.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N_DIV"),
            OutputSegment(2.0, 0.0, 4.0, 0.0, 0.25, "F.Cu", "N_DIV"),
            OutputSegment(4.0, 0.0, 4.0, 2.0, 0.25, "F.Cu", "N_DIV"),
            OutputSegment(4.0, 2.0, 6.0, 2.0, 0.25, "F.Cu", "N_DIV"),
        ],
        start=(0.0, 0.0),
        end=(6.0, 2.0),
    )
    div_new = _stub_staged_leg(
        "div_new",
        segments=[
            OutputSegment(0.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N_DIV"),
            OutputSegment(2.0, 0.0, 2.0, 2.0, 0.25, "F.Cu", "N_DIV"),
            OutputSegment(2.0, 2.0, 4.0, 2.0, 0.25, "F.Cu", "N_DIV"),
            OutputSegment(4.0, 2.0, 6.0, 2.0, 0.25, "F.Cu", "N_DIV"),
        ],
        start=(0.0, 0.0),
        end=(6.0, 2.0),
    )
    routing_tools._trim_steiner_group_shared_root_copper(
        div_new,
        [div_existing],
        {"div_new": [(div_root, "from")], "div_existing": [(div_root, "from")]},
        {div_root: {"div_new", "div_existing"}},
    )
    assert len(div_new.route_result.segments) == 3
    assert all(
        not (
            round(seg.x1, 6) == 0.0
            and round(seg.y1, 6) == 0.0
            and round(seg.x2, 6) == 2.0
            and round(seg.y2, 6) == 0.0
        )
        for seg in div_new.route_result.segments
    )
    error = _direct_group_clearance_error(board, [div_existing, div_new])
    assert error is not None
    assert "overlap 2.0000 mm" in error

    full_root = ("N_FULL", "F.Cu", 0.0, 0.0)
    full_segments = [
        OutputSegment(0.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N_FULL"),
        OutputSegment(2.0, 0.0, 2.0, 2.0, 0.25, "F.Cu", "N_FULL"),
    ]
    full_existing = _stub_staged_leg(
        "full_existing",
        segments=full_segments,
        start=(0.0, 0.0),
        end=(2.0, 2.0),
    )
    full_new = _stub_staged_leg(
        "full_new",
        segments=full_segments,
        start=(0.0, 0.0),
        end=(2.0, 2.0),
    )
    routing_tools._trim_steiner_group_shared_root_copper(
        full_new,
        [full_existing],
        {"full_new": [(full_root, "from")], "full_existing": [(full_root, "from")]},
        {full_root: {"full_new", "full_existing"}},
    )
    assert len(full_new.route_result.segments) == 2
    error = _direct_group_clearance_error(board, [full_existing, full_new])
    assert error is not None
    assert "overlap 2.0000 mm" in error


def test_steiner_group_clearance_audit_characterizes_point_contacts(tmp_path):
    board = str(_write_shared_root_steiner_board(tmp_path))
    point_contacts = _stub_staged_leg(
        "point_contacts",
        segments=[
            OutputSegment(30.0, 30.0, 34.0, 30.0, 0.25, "F.Cu", "N_POINT"),
            OutputSegment(32.0, 28.0, 32.0, 32.0, 0.25, "F.Cu", "N_POINT"),
            OutputSegment(30.0, 40.0, 34.0, 40.0, 0.25, "F.Cu", "N_POINT"),
            OutputSegment(32.0, 40.0, 32.0, 44.0, 0.25, "F.Cu", "N_POINT"),
        ],
        start=(30.0, 30.0),
        end=(32.0, 44.0),
    )
    assert _direct_group_clearance_error(board, [point_contacts]) is None

    collinear_overlap = _stub_staged_leg(
        "collinear_overlap",
        segments=[
            OutputSegment(30.0, 30.0, 34.0, 30.0, 0.25, "F.Cu", "N_POINT"),
            OutputSegment(32.0, 30.0, 36.0, 30.0, 0.25, "F.Cu", "N_POINT"),
        ],
        start=(30.0, 30.0),
        end=(36.0, 30.0),
    )
    error = _direct_group_clearance_error(board, [collinear_overlap])
    assert error is not None
    assert "overlap 2.0000 mm" in error


def test_steiner_vias_identical_requires_net_position_size_drill_and_layers():
    base = OutputVia(0.0, 0.0, 0.6, 0.3, ("F.Cu", "B.Cu"), "N")
    assert routing_tools._steiner_vias_identical(
        base, OutputVia(0.0, 0.0, 0.6, 0.3, ("B.Cu", "F.Cu"), "N")
    )
    for other in (
        OutputVia(0.1, 0.0, 0.6, 0.3, ("F.Cu", "B.Cu"), "N"),
        OutputVia(0.0, 0.1, 0.6, 0.3, ("F.Cu", "B.Cu"), "N"),
        OutputVia(0.0, 0.0, 0.7, 0.3, ("F.Cu", "B.Cu"), "N"),
        OutputVia(0.0, 0.0, 0.6, 0.4, ("F.Cu", "B.Cu"), "N"),
        OutputVia(0.0, 0.0, 0.6, 0.3, ("F.Cu", "In1.Cu"), "N"),
        OutputVia(0.0, 0.0, 0.6, 0.3, ("F.Cu", "B.Cu"), "M"),
    ):
        assert not routing_tools._steiner_vias_identical(base, other)


def test_shared_root_trimmer_dedupes_root_via_and_shared_arc():
    def _leg(
        sid: str,
        *,
        segments,
        arcs=(),
        vias=(),
        end,
        end_layer: str = "F.Cu",
    ):
        return SimpleNamespace(
            sid=sid,
            route_result=SimpleNamespace(
                segments=list(segments),
                arcs=list(arcs),
                vias=list(vias),
            ),
            start_xy=(0.0, 0.0),
            end_xy=end,
            start_layer="F.Cu",
            end_layer=end_layer,
        )

    via_root = ("N_VIA", "F.Cu", 0.0, 0.0)
    via_leg1 = _leg(
        "via1",
        segments=[
            OutputSegment(0.0, 0.0, 4.0, 0.0, 0.25, "B.Cu", "N_VIA"),
            OutputSegment(4.0, 0.0, 6.0, 1.0, 0.25, "B.Cu", "N_VIA"),
        ],
        vias=[OutputVia(0.0, 0.0, 0.6, 0.3, ("F.Cu", "B.Cu"), "N_VIA")],
        end=(6.0, 1.0),
        end_layer="B.Cu",
    )
    via_leg2 = _leg(
        "via2",
        segments=[
            OutputSegment(0.0, 0.0, 4.0, 0.0, 0.25, "B.Cu", "N_VIA"),
            OutputSegment(4.0, 0.0, 4.0, 3.0, 0.25, "B.Cu", "N_VIA"),
        ],
        vias=[OutputVia(0.0, 0.0, 0.6, 0.3, ("F.Cu", "B.Cu"), "N_VIA")],
        end=(4.0, 3.0),
        end_layer="B.Cu",
    )
    routing_tools._trim_steiner_group_shared_root_copper(
        via_leg2,
        [via_leg1],
        {"via1": [(via_root, "from")], "via2": [(via_root, "from")]},
        {via_root: {"via1", "via2"}},
    )
    assert via_leg2.route_result.vias == []
    assert len(via_leg2.route_result.segments) == 1
    remaining = via_leg2.route_result.segments[0]
    assert (round(remaining.x1, 6), round(remaining.y1, 6)) == (4.0, 0.0)
    assert (round(remaining.x2, 6), round(remaining.y2, 6)) == (4.0, 3.0)

    arc_root = ("N_ARC", "F.Cu", 0.0, 0.0)
    arc_leg1 = _leg(
        "arc1",
        segments=[
            OutputSegment(0.0, 0.0, 1.0, 0.0, 0.25, "F.Cu", "N_ARC"),
            OutputSegment(2.0, 0.0, 6.0, 1.0, 0.25, "F.Cu", "N_ARC"),
        ],
        arcs=[OutputArc((1.0, 0.0), (1.5, 0.5), (2.0, 0.0), 0.25, "F.Cu", "N_ARC")],
        end=(6.0, 1.0),
    )
    arc_leg2 = _leg(
        "arc2",
        segments=[
            OutputSegment(0.0, 0.0, 1.0, 0.0, 0.25, "F.Cu", "N_ARC"),
            OutputSegment(2.0, 0.0, 2.0, 4.0, 0.25, "F.Cu", "N_ARC"),
        ],
        arcs=[OutputArc((1.0, 0.0), (1.5, 0.5), (2.0, 0.0), 0.25, "F.Cu", "N_ARC")],
        end=(2.0, 4.0),
    )
    routing_tools._trim_steiner_group_shared_root_copper(
        arc_leg2,
        [arc_leg1],
        {"arc1": [(arc_root, "from")], "arc2": [(arc_root, "from")]},
        {arc_root: {"arc1", "arc2"}},
    )
    assert arc_leg2.route_result.arcs == []
    assert len(arc_leg2.route_result.segments) == 1
    remaining = arc_leg2.route_result.segments[0]
    assert (round(remaining.x1, 6), round(remaining.y1, 6)) == (2.0, 0.0)
    assert (round(remaining.x2, 6), round(remaining.y2, 6)) == (2.0, 4.0)


def test_shared_root_trimmer_updates_via_sites_and_layers_for_mixed_vias():
    root = ("N_MULTI", "F.Cu", 0.0, 0.0)
    shared_sites = [
        {"pos": [0.0, 0.0], "to_layer": "B.Cu"},
        {"pos": [2.0, 0.0], "to_layer": "In1.Cu"},
    ]
    existing = _stub_staged_leg(
        "existing",
        segments=[
            OutputSegment(0.0, 0.0, 2.0, 0.0, 0.25, "B.Cu", "N_MULTI"),
            OutputSegment(2.0, 0.0, 4.0, 0.0, 0.25, "In1.Cu", "N_MULTI"),
        ],
        vias=[
            OutputVia(0.0, 0.0, 0.6, 0.3, ("F.Cu", "B.Cu"), "N_MULTI"),
            OutputVia(2.0, 0.0, 0.6, 0.3, ("B.Cu", "In1.Cu"), "N_MULTI"),
        ],
        via_sites=shared_sites,
        layers_used=["F.Cu", "B.Cu", "In1.Cu"],
        start=(0.0, 0.0),
        end=(4.0, 0.0),
        end_layer="In1.Cu",
    )
    retained_site = {"pos": [4.0, 0.0], "to_layer": "F.Cu"}
    new = _stub_staged_leg(
        "new",
        segments=[
            OutputSegment(0.0, 0.0, 2.0, 0.0, 0.25, "B.Cu", "N_MULTI"),
            OutputSegment(2.0, 0.0, 4.0, 0.0, 0.25, "In1.Cu", "N_MULTI"),
            OutputSegment(4.0, 0.0, 6.0, 0.0, 0.25, "F.Cu", "N_MULTI"),
        ],
        vias=[
            OutputVia(0.0, 0.0, 0.6, 0.3, ("F.Cu", "B.Cu"), "N_MULTI"),
            OutputVia(2.0, 0.0, 0.6, 0.3, ("B.Cu", "In1.Cu"), "N_MULTI"),
            OutputVia(4.0, 0.0, 0.6, 0.3, ("In1.Cu", "F.Cu"), "N_MULTI"),
        ],
        via_sites=[*shared_sites, retained_site],
        layers_used=["F.Cu", "B.Cu", "In1.Cu", "F.Cu"],
        start=(0.0, 0.0),
        end=(6.0, 0.0),
    )
    routing_tools._trim_steiner_group_shared_root_copper(
        new,
        [existing],
        {"new": [(root, "from")], "existing": [(root, "from")]},
        {root: {"new", "existing"}},
    )
    assert len(new.route_result.segments) == 1
    assert new.route_result.segments[0].layer == "F.Cu"
    assert [(via.x, via.y) for via in new.route_result.vias] == [(4.0, 0.0)]
    assert new.route_result.via_sites == [retained_site]
    assert new.route_result.layers_used == ["In1.Cu", "F.Cu"]
    assert new.layers_used == ["In1.Cu", "F.Cu"]

    # Missing/empty via_sites metadata is normalized without crashing.
    root_none = ("N_NONE", "F.Cu", 0.0, 0.0)
    existing_none = _stub_staged_leg(
        "existing_none",
        segments=[OutputSegment(0.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N_NONE")],
        start=(0.0, 0.0),
        end=(2.0, 0.0),
    )
    new_none = _stub_staged_leg(
        "new_none",
        segments=[
            OutputSegment(0.0, 0.0, 2.0, 0.0, 0.25, "F.Cu", "N_NONE"),
            OutputSegment(2.0, 0.0, 4.0, 0.0, 0.25, "F.Cu", "N_NONE"),
        ],
        via_sites=None,
        layers_used=["F.Cu"],
        start=(0.0, 0.0),
        end=(4.0, 0.0),
    )
    routing_tools._trim_steiner_group_shared_root_copper(
        new_none,
        [existing_none],
        {"new_none": [(root_none, "from")], "existing_none": [(root_none, "from")]},
        {root_none: {"new_none", "existing_none"}},
    )
    assert new_none.route_result.via_sites == []
    assert new_none.route_result.layers_used == ["F.Cu"]


def test_execute_steiner_group_via_after_shove_uses_working_snapshot(monkeypatch, tools, tmp_path):
    board = str(_write_shove_before_via_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    assert plan["unrouted"] == []
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    assert len(group_ids) == 5
    q3_sid = next(sid for sid in group_ids if sid.endswith("->Q3.1"))
    base_data = load_pcb(board)
    base_foreign = _segments_for_net(base_data, "FOREIGN")
    assert len(base_foreign) == 1

    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is True, result
    assert result["written"] is True
    assert result["written_ids"] == result["written_subnets"] == group_ids
    assert result["failed_ids"] == result["failed_subnets"] == []
    assert all(record["status"] == "written" for record in result["results"])
    q3_record = next(record for record in result["results"] if record["subnet_id"] == q3_sid)
    assert len(q3_record["vias"]) == 1
    via = q3_record["vias"][0]
    # On the base snapshot this automatic site at (50.3, 46.3) overlaps the
    # FOREIGN track at x=49.75; after leg S1->S2 shoves it left in the
    # working snapshot the base site is clean and first-choice.
    assert (via["x"], via["y"]) == (50.3, 46.3), q3_record["vias"]
    base_violations = routing_tools.check_vias(
        board,
        [
            routing_tools.ProposedVia(
                x=via["x"],
                y=via["y"],
                diameter=via["diameter"],
                drill=via["drill"],
                layers=tuple(via["layers"]),
                net=via["net"],
            )
        ],
        data=base_data,
    )
    assert any(
        violation.kind == "track" and violation.detail.get("obstacle_net") == "FOREIGN"
        for violation in base_violations
    ), base_violations
    final_data = load_pcb(board)
    final_foreign = _segments_for_net(final_data, "FOREIGN")
    assert len(final_foreign) == 1
    assert final_foreign != base_foreign
    assert final_foreign[0]["start"][0] < 49.75
    assert len(routing_tools.copper_components(board, "BR")) == 1
    for pad_key in (("Q1", "1"), ("Q2", "1"), ("Q3", "1"), ("Q4", "1")):
        assert routing_tools.pads_connected(board, "BR", ("Q1", "1"), pad_key)
    grouped_drc = _kicad_drc_violations(board, tmp_path)
    if grouped_drc:
        for serious in ("clearance", "shorting_items", "tracks_crossing", "copper_clearance"):
            assert not grouped_drc.get(serious), grouped_drc[serious]
        for violation in grouped_drc.get("track_dangling", []):
            descriptions = " ".join(
                str(item.get("description", "")) for item in violation.get("items", [])
            )
            assert "[BR]" not in descriptions, violation
    assert plan_obj.executed == set(group_ids)


def test_steiner_group_connectivity_handles_zero_initial_copper(tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    base_data = load_pcb(board)
    entries = [
        {
            "subnet_id": "ZERO:#steiner.2.0,2.0->#steiner.4.0,2.0",
            "net": "ZERO",
            "from": {"ref": "#steiner", "pad": "2.0,2.0", "xy": [2.0, 2.0]},
            "to": {"ref": "#steiner", "pad": "4.0,2.0", "xy": [4.0, 2.0]},
            "path": [
                {"layer": "F.Cu", "col": 0, "row": 0},
                {"layer": "F.Cu", "col": 0, "row": 0},
            ],
        }
    ]
    leg = SimpleNamespace(
        sid=entries[0]["subnet_id"],
        net="ZERO",
        start_xy=(2.0, 2.0),
        end_xy=(4.0, 2.0),
        start_layer="F.Cu",
        end_layer="F.Cu",
    )
    one_segment = list(base_data)
    one_segment.append(
        routing_tools._segment_to_sexp(
            OutputSegment(x1=2.0, y1=2.0, x2=4.0, y2=2.0, width=0.25, layer="F.Cu", net="ZERO")
        )
    )
    assert (
        routing_tools._steiner_group_connectivity_error(
            board, [leg], one_segment, entries, ["ZERO"], {"ZERO": []}
        )
        is None
    )
    two_segments = list(one_segment)
    two_segments.append(
        routing_tools._segment_to_sexp(
            OutputSegment(x1=5.0, y1=2.0, x2=6.0, y2=2.0, width=0.25, layer="F.Cu", net="ZERO")
        )
    )
    disconnected = routing_tools._steiner_group_connectivity_error(
        board, [leg], two_segments, entries, ["ZERO"], {"ZERO": []}
    )
    assert disconnected is not None
    assert "has 2 copper islands" in disconnected
    assert "was 0" in disconnected


@pytest.mark.parametrize("fail_call_index", [0, 2])
def test_execute_steiner_group_route_failure_on_early_or_middle_leg(
    monkeypatch, tools, tmp_path, fail_call_index
):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_route = routing_tools.auto_route_pair
    calls: list[tuple[str, str]] = []

    def fail_selected_leg(req, data=None, *, cancel=None):
        calls.append((str(req.ref_a), str(req.ref_b)))
        if len(calls) == fail_call_index + 1:
            raise RouteFailure(f"blocked by test obstacle on call {fail_call_index}")
        return real_route(req, data=data, cancel=cancel)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fail_selected_leg)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert result["skipped_ids"] == result["skipped_subnets"] == []
    assert len(calls) == fail_call_index + 1
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    by_id = {record["subnet_id"]: record for record in result["results"]}
    failing_sid = group_ids[fail_call_index]
    failing = by_id[failing_sid]
    assert failing["status"] == "route-failure"
    assert f"blocked by test obstacle on call {fail_call_index}" in failing["reason"]
    for sid in group_ids:
        if sid == failing_sid:
            continue
        record = by_id[sid]
        assert record["status"] == "route-failure"
        assert record["reason_code"] == "steiner_branch_aborted"
        assert failing_sid in record["reason"]
        assert "no leg of this branch was written" in record["reason"]
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert result["checkpoint_id"] is None
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_steiner_group_write_failure_reports_all_legs(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()

    def fail_save(path, data):
        raise OSError("simulated disk full on group save")

    monkeypatch.setattr(routing_tools, "save_pcb", fail_save)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert result["backup_path"] is None
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    for record in result["results"]:
        assert record["status"] == "write-failed"
        assert "simulated disk full on group save" in record["reason"]
        assert record["failure_category"] == "write_failed"
        assert record["failure_group"] is None
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert _segments_for_net(load_pcb(board), "BR") == []
    assert plan_obj.executed == set()


def test_execute_steiner_group_restore_failure_reports_partial_write(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()

    def fail_restore(path, payload):
        raise OSError("simulated disk full during group restore")

    monkeypatch.setattr(routing_tools, "points_connected", lambda *args, **kwargs: False)
    monkeypatch.setattr(routing_tools, "_atomic_write_bytes", fail_restore)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["written"] is True
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == group_ids
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    for record in result["results"]:
        assert record["status"] == "postcheck-failed"
        assert record["restored"] is False
        assert record["partial_write"] is True
        assert "board could not be restored" in record["reason"]
        assert "simulated disk full during group restore" in record["reason"]
        assert record["warning"] and board + ".bak" in record["warning"]
        assert record["backup_path"] == board + ".bak"
    assert Path(board).read_bytes() != before
    assert Path(board + ".bak").read_bytes() == before
    assert plan_obj.executed == set()


def test_execute_steiner_group_cancellation_writes_nothing(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    real_route = routing_tools.auto_route_pair
    calls: list[int] = []

    def cancel_second_leg(req, data=None, *, cancel=None):
        calls.append(1)
        if len(calls) == 2:
            if cancel is not None:
                cancel.cancel()
            raise RouteCancelled("cancel requested by test")
        return real_route(req, data=data, cancel=cancel)

    monkeypatch.setattr(routing_tools, "auto_route_pair", cancel_second_leg)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["cancelled"] is True
    assert result["reason"] == "cancelled"
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["checkpoint_id"] is None
    assert result["checkpoint_sha256"] is None
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    assert {record["status"] for record in result["results"]} == {"not-attempted"}
    assert all("cancelled" in record["reason"] for record in result["results"])
    assert len(calls) == 2
    assert Path(board).read_bytes() == before
    assert not Path(board + ".bak").exists()
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_steiner_group_external_conflict_writes_nothing(monkeypatch, tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    external_bytes = before + b"\n"
    external_hash = hashlib.sha256(external_bytes).hexdigest()
    real_route = routing_tools.auto_route_pair
    calls: list[int] = []

    def external_save_during_second_leg(req, data=None, *, cancel=None):
        calls.append(1)
        if len(calls) == 2:
            Path(board).write_bytes(external_bytes)
        return real_route(req, data=data, cancel=cancel)

    monkeypatch.setattr(routing_tools, "auto_route_pair", external_save_during_second_leg)
    result = _execute(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["reason"] == "external_conflict"
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["checkpoint_id"] is None
    assert result["checkpoint_sha256"] is None
    assert result["board_sha256_after"] == external_hash
    assert [record["subnet_id"] for record in result["results"]] == group_ids
    assert {record["status"] for record in result["results"]} == {"external-conflict"}
    assert all(record["failure_category"] == "external_conflict" for record in result["results"])
    assert Path(board).read_bytes() == external_bytes
    assert not Path(board + ".bak").exists()
    assert not list(Path(board).with_name("route-checkpoints").rglob("*.json"))
    assert plan_obj.executed == set()


def test_execute_steiner_group_waypoint_override_is_honored_and_atomic(
    monkeypatch, tools, tmp_path
):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    q4_sid = next(sid for sid in group_ids if sid.endswith("->Q4.1"))
    requests: list[RouteRequest] = []
    real_route = routing_tools.auto_route_pair

    def record_route(req, data=None, *, cancel=None):
        requests.append(req)
        return real_route(req, data=data, cancel=cancel)

    monkeypatch.setattr(routing_tools, "auto_route_pair", record_route)
    override_waypoints = [{"kind": "waypoint", "pos": [51.0, 46.5], "tol_mm": 0.25}]
    result = _execute(
        tools,
        plan["plan_id"],
        board,
        overrides={q4_sid: {"waypoints": override_waypoints}},
    )
    assert result["success"] is True, result
    assert result["written_ids"] == result["written_subnets"] == group_ids
    assert all(record["status"] == "written" for record in result["results"])
    q4_request = next(req for req in requests if req.ref_b == "Q4")
    assert [dict(item) for item in q4_request.waypoints] == override_waypoints
    assert q4_request.soft_corridor is None
    assert all(req.soft_corridor is not None for req in requests if req.ref_b != "Q4")
    q4_record = next(record for record in result["results"] if record["subnet_id"] == q4_sid)
    vertices = {
        (round(float(segment["x1"]), 6), round(float(segment["y1"]), 6))
        for segment in q4_record["segments"]
    } | {
        (round(float(segment["x2"]), 6), round(float(segment["y2"]), 6))
        for segment in q4_record["segments"]
    }
    assert (51.0, 46.5) in vertices
    _assert_branch_copper_connected(board)

    failing_dir = tmp_path / "failing"
    failing_dir.mkdir()
    failing_board = str(_write_branch_steiner_board(failing_dir))
    failing_plan = _plan(failing_board, nets=["BR"], options=_options(max_iterations=5))
    assert failing_plan["success"] is True, failing_plan
    failing_plan_obj, failing_group_ids = _branch_group_details(failing_plan["plan_id"])
    before_fail = Path(failing_board).read_bytes()
    q3_sid = next(sid for sid in failing_group_ids if sid.endswith("->Q3.1"))
    calls: list[int] = []

    def violate_override_waypoint(req, data=None, *, cancel=None):
        calls.append(1)
        res = real_route(req, data=data, cancel=cancel)
        if req.ref_b == "Q3":
            res.waypoint_violated = True
            res.violated_waypoints = [(50.0, 47.0)]
        return res

    monkeypatch.setattr(routing_tools, "auto_route_pair", violate_override_waypoint)
    failing_result = _execute(
        tools,
        failing_plan["plan_id"],
        failing_board,
        overrides={
            q3_sid: {"waypoints": [{"kind": "waypoint", "pos": [50.0, 47.0], "tol_mm": 0.25}]}
        },
    )
    assert failing_result["success"] is False
    assert failing_result["written"] is False
    assert failing_result["written_ids"] == failing_result["written_subnets"] == []
    assert failing_result["failed_ids"] == failing_result["failed_subnets"] == failing_group_ids
    failing_records = {record["subnet_id"]: record for record in failing_result["results"]}
    q3_record = failing_records[q3_sid]
    assert q3_record["status"] == "waypoint-violation"
    assert q3_record["violated_waypoints"] == [[50.0, 47.0]]
    for sid in failing_group_ids:
        if sid == q3_sid:
            continue
        assert failing_records[sid]["status"] == "route-failure"
        assert failing_records[sid]["reason_code"] == "steiner_branch_aborted"
    assert len(calls) == 4
    assert Path(failing_board).read_bytes() == before_fail
    assert not Path(failing_board + ".bak").exists()
    assert failing_result["checkpoint_id"] is None
    assert failing_plan_obj.executed == set()


def test_execute_steiner_group_via_pairs_override_is_honored_and_failure_atomic(
    monkeypatch, tools, tmp_path
):
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    board = str(_write_multilayer_branch_steiner_board(ok_dir))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    plan_obj, group_ids = _branch_group_details(plan["plan_id"])
    q1_sid = next(sid for sid in group_ids if sid.endswith("->Q1.1"))
    requests: list[RouteRequest] = []
    real_route = routing_tools.auto_route_pair

    def record_route(req, data=None, *, cancel=None):
        requests.append(req)
        return real_route(req, data=data, cancel=cancel)

    monkeypatch.setattr(routing_tools, "auto_route_pair", record_route)
    result = _execute(
        tools,
        plan["plan_id"],
        board,
        overrides={q1_sid: {"via_pairs": [["F.Cu", "B.Cu"]]}},
    )
    assert result["success"] is True, result
    assert result["written_ids"] == result["written_subnets"] == group_ids
    q1_request = next(req for req in requests if req.ref_b == "Q1")
    assert q1_request.via_pairs == (("F.Cu", "B.Cu"),)
    assert all(record["status"] == "written" for record in result["results"])
    q1_record = next(record for record in result["results"] if record["subnet_id"] == q1_sid)
    assert q1_record["vias"]
    assert len(routing_tools.copper_components(board, "BR")) == 1
    for pad_key in (("Q1", "1"), ("Q2", "1"), ("Q3", "1"), ("Q4", "1")):
        assert routing_tools.pads_connected(board, "BR", ("Q1", "1"), pad_key)

    fail_dir = tmp_path / "fail"
    fail_dir.mkdir()
    failing_board = str(_write_multilayer_branch_steiner_board(fail_dir))
    failing_plan = _plan(failing_board, nets=["BR"], options=_options(max_iterations=5))
    assert failing_plan["success"] is True, failing_plan
    failing_plan_obj, failing_group_ids = _branch_group_details(failing_plan["plan_id"])
    failing_q1 = next(sid for sid in failing_group_ids if sid.endswith("->Q1.1"))
    before_fail = Path(failing_board).read_bytes()
    failing_result = _execute(
        tools,
        failing_plan["plan_id"],
        failing_board,
        overrides={failing_q1: {"via_pairs": [["F.Cu", "In1.Cu"]]}},
    )
    assert failing_result["success"] is False
    assert failing_result["written"] is False
    assert failing_result["written_ids"] == failing_result["written_subnets"] == []
    assert failing_result["failed_ids"] == failing_result["failed_subnets"] == failing_group_ids
    failing_records = {record["subnet_id"]: record for record in failing_result["results"]}
    assert failing_records[failing_q1]["status"] == "route-failure"
    assert failing_records[failing_q1]["failure_category"] == "via_transition_not_allowed"
    for sid in failing_group_ids:
        if sid == failing_q1:
            continue
        assert failing_records[sid]["status"] == "route-failure"
        assert failing_records[sid]["reason_code"] == "steiner_branch_aborted"
    assert Path(failing_board).read_bytes() == before_fail
    assert not Path(failing_board + ".bak").exists()
    assert failing_result["checkpoint_id"] is None
    assert failing_plan_obj.executed == set()


def test_preflight_is_per_entry_dry_run_for_steiner_group(tools, tmp_path):
    board = str(_write_branch_steiner_board(tmp_path))
    plan = _plan(board, nets=["BR"], options=_options(max_iterations=5))
    assert plan["success"] is True, plan
    _, group_ids = _branch_group_details(plan["plan_id"])
    before = Path(board).read_bytes()
    preflight = _preflight(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": [group_ids[0]]},
    )
    assert preflight["success"] is True
    assert preflight["results"][0]["status"] == "feasible"
    assert Path(board).read_bytes() == before
    execute = _execute(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": [group_ids[0]]},
    )
    assert execute["success"] is False
    assert execute["written"] is False
    assert execute["results"][0]["reason_code"] == "steiner_branch_partial_selection"
    assert Path(board).read_bytes() == before


_NON_BOOL_FLAG_VALUES = ["yes", "true", "false", "1", 1, 0, 1.0, [True], {"x": 1}, None]


@pytest.mark.parametrize("flag", ["include_congestion_map", "include_detailed_guide"])
def test_plan_direct_tool_rejects_non_bool_flags(monkeypatch, tools, board_copy, flag):
    calls: list = []

    def spy(*args, **kwargs):
        calls.append(1)
        raise AssertionError("invalid flag reached planning")

    monkeypatch.setattr(routing_tools, "_build_route_plan_sync", spy)
    before = Path(board_copy).read_bytes()
    for value in _NON_BOOL_FLAG_VALUES:
        result = asyncio.run(
            tools["pcb_route_plan"](
                board_copy,
                nets=["VCC"],
                options=_options(max_iterations=1),
                **{flag: value},
            )
        )
        assert "error" in result
        assert flag in result["error"]
        assert "JSON boolean" in result["error"]
    assert calls == []
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_plan_direct_tool_accepts_real_bool_flags(tools, board_copy):
    both_true = asyncio.run(
        tools["pcb_route_plan"](
            board_copy,
            nets=["VCC"],
            options=_options(max_iterations=1),
            include_congestion_map=True,
            include_detailed_guide=True,
        )
    )
    assert both_true["success"] is True
    assert both_true["detail"] == "full"
    assert "congestion_map" in both_true
    assert both_true["subnets"][0]["anchors"]
    both_false = asyncio.run(
        tools["pcb_route_plan"](
            board_copy,
            nets=["VCC"],
            options=_options(max_iterations=1),
            include_congestion_map=False,
            include_detailed_guide=False,
        )
    )
    assert both_false["success"] is True
    assert both_false["detail"] == "soft"
    assert "congestion_map" not in both_false
    assert "anchors" not in both_false["subnets"][0]


def _mcp_result_payload(result):
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        return data
    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"unexpected MCP call result: {result!r}")


@pytest.mark.parametrize("flag", ["include_congestion_map", "include_detailed_guide"])
def test_mcp_transport_rejects_non_bool_flags(monkeypatch, board_copy, flag):
    from fastmcp import Client, FastMCP

    from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools

    calls: list = []

    def spy(*args, **kwargs):
        calls.append(1)
        raise AssertionError("invalid flag reached planning")

    monkeypatch.setattr(routing_tools, "_build_route_plan_sync", spy)
    mcp = FastMCP("bool-validation")
    register_pcb_routing_tools(mcp)
    before = Path(board_copy).read_bytes()
    options = _options(max_iterations=1)

    async def scenario():
        tool = await mcp.get_tool("pcb_route_plan")
        assert tool.parameters["properties"][flag]["type"] == "boolean"
        async with Client(mcp) as client:
            for value in _NON_BOOL_FLAG_VALUES:
                args = {
                    "pcb_path": board_copy,
                    "nets": ["VCC"],
                    "options": options,
                    flag: value,
                }
                with pytest.raises(Exception) as excinfo:
                    await client.call_tool("pcb_route_plan", args)
                message = str(excinfo.value)
                assert flag in message
                assert "valid boolean" in message

    asyncio.run(scenario())
    assert calls == []
    assert Path(board_copy).read_bytes() == before
    assert not Path(board_copy + ".bak").exists()


def test_mcp_transport_accepts_real_bool_flags(monkeypatch, board_copy):
    from fastmcp import Client, FastMCP

    from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools

    calls: list = []
    original = routing_tools._build_route_plan_sync

    def spy(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(routing_tools, "_build_route_plan_sync", spy)
    mcp = FastMCP("bool-validation-ok")
    register_pcb_routing_tools(mcp)
    options = _options(max_iterations=1)

    async def scenario():
        async with Client(mcp) as client:
            tools_list = await client.list_tools()
            assert any(tool.name == "pcb_route_plan" for tool in tools_list)
            all_true = await client.call_tool(
                "pcb_route_plan",
                {
                    "pcb_path": board_copy,
                    "nets": ["VCC"],
                    "options": options,
                    "include_congestion_map": True,
                    "include_detailed_guide": True,
                },
            )
            payload_true = _mcp_result_payload(all_true)
            assert payload_true["success"] is True
            assert payload_true["detail"] == "full"
            assert "congestion_map" in payload_true
            all_false = await client.call_tool(
                "pcb_route_plan",
                {
                    "pcb_path": board_copy,
                    "nets": ["VCC"],
                    "options": options,
                    "include_congestion_map": False,
                    "include_detailed_guide": False,
                },
            )
            payload_false = _mcp_result_payload(all_false)
            assert payload_false["success"] is True
            assert payload_false["detail"] == "soft"
            assert "congestion_map" not in payload_false

    asyncio.run(scenario())
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# Issue #543 P1: iteration control, preflight, taxonomy, replan, checkpoints
# ---------------------------------------------------------------------------


def test_plan_summary_reports_iteration_control_and_small_budget_determinism(board_copy):
    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)
    before_files = sorted(path.name for path in Path(board_copy).parent.iterdir())
    options = _options(max_iterations=1, stagnation_patience=2)
    first = _plan(board_copy, nets=["GND", "VCC"], options=options)
    second = _plan(board_copy, nets=["GND", "VCC"], options=options)

    def normalized(payload: dict) -> str:
        return json.dumps({k: v for k, v in payload.items() if k != "plan_id"}, sort_keys=True)

    assert normalized(first) == normalized(second)
    summary = first["summary"]
    assert summary["stopped_reason"] == "max_iterations"
    assert summary["max_iterations"] == 1
    assert summary["stagnation_patience"] == 2
    assert summary["options"] == options
    assert summary["overflow_trend"] == [pytest.approx(summary["overflow_trend"][0])]
    assert len(summary["overflow_trend"]) == 1
    assert len(summary["iteration_history"]) == 1
    history_entry = summary["iteration_history"][0]
    assert history_entry["iteration"] == 0
    assert history_entry["pres_fac"] == pytest.approx(options.get("pres_fac_init", 1.0))

    bigger = _plan(
        board_copy,
        nets=["GND", "VCC"],
        options=_options(max_iterations=2, stagnation_patience=1),
    )
    assert bigger["summary"]["max_iterations"] == 2
    assert bigger["summary"]["stagnation_patience"] == 1
    assert bigger["summary"]["stopped_reason"] in {
        "converged",
        "max_iterations",
        "stagnant",
    }
    assert len(bigger["summary"]["overflow_trend"]) == bigger["summary"]["iterations"] <= 2
    assert _sha256(board_copy) == before_hash
    assert _mtime_ns(board_copy) == before_mtime
    assert sorted(path.name for path in Path(board_copy).parent.iterdir()) == before_files
    assert not Path(board_copy + ".bak").exists()

    for bad_value in (0, -1, True, 1.5, "2"):
        invalid = _plan(
            board_copy,
            nets=["GND", "VCC"],
            options=_options(stagnation_patience=bad_value),
        )
        assert "stagnation_patience" in invalid["error"]


def test_preflight_reports_feasibility_without_writes(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    subnet_ids = {entry["subnet_id"] for entry in plan["subnets"]}
    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)
    before_files = sorted(path.name for path in Path(board_copy).parent.iterdir())
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    before_identity = plan_obj.identity
    before_options = dict(plan_obj.options)
    before_entries = json.dumps(plan_obj.entries, sort_keys=True)

    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route_follow(req, data),
    )
    _allow_vias(monkeypatch)

    result = _preflight(tools, plan["plan_id"], board_copy)
    assert result["success"] is True, result
    assert result["plan_id"] == plan["plan_id"]
    assert result["dry_run"] is True
    assert result["written"] is False
    assert result["board_sha256_before"] == before_hash
    assert result["board_sha256_after"] == before_hash
    assert result["board_unchanged"] is True
    assert result["summary"] == {
        "total": 2,
        "feasible": 2,
        "blocked": 0,
        "skipped": 0,
        "planning_unrouted": 0,
        "not_realizable_by_pns": 0,
        "actionable_constraint": 0,
    }
    results = {entry["subnet_id"]: entry for entry in result["results"]}
    assert set(results) == subnet_ids
    for entry in results.values():
        assert entry["status"] == "feasible"
        assert entry["feasible"] is True
        assert entry["blocking_class"] is None
        assert entry["blocking_reason"] is None
        assert entry["failure_category"] is None
        assert entry["failure_group"] is None
        assert entry["suggested_action"] is None
        assert entry["corridor"]["regions"]
        assert entry["allowed_layers"]
        assert entry["preferred_layers"]
        assert isinstance(entry["via_budget"], int)
        assert entry["pads"]
        assert entry["refs"] == entry["nearby_refs"]
        assert isinstance(entry["hotspots"], list)
        assert set(entry["failure_context"]) == {"nets", "pads", "refs", "hotspots"}
        assert entry["route"]["segments"]
        assert entry["route"]["layers_used"]

    assert _sha256(board_copy) == before_hash
    assert _mtime_ns(board_copy) == before_mtime
    assert sorted(path.name for path in Path(board_copy).parent.iterdir()) == before_files
    assert not Path(board_copy + ".bak").exists()
    assert not Path(board_copy).with_name("route-checkpoints").exists()
    assert plan_obj.identity == before_identity
    assert plan_obj.executed == set()
    assert plan_obj.options == before_options
    assert json.dumps(plan_obj.entries, sort_keys=True) == before_entries

    vcc_id = next(entry["subnet_id"] for entry in plan["subnets"] if entry["net"] == "VCC")
    skipped = _preflight(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [vcc_id]},
        overrides={vcc_id: {"skip": True}},
    )
    assert skipped["success"] is True
    assert skipped["summary"]["total"] == 1
    assert skipped["summary"]["skipped"] == 1
    skipped_record = skipped["results"][0]
    assert skipped_record["status"] == "skipped"
    assert skipped_record["feasible"] is False
    assert skipped_record["blocking_class"] is None
    assert skipped_record["blocking_reason"] == "skipped_by_override"
    assert _sha256(board_copy) == before_hash


def test_no_pro_board_preflight_and_execute_use_plan_clearance(
    tools, tmp_path, isolated_project_search
):
    """A reference board copied without its .kicad_pro must plan, preflight
    and route through Stage C using options.clearance_mm/track_width_mm
    instead of failing with a missing-design-rules clearance error."""
    board = tmp_path / "reference_copy.kicad_pcb"
    shutil.copy(_INTEGRATION_FIXTURE, board)
    assert not board.with_suffix(".kicad_pro").exists()
    board_path = str(board)

    plan = _plan(board_path, nets=["VCC"], options=_options(max_iterations=1))
    assert plan["success"] is True
    assert len(plan["subnets"]) == 1
    subnet_id = plan["subnets"][0]["subnet_id"]

    preflight = _preflight(tools, plan["plan_id"], board_path)
    assert preflight["success"] is True, preflight
    preflight_record = preflight["results"][0]
    assert preflight_record["status"] == "feasible"
    assert preflight_record["feasible"] is True
    assert preflight_record["blocking_class"] is None
    assert "design_rules" not in json.dumps(preflight)

    executed = _execute(tools, plan["plan_id"], board_path)
    assert executed["success"] is True, executed
    assert executed["written_ids"] == [subnet_id]
    record = executed["results"][0]
    assert record["status"] == "written"
    assert record["segments"]
    assert "design_rules" not in json.dumps(executed)


def test_plan_clearance_propagates_to_preflight_execute_overrides_and_replan(
    monkeypatch, tools, board_copy
):
    plan = _plan(
        board_copy,
        nets=["GND", "VCC"],
        options=_options(clearance_mm=0.27, track_width_mm=0.3, max_iterations=1),
        include_detailed_guide=True,
    )
    assert plan["success"] is True
    entries = {entry["net"]: entry for entry in plan["subnets"]}
    vcc_id = entries["VCC"]["subnet_id"]
    gnd_id = entries["GND"]["subnet_id"]
    vcc_override = [
        {"kind": "waypoint", "pos": [50.0, 29.5], "tol_mm": 0.25},
        {"kind": "via", "pos": [48.0, 29.5], "to_layer": "B.Cu", "tol_mm": 0.25},
        {"kind": "waypoint", "pos": [40.0, 29.5], "tol_mm": 0.25},
        {"kind": "via", "pos": [38.0, 29.5], "to_layer": "F.Cu", "tol_mm": 0.25},
    ]
    requests: list[RouteRequest] = []

    def fake_route(req, data=None, *, cancel=None):
        requests.append(req)
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)

    preflight = _preflight(tools, plan["plan_id"], board_copy, selector={"subnet_ids": [vcc_id]})
    assert preflight["success"] is True, preflight
    assert requests[-1].clearance == pytest.approx(0.27)
    assert requests[-1].width == pytest.approx(0.3)
    assert requests[-1].soft_corridor is not None

    override_preflight = _preflight(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [vcc_id]},
        overrides={vcc_id: {"waypoints": vcc_override}},
    )
    assert override_preflight["success"] is True, override_preflight
    assert requests[-1].clearance == pytest.approx(0.27)
    assert requests[-1].soft_corridor is None
    assert requests[-1].waypoints

    gnd_override = entries["GND"]["anchors"]
    override_execute = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [gnd_id]},
        overrides={gnd_id: {"waypoints": gnd_override}},
    )
    assert override_execute["success"] is True, override_execute
    assert override_execute["written_ids"] == [gnd_id]
    assert requests[-1].clearance == pytest.approx(0.27)
    assert requests[-1].width == pytest.approx(0.3)
    assert requests[-1].soft_corridor is None

    replanned = _replan(
        tools,
        plan["plan_id"],
        board_copy,
        subnet_ids=[vcc_id],
        options={"max_iterations": 2},
    )
    assert replanned["success"] is True, replanned
    assert replanned["options"]["clearance_mm"] == pytest.approx(0.27)
    assert replanned["options"]["track_width_mm"] == pytest.approx(0.3)
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    assert plan_obj.options["clearance_mm"] == pytest.approx(0.27)
    assert plan_obj.options["track_width_mm"] == pytest.approx(0.3)

    post_replan_preflight = _preflight(
        tools, plan["plan_id"], board_copy, selector={"subnet_ids": [vcc_id]}
    )
    assert post_replan_preflight["success"] is True, post_replan_preflight
    assert requests[-1].clearance == pytest.approx(0.27)
    assert requests[-1].width == pytest.approx(0.3)
    assert requests[-1].soft_corridor is not None

    executed = _execute(tools, plan["plan_id"], board_copy, selector={"subnet_ids": [vcc_id]})
    assert executed["success"] is True, executed
    assert executed["written_ids"] == [vcc_id]
    assert requests[-1].clearance == pytest.approx(0.27)
    assert requests[-1].width == pytest.approx(0.3)
    assert requests[-1].soft_corridor is not None


def test_preflight_catches_planning_unrouted_and_pns_unrealizable_guides(
    monkeypatch, tools, board_copy, tmp_path
):
    sealed_board = str(_write_oversubscribed(tmp_path))
    sealed_plan = _plan(
        sealed_board,
        nets=["SEALED"],
        options=_options(max_iterations=3),
    )
    assert sealed_plan["success"] is True
    assert len(sealed_plan["unrouted"]) == 1
    sealed_entry = sealed_plan["unrouted"][0]
    assert sealed_entry["reason_code"] == "pad_isolated"
    assert sealed_entry["failure_category"] == "pad_escape_blocked"
    assert sealed_entry["failure_group"] == "pad_escape_blocked"
    assert sealed_entry["suggested_action"]
    assert set(sealed_entry["failure_context"]) == {"nets", "pads", "refs", "hotspots"}
    assert "X7" in sealed_entry["failure_context"]["refs"]
    assert sealed_entry["failure_context"]["hotspots"] == sealed_entry["hotspots"]

    sealed_before = Path(sealed_board).read_bytes()
    sealed_hash = _sha256(sealed_board)
    sealed_result = _preflight(tools, sealed_plan["plan_id"], sealed_board)
    assert sealed_result["success"] is True
    assert sealed_result["board_sha256_before"] == sealed_hash
    assert sealed_result["board_sha256_after"] == sealed_hash
    assert sealed_result["board_unchanged"] is True
    assert sealed_result["summary"]["blocked"] == 1
    assert sealed_result["summary"]["planning_unrouted"] == 1
    sealed_record = sealed_result["results"][0]
    assert sealed_record["status"] == "blocked"
    assert sealed_record["feasible"] is False
    assert sealed_record["blocking_class"] == "planning_unrouted"
    assert sealed_record["blocking_reason"] == sealed_entry["reason"]
    assert sealed_record["reason_code"] == "pad_isolated"
    assert sealed_record["failure_category"] == "pad_escape_blocked"
    assert sealed_record["failure_group"] == "pad_escape_blocked"
    assert sealed_record["suggested_action"] == sealed_entry["suggested_action"]
    assert Path(sealed_board).read_bytes() == sealed_before
    assert not Path(sealed_board + ".bak").exists()

    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)

    def failing_route(req, data=None, *, cancel=None):
        raise RouteFailure(
            "route blocked by obstacle near board edge",
            last_path=[(1.0, 2.0), (3.0, 4.0)],
            detail={"obstacle": "existing copper"},
        )

    monkeypatch.setattr(routing_tools, "auto_route_pair", failing_route)
    blocked = _preflight(tools, plan["plan_id"], board_copy, selector={"nets": ["VCC"]})
    assert blocked["success"] is True
    assert blocked["written"] is False
    assert blocked["summary"]["blocked"] == 1
    assert blocked["summary"]["not_realizable_by_pns"] == 1
    record = blocked["results"][0]
    assert record["status"] == "blocked"
    assert record["feasible"] is False
    assert record["blocking_class"] == "not_realizable_by_pns"
    assert "obstacle" in record["blocking_reason"]
    assert record["failure_category"] == "obstacle_blocked"
    assert record["failure_group"] == "obstacle_blocked"
    assert (
        "obstacle" in record["suggested_action"].lower()
        or "hotspot" in record["suggested_action"].lower()
    )
    assert record["route"]["failed_path"] == [[1.0, 2.0], [3.0, 4.0]]
    assert record["failure_context"]["pads"]
    assert Path(board_copy).read_bytes() == before_bytes
    assert _sha256(board_copy) == before_hash
    assert _mtime_ns(board_copy) == before_mtime
    assert not Path(board_copy + ".bak").exists()


def test_preflight_actionable_constraint_uses_corridor_group(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=["VCC"], options=_options(max_iterations=1))
    before_hash = _sha256(board_copy)
    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route_outside_guide(req, data),
    )
    result = _preflight(tools, plan["plan_id"], board_copy)
    assert result["success"] is True
    assert result["summary"]["blocked"] == 1
    assert result["summary"]["actionable_constraint"] == 1
    record = result["results"][0]
    assert record["status"] == "blocked"
    assert record["feasible"] is False
    assert record["blocking_class"] == "actionable_constraint"
    assert record["failure_category"] == "outside_corridor"
    assert record["failure_group"] == "corridor_exhausted"
    assert record["suggested_action"]
    assert record["outside_point"]
    assert record["route"]["segments"]
    assert record["corridor"]["regions"]
    assert result["board_sha256_after"] == before_hash
    assert _sha256(board_copy) == before_hash
    assert not Path(board_copy + ".bak").exists()


def test_preflight_and_replan_reject_invalid_stale_and_changed_boards(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=["GND"], options=_options(max_iterations=1))
    before_hash = _sha256(board_copy)
    for kwargs in ({"selector": {"bogus": []}}, {"overrides": {"NOPE": {"skip": True}}}):
        bad = _preflight(tools, plan["plan_id"], board_copy, **kwargs)
        assert bad["success"] is False
        assert bad["reason"] == "invalid_argument"
        assert bad["results"] == []
    unknown = _preflight(tools, "missing-plan", board_copy)
    assert unknown["success"] is False
    assert unknown["reason"] == "plan_not_found"
    wrong_path = _preflight(
        tools,
        plan["plan_id"],
        str(Path(board_copy).with_name("other.kicad_pcb")),
    )
    assert wrong_path["success"] is False
    assert wrong_path["reason"] == "invalid_argument"
    assert _sha256(board_copy) == before_hash
    assert not Path(board_copy + ".bak").exists()

    def mutating_route(req, data=None, *, cancel=None):
        Path(board_copy).write_bytes(Path(board_copy).read_bytes() + b"\n")
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", mutating_route)
    changed = _preflight(tools, plan["plan_id"], board_copy)
    assert changed["success"] is False
    assert changed["reason"] == "board_changed"
    assert changed["written"] is False
    assert changed["board_unchanged"] is False
    assert changed["board_sha256_after"] != changed["board_sha256_before"]

    before_stale = Path(board_copy).read_bytes()
    stale_preflight = _preflight(tools, plan["plan_id"], board_copy)
    assert stale_preflight["success"] is False
    assert stale_preflight["reason"] == "stale_plan"
    assert stale_preflight["written"] is False
    stale_replan = _replan(tools, plan["plan_id"], board_copy)
    assert stale_replan["success"] is False
    assert stale_replan["reason"] == "stale_plan"
    assert stale_replan["written_ids"] == []
    assert Path(board_copy).read_bytes() == before_stale
    assert not Path(board_copy + ".bak").exists()


def test_preflight_route_cancelled_returns_structured_payload(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=["VCC"], options=_options(max_iterations=1))
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)
    before_entries = json.dumps(plan_obj.entries, sort_keys=True)
    before_options = dict(plan_obj.options)
    before_files = sorted(path.name for path in Path(board_copy).parent.iterdir())

    def cancelling_route(req, data=None, *, cancel=None):
        raise RouteCancelled("cancel requested by test")

    monkeypatch.setattr(routing_tools, "auto_route_pair", cancelling_route)
    result = _preflight(tools, plan["plan_id"], board_copy)
    assert result["success"] is False
    assert result["reason"] == "cancelled"
    assert "cancelled" in result["error"].lower()
    assert result["dry_run"] is True
    assert result["written"] is False
    assert result["results"] == []
    assert result["summary"] == routing_tools._empty_preflight_summary()
    assert result["board_sha256_before"] == before_hash
    assert result["board_sha256_after"] == before_hash
    assert result["board_unchanged"] is True
    assert Path(board_copy).read_bytes() == before_bytes
    assert _sha256(board_copy) == before_hash
    assert _mtime_ns(board_copy) == before_mtime
    assert sorted(path.name for path in Path(board_copy).parent.iterdir()) == before_files
    assert not Path(board_copy + ".bak").exists()
    assert plan_obj.executed == set()
    assert plan_obj.options == before_options
    assert json.dumps(plan_obj.entries, sort_keys=True) == before_entries

    gate_plan = _plan(board_copy, nets=["VCC"], options=_options(max_iterations=1))
    entry = gate_plan["subnets"][0]
    subnet_id = entry["subnet_id"]

    def via_route(req, data=None, *, cancel=None):
        return _fake_route_follow(
            req,
            data,
            extra_vias=[
                OutputVia(
                    x=50.0,
                    y=29.5,
                    diameter=0.6,
                    drill=0.3,
                    layers=("F.Cu", "B.Cu"),
                    net=req.net,
                )
            ],
        )

    def cancelling_gate(pcb_path, vias, *, edge_clearance_mm=None, cancel=None):
        raise RouteCancelled("gate cancelled")

    monkeypatch.setattr(routing_tools, "auto_route_pair", via_route)
    monkeypatch.setattr(routing_tools, "check_vias", cancelling_gate)
    gate_result = _preflight(
        tools,
        gate_plan["plan_id"],
        board_copy,
        overrides={subnet_id: {"waypoints": []}},
    )
    assert gate_result["success"] is False
    assert gate_result["reason"] == "cancelled"
    assert gate_result["dry_run"] is True
    assert gate_result["written"] is False
    assert gate_result["results"] == []
    assert gate_result["board_sha256_before"] == before_hash
    assert gate_result["board_sha256_after"] == before_hash
    assert gate_result["board_unchanged"] is True
    assert Path(board_copy).read_bytes() == before_bytes
    assert _sha256(board_copy) == before_hash
    assert _mtime_ns(board_copy) == before_mtime
    assert not Path(board_copy + ".bak").exists()


def test_preflight_and_replan_do_not_prune_or_corrupt_registry(monkeypatch, tools, board_copy):
    target_plan = _plan(
        board_copy,
        nets=["GND", "VCC"],
        options=_options(max_iterations=1, pitch_mm=1.0),
    )
    target_id = target_plan["plan_id"]
    entries_by_net = {entry["net"]: entry for entry in target_plan["subnets"]}
    gnd_id = entries_by_net["GND"]["subnet_id"]
    vcc_id = entries_by_net["VCC"]["subnet_id"]
    target_obj = routing_tools._ROUTE_PLANS[target_id]
    target_obj.executed.add(gnd_id)
    other_plan = _plan(board_copy, nets=["GND"], options=_options(max_iterations=1))
    expired_id = other_plan["plan_id"]
    expired_obj = routing_tools._ROUTE_PLANS[expired_id]
    expired_obj.created_at = time.time() - routing_tools._ROUTE_PLAN_TTL_SECONDS - 10.0

    def snapshot(plan):
        return (
            plan.plan_id,
            plan.pcb_path,
            plan.identity,
            json.dumps(plan.options, sort_keys=True),
            json.dumps(plan.map_payload, sort_keys=True),
            json.dumps(plan.entries, sort_keys=True),
            plan.created_at,
            sorted(plan.executed),
        )

    baseline = {pid: snapshot(obj) for pid, obj in routing_tools._ROUTE_PLANS.items()}
    baseline_objects = dict(routing_tools._ROUTE_PLANS)
    board_bytes = Path(board_copy).read_bytes()
    board_hash = _sha256(board_copy)
    checkpoint_dir = Path(board_copy).with_name("route-checkpoints")

    def assert_registry_unchanged():
        assert set(routing_tools._ROUTE_PLANS) == set(baseline)
        for pid, value in baseline.items():
            current = routing_tools._ROUTE_PLANS[pid]
            assert current is baseline_objects[pid]
            assert snapshot(current) == value
        assert Path(board_copy).read_bytes() == board_bytes
        assert _sha256(board_copy) == board_hash
        assert not Path(board_copy + ".bak").exists()

    try:
        monkeypatch.setattr(
            routing_tools,
            "auto_route_pair",
            lambda req, data=None, *, cancel=None: _fake_route_follow(req, data),
        )
        _allow_vias(monkeypatch)

        ok = _preflight(tools, target_id, board_copy)
        assert ok["success"] is True
        assert_registry_unchanged()

        for kwargs in (
            {"selector": {"bogus": []}},
            {"overrides": {"NOPE": {"skip": True}}},
        ):
            bad = _preflight(tools, target_id, board_copy, **kwargs)
            assert bad["success"] is False
            assert_registry_unchanged()

        unknown_preflight = _preflight(tools, "missing-plan-543", board_copy)
        assert unknown_preflight["reason"] == "plan_not_found"
        assert_registry_unchanged()

        expired_preflight = _preflight(tools, expired_id, board_copy)
        assert expired_preflight["reason"] == "plan_not_found"
        assert expired_id in routing_tools._ROUTE_PLANS
        assert_registry_unchanged()

        replan_errors = [
            (_replan(tools, "missing-plan-543", board_copy), "plan_not_found"),
            (
                _replan(tools, expired_id, board_copy, subnet_ids=None),
                "plan_not_found",
            ),
            (
                _replan(tools, target_id, board_copy, subnet_ids=[gnd_id]),
                "invalid_argument",
            ),
            (
                _replan(
                    tools,
                    target_id,
                    board_copy,
                    subnet_ids=[vcc_id],
                    options={"pitch_mm": 0.5},
                ),
                "invalid_argument",
            ),
            (
                _replan(
                    tools,
                    target_id,
                    board_copy,
                    subnet_ids=[vcc_id],
                    options={"bogus": 1},
                ),
                "invalid_argument",
            ),
            (
                _replan(tools, target_id, board_copy, subnet_ids=[]),
                "invalid_argument",
            ),
            (
                _replan(
                    tools,
                    target_id,
                    str(Path(board_copy).with_name("other.kicad_pcb")),
                    subnet_ids=[vcc_id],
                ),
                "invalid_argument",
            ),
        ]
        for payload, expected_reason in replan_errors:
            assert payload["success"] is False
            assert payload["reason"] == expected_reason
            assert expired_id in routing_tools._ROUTE_PLANS
            assert_registry_unchanged()

        replanned = _replan(
            tools,
            target_id,
            board_copy,
            subnet_ids=[vcc_id],
            options={"max_iterations": 2, "stagnation_patience": 1},
        )
        assert replanned["success"] is True, replanned
        assert set(routing_tools._ROUTE_PLANS) == set(baseline)
        assert expired_id in routing_tools._ROUTE_PLANS
        assert routing_tools._ROUTE_PLANS[expired_id] is expired_obj
        assert snapshot(expired_obj) == baseline[expired_id]
        for pid, value in baseline.items():
            if pid == target_id:
                continue
            assert routing_tools._ROUTE_PLANS[pid] is baseline_objects[pid]
            assert snapshot(routing_tools._ROUTE_PLANS[pid]) == value
        assert snapshot(target_obj) != baseline[target_id]
        assert target_obj.options["max_iterations"] == 2
        assert target_obj.options["stagnation_patience"] == 1
        assert target_obj.executed == {gnd_id}
        assert _sha256(board_copy) == board_hash
        assert not Path(board_copy + ".bak").exists()
        assert not (checkpoint_dir.exists() and list(checkpoint_dir.rglob("*.json")))
    finally:
        with routing_tools._ROUTE_PLANS_LOCK:
            routing_tools._ROUTE_PLANS.pop(target_id, None)
            routing_tools._ROUTE_PLANS.pop(expired_id, None)


def test_failure_taxonomy_classifier_maps_all_groups_and_fallbacks():
    cases = [
        ("unrouted", "no region contains source pad U1.1 centre", "pad_escape_blocked"),
        (
            "unrouted",
            "no path from U1.1 to U2.2 through the region graph",
            "planner_region_graph_gap",
        ),
        (
            "route-failure",
            "blocked by existing copper keepout near board edge",
            "obstacle_blocked",
        ),
        ("route-failure", "clearance violation: spacing conflict", "clearance_violation"),
        (
            "route-failure",
            "via site unavailable at planned layer transition",
            "layer_via_restriction",
        ),
        ("route-failure", "route leaves the soft corridor", "corridor_exhausted"),
        ("unrouted", "opaque planning failure", "planning_unrouted"),
        ("route-failure", "unexpected internal error", "route_failure"),
    ]
    suggestions = set()
    for status, reason, expected in cases:
        category, group, suggestion = routing_tools._classify_failure(status, reason=reason)
        assert category == expected
        assert group == expected
        assert suggestion and len(suggestion) > 20
        suggestions.add(suggestion)
    assert len(suggestions) == len(cases)

    group_cases = [
        ("corridor-violation", "outside_corridor", "corridor_exhausted"),
        ("corridor-violation", "layer_not_allowed", "layer_via_restriction"),
        ("corridor-violation", "via_budget_exceeded", "layer_via_restriction"),
        ("route-failure", "via_site_unavailable", "layer_via_restriction"),
        ("route-failure", "via_transition_not_allowed", "layer_via_restriction"),
        ("via-violation", "via_violation", "layer_via_restriction"),
        ("waypoint-violation", "waypoint_violation", "corridor_exhausted"),
    ]
    for status, category, expected_group in group_cases:
        resolved_category, group, suggestion = routing_tools._classify_failure(
            status, category=category
        )
        assert resolved_category == category
        assert group == expected_group
        assert suggestion

    # Board-edge evidence must beat generic corridor wording in the same text.
    edge_category, edge_group, edge_suggestion = routing_tools._classify_failure(
        "route-failure",
        reason=(
            "no DRC-clean via spot on the direct pad-to-pad corridor; "
            "Board-edge clearance failed: edge clearance 0.5 mm"
        ),
    )
    assert edge_category == "board_edge"
    assert edge_group == "clearance_violation"
    assert edge_suggestion


@pytest.mark.parametrize(
    ("reason", "detail", "category", "group"),
    [
        (
            "No obstacle-avoiding path from U1.1 to U2.2 at 0.25mm track width on layer F.Cu.",
            None,
            "obstacle_blocked",
            "obstacle_blocked",
        ),
        (
            "Final DRC check failed for U1.1 -> U2.2 on F.Cu: final DRC audit: "
            "track comes within 0.1000 mm of pad (needs 0.2 mm clearance)",
            {"stage": "final-drc", "layer": "F.Cu"},
            "clearance_violation",
            "clearance_violation",
        ),
        (
            "Final DRC check failed for U1.1 -> U2.2 on F.Cu: final DRC audit: "
            "track comes within 0.1000 mm of pad (needs 0.2 mm clearance)",
            None,
            "clearance_violation",
            "clearance_violation",
        ),
        ("PNS leg 2/3 on F.Cu is too deep", None, "route_failure", "route_failure"),
        ("leg failed on layer=F.Cu", None, "route_failure", "route_failure"),
        (
            "layer_hint on F.Cu is not allowed",
            None,
            "layer_via_restriction",
            "layer_via_restriction",
        ),
        (
            "route failed: via_budget_exceeded",
            None,
            "layer_via_restriction",
            "layer_via_restriction",
        ),
        (
            "no DRC-clean via spot near requested (40.5, 30.5) within tolerance 1.5mm on F.Cu",
            None,
            "layer_via_restriction",
            "layer_via_restriction",
        ),
        (
            "leg failed through via_pairs",
            None,
            "layer_via_restriction",
            "layer_via_restriction",
        ),
    ],
)
def test_failure_classifier_real_pns_messages(reason, detail, category, group):
    resolved_category, resolved_group, suggestion = routing_tools._classify_failure(
        "route-failure", reason=reason, detail=detail
    )
    assert resolved_category == category
    assert resolved_group == group
    assert suggestion


@pytest.mark.parametrize(
    ("reason", "detail", "expected"),
    [
        (
            "No obstacle-avoiding path from U1.1 to U2.2 at 0.25mm track width on layer F.Cu.",
            None,
            "obstacle_blocked",
        ),
        (
            "Final DRC check failed for U1.1 -> U2.2 on F.Cu: final DRC audit: "
            "track comes within 0.1000 mm of pad (needs 0.2 mm clearance)",
            {"stage": "final-drc", "layer": "F.Cu"},
            "clearance_violation",
        ),
    ],
)
def test_execute_and_preflight_classify_real_pns_failures_consistently(
    monkeypatch, tools, board_copy, reason, detail, expected
):
    plan = _plan(board_copy, nets=["VCC"], options=_options(max_iterations=1))

    def failing_route(req, data=None, *, cancel=None):
        raise RouteFailure(reason, detail=detail)

    monkeypatch.setattr(routing_tools, "auto_route_pair", failing_route)
    before_hash = _sha256(board_copy)
    executed = _execute(tools, plan["plan_id"], board_copy)
    preflight = _preflight(tools, plan["plan_id"], board_copy)
    assert executed["success"] is False
    assert preflight["success"] is True
    assert preflight["summary"]["blocked"] == 1
    exec_record = executed["results"][0]
    pre_record = preflight["results"][0]
    for record in (exec_record, pre_record):
        assert record["failure_category"] == expected
        assert record["failure_group"] == expected
        if expected == "obstacle_blocked":
            assert "blocking copper" in record["suggested_action"].lower()
        else:
            assert "clearance" in record["suggested_action"].lower()
    assert exec_record["suggested_action"] == pre_record["suggested_action"]
    assert _sha256(board_copy) == before_hash
    assert not Path(board_copy + ".bak").exists()


def test_operational_failure_statuses_have_null_group_and_operational_actions():
    expected = {
        "postcheck-failed": ("postcheck_failed", "restore_pcb_checkpoint"),
        "write-failed": ("write_failed", "permissions"),
        "external-conflict": ("external_conflict", "review the external board change"),
        "rolled-back": ("cancelled", "cancellation"),
    }
    for status, (category, phrase) in expected.items():
        resolved_category, group, suggestion = routing_tools._classify_failure(status)
        assert resolved_category == category
        assert group is None
        assert phrase in suggestion.lower()
        assert "obstacle" not in suggestion.lower()
        assert "corridor" not in suggestion.lower()
        action = routing_tools._failure_action(status)
        assert action["failure_category"] == category
        assert action["failure_group"] is None
        assert action["suggested_action"]
    unknown_category, unknown_group, _ = routing_tools._classify_failure("mystery-status")
    assert unknown_category == "mystery_status"
    assert unknown_group is None


def test_replan_rejects_stage_a_structural_options_and_preserves_corridors(
    monkeypatch, tools, board_copy
):
    plan = _plan(
        board_copy,
        nets=["GND", "VCC"],
        options=_options(max_iterations=1, pitch_mm=1.0),
    )
    entries = {entry["net"]: entry for entry in plan["subnets"]}
    gnd_id = entries["GND"]["subnet_id"]
    vcc_id = entries["VCC"]["subnet_id"]
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    options_before = dict(plan_obj.options)
    map_before = json.dumps(plan_obj.map_payload, sort_keys=True)
    entries_before = json.dumps(plan_obj.entries, sort_keys=True)
    vcc_entry_before = next(entry for entry in plan_obj.entries if entry["subnet_id"] == vcc_id)
    vcc_corridor_before = routing_tools._soft_corridor_payload(
        vcc_entry_before, plan_obj.map_payload
    )
    vcc_path_before = vcc_entry_before["path"]
    board_bytes = Path(board_copy).read_bytes()
    board_hash = _sha256(board_copy)
    board_mtime = _mtime_ns(board_copy)

    for bad in (
        {"pitch_mm": 0.5},
        {"clearance_mm": 0.3},
        {"track_width_mm": 0.3},
        {"via_diameter_mm": 0.8},
        {"max_iterations": 2, "pitch_mm": 0.5},
    ):
        rejected = _replan(tools, plan["plan_id"], board_copy, subnet_ids=[gnd_id], options=bad)
        assert rejected["success"] is False
        assert rejected["reason"] == "invalid_argument"
        assert "structural" in rejected["error"].lower()
        assert "fresh plan" in rejected["error"].lower()
        assert "pcb_route_plan" in rejected["error"]
        assert plan_obj.options == options_before
        assert json.dumps(plan_obj.map_payload, sort_keys=True) == map_before
        assert json.dumps(plan_obj.entries, sort_keys=True) == entries_before

    unknown = _replan(
        tools,
        plan["plan_id"],
        board_copy,
        subnet_ids=[gnd_id],
        options={"bogus": 1},
    )
    assert unknown["success"] is False
    assert unknown["reason"] == "invalid_argument"
    assert "unknown route option" in unknown["error"]
    assert plan_obj.options == options_before
    assert json.dumps(plan_obj.map_payload, sort_keys=True) == map_before
    assert json.dumps(plan_obj.entries, sort_keys=True) == entries_before
    assert Path(board_copy).read_bytes() == board_bytes
    assert _sha256(board_copy) == board_hash
    assert _mtime_ns(board_copy) == board_mtime
    assert not Path(board_copy + ".bak").exists()

    allowed = _replan(
        tools,
        plan["plan_id"],
        board_copy,
        subnet_ids=[gnd_id],
        options={"max_iterations": 2, "stagnation_patience": 1, "via_penalty_mm": 1.5},
    )
    assert allowed["success"] is True, allowed
    assert allowed["replanned_subnet_ids"] == [gnd_id]
    assert allowed["superseded_subnet_ids"] == [gnd_id]
    assert allowed["options"]["max_iterations"] == 2
    assert allowed["options"]["stagnation_patience"] == 1
    assert allowed["options"]["via_penalty_mm"] == 1.5
    assert allowed["summary"]["max_iterations"] == 2
    assert allowed["summary"]["pitch_mm"] == 1.0
    assert "entries" not in allowed
    assert json.dumps(plan_obj.map_payload, sort_keys=True) == map_before
    assert allowed["summary"]["origin_mm"] == plan["summary"]["origin_mm"]
    vcc_entry_after = next(entry for entry in plan_obj.entries if entry["subnet_id"] == vcc_id)
    assert vcc_entry_after["path"] == vcc_path_before
    assert (
        routing_tools._soft_corridor_payload(vcc_entry_after, plan_obj.map_payload)
        == vcc_corridor_before
    )
    assert Path(board_copy).read_bytes() == board_bytes
    assert _sha256(board_copy) == board_hash
    assert _mtime_ns(board_copy) == board_mtime
    assert not Path(board_copy + ".bak").exists()

    captured: list[dict] = []

    def fake_route(req, data=None, *, cancel=None):
        captured.append(req.soft_corridor)
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    preflight = _preflight(tools, plan["plan_id"], board_copy, selector={"subnet_ids": [vcc_id]})
    assert preflight["success"] is True
    assert preflight["results"][0]["corridor"] == vcc_corridor_before
    assert captured[-1] == vcc_corridor_before
    assert Path(board_copy).read_bytes() == board_bytes

    executed = _execute(tools, plan["plan_id"], board_copy, selector={"subnet_ids": [vcc_id]})
    assert executed["success"] is True, executed
    assert executed["written_ids"] == [vcc_id]
    assert captured[-1] == vcc_corridor_before


def test_replan_preserves_successful_copper_and_replans_selected_only(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    entries_by_net = {entry["net"]: entry for entry in plan["subnets"]}
    gnd_id = entries_by_net["GND"]["subnet_id"]
    vcc_id = entries_by_net["VCC"]["subnet_id"]
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    created_at = plan_obj.created_at
    before_execute_hash = _sha256(board_copy)
    vcc_failures = {"count": 0}

    def partial_route(req, data=None, *, cancel=None):
        if req.net == "VCC" and vcc_failures["count"] == 0:
            vcc_failures["count"] += 1
            raise RouteFailure(
                "route blocked by obstacle near pad",
                last_path=[(1.0, 2.0)],
                detail={"obstacle": "existing copper"},
            )
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", partial_route)
    _allow_vias(monkeypatch)
    first = _execute(tools, plan["plan_id"], board_copy)
    assert first["success"] is False
    assert first["written_ids"] == first["written_subnets"] == [gnd_id]
    assert first["failed_ids"] == first["failed_subnets"] == [vcc_id]
    assert first["remaining_ids"] == first["remaining_subnet_ids"] == [vcc_id]
    assert first["board_sha256_before"] == before_execute_hash
    failed_record = next(record for record in first["results"] if record["subnet_id"] == vcc_id)
    assert failed_record["failure_category"] == "obstacle_blocked"
    assert failed_record["failure_group"] == "obstacle_blocked"
    assert "VCC" in failed_record["failure_context"]["nets"]

    gnd_copper = _copper_nodes_for_net(load_pcb(board_copy), "GND")
    assert gnd_copper
    board_after_execute = Path(board_copy).read_bytes()
    hash_after_execute = _sha256(board_copy)
    mtime_after_execute = _mtime_ns(board_copy)
    bak_after_execute = Path(board_copy + ".bak").read_bytes()
    checkpoint_dir = Path(board_copy).with_name("route-checkpoints")
    checkpoint_files_before = sorted(
        path.relative_to(checkpoint_dir) for path in checkpoint_dir.rglob("*.json")
    )
    assert plan_obj.executed == {gnd_id}
    identity_after_execute = plan_obj.identity
    gnd_entry_before = json.dumps(
        next(entry for entry in plan_obj.entries if entry["subnet_id"] == gnd_id),
        sort_keys=True,
    )

    replanned = _replan(
        tools,
        plan["plan_id"],
        board_copy,
        options={"max_iterations": 2, "stagnation_patience": 1},
    )
    assert replanned["success"] is True, replanned
    assert replanned["plan_id"] == plan["plan_id"]
    assert replanned["written"] is False
    assert replanned["written_ids"] == replanned["written_subnets"] == []
    assert replanned["failed_ids"] == replanned["failed_subnets"] == []
    assert replanned["remaining_ids"] == replanned["remaining_subnet_ids"] == [vcc_id]
    assert replanned["replanned_subnet_ids"] == [vcc_id]
    assert replanned["superseded_subnet_ids"] == [vcc_id]
    assert replanned["superseded_entries"] == [
        {
            "subnet_id": vcc_id,
            "old_status": "planned",
            "new_status": "planned",
            "old_failure_category": None,
            "new_failure_category": None,
        }
    ]
    assert replanned["options"]["max_iterations"] == 2
    assert replanned["options"]["stagnation_patience"] == 1
    assert replanned["summary"]["max_iterations"] == 2
    assert replanned["summary"]["stagnation_patience"] == 1
    assert replanned["summary"]["stopped_reason"] in {
        "converged",
        "max_iterations",
        "stagnant",
    }
    assert len(replanned["summary"]["overflow_trend"]) <= 2
    assert [entry["subnet_id"] for entry in replanned["subnets"]] == [vcc_id]
    assert replanned["subnets"][0]["status"] == "planned"
    assert replanned["unrouted"] == []
    assert replanned["executed_subnet_ids"] == [gnd_id]

    assert Path(board_copy).read_bytes() == board_after_execute
    assert _sha256(board_copy) == hash_after_execute
    assert _mtime_ns(board_copy) == mtime_after_execute
    assert Path(board_copy + ".bak").read_bytes() == bak_after_execute
    assert (
        sorted(path.relative_to(checkpoint_dir) for path in checkpoint_dir.rglob("*.json"))
        == checkpoint_files_before
    )
    assert plan_obj.created_at == created_at
    assert plan_obj.identity == identity_after_execute
    assert plan_obj.executed == {gnd_id}
    assert (
        json.dumps(
            next(entry for entry in plan_obj.entries if entry["subnet_id"] == gnd_id),
            sort_keys=True,
        )
        == gnd_entry_before
    )

    executed_rejected = _replan(tools, plan["plan_id"], board_copy, subnet_ids=[gnd_id])
    assert executed_rejected["success"] is False
    assert executed_rejected["reason"] == "invalid_argument"
    assert "executed" in executed_rejected["error"].lower()
    options_before_bad = dict(plan_obj.options)
    for kwargs in (
        {"subnet_ids": []},
        {"subnet_ids": [vcc_id, "NOPE"]},
        {"options": {"bogus": 1}},
        {"options": {"stagnation_patience": 0}},
    ):
        bad = _replan(tools, plan["plan_id"], board_copy, **kwargs)
        assert bad["success"] is False
        assert bad["reason"] == "invalid_argument"
        assert plan_obj.options == options_before_bad
        assert Path(board_copy).read_bytes() == board_after_execute

    duplicates = _replan(tools, plan["plan_id"], board_copy, subnet_ids=[vcc_id, vcc_id])
    assert duplicates["success"] is True
    assert duplicates["replanned_subnet_ids"] == [vcc_id]
    assert duplicates["superseded_subnet_ids"] == [vcc_id]
    assert len(duplicates["superseded_entries"]) == 1
    assert Path(board_copy).read_bytes() == board_after_execute

    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route_follow(req, data),
    )
    final = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [vcc_id]},
    )
    assert final["success"] is True, final
    assert final["written_ids"] == final["written_subnets"] == [vcc_id]
    assert final["failed_ids"] == final["failed_subnets"] == []
    assert final["remaining_ids"] == final["remaining_subnet_ids"] == []
    after = load_pcb(board_copy)
    assert _segments_for_net(after, "VCC")
    assert _copper_nodes_for_net(after, "GND") == gnd_copper


def test_replan_handles_steiner_branch_endpoints(tools, tmp_path):
    board = str(_write_steiner_board(tmp_path))
    plan = _plan(board, nets=["ST"], options=_options(max_iterations=1))
    assert plan["success"] is True
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    groups = routing_tools._plan_steiner_groups(plan_obj.entries)
    assert len(groups) == 1
    subnet_ids = groups[0]
    assert len(subnet_ids) >= 2
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)
    before_files = sorted(path.name for path in Path(board).parent.iterdir())

    result = _replan(tools, plan["plan_id"], board, subnet_ids=list(subnet_ids))
    assert result["success"] is True, result
    assert set(result["replanned_subnet_ids"]) == set(subnet_ids)
    assert set(result["superseded_subnet_ids"]) == set(subnet_ids)
    assert result["failed_ids"] == []
    assert result["written_ids"] == []
    assert set(result["remaining_ids"]) == {entry["subnet_id"] for entry in plan["subnets"]}
    selected_by_id = {entry["subnet_id"]: entry for entry in result["subnets"]}
    assert set(selected_by_id) == set(subnet_ids)
    for selected in selected_by_id.values():
        assert selected["steiner_branch"] is True
        assert selected["from"].get("ref") == "#steiner" or selected["to"].get("ref") == "#steiner"
    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime
    assert sorted(path.name for path in Path(board).parent.iterdir()) == before_files
    assert not Path(board + ".bak").exists()

    all_remaining = _replan(tools, plan["plan_id"], board)
    assert all_remaining["success"] is True
    assert set(all_remaining["replanned_subnet_ids"]) == {
        entry["subnet_id"] for entry in plan["subnets"]
    }
    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime


def test_replan_rejects_partial_steiner_group_and_keeps_plan_and_board_unchanged(tools, tmp_path):
    board = str(_write_tht_steiner_board(tmp_path))
    plan = _plan(board, nets=["SEALEDTREE"], options=_options(max_iterations=5))
    assert plan["success"] is True
    assert len(plan["unrouted"]) == 3
    assert {entry["reason_code"] for entry in plan["unrouted"]} == {"steiner_branch_incomplete"}
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    groups = routing_tools._plan_steiner_groups(plan_obj.entries)
    assert len(groups) == 1
    group_ids = groups[0]
    assert len(group_ids) == 3

    before_board = Path(board).read_bytes()
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)
    before_files = sorted(path.name for path in Path(board).parent.iterdir())
    before_entries = json.dumps(plan_obj.entries, sort_keys=True)
    before_assignment = json.dumps(plan_obj.assignment, sort_keys=True)
    before_options = json.dumps(plan_obj.options, sort_keys=True)
    before_identity = plan_obj.identity
    before_executed = set(plan_obj.executed)

    partial = _replan(tools, plan["plan_id"], board, subnet_ids=[group_ids[0]])
    assert partial["success"] is False
    assert partial["reason"] == "invalid_argument"
    assert all(sid in partial["error"] for sid in group_ids)
    assert "all sibling legs together" in partial["error"]
    assert Path(board).read_bytes() == before_board
    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime
    assert sorted(path.name for path in Path(board).parent.iterdir()) == before_files
    assert not Path(board + ".bak").exists()
    assert routing_tools._ROUTE_PLANS[plan["plan_id"]] is plan_obj
    assert json.dumps(plan_obj.entries, sort_keys=True) == before_entries
    assert json.dumps(plan_obj.assignment, sort_keys=True) == before_assignment
    assert json.dumps(plan_obj.options, sort_keys=True) == before_options
    assert plan_obj.identity == before_identity
    assert plan_obj.executed == before_executed

    whole = _replan(tools, plan["plan_id"], board, subnet_ids=list(group_ids))
    assert whole["success"] is True, whole
    assert set(whole["replanned_subnet_ids"]) == set(group_ids)
    assert whole["subnets"] == []
    assert {entry["subnet_id"] for entry in whole["unrouted"]} == set(group_ids)
    for item in whole["unrouted"]:
        assert item["status"] == "unrouted"
        assert item["reason_code"] == "steiner_branch_incomplete"
        assert "Steiner branch" in item["reason"]
        assert item["suggested_action"] == routing_tools._unrouted_hint(
            item["reason"], item["reason_code"]
        )
        assert "withheld" in item["suggested_action"]
    assert set(whole["failed_ids"]) == set(group_ids)
    assert Path(board).read_bytes() == before_board
    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime
    assert not Path(board + ".bak").exists()
    final_entries = {entry["subnet_id"]: entry for entry in plan_obj.entries}
    assert set(final_entries) == set(group_ids)
    for item in final_entries.values():
        assert item["status"] == "unrouted"
        assert item["reason_code"] == "steiner_branch_incomplete"


def test_replan_refuses_steiner_group_with_executed_and_remaining_mix(tools, tmp_path):
    board = str(_write_tht_steiner_board(tmp_path))
    plan = _plan(board, nets=["TREE"], options=_options(max_iterations=5))
    assert plan["success"] is True
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    groups = routing_tools._plan_steiner_groups(plan_obj.entries)
    assert len(groups) == 1
    group_ids = groups[0]
    assert len(group_ids) == 3
    before_entries = json.dumps(plan_obj.entries, sort_keys=True)
    before_board = Path(board).read_bytes()
    before_hash = _sha256(board)
    plan_obj.executed.add(group_ids[0])
    try:
        for kwargs in (
            {"subnet_ids": [group_ids[0]]},
            {"subnet_ids": [group_ids[1]]},
            {},
        ):
            result = _replan(tools, plan["plan_id"], board, **kwargs)
            assert result["success"] is False
            assert result["reason"] == "invalid_argument"
            assert "no partial Steiner group can be replanned" in result["error"]
            assert "fresh plan" in result["error"].lower()
            assert json.dumps(plan_obj.entries, sort_keys=True) == before_entries
            assert Path(board).read_bytes() == before_board
            assert _sha256(board) == before_hash
            assert not Path(board + ".bak").exists()
    finally:
        plan_obj.executed.discard(group_ids[0])


def test_replan_normalizes_mixed_steiner_recomputation_to_all_withheld(
    monkeypatch, tools, tmp_path
):
    board = str(_write_tht_steiner_board(tmp_path))
    plan = _plan(board, nets=["TREE"], options=_options(max_iterations=5))
    assert plan["success"] is True
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    groups = routing_tools._plan_steiner_groups(plan_obj.entries)
    assert len(groups) == 1
    group_ids = groups[0]
    assert len(group_ids) == 3
    original_assign_subnets = routing_tools.assign_subnets

    def mixed_assign_subnets(*args, **kwargs):
        result = original_assign_subnets(*args, **kwargs)
        subnets = list(result.get("subnets") or [])
        unrouted = list(result.get("unrouted") or [])
        if len(subnets) >= 2:
            moved = subnets.pop(0)
            unrouted.append(
                {
                    "net": moved["net"],
                    "from": moved["from"],
                    "to": moved["to"],
                    "reason": "simulated mixed failure",
                    "reason_code": "no_path",
                }
            )
            result = {
                **result,
                "subnets": subnets,
                "unrouted": unrouted,
                "all_routed": False,
            }
        return result

    monkeypatch.setattr(routing_tools, "assign_subnets", mixed_assign_subnets)
    before_hash = _sha256(board)
    result = _replan(tools, plan["plan_id"], board, subnet_ids=list(group_ids))
    assert result["success"] is True, result
    assert result["subnets"] == []
    assert {entry["subnet_id"] for entry in result["unrouted"]} == set(group_ids)
    for item in result["unrouted"]:
        assert item["status"] == "unrouted"
        assert item["reason_code"] == "steiner_branch_incomplete"
        assert "Steiner branch" in item["reason"]
    final_entries = {entry["subnet_id"]: entry for entry in plan_obj.entries}
    assert set(final_entries) == set(group_ids)
    for item in final_entries.values():
        assert item["status"] == "unrouted"
        assert item["reason_code"] == "steiner_branch_incomplete"
    assert _sha256(board) == before_hash
    assert not Path(board + ".bak").exists()


def test_execute_and_preflight_refuse_planned_steiner_leg_in_mixed_plan(
    monkeypatch, tools, tmp_path
):
    board = str(_write_tht_steiner_board(tmp_path))
    plan = _plan(board, nets=["TREE"], options=_options(max_iterations=5))
    assert plan["success"] is True
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    groups = routing_tools._plan_steiner_groups(plan_obj.entries)
    assert len(groups) == 1
    group_ids = groups[0]
    assert len(group_ids) == 3
    target_id = group_ids[0]
    sibling_id = group_ids[1]
    sibling = dict(next(e for e in plan_obj.entries if e["subnet_id"] == sibling_id))
    sibling["status"] = "unrouted"
    sibling["reason_code"] = "steiner_branch_incomplete"
    sibling["reason"] = (
        "Steiner branch at simulated point is incomplete "
        "(1 of 3 legs unrouted; simulated sibling withheld); "
        "all sibling legs withheld to avoid writing a dangling partial branch"
    )
    sibling.pop("path", None)
    sibling.pop("vias", None)
    sibling.pop("cost", None)
    plan_obj.entries = [
        sibling if entry["subnet_id"] == sibling_id else entry for entry in plan_obj.entries
    ]

    def fail_if_routed(req, data=None, *, cancel=None):
        raise AssertionError("incomplete Steiner group must not be routed")

    monkeypatch.setattr(routing_tools, "auto_route_pair", fail_if_routed)
    before_bytes = Path(board).read_bytes()
    before_hash = _sha256(board)
    override = {target_id: {"waypoints": []}}

    preflight = _preflight(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": [target_id]},
        overrides=override,
    )
    assert preflight["success"] is True
    assert preflight["summary"]["blocked"] == 1
    assert preflight["summary"]["planning_unrouted"] == 1
    pre_record = preflight["results"][0]
    assert pre_record["feasible"] is False
    assert pre_record["status"] == "blocked"
    assert pre_record["blocking_class"] == "planning_unrouted"
    assert pre_record["reason_code"] == "steiner_branch_incomplete"
    assert pre_record["failure_category"] == "planner_region_graph_gap"
    assert pre_record["failure_group"] == "planner_region_graph_gap"
    assert pre_record["suggested_action"] == routing_tools._unrouted_hint(
        pre_record["blocking_reason"], pre_record["reason_code"]
    )
    assert "withheld" in pre_record["suggested_action"]
    assert Path(board).read_bytes() == before_bytes
    assert _sha256(board) == before_hash
    assert not Path(board + ".bak").exists()

    executed = _execute(
        tools,
        plan["plan_id"],
        board,
        selector={"subnet_ids": [target_id]},
        overrides=override,
    )
    assert executed["success"] is False
    assert executed["written"] is False
    assert executed["written_ids"] == []
    assert executed["failed_ids"] == [target_id]
    exec_record = executed["results"][0]
    assert exec_record["status"] == "unrouted"
    assert exec_record["reason_code"] == "steiner_branch_incomplete"
    assert exec_record["failure_category"] == "planner_region_graph_gap"
    assert exec_record["failure_group"] == "planner_region_graph_gap"
    assert exec_record["suggested_action"] == pre_record["suggested_action"]
    assert exec_record["suggested_action"] == routing_tools._unrouted_hint(
        exec_record["reason"], exec_record["reason_code"]
    )
    assert Path(board).read_bytes() == before_bytes
    assert _sha256(board) == before_hash
    assert not Path(board + ".bak").exists()


def test_sealed_steiner_reason_code_and_hint_parity_across_plan_preflight_execute(tools, tmp_path):
    board = str(_write_tht_steiner_board(tmp_path))
    plan = _plan(board, nets=["SEALEDTREE"], options=_options(max_iterations=5))
    assert plan["success"] is True
    plan_by_id = {entry["subnet_id"]: entry for entry in plan["unrouted"]}
    assert len(plan_by_id) == 3
    for plan_entry in plan_by_id.values():
        assert plan_entry["reason_code"] == "steiner_branch_incomplete"
        assert plan_entry["failure_category"] == "planner_region_graph_gap"
        assert plan_entry["failure_group"] == "planner_region_graph_gap"
        assert plan_entry["suggested_action"] == routing_tools._unrouted_hint(
            plan_entry["reason"], plan_entry["reason_code"]
        )
        assert "withheld" in plan_entry["suggested_action"]
    target_id = sorted(plan_by_id)[0]
    before_bytes = Path(board).read_bytes()
    before_hash = _sha256(board)

    preflight = _preflight(tools, plan["plan_id"], board)
    assert preflight["success"] is True
    assert preflight["summary"]["blocked"] == 3
    assert preflight["summary"]["planning_unrouted"] == 3
    preflight_by_id = {record["subnet_id"]: record for record in preflight["results"]}
    for sid, plan_entry in plan_by_id.items():
        record = preflight_by_id[sid]
        assert record["status"] == "blocked"
        assert record["feasible"] is False
        assert record["blocking_class"] == "planning_unrouted"
        assert record["blocking_reason"] == plan_entry["reason"]
        assert record["reason_code"] == plan_entry["reason_code"]
        assert record["failure_category"] == plan_entry["failure_category"]
        assert record["failure_group"] == plan_entry["failure_group"]
        assert record["suggested_action"] == plan_entry["suggested_action"]

    executed = _execute(tools, plan["plan_id"], board, selector={"subnet_ids": [target_id]})
    assert executed["success"] is False
    assert executed["written"] is False
    assert executed["written_ids"] == []
    assert executed["failed_ids"] == [target_id]
    exec_record = executed["results"][0]
    plan_entry = plan_by_id[target_id]
    assert exec_record["status"] == "unrouted"
    assert exec_record["reason"] == plan_entry["reason"]
    assert exec_record["reason_code"] == plan_entry["reason_code"]
    assert exec_record["failure_category"] == plan_entry["failure_category"]
    assert exec_record["failure_group"] == plan_entry["failure_group"]
    assert exec_record["suggested_action"] == plan_entry["suggested_action"]
    assert Path(board).read_bytes() == before_bytes
    assert _sha256(board) == before_hash
    assert not Path(board + ".bak").exists()


def test_pad_isolated_reason_code_and_hint_parity_across_plan_preflight_execute(tools, tmp_path):
    board = str(_write_oversubscribed(tmp_path, wide_gap=True))
    plan = _plan(board, nets=["SEALED"], options=_options(max_iterations=1))
    assert plan["success"] is True
    assert len(plan["unrouted"]) == 1
    plan_entry = plan["unrouted"][0]
    assert plan_entry["reason_code"] == "pad_isolated"
    assert plan_entry["failure_category"] == "pad_escape_blocked"
    assert plan_entry["failure_group"] == "pad_escape_blocked"
    assert "isolated pad" in plan_entry["suggested_action"]
    assert plan_entry["suggested_action"] == routing_tools._unrouted_hint(
        plan_entry["reason"], plan_entry["reason_code"]
    )
    sid = plan_entry["subnet_id"]
    before_bytes = Path(board).read_bytes()
    before_hash = _sha256(board)

    preflight = _preflight(tools, plan["plan_id"], board)
    assert preflight["success"] is True
    assert preflight["summary"]["blocked"] == 1
    assert preflight["summary"]["planning_unrouted"] == 1
    pre_record = preflight["results"][0]
    assert pre_record["status"] == "blocked"
    assert pre_record["feasible"] is False
    assert pre_record["blocking_class"] == "planning_unrouted"
    assert pre_record["blocking_reason"] == plan_entry["reason"]
    assert pre_record["reason_code"] == "pad_isolated"
    assert pre_record["failure_category"] == "pad_escape_blocked"
    assert pre_record["failure_group"] == "pad_escape_blocked"
    assert pre_record["suggested_action"] == plan_entry["suggested_action"]

    executed = _execute(tools, plan["plan_id"], board)
    assert executed["success"] is False
    assert executed["written"] is False
    assert executed["written_ids"] == []
    assert executed["failed_ids"] == [sid]
    exec_record = executed["results"][0]
    assert exec_record["status"] == "unrouted"
    assert exec_record["reason"] == plan_entry["reason"]
    assert exec_record["reason_code"] == "pad_isolated"
    assert exec_record["failure_category"] == "pad_escape_blocked"
    assert exec_record["failure_group"] == "pad_escape_blocked"
    assert exec_record["suggested_action"] == plan_entry["suggested_action"]
    assert Path(board).read_bytes() == before_bytes
    assert _sha256(board) == before_hash
    assert not Path(board + ".bak").exists()


def test_execute_checkpoint_lifecycle_and_restore(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)
    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route_follow(req, data),
    )
    _allow_vias(monkeypatch)
    result = _execute(tools, plan["plan_id"], board_copy)
    assert result["success"] is True, result
    after_bytes = Path(board_copy).read_bytes()
    after_hash = _sha256(board_copy)
    assert after_bytes != before_bytes
    assert result["checkpoint_id"]
    assert result["checkpoint_sha256"] == before_hash
    assert result["board_sha256_before"] == before_hash
    assert result["board_sha256_after"] == after_hash
    assert result["board_hash_before"] == before_hash
    assert result["board_hash_after"] == after_hash
    assert result["restore_tool"] == "restore_pcb_checkpoint"
    assert result["checkpoint_id"] in result["restore_guidance"]
    assert "restore_pcb_checkpoint" in result["restore_guidance"]

    checkpoint_dir = Path(board_copy).with_name("route-checkpoints")
    checkpoint_files = sorted(checkpoint_dir.rglob("*.json"))
    assert len(checkpoint_files) == 1
    record = json.loads(checkpoint_files[0].read_text(encoding="utf-8"))
    assert record["checkpoint_id"] == result["checkpoint_id"]
    assert record["sha256"] == before_hash
    assert record["label"] == "pcb_route_execute"
    assert plan["plan_id"] in record["note"]
    assert base64.b64decode(record["content_b64"]) == before_bytes

    workflow_tools = _workflow_tools()
    restored = asyncio.run(
        workflow_tools["restore_pcb_checkpoint"](
            pcb_path=board_copy,
            checkpoint_id=result["checkpoint_id"],
        )
    )
    assert restored["success"] is True, restored
    assert Path(board_copy).read_bytes() == before_bytes
    assert _sha256(board_copy) == before_hash


def test_execute_checkpoint_failure_aborts_without_writes(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)

    def failing_checkpoint(*args, **kwargs):
        raise RuntimeError("checkpoint storage unavailable")

    def forbidden_commit(*args, **kwargs):
        raise AssertionError("board commit must not run after a checkpoint failure")

    monkeypatch.setattr(routing_tools, "save_checkpoint", failing_checkpoint)
    monkeypatch.setattr(routing_tools, "_commit_board_with_postcheck", forbidden_commit)
    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route_follow(req, data),
    )
    _allow_vias(monkeypatch)
    result = _execute(tools, plan["plan_id"], board_copy)
    assert result["success"] is False
    assert result["reason"] == "checkpoint_failed"
    assert "checkpoint" in result["error"].lower()
    assert result["written"] is False
    assert result["results"] == []
    assert result["checkpoint_id"] is None
    assert result["checkpoint_sha256"] is None
    assert result["board_sha256_before"] == before_hash
    assert result["board_sha256_after"] == before_hash
    assert result["restore_guidance"].lower().find("no checkpoint") >= 0
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == []
    assert set(result["remaining_ids"]) == {entry["subnet_id"] for entry in plan["subnets"]}
    assert Path(board_copy).read_bytes() == before_bytes
    assert _mtime_ns(board_copy) == before_mtime
    assert not Path(board_copy + ".bak").exists()
    assert not list(Path(board_copy).with_name("route-checkpoints").rglob("*.json"))


def test_execute_partial_failure_checkpoint_and_rollback_guidance(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    entries_by_net = {entry["net"]: entry for entry in plan["subnets"]}
    gnd_id = entries_by_net["GND"]["subnet_id"]
    vcc_id = entries_by_net["VCC"]["subnet_id"]
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)

    def partial_route(req, data=None, *, cancel=None):
        if req.net == "VCC":
            raise RouteFailure("blocked by obstacle near pad")
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", partial_route)
    _allow_vias(monkeypatch)
    result = _execute(tools, plan["plan_id"], board_copy)
    assert result["success"] is False
    assert result["written_ids"] == [gnd_id]
    assert result["failed_ids"] == [vcc_id]
    assert result["remaining_ids"] == [vcc_id]
    assert result["checkpoint_id"]
    assert result["checkpoint_sha256"] == before_hash
    assert result["board_sha256_before"] == before_hash
    assert result["board_sha256_after"] == _sha256(board_copy)
    assert result["checkpoint_id"] in result["restore_guidance"]
    assert "restore_pcb_checkpoint" in result["restore_guidance"]
    assert "remain" in result["restore_guidance"].lower()
    assert Path(board_copy + ".bak").read_bytes() == before_bytes

    workflow_tools = _workflow_tools()
    restored = asyncio.run(
        workflow_tools["restore_pcb_checkpoint"](
            pcb_path=board_copy,
            checkpoint_id=result["checkpoint_id"],
        )
    )
    assert restored["success"] is True, restored
    assert Path(board_copy).read_bytes() == before_bytes
    assert _sha256(board_copy) == before_hash


def test_execute_unexpected_error_is_structured_and_creates_no_checkpoint(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)
    subnet_ids = {entry["subnet_id"] for entry in plan["subnets"]}

    def crashing_route(req, data=None, *, cancel=None):
        raise RuntimeError("unexpected router crash")

    monkeypatch.setattr(routing_tools, "auto_route_pair", crashing_route)
    result = _execute(tools, plan["plan_id"], board_copy)
    assert result["success"] is False
    assert "reason" not in result
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert set(result["failed_ids"]) == set(result["failed_subnets"]) == subnet_ids
    assert result["checkpoint_id"] is None
    assert result["checkpoint_sha256"] is None
    assert result["board_sha256_before"] == before_hash
    assert result["board_sha256_after"] == before_hash
    assert "no checkpoint" in result["restore_guidance"].lower()
    assert len(result["results"]) == 2
    for record in result["results"]:
        assert record["status"] == "route-failure"
        assert "unexpected router crash" in record["reason"]
        assert record["failure_kind"] == "internal-error"
        assert record["failure_category"] == "route_failure"
        assert record["suggested_action"]
        assert record["failure_context"]["nets"]
    assert Path(board_copy).read_bytes() == before_bytes
    assert _sha256(board_copy) == before_hash
    assert not Path(board_copy + ".bak").exists()
    assert not list(Path(board_copy).with_name("route-checkpoints").rglob("*.json"))


def test_execute_no_write_creates_no_checkpoint(monkeypatch, tools, board_copy):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    subnet_ids = {entry["subnet_id"] for entry in plan["subnets"]}
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)

    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route_outside_guide(req, data),
    )
    result = _execute(tools, plan["plan_id"], board_copy)
    assert result["success"] is False
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert set(result["failed_ids"]) == set(result["failed_subnets"]) == subnet_ids
    assert result["checkpoint_id"] is None
    assert result["checkpoint_sha256"] is None
    assert result["board_sha256_before"] == before_hash
    assert result["board_sha256_after"] == before_hash
    assert "no checkpoint" in result["restore_guidance"].lower()
    assert len(result["results"]) == 2
    for record in result["results"]:
        assert record["status"] == "corridor-violation"
        assert record["failure_category"] == "outside_corridor"
        assert record["failure_group"] == "corridor_exhausted"
    assert Path(board_copy).read_bytes() == before_bytes
    assert _mtime_ns(board_copy) == before_mtime
    assert not Path(board_copy + ".bak").exists()
    assert not list(Path(board_copy).with_name("route-checkpoints").rglob("*.json"))

    skipped = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        overrides={subnet_id: {"skip": True} for subnet_id in subnet_ids},
    )
    assert skipped["success"] is True
    assert skipped["written"] is False
    assert set(skipped["skipped_subnets"]) == subnet_ids
    assert skipped["written_ids"] == skipped["failed_ids"] == []
    assert skipped["checkpoint_id"] is None
    assert "no checkpoint" in skipped["restore_guidance"].lower()
    assert Path(board_copy).read_bytes() == before_bytes
    assert _sha256(board_copy) == before_hash
    assert not Path(board_copy + ".bak").exists()
    assert not list(Path(board_copy).with_name("route-checkpoints").rglob("*.json"))


def test_replanned_entry_preflight_and_execute_do_not_leak_index_error(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options())
    entries = {entry["net"]: entry for entry in plan["subnets"]}
    gnd_id = entries["GND"]["subnet_id"]
    vcc_id = entries["VCC"]["subnet_id"]
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    real_route = routing_tools.auto_route_pair

    def partial_route(req, data=None, *, cancel=None):
        if req.net == "VCC":
            return _fake_route_outside_guide(req, data)
        return real_route(req, data=data, cancel=cancel)

    monkeypatch.setattr(routing_tools, "auto_route_pair", partial_route)
    _allow_vias(monkeypatch)
    first = _execute(tools, plan["plan_id"], board_copy)
    assert first["success"] is False
    assert first["written_ids"] == first["written_subnets"] == [gnd_id]
    assert first["failed_ids"] == first["failed_subnets"] == [vcc_id]
    assert first["checkpoint_id"]
    assert plan_obj.executed == {gnd_id}

    replanned = _replan(tools, plan["plan_id"], board_copy)
    assert replanned["success"] is True, replanned
    assert replanned["replanned_subnet_ids"] == [vcc_id]
    assert replanned["executed_subnet_ids"] == [gnd_id]
    assert replanned["remaining_ids"] == [vcc_id]
    assert plan_obj.executed == {gnd_id}
    for entry in plan_obj.entries:
        assert {"subnet_id", "net", "from", "to", "status"} <= set(entry)
        if entry["status"] == "planned":
            assert entry["path"]
            assert all({"layer", "col", "row"} <= set(node) for node in entry["path"])
            assert isinstance(entry["vias"], list)
            assert isinstance(entry["cost"], (int, float))
    assert len(replanned["subnets"]) == 1
    replanned_report = replanned["subnets"][0]
    assert replanned_report["subnet_id"] == vcc_id
    assert replanned_report["corridor"]["regions"]
    assert replanned_report["corridor"]["allowed_layers"]
    assert replanned_report["allowed_layers"]
    assert replanned_report["preferred_layers"]

    splice_records: list[tuple[int, int]] = []
    real_replacement = getattr(router_module, "_merge_run_replacement", None)
    if real_replacement is not None:

        def recording_replacement(old_nodes, merged, layer, next_node_id):
            replacement, next_id = real_replacement(old_nodes, merged, layer, next_node_id)
            splice_records.append((len(old_nodes), len(merged)))
            return replacement, next_id

        monkeypatch.setattr(router_module, "_merge_run_replacement", recording_replacement)
    monkeypatch.setattr(routing_tools, "auto_route_pair", real_route)
    before_preflight = Path(board_copy).read_bytes()
    preflight = _preflight(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [vcc_id]},
    )
    assert preflight["success"] is True, preflight
    assert preflight["board_unchanged"] is True
    assert len(preflight["results"]) == 1
    pre_record = preflight["results"][0]
    assert pre_record["subnet_id"] == vcc_id
    assert pre_record["status"] == "feasible", pre_record
    assert pre_record.get("failure_kind") is None
    assert "corridor" in pre_record
    assert any(merged_len > old_len for old_len, merged_len in splice_records), splice_records
    assert Path(board_copy).read_bytes() == before_preflight

    executed = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [vcc_id]},
    )
    assert executed.get("reason") != "error"
    assert executed.get("error") != "list index out of range"
    assert executed["success"] is True, executed
    assert executed["written_ids"] == executed["written_subnets"] == [vcc_id]
    assert executed["failed_ids"] == []
    assert executed["checkpoint_id"]
    assert plan_obj.executed == {gnd_id, vcc_id}


def test_malformed_entry_preflight_is_per_subnet_and_does_not_abort_batch(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    entries = {entry["net"]: entry for entry in plan["subnets"]}
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    gnd_id = entries["GND"]["subnet_id"]
    vcc_id = entries["VCC"]["subnet_id"]
    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route_follow(req, data),
    )
    _allow_vias(monkeypatch)
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)
    before_entries = json.dumps(plan_obj.entries, sort_keys=True)

    malformed_forms = [
        lambda entry: entry.pop("path", None),
        lambda entry: entry.pop("from", None),
        lambda entry: entry.setdefault("from", {}).__setitem__("xy", []),
        lambda entry: entry.__setitem__("path", [{"layer": "F.Cu"}]),
    ]
    for mutate in malformed_forms:
        plan_obj.entries = json.loads(before_entries)
        vcc_entry = next(entry for entry in plan_obj.entries if entry["subnet_id"] == vcc_id)
        mutate(vcc_entry)
        mutated_entries = json.dumps(plan_obj.entries, sort_keys=True)
        result = _preflight(tools, plan["plan_id"], board_copy)
        assert result["success"] is True, result
        assert result["written"] is False
        assert result["board_unchanged"] is True
        assert result["summary"]["total"] == 2
        records = {record["subnet_id"]: record for record in result["results"]}
        assert set(records) == {gnd_id, vcc_id}
        assert records[gnd_id]["status"] == "feasible"
        bad = records[vcc_id]
        assert bad["status"] == "blocked"
        assert bad["feasible"] is False
        assert bad["blocking_class"] == "planning_unrouted"
        assert bad["reason_code"] == "invalid_plan_entry"
        assert bad["failure_category"] == "invalid_plan_entry"
        assert bad["failure_group"] is None
        assert "malformed plan entry" in bad["blocking_reason"]
        assert bad["suggested_action"]
        assert "corridor" in bad
        assert "failure_context" in bad
        assert Path(board_copy).read_bytes() == before_bytes
        assert _sha256(board_copy) == before_hash
        assert json.dumps(plan_obj.entries, sort_keys=True) == mutated_entries

        only_bad = _preflight(
            tools,
            plan["plan_id"],
            board_copy,
            selector={"subnet_ids": [vcc_id]},
        )
        assert only_bad["success"] is True
        assert only_bad["summary"]["total"] == 1
        assert only_bad["results"][0]["failure_category"] == "invalid_plan_entry"
    plan_obj.entries = json.loads(before_entries)
    assert not Path(board_copy + ".bak").exists()
    assert not Path(board_copy).with_name("route-checkpoints").exists()


def test_malformed_entry_execute_returns_structured_failure_without_write(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    entries = {entry["net"]: entry for entry in plan["subnets"]}
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    gnd_id = entries["GND"]["subnet_id"]
    vcc_id = entries["VCC"]["subnet_id"]
    vcc_entry = next(entry for entry in plan_obj.entries if entry["subnet_id"] == vcc_id)
    vcc_entry.pop("path", None)
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)
    before_mtime = _mtime_ns(board_copy)

    def forbidden_route(*args, **kwargs):
        raise AssertionError("malformed entry must not reach the router")

    monkeypatch.setattr(routing_tools, "auto_route_pair", forbidden_route)
    result = _execute(
        tools,
        plan["plan_id"],
        board_copy,
        selector={"subnet_ids": [vcc_id]},
    )
    assert result["success"] is False
    assert "reason" not in result
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["failed_ids"] == result["failed_subnets"] == [vcc_id]
    assert result["executed_subnet_ids"] == []
    assert result["checkpoint_id"] is None
    assert result["checkpoint_sha256"] is None
    assert "no checkpoint" in result["restore_guidance"].lower()
    record = result["results"][0]
    assert record["subnet_id"] == vcc_id
    assert record["status"] == "route-failure"
    assert record["failure_kind"] == "invalid-plan-entry"
    assert record["failure_category"] == "invalid_plan_entry"
    assert record["failure_group"] is None
    assert "malformed plan entry" in record["reason"]
    assert record["suggested_action"]
    assert "failure_context" in record
    assert Path(board_copy).read_bytes() == before_bytes
    assert _sha256(board_copy) == before_hash
    assert _mtime_ns(board_copy) == before_mtime
    assert not Path(board_copy + ".bak").exists()
    assert not list(Path(board_copy).with_name("route-checkpoints").rglob("*.json"))

    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route_follow(req, data),
    )
    _allow_vias(monkeypatch)
    mixed = _execute(tools, plan["plan_id"], board_copy)
    assert mixed["success"] is False
    assert mixed["written_ids"] == mixed["written_subnets"] == [gnd_id]
    assert mixed["failed_ids"] == mixed["failed_subnets"] == [vcc_id]
    assert mixed["checkpoint_id"]
    records = {record["subnet_id"]: record for record in mixed["results"]}
    assert records[gnd_id]["status"] == "written"
    assert records[vcc_id]["status"] == "route-failure"
    assert records[vcc_id]["failure_category"] == "invalid_plan_entry"
    assert Path(board_copy).read_bytes() != before_bytes
    assert Path(board_copy + ".bak").exists()


def test_unexpected_routing_exception_is_structured_per_subnet_and_batch_continues(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    entries = {entry["net"]: entry for entry in plan["subnets"]}
    gnd_id = entries["GND"]["subnet_id"]
    vcc_id = entries["VCC"]["subnet_id"]
    before_bytes = Path(board_copy).read_bytes()

    def flaky_route(req, data=None, *, cancel=None):
        if req.net == "GND":
            raise IndexError("list index out of range")
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", flaky_route)
    _allow_vias(monkeypatch)

    preflight = _preflight(tools, plan["plan_id"], board_copy)
    assert preflight["success"] is True, preflight
    assert preflight["board_unchanged"] is True
    records = {record["subnet_id"]: record for record in preflight["results"]}
    assert records[gnd_id]["status"] == "blocked"
    assert records[gnd_id]["blocking_class"] == "not_realizable_by_pns"
    assert records[gnd_id]["failure_category"] == "route_failure"
    assert records[gnd_id]["failure_kind"] == "internal-error"
    assert "list index out of range" in records[gnd_id]["blocking_reason"]
    assert records[gnd_id]["suggested_action"]
    assert records[vcc_id]["status"] == "feasible"
    assert Path(board_copy).read_bytes() == before_bytes

    result = _execute(tools, plan["plan_id"], board_copy)
    assert result["success"] is False
    assert "reason" not in result
    assert result["written_ids"] == result["written_subnets"] == [vcc_id]
    assert result["failed_ids"] == result["failed_subnets"] == [gnd_id]
    assert result["executed_subnet_ids"] == [vcc_id]
    assert result["remaining_ids"] == [gnd_id]
    assert result["checkpoint_id"]
    records = {record["subnet_id"]: record for record in result["results"]}
    assert records[gnd_id]["status"] == "route-failure"
    assert records[gnd_id]["failure_kind"] == "internal-error"
    assert records[gnd_id]["failure_category"] == "route_failure"
    assert records[gnd_id]["failure_group"] == "route_failure"
    assert "list index out of range" in records[gnd_id]["reason"]
    assert records[vcc_id]["status"] == "written"
    assert Path(board_copy).read_bytes() != before_bytes
    assert Path(board_copy + ".bak").exists()


def test_replan_rejects_malformed_rebuilt_entries_and_leaves_plan_unchanged(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    entries_before = json.dumps(plan_obj.entries, sort_keys=True)
    options_before = dict(plan_obj.options)
    executed_before = set(plan_obj.executed)
    assignment_before = json.dumps(plan_obj.assignment, sort_keys=True)
    map_payload_before = json.dumps(plan_obj.map_payload, sort_keys=True)
    created_at_before = plan_obj.created_at
    identity_before = plan_obj.identity
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)

    original = json.loads(json.dumps(plan_obj.assignment))
    malformed = json.loads(json.dumps(original))
    vcc_entry = next(entry for entry in malformed["subnets"] if entry["net"] == "VCC")
    vcc_entry.pop("path")
    monkeypatch.setattr(routing_tools, "assign_subnets", lambda *args, **kwargs: malformed)
    result = _replan(tools, plan["plan_id"], board_copy)
    assert result["success"] is False
    assert result["reason"] == "replan_failed"
    assert "malformed" in result["error"]
    assert json.dumps(plan_obj.entries, sort_keys=True) == entries_before
    assert dict(plan_obj.options) == options_before
    assert set(plan_obj.executed) == executed_before
    assert json.dumps(plan_obj.assignment, sort_keys=True) == assignment_before
    assert json.dumps(plan_obj.map_payload, sort_keys=True) == map_payload_before
    assert plan_obj.created_at == created_at_before
    assert plan_obj.identity == identity_before

    missing = json.loads(json.dumps(original))
    missing["subnets"] = [entry for entry in missing["subnets"] if entry["net"] != "VCC"]
    monkeypatch.setattr(routing_tools, "assign_subnets", lambda *args, **kwargs: missing)
    result = _replan(tools, plan["plan_id"], board_copy)
    assert result["success"] is False
    assert result["reason"] == "replan_failed"
    assert "no longer matches" in result["error"]
    assert json.dumps(plan_obj.entries, sort_keys=True) == entries_before
    assert dict(plan_obj.options) == options_before
    assert set(plan_obj.executed) == executed_before
    assert json.dumps(plan_obj.assignment, sort_keys=True) == assignment_before
    assert json.dumps(plan_obj.map_payload, sort_keys=True) == map_payload_before
    assert plan_obj.created_at == created_at_before
    assert plan_obj.identity == identity_before
    assert Path(board_copy).read_bytes() == before_bytes
    assert _sha256(board_copy) == before_hash
    assert not Path(board_copy + ".bak").exists()
    assert not Path(board_copy).with_name("route-checkpoints").exists()


@pytest.mark.parametrize(
    "mutation",
    [
        "path_col_inf",
        "path_row_nan",
        "via_col_inf",
        "via_row_nan",
        "endpoint_huge_int",
        "endpoint_huge_float",
    ],
)
def test_non_finite_and_huge_numeric_entry_fields_are_structured_per_subnet(
    monkeypatch, tools, board_copy, mutation
):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    entries = {entry["net"]: entry for entry in plan["subnets"]}
    gnd_id = entries["GND"]["subnet_id"]
    vcc_id = entries["VCC"]["subnet_id"]
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    vcc_entry = next(entry for entry in plan_obj.entries if entry["subnet_id"] == vcc_id)
    if mutation == "path_col_inf":
        vcc_entry["path"][0]["col"] = float("inf")
    elif mutation == "path_row_nan":
        vcc_entry["path"][0]["row"] = float("nan")
    elif mutation == "via_col_inf":
        vcc_entry["vias"] = [
            {"col": float("inf"), "row": 0, "from_layer": "F.Cu", "to_layer": "B.Cu"}
        ]
    elif mutation == "via_row_nan":
        vcc_entry["vias"] = [
            {"col": 0, "row": float("nan"), "from_layer": "F.Cu", "to_layer": "B.Cu"}
        ]
    elif mutation == "endpoint_huge_int":
        vcc_entry["from"]["xy"] = [10**400, 29.5]
    elif mutation == "endpoint_huge_float":
        vcc_entry["to"]["xy"] = [1e308, 30.0]

    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route_follow(req, data),
    )
    _allow_vias(monkeypatch)
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)
    before_files = sorted(path.name for path in Path(board_copy).parent.iterdir())

    preflight = _preflight(tools, plan["plan_id"], board_copy)
    assert preflight["success"] is True, preflight
    assert preflight["board_unchanged"] is True
    pre_records = {record["subnet_id"]: record for record in preflight["results"]}
    assert pre_records[gnd_id]["status"] == "feasible"
    bad_pre = pre_records[vcc_id]
    assert bad_pre["status"] == "blocked"
    assert bad_pre["blocking_class"] == "planning_unrouted"
    assert bad_pre["reason_code"] == "invalid_plan_entry"
    assert bad_pre["failure_category"] == "invalid_plan_entry"
    assert bad_pre["failure_group"] is None
    assert "malformed plan entry" in bad_pre["blocking_reason"]
    assert bad_pre.get("failure_kind") is None
    assert Path(board_copy).read_bytes() == before_bytes
    assert _sha256(board_copy) == before_hash
    assert sorted(path.name for path in Path(board_copy).parent.iterdir()) == before_files

    result = _execute(tools, plan["plan_id"], board_copy)
    assert result["success"] is False
    assert "reason" not in result
    assert result["written_ids"] == result["written_subnets"] == [gnd_id]
    assert result["failed_ids"] == result["failed_subnets"] == [vcc_id]
    records = {record["subnet_id"]: record for record in result["results"]}
    assert records[gnd_id]["status"] == "written"
    bad_exec = records[vcc_id]
    assert bad_exec["status"] == "route-failure"
    assert bad_exec["failure_kind"] == "invalid-plan-entry"
    assert bad_exec["failure_category"] == "invalid_plan_entry"
    assert bad_exec["failure_group"] is None
    assert "malformed plan entry" in bad_exec["reason"]
    assert bad_exec["suggested_action"]
    assert result["checkpoint_id"]
    assert Path(board_copy).read_bytes() != before_bytes


def test_execute_external_change_during_route_returns_conflict_without_checkpoint(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)
    external_bytes = before_bytes + b"\n"
    external_hash = hashlib.sha256(external_bytes).hexdigest()

    def external_route(req, data=None, *, cancel=None):
        Path(req.pcb_path).write_bytes(external_bytes)
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", external_route)
    _allow_vias(monkeypatch)
    result = _execute(tools, plan["plan_id"], board_copy)
    assert result["success"] is False
    assert result["reason"] == "external_conflict"
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["checkpoint_id"] is None
    assert result["checkpoint_sha256"] is None
    assert result["board_sha256_before"] == before_hash
    assert result["board_sha256_after"] == external_hash
    guidance = result["restore_guidance"].lower()
    assert "no checkpoint" in guidance
    assert "external board save" in guidance
    assert result["results"][0]["status"] == "external-conflict"
    assert {record["status"] for record in result["results"]} == {
        "external-conflict",
        "not-attempted",
    }
    assert set(result["remaining_ids"]) == {entry["subnet_id"] for entry in plan["subnets"]}
    assert Path(board_copy).read_bytes() == external_bytes
    assert not Path(board_copy + ".bak").exists()
    assert not list(Path(board_copy).with_name("route-checkpoints").rglob("*.json"))


def test_execute_checkpoint_race_discards_orphan_and_returns_external_conflict(
    monkeypatch, tools, board_copy
):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)
    external_bytes = before_bytes + b"\n"
    external_hash = hashlib.sha256(external_bytes).hexdigest()
    original_save = routing_tools._ORIGINAL_SAVE_CHECKPOINT

    def racing_save(*args, **kwargs):
        Path(args[0]).write_bytes(external_bytes)
        return original_save(*args, **kwargs)

    monkeypatch.setattr(routing_tools, "save_checkpoint", racing_save)
    monkeypatch.setattr(
        routing_tools,
        "auto_route_pair",
        lambda req, data=None, *, cancel=None: _fake_route_follow(req, data),
    )
    _allow_vias(monkeypatch)
    result = _execute(tools, plan["plan_id"], board_copy)
    assert result["success"] is False
    assert result["reason"] == "external_conflict"
    assert result["written"] is False
    assert result["written_ids"] == result["written_subnets"] == []
    assert result["checkpoint_id"] is None
    assert result["checkpoint_sha256"] is None
    assert result["board_sha256_before"] == before_hash
    assert result["board_sha256_after"] == external_hash
    guidance = result["restore_guidance"].lower()
    assert "no checkpoint" in guidance
    assert "external board save" in guidance
    assert result["results"][0]["status"] == "external-conflict"
    assert Path(board_copy).read_bytes() == external_bytes
    assert not Path(board_copy + ".bak").exists()
    assert not list(Path(board_copy).with_name("route-checkpoints").rglob("*.json"))


def test_plan_collapses_same_number_pads_into_unique_subnet_ids(tmp_path):
    board = _self_pair_board(tmp_path)
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)
    before_files = sorted(path.name for path in Path(board).parent.iterdir())
    options = _options(max_iterations=1)

    first = _plan(board, nets=None, options=options)
    assert first["success"] is True, first
    all_entries = [*first["subnets"], *first["unrouted"]]
    ids = [entry["subnet_id"] for entry in all_entries]
    assert len(ids) == len(set(ids))
    assert not any(
        entry["from"].get("ref") == entry["to"].get("ref")
        and entry["from"].get("pad") == entry["to"].get("pad")
        for entry in all_entries
    )
    assert not any(
        entry["net"].startswith("unconnected-(J11-Shield-Pad6)") for entry in all_entries
    )
    assert [entry["subnet_id"] for entry in first["subnets"]] == [
        "GND:H1.1->R1.2",
        "GND:R1.2->R2.2",
        "SIG:R1.1->R2.1",
        "TREE:#steiner.24.0,10.0->T1.1",
        "TREE:#steiner.24.0,10.0->T1.2",
        "TREE:#steiner.24.0,10.0->T1.3",
    ]
    assert first["unrouted"] == []
    assert first["summary"]["assigned"] == 6
    assert first["summary"]["unassigned"] == 0
    assert first["summary"]["all_routed"] is True
    assert {entry["net"] for entry in first["nets"]} == {"GND", "SIG", "TREE"}
    gnd = next(entry for entry in first["nets"] if entry["net"] == "GND")
    assert gnd["subnets"] == ["GND:H1.1->R1.2", "GND:R1.2->R2.2"]
    assert gnd["pads"] == ["H1.1", "R1.2", "R2.2"]
    tree = next(entry for entry in first["nets"] if entry["net"] == "TREE")
    assert tree["topology"]["steiner_points"] == [[24.0, 10.0]]
    assert len(tree["subnets"]) == 3

    # The fixture really does declare repeated same-number pads, so the
    # uniqueness assertions above are a live regression guard.
    data = load_pcb(board)
    raw_pad_counts: dict[tuple[str, str], int] = {}
    for node in data:
        if not (isinstance(node, list) and node and str(node[0]) == "footprint"):
            continue
        ref = next(
            (
                str(sub[2])
                for sub in node
                if isinstance(sub, list)
                and len(sub) >= 3
                and str(sub[0]) == "property"
                and str(sub[1]) == "Reference"
            ),
            None,
        )
        if ref is None:
            continue
        for sub in node:
            if not (isinstance(sub, list) and sub and str(sub[0]) == "pad"):
                continue
            key = (ref, str(sub[1]))
            raw_pad_counts[key] = raw_pad_counts.get(key, 0) + 1
    assert raw_pad_counts[("H1", "1")] == 8
    assert raw_pad_counts[("J11", "6")] == 5

    second = _plan(board, nets=None, options=options)
    assert second["success"] is True, second

    def normalized(payload: dict) -> str:
        return json.dumps(
            {key: value for key, value in payload.items() if key != "plan_id"}, sort_keys=True
        )

    assert normalized(first) == normalized(second)
    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime
    assert sorted(path.name for path in Path(board).parent.iterdir()) == before_files
    assert not Path(board + ".bak").exists()


def test_plan_netless_first_same_number_pad_uses_connected_instance(tmp_path):
    extra = _custom_footprint(
        "N1",
        15,
        18,
        [
            _custom_pad("1", 0, 0, None),
            _custom_pad("1", 2, 0, "GND2"),
        ],
    ) + _custom_footprint("R3", 24, 18, [_custom_pad("1", 0, 0, "GND2")])
    board = _custom_board(tmp_path, extra)
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)
    before_files = sorted(path.name for path in Path(board).parent.iterdir())

    plan = _plan(board, nets=["GND2"], options=_options(max_iterations=1))
    assert plan["success"] is True, plan
    assert [entry["subnet_id"] for entry in plan["subnets"]] == ["GND2:N1.1->R3.1"]
    assert plan["unrouted"] == []
    assert plan["summary"]["assigned"] == 1
    assert plan["summary"]["unassigned"] == 0
    assert plan["summary"]["all_routed"] is True
    net_intent = next(entry for entry in plan["nets"] if entry["net"] == "GND2")
    assert net_intent["pads"] == ["N1.1", "R3.1"]
    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime
    assert sorted(path.name for path in Path(board).parent.iterdir()) == before_files

    data = load_pcb(board)
    pads = _collect_pads(data, {"F.Cu": 0, "B.Cu": 1})
    n1 = next(pad for pad in pads if pad.ref == "N1" and pad.name == "1")
    assert n1.net == "GND2"
    assert n1.center == pytest.approx((17.0, 18.0))
    assert n1.layers == ("F.Cu",)
    # The legacy layer-only lookup still sees the first netless pad; the
    # net-aware lookup used by Stage C resolves the same connected pad as B.
    assert _find_pad_center(data, "N1", "1", "F.Cu") == pytest.approx((15.0, 18.0))
    assert _find_pad_center(data, "N1", "1", "F.Cu", net="GND2") == pytest.approx((17.0, 18.0))


def test_plan_rejects_conflicting_same_number_different_net_pads(tmp_path):
    extra = _custom_footprint(
        "JP1",
        15,
        18,
        [
            _custom_pad("1", 0, 0, "A"),
            _custom_pad("1", 2, 0, "B"),
        ],
        jumpers=True,
    ) + _custom_footprint("R4", 24, 18, [_custom_pad("1", 0, 0, "A")])
    extra += _custom_footprint("R5", 24, 22, [_custom_pad("1", 0, 0, "B")])
    board = _custom_board(tmp_path, extra)
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)
    before_files = sorted(path.name for path in Path(board).parent.iterdir())
    plans_before = set(routing_tools._ROUTE_PLANS)

    for nets in (None, ["A"]):
        result = _plan(board, nets=nets, options=_options(max_iterations=1))
        assert result["success"] is False
        assert result["reason"] == "conflicting_duplicate_pad_numbers"
        assert "JP1" in result["error"]
        assert "pad 1" in result["error"]
        assert "A" in result["error"] and "B" in result["error"]
        assert result["conflicts"] == [{"ref": "JP1", "pad": "1", "nets": ["A", "B"]}]
        assert result["conflict_count"] == 1
        assert result["validation_errors"][0]["code"] == "conflicting_duplicate_pad_numbers"
        assert "plan_id" not in result
        assert "all_routed" not in result
        assert set(routing_tools._ROUTE_PLANS) == plans_before
        assert _sha256(board) == before_hash
        assert _mtime_ns(board) == before_mtime
        assert sorted(path.name for path in Path(board).parent.iterdir()) == before_files
        assert not Path(board + ".bak").exists()


@pytest.mark.parametrize("variant", ["duplicate", "empty", "missing"])
def test_plan_rejects_ambiguous_footprint_references(tmp_path, variant):
    if variant == "duplicate":
        extra = (
            _custom_footprint("D1", 15, 18, [_custom_pad("1", 0, 0, "D")])
            + _custom_footprint("D1", 24, 18, [_custom_pad("1", 0, 0, "D")])
            + _custom_footprint("R6", 24, 22, [_custom_pad("1", 0, 0, "D")])
        )
    elif variant == "empty":
        extra = _custom_footprint("", 15, 18, [_custom_pad("1", 0, 0, "E")]) + _custom_footprint(
            "R7", 24, 18, [_custom_pad("1", 0, 0, "E")]
        )
    else:
        extra = _custom_footprint(None, 15, 18, [_custom_pad("1", 0, 0, "M")]) + _custom_footprint(
            "R8", 24, 18, [_custom_pad("1", 0, 0, "M")]
        )
    board = _custom_board(tmp_path, extra)
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)
    before_files = sorted(path.name for path in Path(board).parent.iterdir())
    plans_before = set(routing_tools._ROUTE_PLANS)

    result = _plan(board, nets=None, options=_options(max_iterations=1))
    assert result["success"] is False
    assert result["reason"] == "ambiguous_footprint_reference"
    assert result["footprint_reference_error_count"] == 1
    reference_error = result["footprint_reference_errors"][0]
    if variant == "duplicate":
        assert "duplicate footprint reference 'D1'" in result["error"]
        assert reference_error["code"] == "duplicate_reference"
        assert reference_error["reference"] == "D1"
        assert len(reference_error["footprint_indices"]) == 2
    elif variant == "empty":
        assert "empty reference" in result["error"]
        assert reference_error["code"] == "empty_reference"
        assert reference_error["reference"] == ""
        assert isinstance(reference_error["footprint_index"], int)
    else:
        assert "missing reference" in result["error"]
        assert reference_error["code"] == "missing_reference"
        assert reference_error["reference"] == ""
        assert isinstance(reference_error["footprint_index"], int)
    assert result["validation_errors"][0]["code"] == "ambiguous_footprint_reference"
    assert "plan_id" not in result
    assert "all_routed" not in result
    assert set(routing_tools._ROUTE_PLANS) == plans_before
    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime
    assert sorted(path.name for path in Path(board).parent.iterdir()) == before_files
    assert not Path(board + ".bak").exists()


def test_plan_rejects_padless_footprint_sharing_connected_reference(tmp_path):
    extra = (
        _custom_footprint("D2", 40, 40, [])
        + _custom_footprint("D2", 15, 18, [_custom_pad("1", 0, 0, "D")])
        + _custom_footprint("R9", 24, 18, [_custom_pad("1", 0, 0, "D")])
    )
    board = _custom_board(tmp_path, extra)
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)
    before_files = sorted(path.name for path in Path(board).parent.iterdir())
    plans_before = set(routing_tools._ROUTE_PLANS)

    result = _plan(board, nets=["D"], options=_options(max_iterations=1))
    assert result["success"] is False
    assert result["reason"] == "ambiguous_footprint_reference"
    assert "duplicate footprint reference 'D2'" in result["error"]
    assert result["footprint_reference_error_count"] == 1
    reference_error = result["footprint_reference_errors"][0]
    assert reference_error["code"] == "duplicate_reference"
    assert reference_error["reference"] == "D2"
    assert len(reference_error["footprint_indices"]) == 2
    assert result["validation_errors"][0]["code"] == "ambiguous_footprint_reference"
    assert "plan_id" not in result
    assert set(routing_tools._ROUTE_PLANS) == plans_before
    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime
    assert sorted(path.name for path in Path(board).parent.iterdir()) == before_files
    assert not Path(board + ".bak").exists()


@pytest.mark.parametrize("netless", [None, ""])
def test_plan_allows_all_netless_duplicate_references(tmp_path, netless):
    extra = (
        _custom_footprint("NL1", 40, 40, [_custom_pad("1", 0, 0, netless)])
        + _custom_footprint("NL1", 44, 40, [_custom_pad("1", 0, 0, netless)])
        + _custom_footprint("NL2", 44, 44, [])
        + _custom_footprint("NL2", 48, 44, [])
        + _custom_footprint("P_ONLY", 40, 44, [])
    )
    board = _custom_board(tmp_path, extra)
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)

    result = _plan(board, nets=["SIG"], options=_options(max_iterations=1))
    assert result["success"] is True, result
    assert [entry["subnet_id"] for entry in result["subnets"]] == ["SIG:R1.1->R2.1"]
    assert result["summary"]["assigned"] == 1
    assert result["summary"]["all_routed"] is True
    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime


def test_plan_excludes_netless_npth_pads_from_default_and_explicit_scope(tmp_path):
    board = str(tmp_path / "netless_npth.kicad_pcb")
    shutil.copy(_NETLESS_NPTH_FIXTURE, board)
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)
    before_files = sorted(path.name for path in Path(board).parent.iterdir())

    default = _plan(board, nets=None, options=_options(max_iterations=1))
    assert default["success"] is True, default
    assert default["net_selection"] == "all_multi_pad_nets"
    assert set(default["summary"]["nets"]) == {"GND", "SIG"}
    entries = [*default["subnets"], *default["unrouted"]]
    assert entries
    assert all(entry["net"] and entry["net"].strip() for entry in entries)
    assert all(not entry["subnet_id"].startswith(":") for entry in entries)
    assert all(entry["net"] in {"GND", "SIG"} for entry in default["nets"])
    assert not any(
        endpoint["ref"].startswith("H")
        for entry in entries
        for endpoint in (entry["from"], entry["to"])
    )

    explicit = _plan(board, nets=["SIG"], options=_options(max_iterations=1))
    assert explicit["success"] is True, explicit
    assert explicit["net_selection"] == "explicit"
    assert explicit["summary"]["nets"] == ["SIG"]
    explicit_entries = [*explicit["subnets"], *explicit["unrouted"]]
    assert explicit_entries
    assert all(entry["net"] == "SIG" for entry in explicit_entries)

    plans_before = set(routing_tools._ROUTE_PLANS)
    for bad_nets in ([""], ["   "]):
        bad = _plan(board, nets=bad_nets, options=_options(max_iterations=1))
        assert bad.get("success") is not True
        assert "unknown net" in bad["error"]
        assert repr(bad_nets[0]) in bad["error"]
        assert set(routing_tools._ROUTE_PLANS) == plans_before

    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime
    assert sorted(path.name for path in Path(board).parent.iterdir()) == before_files
    assert not Path(board + ".bak").exists()


def test_plan_creation_rejects_malformed_assignment_with_structured_error(monkeypatch, tmp_path):
    board = _self_pair_board(tmp_path)
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)
    before_files = sorted(path.name for path in Path(board).parent.iterdir())
    plans_before = set(routing_tools._ROUTE_PLANS)

    cases = [
        (
            {"subnets": [{"net": "N"}], "unrouted": []},
            {"missing from endpoint", "missing to endpoint"},
        ),
        (
            {
                "subnets": [{"net": "N", "from": {"ref": "R1", "pad": "1"}}],
                "unrouted": [],
            },
            {"missing to endpoint"},
        ),
        (
            {
                "subnets": [
                    {
                        "from": {"ref": "R1", "pad": "1"},
                        "to": {"ref": "R2", "pad": "1"},
                    }
                ],
                "unrouted": [],
            },
            {"missing net"},
        ),
    ]
    for assignment, expected_issues in cases:
        with monkeypatch.context() as patch:
            patch.setattr(
                routing_tools,
                "assign_subnets",
                lambda *args, _assignment=assignment, **kwargs: _assignment,
            )
            result = _plan(board, nets=["SIG"], options=_options(max_iterations=1))
        assert result["success"] is False
        assert result["reason"] == "invalid_plan_entry"
        assert "route plan assignment contains malformed entry/entries" in result["error"]
        assert "no plan was created" in result["error"]
        validation = result["validation_errors"][0]
        assert validation["code"] == "invalid_plan_entry"
        assert validation["section"] == "subnets"
        assert validation["index"] == 0
        assert expected_issues.issubset(set(validation["issues"]))
        assert "plan_id" not in result
        assert set(routing_tools._ROUTE_PLANS) == plans_before
        assert _sha256(board) == before_hash
        assert _mtime_ns(board) == before_mtime
        assert sorted(path.name for path in Path(board).parent.iterdir()) == before_files
        assert not Path(board + ".bak").exists()

    with pytest.raises(routing_tools._PlanValidationError) as excinfo:
        routing_tools._plan_entries({"subnets": [{"net": "N"}], "unrouted": []})
    assert excinfo.value.reason == "invalid_plan_entry"
    assert excinfo.value.errors[0]["code"] == "invalid_plan_entry"
    missing_net_entry = {
        "subnet_id": "N:R1.1->R2.1",
        "from": {"ref": "R1", "pad": "1"},
        "to": {"ref": "R2", "pad": "1"},
        "status": "unrouted",
    }
    assert "missing net" in routing_tools._plan_entry_validation_issues(missing_net_entry)


def test_selective_replan_solo_and_steiner_group_preserves_executed_copper(
    monkeypatch, tools, tmp_path
):
    board = _self_pair_board(tmp_path)
    plan = _plan(board, nets=None, options=_options(max_iterations=1))
    assert plan["success"] is True, plan
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    ids_by_net: dict[str, list[str]] = {}
    for entry in plan_obj.entries:
        ids_by_net.setdefault(entry["net"], []).append(entry["subnet_id"])
    sig_id = ids_by_net["SIG"][0]
    gnd_id = ids_by_net["GND"][0]
    groups = routing_tools._plan_steiner_groups(plan_obj.entries)
    assert len(groups) == 1
    group_ids = groups[0]
    assert len(group_ids) == 3

    calls: list[str] = []

    def fake_route(req, data=None, *, cancel=None):
        calls.append(req.net)
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    _allow_vias(monkeypatch)
    executed = _execute(tools, plan["plan_id"], board, selector={"subnet_ids": [sig_id]})
    assert executed["success"] is True, executed
    assert executed["written_ids"] == [sig_id]
    assert calls == ["SIG"]
    assert plan_obj.executed == {sig_id}
    sig_copper = _copper_nodes_for_net(load_pcb(board), "SIG")
    assert sig_copper

    board_bytes = Path(board).read_bytes()
    board_hash = _sha256(board)
    board_mtime = _mtime_ns(board)
    checkpoint_dir = Path(board).with_name("route-checkpoints")
    checkpoint_files = sorted(checkpoint_dir.rglob("*.json"))
    calls_before = list(calls)

    solo = _replan(tools, plan["plan_id"], board, subnet_ids=[gnd_id])
    assert solo["success"] is True, solo
    assert solo["replanned_subnet_ids"] == [gnd_id]
    assert solo["written_ids"] == solo["written_subnets"] == []
    assert solo["failed_ids"] == []
    assert solo["executed_subnet_ids"] == [sig_id]
    assert calls == calls_before
    assert Path(board).read_bytes() == board_bytes
    assert _sha256(board) == board_hash
    assert _mtime_ns(board) == board_mtime
    assert sorted(checkpoint_dir.rglob("*.json")) == checkpoint_files
    assert plan_obj.executed == {sig_id}
    assert _copper_nodes_for_net(load_pcb(board), "SIG") == sig_copper

    group = _replan(tools, plan["plan_id"], board, subnet_ids=list(group_ids))
    assert group["success"] is True, group
    assert set(group["replanned_subnet_ids"]) == set(group_ids)
    assert set(group["superseded_subnet_ids"]) == set(group_ids)
    assert group["written_ids"] == []
    assert group["failed_ids"] == []
    assert group["executed_subnet_ids"] == [sig_id]
    assert {entry["subnet_id"] for entry in group["subnets"]} == set(group_ids)
    assert all(entry["steiner_branch"] is True for entry in group["subnets"])
    assert calls == calls_before
    assert Path(board).read_bytes() == board_bytes
    assert _sha256(board) == board_hash
    assert _mtime_ns(board) == board_mtime
    assert sorted(checkpoint_dir.rglob("*.json")) == checkpoint_files
    assert plan_obj.executed == {sig_id}
    assert _copper_nodes_for_net(load_pcb(board), "SIG") == sig_copper
    entry_ids = [entry["subnet_id"] for entry in plan_obj.entries]
    assert len(entry_ids) == len(set(entry_ids))


def test_plan_creation_rejects_duplicate_subnet_ids_with_structured_error(
    monkeypatch, tools, tmp_path
):
    board = _self_pair_board(tmp_path)
    base = _plan(board, nets=["SIG"], options=_options(max_iterations=1))
    assert base["success"] is True, base
    base_plan = routing_tools._ROUTE_PLANS[base["plan_id"]]
    duplicated = json.loads(json.dumps(base_plan.assignment))
    assert len(duplicated["subnets"]) == 1
    duplicated["subnets"].append(json.loads(json.dumps(duplicated["subnets"][0])))
    duplicated_id = "SIG:R1.1->R2.1"

    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)
    before_files = sorted(path.name for path in Path(board).parent.iterdir())
    plans_before = set(routing_tools._ROUTE_PLANS)
    monkeypatch.setattr(routing_tools, "assign_subnets", lambda *args, **kwargs: duplicated)
    result = _plan(board, nets=["SIG"], options=_options(max_iterations=1))
    assert result["success"] is False
    assert result["reason"] == "duplicate_subnet_id"
    assert "duplicate subnet_id" in result["error"]
    assert duplicated_id in result["error"]
    assert result["duplicate_subnet_ids"] == [duplicated_id]
    assert result["duplicate_subnet_id_counts"] == {duplicated_id: 2}
    assert result["duplicate_entry_count"] == 1
    assert {
        (error["code"], error["subnet_id"], error["count"])
        for error in result["validation_errors"]
        if error["code"] == "duplicate_subnet_id"
    } == {("duplicate_subnet_id", duplicated_id, 2)}
    assert "plan_id" not in result
    assert set(routing_tools._ROUTE_PLANS) == plans_before
    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime
    assert sorted(path.name for path in Path(board).parent.iterdir()) == before_files
    assert not Path(board + ".bak").exists()

    entry = json.loads(json.dumps(base_plan.entries[0]))
    with pytest.raises(routing_tools._PlanValidationError) as excinfo:
        routing_tools._plan_entries({"subnets": [entry, dict(entry)], "unrouted": []})
    assert excinfo.value.reason == "duplicate_subnet_id"
    assert excinfo.value.errors[0]["subnet_id"] == duplicated_id


def test_replan_rejects_duplicate_existing_and_rebuilt_ids_without_mutation(
    monkeypatch, tools, tmp_path
):
    board = _self_pair_board(tmp_path)
    plan = _plan(board, nets=None, options=_options(max_iterations=1))
    assert plan["success"] is True, plan
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    duplicate_entry = json.loads(json.dumps(plan_obj.entries[0]))
    duplicate_id = duplicate_entry["subnet_id"]
    plan_obj.entries.append(json.loads(json.dumps(duplicate_entry)))
    entries_before = json.dumps(plan_obj.entries, sort_keys=True)
    options_before = dict(plan_obj.options)
    executed_before = set(plan_obj.executed)
    assignment_before = json.dumps(plan_obj.assignment, sort_keys=True)
    map_payload_before = json.dumps(plan_obj.map_payload, sort_keys=True)
    created_at_before = plan_obj.created_at
    identity_before = plan_obj.identity
    before_bytes = Path(board).read_bytes()
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)

    for kwargs in ({}, {"subnet_ids": [duplicate_id]}):
        result = _replan(tools, plan["plan_id"], board, **kwargs)
        assert result["success"] is False
        assert result["reason"] == "replan_failed"
        assert "duplicate subnet_id" in result["error"]
        assert duplicate_id in result["error"]
        assert "missing: )" not in result["error"]
        assert result["duplicate_subnet_ids"] == [duplicate_id]
        assert result["duplicate_subnet_id_counts"] == {duplicate_id: 2}
        assert result["duplicate_entry_count"] == 1
        assert any(
            error["code"] == "duplicate_subnet_id" and error["subnet_id"] == duplicate_id
            for error in result["validation_errors"]
        )
        assert json.dumps(plan_obj.entries, sort_keys=True) == entries_before
        assert dict(plan_obj.options) == options_before
        assert set(plan_obj.executed) == executed_before
        assert json.dumps(plan_obj.assignment, sort_keys=True) == assignment_before
        assert json.dumps(plan_obj.map_payload, sort_keys=True) == map_payload_before
        assert plan_obj.created_at == created_at_before
        assert plan_obj.identity == identity_before
        assert Path(board).read_bytes() == before_bytes
        assert _sha256(board) == before_hash
        assert _mtime_ns(board) == before_mtime

    plan_obj.entries.pop()
    entries_restored = json.dumps(plan_obj.entries, sort_keys=True)
    rebuilt = json.loads(json.dumps(plan_obj.assignment))
    rebuilt["subnets"].append(json.loads(json.dumps(rebuilt["subnets"][0])))
    rebuilt_id = routing_tools._plan_subnet_id(rebuilt["subnets"][0])
    monkeypatch.setattr(routing_tools, "assign_subnets", lambda *args, **kwargs: rebuilt)
    result = _replan(tools, plan["plan_id"], board, subnet_ids=[rebuilt_id])
    assert result["success"] is False
    assert result["reason"] == "replan_failed"
    assert "duplicate subnet_id" in result["error"]
    assert rebuilt_id in result["error"]
    assert "missing: )" not in result["error"]
    assert result["duplicate_subnet_ids"] == [rebuilt_id]
    assert result["duplicate_subnet_id_counts"] == {rebuilt_id: 2}
    assert json.dumps(plan_obj.entries, sort_keys=True) == entries_restored
    assert dict(plan_obj.options) == options_before
    assert set(plan_obj.executed) == executed_before
    assert json.dumps(plan_obj.assignment, sort_keys=True) == assignment_before
    assert json.dumps(plan_obj.map_payload, sort_keys=True) == map_payload_before
    assert plan_obj.created_at == created_at_before
    assert plan_obj.identity == identity_before
    assert Path(board).read_bytes() == before_bytes
    assert _sha256(board) == before_hash
    assert not Path(board + ".bak").exists()
    assert not Path(board).with_name("route-checkpoints").exists()


def test_replan_maps_pad_resolution_error_to_structured_replan_failed(monkeypatch, tools, tmp_path):
    from kcaa.router.global_route import PadResolutionError

    board = _self_pair_board(tmp_path)
    plan = _plan(board, nets=None, options=_options(max_iterations=1))
    assert plan["success"] is True, plan
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    entries_before = json.dumps(plan_obj.entries, sort_keys=True)
    options_before = dict(plan_obj.options)
    executed_before = set(plan_obj.executed)
    assignment_before = json.dumps(plan_obj.assignment, sort_keys=True)
    map_payload_before = json.dumps(plan_obj.map_payload, sort_keys=True)
    created_at_before = plan_obj.created_at
    identity_before = plan_obj.identity
    before_bytes = Path(board).read_bytes()
    before_hash = _sha256(board)
    before_mtime = _mtime_ns(board)

    def raise_conflict(*args, **kwargs):
        raise PadResolutionError(
            "conflicting_duplicate_pad_numbers",
            "conflicting duplicate pad numbers: footprint JP1 pad 1 has multiple nets (A, B)",
            {
                "conflicts": [{"ref": "JP1", "pad": "1", "nets": ["A", "B"]}],
                "conflict_count": 1,
            },
        )

    monkeypatch.setattr(routing_tools, "assign_subnets", raise_conflict)
    result = _replan(tools, plan["plan_id"], board)
    assert result["success"] is False
    assert result["reason"] == "replan_failed"
    assert "conflicting duplicate pad numbers" in result["error"]
    assert "plan unchanged" in result["error"]
    assert result["cause_reason"] == "conflicting_duplicate_pad_numbers"
    assert result["validation_errors"] == [
        {
            "code": "conflicting_duplicate_pad_numbers",
            "message": (
                "conflicting duplicate pad numbers: footprint JP1 pad 1 has multiple nets (A, B)"
            ),
        }
    ]
    assert result["conflicts"] == [{"ref": "JP1", "pad": "1", "nets": ["A", "B"]}]
    assert result["conflict_count"] == 1
    assert json.dumps(plan_obj.entries, sort_keys=True) == entries_before
    assert dict(plan_obj.options) == options_before
    assert set(plan_obj.executed) == executed_before
    assert json.dumps(plan_obj.assignment, sort_keys=True) == assignment_before
    assert json.dumps(plan_obj.map_payload, sort_keys=True) == map_payload_before
    assert plan_obj.created_at == created_at_before
    assert plan_obj.identity == identity_before
    assert Path(board).read_bytes() == before_bytes
    assert _sha256(board) == before_hash
    assert _mtime_ns(board) == before_mtime
    assert not Path(board + ".bak").exists()
    assert not Path(board).with_name("route-checkpoints").exists()


def test_replan_rejects_existing_malformed_entry_without_mutation(tools, board_copy):
    plan = _plan(board_copy, nets=["GND", "VCC"], options=_options(max_iterations=1))
    plan_obj = routing_tools._ROUTE_PLANS[plan["plan_id"]]
    entries = {entry["net"]: entry for entry in plan["subnets"]}
    vcc_id = entries["VCC"]["subnet_id"]
    victim = next(entry for entry in plan_obj.entries if entry["subnet_id"] == vcc_id)
    victim.pop("from")
    entries_before = json.dumps(plan_obj.entries, sort_keys=True)
    options_before = dict(plan_obj.options)
    executed_before = set(plan_obj.executed)
    assignment_before = json.dumps(plan_obj.assignment, sort_keys=True)
    map_payload_before = json.dumps(plan_obj.map_payload, sort_keys=True)
    created_at_before = plan_obj.created_at
    identity_before = plan_obj.identity
    before_bytes = Path(board_copy).read_bytes()
    before_hash = _sha256(board_copy)

    for kwargs in ({}, {"subnet_ids": [vcc_id]}, {"subnet_ids": [entries["GND"]["subnet_id"]]}):
        result = _replan(tools, plan["plan_id"], board_copy, **kwargs)
        assert result["success"] is False
        assert result["reason"] == "replan_failed"
        assert "malformed" in result["error"]
        assert json.dumps(plan_obj.entries, sort_keys=True) == entries_before
        assert dict(plan_obj.options) == options_before
        assert set(plan_obj.executed) == executed_before
        assert json.dumps(plan_obj.assignment, sort_keys=True) == assignment_before
        assert json.dumps(plan_obj.map_payload, sort_keys=True) == map_payload_before
        assert plan_obj.created_at == created_at_before
        assert plan_obj.identity == identity_before
        assert Path(board_copy).read_bytes() == before_bytes
        assert _sha256(board_copy) == before_hash
    assert not Path(board_copy + ".bak").exists()
    assert not Path(board_copy).with_name("route-checkpoints").exists()


def _edge_clearance_board(
    tmp_path: Path,
    *,
    height: float = 20.0,
    pad_y: float = 2.0,
    project_edge: float | None = None,
    name: str = "edge_clearance.kicad_pcb",
    pad_b_layer: str = "F.Cu",
) -> str:
    b_mask = "F.Mask" if pad_b_layer == "F.Cu" else "B.Mask"
    pcb = f"""(kicad_pcb
\t(version 20260206)
\t(generator "test")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(31 "B.Cu" signal)
\t\t(44 "Edge.Cuts" user)
\t)
\t(net "VCC")
\t(footprint "R"
\t\t(layer "F.Cu")
\t\t(at 4.0 {pad_y} 0.0)
\t\t(property "Reference" "R1")
\t\t(pad "1" smd rect
\t\t\t(at 0.0 0.0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu" "F.Mask")
\t\t\t(net "VCC")
\t\t)
\t)
\t(footprint "R"
\t\t(layer "{pad_b_layer}")
\t\t(at 16.0 {pad_y} 0.0)
\t\t(property "Reference" "R2")
\t\t(pad "1" smd rect
\t\t\t(at 0.0 0.0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "{pad_b_layer}" "{b_mask}")
\t\t\t(net "VCC")
\t\t)
\t)
\t(gr_rect
\t\t(start 0.0 0.0)
\t\t(end 20.0 {height})
\t\t(stroke (width 0.1) (type solid))
\t\t(fill none)
\t\t(layer "Edge.Cuts")
\t)
)
"""
    path = tmp_path / name
    path.write_text(pcb, encoding="utf-8")
    if project_edge is not None:
        rules = {
            "min_clearance": 0.2,
            "min_track_width": 0.25,
            "min_via_diameter": 0.6,
            "min_through_hole_diameter": 0.3,
            "min_copper_edge_clearance": project_edge,
        }
        path.with_suffix(".kicad_pro").write_text(
            json.dumps(
                {
                    "board": {"design_settings": {"rules": rules}},
                    "net_settings": {
                        "classes": [
                            {
                                "name": "Default",
                                "track_width": 0.25,
                                "clearance": 0.2,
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
    return str(path)


def test_plan_edge_clearance_defaults_precedence_and_validation(tmp_path, tools):
    pcb = _edge_clearance_board(tmp_path, pad_y=2.0, project_edge=None)
    before_bytes = Path(pcb).read_bytes()

    default_plan = _plan(pcb, options=_options(max_iterations=1))
    assert default_plan["success"] is True, default_plan
    assert default_plan["edge_clearance_mm"] == pytest.approx(0.5)
    assert default_plan["summary"]["edge_clearance_mm"] == pytest.approx(0.5)
    assert "edge_clearance_mm" not in default_plan["options"]

    explicit_plan = _plan(pcb, options=_options(max_iterations=1, edge_clearance_mm=0.8))
    assert explicit_plan["success"] is True, explicit_plan
    assert explicit_plan["edge_clearance_mm"] == pytest.approx(0.8)
    assert explicit_plan["summary"]["edge_clearance_mm"] == pytest.approx(0.8)
    assert explicit_plan["options"]["edge_clearance_mm"] == pytest.approx(0.8)

    # Add project rules; explicit can raise but never weaken them.
    rules = {
        "min_clearance": 0.2,
        "min_track_width": 0.25,
        "min_via_diameter": 0.6,
        "min_through_hole_diameter": 0.3,
        "min_copper_edge_clearance": 0.6,
    }
    Path(pcb).with_suffix(".kicad_pro").write_text(
        json.dumps(
            {
                "board": {"design_settings": {"rules": rules}},
                "net_settings": {
                    "classes": [
                        {
                            "name": "Default",
                            "track_width": 0.25,
                            "clearance": 0.2,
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
    project_only = _plan(pcb, options=_options(max_iterations=1))
    assert project_only["edge_clearance_mm"] == pytest.approx(0.6)
    lower = _plan(pcb, options=_options(max_iterations=1, edge_clearance_mm=0.2))
    assert lower["edge_clearance_mm"] == pytest.approx(0.6)
    higher = _plan(pcb, options=_options(max_iterations=1, edge_clearance_mm=0.9))
    assert higher["edge_clearance_mm"] == pytest.approx(0.9)

    for bad in (True, -0.1, math.nan, math.inf, "0.5"):
        invalid = _plan(pcb, options=_options(edge_clearance_mm=bad))
        assert "error" in invalid, (bad, invalid)
        assert "edge_clearance_mm" in invalid["error"]
    assert Path(pcb).read_bytes() == before_bytes
    assert not Path(pcb + ".bak").exists()


def test_plan_edge_clearance_propagates_to_preflight_and_execute(tmp_path, tools, monkeypatch):
    pcb = _edge_clearance_board(tmp_path, pad_y=2.0, project_edge=None)
    plan = _plan(pcb, options=_options(max_iterations=1, edge_clearance_mm=0.8))
    assert plan["success"] is True, plan

    captured: list[RouteRequest] = []

    def fake_route(req, data=None, *, cancel=None):
        captured.append(req)
        return _fake_route_follow(req, data)

    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)

    replanned = _replan(
        tools,
        plan["plan_id"],
        pcb,
        options={"edge_clearance_mm": 0.9},
    )
    assert replanned["success"] is True, replanned
    assert replanned["edge_clearance_mm"] == pytest.approx(0.9)
    assert replanned["summary"]["edge_clearance_mm"] == pytest.approx(0.9)
    assert replanned["options"]["edge_clearance_mm"] == pytest.approx(0.9)

    preflight = _preflight(tools, plan["plan_id"], pcb)
    assert preflight["success"] is True, preflight
    assert preflight["edge_clearance_mm"] == pytest.approx(0.9)
    assert preflight["results"][0]["edge_clearance_mm"] == pytest.approx(0.9)
    assert captured and captured[-1].edge_clearance == pytest.approx(0.9)

    executed = _execute(tools, plan["plan_id"], pcb)
    assert executed["success"] is True, executed
    assert executed["written"] is True
    assert executed["edge_clearance_mm"] == pytest.approx(0.9)
    assert all(req.edge_clearance == pytest.approx(0.9) for req in captured)


def test_via_edge_failure_is_board_edge_not_corridor_or_via_site(tmp_path, tools):
    """No via can satisfy radius+edge clearance on this 20x1.2 mm board:
    both the staged via gate and an explicit via anchor must classify as
    actionable board-edge constraint, never corridor_exhausted/via_site."""
    pcb = _edge_clearance_board(
        tmp_path,
        height=1.2,
        pad_y=0.6,
        project_edge=0.5,
        pad_b_layer="B.Cu",
    )
    before_bytes = Path(pcb).read_bytes()
    before_hash = _sha256(pcb)
    plan = _plan(pcb, options={"track_width_mm": 0.1, "clearance_mm": 0.2, "max_iterations": 1})
    assert plan["success"] is True, plan
    assert len(plan["subnets"]) == 1
    sid = plan["subnets"][0]["subnet_id"]

    preflight = _preflight(tools, plan["plan_id"], pcb)
    assert preflight["success"] is True, preflight
    pre_record = preflight["results"][0]
    assert pre_record["status"] == "blocked"
    assert pre_record["blocking_class"] == "actionable_constraint"
    assert pre_record["failure_category"] == "board_edge"
    assert pre_record["failure_group"] == "clearance_violation"
    assert pre_record["failure_kind"] == "board-edge"
    assert pre_record["constraint"] == "board_edge"

    normal = _execute(tools, plan["plan_id"], pcb)
    assert normal["success"] is False
    assert normal["written"] is False
    assert normal["written_ids"] == []
    normal_record = normal["results"][0]
    assert normal_record["subnet_id"] == sid
    assert normal_record["status"] == "route-failure"
    assert normal_record["failure_category"] == "board_edge"
    assert normal_record["failure_group"] == "clearance_violation"
    assert normal_record["failure_kind"] == "board-edge"
    assert normal_record["constraint"] == "board_edge"
    assert Path(pcb).read_bytes() == before_bytes
    assert _sha256(pcb) == before_hash
    assert not Path(pcb + ".bak").exists()
    assert normal["checkpoint_id"] is None

    explicit = _execute(
        tools,
        plan["plan_id"],
        pcb,
        overrides={
            sid: {
                "waypoints": [
                    {
                        "kind": "via",
                        "pos": [10.0, 0.6],
                        "to_layer": "B.Cu",
                        "tol_mm": 0.5,
                    }
                ]
            }
        },
    )
    assert explicit["success"] is False
    assert explicit["written"] is False
    assert explicit["written_ids"] == []
    explicit_record = explicit["results"][0]
    assert explicit_record["subnet_id"] == sid
    assert explicit_record["status"] == "route-failure"
    assert explicit_record["failure_category"] == "board_edge"
    assert explicit_record["failure_group"] == "clearance_violation"
    assert explicit_record["failure_kind"] == "board-edge"
    assert explicit_record["constraint"] == "board_edge"
    assert "near requested (10.000, 0.600)" in explicit_record["reason"]
    assert Path(pcb).read_bytes() == before_bytes
    assert _sha256(pcb) == before_hash
    assert not Path(pcb + ".bak").exists()
    assert explicit["checkpoint_id"] is None
    assert not Path(pcb).with_name("route-checkpoints").exists()


def test_board_edge_failure_is_structured_and_writes_no_copper(tmp_path, tools):
    pcb = _edge_clearance_board(tmp_path, height=1.0, pad_y=0.5, project_edge=None)
    before_bytes = Path(pcb).read_bytes()
    before_hash = _sha256(pcb)
    before_mtime = _mtime_ns(pcb)
    plan = _plan(pcb, options=_options(max_iterations=1))
    assert plan["success"] is True, plan
    assert plan["edge_clearance_mm"] == pytest.approx(0.5)
    assert len(plan["subnets"]) == 1
    assert plan["unrouted"] == []

    preflight = _preflight(tools, plan["plan_id"], pcb)
    assert preflight["success"] is True, preflight
    assert preflight["edge_clearance_mm"] == pytest.approx(0.5)
    assert preflight["summary"] == {
        "total": 1,
        "feasible": 0,
        "blocked": 1,
        "skipped": 0,
        "planning_unrouted": 0,
        "not_realizable_by_pns": 0,
        "actionable_constraint": 1,
    }
    pre_record = preflight["results"][0]
    assert pre_record["status"] == "blocked"
    assert pre_record["blocking_class"] == "actionable_constraint"
    assert pre_record["failure_category"] == "board_edge"
    assert pre_record["failure_group"] == "clearance_violation"
    assert pre_record["failure_kind"] == "board-edge"
    assert pre_record["constraint"] == "board_edge"
    assert pre_record["edge_clearance_mm"] == pytest.approx(0.5)
    assert "suggested_action" in pre_record and pre_record["suggested_action"]
    assert Path(pcb).read_bytes() == before_bytes
    assert _sha256(pcb) == before_hash
    assert _mtime_ns(pcb) == before_mtime
    assert not Path(pcb + ".bak").exists()

    executed = _execute(tools, plan["plan_id"], pcb)
    assert executed["success"] is False
    assert executed["written"] is False
    assert executed["written_ids"] == []
    assert executed["edge_clearance_mm"] == pytest.approx(0.5)
    assert executed["failed_ids"] == [plan["subnets"][0]["subnet_id"]]
    record = executed["results"][0]
    assert record["status"] == "route-failure"
    assert record["failure_category"] == "board_edge"
    assert record["failure_group"] == "clearance_violation"
    assert record["failure_kind"] == "board-edge"
    assert record["constraint"] == "board_edge"
    assert "suggested_action" in record and record["suggested_action"]
    assert executed["checkpoint_id"] is None
    assert Path(pcb).read_bytes() == before_bytes
    assert _sha256(pcb) == before_hash
    assert _mtime_ns(pcb) == before_mtime
    assert not Path(pcb + ".bak").exists()
    assert not Path(pcb).with_name("route-checkpoints").exists()
