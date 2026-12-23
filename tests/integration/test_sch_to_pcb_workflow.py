"""Deterministic hierarchical schematic-to-PCB reference workflow.

Runs the full reference circuit through the real tool implementations:
empty project -> hierarchical sheets and labels -> placement/wiring plans ->
ERC/reviews/checkpoint -> PCB sync -> PCB placement -> routing -> DRC/reviews.

A second test is a negative control: applying only the dry-run sync leaves the
board empty and must fail the same clean-workflow invariant.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
import uuid

import pytest
import sexpdata

from kcaa.router.world_model import load_pcb
from kcaa.tools.drc_tools import register_drc_tools
from kcaa.tools.erc_tools import register_erc_tools
from kcaa.tools.pcb_edit_tools import register_pcb_edit_tools
from kcaa.tools.pcb_placement_helpers import _get_fp_pads_world, _sym
from kcaa.tools.pcb_placement_tools import register_pcb_placement_tools
from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools
from kcaa.tools.pcb_workflow_tools import register_pcb_workflow_tools
from kcaa.tools.project_tools import register_project_tools
from kcaa.tools.review_tools import register_review_tools
from kcaa.tools.schematic_checkpoint_tools import register_schematic_checkpoint_tools
from kcaa.tools.schematic_group_tools import register_schematic_group_tools
from kcaa.tools.schematic_placement_plan_tools import (
    _collect_units,
    register_schematic_placement_plan_tools,
)
from kcaa.tools.schematic_review_tools import register_schematic_review_tools
from kcaa.tools.schematic_wiring_plan_tools import register_schematic_wiring_plan_tools
from kcaa.tools.sheet_tools import register_sheet_tools
from kcaa.tools.symbol_edit_tools import (
    _add_lib_symbol,
    _build_lib_symbol_raw,
    _build_placed_symbol,
    register_symbol_edit_tools,
)
from kcaa.tools.sync_tools import register_sync_tools
from kcaa.utils import path_validator as path_validator_mod
from kcaa.utils import secure_subprocess as secure_subprocess_mod
from kcaa.utils.kicad_cli import find_kicad_cli
from kcaa.utils.netlist_parser import clear_netlist_cache, extract_hierarchy_netlist
from kcaa.utils.schematic_hierarchy import extract_sheet_symbols, parse_raw_tree
from kcaa.utils.schematic_sexp_utils import save_schematic
from kcaa.utils.skip_compat import safe_schematic


def _kicad_cli_10_available() -> bool:
    """Return True only when a working headless kicad-cli 10 is installed."""

    cli = find_kicad_cli()
    if not cli:
        return False
    try:
        proc = subprocess.run(
            [cli, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    version = re.search(r"\b(\d+)\.", proc.stdout + " " + proc.stderr)
    return bool(version and version.group(1) == "10")


pytestmark = pytest.mark.skipif(
    not _kicad_cli_10_available(),
    reason="requires headless kicad-cli 10",
)


# Fixed, deterministic circuit and routing parameters.  _SHEET_PIN_Y keeps the
# sheet symbol block at the page bottom until the review bbox convention is
# aligned (gap #510).
_SHEET_PIN_Y = 114.3
_BOARD_W = 80.0
_BOARD_H = 60.0
_TRACK_WIDTH = 0.25
_CLEARANCE = 0.2
_PLACEMENT_WEIGHTS = {"hpwl": 1.0, "density": 1.5}
_COMPONENT_GROUPS: dict[str, list[tuple[str, str]]] = {
    "root": [
        ("J1", "power_in"),
        ("U1", "regulator"),
        ("C1", "decoupling"),
        ("C2", "decoupling"),
        ("R3", "divider"),
        ("R4", "divider"),
        ("R5", "pullup"),
    ],
    "mcu": [
        ("U2", "mcu_core"),
        ("C3", "mcu_decoupling"),
        ("R1", "mcu_pullup"),
        ("R2", "led_drive"),
        ("D1", "led_drive"),
    ],
    "status": [("R6", "status"), ("D2", "status")],
}
_INITIAL_FOOTPRINT_POSITIONS: list[tuple[str, float, float]] = [
    ("J1", 12.0, 30.0),
    ("U1", 30.0, 20.0),
    ("U2", 56.0, 36.0),
    ("C1", 12.0, 12.0),
    ("C2", 22.0, 12.0),
    ("C3", 40.0, 12.0),
    ("D1", 68.0, 12.0),
    ("D2", 68.0, 48.0),
    ("R1", 30.0, 45.0),
    ("R2", 60.0, 15.0),
    ("R3", 12.0, 50.0),
    ("R4", 25.0, 50.0),
    ("R5", 55.0, 52.0),
    ("R6", 70.0, 36.0),
]


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _tools() -> dict[str, Any]:
    mcp = _MockMCP()
    register_project_tools(mcp)
    register_sheet_tools(mcp)
    register_symbol_edit_tools(mcp)
    register_schematic_group_tools(mcp)
    register_schematic_placement_plan_tools(mcp)
    register_schematic_wiring_plan_tools(mcp)
    register_schematic_review_tools(mcp)
    register_schematic_checkpoint_tools(mcp)
    register_erc_tools(mcp)
    register_sync_tools(mcp)
    register_pcb_edit_tools(mcp)
    register_pcb_placement_tools(mcp)
    register_pcb_routing_tools(mcp)
    register_pcb_workflow_tools(mcp)
    register_drc_tools(mcp)
    register_review_tools(mcp)
    return mcp.tools


def _run(coro: Any) -> dict[str, Any]:
    result = asyncio.run(coro)
    assert isinstance(result, dict)
    return result


def _schematic_ok(result: dict[str, Any], action: str) -> dict[str, Any]:
    assert result.get("success") is True, f"{action} failed: {result}"
    return result


def _assign_group(tools: dict[str, Any], page: Path, ref: str, group: str) -> None:
    result = _run(
        tools["assign_symbols_to_group"](
            schematic_path=str(page),
            references=[ref],
            group_name=group,
        )
    )
    assert result.get("assigned") == [ref], result
    assert result.get("not_found") == [], result


def _set_prop(raw: list, name: str, value: str) -> None:
    for child in raw:
        if (
            isinstance(child, list)
            and child
            and str(child[0]) == "property"
            and str(child[1]) == name
        ):
            child[2] = value
            return
    raise KeyError(name)


def _build_symbol(
    name: str,
    pins: list[dict[str, str]],
    ref_prefix: str,
    footprint: str,
    *,
    body_w: float,
    body_h: float,
) -> list:
    raw, _warnings = _build_lib_symbol_raw(
        name,
        pins,
        reference_prefix=ref_prefix,
        value=name,
        body_width=body_w,
        body_height=body_h,
    )
    _set_prop(raw, "Footprint", footprint)
    return raw


def _pwr_symbol(name: str, *, up: bool) -> list:
    line_end = 2.54 if up else -2.54
    value_y = 3.81 if up else -3.81
    return sexpdata.loads(
        f"""(symbol "{name}"
  (power)
  (pin_numbers (hide yes))
  (pin_names (offset 0) (hide yes))
  (exclude_from_sim no)
  (in_bom yes)
  (on_board yes)
  (in_pos_files yes)
  (duplicate_pin_numbers_are_jumpers no)
  (property "Reference" "#PWR" (at 0 0 0) (show_name no) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27))))
  (property "Value" "{name}" (at 0 {value_y} 0) (show_name no) (do_not_autoplace no)
    (effects (font (size 1.27 1.27))))
  (property "Footprint" "" (at 0 0 0) (show_name no) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27))))
  (property "Datasheet" "" (at 0 0 0) (show_name no) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27))))
  (symbol "{name}_0_1"
    (polyline (pts (xy 0 0) (xy 0 {line_end}))
      (stroke (width 0) (type default)) (fill (type none))))
  (symbol "{name}_1_1"
    (pin power_in line (at 0 0 90) (length 0)
      (name "{name}" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
  (embedded_fonts no))"""
    )


def _footprint_mod(
    name: str,
    pads: list[tuple[str, float, float, float, float]],
    courtyard: tuple[float, float, float, float],
) -> str:
    lines = [
        f'(footprint "{name}"',
        '\t(layer "F.Cu")',
        "\t(attr smd)",
        f'\t(fp_text reference "REF**" (at 0 {-(courtyard[3] + 0.5):.2f}) (layer "F.Fab") hide)',
        f'\t(fp_text value "{name}" (at 0 {courtyard[3] + 0.5:.2f}) (layer "F.Fab") hide)',
        f"\t(fp_rect (start {courtyard[0]} {courtyard[1]}) "
        f"(end {courtyard[2]} {courtyard[3]}) (stroke (width 0.05) (type solid)) "
        '(fill none) (layer "F.CrtYd"))',
    ]
    for number, x, y, width, height in pads:
        lines.append(
            f'\t(pad "{number}" smd rect (at {x} {y}) '
            f'(size {width} {height}) (layers "F.Cu" "F.Paste" "F.Mask"))'
        )
    lines.append(")")
    return "\n".join(lines) + "\n"


def _symbol_defs() -> dict[str, list]:
    return {
        "Res": _build_symbol(
            "Res",
            [
                {"number": "1", "name": "~", "type": "passive", "direction": "left"},
                {"number": "2", "name": "~", "type": "passive", "direction": "right"},
            ],
            "R",
            "TestLib:R_0402",
            body_w=5.08,
            body_h=2.54,
        ),
        "Cap": _build_symbol(
            "Cap",
            [
                {"number": "1", "name": "~", "type": "passive", "direction": "left"},
                {"number": "2", "name": "~", "type": "passive", "direction": "right"},
            ],
            "C",
            "TestLib:C_0402",
            body_w=5.08,
            body_h=2.54,
        ),
        "Led": _build_symbol(
            "Led",
            [
                {"number": "1", "name": "A", "type": "passive", "direction": "left"},
                {"number": "2", "name": "K", "type": "passive", "direction": "right"},
            ],
            "D",
            "TestLib:LED_2",
            body_w=5.08,
            body_h=2.54,
        ),
        "Reg": _build_symbol(
            "Reg",
            [
                {"number": "1", "name": "IN", "type": "passive", "direction": "left"},
                {"number": "2", "name": "GND", "type": "passive", "direction": "down"},
                {"number": "3", "name": "OUT", "type": "passive", "direction": "right"},
            ],
            "U",
            "TestLib:SOT23_3",
            body_w=7.62,
            body_h=7.62,
        ),
        "Mcu": _build_symbol(
            "Mcu",
            [
                {"number": "1", "name": "VDD", "type": "passive", "direction": "left"},
                {"number": "2", "name": "GND", "type": "passive", "direction": "down"},
                {"number": "3", "name": "SIG", "type": "passive", "direction": "left"},
                {"number": "4", "name": "EN", "type": "passive", "direction": "right"},
                {"number": "5", "name": "LED", "type": "passive", "direction": "right"},
            ],
            "U",
            "TestLib:MCU_5",
            body_w=7.62,
            body_h=10.16,
        ),
        "Conn": _build_symbol(
            "Conn",
            [
                {
                    "number": "1",
                    "name": "P5V",
                    "type": "power_out",
                    "direction": "left",
                },
                {
                    "number": "2",
                    "name": "GND",
                    "type": "power_out",
                    "direction": "right",
                },
            ],
            "J",
            "TestLib:Conn_2",
            body_w=5.08,
            body_h=2.54,
        ),
        "+5V": _pwr_symbol("+5V", up=True),
        "GND": _pwr_symbol("GND", up=False),
    }


def _write_libraries(project: Path, symbols: dict[str, list]) -> None:
    lib_lines = [
        "(kicad_symbol_lib",
        "\t(version 20251024)",
        '\t(generator "kicad_symbol_editor")',
        '\t(generator_version "10.0")',
    ]
    for raw in symbols.values():
        lib_lines.append("\t" + sexpdata.dumps(raw))
    lib_lines.append(")")
    (project / "RefLib.kicad_sym").write_text("\n".join(lib_lines) + "\n", encoding="utf-8")
    (project / "sym-lib-table").write_text(
        '(sym_lib_table\n\t(version 7)\n\t(lib (name "RefLib") (type "KiCad") '
        '(uri "${KIPRJMOD}/RefLib.kicad_sym") (options "") (descr ""))\n)\n',
        encoding="utf-8",
    )
    pretty = project / "TestLib.pretty"
    pretty.mkdir(exist_ok=True)
    footprints = {
        "R_0402": _footprint_mod(
            "R_0402",
            [("1", -1.27, 0.0, 0.8, 0.8), ("2", 1.27, 0.0, 0.8, 0.8)],
            (-2.0, -1.0, 2.0, 1.0),
        ),
        "C_0402": _footprint_mod(
            "C_0402",
            [("1", -1.27, 0.0, 0.8, 0.8), ("2", 1.27, 0.0, 0.8, 0.8)],
            (-2.0, -1.0, 2.0, 1.0),
        ),
        "LED_2": _footprint_mod(
            "LED_2",
            [("1", -1.27, 0.0, 0.8, 0.8), ("2", 1.27, 0.0, 0.8, 0.8)],
            (-2.0, -1.0, 2.0, 1.0),
        ),
        "SOT23_3": _footprint_mod(
            "SOT23_3",
            [
                ("1", -1.5, -1.27, 0.8, 0.8),
                ("2", -1.5, 1.27, 0.8, 0.8),
                ("3", 1.5, 0.0, 0.8, 0.8),
            ],
            (-2.3, -1.9, 2.3, 1.9),
        ),
        "MCU_5": _footprint_mod(
            "MCU_5",
            [
                ("1", -2.5, -1.27, 0.8, 0.8),
                ("2", -2.5, 0.0, 0.8, 0.8),
                ("3", -2.5, 1.27, 0.8, 0.8),
                ("4", 2.5, -0.6, 0.8, 0.8),
                ("5", 2.5, 0.6, 0.8, 0.8),
            ],
            (-3.3, -1.9, 3.3, 1.9),
        ),
        "Conn_2": _footprint_mod(
            "Conn_2",
            [("1", -1.27, 0.0, 0.9, 0.9), ("2", 1.27, 0.0, 0.9, 0.9)],
            (-2.2, -1.2, 2.2, 1.2),
        ),
    }
    for name, content in footprints.items():
        (pretty / f"{name}.kicad_mod").write_text(content, encoding="utf-8")
    (project / "fp-lib-table").write_text(
        '(fp_lib_table\n\t(version 7)\n\t(lib (name "TestLib") (type "KiCad") '
        '(uri "${KIPRJMOD}/TestLib.pretty") (options "") (descr ""))\n)\n',
        encoding="utf-8",
    )


def _add_label(
    tools: dict[str, Any],
    path: Path,
    text: str,
    x: float,
    y: float,
    angle: int,
    label_type: str = "local",
) -> None:
    result = _schematic_ok(
        _run(
            tools["add_label_to_schematic"](
                schematic_path=str(path),
                text=text,
                x=x,
                y=y,
                angle=angle,
                label_type=label_type,
                shape="input",
            )
        ),
        f"add_label_to_schematic({text})",
    )
    assert result.get("label", {}).get("text") == text


def _add_wire_node(sch: Any, x1: float, y1: float, x2: float, y2: float) -> None:
    sch.new_from_list(
        [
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
    )


def _place_symbols(
    tools: dict[str, Any],
    symbols: dict[str, list],
    project: Path,
    root_uuid: str,
    page: Path,
    specs: list[tuple[str, str, float, float, str]],
) -> None:
    del tools
    sch = safe_schematic(str(page))
    for ref, sym, x, y, value in specs:
        raw = symbols[sym]
        _add_lib_symbol(sch.lib_symbols, raw, "RefLib")
        sch.new_from_list(
            _build_placed_symbol(
                f"RefLib:{sym}",
                x,
                y,
                0,
                1,
                ref,
                value,
                root_uuid,
                project.stem,
                raw,
            )
        )
    save_schematic(str(page), sch)
    Path(str(page) + ".bak").unlink(missing_ok=True)


def _page_pins(
    page: Path,
) -> tuple[dict[str, dict[str, tuple[float, float, int]]], dict[str, tuple[float, float, int]]]:
    sch = safe_schematic(str(page))
    pins: dict[str, dict[str, tuple[float, float, int]]] = {}
    anchors: dict[str, tuple[float, float, int]] = {}
    for unit in _collect_units(sch):
        pins[unit.ref] = {
            str(pin["number"]): (
                float(pin["x"]),
                float(pin["y"]),
                int(round(float(pin["angle"]))) % 360,
            )
            for pin in unit.current_pins
        }
        anchors[unit.ref] = (unit.x, unit.y, unit.rot_int)
    return pins, anchors


def _add_power_symbols_and_stubs(
    symbols: dict[str, list],
    project: Path,
    root_uuid: str,
    page: Path,
    defs: list[tuple[str, str, str, str]],
    pins: dict[str, dict[str, tuple[float, float, int]]],
    anchors: dict[str, tuple[float, float, int]],
) -> None:
    sch = safe_schematic(str(page))
    for ref, sym, comp, pin in defs:
        px, py, _angle = pins[comp][pin]
        ax, ay, _rot = anchors[comp]
        dx, dy = px - ax, py - ay
        if abs(dx) >= abs(dy):
            nx, ny = (5.08 if dx > 0 else -5.08), 0.0
        else:
            nx, ny = 0.0, (5.08 if dy > 0 else -5.08)
        sx, sy = px + nx, py + ny
        raw = symbols[sym]
        _add_lib_symbol(sch.lib_symbols, raw, "RefLib")
        sch.new_from_list(
            _build_placed_symbol(
                f"RefLib:{sym}",
                sx,
                sy,
                0,
                1,
                ref,
                sym,
                root_uuid,
                project.stem,
                raw,
            )
        )
        _add_wire_node(sch, px, py, sx, sy)
    save_schematic(str(page), sch)
    Path(str(page) + ".bak").unlink(missing_ok=True)


def _build_schematic_project(tools: dict[str, Any], base: Path) -> tuple[dict[str, Any], Path]:
    project = base
    (project / "refdesign").mkdir(parents=True, exist_ok=True)
    created = _schematic_ok(
        tools["create_project"](
            project_dir=str(project),
            name="refdesign",
            board_layers=2,
            create_lib_tables=True,
        ),
        "create_project",
    )
    root = Path(created["files"]["schematic"])
    project_file = Path(created["files"]["project"])
    root_uuid = re.search(r'\(uuid "([^"]+)"\)', root.read_text(encoding="utf-8"))
    assert root_uuid is not None
    root_uuid_text = root_uuid.group(1)
    pro_data = json.loads(project_file.read_text(encoding="utf-8"))
    # create_project currently leaves schematic.top_level_sheets unset (gap
    # #507); the deterministic fixture supplies the same metadata KiCad writes
    # for the root sheet so the real sheet tools work from an empty project.
    pro_data["schematic"] = {"top_level_sheets": [{"filename": root.name, "uuid": root_uuid_text}]}
    project_file.write_text(json.dumps(pro_data, indent=2) + "\n", encoding="utf-8")

    symbols = _symbol_defs()
    _write_libraries(project, symbols)

    sheet1 = _schematic_ok(
        _run(
            tools["add_sheet_symbol"](
                schematic_path=str(root),
                sheet_name="MCU",
                sheet_file="mcu.kicad_sch",
                x=157.48,
                y=31.75,
                width=50.8,
                height=50.8,
                pins=[{"name": "3V3", "edge": "left", "distance_mm": 12.7}],
                create_child=True,
            )
        ),
        "add_sheet_symbol MCU",
    )
    sheet2 = _schematic_ok(
        _run(
            tools["add_sheet_symbol"](
                schematic_path=str(root),
                sheet_name="Status",
                sheet_file="status.kicad_sch",
                x=157.48,
                y=95.25,
                width=50.8,
                height=50.8,
                pins=[{"name": "3V3", "edge": "left", "distance_mm": 12.7}],
                create_child=True,
            )
        ),
        "add_sheet_symbol Status",
    )
    child = project / "mcu.kicad_sch"
    child2 = project / "status.kicad_sch"
    assert child.exists() and child2.exists()

    _place_symbols(
        tools,
        symbols,
        project,
        root_uuid_text,
        root,
        [
            ("J1", "Conn", 50.8, 50.8, "PWR_5V"),
            ("U1", "Reg", 76.2, 50.8, "LDO_3V3"),
            ("C1", "Cap", 50.8, 76.2, "10uF"),
            ("C2", "Cap", 76.2, 76.2, "10uF"),
            ("R3", "Res", 101.6, 50.8, "10k"),
            ("R4", "Res", 101.6, 76.2, "10k"),
            ("R5", "Res", 127.0, 50.8, "10k"),
        ],
    )
    _place_symbols(
        tools,
        symbols,
        project,
        root_uuid_text,
        child,
        [
            ("U2", "Mcu", 50.8, 50.8, "MCU"),
            ("C3", "Cap", 76.2, 50.8, "100nF"),
            ("R1", "Res", 101.6, 50.8, "10k"),
            ("R2", "Res", 101.6, 76.2, "330"),
            ("D1", "Led", 127.0, 76.2, "LED"),
        ],
    )
    _place_symbols(
        tools,
        symbols,
        project,
        root_uuid_text,
        child2,
        [
            ("R6", "Res", 50.8, 50.8, "330"),
            ("D2", "Led", 76.2, 50.8, "LED"),
        ],
    )
    pages = {"root": root, "mcu": child, "status": child2}
    for page_key, groups in _COMPONENT_GROUPS.items():
        for ref, group in groups:
            _assign_group(tools, pages[page_key], ref, group)

    placement_plan = _schematic_ok(
        _run(tools["schematic_plan_placement"](schematic_path=str(root))),
        "schematic_plan_placement",
    )
    assert len(placement_plan.get("pages", [])) == 3
    overrides: dict[str, dict[str, float]] = {
        "J1": {"x_mm": 30.0, "y_mm": 25.0, "rotation_deg": 270},
        "U1": {"x_mm": 70.0, "y_mm": 27.0, "rotation_deg": 0},
        "C1": {"x_mm": 120.0, "y_mm": 24.0, "rotation_deg": 270},
        "C2": {"x_mm": 160.0, "y_mm": 24.0, "rotation_deg": 270},
        "R3": {"x_mm": 35.0, "y_mm": 47.0, "rotation_deg": 270},
        "R4": {"x_mm": 80.0, "y_mm": 47.0, "rotation_deg": 270},
        "R5": {"x_mm": 110.0, "y_mm": 47.0, "rotation_deg": 270},
        "U2": {"x_mm": 50.0, "y_mm": 45.0, "rotation_deg": 0},
        "C3": {"x_mm": 90.0, "y_mm": 35.0, "rotation_deg": 270},
        "R1": {"x_mm": 120.0, "y_mm": 35.0, "rotation_deg": 270},
        "R2": {"x_mm": 95.0, "y_mm": 70.0, "rotation_deg": 0},
        "D1": {"x_mm": 130.0, "y_mm": 70.0, "rotation_deg": 270},
        "R6": {"x_mm": 50.0, "y_mm": 40.0, "rotation_deg": 270},
        "D2": {"x_mm": 85.0, "y_mm": 40.0, "rotation_deg": 270},
        f"SHEET:{sheet1['sheet_uuid']}": {"x_mm": 50.8, "y_mm": _SHEET_PIN_Y},
        f"SHEET:{sheet2['sheet_uuid']}": {"x_mm": 127.0, "y_mm": _SHEET_PIN_Y},
    }
    _schematic_ok(
        _run(
            tools["schematic_apply_placement_plan"](
                # Two child sheets also avoid the single-sheet lookup failure
                # tracked in #508.
                plan_id=placement_plan["plan_id"],
                overrides=overrides,
            )
        ),
        "schematic_apply_placement_plan",
    )

    root_pins, root_anchors = _page_pins(root)
    child_pins, child_anchors = _page_pins(child)
    child2_pins, child2_anchors = _page_pins(child2)
    power_defs = {
        root: [
            ("#PWR01", "+5V", "J1", "1"),
            ("#PWR02", "GND", "J1", "2"),
            ("#PWR03", "+5V", "U1", "1"),
            ("#PWR04", "GND", "U1", "2"),
            ("#PWR05", "+5V", "C1", "1"),
            ("#PWR06", "GND", "C1", "2"),
            ("#PWR07", "GND", "C2", "2"),
            ("#PWR08", "GND", "R4", "2"),
        ],
        child: [
            ("#PWR21", "GND", "U2", "2"),
            ("#PWR22", "GND", "C3", "2"),
            ("#PWR23", "GND", "D1", "2"),
        ],
        child2: [("#PWR24", "GND", "D2", "2")],
    }
    for page, defs in power_defs.items():
        pins = {root: root_pins, child: child_pins, child2: child2_pins}[page]
        anchors = {root: root_anchors, child: child_anchors, child2: child2_anchors}[page]
        _add_power_symbols_and_stubs(symbols, project, root_uuid_text, page, defs, pins, anchors)
        for ref, _sym_name, _comp, _pin in defs:
            _assign_group(tools, page, ref, f"rail_{ref[1:]}")

    for ref, pin, text in [
        ("U1", "3", "3V3"),
        ("C2", "1", "3V3"),
        ("R3", "1", "3V3"),
        ("R5", "1", "3V3"),
        ("R3", "2", "SIG"),
        ("R4", "1", "SIG"),
        ("R5", "2", "EN"),
    ]:
        x, y, angle = root_pins[ref][pin]
        _add_label(
            tools,
            root,
            text,
            x,
            y,
            angle,
            "global" if text == "EN" else "local",
        )
    sheets_now = extract_sheet_symbols(parse_raw_tree(str(root)))
    sheet_pins = {
        sheet["sheet_name"]: {
            pin["name"]: (float(pin["x"]), float(pin["y"])) for pin in sheet["pins"]
        }
        for sheet in sheets_now
    }
    for sheet_name in ("MCU", "Status"):
        x, y = sheet_pins[sheet_name]["3V3"]
        _add_label(tools, root, "3V3", x, y, 180, "local")
    for ref, pin, text, label_type in [
        ("U2", "1", "3V3", "hierarchical"),
        ("C3", "1", "3V3", "local"),
        ("R1", "1", "3V3", "local"),
        ("U2", "3", "SIG", "local"),
        ("R1", "2", "SIG", "local"),
        ("U2", "4", "EN", "global"),
        ("U2", "5", "LED", "local"),
        ("R2", "1", "LED", "local"),
        ("R2", "2", "LED_A", "local"),
        ("D1", "1", "LED_A", "local"),
    ]:
        x, y, angle = child_pins[ref][pin]
        _add_label(tools, child, text, x, y, angle, label_type)
    for ref, pin, text, label_type in [
        ("R6", "1", "3V3", "hierarchical"),
        ("R6", "2", "LED2", "local"),
        ("D2", "1", "LED2", "local"),
    ]:
        x, y, angle = child2_pins[ref][pin]
        _add_label(tools, child2, text, x, y, angle, label_type)

    placement_review = _schematic_ok(
        _run(tools["schematic_review_placement"](schematic_path=str(root))),
        "schematic_review_placement",
    )
    assert placement_review.get("clean") is True, placement_review
    assert all(sheet.get("clean") is True for sheet in placement_review.get("sheets", []))

    wiring_plan = _schematic_ok(
        _run(
            tools["schematic_plan_wiring"](
                schematic_path=str(root),
                use_power_symbols=False,
                cross_group="wire",
            )
        ),
        "schematic_plan_wiring",
    )
    wiring_metrics = wiring_plan.get("metrics", {})
    assert wiring_metrics.get("conflict_count") == 0
    assert wiring_metrics.get("unresolved_count") == 0
    assert wiring_metrics.get("segment_count", 0) > 0
    wiring_applied = _schematic_ok(
        _run(
            tools["schematic_apply_wiring_plan"](
                plan_id=wiring_plan["plan_id"],
                schematic_path=str(root),
            )
        ),
        "schematic_apply_wiring_plan",
    )
    applied_wiring = wiring_applied.get("applied", {})
    assert applied_wiring.get("segments", 0) > 0
    assert applied_wiring.get("junctions", 0) >= 0

    erc = _schematic_ok(_run(tools["run_erc"](schematic_path=str(root))), "run_erc")
    assert erc.get("error_count") == 0, erc
    assert erc.get("warning_count") == 0, erc
    wiring_review = _schematic_ok(
        _run(tools["schematic_review_wiring"](schematic_path=str(root))),
        "schematic_review_wiring",
    )
    assert wiring_review.get("clean") is True, wiring_review
    assert all(sheet.get("clean") is True for sheet in wiring_review.get("sheets", []))
    assert wiring_review.get("hierarchy", {}).get("cross_sheet_unconnected") == []
    assert wiring_review.get("hierarchy", {}).get("cross_sheet_extra_connections") == []

    checkpoint_dir = base / "checkpoints"
    checkpoint = _schematic_ok(
        _run(
            tools["save_schematic_checkpoint"](
                schematic_path=str(root),
                label="wired",
                note="reference schematic clean before PCB sync",
                iteration=1,
                storage_dir=str(checkpoint_dir),
            )
        ),
        "save_schematic_checkpoint",
    )
    checkpoints = _schematic_ok(
        _run(
            tools["list_schematic_checkpoints"](
                schematic_path=str(root),
                storage_dir=str(checkpoint_dir),
            )
        ),
        "list_schematic_checkpoints",
    )
    assert checkpoint.get("file_count") == 3
    assert len(checkpoints.get("checkpoints", [])) >= 1

    nets = extract_hierarchy_netlist(str(root)).get("nets", {})
    expected_net_pins = {
        "/3V3": {
            ("C2", "1"),
            ("C3", "1"),
            ("R1", "1"),
            ("R3", "1"),
            ("R5", "1"),
            ("R6", "1"),
            ("U1", "3"),
            ("U2", "1"),
        },
        "/SIG": {("R3", "2"), ("R4", "1")},
        "/MCU/SIG": {("R1", "2"), ("U2", "3")},
        "EN": {("R5", "2"), ("U2", "4")},
        "GND": {
            ("C1", "2"),
            ("C2", "2"),
            ("C3", "2"),
            ("D1", "2"),
            ("D2", "2"),
            ("J1", "2"),
            ("R4", "2"),
            ("U1", "2"),
            ("U2", "2"),
        },
    }
    actual_net_pins = {
        name: {(entry["component"], entry["pin"]) for entry in entries}
        for name, entries in nets.items()
    }
    for name, expected in expected_net_pins.items():
        assert actual_net_pins.get(name) == expected, (name, actual_net_pins.get(name))
    local_sig = actual_net_pins.get("/SIG", set())
    mcu_sig = actual_net_pins.get("/MCU/SIG", set())
    assert local_sig and mcu_sig and local_sig != mcu_sig

    summary = {
        "placement_review_clean": True,
        "wiring_review_clean": True,
        "wiring_conflict_count": 0,
        "wiring_unresolved_count": 0,
        "wiring_applied_segments": applied_wiring.get("segments", 0),
        "wiring_applied_junctions": applied_wiring.get("junctions", 0),
        "erc_error_count": erc.get("error_count", 0),
        "erc_warning_count": erc.get("warning_count", 0),
        "checkpoint_file_count": checkpoint.get("file_count"),
        "checkpoint_listed": len(checkpoints.get("checkpoints", [])),
        "expected_nets_ok": True,
        "hierarchy_local_nets_distinct": True,
    }
    return summary, root.parent


def _board_footprints_and_pads(
    pcb_path: Path,
) -> tuple[int, dict[tuple[str, str], str], dict[str, Any]]:
    data = load_pcb(str(pcb_path))
    footprints: dict[str, Any] = {}
    pad_nets: dict[tuple[str, str], str] = {}
    for node in data:
        if not (isinstance(node, list) and node and _sym(node[0]) == "footprint"):
            continue
        ref = ""
        for child in node:
            if (
                isinstance(child, list)
                and len(child) >= 3
                and _sym(child[0]) == "property"
                and _sym(child[1]) == "Reference"
            ):
                ref = _sym(child[2])
                break
        footprints[ref] = node
        pad_nodes = [
            child
            for child in node
            if isinstance(child, list) and len(child) >= 4 and _sym(child[0]) == "pad"
        ]
        for pad_node, pad_world in zip(pad_nodes, _get_fp_pads_world(node)):
            number = _sym(pad_node[1]) if len(pad_node) > 1 else ""
            net = str(pad_world.get("net") or "")
            if net:
                pad_nets[(ref, number)] = net
    return len(footprints), pad_nets, footprints


def _mst_links(pcb_path: Path) -> list[tuple[float, str, dict[str, Any], dict[str, Any]]]:
    _count, _pad_nets, _footprints = _board_footprints_and_pads(pcb_path)
    data = load_pcb(str(pcb_path))
    pads: list[dict[str, Any]] = []
    for node in data:
        if not (isinstance(node, list) and node and _sym(node[0]) == "footprint"):
            continue
        ref = ""
        for child in node:
            if (
                isinstance(child, list)
                and len(child) >= 3
                and _sym(child[0]) == "property"
                and _sym(child[1]) == "Reference"
            ):
                ref = _sym(child[2])
                break
        pad_nodes = [
            child
            for child in node
            if isinstance(child, list) and len(child) >= 4 and _sym(child[0]) == "pad"
        ]
        for pad_node, pad_world in zip(pad_nodes, _get_fp_pads_world(node)):
            number = _sym(pad_node[1]) if len(pad_node) > 1 else ""
            net = str(pad_world.get("net") or "")
            if net:
                pads.append(
                    {
                        "ref": ref,
                        "pad": number,
                        "net": net,
                        "x": float(pad_world["x"]),
                        "y": float(pad_world["y"]),
                    }
                )
    by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pad in pads:
        by_net[pad["net"]].append(pad)
    links: list[tuple[float, str, dict[str, Any], dict[str, Any]]] = []
    for net, net_pads in sorted(by_net.items()):
        if len(net_pads) < 2:
            continue
        used = [0]
        remaining = list(range(1, len(net_pads)))
        while remaining:
            best: tuple[float, int, int] | None = None
            for i in used:
                for j in remaining:
                    dist = abs(net_pads[i]["x"] - net_pads[j]["x"]) + abs(
                        net_pads[i]["y"] - net_pads[j]["y"]
                    )
                    if best is None or dist < best[0]:
                        best = (dist, i, j)
            assert best is not None
            dist, i, j = best
            links.append((dist, net, net_pads[i], net_pads[j]))
            used.append(j)
            remaining.remove(j)
    links.sort(key=lambda item: (0 if item[1] == "EN" else 1, -item[0]))
    return links


def _pad_to_pad(
    tools: dict[str, Any],
    pcb_path: Path,
    net: str,
    a: dict[str, Any],
    b: dict[str, Any],
) -> tuple[bool, str]:
    """Route one MST link; both endpoints are same-net pads by construction."""
    for algorithm in ("pns", "astar"):
        result = asyncio.run(
            tools["pcb_route_pad_to_pad"](
                pcb_path=str(pcb_path),
                ref_a=str(a["ref"]),
                pad_a=str(a["pad"]),
                ref_b=str(b["ref"]),
                pad_b=str(b["pad"]),
                net=net,
                ctx=None,
                algorithm=algorithm,
                dry_run=False,
                # MST links connect pads of the same net, so same-net contact
                # is the intended repair path rather than an accidental merge.
                allow_same_net_contact=True,
            )
        )
        parsed = json.loads(result) if isinstance(result, str) else result
        if "error" not in parsed:
            return True, algorithm
    return False, "failed"


def _prepare_pcb_for_routing(
    tools: dict[str, Any],
    project_dir: Path,
    *,
    apply_sync: bool = True,
) -> tuple[dict[str, Any], Path, Path]:
    """Run sync/placement through a clean placement review, never fabricating flags."""
    pcb_path = project_dir / "refdesign.kicad_pcb"
    root = project_dir / "refdesign.kicad_sch"
    sync_dry = _schematic_ok(
        _run(
            tools["sync_pcb_from_schematic"](
                schematic_path=str(root),
                pcb_path=str(pcb_path),
                dry_run=True,
            )
        ),
        "sync_pcb_from_schematic dry-run",
    )
    report_pcb: dict[str, Any] = {
        "sync_dry_run_added": len(sync_dry.get("added", [])),
        "sync_dry_run_success": bool(sync_dry.get("success")),
    }
    if not apply_sync:
        return report_pcb, pcb_path, root

    outline = _run(
        tools["set_board_outline_rect"](
            pcb_path=str(pcb_path),
            x=0.0,
            y=0.0,
            width=_BOARD_W,
            height=_BOARD_H,
            line_width=0.1,
            corner_radius=0.0,
            ctx=None,
        )
    )
    assert outline.get("error") is None, outline

    sync_apply = _schematic_ok(
        _run(
            tools["sync_pcb_from_schematic"](
                schematic_path=str(root),
                pcb_path=str(pcb_path),
                dry_run=False,
            )
        ),
        "sync_pcb_from_schematic apply",
    )
    added = sync_apply.get("added", [])
    updated = sync_apply.get("updated", [])
    errors = sync_apply.get("errors", [])
    report_pcb["sync_success"] = bool(sync_apply.get("success"))
    report_pcb["sync_added"] = len(added)
    report_pcb["sync_updated"] = len(updated)
    report_pcb["sync_errors"] = errors
    report_pcb["sync_unmatched"] = len(sync_apply.get("unmatched", []))

    set_positions = _schematic_ok(
        _run(
            tools["set_footprint_position"](
                pcb_path=str(pcb_path),
                items=[
                    {"reference": ref, "x": x, "y": y} for ref, x, y in _INITIAL_FOOTPRINT_POSITIONS
                ],
                ctx=None,
            )
        ),
        "set_footprint_position initial",
    )
    report_pcb["initial_positions_applied"] = set_positions.get("applied_count", 0)

    placement_plan = _schematic_ok(
        _run(
            tools["pcb_plan_placement"](
                pcb_path=str(pcb_path),
                weights=_PLACEMENT_WEIGHTS,
                iterations=100,
                refine=True,
            )
        ),
        "pcb_plan_placement",
    )
    legality = placement_plan.get("legality", {})
    report_pcb["placement_plan_success"] = bool(placement_plan.get("success"))
    report_pcb["placement_plan_legality_clean"] = legality.get("violation_count") == 0
    report_pcb["placement_plan_moves"] = len(placement_plan.get("moves", []))
    placement_apply = _schematic_ok(
        _run(
            tools["pcb_apply_placement_plan"](
                plan_id=placement_plan["plan_id"],
                pcb_path=str(pcb_path),
            )
        ),
        "pcb_apply_placement_plan",
    )
    report_pcb["placement_apply_success"] = bool(placement_apply.get("success"))
    report_pcb["placement_applied_count"] = placement_apply.get("applied_count", 0)
    pcb_placement_review = _schematic_ok(
        _run(tools["pcb_review_placement"](pcb_path=str(pcb_path))),
        "pcb_review_placement",
    )
    report_pcb["placement_review_clean"] = bool(pcb_placement_review.get("clean"))
    report_pcb["placement_review_violations"] = len(pcb_placement_review.get("violations", []))
    return report_pcb, pcb_path, root


def _run_pcb_workflow(
    tools: dict[str, Any],
    prepared: dict[str, Any],
    project_dir: Path,
    *,
    apply_sync: bool = True,
) -> dict[str, Any]:
    pro_path = project_dir / "refdesign.kicad_pro"
    report_pcb, pcb_path, root = _prepare_pcb_for_routing(tools, project_dir, apply_sync=apply_sync)
    if apply_sync:
        route_plan = _schematic_ok(
            _run(
                tools["pcb_route_plan"](
                    pcb_path=str(pcb_path),
                    nets=["EN"],
                    options={
                        "track_width_mm": _TRACK_WIDTH,
                        "clearance_mm": _CLEARANCE,
                    },
                )
            ),
            "pcb_route_plan",
        )
        route_summary = route_plan.get("summary", {})
        report_pcb["route_plan_success"] = bool(route_plan.get("success"))
        report_pcb["route_plan_assigned"] = route_summary.get("assigned", 0)
        report_pcb["route_plan_unassigned"] = route_summary.get("unassigned", 0)
        report_pcb["route_plan_subnets"] = len(route_plan.get("subnets", []))
        route_exec = _run(
            tools["pcb_route_execute"](
                plan_id=route_plan["plan_id"],
                pcb_path=str(pcb_path),
            )
        )
        report_pcb["route_execute_success"] = bool(route_exec.get("success"))
        report_pcb["route_execute_written"] = len(route_exec.get("written_subnets", []))
        report_pcb["route_execute_failed"] = len(route_exec.get("failed_subnets", []))

        # Multi-net pcb_route_execute still returns per-subnet failures on this
        # reference board (gap #509; pinned by the batch-failure test below); keep
        # the real plan/execute evidence for EN and repair remaining MST links
        # with explicit pad-to-pad calls.
        links = _mst_links(pcb_path)
        links_ok = 0
        links_failed: list[str] = []
        algorithms: dict[str, int] = {"pns": 0, "astar": 0}
        for _dist, net, a, b in links:
            if net == "EN":
                continue
            ok, algorithm = _pad_to_pad(tools, pcb_path, net, a, b)
            if ok:
                links_ok += 1
                algorithms[algorithm] = algorithms.get(algorithm, 0) + 1
            else:
                links_failed.append(f"{net}:{a['ref']}.{a['pad']}->{b['ref']}.{b['pad']}")
        report_pcb["pad_to_pad_links_ok"] = links_ok
        report_pcb["pad_to_pad_algorithms"] = algorithms
        report_pcb["pad_to_pad_failed_links"] = links_failed

        drc = _schematic_ok(
            _run(tools["run_drc_check"](project_path=str(pro_path))),
            "run_drc_check",
        )
        report_pcb["drc_success"] = bool(drc.get("success"))
        report_pcb["drc_error_count"] = drc.get("error_count", 0)
        report_pcb["drc_warning_count"] = drc.get("warning_count", 0)
        routing_review = _schematic_ok(
            _run(tools["pcb_review_routing"](pcb_path=str(pcb_path))),
            "pcb_review_routing",
        )
        routing_summary = routing_review.get("summary", {})
        report_pcb["routing_review_clean"] = bool(routing_review.get("clean"))
        report_pcb["routing_review_unconnected_count"] = routing_summary.get("unconnected_count", 0)
        report_pcb["routing_review_drc_error_count"] = routing_summary.get("drc_error_count", 0)

    footprint_count, pad_nets, _footprints = _board_footprints_and_pads(pcb_path)
    nets = extract_hierarchy_netlist(str(root)).get("nets", {})
    schematic_pin_nets = {
        (entry["component"], str(entry["pin"])): net_name
        for net_name, entries in nets.items()
        for entry in entries
    }
    mismatches = [
        (ref, pin, net_name, pad_nets.get((ref, pin)))
        for (ref, pin), net_name in sorted(schematic_pin_nets.items())
        if pad_nets.get((ref, pin)) != net_name
    ]
    report_pcb["board_footprint_count"] = footprint_count
    report_pcb["board_pad_count"] = len(pad_nets)
    report_pcb["netlist_pin_count"] = len(schematic_pin_nets)
    report_pcb["netlist_mismatch_count"] = len(mismatches)
    return {
        "schematic": prepared["schematic"],
        "pcb": report_pcb,
    }


def _assert_reference_clean(report: dict[str, Any]) -> None:
    schematic = report["schematic"]
    pcb = report["pcb"]
    assert schematic["erc_error_count"] == 0
    assert schematic["erc_warning_count"] == 0
    assert schematic["placement_review_clean"] is True
    assert schematic["wiring_review_clean"] is True
    assert schematic["wiring_conflict_count"] == 0
    assert schematic["wiring_unresolved_count"] == 0
    assert schematic["wiring_applied_segments"] > 0
    assert schematic["expected_nets_ok"] is True
    assert schematic["hierarchy_local_nets_distinct"] is True
    assert schematic["checkpoint_file_count"] == 3
    assert schematic["checkpoint_listed"] >= 1

    assert pcb.get("sync_success") is True, "PCB sync was not applied"
    assert pcb["sync_added"] == 14
    assert pcb["sync_errors"] == []
    assert pcb["board_footprint_count"] == 14
    assert pcb["netlist_pin_count"] == pcb["board_pad_count"]
    assert pcb["netlist_mismatch_count"] == 0, "schematic and PCB nets differ"
    assert pcb["placement_plan_success"] is True
    assert pcb["placement_plan_legality_clean"] is True
    assert pcb["placement_apply_success"] is True
    assert pcb["placement_review_clean"] is True
    assert pcb["route_plan_success"] is True
    assert pcb["route_plan_assigned"] == 1
    assert pcb["route_plan_unassigned"] == 0
    assert pcb["route_execute_success"] is True
    assert pcb["route_execute_written"] == 1
    assert pcb["route_execute_failed"] == 0
    assert pcb["pad_to_pad_failed_links"] == []
    assert pcb["drc_success"] is True
    assert pcb["drc_error_count"] == 0, "PCB DRC has errors"
    assert pcb["drc_warning_count"] == 0, "PCB DRC has warnings"
    assert pcb["routing_review_clean"] is True


@pytest.fixture(scope="module")
def prepared_reference(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    base = tmp_path_factory.mktemp("reference_base")
    old_validator = path_validator_mod._default_validator
    old_runner = secure_subprocess_mod._subprocess_runner
    env_names = ("KCAA_PROJECT_STATE_FILE", "KCAA_SCHEMATIC_CHECKPOINT_DIR")
    old_env = {name: os.environ.get(name) for name in env_names}
    old_logging_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    os.environ["KCAA_PROJECT_STATE_FILE"] = str(base / "state.json")
    os.environ["KCAA_SCHEMATIC_CHECKPOINT_DIR"] = str(base / "checkpoints")
    path_validator_mod._default_validator = path_validator_mod.PathValidator(
        trusted_roots={str(base)}
    )
    secure_subprocess_mod._subprocess_runner = None
    clear_netlist_cache()
    tools = _tools()
    try:
        schematic, project_root = _build_schematic_project(tools, base)
    finally:
        path_validator_mod._default_validator = old_validator
        secure_subprocess_mod._subprocess_runner = old_runner
        for name, value in old_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        clear_netlist_cache()
    yield {
        "base_project": project_root,
        "tools": tools,
        "schematic": schematic,
    }
    logging.disable(old_logging_disable)


def _copy_prepared_project(
    prepared: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    project_dir = tmp_path / "refdesign"
    shutil.copytree(prepared["base_project"], project_dir)
    monkeypatch.setattr(
        path_validator_mod,
        "_default_validator",
        path_validator_mod.PathValidator(trusted_roots={str(tmp_path)}),
    )
    monkeypatch.setattr(secure_subprocess_mod, "_subprocess_runner", None)
    monkeypatch.setenv("KCAA_PROJECT_STATE_FILE", str(tmp_path / "state.json"))
    clear_netlist_cache()
    return project_dir


def _write_report(path: Path, report: dict[str, Any]) -> str:
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    path.write_text(text, encoding="utf-8")
    return text


def test_hierarchical_schematic_to_pcb_reference_workflow(
    prepared_reference: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir = _copy_prepared_project(prepared_reference, tmp_path, monkeypatch)
    report = _run_pcb_workflow(
        prepared_reference["tools"],
        prepared_reference,
        project_dir,
        apply_sync=True,
    )
    report_text = _write_report(tmp_path / "reference_workflow_report.json", report)
    # Reports/assertions must not expose any host-local absolute path.
    assert str(tmp_path) not in report_text
    _assert_reference_clean(report)
    assert report["pcb"]["pad_to_pad_links_ok"] >= 1
    assert report["pcb"]["initial_positions_applied"] == 14
    assert report["pcb"]["placement_applied_count"] == 11
    print(report_text)


def test_negative_control_unapplied_sync_fails_clean_invariant(
    prepared_reference: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir = _copy_prepared_project(prepared_reference, tmp_path, monkeypatch)
    negative_report = _run_pcb_workflow(
        prepared_reference["tools"],
        prepared_reference,
        project_dir,
        apply_sync=False,
    )
    _write_report(tmp_path / "negative_control_report.json", negative_report)
    pcb = negative_report["pcb"]
    # The dry-run reports changes but writes nothing; the invariant inputs come
    # from that real result plus the actual untouched board/netlist state.
    assert pcb["sync_dry_run_added"] == 14
    assert pcb["sync_dry_run_success"] is True
    assert "sync_success" not in pcb
    assert pcb["board_footprint_count"] == 0
    assert pcb["board_pad_count"] == 0
    assert pcb["netlist_pin_count"] == 32
    assert pcb["netlist_mismatch_count"] == 32
    with pytest.raises(AssertionError, match="PCB sync was not applied"):
        _assert_reference_clean(negative_report)


def test_known_gap_509_multi_net_route_execute_failure(
    prepared_reference: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir = _copy_prepared_project(prepared_reference, tmp_path, monkeypatch)
    tools = prepared_reference["tools"]
    placement_report, pcb_path, _root = _prepare_pcb_for_routing(tools, project_dir)
    assert placement_report["placement_review_clean"] is True

    # Two selected nets reproduce the batch failure quickly; the full ten-net
    # batch has the same structured per-subnet failure (gap #509).
    selected_nets = ["/3V3", "/Status/LED2"]
    route_plan = _schematic_ok(
        _run(
            tools["pcb_route_plan"](
                pcb_path=str(pcb_path),
                nets=selected_nets,
                options={
                    "track_width_mm": _TRACK_WIDTH,
                    "clearance_mm": _CLEARANCE,
                },
            )
        ),
        "pcb_route_plan selected nets",
    )
    assert route_plan["success"] is True
    assert route_plan["summary"]["assigned"] == 8
    assert route_plan["summary"]["unassigned"] == 0
    assert len(route_plan["subnets"]) == 8
    route_exec = _run(
        tools["pcb_route_execute"](
            plan_id=route_plan["plan_id"],
            pcb_path=str(pcb_path),
        )
    )
    assert route_exec.get("success") is False
    assert len(route_exec.get("written_subnets", [])) == 7
    failed_subnets = route_exec.get("failed_subnets", [])
    assert failed_subnets == ["/Status/LED2:D2.1->R6.2"]
    failed_results = [
        result
        for result in route_exec.get("results", [])
        if result.get("subnet_id") == failed_subnets[0]
    ]
    assert len(failed_results) == 1
    assert failed_results[0].get("status") == "route-failure"
    assert "No obstacle-avoiding path" in str(failed_results[0].get("reason"))
    # This test intentionally passes on the known failure evidence: if gap
    # #509 is fixed, the failure assertions above must be updated with it.
