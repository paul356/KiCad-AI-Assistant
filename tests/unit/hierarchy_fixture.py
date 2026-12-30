"""Reusable hierarchical schematic fixture builder for issue #502 tests.

Builds a KiCad 10-loadable root/child/grandchild hierarchy with minimal but
valid ``Device:R_Small`` and ``power:VCC`` library symbols, grouped symbols,
sheet symbols with sheet pins, and optional local/global/hierarchical wiring.
"""

from __future__ import annotations

import json
from pathlib import Path
import uuid

import sexpdata

from kcaa.tools.schematic_group_tools import _GROUP_PROPERTY, _set_sym_property
from kcaa.tools.symbol_edit_tools import _add_lib_symbol, _build_placed_symbol
from kcaa.utils.schematic_sexp_utils import save_schematic, write_schematic_text
from kcaa.utils.skip_compat import safe_schematic

R_SMALL_LIB = """
(symbol "R_Small"
  (pin_numbers (hide yes))
  (pin_names (offset 0.254) (hide yes))
  (exclude_from_sim no)
  (in_bom yes)
  (on_board yes)
  (in_pos_files yes)
  (duplicate_pin_numbers_are_jumpers no)
  (property "Reference" "R" (at 0 0 90) (show_name no) (do_not_autoplace no)
    (effects (font (size 1.27 1.27))))
  (property "Value" "R_Small" (at 1.778 0 90) (show_name no) (do_not_autoplace no)
    (effects (font (size 1.27 1.27))))
  (property "Footprint" "" (at 0 0 0) (show_name no) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27))))
  (property "Datasheet" "" (at 0 0 0) (show_name no) (do_not_autoplace no) (hide yes)
    (effects (font (size 1.27 1.27))))
  (symbol "R_Small_0_1"
    (rectangle (start -0.762 -1.778) (end 0.762 1.778)
      (stroke (width 0.2032) (type default)) (fill (type none))))
  (symbol "R_Small_1_1"
    (pin passive line (at 0 2.54 270) (length 0.762)
      (name "~" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27)))))
    (pin passive line (at 0 -2.54 90) (length 0.762)
      (name "~" (effects (font (size 1.27 1.27))))
      (number "2" (effects (font (size 1.27 1.27))))))
  (embedded_fonts no))
"""

VCC_LIB = """
(symbol "VCC"
  (power)
  (pin_names (offset 0))
  (in_bom yes)
  (on_board yes)
  (property "Reference" "#PWR" (at 0 0 0)
    (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Value" "VCC" (at 0 3.81 0)
    (effects (font (size 1.27 1.27))))
  (symbol "VCC_0_1"
    (polyline (pts (xy 0 0) (xy 0 2.54))
      (stroke (width 0) (type default)) (fill (type none))))
  (symbol "VCC_1_1"
    (pin power_in line (at 0 0 90) (length 0)
      (name "VCC" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
  (embedded_fonts no))
"""


def _sym(value: str) -> object:
    return sexpdata.Symbol(value)


def _property_node(name: str, value: str, x: float = 0.0, y: float = 0.0) -> list:
    return [
        _sym("property"),
        name,
        value,
        [_sym("at"), x, y, 0],
        [_sym("show_name"), _sym("no")],
        [_sym("do_not_autoplace"), _sym("yes")],
        [
            _sym("effects"),
            [_sym("font"), [_sym("size"), 1.27, 1.27]],
            [_sym("justify"), _sym("left")],
        ],
    ]


