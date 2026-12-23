"""Single-sheet-node hierarchy regression tests for issue #508.

A root schematic with exactly one child sheet symbol exposes ``sch.sheet`` as
a single skip wrapper (not a list).  Planning/apply, wiring planning and
hierarchy netlist extraction must behave the same as with two or more sheet
symbols.
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import uuid

import pytest
import sexpdata

from kcaa.tools.schematic_placement_plan_tools import (
    _sheet_raw_nodes,
    register_schematic_placement_plan_tools,
)
from kcaa.tools.schematic_wiring_plan_tools import register_schematic_wiring_plan_tools
from kcaa.utils.netlist_parser import extract_hierarchy_netlist
from kcaa.utils.skip_compat import safe_schematic
from tests.unit.hierarchy_fixture import PageBuilder, build_hierarchy_fixture


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


_TOOLS: dict | None = None


def _tools() -> dict:
    global _TOOLS
    if _TOOLS is None:
        mock = _MockMCP()
        register_schematic_placement_plan_tools(mock)
        register_schematic_wiring_plan_tools(mock)
        _TOOLS = mock.tools
    return _TOOLS


def _plan_placement(**kwargs):
    return asyncio.run(_tools()["schematic_plan_placement"](**kwargs))


def _apply_placement(**kwargs):
    return asyncio.run(_tools()["schematic_apply_placement_plan"](**kwargs))


def _plan_wiring(**kwargs):
    return asyncio.run(_tools()["schematic_plan_wiring"](**kwargs))


def _tag(node) -> str:
    if isinstance(node, list) and node:
        head = node[0]
        value = getattr(head, "value", None)
        return value() if callable(value) else str(head)
    return ""


def _raw_tree(path: str) -> list:
    return sexpdata.loads(Path(path).read_text(encoding="utf-8"))


def _raw_sheet_nodes(path: str) -> dict[str, list]:
    tree = _raw_tree(path)
    out: dict[str, list] = {}
    for item in tree[1:]:
        if _tag(item) != "sheet":
            continue
        sheet_uuid = None
        for child in item[1:]:
            if _tag(child) == "uuid":
                sheet_uuid = str(child[1])
        if sheet_uuid:
            out[sheet_uuid] = item
    return out


def _sheet_at(node: list) -> tuple[float, float, float]:
    for child in node[1:]:
        if _tag(child) == "at":
            return (
                float(child[1]),
                float(child[2]),
                float(child[3]) if len(child) > 3 else 0.0,
            )
    raise AssertionError("sheet node has no (at ...)")


def _pin_ats(node: list) -> dict[str, tuple[float, float, float]]:
    out: dict[str, tuple[float, float, float]] = {}
    for child in node[1:]:
        if _tag(child) != "pin":
            continue
        at = next((item for item in child[1:] if _tag(item) == "at"), None)
        assert at is not None, child
        out[str(child[1])] = (
            float(at[1]),
            float(at[2]),
            float(at[3]) if len(at) > 3 else 0.0,
        )
    return out


def _strip_at_args(node):
    if not isinstance(node, list):
        return copy.deepcopy(node)
    if _tag(node) == "at":
        return [copy.deepcopy(node[0])]
    return [_strip_at_args(child) for child in node]


def _assert_backup_matches(bak_path: str, before_bytes: bytes) -> None:
    assert bak_path is not None
    assert Path(bak_path).exists()
    assert Path(bak_path).read_bytes() == before_bytes


def _build_single_sheet_fixture(
    tmp_path: Path,
    *,
    wiring: bool = False,
    absolute_sheet_pins: bool = True,
) -> dict:
    """Build a valid root + exactly one child sheet hierarchy."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    root_uuid = str(uuid.uuid4())
    sheet_uuid = str(uuid.uuid4())
    root_path = tmp_path / "root.kicad_sch"
    child_path = tmp_path / "power.kicad_sch"
    project_path = tmp_path / "root.kicad_pro"

    root = PageBuilder(root_path, file_uuid=root_uuid, root_uuid=root_uuid, root_marker=True)
    if wiring:
        root.add_resistor("R1", 40.64, 81.28, group="root_a")
        root.add_resistor("R2", 71.12, 81.28, group="root_a")
        root.add_wire(40.64, 78.74, 71.12, 78.74)
        root.add_label("SIG", 40.64, 78.74, kind="local")
        # Absolute sheet-pin top edge for the sheet below at (111.76, 50.8).
        root.add_label("SIG", 137.16, 50.8, kind="local")
    else:
        root.add_resistor("R1", 40.64, 81.28, group="root_a")
        root.add_resistor("R2", 60.96, 81.28, group="root_a")
        root.add_resistor("RC1", 40.64, 111.76, group="root_b")
        root.add_resistor("R9", 203.2, 152.4)
    root.add_sheet(
        sheet_uuid=sheet_uuid,
        name="Power",
        sheet_file=child_path.name,
        at=(111.76, 50.8),
        size=(50.8, 50.8),
        pins=[("SIG", 25.4, 0.0, 90), ("CROSS", 25.4, 50.8, 270)],
        instance_path=f"/{root_uuid}/{sheet_uuid}",
        page="2",
        absolute_sheet_pins=absolute_sheet_pins,
    )

    child = PageBuilder(child_path, file_uuid=str(uuid.uuid4()), root_uuid=root_uuid)
    child.add_resistor("R10", 40.64, 81.28, group="c1_a")
    child.add_resistor("R11", 60.96, 81.28, group="c1_a")
    if wiring:
        child.add_label("SIG", 40.64, 78.74, kind="hier")
    else:
        child.add_resistor("R12", 40.64, 111.76, group="c1_b")
        child.add_resistor("R13", 60.96, 111.76, group="c1_b")

    root.save()
    child.save()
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
        "project_file": str(project_path),
        "root_uuid": root_uuid,
        "sheet_uuid": sheet_uuid,
        "child_path": str(child_path),
        "child_sheet_path": f"/{root_uuid}/{sheet_uuid}",
    }


