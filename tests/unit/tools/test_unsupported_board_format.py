"""KiCad 10-only board policy: fail early, never return vacuous results.

Covers issue #550:
- pre-KiCad-10 fixtures (KiCad 7/8, and KiCad 10 headers carrying legacy
  numbered-net / ``(tstamp ...)`` zone dialects) are rejected with a
  structured ``unsupported_board_format`` error by routing and shared query
  tools, without writing the board, ``.bak`` or checkpoints;
- zero net coverage never looks like a routed board;
- zone listing omits zones without stable ids; deletion rejects empty,
  ambiguous and unknown ids without touching the board;
- a zero-subnet route plan executes without creating a checkpoint.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import shutil

import pytest
import sexpdata

import kcaa.tools.pcb_routing_tools as routing_module
from kcaa.tools.pcb_zone_tools import _parse_zone

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
KICAD10_BOARD = FIXTURE_DIR / "minimal_kicad10.kicad_pcb"
FOOTPRINT_TSTAMP_BOARD = FIXTURE_DIR / "kicad10_footprint_local_tstamp.kicad_pcb"
UNSUPPORTED_DIR = FIXTURE_DIR / "unsupported_format"
KICAD7_BOARD = UNSUPPORTED_DIR / "kicad7_numbered_nets.kicad_pcb"
KICAD8_BOARD = UNSUPPORTED_DIR / "kicad8_numbered_nets.kicad_pcb"
MASQUERADE_NUMBERED = UNSUPPORTED_DIR / "kicad10_masquerade_numbered_nets.kicad_pcb"
MASQUERADE_ZONE_NUMBERED = UNSUPPORTED_DIR / "kicad10_masquerade_zone_numbered_net.kicad_pcb"
MASQUERADE_TSTAMP = UNSUPPORTED_DIR / "kicad10_masquerade_zone_tstamp.kicad_pcb"
MASQUERADE_OBJECT_TSTAMP = UNSUPPORTED_DIR / "kicad10_masquerade_object_tstamp.kicad_pcb"

UTC = "1e08b401-2611-467f-9f96-aea85e324fd5"
SECOND_UUID = "c4f6bbf4-adaf-420b-8018-83250cf554c0"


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


def _options() -> dict:
    return {"track_width_mm": 0.25, "clearance_mm": 0.2, "max_iterations": 1}


@pytest.fixture(scope="module")
def routing_tools() -> dict:
    from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools

    mock = _MockMCP()
    register_pcb_routing_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def query_tools() -> dict:
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def zone_tools() -> dict:
    from kcaa.tools.pcb_zone_tools import register_pcb_zone_tools

    mock = _MockMCP()
    register_pcb_zone_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def review_tools() -> dict:
    from kcaa.tools.review_tools import register_review_tools

    mock = _MockMCP()
    register_review_tools(mock)
    return mock.tools


@pytest.fixture(autouse=True)
def _isolate_checkpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("KCAA_PCB_CHECKPOINT_DIR", str(tmp_path / "route-checkpoints"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot(path: Path) -> tuple[bytes, int, dict]:
    return (
        path.read_bytes(),
        path.stat().st_mtime_ns,
        {p.name: p.read_bytes() for p in path.parent.iterdir() if p.is_file()},
    )


def _assert_untouched(path: Path, snapshot: tuple[bytes, int, dict]) -> None:
    before_bytes, before_mtime, before_files = snapshot
    assert path.read_bytes() == before_bytes
    assert path.stat().st_mtime_ns == before_mtime
    assert {p.name: p.read_bytes() for p in path.parent.iterdir() if p.is_file()} == before_files
    assert not (path.parent / f"{path.name}.bak").exists()


def _copy_board(tmp_path: Path, source: Path, name: str | None = None) -> Path:
    dest = tmp_path / (name or source.name)
    shutil.copy2(source, dest)
    return dest


def _commented_board(tmp_path: Path, source: Path, comment_style: str) -> Path:
    text = source.read_text(encoding="utf-8")
    if comment_style == "prepend":
        commented = (
            '; leading comment with (paren) and "quote" and \\\n;; second comment line\n' + text
        )
    else:
        commented = text.replace(
            "(kicad_pcb",
            '(kicad_pcb ; inline comment (paren) "quote\n',
            1,
        )
    dest = tmp_path / f"{comment_style}_{source.name}"
    dest.write_text(commented, encoding="utf-8")
    return dest


def _zone_text(
    *,
    uuid: str | None = UTC,
    net: str = "GND",
    with_uuid_node: bool = True,
) -> str:
    lines = [
        "\t(zone",
        f'\t\t(net "{net}")',
        '\t\t(layer "F.Cu")',
    ]
    if with_uuid_node:
        lines.append(f'\t\t(uuid "{uuid if uuid is not None else ""}")')
    lines.extend(
        [
            "\t\t(hatch edge 0.5)",
            "\t\t(connect_pads yes (clearance 0.2))",
            "\t\t(min_thickness 0.25)",
            "\t\t(fill no)",
            "\t\t(polygon",
            "\t\t\t(pts (xy 1 1) (xy 2 1) (xy 2 2) (xy 1 2))",
            "\t\t)",
            "\t)",
        ]
    )
    return "\n".join(lines) + "\n"


def _append_boards(source: Path, dest: Path, extra: str) -> Path:
    text = source.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    dest.write_text(text[:-1] + "\n" + extra + ")\n", encoding="utf-8")
    return dest


UNSUPPORTED_CASES = [
    pytest.param(
        KICAD7_BOARD,
        {
            "board_version": 20221018,
            "dialects": {"pre_kicad10_version", "numbered_net_refs"},
        },
        id="kicad7-numbered-nets",
    ),
    pytest.param(
        KICAD8_BOARD,
        {
            "board_version": 20231120,
            "dialects": {"pre_kicad10_version", "numbered_net_refs"},
        },
        id="kicad8-numbered-nets",
    ),
    pytest.param(
        MASQUERADE_NUMBERED,
        {
            "board_version": 20260206,
            "dialects": {"numbered_net_refs"},
        },
        id="masquerade-numbered-nets",
    ),
    pytest.param(
        MASQUERADE_ZONE_NUMBERED,
        {
            "board_version": 20260206,
            "dialects": {"numbered_net_refs"},
        },
        id="masquerade-zone-numbered-net",
    ),
    pytest.param(
        MASQUERADE_TSTAMP,
        {
            "board_version": 20260206,
            "dialects": {"zone_tstamp_id"},
        },
        id="masquerade-zone-tstamp",
    ),
    pytest.param(
        MASQUERADE_OBJECT_TSTAMP,
        {
            "board_version": 20260206,
            "dialects": {"tstamp_id"},
        },
        id="masquerade-object-tstamp",
    ),
]


def _assert_unsupported(result: dict, *, version: int | None = None, dialect: str) -> None:
    assert result.get("success") is False, result
    assert result.get("reason") == "unsupported_board_format", result
    assert result.get("error"), result
    assert result.get("format_dialect"), result
    if version is not None:
        assert result.get("board_version") == version
    assert any(dialect in item for item in result.get("detected_dialects", [])), result
    assert result.get("all_routed") is not True
    assert result.get("fully_routed") is not True


# ---------------------------------------------------------------------------
# Every affected tool rejects unsupported fixtures safely
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source,expected", UNSUPPORTED_CASES)
def test_query_and_zone_tools_reject_unsupported_boards(
    source, expected, query_tools, zone_tools, tmp_path
):
    board = _copy_board(tmp_path, source)
    snapshot = _snapshot(board)
    primary_dialect = sorted(expected["dialects"])[0]

    list_nets = _run(query_tools["list_nets"](pcb_path=str(board), ctx=None))
    _assert_unsupported(list_nets, version=expected["board_version"], dialect=primary_dialect)
    assert list_nets.get("nets") == []

    ratsnest = _run(query_tools["get_ratsnest"](pcb_path=str(board), ctx=None))
    _assert_unsupported(ratsnest, version=expected["board_version"], dialect=primary_dialect)
    assert ratsnest.get("unconnected") == []
    assert ratsnest.get("unconnected_count") != 0

    zones = _run(zone_tools["list_zones"](pcb_path=str(board), ctx=None))
    _assert_unsupported(zones, version=expected["board_version"], dialect=primary_dialect)
    assert zones.get("zones") == []

    deleted = _run(zone_tools["delete_zone"](pcb_path=str(board), zone_uuid=UTC, ctx=None))
    _assert_unsupported(deleted, version=expected["board_version"], dialect=primary_dialect)
    assert deleted.get("deleted") is False

    added = _run(
        zone_tools["add_zone"](
            pcb_path=str(board),
            layer="F.Cu",
            polygon_pts=[{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1}],
            net_name="GND",
            ctx=None,
        )
    )
    _assert_unsupported(added, version=expected["board_version"], dialect=primary_dialect)

    _assert_untouched(board, snapshot)


@pytest.mark.parametrize("source,expected", UNSUPPORTED_CASES)
def test_routing_tools_reject_unsupported_boards(source, expected, routing_tools, tmp_path):
    board = _copy_board(tmp_path, source)
    snapshot = _snapshot(board)
    primary_dialect = sorted(expected["dialects"])[0]

    for nets in (None, ["GND"]):
        planned = _run(routing_tools["pcb_route_plan"](str(board), nets=nets, options=_options()))
        _assert_unsupported(planned, version=expected["board_version"], dialect=primary_dialect)
        assert "plan_id" not in planned

    # Preflight/execute/replan have no reusable plan for an unsupported board;
    # the board format check runs before plan lookup and returns the same
    # structured error for a valid-looking selector/plan id.
    fake_plan = "0123456789abcdef0123456789abcdef"
    preflight = _run(
        routing_tools["pcb_route_preflight"](plan_id=fake_plan, pcb_path=str(board), ctx=None)
    )
    _assert_unsupported(preflight, version=expected["board_version"], dialect=primary_dialect)
    assert preflight.get("results") == []

    executed = _run(
        routing_tools["pcb_route_execute"](plan_id=fake_plan, pcb_path=str(board), ctx=None)
    )
    _assert_unsupported(executed, version=expected["board_version"], dialect=primary_dialect)
    assert executed.get("written") is False
    assert executed.get("checkpoint_id") is None

    replanned = _run(
        routing_tools["pcb_route_replan"](plan_id=fake_plan, pcb_path=str(board), ctx=None)
    )
    _assert_unsupported(replanned, version=expected["board_version"], dialect=primary_dialect)
    assert replanned.get("written") is False

    _assert_untouched(board, snapshot)
    assert not list((tmp_path / "route-checkpoints").rglob("*.json"))


@pytest.mark.parametrize("comment_style", ["prepend", "inline"])
@pytest.mark.parametrize("source,expected", UNSUPPORTED_CASES)
def test_commented_unsupported_boards_rejected_everywhere(
    source,
    expected,
    comment_style,
    routing_tools,
    query_tools,
    zone_tools,
    review_tools,
    monkeypatch,
    tmp_path,
):
    import kcaa.tools.review_tools as review_module

    board = _commented_board(tmp_path, source, comment_style)
    snapshot = _snapshot(board)
    primary_dialect = sorted(expected["dialects"])[0]
    version = expected["board_version"]

    list_nets = _run(query_tools["list_nets"](pcb_path=str(board), ctx=None))
    _assert_unsupported(list_nets, version=version, dialect=primary_dialect)
    assert list_nets.get("nets") == []

    ratsnest = _run(query_tools["get_ratsnest"](pcb_path=str(board), ctx=None))
    _assert_unsupported(ratsnest, version=version, dialect=primary_dialect)
    assert ratsnest.get("unconnected") == []

    zones = _run(zone_tools["list_zones"](pcb_path=str(board), ctx=None))
    _assert_unsupported(zones, version=version, dialect=primary_dialect)
    assert zones.get("zones") == []

    deleted = _run(zone_tools["delete_zone"](pcb_path=str(board), zone_uuid=UTC, ctx=None))
    _assert_unsupported(deleted, version=version, dialect=primary_dialect)
    assert deleted.get("deleted") is False

    for zone_type in ("copper_pour", "keepout"):
        added = _run(
            zone_tools["add_zone"](
                pcb_path=str(board),
                layer="F.Cu",
                polygon_pts=[{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1}],
                ctx=None,
                zone_type=zone_type,
                net_name="GND" if zone_type == "copper_pour" else None,
            )
        )
        _assert_unsupported(added, version=version, dialect=primary_dialect)

    for nets in (None, ["GND"]):
        planned = _run(routing_tools["pcb_route_plan"](str(board), nets=nets, options=_options()))
        _assert_unsupported(planned, version=version, dialect=primary_dialect)
        assert "plan_id" not in planned

    fake_plan = "0123456789abcdef0123456789abcdef"
    preflight = _run(
        routing_tools["pcb_route_preflight"](plan_id=fake_plan, pcb_path=str(board), ctx=None)
    )
    _assert_unsupported(preflight, version=version, dialect=primary_dialect)
    executed = _run(
        routing_tools["pcb_route_execute"](plan_id=fake_plan, pcb_path=str(board), ctx=None)
    )
    _assert_unsupported(executed, version=version, dialect=primary_dialect)
    assert executed.get("written") is False
    assert executed.get("checkpoint_id") is None
    replanned = _run(
        routing_tools["pcb_route_replan"](plan_id=fake_plan, pcb_path=str(board), ctx=None)
    )
    _assert_unsupported(replanned, version=version, dialect=primary_dialect)
    assert replanned.get("written") is False

    drc_calls: list[str] = []

    def fake_drc(pcb_path, **kwargs):
        drc_calls.append(pcb_path)
        return {
            "success": True,
            "violations": [],
            "violation_count": 0,
            "error_count": 0,
            "warning_count": 0,
            "exclusion_count": 0,
            "kicad_version": "10.0.8",
        }

    monkeypatch.setattr(review_module, "run_drc_headless", fake_drc)

    for tool_name in ("pcb_review_routing", "pcb_review_placement"):
        result = _run(review_tools[tool_name](pcb_path=str(board)))
        _assert_unsupported(result, version=version, dialect=primary_dialect)
        assert result.get("clean") is not True
        assert result.get("summary", {}).get("clean") is not True

    assert drc_calls == []
    _assert_untouched(board, snapshot)
    assert not list((tmp_path / "route-checkpoints").rglob("*.json"))


@pytest.mark.parametrize("source,expected", UNSUPPORTED_CASES)
@pytest.mark.parametrize("drc_success", [True, False], ids=["drc-success", "drc-failure"])
def test_review_tools_reject_unsupported_boards(
    source, expected, drc_success, review_tools, monkeypatch, tmp_path
):
    import kcaa.tools.review_tools as review_module

    board = _copy_board(tmp_path, source)
    snapshot = _snapshot(board)
    primary_dialect = sorted(expected["dialects"])[0]
    drc_calls: list[str] = []

    def fake_drc(pcb_path, **kwargs):
        drc_calls.append(pcb_path)
        if drc_success:
            return {
                "success": True,
                "violations": [],
                "violation_count": 0,
                "error_count": 0,
                "warning_count": 0,
                "exclusion_count": 0,
                "kicad_version": "10.0.8",
            }
        return {"success": False, "error": "DRC engine unavailable"}

    monkeypatch.setattr(review_module, "run_drc_headless", fake_drc)

    for tool_name in ("pcb_review_routing", "pcb_review_placement"):
        result = _run(review_tools[tool_name](pcb_path=str(board)))
        _assert_unsupported(result, version=expected["board_version"], dialect=primary_dialect)
        assert result.get("clean") is not True
        assert result.get("summary", {}).get("clean") is not True

    assert drc_calls == []
    _assert_untouched(board, snapshot)


@pytest.mark.parametrize("drc_success", [True, False], ids=["drc-success", "drc-failure"])
def test_review_routing_ratsnest_error_never_clean(drc_success, review_tools, monkeypatch):
    import kcaa.tools.review_tools as review_module

    def fake_drc(pcb_path, **kwargs):
        if drc_success:
            return {
                "success": True,
                "violations": [],
                "violation_count": 0,
                "error_count": 0,
                "warning_count": 0,
                "exclusion_count": 0,
                "kicad_version": "10.0.8",
            }
        return {"success": False, "error": "DRC engine unavailable"}

    def fake_ratsnest(pcb_path):
        return {
            "success": False,
            "reason": "unsupported_board_format",
            "error": "coverage error",
            "unconnected": [],
            "unconnected_count": 0,
            "fully_routed": True,
        }

    monkeypatch.setattr(review_module, "run_drc_headless", fake_drc)
    monkeypatch.setattr(review_module, "compute_ratsnest", fake_ratsnest)

    result = _run(review_tools["pcb_review_routing"](pcb_path=str(KICAD10_BOARD)))

    assert result["success"] is False
    assert result["reason"] == "unsupported_board_format"
    assert result["error"] == "coverage error"
    assert result.get("clean") is not True
    block = review_module._build_connectivity_block(
        {"success": False, "error": "coverage error", "unconnected": []}, [], None
    )
    assert block["available"] is False
    assert block["fully_routed"] is None
    assert block["unconnected_count"] is None
    assert block["error"] == "coverage error"


def _coverage_zero_board(tmp_path: Path) -> Path:
    board = tmp_path / "coverage_zero.kicad_pcb"
    board.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n'
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(2 "B.Cu" signal)\n'
        '\t\t(25 "Edge.Cuts" user)\n'
        "\t)\n"
        '\t(footprint "Test:R1"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 10 10)\n"
        '\t\t(property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net))\n'
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )
    return board


def test_route_plan_and_batch_guard_coverage_before_assignment(
    routing_tools, query_tools, tmp_path
):
    board = _coverage_zero_board(tmp_path)
    snapshot = _snapshot(board)

    list_nets = _run(query_tools["list_nets"](pcb_path=str(board), ctx=None))
    _assert_unsupported(list_nets, dialect="unrecognized_net_references")
    ratsnest = _run(query_tools["get_ratsnest"](pcb_path=str(board), ctx=None))
    _assert_unsupported(ratsnest, dialect="unrecognized_net_references")

    for nets in (["GND"], None):
        planned = _run(routing_tools["pcb_route_plan"](str(board), nets=nets, options=_options()))
        _assert_unsupported(planned, dialect="unrecognized_net_references")
        assert planned.get("format_dialect") == "unrecognized_net_references"
        assert "unknown net" not in str(planned.get("error", ""))
        assert "plan_id" not in planned

    for dry_run in (True, False):
        status = _run(
            routing_module.run_pcb_route_batch(
                str(board),
                nets=["GND"],
                dry_run=dry_run,
                options=_options(),
            )
        )
        assert status["state"] == "failed", status
        assert status["reason"] == "unsupported_board_format"
        assert status["format_dialect"] == "unrecognized_net_references"
        assert status["error"]
        assert status["subnets_total"] == 0
        assert status["per_subnet"] == []
        assert "result" not in status

    _assert_untouched(board, snapshot)
    assert not list((tmp_path / "route-checkpoints").rglob("*.json"))


def test_route_plan_text_scan_runs_once(routing_tools, monkeypatch):
    from kcaa.utils import board_format

    calls: list[int] = []
    real = board_format.detect_board_format_text

    def spy(text):
        calls.append(len(text))
        return real(text)

    monkeypatch.setattr(board_format, "detect_board_format_text", spy)

    valid = _run(
        routing_tools["pcb_route_plan"](str(KICAD10_BOARD), nets=["GND"], options=_options())
    )
    assert valid.get("success") is True, valid
    assert len(calls) == 1

    calls.clear()
    rejected = _run(
        routing_tools["pcb_route_plan"](str(KICAD7_BOARD), nets=["GND"], options=_options())
    )
    _assert_unsupported(rejected, version=20221018, dialect="pre_kicad10_version")
    assert len(calls) == 1


def test_plan_tools_reject_unsupported_board_after_board_replacement(routing_tools, tmp_path):
    board = _copy_board(tmp_path, KICAD10_BOARD)
    plan = _run(routing_tools["pcb_route_plan"](str(board), options=_options()))
    assert plan.get("success") is True, plan
    shutil.copy2(KICAD7_BOARD, board)
    snapshot = _snapshot(board)

    for name in ("pcb_route_preflight", "pcb_route_execute", "pcb_route_replan"):
        result = _run(routing_tools[name](plan_id=plan["plan_id"], pcb_path=str(board), ctx=None))
        _assert_unsupported(result, version=20221018, dialect="pre_kicad10_version")
        assert result.get("written") is False
        assert result.get("checkpoint_id", None) is None

    _assert_untouched(board, snapshot)
    assert not list((tmp_path / "route-checkpoints").rglob("*.json"))


# ---------------------------------------------------------------------------
# Valid KiCad 10 fixture stays green
# ---------------------------------------------------------------------------


def test_valid_kicad10_fixture_query_and_zone_tools(query_tools, zone_tools):
    nets = _run(query_tools["list_nets"](pcb_path=str(KICAD10_BOARD), ctx=None))
    assert nets.get("success") is not False
    assert {net["name"] for net in nets["nets"]} == {"GND", "VCC"}
    assert nets["count"] == 2

    ratsnest = _run(query_tools["get_ratsnest"](pcb_path=str(KICAD10_BOARD), ctx=None))
    assert ratsnest.get("success") is not False
    assert ratsnest["fully_routed"] is False
    assert ratsnest["unconnected_count"] > 0

    zones = _run(zone_tools["list_zones"](pcb_path=str(KICAD10_BOARD), ctx=None))
    assert zones.get("success") is not False
    assert zones["count"] == 1
    assert zones["zones"][0]["uuid"] == UTC


def test_valid_kicad10_fixture_routing_plan_and_preflight(routing_tools):
    planned = _run(
        routing_tools["pcb_route_plan"](str(KICAD10_BOARD), nets=["GND"], options=_options())
    )
    assert planned.get("success") is True, planned
    assert planned["summary"]["assigned"] >= 1

    preflight = _run(
        routing_tools["pcb_route_preflight"](
            plan_id=planned["plan_id"], pcb_path=str(KICAD10_BOARD), ctx=None
        )
    )
    assert preflight.get("success") is True, preflight
    assert preflight.get("dry_run") is True


def test_footprint_local_tstamp_board_accepted_by_routing_and_query(
    routing_tools, query_tools, tmp_path
):
    board = _copy_board(tmp_path, FOOTPRINT_TSTAMP_BOARD)
    snapshot = _snapshot(board)

    ratsnest = _run(query_tools["get_ratsnest"](pcb_path=str(board), ctx=None))
    assert ratsnest.get("success") is not False, ratsnest
    assert ratsnest.get("reason") != "unsupported_board_format", ratsnest
    assert ratsnest["fully_routed"] is False
    # The routed GND segment leaves only the VCC pads unconnected.
    assert {item["net"] for item in ratsnest["unconnected"]} == {"VCC"}

    planned = _run(routing_tools["pcb_route_plan"](str(board), nets=["VCC"], options=_options()))
    assert planned.get("success") is True, planned
    assert planned.get("reason") != "unsupported_board_format", planned
    assert planned["summary"]["assigned"] >= 1

    default_plan = _run(routing_tools["pcb_route_plan"](str(board), options=_options()))
    assert default_plan.get("success") is True, default_plan
    assert default_plan.get("reason") != "unsupported_board_format", default_plan

    _assert_untouched(board, snapshot)
    assert not list((tmp_path / "route-checkpoints").rglob("*.json"))


def test_footprint_local_tstamp_board_accepted_by_review_tools(review_tools, monkeypatch, tmp_path):
    import kcaa.tools.review_tools as review_module

    board = _copy_board(tmp_path, FOOTPRINT_TSTAMP_BOARD)
    snapshot = _snapshot(board)
    drc_calls: list[str] = []

    def fake_drc(pcb_path, **kwargs):
        drc_calls.append(pcb_path)
        return {
            "success": True,
            "violations": [],
            "violation_count": 0,
            "error_count": 0,
            "warning_count": 0,
            "exclusion_count": 0,
            "kicad_version": "10.0.8",
        }

    monkeypatch.setattr(review_module, "run_drc_headless", fake_drc)

    placement = _run(review_tools["pcb_review_placement"](pcb_path=str(board)))
    assert placement.get("success") is True, placement
    assert placement.get("reason") != "unsupported_board_format", placement
    assert "legality" in placement

    routing = _run(review_tools["pcb_review_routing"](pcb_path=str(board)))
    assert routing.get("success") is True, routing
    assert routing.get("reason") != "unsupported_board_format", routing
    assert routing.get("drc", {}).get("success") is True, routing
    assert drc_calls == [str(board)]
    _assert_untouched(board, snapshot)


# ---------------------------------------------------------------------------
# Zone ids: listing filters invalid ids; deletion never matches an empty id
# ---------------------------------------------------------------------------


def test_list_zones_omits_zones_without_valid_stable_ids(zone_tools, tmp_path):
    board = _append_boards(
        KICAD10_BOARD,
        tmp_path / "mixed_zones.kicad_pcb",
        _zone_text(uuid=None, with_uuid_node=False)
        + _zone_text(uuid="")
        + _zone_text(uuid="   ")
        + _zone_text(uuid=SECOND_UUID),
    )
    result = _run(zone_tools["list_zones"](pcb_path=str(board), ctx=None))
    assert result.get("success") is not False
    uuids = [zone["uuid"] for zone in result["zones"]]
    assert uuids == [UTC, SECOND_UUID]
    assert result["count"] == 2
    assert all(uuid for uuid in uuids)


@pytest.mark.parametrize("bad_id", ["", "   ", "\t", None])
def test_delete_zone_rejects_empty_or_missing_id(zone_tools, tmp_path, bad_id):
    board = _copy_board(tmp_path, KICAD10_BOARD)
    snapshot = _snapshot(board)

    result = _run(zone_tools["delete_zone"](pcb_path=str(board), zone_uuid=bad_id, ctx=None))

    assert result["success"] is False
    assert result["deleted"] is False
    assert result["reason"] == "invalid_argument"
    assert result["error"]
    _assert_untouched(board, snapshot)


def test_delete_zone_rejects_ambiguous_duplicate_id(zone_tools, tmp_path):
    board = _append_boards(
        KICAD10_BOARD,
        tmp_path / "duplicate_zone.kicad_pcb",
        _zone_text(uuid=UTC),
    )
    snapshot = _snapshot(board)

    result = _run(zone_tools["delete_zone"](pcb_path=str(board), zone_uuid=UTC, ctx=None))

    assert result["success"] is False
    assert result["deleted"] is False
    assert "ambiguous" in result["reason"]
    assert result["matching_zone_count"] == 2
    _assert_untouched(board, snapshot)
    zones = _run(zone_tools["list_zones"](pcb_path=str(board), ctx=None))
    assert [zone["uuid"] for zone in zones["zones"]].count(UTC) == 2


def test_delete_zone_not_found_is_structured_and_non_mutating(zone_tools, tmp_path):
    board = _copy_board(tmp_path, KICAD10_BOARD)
    snapshot = _snapshot(board)

    result = _run(
        zone_tools["delete_zone"](
            pcb_path=str(board),
            zone_uuid="00000000-0000-0000-0000-000000000000",
            ctx=None,
        )
    )

    assert result["success"] is False
    assert result["deleted"] is False
    assert result["reason"] == "not_found"
    _assert_untouched(board, snapshot)


def test_delete_zone_deletes_exact_single_match(zone_tools, tmp_path):
    board = _append_boards(
        KICAD10_BOARD,
        tmp_path / "two_valid_zones.kicad_pcb",
        _zone_text(uuid=SECOND_UUID),
    )
    result = _run(zone_tools["delete_zone"](pcb_path=str(board), zone_uuid=UTC, ctx=None))

    assert result["deleted"] is True
    assert result["zone_uuid"] == UTC
    assert Path(result["backup_path"]).exists()
    assert (tmp_path / "two_valid_zones.kicad_pcb.bak").exists()
    after = _run(zone_tools["list_zones"](pcb_path=str(board), ctx=None))
    assert [zone["uuid"] for zone in after["zones"]] == [SECOND_UUID]


def test_parse_zone_ignores_empty_and_non_string_uuids():
    zone = [sexpdata.Symbol("zone"), [sexpdata.Symbol("uuid"), ""]]
    assert _parse_zone(zone)["uuid"] == ""
    numeric = [sexpdata.Symbol("zone"), [sexpdata.Symbol("uuid"), 5]]
    assert _parse_zone(numeric)["uuid"] == ""
    valid = [sexpdata.Symbol("zone"), [sexpdata.Symbol("uuid"), f"  {UTC}  "]]
    assert _parse_zone(valid)["uuid"] == UTC


# ---------------------------------------------------------------------------
# Zero-subnet plan executes without a checkpoint or board write
# ---------------------------------------------------------------------------


def test_zero_subnet_execute_creates_no_checkpoint(routing_tools, tmp_path):
    single_pad = (
        '\t(footprint "Test:TP"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 20 20)\n"
        '\t\t(property "Reference" "TP1"\n'
        "\t\t\t(at 0 0 0)\n"
        '\t\t\t(layer "F.SilkS")\n'
        "\t\t)\n"
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0 0)\n"
        "\t\t\t(size 0.5 0.5)\n"
        '\t\t\t(layers "F.Cu")\n'
        '\t\t\t(net "SINGLE")\n'
        "\t\t)\n"
        "\t)\n"
    )
    board = _append_boards(KICAD10_BOARD, tmp_path / "zero_subnet.kicad_pcb", single_pad)
    snapshot = _snapshot(board)

    plan = _run(routing_tools["pcb_route_plan"](str(board), nets=["SINGLE"], options=_options()))
    assert plan.get("success") is True, plan
    assert plan["subnets"] == []
    assert plan["unrouted"] == []
    assert plan["summary"]["assigned"] == 0
    assert plan["summary"]["unassigned"] == 0

    result = _run(
        routing_tools["pcb_route_execute"](plan_id=plan["plan_id"], pcb_path=str(board), ctx=None)
    )

    assert result.get("success") is True, result
    assert result["written"] is False
    assert result["written_ids"] == []
    assert result["results"] == []
    assert result["checkpoint_id"] is None
    assert result["checkpoint_sha256"] is None
    assert result["board_sha256_before"] == _sha256(board)
    assert result["board_sha256_after"] == _sha256(board)
    assert "no checkpoint" in result["restore_guidance"].lower()
    assert not (tmp_path / "route-checkpoints").exists() or not list(
        (tmp_path / "route-checkpoints").rglob("*.json")
    )
    _assert_untouched(board, snapshot)
