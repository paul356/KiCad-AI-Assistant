"""Tests for the DRC-driven route feedback loop (``pcb_route_drc_loop``)."""

from __future__ import annotations

import asyncio
import glob
import json
from pathlib import Path
import shutil
import threading
import time

import pytest

from kcaa.router.path_postprocess import OutputSegment
from kcaa.router.router import RouteResult
import kcaa.tools.pcb_routing_tools as routing_tools
from kcaa.utils.cancellation import CancelToken, RouteCancelled
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

_TESTS_DIR = Path(__file__).resolve().parents[2]
_INTEGRATION_FIXTURE = _TESTS_DIR / "integration" / "fixtures" / "test_routing_board.kicad_pcb"

_MAP_PAYLOAD = {"layers": ["F.Cu"], "pitch_mm": 1.0, "origin": [0.0, 0.0]}
_GUIDE_PATH = [
    {"layer": "F.Cu", "col": 10, "row": 10},
    {"layer": "F.Cu", "col": 11, "row": 10},
]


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


def _board_copy(tmp_path, name: str = "board.kicad_pcb") -> str:
    dst = tmp_path / name
    shutil.copy(_INTEGRATION_FIXTURE, dst)
    pro = _INTEGRATION_FIXTURE.with_suffix(".kicad_pro")
    if pro.exists():
        shutil.copy(pro, dst.with_suffix(".kicad_pro"))
    return str(dst)


def _options(**overrides) -> dict:
    options = {"track_width_mm": 0.25, "clearance_mm": 0.2}
    options.update(overrides)
    return options


def _violation(vtype: str, descriptions: list[str], *, excluded: bool = False) -> dict:
    return {
        "type": vtype,
        "severity": "error",
        "excluded": excluded,
        "comment": "",
        "description": "",
        "category": "violations",
        "layer": "F.Cu",
        "pos": None,
        "items": [{"description": desc, "x": 0.0, "y": 0.0, "uuid": ""} for desc in descriptions],
    }


def _fake_route_result(req) -> RouteResult:
    return RouteResult(
        segments=[
            OutputSegment(
                x1=10.5,
                y1=10.5,
                x2=10.75,
                y2=10.5,
                width=0.25,
                layer=req.layer_hint or "F.Cu",
                net=req.net,
            )
        ],
        start=(10.5, 10.5),
        end=(10.75, 10.5),
        layers_used=[req.layer_hint or "F.Cu"],
        algorithm="pns",
    )


def _install_stub_routing(monkeypatch):
    """Stub Stage A/B/C while still exercising the real delete/write/refine path."""
    assign_calls: list[dict] = []

    def fake_build(*args, **kwargs):
        return dict(_MAP_PAYLOAD)

    def fake_assign(
        pcb_path,
        *,
        nets=None,
        history=None,
        pres_fac_init=None,
        congestion_map=None,
        subnet_filter=None,
        **kwargs,
    ):
        selected = list(nets) if nets is not None else ["VCC", "GND"]
        returned_history = (
            list(history)
            if history
            else [{"layer": "F.Cu", "a": [10, 10], "b": [11, 10], "value": 1.0}]
        )
        subnets = [
            {
                "net": net,
                "from": {"ref": "R1", "pad": "1"},
                "to": {"ref": "C1", "pad": "1"},
                "path": [dict(node) for node in _GUIDE_PATH],
                "vias": [],
                "cost": 1.0,
            }
            for net in selected
        ]
        call = {
            "nets": nets,
            "history": history,
            "pres_fac_init": pres_fac_init,
            "subnet_filter": subnet_filter,
            "returned_history": returned_history,
        }
        assign_calls.append(call)
        return {
            "congestion_map": dict(_MAP_PAYLOAD),
            "iterations": 1,
            "converged": True,
            "total_overflow": 0.0,
            "overflow_edges": [],
            "subnets": subnets,
            "unrouted": [],
            "pres_fac_final": pres_fac_init if pres_fac_init is not None else 1.0,
            "net_selection": "all_multi_pad_nets" if nets is None else "explicit",
            "all_routed": True,
            "history": returned_history,
        }

    def fake_route(req, data=None, *, cancel=None):
        if cancel is not None and cancel.is_set():
            raise RouteCancelled("stub-cancel")
        return _fake_route_result(req)

    monkeypatch.setattr(routing_tools, "build_congestion_map", fake_build)
    monkeypatch.setattr(routing_tools, "assign_subnets", fake_assign)
    monkeypatch.setattr(routing_tools, "auto_route_pair", fake_route)
    return assign_calls