def test_single_sheet_placement_plan_includes_sheet_block_and_pages(tmp_path):
    fx = _build_single_sheet_fixture(tmp_path)
    plan = _plan_placement(schematic_path=fx["root_path"])
    assert plan.get("success") is True, plan

    assert plan["parameters"]["sheet_paths"] == [
        f"/{fx['root_uuid']}",
        fx["child_sheet_path"],
    ]
    pages = plan["pages"]
    assert [p["sheet_file"] for p in pages] == ["root.kicad_sch", "power.kicad_sch"]
    assert pages[0]["is_root"] is True and pages[1]["is_root"] is False
    assert pages[0]["sheet_path"] == f"/{fx['root_uuid']}"
    assert pages[1]["sheet_path"] == fx["child_sheet_path"]

    sheet_moves = [m for m in pages[0]["moves"] if m.get("kind") == "sheet_symbol"]
    assert len(sheet_moves) == 1
    move = sheet_moves[0]
    assert move["sheet_uuid"] == fx["sheet_uuid"]
    assert move["key"] == f"SHEET:{fx['sheet_uuid']}"
    assert move["role"] == "sheet_block"
    assert set(move["from"]) == {"x_mm", "y_mm", "rotation_deg"}
    assert set(move["to"]) == {"x_mm", "y_mm", "rotation_deg"}
    assert move["from"] == {"x_mm": 111.76, "y_mm": 50.8, "rotation_deg": 0}
    assert move["to"]["x_mm"] != move["from"]["x_mm"] or (
        move["to"]["y_mm"] != move["from"]["y_mm"]
    )
    assert move["sheet_path"] == f"/{fx['root_uuid']}"
    assert move["sheet_file"] == "root.kicad_sch"
    assert move["target_sheet_file"] == "power.kicad_sch"
    assert "ref" not in move and "unit" not in move
    assert {m["ref"] for m in pages[1]["moves"]} == {"R10", "R11", "R12", "R13"}


