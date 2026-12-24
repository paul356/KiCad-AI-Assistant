"""Tests for schematic_plan_placement and schematic_apply_placement_plan.

The fixture copies ``tools_test.kicad_sch`` and adds a single-unit IC, a
two-unit op-amp, power/GND symbols and series/decoupling passives with
``placement_group`` properties.  Optional raw wires/labels exercise
connectivity-aware planning and the wired-symbol guard.
"""

from __future__ import annotations

import asyncio
import copy
import os
from pathlib import Path
import shutil
import uuid

import pytest
import sexpdata

from kcaa.tools.schematic_group_tools import _GROUP_PROPERTY, _set_sym_property
import kcaa.tools.schematic_placement_plan_tools as placement_mod
from kcaa.tools.schematic_placement_plan_tools import (
    GRID_MM,
    _alignment_violations,
    _choose_rotation,
    _collect_units,
    _current_bbox,
    _expected_rotation_for_role,
    _pin_positions_at,
    _predicted_alignment_review,
    _usable_area_for,
    _world_bbox_at,
    register_schematic_placement_plan_tools,
)
from kcaa.tools.schematic_review_tools import register_schematic_review_tools
from kcaa.tools.symbol_edit_tools import (
    _add_lib_symbol,
    _build_placed_symbol,
    _cached_lib_symbol_raw,
)
from kcaa.utils.schematic_sexp_utils import save_schematic
from kcaa.utils.skip_compat import safe_schematic
from kcaa.utils.symbol_geometry import bboxes_overlap

TOOLS_FIXTURE = Path(__file__).parent / "fixtures" / "tools_test.kicad_sch"
MIXED_SHAPE_FIXTURE = Path(__file__).parent / "fixtures" / "mixed_shape_placement.kicad_sch"
_SCH_UUID = "3464dcbd-1ccc-4401-a327-014edd11314f"

_IC4_LIB = """
(symbol "IC4"
  (property "Reference" "U" (at 0 7.62 0) (effects (font (size 1.27 1.27))))
  (property "Value" "IC4" (at 0 -7.62 0) (effects (font (size 1.27 1.27))))
  (symbol "IC4_0_1" (rectangle (start -5.08 5.08) (end 5.08 -5.08)))
  (symbol "IC4_1_1"
    (pin input line (at -7.62 2.54 0) (length 2.54)
      (name "IN" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27)))))
    (pin input line (at -7.62 -2.54 0) (length 2.54)
      (name "IN2" (effects (font (size 1.27 1.27))))
      (number "2" (effects (font (size 1.27 1.27)))))
    (pin output line (at 7.62 2.54 180) (length 2.54)
      (name "OUT" (effects (font (size 1.27 1.27))))
      (number "3" (effects (font (size 1.27 1.27)))))
    (pin output line (at 7.62 -2.54 180) (length 2.54)
      (name "OUT2" (effects (font (size 1.27 1.27))))
      (number "4" (effects (font (size 1.27 1.27)))))
  )
)
"""

_OPAMP_LIB = """
(symbol "OPAMP"
  (property "Reference" "U" (at 0 5.08 0) (effects (font (size 1.27 1.27))))
  (property "Value" "OPAMP" (at 0 -5.08 0) (effects (font (size 1.27 1.27))))
  (symbol "OPAMP_0_1" (rectangle (start -3.81 3.81) (end 3.81 -3.81)))
  (symbol "OPAMP_1_1"
    (pin input line (at -6.35 2.54 0) (length 2.54)
      (name "IN+" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27)))))
    (pin input line (at -6.35 -2.54 0) (length 2.54)
      (name "IN-" (effects (font (size 1.27 1.27))))
      (number "2" (effects (font (size 1.27 1.27)))))
    (pin output line (at 6.35 0 180) (length 2.54)
      (name "OUT" (effects (font (size 1.27 1.27))))
      (number "3" (effects (font (size 1.27 1.27)))))
  )
  (symbol "OPAMP_2_1"
    (pin input line (at -6.35 2.54 0) (length 2.54)
      (name "IN+" (effects (font (size 1.27 1.27))))
      (number "4" (effects (font (size 1.27 1.27)))))
    (pin input line (at -6.35 -2.54 0) (length 2.54)
      (name "IN-" (effects (font (size 1.27 1.27))))
      (number "5" (effects (font (size 1.27 1.27)))))
    (pin output line (at 6.35 0 180) (length 2.54)
      (name "OUT" (effects (font (size 1.27 1.27))))
      (number "6" (effects (font (size 1.27 1.27)))))
  )
)
"""

_VCC_LIB = """
(symbol "VCC"
  (power)
  (property "Reference" "#PWR" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Value" "VCC" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
  (symbol "VCC_0_1"
    (polyline (pts (xy 0 0) (xy 0 2.54)) (stroke (width 0) (type default)) (fill (type none))))
  (symbol "VCC_1_1"
    (pin power_in line (at 0 0 90) (length 0)
      (name "VCC" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
)
"""

_IC5_LIB = """
(symbol "IC5"
  (property "Reference" "U" (at 0 7.62 0) (effects (font (size 1.27 1.27))))
  (property "Value" "IC5" (at 0 -7.62 0) (effects (font (size 1.27 1.27))))
  (symbol "IC5_0_1" (rectangle (start -5.08 5.08) (end 5.08 -5.08)))
  (symbol "IC5_1_1"
    (pin input line (at -7.62 5.08 0) (length 2.54)
      (name "P1" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27)))))
    (pin input line (at -7.62 2.54 0) (length 2.54)
      (name "P2" (effects (font (size 1.27 1.27))))
      (number "2" (effects (font (size 1.27 1.27)))))
    (pin bidirectional line (at -7.62 0 0) (length 2.54)
      (name "P3" (effects (font (size 1.27 1.27))))
      (number "3" (effects (font (size 1.27 1.27)))))
    (pin bidirectional line (at -7.62 -2.54 0) (length 2.54)
      (name "P4" (effects (font (size 1.27 1.27))))
      (number "4" (effects (font (size 1.27 1.27)))))
    (pin bidirectional line (at -7.62 -5.08 0) (length 2.54)
      (name "P5" (effects (font (size 1.27 1.27))))
      (number "5" (effects (font (size 1.27 1.27)))))
  )
)
"""

_GND_LIB = """
(symbol "GND"
  (power)
  (property "Reference" "#PWR" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Value" "GND" (at 0 -2.54 0) (effects (font (size 1.27 1.27))))
  (symbol "GND_0_1"
    (polyline (pts (xy 0 0) (xy 0 -2.54)) (stroke (width 0) (type default)) (fill (type none))))
  (symbol "GND_1_1"
    (pin power_in line (at 0 0 270) (length 0)
      (name "GND" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
)
"""

_PLACEMENTS = [
    ("Test:IC4", "U1", "IC4", 30.48, 120.65, 0, 1, "processing"),
    ("Test:OPAMP", "U2", "OPAMP", 55.88, 120.65, 0, 1, "output"),
    ("Test:OPAMP", "U2", "OPAMP", 80.01, 120.65, 0, 2, "output"),
    ("power:VCC", "#PWR01", "VCC", 30.48, 100.33, 0, 1, "power"),
    ("power:GND", "#PWR02", "GND", 30.48, 110.49, 0, 1, "power"),
    ("Device:C", "C101", "100n", 40.64, 100.33, 0, 1, "power"),
    ("Device:R_Small", "R101", "10k", 50.80, 100.33, 0, 1, "input"),
    ("Device:R_Small", "R102", "10k", 60.96, 100.33, 0, 1, "input"),
    ("Device:R_Small", "R103", "4.7k", 78.74, 100.33, 0, 1, "processing"),
]

