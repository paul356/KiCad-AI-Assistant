"""Tests for editable placement proposals (plan → review/adjust → apply).

Covers the read-only ``pcb_plan_placement`` proposal, the validated
``pcb_apply_placement_plan`` write path (full/subset/override, hard gate,
stale/expired/consumed lifecycle) and the legacy ``start_placement_job``
default dry-run behaviour.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
from pathlib import Path
import shutil
import threading
import time
import types

import pytest
import sexpdata

from kcaa.placement.legalizer import PlacementLegalizationError
from kcaa.placement.objective import ObjectiveWeights
import kcaa.tools.pcb_placement_tools as placement_module
from kcaa.utils.board_locks import route_lock_for
from kcaa.utils.pcb_footprint_utils import find_footprint, get_fp_at
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

PLACEMENT_FIXTURES = Path(__file__).resolve().parent.parent / "placement" / "fixtures"
KEEPOUT_FIXTURE = PLACEMENT_FIXTURES / "board_keepout_L.kicad_pcb"

_PLAN_BOARD = """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
    (gr_rect (start 0 0) (end 40 40)
        (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))
    (footprint "Test:U1"
        (layer "F.Cu")
        (at 10 20)
        (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 1 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 10 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
    )
    (footprint "Test:R1"
        (layer "F.Cu")
        (at 25 10)
        (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 1 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
    )
    (footprint "Test:R2"
        (layer "F.Cu")
        (at 32 30)
        (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 1 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
    )
)
"""

_SIX_DECIMAL_PLAN_BOARD = """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
    (gr_rect (start 0 0) (end 2.540098 10)
        (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))
    (footprint "Test:U1"
        (layer "F.Cu")
        (at 1.270049 1)
        (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -0.4 -0.4) (end 0.4 0.4)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 0.5 0) (size 0.3 0.3) (layers "F.Cu") (net "N2"))
    )
    (footprint "Test:R1"
        (layer "F.Cu")
        (at 1.270049 8)
        (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1.270049 -1.270049) (end 1.270049 1.270049)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at -1.0 0) (size 0.4 0.4) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 1.0 0) (size 0.4 0.4) (layers "F.Cu") (net "N2"))
    )
    (footprint "Test:R2"
        (layer "F.Cu")
        (at 1.270049 5 45.123456)
        (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -0.4 -0.4) (end 0.4 0.4)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at -0.5 0) (size 0.4 0.4) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 0.5 0) (size 0.4 0.4) (layers "F.Cu") (net "N2"))
    )
)
"""

_FIXED_ONLY_BOARD = """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
    (gr_rect (start 0 0) (end 40 40)
        (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))
    (footprint "Test:U1"
        (layer "F.Cu")
        (at 10 20)
        (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 1 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 10 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
    )
)
"""

_EDGE_CLEARANCE_BOARD = """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
    (gr_rect (start 0 0) (end 40 40)
        (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))
    (footprint "Test:J1"
        (layer "F.Cu")
        (at 0.6 35)
        (property "Reference" "J1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -0.4 -0.4) (end 0.4 0.4)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "F.Cu") (net "N3"))
    )
    (footprint "Test:U1"
        (layer "F.Cu")
        (at 10 20)
        (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 1 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 10 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
    )
    (footprint "Test:R1"
        (layer "F.Cu")
        (at 25 10)
        (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 1 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
    )
)
"""

_CUTOUT_PLAN_BOARD = """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
    (gr_rect (start 0 0) (end 40 40)
        (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))
    (gr_rect (start 10 10) (end 20 20)
        (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))
    (footprint "Test:U1"
        (layer "F.Cu")
        (at 5 30)
        (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 1 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 5 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
    )
    (footprint "Test:R1"
        (layer "F.Cu")
        (at 5 5)
        (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
        (fp_rect (start -1 -1) (end 1 1)
            (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
        (pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
    )
)
"""


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def tools() -> dict:
    mock = _MockMCP()
    placement_module.register_pcb_placement_tools(mock)
    return mock.tools


@pytest.fixture()
def board_path(tmp_path: Path) -> Path:
    target = tmp_path / "board.kicad_pcb"
    target.write_text(_PLAN_BOARD, encoding="utf-8")
    return target


def _run(coro):
    return asyncio.run(coro)


def _backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(path.name + ".bak*"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _plan(tools: dict, path: Path, **kwargs) -> dict:
    kwargs.setdefault("iterations", 5)
    kwargs.setdefault("refine", False)
    return _run(tools["pcb_plan_placement"](str(path), **kwargs))


def _moves_by_ref(plan: dict) -> dict[str, dict]:
    return {move["reference"]: move for move in plan["moves"]}


def _node_dump(data: list, reference: str) -> str:
    return sexpdata.dumps(find_footprint(data, reference))


def _footprint_refs(data: list) -> list[str]:
    refs = []
    for node in data:
        if isinstance(node, list) and node and _sym(node[0]) == "footprint":
            for child in node:
                if (
                    isinstance(child, list)
                    and len(child) >= 3
                    and _sym(child[0]) == "property"
                    and _sym(child[1]) == "Reference"
                ):
                    refs.append(_sym(child[2]))
    return sorted(refs)


def _child(node: list, key: str) -> list | None:
    for sub in node:
        if isinstance(sub, list) and sub and _sym(sub[0]) == key:
            return sub
    return None


def _reference_property(node: list) -> list:
    for sub in node:
        if (
            isinstance(sub, list)
            and len(sub) >= 3
            and _sym(sub[0]) == "property"
            and _sym(sub[1]) == "Reference"
        ):
            return sub
    raise AssertionError("Reference property not found")


def _pad_angles(fp_node: list) -> list[float]:
    angles = []
    for sub in fp_node:
        if isinstance(sub, list) and sub and _sym(sub[0]) == "pad":
            at = _child(sub, "at")
            assert at is not None
            angles.append(float(at[3]) if len(at) > 3 else 0.0)
    return angles


def _unfillable_board(tmp_path: Path) -> Path:
    """A copy of the keepout fixture with a keepout covering the board."""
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
    board = tmp_path / "unfillable.kicad_pcb"
    board.write_text(text[:index] + zone + text[index:], encoding="utf-8")
    return board


def _dummy_plan(
    plan_id: str,
    *,
    created_at: float,
    consumed: bool = False,
    in_use: int = 0,
) -> placement_module._PlacementPlan:
    return placement_module._PlacementPlan(
        plan_id=plan_id,
        pcb_path="/tmp/board.kicad_pcb",
        identity=(1, "deadbeef"),
        positions={},
        rotations={},
        movable=frozenset(),
        clearance=0.5,
        weights=ObjectiveWeights(),
        iterations=1,
        locked_refs=(),
        refine=False,
        edge_clearance_mm=None,
        created_at=created_at,
        consumed=consumed,
        in_use=in_use,
    )


def test_plan_is_read_only_and_reports_moves(tools: dict, board_path: Path) -> None:
    """The proposal is read-only and lists one move per movable footprint."""
    original = board_path.read_bytes()
    mtime_ns = board_path.stat().st_mtime_ns

    result = _plan(tools, board_path)

    assert result["success"] is True
    assert result["plan_id"]
    assert result["pcb_path"] == str(board_path)
    assert result["expires_at"] - result["created_at"] == pytest.approx(
        placement_module._PLACEMENT_PLAN_TTL_SECONDS
    )
    assert result["parameters"]["weights"]["hpwl"] == 1.0
    assert result["parameters"]["iterations"] == 5
    assert result["parameters"]["locked_refs"] == []
    assert result["parameters"]["refine"] is False
    assert result["parameters"]["edge_clearance_mm"] is None

    moves = result["moves"]
    assert [move["reference"] for move in moves] == sorted(move["reference"] for move in moves)
    assert len(moves) == result["movable_count"] == 2
    assert {move["reference"] for move in moves} == {"R1", "R2"}  # U1 is fixed

    before_data = load_pcb(str(board_path))
    for move in moves:
        assert set(move) == {"reference", "from", "to", "moved"}
        x, y, rotation = get_fp_at(find_footprint(before_data, move["reference"]))
        assert move["from"] == {
            "x_mm": round(x, 4),
            "y_mm": round(y, 4),
            "rotation_deg": round(rotation, 4),
        }
        assert set(move["to"]) == {"x_mm", "y_mm", "rotation_deg"}
        assert move["moved"] == (move["from"] != move["to"])
    assert result["moved_count"] == sum(1 for move in moves if move["moved"])
    assert result["moved_count"] >= 1

    assert result["objective_before"] is not None
    assert result["objective_after"] is not None
    assert set(result["terms_before"]) == {"hpwl", "density", "decap"}
    assert set(result["terms_after"]) == {"hpwl", "density", "decap"}
    assert "hpwl_weighted_mm" in result["metrics_before"]
    assert "hpwl_weighted_mm" in result["metrics_after"]
    assert set(result["legality"]) == {
        "gate_passed",
        "violations",
        "violation_count",
        "edge_clearance_mm",
        "outline_mode",
    }
    assert result["legality"]["gate_passed"] is True
    assert result["legality"]["edge_clearance_mm"] == 0.5
    assert result["refinement"] is None

    assert board_path.read_bytes() == original
    assert board_path.stat().st_mtime_ns == mtime_ns
    assert _backups(board_path) == []


def test_plan_with_refinement_reports_refinement_block(tools: dict, board_path: Path) -> None:
    """refine=True runs the shared refinement stage and reports its result."""
    result = _run(tools["pcb_plan_placement"](str(board_path), iterations=5))

    assert result["success"] is True
    assert result["parameters"]["refine"] is True
    assert result["refinement"] is not None
    assert result["refinement"]["objective_before"] is not None
    assert result["refinement"]["objective_after"] is not None
    assert all(set(move["to"]) == {"x_mm", "y_mm", "rotation_deg"} for move in result["moves"])
    assert board_path.read_text(encoding="utf-8") == _PLAN_BOARD


def test_full_apply_writes_plan_and_creates_backup(tools: dict, board_path: Path) -> None:
    """Applying the plan moves every movable footprint and creates one .bak."""
    plan = _plan(tools, board_path)
    plan_moves = _moves_by_ref(plan)
    original = board_path.read_bytes()

    result = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path)))

    assert result["success"] is True
    assert result["plan_id"] == plan["plan_id"]
    assert result["pcb_path"] == str(board_path)
    assert result["dry_run"] is False
    assert result["applied_count"] == len(plan_moves)
    assert [entry["reference"] for entry in result["applied"]] == sorted(plan_moves)
    for entry in result["applied"]:
        assert entry["from"] == plan_moves[entry["reference"]]["from"]
        assert entry["to"] == plan_moves[entry["reference"]]["to"]

    saved = load_pcb(str(board_path))
    for ref, move in plan_moves.items():
        x, y, rotation = get_fp_at(find_footprint(saved, ref))
        assert (round(x, 4), round(y, 4), round(rotation, 4)) == (
            move["to"]["x_mm"],
            move["to"]["y_mm"],
            move["to"]["rotation_deg"],
        )

    assert result["backup_path"] == f"{board_path}.bak"
    assert Path(result["backup_path"]).read_bytes() == original
    assert result["objective_before"] == plan["objective_before"]
    assert result["objective_after"] is not None
    assert result["terms_before"] == plan["terms_before"]
    assert result["metrics_before"] == plan["metrics_before"]
    assert set(result["terms_after"]) == {"hpwl", "density", "decap"}
    assert "hpwl_weighted_mm" in result["metrics_after"]
    assert result["legality"]["gate_passed"] is True


def test_subset_apply_leaves_unselected_footprints_byte_identical(
    tools: dict, board_path: Path
) -> None:
    """refs applies only the selected references; all other nodes stay unchanged."""
    plan = _plan(tools, board_path)
    plan_moves = _moves_by_ref(plan)
    selected = next(ref for ref, move in sorted(plan_moves.items()) if move["moved"])
    before_data = load_pcb(str(board_path))

    result = _run(
        tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path), refs=[selected])
    )

    assert result["success"] is True
    assert [entry["reference"] for entry in result["applied"]] == [selected]
    assert result["applied_count"] == 1

    after_data = load_pcb(str(board_path))
    x, y, rotation = get_fp_at(find_footprint(after_data, selected))
    to = plan_moves[selected]["to"]
    assert (round(x, 4), round(y, 4), round(rotation, 4)) == (
        to["x_mm"],
        to["y_mm"],
        to["rotation_deg"],
    )
    record = placement_module._PLACEMENT_PLANS[plan["plan_id"]]
    assert abs(x - record.positions[selected][0]) <= 1e-6
    assert abs(y - record.positions[selected][1]) <= 1e-6
    assert abs(rotation - record.rotations[selected]) <= 1e-6
    for ref in _footprint_refs(before_data):
        if ref == selected:
            continue
        assert _node_dump(after_data, ref) == _node_dump(before_data, ref)


def test_override_applies_edited_position(tools: dict, board_path: Path) -> None:
    """An override supplies the final coordinates/rotation for that ref."""
    plan = _plan(tools, board_path)

    result = _run(
        tools["pcb_apply_placement_plan"](
            plan["plan_id"],
            str(board_path),
            refs=["R1"],
            overrides=[{"reference": "R1", "x_mm": 35.0, "y_mm": 5.0, "rotation_deg": 90.0}],
        )
    )

    assert result["success"] is True
    assert result["applied_count"] == 1
    assert result["applied"][0]["to"] == {
        "x_mm": 35.0,
        "y_mm": 5.0,
        "rotation_deg": 90.0,
    }
    saved = load_pcb(str(board_path))
    assert get_fp_at(find_footprint(saved, "R1")) == (35.0, 5.0, 90.0)


def test_override_omitted_fields_use_plan_to_not_current_board(
    tools: dict, board_path: Path
) -> None:
    """Omitted override fields come from the plan's ``to`` values."""
    plan = _plan(tools, board_path)
    plan_moves = _moves_by_ref(plan)
    ref, move = next(
        (ref, move)
        for ref, move in sorted(plan_moves.items())
        if any(move["from"][key] != move["to"][key] for key in move["to"])
    )
    changed = [
        key for key in ("x_mm", "y_mm", "rotation_deg") if move["from"][key] != move["to"][key]
    ]
    omitted_key = changed[0]
    provided_key = next(key for key in ("x_mm", "y_mm", "rotation_deg") if key != omitted_key)

    result = _run(
        tools["pcb_apply_placement_plan"](
            plan["plan_id"],
            str(board_path),
            overrides=[{"reference": ref, provided_key: move["to"][provided_key]}],
        )
    )

    assert result["success"] is True
    saved = load_pcb(str(board_path))
    x, y, rotation = get_fp_at(find_footprint(saved, ref))
    final = {"x_mm": round(x, 4), "y_mm": round(y, 4), "rotation_deg": round(rotation, 4)}
    assert final[omitted_key] == move["to"][omitted_key]
    assert final[omitted_key] != move["from"][omitted_key]
    assert final[provided_key] == move["to"][provided_key]


def test_apply_rejects_invalid_arguments_without_writing(tools: dict, board_path: Path) -> None:
    """Bad refs/overrides return invalid_argument and leave the plan usable."""
    plan = _plan(tools, board_path)
    plan_id = plan["plan_id"]
    original = board_path.read_bytes()
    bad_calls = [
        {"refs": ["U1"]},
        {"refs": ["R1", "R1"]},
        {"refs": []},
        {"refs": ["NO_SUCH_REF"]},
        {"overrides": [{"reference": "R1"}]},
        {"overrides": [{"reference": "NO_SUCH_REF", "x_mm": 1.0}]},
        {"overrides": [{"reference": "R1", "unknown_field": 1.0}]},
        {"refs": ["R1"], "overrides": [{"reference": "R2", "x_mm": 1.0}]},
        {"overrides": [{"reference": "R1", "x_mm": True}]},
        {"overrides": [{"reference": "R1", "x_mm": "1.0"}]},
        {"overrides": [{"reference": "R1", "x_mm": math.nan}]},
        {"overrides": [{"reference": "R1", "y_mm": math.inf}]},
        {"overrides": [{"reference": "R1", "rotation_deg": -math.inf}]},
        {"overrides": [{"reference": "R1", "x_mm": None}]},
        {"overrides": [{"reference": "R1", "x_mm": 10**1000}]},
        {"overrides": [{"reference": "R1", "rotation_deg": 10**1000}]},
    ]
    for kwargs in bad_calls:
        result = _run(tools["pcb_apply_placement_plan"](plan_id, str(board_path), **kwargs))
        assert result["reason"] == "invalid_argument", (kwargs, result)
        assert "error" in result
        assert board_path.read_bytes() == original
        assert _backups(board_path) == []

    # Failures did not consume the plan: a corrected call still succeeds.
    ok = _run(tools["pcb_apply_placement_plan"](plan_id, str(board_path)))
    assert ok["success"] is True


def test_apply_unknown_expired_and_consumed_plan_lifecycle(tools: dict, board_path: Path) -> None:
    """Unknown, expired and consumed plans have distinct structured reasons."""
    unknown = _run(tools["pcb_apply_placement_plan"]("not-a-real-plan", str(board_path)))
    assert unknown["reason"] == "plan_not_found"
    assert "error" in unknown

    expired_plan = _plan(tools, board_path)
    original = board_path.read_bytes()
    with placement_module._PLACEMENT_PLANS_LOCK:
        record = placement_module._PLACEMENT_PLANS[expired_plan["plan_id"]]
        record.created_at -= placement_module._PLACEMENT_PLAN_TTL_SECONDS + 10.0
    expired = _run(tools["pcb_apply_placement_plan"](expired_plan["plan_id"], str(board_path)))
    assert expired["reason"] == "plan_expired"
    assert board_path.read_bytes() == original
    assert _backups(board_path) == []

    plan = _plan(tools, board_path)
    first = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path)))
    assert first["success"] is True
    board_after_first = board_path.read_bytes()
    backups_after_first = _backups(board_path)
    second = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path)))
    assert second["reason"] == "plan_consumed"
    assert board_path.read_bytes() == board_after_first
    assert _backups(board_path) == backups_after_first