def test_single_sheet_placement_apply_sheet_block_override_and_preservation(tmp_path):
    fx = _build_single_sheet_fixture(tmp_path)
    root_path = fx["root_path"]
    child_path = fx["child_path"]
    before_root = Path(root_path).read_bytes()
    before_child = Path(child_path).read_bytes()
    before_tree = _raw_tree(root_path)
    before_sheet = _raw_sheet_nodes(root_path)[fx["sheet_uuid"]]
    before_pins = _pin_ats(before_sheet)
    plan = _plan_placement(schematic_path=root_path)
    assert plan.get("success") is True, plan

    applied = _apply_placement(
        plan_id=plan["plan_id"],
        sheet_blocks=[f"SHEET:{fx['sheet_uuid']}"],
        overrides={f"SHEET:{fx['sheet_uuid']}": {"x_mm": 140.0, "y_mm": 60.0}},
    )
    assert applied.get("success") is True, applied
    assert applied["applied_count"] == 1
    assert applied["schematic_path"] == root_path
    assert set(applied["backup_paths"]) == {f"/{fx['root_uuid']}"}
    assert len(applied["pages"]) == 1
    page = applied["pages"][0]
    assert page["sheet_path"] == f"/{fx['root_uuid']}"
    assert page["sheet_file"] == "root.kicad_sch"
    assert page["applied_count"] == 1
    assert page["fingerprint_before"] != page["fingerprint_after"]
    assert applied["backup_path"] == applied["backup_paths"][f"/{fx['root_uuid']}"]
    _assert_backup_matches(applied["backup_path"], before_root)

    moves = [m for m in applied["moves"] if m.get("kind") == "sheet_symbol"]
    assert len(moves) == 1
    move = moves[0]
    assert move["key"] == f"SHEET:{fx['sheet_uuid']}"
    assert move["role"] == "sheet_block"
    assert move["override_applied"] is True
    assert move["to"] == {"x_mm": 139.7, "y_mm": 59.69, "rotation_deg": 0}
    assert move["sheet_file"] == "root.kicad_sch"
    assert move["target_sheet_file"] == "power.kicad_sch"

    # Child page is untouched; only the root sheet symbol moved.
    assert Path(child_path).read_bytes() == before_child
    assert not Path(child_path + ".bak").exists()
    after_tree = _raw_tree(root_path)
    after_sheet = _raw_sheet_nodes(root_path)[fx["sheet_uuid"]]
    assert _sheet_at(after_sheet) == (139.7, 59.69, 0.0)
    # Size, pin definitions, instances, properties and uuid are unchanged.
    assert _strip_at_args(after_sheet) == _strip_at_args(before_sheet)
    # Absolute sheet pins translate by the same delta as the sheet block.
    delta_x = 139.7 - 111.76
    delta_y = 59.69 - 50.8
    after_pins = _pin_ats(after_sheet)
    assert set(after_pins) == set(before_pins) == {"SIG", "CROSS"}
    for name, (x, y, rot) in before_pins.items():
        ax, ay, arot = after_pins[name]
        assert ax == pytest.approx(x + delta_x, abs=1e-4)
        assert ay == pytest.approx(y + delta_y, abs=1e-4)
        assert arot == rot

    # Every other root top-level node is byte/tree-identical.
    def _other_nodes(tree: list) -> list:
        return [
            child
            for child in tree[1:]
            if not (
                _tag(child) == "sheet"
                and any(
                    _tag(grand) == "uuid" and str(grand[1]) == fx["sheet_uuid"]
                    for grand in child[1:]
                )
            )
        ]

    assert _other_nodes(after_tree) == _other_nodes(before_tree)


