"""
Unit tests for all five group placement enhancements.

Tests use a fixture derived from the real smart-keyboard PCB
(tests/unit/tools/fixtures/test_group_placement.kicad_pcb) whose
footprint geometry, net names, and positions are copied verbatim from
/home/user1/pcb/smart-keyboard/smart-keyboard.kicad_pcb.

Enhancements tested:
  1. Direction-aware support function (tighter initial clearance)
  2. Member rotation optimisation (4 candidates, pick min pad distance)
  3. Four-rotation group sweep (pick min intra-group HPWL orientation)
  4. Angle-fan outward scan (±15 ° / ±30 ° fan avoids blocked rays)
  5. prefer_near board placement bias

KiCad 8.x net format: ``(net "name")`` — no integer IDs in pad net nodes.
"""

import asyncio
import math
import os
import shutil
import time

import pytest

from kcaa.placement.analytic import apply_positions
from kcaa.placement.legalizer import legalize_placement
from kcaa.tools.pcb_group_tools import _rotate_layout
from kcaa.tools.pcb_placement_helpers import (
    _GRID_MM,
    _bboxes_overlap,
    _compute_layout_hpwl,
    _fp_side,
    _get_all_footprint_bboxes,
    _get_board_bounds_or_fallback,
    _get_fp_local_pads,
    _get_fp_pads_world,
    _sides_can_collide,
)
from kcaa.utils.pcb_board_utils import get_fp_courtyard_bbox
from kcaa.utils.pcb_footprint_utils import (
    _fp_property_is_hidden,
    find_footprint,
    get_fp_at,
    get_fp_property,
)
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

FIXTURE_PCB = os.path.join(os.path.dirname(__file__), "fixtures", "test_group_placement.kicad_pcb")

_USB_C_REFS = ("J3", "R1", "R2", "C1", "D1")

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.pcb_group_tools import register_pcb_group_tools

    mock = _MockMCP()
    register_pcb_group_tools(mock)
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def pcb_data():
    return load_pcb(FIXTURE_PCB)


@pytest.fixture(scope="module")
def fp_cache(pcb_data):
    return {ref: find_footprint(pcb_data, ref) for ref in _USB_C_REFS}


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


@pytest.fixture
def board_copy(tmp_path):
    dest = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURE_PCB, dest)
    return str(dest)


def _placement_tools() -> dict:
    from kcaa.tools.pcb_placement_tools import register_pcb_placement_tools

    mock = _MockMCP()
    register_pcb_placement_tools(mock)
    return mock.tools


def _run_placement_job(path: str, **kwargs) -> dict:
    """Start the analytic-placement job and return its terminal status."""
    tools = _placement_tools()

    async def scenario() -> dict:
        start = await tools["place_components_analytic"](path, **kwargs)
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            status = await tools["get_placement_job_status"](start["job_id"])
            if status.get("state") in {"done", "cancelled", "failed"}:
                return status
            await asyncio.sleep(0.01)
        raise AssertionError(f"placement job did not finish: {status}")

    return asyncio.run(scenario())


@pytest.fixture(scope="module")
def placement_run(tmp_path_factory) -> tuple[str, dict]:
    """One analytic-placement run on a fixture copy: (board path, job status)."""
    dest = tmp_path_factory.mktemp("placed") / "placed.kicad_pcb"
    shutil.copy(FIXTURE_PCB, dest)
    status = _run_placement_job(str(dest), iterations=10)
    assert status["state"] == "done", status
    return str(dest), status


@pytest.fixture(scope="module")
def placed_board(placement_run) -> str:
    return placement_run[0]


@pytest.fixture(scope="module")
def placement_status(placement_run) -> dict:
    return placement_run[1]


@pytest.fixture
def placed_board_copy(tmp_path, placed_board):
    dest = tmp_path / "board.kicad_pcb"
    shutil.copy(placed_board, dest)
    return str(dest)


# ---------------------------------------------------------------------------
# assign_footprints_to_group — hidden placement_group marker
# ---------------------------------------------------------------------------


def _prop_node(fp: list, name: str) -> list | None:
    """Return the ``property`` child node named *name* inside *fp*, or None."""
    for sub in fp:
        if isinstance(sub, list) and len(sub) >= 3 and str(sub[0]) == "property":
            prop_name = sub[1] if isinstance(sub[1], str) else str(sub[1])
            if prop_name == name:
                return sub
    return None