def test_prune_placement_plans_ttl_spares_in_use(monkeypatch) -> None:
    """Expired plans are dropped, except plans an apply currently owns."""
    plans: dict[str, placement_module._PlacementPlan] = {}
    monkeypatch.setattr(placement_module, "_PLACEMENT_PLANS", plans)
    now = 10_000.0
    expired = _dummy_plan("expired", created_at=now - 4_000.0)
    in_use_expired = _dummy_plan("in-use", created_at=now - 4_000.0, in_use=1)
    live = _dummy_plan("live", created_at=now - 10.0)
    plans.update({plan.plan_id: plan for plan in (expired, in_use_expired, live)})

    placement_module._prune_placement_plans(now=now)

    assert "expired" not in plans
    assert "in-use" in plans
    assert "live" in plans


def test_prune_placement_plans_limit_evicts_consumed_before_oldest(monkeypatch) -> None:
    """The 64-plan cap evicts consumed plans first, then the oldest unconsumed."""
    plans: dict[str, placement_module._PlacementPlan] = {}
    monkeypatch.setattr(placement_module, "_PLACEMENT_PLANS", plans)
    limit = placement_module._PLACEMENT_PLAN_LIMIT
    now = 10_000.0
    for index in range(limit - 1):
        plan = _dummy_plan(f"old-{index:03d}", created_at=now - 1_000.0 + index)
        plans[plan.plan_id] = plan
    consumed = _dummy_plan("consumed-newest", created_at=now, consumed=True)
    incoming = _dummy_plan("incoming", created_at=now + 1.0)
    plans[consumed.plan_id] = consumed
    plans[incoming.plan_id] = incoming
    assert len(plans) == limit + 1

    placement_module._prune_placement_plans(now=now + 1.0)

    assert len(plans) == limit
    assert "consumed-newest" not in plans
    assert "incoming" in plans
    assert "old-000" in plans

    newer = _dummy_plan("newer", created_at=now + 2.0)
    plans[newer.plan_id] = newer
    assert len(plans) == limit + 1
    placement_module._prune_placement_plans(now=now + 2.0)
    assert len(plans) == limit
    assert "old-000" not in plans
    assert "newer" in plans


