"""Hierarchical multi-sheet fixture for ``sync_pcb_from_schematic`` tests.

Builds on :func:`tests.unit.hierarchy_fixture.build_hierarchy_fixture`
(root + Power + Amp + nested Nested pages, absolute sheet pins so the
hierarchical label connects to its sheet pin) and adds the pieces the
schematic-to-PCB sync tests need: real ``Footprint`` properties pointing at
a local ``TestLib`` footprint library, a multi-unit symbol (``U10`` with two
units), a ``C1`` reference already on the board whose nets stay unchanged,
an un-annotated/no-Footprint reference (``R3``), a reference whose library
is missing (``R17``), and a copy of the routing-board fixture.
"""

from __future__ import annotations

import copy
from pathlib import Path
import shutil
import uuid

import sexpdata

from kcaa.tools.schematic_group_tools import _set_sym_property
from kcaa.tools.symbol_edit_tools import _add_lib_symbol, _build_placed_symbol
from kcaa.utils.netlist_parser import _normalize_iterable
from kcaa.utils.schematic_sexp_utils import save_schematic
from kcaa.utils.skip_compat import safe_schematic
from tests.unit.hierarchy_fixture import (
    R_SMALL_LIB,
    VCC_LIB,
    build_hierarchy_fixture,
)

R_0402_MOD = """(footprint "R_0402_1005Metric"
\t(layer "F.Cu")
\t(attr smd)
\t(fp_text reference "R" (at 0 -1.5) (layer "F.SilkS") hide)
\t(fp_text value "R_0402_1005Metric" (at 0 1.5) (layer "F.Fab"))
\t(fp_line (start -1.05 -0.6) (end 1.05 -0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start 1.05 -0.6) (end 1.05 0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start 1.05 0.6) (end -1.05 0.6) (layer "F.CrtYd") (width 0.05))
\t(fp_line (start -1.05 0.6) (end -1.05 -0.6) (layer "F.CrtYd") (width 0.05))
\t(pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(model "${KICAD8_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0402_1005Metric.wrl")
)
"""

DUALR_MOD = """(footprint "DualR_Unit"
\t(layer "F.Cu")
\t(attr smd)
\t(fp_text reference "U" (at 0 -2.5) (layer "F.SilkS") hide)
\t(fp_text value "DualR_Unit" (at 0 2.5) (layer "F.Fab"))
\t(pad "1" smd rect (at -1.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(pad "2" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(pad "3" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(pad "4" smd rect (at 1.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))
)
"""

FP_TABLE = """(fp_lib_table
\t(lib (name "TestLib") (type "KiCad") (uri "${KIPRJMOD}/TestLib.pretty") (options "") (descr ""))
)
"""

DUAL_LIB = """
(symbol "DualR"
  (pin_numbers (hide yes))
  (pin_names (offset 0.254) (hide yes))
  (exclude_from_sim no)
  (in_bom yes)
  (on_board yes)
  (in_pos_files yes)
  (duplicate_pin_numbers_are_jumpers no)
  (property "Reference" "U" (at 0 0 90) (show_name no) (do_not_autoplace no)
    (effects (font (size 1.27 1.27))))
  (property "Value" "DualR" (at 1.778 0 90) (show_name no) (do_not_autoplace no)
    (effects (font (size 1.27 1.27))))
  (property "Footprint" "TestLib:DualR_Unit" (at 0 0 0) (show_name no)
    (do_not_autoplace no) (hide yes) (effects (font (size 1.27 1.27))))
  (property "Datasheet" "" (at 0 0 0) (show_name no) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27))))
  (symbol "DualR_0_1"
    (rectangle (start -1.016 -2.54) (end 1.016 2.54)
      (stroke (width 0.2032) (type default)) (fill (type none))))
  (symbol "DualR_1_1"
    (pin passive line (at 0 2.54 270) (length 0.762)
      (name "A1" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27)))))
    (pin passive line (at 0 -2.54 90) (length 0.762)
      (name "A2" (effects (font (size 1.27 1.27))))
      (number "2" (effects (font (size 1.27 1.27))))))
  (symbol "DualR_2_1"
    (pin passive line (at 0 2.54 270) (length 0.762)
      (name "B1" (effects (font (size 1.27 1.27))))
      (number "3" (effects (font (size 1.27 1.27)))))
    (pin passive line (at 0 -2.54 90) (length 0.762)
      (name "B2" (effects (font (size 1.27 1.27))))
      (number "4" (effects (font (size 1.27 1.27))))))
  (embedded_fonts no))
"""

