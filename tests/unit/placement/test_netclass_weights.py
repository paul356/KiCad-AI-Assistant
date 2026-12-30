"""Tests for netclass-weighted HPWL (issue #434).

The canonical fixture is two 5-pad footprints 20 mm apart in X and 10 mm apart
in Y.  Every net therefore has a bounding-box half-perimeter of exactly

    (30 - 10) + (20 - 10) = 30 mm

and the unweighted total is ``5 * 30 = 150`` mm.  With ``PWR_3V3`` and ``GND``
in power classes and ``USB_D_P``/``USB_D_N`` in a differential class, the
expected weighted total is

    SIG_A(default 1)      30
    PWR_3V3(power 2)      60
    GND(power 2)          60
    USB_D_P(diff 2)       60
    USB_D_N(diff 2)       60
    total                270

All expectations below are these hand-computed literals; no test computes an
expected value with the code under test.
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import pytest
import sexpdata

from kcaa.placement.analytic import (
    _build_cells,
    _Problem,
    apply_positions,
    solve_analytic_placement,
)
from kcaa.placement.objective import (
    DEFAULT_NETCLASS_WEIGHTS,
    ObjectiveBaseline,
    ObjectiveWeights,
    PlacementObjective,
    classify_netclass,
    hpwl_mm,
    hpwl_weighted_mm,
    net_weights_for_board,
    netclass_report_for_board,
    netclass_weight_report,
    resolve_net_hpwl_weights,
)
from kcaa.tools.pcb_placement_helpers import (
    _get_board_bounds_or_fallback,
    board_net_names,
    per_net_hpwl,
)
from kcaa.utils.pcb_sexp_utils import load_pcb

_FIXTURE_DIR = Path(__file__).resolve().parent.parent / "tools" / "fixtures"
BOARD_FIXTURE = _FIXTURE_DIR / "test_group_placement.kicad_pcb"

#: Relative pad layout of each canonical footprint.
CANONICAL_PADS: tuple[tuple[str, float, float], ...] = (
    ("SIG_A", 0.0, 0.0),
    ("PWR_3V3", 2.0, 0.0),
    ("USB_D_P", 0.0, 2.0),
    ("USB_D_N", 1.0, 2.0),
    ("GND", 2.0, 2.0),
)

_BOARD_HEAD = """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (layers
        (0 "F.Cu" signal)
        (2 "B.Cu" signal)
    )
"""

_BOARD_TAIL = ")\n"


def _footprint(
    reference: str,
    x: float,
    y: float,
    pads: tuple[tuple[str, float, float], ...],
    extra: tuple[tuple[str, float, float], ...] = (),
) -> str:
    pad_lines = "\n".join(
        f"""        (pad "{index}" smd rect
            (at {px} {py})
            (size 0.5 0.5)
            (layers "F.Cu" "F.Mask")
            (net "{net}")
        )"""
        for index, (net, px, py) in enumerate((*pads, *extra), start=1)
    )
    return f"""    (footprint "Test:{reference}"
        (layer "F.Cu")
        (at {x} {y})
        (property "Reference" "{reference}" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect
            (start -2 -2)
            (end 2 2)
            (stroke (width 0.05) (type solid))
            (fill none)
            (layer "F.CrtYd")
        )
{pad_lines}
    )