def _install_drc(monkeypatch, responses):
    calls: list[str] = []

    def fake_drc(pcb_path: str):
        calls.append(pcb_path)
        index = min(len(calls) - 1, len(responses) - 1)
        response = responses[index]
        if callable(response):
            response = response(pcb_path, len(calls))
        return {
            "success": True,
            "violations": response,
            "violation_count": len(response),
            "error_count": len(response),
            "warning_count": 0,
            "exclusion_count": 0,
            "kicad_version": "10.0.6",
            "source": "stub",
            "coordinate_units": "mm",
        }

    monkeypatch.setattr(routing_tools, "run_drc_headless", fake_drc)
    # The DRC path is fully stubbed here, so the tool's host preflight must
    # not depend on whether kicad-cli is installed on the test runner.
    monkeypatch.setattr(routing_tools, "get_kicad_version", lambda: "10.0.6")
    return calls


def _assert_result_contract(result: dict) -> None:
    for key in (
        "pcb_path",
        "drc_clean",
        "halted_reason",
        "halted_detail",
        "rounds",
        "remaining_violations",
        "backup_path",
        "error",
    ):
        assert key in result, f"missing result field {key!r}: {result}"
    assert result["halted_reason"] in {"clean", "max_rounds", "cancelled", "error"}
    assert isinstance(result["drc_clean"], bool)
    for entry in result["rounds"]:
        for key in ("round", "violations_before", "violations_after", "reworked_nets"):
            assert key in entry, f"missing round field {key!r}: {entry}"


def _count_nodes(board: str) -> dict[str, int]:
    data = load_pcb(board)
    counts = {"segment": 0, "arc": 0, "via": 0, "footprint": 0, "zone": 0}
    for node in data:
        if isinstance(node, list) and node:
            kind = str(node[0])
            if kind in counts:
                counts[kind] += 1
    return counts


def test_stub_clean_after_one_rework_round_and_backup_semantics(monkeypatch, tools, tmp_path):
    board = _board_copy(tmp_path)
    # Add copper on another net to prove rework removes only the offending net.
    data = load_pcb(board)
    data.append(
        [
            routing_tools.sexpdata.Symbol("segment"),
            [routing_tools.sexpdata.Symbol("start"), 20.0, 20.0],
            [routing_tools.sexpdata.Symbol("end"), 21.0, 20.0],
            [routing_tools.sexpdata.Symbol("width"), 0.25],
            [routing_tools.sexpdata.Symbol("layer"), "F.Cu"],
            [routing_tools.sexpdata.Symbol("net"), "GND"],
        ]
    )
    save_pcb(board, data)
    bak_path = Path(board + ".bak")
    if bak_path.exists():
        bak_path.unlink()
    before_counts = _count_nodes(board)

    assign_calls = _install_stub_routing(monkeypatch)
    drc_calls = _install_drc(
        monkeypatch,
        [
            [_violation("clearance", ["Track [VCC] on F.Cu, length 1.0000 mm"])],
            [],
        ],
    )
    real_save = routing_tools.save_pcb
    saves: list[tuple[bytes, str | None]] = []

    def spy_save(path, data):
        pre = Path(path).read_bytes()
        bak = real_save(path, data)
        saves.append((pre, bak))
        return bak

    monkeypatch.setattr(routing_tools, "save_pcb", spy_save)

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=2,
            max_seconds=30.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "clean"
    assert result["drc_clean"] is True
    assert result["remaining_violations"] == []
    assert len(drc_calls) == 2
    assert len(result["rounds"]) == 1
    entry = result["rounds"][0]
    assert entry["round"] == 1
    assert len(entry["violations_before"]) == 1
    assert entry["violations_before"][0]["nets"] == ["VCC"]
    assert entry["violations_after"] == []
    assert entry["reworked_nets"] == ["VCC"]
    assert len(assign_calls) == 2
    assert assign_calls[1]["nets"] == ["VCC"]
    assert assign_calls[1]["history"] == assign_calls[0]["returned_history"]
    assert assign_calls[1]["pres_fac_init"] == pytest.approx(1.3)

    assert result["backup_path"] == board + ".bak"
    assert bak_path.exists()
    assert saves, "expected at least one board write"
    assert bak_path.read_bytes() == saves[-1][0]

    after_counts = _count_nodes(board)
    assert after_counts["segment"] == before_counts["segment"]  # VCC replaced, GND kept
    assert after_counts["footprint"] == before_counts["footprint"]
    assert after_counts["zone"] == before_counts["zone"]
    after = load_pcb(board)
    gnd_segments = [
        node
        for node in after
        if routing_tools._segment_fields(node) is not None
        and routing_tools._segment_fields(node).get("net") == "GND"
    ]
    vcc_segments = [
        node
        for node in after
        if routing_tools._segment_fields(node) is not None
        and routing_tools._segment_fields(node).get("net") == "VCC"
    ]
    assert len(gnd_segments) == 1
    assert len(vcc_segments) == 1