# Direct wire segments joining the pins used by the connectivity tests.
_CONNECTIVITY_WIRES = [
    (40.64, 96.52, 30.48, 100.33),  # C101 pin 1 <-> VCC pin
    (40.64, 104.14, 30.48, 110.49),  # C101 pin 2 <-> GND pin
    (50.80, 102.87, 60.96, 97.79),  # R101 pin 2 <-> R102 pin 1 (series)
    (78.74, 97.79, 38.10, 118.11),  # R103 pin 1 <-> U1 pin 3
]


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _tools() -> dict:
    mock = _MockMCP()
    register_schematic_placement_plan_tools(mock)
    return mock.tools


def _plan(**kwargs):
    return asyncio.run(_tools()["schematic_plan_placement"](**kwargs))


def _apply(**kwargs):
    return asyncio.run(_tools()["schematic_apply_placement_plan"](**kwargs))


def _review(**kwargs):
    mock = _MockMCP()
    register_schematic_review_tools(mock)
    return asyncio.run(mock.tools["schematic_review_placement"](**kwargs))


def _wire_node(x1: float, y1: float, x2: float, y2: float) -> list:
    return [
        sexpdata.Symbol("wire"),
        [
            sexpdata.Symbol("pts"),
            [sexpdata.Symbol("xy"), x1, y1],
            [sexpdata.Symbol("xy"), x2, y2],
        ],
        [
            sexpdata.Symbol("stroke"),
            [sexpdata.Symbol("width"), 0],
            [sexpdata.Symbol("type"), "default"],
        ],
        [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
    ]


def _label_node(text: str, x: float, y: float) -> list:
    return [
        sexpdata.Symbol("label"),
        text,
        [sexpdata.Symbol("at"), x, y, 0],
        [
            sexpdata.Symbol("effects"),
            [sexpdata.Symbol("font"), [sexpdata.Symbol("size"), 1.27, 1.27]],
            [sexpdata.Symbol("justify"), sexpdata.Symbol("left"), sexpdata.Symbol("bottom")],
        ],
        [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
    ]


def _junction_node(x: float, y: float) -> list:
    return [
        sexpdata.Symbol("junction"),
        [sexpdata.Symbol("at"), x, y],
        [sexpdata.Symbol("diameter"), 0],
        [sexpdata.Symbol("color"), 0, 0, 0, 0],
        [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
    ]


def _no_connect_node(x: float, y: float) -> list:
    return [
        sexpdata.Symbol("no_connect"),
        [sexpdata.Symbol("at"), x, y],
        [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
    ]


def _make_fixture(
    tmp_path: Path,
    *,
    name: str = "fixture.kicad_sch",
    connectivity_wires: bool = False,
    wired: bool = False,
    paper: str | None = None,
) -> str:
    path = tmp_path / name
    shutil.copy(TOOLS_FIXTURE, path)
    sch = safe_schematic(str(path))

    libs = {
        "ic": (sexpdata.loads(_IC4_LIB), "Test"),
        "opamp": (sexpdata.loads(_OPAMP_LIB), "Test"),
        "vcc": (sexpdata.loads(_VCC_LIB), "power"),
        "gnd": (sexpdata.loads(_GND_LIB), "power"),
    }
    for raw, table in libs.values():
        _add_lib_symbol(sch.lib_symbols, raw, table)
    raw_by_lib = {
        "Test:IC4": libs["ic"][0],
        "Test:OPAMP": libs["opamp"][0],
        "power:VCC": libs["vcc"][0],
        "power:GND": libs["gnd"][0],
        "Device:C": _cached_lib_symbol_raw(sch, "Device:C"),
        "Device:R_Small": _cached_lib_symbol_raw(sch, "Device:R_Small"),
    }
    group_map: dict[tuple[str, int], str] = {}
    for lib_id, ref, value, x, y, rot, unit, group in _PLACEMENTS:
        sch.new_from_list(
            _build_placed_symbol(
                lib_id,
                x,
                y,
                rot,
                unit,
                ref,
                value,
                _SCH_UUID,
                "fixture",
                raw_by_lib[lib_id],
            )
        )
        group_map[(ref, unit)] = group

    if connectivity_wires:
        for x1, y1, x2, y2 in _CONNECTIVITY_WIRES:
            sch.new_from_list(_wire_node(x1, y1, x2, y2))
    if wired:
        # Wire on R101 pin 2, label on U1 pin 1: both movers must refuse.
        sch.new_from_list(_wire_node(50.80, 102.87, 55.88, 102.87))
        sch.new_from_list(_label_node("WIRED_NET", 22.86, 118.11))

    # Freshly appended raw nodes are not yet visible through the cached skip
    # collections; reload before attaching the placement_group properties.
    save_schematic(str(path), sch)
    sch = safe_schematic(str(path))
    for sym in sch.symbol:
        ref = sym.property.Reference.value
        try:
            unit_no = int(sym.unit.value)
        except (AttributeError, TypeError, ValueError):
            unit_no = 1
        group = group_map.get((ref, unit_no))
        if group:
            _set_sym_property(sym, _GROUP_PROPERTY, group)
    save_schematic(str(path), sch)
    bak = Path(str(path) + ".bak")
    if bak.exists():
        bak.unlink()
    if paper is not None:
        text = path.read_text(encoding="utf-8")
        text = text.replace('(paper "A4")', paper)
        path.write_text(text, encoding="utf-8")
    return str(path)


def _place_custom_fixture(
    tmp_path: Path,
    *,
    name: str,
    libs: list[tuple[str, str]],
    placements: list[tuple[str, str, str, float, float, int, int, str | None]],
    wires: list[tuple[float, float, float, float]] | None = None,
    labels: list[tuple[str, float, float]] | None = None,
    extra_nodes: list[list] | None = None,
) -> str:
    path = tmp_path / name
    shutil.copy(TOOLS_FIXTURE, path)
    sch = safe_schematic(str(path))
    raw_by_lib = {
        "Device:C": _cached_lib_symbol_raw(sch, "Device:C"),
        "Device:R_Small": _cached_lib_symbol_raw(sch, "Device:R_Small"),
    }
    for lib_text, table in libs:
        raw = sexpdata.loads(lib_text)
        _add_lib_symbol(sch.lib_symbols, raw, table)
        raw_by_lib[f"{table}:{raw[1]}"] = raw
    group_map: dict[tuple[str, int], str] = {}
    for lib_id, ref, value, x, y, rot, unit, group in placements:
        sch.new_from_list(
            _build_placed_symbol(
                lib_id,
                x,
                y,
                rot,
                unit,
                ref,
                value,
                _SCH_UUID,
                "fixture",
                raw_by_lib[lib_id],
            )
        )
        if group:
            group_map[(ref, unit)] = group
    for x1, y1, x2, y2 in wires or []:
        sch.new_from_list(_wire_node(x1, y1, x2, y2))
    for text, x, y in labels or []:
        sch.new_from_list(_label_node(text, x, y))
    for node in extra_nodes or []:
        sch.new_from_list(node)
    save_schematic(str(path), sch)
    sch = safe_schematic(str(path))
    for sym in sch.symbol:
        ref = sym.property.Reference.value
        try:
            unit_no = int(sym.unit.value)
        except (AttributeError, TypeError, ValueError):
            unit_no = 1
        group = group_map.get((ref, unit_no))
        if group:
            _set_sym_property(sym, _GROUP_PROPERTY, group)
    save_schematic(str(path), sch)
    bak = Path(str(path) + ".bak")
    if bak.exists():
        bak.unlink()
    return str(path)


def _append_drawing_nodes(path: str, nodes: list[list]) -> None:
    sch = safe_schematic(path)
    for node in nodes:
        sch.new_from_list(node)
    save_schematic(path, sch)
    bak = Path(path + ".bak")
    if bak.exists():
        bak.unlink()


def _positions(path: str) -> dict[tuple[str, int], tuple[float, float, float]]:
    sch = safe_schematic(path)
    out: dict[tuple[str, int], tuple[float, float, float]] = {}
    for sym in sch.symbol:
        ref = sym.property.Reference.value
        try:
            unit_no = int(sym.unit.value)
        except (AttributeError, TypeError, ValueError):
            unit_no = 1
        at = sym.at.value
        rot = float(at[2]) if len(at) > 2 else 0.0
        out[(ref, unit_no)] = (float(at[0]), float(at[1]), rot)
    return out


def _move_map(plan: dict) -> dict[tuple[str, int], dict]:
    return {(m["ref"], m["unit"]): m for m in plan["moves"]}


def _group_map(plan: dict) -> dict[str, dict]:
    return {g["group"]: g for g in plan["groups"]}


def _make_mixed_shape_fixture(tmp_path: Path, name: str = "mixed_shape.kicad_sch") -> str:
    path = tmp_path / name
    shutil.copy(MIXED_SHAPE_FIXTURE, path)
    return str(path)


def _connect_mixed_shape_fixture(path: str) -> None:
    """Attach one shared label per non-power symbol group (prevents isolated)."""
    labels = {
        "connectors": "CONN",
        "power": "DECOUPLE",
        "sensing": "SENSE",
        "series": "SERIES",
        "mech": "MECH",
    }
    sch = safe_schematic(path)
    for unit in _collect_units(sch):
        if unit.is_power or not unit.group:
            continue
        for pin in unit.current_pins:
            sch.new_from_list(_label_node(labels[unit.group], float(pin["x"]), float(pin["y"])))
    save_schematic(path, sch)
    bak = Path(path + ".bak")
    if bak.exists():
        bak.unlink()


def _assert_no_layout_violations(path: str) -> None:
    sch = safe_schematic(path)
    units = _collect_units(sch)
    usable, title = _usable_area_for(path)
    boxes = {}
    for unit in units:
        box = _current_bbox(unit)
        boxes[unit.key] = box
        assert box.min_x >= usable["min_x"] - 1e-6
        assert box.max_x <= usable["max_x"] + 1e-6
        assert box.min_y >= usable["min_y"] - 1e-6
        assert box.max_y <= usable["max_y"] + 1e-6
        assert not bboxes_overlap(
            box,
            type(box)(title["min_x"], title["min_y"], title["max_x"], title["max_y"]),
        )
    keys = sorted(boxes)
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            assert not bboxes_overlap(boxes[keys[i]], boxes[keys[j]]), (
                f"overlap {keys[i]} {keys[j]}"
            )


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


class TestPlan:
    def test_read_only_deterministic_and_multi_unit(self, tmp_path):
        path = _make_fixture(tmp_path, connectivity_wires=True)
        before_bytes = Path(path).read_bytes()
        before_mtime = os.stat(path).st_mtime_ns
        assert not os.path.exists(path + ".bak")

        first = _plan(
            schematic_path=path,
            group_order=["power", "input", "processing", "output"],
        )
        second = _plan(
            schematic_path=path,
            group_order=["power", "input", "processing", "output"],
        )
        assert first.get("success") is True, first
        assert first == second
        assert first["violations"] == []
        assert first["plan_id"] == second["plan_id"]
        assert Path(path).read_bytes() == before_bytes
        assert os.stat(path).st_mtime_ns == before_mtime
        assert not os.path.exists(path + ".bak")

        # Groups in hint order with bbox, rows, cols and members.
        assert [g["group"] for g in first["groups"]] == [
            "power",
            "input",
            "processing",
            "output",
        ]
        for group in first["groups"]:
            assert {"bbox", "rows", "cols", "members"} <= set(group)
            assert group["bbox"]["max_x"] >= group["bbox"]["min_x"]
            assert group["rows"] and group["cols"]
        groups = _group_map(first)
        assert groups["power"]["bbox"]["min_x"] < groups["output"]["bbox"]["min_x"]

        # Per-unit moves including both units of the multi-unit op-amp.
        moves = _move_map(first)
        assert ("U2", 1) in moves and ("U2", 2) in moves
        for move in first["moves"]:
            assert {"ref", "unit", "from", "to", "group", "row", "col"} <= set(move)
            assert {"x_mm", "y_mm", "rotation_deg"} <= set(move["from"])
            assert {"x_mm", "y_mm", "rotation_deg"} <= set(move["to"])
            assert move["alignment"] and move["orientation"]
            for key in ("x_mm", "y_mm"):
                assert abs(move["to"][key] / GRID_MM - round(move["to"][key] / GRID_MM)) < 1e-6
            assert move["to"]["rotation_deg"] in (0, 90, 180, 270)

        # Orientation rules: power/GND upright, IC pin-1 left, series along
        # row (R_Small rotated 90), decoupling vertical (rotation 0).
        assert moves[("U1", 1)]["to"]["rotation_deg"] == 0
        assert moves[("U2", 1)]["to"]["rotation_deg"] == 0
        assert moves[("U2", 2)]["to"]["rotation_deg"] == 0
        assert moves[("#PWR01", 1)]["to"]["rotation_deg"] == 0
        assert moves[("#PWR02", 1)]["to"]["rotation_deg"] == 0
        assert moves[("C101", 1)]["role"] == "decoupling"
        assert moves[("C101", 1)]["to"]["rotation_deg"] == 0
        assert moves[("R101", 1)]["role"] == "series"
        assert moves[("R101", 1)]["to"]["rotation_deg"] == 90
        assert moves[("R102", 1)]["role"] == "series"

        # Series chain members share one row; power rail shares one column.
        assert moves[("R101", 1)]["row"] == moves[("R102", 1)]["row"]
        assert moves[("R101", 1)]["to"]["y_mm"] == moves[("R102", 1)]["to"]["y_mm"]
        assert moves[("#PWR01", 1)]["col"] == moves[("#PWR02", 1)]["col"]
        assert moves[("#PWR01", 1)]["to"]["x_mm"] == moves[("#PWR02", 1)]["to"]["x_mm"]

        metrics = first["metrics"]
        assert metrics["alignment_violations"] == 0
        assert metrics["orientation_inconsistency_count"] == 0
        assert metrics["estimated_crossings"] >= 0
        assert metrics["estimated_wirelength_mm"] >= 0
        assert 0.0 <= metrics["fill_ratio"] <= 1.0
        assert 0.0 <= metrics["blank_ratio"] <= 1.0

        # Ungrouped fixture symbols are listed and not moved.
        ungrouped_refs = {u["ref"] for u in first["ungrouped"]}
        assert {"R1", "R2", "C1"} <= ungrouped_refs
        assert "R1" not in {m["ref"] for m in first["moves"]}

        # Groups fit the page and do not overlap each other.
        usable = first["parameters"]["usable_area"]
        for group in first["groups"]:
            bb = group["bbox"]
            assert bb["min_x"] >= usable["min_x"] - 1e-6
            assert bb["max_x"] <= usable["max_x"] + 1e-6
            assert bb["min_y"] >= usable["min_y"] - 1e-6
            assert bb["max_y"] <= usable["max_y"] + 1e-6
        for i in range(len(first["groups"])):
            for j in range(i + 1, len(first["groups"])):
                a = first["groups"][i]["bbox"]
                b = first["groups"][j]["bbox"]
                assert (
                    a["max_x"] <= b["min_x"]
                    or b["max_x"] <= a["min_x"]
                    or a["max_y"] <= b["min_y"]
                    or b["max_y"] <= a["min_y"]
                )

    def test_group_order_hint_changes_placement(self, tmp_path):
        path = _make_fixture(tmp_path, connectivity_wires=True)
        forward = _plan(
            schematic_path=path,
            group_order=["power", "input", "processing", "output"],
        )
        reverse = _plan(
            schematic_path=path,
            group_order=["output", "processing", "input", "power"],
        )
        assert forward.get("success") is True, forward
        assert reverse.get("success") is True, reverse
        assert [g["group"] for g in forward["groups"]] == [
            "power",
            "input",
            "processing",
            "output",
        ]
        assert [g["group"] for g in reverse["groups"]] == [
            "output",
            "processing",
            "input",
            "power",
        ]
        fx = [g["bbox"]["min_x"] for g in forward["groups"]]
        rx = [g["bbox"]["min_x"] for g in reverse["groups"]]
        assert fx == sorted(fx)
        assert rx == sorted(rx)
        assert (
            _group_map(forward)["power"]["bbox"]["min_x"]
            < _group_map(reverse)["power"]["bbox"]["min_x"]
        )

    def test_does_not_fit_returns_violations_and_no_moves(self, tmp_path):
        path = _make_fixture(tmp_path, paper='(paper "User" 60 45)')
        result = _plan(schematic_path=path)
        assert "error" in result
        assert result.get("violations")
        assert result["moves"] == []
        assert result["groups"] == []
        assert "plan_id" not in result

    def test_invalid_clearance_rejected(self, tmp_path):
        path = _make_fixture(tmp_path)
        for bad in (1.0, -1.0, float("nan"), float("inf"), True, "2.54"):
            out = _plan(schematic_path=path, min_clearance_mm=bad)
            assert "error" in out, bad

    def test_unknown_group_order_entry_warns_but_plans(self, tmp_path):
        path = _make_fixture(tmp_path, connectivity_wires=True)
        out = _plan(
            schematic_path=path,
            group_order=["processing", "not_a_group", "power", "input", "output"],
        )
        assert out.get("success") is True, out
        assert out["warnings"]
        assert [g["group"] for g in out["groups"]][:2] == ["processing", "power"]


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


class TestApply:
    def test_apply_all_writes_plan_atomically_with_backup(self, tmp_path):
        path = _make_fixture(tmp_path)
        before_bytes = Path(path).read_bytes()
        before_positions = _positions(path)
        plan = _plan(
            schematic_path=path,
            group_order=["power", "input", "processing", "output"],
        )
        assert plan.get("success") is True, plan
        assert not os.path.exists(path + ".bak")

        result = _apply(plan_id=plan["plan_id"])
        assert result.get("success") is True, result
        assert result["applied_count"] == len(plan["moves"])
        assert result["backup_path"] == path + ".bak"
        assert Path(path + ".bak").read_bytes() == before_bytes

        after_positions = _positions(path)
        for move in plan["moves"]:
            key = (move["ref"], move["unit"])
            ax, ay, arot = after_positions[key]
            assert ax == pytest.approx(move["to"]["x_mm"], abs=1e-4)
            assert ay == pytest.approx(move["to"]["y_mm"], abs=1e-4)
            assert int(round(arot)) == move["to"]["rotation_deg"]
        for (ref, unit), pos in before_positions.items():
            if (ref, unit) in _move_map(plan):
                continue
            assert after_positions[(ref, unit)] == pytest.approx(pos)
        for move in result["moves"]:
            assert {"from", "to", "group", "row", "col", "alignment", "orientation"} <= set(move)
            assert abs(move["to"]["x_mm"] / GRID_MM - round(move["to"]["x_mm"] / GRID_MM)) < 1e-6
            assert abs(move["to"]["y_mm"] / GRID_MM - round(move["to"]["y_mm"] / GRID_MM)) < 1e-6
        assert result["metrics"]["alignment_violations"] == 0
        assert result["metrics"]["orientation_inconsistency_count"] == 0
        _assert_no_layout_violations(path)

    def test_apply_subset_refs_and_units(self, tmp_path):
        path = _make_fixture(tmp_path)
        before = _positions(path)
        plan = _plan(schematic_path=path)
        assert plan.get("success") is True, plan
        moves = _move_map(plan)

        result = _apply(plan_id=plan["plan_id"], refs=["R101"])
        assert result.get("success") is True, result
        assert result["applied_count"] == 1
        assert result["moves"][0]["ref"] == "R101"
        after = _positions(path)
        assert after[("R101", 1)] == pytest.approx(
            (moves[("R101", 1)]["to"]["x_mm"], moves[("R101", 1)]["to"]["y_mm"], 90)
        )
        for key, pos in before.items():
            if key != ("R101", 1):
                assert after[key] == pytest.approx(pos)

        # Fresh fixture for a per-unit subset.
        path2 = _make_fixture(tmp_path, name="fixture2.kicad_sch")
        before2 = _positions(path2)
        plan2 = _plan(schematic_path=path2)
        assert plan2.get("success") is True, plan2
        result2 = _apply(plan_id=plan2["plan_id"], units=["U2.2"])
        assert result2.get("success") is True, result2
        assert [(m["ref"], m["unit"]) for m in result2["moves"]] == [("U2", 2)]
        after2 = _positions(path2)
        assert after2[("U2", 1)] == pytest.approx(before2[("U2", 1)])
        assert after2[("U2", 2)] != pytest.approx(before2[("U2", 2)])

    def test_apply_overrides_snap_to_grid_and_partial_fields(self, tmp_path):
        path = _make_fixture(tmp_path, name="override.kicad_sch")
        plan = _plan(schematic_path=path)
        assert plan.get("success") is True, plan
        # 200.0 snaps to 157*1.27 = 199.39; 40.0 snaps to 31*1.27 = 39.37.
        result = _apply(
            plan_id=plan["plan_id"],
            refs=["U1"],
            overrides={"U1": {"x_mm": 200.0, "y_mm": 40.0, "rotation_deg": 180}},
        )
        assert result.get("success") is True, result
        move = result["moves"][0]
        assert move["to"] == {"x_mm": 199.39, "y_mm": 39.37, "rotation_deg": 180}
        assert move["override_applied"] is True
        pos = _positions(path)
        assert pos[("U1", 1)] == pytest.approx((199.39, 39.37, 180.0))
        assert os.path.exists(path + ".bak")

        # Partial override: only x_mm, y_mm keeps the plan target.
        path2 = _make_fixture(tmp_path, name="partial.kicad_sch")
        plan2 = _plan(schematic_path=path2)
        target = _move_map(plan2)[("U1", 1)]["to"]
        result2 = _apply(
            plan_id=plan2["plan_id"],
            refs=["U1"],
            overrides={"U1": {"x_mm": 199.39}},
        )
        assert result2.get("success") is True, result2
        assert result2["moves"][0]["to"] == {
            "x_mm": 199.39,
            "y_mm": target["y_mm"],
            "rotation_deg": target["rotation_deg"],
        }

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"refs": ["NOPE"]},
            {"units": ["NOPE.1"]},
            {"units": ["U2.9"]},
            {"units": ["U2"]},
            {"overrides": {"NOPE": {"x_mm": 10.0}}},
            {"overrides": {"U1": {"x_mm": float("nan")}}},
            {"overrides": {"U1": {"y_mm": float("inf")}}},
            {"overrides": {"U1": {"x_mm": True}}},
            {"overrides": {"U1": {"rotation_deg": 45}}},
            {"overrides": {"U1": {"bogus": 1.0}}},
            {"overrides": {"U1": {}}},
            {"overrides": {"U1": {"x_mm": "10"}}},
            {"refs": ["U1"], "overrides": {"R101": {"x_mm": 30.0}}},
            {"overrides": []},
        ],
    )
    def test_apply_rejects_invalid_arguments_without_write(self, tmp_path, kwargs):
        path = _make_fixture(tmp_path)
        plan = _plan(schematic_path=path)
        assert plan.get("success") is True, plan
        before = Path(path).read_bytes()
        assert not os.path.exists(path + ".bak")
        result = _apply(plan_id=plan["plan_id"], **kwargs)
        assert result.get("reason") == "invalid_argument", result
        assert Path(path).read_bytes() == before
        assert not os.path.exists(path + ".bak")

    def test_apply_rejects_bbox_overlap_override(self, tmp_path):
        path = _make_fixture(tmp_path)
        before = Path(path).read_bytes()
        plan = _plan(schematic_path=path)
        moves = _move_map(plan)
        u1_to = moves[("U1", 1)]["to"]
        result = _apply(
            plan_id=plan["plan_id"],
            overrides={
                "R101": {"x_mm": u1_to["x_mm"], "y_mm": u1_to["y_mm"]},
            },
        )
        assert result.get("reason") == "legality_failed", result
        assert any(v["type"] == "symbol_overlap" for v in result["violations"])
        assert Path(path).read_bytes() == before
        assert not os.path.exists(path + ".bak")

    def test_apply_rejects_multi_unit_overlap(self, tmp_path):
        path = _make_fixture(tmp_path)
        before = Path(path).read_bytes()
        plan = _plan(schematic_path=path)
        result = _apply(
            plan_id=plan["plan_id"],
            refs=["U2"],
            overrides={
                "U2.1": {"x_mm": 25.4, "y_mm": 25.4},
                "U2.2": {"x_mm": 25.4, "y_mm": 25.4},
            },
        )
        assert result.get("reason") == "legality_failed", result
        assert any(v["type"] == "multi_unit_overlap" for v in result["violations"])
        assert Path(path).read_bytes() == before

    def test_apply_rejects_out_of_page_and_title_block(self, tmp_path):
        path = _make_fixture(tmp_path)
        before = Path(path).read_bytes()
        plan = _plan(schematic_path=path)
        result = _apply(
            plan_id=plan["plan_id"],
            refs=["U1"],
            overrides={"U1": {"x_mm": 250.0, "y_mm": 190.0}},
        )
        assert result.get("reason") == "legality_failed", result
        types = {v["type"] for v in result["violations"]}
        assert "out_of_page" in types
        assert "title_block_intrusion" in types
        assert Path(path).read_bytes() == before

    def test_stale_plan_refused(self, tmp_path):
        path = _make_fixture(tmp_path)
        plan = _plan(schematic_path=path)
        assert plan.get("success") is True, plan
        with open(path, "ab") as fh:
            fh.write(b"\n")
        modified = Path(path).read_bytes()
        assert not os.path.exists(path + ".bak")
        result = _apply(plan_id=plan["plan_id"])
        assert result.get("reason") == "stale_plan", result
        assert Path(path).read_bytes() == modified
        assert not os.path.exists(path + ".bak")

    def test_wired_symbols_refused(self, tmp_path):
        path = _make_fixture(tmp_path, wired=True)
        plan = _plan(schematic_path=path)
        assert plan.get("success") is True, plan
        before = Path(path).read_bytes()
        assert not os.path.exists(path + ".bak")
        result = _apply(plan_id=plan["plan_id"])
        assert result.get("reason") == "wired_symbols", result
        wired = result["wired_symbols"]
        assert any(w["ref"] == "R101" and w["connection"] == "wire" for w in wired)
        assert any(w["ref"] == "U1" and w["connection"] == "label" for w in wired)
        assert Path(path).read_bytes() == before
        assert not os.path.exists(path + ".bak")

        # A rotation-only override still counts as moving and is refused.
        result2 = _apply(
            plan_id=plan["plan_id"],
            refs=["R101"],
            overrides={"R101": {"rotation_deg": 180}},
        )
        assert result2.get("reason") == "wired_symbols", result2
        assert Path(path).read_bytes() == before

    def test_unknown_plan_and_expired_plan(self, tmp_path, monkeypatch):
        out = _apply(plan_id="does-not-exist")
        assert out.get("reason") == "plan_not_found"

        path = _make_fixture(tmp_path)
        plan = _plan(schematic_path=path)
        import kcaa.tools.schematic_placement_plan_tools as mod

        base_now = mod._plan_now()
        monkeypatch.setattr(mod, "_plan_now", lambda: base_now + 3601.0)
        out = _apply(plan_id=plan["plan_id"])
        assert out.get("reason") == "plan_expired", out
        assert not os.path.exists(path + ".bak")


# ---------------------------------------------------------------------------
# Parallel branches, group ordering, destination collisions and real metrics
# ---------------------------------------------------------------------------


def _make_parallel_probe_fixture(tmp_path: Path) -> str:
    return _place_custom_fixture(
        tmp_path,
        name="parallel_probe.kicad_sch",
        libs=[(_IC4_LIB, "Test"), (_OPAMP_LIB, "Test")],
        placements=[
            ("Test:IC4", "U1", "IC4", 30.48, 100.33, 0, 1, "probe"),
            ("Test:OPAMP", "U2", "OPAMP", 60.96, 100.33, 0, 1, "probe"),
            ("Device:R_Small", "R101", "10k", 50.80, 120.65, 0, 1, "probe"),
            ("Device:R_Small", "R102", "10k", 66.04, 120.65, 0, 1, "probe"),
        ],
        wires=[
            # NET_A: U1.pin3 + R101.pin1 + R102.pin1
            (38.10, 97.79, 50.80, 118.11),
            (38.10, 97.79, 66.04, 118.11),
            # NET_B: U2.pin1 + R101.pin2 + R102.pin2
            (54.61, 97.79, 50.80, 123.19),
            (54.61, 97.79, 66.04, 123.19),
        ],
    )


def _make_pure_parallel_fixture(tmp_path: Path) -> str:
    return _place_custom_fixture(
        tmp_path,
        name="pure_parallel.kicad_sch",
        libs=[],
        placements=[
            ("Device:R_Small", "R101", "10k", 50.80, 100.33, 0, 1, "pair"),
            ("Device:R_Small", "R102", "10k", 60.96, 100.33, 0, 1, "pair"),
        ],
        wires=[
            (50.80, 97.79, 60.96, 97.79),  # both pin 1s
            (50.80, 102.87, 60.96, 102.87),  # both pin 2s
        ],
    )


def _make_group_order_fixture(tmp_path: Path) -> str:
    return _place_custom_fixture(
        tmp_path,
        name="group_order.kicad_sch",
        libs=[(_IC5_LIB, "Test"), (_VCC_LIB, "power"), (_GND_LIB, "power")],
        placements=[
            ("Test:IC5", "U801", "IC5", 30.48, 80.01, 0, 1, "A"),
            ("Test:IC5", "U802", "IC5", 50.80, 80.01, 0, 1, "B"),
            ("Test:IC5", "U803", "IC5", 71.12, 80.01, 0, 1, "C"),
            ("Test:IC5", "U804", "IC5", 91.44, 80.01, 0, 1, "D"),
            ("power:VCC", "#PWR90", "VCC", 10.16, 71.12, 0, 1, None),
            ("power:GND", "#PWR91", "GND", 10.16, 77.47, 0, 1, None),
        ],
        wires=[
            # GND shared by A, B, C, D (all pin 2s).
            (10.16, 77.47, 22.86, 77.47),
            (22.86, 77.47, 43.18, 77.47),
            (43.18, 77.47, 63.50, 77.47),
            (63.50, 77.47, 83.82, 77.47),
            # VCC shared by A, C, D only (B pin 1 must stay off this rail).
            (10.16, 71.12, 22.86, 71.12),
            (22.86, 71.12, 22.86, 74.93),
            (22.86, 71.12, 63.50, 71.12),
            (63.50, 71.12, 63.50, 74.93),
            (63.50, 71.12, 83.82, 71.12),
            (83.82, 71.12, 83.82, 74.93),
            # Signal hub: B connects to A, C, D.
            (43.18, 80.01, 22.86, 80.01),
            (43.18, 82.55, 63.50, 80.01),
            (43.18, 85.09, 43.18, 88.90),
            (43.18, 88.90, 83.82, 80.01),
        ],
    )


class TestParallelBranches:
    def _assert_vertical(self, move: dict, units_by_key: dict) -> None:
        unit = units_by_key[(move["ref"], move["unit"])]
        pins = _pin_positions_at(
            unit,
            move["to"]["x_mm"],
            move["to"]["y_mm"],
            move["to"]["rotation_deg"],
        )
        assert len(pins) == 2
        assert pins[0][2] == pytest.approx(pins[1][2], abs=1e-6)
        assert abs(pins[0][3] - pins[1][3]) > 1.0
        assert pins[0][3] < pins[1][3]  # pin 1 top convention

    def test_parallel_devices_share_two_nets_with_trunk_ics(self, tmp_path):
        path = _make_parallel_probe_fixture(tmp_path)
        plan = _plan(schematic_path=path, group_order=["probe"])
        assert plan.get("success") is True, plan
        moves = _move_map(plan)
        assert moves[("U1", 1)]["role"] == "ic"
        assert moves[("U2", 1)]["role"] == "ic"
        assert moves[("R101", 1)]["role"] == "parallel"
        assert moves[("R102", 1)]["role"] == "parallel"
        assert plan["metrics"]["alignment_violations"] == 0
        assert plan["metrics"]["orientation_inconsistency_count"] == 0

        trunk_row = moves[("U1", 1)]["row"]
        assert moves[("U2", 1)]["row"] == trunk_row
        assert moves[("U1", 1)]["col"] < moves[("U2", 1)]["col"]
        branch_rows = {moves[("R101", 1)]["row"], moves[("R102", 1)]["row"]}
        assert len(branch_rows) == 2
        assert trunk_row not in branch_rows

        trunk_y = moves[("U1", 1)]["to"]["y_mm"]
        branch_ys = {moves[("R101", 1)]["to"]["y_mm"], moves[("R102", 1)]["to"]["y_mm"]}
        assert min(branch_ys) < trunk_y < max(branch_ys)

        units_by_key = {u.key: u for u in _collect_units(safe_schematic(path))}
        self._assert_vertical(moves[("R101", 1)], units_by_key)
        self._assert_vertical(moves[("R102", 1)], units_by_key)
        assert plan == _plan(schematic_path=path, group_order=["probe"])

    def test_pure_two_resistor_parallel_group(self, tmp_path):
        path = _make_pure_parallel_fixture(tmp_path)
        plan = _plan(schematic_path=path, group_order=["pair"])
        assert plan.get("success") is True, plan
        moves = _move_map(plan)
        assert moves[("R101", 1)]["role"] == "parallel"
        assert moves[("R102", 1)]["role"] == "parallel"
        assert moves[("R101", 1)]["role"] != "series"
        assert moves[("R101", 1)]["row"] != moves[("R102", 1)]["row"]
        assert moves[("R101", 1)]["to"]["y_mm"] != moves[("R102", 1)]["to"]["y_mm"]
        units_by_key = {u.key: u for u in _collect_units(safe_schematic(path))}
        self._assert_vertical(moves[("R101", 1)], units_by_key)
        self._assert_vertical(moves[("R102", 1)], units_by_key)
        assert plan["metrics"]["alignment_violations"] == 0
        assert plan["metrics"]["orientation_inconsistency_count"] == 0


class TestGroupOrderConnectivity:
    def test_power_rails_do_not_dominate_signal_group_order(self, tmp_path):
        path = _make_group_order_fixture(tmp_path)
        plan = _plan(schematic_path=path)
        assert plan.get("success") is True, plan
        # Signal hub B must start the order; with VCC/GND weighted, every
        # pair would tie and alphabetical A would incorrectly win.
        assert [g["group"] for g in plan["groups"]] == ["B", "A", "C", "D"]


class TestDestinationCollisions:
    @staticmethod
    def _power_destination(path: str, order: list[str]) -> tuple[dict, tuple[float, float]]:
        plan = _plan(schematic_path=path, group_order=order)
        assert plan.get("success") is True, plan
        target = _move_map(plan)[("#PWR01", 1)]["to"]
        unit = next(
            u for u in _collect_units(safe_schematic(path)) if u.ref == "#PWR01" and u.unit == 1
        )
        _number, _name, px, py = _pin_positions_at(
            unit, target["x_mm"], target["y_mm"], target["rotation_deg"]
        )[0]
        return target, (px, py)

    def test_collects_all_hits_and_still_refuses_other_net_crossing_wire(self, tmp_path):
        path = _make_fixture(tmp_path)
        order = ["power", "input", "processing", "output"]
        target, (px, py) = self._power_destination(path, order)
        _append_drawing_nodes(
            path,
            [
                # Same-net wire + label at the planned destination pin.
                _wire_node(px - 5.08, py, px + 5.08, py),
                _label_node("VCC", px - 5.08, py),
                # Different-net wire crossing at the exact pin point.
                _wire_node(px, py - 5.08, px, py + 5.08),
                _label_node("OTHER_NET", px, py + 5.08),
            ],
        )
        before = Path(path).read_bytes()
        second = _plan(schematic_path=path, group_order=order)
        assert second.get("success") is True, second
        assert _move_map(second)[("#PWR01", 1)]["to"] == target

        result = _apply(plan_id=second["plan_id"], refs=["#PWR01"])
        assert result.get("reason") == "legality_failed", result
        collisions = [v for v in result["violations"] if v["type"].startswith("pin_")]
        assert len(collisions) == 1, collisions
        hit = collisions[0]
        assert hit["type"] == "pin_wire_collision"
        assert hit["connection"] == "wire"
        assert hit["ref"] == "#PWR01"
        assert hit["unit"] == 1
        assert hit["pin"] == "1"
        assert hit["pin_net"] == "VCC"
        assert hit["net"] == "OTHER_NET"
        assert Path(path).read_bytes() == before
        assert not os.path.exists(path + ".bak")

    def test_collects_all_hits_and_refuses_no_connect_with_same_net_wire(self, tmp_path):
        path = _make_fixture(tmp_path)
        order = ["power", "input", "processing", "output"]
        target, (px, py) = self._power_destination(path, order)
        _append_drawing_nodes(
            path,
            [
                _wire_node(px - 5.08, py, px + 5.08, py),
                _label_node("VCC", px - 5.08, py),
                _no_connect_node(px, py),
            ],
        )
        before = Path(path).read_bytes()
        second = _plan(schematic_path=path, group_order=order)
        assert second.get("success") is True, second
        result = _apply(plan_id=second["plan_id"], refs=["#PWR01"])
        assert result.get("reason") == "legality_failed", result
        collisions = [v for v in result["violations"] if v["type"].startswith("pin_")]
        assert [(v["connection"], v["type"], v["ref"], v["pin"]) for v in collisions] == [
            ("no_connect", "pin_no_connect_collision", "#PWR01", "1")
        ]
        assert Path(path).read_bytes() == before
        assert not os.path.exists(path + ".bak")

    def test_single_same_net_destination_hit_is_allowed(self, tmp_path):
        path = _make_fixture(tmp_path)
        order = ["power", "input", "processing", "output"]
        target, (px, py) = self._power_destination(path, order)
        _append_drawing_nodes(
            path,
            [
                _wire_node(px - 5.08, py, px + 5.08, py),
                _label_node("VCC", px - 5.08, py),
            ],
        )
        second = _plan(schematic_path=path, group_order=order)
        assert second.get("success") is True, second
        assert _move_map(second)[("#PWR01", 1)]["to"] == target

        result = _apply(plan_id=second["plan_id"], refs=["#PWR01"])
        assert result.get("success") is True, result
        assert result["metrics"]["alignment_violations"] == 0
        assert result["metrics"]["orientation_inconsistency_count"] == 0
        assert _positions(path)[("#PWR01", 1)] == pytest.approx(
            (target["x_mm"], target["y_mm"], float(target["rotation_deg"]))
        )
        assert os.path.exists(path + ".bak")

    def test_apply_refuses_pins_on_destination_wire_junction_label_no_connect(self, tmp_path):
        path = _make_fixture(tmp_path)
        order = ["power", "input", "processing", "output"]
        first = _plan(schematic_path=path, group_order=order)
        assert first.get("success") is True, first
        target = _move_map(first)[("U1", 1)]["to"]
        units = _collect_units(safe_schematic(path))
        u1 = next(u for u in units if u.ref == "U1" and u.unit == 1)
        pins = {
            number: (px, py)
            for number, _name, px, py in _pin_positions_at(
                u1, target["x_mm"], target["y_mm"], target["rotation_deg"]
            )
        }
        x1, y1 = pins["1"]
        x2, y2 = pins["2"]
        x3, y3 = pins["3"]
        x4, y4 = pins["4"]
        _append_drawing_nodes(
            path,
            [
                _wire_node(x3, y3, x3 + 5.08, y3),
                _label_node("OTHER_NET", x3 + 5.08, y3),
                _label_node("LABEL_NET", x4, y4),
                _junction_node(x2, y2),
                _no_connect_node(x1, y1),
            ],
        )
        before = Path(path).read_bytes()
        second = _plan(schematic_path=path, group_order=order)
        assert second.get("success") is True, second
        assert _move_map(second)[("U1", 1)]["to"] == target

        result = _apply(plan_id=second["plan_id"], refs=["U1"])
        assert result.get("reason") == "legality_failed", result
        collisions = [v for v in result["violations"] if str(v.get("type", "")).startswith("pin_")]
        by_page = {(v["connection"], v["pin"]): v for v in collisions}
        assert ("wire", "3") in by_page
        assert by_page[("wire", "3")]["type"] == "pin_wire_collision"
        assert by_page[("wire", "3")]["ref"] == "U1"
        assert by_page[("wire", "3")]["net"] == "OTHER_NET"
        assert ("label", "4") in by_page
        assert by_page[("label", "4")]["type"] == "pin_label_collision"
        assert by_page[("label", "4")]["net"] == "LABEL_NET"
        assert ("junction", "2") in by_page
        assert by_page[("junction", "2")]["type"] == "pin_wire_collision"
        assert ("no_connect", "1") in by_page
        assert by_page[("no_connect", "1")]["type"] == "pin_no_connect_collision"
        assert Path(path).read_bytes() == before
        assert not os.path.exists(path + ".bak")

    def test_own_no_connect_at_unchanged_destination_pin_is_allowed(self, tmp_path):
        path = _make_fixture(tmp_path, name="own_no_connect.kicad_sch")
        order = ["power", "input", "processing", "output"]
        u1 = next(u for u in _collect_units(safe_schematic(path)) if u.ref == "U1" and u.unit == 1)
        _number, _name, px, py = _pin_positions_at(u1, u1.x, u1.y, u1.rot_int)[0]
        _append_drawing_nodes(path, [_no_connect_node(px, py)])
        plan = _plan(schematic_path=path, group_order=order)
        assert plan.get("success") is True, plan

        result = _apply(
            plan_id=plan["plan_id"],
            refs=["U1"],
            overrides={
                "U1": {
                    "x_mm": u1.x,
                    "y_mm": u1.y,
                    "rotation_deg": u1.rot_int,
                }
            },
        )
        assert result.get("success") is True, result
        assert not any(
            v.get("type") == "pin_no_connect_collision" for v in result.get("violations", [])
        )
        assert _positions(path)[("U1", 1)] == pytest.approx((u1.x, u1.y, float(u1.rot_int)))
        assert os.path.exists(path + ".bak")

    def test_moving_pin_onto_another_pins_no_connect_is_still_refused(self, tmp_path):
        path = _make_fixture(tmp_path, name="foreign_no_connect.kicad_sch")
        order = ["power", "input", "processing", "output"]
        u1 = next(u for u in _collect_units(safe_schematic(path)) if u.ref == "U1" and u.unit == 1)
        _number, _name, px, py = _pin_positions_at(u1, u1.x, u1.y, u1.rot_int)[0]
        _append_drawing_nodes(path, [_no_connect_node(px, py)])
        before = Path(path).read_bytes()
        plan = _plan(schematic_path=path, group_order=order)
        assert plan.get("success") is True, plan

        result = _apply(
            plan_id=plan["plan_id"],
            refs=["#PWR01"],
            overrides={"#PWR01": {"x_mm": px, "y_mm": py}},
        )
        assert result.get("reason") == "legality_failed", result
        collisions = [
            v for v in result["violations"] if v.get("type") == "pin_no_connect_collision"
        ]
        assert [(v["ref"], v["pin"], v["connection"]) for v in collisions] == [
            ("#PWR01", "1", "no_connect")
        ]
        assert Path(path).read_bytes() == before
        assert not os.path.exists(path + ".bak")


class TestPlanMetrics:
    def test_alignment_metric_uses_canonical_anchors_and_geometry(self, tmp_path):
        path = _make_fixture(tmp_path, connectivity_wires=True)
        order = ["power", "input", "processing", "output"]
        plan = _plan(schematic_path=path, group_order=order)
        assert plan.get("success") is True, plan
        units_by_key = {u.key: u for u in _collect_units(safe_schematic(path))}
        row_anchors = {
            (g["group"], row["row"]): row["y_mm"] for g in plan["groups"] for row in g["rows"]
        }
        col_anchors = {
            (g["group"], col["col"]): col["x_mm"] for g in plan["groups"] for col in g["cols"]
        }
        assert (
            _alignment_violations(
                plan["moves"],
                units_by_key=units_by_key,
                row_anchors=row_anchors,
                col_anchors=col_anchors,
            )
            == 0
        )

        bad = copy.deepcopy(plan["moves"])
        r101 = next(m for m in bad if m["ref"] == "R101" and m["unit"] == 1)
        r101["to"]["y_mm"] += 1.27
        assert (
            _alignment_violations(
                bad,
                units_by_key=units_by_key,
                row_anchors=row_anchors,
                col_anchors=col_anchors,
            )
            > 0
        )

        # A single-member row must still be checked against its canonical
        # row anchor (the old regroup-and-compare implementation returned 0).
        single = [copy.deepcopy(next(m for m in plan["moves"] if m["ref"] == "C101"))]
        single[0]["to"]["y_mm"] += 1.27
        assert _alignment_violations(single, row_anchors=row_anchors) > 0

    def test_orientation_metric_detects_rule_deviation(self, tmp_path, monkeypatch):
        path = _make_fixture(tmp_path, connectivity_wires=True)
        order = ["power", "input", "processing", "output"]
        import kcaa.tools.schematic_placement_plan_tools as mod

        original = mod._choose_rotation

        def wrong_u1(unit, role):
            rotation, rationale = original(unit, role)
            if unit.ref == "U1":
                return (180 if rotation != 180 else 90), rationale
            return rotation, rationale

        monkeypatch.setattr(mod, "_choose_rotation", wrong_u1)
        plan = _plan(schematic_path=path, group_order=order)
        assert plan.get("success") is True, plan
        assert plan["metrics"]["orientation_inconsistency_count"] >= 1


class TestMirrorOrientation:
    def test_multi_pin_pin1_rule_accounts_for_existing_mirror(self, tmp_path):
        path = _make_fixture(tmp_path)
        unit = next(
            u for u in _collect_units(safe_schematic(path)) if u.ref == "U1" and u.unit == 1
        )
        assert unit.mirror is None
        assert _expected_rotation_for_role(unit, "ic") == 0

        unit.mirror = "x"
        assert _expected_rotation_for_role(unit, "ic") == 180
        rotation, rationale = _choose_rotation(unit, "ic")
        assert rotation == 180
        assert "mirror" in rationale
        pins = {
            number: (px, py)
            for number, _name, px, py in _pin_positions_at(unit, 0.0, 0.0, rotation)
        }
        assert pins["1"][0] < pins["3"][0]

        unit.mirror = "y"
        assert _expected_rotation_for_role(unit, "ic") == 0
        rotation_y, _rationale_y = _choose_rotation(unit, "ic")
        pins_y = {
            number: (px, py)
            for number, _name, px, py in _pin_positions_at(unit, 0.0, 0.0, rotation_y)
        }
        assert pins_y["1"][0] < pins_y["3"][0]


class TestMixedShapeAlignmentConsistency:
    def test_mixed_shape_plan_apply_review_clean_and_predicted(self, tmp_path):
        path = _make_mixed_shape_fixture(tmp_path)
        order = ["connectors", "power", "sensing", "series", "mech"]
        before = Path(path).read_bytes()

        plan = _plan(schematic_path=path, group_order=order, min_clearance_mm=2.54)
        assert plan.get("success") is True, plan
        assert plan["violations"] == []
        assert plan["metrics"]["group_count"] == 5
        assert plan["metrics"]["placed_symbol_count"] == 17
        assert plan["metrics"]["moved_count"] == 17
        assert [g["group"] for g in plan["groups"]] == order
        assert plan["metrics"]["alignment_violations"] == 0
        predicted = plan["predicted_review"]
        assert plan["predicted_review_clean"] is True
        assert predicted["clean"] is True
        assert predicted["alignment_violations"] == 0
        assert predicted["alignment_deviations"] == []
        assert predicted["alignment_max_deviation_mm"] == 0.0
        assert predicted["alignment_baselines"]
        assert Path(path).read_bytes() == before
        assert not Path(path + ".bak").exists()

        applied = _apply(plan_id=plan["plan_id"])
        assert applied.get("success") is True, applied
        assert applied["applied_count"] == 17
        assert applied["metrics"]["alignment_violations"] == 0
        _assert_no_layout_violations(path)

        _connect_mixed_shape_fixture(path)
        review = _review(schematic_path=path)
        assert review.get("success") is True, review
        assert review["clean"] is True, review
        assert review["summary"]["violation_count"] == 0
        assert review["summary"]["blocking_violation_count"] == 0
        assert review["summary"]["ungrouped_count"] == 0
        assert review["summary"]["unplaced_count"] == 0
        assert review["summary"]["isolated_count"] == 0
        assert review["summary"]["same_kind_misaligned_count"] == 0
        assert review["metrics"]["alignment_violations"] == 0
        assert review["metrics"]["alignment_deviations"] == []
        assert review["metrics"]["alignment_baselines"] == predicted["alignment_baselines"]
        assert review["metrics"]["alignment_max_deviation_mm"] == 0.0
        assert review["metrics"]["alignment_violations"] == predicted["alignment_violations"]
        assert review["metrics"]["alignment_deviations"] == predicted["alignment_deviations"]
        assert (
            review["metrics"]["alignment_max_deviation_mm"]
            == predicted["alignment_max_deviation_mm"]
        )

    def test_prediction_reports_nonzero_alignment_deviation_fields(self, tmp_path):
        path = _make_mixed_shape_fixture(tmp_path)
        units = _collect_units(safe_schematic(path))
        positions = {unit.key: (unit.x, unit.y, unit.rot_int) for unit in units}
        j2 = next(unit for unit in units if unit.key == ("J2", 1))
        positions[j2.key] = (j2.x, j2.y + 1.27, j2.rot_int)
        bboxes = {unit.key: _world_bbox_at(unit, *positions[unit.key]) for unit in units}

        predicted = _predicted_alignment_review(units, bboxes, positions)

        assert predicted["clean"] is False
        assert predicted["alignment_violations"] == 1
        assert predicted["alignment_max_deviation_mm"] == pytest.approx(1.27)
        assert predicted["alignment_deviations"] == [
            {
                "rule": "alignment_violation",
                "type": "alignment_violation",
                "group": "connectors",
                "axis": "row",
                "ref": "J2",
                "unit": 1,
                "baseline_mm": 31.27,
                "reference_mm": 30.0,
                "deviation_mm": 1.27,
                "x_mm": 30.0,
                "y_mm": 31.27,
                "message": "J2 unit 1 breaks connectors row baseline by 1.2700 mm",
            }
        ]
        assert predicted["alignment_baselines"]

    def test_plan_metrics_follow_nonzero_predicted_review(self, tmp_path, monkeypatch):
        path = _make_mixed_shape_fixture(tmp_path)
        original = placement_mod._predicted_alignment_review

        def shifted_prediction(units, bboxes, positions):
            shifted = dict(positions)
            key = ("J2", 1)
            x, y, rotation = shifted[key]
            shifted[key] = (x, y + 1.27, rotation)
            shifted_bboxes = {unit.key: _world_bbox_at(unit, *shifted[unit.key]) for unit in units}
            return original(units, shifted_bboxes, shifted)

        monkeypatch.setattr(placement_mod, "_predicted_alignment_review", shifted_prediction)
        order = ["connectors", "power", "sensing", "series", "mech"]
        plan = _plan(schematic_path=path, group_order=order, min_clearance_mm=2.54)
        assert plan.get("success") is True, plan
        predicted = plan["predicted_review"]
        assert plan["predicted_review_clean"] is False
        assert predicted["clean"] is False
        assert predicted["alignment_violations"] == 1
        assert plan["metrics"]["alignment_violations"] == predicted["alignment_violations"]
        assert predicted["alignment_deviations"] == [
            {
                "rule": "alignment_violation",
                "type": "alignment_violation",
                "group": "connectors",
                "axis": "row",
                "ref": "J2",
                "unit": 1,
                "baseline_mm": 12.7,
                "reference_mm": 11.43,
                "deviation_mm": 1.27,
                "x_mm": 15.24,
                "y_mm": 12.7,
                "message": "J2 unit 1 breaks connectors row baseline by 1.2700 mm",
                "sheet_path": f"/{_SCH_UUID}",
                "sheet_file": "mixed_shape.kicad_sch",
            }
        ]
        assert predicted["alignment_baselines"]