class PageBuilder:
    """Build one schematics page and save it atomically once."""

    def __init__(
        self,
        path: Path,
        *,
        file_uuid: str,
        root_uuid: str,
        project_name: str = "proj",
        root_marker: bool = False,
    ) -> None:
        self.path = Path(path)
        self.file_uuid = file_uuid
        self.root_uuid = root_uuid
        self.project_name = project_name
        self.groups: dict[str, str] = {}
        inst_path = "/" if root_marker else f"/{file_uuid}"
        write_schematic_text(
            str(self.path),
            f'(kicad_sch (version 20260306) (generator "eeschema") '
            f'(generator_version "10.0") (uuid "{file_uuid}") (paper "A4") '
            f"(lib_symbols)\n"
            f'  (sheet_instances (path "{inst_path}" (page "1")))\n'
            f"  (embedded_fonts no)\n)\n",
        )
        self.sch = safe_schematic(str(self.path))
        self._r_raw = sexpdata.loads(R_SMALL_LIB)
        self._vcc_raw = sexpdata.loads(VCC_LIB)
        _add_lib_symbol(self.sch.lib_symbols, self._r_raw, "Device")
        _add_lib_symbol(self.sch.lib_symbols, self._vcc_raw, "power")

    def add_resistor(
        self, ref: str, x: float, y: float, *, group: str | None = None, value: str = "10k"
    ) -> None:
        self.sch.new_from_list(
            _build_placed_symbol(
                "Device:R_Small",
                x,
                y,
                0,
                1,
                ref,
                value,
                self.root_uuid,
                self.project_name,
                self._r_raw,
            )
        )
        if group:
            self.groups[ref] = group

    def add_vcc(
        self, ref: str, x: float, y: float, *, value: str = "VCC", group: str | None = None
    ) -> None:
        raw = self._vcc_raw
        self.sch.new_from_list(
            _build_placed_symbol(
                "power:VCC",
                x,
                y,
                0,
                1,
                ref,
                value,
                self.root_uuid,
                self.project_name,
                raw,
            )
        )
        if group:
            self.groups[ref] = group

    def add_wire(self, x1: float, y1: float, x2: float, y2: float) -> None:
        self.sch.new_from_list(
            [
                _sym("wire"),
                [_sym("pts"), [_sym("xy"), x1, y1], [_sym("xy"), x2, y2]],
                [_sym("stroke"), [_sym("width"), 0], [_sym("type"), _sym("default")]],
                [_sym("uuid"), str(uuid.uuid4())],
            ]
        )

    def add_junction(self, x: float, y: float) -> None:
        self.sch.new_from_list(
            [
                _sym("junction"),
                [_sym("at"), x, y],
                [_sym("diameter"), 0.9144],
                [_sym("color"), 0, 0, 0, 0],
                [_sym("uuid"), str(uuid.uuid4())],
            ]
        )

    def add_label(self, text: str, x: float, y: float, *, kind: str = "local") -> None:
        tag = {
            "local": "label",
            "global": "global_label",
            "hier": "hierarchical_label",
        }[kind]
        node: list = [_sym(tag), text]
        if kind in ("global", "hier"):
            node.append([_sym("shape"), _sym("input")])
        node.append([_sym("at"), x, y, 0])
        node.append([_sym("effects"), [_sym("font"), [_sym("size"), 1.27, 1.27]]])
        node.append([_sym("uuid"), str(uuid.uuid4())])
        self.sch.new_from_list(node)

    def add_sheet(
        self,
        *,
        sheet_uuid: str,
        name: str,
        sheet_file: str,
        at: tuple[float, float],
        size: tuple[float, float],
        pins: list[tuple[str, float, float, int]],
        group: str | None = None,
        instance_path: str,
        page: str = "2",
        absolute_sheet_pins: bool = False,
    ) -> None:
        node: list = [
            _sym("sheet"),
            [_sym("at"), at[0], at[1]],
            [_sym("size"), size[0], size[1]],
            [
                _sym("stroke"),
                [_sym("width"), 0],
                [_sym("type"), _sym("dash")],
                [_sym("color"), 0, 0, 0, 0],
            ],
            [_sym("fill"), [_sym("type"), _sym("none")]],
            [_sym("uuid"), sheet_uuid],
            _property_node("Sheetname", name),
            _property_node("Sheetfile", sheet_file),
        ]
        if group:
            node.append(_property_node("placement_group", group))
        for pin_name, rel_x, rel_y, angle in pins:
            pin_x = at[0] + rel_x if absolute_sheet_pins else rel_x
            pin_y = at[1] + rel_y if absolute_sheet_pins else rel_y
            node.append(
                [
                    _sym("pin"),
                    pin_name,
                    _sym("input"),
                    [_sym("at"), pin_x, pin_y, angle],
                    [_sym("uuid"), str(uuid.uuid4())],
                    [
                        _sym("effects"),
                        [_sym("font"), [_sym("size"), 1.27, 1.27]],
                        [_sym("justify"), _sym("left")],
                    ],
                ]
            )
        node.append(
            [
                _sym("instances"),
                [
                    _sym("project"),
                    self.project_name,
                    [_sym("path"), instance_path, [_sym("page"), page]],
                ],
            ]
        )
        self.sch.new_from_list(node)

    def save(self) -> None:
        save_schematic(str(self.path), self.sch)
        bak = Path(str(self.path) + ".bak")
        if bak.exists():
            bak.unlink()
        if self.groups:
            sch = safe_schematic(str(self.path))
            for sym in sch.symbol:
                ref = str(sym.property.Reference.value)
                group = self.groups.get(ref)
                if group:
                    _set_sym_property(sym, _GROUP_PROPERTY, group)
            save_schematic(str(self.path), sch)
            if bak.exists():
                bak.unlink()


