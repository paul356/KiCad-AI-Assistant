"""Tests for ``schematic_plan_wiring`` and ``schematic_apply_wiring_plan``.

Fixtures copy ``tools_test.kicad_sch`` and append grid-aligned resistors,
power symbols, labels, wires and junctions so connectivity, routing, labels,
conflicts, overrides, stale/expired plans and netlist equivalence can be
exercised without depending on ``kicad-cli``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import uuid

import pytest
import sexpdata

from kcaa.tools import schematic_wiring_plan_tools as wiring
from kcaa.tools.schematic_group_tools import _GROUP_PROPERTY, _set_sym_property
from kcaa.tools.schematic_placement_plan_tools import (
    GRID_MM,
    _build_connectivity,
    _collect_units,
    _current_bbox,
    _extract_drawing_items,
    _read_raw_schematic,
)
from kcaa.tools.symbol_edit_tools import (
    _add_lib_symbol,
    _build_placed_symbol,
    _cached_lib_symbol_raw,
)
from kcaa.utils.schematic_sexp_utils import save_schematic
from kcaa.utils.skip_compat import safe_schematic

TOOLS_FIXTURE = Path(__file__).parent / "fixtures" / "tools_test.kicad_sch"
_ROOT_UUID = "3464dcbd-1ccc-4401-a327-014edd11314f"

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


_VCC_PLAIN_LIB = """
(symbol "VCC"
  (power)
  (property "Reference" "#PWR" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Value" "VCC" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
  (symbol "VCC_0_1")
  (symbol "VCC_1_1"
    (pin power_in line (at 0 0 90) (length 0)
      (name "VCC" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
)
"""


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
    wiring.register_schematic_wiring_plan_tools(mock)
    return mock.tools


def _plan(**kwargs):
    return asyncio.run(_tools()["schematic_plan_wiring"](**kwargs))


def _apply(**kwargs):
    return asyncio.run(_tools()["schematic_apply_wiring_plan"](**kwargs))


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
            [sexpdata.Symbol("type"), sexpdata.Symbol("default")],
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


def _remove_backup(path: str) -> None:
    bak = Path(str(path) + ".bak")
    if bak.exists():
        bak.unlink()


def _add_resistor(sch, ref: str, x: float, y: float) -> None:
    raw = _cached_lib_symbol_raw(sch, "Device:R_Small")
    sch.new_from_list(
        _build_placed_symbol(
            "Device:R_Small",
            x,
            y,
            0,
            1,
            ref,
            "10k",
            _ROOT_UUID,
            "fixture",
            raw,
        )
    )


def _make_fixture(
    tmp_path: Path,
    *,
    name: str = "wiring.kicad_sch",
    resistors: list[tuple[str, float, float]] | None = None,
    power: list[tuple[str, float, float] | tuple[str, float, float, str]] | None = None,
    groups: dict[str, str] | None = None,
    wires: list[tuple[float, float, float, float]] | None = None,
    labels: list[tuple[str, float, float]] | None = None,
    extra_nodes: list[list] | None = None,
    power_stem: bool = False,
) -> str:
    path = tmp_path / name
    shutil.copy(TOOLS_FIXTURE, path)
    sch = safe_schematic(str(path))
    vcc_raw = sexpdata.loads(_VCC_LIB if power_stem else _VCC_PLAIN_LIB)
    _add_lib_symbol(sch.lib_symbols, vcc_raw, "power")
    for ref, x, y in resistors or []:
        _add_resistor(sch, ref, x, y)
    for power_entry in power or []:
        if len(power_entry) == 4:
            ref, x, y, value = power_entry
        else:
            ref, x, y = power_entry
            value = "VCC"
        sch.new_from_list(
            _build_placed_symbol(
                "power:VCC",
                x,
                y,
                0,
                1,
                ref,
                value,
                _ROOT_UUID,
                "fixture",
                vcc_raw,
            )
        )
    for x1, y1, x2, y2 in wires or []:
        sch.new_from_list(_wire_node(x1, y1, x2, y2))
    for text, x, y in labels or []:
        sch.new_from_list(_label_node(text, x, y))
    for node in extra_nodes or []:
        sch.new_from_list(node)
    save_schematic(str(path), sch)
    _remove_backup(str(path))
    sch = safe_schematic(str(path))
    for sym in sch.symbol:
        ref = sym.property.Reference.value
        group = (groups or {}).get(ref)
        if group:
            _set_sym_property(sym, _GROUP_PROPERTY, group)
    save_schematic(str(path), sch)
    _remove_backup(str(path))
    return str(path)


def _pin_coords(path: str) -> dict[tuple[str, str], tuple[float, float]]:
    sch = safe_schematic(path)
    out: dict[tuple[str, str], tuple[float, float]] = {}
    for unit in _collect_units(sch):
        for pin in unit.current_pins:
            out[(unit.ref, str(pin["number"]))] = (float(pin["x"]), float(pin["y"]))
    return out


def _on_grid(value: float) -> bool:
    return abs(value - round(value / GRID_MM) * GRID_MM) < 1e-3


def _all_net_segment_points(net: dict) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for seg in net["segments"]:
        pts.extend([(seg["x1"], seg["y1"]), (seg["x2"], seg["y2"])])
    return pts


def _assert_segments_avoid_bodies(path: str, net: dict) -> None:
    sch = safe_schematic(path)
    units = _collect_units(sch)
    boxes = [(u.ref, u.unit, _current_bbox(u)) for u in units]
    pins = [
        (u.ref, str(p["number"]), float(p["x"]), float(p["y"]))
        for u in units
        for p in u.current_pins
    ]
    _fp, _text, tree = _read_raw_schematic(path)
    drawing = _extract_drawing_items(tree)
    existing_wires = [tuple(float(v) for v in w) for w in drawing.get("wires", [])]
    existing_labels = [
        (
            str(lbl["text"]),
            wiring._label_bbox(
                float(lbl["x"]),
                float(lbl["y"]),
                float(lbl["angle"]),
                wiring._label_text_width(str(lbl["text"])),
            ),
        )
        for lbl in wiring._extract_labels_full(tree)
    ]
    for seg in net["segments"]:
        ax, ay, bx, by = (
            float(seg["x1"]),
            float(seg["y1"]),
            float(seg["x2"]),
            float(seg["y2"]),
        )
        for ref, unit, box in boxes:
            if wiring._segment_enters_bbox_open(ax, ay, bx, by, box):
                raise AssertionError(
                    f"segment {seg} enters symbol {ref}.{unit} bbox "
                    f"({box.min_x},{box.min_y})-({box.max_x},{box.max_y})"
                )
        for ref, pin, px, py in pins:
            if wiring._point_on_open_segment(px, py, ax, ay, bx, by, 0.01):
                raise AssertionError(f"segment {seg} crosses pin {ref}.{pin} at ({px},{py})")
        for other in existing_wires:
            cx, cy, dx, dy = other
            h1 = abs(ay - by) <= 1e-9
            v1 = abs(ax - bx) <= 1e-9
            h2 = abs(cy - dy) <= 1e-9
            v2 = abs(cx - dx) <= 1e-9
            hit = False
            if h1 and h2 and abs(ay - cy) <= 0.01:
                hit = max(min(ax, bx), min(cx, dx)) <= min(max(ax, bx), max(cx, dx)) + 0.01
            elif v1 and v2 and abs(ax - cx) <= 0.01:
                hit = max(min(ay, by), min(cy, dy)) <= min(max(ay, by), max(cy, dy)) + 0.01
            elif h1 and v2:
                hit = (
                    min(ax, bx) - 0.01 <= cx <= max(ax, bx) + 0.01
                    and min(cy, dy) - 0.01 <= ay <= max(cy, dy) + 0.01
                )
            elif v1 and h2:
                hit = (
                    min(ay, by) - 0.01 <= cy <= max(ay, by) + 0.01
                    and min(cx, dx) - 0.01 <= ax <= max(cx, dx) + 0.01
                )
            if hit:
                raise AssertionError(f"segment {seg} conflicts with existing wire {other}")
        for text, box in existing_labels:
            if wiring._segment_enters_bbox_open(ax, ay, bx, by, box):
                raise AssertionError(f"segment {seg} enters existing label {text!r} bbox {box}")


def _partition(path: str) -> list[frozenset]:
    _fp, _text, tree = _read_raw_schematic(path)
    drawing = _extract_drawing_items(tree)
    sch = safe_schematic(path)
    units = _collect_units(sch)
    pin_to_net, _net_pins, _power, _ground = _build_connectivity(units, drawing)
    # Compare pin equivalence by actual (ref, unit, pin) keys.
    exact: dict[str, set] = {}
    for key, net in pin_to_net.items():
        exact.setdefault(net, set()).add(key)
    return sorted((frozenset(v) for v in exact.values()), key=lambda s: sorted(s))


# ---------------------------------------------------------------------------
# Plan: read-only, determinism, grid, T-branch and power skip
# ---------------------------------------------------------------------------


def test_plan_read_only_deterministic_and_t_branch(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 76.2, 50.8),
            ("RC", 63.5, 63.5),
        ],
        power=[
            ("#PWR01", 50.8, 48.26),
            ("#PWR02", 76.2, 48.26),
            ("#PWR03", 63.5, 60.96),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g1"},
    )
    before_bytes = Path(path).read_bytes()
    before_mtime = Path(path).stat().st_mtime_ns

    first = _plan(schematic_path=path, nets=["VCC"], use_power_symbols=False)
    second = _plan(schematic_path=path, nets=["VCC"], use_power_symbols=False)
    assert first["success"] is True, first
    assert first == second
    assert first["plan_id"] == second["plan_id"]
    assert Path(path).read_bytes() == before_bytes
    assert Path(path).stat().st_mtime_ns == before_mtime
    assert not Path(path + ".bak").exists()

    assert first["parameters"]["grid_mm"] == 1.27
    net = first["nets"][0]
    assert net["net"] == "VCC"
    assert net["name_source"] == "existing"
    assert len(net["spans"]) == 2
    assert len(net["segments"]) >= 3
    assert len(net["junctions"]) >= 1
    for x, y in _all_net_segment_points(net):
        assert _on_grid(x) and _on_grid(y), (x, y)
    for j in net["junctions"]:
        assert _on_grid(j["x"]) and _on_grid(j["y"])
    assert first["metrics"]["junction_count"] == len(net["junctions"])


def test_power_net_skipped_by_default(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 76.2, 50.8)],
        power=[("#PWR01", 50.8, 48.26), ("#PWR02", 76.2, 48.26)],
        groups={"RA": "g1", "RB": "g2"},
    )
    result = _plan(schematic_path=path, nets=["VCC"])
    assert result["success"] is True, result
    net = result["nets"][0]
    assert net["skipped"] and all(s["reason"] == "power_symbol" for s in net["skipped"])
    assert net["segments"] == []
    assert net["labels"] == []


# ---------------------------------------------------------------------------
# Apply full: junction, connectivity, backup, partition, repeat stale
# ---------------------------------------------------------------------------


def test_apply_full_t_branch_junction_and_partition(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 76.2, 50.8),
            ("RC", 63.5, 63.5),
        ],
        power=[
            ("#PWR01", 50.8, 48.26),
            ("#PWR02", 76.2, 48.26),
            ("#PWR03", 63.5, 60.96),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g1"},
    )
    before_partition = _partition(path)
    plan = _plan(schematic_path=path, nets=["VCC"], use_power_symbols=False)
    assert plan["success"] is True, plan
    net = plan["nets"][0]
    assert net["junctions"], "T-branch net must plan a junction"
    _assert_segments_avoid_bodies(path, net)

    result = _apply(plan_id=plan["plan_id"], schematic_path=path)
    assert result["success"] is True, result
    assert result["applied"]["segments"] == len(net["segments"])
    assert result["applied"]["junctions"] == len(net["junctions"])
    assert result["applied"]["labels"] == len(net["labels"])
    assert result["applied"]["items"] == sorted(
        [s["id"] for s in net["segments"]]
        + [j["id"] for j in net["junctions"]]
        + [l["id"] for l in net["labels"]]
    )
    assert Path(result["backup_path"]).exists()
    assert _partition(path) == before_partition

    sch = safe_schematic(path)
    assert len(list(sch.wire)) >= len(net["segments"])
    assert len(list(sch.junction)) >= len(net["junctions"])
    # All saved wire geometry remains on the 1.27 mm grid.
    for wire in sch.wire:
        for val in (wire.start.value[0], wire.start.value[1], wire.end.value[0], wire.end.value[1]):
            assert _on_grid(float(val))

    # Applying the same plan again is stale (file fingerprint changed).
    again = _apply(plan_id=plan["plan_id"], schematic_path=path)
    assert again["reason"] == "stale_plan"


# ---------------------------------------------------------------------------
# Cross-group label plan/apply and overrides
# ---------------------------------------------------------------------------


def test_cross_group_generates_labels_and_apply(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 76.2, 50.8)],
        power=[("#PWR01", 50.8, 48.26), ("#PWR02", 76.2, 48.26)],
        groups={"RA": "g1", "RB": "g2"},
    )
    before_partition = _partition(path)
    plan = _plan(
        schematic_path=path,
        nets=["VCC"],
        cross_group="label",
        use_power_symbols=False,
    )
    assert plan["success"] is True, plan
    net = plan["nets"][0]
    assert net["net"] == "VCC"
    assert net["strategy"]["cross_group"] == "label"
    assert len(net["labels"]) == 2
    assert all(lbl["text"] == "VCC" and lbl["label_type"] == "local" for lbl in net["labels"])
    assert all(edge["status"] == "labelled" for edge in net["edges"])

    result = _apply(plan_id=plan["plan_id"], schematic_path=path)
    assert result["success"] is True, result
    assert result["applied"]["labels"] == 2
    assert result["applied"]["per_net"][0]["label_names"] == ["VCC"]
    assert _partition(path) == before_partition
    sch = safe_schematic(path)
    labels = list(sch.label)
    assert sum(1 for lbl in labels if str(lbl.value) == "VCC") >= 2


def test_apply_override_strategy_and_existing_label_name_rules(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 76.2, 50.8)],
        power=[("#PWR01", 50.8, 48.26), ("#PWR02", 76.2, 48.26)],
        groups={"RA": "g1", "RB": "g2"},
    )
    plan = _plan(
        schematic_path=path,
        nets=["VCC"],
        cross_group="label",
        use_power_symbols=False,
    )
    assert plan["success"] is True, plan
    before_partition = _partition(path)

    wire_result = _apply(
        plan_id=plan["plan_id"],
        schematic_path=path,
        net_strategies={"VCC": "wire"},
    )
    assert wire_result["success"] is True, wire_result
    assert wire_result["applied"]["segments"] > 0
    assert wire_result["applied"]["labels"] == 0
    assert wire_result["applied"]["per_net"][0]["cross_group"] == "wire"
    assert _partition(path) == before_partition

    # Existing named net: a different label name is rejected, same name is a
    # no-op rename that still produces the normal labels.
    path2 = _make_fixture(
        tmp_path,
        name="wiring_label_name.kicad_sch",
        resistors=[("RA", 50.8, 50.8), ("RB", 76.2, 50.8)],
        power=[("#PWR01", 50.8, 48.26), ("#PWR02", 76.2, 48.26)],
        groups={"RA": "g1", "RB": "g2"},
    )
    plan2 = _plan(
        schematic_path=path2,
        nets=["VCC"],
        cross_group="label",
        use_power_symbols=False,
    )
    assert plan2["success"] is True, plan2
    part_before = _partition(path2)
    before = Path(path2).read_bytes()
    bad = _apply(
        plan_id=plan2["plan_id"],
        schematic_path=path2,
        label_names={"VCC": "MY_VCC"},
    )
    assert bad["reason"] == "invalid_argument", bad
    assert "cannot rename existing net" in bad["error"]
    assert Path(path2).read_bytes() == before
    assert not Path(path2 + ".bak").exists()
    res_same = _apply(
        plan_id=plan2["plan_id"],
        schematic_path=path2,
        label_names={"VCC": "VCC"},
    )
    assert res_same["success"] is True, res_same
    assert res_same["applied"]["labels"] == 2
    assert res_same["applied"]["per_net"][0]["label_names"] == ["VCC"]
    assert _partition(path2) == part_before
    sch2 = safe_schematic(path2)
    assert sum(1 for lbl in sch2.label if str(lbl.value) == "VCC") >= 2


def test_existing_label_noop_and_anonymous_label_override(tmp_path):
    # Existing same-name label clusters are already connected: no wire/label.
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
        groups={"RA": "g1", "RB": "g1"},
        labels=[("N1", 50.8, 48.26), ("N1", 63.5, 48.26)],
    )
    plan = _plan(schematic_path=path, nets=["N1"])
    assert plan["success"] is True, plan
    net = plan["nets"][0]
    assert net["segments"] == []
    assert net["labels"] == []
    assert any(s["reason"] == "existing_label" for s in net["skipped"])
    before = Path(path).read_bytes()
    bad = _apply(
        plan_id=plan["plan_id"],
        schematic_path=path,
        label_names={"N1": "FOO"},
    )
    assert bad["reason"] == "invalid_argument", bad
    assert "cannot rename existing net" in bad["error"]
    same = _apply(
        plan_id=plan["plan_id"],
        schematic_path=path,
        label_names={"N1": "N1"},
    )
    assert same["success"] is True, same
    assert same["applied"]["labels"] == 0
    assert same["applied"]["segments"] == 0
    assert Path(path).read_bytes() == before
    assert not Path(path + ".bak").exists()

    # Anonymous net override gives it an explicit label name.
    path2 = _make_fixture(
        tmp_path,
        name="wiring_anonymous.kicad_sch",
        resistors=[("RA", 50.8, 50.8)],
        groups={"RA": "g1"},
    )
    all_plan = _plan(schematic_path=path2)
    anon = next(
        n
        for n in all_plan["nets"]
        if n["name_source"] == "generated"
        and any(p["ref"] == "RA" and p["pin"] == "1" for p in n["pins"])
    )
    anon_name = anon["net"]
    plan2 = _plan(schematic_path=path2, nets=[anon_name])
    assert plan2["success"] is True, plan2
    applied = _apply(
        plan_id=plan2["plan_id"],
        schematic_path=path2,
        label_names={anon_name: "MY_ANON"},
    )
    assert applied["success"] is True, applied
    assert applied["applied"]["labels"] >= 1
    assert applied["applied"]["per_net"][0]["label_names"] == ["MY_ANON"]
    sch = safe_schematic(path2)
    assert any(str(lbl.value) == "MY_ANON" for lbl in sch.label)


# ---------------------------------------------------------------------------
# Subsets / item selection / validation
# ---------------------------------------------------------------------------


def test_apply_subset_nets_and_items(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 63.5, 50.8),
            ("RC", 50.8, 76.2),
            ("RD", 63.5, 76.2),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g1", "RD": "g1"},
        power=[
            ("#PWR01", 50.8, 48.26, "N1"),
            ("#PWR02", 63.5, 48.26, "N1"),
            ("#PWR03", 50.8, 73.66, "N2"),
            ("#PWR04", 63.5, 73.66, "N2"),
        ],
    )
    plan = _plan(schematic_path=path, nets=["N1", "N2"], use_power_symbols=False)
    assert plan["success"] is True, plan
    by_name = {n["net"]: n for n in plan["nets"]}
    assert by_name["N1"]["segments"] and by_name["N2"]["segments"]

    # Subset by net.
    r1 = _apply(plan_id=plan["plan_id"], schematic_path=path, nets=["N1"])
    assert r1["success"] is True, r1
    assert r1["applied"]["nets"] == ["N1"]
    assert all(i.startswith("N1/") for i in r1["applied"]["items"])
    assert r1["applied"]["segments"] == len(by_name["N1"]["segments"])

    # Subset by a single item on a fresh copy.
    path2 = _make_fixture(
        tmp_path,
        name="wiring_items.kicad_sch",
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 63.5, 50.8),
            ("RC", 50.8, 76.2),
            ("RD", 63.5, 76.2),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g1", "RD": "g1"},
        power=[
            ("#PWR01", 50.8, 48.26, "N1"),
            ("#PWR02", 63.5, 48.26, "N1"),
            ("#PWR03", 50.8, 73.66, "N2"),
            ("#PWR04", 63.5, 73.66, "N2"),
        ],
    )
    plan2 = _plan(schematic_path=path2, nets=["N1", "N2"], use_power_symbols=False)
    item_id = plan2["nets"][0]["segments"][0]["id"]
    r2 = _apply(plan_id=plan2["plan_id"], schematic_path=path2, items=[item_id])
    assert r2["success"] is True, r2
    assert r2["applied"]["items"] == [item_id]
    assert r2["applied"]["segments"] == 1


def test_apply_rejects_invalid_arguments_without_writing(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
        groups={"RA": "g1", "RB": "g1"},
        labels=[("N1", 50.8, 48.26), ("N1", 63.5, 48.26)],
    )
    plan = _plan(schematic_path=path, nets=["N1"])
    assert plan["success"] is True
    before = Path(path).read_bytes()
    assert not Path(path + ".bak").exists()

    bad_calls = [
        {"nets": ["NOPE"]},
        {"items": ["N1/NOPE"]},
        {"net_strategies": {"N1": "bogus"}},
        {"net_strategies": {"NOPE": "wire"}},
        {"label_names": {"N1": " bad "}},
        {"label_names": {"N1": ""}},
        {"label_names": {"N1": "line1\nline2"}},
        {"schematic_path": str(tmp_path / "other.kicad_sch")},
        {"schematic_path": ""},
    ]
    for extra in bad_calls:
        kwargs = {"plan_id": plan["plan_id"], "schematic_path": path}
        kwargs.update(extra)
        res = _apply(**kwargs)
        assert res["reason"] == "invalid_argument", res
        assert Path(path).read_bytes() == before
        assert not Path(path + ".bak").exists()


# ---------------------------------------------------------------------------
# Expired / unknown / stale plan
# ---------------------------------------------------------------------------


def test_unknown_expired_and_stale_plan(tmp_path, monkeypatch):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
        groups={"RA": "g1", "RB": "g1"},
        labels=[("N1", 50.8, 48.26), ("N1", 63.5, 48.26)],
    )
    unknown = _apply(plan_id="missing-plan", schematic_path=path)
    assert unknown["reason"] == "plan_not_found"

    monkeypatch.setattr(wiring, "_plan_now", lambda: 1000.0)
    plan = _plan(schematic_path=path, nets=["N1"])
    assert plan["success"] is True
    monkeypatch.setattr(wiring, "_plan_now", lambda: 1000.0 + 3601.0)
    expired = _apply(plan_id=plan["plan_id"], schematic_path=path)
    assert expired["reason"] == "plan_expired"

    monkeypatch.setattr(wiring, "_plan_now", lambda: 2000.0)
    plan2 = _plan(schematic_path=path, nets=["N1"])
    assert plan2["success"] is True
    # External edit changes the fingerprint -> stale_plan, no write, no new .bak.
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n")
    before = Path(path).read_bytes()
    stale = _apply(plan_id=plan2["plan_id"], schematic_path=path)
    assert stale["reason"] == "stale_plan"
    assert Path(path).read_bytes() == before
    assert not Path(path + ".bak").exists()


# ---------------------------------------------------------------------------
# Conflicts
# ---------------------------------------------------------------------------


def test_conflict_is_reported_and_blocks_only_selected_net(tmp_path):
    # N2 pins surrounded by an existing wire box: no collision-free route.
    box_wires = [
        (49.53, 72.39, 49.53, 74.93),
        (52.07, 72.39, 52.07, 74.93),
        (49.53, 72.39, 52.07, 72.39),
        (49.53, 74.93, 52.07, 74.93),
    ]
    path = _make_fixture(
        tmp_path,
        resistors=[
            ("RA", 50.8, 55.88),
            ("RB", 63.5, 55.88),
            ("RC", 50.8, 76.2),
            ("RD", 63.5, 76.2),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g1", "RD": "g1"},
        power=[
            ("#PWR01", 50.8, 53.34, "N1"),
            ("#PWR02", 63.5, 53.34, "N1"),
            ("#PWR03", 50.8, 73.66, "N2"),
            ("#PWR04", 63.5, 73.66, "N2"),
        ],
        wires=box_wires,
    )
    plan = _plan(schematic_path=path, nets=["N1", "N2"], use_power_symbols=False)
    assert plan["success"] is True, plan
    by_name = {n["net"]: n for n in plan["nets"]}
    assert by_name["N2"]["conflicts"], plan
    conflict = by_name["N2"]["conflicts"][0]
    assert conflict["reason"] in (
        "blocked_path",
        "existing_wire",
        "existing_label",
        "label_no_space",
    )
    assert conflict["pins"]

    before = Path(path).read_bytes()
    res = _apply(plan_id=plan["plan_id"], schematic_path=path, nets=["N2"])
    assert res["reason"] == "conflicts", res
    assert res["conflicts"]
    assert Path(path).read_bytes() == before
    assert not Path(path + ".bak").exists()

    # Clean subnet can still be applied while the conflicted net is untouched.
    res_clean = _apply(plan_id=plan["plan_id"], schematic_path=path, nets=["N1"])
    assert res_clean["success"] is True, res_clean
    assert res_clean["applied"]["nets"] == ["N1"]


# ---------------------------------------------------------------------------
# Existing wiring / labels mixed
# ---------------------------------------------------------------------------


def test_existing_wire_and_labels_are_skipped(tmp_path):
    # RA/RB pin1 wired together, plus same-label cluster (already connected).
    wire = (50.8, 48.26, 63.5, 48.26)
    path = _make_fixture(
        tmp_path,
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 63.5, 50.8),
            ("RC", 80.01, 50.8),
            ("RD", 92.71, 50.8),
            ("RE", 50.8, 76.2),
            ("RF", 63.5, 76.2),
        ],
        groups={
            "RA": "g1",
            "RB": "g1",
            "RC": "g1",
            "RD": "g4",
            "RE": "g2",
            "RF": "g3",
        },
        labels=[
            ("N1", 50.8, 48.26),
            ("N1", 63.5, 48.26),
            ("N2", 80.01, 48.26),
            ("N2", 92.71, 48.26),
            ("N3", 50.8, 73.66),
            ("N3", 63.5, 73.66),
        ],
        wires=[wire],
    )
    plan = _plan(schematic_path=path, nets=["N1", "N2", "N3"])
    assert plan["success"] is True, plan
    by_name = {n["net"]: n for n in plan["nets"]}

    # N1 is already wired: no new wires, skipped already_connected.
    assert by_name["N1"]["segments"] == []
    assert by_name["N1"]["labels"] == []
    assert any(s["reason"] == "already_connected" for s in by_name["N1"]["skipped"])

    # N2 spans groups and already carries its labels: skipped existing_label.
    assert by_name["N2"]["labels"] == []
    assert any(s["reason"] == "existing_label" for s in by_name["N2"]["skipped"])

    assert by_name["N3"]["segments"] == []
    assert by_name["N3"]["labels"] == []
    assert any(s["reason"] == "existing_label" for s in by_name["N3"]["skipped"])


def test_partial_cluster_connects_only_missing_pin(tmp_path):
    # Wire strategy: RA/RB pin1 already wired together (cluster 1); RC pin1
    # shares the net through a separate N9 power symbol (cluster 2).
    path = _make_fixture(
        tmp_path,
        name="wiring_partial_wire.kicad_sch",
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 38.1, 50.8),
            ("RC", 88.9, 50.8),
        ],
        power=[
            ("#PWR01", 50.8, 48.26, "N9"),
            ("#PWR02", 88.9, 48.26, "N9"),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g2"},
        wires=[(50.8, 48.26, 38.1, 48.26)],
    )
    plan = _plan(
        schematic_path=path,
        nets=["N9"],
        cross_group="wire",
        use_power_symbols=False,
    )
    assert plan["success"] is True, plan
    net = plan["nets"][0]
    connected = [
        (p["ref"], p["pin"])
        for s in net["skipped"]
        if s["reason"] == "already_connected"
        for p in s["pins"]
    ]
    assert connected == [("RA", "1"), ("RB", "1")], net["skipped"]
    assert not any(s["reason"] == "power_symbol" for s in net["skipped"])
    assert len(net["edges"]) == 1
    edge = net["edges"][0]
    assert edge["status"] == "routed"
    assert edge["kind"] == "cross_group_wire"
    assert {edge["from"]["ref"], edge["to"]["ref"]} == {"RA", "RC"}
    assert len(net["segments"]) == 1
    assert net["segments"][0]["role"] == "wire"
    assert net["labels"] == []
    assert net["conflicts"] == []

    applied = _apply(plan_id=plan["plan_id"], schematic_path=path, nets=["N9"])
    assert applied["success"] is True, applied
    assert applied["applied"]["segments"] == 1
    assert applied["applied"]["labels"] == 0
    _fp, _text, tree = _read_raw_schematic(path)
    drawing = _extract_drawing_items(tree)
    units = _collect_units(safe_schematic(path))
    uf, pin_points, _wires, _labels, _junctions = wiring._build_geometry_union_find(units, drawing)
    roots = {
        uf.find(point)
        for key, point in pin_points
        if key[0] in ("RA", "RB", "RC") and key[2] == "1"
    }
    assert len(roots) == 1
    # Existing RA-RB wire remains untouched (not duplicated/reversed).
    wires = [tuple(float(v) for v in w) for w in drawing.get("wires", [])]
    assert (50.8, 48.26, 38.1, 48.26) in wires
    assert wires.count((50.8, 48.26, 38.1, 48.26)) == 1

    # Label strategy: RA/RB pin1 already connected through two same-name N9
    # labels; only the missing RC pin receives a stub + one N9 label.
    path2 = _make_fixture(
        tmp_path,
        name="wiring_partial_label.kicad_sch",
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 38.1, 50.8),
            ("RC", 88.9, 50.8),
        ],
        power=[("#PWR01", 88.9, 48.26, "N9")],
        groups={"RA": "g1", "RB": "g1", "RC": "g2"},
        labels=[("N9", 50.8, 48.26), ("N9", 38.1, 48.26)],
    )
    plan2 = _plan(
        schematic_path=path2,
        nets=["N9"],
        cross_group="label",
        use_power_symbols=False,
    )
    assert plan2["success"] is True, plan2
    net2 = plan2["nets"][0]
    existing = [
        (p["ref"], p["pin"])
        for s in net2["skipped"]
        if s["reason"] == "existing_label"
        for p in s["pins"]
    ]
    assert existing == [("RA", "1"), ("RB", "1")], net2["skipped"]
    assert len(net2["edges"]) == 1
    edge2 = net2["edges"][0]
    assert edge2["status"] == "labelled"
    assert edge2["kind"] == "label"
    assert len(net2["labels"]) == 1
    new_label = net2["labels"][0]
    assert new_label["text"] == "N9"
    assert new_label["pin"] == {"ref": "RC", "pin": "1"}
    assert len(net2["segments"]) == 1
    assert net2["segments"][0]["role"] == "stub"
    assert net2["conflicts"] == []

    applied2 = _apply(plan_id=plan2["plan_id"], schematic_path=path2, nets=["N9"])
    assert applied2["success"] is True, applied2
    assert applied2["applied"]["labels"] == 1
    _fp, _text, tree2 = _read_raw_schematic(path2)
    labels2 = wiring._extract_labels_full(tree2)
    assert sum(1 for lbl in labels2 if lbl["text"] == "N9") == 3
    drawing2 = _extract_drawing_items(tree2)
    units2 = _collect_units(safe_schematic(path2))
    _uf, pin_to_net, _net_pins, _power, named = wiring._build_wiring_connectivity(units2, drawing2)
    assert {
        pin_to_net[key] for key in pin_to_net if key[0] in ("RA", "RB", "RC") and key[2] == "1"
    } == {"N9"}
    assert "N9" in named


# ---------------------------------------------------------------------------
# Old tools removed / internal negative controls
# ---------------------------------------------------------------------------


def test_old_pair_wire_tools_are_not_registered():
    from kcaa.tools.wire_edit_tools import register_wire_edit_tools

    mock = _MockMCP()
    register_wire_edit_tools(mock)
    assert "connect_pins_with_wire" not in mock.tools
    assert "connect_points_with_wire" not in mock.tools
    # Retained repair primitives remain available.
    for name in (
        "delete_wire_from_schematic",
        "delete_junctions_from_schematic",
        "prune_orphan_junctions",
    ):
        assert name in mock.tools


def test_router_avoids_symbol_body_and_existing_wires(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 76.2, 50.8)],
        power=[("#PWR01", 50.8, 48.26), ("#PWR02", 76.2, 48.26)],
        groups={"RA": "g1", "RB": "g1"},
        wires=[(55.88, 48.26, 68.58, 48.26)],  # blocking wall on the direct row
    )
    plan = _plan(schematic_path=path, nets=["VCC"], use_power_symbols=False)
    assert plan["success"] is True, plan
    net = plan["nets"][0]
    if not net["conflicts"]:
        _assert_segments_avoid_bodies(path, net)
        assert net["edges"][0]["route"]
    else:
        assert net["edges"][0]["status"] == "conflict"


def test_check_legality_rejects_net_merge(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 76.2, 50.8)],
        groups={"RA": "g1", "RB": "g2"},
        labels=[("N1", 50.8, 48.26), ("N2", 76.2, 48.26)],
    )
    _fp, _text, tree = _read_raw_schematic(path)
    drawing = _extract_drawing_items(tree)
    sch = safe_schematic(path)
    units = _collect_units(sch)
    merge = {
        "net": "N1",
        "segments": [{"x1": 50.8, "y1": 48.26, "x2": 76.2, "y2": 48.26}],
        "junctions": [],
        "labels": [],
    }
    err = wiring._check_legality(units, drawing, [merge])
    assert err is not None and err["reason"] == "legality_failed"


def test_check_legality_rejects_existing_named_net_rename(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8)],
        groups={"RA": "g1"},
        labels=[("N1", 50.8, 48.26)],
    )
    _fp, _text, tree = _read_raw_schematic(path)
    drawing = _extract_drawing_items(tree)
    sch = safe_schematic(path)
    units = _collect_units(sch)
    rename = {
        "net": "N1",
        "segments": [],
        "junctions": [],
        "labels": [
            {
                "id": "N1/L0",
                "text": "AAA_RENAMED",
                "x": 50.8,
                "y": 48.26,
                "angle": 0,
                "label_type": "local",
                "shape": None,
            }
        ],
    }
    err = wiring._check_legality(units, drawing, [rename])
    assert err is not None and err["reason"] == "legality_failed", err
    assert err["detail"].get("changed_named_pins")


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
def test_real_erc_no_new_errors_after_apply(tmp_path, monkeypatch):
    from kcaa.tools.erc_tools import register_erc_tools
    from kcaa.utils import path_validator as path_validator_mod
    from kcaa.utils import secure_subprocess as secure_subprocess_mod
    from kcaa.utils.config import config

    project = tmp_path / "proj"
    project.mkdir()
    path = _make_fixture(
        project,
        name="board.kicad_sch",
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 63.5, 50.8),
            ("RC", 76.2, 50.8),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g1"},
        power=[
            ("#PWR01", 50.8, 48.26),
            ("#PWR02", 63.5, 48.26),
            ("#PWR03", 76.2, 48.26),
        ],
        wires=[(50.8, 48.26, 55.88, 48.26)],
    )
    (project / "board.kicad_pro").write_text("{}\n", encoding="utf-8")
    state_file = tmp_path / "project_state.json"
    state_file.write_text(
        json.dumps(
            {
                "version": 2,
                "written_at": "2026-12-23T00:00:00Z",
                "project_root": str(project),
                "profile_file": "board.kicad_pro",
                "pcb_files": [],
                "schematic_files": ["board.kicad_sch"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KCAA_PROJECT_STATE_FILE", str(state_file))
    monkeypatch.setattr(config, "get_kcaa_data_dir", lambda: str(tmp_path / "kcaa_data"))
    monkeypatch.setattr(path_validator_mod, "_default_validator", None)
    monkeypatch.setattr(secure_subprocess_mod, "_subprocess_runner", None)

    erc_mock = _MockMCP()
    register_erc_tools(erc_mock)

    def _erc():
        return asyncio.run(erc_mock.tools["run_erc"](schematic_path=path))

    before = _erc()
    assert before.get("success") is True, before
    plan = _plan(schematic_path=path, nets=["VCC"], use_power_symbols=False)
    assert plan["success"] is True, plan
    applied = _apply(plan_id=plan["plan_id"], schematic_path=path)
    assert applied["success"] is True, applied
    after = _erc()
    assert after.get("success") is True, after

    def _errors(res):
        return [v for v in res.get("violations", []) if v.get("severity") == "error"]

    def _unconnected(res):
        return [v for v in res.get("violations", []) if v.get("type") == "unconnected_items"]

    assert len(_errors(after)) <= len(_errors(before))
    assert len(_unconnected(after)) <= len(_unconnected(before))


def test_hierarchical_label_supported_bus_unsupported_unknown_nets(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
        groups={"RA": "g1", "RB": "g1"},
        labels=[("N1", 50.8, 48.26), ("N1", 63.5, 48.26)],
    )
    unknown = _plan(schematic_path=path, nets=["NOPE"])
    assert unknown["reason"] == "invalid_argument"
    assert unknown["unknown_nets"] == ["NOPE"]

    sch = safe_schematic(path)
    sch.new_from_list(
        [
            sexpdata.Symbol("hierarchical_label"),
            "H1",
            [sexpdata.Symbol("shape"), sexpdata.Symbol("input")],
            [sexpdata.Symbol("at"), 90.0, 90.0, 0],
            [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
        ]
    )
    save_schematic(path, sch)
    _remove_backup(path)
    hier_ok = _plan(schematic_path=path)
    assert hier_ok["success"] is True, hier_ok

    sch = safe_schematic(path)
    sch.new_from_list(
        [
            sexpdata.Symbol("bus"),
            [
                sexpdata.Symbol("pts"),
                [sexpdata.Symbol("xy"), 20.0, 20.0],
                [sexpdata.Symbol("xy"), 30.0, 20.0],
            ],
            [
                sexpdata.Symbol("stroke"),
                [sexpdata.Symbol("width"), 0],
                [sexpdata.Symbol("type"), sexpdata.Symbol("default")],
            ],
            [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
        ]
    )
    save_schematic(path, sch)
    _remove_backup(path)
    unsupported = _plan(schematic_path=path)
    assert unsupported["reason"] == "unsupported"


def test_apply_empty_and_disjoint_selections_rejected(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 63.5, 50.8),
            ("RC", 50.8, 76.2),
            ("RD", 63.5, 76.2),
        ],
        power=[
            ("#PWR01", 50.8, 48.26, "N1"),
            ("#PWR02", 63.5, 48.26, "N1"),
            ("#PWR03", 50.8, 73.66, "N2"),
            ("#PWR04", 63.5, 73.66, "N2"),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g1", "RD": "g1"},
    )
    plan = _plan(schematic_path=path, nets=["N1", "N2"], use_power_symbols=False)
    assert plan["success"] is True, plan
    by_name = {n["net"]: n for n in plan["nets"]}
    n2_item = by_name["N2"]["segments"][0]["id"]
    before = Path(path).read_bytes()
    cases = [
        ({"nets": []}, "empty selection"),
        ({"items": []}, "empty selection"),
        ({"nets": ["N1"], "items": [n2_item]}, "selection matches no items"),
    ]
    for extra, needle in cases:
        res = _apply(plan_id=plan["plan_id"], schematic_path=path, **extra)
        assert res["reason"] == "invalid_argument", res
        assert needle in res["error"]
        assert Path(path).read_bytes() == before
        assert not Path(path + ".bak").exists()


def test_conflict_scope_with_items_selection(tmp_path):
    box_wires = [
        (49.53, 72.39, 49.53, 74.93),
        (52.07, 72.39, 52.07, 74.93),
        (49.53, 72.39, 52.07, 72.39),
        (49.53, 74.93, 52.07, 74.93),
    ]
    path = _make_fixture(
        tmp_path,
        resistors=[
            ("RA", 50.8, 55.88),
            ("RB", 63.5, 55.88),
            ("RC", 50.8, 76.2),
            ("RD", 63.5, 76.2),
        ],
        power=[
            ("#PWR01", 50.8, 53.34, "N1"),
            ("#PWR02", 63.5, 53.34, "N1"),
            ("#PWR03", 50.8, 73.66, "N2"),
            ("#PWR04", 63.5, 73.66, "N2"),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g1", "RD": "g1"},
        wires=box_wires,
    )
    plan = _plan(schematic_path=path, nets=["N1", "N2"], use_power_symbols=False)
    assert plan["success"] is True, plan
    by_name = {n["net"]: n for n in plan["nets"]}
    assert by_name["N2"]["conflicts"]
    item = by_name["N1"]["segments"][0]["id"]
    res = _apply(plan_id=plan["plan_id"], schematic_path=path, items=[item])
    assert res["success"] is True, res
    assert res["applied"]["nets"] == ["N1"]
    assert res["applied"]["items"] == [item]


def test_power_detection_uses_power_symbols_not_name_substrings(tmp_path):
    for name in ("PWR_EN", "10V_SENSE", "GND_DETECT", "VDDIO_EN"):
        path = _make_fixture(
            tmp_path,
            name=f"wiring_{name}.kicad_sch",
            resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
            groups={"RA": "g1", "RB": "g2"},
            labels=[(name, 50.8, 48.26), (name, 63.5, 48.26)],
        )
        plan = _plan(schematic_path=path, nets=[name])
        assert plan["success"] is True, plan
        net = plan["nets"][0]
        assert not any(s["reason"] == "power_symbol" for s in net["skipped"]), net
        assert any(s["reason"] == "existing_label" for s in net["skipped"]), net

    path2 = _make_fixture(
        tmp_path,
        name="wiring_real_power_name.kicad_sch",
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
        power=[
            ("#PWR01", 50.8, 48.26, "GND_DETECT"),
            ("#PWR02", 63.5, 48.26, "GND_DETECT"),
        ],
        groups={"RA": "g1", "RB": "g2"},
    )
    plan2 = _plan(schematic_path=path2, nets=["GND_DETECT"])
    assert plan2["success"] is True, plan2
    net2 = plan2["nets"][0]
    assert any(s["reason"] == "power_symbol" for s in net2["skipped"])
    assert net2["segments"] == [] and net2["labels"] == []


def test_labels_avoid_all_planned_wires_and_labels(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[
            ("RA", 50.8, 48.26),
            ("RB", 76.2, 48.26),
            ("RC", 63.5, 50.8),
            ("RD", 88.9, 50.8),
        ],
        power=[
            ("#PWR01", 50.8, 45.72, "AAA"),
            ("#PWR02", 76.2, 45.72, "AAA"),
            ("#PWR03", 63.5, 48.26, "VCC"),
            ("#PWR04", 88.9, 48.26, "VCC"),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g2", "RD": "g3"},
    )
    plan = _plan(
        schematic_path=path,
        nets=["AAA", "VCC"],
        cross_group="label",
        use_power_symbols=False,
    )
    assert plan["success"] is True, plan
    assert sum(len(n["labels"]) for n in plan["nets"]) >= 2
    assert any(n["segments"] for n in plan["nets"])
    all_segments = [
        (float(s["x1"]), float(s["y1"]), float(s["x2"]), float(s["y2"]))
        for n in plan["nets"]
        for s in n["segments"]
    ]
    label_boxes = []
    for n in plan["nets"]:
        for lbl in n["labels"]:
            box = wiring._label_bbox(
                float(lbl["x"]),
                float(lbl["y"]),
                float(lbl["angle"]),
                wiring._label_text_width(str(lbl["text"])),
            )
            for seg in all_segments:
                assert not wiring._segment_enters_bbox_open(*seg, box, tol=0.0), (
                    lbl,
                    seg,
                    box,
                )
            for other in label_boxes:
                assert not wiring._labels_overlap(box, other)
            label_boxes.append(box)


def test_same_name_labels_are_already_connected_and_skipped(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 63.5, 50.8),
            ("RC", 76.2, 50.8),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g1"},
        labels=[("N9", 50.8, 48.26), ("N9", 63.5, 48.26)],
    )
    plan = _plan(schematic_path=path, nets=["N9"])
    assert plan["success"] is True, plan
    net = plan["nets"][0]
    assert net["segments"] == []
    assert net["labels"] == []
    assert any(s["reason"] == "existing_label" for s in net["skipped"])
    sch = safe_schematic(path)
    assert sum(1 for lbl in sch.label if str(lbl.value) == "N9") == 2

    # A pin without the label is not silently renamed or merged.
    all_plan = _plan(schematic_path=path)
    rc_net = next(
        n for n in all_plan["nets"] if any(p["ref"] == "RC" and p["pin"] == "1" for p in n["pins"])
    )
    assert rc_net["name_source"] == "generated"
    assert rc_net["net"] != "N9"


def test_degenerate_power_symbol_bbox_blocks_wire_crossing(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 48.26), ("RB", 76.2, 48.26)],
        power=[
            ("#PWR01", 50.8, 45.72, "AAA"),
            ("#PWR02", 76.2, 45.72, "AAA"),
            ("#PWR03", 63.5, 46.99, "VCC"),
        ],
        groups={"RA": "g1", "RB": "g1"},
        power_stem=True,
    )
    sch = safe_schematic(path)
    units = _collect_units(sch)
    vcc_unit = next(u for u in units if u.ref == "#PWR03")
    bbox = _current_bbox(vcc_unit)
    assert bbox.max_x - bbox.min_x <= 1e-6
    assert bbox.max_y - bbox.min_y > 1.0
    assert wiring._segment_enters_bbox_open(50.8, 45.72, 76.2, 45.72, bbox)
    plan = _plan(schematic_path=path, nets=["AAA"], use_power_symbols=False)
    assert plan["success"] is True, plan
    net = plan["nets"][0]
    for seg in net["segments"]:
        assert not wiring._segment_enters_bbox_open(
            float(seg["x1"]),
            float(seg["y1"]),
            float(seg["x2"]),
            float(seg["y2"]),
            bbox,
        ), (seg, bbox)


def test_global_labels_apply_and_use_global_flag(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 76.2, 50.8)],
        power=[("#PWR01", 50.8, 48.26), ("#PWR02", 76.2, 48.26)],
        groups={"RA": "g1", "RB": "g2"},
    )
    plan = _plan(
        schematic_path=path,
        nets=["VCC"],
        cross_group="label",
        use_power_symbols=False,
        use_global_labels=True,
    )
    assert plan["success"] is True, plan
    net = plan["nets"][0]
    assert len(net["labels"]) == 2
    assert all(lbl["label_type"] == "global" and lbl["shape"] == "input" for lbl in net["labels"])
    result = _apply(plan_id=plan["plan_id"], schematic_path=path)
    assert result["success"] is True, result
    _fp, _text, tree = _read_raw_schematic(path)
    labels = wiring._extract_labels_full(tree)
    assert (
        sum(1 for lbl in labels if lbl["kind"] == "global_label" and lbl["shape"] == "input") >= 2
    )


def test_detect_junction_points_skips_existing_junction():
    wires = [
        (0.0, 0.0, 10.0, 0.0),
        (0.0, 0.0, -10.0, 0.0),
        (0.0, 0.0, 0.0, 10.0),
    ]
    assert wiring._detect_junction_points({(0.0, 0.0)}, wires, []) == [(0.0, 0.0)]
    # An existing junction at (or within pin tolerance of) the branch point is
    # not emitted again; other new branch points still are.
    assert wiring._detect_junction_points({(0.0, 0.0)}, wires, [(0.0001, 0.0001)]) == []
    two = wires + [
        (20.0, 0.0, 30.0, 0.0),
        (20.0, 0.0, 10.0, 0.0),
        (20.0, 0.0, 20.0, 10.0),
    ]
    assert wiring._detect_junction_points({(0.0, 0.0), (20.0, 0.0)}, two, [(0.0, 0.0)]) == [
        (20.0, 0.0)
    ]


def test_existing_label_box_moves_planned_label(tmp_path):
    base = _make_fixture(
        tmp_path,
        name="wiring_label_base.kicad_sch",
        resistors=[("RA", 50.8, 50.8), ("RB", 76.2, 50.8)],
        power=[("#PWR01", 50.8, 48.26), ("#PWR02", 76.2, 48.26)],
        groups={"RA": "g1", "RB": "g2"},
    )
    base_plan = _plan(
        schematic_path=base,
        nets=["VCC"],
        cross_group="label",
        use_power_symbols=False,
    )
    assert base_plan["success"] is True, base_plan
    base_ra = next(l for l in base_plan["nets"][0]["labels"] if l["pin"]["ref"] == "RA")
    assert (base_ra["x"], base_ra["y"]) == (50.8, 46.99)

    blocked = _make_fixture(
        tmp_path,
        name="wiring_label_blocked.kicad_sch",
        resistors=[("RA", 50.8, 50.8), ("RB", 76.2, 50.8)],
        power=[("#PWR01", 50.8, 48.26), ("#PWR02", 76.2, 48.26)],
        groups={"RA": "g1", "RB": "g2"},
        extra_nodes=[_label_node("BLOCK", 51.0, 46.99)],
    )
    blocked_plan = _plan(
        schematic_path=blocked,
        nets=["VCC"],
        cross_group="label",
        use_power_symbols=False,
    )
    assert blocked_plan["success"] is True, blocked_plan
    net = blocked_plan["nets"][0]
    assert not net["conflicts"]
    blocked_ra = next(l for l in net["labels"] if l["pin"]["ref"] == "RA")
    assert (blocked_ra["x"], blocked_ra["y"]) != (base_ra["x"], base_ra["y"])
    block_box = wiring._label_bbox(51.0, 46.99, 0.0, wiring._label_text_width("BLOCK"))
    base_box = wiring._label_bbox(
        float(base_ra["x"]),
        float(base_ra["y"]),
        float(base_ra["angle"]),
        wiring._label_text_width(str(base_ra["text"])),
    )
    assert wiring._labels_overlap(base_box, block_box)
    new_box = wiring._label_bbox(
        float(blocked_ra["x"]),
        float(blocked_ra["y"]),
        float(blocked_ra["angle"]),
        wiring._label_text_width(str(blocked_ra["text"])),
    )
    assert not wiring._labels_overlap(new_box, block_box)
    assert wiring._label_placement_clear(
        float(blocked_ra["x"]),
        float(blocked_ra["y"]),
        float(blocked_ra["angle"]),
        str(blocked_ra["text"]),
        wiring._build_obstacles(
            _collect_units(safe_schematic(blocked)),
            _extract_drawing_items(_read_raw_schematic(blocked)[2]),
            wiring._extract_labels_full(_read_raw_schematic(blocked)[2]),
            wiring._usable_area_for(blocked)[0],
        ),
        (50.8, 48.26),
        [
            (
                float(s["x1"]),
                float(s["y1"]),
                float(s["x2"]),
                float(s["y2"]),
            )
            for s in net["segments"]
        ],
    )


def test_degenerate_bbox_blocks_label_candidate_intersection():
    usable = {"min_x": 0.0, "min_y": 0.0, "max_x": 100.0, "max_y": 100.0}
    stem = wiring.BBox(50.8, 40.0, 50.8, 46.0)

    def _obs(label_boxes):
        return wiring._ObstacleSet(
            bboxes=[],
            pins=[],
            existing_wires=[],
            junctions=[],
            label_points=[],
            label_boxes=label_boxes,
            no_connects=[],
            usable=usable,
        )

    # Natural 90-degree label box spans y=44.76..48.26; the vertical stem
    # crosses it while its own pin lies outside the label box.
    assert not wiring._label_placement_clear(
        50.8, 48.26, 90.0, "VCC", _obs([stem]), (50.8, 48.26), []
    )
    assert wiring._label_placement_clear(50.8, 48.26, 90.0, "VCC", _obs([]), (50.8, 48.26), [])
    pin = {
        "ref": "RA",
        "pin": "1",
        "unit": 1,
        "x": 50.8,
        "y": 48.26,
        "angle": 90.0,
        "group": "g1",
        "role": "signal",
    }
    label, _stub, conflict = wiring._place_label_for_component(
        [pin], "VCC", "local", _obs([stem]), []
    )
    assert conflict is None
    assert label is not None
    assert label["angle"] != 90 or (label["x"], label["y"]) != (50.8, 48.26)
    label_box = wiring._label_bbox(
        float(label["x"]),
        float(label["y"]),
        float(label["angle"]),
        wiring._label_text_width(str(label["text"])),
    )
    assert not wiring._labels_overlap(label_box, stem)


def test_existing_junction_is_not_duplicated_and_obstacles_are_avoided(tmp_path):
    t_fixture = {
        "resistors": [
            ("RA", 50.8, 50.8),
            ("RB", 76.2, 50.8),
            ("RC", 63.5, 63.5),
        ],
        "power": [
            ("#PWR01", 50.8, 48.26),
            ("#PWR02", 76.2, 48.26),
            ("#PWR03", 63.5, 60.96),
        ],
        "groups": {"RA": "g1", "RB": "g1", "RC": "g1"},
    }
    path = _make_fixture(tmp_path, name="wiring_t_base.kicad_sch", **t_fixture)
    first = _plan(schematic_path=path, nets=["VCC"], use_power_symbols=False)
    assert first["nets"][0]["junctions"]
    existing = first["nets"][0]["junctions"][0]
    path_j = _make_fixture(
        tmp_path,
        name="wiring_t_junction.kicad_sch",
        extra_nodes=[_junction_node(existing["x"], existing["y"])],
        **t_fixture,
    )
    second = _plan(schematic_path=path_j, nets=["VCC"], use_power_symbols=False)
    assert second["success"] is True, second
    assert all(
        abs(j["x"] - existing["x"]) > 1e-6 or abs(j["y"] - existing["y"]) > 1e-6
        for j in second["nets"][0]["junctions"]
    )

    obstacles_path = _make_fixture(
        tmp_path,
        name="wiring_obstacles.kicad_sch",
        resistors=[("RA", 50.8, 50.8), ("RB", 73.66, 50.8)],
        power=[("#PWR01", 50.8, 48.26), ("#PWR02", 73.66, 48.26)],
        groups={"RA": "g1", "RB": "g1"},
        extra_nodes=[
            [
                sexpdata.Symbol("no_connect"),
                [sexpdata.Symbol("at"), 62.23, 48.26],
                [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
            ],
            _label_node("BLOCK", 62.23, 45.72),
        ],
    )
    plan_obs = _plan(schematic_path=obstacles_path, nets=["VCC"], use_power_symbols=False)
    assert plan_obs["success"] is True, plan_obs
    net_obs = plan_obs["nets"][0]
    assert net_obs["segments"], "obstacles fixture should still route around"
    assert not net_obs["conflicts"]
    block_box = wiring._label_bbox(62.23, 45.72, 0.0, wiring._label_text_width("BLOCK"))
    for seg in net_obs["segments"]:
        ax, ay, bx, by = (
            float(seg["x1"]),
            float(seg["y1"]),
            float(seg["x2"]),
            float(seg["y2"]),
        )
        assert not wiring._point_on_open_segment(62.23, 48.26, ax, ay, bx, by, 0.01)
        assert not wiring._segment_enters_bbox_open(ax, ay, bx, by, block_box)


def test_apply_legality_gate_rejects_tampered_merge(tmp_path, monkeypatch):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8), ("RC", 76.2, 50.8)],
        power=[
            ("#PWR01", 50.8, 48.26, "N1"),
            ("#PWR02", 63.5, 48.26, "N1"),
            ("#PWR03", 76.2, 48.26, "N2"),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g2"},
    )
    plan = _plan(schematic_path=path, nets=["N1"], use_power_symbols=False)
    assert plan["success"] is True, plan
    pin_coords = _pin_coords(path)
    n2x, n2y = pin_coords[("RC", "1")]
    original = wiring._compute_wiring_core

    def _tampered(*args, **kwargs):
        core = original(*args, **kwargs)
        if core.get("success"):
            for net in core.get("nets", []):
                if net.get("net") == "N1":
                    p = net["pins"][0]
                    net["segments"].append(
                        {
                            "id": "N1/S99",
                            "x1": float(p["x_mm"]),
                            "y1": float(p["y_mm"]),
                            "x2": float(n2x),
                            "y2": float(n2y),
                            "role": "wire",
                        }
                    )
        return core

    monkeypatch.setattr(wiring, "_compute_wiring_core", _tampered)
    before = Path(path).read_bytes()
    res = _apply(plan_id=plan["plan_id"], schematic_path=path)
    assert res["reason"] == "legality_failed", res
    assert Path(path).read_bytes() == before
    assert not Path(path + ".bak").exists()


def test_plan_parameters_nets_are_sorted_and_cached(tmp_path):
    path = _make_fixture(
        tmp_path,
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
        groups={"RA": "g1", "RB": "g1"},
        labels=[("N1", 50.8, 48.26), ("N2", 63.5, 48.26)],
    )
    first = _plan(schematic_path=path, nets=["N2", "N1"])
    assert first["success"] is True, first
    assert first["parameters"]["nets"] == ["N1", "N2"]
    second = _plan(schematic_path=path, nets=["N1", "N2"])
    assert second["plan_id"] == first["plan_id"]
    assert second["parameters"]["nets"] == ["N1", "N2"]
    assert first == second


# ---------------------------------------------------------------------------
# Opt-in wiring of label-defined nets (#520)
# ---------------------------------------------------------------------------


def _labeled_net_fixture(tmp_path: Path, *, name: str = "wiring_labeled_optin.kicad_sch") -> str:
    return _make_fixture(
        tmp_path,
        name=name,
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 76.2, 50.8),
            ("RC", 63.5, 63.5),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g2"},
        labels=[
            ("N1", 50.8, 48.26),
            ("N1", 76.2, 48.26),
            ("N1", 63.5, 60.96),
        ],
    )


def _n1_labels(path: str) -> list[tuple[str, float, float, str, str]]:
    _fp, _text, tree = _read_raw_schematic(path)
    return [
        (
            lbl["text"],
            float(lbl["x"]),
            float(lbl["y"]),
            float(lbl["angle"]),
            str(lbl["kind"]),
        )
        for lbl in wiring._extract_labels_full(tree)
        if lbl["text"] == "N1"
    ]


@pytest.fixture(autouse=True)
def _reset_wiring_plan_store():
    with wiring._WIRING_PLANS_LOCK:
        wiring._WIRING_PLANS.clear()
    yield
    with wiring._WIRING_PLANS_LOCK:
        wiring._WIRING_PLANS.clear()


def test_wire_labeled_nets_defaults_false_and_skips_existing_label(tmp_path):
    path = _labeled_net_fixture(tmp_path)
    default = _plan(schematic_path=path, nets=["N1"], cross_group="wire")
    explicit = _plan(schematic_path=path, nets=["N1"], cross_group="wire", wire_labeled_nets=False)
    assert default["success"] is True, default
    assert default == explicit
    assert default["parameters"]["wire_labeled_nets"] is False
    net = default["nets"][0]
    assert net["segments"] == []
    assert net["spans"] == []
    assert net["labels"] == []
    assert any(s["reason"] == "existing_label" for s in net["skipped"])


def test_wire_labeled_nets_opt_in_routes_apply_and_replan_no_duplicates(tmp_path):
    path = _labeled_net_fixture(tmp_path)
    before_bytes = Path(path).read_bytes()
    before_partition = _partition(path)

    plan = _plan(
        schematic_path=path,
        nets=["N1"],
        cross_group="wire",
        wire_labeled_nets=True,
    )
    assert plan["success"] is True, plan
    assert plan["parameters"]["wire_labeled_nets"] is True
    net = plan["nets"][0]
    assert net["net"] == "N1"
    assert net["segments"]
    assert net["spans"]
    assert not any(s["reason"] == "existing_label" for s in net["skipped"])
    assert all(e["status"] == "routed" for e in net["edges"])
    assert net["conflicts"] == []
    _assert_segments_avoid_bodies(path, net)

    repeat = _plan(
        schematic_path=path,
        nets=["N1"],
        cross_group="wire",
        wire_labeled_nets=True,
    )
    assert repeat == plan
    assert repeat["plan_id"] == plan["plan_id"]

    default = _plan(schematic_path=path, nets=["N1"], cross_group="wire")
    assert default["plan_id"] != plan["plan_id"]
    assert default["parameters"]["wire_labeled_nets"] is False
    assert default["nets"][0]["segments"] == []
    assert Path(path).read_bytes() == before_bytes

    labels_before = _n1_labels(path)
    assert len(labels_before) == 3
    sch_before = safe_schematic(path)
    wires_before = len(list(sch_before.wire))

    applied = _apply(plan_id=plan["plan_id"], schematic_path=path)
    assert applied["success"] is True, applied
    assert applied["applied"]["segments"] == len(net["segments"]) > 0
    assert applied["applied"]["labels"] == 0
    assert applied["backup_path"] and Path(applied["backup_path"]).exists()
    assert Path(path + ".bak").exists()
    assert _partition(path) == before_partition

    assert _n1_labels(path) == labels_before
    sch_after = safe_schematic(path)
    assert len(list(sch_after.wire)) == wires_before + len(net["segments"])

    replan = _plan(
        schematic_path=path,
        nets=["N1"],
        cross_group="wire",
        wire_labeled_nets=True,
    )
    assert replan["plan_id"] != plan["plan_id"]
    renet = replan["nets"][0]
    assert renet["segments"] == []
    assert renet["labels"] == []
    assert any(s["reason"] == "already_connected" for s in renet["skipped"])

    again = _apply(plan_id=plan["plan_id"], schematic_path=path)
    assert again["reason"] == "stale_plan"
    assert len(list(safe_schematic(path).wire)) == wires_before + len(net["segments"])


def test_wire_labeled_nets_cross_group_label_rule_and_override_replay(tmp_path):
    path = _make_fixture(
        tmp_path,
        name="wiring_labeled_crossgroup_label.kicad_sch",
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
        groups={"RA": "g1", "RB": "g2"},
        labels=[("N1", 50.8, 48.26), ("N1", 63.5, 48.26)],
    )
    plan = _plan(
        schematic_path=path,
        nets=["N1"],
        cross_group="label",
        wire_labeled_nets=True,
    )
    assert plan["success"] is True, plan
    net = plan["nets"][0]
    assert net["segments"] == []
    assert net["labels"] == []
    assert [(e["kind"], e["status"], e["reason"]) for e in net["edges"]] == [
        ("label", "skipped", "existing_label")
    ]
    assert any(s["reason"] == "existing_label" for s in net["skipped"])
    assert net["spans"] and net["spans"][0]["kind"] == "existing"

    applied = _apply(
        plan_id=plan["plan_id"],
        schematic_path=path,
        net_strategies={"N1": "wire"},
        label_names={"N1": "N1"},
    )
    assert applied["success"] is True, applied
    assert applied["applied"]["segments"] > 0
    assert applied["applied"]["labels"] == 0
    assert applied["applied"]["per_net"][0]["cross_group"] == "wire"
    assert len(_n1_labels(path)) == 2

    same_group_path = _make_fixture(
        tmp_path,
        name="wiring_labeled_crossgroup_label_same.kicad_sch",
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
        groups={"RA": "g1", "RB": "g1"},
        labels=[("N1", 50.8, 48.26), ("N1", 63.5, 48.26)],
    )
    same_plan = _plan(
        schematic_path=same_group_path,
        nets=["N1"],
        cross_group="label",
        wire_labeled_nets=True,
    )
    assert same_plan["success"] is True, same_plan
    same_net = same_plan["nets"][0]
    assert same_net["segments"]
    assert same_net["labels"] == []
    assert [(e["kind"], e["status"]) for e in same_net["edges"]] == [("within_group", "routed")]


def test_wire_labeled_nets_guards_and_validation(tmp_path):
    wired_path = _make_fixture(
        tmp_path,
        name="wiring_wired_guard.kicad_sch",
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
        groups={"RA": "g1", "RB": "g2"},
        wires=[(50.8, 48.26, 63.5, 48.26)],
    )
    wired_plan = _plan(schematic_path=wired_path, wire_labeled_nets=True)
    assert wired_plan["success"] is True, wired_plan
    wired_net = next(
        n
        for n in wired_plan["nets"]
        if any(p["ref"] == "RA" and p["pin"] == "1" for p in n["pins"])
        and any(p["ref"] == "RB" and p["pin"] == "1" for p in n["pins"])
    )
    assert wired_net["segments"] == []
    assert wired_net["labels"] == []
    assert any(s["reason"] == "already_connected" for s in wired_net["skipped"])

    power_path = _make_fixture(
        tmp_path,
        name="wiring_power_guard.kicad_sch",
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
        power=[("#PWR01", 50.8, 48.26), ("#PWR02", 63.5, 48.26)],
        groups={"RA": "g1", "RB": "g2"},
    )
    power_plan = _plan(schematic_path=power_path, nets=["VCC"], wire_labeled_nets=True)
    assert power_plan["success"] is True, power_plan
    power_net = power_plan["nets"][0]
    assert any(s["reason"] == "power_symbol" for s in power_net["skipped"])
    assert power_net["segments"] == []
    assert power_net["labels"] == []

    nc_path = _make_fixture(
        tmp_path,
        name="wiring_nc_guard.kicad_sch",
        resistors=[("RA", 50.8, 50.8), ("RB", 63.5, 50.8)],
        groups={"RA": "g1", "RB": "g2"},
        labels=[("N2", 50.8, 48.26), ("N2", 63.5, 48.26)],
        extra_nodes=[
            [
                sexpdata.Symbol("no_connect"),
                [sexpdata.Symbol("at"), 50.8, 48.26],
                [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
            ]
        ],
    )
    nc_plan = _plan(
        schematic_path=nc_path,
        nets=["N2"],
        cross_group="wire",
        wire_labeled_nets=True,
    )
    assert nc_plan["success"] is True, nc_plan
    nc_net = nc_plan["nets"][0]
    assert any(
        s["reason"] == "no_connect" and any(p["ref"] == "RA" and p["pin"] == "1" for p in s["pins"])
        for s in nc_net["skipped"]
    )
    assert nc_net["edges"] == []
    assert nc_net["segments"] == []
    assert nc_net["labels"] == []

    for bad_value in ("yes", 1):
        bad = _plan(schematic_path=wired_path, wire_labeled_nets=bad_value)
        assert bad["reason"] == "invalid_argument", bad
        assert "wire_labeled_nets must be a bool" in bad["error"]


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
def test_real_erc_label_defined_opt_in_apply_keeps_rules_unchanged(tmp_path, monkeypatch):
    from collections import Counter

    from kcaa.tools.erc_tools import register_erc_tools
    from kcaa.utils import path_validator as path_validator_mod
    from kcaa.utils import secure_subprocess as secure_subprocess_mod
    from kcaa.utils.config import config

    project = tmp_path / "proj"
    project.mkdir()
    path = _make_fixture(
        project,
        name="board.kicad_sch",
        resistors=[
            ("RA", 50.8, 50.8),
            ("RB", 76.2, 50.8),
            ("RC", 63.5, 63.5),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g2"},
        labels=[
            ("N1", 50.8, 48.26),
            ("N1", 76.2, 48.26),
            ("N1", 63.5, 60.96),
        ],
    )
    (project / "board.kicad_pro").write_text("{}\n", encoding="utf-8")
    state_file = tmp_path / "project_state.json"
    state_file.write_text(
        json.dumps(
            {
                "version": 2,
                "written_at": "2026-12-23T00:00:00Z",
                "project_root": str(project),
                "profile_file": "board.kicad_pro",
                "pcb_files": [],
                "schematic_files": ["board.kicad_sch"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KCAA_PROJECT_STATE_FILE", str(state_file))
    monkeypatch.setattr(config, "get_kcaa_data_dir", lambda: str(tmp_path / "kcaa_data"))
    monkeypatch.setattr(path_validator_mod, "_default_validator", None)
    monkeypatch.setattr(secure_subprocess_mod, "_subprocess_runner", None)

    erc_mock = _MockMCP()
    register_erc_tools(erc_mock)

    def _erc():
        return asyncio.run(erc_mock.tools["run_erc"](schematic_path=path))

    def _signature(result: dict) -> Counter:
        return Counter((v.get("type"), v.get("severity")) for v in result.get("violations", []))

    before = _erc()
    assert before.get("success") is True, before
    plan = _plan(
        schematic_path=path,
        nets=["N1"],
        cross_group="wire",
        wire_labeled_nets=True,
    )
    assert plan["success"] is True, plan
    assert plan["nets"][0]["segments"]
    applied = _apply(plan_id=plan["plan_id"], schematic_path=path)
    assert applied["success"] is True, applied
    assert applied["applied"]["segments"] == len(plan["nets"][0]["segments"])

    after = _erc()
    assert after.get("success") is True, after
    assert _signature(after) == _signature(before), (
        before.get("violations"),
        after.get("violations"),
    )
    assert after.get("error_count") == before.get("error_count")
    assert after.get("warning_count") == before.get("warning_count")