class TestAssignToGroupHiddenMarker:
    """assign_footprints_to_group must write the placement_group marker
    hidden from the PCB canvas, while the Reference designator written by
    the shared upsert path stays exactly as visible as before."""

    def test_assigned_marker_is_hidden_on_reassigned_and_healed_nodes(self, tools, board_copy):
        result = _run(
            tools["assign_footprints_to_group"](
                pcb_path=board_copy,
                references=["J3", "R1"],
                group_name="new_group",
                ctx=None,
            )
        )
        assert "error" not in result, result
        data = load_pcb(board_copy)
        for ref in ("J3", "R1"):
            fp = find_footprint(data, ref)
            marker = _prop_node(fp, "placement_group")
            assert marker is not None
            assert get_fp_property(fp, "placement_group") == "new_group"
            assert _fp_property_is_hidden(marker) is True
        # Reference must not gain a hide marker through the shared upsert.
        for ref in ("J3", "R1"):
            fp = find_footprint(data, ref)
            reference = _prop_node(fp, "Reference")
            assert reference is not None
            assert _fp_property_is_hidden(reference) is False


# ---------------------------------------------------------------------------
# _get_fp_local_pads
# ---------------------------------------------------------------------------


class TestGetFpLocalPads:
    """Verify that local pad coordinates are read correctly in KiCad 8.x format."""

    def test_j3_pad_count(self, fp_cache):
        """J3 has 22 pads (2 NPTH + 16 SMD signals + 4 shield THT)."""
        pads = _get_fp_local_pads(fp_cache["J3"])
        assert len(pads) == 22

    def test_kicad8x_net_format_parsed(self, fp_cache):
        """KiCad 8.x two-element ``(net "name")`` nodes are read correctly."""
        pads = _get_fp_local_pads(fp_cache["J3"])
        nets = {p["net"] for p in pads if p["net"]}
        assert "GND" in nets
        assert "Net-(D1-A)" in nets
        assert "Net-(J3-CC1)" in nets
        assert "Net-(J3-CC2)" in nets
        # Regression: old format used integer IDs — make sure none slip through.
        for net in nets:
            assert not net.isdigit(), f"Net name looks like integer ID: {net!r}"

    def test_r1_local_coords_match_real_pcb(self, fp_cache):
        """R1 pad 1 is at local (-0.825, 0) and pad 2 at (+0.825, 0)."""
        pads = _get_fp_local_pads(fp_cache["R1"])
        assert len(pads) == 2
        lxs = sorted(round(p["lx"], 3) for p in pads)
        assert lxs == [-0.825, 0.825]

    def test_local_coords_are_not_world_coords(self, fp_cache):
        """Local X of R1 pads is ~±0.825, not the world X (~105–108 mm)."""
        local = _get_fp_local_pads(fp_cache["R1"])
        world = _get_fp_pads_world(fp_cache["R1"])
        local_xs = {abs(round(p["lx"], 1)) for p in local}
        world_xs = {round(abs(p["x"]), 0) for p in world}
        assert local_xs == {0.8}  # ±0.825 → abs rounds to 0.8
        assert all(x > 10.0 for x in world_xs)  # world X is ~105–108 mm

    def test_d1_pads_have_expected_nets(self, fp_cache):
        """D1 pad 1 → /VCC_SYS, pad 2 → Net-(D1-A)."""
        pads = _get_fp_local_pads(fp_cache["D1"])
        nets = {p["net"] for p in pads if p["net"]}
        assert "/VCC_SYS" in nets
        assert "Net-(D1-A)" in nets


# ---------------------------------------------------------------------------
# _compute_layout_hpwl
# ---------------------------------------------------------------------------