def test_apply_gate_rejects_courtyard_overlap_override(tools: dict, board_path: Path) -> None:
    """An override overlapping U1's courtyard is refused by the hard gate."""
    plan = _plan(tools, board_path)
    original = board_path.read_bytes()

    result = _run(
        tools["pcb_apply_placement_plan"](
            plan["plan_id"],
            str(board_path),
            refs=["R1"],
            overrides=[{"reference": "R1", "x_mm": 10.0, "y_mm": 20.0}],
        )
    )

    assert result["reason"] == "legality_failed"
    assert "courtyard_overlap" in {entry["rule"] for entry in result["violations"]}
    assert result["legality"]["gate_passed"] is False
    assert board_path.read_bytes() == original
    assert _backups(board_path) == []


def test_apply_gate_rejects_outline_violation_override(tools: dict, board_path: Path) -> None:
    """An override outside the board outline is refused by the hard gate."""
    plan = _plan(tools, board_path)
    original = board_path.read_bytes()

    result = _run(
        tools["pcb_apply_placement_plan"](
            plan["plan_id"],
            str(board_path),
            refs=["R1"],
            overrides=[{"reference": "R1", "x_mm": -5.0, "y_mm": -5.0}],
        )
    )

    assert result["reason"] == "legality_failed"
    assert "outline_violation" in {entry["rule"] for entry in result["violations"]}
    assert result["legality"]["gate_passed"] is False
    assert board_path.read_bytes() == original
    assert _backups(board_path) == []


