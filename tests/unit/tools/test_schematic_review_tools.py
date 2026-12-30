"""Behavioural tests for the read-only schematic placement/wiring reviews."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import uuid

from fastmcp.utilities.types import Image
import pytest
import sexpdata

from kcaa.tools import erc_tools
from kcaa.tools import schematic_review_tools as review_tools
from kcaa.tools.schematic_checkpoint_tools import register_schematic_checkpoint_tools
from kcaa.tools.schematic_group_tools import _GROUP_PROPERTY, _set_sym_property
from kcaa.tools.schematic_placement_plan_tools import (
    _collect_units,
    register_schematic_placement_plan_tools,
)
from kcaa.tools.schematic_review_tools import register_schematic_review_tools
from kcaa.tools.symbol_edit_tools import (
    _add_lib_symbol,
    _build_placed_symbol,
    _cached_lib_symbol_raw,
    _placement_at_value,
)
from kcaa.utils.kicad_cli import is_kicad_cli_available
from kcaa.utils.netlist_parser import clear_netlist_cache
from kcaa.utils.schematic_sexp_utils import save_schematic
from kcaa.utils.skip_compat import safe_schematic

TOOLS_FIXTURE = Path(__file__).parent / "fixtures" / "tools_test.kicad_sch"
MIXED_SHAPE_FIXTURE = Path(__file__).parent / "fixtures" / "mixed_shape_placement.kicad_sch"
_ROOT_UUID = "3464dcbd-1ccc-4401-a327-014edd11314f"
_REQUIRES_KICAD_CLI = pytest.mark.skipif(
    not is_kicad_cli_available(), reason="kicad-cli not installed"
)


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _tools() -> dict:
    mock = _MockMCP()
    register_schematic_review_tools(mock)
    return mock.tools


def _plan_tools() -> dict:
    mock = _MockMCP()
    register_schematic_placement_plan_tools(mock)
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _clear_netlist_cache():
    clear_netlist_cache()
    yield
    clear_netlist_cache()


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


def _label_node(text: str, x: float, y: float, angle: float = 0, kind: str = "label") -> list:
    node = [
        sexpdata.Symbol(kind),
        text,
        [sexpdata.Symbol("at"), x, y, angle],
        [
            sexpdata.Symbol("effects"),
            [sexpdata.Symbol("font"), [sexpdata.Symbol("size"), 1.27, 1.27]],
            [sexpdata.Symbol("justify"), sexpdata.Symbol("left"), sexpdata.Symbol("bottom")],
        ],
        [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
    ]
    if kind in ("global_label", "hierarchical_label"):
        node.insert(3, [sexpdata.Symbol("shape"), sexpdata.Symbol("input")])
    return node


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


def _append_no_connect(path: str, x: float, y: float) -> None:
    sch = safe_schematic(path)
    sch.new_from_list(_no_connect_node(x, y))
    save_schematic(path, sch)
    _remove_backup(path)


def _remove_backup(path: str) -> None:
    bak = Path(str(path) + ".bak")
    if bak.exists():
        bak.unlink()


def _make_schematic(
    tmp_path: Path,
    *,
    name: str,
    placements: list[tuple[str, float, float, int]],
    groups: dict[str, str] | None = None,
    wires: list[tuple[float, float, float, float]] | None = None,
    labels: list[tuple] | None = None,
    junctions: list[tuple[float, float]] | None = None,
    no_connects: list[tuple[float, float]] | None = None,
) -> str:
    path = tmp_path / name
    shutil.copy(TOOLS_FIXTURE, path)
    sch = safe_schematic(str(path))
    for sym in list(sch.symbol):
        sym.delete()
    save_schematic(str(path), sch)
    _remove_backup(str(path))

    sch = safe_schematic(str(path))
    raw = _cached_lib_symbol_raw(sch, "Device:R_Small")
    for ref, x, y, rot in placements:
        sch.new_from_list(
            _build_placed_symbol(
                "Device:R_Small",
                x,
                y,
                rot,
                1,
                ref,
                "10k",
                _ROOT_UUID,
                "fixture",
                raw,
            )
        )
    for x1, y1, x2, y2 in wires or []:
        sch.new_from_list(_wire_node(x1, y1, x2, y2))
    for label_def in labels or []:
        if len(label_def) == 5:
            text, x, y, angle, kind = label_def
        else:
            text, x, y, angle = label_def
            kind = "label"
        sch.new_from_list(_label_node(text, x, y, angle, kind))
    for x, y in junctions or []:
        sch.new_from_list(_junction_node(x, y))
    for x, y in no_connects or []:
        sch.new_from_list(_no_connect_node(x, y))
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


def _add_sheet_symbol(
    parent_path: str,
    sheet_name: str,
    sheet_file: str,
    x: float,
    y: float,
    width: float,
    height: float,
    pins: list[tuple[str, str, float]],
) -> dict:
    from kcaa.tools.sheet_tools import _do_add_sheet_symbol

    result = _do_add_sheet_symbol(
        parent_path,
        sheet_name,
        sheet_file,
        x,
        y,
        width,
        height,
        [{"name": name, "edge": edge, "distance_mm": distance} for name, edge, distance in pins],
        False,
        "A4",
        None,
    )
    assert result.get("success") is True, result
    _remove_backup(parent_path)
    return result


def _make_hierarchy_fixture(
    tmp_path: Path,
    *,
    child2_pin: str = "IN",
    overlap_sheets: bool = False,
    child1_groups: dict[str, str] | None = None,
    child2_groups: dict[str, str] | None = None,
    sheet1_at: tuple[float, float] | None = None,
    sheet2_at: tuple[float, float] | None = None,
    sheet_size: tuple[float, float] = (39.37, 30.48),
    connect_sheet_pins: bool = True,
) -> dict:
    """Root + two child sheets: hier labels, globals, repeated local SIG labels."""
    c1 = _make_schematic(
        tmp_path,
        name="child1.kicad_sch",
        placements=[("R1", 50.8, 50.8, 90), ("R2", 76.2, 50.8, 90)],
        wires=[
            (48.26, 50.8, 40.64, 50.8),
            (53.34, 50.8, 60.96, 50.8),
            (78.74, 50.8, 86.36, 50.8),
            (73.66, 50.8, 66.04, 50.8),
        ],
        labels=[
            ("IN", 40.64, 50.8, 180, "hierarchical_label"),
            ("SIG", 60.96, 50.8, 0, "label"),
            ("SIG", 66.04, 50.8, 180, "label"),
            ("GLB", 86.36, 50.8, 0, "global_label"),
        ],
        groups=child1_groups,
    )
    c2 = _make_schematic(
        tmp_path,
        name="child2.kicad_sch",
        placements=[("R3", 50.8, 50.8, 90), ("R4", 76.2, 50.8, 90)],
        wires=[
            (48.26, 50.8, 40.64, 50.8),
            (53.34, 50.8, 60.96, 50.8),
            (78.74, 50.8, 86.36, 50.8),
            (73.66, 50.8, 66.04, 50.8),
        ],
        labels=[
            ("IN", 40.64, 50.8, 180, "hierarchical_label"),
            ("SIG", 60.96, 50.8, 0, "label"),
            ("SIG", 66.04, 50.8, 180, "label"),
            ("GLB", 86.36, 50.8, 0, "global_label"),
        ],
        groups=child2_groups,
    )
    root = _make_schematic(tmp_path, name="root.kicad_sch", placements=[])
    s1_x, s1_y = sheet1_at if sheet1_at is not None else (100.33, 49.53)
    if overlap_sheets:
        s2_x, s2_y = (s1_x + 10.16, s1_y)
    elif sheet2_at is not None:
        s2_x, s2_y = sheet2_at
    else:
        s2_x, s2_y = (199.39, 49.53)
    sheet_w, sheet_h = sheet_size
    s1 = _add_sheet_symbol(
        root,
        "Sheet1",
        "child1.kicad_sch",
        s1_x,
        s1_y,
        sheet_w,
        sheet_h,
        [("IN", "left", 12.7)],
    )
    s2 = _add_sheet_symbol(
        root,
        "Sheet2",
        "child2.kicad_sch",
        s2_x,
        s2_y,
        sheet_w,
        sheet_h,
        [(child2_pin, "left", 12.7)],
    )
    # Connect the two parent sheet pins with a wire when not overlapping.
    if not overlap_sheets and connect_sheet_pins:
        sch = safe_schematic(root)
        sch.new_from_list(
            _wire_node(
                s1_x,
                round(s1_y + 12.7, 4),
                s2_x,
                round(s2_y + 12.7, 4),
            )
        )
        save_schematic(root, sch)
        _remove_backup(root)
    return {
        "root": root,
        "child1": c1,
        "child2": c2,
        "sheet1_uuid": s1["sheet_uuid"],
        "sheet2_uuid": s2["sheet_uuid"],
    }


_POWER_LIB_TEMPLATE = """
(symbol "{name}"
  (power)
  (property "Reference" "#PWR" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Value" "{name}" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
  (symbol "{name}_0_1")
  (symbol "{name}_1_1"
    (pin power_in line (at 0 0 90) (length 0)
      (name "{name}" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
)
"""


def _add_power_symbols(path: str, entries: list[tuple[str, str, float, float]]) -> None:
    """Add ``(ref, value, x, y)`` power symbols (VCC/GND) to a schematic."""
    sch = safe_schematic(path)
    for ref, value, x, y in entries:
        raw = sexpdata.loads(_POWER_LIB_TEMPLATE.replace("{name}", value))
        _add_lib_symbol(sch.lib_symbols, raw, "power")
        sch.new_from_list(
            _build_placed_symbol(
                f"power:{value}",
                x,
                y,
                0,
                1,
                ref,
                value,
                _ROOT_UUID,
                "fixture",
                raw,
            )
        )
    save_schematic(path, sch)
    _remove_backup(path)


def _make_power_hierarchy_fixture(tmp_path: Path) -> dict:
    """Root + two children sharing VCC/GND rails through power symbols."""
    page_cfg = {
        "root.kicad_sch": ("R0", "#PWR01", "#PWR02"),
        "child1.kicad_sch": ("R1", "#PWR11", "#PWR12"),
        "child2.kicad_sch": ("R2", "#PWR21", "#PWR22"),
    }
    pages: dict[str, str] = {}
    for file_name, (ref, vcc_ref, gnd_ref) in page_cfg.items():
        pages[file_name] = _make_schematic(
            tmp_path,
            name=file_name,
            placements=[(ref, 50.8, 50.8, 0)],
            wires=[
                (40.64, 48.26, 50.8, 48.26),
                (40.64, 53.34, 50.8, 53.34),
            ],
        )
        _add_power_symbols(
            pages[file_name],
            [(vcc_ref, "VCC", 40.64, 48.26), (gnd_ref, "GND", 40.64, 53.34)],
        )
    root = pages["root.kicad_sch"]
    _add_sheet_symbol(root, "Sheet1", "child1.kicad_sch", 100.33, 49.53, 39.37, 30.48, [])
    _add_sheet_symbol(root, "Sheet2", "child2.kicad_sch", 199.39, 49.53, 39.37, 30.48, [])
    return pages


def _make_mixed_global_power_fixture(tmp_path: Path) -> dict:
    """VCC power on one page + VCC global label on another (and GND swapped)."""
    root = _make_schematic(
        tmp_path,
        name="mixed_root.kicad_sch",
        placements=[("R0", 50.8, 50.8, 0)],
        wires=[
            (40.64, 48.26, 50.8, 48.26),
            (40.64, 53.34, 50.8, 53.34),
        ],
        labels=[("GND", 40.64, 53.34, 180, "global_label")],
    )
    _add_power_symbols(root, [("#PWR01", "VCC", 40.64, 48.26)])
    child = _make_schematic(
        tmp_path,
        name="mixed_child.kicad_sch",
        placements=[("R1", 50.8, 50.8, 0)],
        wires=[
            (40.64, 48.26, 50.8, 48.26),
            (40.64, 53.34, 50.8, 53.34),
        ],
        labels=[("VCC", 40.64, 48.26, 180, "global_label")],
    )
    _add_power_symbols(child, [("#PWR11", "GND", 40.64, 53.34)])
    _add_sheet_symbol(root, "Child", "mixed_child.kicad_sch", 100.33, 49.53, 39.37, 30.48, [])
    return {"root": root, "child": child}


def _make_clean(tmp_path: Path, name: str = "clean.kicad_sch") -> str:
    return _make_schematic(
        tmp_path,
        name=name,
        placements=[("RA", 50.8, 50.8, 0), ("RB", 76.2, 50.8, 0)],
        groups={"RA": "g1", "RB": "g1"},
        wires=[
            (50.8, 48.26, 76.2, 48.26),
            (50.8, 53.34, 76.2, 53.34),
        ],
    )


def _make_bad_placement(tmp_path: Path) -> str:
    return _make_schematic(
        tmp_path,
        name="bad_placement.kicad_sch",
        placements=[
            ("RA", 50.8, 50.8, 0),
            ("RB", 51.5, 50.8, 0),
            ("RC", 76.2, 52.07, 0),
            ("RD", 100.0, 100.0, 0),
            ("RE", 295.0, 205.0, 0),
            ("RF", 53.34, 50.8, 0),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g1", "RF": "g1", "RE": "g2"},
    )


def _make_bad_wiring(tmp_path: Path, name: str = "bad_wiring.kicad_sch") -> str:
    return _make_schematic(
        tmp_path,
        name=name,
        placements=[
            ("RA", 50.8, 50.8, 0),
            ("RB", 76.2, 50.8, 0),
            ("RC", 200.0, 100.0, 0),
            ("RD", 203.048, 100.0, 0),
            ("RE", 150.0, 100.0, 0),
            ("RF", 176.2, 100.0, 0),
            ("RX", 90.0, 130.0, 0),
        ],
        groups={"RA": "g1", "RB": "g1"},
        wires=[
            # Main wire with a T branch missing a junction at (63.5, 48.26).
            (50.8, 48.26, 76.2, 48.26),
            (50.8, 53.34, 63.5, 53.34),
            (63.5, 53.34, 63.5, 48.26),
            # Dangling stub off RB pin 2.
            (76.2, 53.34, 90.0, 53.34),
            # Long detour from RE pin 1 to RF pin 1.
            (150.0, 97.46, 140.0, 97.46),
            (140.0, 97.46, 140.0, 120.0),
            (140.0, 120.0, 176.2, 120.0),
            (176.2, 120.0, 176.2, 97.46),
            # Strict wire crossing at (30, 120).
            (20.0, 120.0, 40.0, 120.0),
            (30.0, 110.0, 30.0, 130.0),
            # Edge-hugging wire near the bottom usable boundary (y=11).
            (30.0, 11.0, 45.0, 11.0),
            # Vertical wire squeezed between RC and RD.
            (201.524, 94.0, 201.524, 106.0),
            # Diagonal label stub.
            (130.0, 120.0, 140.0, 130.0),
        ],
        labels=[
            ("DUP", 150.0, 150.0, 0),
            ("DUP", 150.0, 150.0, 0),
            ("ORPHAN", 160.0, 140.0, 0),
            ("SYM", 200.0, 100.0, 0),
            ("OVL", 60.0, 48.26, 0),
            ("STUB", 140.0, 130.0, 0),
        ],
        junctions=[(100.0, 60.0)],
    )


def _fake_erc_ok():
    calls: list[tuple[str, str]] = []

    async def _fake(schematic_path, severity="default", ctx=None):
        calls.append((schematic_path, severity))
        return {
            "success": True,
            "violation_count": 0,
            "error_count": 0,
            "warning_count": 0,
            "exclusion_count": 0,
            "violations": [],
            "kicad_version": "10.0.6",
            "source": "fixture.kicad_sch",
            "coordinate_units": "mm",
        }

    return _fake, calls


def _fake_erc_findings():
    calls: list[tuple[str, str]] = []

    async def _fake(schematic_path, severity="default", ctx=None):
        calls.append((schematic_path, severity))
        return {
            "success": True,
            "violation_count": 3,
            "error_count": 1,
            "warning_count": 1,
            "exclusion_count": 1,
            "violations": [
                {
                    "type": "pin_not_connected",
                    "severity": "error",
                    "description": "Pin not connected",
                    "sheet": "/",
                    "excluded": False,
                    "comment": "",
                    "items": [
                        {
                            "description": "Symbol RA Pin 2",
                            "x": 50.8,
                            "y": 53.34,
                            "uuid": "u1",
                        }
                    ],
                },
                {
                    "type": "lib_symbol_issues",
                    "severity": "warning",
                    "description": "Symbol differs from library",
                    "sheet": "/",
                    "excluded": False,
                    "comment": "",
                    "items": [],
                },
                {
                    "type": "excluded_marker",
                    "severity": "warning",
                    "description": "Excluded RA marker",
                    "sheet": "/",
                    "excluded": True,
                    "comment": "waived",
                    "items": [
                        {
                            "description": "Symbol RA Pin 1",
                            "x": 50.8,
                            "y": 48.26,
                            "uuid": "u2",
                        }
                    ],
                },
            ],
            "kicad_version": "10.0.6",
            "source": "fixture.kicad_sch",
            "coordinate_units": "mm",
        }

    return _fake, calls


def _snapshot(path: str) -> tuple[bytes, int]:
    p = Path(path)
    return p.read_bytes(), p.stat().st_mtime_ns


def _make_mixed_shape_fixture(tmp_path: Path, name: str = "mixed_shape.kicad_sch") -> str:
    path = tmp_path / name
    shutil.copy(MIXED_SHAPE_FIXTURE, path)
    return str(path)


def _connect_mixed_shape_fixture(path: str) -> None:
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
    _remove_backup(path)


def _move_symbol(path: str, ref: str, x: float, y: float) -> None:
    sch = safe_schematic(path)
    for sym in sch.symbol:
        if sym.property.Reference.value == ref:
            old_at = list(sym.at.value)
            rot = float(old_at[2]) if len(old_at) > 2 else 0.0
            sym.at.value = _placement_at_value(old_at, x, y, rot)
    save_schematic(path, sch)
    _remove_backup(path)


def _add_resistor(
    path: str, ref: str, x: float, y: float, rot: int = 0, group: str | None = None
) -> None:
    sch = safe_schematic(path)
    raw = _cached_lib_symbol_raw(sch, "Device:R_Small")
    sch.new_from_list(
        _build_placed_symbol(
            "Device:R_Small",
            x,
            y,
            rot,
            1,
            ref,
            "10k",
            _ROOT_UUID,
            "fixture",
            raw,
        )
    )
    save_schematic(path, sch)
    _remove_backup(path)
    if group:
        sch = safe_schematic(path)
        for sym in sch.symbol:
            if sym.property.Reference.value == ref:
                _set_sym_property(sym, _GROUP_PROPERTY, group)
        save_schematic(path, sch)
        _remove_backup(path)


def _add_label(
    path: str, text: str, x: float, y: float, angle: float = 0, kind: str = "label"
) -> None:
    sch = safe_schematic(path)
    sch.new_from_list(_label_node(text, x, y, angle, kind))
    save_schematic(path, sch)
    _remove_backup(path)


def _make_advisory_wiring(tmp_path: Path, name: str = "advisory_wiring.kicad_sch") -> str:
    """Clean connectivity with only advisory label-overlap/edge diagnostics."""
    return _make_schematic(
        tmp_path,
        name=name,
        placements=[
            ("RA", 50.8, 50.8, 0),
            ("RB", 40.64, 50.8, 0),
            ("RC", 56.0, 50.8, 0),
            ("RD", 66.04, 50.8, 0),
            ("RE", 100.0, 13.97, 0),
            ("RF", 115.0, 13.97, 0),
        ],
        wires=[
            (40.64, 48.26, 50.8, 48.26),
            (40.64, 53.34, 50.8, 53.34),
            (56.0, 48.26, 66.04, 48.26),
            (56.0, 53.34, 66.04, 53.34),
            (100.0, 11.43, 115.0, 11.43),
            (100.0, 16.51, 115.0, 16.51),
        ],
        labels=[
            ("AAAA", 50.8, 48.26, 0),
            ("BBBB", 56.0, 48.26, 180),
        ],
    )


def _make_advisory_placement(tmp_path: Path, name: str = "advisory_placement.kicad_sch") -> str:
    """Valid grouped placement with only advisory readability diagnostics."""
    return _make_schematic(
        tmp_path,
        name=name,
        placements=[
            ("RA", 50.8, 50.8, 0),
            ("RB", 76.2, 50.8, 180),
            ("RC", 127.0, 52.07, 0),
        ],
        groups={"RA": "g1", "RB": "g1", "RC": "g1"},
        wires=[
            (50.8, 48.26, 76.2, 48.26),
            (50.8, 53.34, 76.2, 53.34),
        ],
    )


def _apply_mixed_shape_plan(path: str, *, min_clearance_mm: float = 2.54) -> dict:
    order = ["connectors", "power", "sensing", "series", "mech"]
    plan = _run(
        _plan_tools()["schematic_plan_placement"](
            schematic_path=path,
            group_order=order,
            min_clearance_mm=min_clearance_mm,
        )
    )
    assert plan.get("success") is True, plan
    applied = _run(_plan_tools()["schematic_apply_placement_plan"](plan_id=plan["plan_id"]))
    assert applied.get("success") is True, applied
    assert applied["applied_count"] == 17
    _connect_mixed_shape_fixture(path)
    return plan


# ---------------------------------------------------------------------------
# Placement review
# ---------------------------------------------------------------------------


def test_clean_placement_report_is_clean_and_read_only(tmp_path):
    path = _make_clean(tmp_path)
    before = _snapshot(path)
    out_dir = tmp_path / "not_created"
    result = _run(
        _tools()["schematic_review_placement"](
            schematic_path=path, include_image=False, output_dir=str(out_dir)
        )
    )

    assert result["success"] is True
    assert result["clean"] is True
    assert result["summary"]["violation_count"] == 0
    assert result["summary"]["blocking_count"] == 0
    assert result["summary"]["advisory_count"] == len(result["advisory_findings"])
    assert result["blocking_findings"] == []
    assert result["violations"] == []
    assert result["ungrouped"] == []
    assert result["unplaced"] == []
    metrics = result["metrics"]
    assert metrics["alignment_violations"] == 0
    assert metrics["orientation_inconsistency_count"] == 0
    assert metrics["same_kind_misaligned_count"] == 0
    assert metrics["isolated_count"] == 0
    assert metrics["ungrouped_count"] == 0
    assert metrics["unplaced_count"] == 0
    assert metrics["group_count"] == 1
    assert metrics["groups"][0]["density"] > 0
    assert metrics["groups"][0]["blank_ratio"] >= 0
    assert metrics["symbol_spacing"]["pair_count"] == 1
    assert metrics["symbol_spacing"]["min_mm"] > 2.54
    assert metrics["estimated_wirelength_mm"] > 0
    assert metrics["placed_symbol_count"] == 2
    assert result["render"] == {"rendered": False, "output_path": None, "reason": None}

    assert _snapshot(path) == before
    assert not Path(path + ".bak").exists()
    assert not out_dir.exists()
    assert _run(_tools()["schematic_review_placement"](schematic_path=path)) == result


def test_own_no_connect_on_intentional_pin_is_clean(tmp_path):
    path = _make_schematic(
        tmp_path,
        name="clean_no_connect.kicad_sch",
        placements=[("RA", 50.8, 50.8, 90), ("RB", 76.2, 50.8, 90)],
        groups={"RA": "g1", "RB": "g1"},
        wires=[(53.34, 50.8, 73.66, 50.8)],
        no_connects=[(48.26, 50.8), (78.74, 50.8)],
    )
    before = _snapshot(path)
    result = _run(_tools()["schematic_review_placement"](schematic_path=path))

    assert result["success"] is True, result
    assert result["clean"] is True, result
    assert result["summary"]["violation_count"] == 0
    assert result["summary"]["blocking_violation_count"] == 0
    assert result["summary"]["blocking_count"] == 0
    assert result["blocking_findings"] == []
    assert not any(v["rule"] == "pin_no_connect_collision" for v in result["violations"])
    assert _snapshot(path) == before


def test_placement_advisory_only_findings_keep_clean_true(tmp_path):
    path = _make_advisory_placement(tmp_path)
    result = _run(_tools()["schematic_review_placement"](schematic_path=path))

    assert result["success"] is True, result
    assert result["clean"] is True, result
    assert result["summary"]["clean"] is True
    assert result["filter_matched"] is True
    assert result["violations"] == []
    assert result["unplaced"] == []
    assert result["ungrouped"] == []
    assert result["blocking_findings"] == []
    assert result["summary"]["blocking_count"] == 0
    advisories = result["advisory_findings"]
    assert advisories
    assert result["summary"]["advisory_count"] == len(advisories)
    rules = {item["rule"] for item in advisories}
    assert {
        "isolated_symbol",
        "orientation_inconsistency",
        "alignment_violation",
        "same_kind_misaligned",
    } <= rules
    assert all(item["severity"] == "advisory" for item in advisories)
    # Existing diagnostic arrays/counts stay visible and carry the same tier.
    metrics = result["metrics"]
    assert result["summary"]["isolated_count"] == len(metrics["isolated_symbols"]) >= 1
    assert (
        metrics["orientation_inconsistency_count"]
        == len(metrics["orientation_inconsistencies"])
        >= 1
    )
    assert metrics["alignment_violations"] == len(metrics["alignment_deviations"]) >= 1
    assert metrics["same_kind_misaligned_count"] == len(metrics["same_kind_misaligned"]) >= 1
    assert all(
        item["severity"] == "advisory"
        for item in metrics["isolated_symbols"]
        + metrics["orientation_inconsistencies"]
        + metrics["alignment_deviations"]
        + metrics["same_kind_misaligned"]
    )
    assert set(result["summary"]) >= {"blocking_count", "advisory_count", "clean"}


def test_no_connect_shared_by_two_pins_is_still_reported(tmp_path):
    path = _make_schematic(
        tmp_path,
        name="no_connect_collision.kicad_sch",
        placements=[("RA", 50.8, 50.8, 0), ("RB", 50.8, 55.88, 0)],
        no_connects=[(50.8, 53.34)],
    )
    result = _run(_tools()["schematic_review_placement"](schematic_path=path))

    assert result["success"] is True, result
    assert result["clean"] is False
    collisions = [v for v in result["violations"] if v["rule"] == "pin_no_connect_collision"]
    assert {v["ref"] for v in collisions} == {"RA", "RB"}
    assert all(v["connection"] == "no_connect" for v in collisions)
    assert all(v["x_mm"] == 50.8 and v["y_mm"] == 53.34 for v in collisions)


def test_bad_placement_report_locates_hard_and_readability_issues(tmp_path):
    path = _make_bad_placement(tmp_path)
    before = _snapshot(path)
    result = _run(_tools()["schematic_review_placement"](schematic_path=path))

    assert result["success"] is True
    assert result["clean"] is False
    rules = {(v["rule"], v.get("ref"), tuple(v.get("refs") or [])) for v in result["violations"]}
    assert ("symbol_overlap", "RA", ("RA", "RB")) in rules
    assert any(v["rule"] == "clearance_violation" for v in result["violations"])
    assert ("off_grid", "RD", ()) in rules
    assert any(v["rule"] == "out_of_page" and v.get("ref") == "RE" for v in result["violations"])
    assert any(
        v["rule"] == "title_block_intrusion" and v.get("ref") == "RE" for v in result["violations"]
    )
    off_grid = next(v for v in result["violations"] if v["rule"] == "off_grid" and v["ref"] == "RD")
    assert off_grid["x_mm"] == 100.0 and off_grid["y_mm"] == 100.0

    assert result["summary"]["blocking_count"] == len(result["blocking_findings"]) >= 2
    assert [entry["ref"] for entry in result["ungrouped"]] == ["RD"]
    assert [entry["ref"] for entry in result["unplaced"]] == ["RE"]
    blocking_rules = {item["rule"] for item in result["blocking_findings"]}
    assert {"symbol_overlap", "off_grid", "unplaced", "ungrouped"} <= blocking_rules
    assert all(item["severity"] == "blocking" for item in result["blocking_findings"])
    assert all(v["severity"] == "blocking" for v in result["violations"])
    advisory_rules = {item["rule"] for item in result["advisory_findings"]}
    assert {
        "isolated_symbol",
        "orientation_inconsistency",
        "alignment_violation",
        "same_kind_misaligned",
    } <= advisory_rules
    assert all(item["severity"] == "advisory" for item in result["advisory_findings"])
    assert result["summary"]["advisory_count"] == len(result["advisory_findings"])
    metrics = result["metrics"]
    assert metrics["alignment_violations"] >= 1
    assert any(d["ref"] == "RC" and d["axis"] == "row" for d in metrics["alignment_deviations"])
    assert metrics["alignment_max_deviation_mm"] >= 1.27
    assert metrics["orientation_inconsistency_count"] >= 1
    assert metrics["same_kind_misaligned_count"] >= 1
    assert metrics["isolated_count"] >= 1
    assert metrics["groups"][0]["symbol_count"] >= 4
    assert metrics["symbol_spacing"]["min_mm"] == 0.0
    assert metrics["symbol_spacing"]["below_clearance_count"] >= 2

    assert _snapshot(path) == before
    assert not Path(path + ".bak").exists()


def test_placement_groups_filter_and_unmatched(tmp_path):
    path = _make_bad_placement(tmp_path)
    tools = _tools()["schematic_review_placement"]

    filtered = _run(tools(schematic_path=path, groups=["g1", "NOPE"]))
    assert filtered["success"] is True
    assert filtered["filter_matched"] is True
    assert filtered["unmatched_groups"] == ["NOPE"]
    assert filtered["unmatched"] == ["NOPE"]
    assert filtered["summary"]["symbol_count"] == 4
    assert all(v.get("ref") != "RD" for v in filtered["violations"])
    assert filtered["ungrouped"] == []
    assert filtered["clean"] is False
    assert filtered["summary"]["blocking_count"] == len(filtered["blocking_findings"]) > 0

    none = _run(tools(schematic_path=path, groups=["NOPE"]))
    assert none["success"] is True
    assert none["filter_matched"] is False
    assert none["clean"] is False
    assert none["unmatched_groups"] == ["NOPE"]
    assert none["violations"] == []
    assert none["ungrouped"] == []
    assert none["unplaced"] == []
    assert none["summary"]["symbol_count"] == 0
    assert none["metrics"]["alignment_violations"] == 0
    assert none["blocking_findings"] == [
        item for item in none["blocking_findings"] if item["rule"] == "filter_mismatch"
    ]
    assert none["summary"]["blocking_count"] == len(none["blocking_findings"]) == 1


def test_placement_validation_and_unsupported(tmp_path):
    tools = _tools()["schematic_review_placement"]
    missing = _run(tools(schematic_path=str(tmp_path / "missing.kicad_sch")))
    assert missing["success"] is False and "error" in missing
    assert missing["clean"] is False
    assert missing["summary"]["blocking_count"] == 1
    assert missing["blocking_findings"][0]["severity"] == "blocking"
    bad_ext = _run(tools(schematic_path=str(tmp_path / "x.txt")))
    assert bad_ext["success"] is False and "error" in bad_ext
    assert bad_ext["clean"] is False
    bad_groups = _run(tools(schematic_path=_make_clean(tmp_path), groups=[""]))
    assert bad_groups["success"] is False and "groups" in bad_groups["error"]
    bad_clearance = _run(tools(schematic_path=_make_clean(tmp_path), min_clearance_mm=0.5))
    assert bad_clearance["success"] is False and "min_clearance_mm" in bad_clearance["error"]

    path = _make_clean(tmp_path, "missing_child.kicad_sch")
    sch = safe_schematic(path)
    sch.new_from_list(
        [
            sexpdata.Symbol("sheet"),
            [sexpdata.Symbol("at"), 100.0, 100.0],
            [sexpdata.Symbol("size"), 20.0, 20.0],
            [sexpdata.Symbol("property"), "Sheetname", "Missing"],
            [sexpdata.Symbol("property"), "Sheetfile", "does_not_exist.kicad_sch"],
            [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
        ]
    )
    save_schematic(path, sch)
    _remove_backup(path)
    missing_child = _run(tools(schematic_path=path))
    assert missing_child["success"] is False
    assert missing_child["reason"] == "schematic_not_found"
    assert "does_not_exist.kicad_sch" in missing_child["error"]


def test_mixed_shape_rows_aligned_by_origin_are_clean(tmp_path):
    path = _make_mixed_shape_fixture(tmp_path)
    plan = _apply_mixed_shape_plan(path)
    predicted = plan["predicted_review"]
    assert plan["metrics"]["alignment_violations"] == 0
    assert predicted["alignment_violations"] == 0
    assert predicted["alignment_baselines"]

    review = _run(_tools()["schematic_review_placement"](schematic_path=path))
    assert review["success"] is True, review
    assert review["clean"] is True, review
    assert review["metrics"]["alignment_violations"] == 0
    assert review["metrics"]["alignment_deviations"] == []
    assert review["metrics"]["same_kind_misaligned_count"] == 0
    assert review["metrics"]["alignment_baselines"] == predicted["alignment_baselines"]


def test_misaligned_row_is_still_flagged(tmp_path):
    path = _make_mixed_shape_fixture(tmp_path)
    plan = _apply_mixed_shape_plan(path)
    j2 = next(m for m in plan["moves"] if m["ref"] == "J2")
    _move_symbol(path, "J2", j2["to"]["x_mm"], j2["to"]["y_mm"] + 1.27)

    review = _run(_tools()["schematic_review_placement"](schematic_path=path))
    assert review["success"] is True, review
    # Alignment drift is advisory under the severity contract: still fully
    # reported with severity, but it no longer fails clean by itself.
    assert review["clean"] is True
    assert review["summary"]["blocking_count"] == 0
    assert review["summary"]["advisory_count"] == len(review["advisory_findings"])
    assert review["blocking_findings"] == []
    assert review["metrics"]["alignment_violations"] >= 1
    row_devs = [d for d in review["metrics"]["alignment_deviations"] if d["axis"] == "row"]
    assert any(d["ref"] == "J2" and d["deviation_mm"] == pytest.approx(1.27) for d in row_devs)
    assert all(d["severity"] == "advisory" for d in review["metrics"]["alignment_deviations"])
    assert any(
        item["rule"] == "alignment_violation" and item.get("ref") == "J2"
        for item in review["advisory_findings"]
    )


def test_misaligned_column_is_still_flagged(tmp_path):
    path = _make_mixed_shape_fixture(tmp_path)
    plan = _apply_mixed_shape_plan(path)
    u1 = next(m for m in plan["moves"] if m["ref"] == "U1")
    ux, uy = u1["to"]["x_mm"], u1["to"]["y_mm"]
    # Stack the mixed-shape mounting pad under the IC at the same origin X.
    _move_symbol(path, "MH1", ux, uy + 20.32)
    aligned = _run(_tools()["schematic_review_placement"](schematic_path=path))
    assert aligned["success"] is True, aligned
    assert aligned["metrics"]["alignment_violations"] == 0, aligned

    _move_symbol(path, "MH1", ux + 1.27, uy + 20.32)
    misaligned = _run(_tools()["schematic_review_placement"](schematic_path=path))
    assert misaligned["success"] is True, misaligned
    # Alignment drift remains visible as advisory, not a clean=false blocker.
    assert misaligned["clean"] is True
    assert misaligned["summary"]["blocking_count"] == 0
    assert misaligned["blocking_findings"] == []
    col_devs = [d for d in misaligned["metrics"]["alignment_deviations"] if d["axis"] == "column"]
    assert col_devs
    assert any(d["deviation_mm"] == pytest.approx(1.27) for d in col_devs)
    assert all(d["severity"] == "advisory" for d in col_devs)
    assert any(item["rule"] == "alignment_violation" for item in misaligned["advisory_findings"])


# ---------------------------------------------------------------------------
# Wiring review
# ---------------------------------------------------------------------------


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_clean_wiring_report_is_clean_and_read_only(tmp_path, monkeypatch):
    fake_erc, erc_calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    path = _make_clean(tmp_path)
    before = _snapshot(path)
    out_dir = tmp_path / "not_created"
    result = _run(
        _tools()["schematic_review_wiring"](
            schematic_path=path, include_image=False, output_dir=str(out_dir)
        )
    )

    assert result["success"] is True
    assert result["clean"] is True
    assert result["filter_matched"] is True
    assert result["nets_filter"] is None
    assert result["unmatched_nets"] == []
    assert erc_calls == [(path, "all")]
    summary = result["summary"]
    for key in (
        "unconnected_pin_count",
        "unconnected_net_count",
        "short_count",
        "dangling_wire_end_count",
        "missing_junction_count",
        "extra_junction_count",
        "label_issue_count",
        "long_wire_count",
        "wire_crossing_count",
        "edge_hugging_wire_count",
        "tight_channel_wire_count",
        "unaligned_stub_count",
        "erc_counted_count",
        "blocking_count",
        "advisory_count",
    ):
        assert summary[key] == 0, key
    assert result["blocking_findings"] == []
    assert result["advisory_findings"] == []
    connectivity = result["connectivity"]
    assert connectivity["baseline"]["available"] is True
    for key in (
        "unconnected_pins",
        "unconnected_nets",
        "multi_connections",
        "shorts",
        "dangling_wire_ends",
        "missing_junctions",
        "extra_junctions",
    ):
        assert connectivity[key] == [], key
    assert result["label_issues"] == []
    metrics = result["metrics"]
    assert metrics["wire_detour_excess_mm"] == 0.0
    assert metrics["wire_detour_ratio_max"] == 1.0
    assert metrics["long_wire_count"] == 0
    assert metrics["wire_crossings"] == 0
    assert metrics["edge_hugging_wire_count"] == 0
    assert metrics["tight_channel_wire_count"] == 0
    assert metrics["unaligned_stub_count"] == 0
    assert metrics["label_issue_count"] == 0
    assert metrics["label_overlap_count"] == 0
    assert metrics["estimated_wirelength_mm"] == pytest.approx(50.8, abs=1e-6)
    assert result["erc"]["available"] is True
    assert result["erc"]["success"] is True
    assert result["erc"]["error_count"] == 0
    assert result["erc"]["counted_count"] == 0

    assert _snapshot(path) == before
    assert not Path(path + ".bak").exists()
    assert not out_dir.exists()


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_wiring_advisory_only_findings_keep_clean_true(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    path = _make_advisory_wiring(tmp_path)
    result = _run(_tools()["schematic_review_wiring"](schematic_path=path))

    assert result["success"] is True, result
    assert result["clean"] is True, result
    assert result["summary"]["clean"] is True
    assert result["filter_matched"] is True
    assert result["erc"]["available"] is True
    assert result["erc"]["error_count"] == 0
    assert result["erc"]["warning_count"] == 0
    conn = result["connectivity"]
    for key in (
        "unconnected_pins",
        "unconnected_nets",
        "multi_connections",
        "shorts",
        "dangling_wire_ends",
        "missing_junctions",
        "extra_junctions",
    ):
        assert conn[key] == [], key
    assert result["blocking_findings"] == []
    assert result["summary"]["blocking_count"] == 0
    advisories = result["advisory_findings"]
    assert advisories
    assert result["summary"]["advisory_count"] == len(advisories)
    assert all(item["severity"] == "advisory" for item in advisories)
    rules = {item["rule"] for item in advisories}
    assert {"label_overlap_symbol", "label_overlap_text", "edge_hugging_wire"} <= rules

    label_issues = result["label_issues"]
    assert result["summary"]["label_issue_count"] == len(label_issues)
    assert result["metrics"]["label_issue_count"] == len(label_issues)
    assert any(
        issue["rule"] == "label_overlap_symbol"
        and issue["ref"] in {"RA", "RC"}
        and issue["severity"] == "advisory"
        for issue in label_issues
    )
    assert any(
        issue["rule"] == "label_overlap_text"
        and {issue["text"], issue["other_text"]} == {"AAAA", "BBBB"}
        and issue["severity"] == "advisory"
        for issue in label_issues
    )
    assert all(issue["severity"] == "advisory" for issue in label_issues)
    assert result["metrics"]["label_overlap_count"] >= 3
    edge_items = result["metrics"]["edge_hugging_wires"]
    assert edge_items
    assert result["summary"]["edge_hugging_wire_count"] == len(edge_items) >= 1
    assert all(item["severity"] == "advisory" for item in edge_items)
    assert result["summary"]["unconnected_pin_count"] == 0
    assert result["summary"]["missing_junction_count"] == 0
    assert result["erc"]["counted_count"] == 0


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_bad_wiring_report_locates_all_problem_classes(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_findings()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    path = _make_bad_wiring(tmp_path)
    before = _snapshot(path)
    result = _run(_tools()["schematic_review_wiring"](schematic_path=path))

    assert result["success"] is True
    assert result["clean"] is False
    conn = result["connectivity"]
    assert conn["baseline"]["available"] is True

    # Unconnected pin (RX is completely unwired), located by ref/pin/coords/net.
    rx_pins = [
        item for item in conn["unconnected_pins"] if item["ref"] == "RX" and item["pin"] == "1"
    ]
    assert rx_pins and rx_pins[0]["x_mm"] == 90.0 and rx_pins[0]["y_mm"] == 127.46
    assert rx_pins[0]["net"]

    # Dangling wire end off RB pin 2.
    assert any(
        item["x_mm"] == 90.0 and item["y_mm"] == 53.34 for item in conn["dangling_wire_ends"]
    )
    # Missing junction at the T branch and extra junction with no arms.
    missing = conn["missing_junctions"]
    assert any(item["x_mm"] == 63.5 and item["y_mm"] == 48.26 for item in missing)
    assert missing[0]["arms"] == 3
    assert any(
        item["x_mm"] == 100.0 and item["y_mm"] == 60.0 and item["arms"] == 0
        for item in conn["extra_junctions"]
    )

    label_rules = {issue["rule"] for issue in result["label_issues"]}
    assert {
        "stacked_label",
        "label_unattached",
        "label_overlap_symbol",
        "label_overlap_wire",
    } <= label_rules
    assert any(
        issue["rule"] == "stacked_label" and issue["text"] == "DUP"
        for issue in result["label_issues"]
    )
    assert any(
        issue["rule"] == "label_overlap_symbol"
        and issue["text"] == "SYM"
        and issue.get("ref") == "RC"
        for issue in result["label_issues"]
    )
    assert any(
        issue["rule"] == "label_overlap_wire" and issue["text"] == "OVL"
        for issue in result["label_issues"]
    )

    metrics = result["metrics"]
    assert metrics["estimated_wirelength_mm"] > 0
    assert metrics["wire_detour_excess_mm"] > 0
    assert metrics["wire_detour_ratio_max"] > 1.5
    assert metrics["long_wire_count"] >= 1
    assert metrics["wire_crossings"] >= 1
    assert metrics["edge_hugging_wire_count"] >= 1
    assert metrics["tight_channel_wire_count"] >= 1
    assert metrics["unaligned_stub_count"] >= 1
    assert metrics["label_overlap_count"] >= 1
    assert metrics["label_issue_count"] >= 5

    # Severity tiers: blocking classes stay in blocking_findings/count while
    # cosmetic label overlaps and wire readability stay advisory.
    assert result["summary"]["blocking_count"] == len(result["blocking_findings"]) > 0
    assert result["summary"]["advisory_count"] == len(result["advisory_findings"]) > 0
    assert all(item["severity"] == "blocking" for item in result["blocking_findings"])
    assert all(item["severity"] == "advisory" for item in result["advisory_findings"])
    blocking_rules = {item["rule"] for item in result["blocking_findings"]}
    assert {
        "unconnected_pin",
        "dangling_wire_end",
        "missing_junction",
        "extra_junction",
        "stacked_label",
        "label_unattached",
        "label_overlap_wire",
    } <= blocking_rules
    advisory_rules = {item["rule"] for item in result["advisory_findings"]}
    assert {
        "label_overlap_symbol",
        "long_wire",
        "wire_crossing",
        "edge_hugging_wire",
        "tight_channel_wire",
        "unaligned_stub",
    } <= advisory_rules
    for key in (
        "unconnected_pins",
        "unconnected_nets",
        "multi_connections",
        "dangling_wire_ends",
        "missing_junctions",
        "extra_junctions",
    ):
        assert all(item["severity"] == "blocking" for item in conn[key]), key
    for issue in result["label_issues"]:
        expected = (
            "advisory"
            if issue["rule"] in {"label_overlap_symbol", "label_overlap_text"}
            else "blocking"
        )
        assert issue["severity"] == expected, issue
    for key in (
        "long_wires",
        "wire_crossing_items",
        "edge_hugging_wires",
        "tight_channel_wires",
        "unaligned_stubs",
    ):
        assert all(item["severity"] == "advisory" for item in metrics[key]), key

    # ERC aggregation reflects the existing run_erc output unchanged.
    erc = result["erc"]
    assert erc["available"] is True and erc["success"] is True
    assert erc["violation_count"] == 3
    assert erc["error_count"] == 1
    assert erc["warning_count"] == 1
    assert erc["exclusion_count"] == 1
    assert erc["counted_count"] == 2
    assert {group["type"] for group in erc["groups"]} == {
        "pin_not_connected",
        "lib_symbol_issues",
        "excluded_marker",
    }
    assert "RA" in erc["by_ref"]
    assert "pin_not_connected" in {item["type"] for item in erc["by_ref"]["RA"]}
    assert "N$" in json.dumps(erc["by_net"]) or "OVL" in erc["by_net"]
    # ERC severity collision is explicit: erc.violations keeps KiCad's
    # error/warning values while normalized blocking copies carry blocking
    # and preserve the original in source_severity.
    erc_by_type = {item["type"]: item for item in erc["violations"]}
    assert erc_by_type["pin_not_connected"]["severity"] == "error"
    assert erc_by_type["lib_symbol_issues"]["severity"] == "warning"
    assert erc_by_type["excluded_marker"]["excluded"] is True
    normalized_erc = [item for item in result["blocking_findings"] if item.get("category") == "erc"]
    assert {item["rule"] for item in normalized_erc} == {
        "pin_not_connected",
        "lib_symbol_issues",
    }
    assert all(item["severity"] == "blocking" for item in normalized_erc)
    assert {item["source_severity"] for item in normalized_erc} == {"error", "warning"}
    assert not any(item.get("type") == "excluded_marker" for item in normalized_erc)

    assert _snapshot(path) == before
    assert not Path(path + ".bak").exists()


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_wiring_nets_filter_matched_unmatched_and_empty(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    path = _make_bad_wiring(tmp_path)
    tools = _tools()["schematic_review_wiring"]

    full = _run(tools(schematic_path=path))
    filtered = _run(tools(schematic_path=path, nets=["OVL", "NOPE"]))
    assert filtered["success"] is True
    assert filtered["filter_matched"] is True
    assert filtered["nets_filter"] == ["OVL"]
    assert filtered["unmatched_nets"] == ["NOPE"]
    assert filtered["summary"]["unconnected_pin_count"] == 0
    # The T branch joins the selected OVL wire and an anonymous net, so its
    # missing junction remains in the filtered report.
    assert filtered["summary"]["missing_junction_count"] == 1
    assert filtered["summary"]["label_issue_count"] == 1
    assert filtered["summary"]["label_issue_count"] < full["summary"]["label_issue_count"]
    assert filtered["metrics"]["estimated_wirelength_mm"] == pytest.approx(25.4, abs=1e-4)
    assert filtered["label_issues"] == [
        issue
        for issue in filtered["label_issues"]
        if issue.get("text") == "OVL" or issue.get("texts") == ["OVL"]
    ]
    assert filtered["clean"] is False

    none = _run(tools(schematic_path=path, nets=["NOPE"]))
    assert none["success"] is True
    assert none["filter_matched"] is False
    assert none["clean"] is False
    assert none["nets_filter"] == []
    assert none["unmatched_nets"] == ["NOPE"]
    assert none["connectivity"]["unconnected_pins"] == []
    assert none["connectivity"]["missing_junctions"] == []
    assert none["label_issues"] == []
    assert none["metrics"]["estimated_wirelength_mm"] == 0.0
    assert none["summary"]["unconnected_pin_count"] == 0
    assert none["summary"]["label_issue_count"] == 0
    assert none["blocking_findings"] == [
        item for item in none["blocking_findings"] if item["rule"] == "filter_mismatch"
    ]
    assert none["summary"]["blocking_count"] == len(none["blocking_findings"]) == 1
    assert none["blocking_findings"][0]["severity"] == "blocking"

    # Empty list means whole sheet (no filter), matching PCB review conventions.
    whole = _run(tools(schematic_path=path, nets=[]))
    assert whole["nets_filter"] is None
    assert whole["filter_matched"] is True
    assert whole["summary"]["label_issue_count"] == full["summary"]["label_issue_count"]


def test_wiring_connectivity_baseline_comparison_unconnected_net_and_short(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    path = _make_clean(tmp_path, "compare.kicad_sch")
    # Add an unwired third pin so a mocked logical net can split geometrically.
    sch = safe_schematic(path)
    raw = _cached_lib_symbol_raw(sch, "Device:R_Small")
    sch.new_from_list(
        _build_placed_symbol(
            "Device:R_Small",
            110.0,
            50.8,
            0,
            1,
            "RX",
            "10k",
            _ROOT_UUID,
            "fixture",
            raw,
        )
    )
    save_schematic(path, sch)
    _remove_backup(path)
    tools = _tools()["schematic_review_wiring"]

    def _fake_netlist(logical_nets):
        def _extract(_path):
            return {"nets": logical_nets}

        return _extract

    monkeypatch.setattr(
        review_tools,
        "extract_netlist",
        _fake_netlist(
            {
                "N1": [
                    {"component": "RA", "pin": "1"},
                    {"component": "RB", "pin": "1"},
                    {"component": "RX", "pin": "1"},
                ]
            }
        ),
    )
    split = _run(tools(schematic_path=path))
    assert split["connectivity"]["unconnected_nets"], split
    net_item = split["connectivity"]["unconnected_nets"][0]
    assert net_item["net"] == "N1"
    assert net_item["cluster_count"] == 2
    assert any(pin["ref"] == "RX" for pin in net_item["missing_pins"])
    assert split["clean"] is False
    assert split["summary"]["blocking_count"] == len(split["blocking_findings"]) > 0
    assert any(
        item["rule"] == "unconnected_net" and item["severity"] == "blocking"
        for item in split["blocking_findings"]
    )
    assert net_item["severity"] == "blocking"
    assert all(item["severity"] == "blocking" for item in split["blocking_findings"])

    monkeypatch.setattr(
        review_tools,
        "extract_netlist",
        _fake_netlist(
            {
                "N1": [{"component": "RA", "pin": "1"}],
                "N2": [{"component": "RB", "pin": "1"}],
            }
        ),
    )
    short = _run(tools(schematic_path=path))
    shorts = short["connectivity"]["multi_connections"]
    assert len(shorts) == 1
    assert short["connectivity"]["shorts"] == shorts
    assert shorts[0]["rule"] == "short"
    assert shorts[0]["logical_nets"] == ["N1", "N2"]
    assert {pin["ref"] for pin in shorts[0]["pins"]} == {"RA", "RB"}
    assert short["summary"]["short_count"] == 1
    assert short["clean"] is False
    assert short["summary"]["blocking_count"] == len(short["blocking_findings"]) > 0
    assert any(
        item["rule"] == "short" and item["severity"] == "blocking"
        for item in short["blocking_findings"]
    )


def test_wiring_erc_unavailable_keeps_report_usable(tmp_path, monkeypatch):
    async def _unavailable(schematic_path, severity="default", ctx=None):
        return {"success": False, "error": "kicad-cli not found"}

    monkeypatch.setattr(erc_tools, "run_erc_impl", _unavailable)
    path = _make_clean(tmp_path)
    result = _run(_tools()["schematic_review_wiring"](schematic_path=path))
    assert result["success"] is True
    assert result["clean"] is False
    assert result["erc"]["available"] is False
    assert result["erc"]["success"] is False
    assert "kicad-cli not found" in result["erc"]["error"]
    assert result["erc"]["counted_count"] == 0
    assert result["connectivity"]["baseline"]["available"] is True
    assert result["summary"]["clean"] is False
    assert result["summary"]["blocking_count"] == len(result["blocking_findings"]) >= 1
    assert any(
        item["rule"] == "erc_unavailable" and item["severity"] == "blocking"
        for item in result["blocking_findings"]
    )


def test_wiring_baseline_unavailable_is_blocking(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)

    def _broken_baseline(_path):
        raise RuntimeError("netlist export unavailable")

    monkeypatch.setattr(review_tools, "extract_netlist", _broken_baseline)
    path = _make_clean(tmp_path)
    result = _run(_tools()["schematic_review_wiring"](schematic_path=path))
    assert result["success"] is True
    assert result["connectivity"]["baseline"]["available"] is False
    assert result["erc"]["available"] is True
    assert result["clean"] is False
    assert result["summary"]["blocking_count"] == len(result["blocking_findings"]) >= 1
    assert any(
        item["rule"] == "baseline_unavailable" and item["severity"] == "blocking"
        for item in result["blocking_findings"]
    )


def _fake_clean_netlist(_path):
    return {
        "nets": {
            "N1": [
                {"component": "RA", "pin": "1"},
                {"component": "RB", "pin": "1"},
            ],
            "N2": [
                {"component": "RA", "pin": "2"},
                {"component": "RB", "pin": "2"},
            ],
        }
    }


def test_wiring_conflicting_and_invalid_labels_are_blocking(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    monkeypatch.setattr(review_tools, "extract_netlist", _fake_clean_netlist)
    tools = _tools()["schematic_review_wiring"]

    conflict_path = _make_schematic(
        tmp_path,
        name="conflicting_labels.kicad_sch",
        placements=[("RA", 50.8, 50.8, 0), ("RB", 76.2, 50.8, 0)],
        wires=[(50.8, 48.26, 76.2, 48.26), (50.8, 53.34, 76.2, 53.34)],
        labels=[("NETA", 50.8, 48.26, 180), ("NETB", 76.2, 48.26, 0)],
    )
    conflict = _run(tools(schematic_path=conflict_path))
    assert conflict["success"] is True, conflict
    assert conflict["clean"] is False
    assert any(
        item["rule"] == "conflicting_label_names" and item["severity"] == "blocking"
        for item in conflict["blocking_findings"]
    )
    assert conflict["summary"]["blocking_count"] == len(conflict["blocking_findings"]) >= 1

    invalid_path = _make_schematic(
        tmp_path,
        name="invalid_labels.kicad_sch",
        placements=[("RA", 50.8, 50.8, 0), ("RB", 76.2, 50.8, 0)],
        wires=[(50.8, 48.26, 76.2, 48.26), (50.8, 53.34, 76.2, 53.34)],
        labels=[("", 50.8, 48.26, 180)],
    )
    invalid = _run(tools(schematic_path=invalid_path))
    assert invalid["success"] is True, invalid
    assert invalid["clean"] is False
    assert any(
        item["rule"] == "invalid_label_name" and item["severity"] == "blocking"
        for item in invalid["blocking_findings"]
    )
    assert invalid["summary"]["blocking_count"] == len(invalid["blocking_findings"]) >= 1


def test_wiring_validation_and_unsupported(tmp_path):
    tools = _tools()["schematic_review_wiring"]
    missing = _run(tools(schematic_path=str(tmp_path / "missing.kicad_sch")))
    assert missing["success"] is False and "error" in missing
    bad_nets = _run(tools(schematic_path=_make_clean(tmp_path), nets=[""]))
    assert bad_nets["success"] is False and "nets" in bad_nets["error"]
    path = _make_clean(tmp_path, "missing_child_wiring.kicad_sch")
    sch = safe_schematic(path)
    sch.new_from_list(
        [
            sexpdata.Symbol("sheet"),
            [sexpdata.Symbol("at"), 100.0, 100.0],
            [sexpdata.Symbol("size"), 20.0, 20.0],
            [sexpdata.Symbol("property"), "Sheetname", "Missing"],
            [sexpdata.Symbol("property"), "Sheetfile", "missing_wiring.kicad_sch"],
            [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
        ]
    )
    save_schematic(path, sch)
    _remove_backup(path)
    missing_child = _run(tools(schematic_path=path))
    assert missing_child["success"] is False
    assert missing_child["reason"] == "schematic_not_found"
    assert "missing_wiring.kicad_sch" in missing_child["error"]


@_REQUIRES_KICAD_CLI
@pytest.mark.requires_kicad
def test_live_real_erc_and_netlist_review_clean(tmp_path, monkeypatch):
    """End-to-end real kicad-cli netlist + ERC path on a clean schematic."""
    from kcaa.utils import path_validator as path_validator_mod
    from kcaa.utils import secure_subprocess as secure_subprocess_mod
    from kcaa.utils.config import config

    project = tmp_path / "project"
    project.mkdir()
    path = _make_clean(project, "board.kicad_sch")
    (project / "board.kicad_pro").write_text("{}\n", encoding="utf-8")
    state_file = tmp_path / "state.json"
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
    clear_netlist_cache()

    result = _run(_tools()["schematic_review_wiring"](schematic_path=path))
    assert result["success"] is True, result
    assert result["connectivity"]["baseline"]["available"] is True
    assert result["erc"]["available"] is True
    assert result["erc"]["success"] is True
    assert result["erc"]["error_count"] == 0
    assert result["erc"]["warning_count"] == 0
    assert result["clean"] is True


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_repeated_local_labels_at_distinct_positions_remain_clean(tmp_path, monkeypatch):
    """Same label text at distinct wire ends is normal KiCad connectivity."""
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    path = _make_schematic(
        tmp_path,
        name="repeated_labels.kicad_sch",
        placements=[("RA", 50.8, 50.8, 90), ("RB", 76.2, 50.8, 90)],
        wires=[
            (48.26, 50.8, 40.64, 50.8),
            (53.34, 50.8, 73.66, 50.8),
            (78.74, 50.8, 86.36, 50.8),
        ],
        labels=[
            ("SIG", 40.64, 50.8, 180, "label"),
            ("SIG", 86.36, 50.8, 0, "label"),
        ],
    )
    before = _snapshot(path)
    result = _run(_tools()["schematic_review_wiring"](schematic_path=path))
    assert result["success"] is True
    assert result["clean"] is True
    assert result["label_issues"] == []
    assert result["summary"]["label_issue_count"] == 0
    assert result["metrics"]["label_issue_count"] == 0
    assert result["connectivity"]["unconnected_pins"] == []
    assert result["connectivity"]["unconnected_nets"] == []
    assert _snapshot(path) == before


# ---------------------------------------------------------------------------
# Multi-page / hierarchy coverage
# ---------------------------------------------------------------------------


def test_hierarchy_placement_review_own_no_connect_on_child_sheet(tmp_path):
    fx = _make_hierarchy_fixture(tmp_path)
    before = _run(_tools()["schematic_review_placement"](schematic_path=fx["root"]))
    child_before = before["sheets"][1]
    _append_no_connect(fx["child1"], 48.26, 50.8)
    after = _run(_tools()["schematic_review_placement"](schematic_path=fx["root"]))
    child_after = after["sheets"][1]

    assert after["success"] is True, after
    assert not any(v["rule"] == "pin_no_connect_collision" for v in child_after["violations"])
    assert child_after["clean"] == child_before["clean"]
    assert child_after["summary"] == child_before["summary"]


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_hierarchy_placement_review_per_sheet_and_sheet_symbol_class(tmp_path):
    fx = _make_hierarchy_fixture(tmp_path)
    result = _run(_tools()["schematic_review_placement"](schematic_path=fx["root"]))
    assert result["success"] is True
    assert result["hierarchy_sheet_count"] == 3
    assert len(result["sheets"]) == 3
    paths = [s["sheet_path"] for s in result["sheets"]]
    files = [s["sheet_file"] for s in result["sheets"]]
    assert paths[0] == "/" + _ROOT_UUID
    assert files == ["root.kicad_sch", "child1.kicad_sch", "child2.kicad_sch"]
    assert len(set(paths)) == 3
    for sheet in result["sheets"]:
        assert sheet["sheet_path"] in result["sheet_paths"]
        assert not os.path.isabs(sheet["sheet_file"])
        assert sheet["render"] == {"rendered": False, "output_path": None, "reason": None}
    root_sheet = result["sheets"][0]
    assert root_sheet["metrics"]["sheet_symbol_count"] == 2
    assert len(root_sheet["metrics"]["sheet_symbols"]) == 2
    assert root_sheet["metrics"]["orientation_inconsistency_count"] == 0
    assert root_sheet["metrics"]["same_kind_misaligned_count"] == 0
    # Sheet symbols participate in parent spacing and alignment as their own class.
    assert root_sheet["metrics"]["symbol_spacing"]["pair_count"] >= 1
    # Children are reviewed independently with their own sheet attribution.
    for child in result["sheets"][1:]:
        assert child["summary"]["symbol_count"] == 2
        assert (
            child["sheet_path"]
            == paths[[s["sheet_file"] for s in result["sheets"]].index(child["sheet_file"])]
        )

    # Parent sheet-block overlap + alignment is reported as its own class.
    overlap_dir = tmp_path / "overlap"
    overlap_dir.mkdir()
    overlap_fx = _make_hierarchy_fixture(overlap_dir, overlap_sheets=True)
    overlap = _run(_tools()["schematic_review_placement"](schematic_path=overlap_fx["root"]))
    root_overlap = overlap["sheets"][0]
    rules = {v.get("rule") for v in root_overlap["violations"]}
    assert "sheet_symbol_overlap" in rules
    assert any(v.get("kind") == "sheet_symbol" for v in root_overlap["violations"])
    assert root_overlap["metrics"]["sheet_symbol_alignment_violations"] >= 1
    assert root_overlap["metrics"]["alignment_violations"] >= 1
    assert root_overlap["clean"] is False


def test_sheet_symbol_review_bbox_near_top_and_out_of_page(tmp_path):
    (tmp_path / "legal").mkdir()
    (tmp_path / "oob").mkdir()
    groups = {"child1_groups": {"R1": "g1", "R2": "g1"}, "child2_groups": {"R3": "g2", "R4": "g2"}}
    legal = _make_hierarchy_fixture(
        tmp_path / "legal",
        child1_groups=groups["child1_groups"],
        child2_groups=groups["child2_groups"],
        sheet1_at=(50.8, 10.16),
        sheet2_at=(127.0, 114.3),
        sheet_size=(50.8, 50.8),
        connect_sheet_pins=False,
    )
    result = _run(_tools()["schematic_review_placement"](schematic_path=legal["root"]))
    assert result["success"] is True, result
    assert result["clean"] is True, result
    root_report = result["sheets"][0]
    assert root_report["clean"] is True, root_report
    assert root_report["summary"]["unplaced_count"] == 0
    assert not any(
        v.get("rule") in ("out_of_page", "title_block_intrusion") for v in root_report["violations"]
    )
    entries = {entry["sheet_uuid"]: entry for entry in root_report["metrics"]["sheet_symbols"]}
    assert entries[legal["sheet1_uuid"]]["bbox"] == {
        "min_x": 50.8,
        "min_y": 10.16,
        "max_x": 101.6,
        "max_y": 60.96,
        "width": 50.8,
        "height": 50.8,
    }
    assert entries[legal["sheet2_uuid"]]["bbox"] == {
        "min_x": 127.0,
        "min_y": 114.3,
        "max_x": 177.8,
        "max_y": 165.1,
        "width": 50.8,
        "height": 50.8,
    }

    oob = _make_hierarchy_fixture(
        tmp_path / "oob",
        child1_groups=groups["child1_groups"],
        child2_groups=groups["child2_groups"],
        sheet1_at=(50.8, 190.0),
        sheet2_at=(127.0, 114.3),
        sheet_size=(50.8, 50.8),
        connect_sheet_pins=False,
    )
    out_result = _run(_tools()["schematic_review_placement"](schematic_path=oob["root"]))
    assert out_result["success"] is True
    assert out_result["clean"] is False
    out_root = out_result["sheets"][0]
    sheet_ref = f"#SHEET_{oob['sheet1_uuid']}"
    assert any(
        v.get("rule") == "out_of_page" and v.get("ref") == sheet_ref for v in out_root["violations"]
    )
    assert any(
        item.get("ref") == sheet_ref and "out_of_page" in item.get("reasons", [])
        for item in out_root["unplaced"]
    )


def test_sheet_symbol_review_bbox_matches_placement_plan_after_apply(tmp_path):
    fx = _make_hierarchy_fixture(
        tmp_path,
        child1_groups={"R1": "g1", "R2": "g1"},
        child2_groups={"R3": "g2", "R4": "g2"},
        sheet2_at=(199.39, 114.3),
        sheet_size=(50.8, 50.8),
        connect_sheet_pins=False,
    )
    plan = _run(_plan_tools()["schematic_plan_placement"](schematic_path=fx["root"]))
    assert plan["success"] is True, plan
    planned = next(
        move
        for move in plan["moves"]
        if move.get("kind") == "sheet_symbol" and move.get("sheet_uuid") == fx["sheet1_uuid"]
    )
    assert planned["key"] == f"SHEET:{fx['sheet1_uuid']}"
    assert planned["from"]["y_mm"] == 49.53

    applied = _run(
        _plan_tools()["schematic_apply_placement_plan"](
            plan_id=plan["plan_id"],
            sheet_blocks=[fx["sheet1_uuid"]],
            overrides={f"SHEET:{fx['sheet1_uuid']}": {"x_mm": 50.8, "y_mm": 10.16}},
        )
    )
    assert applied["success"] is True, applied
    applied_move = next(
        move
        for move in applied["moves"]
        if move.get("kind") == "sheet_symbol" and move.get("sheet_uuid") == fx["sheet1_uuid"]
    )
    assert applied_move["to"] == {"x_mm": 50.8, "y_mm": 10.16, "rotation_deg": 0}

    review = _run(_tools()["schematic_review_placement"](schematic_path=fx["root"]))
    assert review["success"] is True, review
    assert review["clean"] is True, review
    root_report = review["sheets"][0]
    assert root_report["clean"] is True, root_report
    assert not any(
        v.get("rule") == "out_of_page" and v.get("ref") == planned["key"]
        for v in root_report["violations"]
    )
    entry = next(
        item
        for item in root_report["metrics"]["sheet_symbols"]
        if item["sheet_uuid"] == fx["sheet1_uuid"]
    )
    to = applied_move["to"]
    assert entry["bbox"] == {
        "min_x": to["x_mm"],
        "min_y": to["y_mm"],
        "max_x": round(to["x_mm"] + 50.8, 4),
        "max_y": round(to["y_mm"] + 50.8, 4),
        "width": 50.8,
        "height": 50.8,
    }


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_hierarchy_wiring_review_attribution_scope_and_missing_pin(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    fx = _make_hierarchy_fixture(tmp_path, child2_pin="OUT")
    result = _run(_tools()["schematic_review_wiring"](schematic_path=fx["root"]))
    assert result["success"] is True
    assert len(result["sheets"]) == 3
    root_sheet, child1, child2 = result["sheets"]
    assert child1["sheet_file"] == "child1.kicad_sch"
    assert child2["sheet_file"] == "child2.kicad_sch"
    assert child1["sheet_path"].endswith("/" + fx["sheet1_uuid"])
    assert child2["sheet_path"].endswith("/" + fx["sheet2_uuid"])

    # Same-name local label SIG appears in both children but is never linked across pages.
    assert "SIG" in result["hierarchy"]["local_label_scopes"]
    scopes = result["hierarchy"]["local_label_scopes"]["SIG"]
    assert {s["sheet_file"] for s in scopes} == {"child1.kicad_sch", "child2.kicad_sch"}
    assert not any(
        entry.get("text") == "SIG" for entry in result["hierarchy"]["cross_sheet_connections"]
    )
    # Global label scope is listed across both child sheets.
    glb = next(g for g in result["hierarchy"]["global_labels"] if g["text"] == "GLB")
    assert glb["cross_sheet"] is True
    assert {s["sheet_file"] for s in scopes} >= {"child1.kicad_sch", "child2.kicad_sch"}
    assert set(glb["sheet_files"]) == {"child1.kicad_sch", "child2.kicad_sch"}
    assert any(
        c.get("kind") == "global_label" and c.get("text") == "GLB"
        for c in result["hierarchy"]["cross_sheet_connections"]
    )
    # Child1 hier label IN matches pin IN; child2 hier IN vs parent pin OUT is flagged
    # with sheet_path attribution on both the child and parent reports.
    issues = result["hierarchy"]["hierarchical_issues"]
    assert any(
        i["rule"] == "hierarchical_label_missing_sheet_pin"
        and i["sheet_path"] == child2["sheet_path"]
        and i["text"] == "IN"
        for i in issues
    )
    assert any(
        i["rule"] == "sheet_pin_missing_hierarchical_label"
        and i["sheet_path"] == root_sheet["sheet_path"]
        and i["sheet_pin"] == "OUT"
        and i["child_sheet_path"] == child2["sheet_path"]
        for i in issues
    )
    assert child2["clean"] is False and root_sheet["clean"] is False
    cross = result["hierarchy"]["cross_sheet_unconnected"]
    assert {item["kind"] for item in cross} >= {
        "hierarchical_label_missing_sheet_pin",
        "sheet_pin_missing_hierarchical_label",
    }
    assert result["cross_sheet_unconnected"] == cross
    assert all(item.get("sheet_path") in result["sheet_paths"] for item in cross)
    assert result["hierarchy"]["cross_sheet_extra_connections"] == []
    assert all(item.get("sheet_path") in result["sheet_paths"] for item in result["label_issues"])
    assert len(result["hierarchy_issues"]) == 2
    assert len(result["cross_sheet_unconnected"]) == 2
    assert root_sheet["summary"]["blocking_count"] == 1
    assert child1["summary"]["blocking_count"] == 0
    assert child2["summary"]["blocking_count"] == 1
    assert [item["rule"] for item in root_sheet["blocking_findings"]] == [
        "sheet_pin_missing_hierarchical_label"
    ]
    assert [item["rule"] for item in child2["blocking_findings"]] == [
        "hierarchical_label_missing_sheet_pin"
    ]
    assert any(
        item["rule"] == "cross_sheet_unconnected"
        and item["kind"] == "hierarchical_label_missing_sheet_pin"
        for item in child2["cross_sheet_unconnected"]
    )
    assert result["summary"]["blocking_count"] == len(result["blocking_findings"]) == 2
    assert result["summary"]["blocking_count"] == sum(
        sheet["summary"]["blocking_count"] for sheet in result["sheets"]
    )
    assert all(item["severity"] == "blocking" for item in result["blocking_findings"])
    assert {item["rule"] for item in result["blocking_findings"]} == {
        "hierarchical_label_missing_sheet_pin",
        "sheet_pin_missing_hierarchical_label",
    }
    # Hierarchy mirrors remain in the legacy detailed list but are not
    # double-counted alongside their original blocking hierarchy issue.
    assert not any(
        item["rule"] == "cross_sheet_unconnected" for item in result["blocking_findings"]
    )
    for sheet in result["sheets"]:
        assert sheet["erc"]["available"] is True
        assert "sheet_path" in sheet and "sheet_file" in sheet
        assert sheet["summary"]["blocking_count"] == len(sheet["blocking_findings"])
        assert sheet["summary"]["advisory_count"] == len(sheet["advisory_findings"])
        for item in sheet["connectivity"]["unconnected_pins"]:
            assert item["sheet_path"] == sheet["sheet_path"]


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_hierarchy_sheet_filter_and_per_sheet_overlay(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    fx = _make_hierarchy_fixture(tmp_path)
    clean_wiring = _run(_tools()["schematic_review_wiring"](schematic_path=fx["root"]))
    assert clean_wiring["success"] is True
    assert clean_wiring["clean"] is True
    assert all(sheet["clean"] for sheet in clean_wiring["sheets"])

    roots = _run(_tools()["schematic_review_placement"](schematic_path=fx["root"]))
    child1_path = roots["sheets"][1]["sheet_path"]
    child1_file = roots["sheets"][1]["sheet_file"]

    placement_filtered = _run(
        _tools()["schematic_review_placement"](
            schematic_path=fx["root"],
            sheet_paths=[child1_path, "/missing-sheet"],
        )
    )
    assert placement_filtered["success"] is True
    assert placement_filtered["filter_matched"] is True
    assert len(placement_filtered["sheets"]) == 1
    assert placement_filtered["sheets"][0]["sheet_path"] == child1_path
    assert placement_filtered["sheets"][0]["sheet_file"] == child1_file
    assert placement_filtered["unmatched_sheet_paths"] == ["/missing-sheet"]

    none = _run(
        _tools()["schematic_review_wiring"](
            schematic_path=fx["root"], sheet_paths=["/missing-sheet"]
        )
    )
    assert none["success"] is True
    assert none["filter_matched"] is False
    assert none["clean"] is False
    assert none["sheets"] == []
    assert [item["rule"] for item in none["blocking_findings"]] == ["filter_mismatch"]
    assert none["summary"]["blocking_count"] == 1

    placement_none = _run(
        _tools()["schematic_review_placement"](
            schematic_path=fx["root"], sheet_paths=["/missing-sheet"]
        )
    )
    assert placement_none["success"] is True
    assert placement_none["filter_matched"] is False
    assert placement_none["clean"] is False
    assert placement_none["sheets"] == []
    assert [item["rule"] for item in placement_none["blocking_findings"]] == ["filter_mismatch"]
    assert placement_none["summary"]["blocking_count"] == 1

    out_dir = tmp_path / "hier_renders"
    before = {p: _snapshot(str(p)) for p in (fx["root"], fx["child1"], fx["child2"])}
    raw = _run(
        _tools()["schematic_review_wiring"](
            schematic_path=fx["root"],
            include_image=True,
            output_dir=str(out_dir),
            sheet_paths=[child1_path],
        )
    )
    assert isinstance(raw, tuple)
    payload = json.loads(raw[0])
    assert payload["success"] is True
    assert payload["sheets"][0]["render"]["rendered"] is True
    out_path = Path(payload["sheets"][0]["render"]["output_path"])
    assert out_path.is_file()
    assert out_path.name.startswith("review_wiring_")
    assert out_path.name.endswith("_child1.png")
    for p, snap in before.items():
        assert _snapshot(str(p)) == snap
        assert not Path(p + ".bak").exists()


def test_multisheet_placement_aggregate_advisory_vs_blocking(tmp_path):
    fx = _make_hierarchy_fixture(
        tmp_path,
        child1_groups={"R1": "g1", "R2": "g1"},
        child2_groups={"R3": "g2", "R4": "g2"},
    )
    _add_resistor(fx["child1"], "RXADV", 127.0, 52.07, 0, group="g1")
    placement = _tools()["schematic_review_placement"]

    advisory_run = _run(placement(schematic_path=fx["root"]))
    assert advisory_run["success"] is True, advisory_run
    assert advisory_run["clean"] is True, advisory_run
    assert advisory_run["summary"]["blocking_count"] == 0
    assert advisory_run["blocking_findings"] == []
    assert all(sheet["clean"] for sheet in advisory_run["sheets"])
    child1 = next(
        sheet for sheet in advisory_run["sheets"] if sheet["sheet_file"] == "child1.kicad_sch"
    )
    assert child1["summary"]["blocking_count"] == 0
    assert child1["summary"]["advisory_count"] == len(child1["advisory_findings"]) > 0
    assert any(item["rule"] == "isolated_symbol" for item in child1["advisory_findings"])
    assert advisory_run["summary"]["advisory_count"] == sum(
        sheet["summary"]["advisory_count"] for sheet in advisory_run["sheets"]
    )
    assert len(advisory_run["advisory_findings"]) == advisory_run["summary"]["advisory_count"]
    assert any(
        item.get("sheet_path") == child1["sheet_path"]
        and item["rule"] == "isolated_symbol"
        and item["severity"] == "advisory"
        for item in advisory_run["advisory_findings"]
    )

    _move_symbol(fx["child2"], "R3", 295.0, 205.0)
    blocking_run = _run(placement(schematic_path=fx["root"]))
    assert blocking_run["success"] is True, blocking_run
    assert blocking_run["clean"] is False
    assert blocking_run["summary"]["blocking_count"] == len(blocking_run["blocking_findings"]) > 0
    assert blocking_run["summary"]["blocking_count"] == sum(
        sheet["summary"]["blocking_count"] for sheet in blocking_run["sheets"]
    )
    child2 = next(
        sheet for sheet in blocking_run["sheets"] if sheet["sheet_file"] == "child2.kicad_sch"
    )
    assert child2["clean"] is False
    assert child2["summary"]["blocking_count"] > 0
    assert any(
        item.get("sheet_path") == child2["sheet_path"] and item["rule"] == "out_of_page"
        for item in blocking_run["blocking_findings"]
    )


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_multisheet_wiring_aggregate_advisory_vs_blocking(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    fx = _make_hierarchy_fixture(tmp_path)
    _add_label(fx["child1"], "SIG", 53.34, 50.8, 180)
    wiring = _tools()["schematic_review_wiring"]

    advisory_run = _run(wiring(schematic_path=fx["root"]))
    assert advisory_run["success"] is True, advisory_run
    assert advisory_run["clean"] is True, advisory_run
    assert advisory_run["summary"]["blocking_count"] == 0
    assert advisory_run["blocking_findings"] == []
    assert all(sheet["clean"] for sheet in advisory_run["sheets"])
    child1 = next(
        sheet for sheet in advisory_run["sheets"] if sheet["sheet_file"] == "child1.kicad_sch"
    )
    assert child1["summary"]["blocking_count"] == 0
    assert child1["summary"]["advisory_count"] == len(child1["advisory_findings"]) > 0
    assert any(
        item["rule"] == "label_overlap_symbol" and item["severity"] == "advisory"
        for item in child1["advisory_findings"]
    )
    assert advisory_run["summary"]["advisory_count"] == sum(
        sheet["summary"]["advisory_count"] for sheet in advisory_run["sheets"]
    )
    assert len(advisory_run["advisory_findings"]) == advisory_run["summary"]["advisory_count"]
    assert any(
        item.get("sheet_path") == child1["sheet_path"]
        and item["rule"] == "label_overlap_symbol"
        and item["severity"] == "advisory"
        for item in advisory_run["advisory_findings"]
    )

    sch = safe_schematic(fx["child2"])
    sch.wire[0].delete()
    save_schematic(fx["child2"], sch)
    _remove_backup(fx["child2"])
    blocking_run = _run(wiring(schematic_path=fx["root"]))
    assert blocking_run["success"] is True, blocking_run
    assert blocking_run["clean"] is False
    assert blocking_run["summary"]["blocking_count"] == len(blocking_run["blocking_findings"]) > 0
    assert blocking_run["summary"]["blocking_count"] == sum(
        sheet["summary"]["blocking_count"] for sheet in blocking_run["sheets"]
    )
    assert all(item["severity"] == "blocking" for item in blocking_run["blocking_findings"])
    child2 = next(
        sheet for sheet in blocking_run["sheets"] if sheet["sheet_file"] == "child2.kicad_sch"
    )
    assert child2["clean"] is False
    assert child2["summary"]["blocking_count"] > 0
    assert any(
        item.get("sheet_path") == child2["sheet_path"] for item in blocking_run["blocking_findings"]
    )


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_multisheet_wiring_synthetic_precondition_findings_survive(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    fx = _make_hierarchy_fixture(tmp_path)
    wiring = _tools()["schematic_review_wiring"]
    original_extract = review_tools.extract_netlist
    original_export = review_tools.export_kicad_netlist

    def _broken_baseline(_path):
        raise RuntimeError("netlist export unavailable")

    def _broken_export(_path):
        raise RuntimeError("hierarchical netlist export unavailable")

    monkeypatch.setattr(review_tools, "extract_netlist", _broken_baseline)
    monkeypatch.setattr(review_tools, "export_kicad_netlist", _broken_export)
    baseline = _run(wiring(schematic_path=fx["root"]))
    assert baseline["success"] is True
    assert baseline["clean"] is False
    assert baseline["summary"]["baseline_available"] is False
    baseline_findings = [
        item for item in baseline["blocking_findings"] if item["rule"] == "baseline_unavailable"
    ]
    assert len(baseline_findings) == len(baseline["sheets"]) == 3
    assert {item["sheet_path"] for item in baseline_findings} == set(baseline["sheet_paths"])
    assert all(item["severity"] == "blocking" for item in baseline_findings)
    assert baseline["summary"]["blocking_count"] == len(baseline["blocking_findings"]) == 3

    monkeypatch.setattr(review_tools, "extract_netlist", original_extract)
    monkeypatch.setattr(review_tools, "export_kicad_netlist", original_export)

    async def _unavailable(schematic_path, severity="default", ctx=None):
        return {"success": False, "error": "kicad-cli not found"}

    monkeypatch.setattr(erc_tools, "run_erc_impl", _unavailable)
    erc_none = _run(wiring(schematic_path=fx["root"]))
    assert erc_none["success"] is True
    assert erc_none["clean"] is False
    assert erc_none["summary"]["erc_available"] is False
    erc_findings = [
        item for item in erc_none["blocking_findings"] if item["rule"] == "erc_unavailable"
    ]
    assert len(erc_findings) == len(erc_none["sheets"]) == 3
    assert {item["sheet_path"] for item in erc_findings} == set(erc_none["sheet_paths"])
    assert all(item["severity"] == "blocking" for item in erc_findings)
    assert erc_none["summary"]["blocking_count"] == len(erc_none["blocking_findings"]) == 3

    none = _run(wiring(schematic_path=fx["root"], sheet_paths=["/missing-sheet"]))
    assert none["success"] is True
    assert none["filter_matched"] is False
    assert none["clean"] is False
    assert [item["rule"] for item in none["blocking_findings"]] == ["filter_mismatch"]
    assert none["summary"]["blocking_count"] == len(none["blocking_findings"]) == 1


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_hierarchy_global_nets_and_groups_filters(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    fx = _make_hierarchy_fixture(tmp_path, child1_groups={"R1": "g1"})
    wiring = _tools()["schematic_review_wiring"]

    # SIG exists only on child sheets (absent on root) and is still matched.
    sig = _run(wiring(schematic_path=fx["root"], nets=["SIG"]))
    assert sig["success"] is True
    assert sig["filter_matched"] is True
    assert sig["nets_filter"] == ["SIG"]
    assert sig["unmatched_nets"] == []
    assert sig["clean"] is True
    assert all(sheet["filter_matched"] for sheet in sig["sheets"])
    assert all(sheet["nets_filter"] == ["SIG"] for sheet in sig["sheets"])

    # GLB is a global label on children only; partial match keeps unmatched
    # names global rather than per-sheet.
    glb = _run(wiring(schematic_path=fx["root"], nets=["GLB", "NOPE"]))
    assert glb["success"] is True
    assert glb["filter_matched"] is True
    assert glb["nets_filter"] == ["GLB"]
    assert glb["unmatched_nets"] == ["NOPE"]
    assert glb["clean"] is True

    unmatched = _run(wiring(schematic_path=fx["root"], nets=["NOPE"]))
    assert unmatched["success"] is True
    assert unmatched["filter_matched"] is False
    assert unmatched["clean"] is False
    assert unmatched["nets_filter"] == []
    assert unmatched["unmatched_nets"] == ["NOPE"]
    assert unmatched["connectivity"]["unconnected_pins"] == []

    placement = _tools()["schematic_review_placement"]
    grouped = _run(placement(schematic_path=fx["root"], groups=["g1", "ghost"]))
    assert grouped["success"] is True
    assert grouped["filter_matched"] is True
    assert grouped["groups_filter"] == ["g1"]
    assert grouped["unmatched_groups"] == ["ghost"]
    assert grouped["unmatched"] == ["ghost"]
    assert grouped["sheets"][1]["summary"]["symbol_count"] == 1
    assert grouped["sheets"][2]["summary"]["symbol_count"] == 0

    no_group = _run(placement(schematic_path=fx["root"], groups=["ghost"]))
    assert no_group["success"] is True
    assert no_group["filter_matched"] is False
    assert no_group["clean"] is False
    assert no_group["groups_filter"] == []
    assert no_group["unmatched_groups"] == ["ghost"]
    assert all(sheet["summary"]["symbol_count"] == 0 for sheet in no_group["sheets"])


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_hierarchy_sheet_filter_preserves_cross_sheet_issue_scope(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    fx = _make_hierarchy_fixture(tmp_path, child2_pin="OUT")
    wiring = _tools()["schematic_review_wiring"]

    full = _run(wiring(schematic_path=fx["root"]))
    root_path, child1_path, child2_path = [sheet["sheet_path"] for sheet in full["sheets"]]
    assert len(full["hierarchy_issues"]) == 2

    root_only = _run(wiring(schematic_path=fx["root"], sheet_paths=[root_path]))
    assert root_only["success"] is True
    assert root_only["filter_matched"] is True
    assert len(root_only["sheets"]) == 1
    assert root_only["sheets"][0]["clean"] is False
    assert root_only["clean"] is False
    assert [item["rule"] for item in root_only["hierarchy_issues"]] == [
        "sheet_pin_missing_hierarchical_label"
    ]
    assert root_only["hierarchy_issues"][0]["sheet_path"] == root_path

    child2_only = _run(wiring(schematic_path=fx["root"], sheet_paths=[child2_path]))
    assert child2_only["success"] is True
    assert child2_only["filter_matched"] is True
    assert child2_only["sheets"][0]["clean"] is False
    assert child2_only["clean"] is False
    assert [item["rule"] for item in child2_only["hierarchy_issues"]] == [
        "hierarchical_label_missing_sheet_pin"
    ]
    assert child2_only["hierarchy_issues"][0]["sheet_path"] == child2_path

    child1_only = _run(wiring(schematic_path=fx["root"], sheet_paths=[child1_path]))
    assert child1_only["success"] is True
    assert child1_only["filter_matched"] is True
    assert child1_only["hierarchy_issues"] == []
    assert child1_only["sheets"][0]["clean"] is True
    assert child1_only["clean"] is True


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_hierarchy_cross_sheet_logical_net_and_extra_connection(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    fx = _make_hierarchy_fixture(tmp_path)
    wiring = _tools()["schematic_review_wiring"]
    clean = _run(wiring(schematic_path=fx["root"]))
    assert clean["hierarchy"]["cross_sheet_unconnected"] == []
    assert clean["hierarchy"]["cross_sheet_extra_connections"] == []
    assert clean["cross_sheet_unconnected"] == []
    assert clean["cross_sheet_extra_connections"] == []

    # Force the Kicad baseline to keep the two GLB pins in distinct logical
    # nets while the actual global labels join them across child sheets.
    real_export = review_tools.export_kicad_netlist

    def _split_glb_export(path):
        exported = real_export(path)
        nets = []
        for net in exported["nets"]:
            if net["name"] == "GLB":
                for index, node in enumerate(net["nodes"]):
                    nets.append({"name": f"GLB_LOGICAL_{index}", "nodes": [node]})
            else:
                nets.append(net)
        return {"components": exported["components"], "nets": nets}

    monkeypatch.setattr(review_tools, "export_kicad_netlist", _split_glb_export)
    extra = _run(wiring(schematic_path=fx["root"]))
    assert extra["success"] is True
    extra_items = extra["hierarchy"]["cross_sheet_extra_connections"]
    assert len(extra_items) == 1
    item = extra_items[0]
    assert item["rule"] == "cross_sheet_extra_connection"
    assert item["kind"] == "logical_nets_short"
    assert item["nets"] == ["GLB_LOGICAL_0", "GLB_LOGICAL_1"]
    assert set(item["sheet_paths"]) == {
        extra["sheets"][1]["sheet_path"],
        extra["sheets"][2]["sheet_path"],
    }
    assert {pin["ref"] for pin in item["pins"]} == {"R2", "R4"}
    assert extra["clean"] is False
    assert extra["summary"]["cross_sheet_extra_connection_count"] == 1
    extra_blockers = [
        item
        for item in extra["blocking_findings"]
        if item["rule"] == "cross_sheet_extra_connection"
    ]
    assert len(extra_blockers) == 1
    assert extra_blockers[0]["severity"] == "blocking"
    assert extra_blockers[0]["category"] == "cross_sheet_extra_connection"
    assert not any(
        item["rule"] == "cross_sheet_extra_connection" for item in extra["advisory_findings"]
    )
    assert extra["summary"]["blocking_count"] == len(extra["blocking_findings"])
    assert all(sheet["clean"] is False for sheet in extra["sheets"][1:])
    # The same spanning connection stays visible locally on both child sheets,
    # while the top-level normalized list lists it once.
    for sheet in extra["sheets"][1:]:
        sheet_extra = [
            item
            for item in sheet["blocking_findings"]
            if item["rule"] == "cross_sheet_extra_connection"
        ]
        assert len(sheet_extra) == 1
        assert sheet_extra[0]["severity"] == "blocking"
        assert sheet["summary"]["blocking_count"] == len(sheet["blocking_findings"])

    # Break the actual parent link while the logical baseline still says the
    # two child pins share one net.
    root = Path(fx["root"])
    sch = safe_schematic(str(root))
    for wire in list(sch.wire):
        wire.delete()
    save_schematic(str(root), sch)
    _remove_backup(str(root))

    def _clean_baseline(path):
        return {
            "components": ["R1", "R2", "R3", "R4"],
            "nets": [
                {
                    "name": "/Sheet1/IN",
                    "nodes": [
                        {"ref": "R1", "pin": "1"},
                        {"ref": "R3", "pin": "1"},
                    ],
                },
                {
                    "name": "/Sheet1/SIG",
                    "nodes": [
                        {"ref": "R1", "pin": "2"},
                        {"ref": "R2", "pin": "1"},
                    ],
                },
                {
                    "name": "/Sheet2/SIG",
                    "nodes": [
                        {"ref": "R3", "pin": "2"},
                        {"ref": "R4", "pin": "1"},
                    ],
                },
                {
                    "name": "GLB",
                    "nodes": [
                        {"ref": "R2", "pin": "2"},
                        {"ref": "R4", "pin": "2"},
                    ],
                },
            ],
        }

    monkeypatch.setattr(review_tools, "export_kicad_netlist", _clean_baseline)
    broken = _run(wiring(schematic_path=fx["root"]))
    logical = [
        issue
        for issue in broken["hierarchy"]["cross_sheet_unconnected"]
        if issue["kind"] == "logical_net_not_realized"
    ]
    assert len(logical) == 1
    assert logical[0]["net"] == "/Sheet1/IN"
    assert set(logical[0]["sheet_paths"]) == {
        broken["sheets"][1]["sheet_path"],
        broken["sheets"][2]["sheet_path"],
    }
    assert {pin["ref"] for pin in logical[0]["pins"]} == {"R1", "R3"}
    assert broken["clean"] is False
    logical_blockers = [
        item
        for item in broken["blocking_findings"]
        if item["rule"] == "cross_sheet_unconnected"
        and item.get("kind") == "logical_net_not_realized"
    ]
    assert len(logical_blockers) == 1
    assert logical_blockers[0]["severity"] == "blocking"
    assert logical_blockers[0]["category"] == "cross_sheet_unconnected"
    assert not any(
        item.get("kind") == "logical_net_not_realized" for item in broken["advisory_findings"]
    )
    assert broken["summary"]["blocking_count"] == len(broken["blocking_findings"])
    for sheet in broken["sheets"][1:]:
        assert any(
            item["rule"] == "cross_sheet_unconnected"
            and item.get("kind") == "logical_net_not_realized"
            and item["severity"] == "blocking"
            for item in sheet["blocking_findings"]
        )


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_hierarchy_true_cycle_stops_at_back_edge(tmp_path, monkeypatch):
    from kcaa.utils.schematic_hierarchy import enumerate_schematic_hierarchy

    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    root = _make_schematic(tmp_path, name="cycle_root.kicad_sch", placements=[])
    child = _make_schematic(tmp_path, name="cycle_child.kicad_sch", placements=[])
    s_root = _add_sheet_symbol(
        root, "Child", "cycle_child.kicad_sch", 100.33, 49.53, 39.37, 30.48, []
    )
    s_back = _add_sheet_symbol(
        child, "BackToRoot", "cycle_root.kicad_sch", 100.33, 49.53, 39.37, 30.48, []
    )

    hierarchy = enumerate_schematic_hierarchy(root)
    assert [e.sheet_file for e in hierarchy.sheets] == [
        "cycle_root.kicad_sch",
        "cycle_child.kicad_sch",
    ]
    root_sheet_path = hierarchy.sheets[0].sheet_path
    child_sheet_path = root_sheet_path + "/" + s_root["sheet_uuid"]
    assert hierarchy.sheets[1].sheet_path == child_sheet_path
    assert len(hierarchy.cycles) == 1
    cycle = hierarchy.cycles[0]
    # Back edge is child -> root: the cycle entry identifies the offending
    # child via parent_sheet_path/sheet_symbol_uuid and the repeated root.
    assert cycle["sheet_file"] == "cycle_root.kicad_sch"
    assert cycle["parent_sheet_path"] == child_sheet_path
    assert cycle["sheet_symbol_uuid"] == s_back["sheet_uuid"]
    assert cycle["sheet_path"] == child_sheet_path + "/" + s_back["sheet_uuid"]
    assert all(e.readable for e in hierarchy.sheets)
    assert not any("depth limit" in str(e.error or "") for e in hierarchy.sheets)

    placement = _run(_tools()["schematic_review_placement"](schematic_path=root))
    assert placement["success"] is True
    assert len(placement["sheets"]) == 2
    wiring = _run(_tools()["schematic_review_wiring"](schematic_path=root))
    assert wiring["success"] is True
    assert len(wiring["sheets"]) == 2

    ckpt_mock = _MockMCP()
    register_schematic_checkpoint_tools(ckpt_mock)
    saved = _run(
        ckpt_mock.tools["save_schematic_checkpoint"](
            schematic_path=root, storage_dir=str(tmp_path / "cycle_store")
        )
    )
    assert saved["success"] is True
    assert saved["file_count"] == 2
    assert all(Path(item["relative_path"]).name for item in saved["files"])
    assert any(
        Path(e.abs_path).name == "cycle_child.kicad_sch" and e.readable for e in hierarchy.sheets
    )


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_hierarchy_shared_power_symbols_are_global_links(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    pages = _make_power_hierarchy_fixture(tmp_path)
    result = _run(_tools()["schematic_review_wiring"](schematic_path=pages["root.kicad_sch"]))
    assert result["success"] is True
    assert len(result["sheets"]) == 3
    assert result["hierarchy"]["cross_sheet_unconnected"] == []
    assert result["hierarchy"]["cross_sheet_extra_connections"] == []
    assert result["cross_sheet_unconnected"] == []
    assert result["cross_sheet_extra_connections"] == []
    assert result["clean"] is True, result["sheets"]
    assert result["summary"]["cross_sheet_unconnected_count"] == 0
    assert result["summary"]["cross_sheet_extra_connection_count"] == 0
    for sheet in result["sheets"]:
        assert sheet["clean"] is True
        assert sheet["connectivity"]["unconnected_pins"] == []
        assert sheet["connectivity"]["unconnected_nets"] == []
        assert sheet["erc"]["available"] is True

    # Removing a power symbol from one child leaves that pin unconnected on
    # that sheet and must still produce a real cross-sheet/logical mismatch.
    c1 = pages["child1.kicad_sch"]
    sch = safe_schematic(c1)
    for sym in list(sch.symbol):
        if sym.property.Reference.value == "#PWR11":
            sym.delete()
    save_schematic(c1, sch)
    _remove_backup(c1)
    broken = _run(_tools()["schematic_review_wiring"](schematic_path=pages["root.kicad_sch"]))
    assert broken["success"] is True
    assert broken["clean"] is False


@_REQUIRES_KICAD_CLI
@pytest.mark.real_netlist_export
def test_hierarchy_mixed_global_label_and_power_symbol_net_namespace(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    pages = _make_mixed_global_power_fixture(tmp_path)
    result = _run(_tools()["schematic_review_wiring"](schematic_path=pages["root"]))
    assert result["success"] is True
    assert len(result["sheets"]) == 2
    assert result["hierarchy_cycles"] == []
    assert result["hierarchy"]["cross_sheet_unconnected"] == []
    assert result["hierarchy"]["cross_sheet_extra_connections"] == []
    assert result["cross_sheet_unconnected"] == []
    assert result["cross_sheet_extra_connections"] == []
    assert result["summary"]["cross_sheet_unconnected_count"] == 0
    assert result["summary"]["cross_sheet_extra_connection_count"] == 0
    assert result["clean"] is True, result["sheets"]
    for sheet in result["sheets"]:
        assert sheet["clean"] is True
        assert sheet["connectivity"]["unconnected_pins"] == []
        assert sheet["connectivity"]["unconnected_nets"] == []
        assert sheet["erc"]["available"] is True


def test_reused_child_sheet_instances_are_not_cycles(tmp_path, monkeypatch):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    shared = _make_clean(tmp_path, "shared.kicad_sch")
    assert Path(shared).is_file()
    root = _make_schematic(tmp_path, name="reused_root.kicad_sch", placements=[])
    s1 = _add_sheet_symbol(root, "S1", "shared.kicad_sch", 100.33, 49.53, 39.37, 30.48, [])
    s2 = _add_sheet_symbol(root, "S2", "shared.kicad_sch", 199.39, 49.53, 39.37, 30.48, [])
    assert s1["sheet_uuid"] != s2["sheet_uuid"]
    wiring = _run(_tools()["schematic_review_wiring"](schematic_path=root))
    assert wiring["success"] is True
    assert wiring["hierarchy_sheet_count"] == 3
    assert wiring["hierarchy_cycles"] == []
    assert len(wiring["sheets"]) == 3
    reused = wiring["sheets"][1:]
    assert {sheet["sheet_file"] for sheet in reused} == {"shared.kicad_sch"}
    assert len({sheet["sheet_path"] for sheet in reused}) == 2
    assert all(sheet["clean"] for sheet in wiring["sheets"])
    assert wiring["hierarchy"]["cross_sheet_unconnected"] == []
    assert wiring["hierarchy"]["cross_sheet_extra_connections"] == []
    placement = _run(_tools()["schematic_review_placement"](schematic_path=root))
    assert placement["success"] is True
    assert placement["hierarchy_sheet_count"] == 3
    assert len(placement["sheets"]) == 3


@pytest.mark.parametrize(
    "tool_name,fixture_fn,prefix",
    [
        ("schematic_review_placement", _make_bad_placement, "review_placement"),
        ("schematic_review_wiring", _make_bad_wiring, "review_wiring"),
    ],
)
def test_overlay_render_returns_image_and_writes_with_output_dir(
    tmp_path, monkeypatch, tool_name, fixture_fn, prefix
):
    if tool_name == "schematic_review_wiring":
        fake_erc, _calls = _fake_erc_ok()
        monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)
    path = fixture_fn(tmp_path)
    before = _snapshot(path)
    out_dir = tmp_path / "renders"
    raw = _run(
        _tools()[tool_name](schematic_path=path, include_image=True, output_dir=str(out_dir))
    )
    assert isinstance(raw, tuple)
    payload = json.loads(raw[0])
    assert payload["success"] is True
    assert payload["render"]["rendered"] is True
    expected = out_dir / f"{prefix}_{Path(path).stem}.png"
    assert payload["render"]["output_path"] == str(expected)
    assert payload["render"]["reason"] is None
    assert expected.is_file()
    assert expected.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert isinstance(raw[1], Image)
    assert raw[1].data[:8] == b"\x89PNG\r\n\x1a\n"
    assert _snapshot(path) == before
    assert not Path(path + ".bak").exists()


@pytest.mark.parametrize(
    "tool_name,fixture_fn,render_attr",
    [
        (
            "schematic_review_placement",
            _make_clean,
            "_render_placement_image",
        ),
        (
            "schematic_review_wiring",
            _make_clean,
            "_render_wiring_image",
        ),
    ],
)
def test_overlay_render_failure_keeps_structured_report(
    tmp_path, monkeypatch, tool_name, fixture_fn, render_attr
):
    fake_erc, _calls = _fake_erc_ok()
    monkeypatch.setattr(erc_tools, "run_erc_impl", fake_erc)

    def _boom(schematic_path, report):
        raise RuntimeError("overlay render unavailable")

    monkeypatch.setattr(review_tools, render_attr, _boom)
    path = fixture_fn(tmp_path)
    out_dir = tmp_path / "failed_renders"
    result = _run(
        _tools()[tool_name](schematic_path=path, include_image=True, output_dir=str(out_dir))
    )
    assert isinstance(result, dict)
    assert result["success"] is True
    assert result["clean"] is True
    assert result["render"]["rendered"] is False
    assert result["render"]["output_path"] is None
    assert "overlay render unavailable" in result["render"]["reason"]
    assert "metrics" in result and "summary" in result
    assert not out_dir.exists()
    assert not Path(path + ".bak").exists()


def test_review_tools_registration_and_read_only_policies():
    from kicad_plugin.tool_registry import TOOL_POLICIES, get_tool_policy

    assert set(_tools()) == {"schematic_review_placement", "schematic_review_wiring"}
    for name in ("schematic_review_placement", "schematic_review_wiring"):
        policy = get_tool_policy(name)
        assert policy.kind == "query"
        assert policy.kind == TOOL_POLICIES[name].kind
    assert not any(
        "review" in name and policy.kind != "query" for name, policy in TOOL_POLICIES.items()
    )