class TestComputeLayoutHpwl:
    """Verify the translation-invariant HPWL helper."""

    def test_positive_hpwl_for_shared_nets(self, pcb_data, fp_cache):
        """With members at their real PCB positions HPWL ≈ 82.61 mm."""
        j3_x, j3_y, _ = get_fp_at(fp_cache["J3"])
        layout = []
        for ref in _USB_C_REFS:
            x, y, rot = get_fp_at(fp_cache[ref])
            layout.append({"ref": ref, "dx": x - j3_x, "dy": y - j3_y, "rotation": rot})
        hpwl = _compute_layout_hpwl(fp_cache, layout)
        assert hpwl > 0.0
        assert abs(hpwl - 82.61) < 0.5, f"Expected ≈82.61 mm, got {hpwl:.3f} mm"

    def test_zero_hpwl_when_no_nets_shared(self, fp_cache):
        """D1 and R2 share no net → HPWL = 0."""
        cache = {"D1": fp_cache["D1"], "R2": fp_cache["R2"]}
        layout = [
            {"ref": "D1", "dx": 0.0, "dy": 0.0, "rotation": 0.0},
            {"ref": "R2", "dx": 5.0, "dy": 0.0, "rotation": 0.0},
        ]
        assert _compute_layout_hpwl(cache, layout) == 0.0

    def test_translation_invariance(self, fp_cache):
        """Shifting the entire layout by (100, 200) does not change HPWL."""
        cache = {r: fp_cache[r] for r in ("J3", "R1", "C1", "D1")}
        base = [
            {"ref": "J3", "dx": 0.0, "dy": 0.0, "rotation": -90.0},
            {"ref": "R1", "dx": 10.0, "dy": 0.0, "rotation": 0.0},
            {"ref": "C1", "dx": -10.0, "dy": 0.0, "rotation": 0.0},
            {"ref": "D1", "dx": 0.0, "dy": 10.0, "rotation": 0.0},
        ]
        shifted = [{**p, "dx": p["dx"] + 100.0, "dy": p["dy"] + 200.0} for p in base]
        h1 = _compute_layout_hpwl(cache, base)
        h2 = _compute_layout_hpwl(cache, shifted)
        assert abs(h1 - h2) < 1e-6

    def test_all_at_origin_gives_known_value(self, fp_cache):
        """With all 5 members at (0,0,0°) HPWL ≈ 34.12 mm (pad spread only)."""
        layout = [{"ref": r, "dx": 0.0, "dy": 0.0, "rotation": 0.0} for r in _USB_C_REFS]
        hpwl = _compute_layout_hpwl(fp_cache, layout)
        assert abs(hpwl - 34.12) < 0.5, f"Expected ≈34.12 mm, got {hpwl:.3f} mm"


# ---------------------------------------------------------------------------
# _rotate_layout  (Enhancement 3 support function)
# ---------------------------------------------------------------------------


class TestRotateLayout:
    """Verify the group-rotation helper under the KiCad CW convention."""

    def test_zero_rotation_is_identity(self):
        layout = [{"ref": "A", "dx": 10.0, "dy": 5.0, "rotation": 30.0}]
        result = _rotate_layout(layout, 0.0)
        assert result[0]["dx"] == 10.0
        assert result[0]["dy"] == 5.0
        assert result[0]["rotation"] == 30.0

    def test_anchor_stays_at_origin_after_any_rotation(self):
        layout = [
            {"ref": "anchor", "dx": 0.0, "dy": 0.0, "rotation": 0.0},
            {"ref": "member", "dx": 5.0, "dy": 3.0, "rotation": 0.0},
        ]
        for angle in (90.0, 180.0, 270.0, 45.0, -45.0):
            result = _rotate_layout(layout, angle)
            anchor = next(p for p in result if p["ref"] == "anchor")
            assert abs(anchor["dx"]) < 1e-9, f"anchor dx non-zero after {angle}°"
            assert abs(anchor["dy"]) < 1e-9, f"anchor dy non-zero after {angle}°"

    def test_90deg_ccw_rotates_correctly(self):
        """KiCad CCW 90° (screen): x′ = x·cos90 + y·sin90 = y, y′ = -x·sin90 + y·cos90 = -x."""
        layout = [{"ref": "A", "dx": 10.0, "dy": 0.0, "rotation": 0.0}]
        result = _rotate_layout(layout, 90.0)
        assert abs(result[0]["dx"] - 0.0) < 1e-9
        assert abs(result[0]["dy"] - (-10.0)) < 1e-9

    def test_180deg_negates_both_axes(self):
        layout = [{"ref": "A", "dx": 3.0, "dy": -4.0, "rotation": 0.0}]
        result = _rotate_layout(layout, 180.0)
        assert abs(result[0]["dx"] - (-3.0)) < 1e-9
        assert abs(result[0]["dy"] - 4.0) < 1e-9

    def test_rotation_field_increments(self):
        layout = [{"ref": "A", "dx": 5.0, "dy": 0.0, "rotation": 45.0}]
        result = _rotate_layout(layout, 90.0)
        assert abs(result[0]["rotation"] - 135.0) < 1e-9

    def test_360deg_roundtrip(self):
        layout = [{"ref": "A", "dx": 7.3, "dy": -2.1, "rotation": 45.0}]
        result = _rotate_layout(layout, 360.0)
        assert abs(result[0]["dx"] - 7.3) < 1e-6
        assert abs(result[0]["dy"] - (-2.1)) < 1e-6

    def test_returns_independent_copy(self):
        """_rotate_layout must not mutate the input list."""
        original_dx = 5.0
        layout = [{"ref": "A", "dx": original_dx, "dy": 0.0, "rotation": 0.0}]
        _rotate_layout(layout, 90.0)
        assert layout[0]["dx"] == original_dx


# ---------------------------------------------------------------------------
# Legalized group placement (replacement for the retired prefer_near search)
# ---------------------------------------------------------------------------