def test_non_routing_violations_never_trigger_rework(monkeypatch, tools, tmp_path):
    board = _board_copy(tmp_path)
    assign_calls = _install_stub_routing(monkeypatch)
    ignored = [
        _violation("silk_over_copper", ["Reference field of R1", "Pad 1 [VCC] of R1"]),
        _violation("silk_edge_clearance", ["Reference field of R1"]),
        _violation("board_edge_clearance", ["Track [VCC] on F.Cu"]),
        _violation("outline", ["Board outline"]),
        _violation("malformed_outline", ["Board outline"]),
        _violation("lib_footprint_mismatch", ["Footprint R1"]),
        _violation("footprint", ["Footprint R1"]),
        _violation("courtyard_overlap", ["Footprint R1"]),
        _violation("padstack", ["Pad 1 [GND] of D1 on In1.Cu"]),
        _violation("schematic_parity", ["Symbol R1"]),
        _violation("zones", ["Zone"]),
        _violation("text_overlap", ["Text"]),
        _violation("clearance", ["Track [VCC] on F.Cu"], excluded=True),
    ]
    drc_calls = _install_drc(monkeypatch, [ignored])

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=3,
            max_seconds=30.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "clean"
    assert result["drc_clean"] is True
    assert result["rounds"] == []
    assert result["remaining_violations"] == []
    assert len(drc_calls) == 1
    assert len(assign_calls) == 1


def test_missing_kicad_cli_fails_before_lock_or_write(monkeypatch, tools, tmp_path):
    board = _board_copy(tmp_path)
    before = Path(board).read_bytes()
    bak_path = Path(board + ".bak")
    if bak_path.exists():
        bak_path.unlink()
    before_baks = set(glob.glob(board + "*.bak"))

    monkeypatch.setattr(routing_tools, "get_kicad_version", lambda: None)
    lock_calls: list[str] = []

    def fail_lock(path):
        lock_calls.append(path)
        raise AssertionError("route lock must not be taken when kicad-cli is unavailable")

    monkeypatch.setattr(routing_tools, "route_lock_for", fail_lock)
    monkeypatch.setattr(
        routing_tools,
        "build_congestion_map",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("routing must not run")),
    )

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=2,
            max_seconds=30.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "error"
    assert result["drc_clean"] is False
    assert "kicad-cli" in result["error"]
    assert result["rounds"] == []
    assert result["remaining_violations"] == []
    assert "initial_route" not in result
    assert result["backup_path"] is None
    assert lock_calls == []
    assert Path(board).read_bytes() == before
    assert set(glob.glob(board + "*.bak")) == before_baks


def test_max_rework_rounds_exhausted_and_pres_fac_schedule(monkeypatch, tools, tmp_path):
    board = _board_copy(tmp_path)
    assign_calls = _install_stub_routing(monkeypatch)
    violation = _violation("clearance", ["Track [VCC] on F.Cu, length 1.0000 mm"])
    drc_calls = _install_drc(monkeypatch, [[violation]])

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(pres_fac_init=1.0, pres_fac_mult=1.3, pres_fac_cap=1.5),
            max_rework_rounds=2,
            max_seconds=30.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "max_rounds"
    assert result["halted_detail"] == "round_budget"
    assert result["drc_clean"] is False
    assert len(result["remaining_violations"]) == 1
    assert result["remaining_violations"][0]["nets"] == ["VCC"]
    assert len(result["rounds"]) == 2
    assert [entry["round"] for entry in result["rounds"]] == [1, 2]
    assert all(entry["reworked_nets"] == ["VCC"] for entry in result["rounds"])
    assert all(len(entry["violations_before"]) == 1 for entry in result["rounds"])
    assert all(len(entry["violations_after"]) == 1 for entry in result["rounds"])
    assert len(drc_calls) == 3
    assert [call["pres_fac_init"] for call in assign_calls] == pytest.approx([1.0, 1.3, 1.5])