"""


def _board_text(
    pads1: tuple[tuple[str, float, float], ...] = CANONICAL_PADS,
    pads2: tuple[tuple[str, float, float], ...] = CANONICAL_PADS,
    extra1: tuple[tuple[str, float, float], ...] = (),
    extra2: tuple[tuple[str, float, float], ...] = (),
) -> str:
    return (
        _BOARD_HEAD
        + _footprint("U1", 10.0, 10.0, pads1, extra1)
        + _footprint("U2", 30.0, 20.0, pads2, extra2)
        + _BOARD_TAIL
    )


def _project(
    classes: list[dict[str, Any]] | None = None,
    nets: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {"net_settings": {"classes": classes or [], "nets": nets or []}}


def _canonical_project(extra_class_fields: dict[str, Any] | None = None) -> dict[str, Any]:
    """Power/GND/differential classes for the canonical fixture."""
    return _project(
        classes=[
            {"name": "Power", **(extra_class_fields or {})},
            {"name": "GND"},
            {"name": "USB_DIFF"},
        ],
        nets=[
            {"name": "PWR_3V3", "netclass": "Power"},
            {"name": "GND", "netclass": "GND"},
            {"name": "USB_D_P", "netclass": "USB_DIFF"},
            {"name": "USB_D_N", "netclass": "USB_DIFF"},
        ],
    )


def _write_case(
    directory: Path,
    *,
    board_text: str | None = None,
    project: dict[str, Any] | None = None,
    extra1: tuple[tuple[str, float, float], ...] = (),
    extra2: tuple[tuple[str, float, float], ...] = (),
) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    board = directory / "board.kicad_pcb"
    board.write_text(
        _board_text(extra1=extra1, extra2=extra2) if board_text is None else board_text,
        encoding="utf-8",
    )
    if project is not None:
        (directory / "board.kicad_pro").write_text(json.dumps(project, indent=2), encoding="utf-8")
    return str(board)


def _weights_for(path: str, weights: ObjectiveWeights | None = None) -> dict[str, float]:
    data = load_pcb(path)
    return net_weights_for_board(path, board_net_names(data), weights)


def _report_for(path: str, weights: ObjectiveWeights | None = None) -> dict[str, Any]:
    data = load_pcb(path)
    return netclass_report_for_board(path, board_net_names(data), weights)


def _parse(board: str) -> list:
    return sexpdata.loads(board)


def _assert_null_override_schema(weights_schema: dict) -> None:
    """Assert the weights schema admits null per value and as a whole.

    Order-independent: the union members are searched by shape, not indexed,
    so a pydantic/FastMCP change that emits ``null`` first cannot fail this
    spuriously.  A number-only ``additionalProperties`` still fails.
    """
    members = weights_schema.get("anyOf", [weights_schema])
    object_members = [
        member
        for member in members
        if isinstance(member, dict) and "additionalProperties" in member
    ]
    assert len(object_members) == 1, weights_schema
    additional = object_members[0]["additionalProperties"]
    assert isinstance(additional, dict), weights_schema
    assert {"type": "number"} in additional.get("anyOf", []), weights_schema
    assert {"type": "null"} in additional.get("anyOf", []), weights_schema
    assert {"type": "null"} in members, weights_schema


@pytest.fixture(scope="module")
def score_placement():
    """The score tool coroutine, captured without a running MCP server."""

    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    class _MockMCP:
        def __init__(self) -> None:
            self.tools: dict[str, Any] = {}

        def tool(self):
            def decorator(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorator

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools["score_placement"]


# ---------------------------------------------------------------------------
# T1 -- power vs default and the resulting J
# ---------------------------------------------------------------------------


def test_power_class_vs_all_default_weighted_hpwl_and_j(tmp_path: Path, score_placement) -> None:
    """Weighted HPWL is 270 vs 150; J is 1.8 vs 1.0 against an HPWL_0 of 150.

    The all-default copy uses the canonical `_P`/`_N` net names: without any
    netclass evidence the name-only pair does not change the category, so both
    nets stay on default weight.
    """
    weighted_path = _write_case(tmp_path / "weighted", project=_canonical_project())
    plain_path = _write_case(tmp_path / "plain")

    weighted_data = load_pcb(weighted_path)
    weighted_weights = net_weights_for_board(weighted_path, board_net_names(weighted_data))
    assert hpwl_mm(weighted_data) == 150.0
    assert hpwl_weighted_mm(weighted_data, weighted_weights) == 270.0

    plain_data = load_pcb(plain_path)
    plain_weights = net_weights_for_board(plain_path, board_net_names(plain_data))
    assert hpwl_weighted_mm(plain_data, plain_weights) == 150.0

    term_weights = ObjectiveWeights(hpwl=1.0, density=0.0, decap=0.0)
    baseline = ObjectiveBaseline(hpwl_mm=150.0, peak_density=None, decap_proximity_mm=None)

    weighted_result = PlacementObjective(
        term_weights, baseline, net_weights=weighted_weights
    ).evaluate(weighted_data)
    plain_result = PlacementObjective(term_weights, baseline, net_weights=plain_weights).evaluate(
        plain_data
    )

    assert weighted_result.hpwl_term == 1.8
    assert weighted_result.j == 1.8
    assert plain_result.hpwl_term == 1.0
    assert plain_result.j == 1.0

    reported = asyncio.run(
        score_placement(
            weighted_path,
            baseline={"hpwl_mm": 150.0},
            weights={"hpwl": 1.0, "density": 0.0, "decap": 0.0},
        )
    )
    assert reported["hpwl_mm"] == 150.0
    assert reported["hpwl_weighted_mm"] == 270.0
    assert reported["objective"] == 1.8
    assert reported["objective_terms"]["hpwl"] == 1.8
    assert reported["objective_basis"]["netclass_hpwl"] == reported["netclass_hpwl"]
    assert reported["netclass_hpwl"]["net_weights"] == {
        "GND": 2.0,
        "PWR_3V3": 2.0,
        "SIG_A": 1.0,
        "USB_D_N": 2.0,
        "USB_D_P": 2.0,
    }

    reported_plain = asyncio.run(
        score_placement(
            plain_path,
            baseline={"hpwl_mm": 150.0},
            weights={"hpwl": 1.0, "density": 0.0, "decap": 0.0},
        )
    )
    assert reported_plain["hpwl_weighted_mm"] == 150.0
    assert reported_plain["objective"] == 1.0


def test_score_applies_netclass_override_with_project(tmp_path: Path, score_placement) -> None:
    """End-to-end: a project board plus `netclass_power=5.0` drives the report.

    PWR_3V3 and GND are power classes (30 mm each), SIG_A is default (30 mm)
    and the differential pair contributes 60 + 60: 30 + 150 + 60 + 60 + 150 =
    450 mm.  With the convention (2.0) the total would be 270, so this pins the
    tool's override plumbing (M11 guard), not just the pure function.
    """
    path = _write_case(tmp_path / "board", project=_canonical_project())

    reported = asyncio.run(score_placement(path, weights={"netclass_power": 5.0}))

    assert reported["hpwl_mm"] == 150.0
    assert reported["hpwl_weighted_mm"] == 450.0
    by_name = {entry["netclass"]: entry for entry in reported["netclass_hpwl"]["classes"]}
    assert by_name["Power"] == {
        "netclass": "Power",
        "category": "power",
        "weight": 5.0,
        "weight_source": "override",
        "nets": ["PWR_3V3"],
    }
    assert by_name["GND"]["weight"] == 5.0
    assert by_name["GND"]["weight_source"] == "override"
    assert by_name["USB_DIFF"]["weight"] == 2.0
    assert by_name["USB_DIFF"]["weight_source"] == "convention"
    assert reported["objective"] is None
    assert reported["objective_basis"]["netclass_hpwl"] == reported["netclass_hpwl"]


def test_score_placement_accepts_null_override_at_mcp_boundary(tmp_path: Path) -> None:
    """The real FastMCP boundary admits null netclass overrides.

    A direct coroutine call bypasses pydantic's inputSchema, which is how the
    original ``dict[str, float]`` annotation hid the bug.  This registers the
    production module on a real server and calls it with a null value.
    """
    from fastmcp import FastMCP
    from fastmcp.exceptions import ToolError
    from mcp.server.fastmcp import FastMCP as SdkFastMCP

    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    path = _write_case(tmp_path / "board", project=_canonical_project())

    async def scenario() -> dict[str, Any]:
        mcp = FastMCP("score-boundary")
        register_pcb_query_tools(mcp)
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        schema = tools["score_placement"].parameters
        _assert_null_override_schema(schema["properties"]["weights"])

        # The bundled SDK server is the other real FastMCP boundary.
        sdk = SdkFastMCP("score-boundary-sdk")
        register_pcb_query_tools(sdk)
        sdk_tools = {tool.name: tool for tool in await sdk.list_tools()}
        sdk_schema = sdk_tools["score_placement"].inputSchema
        _assert_null_override_schema(sdk_schema["properties"]["weights"])
        sdk_content, sdk_structured = await sdk.call_tool(
            "score_placement",
            {"pcb_path": path, "weights": {"netclass_power": None}},
        )
        assert sdk_content
        assert sdk_structured["hpwl_weighted_mm"] == 270.0

        result = await mcp.call_tool(
            "score_placement",
            {"pcb_path": path, "weights": {"netclass_power": None}},
        )
        assert result.structured_content is not None
        with pytest.raises(ToolError, match="must be a number"):
            await mcp.call_tool(
                "score_placement",
                {"pcb_path": path, "weights": {"hpwl": None}},
            )
        return result.structured_content

    scored = asyncio.run(scenario())

    assert scored["hpwl_mm"] == 150.0
    # null override -> convention 2.0 for power, so the weighted total is 270.
    assert scored["hpwl_weighted_mm"] == 270.0
    power = {entry["netclass"]: entry for entry in scored["netclass_hpwl"]["classes"]}["Power"]
    assert power["weight"] == 2.0
    assert power["weight_source"] == "convention"


# ---------------------------------------------------------------------------
# T2 -- differential pairs
# ---------------------------------------------------------------------------


def test_differential_pair_nets_share_weight_and_both_contribute(tmp_path: Path) -> None:
    """Both pair members weigh 2.0 and both 30 mm contributions are counted."""
    path = _write_case(tmp_path / "board", project=_canonical_project())
    data = load_pcb(path)
    weights = net_weights_for_board(path, board_net_names(data))

    assert weights["USB_D_P"] == weights["USB_D_N"] == 2.0
    assert hpwl_weighted_mm(data, weights) == 30 + 60 + 60 + 60 + 60

    report = netclass_report_for_board(path, board_net_names(data))
    assert report["pairs"] == [{"pair": "USB_D", "nets": ["USB_D_N", "USB_D_P"], "weight": 2.0}]


@pytest.mark.parametrize(
    ("p_weight", "n_weight", "expected"),
    [
        (7.0, 3.0, 3.0),
        (3.0, 7.0, 7.0),
    ],
)
def test_pair_equalization_uses_lexicographically_smaller_net(
    tmp_path: Path, p_weight: float, n_weight: float, expected: float
) -> None:
    """Two `_P`/`_N` classes: both nets take USB_D_N's explicit weight."""
    project = _project(
        classes=[
            {"name": "USB_P", "hpwl_weight": p_weight},
            {"name": "USB_N", "hpwl_weight": n_weight},
        ],
        nets=[
            {"name": "USB_D_P", "netclass": "USB_P"},
            {"name": "USB_D_N", "netclass": "USB_N"},
        ],
    )
    path = _write_case(tmp_path / "board", project=project)
    data = load_pcb(path)
    weights = net_weights_for_board(path, board_net_names(data))

    assert weights["USB_D_P"] == weights["USB_D_N"] == expected
    # PWR/GND are unassigned in this project and stay at 1.0:
    # 30 (SIG_A) + 30 (PWR_3V3) + 30 (GND) + expected * 30 * 2.
    assert hpwl_weighted_mm(data, weights) == 90 + expected * 60

    # `USB_P`/`USB_N` do not classify as differential by name, so the
    # differential category here is driven by netclass pair evidence.
    report = netclass_report_for_board(path, board_net_names(data))
    classes = {entry["netclass"]: entry for entry in report["classes"]}
    assert {name: entry["category"] for name, entry in classes.items()} == {
        "USB_N": "differential",
        "USB_P": "differential",
    }
    # `classes[*].weight` is the pre-equalization class weight (M8 guard).
    assert classes["USB_P"]["weight"] == p_weight
    assert classes["USB_N"]["weight"] == n_weight
    # `net_weights` is the post-equalization truth applied to both nets.
    assert report["net_weights"]["USB_D_P"] == expected
    assert report["net_weights"]["USB_D_N"] == expected