def test_single_sheet_placement_apply_sheet_blocks_full_and_selection(tmp_path):
    # Pure sheet_blocks selection without an override uses the planned target.
    fx = _build_single_sheet_fixture(tmp_path / "sheet_only")
    plan = _plan_placement(schematic_path=fx["root_path"])
    assert plan.get("success") is True, plan
    planned_sheet = next(m for m in plan["pages"][0]["moves"] if m.get("kind") == "sheet_symbol")
    before_root = Path(fx["root_path"]).read_bytes()
    before_child = Path(fx["child_path"]).read_bytes()
    applied = _apply_placement(plan_id=plan["plan_id"], sheet_blocks=[fx["sheet_uuid"]])
    assert applied.get("success") is True, applied
    assert applied["applied_count"] == 1
    assert Path(fx["child_path"]).read_bytes() == before_child
    _assert_backup_matches(applied["backup_path"], before_root)
    sheet_after = _raw_sheet_nodes(fx["root_path"])[fx["sheet_uuid"]]
    assert _sheet_at(sheet_after)[:2] == pytest.approx(
        (planned_sheet["to"]["x_mm"], planned_sheet["to"]["y_mm"]), abs=1e-4
    )
    # Re-applying the same plan is stale under #502 semantics.
    after_first = Path(fx["root_path"]).read_bytes()
    again = _apply_placement(plan_id=plan["plan_id"], sheet_blocks=[fx["sheet_uuid"]])
    assert again["reason"] == "stale_plan"
    assert Path(fx["root_path"]).read_bytes() == after_first

    # Full apply moves both pages and reports per-page backups.
    fx_full = _build_single_sheet_fixture(tmp_path / "full")
    plan_full = _plan_placement(schematic_path=fx_full["root_path"])
    assert plan_full.get("success") is True, plan_full
    before_full = {
        path: Path(path).read_bytes() for path in (fx_full["root_path"], fx_full["child_path"])
    }
    full = _apply_placement(plan_id=plan_full["plan_id"])
    assert full.get("success") is True, full
    assert full["applied_count"] == len(full["moves"])
    assert len(full["pages"]) == 2
    assert {p["sheet_path"] for p in full["pages"]} == {
        f"/{fx_full['root_uuid']}",
        fx_full["child_sheet_path"],
    }
    expected_paths = {
        f"/{fx_full['root_uuid']}": fx_full["root_path"],
        fx_full["child_sheet_path"]: fx_full["child_path"],
    }
    for sheet_path, bak_path in full["backup_paths"].items():
        _assert_backup_matches(bak_path, before_full[expected_paths[sheet_path]])
    assert Path(fx_full["root_path"]).read_bytes() != before_full[fx_full["root_path"]]
    assert Path(fx_full["child_path"]).read_bytes() != before_full[fx_full["child_path"]]
    planned_full_sheet = next(
        m for m in plan_full["pages"][0]["moves"] if m.get("kind") == "sheet_symbol"
    )
    sheet_after_full = _raw_sheet_nodes(fx_full["root_path"])[fx_full["sheet_uuid"]]
    assert _sheet_at(sheet_after_full)[:2] == pytest.approx(
        (planned_full_sheet["to"]["x_mm"], planned_full_sheet["to"]["y_mm"]), abs=1e-4
    )

    # refs/units child selection combines with sheet_blocks like the
    # multi-sheet path: only the selected symbol and sheet block move.
    for selector in ({"refs": ["R10"]}, {"units": ["R10.1"]}):
        case = _build_single_sheet_fixture(tmp_path / f"select_{next(iter(selector))}")
        case_plan = _plan_placement(schematic_path=case["root_path"])
        assert case_plan.get("success") is True, case_plan
        res = _apply_placement(
            plan_id=case_plan["plan_id"],
            sheet_blocks=[case["sheet_uuid"]],
            **selector,
        )
        assert res.get("success") is True, res
        assert {
            (m["key"] if m.get("kind") == "sheet_symbol" else f"{m['ref']}.{m['unit']}")
            for m in res["moves"]
        } == {"R10.1", f"SHEET:{case['sheet_uuid']}"}
        assert {p["sheet_path"] for p in res["pages"]} == {
            f"/{case['root_uuid']}",
            case["child_sheet_path"],
        }

    # Child-symbol-only selection leaves the root sheet symbol untouched.
    child_only = _build_single_sheet_fixture(tmp_path / "child_only")
    child_plan = _plan_placement(schematic_path=child_only["root_path"])
    assert child_plan.get("success") is True, child_plan
    root_before = Path(child_only["root_path"]).read_bytes()
    res_child = _apply_placement(
        plan_id=child_plan["plan_id"],
        refs=["R10"],
        sheet_paths=[child_only["child_sheet_path"]],
    )
    assert res_child.get("success") is True, res_child
    assert [p["sheet_path"] for p in res_child["pages"]] == [child_only["child_sheet_path"]]
    assert Path(child_only["root_path"]).read_bytes() == root_before