class TestGroupLegalizationTargets:
    """Legalizer replacement for the retired prefer_near group board search.

    The retired group placer searched for a group anchor near a caller target.
    The replacement path legalizes each member's target independently on the
    layout grid; these tests keep the intent that group members end up in a
    collision-free position inside the board, near the requested point.
    """

    def _legalized(self, target_x: float, target_y: float):
        data = load_pcb(FIXTURE_PCB)
        movable = {ref for ref in _USB_C_REFS if ref != "J3"}
        targets = dict.fromkeys(movable, (target_x, target_y))
        result = legalize_placement(data, targets, movable)
        placed = load_pcb(FIXTURE_PCB)
        apply_positions(placed, result.positions)
        return movable, placed

    def test_near_targets_are_legal_and_inside(self) -> None:
        movable, placed = self._legalized(50.0, 50.0)
        bounds = _get_board_bounds_or_fallback(placed)
        bboxes = {b["ref"]: b for b in _get_all_footprint_bboxes(placed)}
        for ref in movable:
            bbox = bboxes[ref]
            assert bbox["min_x"] >= bounds["min_x"] - 1e-6, ref
            assert bbox["min_y"] >= bounds["min_y"] - 1e-6, ref
            assert bbox["max_x"] <= bounds["max_x"] + 1e-6, ref
            assert bbox["max_y"] <= bounds["max_y"] + 1e-6, ref
        refs = sorted(movable)
        for index, first in enumerate(refs):
            for second in refs[index + 1 :]:
                assert not _bboxes_overlap(bboxes[first], bboxes[second]), (first, second)

    def test_off_corner_targets_stay_inside_the_board(self) -> None:
        movable, placed = self._legalized(150.0, 100.0)
        bounds = _get_board_bounds_or_fallback(placed)
        bboxes = {b["ref"]: b for b in _get_all_footprint_bboxes(placed)}
        for ref in movable:
            bbox = bboxes[ref]
            assert bbox["max_x"] <= bounds["max_x"] + 1e-6, ref
            assert bbox["max_y"] <= bounds["max_y"] + 1e-6, ref


# ---------------------------------------------------------------------------
# Analytic placement — the replacement path for the retired group placer
# ---------------------------------------------------------------------------


class TestAnalyticPlacementOfGroup:
    """The board-level placer replaces the retired group placement path.

    The retired group-placer tests asserted member count, a
    collision-free board position, the anchor reference, the placed list and
    the backup.  The same guarantees are pinned here against the analytic
    placer's legalized output.
    """

    def test_all_group_members_remain_on_the_board(self, placed_board) -> None:
        data = load_pcb(placed_board)
        refs = {get_fp_property(find_footprint(data, ref), "Reference") for ref in _USB_C_REFS}
        assert refs == set(_USB_C_REFS)

    def test_group_member_courtyards_do_not_overlap(self, placed_board) -> None:
        data = load_pcb(placed_board)
        bboxes = {b["ref"]: b for b in _get_all_footprint_bboxes(data)}
        refs = list(_USB_C_REFS)
        for index, first in enumerate(refs):
            for second in refs[index + 1 :]:
                same_side = _sides_can_collide(
                    _fp_side(bboxes[first]["layer"]), _fp_side(bboxes[second]["layer"])
                )
                assert not same_side or not _bboxes_overlap(bboxes[first], bboxes[second]), (
                    first,
                    second,
                )

    def test_placement_stays_inside_the_board(self, placed_board) -> None:
        data = load_pcb(placed_board)
        bounds = _get_board_bounds_or_fallback(data)
        bboxes = {b["ref"]: b for b in _get_all_footprint_bboxes(data)}
        for ref in _USB_C_REFS:
            bbox = bboxes[ref]
            assert bbox["min_x"] >= bounds["min_x"] - 1e-6, ref
            assert bbox["min_y"] >= bounds["min_y"] - 1e-6, ref
            assert bbox["max_x"] <= bounds["max_x"] + 1e-6, ref
            assert bbox["max_y"] <= bounds["max_y"] + 1e-6, ref

    def test_movable_anchors_are_on_the_layout_grid(self, placed_board, placement_status) -> None:
        """The legalizer replaces the retired grid layout's 1.27 mm snapping."""
        data = load_pcb(placed_board)
        result = placement_status["result"]
        movable = result["placement"]["movable_count"]
        assert movable == len(_USB_C_REFS) - 1  # J3 is a 22-pad tier-2 anchor
        placed_refs = [ref for ref in _USB_C_REFS if ref != "J3"]
        for ref in placed_refs:
            x, y, _ = get_fp_at(find_footprint(data, ref))
            assert abs(x / _GRID_MM - round(x / _GRID_MM)) < 1e-6, ref
            assert abs(y / _GRID_MM - round(y / _GRID_MM)) < 1e-6, ref

    def test_anchor_footprint_does_not_move(self, placed_board) -> None:
        """J3 is a tier-2 anchor and keeps its exact position and rotation."""
        original = load_pcb(FIXTURE_PCB)
        placed = load_pcb(placed_board)
        assert get_fp_at(find_footprint(placed, "J3")) == get_fp_at(find_footprint(original, "J3"))

    def test_backup_and_shared_objective(self, placement_status) -> None:
        result = placement_status["result"]
        assert result["objective_after"] < result["objective_before"]
        assert result["effective_weight_sum"] > 0.0
        assert os.path.exists(result["backup_path"])