def test_single_diff_class_confirms_pair_without_name_suffix(tmp_path: Path) -> None:
    """One `DIFF` class holding two unsuffixed nets is a confirmed pair."""
    pads = (
        ("TXA", 0.0, 0.0),
        ("TXB", 2.0, 0.0),
        ("PWR_3V3", 0.0, 2.0),
        ("GND", 2.0, 2.0),
    )
    project = _project(
        classes=[{"name": "DIFFPAIR"}, {"name": "Power"}, {"name": "GND"}],
        nets=[
            {"name": "TXA", "netclass": "DIFFPAIR"},
            {"name": "TXB", "netclass": "DIFFPAIR"},
            {"name": "PWR_3V3", "netclass": "Power"},
            {"name": "GND", "netclass": "GND"},
        ],
    )
    path = _write_case(tmp_path / "board", board_text=_board_text(pads, pads), project=project)
    data = load_pcb(path)
    weights = net_weights_for_board(path, board_net_names(data))

    assert weights["TXA"] == weights["TXB"] == 2.0
    assert hpwl_weighted_mm(data, weights) == 60 + 60 + 60 + 60
    report = netclass_report_for_board(path, board_net_names(data))
    assert report["pairs"] == [{"pair": "TXA", "nets": ["TXA", "TXB"], "weight": 2.0}]