def test_apply_gate_rejects_keepout_violation_override(tools: dict, tmp_path: Path) -> None:
    """An override inside a blocking keepout is refused by the hard gate."""
    board = tmp_path / "keepout.kicad_pcb"
    shutil.copy(KEEPOUT_FIXTURE, board)
    plan = _plan(tools, board, iterations=3)
    assert plan["success"] is True, plan
    original = board.read_bytes()

    result = _run(
        tools["pcb_apply_placement_plan"](
            plan["plan_id"],
            str(board),
            refs=["R1"],
            overrides=[{"reference": "R1", "x_mm": 20.0, "y_mm": 7.0}],
        )
    )

    assert result["reason"] == "legality_failed"
    assert "keepout_violation" in {entry["rule"] for entry in result["violations"]}
    assert result["legality"]["gate_passed"] is False
    assert board.read_bytes() == original
    assert _backups(board) == []


def test_apply_gate_rejects_opening_violation_override(tools: dict, tmp_path: Path) -> None:
    """An override inside an internal Edge.Cuts opening is refused."""
    board = tmp_path / "cutout.kicad_pcb"
    board.write_text(_CUTOUT_PLAN_BOARD, encoding="utf-8")
    plan = _plan(tools, board, iterations=3)
    assert plan["success"] is True, plan
    assert [move["reference"] for move in plan["moves"]] == ["R1"]
    original = board.read_bytes()

    result = _run(
        tools["pcb_apply_placement_plan"](
            plan["plan_id"],
            str(board),
            overrides=[{"reference": "R1", "x_mm": 15.0, "y_mm": 15.0}],
        )
    )

    assert result["reason"] == "legality_failed"
    assert "opening_violation" in {entry["rule"] for entry in result["violations"]}
    assert result["legality"]["gate_passed"] is False
    assert board.read_bytes() == original
    assert _backups(board) == []