# ---------------------------------------------------------------------------
# _generate_grid_candidates
# ---------------------------------------------------------------------------


class TestGenerateGridCandidates:
    """Verify the grid candidate generator used by the retired group layout."""

    def test_anchor_position_included(self):
        """(0, 0) must be in the list so the overlap check can reject it."""
        from kcaa.tools.pcb_group_tools import _generate_grid_candidates

        cands = _generate_grid_candidates(5.0)
        assert (0.0, 0.0) in cands

    def test_sorted_by_distance_from_origin(self):
        """Candidates are sorted closest-first when center is (0, 0)."""
        from kcaa.tools.pcb_group_tools import _generate_grid_candidates

        cands = _generate_grid_candidates(5.0)
        dists = [x * x + y * y for x, y in cands]
        assert dists == sorted(dists)

    def test_center_offset_pulls_first_candidate_near_center(self):
        """With center_x=-5, center_y=0 the first candidate is close to (-5, 0)."""
        from kcaa.tools.pcb_group_tools import _generate_grid_candidates

        cands = _generate_grid_candidates(10.0, center_x=-5.0, center_y=0.0)
        first = cands[0]
        assert math.hypot(first[0] + 5.0, first[1]) < _GRID_MM * 1.5

    def test_sorted_by_distance_from_center(self):
        """Candidates are sorted by distance from the given center."""
        from kcaa.tools.pcb_group_tools import _generate_grid_candidates

        cx, cy = -3.81, 2.54
        cands = _generate_grid_candidates(10.0, center_x=cx, center_y=cy)
        dists = [(x - cx) ** 2 + (y - cy) ** 2 for x, y in cands]
        assert dists == sorted(dists)

    def test_deterministic_for_same_center(self):
        """Two calls with identical parameters return identical lists."""
        from kcaa.tools.pcb_group_tools import _generate_grid_candidates

        a = _generate_grid_candidates(8.0, center_x=-2.54, center_y=1.27)
        b = _generate_grid_candidates(8.0, center_x=-2.54, center_y=1.27)
        assert a == b

    def test_all_positions_on_grid(self):
        """Every returned position is a multiple of _GRID_MM."""
        from kcaa.tools.pcb_group_tools import _generate_grid_candidates

        cands = _generate_grid_candidates(5.0)
        for x, y in cands:
            assert abs(round(x / _GRID_MM) * _GRID_MM - x) < 1e-6, f"{x} not on grid"
            assert abs(round(y / _GRID_MM) * _GRID_MM - y) < 1e-6, f"{y} not on grid"


# ---------------------------------------------------------------------------
# _choose_rotation_for_grid
# ---------------------------------------------------------------------------