def test_dual_class_pair_marking_confirms_pair_without_name_suffix(tmp_path: Path) -> None:
    """`LINK_P`/`LINK_N` classes, one net each, confirm DP/DN as a pair."""
    pads = (
        ("DP", 0.0, 0.0),
        ("DN", 2.0, 0.0),
        ("PWR_3V3", 0.0, 2.0),
        ("GND", 2.0, 2.0),
    )
    project = _project(
        classes=[{"name": "LINK_P"}, {"name": "LINK_N"}, {"name": "Power"}, {"name": "GND"}],
        nets=[
            {"name": "DP", "netclass": "LINK_P"},
            {"name": "DN", "netclass": "LINK_N"},
            {"name": "PWR_3V3", "netclass": "Power"},
            {"name": "GND", "netclass": "GND"},
        ],
    )
    path = _write_case(tmp_path / "board", board_text=_board_text(pads, pads), project=project)
    data = load_pcb(path)
    weights = net_weights_for_board(path, board_net_names(data))

    assert weights["DP"] == weights["DN"] == 2.0
    report = netclass_report_for_board(path, board_net_names(data))
    # Net names carry no `_P`/`_N` suffix, so the base falls back to the
    # lexicographically smaller net name.
    assert report["pairs"] == [{"pair": "DN", "nets": ["DN", "DP"], "weight": 2.0}]


# ---------------------------------------------------------------------------
# T3 -- analytic solver shares the kernel and the weights
# ---------------------------------------------------------------------------

_ANALYTIC_BOARD = """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
    (gr_rect (start 0 0) (end 40 30)
        (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))
    (footprint "Test:U1"
        (layer "F.Cu")
        (at 10 10)
        (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -2 -2) (end 2 2)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5)
            (layers "F.Cu") (net "PWR_3V3"))
        (pad "2" smd rect (at 2 0) (size 0.5 0.5)
            (layers "F.Cu") (net "SIG"))
    )
    (footprint "Test:R1"
        (layer "F.Cu")
        (at 20 15)
        (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 1 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5)
            (layers "F.Cu") (net "PWR_3V3"))
        (pad "2" smd rect (at 2 0) (size 0.5 0.5)
            (layers "F.Cu") (net "PWR_3V3"))
    )
)
"""

_ANALYTIC_WEIGHTS = {"PWR_3V3": 5.0, "SIG": 1.0}


@pytest.fixture()
def analytic_data() -> list:
    return _parse(_ANALYTIC_BOARD)