def test_apply_reports_stale_plan_after_external_board_change(
    tools: dict, board_path: Path
) -> None:
    """A board changed after planning yields stale_plan and writes nothing."""
    plan = _plan(tools, board_path)
    original = board_path.read_bytes()
    modified = original + b"\n"
    board_path.write_bytes(modified)

    result = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path)))

    assert result["reason"] == "stale_plan"
    assert board_path.read_bytes() == modified
    assert _backups(board_path) == []

    # Restoring the exact planned bytes makes the unconsumed plan usable again.
    board_path.write_bytes(original)
    retry = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path)))
    assert retry["success"] is True


def test_apply_conflict_when_board_changes_before_write(
    tools: dict, board_path: Path, monkeypatch
) -> None:
    """A change between load and save is caught as conflict, not overwritten."""
    plan = _plan(tools, board_path)
    real_apply_positions = placement_module.apply_positions

    def mutating_apply_positions(data, positions, **kwargs):
        real_apply_positions(data, positions, **kwargs)
        board_path.write_bytes(board_path.read_bytes() + b"\n")

    monkeypatch.setattr(placement_module, "apply_positions", mutating_apply_positions)

    result = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path)))

    assert result["reason"] == "conflict"
    assert board_path.read_bytes().endswith(b"\n\n")
    assert _backups(board_path) == []