def test_max_rework_rounds_zero_stops_after_initial_drc(monkeypatch, tools, tmp_path):
    board = _board_copy(tmp_path)
    assign_calls = _install_stub_routing(monkeypatch)
    violation = _violation("clearance", ["Track [VCC] on F.Cu"])
    drc_calls = _install_drc(monkeypatch, [[violation]])

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=0,
            max_seconds=30.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "max_rounds"
    assert result["halted_detail"] == "round_budget"
    assert result["drc_clean"] is False
    assert len(result["rounds"]) == 0
    assert len(result["remaining_violations"]) == 1
    assert len(drc_calls) == 1
    assert len(assign_calls) == 1


def test_time_budget_stops_before_rework(monkeypatch, tools, tmp_path):
    board = _board_copy(tmp_path)
    assign_calls = _install_stub_routing(monkeypatch)
    violation = _violation("clearance", ["Track [VCC] on F.Cu"])
    drc_calls = _install_drc(monkeypatch, [[violation]])

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=2,
            max_seconds=1e-9,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "max_rounds"
    assert result["halted_detail"] == "time_budget"
    assert result["drc_clean"] is False
    assert result["rounds"] == []
    assert len(result["remaining_violations"]) == 1
    assert len(assign_calls) == 1
    assert len(drc_calls) == 1


def test_time_budget_checked_between_rounds_not_mid_round(monkeypatch, tools, tmp_path):
    from types import SimpleNamespace

    board = _board_copy(tmp_path)
    assign_calls = _install_stub_routing(monkeypatch)
    violation = _violation("clearance", ["Track [VCC] on F.Cu"])
    now = {"value": 0.0}
    fake_time = SimpleNamespace(
        monotonic=lambda: now["value"],
        time=lambda: 1000.0,
        sleep=lambda _seconds: None,
    )
    monkeypatch.setattr(routing_tools, "time", fake_time)

    def drc_response(pcb_path, call_index):
        if call_index == 2:
            now["value"] = 10.0
        return [violation]

    drc_calls = _install_drc(monkeypatch, [drc_response])

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=3,
            max_seconds=5.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "max_rounds"
    assert result["halted_detail"] == "time_budget"
    assert result["drc_clean"] is False
    assert len(result["rounds"]) == 1
    assert len(assign_calls) == 2
    assert len(drc_calls) == 2
    assert len(result["remaining_violations"]) == 1
    assert result["elapsed_seconds"] == pytest.approx(10.0)


def test_elapsed_seconds_covers_preflight_and_lock_wait(monkeypatch, tools, tmp_path):
    from types import SimpleNamespace

    board = _board_copy(tmp_path)
    _install_stub_routing(monkeypatch)
    _install_drc(monkeypatch, [[]])
    now = {"value": 0.0}
    fake_time = SimpleNamespace(
        monotonic=lambda: now["value"],
        time=lambda: 1000.0,
        sleep=lambda _seconds: None,
    )
    monkeypatch.setattr(routing_tools, "time", fake_time)

    def slow_preflight():
        now["value"] += 2.0
        return "10.0.6"

    monkeypatch.setattr(routing_tools, "get_kicad_version", slow_preflight)
    real_acquire = routing_tools._acquire_route_lock

    async def slow_acquire(lock):
        now["value"] += 3.0
        await real_acquire(lock)

    monkeypatch.setattr(routing_tools, "_acquire_route_lock", slow_acquire)

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=0,
            max_seconds=30.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "clean"
    assert result["elapsed_seconds"] == pytest.approx(5.0)


def test_no_actionable_violations_stops_without_looping(monkeypatch, tools, tmp_path):
    board = _board_copy(tmp_path)
    assign_calls = _install_stub_routing(monkeypatch)
    drc_calls = _install_drc(
        monkeypatch,
        [
            [
                _violation("clearance", ["Track on F.Cu"]),
                _violation("track_dangling", ["Track [<no net>] on F.Cu"]),
                _violation("clearance", ["Track [OTHER] on F.Cu"]),
            ]
        ],
    )

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=2,
            max_seconds=30.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "max_rounds"
    assert result["halted_detail"] == "no_actionable_violations"
    assert result["drc_clean"] is False
    assert result["rounds"] == []
    assert len(result["remaining_violations"]) == 3
    assert result["remaining_violations"][2]["nets"] == ["OTHER"]
    assert len(assign_calls) == 1
    assert len(drc_calls) == 1