def test_analytic_reports_exact_shared_weighted_hpwl(analytic_data: list) -> None:
    """Initial/final weighted HPWL come from the shared kernel, exactly."""
    baseline_data = copy.deepcopy(analytic_data)
    result = solve_analytic_placement(analytic_data, iterations=10, net_weights=_ANALYTIC_WEIGHTS)

    assert result.hpwl_weighted_initial == hpwl_weighted_mm(analytic_data, _ANALYTIC_WEIGHTS)
    placed = copy.deepcopy(analytic_data)
    apply_positions(placed, result.positions)
    assert result.hpwl_weighted == hpwl_weighted_mm(placed, _ANALYTIC_WEIGHTS)

    baseline = ObjectiveBaseline.from_board(analytic_data, _ANALYTIC_WEIGHTS)
    evaluated = PlacementObjective(
        ObjectiveWeights(hpwl=1.0, density=0.0, decap=0.0),
        baseline,
        net_weights=_ANALYTIC_WEIGHTS,
    ).evaluate(analytic_data)
    assert evaluated.hpwl_weighted_mm == result.hpwl_weighted_initial

    # The input tree was not mutated by the solve.
    assert analytic_data == baseline_data


def test_analytic_no_movable_result_carries_weighted_values(analytic_data: list) -> None:
    """The no-movable return path reports the shared weighted HPWL."""
    result = solve_analytic_placement(
        analytic_data,
        iterations=10,
        locked_refs=["R1"],
        net_weights=_ANALYTIC_WEIGHTS,
    )

    assert result.movable == frozenset()
    expected = hpwl_weighted_mm(analytic_data, _ANALYTIC_WEIGHTS)
    assert result.hpwl_weighted_initial == expected
    assert result.hpwl_weighted == expected


def test_analytic_empty_board_returns_zero_weighted_hpwl() -> None:
    """The empty-cells path returns 0.0 for both weighted fields."""
    empty = _parse(
        """(kicad_pcb
            (version 20260206)
            (generator "pcbnew")
            (generator_version "10.0")
            (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
        )"""
    )

    result = solve_analytic_placement(empty, net_weights=_ANALYTIC_WEIGHTS)

    assert result.positions == {}
    assert result.hpwl_weighted_initial == 0.0
    assert result.hpwl_weighted == 0.0


def test_analytic_wirelength_surrogate_is_weighted(analytic_data: list) -> None:
    """The smooth surrogate and its gradient carry the per-net weight."""
    unweighted = solve_analytic_placement(analytic_data, iterations=10)
    weighted = solve_analytic_placement(analytic_data, iterations=10, net_weights=_ANALYTIC_WEIGHTS)

    assert weighted.smooth_wirelength_initial == pytest.approx(
        5.0 * unweighted.smooth_wirelength_initial, rel=1e-12
    )
    assert weighted.smooth_wirelength_initial != unweighted.smooth_wirelength_initial

    problem_plain = _Problem(
        _build_cells(analytic_data),
        _get_board_bounds_or_fallback(analytic_data),
        [],
    )
    problem_weighted = _Problem(
        _build_cells(analytic_data),
        _get_board_bounds_or_fallback(analytic_data),
        [],
        _ANALYTIC_WEIGHTS,
    )
    pos = problem_plain.x0.copy()
    _, grad_plain = problem_plain.wirelength(pos)
    _, grad_weighted = problem_weighted.wirelength(pos)
    movable = [i for i, cell in enumerate(problem_weighted.cells) if cell.movable]
    index = movable[0]

    for axis in (0, 1):
        assert grad_weighted[index, axis] == pytest.approx(
            5.0 * grad_plain[index, axis], rel=1e-12, abs=1e-15
        )
        epsilon = 1e-6
        plus = pos.copy()
        minused = pos.copy()
        plus[index, axis] += epsilon
        minused[index, axis] -= epsilon
        value_plus, _ = problem_weighted.wirelength(plus)
        value_minus, _ = problem_weighted.wirelength(minused)
        finite_difference = (value_plus - value_minus) / (2.0 * epsilon)
        assert finite_difference == pytest.approx(grad_weighted[index, axis], rel=1e-3, abs=1e-9)


# ---------------------------------------------------------------------------
# T4 -- backward compatibility
# ---------------------------------------------------------------------------


def test_all_default_weighted_equals_unweighted_exactly(tmp_path: Path) -> None:
    """No project / empty settings / explicit Default all stay bit-identical.

    The canonical board carries `USB_D_P`/`USB_D_N`: the pair is confirmed by
    name, but with no netclass evidence it must not change either weight.
    """
    plain_board = _board_text()
    no_project = _write_case(tmp_path / "no_project", board_text=plain_board)
    empty_settings = _write_case(
        tmp_path / "empty", board_text=plain_board, project={"net_settings": {}}
    )
    explicit_default = _write_case(
        tmp_path / "default",
        board_text=plain_board,
        project=_project(
            classes=[{"name": "Default"}],
            nets=[
                {"name": "SIG_A", "netclass": "Default"},
                {"name": "PWR_3V3", "netclass": "Default"},
                {"name": "USB_D_P", "netclass": "Default"},
                {"name": "USB_D_N", "netclass": "Default"},
                {"name": "GND", "netclass": "Default"},
            ],
        ),
    )

    for path in (no_project, empty_settings, explicit_default):
        data = load_pcb(path)
        weights = net_weights_for_board(path, board_net_names(data))
        assert all(weight == 1.0 for weight in weights.values())
        assert hpwl_weighted_mm(data, weights) == hpwl_mm(data) == 150.0
        assert hpwl_weighted_mm(data) == hpwl_mm(data)
        assert ObjectiveBaseline.from_board(data).hpwl_mm == hpwl_mm(data)


