"""Multi-page hierarchical placement/wiring plan and apply tests (issue #502)."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
import shutil
import subprocess

import pytest
import sexpdata

from kcaa.tools import schematic_hierarchy_plan as hierarchy_mod
from kcaa.tools import schematic_placement_plan_tools as placement_mod
from kcaa.tools import schematic_wiring_plan_tools as wiring_mod
from kcaa.tools.schematic_group_tools import _GROUP_PROPERTY, _set_sym_property
from kcaa.tools.schematic_placement_plan_tools import (
    register_schematic_placement_plan_tools,
)
from kcaa.tools.schematic_review_tools import register_schematic_review_tools
from kcaa.tools.schematic_wiring_plan_tools import register_schematic_wiring_plan_tools
from kcaa.utils.schematic_sexp_utils import save_schematic
from kcaa.utils.skip_compat import safe_schematic
from tests.unit.hierarchy_fixture import build_hierarchy_fixture


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


_TOOLS = None


def _tools() -> dict:
    global _TOOLS
    if _TOOLS is None:
        mock = _MockMCP()
        register_schematic_placement_plan_tools(mock)
        register_schematic_review_tools(mock)
        register_schematic_wiring_plan_tools(mock)
        _TOOLS = mock.tools
    return _TOOLS


def _plan_placement(**kwargs):
    return asyncio.run(_tools()["schematic_plan_placement"](**kwargs))


def _apply_placement(**kwargs):
    return asyncio.run(_tools()["schematic_apply_placement_plan"](**kwargs))


def _review_placement(**kwargs):
    return asyncio.run(_tools()["schematic_review_placement"](**kwargs))


def _plan_wiring(**kwargs):
    return asyncio.run(_tools()["schematic_plan_wiring"](**kwargs))


def _apply_wiring(**kwargs):
    return asyncio.run(_tools()["schematic_apply_wiring_plan"](**kwargs))


def _tag(node) -> str:
    if isinstance(node, list) and node:
        head = node[0]
        value = getattr(head, "value", None)
        return value() if callable(value) else str(head)
    return ""


def _raw_sheet_nodes(path: str) -> dict[str, list]:
    tree = sexpdata.loads(Path(path).read_text(encoding="utf-8"))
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


def _without_at(node: list) -> list:
    return [copy.deepcopy(child) for child in node if _tag(child) != "at"]


def _raw_tree(path: str) -> list:
    return sexpdata.loads(Path(path).read_text(encoding="utf-8"))


def _strip_root_sheet_instances(tree: list) -> list:
    return [copy.deepcopy(child) for child in tree[1:] if _tag(child) != "sheet_instances"]


def _kicad_netlist_pin_groups(path: str) -> list[frozenset[tuple[str, str]]]:
    out = Path(path).with_suffix(".netlist.kicadsexpr")
    result = subprocess.run(
        [
            "kicad-cli",
            "sch",
            "export",
            "netlist",
            "--format",
            "kicadsexpr",
            "-o",
            str(out),
            path,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"kicad-cli failed: {result.stdout}\n{result.stderr}")
    tree = sexpdata.loads(out.read_text(encoding="utf-8"))
    groups: list[frozenset[tuple[str, str]]] = []

    def walk(node) -> None:
        if not isinstance(node, list) or not node:
            return
        if _tag(node) == "net":
            pins: set[tuple[str, str]] = set()
            for child in node[1:]:
                if _tag(child) == "node":
                    ref = pin = None
                    for part in child[1:]:
                        if _tag(part) == "ref":
                            ref = str(part[1])
                        elif _tag(part) == "pin":
                            pin = str(part[1])
                    if ref is not None and pin is not None:
                        pins.add((ref, pin))
            if pins:
                groups.append(frozenset(pins))
            return
        for child in node[1:]:
            walk(child)

    walk(tree)
    return groups


def _pin_group_map(groups: list[frozenset[tuple[str, str]]]) -> dict[tuple[str, str], int]:
    out: dict[tuple[str, str], int] = {}
    for idx, group in enumerate(groups):
        for pin in group:
            out[pin] = idx
    return out


def _assert_no_splits_or_unintended_merges(
    before: list[frozenset[tuple[str, str]]],
    after: list[frozenset[tuple[str, str]]],
    allowed_merged_pins: set[tuple[str, str]] | None = None,
) -> None:
    after_map = _pin_group_map(after)
    for group in before:
        after_indices = {after_map[pin] for pin in group if pin in after_map}
        assert len(after_indices) <= 1, (group, after_indices)
    after_groups: dict[int, set[tuple[str, str]]] = {}
    for pin, idx in after_map.items():
        after_groups.setdefault(idx, set()).add(pin)
    before_by_pin = {pin: group for group in before for pin in group}
    for group in after_groups.values():
        before_groups = {before_by_pin[pin] for pin in group if pin in before_by_pin}
        if len(before_groups) <= 1:
            continue
        if allowed_merged_pins is None:
            raise AssertionError(f"unexpected merged pins {sorted(group)}")
        assert group <= allowed_merged_pins, (sorted(group), sorted(allowed_merged_pins))


def _assert_backup_matches(bak_path: str, before_bytes: bytes) -> None:
    assert bak_path is not None
    assert Path(bak_path).exists()
    assert Path(bak_path).read_bytes() == before_bytes


def _copy_hierarchy_fixture(fx: dict, dest: Path) -> dict:
    shutil.copytree(fx["dir"], dest)
    copied = dict(fx)
    copied["dir"] = dest
    for key in ("root_path", "project_file", "child1_path", "child2_path", "nested_path"):
        if fx.get(key):
            copied[key] = str(dest / Path(fx[key]).name)
    return copied


def _strip_at_args(node):
    if not isinstance(node, list):
        return copy.deepcopy(node)
    if _tag(node) == "at":
        return [copy.deepcopy(node[0])]
    return [_strip_at_args(child) for child in node]


def _raw_symbol_ats(path: str) -> dict[str, tuple[float, float, float]]:
    tree = _raw_tree(path)
    result: dict[str, tuple[float, float, float]] = {}
    for item in tree[1:]:
        if _tag(item) != "symbol":
            continue
        ref = None
        at = None
        for child in item[1:]:
            if _tag(child) == "property" and len(child) > 2 and str(child[1]) == "Reference":
                ref = str(child[2])
            elif _tag(child) == "at":
                at = (float(child[1]), float(child[2]), float(child[3]))
        if ref is not None and at is not None:
            result[ref] = at
    return result


def _append_wire(sch, x1: float, y1: float, x2: float, y2: float, uid: str) -> None:
    sym = sexpdata.Symbol
    sch.new_from_list(
        [
            sym("wire"),
            [sym("pts"), [sym("xy"), x1, y1], [sym("xy"), x2, y2]],
            [sym("stroke"), [sym("width"), 0], [sym("type"), sym("default")]],
            [sym("uuid"), uid],
        ]
    )


def _append_label(sch, text: str, x: float, y: float, uid: str, *, kind: str = "local") -> None:
    sym = sexpdata.Symbol
    tag = {
        "local": "label",
        "global": "global_label",
        "hier": "hierarchical_label",
    }[kind]
    node: list = [sym(tag), text]
    if kind in ("global", "hier"):
        node.append([sym("shape"), sym("input")])
    node.append([sym("at"), x, y, 0])
    node.append([sym("effects"), [sym("font"), [sym("size"), 1.27, 1.27]]])
    node.append([sym("uuid"), uid])
    sch.new_from_list(node)


def _sheet_pin_from_node(node: list):
    page = hierarchy_mod.PageInfo(
        sheet_path="/fixture-root",
        sheet_file="root.kicad_sch",
        sheet_name="Root",
        is_root=True,
        depth=0,
        abs_path=str(Path(__file__).parent / "fixtures" / "virtual.kicad_sch"),
        fingerprint="0" * 64,
        text="",
        tree=[],
    )
    sheet = hierarchy_mod._parse_sheet_symbol(node, page, str(Path(__file__).parent / "fixtures"))
    assert sheet is not None
    return sheet


# ---------------------------------------------------------------------------
# Placement: plan
# ---------------------------------------------------------------------------


def test_multipage_placement_plan_structure_and_child_input(tmp_path):
    fx = build_hierarchy_fixture(tmp_path)
    first = _plan_placement(schematic_path=fx["root_path"])
    second = _plan_placement(schematic_path=fx["root_path"])
    assert first.get("success") is True, first
    assert first == second

    assert {"pages", "moves", "groups", "ungrouped", "violations", "metrics"} <= set(first)
    assert first["parameters"]["sheet_paths"] == [
        f"/{fx['root_uuid']}",
        fx["child1_sheet_path"],
        fx["child2_sheet_path"],
    ]
    assert first["metrics"]["page_count"] == 3
    assert set(first["metrics"]["per_page"]) == set(first["parameters"]["sheet_paths"])

    pages = first["pages"]
    assert [p["sheet_file"] for p in pages] == [
        "root.kicad_sch",
        "power.kicad_sch",
        "amp.kicad_sch",
    ]
    assert pages[0]["is_root"] is True and pages[1]["is_root"] is False
    assert all(len(p["fingerprint"]) == 64 for p in pages)
    assert all("moves" in p and "groups" in p for p in pages)

    root_moves = pages[0]["moves"]
    sheet_moves = [m for m in root_moves if m.get("kind") == "sheet_symbol"]
    assert {m["sheet_uuid"] for m in sheet_moves} == {fx["sheet1_uuid"], fx["sheet2_uuid"]}
    for move in sheet_moves:
        assert move["role"] == "sheet_block"
        assert move["key"] == f"SHEET:{move['sheet_uuid']}"
        assert "ref" not in move and "unit" not in move
        assert set(move["from"]) == {"x_mm", "y_mm", "rotation_deg"}
        assert set(move["to"]) == {"x_mm", "y_mm", "rotation_deg"}
        assert move["sheet_path"] == f"/{fx['root_uuid']}"
        assert move["sheet_file"] == "root.kicad_sch"
        assert move["target_sheet_file"] in ("power.kicad_sch", "amp.kicad_sch")
    root_symbol_refs = {m["ref"] for m in root_moves if "ref" in m}
    assert root_symbol_refs == {"R1", "R2", "RC1"}
    assert not ({"R10", "R20"} & root_symbol_refs)

    child1_refs = {m["ref"] for m in pages[1]["moves"]}
    child2_refs = {m["ref"] for m in pages[2]["moves"]}
    assert child1_refs == {"R10", "R11", "R12", "R13"}
    assert child2_refs == {"R20", "R21", "R22", "R23"}
    for page in pages:
        for move in page["moves"]:
            assert move["sheet_path"] == page["sheet_path"]
            assert move["sheet_file"] == page["sheet_file"]
    for move in first["moves"]:
        assert "sheet_path" in move and "sheet_file" in move

    # Sheet blocks participate in groups and are reported as sheet_symbol members.
    sheet_group_members = [
        member
        for group in pages[0]["groups"]
        for row in group.get("rows", [])
        for member in row.get("members", [])
        if member.get("kind") == "sheet_symbol"
    ]
    assert sheet_group_members
    assert all(
        "key" in member and member["key"].startswith("SHEET:") for member in sheet_group_members
    )

    from_child = _plan_placement(schematic_path=fx["child1_path"])
    assert from_child.get("success") is True, from_child
    assert from_child["plan_id"] == first["plan_id"]
    assert from_child["fingerprint"] == first["fingerprint"]
    assert from_child["pages"] == first["pages"]
    assert from_child["moves"] == first["moves"]


@pytest.mark.parametrize(
    ("sheet_groups", "expected_group"),
    [
        ((None, None), "__ungrouped__"),
        (("root_sheets", "root_sheets"), "root_sheets"),
    ],
)
def test_multipage_placement_predicted_review_matches_sheet_review_identity(
    tmp_path, sheet_groups, expected_group
):
    fx = build_hierarchy_fixture(
        tmp_path,
        sheet1_group=sheet_groups[0],
        sheet2_group=sheet_groups[1],
    )
    plan = _plan_placement(schematic_path=fx["root_path"])
    assert plan.get("success") is True, plan
    root_predicted = plan["pages"][0]["predicted_review"]
    sheet_refs = sorted([f"#SHEET_{fx['sheet1_uuid']}", f"#SHEET_{fx['sheet2_uuid']}"])
    sheet_baselines = [
        item for item in root_predicted["alignment_baselines"] if item.get("kind") == "sheet_symbol"
    ]
    assert sheet_baselines == [
        {
            "axis": "row",
            "group": expected_group,
            "coordinate_mm": 10.16,
            "refs": sheet_refs,
            "kind": "sheet_symbol",
            "sheet_path": f"/{fx['root_uuid']}",
            "sheet_file": "root.kicad_sch",
        }
    ]
    assert not any(ref.startswith("SHEET:") for item in sheet_baselines for ref in item["refs"])

    applied = _apply_placement(plan_id=plan["plan_id"])
    assert applied.get("success") is True, applied
    review = _review_placement(schematic_path=fx["root_path"])
    assert review.get("success") is True, review
    review_by_path = {sheet["sheet_path"]: sheet["metrics"] for sheet in review["sheets"]}
    for page in plan["pages"]:
        predicted = page["predicted_review"]
        actual = review_by_path[page["sheet_path"]]
        assert predicted["alignment_baselines"] == actual["alignment_baselines"]
        assert predicted["alignment_deviations"] == actual["alignment_deviations"]
        assert predicted["alignment_violations"] == actual["alignment_violations"]
        assert predicted["alignment_max_deviation_mm"] == actual["alignment_max_deviation_mm"]
        assert predicted["clean"] is (actual["alignment_violations"] == 0)
    root_actual = review_by_path[plan["pages"][0]["sheet_path"]]
    assert any(
        item.get("kind") == "sheet_symbol"
        and item["group"] == expected_group
        and item["refs"] == sheet_refs
        for item in root_actual["alignment_baselines"]
    )
    assert (
        plan["predicted_review"]["alignment_baselines"] == review["metrics"]["alignment_baselines"]
    )
    assert (
        plan["predicted_review"]["alignment_deviations"]
        == review["metrics"]["alignment_deviations"]
    )
    assert (
        plan["predicted_review"]["alignment_violations"]
        == review["metrics"]["alignment_violations"]
    )
    assert (
        plan["predicted_review"]["alignment_max_deviation_mm"]
        == review["metrics"]["alignment_max_deviation_mm"]
    )


def test_predicted_review_normalizes_sheet_deviation_identity(tmp_path):
    fx = build_hierarchy_fixture(
        tmp_path,
        sheet1_group="root_sheets",
        sheet2_group="root_sheets",
    )
    pages, error = hierarchy_mod._collect_pages(fx["root_path"], fx["root_uuid"])
    assert error is None and pages
    units = sorted(
        placement_mod._collect_sheet_units(pages[0]),
        key=lambda unit: str(unit.sheet_uuid),
    )
    assert len(units) == 2
    first, second = units
    positions = {
        first.key: (100.0, 50.8, 0),
        second.key: (160.0, 52.07, 0),
    }
    bboxes = {unit.key: placement_mod._world_bbox_at(unit, *positions[unit.key]) for unit in units}

    predicted = placement_mod._predicted_alignment_review(units, bboxes, positions)

    first_ref = f"#SHEET_{first.sheet_uuid}"
    assert predicted["clean"] is False
    assert predicted["alignment_violations"] == 1
    assert predicted["alignment_max_deviation_mm"] == 1.27
    assert predicted["alignment_deviations"] == [
        {
            "rule": "alignment_violation",
            "type": "alignment_violation",
            "group": "root_sheets",
            "axis": "row",
            "ref": first_ref,
            "unit": 1,
            "baseline_mm": 50.8,
            "reference_mm": 52.07,
            "deviation_mm": 1.27,
            "x_mm": 100.0,
            "y_mm": 50.8,
            "message": f"{first_ref} unit 1 breaks root_sheets row baseline by 1.2700 mm",
            "kind": "sheet_symbol",
        }
    ]
    assert predicted["alignment_baselines"] == [
        {
            "axis": "row",
            "group": "root_sheets",
            "coordinate_mm": 52.07,
            "refs": sorted([first_ref, f"#SHEET_{second.sheet_uuid}"]),
            "kind": "sheet_symbol",
        }
    ]


def test_multipage_placement_grandchild_project_uuid_and_errors(tmp_path):
    root_uuid = "11111111-2222-3333-4444-555555555555"
    file_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    fx = build_hierarchy_fixture(
        tmp_path, grandchild=True, root_uuid=root_uuid, root_file_uuid=file_uuid
    )
    plan = _plan_placement(schematic_path=fx["root_path"])
    assert plan.get("success") is True, plan
    assert plan["parameters"]["sheet_paths"] == [
        f"/{root_uuid}",
        fx["child1_sheet_path"],
        fx["nested_sheet_path"],
        fx["child2_sheet_path"],
    ]
    assert [p["sheet_file"] for p in plan["pages"]] == [
        "root.kicad_sch",
        "power.kicad_sch",
        "nested.kicad_sch",
        "amp.kicad_sch",
    ]

    # Project file change alters both fingerprint and plan_id.
    proj = Path(fx["project_file"])
    before_plan_id = plan["plan_id"]
    proj.write_text(proj.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    changed = _plan_placement(schematic_path=fx["root_path"])
    assert changed.get("success") is True, changed
    assert changed["fingerprint"] != plan["fingerprint"]
    assert changed["plan_id"] != before_plan_id

    # Missing child file is an explicit unsupported hierarchy error.
    Path(fx["nested_path"]).unlink()
    missing = _plan_placement(schematic_path=fx["root_path"])
    assert missing["reason"] == "unsupported"
    assert missing["hierarchy_error"] == "missing_file"

    # A cycle (child referencing the root) is rejected explicitly.
    fx2 = build_hierarchy_fixture(tmp_path / "cycle")
    root_sheet = _raw_sheet_nodes(fx2["root_path"])[fx2["sheet1_uuid"]]
    assert root_sheet is not None
    cycle_dir = tmp_path / "cycle2"
    shutil.copytree(fx2["dir"], cycle_dir)
    child = safe_schematic(str(cycle_dir / "power.kicad_sch"))
    child.new_from_list(
        [
            sexpdata.Symbol("sheet"),
            [sexpdata.Symbol("at"), 180.0, 20.0],
            [sexpdata.Symbol("size"), 50.8, 50.8],
            [
                sexpdata.Symbol("stroke"),
                [sexpdata.Symbol("width"), 0],
                [sexpdata.Symbol("type"), sexpdata.Symbol("dash")],
            ],
            [sexpdata.Symbol("fill"), [sexpdata.Symbol("type"), sexpdata.Symbol("none")]],
            [sexpdata.Symbol("uuid"), "99999999-9999-9999-9999-999999999999"],
            [
                sexpdata.Symbol("property"),
                "Sheetname",
                "Loop",
                [sexpdata.Symbol("at"), 0, 0, 0],
            ],
            [
                sexpdata.Symbol("property"),
                "Sheetfile",
                "root.kicad_sch",
                [sexpdata.Symbol("at"), 0, 0, 0],
            ],
            [
                sexpdata.Symbol("instances"),
                [
                    sexpdata.Symbol("project"),
                    "proj",
                    [
                        sexpdata.Symbol("path"),
                        f"/{fx2['root_uuid']}/{fx2['sheet1_uuid']}/99999999-9999-9999-9999-999999999999",
                        [sexpdata.Symbol("page"), "2"],
                    ],
                ],
            ],
        ]
    )
    save_schematic(str(cycle_dir / "power.kicad_sch"), child)
    cycle_plan = _plan_placement(schematic_path=str(cycle_dir / "root.kicad_sch"))
    assert cycle_plan["reason"] == "unsupported"
    assert cycle_plan["hierarchy_error"] == "hierarchy_cycle"


# ---------------------------------------------------------------------------
# Placement: apply
# ---------------------------------------------------------------------------


def test_multipage_placement_apply_sheet_blocks_and_metadata(tmp_path):
    fx = build_hierarchy_fixture(tmp_path)
    plan = _plan_placement(schematic_path=fx["root_path"])
    assert plan.get("success") is True, plan
    root_path = fx["root_path"]
    before_root = Path(root_path).read_bytes()
    before_child1 = Path(fx["child1_path"]).read_bytes()
    before_child2 = Path(fx["child2_path"]).read_bytes()
    before_sheets = _raw_sheet_nodes(root_path)

    applied = _apply_placement(plan_id=plan["plan_id"], sheet_blocks=[fx["sheet1_uuid"]])
    assert applied.get("success") is True, applied
    assert applied["applied_count"] == 1
    assert applied["schematic_path"] == fx["root_path"]
    assert list(applied["backup_paths"]) == [f"/{fx['root_uuid']}"]
    assert applied["pages"][0]["sheet_path"] == f"/{fx['root_uuid']}"
    assert applied["pages"][0]["sheet_file"] == "root.kicad_sch"
    assert applied["pages"][0]["applied_count"] == 1
    _assert_backup_matches(applied["backup_path"], before_root)
    assert Path(fx["child1_path"]).read_bytes() == before_child1
    assert Path(fx["child2_path"]).read_bytes() == before_child2

    after_sheets = _raw_sheet_nodes(root_path)
    sheet1 = after_sheets[fx["sheet1_uuid"]]
    sheet2 = after_sheets[fx["sheet2_uuid"]]
    assert _sheet_at(sheet1) != _sheet_at(before_sheets[fx["sheet1_uuid"]])
    assert _sheet_at(sheet2) == _sheet_at(before_sheets[fx["sheet2_uuid"]])
    assert _without_at(sheet1) == _without_at(before_sheets[fx["sheet1_uuid"]])
    assert _without_at(sheet2) == _without_at(before_sheets[fx["sheet2_uuid"]])

    # A new plan selecting only child2's page writes only amp.kicad_sch.
    plan2 = _plan_placement(schematic_path=fx["root_path"])
    assert plan2["success"] is True, plan2
    before_root2 = Path(root_path).read_bytes()
    before_child1_2 = Path(fx["child1_path"]).read_bytes()
    before_child2_2 = Path(fx["child2_path"]).read_bytes()
    applied_page = _apply_placement(plan_id=plan2["plan_id"], sheet_paths=[fx["child2_sheet_path"]])
    assert applied_page.get("success") is True, applied_page
    assert [p["sheet_path"] for p in applied_page["pages"]] == [fx["child2_sheet_path"]]
    assert applied_page["applied_count"] == len(applied_page["moves"])
    assert applied_page["moves"]
    _assert_backup_matches(applied_page["backup_path"], before_child2_2)
    assert Path(root_path).read_bytes() == before_root2
    assert Path(fx["child1_path"]).read_bytes() == before_child1_2
    assert Path(fx["child2_path"]).read_bytes() != before_child2_2

    # Full apply includes every page with per-page backup + fingerprints.
    plan3 = _plan_placement(schematic_path=fx["root_path"])
    assert plan3["success"] is True, plan3
    before_full_tree = _raw_tree(root_path)
    before = {p: Path(p).read_bytes() for p in (root_path, fx["child1_path"], fx["child2_path"])}
    full = _apply_placement(plan_id=plan3["plan_id"])
    assert full.get("success") is True, full
    assert len(full["pages"]) == 3
    assert full["applied_count"] == len(full["moves"])
    for page_entry in full["pages"]:
        assert set(page_entry) >= {
            "sheet_path",
            "sheet_file",
            "applied_count",
            "moves",
            "backup_path",
            "fingerprint_before",
            "fingerprint_after",
        }
    for path_str, page_entry in zip(
        (root_path, fx["child1_path"], fx["child2_path"]), full["pages"]
    ):
        _assert_backup_matches(page_entry["backup_path"], before[path_str])
    after_tree = _raw_tree(root_path)
    assert [_tag(node) for node in after_tree[1:]] == [_tag(node) for node in before_full_tree[1:]]
    root_page = next(page for page in full["pages"] if page["sheet_path"] == f"/{fx['root_uuid']}")
    root_symbol_moves = [move for move in root_page["moves"] if "ref" in move]
    assert root_symbol_moves
    after_ats = _raw_symbol_ats(root_path)
    for move in root_symbol_moves:
        assert after_ats[move["ref"]][:2] == (
            move["to"]["x_mm"],
            move["to"]["y_mm"],
        )


def test_multipage_placement_apply_sheet_paths_sheet_blocks_overrides_and_rejections(tmp_path):
    fx = build_hierarchy_fixture(tmp_path)
    paths = [fx["root_path"], fx["child1_path"], fx["child2_path"]]
    before = {p: Path(p).read_bytes() for p in paths}
    plan = _plan_placement(schematic_path=fx["root_path"])
    assert plan["success"] is True, plan

    # Invalid selectors write nothing.
    for kwargs in (
        {"sheet_paths": []},
        {"sheet_paths": ["/no/such/sheet"]},
        {"sheet_blocks": []},
        {"sheet_blocks": ["SHEET:missing"]},
        {"sheet_blocks": [fx["sheet1_uuid"], f"SHEET:{fx['sheet1_uuid']}"]},
        {"refs": ["NOPE"]},
        {
            "sheet_blocks": [fx["sheet1_uuid"]],
            "overrides": {f"SHEET:{fx['sheet1_uuid']}": {"rotation_deg": 90}},
        },
        {
            "sheet_blocks": [fx["sheet1_uuid"]],
            "overrides": {fx["sheet1_uuid"]: {"x_mm": 177.8}},
        },
        {
            "sheet_blocks": [fx["sheet1_uuid"]],
            "overrides": {"SHEET:missing": {"x_mm": 177.8}},
        },
    ):
        res = _apply_placement(plan_id=plan["plan_id"], **kwargs)
        assert res.get("reason") == "invalid_argument", (kwargs, res)
        for p in paths:
            assert Path(p).read_bytes() == before[p]
            assert not Path(p + ".bak").exists()

    # Translation override on a sheet block works with normalized uuid key.
    res = _apply_placement(
        plan_id=plan["plan_id"],
        sheet_blocks=[fx["sheet1_uuid"]],
        overrides={f"SHEET:{fx['sheet1_uuid']}": {"x_mm": 177.8, "y_mm": 63.5}},
    )
    assert res.get("success") is True, res
    assert res["applied_count"] == 1
    sheet1_after = _raw_sheet_nodes(fx["root_path"])[fx["sheet1_uuid"]]
    assert _sheet_at(sheet1_after)[:2] == (177.8, 63.5)
    assert _sheet_at(sheet1_after)[2] == 0.0
    assert Path(fx["child1_path"]).read_bytes() == before[fx["child1_path"]]
    assert Path(fx["child2_path"]).read_bytes() == before[fx["child2_path"]]

    # Explicit empty sheet_paths with valid sheet_blocks still rejected.
    plan2 = _plan_placement(schematic_path=fx["root_path"])
    res2 = _apply_placement(
        plan_id=plan2["plan_id"], sheet_paths=[], sheet_blocks=[fx["sheet1_uuid"]]
    )
    assert res2["reason"] == "invalid_argument"


def test_multipage_placement_wired_stale_legality_and_rollback(tmp_path, monkeypatch):
    fx = build_hierarchy_fixture(tmp_path)
    root_path = fx["root_path"]
    child1_path = fx["child1_path"]
    child2_path = fx["child2_path"]

    # Wired sheet-pin blocks moving only sheet blocks; nothing written.
    sch = safe_schematic(root_path)
    sch.new_from_list(
        [
            sexpdata.Symbol("wire"),
            [
                sexpdata.Symbol("pts"),
                [sexpdata.Symbol("xy"), 137.16, 50.8],
                [sexpdata.Symbol("xy"), 137.16, 40.64],
            ],
            [
                sexpdata.Symbol("stroke"),
                [sexpdata.Symbol("width"), 0],
                [sexpdata.Symbol("type"), sexpdata.Symbol("default")],
            ],
            [sexpdata.Symbol("uuid"), "22222222-2222-2222-2222-222222222222"],
        ]
    )
    save_schematic(root_path, sch)
    Path(root_path + ".bak").unlink(missing_ok=True)
    plan_wired = _plan_placement(schematic_path=root_path)
    assert plan_wired.get("success") is True, plan_wired
    before_wired = {p: Path(p).read_bytes() for p in (root_path, child1_path, child2_path)}
    wired = _apply_placement(plan_id=plan_wired["plan_id"], sheet_blocks=[fx["sheet1_uuid"]])
    assert wired["reason"] == "wired_symbols", wired
    assert wired.get("wired_symbols")
    for p in before_wired:
        assert Path(p).read_bytes() == before_wired[p]
        assert not Path(p + ".bak").exists()

    # Out-of-page override triggers legality_failed without writing.
    fx_legal = build_hierarchy_fixture(tmp_path / "legal")
    plan_legal = _plan_placement(schematic_path=fx_legal["root_path"])
    assert plan_legal.get("success") is True, plan_legal
    legal_before = {
        p: Path(p).read_bytes()
        for p in (fx_legal["root_path"], fx_legal["child1_path"], fx_legal["child2_path"])
    }
    legal = _apply_placement(
        plan_id=plan_legal["plan_id"],
        sheet_blocks=[fx_legal["sheet1_uuid"]],
        overrides={f"SHEET:{fx_legal['sheet1_uuid']}": {"x_mm": 1000.0, "y_mm": 1000.0}},
    )
    assert legal["reason"] == "legality_failed", legal
    for p, data in legal_before.items():
        assert Path(p).read_bytes() == data
        assert not Path(p + ".bak").exists()

    # Stale child file and stale project file reject both pages.
    fx2 = build_hierarchy_fixture(tmp_path / "stale")
    plan_stale = _plan_placement(schematic_path=fx2["root_path"])
    assert plan_stale.get("success") is True, plan_stale
    before_stale = {
        p: Path(p).read_bytes() for p in (fx2["root_path"], fx2["child1_path"], fx2["child2_path"])
    }
    Path(fx2["child2_path"]).write_bytes(Path(fx2["child2_path"]).read_bytes() + b"\n")
    stale = _apply_placement(plan_id=plan_stale["plan_id"])
    assert stale["reason"] == "stale_plan"
    for p, data in before_stale.items():
        if p != fx2["child2_path"]:
            assert Path(p).read_bytes() == data
        assert not Path(p + ".bak").exists()

    fx3 = build_hierarchy_fixture(tmp_path / "stale_pro")
    plan_pro = _plan_placement(schematic_path=fx3["root_path"])
    assert plan_pro.get("success") is True, plan_pro
    proj = Path(fx3["project_file"])
    proj.write_text(proj.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    before_pro = {
        p: Path(p).read_bytes() for p in (fx3["root_path"], fx3["child1_path"], fx3["child2_path"])
    }
    stale_pro = _apply_placement(plan_id=plan_pro["plan_id"])
    assert stale_pro["reason"] == "stale_plan"
    for p, data in before_pro.items():
        assert Path(p).read_bytes() == data
        assert not Path(p + ".bak").exists()

    # Multi-file write failure rolls back pages already written and their .bak.
    fx4 = build_hierarchy_fixture(tmp_path / "rollback")
    rollback_paths = (fx4["root_path"], fx4["child1_path"], fx4["child2_path"])
    before_rb = {p: Path(p).read_bytes() for p in rollback_paths}
    plan_rb = _plan_placement(schematic_path=fx4["root_path"])
    assert plan_rb.get("success") is True, plan_rb
    calls = {"n": 0}
    original_save = placement_mod.save_schematic

    def failing_save(path, sch):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated second-page failure")
        return original_save(path, sch)

    monkeypatch.setattr(placement_mod, "save_schematic", failing_save)
    failed = _apply_placement(plan_id=plan_rb["plan_id"])
    assert failed["reason"] == "write_failed", failed
    assert failed["rolled_back"]
    assert failed["pages_written"]
    assert set(failed["rolled_back"]) | set(failed["pages_written"])
    for p in rollback_paths:
        assert Path(p).read_bytes() == before_rb[p]
        assert not Path(p + ".bak").exists()


# ---------------------------------------------------------------------------
# Wiring: plan
# ---------------------------------------------------------------------------


def test_multipage_wiring_plan_structure_names_and_unresolved(tmp_path):
    fx = build_hierarchy_fixture(tmp_path, wiring=True)
    first = _plan_wiring(schematic_path=fx["root_path"], use_power_symbols=False)
    second = _plan_wiring(schematic_path=fx["root_path"], use_power_symbols=False)
    assert first.get("success") is True, first
    assert first == second
    assert first["plan_id"] == second["plan_id"]
    assert "unresolved" in first and "pages" in first
    assert first["parameters"]["sheet_paths"] == [
        f"/{fx['root_uuid']}",
        fx["child1_sheet_path"],
        fx["child2_sheet_path"],
    ]
    assert first["metrics"]["unresolved_count"] == len(first["unresolved"]) == 2

    local_nets = [net for net in first["nets"] if net["scope"] == "local" and "LOCAL" in net["net"]]
    assert len(local_nets) == 2
    assert {net["sheet_paths"][0] for net in local_nets} == {
        fx["child1_sheet_path"],
        fx["child2_sheet_path"],
    }
    local_refs = [sorted(p["ref"] for p in net["pins"]) for net in local_nets]
    assert ["R14"] in local_refs
    assert ["R20", "R21"] in local_refs
    assert len({net["net"] for net in local_nets}) == 2

    sig_net = next(net for net in first["nets"] if net["scope"] == "hierarchical")
    assert [p["ref"] for p in sig_net["pins"]] == ["R1", "R16"]
    assert {p["sheet_path"] for p in sig_net["pins"]} == {
        f"/{fx['root_uuid']}",
        fx["child1_sheet_path"],
    }
    gx_net = next(net for net in first["nets"] if net["net"] == "GX")
    assert gx_net["scope"] == "global"
    assert {p["ref"] for p in gx_net["pins"]} == {"R2", "R13"}

    vcc_net = next(net for net in first["nets"] if net["net"] == "VCC")
    assert vcc_net["scope"] == "power"
    assert vcc_net["segments"] and vcc_net["junctions"]
    assert all(seg["sheet_path"] == fx["child1_sheet_path"] for seg in vcc_net["segments"])
    assert all(seg["sheet_file"] == "power.kicad_sch" for seg in vcc_net["segments"])

    cross_net = next(net for net in first["nets"] if "CROSS" in net["net"])
    assert cross_net["segments"] == [] and cross_net["labels"] == []
    assert len(cross_net["unresolved"]) == 2
    assert {entry["reason"] for entry in cross_net["unresolved"]} == {
        "cross_page_requires_global_label"
    }
    assert {entry["sheet_path"] for entry in first["unresolved"]} == {
        f"/{fx['root_uuid']}",
        fx["child1_sheet_path"],
    }
    for entry in first["unresolved"]:
        assert set(entry) >= {
            "net",
            "name",
            "sheet_path",
            "sheet_file",
            "pins",
            "reason",
            "detail",
            "sheet_pin",
        }
        assert entry["sheet_pin"] == "CROSS"

    assert set(first["pages"][0]) >= {"sheet_path", "sheet_file", "nets"}
    page_net_fields = {
        "pins",
        "spans",
        "edges",
        "segments",
        "junctions",
        "labels",
        "skipped",
        "conflicts",
        "unresolved",
    }
    for net in first["nets"]:
        assert page_net_fields <= set(net)
        assert net["pages"]
        for block in net["pages"]:
            assert block["sheet_path"] and block["sheet_file"]
            assert page_net_fields <= set(block)


def test_multipage_wiring_unresolved_variants_and_bus(tmp_path):
    # Missing hierarchical label on a connected parent pin.
    fx_missing = build_hierarchy_fixture(tmp_path / "missing_hier", wiring=True, missing_hier=True)
    plan = _plan_wiring(schematic_path=fx_missing["root_path"], use_power_symbols=False)
    assert plan.get("success") is True, plan
    reasons = {entry["reason"] for entry in plan["unresolved"]}
    assert "missing_hierarchical_label" in reasons
    missing_entries = [
        entry for entry in plan["unresolved"] if entry["reason"] == "missing_hierarchical_label"
    ]
    assert all(entry["sheet_pin"] == "SIG" for entry in missing_entries)
    assert not any(
        label.get("label_type") == "hierarchical"
        for net in plan["nets"]
        for label in net.get("labels", [])
    )

    # Orphan hierarchical label without a matching parent sheet pin.
    fx_orphan = build_hierarchy_fixture(tmp_path / "orphan_hier", wiring=True, orphan_hier=True)
    plan_orphan = _plan_wiring(schematic_path=fx_orphan["root_path"], use_power_symbols=False)
    assert plan_orphan.get("success") is True, plan_orphan
    orphan_entries = [
        entry for entry in plan_orphan["unresolved"] if entry["reason"] == "missing_sheet_pin"
    ]
    assert orphan_entries
    assert any(entry["sheet_pin"] == "ORPHAN" for entry in orphan_entries)
    # No new sheet pin or sheet symbol is generated in the plan.
    tree = _raw_tree(fx_orphan["root_path"])
    assert not any(_tag(child) == "sheet" and "ORPHAN" in str(child) for child in tree[1:])

    # Parent sheet pin connected nowhere.
    fx_parent = build_hierarchy_fixture(
        tmp_path / "parent_unconn", wiring=True, parent_connect=False
    )
    plan_parent = _plan_wiring(schematic_path=fx_parent["root_path"], use_power_symbols=False)
    assert plan_parent.get("success") is True, plan_parent
    assert any(entry["reason"] == "parent_pin_unconnected" for entry in plan_parent["unresolved"])

    # Bus objects remain unsupported.
    fx_bus = build_hierarchy_fixture(tmp_path / "bus", wiring=True)
    sch = safe_schematic(fx_bus["root_path"])
    sch.new_from_list(
        [
            sexpdata.Symbol("bus"),
            [
                sexpdata.Symbol("pts"),
                [sexpdata.Symbol("xy"), 20.32, 20.32],
                [sexpdata.Symbol("xy"), 40.64, 20.32],
            ],
            [
                sexpdata.Symbol("stroke"),
                [sexpdata.Symbol("width"), 0],
                [sexpdata.Symbol("type"), sexpdata.Symbol("default")],
            ],
            [sexpdata.Symbol("uuid"), "33333333-3333-3333-3333-333333333333"],
        ]
    )
    save_schematic(fx_bus["root_path"], sch)
    Path(fx_bus["root_path"] + ".bak").unlink(missing_ok=True)
    bus_plan = _plan_wiring(schematic_path=fx_bus["root_path"])
    assert bus_plan["reason"] == "unsupported"


def test_multipage_wiring_sheet_block_obstacle_and_single_page_payload(tmp_path):
    fx = build_hierarchy_fixture(tmp_path, wiring=True, obstacle_net=True)
    plan = _plan_wiring(
        schematic_path=fx["root_path"],
        nets=["RAIL"],
        use_power_symbols=False,
    )
    assert plan.get("success") is True, plan
    rail = next(net for net in plan["nets"] if net["net"] == "RAIL")
    assert rail["segments"]
    # Sheet block bbox is (111.76,50.8)-(162.56,101.6); no segment may enter it.
    sheet_bbox = wiring_mod.BBox(111.76, 50.8, 162.56, 101.6)
    assert wiring_mod._segment_enters_bbox_open(88.9, 86.36, 203.2, 86.36, sheet_bbox)
    for seg in rail["segments"]:
        assert not wiring_mod._segment_enters_bbox_open(
            float(seg["x1"]),
            float(seg["y1"]),
            float(seg["x2"]),
            float(seg["y2"]),
            sheet_bbox,
        ), seg

    # Single-page payload stays on the old key set (no unresolved/pages).
    single = tmp_path / "single"
    single.mkdir()
    src = Path(__file__).parent / "fixtures" / "tools_test.kicad_sch"
    path = single / "single.kicad_sch"
    shutil.copy(src, path)
    single_plan = _plan_wiring(schematic_path=str(path))
    assert single_plan.get("success") is True, single_plan
    assert "unresolved" not in single_plan
    assert "pages" not in single_plan
    placement_plan = _plan_placement(schematic_path=str(path))
    assert placement_plan.get("success") is True, placement_plan
    assert "pages" not in placement_plan
    assert "sheet_paths" not in placement_plan["parameters"]


# ---------------------------------------------------------------------------
# Wiring: apply
# ---------------------------------------------------------------------------


def test_multipage_wiring_apply_global_labels_and_netlist(tmp_path):
    if shutil.which("kicad-cli") is None:
        pytest.skip("kicad-cli not installed")
    fx = build_hierarchy_fixture(tmp_path, wiring=True, absolute_sheet_pins=True)
    paths = [fx["root_path"], fx["child1_path"], fx["child2_path"]]
    before_netlist = _kicad_netlist_pin_groups(fx["root_path"])
    before_bytes = {p: Path(p).read_bytes() for p in paths}
    plan = _plan_wiring(
        schematic_path=fx["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    assert plan.get("success") is True, plan
    assert plan["unresolved"] == []
    cross = next(net for net in plan["nets"] if net["net"] == "CROSS")
    assert cross["scope"] == "global"
    assert [(l["text"], l["label_type"]) for l in cross["labels"]] == [
        ("CROSS", "global"),
        ("CROSS", "global"),
    ]
    assert {l["sheet_path"] for l in cross["labels"]} == {
        f"/{fx['root_uuid']}",
        fx["child1_sheet_path"],
    }

    applied = _apply_wiring(plan_id=plan["plan_id"], schematic_path=fx["root_path"])
    assert applied.get("success") is True, applied
    assert applied["applied"]["nets"] == ["CROSS", "VCC"]
    assert applied["applied"]["labels"] == 2
    vcc = next(net for net in plan["nets"] if net["net"] == "VCC")
    assert applied["applied"]["segments"] == len(cross["segments"]) + len(vcc["segments"])
    assert set(applied["backup_paths"]) == {
        f"/{fx['root_uuid']}",
        fx["child1_sheet_path"],
    }
    page_entries = applied["applied"]["pages"]
    assert len(page_entries) == 2
    for page_entry in page_entries:
        assert set(page_entry) >= {
            "sheet_path",
            "sheet_file",
            "items",
            "segments",
            "junctions",
            "labels",
            "per_net",
            "backup_path",
            "fingerprint_before",
            "fingerprint_after",
        }
        assert page_entry["items"] == sorted(page_entry["items"])
    expected_paths = {
        f"/{fx['root_uuid']}": fx["root_path"],
        fx["child1_sheet_path"]: fx["child1_path"],
    }
    for sheet_path, backup_path in applied["backup_paths"].items():
        _assert_backup_matches(backup_path, before_bytes[expected_paths[sheet_path]])
    assert Path(fx["child2_path"]).read_bytes() == before_bytes[fx["child2_path"]]
    assert (
        applied["fingerprints"][f"/{fx['root_uuid']}"]["before"]
        != applied["fingerprints"][f"/{fx['root_uuid']}"]["after"]
    )
    assert applied["backup_path"] == applied["backup_paths"][f"/{fx['root_uuid']}"]

    after_netlist = _kicad_netlist_pin_groups(fx["root_path"])
    _assert_no_splits_or_unintended_merges(
        before_netlist, after_netlist, allowed_merged_pins={("R3", "1"), ("R17", "1")}
    )
    after_pin_map = _pin_group_map(after_netlist)
    before_pin_map = _pin_group_map(before_netlist)
    assert after_pin_map[("R3", "1")] == after_pin_map[("R17", "1")]
    assert before_pin_map[("R3", "1")] != before_pin_map[("R17", "1")]
    # R1/R16 (hier SIG) and R2/R13 (global GX) remain connected.
    for left, right in ((("R1", "1"), ("R16", "1")), (("R2", "1"), ("R13", "1"))):
        assert after_pin_map[left] == after_pin_map[right]
    # Child1 LOCAL and child2 LOCAL remain separate nets with R14 vs R20/R21.
    assert after_pin_map[("R20", "1")] == after_pin_map[("R21", "1")]
    assert after_pin_map[("R14", "1")] != after_pin_map[("R20", "1")]

    # Reapplying the same plan is stale.
    again = _apply_wiring(plan_id=plan["plan_id"], schematic_path=fx["root_path"])
    assert again["reason"] == "stale_plan"


def test_multipage_wiring_apply_selection_unresolved_errors_and_label_names(tmp_path):
    fx = build_hierarchy_fixture(tmp_path, wiring=True)
    paths = [fx["root_path"], fx["child1_path"], fx["child2_path"]]
    before = {p: Path(p).read_bytes() for p in paths}
    plan = _plan_wiring(schematic_path=fx["root_path"], use_power_symbols=False)
    assert plan.get("success") is True, plan

    cross_net = next(net for net in plan["nets"] if "CROSS" in net["net"])
    # Full apply is blocked by selected-net unresolved.
    blocked = _apply_wiring(plan_id=plan["plan_id"], schematic_path=fx["root_path"])
    assert blocked["reason"] == "unresolved", blocked
    assert blocked["unresolved"]
    for p in paths:
        assert Path(p).read_bytes() == before[p]
        assert not Path(p + ".bak").exists()

    # Selecting the unresolved net is also blocked.
    blocked_cross = _apply_wiring(
        plan_id=plan["plan_id"],
        schematic_path=fx["root_path"],
        nets=[cross_net["net"]],
    )
    assert blocked_cross["reason"] == "unresolved"
    for p in paths:
        assert Path(p).read_bytes() == before[p]

    # Invalid arguments and empty selections.
    invalid_cases = [
        ({"sheet_paths": []}, "sheet_paths"),
        ({"sheet_paths": ["/missing"]}, "Unknown sheet_path"),
        ({"nets": []}, "empty"),
        ({"items": []}, "empty"),
        ({"schematic_path": fx["child1_path"]}, "does not match"),
        ({"label_names": {cross_net["net"]: "RENAMED"}}, "existing"),
    ]
    for override, needle in invalid_cases:
        kwargs = {"plan_id": plan["plan_id"], "schematic_path": fx["root_path"]}
        kwargs.update(override)
        res = _apply_wiring(**kwargs)
        assert res["reason"] == "invalid_argument", (override, res)
        assert needle.lower() in res["error"].lower() or override.get("label_names")
        for p in paths:
            assert Path(p).read_bytes() == before[p]

    # Selecting VCC alone succeeds despite unresolved CROSS elsewhere.
    ok = _apply_wiring(
        plan_id=plan["plan_id"],
        schematic_path=fx["root_path"],
        nets=["VCC"],
    )
    assert ok.get("success") is True, ok
    assert ok["applied"]["nets"] == ["VCC"]
    assert ok["applied"]["items"]
    assert ok["applied"]["segments"] == len(
        next(net for net in plan["nets"] if net["net"] == "VCC")["segments"]
    )
    assert Path(fx["root_path"]).read_bytes() == before[fx["root_path"]]
    assert Path(fx["child2_path"]).read_bytes() == before[fx["child2_path"]]
    assert Path(fx["child1_path"]).read_bytes() != before[fx["child1_path"]]
    assert set(ok["backup_paths"]) == {fx["child1_sheet_path"]}
    _assert_backup_matches(ok["backup_paths"][fx["child1_sheet_path"]], before[fx["child1_path"]])

    # Item selection on a clean generated/global plan and label_names rules.
    fx2 = build_hierarchy_fixture(tmp_path / "global2", wiring=True)
    plan2 = _plan_wiring(
        schematic_path=fx2["root_path"], use_global_labels=True, use_power_symbols=False
    )
    assert plan2.get("success") is True, plan2
    cross2 = next(net for net in plan2["nets"] if net["net"] == "CROSS")
    item_root = next(l for l in cross2["labels"] if l["sheet_path"] == f"/{fx2['root_uuid']}")["id"]
    before_root2 = Path(fx2["root_path"]).read_bytes()
    before_child1_2 = Path(fx2["child1_path"]).read_bytes()
    item_res = _apply_wiring(
        plan_id=plan2["plan_id"],
        schematic_path=fx2["root_path"],
        items=[item_root],
    )
    assert item_res.get("success") is True, item_res
    assert item_res["applied"]["labels"] == 1
    assert set(item_res["backup_paths"]) == {f"/{fx2['root_uuid']}"}
    _assert_backup_matches(item_res["backup_paths"][f"/{fx2['root_uuid']}"], before_root2)
    assert Path(fx2["child1_path"]).read_bytes() == before_child1_2

    # sheet_paths filter restricts writes to that page.
    fx3 = build_hierarchy_fixture(tmp_path / "sheetfilter", wiring=True)
    plan3 = _plan_wiring(
        schematic_path=fx3["root_path"], use_global_labels=True, use_power_symbols=False
    )
    assert plan3.get("success") is True, plan3
    before_root3 = Path(fx3["root_path"]).read_bytes()
    before_child1_3 = Path(fx3["child1_path"]).read_bytes()
    page_res = _apply_wiring(
        plan_id=plan3["plan_id"],
        schematic_path=fx3["root_path"],
        sheet_paths=[f"/{fx3['root_uuid']}"],
    )
    assert page_res.get("success") is True, page_res
    assert set(page_res["backup_paths"]) == {f"/{fx3['root_uuid']}"}
    _assert_backup_matches(page_res["backup_paths"][f"/{fx3['root_uuid']}"], before_root3)
    assert Path(fx3["child1_path"]).read_bytes() == before_child1_3

    # Same existing name is a no-op; unknown plan and other errors.
    unknown = _apply_wiring(plan_id="missing-plan", schematic_path=fx3["root_path"])
    assert unknown["reason"] == "plan_not_found"


def test_multipage_wiring_conflict_scope_and_absolute_sheet_pins(tmp_path):
    fx = build_hierarchy_fixture(tmp_path / "conflict", wiring=True)
    child1_path = fx["child1_path"]
    child = safe_schematic(child1_path)
    wire_nodes = [
        (62.23, 90.17, 62.23, 92.71, "44444444-4444-4444-4444-444444444441"),
        (64.77, 90.17, 64.77, 92.71, "44444444-4444-4444-4444-444444444442"),
        (62.23, 90.17, 64.77, 90.17, "44444444-4444-4444-4444-444444444443"),
        (62.23, 92.71, 64.77, 92.71, "44444444-4444-4444-4444-444444444444"),
    ]
    for x1, y1, x2, y2, uid in wire_nodes:
        child.new_from_list(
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
                [sexpdata.Symbol("uuid"), uid],
            ]
        )
    save_schematic(child1_path, child)
    Path(child1_path + ".bak").unlink(missing_ok=True)
    before = {
        p: Path(p).read_bytes() for p in (fx["root_path"], fx["child1_path"], fx["child2_path"])
    }
    plan = _plan_wiring(
        schematic_path=fx["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    assert plan.get("success") is True, plan
    vcc = next(net for net in plan["nets"] if net["net"] == "VCC")
    assert vcc["conflicts"]
    assert vcc["conflicts"][0]["sheet_path"] == fx["child1_sheet_path"]
    blocked = _apply_wiring(
        plan_id=plan["plan_id"],
        schematic_path=fx["root_path"],
        nets=["VCC"],
    )
    assert blocked["reason"] == "conflicts", blocked
    assert blocked["conflicts"]
    for path in before:
        assert Path(path).read_bytes() == before[path]
        assert not Path(path + ".bak").exists()

    clean = _apply_wiring(
        plan_id=plan["plan_id"],
        schematic_path=fx["root_path"],
        nets=["CROSS"],
    )
    assert clean.get("success") is True, clean
    assert clean["applied"]["nets"] == ["CROSS"]
    assert Path(fx["child2_path"]).read_bytes() == before[fx["child2_path"]]

    # Native-KiCad absolute sheet-pin coordinates are detected and translated
    # with a sheet-block move so pin attachments remain valid.
    abs_fx = build_hierarchy_fixture(tmp_path / "absolute_pins", absolute_sheet_pins=True)
    abs_plan = _plan_placement(schematic_path=abs_fx["root_path"])
    assert abs_plan.get("success") is True, abs_plan
    sheet_moves = {
        move["sheet_uuid"]: move
        for move in abs_plan["pages"][0]["moves"]
        if move.get("kind") == "sheet_symbol"
    }
    before_sheet = _raw_sheet_nodes(abs_fx["root_path"])[abs_fx["sheet1_uuid"]]
    before_pins = [_sheet_pin_at(child) for child in before_sheet if _tag(child) == "pin"]
    applied = _apply_placement(plan_id=abs_plan["plan_id"], sheet_blocks=[abs_fx["sheet1_uuid"]])
    assert applied.get("success") is True, applied
    after_sheet = _raw_sheet_nodes(abs_fx["root_path"])[abs_fx["sheet1_uuid"]]
    after_pins = [_sheet_pin_at(child) for child in after_sheet if _tag(child) == "pin"]
    move = sheet_moves[abs_fx["sheet1_uuid"]]
    dx = move["to"]["x_mm"] - move["from"]["x_mm"]
    dy = move["to"]["y_mm"] - move["from"]["y_mm"]
    assert after_pins
    for before_pin, after_pin in zip(before_pins, after_pins):
        assert after_pin[0] == round(before_pin[0] + dx, 4)
        assert after_pin[1] == round(before_pin[1] + dy, 4)
        assert after_pin[2:] == before_pin[2:]
    assert _strip_at_args(after_sheet) == _strip_at_args(before_sheet)


def _sheet_pin_at(node: list) -> tuple[float, float, float]:
    for child in node[1:]:
        if _tag(child) == "at":
            return (
                float(child[1]),
                float(child[2]),
                float(child[3]) if len(child) > 3 else 0.0,
            )
    raise AssertionError("pin node has no (at ...)")


def test_multipage_plan_ids_are_isolated_by_root_path(tmp_path):
    fx_a = build_hierarchy_fixture(tmp_path / "placement_a")
    fx_b = _copy_hierarchy_fixture(fx_a, tmp_path / "placement_b")
    assert Path(fx_a["root_path"]).read_bytes() == Path(fx_b["root_path"]).read_bytes()
    plan_a = _plan_placement(schematic_path=fx_a["root_path"])
    plan_b = _plan_placement(schematic_path=fx_b["root_path"])
    assert plan_a.get("success") is True, plan_a
    assert plan_b.get("success") is True, plan_b
    assert plan_a["fingerprint"] == plan_b["fingerprint"]
    assert plan_a["plan_id"] != plan_b["plan_id"]
    # The id itself must depend on the root path, not merely on a cache
    # collision between two records created in the same process.
    with placement_mod._SCHEMATIC_PLANS_LOCK:
        placement_mod._SCHEMATIC_PLANS.pop(plan_a["plan_id"], None)
        placement_mod._SCHEMATIC_PLANS.pop(plan_b["plan_id"], None)
    plan_b_fresh = _plan_placement(schematic_path=fx_b["root_path"])
    assert plan_b_fresh["plan_id"] == plan_b["plan_id"]
    assert plan_b_fresh["plan_id"] != plan_a["plan_id"]
    plan_a = _plan_placement(schematic_path=fx_a["root_path"])
    plan_b = plan_b_fresh

    before_b = {
        path: Path(path).read_bytes()
        for path in (fx_b["root_path"], fx_b["child1_path"], fx_b["child2_path"])
    }
    applied_a = _apply_placement(plan_id=plan_a["plan_id"])
    assert applied_a.get("success") is True, applied_a
    assert applied_a["schematic_path"] == fx_a["root_path"]
    for path, data in before_b.items():
        assert Path(path).read_bytes() == data
        assert not Path(path + ".bak").exists()
    before_a = {
        path: Path(path).read_bytes()
        for path in (fx_a["root_path"], fx_a["child1_path"], fx_a["child2_path"])
    }
    applied_b = _apply_placement(plan_id=plan_b["plan_id"])
    assert applied_b.get("success") is True, applied_b
    assert applied_b["schematic_path"] == fx_b["root_path"]
    assert Path(fx_b["root_path"]).read_bytes() != before_b[fx_b["root_path"]]
    for path, data in before_a.items():
        assert Path(path).read_bytes() == data

    wiring_a = build_hierarchy_fixture(tmp_path / "wiring_a", wiring=True)
    wiring_b = _copy_hierarchy_fixture(wiring_a, tmp_path / "wiring_b")
    wplan_a = _plan_wiring(
        schematic_path=wiring_a["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    wplan_b = _plan_wiring(
        schematic_path=wiring_b["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    assert wplan_a.get("success") is True, wplan_a
    assert wplan_b.get("success") is True, wplan_b
    assert wplan_a["fingerprint"] == wplan_b["fingerprint"]
    assert wplan_a["plan_id"] != wplan_b["plan_id"]
    with wiring_mod._WIRING_PLANS_LOCK:
        wiring_mod._WIRING_PLANS.pop(wplan_a["plan_id"], None)
        wiring_mod._WIRING_PLANS.pop(wplan_b["plan_id"], None)
    wplan_b_fresh = _plan_wiring(
        schematic_path=wiring_b["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    assert wplan_b_fresh["plan_id"] == wplan_b["plan_id"]
    assert wplan_b_fresh["plan_id"] != wplan_a["plan_id"]
    wplan_a = _plan_wiring(
        schematic_path=wiring_a["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    wplan_b = wplan_b_fresh

    wiring_b_before = {
        path: Path(path).read_bytes()
        for path in (
            wiring_b["root_path"],
            wiring_b["child1_path"],
            wiring_b["child2_path"],
        )
    }
    wrong = _apply_wiring(
        plan_id=wplan_a["plan_id"],
        schematic_path=wiring_b["root_path"],
    )
    assert wrong["reason"] == "invalid_argument", wrong
    for path, data in wiring_b_before.items():
        assert Path(path).read_bytes() == data
        assert not Path(path + ".bak").exists()
    wiring_a_before = {
        path: Path(path).read_bytes()
        for path in (
            wiring_a["root_path"],
            wiring_a["child1_path"],
            wiring_a["child2_path"],
        )
    }
    applied_wiring_b = _apply_wiring(
        plan_id=wplan_b["plan_id"],
        schematic_path=wiring_b["root_path"],
    )
    assert applied_wiring_b.get("success") is True, applied_wiring_b
    assert Path(wiring_b["root_path"]).read_bytes() != wiring_b_before[wiring_b["root_path"]]
    for path, data in wiring_a_before.items():
        assert Path(path).read_bytes() == data


def test_sheet_pin_absolute_default_and_relative_legacy_fallback(tmp_path):
    def parse_pin(at_x, at_y, pin_x, pin_y):
        node = sexpdata.loads(
            f"(sheet (at {at_x} {at_y} 0) (size 50.8 50.8) "
            f'(uuid "11111111-1111-1111-1111-111111111111") '
            f'(property "Sheetname" "Power" (at 0 0 0)) '
            f'(property "Sheetfile" "power.kicad_sch" (at 0 0 0)) '
            f'(pin "SIG" input (at {pin_x} {pin_y} 90) '
            f'(uuid "22222222-2222-2222-2222-222222222222")))'
        )
        sheet = _sheet_pin_from_node(node)
        assert len(sheet.pins) == 1
        return sheet.pins[0]

    # These four coordinates can be read as either absolute or relative; the
    # absolute interpretation must win (KiCad 10 native format).
    for at_x, at_y, pin_x, pin_y in (
        (0.0, 20.32, 0.0, 25.4),
        (20.32, 0.0, 25.4, 0.0),
        (50.8, 10.0, 50.8, 25.4),
        (10.0, 50.8, 20.32, 50.8),
    ):
        pin = parse_pin(at_x, at_y, pin_x, pin_y)
        assert pin.relative is False
        assert (pin.abs_x, pin.abs_y) == (pin_x, pin_y)

    # A point outside the absolute sheet rectangle but inside the size
    # rectangle is the legacy sheet-relative fallback.
    legacy = parse_pin(25.4, 38.1, 25.4, 0.0)
    assert legacy.relative is True
    assert (legacy.abs_x, legacy.abs_y) == (50.8, 38.1)
    legacy2 = parse_pin(25.4, 38.1, 0.0, 25.4)
    assert legacy2.relative is True
    assert (legacy2.abs_x, legacy2.abs_y) == (25.4, 63.5)


def test_legacy_standalone_single_page_with_nonroot_sheet_instances(tmp_path):
    src = Path(__file__).parent / "fixtures" / "tools_test.kicad_sch"
    path = tmp_path / "single.kicad_sch"
    text = src.read_text(encoding="utf-8")
    old_marker = '(sheet_instances (path "/" (page "1")))'
    assert old_marker in text
    file_uuid = "3464dcbd-1ccc-4401-a327-014edd11314f"
    path.write_text(
        text.replace(
            old_marker,
            f'(sheet_instances (path "/{file_uuid}" (page "1")))',
            1,
        ),
        encoding="utf-8",
    )
    assert not list(tmp_path.glob("*.kicad_pro"))
    sch = safe_schematic(str(path))
    grouped = 0
    for sym in sch.symbol:
        if str(sym.property.Reference.value) in {"R1", "R2"}:
            _set_sym_property(sym, _GROUP_PROPERTY, "legacy_group")
            grouped += 1
    assert grouped == 2
    save_schematic(str(path), sch)
    Path(str(path) + ".bak").unlink(missing_ok=True)

    before = Path(path).read_bytes()
    plan = _plan_placement(schematic_path=str(path))
    assert plan.get("success") is True, plan
    assert "pages" not in plan
    assert "sheet_paths" not in plan["parameters"]
    assert plan["moves"]
    applied = _apply_placement(plan_id=plan["plan_id"])
    assert applied.get("success") is True, applied
    _assert_backup_matches(applied["backup_path"], before)
    assert "pages" not in applied
    assert Path(path).read_bytes() != before

    wiring_plan = _plan_wiring(schematic_path=str(path))
    assert wiring_plan.get("success") is True, wiring_plan
    assert "pages" not in wiring_plan
    assert "unresolved" not in wiring_plan
    before_wiring = Path(path).read_bytes()
    wiring_applied = _apply_wiring(plan_id=wiring_plan["plan_id"], schematic_path=str(path))
    assert wiring_applied.get("success") is True, wiring_applied
    assert "pages" not in wiring_applied
    if wiring_applied["backup_path"] is not None:
        _assert_backup_matches(wiring_applied["backup_path"], before_wiring)
        assert Path(path).read_bytes() != before_wiring
    else:
        assert wiring_applied["applied"]["items"] == []
        assert Path(path).read_bytes() == before_wiring


def test_multipage_wiring_apply_child_input_stale_rollback_and_expiry(tmp_path, monkeypatch):
    fx = build_hierarchy_fixture(tmp_path, wiring=True)
    paths = [fx["root_path"], fx["child1_path"], fx["child2_path"]]
    before = {p: Path(p).read_bytes() for p in paths}

    # Plan from a child input resolves to the same plan and accepts root/child.
    plan_from_child = _plan_wiring(
        schematic_path=fx["child1_path"], use_global_labels=True, use_power_symbols=False
    )
    assert plan_from_child.get("success") is True, plan_from_child
    plan_from_root = _plan_wiring(
        schematic_path=fx["root_path"], use_global_labels=True, use_power_symbols=False
    )
    assert plan_from_child["plan_id"] == plan_from_root["plan_id"]

    child_hint = _apply_wiring(
        plan_id=plan_from_child["plan_id"],
        schematic_path=fx["child1_path"],
    )
    assert child_hint.get("success") is True, child_hint
    assert Path(fx["root_path"]).read_bytes() != before[fx["root_path"]]
    assert Path(fx["child1_path"]).read_bytes() != before[fx["child1_path"]]
    assert Path(fx["child2_path"]).read_bytes() == before[fx["child2_path"]]

    # Wrong canonical path is invalid.
    fx_other = build_hierarchy_fixture(tmp_path / "other", wiring=True)
    wrong = _apply_wiring(
        plan_id=plan_from_child["plan_id"],
        schematic_path=fx_other["child2_path"],
    )
    assert wrong["reason"] == "invalid_argument"

    # Stale child file and stale project file reject everything.
    fx_stale = build_hierarchy_fixture(tmp_path / "stale", wiring=True)
    plan_stale = _plan_wiring(
        schematic_path=fx_stale["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    assert plan_stale["success"] is True, plan_stale
    stale_before = {
        p: Path(p).read_bytes()
        for p in (fx_stale["root_path"], fx_stale["child1_path"], fx_stale["child2_path"])
    }
    Path(fx_stale["child2_path"]).write_bytes(Path(fx_stale["child2_path"]).read_bytes() + b"\n")
    stale = _apply_wiring(plan_id=plan_stale["plan_id"], schematic_path=fx_stale["root_path"])
    assert stale["reason"] == "stale_plan"
    for p, data in stale_before.items():
        if p != fx_stale["child2_path"]:
            assert Path(p).read_bytes() == data
        assert not Path(p + ".bak").exists()

    fx_pro = build_hierarchy_fixture(tmp_path / "stale_pro", wiring=True)
    plan_pro = _plan_wiring(
        schematic_path=fx_pro["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    assert plan_pro["success"] is True, plan_pro
    proj = Path(fx_pro["project_file"])
    proj.write_text(proj.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    stale_pro = _apply_wiring(plan_id=plan_pro["plan_id"], schematic_path=fx_pro["root_path"])
    assert stale_pro["reason"] == "stale_plan"

    # Multi-file write failure rolls back already written pages and .bak files.
    fx_rb = build_hierarchy_fixture(tmp_path / "rollback", wiring=True)
    rb_paths = [fx_rb["root_path"], fx_rb["child1_path"], fx_rb["child2_path"]]
    rb_before = {p: Path(p).read_bytes() for p in rb_paths}
    plan_rb = _plan_wiring(
        schematic_path=fx_rb["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    assert plan_rb["success"] is True, plan_rb
    calls = {"n": 0}
    original_save = wiring_mod.save_schematic

    def failing_save(path, sch):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated wiring write failure")
        return original_save(path, sch)

    monkeypatch.setattr(wiring_mod, "save_schematic", failing_save)
    failed = _apply_wiring(plan_id=plan_rb["plan_id"], schematic_path=fx_rb["root_path"])
    assert failed["reason"] == "write_failed", failed
    assert failed["rolled_back"]
    assert failed["pages_written"]
    for p in rb_paths:
        assert Path(p).read_bytes() == rb_before[p]
        assert not Path(p + ".bak").exists()

    # Expired plan.
    fx_exp = build_hierarchy_fixture(tmp_path / "expired", wiring=True)
    monkeypatch.setattr(wiring_mod, "save_schematic", original_save)
    monkeypatch.setattr(wiring_mod, "_plan_now", lambda: 1000.0)
    plan_exp = _plan_wiring(
        schematic_path=fx_exp["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    assert plan_exp["success"] is True, plan_exp
    monkeypatch.setattr(wiring_mod, "_plan_now", lambda: 1000.0 + 3601.0)
    expired = _apply_wiring(plan_id=plan_exp["plan_id"], schematic_path=fx_exp["root_path"])
    assert expired["reason"] == "plan_expired"


def test_multipage_post_save_fingerprint_failure_rolls_back(tmp_path, monkeypatch):
    fx = build_hierarchy_fixture(tmp_path / "placement_post_save")
    paths = [fx["root_path"], fx["child1_path"], fx["child2_path"]]
    before = {path: Path(path).read_bytes() for path in paths}
    plan = _plan_placement(schematic_path=fx["root_path"])
    assert plan.get("success") is True, plan

    state = {"wrote": False}
    original_save = placement_mod.save_schematic
    original_fp = placement_mod._fingerprint_file

    def save_then_mark(path, sch):
        result = original_save(path, sch)
        state["wrote"] = True
        return result

    def fp_fail_after_save(path):
        if state["wrote"]:
            raise OSError("simulated post-save fingerprint failure")
        return original_fp(path)

    monkeypatch.setattr(placement_mod, "save_schematic", save_then_mark)
    monkeypatch.setattr(placement_mod, "_fingerprint_file", fp_fail_after_save)
    failed = _apply_placement(plan_id=plan["plan_id"])
    assert failed["reason"] == "write_failed", failed
    assert failed["pages_written"] == [f"/{fx['root_uuid']}"]
    assert failed["rolled_back"] == [f"/{fx['root_uuid']}"]
    for path in paths:
        assert Path(path).read_bytes() == before[path]
        assert not Path(path + ".bak").exists()

    wfx = build_hierarchy_fixture(tmp_path / "wiring_post_save", wiring=True)
    wpaths = [wfx["root_path"], wfx["child1_path"], wfx["child2_path"]]
    wbefore = {path: Path(path).read_bytes() for path in wpaths}
    wplan = _plan_wiring(
        schematic_path=wfx["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    assert wplan.get("success") is True, wplan
    wstate = {"wrote": False}
    worig_save = wiring_mod.save_schematic
    worig_fp = wiring_mod._fingerprint_file

    def wsave_then_mark(path, sch):
        result = worig_save(path, sch)
        wstate["wrote"] = True
        return result

    def wfp_fail_after_save(path):
        if wstate["wrote"]:
            raise OSError("simulated post-save wiring fingerprint failure")
        return worig_fp(path)

    monkeypatch.setattr(wiring_mod, "save_schematic", wsave_then_mark)
    monkeypatch.setattr(wiring_mod, "_fingerprint_file", wfp_fail_after_save)
    wfailed = _apply_wiring(plan_id=wplan["plan_id"], schematic_path=wfx["root_path"])
    assert wfailed["reason"] == "write_failed", wfailed
    assert wfailed["pages_written"] == [f"/{wfx['root_uuid']}"]
    assert wfailed["rolled_back"] == [f"/{wfx['root_uuid']}"]
    for path in wpaths:
        assert Path(path).read_bytes() == wbefore[path]
        assert not Path(path + ".bak").exists()


def test_multipage_placement_sheet_block_bbox_participates_in_layout(tmp_path):
    fx = build_hierarchy_fixture(tmp_path)
    plan = _plan_placement(schematic_path=fx["root_path"])
    assert plan.get("success") is True, plan
    root_page = plan["pages"][0]
    sheet_moves = [move for move in root_page["moves"] if move.get("kind") == "sheet_symbol"]
    assert len(sheet_moves) == 2
    raw_sheets = _raw_sheet_nodes(fx["root_path"])
    usable, _title_block = placement_mod._usable_area_for(fx["root_path"])
    rects: list[tuple[float, float, float, float]] = []
    for move in sheet_moves:
        node = raw_sheets[move["sheet_uuid"]]
        size = next(child for child in node[1:] if _tag(child) == "size")
        width = float(size[1])
        height = float(size[2])
        x = float(move["to"]["x_mm"])
        y = float(move["to"]["y_mm"])
        rect = (x, y, x + width, y + height)
        rects.append(rect)
        assert rect[0] >= usable["min_x"] - 1e-6, (move, usable)
        assert rect[1] >= usable["min_y"] - 1e-6, (move, usable)
        assert rect[2] <= usable["max_x"] + 1e-6, (move, usable)
        assert rect[3] <= usable["max_y"] + 1e-6, (move, usable)
    clearance = placement_mod.DEFAULT_MIN_CLEARANCE_MM
    first, second = rects
    separated = (
        first[2] + clearance <= second[0] + 1e-6
        or second[2] + clearance <= first[0] + 1e-6
        or first[3] + clearance <= second[1] + 1e-6
        or second[3] + clearance <= first[1] + 1e-6
    )
    assert separated, (first, second, clearance)


def test_multipage_placement_duplicate_ref_requires_sheet_paths(tmp_path):
    fx = build_hierarchy_fixture(tmp_path)
    child2 = Path(fx["child2_path"])
    text = child2.read_text(encoding="utf-8")
    assert '"R20"' in text
    child2.write_text(text.replace('"R20"', '"R10"'), encoding="utf-8")
    plan = _plan_placement(schematic_path=fx["root_path"])
    assert plan.get("success") is True, plan
    paths = [fx["root_path"], fx["child1_path"], fx["child2_path"]]
    before = {path: Path(path).read_bytes() for path in paths}

    blocked = _apply_placement(plan_id=plan["plan_id"], refs=["R10"])
    assert blocked["reason"] == "invalid_argument", blocked
    assert "ambiguous" in blocked["error"]
    for path in paths:
        assert Path(path).read_bytes() == before[path]
        assert not Path(path + ".bak").exists()

    blocked_units = _apply_placement(plan_id=plan["plan_id"], units=["R10.1"])
    assert blocked_units["reason"] == "invalid_argument", blocked_units
    assert "ambiguous" in blocked_units["error"]

    selected = _apply_placement(
        plan_id=plan["plan_id"],
        refs=["R10"],
        sheet_paths=[fx["child1_sheet_path"]],
    )
    assert selected.get("success") is True, selected
    assert [page["sheet_path"] for page in selected["pages"]] == [fx["child1_sheet_path"]]
    assert Path(fx["child1_path"]).read_bytes() != before[fx["child1_path"]]
    assert Path(fx["root_path"]).read_bytes() == before[fx["root_path"]]
    assert Path(fx["child2_path"]).read_bytes() == before[fx["child2_path"]]


def test_multipage_wiring_global_name_collision_avoids_existing_global(tmp_path):
    fx = build_hierarchy_fixture(tmp_path, wiring=True, child2_global_cross=True)
    before = {
        path: Path(path).read_bytes()
        for path in (fx["root_path"], fx["child1_path"], fx["child2_path"])
    }
    plan = _plan_wiring(
        schematic_path=fx["root_path"],
        use_global_labels=True,
        use_power_symbols=False,
    )
    assert plan.get("success") is True, plan
    nets = {net["net"]: net for net in plan["nets"]}
    assert "CROSS" in nets and "CROSS_GLOBAL" in nets
    existing = nets["CROSS"]
    generated = nets["CROSS_GLOBAL"]
    assert {p.get("ref") for p in existing["pins"] if p.get("ref")} == {"R25"}
    assert {p.get("ref") for p in generated["pins"] if p.get("ref")} == {
        "R3",
        "R17",
    }
    assert [(lbl["text"], lbl["label_type"]) for lbl in generated["labels"]] == [
        ("CROSS_GLOBAL", "global"),
        ("CROSS_GLOBAL", "global"),
    ]
    assert generated["scope"] == "global"
    assert existing["scope"] == "global"

    has_cli = shutil.which("kicad-cli") is not None
    before_groups = _kicad_netlist_pin_groups(fx["root_path"]) if has_cli else None
    applied = _apply_wiring(
        plan_id=plan["plan_id"],
        schematic_path=fx["root_path"],
        nets=["CROSS_GLOBAL"],
    )
    assert applied.get("success") is True, applied
    assert applied["applied"]["nets"] == ["CROSS_GLOBAL"]
    assert Path(fx["child2_path"]).read_bytes() == before[fx["child2_path"]]
    assert Path(fx["root_path"]).read_bytes() != before[fx["root_path"]]
    assert Path(fx["child1_path"]).read_bytes() != before[fx["child1_path"]]
    root_text = Path(fx["root_path"]).read_text(encoding="utf-8")
    child1_text = Path(fx["child1_path"]).read_text(encoding="utf-8")
    assert root_text.count("CROSS_GLOBAL") == 1
    assert child1_text.count("CROSS_GLOBAL") == 1

    if has_cli:
        after_groups = _kicad_netlist_pin_groups(fx["root_path"])
        _assert_no_splits_or_unintended_merges(
            before_groups,
            after_groups,
            allowed_merged_pins={("R3", "1"), ("R17", "1")},
        )
        before_map = _pin_group_map(before_groups)
        after_map = _pin_group_map(after_groups)
        assert before_map[("R3", "1")] != before_map[("R17", "1")]
        assert after_map[("R3", "1")] == after_map[("R17", "1")]
        assert after_map[("R25", "1")] != after_map[("R3", "1")]


def test_multipage_absolute_sheet_pin_move_cli_netlist_bridge(tmp_path):
    if shutil.which("kicad-cli") is None:
        pytest.skip("kicad-cli not installed")
    fx = build_hierarchy_fixture(tmp_path, absolute_sheet_pins=True)
    plan = _plan_placement(schematic_path=fx["root_path"])
    assert plan.get("success") is True, plan
    moved = _apply_placement(
        plan_id=plan["plan_id"],
        sheet_blocks=[fx["sheet1_uuid"]],
        overrides={f"SHEET:{fx['sheet1_uuid']}": {"x_mm": 177.8, "y_mm": 50.8}},
    )
    assert moved.get("success") is True, moved
    after_sheet = _raw_sheet_nodes(fx["root_path"])[fx["sheet1_uuid"]]
    pins = [child for child in after_sheet if _tag(child) == "pin"]
    new_pins = {str(child[1]): _sheet_pin_at(child)[:2] for child in pins}
    assert new_pins == {"SIG": (203.2, 50.8), "CROSS": (203.2, 101.6)}

    root_path = fx["root_path"]
    root_sch = safe_schematic(root_path)
    _append_wire(
        root_sch,
        203.2,
        50.8,
        203.2,
        40.64,
        "55555555-5555-5555-5555-555555555551",
    )
    _append_label(
        root_sch,
        "BRIDGE",
        203.2,
        40.64,
        "55555555-5555-5555-5555-555555555552",
    )
    _append_label(
        root_sch,
        "BRIDGE",
        40.64,
        78.74,
        "55555555-5555-5555-5555-555555555553",
    )
    _append_wire(
        root_sch,
        203.2,
        101.6,
        203.2,
        111.76,
        "55555555-5555-5555-5555-555555555554",
    )
    _append_label(
        root_sch,
        "CROSS",
        203.2,
        111.76,
        "55555555-5555-5555-5555-555555555555",
    )
    _append_label(
        root_sch,
        "CROSS",
        60.96,
        78.74,
        "55555555-5555-5555-5555-555555555556",
    )
    save_schematic(root_path, root_sch)
    Path(root_path + ".bak").unlink(missing_ok=True)

    child1_path = fx["child1_path"]
    child1_sch = safe_schematic(child1_path)
    _append_label(
        child1_sch,
        "SIG",
        40.64,
        78.74,
        "55555555-5555-5555-5555-555555555557",
        kind="hier",
    )
    _append_label(
        child1_sch,
        "CROSS",
        60.96,
        78.74,
        "55555555-5555-5555-5555-555555555558",
    )
    save_schematic(child1_path, child1_sch)
    Path(child1_path + ".bak").unlink(missing_ok=True)

    before_wiring = _kicad_netlist_pin_groups(root_path)
    before_map = _pin_group_map(before_wiring)
    assert before_map[("R1", "1")] == before_map[("R10", "1")]
    assert before_map[("R2", "1")] != before_map[("R11", "1")]
    wiring_plan = _plan_wiring(
        schematic_path=root_path,
        use_global_labels=True,
        use_power_symbols=False,
    )
    assert wiring_plan.get("success") is True, wiring_plan
    applied = _apply_wiring(plan_id=wiring_plan["plan_id"], schematic_path=root_path)
    assert applied.get("success") is True, applied
    after_wiring = _kicad_netlist_pin_groups(root_path)
    after_map = _pin_group_map(after_wiring)
    assert after_map[("R1", "1")] == after_map[("R10", "1")]
    assert after_map[("R2", "1")] == after_map[("R11", "1")]
    _assert_no_splits_or_unintended_merges(
        before_wiring,
        after_wiring,
        allowed_merged_pins={("R2", "1"), ("R11", "1")},
    )


# ---------------------------------------------------------------------------
# Opt-in wiring of label-defined nets (issue #520)
# ---------------------------------------------------------------------------


def _add_label_defined_child2_net(fx: dict, *, prefix: str) -> None:
    child2 = safe_schematic(fx["child2_path"])
    _append_label(child2, "LMULTI", 40.64, 78.74, f"{prefix}-lbl-1")
    _append_label(child2, "LMULTI", 40.64, 109.22, f"{prefix}-lbl-2")
    save_schematic(fx["child2_path"], child2)
    bak = Path(fx["child2_path"] + ".bak")
    if bak.exists():
        bak.unlink()


def _child2_label_snapshot(path: str) -> list[tuple[str, float, float, str]]:
    sch = safe_schematic(path)
    return sorted(
        (str(lbl.value), float(lbl.at.value[0]), float(lbl.at.value[1]), str(lbl.at.value[2]))
        for lbl in sch.label
        if str(lbl.value) == "LMULTI"
    )


@pytest.fixture(autouse=True)
def _reset_multipage_plan_stores():
    with wiring_mod._WIRING_PLANS_LOCK:
        wiring_mod._WIRING_PLANS.clear()
    yield
    with wiring_mod._WIRING_PLANS_LOCK:
        wiring_mod._WIRING_PLANS.clear()


def test_multipage_wiring_wire_labeled_nets_routes_applies_and_replays_overrides(tmp_path):
    fx = build_hierarchy_fixture(tmp_path / "multi", wiring=False)
    _add_label_defined_child2_net(fx, prefix="lm")

    default = _plan_wiring(schematic_path=fx["root_path"], use_power_symbols=False)
    assert default.get("success") is True, default
    assert default["parameters"]["wire_labeled_nets"] is False
    default_net = next(
        net for net in default["nets"] if {p["ref"] for p in net["pins"]} >= {"R20", "R22"}
    )
    assert "LMULTI" in default_net["net"]
    assert default_net["segments"] == []
    assert default_net["labels"] == []

    plan = _plan_wiring(
        schematic_path=fx["root_path"],
        cross_group="wire",
        use_power_symbols=False,
        wire_labeled_nets=True,
    )
    assert plan.get("success") is True, plan
    assert plan["parameters"]["wire_labeled_nets"] is True
    assert plan["plan_id"] != default["plan_id"]
    net = next(net for net in plan["nets"] if {p["ref"] for p in net["pins"]} >= {"R20", "R22"})
    assert net["net"] == default_net["net"]
    assert net["segments"] and net["spans"]
    assert not any(s["reason"] == "existing_label" for s in net["skipped"])
    assert not net["conflicts"]
    assert all(seg["sheet_path"] == fx["child2_sheet_path"] for seg in net["segments"])

    labels_before = _child2_label_snapshot(fx["child2_path"])
    assert len(labels_before) == 2
    applied = _apply_wiring(
        plan_id=plan["plan_id"],
        schematic_path=fx["root_path"],
        nets=[net["net"]],
        sheet_paths=[fx["child2_sheet_path"]],
    )
    assert applied.get("success") is True, applied
    assert applied["applied"]["segments"] == len(net["segments"]) > 0
    assert applied["applied"]["labels"] == 0
    assert set(applied["backup_paths"]) == {fx["child2_sheet_path"]}
    assert Path(applied["backup_paths"][fx["child2_sheet_path"]]).exists()
    assert _child2_label_snapshot(fx["child2_path"]) == labels_before

    replan = _plan_wiring(
        schematic_path=fx["root_path"],
        nets=[net["net"]],
        cross_group="wire",
        use_power_symbols=False,
        wire_labeled_nets=True,
    )
    assert replan.get("success") is True, replan
    renet = replan["nets"][0]
    assert renet["segments"] == []
    assert renet["labels"] == []
    assert any(s["reason"] == "already_connected" for s in renet["skipped"])

    fx2 = build_hierarchy_fixture(tmp_path / "multi_override", wiring=False)
    _add_label_defined_child2_net(fx2, prefix="lm2")
    plan2 = _plan_wiring(
        schematic_path=fx2["root_path"],
        cross_group="label",
        use_power_symbols=False,
        wire_labeled_nets=True,
    )
    assert plan2.get("success") is True, plan2
    net2 = next(net for net in plan2["nets"] if {p["ref"] for p in net["pins"]} >= {"R20", "R22"})
    assert net2["segments"] == []
    assert [(e["kind"], e["status"], e["reason"]) for e in net2["edges"]] == [
        ("label", "skipped", "existing_label")
    ]

    applied2 = _apply_wiring(
        plan_id=plan2["plan_id"],
        schematic_path=fx2["root_path"],
        nets=[net2["net"]],
        sheet_paths=[fx2["child2_sheet_path"]],
        net_strategies={net2["net"]: "wire"},
    )
    assert applied2.get("success") is True, applied2
    assert applied2["applied"]["segments"] > 0
    assert applied2["applied"]["labels"] == 0
    assert applied2["applied"]["per_net"][0]["cross_group"] == "wire"
    assert len(_child2_label_snapshot(fx2["child2_path"])) == 2