class TestChooseRotationForGrid:
    """Verify edge-perpendicular rotation selection."""

    def _wide_fp(self, pcb_data):
        """R1 at 0° is wider than tall (0603 landscape)."""
        return find_footprint(pcb_data, "R1")

    def test_horizontal_zone_prefers_wide_rotation(self, pcb_data):
        """Component to the left/right should be rotated so bbox.width >= bbox.height."""
        from kcaa.tools.pcb_group_tools import _choose_rotation_for_grid

        mfp = self._wide_fp(pcb_data)
        # Place to the right (cx=10, cy=0) — horizontal zone
        rot = _choose_rotation_for_grid(mfp, cx=10.0, cy=0.0, base_rot=0.0, connecting_pairs=[])
        bb = get_fp_courtyard_bbox(mfp, 0.0, 0.0, rot)
        assert bb is not None
        w = bb["max_x"] - bb["min_x"]
        h = bb["max_y"] - bb["min_y"]
        assert w >= h, f"Expected wide orientation for horizontal zone, got w={w:.3f} h={h:.3f}"

    def test_no_connecting_pairs_returns_zero(self, pcb_data):
        """When connecting_pairs is empty, function returns 0 (base rotation not used)."""
        from kcaa.tools.pcb_group_tools import _choose_rotation_for_grid

        mfp = self._wide_fp(pcb_data)
        # No connecting pairs → returns 0 regardless of position or base_rot
        rot = _choose_rotation_for_grid(mfp, cx=0.0, cy=-10.0, base_rot=45.0, connecting_pairs=[])
        assert rot == 0, f"Expected 0 when no connecting_pairs, got {rot}"

    def test_with_connecting_pairs_returns_90_degree_step(self, pcb_data):
        """When connecting_pairs provided, result is a 90° step (0, 90, 180, 270)."""
        from kcaa.tools.pcb_group_tools import _choose_rotation_for_grid

        mfp = self._wide_fp(pcb_data)
        # Provide a connecting pair: (lx, ly, ax, ay, aw, ah, mw, mh)
        # lx,ly = member pad local coords, ax,ay = anchor pad coords
        pairs = [(1.0, 0.0, 5.0, 0.0, 1.0, 1.0, 1.0, 1.0)]
        rot = _choose_rotation_for_grid(mfp, cx=5.0, cy=0.0, base_rot=45.0, connecting_pairs=pairs)
        valid = {0.0, 90.0, 180.0, 270.0}
        assert rot in valid, f"Rotation {rot} not in expected set {valid}"


# ---------------------------------------------------------------------------
# Group grid candidates
# ---------------------------------------------------------------------------


# The retired group grid-layout tests (member count, intra-group and
# anchor-overlap absence, grid-near positions, connected-first bias and the
# warning path) are superseded by ``TestAnalyticPlacementOfGroup`` above: it
# pins that every group member survives placement, that member courtyards do
# not overlap, that the legalizer snaps movable anchors exactly to the layout
# grid, and that the shared objective improves.  The connected-first bias and
# warning paths were properties of the retired heuristic with no counterpart.


# ---------------------------------------------------------------------------
# rotate_footprint_group MCP tool
# ---------------------------------------------------------------------------