def test_name_only_pair_without_project_stays_unweighted(tmp_path: Path) -> None:
    """A `_P`/`_N` pair with no netclass evidence must not change weights.

    This is the universal acceptance-4 guard: name-based pair confirmation
    alone is not netclass evidence, so every net stays on default weight and
    the weighted value equals the unweighted value bit-for-bit.  The report
    still lists the pair (equalization is a no-op at 1.0).
    """
    path = _write_case(tmp_path / "board")
    data = load_pcb(path)
    names = board_net_names(data)

    assert resolve_net_hpwl_weights(names, {}, {}) == dict.fromkeys(names, 1.0)
    weights = net_weights_for_board(path, names)
    assert weights == dict.fromkeys(names, 1.0)
    assert hpwl_weighted_mm(data, weights) == hpwl_mm(data) == 150.0

    report = netclass_report_for_board(path, names)
    assert report["classes"] == []
    assert report["unassigned"] == {
        "category": "default",
        "weight": 1.0,
        "weight_source": "convention",
        "nets": names,
    }
    assert report["net_weights"] == dict.fromkeys(names, 1.0)
    assert report["pairs"] == [{"pair": "USB_D", "nets": ["USB_D_N", "USB_D_P"], "weight": 1.0}]


def test_real_fixture_hpwl_value_is_unchanged() -> None:
    """The old inline HPWL pin survives: 82.61 on test_group_placement."""
    data = load_pcb(str(BOARD_FIXTURE))

    assert hpwl_weighted_mm(data) == hpwl_mm(data) == pytest.approx(82.61, abs=1e-9)


def test_per_net_kernel_matches_total_and_keeps_encounter_order(tmp_path: Path) -> None:
    """per_net_hpwl sums to the total and is ordered by first pad encounter."""
    path = _write_case(tmp_path / "board")
    data = load_pcb(path)

    per_net = per_net_hpwl(data)

    assert list(per_net) == ["SIG_A", "PWR_3V3", "USB_D_P", "USB_D_N", "GND"]
    assert set(per_net.values()) == {30.0}
    assert sum(per_net.values()) == hpwl_mm(data) == 150.0


# ---------------------------------------------------------------------------
# T5 -- objective weight overrides
# ---------------------------------------------------------------------------


def test_category_override_values_are_pinned(tmp_path: Path) -> None:
    """Each netclass_* override changes the weighted total by its expected amount."""
    path = _write_case(tmp_path / "board", project=_canonical_project())

    assert (
        hpwl_weighted_mm(load_pcb(path), _weights_for(path, ObjectiveWeights(netclass_power=5.0)))
        == 30 + 150 + 150 + 60 + 60
    )
    assert (
        hpwl_weighted_mm(
            load_pcb(path), _weights_for(path, ObjectiveWeights(netclass_differential=4.0))
        )
        == 30 + 60 + 60 + 120 + 120
    )
    assert (
        hpwl_weighted_mm(load_pcb(path), _weights_for(path, ObjectiveWeights(netclass_default=4.0)))
        == 120 + 60 + 60 + 60 + 60
    )


def test_high_speed_override_and_default_weight(tmp_path: Path) -> None:
    """An HS_CLK net weighs 3.0 by convention and 90 mm of contribution."""
    pads = (("SIG_A", 0.0, 0.0), ("SCK", 2.0, 0.0))
    project = _project(classes=[{"name": "HS_CLK"}], nets=[{"name": "SCK", "netclass": "HS_CLK"}])
    path = _write_case(tmp_path / "board", board_text=_board_text(pads, pads), project=project)
    data = load_pcb(path)

    default_weights = net_weights_for_board(path, board_net_names(data))
    assert default_weights["SCK"] == 3.0
    assert hpwl_weighted_mm(data, default_weights) == 30 + 90

    overridden = net_weights_for_board(
        path, board_net_names(data), ObjectiveWeights(netclass_high_speed=5.0)
    )
    assert overridden["SCK"] == 5.0
    assert hpwl_weighted_mm(data, overridden) == 30 + 150


def test_invalid_netclass_weights_are_rejected() -> None:
    """Negative/non-finite/non-numeric/unknown values keep the old errors."""
    with pytest.raises(ValueError, match="netclass_power.*must be >= 0"):
        ObjectiveWeights(netclass_power=-1.0)
    for bad in (float("nan"), float("inf")):
        with pytest.raises(ValueError, match="netclass_power.*must be finite"):
            ObjectiveWeights(netclass_power=bad)
    with pytest.raises(ValueError, match="must be a number"):
        ObjectiveWeights.from_mapping({"netclass_power": "fast"})
    # A null term weight is still rejected; null is only "unset" for the
    # netclass_* overrides.
    with pytest.raises(ValueError, match="must be a number"):
        ObjectiveWeights.from_mapping({"hpwl": None})
    with pytest.raises(ValueError, match="Unknown objective weight key"):
        ObjectiveWeights.from_mapping({"netclass_speed": 1.0})
    # The all-zero check still looks at hpwl/density/decap only, so zero
    # netclass overrides are allowed while all three term weights zero is not.
    assert ObjectiveWeights(
        netclass_power=0.0,
        netclass_high_speed=0.0,
        netclass_differential=0.0,
        netclass_default=0.0,
    )
    with pytest.raises(ValueError, match="At least one objective weight"):
        ObjectiveWeights(hpwl=0.0, density=0.0, decap=0.0, netclass_default=2.0)