@pytest.mark.parametrize(
    ("kwargs", "fragment"),
    [
        ({"options": {"track_width_mm": 0.25}}, "clearance_mm"),
        (
            {"options": {"track_width_mm": 0.25, "clearance_mm": 0.2, "bogus": 1}},
            "unknown",
        ),
        ({"options": "not-a-dict"}, "options must be a dict"),
        ({"max_rework_rounds": -1}, "max_rework_rounds"),
        ({"max_rework_rounds": True}, "max_rework_rounds"),
        ({"max_rework_rounds": 1.5}, "max_rework_rounds"),
        ({"max_seconds": 0}, "max_seconds"),
        ({"max_seconds": -1.0}, "max_seconds"),
        ({"max_seconds": float("nan")}, "max_seconds"),
        ({"max_seconds": float("inf")}, "max_seconds"),
        ({"nets": "VCC"}, "nets"),
        ({"nets": [1]}, "nets"),
    ],
)
def test_invalid_arguments_return_error_without_writing(
    monkeypatch, tools, tmp_path, kwargs, fragment
):
    board = _board_copy(tmp_path)
    before = Path(board).read_bytes()
    bak_path = Path(board + ".bak")
    if bak_path.exists():
        bak_path.unlink()
    monkeypatch.setattr(
        routing_tools,
        "route_lock_for",
        lambda path: (_ for _ in ()).throw(AssertionError("no lock for invalid input")),
    )
    call_kwargs = {"pcb_path": board, "options": _options()}
    call_kwargs.update(kwargs)
    # ``options`` override above replaces the default dict intentionally.
    result = asyncio.run(tools["pcb_route_drc_loop"](**call_kwargs))
    assert set(result) == {"error"}
    assert fragment in result["error"]
    assert Path(board).read_bytes() == before
    assert not bak_path.exists()


def test_classify_copper_violations_whitelist_and_net_extraction():
    whitelist = [
        "shorting_items",
        "clearance",
        "track_width",
        "track_dangling",
        "via_diameter",
        "via_hole",
        "via_dangling",
        "hole_clearance",
        "tracks_crossing",
        "unconnected_items",
    ]
    violations = [_violation(vtype, ["Track [VCC] on F.Cu"]) for vtype in whitelist]
    classified = routing_tools.classify_copper_violations(violations)
    assert [entry["type"] for entry in classified] == whitelist
    assert all("nets" not in original for original in violations)
    assert all(entry["nets"] == ["VCC"] for entry in classified)

    ignored_types = [
        "silk_over_copper",
        "silk_edge_clearance",
        "board_edge_clearance",
        "outline",
        "malformed_outline",
        "lib_footprint_mismatch",
        "footprint",
        "courtyard_overlap",
        "padstack",
        "schematic_parity",
        "zones",
        "text_overlap",
    ]
    assert (
        routing_tools.classify_copper_violations(
            [_violation(vtype, ["Track [VCC] on F.Cu"]) for vtype in ignored_types]
        )
        == []
    )
    assert (
        routing_tools.classify_copper_violations(
            [_violation("clearance", ["Track [VCC] on F.Cu"], excluded=True)]
        )
        == []
    )

    extracted = routing_tools.classify_copper_violations(
        [
            _violation(
                "clearance",
                [
                    "Track (outer) [VCC] on F.Cu [GND]",
                    "Pad 1 [gnd] of D1 on In1.Cu",
                    "Pad 2 [VCC] of C1 on F.Cu",
                    "Track [<no net>] on F.Cu",
                    "Track [<invalid>] on F.Cu",
                    "Track [] on F.Cu",
                    "Track without brackets",
                ],
            )
        ]
    )
    assert len(extracted) == 1
    assert extracted[0]["nets"] == ["VCC", "gnd"]