FOOTPRINTS = {
    "C1": "TestLib:R_0402_1005Metric",
    "R1": "TestLib:R_0402_1005Metric",
    "R2": "TestLib:R_0402_1005Metric",
    "R3": "",
    "R10": "TestLib:R_0402_1005Metric",
    "R11": "TestLib:R_0402_1005Metric",
    "R12": "TestLib:R_0402_1005Metric",
    "R13": "TestLib:R_0402_1005Metric",
    "R14": "TestLib:R_0402_1005Metric",
    "R16": "TestLib:R_0402_1005Metric",
    "R17": "NoLib:Nope",
    "R20": "TestLib:R_0402_1005Metric",
    "R21": "TestLib:R_0402_1005Metric",
    "R25": "TestLib:R_0402_1005Metric",
    "R30": "TestLib:R_0402_1005Metric",
    "R31": "TestLib:R_0402_1005Metric",
    "U10": "TestLib:DualR_Unit",
}

REAL_REFS = sorted(FOOTPRINTS)

SHEET_NAME_PATHS = {
    "Root": "/",
    "Power": "/Power/",
    "Amp": "/Amp/",
    "Nested": "/Power/Nested/",
}

BOARD_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "integration"
    / "fixtures"
    / "test_routing_board.kicad_pcb"
)


def _sym(value: str) -> object:
    return sexpdata.Symbol(value)


def _set_raw_property(raw: list, name: str, value: str) -> None:
    for node in raw:
        if (
            isinstance(node, list)
            and len(node) >= 3
            and isinstance(node[0], sexpdata.Symbol)
            and node[0].value() == "property"
            and node[1] == name
        ):
            node[2] = value
            return


def _label_node(text: str, x: float, y: float, kind: str = "local") -> list:
    tag = "label" if kind == "local" else "global_label"
    node: list = [_sym(tag), text]
    if kind == "global":
        node.append([_sym("shape"), _sym("input")])
    node.extend(
        [
            [_sym("at"), x, y, 0],
            [_sym("effects"), [_sym("font"), [_sym("size"), 1.27, 1.27]]],
            [_sym("uuid"), str(uuid.uuid4())],
        ]
    )
    return node


def _remove_backup(path: str) -> None:
    bak = Path(path + ".bak")
    if bak.exists():
        bak.unlink()


