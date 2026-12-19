"""Pin the B-side mirror semantics against KiCad 10.0.6 ground truth.

Ground truth channel (issue #431, docs/pcb-b-side-mirror-verification.md):
``kicad-cli pcb export ipcd356`` (0.1 mil = 0.00254 mm quantisation, Y up) for
pad positions and ``kicad-cli pcb export gerbers --layers <layer>`` (4.6
format, Y up) for courtyards.  Exported coordinates are converted with
``x_mm = X * 0.00254`` / ``y_mm = -Y * 0.00254`` (IPC) and
``x_mm = X / 1e6`` / ``y_mm = -Y / 1e6`` (Gerber).  ``TOL`` covers the IPC
quantisation noise, so assertions pin the nominal geometry, never the
quantised export value.

Fixture: a synthetic 40 x 40 mm board whose six footprints are all on F.Cu;
J1 has an asymmetric three-pad connector footprint with an L-shaped courtyard
and an inner-copper graphic, and R3 is rotated 90 deg.  The committed file is
KiCad 10 native output, using the ``(net "name")`` pad form.

The flip under test is the storage transform (local y negate, footprint
``(180 - rot) % 360``, pad angle ``(180 - a) % 360``, layer token mirrored
across the stack position).  Consumers (courtyard bbox, pad world coordinates,
analytic cells, legalizer, objective) apply a pure rotation to those stored
coordinates, so their B-side output must equal KiCad's own export.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import shutil
import time

import pytest

from kcaa.placement.analytic import _build_cells, apply_positions
from kcaa.placement.legalizer import _read_items, legalize_placement
from kcaa.placement.objective import decap_proximity_mm, hpwl_mm
from kcaa.placement.planner import plan_placement
from kcaa.tools.pcb_placement_helpers import _get_fp_pads_world, find_collisions
from kcaa.utils.pcb_board_utils import get_fp_courtyard_bbox
from kcaa.utils.pcb_footprint_utils import (
    find_footprint,
    fp_local_to_world,
    get_fp_at,
    get_fp_layer,
)
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

FIXTURE = Path(__file__).parent / "fixtures" / "board_b_side_asym.kicad_pcb"
TOL = 0.005  # mm; IPC-D-356 rounds coordinates to 0.1 mil = 0.00254 mm
B_SIDE_REFS = ("J1", "R2", "R3")
TERMINAL = frozenset({"done", "cancelled", "failed", "conflict"})


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.pcb_placement_tools import register_pcb_placement_tools

    mock = _MockMCP()
    register_pcb_placement_tools(mock)
    return mock.tools


def _get_query_tools() -> dict:
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def tools() -> dict:
    return _get_tools()


@pytest.fixture(scope="module")
def query_tools() -> dict:
    return _get_query_tools()


@pytest.fixture
def board_copy(tmp_path: Path) -> Path:
    dest = tmp_path / "board_b_side_asym.kicad_pcb"
    shutil.copy(FIXTURE, dest)
    return dest


@pytest.fixture
def flipped_board(tools: dict, board_copy: Path) -> Path:
    """Copy of the fixture with J1, R2 and R3 flipped to B.Cu."""
    for reference in B_SIDE_REFS:
        result = _run(
            tools["flip_footprint"](pcb_path=str(board_copy), reference=reference, ctx=None)
        )
        assert "error" not in result, result
    return board_copy


def _child(node: list, name: str) -> list | None:
    for sub in node:
        if isinstance(sub, list) and sub and _sym(sub[0]) == name:
            return sub
    return None


def _stored_pad_ats(fp_node: list) -> list[tuple[float, float, float]]:
    ats = []
    for sub in fp_node:
        if not (isinstance(sub, list) and sub and _sym(sub[0]) == "pad"):
            continue
        at = _child(sub, "at")
        assert at is not None
        angle = float(at[3]) if len(at) > 3 else 0.0
        ats.append((float(at[1]), float(at[2]), angle))
    return ats


def _layer_tokens(node: list) -> list[str]:
    tokens: list[str] = []

    def walk(item: list) -> None:
        if item and _sym(item[0]) == "layer" and len(item) > 1:
            tokens.append(str(item[1]))
        for sub in item:
            if isinstance(sub, list):
                walk(sub)

    walk(node)
    return tokens


def _pad_layers(fp_node: list) -> list[list[str]]:
    layers = []
    for sub in fp_node:
        if not (isinstance(sub, list) and sub and _sym(sub[0]) == "pad"):
            continue
        node = _child(sub, "layers")
        assert node is not None
        layers.append([str(token) for token in node[1:]])
    return layers


def _courtyard_local_points(fp_node: list) -> set[tuple[float, float]]:
    points: set[tuple[float, float]] = set()
    for sub in fp_node:
        if not (isinstance(sub, list) and sub and _sym(sub[0]) in ("fp_line", "fp_rect")):
            continue
        layer = _child(sub, "layer")
        if layer is None or not str(layer[1]).endswith(".CrtYd"):
            continue
        start = _child(sub, "start")
        end = _child(sub, "end")
        assert start is not None and end is not None
        start_xy = (float(start[1]), float(start[2]))
        end_xy = (float(end[1]), float(end[2]))
        points |= {start_xy, end_xy}
        if _sym(sub[0]) == "fp_rect":
            points |= {
                (start_xy[0], end_xy[1]),
                (end_xy[0], start_xy[1]),
            }
    return points


def _courtyard_world_vertices(fp_node: list) -> list[tuple[float, float]]:
    x, y, rotation = get_fp_at(fp_node)
    world = (
        fp_local_to_world(x, y, rotation, lx, ly) for lx, ly in _courtyard_local_points(fp_node)
    )
    # Round away float noise before sorting so the vertex set is order-free.
    return sorted({(round(wx, 9), round(wy, 9)) for wx, wy in world})


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def _wait_terminal(tools: dict, job_id: str, timeout: float = 120.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = await tools["get_placement_job_status"](job_id)
        if last.get("state") in TERMINAL:
            return last
        await asyncio.sleep(0.01)
    raise AssertionError(f"placement job {job_id} did not finish; last status {last}")


def _run_job(tools: dict, path: Path, **kwargs) -> dict:
    async def scenario() -> dict:
        start = await tools["start_placement_job"](str(path), **kwargs)
        assert "job_id" in start, start
        return await _wait_terminal(tools, start["job_id"])

    return asyncio.run(scenario())


def test_stored_transform_matches_kicad_flip(tools: dict, flipped_board: Path) -> None:
    """KiCad 10.0.6 ``FOOTPRINT::Flip`` storage: y negate, rot 180-r, layer mirror.

    Ground truth: KiCad's own IPC-D-356/Gerber export of the flipped board,
    plus the storage layout KiCad writes back (``kicad-cli pcb upgrade``).
    """
    data = load_pcb(str(flipped_board))

    j1 = find_footprint(data, "J1")
    assert get_fp_at(j1) == (10.0, 10.0, 180.0)
    assert get_fp_layer(j1) == "B.Cu"
    assert _stored_pad_ats(j1) == [
        (1.0, -2.0, 180.0),
        (-3.0, -1.0, 180.0),
        (2.0, 4.0, 180.0),
    ]
    assert _pad_layers(j1) == [["B.Cu", "B.Mask", "B.Paste"]] * 3
    assert _courtyard_local_points(j1) == {
        (-4.0, 5.0),
        (3.0, 5.0),
        (3.0, -3.0),
        (1.0, -3.0),
        (1.0, -4.0),
        (-4.0, -4.0),
    }
    courtyard_layers = [
        str(layer[1])
        for sub in j1
        if isinstance(sub, list) and sub and _sym(sub[0]) == "fp_line"
        for layer in (_child(sub, "layer"),)
        if layer is not None and str(layer[1]).endswith(".CrtYd")
    ]
    assert courtyard_layers == ["B.CrtYd"] * 6

    # Inner copper mirrors by stack POSITION: In1.Cu (position 1) -> In2.Cu.
    assert "In2.Cu" in _layer_tokens(j1)
    assert "In1.Cu" not in _layer_tokens(j1)

    # A 90 deg footprint keeps 90 deg because (180 - 90) % 360 == 90.
    r3 = find_footprint(data, "R3")
    assert get_fp_at(r3) == (30.0, 10.0, 90.0)

    # Untouched front-side footprints keep their storage.
    u1 = find_footprint(data, "U1")
    assert get_fp_at(u1) == (25.0, 25.0, 0.0)
    assert _stored_pad_ats(u1) == [
        (-2.0, 2.0, 0.0),
        (-2.0, -2.0, 0.0),
        (2.0, 2.0, 0.0),
        (2.0, -2.0, 0.0),
    ]


def test_b_side_pad_world_coordinates_match_kicad(flipped_board: Path) -> None:
    """World pads equal KiCad 10.0.6 IPC-D-356, per pad.

    Reference values come from the exported IPC-D-356 (nominal geometry;
    the export quantises by 0.00254 mm, hence TOL).
    """
    expected = {
        "J1": [(9.0, 12.0, "NET_A"), (13.0, 11.0, "NET_B"), (8.0, 6.0, "NET_A")],
        "U1": [
            (23.0, 27.0, "VCC"),
            (23.0, 23.0, "GND"),
            (27.0, 27.0, "NET_A"),
            (27.0, 23.0, "NET_B"),
        ],
        "C1": [(19.25, 20.0, "VCC"), (20.75, 20.0, "GND")],
        "R1": [(14.25, 10.0, "NET_A"), (15.75, 10.0, "NET_B")],
        "R2": [(15.75, 20.0, "NET_A"), (14.25, 20.0, "NET_B")],
        "R3": [(30.0, 10.75, "NET_A"), (30.0, 9.25, "NET_B")],
    }
    data = load_pcb(str(flipped_board))
    for reference, want in expected.items():
        got = _get_fp_pads_world(find_footprint(data, reference))
        assert len(got) == len(want), reference
        for pad, (x, y, net) in zip(got, want, strict=True):
            assert pad["net"] == net, (reference, pad)
            assert abs(pad["x"] - x) <= TOL, (reference, pad, (x, y))
            assert abs(pad["y"] - y) <= TOL, (reference, pad, (x, y))


def test_b_side_courtyard_matches_kicad_gerber(flipped_board: Path) -> None:
    """B.CrtYd bbox and vertex set equal the KiCad 10.0.6 Gerber export.

    J1 keeps its L-shaped courtyard; the 180 deg rotation plus the mirrored
    local Y moves the notch to x 9-14 instead of x 6-11.  R2/R3 rectangles are
    symmetric under the flip, so only their side changes.
    """
    expected = {
        "J1": (
            (7.0, 5.0, 14.0, 14.0),
            {
                (7.0, 5.0),
                (7.0, 13.0),
                (9.0, 13.0),
                (9.0, 14.0),
                (14.0, 5.0),
                (14.0, 14.0),
            },
        ),
        "R2": (
            (13.5, 19.0, 16.5, 21.0),
            {(13.5, 19.0), (16.5, 19.0), (16.5, 21.0), (13.5, 21.0)},
        ),
        "R3": (
            (29.0, 8.5, 31.0, 11.5),
            {(31.0, 8.5), (31.0, 11.5), (29.0, 8.5), (29.0, 11.5)},
        ),
    }
    data = load_pcb(str(flipped_board))
    for reference, (bbox, vertices) in expected.items():
        fp = find_footprint(data, reference)
        x, y, rotation = get_fp_at(fp)
        got = get_fp_courtyard_bbox(fp, x, y, rotation)
        assert got is not None
        assert abs(got["min_x"] - bbox[0]) <= TOL
        assert abs(got["min_y"] - bbox[1]) <= TOL
        assert abs(got["max_x"] - bbox[2]) <= TOL
        assert abs(got["max_y"] - bbox[3]) <= TOL
        assert _courtyard_world_vertices(fp) == sorted(vertices), reference


def test_b_side_analytic_and_legalizer_consume_mirrored_offsets(flipped_board: Path) -> None:
    """Analytic pad offsets and legalizer courtyard offsets use the mirrored storage.

    KiCad truth: J1 pads are at world (9,12), (13,11), (8,6); the B.CrtYd bbox is
    (7,5)-(14,14).  Relative to the anchor (10,10) that is (-1,2), (3,1),
    (-2,-4) for the pads and (-3,-5,4,4) for the courtyard.
    """
    data = load_pcb(str(flipped_board))

    cells = {cell.reference: cell for cell in _build_cells(data)}
    assert cells["J1"].pads == (
        ("NET_A", -1.0, 2.0),
        ("NET_B", 3.0, 1.0),
        ("NET_A", -2.0, -4.0),
    )
    assert cells["U1"].pads == (
        ("VCC", -2.0, 2.0),
        ("GND", -2.0, -2.0),
        ("NET_A", 2.0, 2.0),
        ("NET_B", 2.0, -2.0),
    )

    items = {item.reference: item for item in _read_items(data)}
    assert items["J1"].offset == (-3.0, -5.0, 4.0, 4.0)
    assert items["J1"].side == "B"
    assert items["R2"].offset == (-1.5, -1.0, 1.5, 1.0)
    assert items["R2"].side == "B"
    assert items["R3"].side == "B"
    assert items["U1"].side == "F"
    assert items["R1"].side == "F"
    assert items["C1"].side == "F"


def test_dry_run_job_reports_kicad_truth_and_leaves_board_bytes(
    tools: dict, flipped_board: Path
) -> None:
    """The job's before-metrics are KiCad truth; dry_run never writes.

    Job metrics come from the same objective implementation
    (``hpwl_mm`` / ``decap_proximity_mm``); reference values below are the
    KiCad 10.0.6 IPC-D-356/Gerber truth for this board, and the after-metrics
    are recomputed from the emitted plan with the shared objective.
    """
    before = _sha256(flipped_board)
    status = _run_job(tools, flipped_board, dry_run=True)

    assert status["state"] == "done", status
    result = status["result"]
    assert result["success"] is True
    assert result["dry_run"] is True
    assert result["metrics_before"] == {
        "hpwl_mm": 89.75,
        # All-default netclasses: the weighted caliber equals the diagnostic.
        "hpwl_weighted_mm": 89.75,
        # Area-fraction caliber (issue #433); the old count was 1.
        "peak_density": 0.86,
        "mean_density": 0.076875,
        "peak_component_count": 1,
        "decap_proximity_mm": 7.941,
    }
    assert result["objective_before"] == 1.5
    assert result["metrics_after"] == {
        "hpwl_mm": 76.68,
        "hpwl_weighted_mm": 76.68,
        "peak_density": 0.8,
        "mean_density": 0.076875,
        "peak_component_count": 1,
        "decap_proximity_mm": 2.242,
    }
    assert result["objective_after"] == 1.189919
    assert _sha256(flipped_board) == before

    plan = plan_placement(load_pcb(str(flipped_board)))
    assert plan.positions == {
        "J1": (10.0, 10.0),
        "U1": (25.0, 25.0),
        "R1": (19.05, 13.97),
        "R2": (15.24, 21.59),
        "C1": (24.13, 29.21),
        "R3": (25.4, 13.97),
    }

    applied = load_pcb(str(flipped_board))
    apply_positions(applied, plan.positions)
    assert round(hpwl_mm(applied), 2) == result["metrics_after"]["hpwl_mm"]
    assert round(decap_proximity_mm(applied), 3) == result["metrics_after"]["decap_proximity_mm"]

    rotations = {
        reference: get_fp_at(find_footprint(applied, reference))[2] for reference in plan.positions
    }
    proposals = [
        (reference, x, y, rotations[reference]) for reference, (x, y) in plan.positions.items()
    ]
    assert find_collisions(applied, proposals) == []


def test_score_placement_reports_kicad_truth(query_tools: dict, flipped_board: Path) -> None:
    """``score_placement`` reports the same HPWL/decap as KiCad's export."""
    flipped = _run(query_tools["score_placement"](pcb_path=str(flipped_board), ctx=None))
    assert flipped["hpwl_mm"] == pytest.approx(89.75, abs=TOL)
    assert flipped["decap_proximity_mm"] == pytest.approx(7.941190087134295, abs=TOL)

    front = _run(query_tools["score_placement"](pcb_path=str(FIXTURE), ctx=None))
    assert front["hpwl_mm"] == pytest.approx(92.75, abs=TOL)
    assert front["decap_proximity_mm"] == pytest.approx(7.941190087134295, abs=TOL)


