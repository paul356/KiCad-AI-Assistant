"""Integration tests for the A4 hard legality gate (issue #432).

Covers the structured metrics, the true-outline/keepout enforcement, the
atomic refusal path of the placement job and ``distribute_footprints``, the
diagnostic ``score_placement.legality`` payload, and the byte-level golden
baseline that pins rectangular-board behaviour to ``origin/develop`` at
``50ae5d1``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from pathlib import Path
import shutil
import time

import pytest

from kcaa.placement.analytic import apply_positions
import kcaa.placement.legality as legality_module
from kcaa.placement.legality import (
    AREA_EPS_MM2,
    CourtyardBox,
    courtyard_box_at,
    hard_gate,
    keepout_intrusion_area,
    keepout_rules,
    measure_violations,
    opening_intrusion_area,
    outline_excess_area,
    outline_geometry,
)
from kcaa.placement.legalizer import PlacementLegalizationError, legalize_placement
from kcaa.router.world_model import build_world_model
import kcaa.tools.pcb_placement_tools as placement_module
import kcaa.tools.pcb_query_tools as query_module
from kcaa.utils.pcb_footprint_utils import find_footprint, get_fp_at
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

FIXTURE_DIR = Path(__file__).parent / "fixtures"
FIXTURE = FIXTURE_DIR / "board_mozc_dial.kicad_pcb"
NONRECT_FIXTURE = FIXTURE_DIR / "board_nonrect_arc.kicad_pcb"
KEEPOUT_FIXTURE = FIXTURE_DIR / "board_keepout_L.kicad_pcb"
GOLDEN_DIR = FIXTURE_DIR / "golden"
ROUTER_KEEPOUT_FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "router"
    / "fixtures"
    / "zone_keepout_with_fill.kicad_pcb"
)
ITERATIONS = 30
TERMINAL = frozenset({"done", "cancelled", "failed", "conflict"})

#: Minimal rectangular board with an internal 10x10 mm cutout at (10,10)-(20,20).
_CUTOUT_BOARD = """(kicad_pcb (version 20260206) (generator "pcbnew")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (gr_line (start 0 0) (end 40 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 40 0) (end 40 40) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 40 40) (end 0 40) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 0 40) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_rect (start 10 10) (end 20 20) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (footprint "Fixture:R_0402"
    (layer "F.Cu")
    (at {x!r} {y!r} 0)
    (property "Reference" "R1")
    (pad "1" smd rect (at -0.5 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask"))
    (pad "2" smd rect (at 0.5 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask"))
    (fp_rect
      (start -1 -1)
      (end 1 1)
      (stroke (width 0.05) (type solid))
      (fill no)
      (layer "F.CrtYd")
    )
  )
)
"""


def _write_cutout_board(tmp_path: Path, *, x: float = 15.0, y: float = 15.0) -> Path:
    """Write the rectangular-with-cutout board with R1 at ``(x, y)``."""
    board = tmp_path / "cutout.kicad_pcb"
    board.write_text(_CUTOUT_BOARD.format(x=x, y=y), encoding="utf-8")
    return board


#: Rectangular board with R1 inside an (F.Cu, B.Cu) keepout at (15,3)-(30,12).
_MULTILAYER_KEEPOUT_BOARD = """(kicad_pcb (version 20260206) (generator "pcbnew")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (gr_line (start 0 0) (end 40 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 40 0) (end 40 40) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 40 40) (end 0 40) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 0 40) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (zone
    (net 0 "")
    (layers "F.Cu" "B.Cu")
    (keepout
      (tracks not_allowed)
      (vias not_allowed)
      (pads not_allowed)
      (copperpour not_allowed)
      (footprints not_allowed)
    )
    (hatch edge 0.5)
    (polygon
      (pts (xy 15 3) (xy 30 3) (xy 30 12) (xy 15 12))
    )
  )
  (footprint "Fixture:R_0402"
    (layer "{side}")
    (at 20 7 0)
    (property "Reference" "R1")
    (pad "1" smd rect (at -0.5 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask"))
    (pad "2" smd rect (at 0.5 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask"))
    (fp_rect
      (start -1 -1)
      (end 1 1)
      (stroke (width 0.05) (type solid))
      (fill no)
      (layer "F.CrtYd")
    )
  )
)
"""


def _write_multilayer_keepout_board(tmp_path: Path, *, side: str) -> Path:
    """Write a board with R1 on *side* inside an (F.Cu, B.Cu) keepout."""
    board = tmp_path / "multilayer_keepout.kicad_pcb"
    board.write_text(_MULTILAYER_KEEPOUT_BOARD.format(side=side), encoding="utf-8")
    return board


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def placement_tools() -> dict:
    mock = _MockMCP()
    placement_module.register_pcb_placement_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def helper_tools() -> dict:
    from kcaa.tools.pcb_placement_helpers import register_pcb_placement_helper_tools

    mock = _MockMCP()
    register_pcb_placement_helper_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def query_tools() -> dict:
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


async def _wait_terminal(tools: dict, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = await tools["get_placement_job_status"](job_id)
        if last.get("state") in TERMINAL:
            return last
        await asyncio.sleep(0.01)
    raise AssertionError(f"placement job {job_id} did not finish: {last}")


def _run_placement(tools: dict, path: Path, **kwargs) -> dict:
    async def scenario() -> dict:
        start = await tools["start_placement_job"](str(path), **kwargs)
        return await _wait_terminal(tools, start["job_id"])

    return asyncio.run(scenario())


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(path.name + ".bak*"))


def _footprint(data: list, reference: str) -> list:
    return find_footprint(data, reference)


def _assert_golden_equal(current, expected, path: str = "golden") -> None:
    """Compare golden JSON with tolerant floats and exact non-float leaves.

    Float leaves accept an int or float ``current`` within
    ``pytest.approx(rel=1e-9, abs=1e-12)`` (cross-platform libm noise, 1 ulp).
    Every other leaf requires the same concrete type and exact equality, so
    ``True`` cannot stand in for ``1`` (or vice versa) and ``4.0`` cannot
    stand in for an int ``4``.  Dict keys and list lengths are exact.
    """
    if isinstance(expected, float):
        assert isinstance(current, int | float) and not isinstance(current, bool), path
        assert current == pytest.approx(expected, rel=1e-9, abs=1e-12), path
    elif isinstance(expected, dict):
        assert isinstance(current, dict) and current.keys() == expected.keys(), path
        for key, value in expected.items():
            _assert_golden_equal(current[key], value, f"{path}.{key}")
    elif isinstance(expected, list):
        assert isinstance(current, list) and len(current) == len(expected), path
        for index, (current_item, expected_item) in enumerate(zip(current, expected)):
            _assert_golden_equal(current_item, expected_item, f"{path}[{index}]")
    else:
        assert type(current) is type(expected), (
            f"{path}: type {type(current).__name__} != {type(expected).__name__}"
        )
        assert current == expected, path


def test_assert_golden_equal_enforces_non_float_types() -> None:
    """Non-float leaves are exact and type-strict; float leaves stay tolerant."""
    # Identical non-float leaves are accepted.
    for value in (1, True, False, "x", None):
        _assert_golden_equal(value, value)

    # A float golden leaf may be matched by an int or float within tolerance.
    _assert_golden_equal(1, 1.0)
    _assert_golden_equal(1.0, 1.0)
    _assert_golden_equal(math.nextafter(1.0, math.inf), 1.0)

    # A non-float golden leaf must match the same concrete type.
    for current, expected in ((1, True), (True, 1), (4.0, 4), (1.0, 1)):
        with pytest.raises(AssertionError):
            _assert_golden_equal(current, expected)


# ---------------------------------------------------------------------------
# True-outline containment
# ---------------------------------------------------------------------------


def test_nonrect_target_is_inside_aabb_but_outside_true_outline() -> None:
    """The old AABB predicate accepts the target; the true polygon does not."""
    data = load_pcb(str(NONRECT_FIXTURE))
    geometry = outline_geometry(data)
    assert geometry.mode == "true_outline"
    assert geometry.bbox == {"min_x": -1.0, "min_y": 0.0, "max_x": 40.0, "max_y": 30.0}

    node = _footprint(data, "R1")
    box = courtyard_box_at(node, 34, 25, 0)
    assert box == CourtyardBox(min_x=33.0, min_y=24.0, max_x=35.0, max_y=26.0)

    # Explicit legacy AABB containment: the target passes it.
    assert geometry.bbox["min_x"] <= box.min_x and box.max_x <= geometry.bbox["max_x"]
    assert geometry.bbox["min_y"] <= box.min_y and box.max_y <= geometry.bbox["max_y"]

    # The real polygon rejects it: the corner past the x+y=60 chamfer.
    assert outline_excess_area(box, geometry) == pytest.approx(0.5, abs=1e-12)

    violations = measure_violations(
        data,
        {"R1": (34.0, 25.0)},
        edge_clearance_mm=0.5,
        movable={"R1"},
    )
    outline = [violation for violation in violations if violation.rule == "outline_violation"]
    assert len(outline) == 1
    payload = outline[0].to_dict()
    assert payload["reference"] == "R1"
    assert payload["value"] == 0.5
    assert payload["limit"] == 0.0
    assert payload["location"] == {"x": 34.666667, "y": 25.666667}
    assert payload["max_distance_mm"] == pytest.approx(1.0 / math.sqrt(2.0), abs=1e-12)
    assert hard_gate(violations, {"R1"}) == outline


def test_legalizer_moves_the_nonrect_target_inside_the_true_outline() -> None:
    """The legalizer refuses the AABB-inside corner and finds a real position."""
    data = load_pcb(str(NONRECT_FIXTURE))

    result = legalize_placement(data, {"R1": (34.0, 25.0)}, {"R1"})

    # The snapped target (34.29, 25.4) is outside the true outline; the
    # legalizer must have moved elsewhere.
    assert result.positions["R1"] != (34.29, 25.4)
    node = _footprint(data, "R1")
    x, y = result.positions["R1"]
    box = courtyard_box_at(node, x, y, get_fp_at(node)[2])
    assert outline_excess_area(box, outline_geometry(data)) <= AREA_EPS_MM2


def test_legalizer_raises_with_violations_when_target_is_outside() -> None:
    """A fixed board overhang is reported, but a movable one raises."""
    data = load_pcb(str(NONRECT_FIXTURE))
    # Shrink the board bounds around the target by targeting too close to the
    # chamfer with a footprint that cannot fit anywhere: use a huge courtyard.
    node = _footprint(data, "R1")
    node[:] = [
        child for child in node if not (isinstance(child, list) and _sym(child[0]) == "fp_rect")
    ]
    node.append(
        [
            _sym("fp_rect"),
            [_sym("start"), -30.0, -30.0],
            [_sym("end"), 30.0, 30.0],
            [_sym("stroke"), [_sym("width"), 0.05], [_sym("type"), _sym("solid")]],
            [_sym("fill"), _sym("no")],
            [_sym("layer"), "F.CrtYd"],
        ]
    )

    with pytest.raises(PlacementLegalizationError) as raised:
        legalize_placement(
            data,
            {"R1": (34.0, 25.0)},
            {"R1"},
            grid_mm=1.27,
        )

    assert raised.value.violations
    assert any(
        entry["rule"] in {"outline_violation", "keepout_violation", "opening_violation"}
        for entry in raised.value.violations
    )


# ---------------------------------------------------------------------------
# Panels: containment follows the router's max-area outline (issue #445)
# ---------------------------------------------------------------------------

#: Minimal panel: 40x40 face at (0,0) and 40x30 face at (60,0); R1 in the gap.
_PANEL_BOARD = """(kicad_pcb (version 20260206) (generator "pcbnew")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (gr_line (start 0 0) (end 40 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 40 0) (end 40 40) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 40 40) (end 0 40) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 0 40) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 60 0) (end 100 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 100 0) (end 100 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 100 30) (end 60 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 60 30) (end 60 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (footprint "Fixture:R_0402"
    (layer "F.Cu")
    (at {x!r} {y!r} 0)
    (property "Reference" "R1")
    (pad "1" smd rect (at -0.5 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask"))
    (pad "2" smd rect (at 0.5 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask"))
    (fp_rect
      (start -1 -1)
      (end 1 1)
      (stroke (width 0.05) (type solid))
      (fill no)
      (layer "F.CrtYd")
    )
  )
)
"""


def _write_panel_board(tmp_path: Path, *, x: float = 50.0, y: float = 15.0) -> Path:
    """Write the two-face panel board with R1 at ``(x, y)``."""
    board = tmp_path / "panel.kicad_pcb"
    board.write_text(_PANEL_BOARD.format(x=x, y=y), encoding="utf-8")
    return board


def test_panel_gap_target_is_refused_by_the_hard_gate(tmp_path: Path) -> None:
    """A courtyard between disjoint panel faces is an outline violation."""
    data = load_pcb(str(_write_panel_board(tmp_path)))
    geometry = outline_geometry(data)
    assert geometry.mode == "true_outline"

    node = _footprint(data, "R1")
    box = courtyard_box_at(node, 50.0, 15.0, 0.0)
    assert outline_excess_area(box, geometry) == pytest.approx(4.0)

    violations = measure_violations(
        data,
        {"R1": (50.0, 15.0)},
        edge_clearance_mm=0.5,
        movable={"R1"},
    )
    outline = [violation for violation in violations if violation.rule == "outline_violation"]
    assert len(outline) == 1
    assert outline[0].to_dict()["value"] == 4.0
    assert hard_gate(violations, {"R1"}) == outline


def _panel_plan() -> object:
    """Plan that puts R1's courtyard (49,14)-(51,16) in the inter-board gap."""
    return type(
        "Plan",
        (),
        {
            "positions": {"R1": (50.0, 15.0)},
            "movable": frozenset({"R1"}),
            "legalization": type(
                "Legalization",
                (),
                {"moved": 0, "max_displacement_mm": 0.0, "outside_fixed": ()},
            )(),
            "analytic": type(
                "Analytic",
                (),
                {"iterations": 0, "smooth_objective_initial": 0.0, "smooth_objective": 0.0},
            )(),
        },
    )()


def test_job_gate_refuses_a_courtyard_in_the_panel_gap(
    placement_tools, tmp_path: Path, monkeypatch
) -> None:
    """The job-level backstop refuses a plan in the gap between panel faces."""
    board = _write_panel_board(tmp_path)
    before_bytes = board.read_bytes()
    before_hash = _sha256(board)
    before_mtime = board.stat().st_mtime_ns
    monkeypatch.setattr(placement_module, "plan_placement", lambda *args, **kwargs: _panel_plan())

    status = _run_placement(placement_tools, board, iterations=5, dry_run=False)

    assert status["state"] == "failed", status
    assert status["error"].startswith("Hard legality gate failed:")
    assert status["violations"]
    assert {entry["rule"] for entry in status["violations"]} == {"outline_violation"}
    outline = status["violations"][0]
    assert set(outline) >= {"reference", "rule", "value", "limit", "location"}
    assert outline["reference"] == "R1"
    assert outline["value"] == 4.0
    assert board.read_bytes() == before_bytes
    assert _sha256(board) == before_hash
    assert board.stat().st_mtime_ns == before_mtime
    assert _backups(board) == []


# ---------------------------------------------------------------------------
# Rectangular boards with internal cutouts (issue #443)
# ---------------------------------------------------------------------------


def _cutout_plan() -> object:
    """Plan that puts R1's courtyard (14,14)-(16,16) inside the cutout."""
    return type(
        "Plan",
        (),
        {
            "positions": {"R1": (15.0, 15.0)},
            "movable": frozenset({"R1"}),
            "legalization": type(
                "Legalization",
                (),
                {"moved": 0, "max_displacement_mm": 0.0, "outside_fixed": ()},
            )(),
            "analytic": type(
                "Analytic",
                (),
                {"iterations": 0, "smooth_objective_initial": 0.0, "smooth_objective": 0.0},
            )(),
        },
    )()


def test_legalizer_moves_target_out_of_a_rectangular_cutout(tmp_path: Path) -> None:
    """The candidate scan rejects the cutout and picks a clear position."""
    board = _write_cutout_board(tmp_path)
    data = load_pcb(str(board))
    geometry = outline_geometry(data)
    assert geometry.mode == "bounding_box"
    assert len(geometry.openings) == 1

    node = _footprint(data, "R1")
    assert opening_intrusion_area(courtyard_box_at(node, 15.0, 15.0, 0.0), geometry) == (
        pytest.approx(4.0)
    )

    result = legalize_placement(data, {"R1": (15.0, 15.0)}, {"R1"})

    x, y = result.positions["R1"]
    assert (x, y) != (15.0, 15.0)
    box = courtyard_box_at(node, x, y, get_fp_at(node)[2])
    assert opening_intrusion_area(box, geometry) <= AREA_EPS_MM2
    assert outline_excess_area(box, geometry) <= AREA_EPS_MM2


def test_job_gate_refuses_a_courtyard_inside_a_rectangular_cutout(
    placement_tools, tmp_path: Path, monkeypatch
) -> None:
    """The job-level backstop refuses a plan reaching a rectangular cutout."""
    board = _write_cutout_board(tmp_path)
    before_bytes = board.read_bytes()
    before_hash = _sha256(board)
    before_mtime = board.stat().st_mtime_ns
    monkeypatch.setattr(placement_module, "plan_placement", lambda *args, **kwargs: _cutout_plan())

    status = _run_placement(placement_tools, board, iterations=5, dry_run=False)

    assert status["state"] == "failed", status
    assert status["error"].startswith("Hard legality gate failed:")
    assert status["violations"]
    assert {entry["rule"] for entry in status["violations"]} == {"opening_violation"}
    opening = status["violations"][0]
    assert set(opening) >= {"reference", "rule", "value", "limit", "location"}
    assert opening["reference"] == "R1"
    assert opening["value"] == 4.0
    assert board.read_bytes() == before_bytes
    assert _sha256(board) == before_hash
    assert board.stat().st_mtime_ns == before_mtime
    assert _backups(board) == []


def test_rectangular_cutout_finding_is_identical_in_score_and_job(
    placement_tools, query_tools, tmp_path: Path, monkeypatch
) -> None:
    """Score and the job gate report the same cutout finding for one position."""
    board = _write_cutout_board(tmp_path)

    score = _run(query_tools["score_placement"](pcb_path=str(board), ctx=None))
    score_findings = [
        entry for entry in score["legality"]["violations"] if entry["rule"] == "opening_violation"
    ]
    assert len(score_findings) == 1
    assert score["legality"]["gate_passed"] is False

    monkeypatch.setattr(placement_module, "plan_placement", lambda *args, **kwargs: _cutout_plan())
    status = _run_placement(placement_tools, board, iterations=5, dry_run=False)
    job_findings = [entry for entry in status["violations"] if entry["rule"] == "opening_violation"]

    assert status["state"] == "failed", status
    assert job_findings == score_findings


# ---------------------------------------------------------------------------
# Keepout cross-validation against the router's parser
# ---------------------------------------------------------------------------


def test_keepout_rules_match_the_router_world_model() -> None:
    """Same polygons, layers and count as ``build_world_model``."""
    model = build_world_model(str(ROUTER_KEEPOUT_FIXTURE))
    router_keepouts = [obstacle for obstacle in model.obstacles if obstacle.kind == "keepout"]
    rules = keepout_rules(load_pcb(str(ROUTER_KEEPOUT_FIXTURE)))

    assert len(rules) == len(router_keepouts) == 1
    assert rules[0].obstacle.shape.wkt == router_keepouts[0].shape.wkt
    assert rules[0].obstacle.shape.equals(router_keepouts[0].shape)
    assert rules[0].obstacle.layers == router_keepouts[0].layers == frozenset({"F.Cu"})
    assert rules[0].footprints_allowed is False


def test_keepout_blocks_the_candidate_with_exact_area() -> None:
    data = load_pcb(str(KEEPOUT_FIXTURE))
    node = _footprint(data, "R2")
    box = courtyard_box_at(node, 17, 5, 0)
    assert outline_excess_area(box, outline_geometry(data)) == 0.0
    assert keepout_intrusion_area(box, "F", keepout_rules(data)) == pytest.approx(4.0)

    violations = measure_violations(
        data,
        {"R2": (17.0, 5.0)},
        edge_clearance_mm=0.5,
        movable={"R2"},
    )
    payloads = [violation.to_dict() for violation in violations]
    keepouts = [payload for payload in payloads if payload["rule"] == "keepout_violation"]
    assert len(keepouts) == 1
    assert keepouts[0]["value"] == 4.0
    assert keepouts[0]["limit"] == 0.0
    assert keepouts[0]["location"] == {"x": 17.0, "y": 5.0}
    assert keepouts[0]["keepout_layer"] == "F.Cu"
    assert hard_gate(violations, {"R2"})


def test_legalizer_avoids_the_keepout_and_keeps_clear_candidates() -> None:
    data = load_pcb(str(KEEPOUT_FIXTURE))
    node = _footprint(data, "R2")
    rules = keepout_rules(data)
    assert [rule.footprints_allowed for rule in rules] == [False, True]

    result = legalize_placement(data, {"R2": (17.0, 5.0)}, {"R2"})

    x, y = result.positions["R2"]
    box = courtyard_box_at(node, x, y, get_fp_at(node)[2])
    assert keepout_intrusion_area(box, "F", rules) <= AREA_EPS_MM2
    assert outline_excess_area(box, outline_geometry(data)) <= AREA_EPS_MM2


def test_footprints_allowed_zone_does_not_block() -> None:
    """The control zone with ``(footprints allowed)`` permits the candidate."""
    data = load_pcb(str(KEEPOUT_FIXTURE))

    violations = measure_violations(
        data,
        {"R1": (7.0, 28.0)},
        edge_clearance_mm=0.5,
        movable={"R1"},
    )
    assert violations == []

    result = legalize_placement(data, {"R1": (7.0, 28.0)}, {"R1"})
    assert result.positions["R1"] == (7.62, 27.94)


# ---------------------------------------------------------------------------
# Golden baseline: rectangular-board solver output is pinned byte-for-byte
# ---------------------------------------------------------------------------


def test_rectangular_golden_positions_are_unchanged() -> None:
    golden = json.loads(
        (GOLDEN_DIR / "board_mozc_dial.legalized.positions.json").read_text(encoding="utf-8")
    )
    data = load_pcb(str(FIXTURE))

    from kcaa.placement.planner import plan_placement

    plan = plan_placement(data, iterations=ITERATIONS)

    assert {ref: [x, y] for ref, (x, y) in plan.positions.items()} == golden


def test_rectangular_golden_board_bytes_are_unchanged(tmp_path: Path) -> None:
    golden = (GOLDEN_DIR / "board_mozc_dial.legalized.kicad_pcb").read_bytes()
    target = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, target)

    from kcaa.placement.planner import plan_placement

    plan = plan_placement(load_pcb(str(FIXTURE)), iterations=ITERATIONS)
    placed = load_pcb(str(target))
    apply_positions(placed, plan.positions)
    save_pcb(str(target), placed)

    assert target.read_bytes() == golden


# ---------------------------------------------------------------------------
# Atomic failure semantics
# ---------------------------------------------------------------------------


def _unfillable_board(tmp_path: Path) -> Path:
    """The L board plus a keepout covering the whole board."""
    text = KEEPOUT_FIXTURE.read_text(encoding="utf-8")
    zone = """
    (zone
        (net 0 "")
        (layer "F.Cu")
        (keepout
            (tracks not_allowed)
            (vias not_allowed)
            (pads not_allowed)
            (copperpour not_allowed)
            (footprints not_allowed)
        )
        (hatch edge 0.5)
        (polygon
            (pts (xy -1 -1) (xy 41 -1) (xy 41 41) (xy -1 41))
        )
    )
    """
    index = text.rstrip().rfind(")")
    path = tmp_path / "unfillable.kicad_pcb"
    path.write_text(text[:index] + zone + text[index:], encoding="utf-8")
    return path


def test_unfillable_board_fails_without_writing(placement_tools, tmp_path: Path) -> None:
    board = _unfillable_board(tmp_path)
    before_bytes = board.read_bytes()
    before_hash = _sha256(board)
    before_mtime = board.stat().st_mtime_ns

    status = _run_placement(placement_tools, board, iterations=5, dry_run=False)

    assert status["state"] == "failed", status
    assert "board outline" in status["error"] or "legality" in status["error"]
    violations = status["violations"]
    assert violations
    for entry in violations:
        assert set(entry) >= {"reference", "rule", "value", "limit", "location"}
    assert board.read_bytes() == before_bytes
    assert _sha256(board) == before_hash
    assert board.stat().st_mtime_ns == before_mtime
    assert _backups(board) == []


def test_unfillable_board_dry_run_fails_with_the_same_shape(
    placement_tools, tmp_path: Path
) -> None:
    board = _unfillable_board(tmp_path)
    before_hash = _sha256(board)

    status = _run_placement(placement_tools, board, iterations=5, dry_run=True)

    assert status["state"] == "failed", status
    assert status["violations"]
    assert set(status["violations"][0]) >= {"reference", "rule", "value", "limit", "location"}
    assert _sha256(board) == before_hash
    assert _backups(board) == []


def test_job_gate_refuses_an_illegal_plan_before_apply(
    placement_tools, tmp_path: Path, monkeypatch
) -> None:
    """Job-level hard-gate refusal blocks the write even in autonomous write mode (dry_run=False)."""
    board = tmp_path / "board.kicad_pcb"
    shutil.copy(KEEPOUT_FIXTURE, board)
    before_hash = _sha256(board)

    plan = type(
        "Plan",
        (),
        {
            "positions": {"R2": (20.0, 7.0)},
            "movable": frozenset({"R2"}),
            "legalization": type(
                "Legalization",
                (),
                {"moved": 0, "max_displacement_mm": 0.0, "outside_fixed": ()},
            )(),
            "analytic": type(
                "Analytic",
                (),
                {"iterations": 0, "smooth_objective_initial": 0.0, "smooth_objective": 0.0},
            )(),
        },
    )()
    monkeypatch.setattr(placement_module, "plan_placement", lambda *args, **kwargs: plan)

    status = _run_placement(placement_tools, board, iterations=5, dry_run=False)

    assert status["state"] == "failed", status
    assert status["dry_run"] is False
    assert status["error"].startswith("Hard legality gate failed:")
    assert status["violations"]
    assert {entry["rule"] for entry in status["violations"]} == {"keepout_violation"}
    assert _sha256(board) == before_hash
    assert _backups(board) == []


@pytest.mark.parametrize(("side", "keepout_layer"), [("F.Cu", "F.Cu"), ("B.Cu", "B.Cu")])
def test_job_refuses_multi_layer_keepout_and_writes_nothing(
    placement_tools, tmp_path: Path, monkeypatch, side: str, keepout_layer: str
) -> None:
    """A multi-layer keepout fails the job on either side, writing nothing."""
    board = _write_multilayer_keepout_board(tmp_path, side=side)
    before_bytes = board.read_bytes()
    before_hash = _sha256(board)
    before_mtime = board.stat().st_mtime_ns

    plan = type(
        "Plan",
        (),
        {
            "positions": {"R1": (20.0, 7.0)},
            "movable": frozenset({"R1"}),
            "legalization": type(
                "Legalization",
                (),
                {"moved": 0, "max_displacement_mm": 0.0, "outside_fixed": ()},
            )(),
            "analytic": type(
                "Analytic",
                (),
                {"iterations": 0, "smooth_objective_initial": 0.0, "smooth_objective": 0.0},
            )(),
        },
    )()
    monkeypatch.setattr(placement_module, "plan_placement", lambda *args, **kwargs: plan)

    status = _run_placement(placement_tools, board, iterations=5, dry_run=False)

    assert status["state"] == "failed", status
    assert status["error"].startswith("Hard legality gate failed:")
    assert {entry["rule"] for entry in status["violations"]} == {"keepout_violation"}
    assert {entry["keepout_layer"] for entry in status["violations"]} == {keepout_layer}
    assert board.read_bytes() == before_bytes
    assert _sha256(board) == before_hash
    assert board.stat().st_mtime_ns == before_mtime
    assert _backups(board) == []


def test_distribute_footprints_refuses_hard_gate_and_does_not_write(
    placement_tools, tmp_path: Path
) -> None:
    board = tmp_path / "board.kicad_pcb"
    shutil.copy(KEEPOUT_FIXTURE, board)
    before_hash = _sha256(board)
    before_mtime = board.stat().st_mtime_ns

    result = _run(
        placement_tools["distribute_footprints"](
            pcb_path=str(board),
            references=["R1", "R2", "R3"],
            axis="x",
            ctx=None,
        )
    )

    assert result["error"].startswith("Hard legality gate failed:")
    assert result["violations"]
    assert {entry["rule"] for entry in result["violations"]} == {"keepout_violation"}
    assert _sha256(board) == before_hash
    assert board.stat().st_mtime_ns == before_mtime
    assert _backups(board) == []


# ---------------------------------------------------------------------------
# find_free_pcb_area uses the same predicate
# ---------------------------------------------------------------------------


def test_find_free_pcb_area_excludes_keepouts_and_the_true_outline(
    helper_tools, tmp_path: Path
) -> None:
    board = tmp_path / "board.kicad_pcb"
    shutil.copy(KEEPOUT_FIXTURE, board)
    data = load_pcb(str(board))
    geometry = outline_geometry(data)
    rules = keepout_rules(data)
    node = _footprint(data, "R1")

    result = _run(
        helper_tools["find_free_pcb_area"](
            pcb_path=str(board),
            footprint_ref="R1",
            margin=0.0,
            max_candidates=1000,
            ctx=None,
        )
    )

    candidates = result["candidates"]
    assert candidates
    for candidate in candidates:
        box = courtyard_box_at(node, candidate["x"], candidate["y"], 0.0)
        assert outline_excess_area(box, geometry) <= AREA_EPS_MM2, candidate
        assert keepout_intrusion_area(box, "F", rules) <= AREA_EPS_MM2, candidate
        # The keepout really is inside the scanned AABB: if the filter were
        # missing, candidates in x 15-30, y 3-12 would be returned.
        assert not (
            15.0 - 1.0 < candidate["x"] < 30.0 + 1.0 and 3.0 - 1.0 < candidate["y"] < 12.0 + 1.0
        ), candidate


# ---------------------------------------------------------------------------
# score_placement contract
# ---------------------------------------------------------------------------


def test_score_keeps_legacy_keys_and_objective_unchanged(query_tools) -> None:
    golden = json.loads((GOLDEN_DIR / "board_mozc_dial.score.json").read_text(encoding="utf-8"))

    plain = _run(query_tools["score_placement"](pcb_path=str(FIXTURE), ctx=None))
    with_baseline = _run(
        query_tools["score_placement"](pcb_path=str(FIXTURE), baseline=golden["baseline"], ctx=None)
    )

    for current, expected in (
        (plain, golden["without_baseline"]),
        (with_baseline, golden["with_baseline"]),
    ):
        assert set(current) - set(expected) == {
            "legality",
            "hpwl_weighted_mm",
            "netclass_hpwl",
        }
        assert set(expected) - set(current) == set()
        for key, value in expected.items():
            _assert_golden_equal(current[key], value, key)


def test_score_legality_payload_schema(query_tools) -> None:
    result = _run(query_tools["score_placement"](pcb_path=str(FIXTURE), ctx=None))

    legality = result["legality"]
    assert set(legality) == {
        "gate_passed",
        "violations",
        "violation_count",
        "edge_clearance_mm",
        "outline_mode",
    }
    assert legality["outline_mode"] == "bounding_box"
    assert legality["edge_clearance_mm"] == 0.5
    assert legality["violation_count"] == len(legality["violations"])
    # The fixture has two deliberately overhanging fixed connectors (#415).
    assert legality["gate_passed"] is False
    assert {entry["rule"] for entry in legality["violations"]} >= {
        "outline_violation",
        "edge_clearance",
    }
    for entry in legality["violations"]:
        assert set(entry) >= {"reference", "rule", "value", "limit", "location"}


def test_score_legality_does_not_change_objective(query_tools) -> None:
    golden = json.loads((GOLDEN_DIR / "board_mozc_dial.score.json").read_text(encoding="utf-8"))
    plain = _run(query_tools["score_placement"](pcb_path=str(FIXTURE), ctx=None))
    with_baseline = _run(
        query_tools["score_placement"](pcb_path=str(FIXTURE), baseline=golden["baseline"], ctx=None)
    )

    assert plain["objective"] is None
    _assert_golden_equal(
        plain["objective_terms"],
        {"hpwl": None, "density": None, "decap": None},
        "plain.objective_terms",
    )
    _assert_golden_equal(
        with_baseline["objective"], golden["with_baseline"]["objective"], "objective"
    )
    _assert_golden_equal(
        with_baseline["objective_terms"],
        golden["with_baseline"]["objective_terms"],
        "objective_terms",
    )
    _assert_golden_equal(
        with_baseline["objective_basis"],
        golden["with_baseline"]["objective_basis"],
        "objective_basis",
    )


def test_score_threshold_resolution(query_tools, tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, board)
    (tmp_path / "board.kicad_pro").write_text(
        '{"board": {"design_settings": {"rules": {"min_copper_edge_clearance": 0.3}}}}',
        encoding="utf-8",
    )

    project = _run(query_tools["score_placement"](pcb_path=str(board), ctx=None))
    override = _run(
        query_tools["score_placement"](pcb_path=str(board), edge_clearance_mm=0.7, ctx=None)
    )

    assert project["legality"]["edge_clearance_mm"] == 0.3
    assert override["legality"]["edge_clearance_mm"] == 0.7


def test_score_rejects_invalid_thresholds(query_tools) -> None:
    for bad in (True, -1.0, math.nan, math.inf):
        with pytest.raises(ValueError, match="edge_clearance_mm"):
            _run(
                query_tools["score_placement"](
                    pcb_path=str(FIXTURE), edge_clearance_mm=bad, ctx=None
                )
            )


def test_job_result_surfaces_edge_clearance_diagnostic(placement_tools, tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, board)

    loose = _run_placement(
        placement_tools, board, iterations=5, dry_run=True, edge_clearance_mm=50.0
    )
    tight = _run_placement(
        placement_tools, board, iterations=5, dry_run=True, edge_clearance_mm=0.0
    )

    assert loose["state"] == "done", loose
    assert tight["state"] == "done", tight
    loose_legality = loose["result"]["legality"]
    tight_legality = tight["result"]["legality"]
    for legality in (loose_legality, tight_legality):
        assert set(legality) == {
            "gate_passed",
            "violations",
            "violation_count",
            "edge_clearance_mm",
            "outline_mode",
        }
        assert legality["outline_mode"] == "bounding_box"
        assert legality["gate_passed"] is True
    assert loose_legality["edge_clearance_mm"] == 50.0
    assert tight_legality["edge_clearance_mm"] == 0.0
    loose_edges = [
        entry for entry in loose_legality["violations"] if entry["rule"] == "edge_clearance"
    ]
    tight_edges = [
        entry for entry in tight_legality["violations"] if entry["rule"] == "edge_clearance"
    ]
    assert loose_edges
    assert len(loose_edges) > len(tight_edges)
    assert loose_legality["violation_count"] > tight_legality["violation_count"]


def test_job_locked_reference_stays_in_place(placement_tools, tmp_path: Path) -> None:
    """A1 at job level: a locked movable part is byte-identical after the job."""
    board = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, board)
    golden = json.loads(
        (GOLDEN_DIR / "board_mozc_dial.legalized.positions.json").read_text(encoding="utf-8")
    )
    original = load_pcb(str(FIXTURE))
    from kcaa.placement.analytic import _build_cells

    movable = [cell.reference for cell in _build_cells(original) if cell.movable]
    reference = next(
        ref for ref in movable if golden[ref] != list(get_fp_at(find_footprint(original, ref))[:2])
    )
    before = get_fp_at(find_footprint(original, reference))[:2]

    status = _run_placement(
        placement_tools, board, iterations=ITERATIONS, locked_refs=[reference], dry_run=False
    )

    assert status["state"] == "done", status
    saved = load_pcb(str(board))
    assert get_fp_at(find_footprint(saved, reference))[:2] == before
    assert status["result"]["locked_refs"] == [reference]


def test_legality_payload_builder_is_shared(
    placement_tools, query_tools, tmp_path: Path, monkeypatch
) -> None:
    """Score and the job both route through the one shared payload builder."""
    assert placement_module.legality_payload is legality_module.legality_payload
    assert query_module.legality_payload is legality_module.legality_payload

    sentinel = {"sentinel": True}
    monkeypatch.setattr(placement_module, "legality_payload", lambda *args, **kwargs: sentinel)
    monkeypatch.setattr(query_module, "legality_payload", lambda *args, **kwargs: sentinel)

    score = _run(query_tools["score_placement"](pcb_path=str(FIXTURE), ctx=None))
    assert score["legality"] == sentinel

    board = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE, board)
    job = _run_placement(placement_tools, board, iterations=5, dry_run=True)
    assert job["state"] == "done", job
    assert job["result"]["legality"] == sentinel


def test_start_job_rejects_invalid_threshold(placement_tools) -> None:
    result = _run(
        placement_tools["start_placement_job"](pcb_path=str(FIXTURE), edge_clearance_mm=-0.5)
    )
    assert "edge_clearance_mm" in result["error"]