def test_concurrent_apply_same_plan_has_single_writer(tools: dict, board_path: Path) -> None:
    """Two concurrent applies serialize: exactly one writes and consumes the plan."""
    plan = _plan(tools, board_path)
    original = board_path.read_bytes()
    barrier = threading.Barrier(2)
    results: list[dict] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait(timeout=10.0)
        outcome = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path)))
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30.0)
        assert not thread.is_alive()

    successes = [result for result in results if result.get("success")]
    failures = [result for result in results if not result.get("success")]
    assert len(successes) == 1, results
    assert len(failures) == 1, results
    assert failures[0]["reason"] == "plan_consumed"
    backup = board_path.with_name(board_path.name + ".bak")
    assert backup.exists()
    assert backup.read_bytes() == original


def test_legacy_job_defaults_to_dry_run_and_explicit_false_writes(
    tools: dict, board_path: Path
) -> None:
    """``start_placement_job`` defaults to read-only; explicit False still writes."""
    original = board_path.read_bytes()
    mtime_ns = board_path.stat().st_mtime_ns

    async def run_job(**kwargs) -> dict:
        started = await tools["start_placement_job"](str(board_path), **kwargs)
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            status = await tools["get_placement_job_status"](started["job_id"])
            if status["state"] in {"done", "cancelled", "failed", "conflict"}:
                return status
            await asyncio.sleep(0.01)
        raise AssertionError(f"job did not finish: {status}")

    default_status = _run(run_job(iterations=2))
    assert default_status["state"] == "done", default_status
    assert default_status["result"]["dry_run"] is True
    assert default_status["result"]["backup_path"] is None
    assert board_path.read_bytes() == original
    assert board_path.stat().st_mtime_ns == mtime_ns
    assert _backups(board_path) == []

    write_status = _run(run_job(iterations=2, dry_run=False))
    assert write_status["state"] == "done", write_status
    assert write_status["result"]["dry_run"] is False
    assert write_status["result"]["backup_path"] == f"{board_path}.bak"
    assert board_path.with_name(board_path.name + ".bak").exists()
    assert _sha256(board_path) != hashlib.sha256(original).hexdigest()


def test_plan_apply_uses_exact_six_decimal_targets(tools: dict, tmp_path: Path) -> None:
    """Plan reports rounded values, but full apply writes exact plan targets."""
    board = tmp_path / "six_decimal.kicad_pcb"
    board.write_text(_SIX_DECIMAL_PLAN_BOARD, encoding="utf-8")

    plan = _plan(tools, board, iterations=5)

    assert plan["success"] is True, plan
    moves = _moves_by_ref(plan)
    assert moves["R1"]["to"]["x_mm"] == 1.27  # report rounds 1.270049
    assert moves["R2"]["to"]["rotation_deg"] == 45.1235  # report rounds 45.123456

    result = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board)))

    assert result["success"] is True, result
    applied = {entry["reference"]: entry for entry in result["applied"]}
    assert applied["R1"]["to"]["x_mm"] == 1.27
    assert applied["R2"]["to"]["rotation_deg"] == 45.1235

    saved = load_pcb(str(board))
    record = placement_module._PLACEMENT_PLANS[plan["plan_id"]]
    for ref, move in moves.items():
        x, y, rotation = get_fp_at(find_footprint(saved, ref))
        assert abs(x - record.positions[ref][0]) <= 1e-6, (ref, x, record.positions[ref])
        assert abs(y - record.positions[ref][1]) <= 1e-6, (ref, y, record.positions[ref])
        assert abs(rotation - record.rotations[ref]) <= 1e-6
        assert abs(x - move["to"]["x_mm"]) <= 5e-5, (ref, x, move["to"])
        assert abs(y - move["to"]["y_mm"]) <= 5e-5, (ref, y, move["to"])
        assert abs(rotation - move["to"]["rotation_deg"]) <= 5e-5, (
            ref,
            rotation,
            move["to"],
        )

    r1 = get_fp_at(find_footprint(saved, "R1"))
    assert r1[0] == pytest.approx(1.270049, abs=1e-9)
    assert r1[0] != 1.27
    assert r1[2] == pytest.approx(0.0, abs=1e-9)
    r2 = get_fp_at(find_footprint(saved, "R2"))
    assert r2[2] == pytest.approx(45.123456, abs=1e-9)


def test_refine_false_preserves_unmoved_six_decimal_rotation_bytes(
    tools: dict, tmp_path: Path
) -> None:
    """An unmoved movable footprint keeps its exact rotation/at-node bytes."""
    board = tmp_path / "six_decimal_rotation.kicad_pcb"
    board.write_text(_SIX_DECIMAL_PLAN_BOARD, encoding="utf-8")
    before_data = load_pcb(str(board))
    before_dump = _node_dump(before_data, "R2")
    r1_x, r1_y, _ = get_fp_at(find_footprint(before_data, "R1"))
    r2_x, r2_y, r2_rot = get_fp_at(find_footprint(before_data, "R2"))

    plan = _plan(tools, board, iterations=5, refine=False)

    assert plan["success"] is True, plan
    assert _moves_by_ref(plan)["R2"]["from"]["rotation_deg"] == 45.1235
    record = placement_module._PLACEMENT_PLANS[plan["plan_id"]]
    assert record.rotations["R2"] == pytest.approx(r2_rot, abs=1e-12)
    assert record.rotations["R2"] == pytest.approx(45.123456, abs=1e-9)

    result = _run(
        tools["pcb_apply_placement_plan"](
            plan["plan_id"],
            str(board),
            overrides=[
                {"reference": "R1", "x_mm": r1_x, "y_mm": r1_y},
                {"reference": "R2", "x_mm": r2_x, "y_mm": r2_y},
            ],
        )
    )

    assert result["success"] is True, result
    after_data = load_pcb(str(board))
    assert _node_dump(after_data, "R2") == before_dump
    assert "(at 1.270049 5 45.123456)" in board.read_text(encoding="utf-8")