def test_double_flip_is_identity(tools: dict, board_copy: Path) -> None:
    """KiCad's flip is self-inverse for at/layer/pads/courtyard."""
    original = find_footprint(load_pcb(str(FIXTURE)), "J1")
    original_at = get_fp_at(original)
    original_layer = get_fp_layer(original)
    original_pads = _stored_pad_ats(original)
    original_courtyard = _courtyard_local_points(original)

    for _ in range(2):
        result = _run(tools["flip_footprint"](pcb_path=str(board_copy), reference="J1", ctx=None))
        assert "error" not in result, result

    twice = find_footprint(load_pcb(str(board_copy)), "J1")
    assert get_fp_at(twice) == original_at
    assert get_fp_layer(twice) == original_layer
    assert _stored_pad_ats(twice) == original_pads
    assert _courtyard_local_points(twice) == original_courtyard


def test_renamed_inner_layers_mirror_by_stack_position(tools: dict, tmp_path: Path) -> None:
    """A renamed inner layer mirrors across the stack, not by name.

    The fixture's 4-layer stack is renamed In1.Cu -> GND and In2.Cu -> PWR;
    J1's inner graphic starts on GND.  KiCad's export of the flipped board
    plots it on In2.Cu (user name PWR), at world (12,8)-(8,9).
    """
    renamed = tmp_path / "renamed.kicad_pcb"
    text = FIXTURE.read_text()
    # Layer-table ids are file-format ids (In1.Cu = 4, In2.Cu = 6); rename by
    # name so the rewrite does not depend on the numeric id.
    text = text.replace('"In1.Cu" signal)', '"GND" signal)')
    text = text.replace('"In2.Cu" signal)', '"PWR" signal)')
    text = text.replace('(layer "In1.Cu")', '(layer "GND")')
    renamed.write_text(text)
    assert "In1.Cu" not in renamed.read_text()

    result = _run(tools["flip_footprint"](pcb_path=str(renamed), reference="J1", ctx=None))
    assert "error" not in result, result

    j1 = find_footprint(load_pcb(str(renamed)), "J1")
    tokens = _layer_tokens(j1)
    assert "PWR" in tokens
    assert "GND" not in tokens

    inner = [
        sub
        for sub in j1
        if isinstance(sub, list)
        and sub
        and _sym(sub[0]) == "fp_line"
        and str((_child(sub, "layer") or [None, ""])[1]) == "PWR"
    ]
    assert len(inner) == 1
    x, y, rotation = get_fp_at(j1)
    start = _child(inner[0], "start")
    end = _child(inner[0], "end")
    assert start is not None and end is not None

    def _world(node: list) -> tuple[float, float]:
        world = fp_local_to_world(x, y, rotation, float(node[1]), float(node[2]))
        return (round(world[0], 9), round(world[1], 9))

    assert {_world(start), _world(end)} == {(12.0, 8.0), (8.0, 9.0)}