def test_worker_cancel_in_rework_round_rolls_back_to_round_start(monkeypatch, tmp_path):
    board = _board_copy(tmp_path)
    pre_job = Path(board).read_bytes()
    bak_path = Path(board + ".bak")
    if bak_path.exists():
        bak_path.unlink()
    _install_stub_routing(monkeypatch)
    round_start: dict[str, bytes | None] = {}
    violation = _violation("clearance", ["Track [VCC] on F.Cu"])

    def capture_round_start(pcb_path, call_index):
        if call_index == 1:
            round_start["board"] = Path(pcb_path).read_bytes()
            round_start["bak"] = (
                Path(pcb_path + ".bak").read_bytes() if Path(pcb_path + ".bak").exists() else None
            )
        return [violation]

    _install_drc(monkeypatch, [capture_round_start])
    token = CancelToken()
    real_subset = routing_tools._route_subset_sync
    subset_calls = {"count": 0}

    def cancel_on_rework_round(*args, **kwargs):
        subset_calls["count"] += 1
        if subset_calls["count"] == 2:
            token.cancel()
        return real_subset(*args, **kwargs)

    monkeypatch.setattr(routing_tools, "_route_subset_sync", cancel_on_rework_round)

    result = routing_tools._run_drc_route_loop_sync(
        board,
        ["VCC"],
        _options(),
        2,
        30.0,
        cancel=token,
        cli_preflight_done=True,
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "cancelled"
    assert result["drc_clean"] is False
    assert result["rounds"] == []
    assert len(result["remaining_violations"]) == 1
    assert round_start["board"] is not None
    assert round_start["board"] != pre_job
    assert Path(board).read_bytes() == round_start["board"]
    assert bak_path.exists()
    assert round_start["bak"] is not None
    assert bak_path.read_bytes() == round_start["bak"]


def test_worker_cancel_in_initial_round_after_write_restores_pre_job(monkeypatch, tmp_path):
    board = _board_copy(tmp_path)
    pre_job = Path(board).read_bytes()
    bak_path = Path(board + ".bak")
    if bak_path.exists():
        bak_path.unlink()
    _install_stub_routing(monkeypatch)
    _install_drc(monkeypatch, [[]])
    token = CancelToken()
    real_save = routing_tools.save_pcb

    def save_then_cancel(path, data):
        result = real_save(path, data)
        token.cancel()
        return result

    monkeypatch.setattr(routing_tools, "save_pcb", save_then_cancel)
    result = routing_tools._run_drc_route_loop_sync(
        board,
        ["VCC"],
        _options(),
        1,
        30.0,
        cancel=token,
        cli_preflight_done=True,
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "cancelled"
    assert result["drc_clean"] is False
    assert result["rounds"] == []
    assert result["remaining_violations"] == []
    assert Path(board).read_bytes() == pre_job
    assert not bak_path.exists()


def test_mcp_session_close_cancels_loop_and_leaves_board_and_bak_unchanged(monkeypatch, tmp_path):
    from fastmcp import Client, FastMCP

    from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools

    board = _board_copy(tmp_path)
    before = Path(board).read_bytes()
    bak_path = Path(board + ".bak")
    if bak_path.exists():
        bak_path.unlink()
    backups_before = set(glob.glob(board + "*.bak"))
    monkeypatch.setattr(routing_tools, "get_kicad_version", lambda: "10.0.6")
    entered = threading.Event()
    observed: list[str] = []

    monkeypatch.setattr(routing_tools, "build_congestion_map", lambda *a, **k: dict(_MAP_PAYLOAD))

    def fake_assign(pcb_path, *, nets=None, **kwargs):
        return {
            "congestion_map": dict(_MAP_PAYLOAD),
            "iterations": 1,
            "converged": True,
            "total_overflow": 0.0,
            "overflow_edges": [],
            "subnets": [
                {
                    "net": "VCC",
                    "from": {"ref": "R1", "pad": "1"},
                    "to": {"ref": "C1", "pad": "1"},
                    "path": [dict(node) for node in _GUIDE_PATH],
                    "vias": [],
                    "cost": 1.0,
                }
            ],
            "unrouted": [],
            "pres_fac_final": 1.0,
            "net_selection": "explicit",
            "all_routed": True,
            "history": [],
        }

    def blocking_router(req, data=None, *, cancel=None):
        entered.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                observed.append("cancel")
                raise RouteCancelled("mcp-cancel")
            time.sleep(0.01)
        observed.append("timeout")
        return _fake_route_result(req)

    monkeypatch.setattr(routing_tools, "assign_subnets", fake_assign)
    monkeypatch.setattr(routing_tools, "auto_route_pair", blocking_router)

    mcp = FastMCP("route-drc-loop-cancel")
    register_pcb_routing_tools(mcp)

    async def scenario() -> None:
        client = Client(mcp)
        await client.__aenter__()
        args = {
            "pcb_path": board,
            "nets": ["VCC"],
            "options": _options(),
            "max_rework_rounds": 1,
            "max_seconds": 30.0,
        }
        task = asyncio.create_task(client.call_tool_mcp("pcb_route_drc_loop", args))
        assert await asyncio.to_thread(entered.wait, 2.0), "loop worker never started"
        await client.__aexit__(None, None, None)
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await asyncio.wait_for(task, 3.0)
        for _ in range(100):
            if observed:
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert observed == ["cancel"]
    assert Path(board).read_bytes() == before
    assert set(glob.glob(board + "*.bak")) == backups_before


def test_external_save_preserved_and_completed_rounds_kept(monkeypatch, tools, tmp_path):
    board = _board_copy(tmp_path)
    _install_stub_routing(monkeypatch)
    violation = _violation("clearance", ["Track [VCC] on F.Cu"])
    _install_drc(monkeypatch, [[violation]])
    external_board = Path(board).read_bytes() + b"\n"
    external_bak = b"external-writer-backup"
    real_snapshot = routing_tools._snapshot_round_snapshot
    snapshot_calls = {"count": 0}

    def snapshot_with_external_save(path):
        snapshot_calls["count"] += 1
        if snapshot_calls["count"] == 3:
            Path(path).write_bytes(external_board)
            Path(path + ".bak").write_bytes(external_bak)
        return real_snapshot(path)

    monkeypatch.setattr(routing_tools, "_snapshot_round_snapshot", snapshot_with_external_save)

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=2,
            max_seconds=30.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "error"
    assert result["halted_detail"] == "external_conflict"
    assert result["drc_clean"] is False
    assert "board changed externally" in result["error"]
    assert "external save" in result["error"]
    assert "backup preserved at" in result["error"]
    assert len(result["rounds"]) == 1
    assert result["rounds"][0]["reworked_nets"] == ["VCC"]
    assert len(result["remaining_violations"]) == 1
    assert Path(board).read_bytes() == external_board
    assert Path(board + ".bak").read_bytes() == external_bak


def test_external_board_only_save_without_backup_reports_no_backup(monkeypatch, tools, tmp_path):
    board = _board_copy(tmp_path)
    bak_path = Path(board + ".bak")
    if bak_path.exists():
        bak_path.unlink()
    violation = _violation("clearance", ["Track [VCC] on F.Cu"])

    def route_without_write(
        pcb_path,
        *,
        nets,
        job_options,
        guide_retry_limit,
        expected_identity,
        pres_fac_init,
        history,
        cancel,
    ):
        return (
            {
                "subnets": [{"net": "VCC"}],
                "unrouted": [],
                "iterations": 1,
                "converged": True,
                "all_routed": True,
                "history": [],
            },
            [],
            expected_identity,
        )

    monkeypatch.setattr(routing_tools, "_route_subset_sync", route_without_write)
    external_bytes = Path(board).read_bytes() + b"\n"

    def drc_after_external_edit(pcb_path, call_index):
        Path(pcb_path).write_bytes(external_bytes)
        return [violation]

    _install_drc(monkeypatch, [drc_after_external_edit])

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=2,
            max_seconds=30.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "error"
    assert result["halted_detail"] == "external_conflict"
    assert result["drc_clean"] is False
    assert not bak_path.exists()
    assert "backup preserved" not in result["error"]
    assert "no backup exists" in result["error"]
    assert result["backup_path"] is None
    assert len(result["remaining_violations"]) == 1
    assert Path(board).read_bytes() == external_bytes


def test_round_snapshot_error_preserves_last_known_violations(monkeypatch, tools, tmp_path):
    board = _board_copy(tmp_path)
    _install_stub_routing(monkeypatch)
    initial_violation = _violation("track_dangling", ["Track [VCC] on F.Cu"])
    clearance_violation = _violation("clearance", ["Track [GND] on F.Cu"])
    short_violation = _violation(
        "shorting_items", ["Track [VCC] on In1.Cu", "Track [GND] on In1.Cu"]
    )
    _install_drc(
        monkeypatch,
        [[initial_violation], [clearance_violation, short_violation]],
    )
    real_snapshot = routing_tools._snapshot_round_snapshot
    snapshot_calls = {"count": 0}

    def fail_on_round_two(path):
        snapshot_calls["count"] += 1
        if snapshot_calls["count"] == 3:
            raise OSError("snapshot read failed")
        return real_snapshot(path)

    monkeypatch.setattr(routing_tools, "_snapshot_round_snapshot", fail_on_round_two)

    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=2,
            max_seconds=30.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "error"
    assert result["halted_detail"] == "loop_failed"
    assert "snapshot read failed" in result["error"]
    assert len(result["rounds"]) == 1
    assert result["initial_route"]["selected_nets"] == ["VCC"]
    assert result["initial_route"]["subnets"] == 1
    assert result["initial_route"]["converged"] is True
    assert result["initial_route"]["all_routed"] is True
    assert [entry["type"] for entry in result["remaining_violations"]] == [
        "clearance",
        "shorting_items",
    ]
    assert result["remaining_violations"][1]["nets"] == ["VCC", "GND"]


def _kicad_cli_available() -> bool:
    from kcaa.utils.kicad_cli import get_kicad_version

    try:
        return bool(get_kicad_version())
    except Exception:  # noqa: BLE001 - probe only
        return False


@pytest.fixture
def live_project_state(monkeypatch, tmp_path):
    """Trusted project root + scratch data dir for real kicad-cli validation."""
    from kcaa.utils.config import config
    import kcaa.utils.path_validator as path_validator_mod
    import kcaa.utils.secure_subprocess as secure_subprocess_mod

    project = tmp_path / "proj"
    project.mkdir()
    board = project / "test_board.kicad_pcb"
    board.write_bytes(_INTEGRATION_FIXTURE.read_bytes())
    pro = _INTEGRATION_FIXTURE.with_suffix(".kicad_pro")
    if pro.exists():
        (project / "test_board.kicad_pro").write_bytes(pro.read_bytes())
    else:
        (project / "test_board.kicad_pro").write_text("{}", encoding="utf-8")
    state_file = tmp_path / "project_state.json"
    state_file.write_text(
        json.dumps(
            {
                "version": 2,
                "written_at": "2026-12-18T00:00:00Z",
                "project_root": str(project),
                "profile_file": "test_board.kicad_pro",
                "pcb_files": ["test_board.kicad_pcb"],
                "schematic_files": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KCAA_PROJECT_STATE_FILE", str(state_file))
    monkeypatch.setattr(config, "get_kcaa_data_dir", lambda: str(tmp_path / "kcaa_data"))
    monkeypatch.setattr(path_validator_mod, "_default_validator", None)
    monkeypatch.setattr(secure_subprocess_mod, "_subprocess_runner", None)
    return board


@pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")
def test_real_kicad_cli_drc_is_parsed_and_filtered(monkeypatch, tools, live_project_state):
    board = str(live_project_state)
    before = Path(board).read_bytes()
    monkeypatch.setattr(routing_tools, "build_congestion_map", lambda *a, **k: dict(_MAP_PAYLOAD))

    def fake_assign(pcb_path, *, nets=None, **kwargs):
        return {
            "congestion_map": dict(_MAP_PAYLOAD),
            "iterations": 1,
            "converged": True,
            "total_overflow": 0.0,
            "overflow_edges": [],
            "subnets": [],
            "unrouted": [],
            "pres_fac_final": 1.0,
            "net_selection": "all_multi_pad_nets" if nets is None else "explicit",
            "all_routed": True,
            "history": [],
        }

    monkeypatch.setattr(routing_tools, "assign_subnets", fake_assign)
    result = asyncio.run(
        tools["pcb_route_drc_loop"](
            pcb_path=board,
            nets=["VCC"],
            options=_options(),
            max_rework_rounds=0,
            max_seconds=120.0,
        )
    )
    _assert_result_contract(result)
    assert result["halted_reason"] == "max_rounds"
    assert result["halted_detail"] == "round_budget"
    assert result["drc_clean"] is False
    assert result["rounds"] == []
    assert result["remaining_violations"], "real DRC should report copper violations"
    remaining_types = {entry["type"] for entry in result["remaining_violations"]}
    assert "track_dangling" in remaining_types
    assert "unconnected_items" in remaining_types
    assert not remaining_types & {
        "silk_over_copper",
        "lib_footprint_mismatch",
        "padstack",
    }
    vcc_violations = [
        entry for entry in result["remaining_violations"] if "VCC" in entry.get("nets", [])
    ]
    assert vcc_violations, "real DRC track_dangling should carry the VCC net"
    assert Path(board).read_bytes() == before