def test_plan_reports_edge_clearance_diagnostic_without_blocking(
    tools: dict, tmp_path: Path
) -> None:
    """Tier-1 edge clearance is reported but never blocks a plan."""
    board = tmp_path / "edge_clearance.kicad_pcb"
    board.write_text(_EDGE_CLEARANCE_BOARD, encoding="utf-8")

    result = _plan(tools, board, iterations=5, edge_clearance_mm=0.5)

    assert result["success"] is True, result
    legality = result["legality"]
    assert legality["gate_passed"] is True
    assert legality["edge_clearance_mm"] == 0.5
    edges = [v for v in legality["violations"] if v["rule"] == "edge_clearance"]
    assert edges
    assert edges[0]["reference"] == "J1"
    assert edges[0]["value"] == pytest.approx(0.2, abs=1e-6)
    assert board.read_text(encoding="utf-8") == _EDGE_CLEARANCE_BOARD


def test_plan_conflict_when_board_changes_during_read(
    tools: dict, board_path: Path, monkeypatch
) -> None:
    """A board changed between the pre/post-read fingerprints creates no plan."""
    real_load = placement_module.load_pcb

    def mutating_load(path: str):
        data = real_load(path)
        board_path.write_bytes(board_path.read_bytes() + b"\n")
        return data

    monkeypatch.setattr(placement_module, "load_pcb", mutating_load)
    before_ids = set(placement_module._PLACEMENT_PLANS)

    result = _plan(tools, board_path)

    assert result["reason"] == "conflict"
    assert "error" in result
    assert "plan_id" not in result
    assert not (set(placement_module._PLACEMENT_PLANS) - before_ids)
    assert _backups(board_path) == []


def test_plan_gate_refusal_includes_legality_payload(
    tools: dict, board_path: Path, monkeypatch
) -> None:
    """A hard-gate blocking plan refusal returns violations plus legality."""
    illegal = types.SimpleNamespace(
        positions={"R1": (-5.0, -5.0)},
        movable=frozenset({"R1"}),
        refinement=None,
    )
    monkeypatch.setattr(placement_module, "plan_placement", lambda *a, **k: illegal)
    original = board_path.read_bytes()

    result = _plan(tools, board_path)

    assert result["reason"] == "legality_failed"
    assert result["error"].startswith("Hard legality gate failed:")
    assert result["violations"]
    assert set(result["legality"]) == {
        "gate_passed",
        "violations",
        "violation_count",
        "edge_clearance_mm",
        "outline_mode",
    }
    assert result["legality"]["gate_passed"] is False
    assert result["legality"]["violations"] == result["violations"]
    assert result["legality"]["violation_count"] == len(result["violations"])
    assert "plan_id" not in result
    assert board_path.read_bytes() == original
    assert _backups(board_path) == []


def test_plan_unfillable_board_includes_legality(tools: dict, tmp_path: Path) -> None:
    """An actual legalizer refusal returns the same legality payload shape."""
    board = _unfillable_board(tmp_path)
    original = board.read_bytes()

    result = _plan(tools, board, iterations=3)

    assert result["reason"] == "legality_failed", result
    assert "error" in result
    assert set(result["legality"]) == {
        "gate_passed",
        "violations",
        "violation_count",
        "edge_clearance_mm",
        "outline_mode",
    }
    assert result["legality"]["gate_passed"] is False
    assert result["violations"] == result["legality"]["violations"]
    assert result["legality"]["violation_count"] == len(result["violations"])
    assert "plan_id" not in result
    assert board.read_bytes() == original
    assert _backups(board) == []


def test_plan_empty_legalizer_violations_still_have_legality(
    tools: dict, board_path: Path, monkeypatch
) -> None:
    """An empty PlacementLegalizationError still yields a valid legality payload."""

    def raise_empty(*args, **kwargs):
        raise PlacementLegalizationError("No legal placement inside the board outline")

    monkeypatch.setattr(placement_module, "plan_placement", raise_empty)
    original = board_path.read_bytes()

    result = _plan(tools, board_path)

    assert result["reason"] == "legality_failed"
    assert result["violations"] == []
    assert result["legality"] == {
        "gate_passed": False,
        "violations": [],
        "violation_count": 0,
        "edge_clearance_mm": 0.5,
        "outline_mode": "bounding_box",
    }
    assert "plan_id" not in result
    assert board_path.read_bytes() == original
    assert _backups(board_path) == []