def test_legalizer_side_matrix_allows_opposite_and_moves_same_side(
    flipped_board: Path,
) -> None:
    """Sides only gate collision: opposite sides may overlap, same side must move.

    Targets are grid-aligned (8 x 1.27 = 10.16 mm) because the legalizer always
    snaps to the 1.27 mm lattice; inside J1's B-side courtyard (7,5)-(14,14).
    """
    data = load_pcb(str(flipped_board))
    movable = {"R1", "R2", "C1", "R3"}
    home = {
        "R1": (15.24, 10.16),
        "R2": (15.24, 20.32),
        "C1": (20.32, 20.32),
        "R3": (30.48, 10.16),
    }

    opposite = legalize_placement(data, {**home, "R1": (10.16, 10.16)}, movable)
    assert opposite.positions["R1"] == (10.16, 10.16)

    same = legalize_placement(data, {**home, "R2": (10.16, 10.16)}, movable)
    assert same.positions["R2"] == (5.08, 10.16)

    j1 = find_footprint(data, "J1")
    j1_x, j1_y, j1_rot = get_fp_at(j1)
    j1_bbox = get_fp_courtyard_bbox(j1, j1_x, j1_y, j1_rot)
    r2 = find_footprint(data, "R2")
    r2_x, r2_y, r2_rot = get_fp_at(r2)
    r2_bbox = get_fp_courtyard_bbox(r2, *same.positions["R2"], r2_rot)
    assert j1_bbox is not None and r2_bbox is not None
    assert (
        r2_bbox["max_x"] <= j1_bbox["min_x"]
        or r2_bbox["min_x"] >= j1_bbox["max_x"]
        or r2_bbox["max_y"] <= j1_bbox["min_y"]
        or r2_bbox["min_y"] >= j1_bbox["max_y"]
    )