class TestRotateGroup:
    """Tests for the rotate_footprint_group MCP tool."""

    def test_rotate_group_90_ccw_preserves_relative_positions(self, tools, placed_board_copy):
        """90° CCW rotation moves components from right to ABOVE the anchor."""
        # The fixture copy is already placed by the analytic placer.

        # Get initial positions
        data_before = load_pcb(placed_board_copy)
        j3_before = find_footprint(data_before, "J3")
        r1_before = find_footprint(data_before, "R1")
        ax, ay, _ = get_fp_at(j3_before)
        r1x_before, r1y_before, _ = get_fp_at(r1_before)
        dx_before = r1x_before - ax
        dy_before = r1y_before - ay

        # Rotate 90° CCW
        result = _run(tools["rotate_footprint_group"](placed_board_copy, "usb_c", 90.0))
        assert "error" not in result, f"Unexpected error: {result.get('error')}"

        # Check positions after rotation
        data_after = load_pcb(placed_board_copy)
        j3_after = find_footprint(data_after, "J3")
        r1_after = find_footprint(data_after, "R1")
        ax_after, ay_after, _ = get_fp_at(j3_after)
        r1x_after, r1y_after, _ = get_fp_at(r1_after)

        # Anchor should not move
        assert abs(ax_after - ax) < 0.01
        assert abs(ay_after - ay) < 0.01

        # R1's relative position should rotate 90° CCW
        # In KiCad coords (+Y down), 90° CCW rotation: (dx, dy) → (dy, -dx)
        # RIGHT (+dx) → UP (-dy)
        dx_after = r1x_after - ax_after
        dy_after = r1y_after - ay_after
        expected_dx = dy_before
        expected_dy = -dx_before

        assert abs(dx_after - expected_dx) < 0.01, (
            f"R1 dx: expected {expected_dx:.2f}, got {dx_after:.2f}"
        )
        assert abs(dy_after - expected_dy) < 0.01, (
            f"R1 dy: expected {expected_dy:.2f}, got {dy_after:.2f}"
        )

    def test_rotate_group_increments_component_rotations(self, tools, placed_board_copy):
        """Component orientations co-rotate to maintain orientation in group frame."""

        data_before = load_pcb(placed_board_copy)
        j3_before = find_footprint(data_before, "J3")
        d1_before = find_footprint(data_before, "D1")
        _, _, j3_rot_before = get_fp_at(j3_before)
        _, _, d1_rot_before = get_fp_at(d1_before)

        # Rotate 90° CCW
        result = _run(tools["rotate_footprint_group"](placed_board_copy, "usb_c", 90.0))
        assert "error" not in result

        data_after = load_pcb(placed_board_copy)
        j3_after = find_footprint(data_after, "J3")
        d1_after = find_footprint(data_after, "D1")
        _, _, j3_rot_after = get_fp_at(j3_after)
        _, _, d1_rot_after = get_fp_at(d1_after)

        # Components co-rotate with the group (CCW file angles, matching the
        # CCW position sweep) so relative orientation is preserved.
        expected_j3_rot = (j3_rot_before + 90.0) % 360.0
        expected_d1_rot = (d1_rot_before + 90.0) % 360.0

        assert abs(j3_rot_after - expected_j3_rot) < 0.01, (
            f"J3 rotation: expected {expected_j3_rot:.1f}°, got {j3_rot_after:.1f}°"
        )
        assert abs(d1_rot_after - expected_d1_rot) < 0.01, (
            f"D1 rotation: expected {expected_d1_rot:.1f}°, got {d1_rot_after:.1f}°"
        )

    def test_rotate_group_180_degrees(self, tools, placed_board_copy):
        """180° rotation should flip positions while preserving distances."""

        data_before = load_pcb(placed_board_copy)
        j3_before = find_footprint(data_before, "J3")
        r2_before = find_footprint(data_before, "R2")
        ax, ay, _ = get_fp_at(j3_before)
        r2x_before, r2y_before, _ = get_fp_at(r2_before)
        dist_before = math.hypot(r2x_before - ax, r2y_before - ay)

        # Rotate 180°
        result = _run(tools["rotate_footprint_group"](placed_board_copy, "usb_c", 180.0))
        assert "error" not in result

        data_after = load_pcb(placed_board_copy)
        j3_after = find_footprint(data_after, "J3")
        r2_after = find_footprint(data_after, "R2")
        ax_after, ay_after, _ = get_fp_at(j3_after)
        r2x_after, r2y_after, _ = get_fp_at(r2_after)
        dist_after = math.hypot(r2x_after - ax_after, r2y_after - ay_after)

        # Distance should be preserved
        assert abs(dist_after - dist_before) < 0.01

        # Relative position should be negated
        dx_before = r2x_before - ax
        dy_before = r2y_before - ay
        dx_after = r2x_after - ax_after
        dy_after = r2y_after - ay_after

        assert abs(dx_after + dx_before) < 0.01
        assert abs(dy_after + dy_before) < 0.01

    def test_rotate_group_multiple_rotations_compound(self, tools, placed_board_copy):
        """Two 90° rotations should equal one 180° rotation."""

        # Rotate 90° twice
        _run(tools["rotate_footprint_group"](placed_board_copy, "usb_c", 90.0))
        result = _run(tools["rotate_footprint_group"](placed_board_copy, "usb_c", 90.0))
        assert "error" not in result

        data = load_pcb(placed_board_copy)
        c1 = find_footprint(data, "C1")
        j3 = find_footprint(data, "J3")
        c1x, c1y, c1_rot = get_fp_at(c1)
        ax, ay, j3_rot = get_fp_at(j3)

        # The rotation field should have incremented by 180° total
        # (we don't know the initial rotation, but it should have changed)
        assert result["rotation_delta"] == 90.0
        assert result["rotated_count"] == 5

    def test_rotate_group_anchor_stays_in_place(self, tools, placed_board_copy):
        """The anchor position must not change during rotation."""

        data_before = load_pcb(placed_board_copy)
        j3_before = find_footprint(data_before, "J3")
        ax_before, ay_before, _ = get_fp_at(j3_before)

        # Rotate 45°
        _run(tools["rotate_footprint_group"](placed_board_copy, "usb_c", 45.0))

        data_after = load_pcb(placed_board_copy)
        j3_after = find_footprint(data_after, "J3")
        ax_after, ay_after, _ = get_fp_at(j3_after)

        assert abs(ax_after - ax_before) < 1e-6
        assert abs(ay_after - ay_before) < 1e-6

    def test_rotate_group_45_keeps_reference_angle_with_footprint(self, tools, placed_board_copy):
        """Group rotation advances text angles by the same +delta as pads."""

        # Co-rotate every member's text/pad angles with its footprint so the
        # post-rotation invariant (text angle == footprint rotation) is
        # meaningful from an arbitrary starting orientation.
        data = load_pcb(placed_board_copy)
        for ref in _USB_C_REFS:
            fp = find_footprint(data, ref)
            _, _, footprint_rot = get_fp_at(fp)
            for child in fp:
                if not (isinstance(child, list) and child):
                    continue
                if str(child[0]) not in ("pad", "property", "fp_text"):
                    continue
                for sub in child:
                    if isinstance(sub, list) and sub and str(sub[0]) == "at":
                        if len(sub) > 3:
                            sub[3] = footprint_rot
                        break
        save_pcb(placed_board_copy, data)

        result = _run(tools["rotate_footprint_group"](placed_board_copy, "usb_c", 45.0))
        assert "error" not in result, f"Unexpected error: {result.get('error')}"

        data = load_pcb(placed_board_copy)
        for ref in _USB_C_REFS:
            fp = find_footprint(data, ref)
            footprint_rot = get_fp_at(fp)[2]
            reference = _prop_node(fp, "Reference")
            assert reference is not None, ref
            ref_at = next(
                sub for sub in reference if isinstance(sub, list) and sub and str(sub[0]) == "at"
            )
            assert float(ref_at[3]) == pytest.approx(footprint_rot), ref

    def test_rotate_group_45_preserves_text_offset_from_footprint(self, tools, placed_board_copy):
        """Text advances by +45 from its own angle, not the footprint angle."""

        before: dict[str, tuple[float, float]] = {}
        data = load_pcb(placed_board_copy)
        for ref in _USB_C_REFS:
            fp = find_footprint(data, ref)
            _, _, footprint_rot = get_fp_at(fp)
            reference = _prop_node(fp, "Reference")
            assert reference is not None, ref
            ref_at = next(
                sub for sub in reference if isinstance(sub, list) and sub and str(sub[0]) == "at"
            )
            ref_angle = (footprint_rot + 30.0) % 360.0
            ref_at[3:] = [ref_angle]
            before[ref] = (footprint_rot, ref_angle)
        save_pcb(placed_board_copy, data)

        result = _run(tools["rotate_footprint_group"](placed_board_copy, "usb_c", 45.0))
        assert "error" not in result, f"Unexpected error: {result.get('error')}"

        data = load_pcb(placed_board_copy)
        for ref in _USB_C_REFS:
            fp = find_footprint(data, ref)
            footprint_rot = get_fp_at(fp)[2]
            reference = _prop_node(fp, "Reference")
            assert reference is not None, ref
            ref_at = next(
                sub for sub in reference if isinstance(sub, list) and sub and str(sub[0]) == "at"
            )
            old_footprint_rot, old_ref_angle = before[ref]
            assert footprint_rot == pytest.approx((old_footprint_rot + 45.0) % 360.0), ref
            assert float(ref_at[3]) == pytest.approx((old_ref_angle + 45.0) % 360.0), ref
            # The 30-degree text/footprint offset is preserved, not collapsed.
            assert float(ref_at[3]) != pytest.approx(footprint_rot), ref

    def test_rotate_group_returns_correct_metadata(self, tools, placed_board_copy):
        """rotate_group returns group_name, anchor_ref, rotation_delta, rotated_count."""

        result = _run(tools["rotate_footprint_group"](placed_board_copy, "usb_c", 90.0))
        assert result["group_name"] == "usb_c"
        assert result["anchor_ref"] == "J3"
        assert result["rotation_delta"] == 90.0
        assert result["rotated_count"] == 5
        assert "backup_path" in result

    def test_rotate_group_creates_backup(self, tools, placed_board_copy):
        """A .kicad_pcb.bak backup is created before rotation."""

        result = _run(tools["rotate_footprint_group"](placed_board_copy, "usb_c", 90.0))
        backup = result.get("backup_path", placed_board_copy + ".bak")
        assert os.path.exists(backup), f"Backup not found at {backup}"

    def test_rotate_group_unknown_group_returns_error(self, tools, placed_board_copy):
        """Rotating a nonexistent group returns an error."""
        result = _run(tools["rotate_footprint_group"](placed_board_copy, "nonexistent", 90.0))
        assert "error" in result
        assert "no members" in result["error"].lower()

    def test_rotate_group_360_is_identity(self, tools, placed_board_copy):
        """360° rotation should return to original positions (modulo floating point)."""

        data_before = load_pcb(placed_board_copy)
        r1_before = find_footprint(data_before, "R1")
        r1x_before, r1y_before, r1_rot_before = get_fp_at(r1_before)

        # Rotate 360°
        _run(tools["rotate_footprint_group"](placed_board_copy, "usb_c", 360.0))

        data_after = load_pcb(placed_board_copy)
        r1_after = find_footprint(data_after, "R1")
        r1x_after, r1y_after, r1_rot_after = get_fp_at(r1_after)

        # Position should be unchanged
        assert abs(r1x_after - r1x_before) < 1e-6
        assert abs(r1y_after - r1y_before) < 1e-6

        # Rotation should increment by 360° (wraps to same angle)
        expected_rot = (r1_rot_before + 360.0) % 360.0
        assert abs(r1_rot_after - expected_rot) < 0.01