def test_sheet_raw_nodes_handles_single_wrapper_list_and_empty(tmp_path):
    single = _build_single_sheet_fixture(tmp_path / "single")
    sch = safe_schematic(single["root_path"])
    assert not isinstance(sch.sheet, (list, tuple))
    nodes = _sheet_raw_nodes(sch)
    expected_single = _raw_sheet_nodes(single["root_path"])[single["sheet_uuid"]]
    assert set(nodes) == {single["sheet_uuid"]}
    assert _tag(nodes[single["sheet_uuid"]]) == "sheet"
    assert nodes[single["sheet_uuid"]] == expected_single

    multi = build_hierarchy_fixture(tmp_path / "multi")
    sch_multi = safe_schematic(multi["root_path"])
    assert len(list(sch_multi.sheet)) == 2
    multi_nodes = _sheet_raw_nodes(sch_multi)
    assert set(multi_nodes) == {multi["sheet1_uuid"], multi["sheet2_uuid"]}
    raw_multi = _raw_sheet_nodes(multi["root_path"])
    for uid in multi_nodes:
        assert multi_nodes[uid] == raw_multi[uid]

    # A page with no (sheet ...) nodes (or an explicit None) yields {}.
    empty_root = tmp_path / "empty.kicad_sch"
    builder = PageBuilder(
        empty_root,
        file_uuid=str(uuid.uuid4()),
        root_uuid=str(uuid.uuid4()),
        root_marker=True,
    )
    builder.add_resistor("R1", 20.32, 20.32, group="g")
    builder.save()
    sch_empty = safe_schematic(str(empty_root))
    with pytest.raises(AttributeError):
        _ = sch_empty.sheet
    assert _sheet_raw_nodes(sch_empty) == {}
    assert _sheet_raw_nodes(SimpleNamespace(sheet=None)) == {}

    # A non-list proxy wrapper carrying a raw tree is normalized without error.
    proxy = SimpleNamespace(sheet=SimpleNamespace(_pv=SimpleNamespace(_tree=expected_single)))
    assert _sheet_raw_nodes(proxy) == {single["sheet_uuid"]: expected_single}


def test_single_sheet_wiring_plan_and_hierarchy_netlist_smoke(tmp_path):
    fx = _build_single_sheet_fixture(tmp_path / "wiring", wiring=True)
    plan = _plan_wiring(schematic_path=fx["root_path"], use_power_symbols=False)
    assert plan.get("success") is True, plan
    assert plan["parameters"]["sheet_paths"] == [
        f"/{fx['root_uuid']}",
        fx["child_sheet_path"],
    ]
    assert [p["sheet_file"] for p in plan["pages"]] == ["root.kicad_sch", "power.kicad_sch"]
    root_nets = plan["pages"][0]["nets"]
    assert any(
        fx["sheet_uuid"] in net.get("net", "") and net.get("net", "").endswith("/SIG")
        for net in root_nets
    ), root_nets

    if shutil.which("kicad-cli") is None:
        pytest.skip("kicad-cli not installed")
    netlist = extract_hierarchy_netlist(fx["root_path"])
    assert not netlist.get("error"), netlist
    assert {"R1", "R2", "R10", "R11"} <= set(netlist["components"])
    sheet_files = [entry["sheet_file"] for entry in netlist["sheets"]]
    assert sheet_files == ["root.kicad_sch", "power.kicad_sch"]