def test_null_netclass_override_is_same_as_omitting(tmp_path: Path) -> None:
    """``{"netclass_power": None}`` is "no override", not an error."""
    path = _write_case(tmp_path / "board", project=_canonical_project())
    data = load_pcb(path)
    names = board_net_names(data)

    null_weights = ObjectiveWeights.from_mapping({"netclass_power": None})
    assert null_weights.netclass_power is None
    assert null_weights.as_dict()["netclass_power"] is None
    assert net_weights_for_board(path, names, null_weights) == net_weights_for_board(path, names)

    report = netclass_report_for_board(path, names, null_weights)
    by_name = {entry["netclass"]: entry for entry in report["classes"]}
    assert by_name["Power"]["weight"] == 2.0
    assert by_name["Power"]["weight_source"] == "convention"
    assert by_name["GND"]["weight"] == 2.0
    assert by_name["GND"]["weight_source"] == "convention"


def test_unassigned_report_uses_equalized_weight() -> None:
    """``unassigned.weight`` reports the weight actually applied (post-eq)."""
    report = netclass_weight_report(
        ["AAA_P", "AAA_N", "SIG"],
        {"AAA_N": "PAIR_N"},
        {"PAIR_N": {"hpwl_weight": 7.0}},
    )

    assert report["unassigned"] == {
        "category": "default",
        "weight": 7.0,
        "weight_source": "convention",
        "nets": ["AAA_P", "SIG"],
    }
    assert report["net_weights"]["AAA_P"] == 7.0
    assert report["net_weights"]["AAA_N"] == 7.0


def test_as_dict_round_trips_all_seven_keys() -> None:
    """as_dict exposes the four overrides (None preserved) and three terms."""
    weights = ObjectiveWeights(netclass_power=5.0)

    assert weights.as_dict() == {
        "hpwl": 1.0,
        "density": 0.3,
        "decap": 0.2,
        "netclass_power": 5.0,
        "netclass_high_speed": None,
        "netclass_differential": None,
        "netclass_default": None,
    }


# ---------------------------------------------------------------------------
# T6 -- baseline caliber
# ---------------------------------------------------------------------------


def test_weighted_baseline_makes_hpwl_term_one(tmp_path: Path) -> None:
    """from_board(data, W) + evaluate(net_weights=W) normalizes to exactly 1.0."""
    path = _write_case(tmp_path / "board", project=_canonical_project())
    data = load_pcb(path)
    weights = net_weights_for_board(path, board_net_names(data))

    baseline = ObjectiveBaseline.from_board(data, weights)
    assert baseline.hpwl_mm == 270.0

    result = PlacementObjective(
        ObjectiveWeights(hpwl=1.0, density=0.0, decap=0.0),
        baseline,
        net_weights=weights,
    ).evaluate(data)

    assert result.hpwl_weighted_mm == 270.0
    assert result.hpwl_mm == 150.0
    assert result.hpwl_term == 1.0
    assert result.j == 1.0

    mismatch = PlacementObjective(
        ObjectiveWeights(hpwl=1.0, density=0.0, decap=0.0),
        ObjectiveBaseline(hpwl_mm=150.0, peak_density=None, decap_proximity_mm=None),
        net_weights=weights,
    ).evaluate(data)
    assert mismatch.hpwl_term == 1.8


# ---------------------------------------------------------------------------
# T7 -- explicit hpwl_weight forward compatibility
# ---------------------------------------------------------------------------


def test_explicit_hpwl_weight_is_used(tmp_path: Path) -> None:
    """Power class with hpwl_weight=4.0 makes PWR_3V3 contribute 120 mm."""
    path = _write_case(tmp_path / "board", project=_canonical_project({"hpwl_weight": 4.0}))
    data = load_pcb(path)
    weights = net_weights_for_board(path, board_net_names(data))

    assert weights["PWR_3V3"] == 4.0
    assert hpwl_weighted_mm(data, weights) == 30 + 120 + 60 + 60 + 60


@pytest.mark.parametrize("bad", ["4", True, -1.0, float("nan")])
def test_invalid_explicit_hpwl_weight_falls_back_to_convention(tmp_path: Path, bad: Any) -> None:
    """A malformed hpwl_weight is ignored, never raised."""
    path = _write_case(tmp_path / "board", project=_canonical_project({"hpwl_weight": bad}))
    data = load_pcb(path)
    weights = net_weights_for_board(path, board_net_names(data))

    assert weights["PWR_3V3"] == 2.0
    assert hpwl_weighted_mm(data, weights) == 270.0