def build_hierarchy_fixture(
    tmp_path: Path,
    *,
    wiring: bool = False,
    grandchild: bool = False,
    with_project: bool = True,
    root_uuid: str | None = None,
    root_file_uuid: str | None = None,
    sheet1_group: str | None = None,
    sheet2_group: str | None = "root_sheets",
    orphan_hier: bool = False,
    missing_hier: bool = False,
    parent_connect: bool = True,
    obstacle_net: bool = False,
    absolute_sheet_pins: bool = False,
    child2_global_cross: bool = False,
) -> dict:
    """Create the root + two-child (+ optional grandchild) fixture."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    root_uuid = root_uuid or str(uuid.uuid4())
    root_file_uuid = root_file_uuid or root_uuid
    sheet1_uuid = str(uuid.uuid4())
    sheet2_uuid = str(uuid.uuid4())
    nested_uuid = str(uuid.uuid4())

    root_path = tmp_path / "root.kicad_sch"
    child1_path = tmp_path / "power.kicad_sch"
    child2_path = tmp_path / "amp.kicad_sch"
    nested_path = tmp_path / "nested.kicad_sch"
    project_path = tmp_path / "root.kicad_pro"

    root = PageBuilder(root_path, file_uuid=root_file_uuid, root_uuid=root_uuid, root_marker=True)
    if wiring:
        root.add_resistor("R1", 40.64, 81.28, group="root_g")
        root.add_resistor("R2", 71.12, 81.28, group="root_g")
        root.add_resistor("R3", 101.6, 81.28, group="root_g")
        # R1 pin1 = (40.64, 78.74), R2 pin1 = (71.12, 78.74), R3 pin1 = (101.6, 78.74)
        if parent_connect:
            # SIG sheet pin is on the top edge at (137.16, 50.8); route a
            # short wire outward and join R1 through a page-local label.
            root.add_wire(137.16, 50.8, 137.16, 40.64)
            root.add_label("SIG", 137.16, 40.64, kind="local")
            root.add_label("SIG", 40.64, 78.74, kind="local")
            # CROSS sheet pin is on the bottom edge at (137.16, 101.6).
            root.add_wire(137.16, 101.6, 137.16, 111.76)
            root.add_label("CROSS", 137.16, 111.76, kind="local")
            root.add_label("CROSS", 101.6, 78.74, kind="local")
        root.add_label("GX", 71.12, 78.74, kind="global")
        if obstacle_net:
            # RAIL pins on opposite sides of the sheet block: a straight
            # horizontal wire at y=86.36 would cross the sheet bbox.
            root.add_resistor("R5", 88.9, 88.9, group="rail_g")
            root.add_resistor("R4", 203.2, 88.9, group="rail_g")
            root.add_vcc("#PWR1", 88.9, 86.36, value="RAIL")
            root.add_vcc("#PWR2", 203.2, 86.36, value="RAIL")
    else:
        root.add_resistor("R1", 40.64, 81.28, group="root_a")
        root.add_resistor("R2", 60.96, 81.28, group="root_a")
        root.add_resistor("RC1", 40.64, 111.76, group="root_b")
        root.add_resistor("R9", 203.2, 152.4)

    root.add_sheet(
        sheet_uuid=sheet1_uuid,
        name="Power",
        sheet_file=child1_path.name,
        at=(111.76, 50.8),
        size=(50.8, 50.8),
        pins=[("SIG", 25.4, 0.0, 90), ("CROSS", 25.4, 50.8, 270)],
        group=sheet1_group,
        instance_path=f"/{root_uuid}/{sheet1_uuid}",
        page="2",
        absolute_sheet_pins=absolute_sheet_pins,
    )
    root.add_sheet(
        sheet_uuid=sheet2_uuid,
        name="Amp",
        sheet_file=child2_path.name,
        at=(111.76, 118.11),
        size=(50.8, 50.8),
        pins=[("OUT", 25.4, 0.0, 90)],
        group=sheet2_group,
        instance_path=f"/{root_uuid}/{sheet2_uuid}",
        page="3",
        absolute_sheet_pins=absolute_sheet_pins,
    )

    child1 = PageBuilder(child1_path, file_uuid=str(uuid.uuid4()), root_uuid=root_uuid)
    if wiring:
        for idx, (ref, x, y) in enumerate(
            [("R10", 50.8, 81.28), ("R11", 76.2, 81.28), ("R12", 63.5, 93.98)]
        ):
            child1.add_resistor(ref, x, y, group="c1_vcc")
            child1.add_vcc(f"#PWR1{idx}", x, y - 2.54)
        child1.add_resistor("R16", 40.64, 132.08, group="c1_other")
        if not missing_hier:
            child1.add_label("SIG", 40.64, 129.54, kind="hier")
        child1.add_resistor("R17", 71.12, 132.08, group="c1_other")
        child1.add_label("CROSS", 71.12, 129.54, kind="local")
        child1.add_resistor("R13", 101.6, 132.08, group="c1_other")
        child1.add_label("GX", 101.6, 129.54, kind="global")
        child1.add_resistor("R14", 132.08, 132.08, group="c1_other")
        child1.add_label("LOCAL", 132.08, 129.54, kind="local")
        if orphan_hier:
            child1.add_resistor("R18", 162.56, 132.08, group="c1_other")
            child1.add_label("ORPHAN", 162.56, 129.54, kind="hier")
    else:
        child1.add_resistor("R10", 40.64, 81.28, group="c1_a")
        child1.add_resistor("R11", 60.96, 81.28, group="c1_a")
        child1.add_resistor("R12", 40.64, 111.76, group="c1_b")
        child1.add_resistor("R13", 60.96, 111.76, group="c1_b")

    if grandchild:
        child1.add_sheet(
            sheet_uuid=nested_uuid,
            name="Nested",
            sheet_file=nested_path.name,
            at=(152.4, 81.28),
            size=(50.8, 50.8),
            pins=[("NIN", 10.16, 0.0, 90)],
            group="nested",
            instance_path=f"/{root_uuid}/{sheet1_uuid}/{nested_uuid}",
            page="4",
            absolute_sheet_pins=absolute_sheet_pins,
        )

    child2 = PageBuilder(child2_path, file_uuid=str(uuid.uuid4()), root_uuid=root_uuid)
    if wiring:
        child2.add_resistor("R20", 50.8, 81.28, group="c2_local")
        child2.add_resistor("R21", 76.2, 81.28, group="c2_local")
        child2.add_wire(50.8, 78.74, 76.2, 78.74)
        child2.add_label("LOCAL", 50.8, 78.74, kind="local")
        child2.add_label("LOCAL", 76.2, 78.74, kind="local")
        if child2_global_cross:
            child2.add_resistor("R25", 127.0, 81.28, group="c2_cross")
            child2.add_label("CROSS", 127.0, 78.74, kind="global")
    else:
        child2.add_resistor("R20", 40.64, 81.28, group="c2_a")
        child2.add_resistor("R21", 60.96, 81.28, group="c2_a")
        child2.add_resistor("R22", 40.64, 111.76, group="c2_b")
        child2.add_resistor("R23", 60.96, 111.76, group="c2_b")

    for builder in (root, child1, child2):
        builder.save()

    if grandchild:
        nested = PageBuilder(nested_path, file_uuid=str(uuid.uuid4()), root_uuid=root_uuid)
        nested.add_resistor("R30", 50.8, 101.6, group="gc_a")
        nested.add_resistor("R31", 76.2, 101.6, group="gc_a")
        nested.save()

    if with_project:
        project_path.write_text(
            json.dumps(
                {
                    "board": {},
                    "meta": {"filename": project_path.name, "version": 1},
                    "schematic": {
                        "top_level_sheets": [{"filename": root_path.name, "uuid": root_uuid}]
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    return {
        "dir": tmp_path,
        "root_path": str(root_path),
        "project_file": str(project_path) if with_project else None,
        "root_uuid": root_uuid,
        "root_file_uuid": root_file_uuid,
        "child1_path": str(child1_path),
        "child2_path": str(child2_path),
        "child1_sheet_path": f"/{root_uuid}/{sheet1_uuid}",
        "child2_sheet_path": f"/{root_uuid}/{sheet2_uuid}",
        "sheet1_uuid": sheet1_uuid,
        "sheet2_uuid": sheet2_uuid,
        "nested_uuid": nested_uuid,
        "nested_path": str(nested_path) if grandchild else None,
        "nested_sheet_path": (f"/{root_uuid}/{sheet1_uuid}/{nested_uuid}" if grandchild else None),
    }
