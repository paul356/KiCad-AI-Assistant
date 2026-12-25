"""Repeated child-sheet fixture for KiCad complex-hierarchy tests.

The root page references one shared child file from two sibling sheet
symbols (``BankA`` and ``BankB``).  The shared child holds one resistor
symbol whose ``(instances …)`` block carries ``R101`` for the BankA path and
``R201`` for the BankB path, matching KiCad's complex-hierarchy storage for a
reused subsheet file.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil
import uuid

import sexpdata

from kcaa.tools.symbol_edit_tools import _build_placed_symbol
from tests.unit.hierarchy_fixture import R_SMALL_LIB, PageBuilder
from tests.unit.sync_hierarchy_fixture import BOARD_FIXTURE, FP_TABLE, R_0402_MOD

REFS = ("R101", "R201")
FOOTPRINTS = {
    "R101": "TestLib:R_0402_1005Metric",
    "R201": "TestLib:R_0402_1005Metric",
}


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


def _shared_resistor_node(
    root_uuid: str,
    sheet_a_uuid: str,
    sheet_b_uuid: str,
    ref_a: str = "R101",
    ref_b: str = "R201",
) -> list:
    r_raw = copy.deepcopy(sexpdata.loads(R_SMALL_LIB))
    _set_raw_property(r_raw, "Footprint", FOOTPRINTS[ref_a])
    node = _build_placed_symbol(
        "Device:R_Small",
        50.8,
        81.28,
        0,
        1,
        ref_a,
        "10k",
        root_uuid,
        "root",
        r_raw,
    )
    instances = next(
        child
        for child in node
        if isinstance(child, list)
        and child
        and isinstance(child[0], sexpdata.Symbol)
        and child[0].value() == "instances"
    )
    project = next(
        child
        for child in instances
        if isinstance(child, list)
        and child
        and isinstance(child[0], sexpdata.Symbol)
        and child[0].value() == "project"
    )
    project[:] = [
        _sym("project"),
        "root",
        [
            _sym("path"),
            f"/{root_uuid}/{sheet_a_uuid}",
            [_sym("reference"), ref_a],
            [_sym("unit"), 1],
        ],
        [
            _sym("path"),
            f"/{root_uuid}/{sheet_b_uuid}",
            [_sym("reference"), ref_b],
            [_sym("unit"), 1],
        ],
    ]
    return node


def build_repeated_sheet_fixture(tmp_path: Path, *, cycle: bool = False) -> dict:
    """Create the two-sibling-instance fixture in *tmp_path*.

    With *cycle* true, the shared child also points back at the root sheet so
    a root -> child -> root cycle exists on the BankA branch.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    root_uuid = str(uuid.uuid4())
    sheet_a_uuid = str(uuid.uuid4())
    sheet_b_uuid = str(uuid.uuid4())
    back_uuid = str(uuid.uuid4())
    root_path = tmp_path / "root.kicad_sch"
    shared_path = tmp_path / "shared.kicad_sch"
    project_path = tmp_path / "root.kicad_pro"

    root = PageBuilder(root_path, file_uuid=root_uuid, root_uuid=root_uuid, root_marker=True)
    for sheet_uuid, name, at, page in (
        (sheet_a_uuid, "BankA", (71.12, 50.8), "2"),
        (sheet_b_uuid, "BankB", (71.12, 118.11), "3"),
    ):
        root.add_sheet(
            sheet_uuid=sheet_uuid,
            name=name,
            sheet_file=shared_path.name,
            at=at,
            size=(50.8, 38.1),
            pins=[],
            instance_path=f"/{root_uuid}/{sheet_uuid}",
            page=page,
        )

    shared = PageBuilder(shared_path, file_uuid=str(uuid.uuid4()), root_uuid=root_uuid)
    shared.sch.new_from_list(_shared_resistor_node(root_uuid, sheet_a_uuid, sheet_b_uuid))
    if cycle:
        shared.add_sheet(
            sheet_uuid=back_uuid,
            name="Back",
            sheet_file=root_path.name,
            at=(152.4, 81.28),
            size=(50.8, 38.1),
            pins=[],
            instance_path=f"/{root_uuid}/{sheet_a_uuid}/{back_uuid}",
            page="4",
        )
    root.save()
    shared.save()

    lib_dir = tmp_path / "TestLib.pretty"
    lib_dir.mkdir()
    (lib_dir / "R_0402_1005Metric.kicad_mod").write_text(R_0402_MOD, encoding="utf-8")
    (tmp_path / "fp-lib-table").write_text(FP_TABLE, encoding="utf-8")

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

    board_path = tmp_path / "root.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, board_path)
    bak = Path(str(board_path) + ".bak")
    if bak.exists():
        bak.unlink()

    link_a = {
        "Sheetfile": shared_path.name,
        "Sheetname": "BankA",
        "path": f"/{sheet_a_uuid}/",
    }
    link_b = {
        "Sheetfile": shared_path.name,
        "Sheetname": "BankB",
        "path": f"/{sheet_b_uuid}/",
    }
    return {
        "dir": tmp_path,
        "root_path": str(root_path),
        "shared_path": str(shared_path),
        "project_file": str(project_path),
        "board_path": str(board_path),
        "lib_dir": str(lib_dir),
        "fp_lib_table": str(tmp_path / "fp-lib-table"),
        "root_uuid": root_uuid,
        "sheet_a_uuid": sheet_a_uuid,
        "sheet_b_uuid": sheet_b_uuid,
        "real_refs": list(REFS),
        "footprints": dict(FOOTPRINTS),
        "expected_sheet_links": {"R101": link_a, "R201": link_b},
    }


def fake_repeated_export_payload(fx: dict) -> dict:
    """Return a parsed ``kicadsexpr`` export for the repeated-sheet fixture."""
    link_a = fx["expected_sheet_links"]["R101"]
    link_b = fx["expected_sheet_links"]["R201"]

    def info(ref: str, link: dict[str, str]) -> dict[str, str]:
        return {
            "value": "10k",
            "footprint": FOOTPRINTS[ref],
            "sheet_name": link["Sheetname"],
            "sheet_file": link["Sheetfile"],
            "sheet_path": link["path"],
            "sheet_name_path": f"/{link['Sheetname']}/",
        }

    return {
        "components": ["R101", "R201"],
        "nets": [
            {"name": "/BankA/LOCAL", "nodes": [{"ref": "R101", "pin": "1"}]},
            {"name": "/BankB/LOCAL", "nodes": [{"ref": "R201", "pin": "1"}]},
            {
                "name": "GND",
                "nodes": [
                    {"ref": "R101", "pin": "2"},
                    {"ref": "R201", "pin": "2"},
                ],
            },
        ],
        "component_info": {
            "R101": info("R101", link_a),
            "R201": info("R201", link_b),
        },
        "sheets": [
            {
                "number": "1",
                "sheet_path": "/",
                "sheet_name_path": "/",
                "sheet_file": "root.kicad_sch",
            },
            {
                "number": "2",
                "sheet_path": link_a["path"],
                "sheet_name_path": "/BankA/",
                "sheet_file": "shared.kicad_sch",
            },
            {
                "number": "3",
                "sheet_path": link_b["path"],
                "sheet_name_path": "/BankB/",
                "sheet_file": "shared.kicad_sch",
            },
        ],
    }


__all__ = [
    "FOOTPRINTS",
    "REFS",
    "build_repeated_sheet_fixture",
    "fake_repeated_export_payload",
]