def build_sync_hierarchy_fixture(tmp_path: Path, *, split_u10: bool = False) -> dict:
    """Create the sync hierarchy fixture in *tmp_path* and return its paths.

    When *split_u10* is true, ``U10`` unit 1 stays on the root page and unit
    2 is placed on the ``Amp`` child page instead, producing the legal
    cross-page multi-unit layout KiCad exports as a single component.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    info = build_hierarchy_fixture(
        tmp_path,
        wiring=True,
        grandchild=True,
        absolute_sheet_pins=True,
        child2_global_cross=True,
        with_project=True,
    )

    # Give the existing placed symbols their library footprints.
    page_paths = [
        info["root_path"],
        info["child1_path"],
        info["child2_path"],
        info["nested_path"],
    ]
    for path in page_paths:
        sch = safe_schematic(path)
        for sym in _normalize_iterable(sch.symbol):
            ref = str(sym.property.Reference.value)
            footprint = FOOTPRINTS.get(ref)
            if footprint:
                _set_sym_property(sym, "Footprint", footprint)
        save_schematic(path, sch)
        _remove_backup(path)

    # Root additions: C1 (already on the board, unchanged nets) and the
    # two-unit U10, wired to global/local nets.
    sch = safe_schematic(info["root_path"])
    r_raw = copy.deepcopy(sexpdata.loads(R_SMALL_LIB))
    _set_raw_property(r_raw, "Footprint", FOOTPRINTS["C1"])
    vcc_raw = sexpdata.loads(VCC_LIB)
    dual_raw = sexpdata.loads(DUAL_LIB)
    _add_lib_symbol(sch.lib_symbols, dual_raw, "Device")
    root_uuid = info["root_uuid"]
    project_name = "proj"

    sch.new_from_list(
        _build_placed_symbol(
            "Device:R_Small",
            40.64,
            152.4,
            0,
            1,
            "C1",
            "100nF",
            root_uuid,
            project_name,
            r_raw,
        )
    )
    sch.new_from_list(
        _build_placed_symbol(
            "power:VCC",
            40.64,
            149.86,
            0,
            1,
            "#PWR1C",
            "VCC",
            root_uuid,
            project_name,
            vcc_raw,
        )
    )
    sch.new_from_list(_label_node("NET_A", 40.64, 154.94))

    root_units = ((1, 203.2),) if split_u10 else ((1, 203.2), (2, 223.52))
    for unit, x in root_units:
        sch.new_from_list(
            _build_placed_symbol(
                "Device:DualR",
                x,
                50.8,
                0,
                unit,
                "U10",
                "DualR",
                root_uuid,
                project_name,
                dual_raw,
            )
        )
    sch.new_from_list(_label_node("GX", 203.2, 48.26, kind="global"))
    sch.new_from_list(_label_node("U10_A", 203.2, 53.34))
    if not split_u10:
        sch.new_from_list(_label_node("CROSS", 223.52, 48.26, kind="global"))
        sch.new_from_list(_label_node("U10_B", 223.52, 53.34))
    save_schematic(info["root_path"], sch)
    _remove_backup(info["root_path"])

    if split_u10:
        amp_sch = safe_schematic(info["child2_path"])
        child_dual_raw = sexpdata.loads(DUAL_LIB)
        _add_lib_symbol(amp_sch.lib_symbols, child_dual_raw, "Device")
        amp_sch.new_from_list(
            _build_placed_symbol(
                "Device:DualR",
                223.52,
                50.8,
                0,
                2,
                "U10",
                "DualR",
                root_uuid,
                project_name,
                child_dual_raw,
            )
        )
        amp_sch.new_from_list(_label_node("CROSS", 223.52, 48.26, kind="global"))
        amp_sch.new_from_list(_label_node("U10_B", 223.52, 53.34))
        save_schematic(info["child2_path"], amp_sch)
        _remove_backup(info["child2_path"])

    # Local footprint library and table.
    lib_dir = tmp_path / "TestLib.pretty"
    lib_dir.mkdir()
    (lib_dir / "R_0402_1005Metric.kicad_mod").write_text(R_0402_MOD, encoding="utf-8")
    (lib_dir / "DualR_Unit.kicad_mod").write_text(DUALR_MOD, encoding="utf-8")
    table_path = tmp_path / "fp-lib-table"
    table_path.write_text(FP_TABLE, encoding="utf-8")

    # Board fixture already carries R1, C1, U1 and D1.
    board_path = tmp_path / "root.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, board_path)
    _remove_backup(str(board_path))

    root_link = {"Sheetfile": "root.kicad_sch", "Sheetname": "Root", "path": "/"}
    power_link = {
        "Sheetfile": "power.kicad_sch",
        "Sheetname": "Power",
        "path": f"/{info['sheet1_uuid']}/",
    }
    amp_link = {
        "Sheetfile": "amp.kicad_sch",
        "Sheetname": "Amp",
        "path": f"/{info['sheet2_uuid']}/",
    }
    nested_link = {
        "Sheetfile": "nested.kicad_sch",
        "Sheetname": "Nested",
        "path": f"/{info['sheet1_uuid']}/{info['nested_uuid']}/",
    }
    expected_links: dict[str, dict[str, str]] = {}
    for ref in ("C1", "R1", "R2", "R3", "U10"):
        expected_links[ref] = dict(root_link)
    for ref in ("R10", "R11", "R12", "R13", "R14", "R16", "R17"):
        expected_links[ref] = dict(power_link)
    for ref in ("R20", "R21", "R25"):
        expected_links[ref] = dict(amp_link)
    for ref in ("R30", "R31"):
        expected_links[ref] = dict(nested_link)

    return {
        **info,
        "board_path": str(board_path),
        "lib_dir": str(lib_dir),
        "fp_lib_table": str(table_path),
        "footprints": dict(FOOTPRINTS),
        "real_refs": list(REAL_REFS),
        "expected_sheet_links": expected_links,
        "split_u10": split_u10,
    }


def build_subdir_sync_hierarchy_fixture(tmp_path: Path) -> dict:
    """Create a fixture with Power/Nested pages one directory below root.

    The root sheet symbol references ``sub/power.kicad_sch`` while the Power
    page references its child with the parent-relative ``nested.kicad_sch``,
    matching KiCad's nested sheet-file convention.
    """
    fx = build_sync_hierarchy_fixture(tmp_path)
    sub = tmp_path / "sub"
    sub.mkdir()
    shutil.move(fx["child1_path"], sub / "power.kicad_sch")
    shutil.move(fx["nested_path"], sub / "nested.kicad_sch")
    root_path = Path(fx["root_path"])
    text = root_path.read_text(encoding="utf-8")
    assert '"power.kicad_sch"' in text
    root_path.write_text(
        text.replace('"power.kicad_sch"', '"sub/power.kicad_sch"'),
        encoding="utf-8",
    )
    _remove_backup(str(root_path))
    result = dict(fx)
    result["child1_path"] = str(sub / "power.kicad_sch")
    result["nested_path"] = str(sub / "nested.kicad_sch")
    expected = {ref: dict(link) for ref, link in fx["expected_sheet_links"].items()}
    for ref in ("R10", "R11", "R12", "R13", "R14", "R16", "R17"):
        expected[ref]["Sheetfile"] = "sub/power.kicad_sch"
    for ref in ("R30", "R31"):
        expected[ref]["Sheetfile"] = "nested.kicad_sch"
    result["expected_sheet_links"] = expected
    return result


def fake_export_payload(fx: dict) -> dict:
    """Return a complete parsed ``kicadsexpr`` export for the fixture."""
    connected: dict[tuple[str, str], str] = {
        ("R1", "1"): "/SIG",
        ("R16", "1"): "/SIG",
        ("R20", "1"): "/Amp/LOCAL",
        ("R21", "1"): "/Amp/LOCAL",
        ("R14", "1"): "/Power/LOCAL",
        ("R3", "1"): "CROSS",
        ("R17", "1"): "/Power/CROSS",
        ("U10", "1"): "GX",
        ("R2", "1"): "GX",
        ("R13", "1"): "GX",
        ("U10", "2"): "/U10_A",
        ("U10", "3"): "CROSS",
        ("R25", "1"): "CROSS",
        ("U10", "4"): "/Amp/U10_B" if fx.get("split_u10") else "/U10_B",
        ("C1", "1"): "VCC",
        ("R10", "1"): "VCC",
        ("R11", "1"): "VCC",
        ("R12", "1"): "VCC",
        ("C1", "2"): "NET_A",
    }
    nodes_by_net: dict[str, list[dict[str, str]]] = {}
    refs = list(fx["real_refs"])
    for ref in refs:
        pins = ("1", "2", "3", "4") if ref == "U10" else ("1", "2")
        for pin in pins:
            net_name = connected.get((ref, pin))
            if net_name is None:
                net_name = f"unconnected-({ref}-~-Pad{pin})"
            nodes_by_net.setdefault(net_name, []).append({"ref": ref, "pin": pin})
    nets = [
        {"name": name, "nodes": sorted(nodes, key=lambda n: (n["ref"], n["pin"]))}
        for name, nodes in sorted(nodes_by_net.items())
    ]

    component_info: dict[str, dict[str, str]] = {}
    for ref in refs:
        link = fx["expected_sheet_links"][ref]
        value = "DualR" if ref == "U10" else ("100nF" if ref == "C1" else "10k")
        component_info[ref] = {
            "value": value,
            "footprint": fx["footprints"][ref],
            "sheet_name": link["Sheetname"],
            "sheet_file": link["Sheetfile"],
            "sheet_path": link["path"],
            "sheet_name_path": SHEET_NAME_PATHS[link["Sheetname"]],
        }

    sheets = []
    seen = set()
    for ref in refs:
        link = fx["expected_sheet_links"][ref]
        key = (link["Sheetname"], link["Sheetfile"], link["path"])
        if key in seen:
            continue
        seen.add(key)
        sheets.append(
            {
                "number": str(len(sheets) + 1),
                "sheet_path": link["path"],
                "sheet_name_path": SHEET_NAME_PATHS[link["Sheetname"]],
                "sheet_file": link["Sheetfile"],
            }
        )
    return {
        "components": refs,
        "nets": nets,
        "component_info": component_info,
        "sheets": sheets,
    }


__all__ = [
    "DUALR_MOD",
    "FOOTPRINTS",
    "REAL_REFS",
    "build_subdir_sync_hierarchy_fixture",
    "build_sync_hierarchy_fixture",
    "fake_export_payload",
]