def test_category_override_beats_explicit_hpwl_weight(tmp_path: Path) -> None:
    """Override priority: netclass_power=5.0 wins over hpwl_weight=4.0."""
    path = _write_case(tmp_path / "board", project=_canonical_project({"hpwl_weight": 4.0}))
    data = load_pcb(path)
    weights = net_weights_for_board(
        path, board_net_names(data), ObjectiveWeights(netclass_power=5.0)
    )

    assert weights["PWR_3V3"] == 5.0
    assert hpwl_weighted_mm(data, weights) == 30 + 150 + 150 + 60 + 60


# ---------------------------------------------------------------------------
# T8 -- classification table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Power", "power"),
        ("PWR_5V", "power"),
        ("GND", "power"),
        ("3V3", "power"),
        ("3.3V", "power"),
        ("1V8", "power"),
        ("SUPPLY", "power"),
        ("HS", "high_speed"),
        ("HS_CLK", "high_speed"),
        ("CLK_100M", "high_speed"),
        ("DDR4", "high_speed"),
        ("PCIE", "high_speed"),
        ("USB3", "high_speed"),
        ("LVDS", "high_speed"),
        ("MIPI", "high_speed"),
        ("HIGH_SPEED", "high_speed"),
        ("DIFF", "differential"),
        ("USB_DIFF", "differential"),
        ("PAIR", "differential"),
        ("PAIR_POWER", "differential"),
        ("Default", "default"),
        ("Signal", "default"),
        ("HSC", "default"),
        ("5VIA", "default"),
        ("", "default"),
        (None, "default"),
    ],
)
def test_classify_netclass_table(name: str | None, expected: str) -> None:
    """The classification table is reproducible from the class name alone."""
    assert classify_netclass(name) == expected


def test_default_weight_table_is_pinned() -> None:
    """The documented conventions cannot drift silently."""
    assert DEFAULT_NETCLASS_WEIGHTS == {
        "power": 2.0,
        "high_speed": 3.0,
        "differential": 2.0,
        "default": 1.0,
    }


# ---------------------------------------------------------------------------
# T9 -- report shape
# ---------------------------------------------------------------------------


def test_report_covers_classes_unassigned_pairs_and_single_pad_nets(
    tmp_path: Path,
) -> None:
    """Classes are sorted, all nets are present, and conditional blocks appear."""
    path = _write_case(
        tmp_path / "board",
        extra1=(("SPARE", 1.0, 0.0),),
        project=_canonical_project(),
    )
    data = load_pcb(path)
    names = board_net_names(data)
    assert "SPARE" in names  # single-pad net: no HPWL, still reported

    report = netclass_report_for_board(path, names)

    assert [entry["netclass"] for entry in report["classes"]] == [
        "GND",
        "Power",
        "USB_DIFF",
    ]
    assert [entry["category"] for entry in report["classes"]] == [
        "power",
        "power",
        "differential",
    ]
    assert report["classes"][0]["nets"] == ["GND"]
    assert report["classes"][1]["nets"] == ["PWR_3V3"]
    assert report["classes"][2]["nets"] == ["USB_D_N", "USB_D_P"]
    assert report["unassigned"] == {
        "category": "default",
        "weight": 1.0,
        "weight_source": "convention",
        "nets": ["SIG_A", "SPARE"],
    }
    assert list(report["net_weights"]) == sorted(names)
    assert report["net_weights"]["SPARE"] == 1.0
    assert report["pairs"] == [{"pair": "USB_D", "nets": ["USB_D_N", "USB_D_P"], "weight": 2.0}]
    assert report["category_weights"] == {
        "power": 2.0,
        "high_speed": 3.0,
        "differential": 2.0,
        "default": 1.0,
    }


def test_report_weight_sources_are_three_state(tmp_path: Path) -> None:
    """override / explicit / convention all appear with their true source."""
    project = _canonical_project({"hpwl_weight": 4.0})
    path = _write_case(tmp_path / "board", project=project)
    report = _report_for(path, ObjectiveWeights(netclass_default=3.0))

    sources = {entry["netclass"]: entry["weight_source"] for entry in report["classes"]}
    assert sources == {
        "Power": "explicit",
        "GND": "convention",
        "USB_DIFF": "convention",
    }
    assert report["unassigned"]["weight_source"] == "override"
    assert report["unassigned"]["weight"] == 3.0
    assert report["classes"][1]["weight"] == 4.0  # Power (sorted second)
    assert report["category_weights"]["default"] == 3.0


def test_unassigned_and_pairs_are_absent_when_not_applicable() -> None:
    """A pure-default board has no classes, no unassigned block and no pairs."""
    board = _board_text(
        (("A", 0.0, 0.0), ("B", 2.0, 0.0)),
        (("A", 0.0, 0.0), ("B", 2.0, 0.0)),
    )
    data = _parse(board)
    report = netclass_weight_report(board_net_names(data), {}, {})

    assert report["classes"] == []
    assert "unassigned" in report
    assert "pairs" not in report


def test_resolve_weights_covers_every_input_net() -> None:
    """resolve_net_hpwl_weights returns every net, assigned or not."""
    weights = resolve_net_hpwl_weights(
        ["A", "B", "C"],
        {"A": "Power"},
        {"Power": {}},
    )

    assert weights == {"A": 2.0, "B": 1.0, "C": 1.0}