def test_busy_board_returns_board_busy_for_plan_and_apply(
    tools: dict, board_path: Path, monkeypatch
) -> None:
    """Both plan and apply refuse a held board with board_busy and retry later."""
    plan = _plan(tools, board_path)
    original = board_path.read_bytes()
    monkeypatch.setattr(placement_module, "BOARD_LOCK_TIMEOUT_S", 0.05)
    lock = route_lock_for(str(board_path))
    assert lock.acquire(timeout=1.0)
    try:
        busy_plan = _run(tools["pcb_plan_placement"](str(board_path), iterations=5, refine=False))
        busy_apply = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path)))
    finally:
        lock.release()

    assert busy_plan["reason"] == "board_busy"
    assert "busy" in busy_plan["error"]
    assert busy_apply["reason"] == "board_busy"
    assert "busy" in busy_apply["error"]
    assert board_path.read_bytes() == original
    assert _backups(board_path) == []

    retry = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path)))
    assert retry["success"] is True


def test_apply_requires_matching_pcb_path_and_normalizes(
    tools: dict, board_path: Path, tmp_path: Path
) -> None:
    """pcb_path must canonicalize to the planned board; spelling is normalized."""
    plan = _plan(tools, board_path)
    canonical = os.path.realpath(os.path.abspath(str(board_path)))
    assert plan["pcb_path"] == canonical
    original = board_path.read_bytes()
    other = tmp_path / "other.kicad_pcb"
    shutil.copy(board_path, other)

    mismatch = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(other)))

    assert mismatch["reason"] == "invalid_argument"
    assert board_path.read_bytes() == original
    assert other.read_bytes() == original
    assert _backups(board_path) == []

    noncanonical = f"{board_path.parent}/./{board_path.name}"
    result = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], noncanonical))
    assert result["success"] is True, result
    assert result["pcb_path"] == canonical


def test_apply_write_failed_does_not_consume_plan(
    tools: dict, board_path: Path, monkeypatch
) -> None:
    """OSError from save_pcb returns write_failed, leaves no .bak and is retryable."""
    plan = _plan(tools, board_path)
    original = board_path.read_bytes()

    with monkeypatch.context() as patch_ctx:

        def fail_save(*args, **kwargs):
            raise OSError("simulated disk full")

        patch_ctx.setattr(placement_module, "save_pcb", fail_save)
        failed = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path)))

    assert failed["reason"] == "write_failed"
    assert "disk full" in failed["error"]
    assert board_path.read_bytes() == original
    assert _backups(board_path) == []

    retry = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board_path)))
    assert retry["success"] is True


def test_override_rotation_propagates_to_pads_and_text(tools: dict, board_path: Path) -> None:
    """An override rotation goes through set_fp_at's pad/text delta propagation."""
    plan = _plan(tools, board_path)

    result = _run(
        tools["pcb_apply_placement_plan"](
            plan["plan_id"],
            str(board_path),
            refs=["R1"],
            overrides=[{"reference": "R1", "rotation_deg": 90.0}],
        )
    )

    assert result["success"] is True, result
    saved = load_pcb(str(board_path))
    fp = find_footprint(saved, "R1")
    assert get_fp_at(fp)[2] == 90.0
    assert _pad_angles(fp) == [90.0, 90.0]
    reference_at = _child(_reference_property(fp), "at")
    assert reference_at is not None
    assert float(reference_at[3]) == 90.0


def test_subset_apply_detects_collision_with_unselected_footprint(
    tools: dict, board_path: Path
) -> None:
    """A moved subset ref overlapping an unselected footprint is refused."""
    plan = _plan(tools, board_path)
    before_data = load_pcb(str(board_path))
    r2_x, r2_y, _ = get_fp_at(find_footprint(before_data, "R2"))
    original = board_path.read_bytes()

    result = _run(
        tools["pcb_apply_placement_plan"](
            plan["plan_id"],
            str(board_path),
            refs=["R1"],
            overrides=[{"reference": "R1", "x_mm": r2_x, "y_mm": r2_y}],
        )
    )

    assert result["reason"] == "legality_failed"
    assert "courtyard_overlap" in {entry["rule"] for entry in result["violations"]}
    assert result["legality"]["gate_passed"] is False
    assert board_path.read_bytes() == original
    assert _backups(board_path) == []


def test_zero_movable_plan_succeeds_and_apply_is_invalid_argument(
    tools: dict, tmp_path: Path
) -> None:
    """A zero-movable board yields a valid empty plan; apply explains nothing to apply."""
    board = tmp_path / "fixed_only.kicad_pcb"
    board.write_text(_FIXED_ONLY_BOARD, encoding="utf-8")

    plan = _plan(tools, board, iterations=3)

    assert plan["success"] is True, plan
    assert plan["moves"] == []
    assert plan["movable_count"] == 0
    assert plan["moved_count"] == 0
    original = board.read_bytes()

    result = _run(tools["pcb_apply_placement_plan"](plan["plan_id"], str(board)))

    assert result["reason"] == "invalid_argument"
    assert "no movable footprints" in result["error"]
    assert board.read_bytes() == original
    assert _backups(board) == []
