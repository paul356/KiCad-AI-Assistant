"""Unit tests for kcaa/tools/pcb_edit_tools.py."""

import asyncio
import math
import os
from pathlib import Path
import shutil

import pytest

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
BOARD_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_with_outline.kicad_pcb")


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.pcb_edit_tools import register_pcb_edit_tools

    mock = _MockMCP()
    register_pcb_edit_tools(mock)
    return mock.tools


def _get_query_tools() -> dict:
    from kcaa.tools.pcb_query_tools import register_pcb_query_tools

    mock = _MockMCP()
    register_pcb_query_tools(mock)
    return mock.tools


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


@pytest.fixture(scope="module")
def query_tools():
    return _get_query_tools()


@pytest.fixture
def board_copy(tmp_path):
    """Copy the fixture PCB to a temp file so each test gets a clean slate."""
    dest = tmp_path / "test_board.kicad_pcb"
    shutil.copy(BOARD_FIXTURE, dest)
    return str(dest)


@pytest.fixture
def padded_board_copy(tmp_path):
    """Copy the pad-bearing fixture PCB to a temp file."""
    dest = tmp_path / "test_board.kicad_pcb"
    shutil.copy(os.path.join(FIXTURE_DIR, "test_board.kicad_pcb"), dest)
    return str(dest)


@pytest.fixture
def rotated_board_copy(board_copy):
    """Board copy with the R1 footprint rotated 30 degrees."""
    path = Path(board_copy)
    text = path.read_text(encoding="utf-8")
    anchor = '(uuid "25e4feac-4d06-4d8a-a744-fb1de2e77c9b")\n\t\t(at 10 20)'
    replacement = '(uuid "25e4feac-4d06-4d8a-a744-fb1de2e77c9b")\n\t\t(at 10 20 30)'
    assert anchor in text
    path.write_text(text.replace(anchor, replacement), encoding="utf-8")
    return board_copy


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# get_board_outline
# ---------------------------------------------------------------------------


class TestGetBoardOutline:
    def test_returns_four_items(self, tools, board_copy):
        result = _run(tools["get_board_outline"](pcb_path=board_copy, ctx=None))
        assert "items" in result
        assert result["count"] == 4

    def test_all_gr_line(self, tools, board_copy):
        result = _run(tools["get_board_outline"](pcb_path=board_copy, ctx=None))
        assert all(i["type"] == "gr_line" for i in result["items"])

    def test_items_have_coordinates(self, tools, board_copy):
        result = _run(tools["get_board_outline"](pcb_path=board_copy, ctx=None))
        for item in result["items"]:
            for key in ("x1", "y1", "x2", "y2"):
                assert key in item


# ---------------------------------------------------------------------------
# clear_board_outline
# ---------------------------------------------------------------------------


class TestClearBoardOutline:
    def test_removes_all_edge_cuts(self, tools, board_copy):
        result = _run(tools["clear_board_outline"](pcb_path=board_copy, ctx=None))
        assert result["removed_count"] == 4
        # Verify file was written
        assert os.path.exists(result["backup_path"])

    def test_outline_empty_after_clear(self, tools, board_copy):
        _run(tools["clear_board_outline"](pcb_path=board_copy, ctx=None))
        result = _run(tools["get_board_outline"](pcb_path=board_copy, ctx=None))
        assert result["count"] == 0

    def test_backup_created(self, tools, board_copy):
        _run(tools["clear_board_outline"](pcb_path=board_copy, ctx=None))
        assert os.path.exists(board_copy + ".bak")


# ---------------------------------------------------------------------------
# add_board_outline_segment
# ---------------------------------------------------------------------------


class TestAddBoardOutlineSegment:
    def test_adds_one_line(self, tools, board_copy):
        before = _run(tools["get_board_outline"](pcb_path=board_copy, ctx=None))["count"]
        _run(
            tools["add_board_outline_segment"](
                pcb_path=board_copy, x1=0.0, y1=0.0, x2=10.0, y2=0.0, width=0.05, ctx=None
            )
        )
        after = _run(tools["get_board_outline"](pcb_path=board_copy, ctx=None))["count"]
        assert after == before + 1

    def test_correct_coordinates_persisted(self, tools, board_copy):
        _run(tools["clear_board_outline"](pcb_path=board_copy, ctx=None))
        _run(
            tools["add_board_outline_segment"](
                pcb_path=board_copy, x1=1.5, y1=2.5, x2=3.5, y2=4.5, width=0.05, ctx=None
            )
        )
        outline = _run(tools["get_board_outline"](pcb_path=board_copy, ctx=None))
        seg = outline["items"][0]
        assert seg["x1"] == pytest.approx(1.5)
        assert seg["y2"] == pytest.approx(4.5)

    def test_return_has_added_key(self, tools, board_copy):
        result = _run(
            tools["add_board_outline_segment"](
                pcb_path=board_copy, x1=0.0, y1=0.0, x2=5.0, y2=0.0, width=0.1, ctx=None
            )
        )
        assert "added" in result
        assert result["added"]["type"] == "gr_line"


# ---------------------------------------------------------------------------
# set_board_outline_rect
# ---------------------------------------------------------------------------


class TestSetBoardOutlineRect:
    def test_sharp_corner_uses_gr_rect(self, tools, board_copy):
        result = _run(
            tools["set_board_outline_rect"](
                pcb_path=board_copy,
                x=0.0,
                y=0.0,
                width=60.0,
                height=40.0,
                line_width=0.05,
                corner_radius=0.0,
                ctx=None,
            )
        )
        assert result["items_added"] == 1
        # Verify only one gr_rect on Edge.Cuts
        from kcaa.utils.pcb_board_utils import get_edge_cuts_items
        from kcaa.utils.pcb_sexp_utils import load_pcb

        items = get_edge_cuts_items(load_pcb(board_copy))
        assert len(items) == 1
        assert items[0]["type"] == "gr_rect"

    def test_rounded_corner_adds_8_items(self, tools, board_copy):
        result = _run(
            tools["set_board_outline_rect"](
                pcb_path=board_copy,
                x=0.0,
                y=0.0,
                width=60.0,
                height=40.0,
                line_width=0.05,
                corner_radius=3.0,
                ctx=None,
            )
        )
        assert result["items_added"] == 8
        from kcaa.utils.pcb_board_utils import get_edge_cuts_items
        from kcaa.utils.pcb_sexp_utils import load_pcb

        items = get_edge_cuts_items(load_pcb(board_copy))
        assert len(items) == 8

    def test_clears_existing_outline(self, tools, board_copy):
        # Fixture already has 4 lines — after set_board_outline_rect there should be exactly 1 (gr_rect)
        _run(
            tools["set_board_outline_rect"](
                pcb_path=board_copy,
                x=0.0,
                y=0.0,
                width=50.0,
                height=30.0,
                line_width=0.05,
                corner_radius=0.0,
                ctx=None,
            )
        )
        from kcaa.utils.pcb_board_utils import get_edge_cuts_items
        from kcaa.utils.pcb_sexp_utils import load_pcb

        items = get_edge_cuts_items(load_pcb(board_copy))
        assert len(items) == 1

    def test_invalid_corner_radius_rejected(self, tools, board_copy):
        result = _run(
            tools["set_board_outline_rect"](
                pcb_path=board_copy,
                x=0.0,
                y=0.0,
                width=10.0,
                height=10.0,
                line_width=0.05,
                corner_radius=6.0,
                ctx=None,
            )
        )
        assert "error" in result


# ---------------------------------------------------------------------------
# add_board_outline_arc
# ---------------------------------------------------------------------------


class TestAddBoardOutlineArc:
    def test_adds_arc(self, tools, board_copy):
        before = _run(tools["get_board_outline"](pcb_path=board_copy, ctx=None))["count"]
        _run(
            tools["add_board_outline_arc"](
                pcb_path=board_copy,
                cx=5.0,
                cy=5.0,
                radius=5.0,
                start_angle_deg=180.0,
                end_angle_deg=270.0,
                width=0.05,
                ctx=None,
            )
        )
        outline = _run(tools["get_board_outline"](pcb_path=board_copy, ctx=None))
        assert outline["count"] == before + 1
        arcs = [i for i in outline["items"] if i["type"] == "gr_arc"]
        assert len(arcs) == 1

    def test_arc_result_has_expected_keys(self, tools, board_copy):
        result = _run(
            tools["add_board_outline_arc"](
                pcb_path=board_copy,
                cx=5.0,
                cy=5.0,
                radius=3.0,
                start_angle_deg=0.0,
                end_angle_deg=90.0,
                width=0.05,
                ctx=None,
            )
        )
        assert "added" in result
        assert result["added"]["type"] == "gr_arc"
        assert result["added"]["radius"] == pytest.approx(3.0)


def _property_node(fp: list, name: str):
    """Return the footprint's direct-child property node called *name*."""
    from kcaa.utils.sexp_utils import sym_str as _sym

    for sub in fp:
        if (
            isinstance(sub, list)
            and len(sub) >= 3
            and _sym(sub[0]) == "property"
            and _sym(sub[1]) == name
        ):
            return sub
    return None


class TestSetFootprintProperty:
    def test_updates_value(self, tools, board_copy):
        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "property_name": "Value", "value": "22k"}],
                ctx=None,
            )
        )
        assert "error" not in result
        assert result["results"][0]["created"] is False
        from kcaa.utils.pcb_footprint_utils import find_footprint, get_fp_property
        from kcaa.utils.pcb_sexp_utils import load_pcb

        data = load_pcb(board_copy)
        fp = find_footprint(data, "R1")
        assert get_fp_property(fp, "Value") == "22k"

    def test_creates_backup(self, tools, board_copy):
        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "property_name": "Value", "value": "1k"}],
                ctx=None,
            )
        )
        assert os.path.isfile(result["backup_path"])

    def test_error_on_missing_reference(self, tools, board_copy):
        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[{"reference": "U99", "property_name": "Value", "value": "x"}],
                ctx=None,
            )
        )
        assert result.get("success") is False, result
        assert result["results"][0]["reference"] == "U99"
        assert "error" in result["results"][0]

    def test_creates_missing_property(self, tools, board_copy):
        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "property_name": "MPN", "value": "RC0402FR-0710KL"}],
                ctx=None,
            )
        )
        assert result.get("success") is True, result
        item = result["results"][0]
        assert item["created"] is True
        assert item["previous_value"] is None
        assert item["new_value"] == "RC0402FR-0710KL"

        from kcaa.utils.pcb_footprint_utils import find_footprint, get_fp_property
        from kcaa.utils.pcb_sexp_utils import load_pcb

        data = load_pcb(board_copy)
        fp = find_footprint(data, "R1")
        assert get_fp_property(fp, "MPN") == "RC0402FR-0710KL"

    def test_created_property_is_direct_child_with_full_shape(self, tools, padded_board_copy):
        board_copy = padded_board_copy
        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "property_name": "LCSC Part #", "value": "C14663"}],
                ctx=None,
            )
        )
        assert result.get("success") is True, result

        from kcaa.utils.pcb_footprint_utils import find_footprint
        from kcaa.utils.pcb_sexp_utils import load_pcb
        from kcaa.utils.sexp_utils import sym_str as _sym

        data = load_pcb(board_copy)
        fp = find_footprint(data, "R1")
        created = _property_node(fp, "LCSC Part #")
        assert created is not None
        value_node = _property_node(fp, "Value")
        assert value_node is not None
        # The new node is a direct child, not nested inside Value.
        assert all(
            not (isinstance(sub, list) and len(sub) > 0 and _sym(sub[0]) == "property")
            for sub in value_node[3:]
        )

        keys = {_sym(sub[0]) for sub in created if isinstance(sub, list) and sub}
        assert {"at", "layer", "hide", "uuid", "effects"} <= keys

        created_uuid = next(
            _sym(sub[1])
            for sub in created
            if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "uuid"
        )
        value_uuid = next(
            _sym(sub[1])
            for sub in value_node
            if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "uuid"
        )
        assert created_uuid != value_uuid

        # Placement: directly after the last pre-existing property child and
        # before the first pad.  A plain append would fail both assertions.
        created_index = fp.index(created)
        pad_indices = [
            index
            for index, sub in enumerate(fp)
            if isinstance(sub, list) and len(sub) >= 4 and _sym(sub[0]) == "pad"
        ]
        assert pad_indices, "R1 in test_board.kicad_pcb must have pads"
        assert created_index < pad_indices[0]
        existing_property_indices = [
            index
            for index, sub in enumerate(fp)
            if sub is not created
            and isinstance(sub, list)
            and len(sub) >= 3
            and _sym(sub[0]) == "property"
        ]
        assert created_index == existing_property_indices[-1] + 1

    def test_batch_create_and_update(self, tools, board_copy):
        """One call creates a new property and updates an existing one."""
        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[
                    {"reference": "R1", "property_name": "MPN", "value": "RC0402FR-0710KL"},
                    {"reference": "R2", "property_name": "Value", "value": "33k"},
                ],
                ctx=None,
            )
        )
        assert result.get("success") is True, result
        assert result["applied_count"] == 2
        assert result["results"][0]["created"] is True
        assert result["results"][1]["created"] is False
        assert result["results"][1]["previous_value"] == "22k"
        assert len(list(Path(board_copy).parent.glob("*.bak"))) == 1

        from kcaa.utils.pcb_footprint_utils import find_footprint, get_fp_property
        from kcaa.utils.pcb_sexp_utils import load_pcb

        data = load_pcb(board_copy)
        assert get_fp_property(find_footprint(data, "R1"), "MPN") == "RC0402FR-0710KL"
        assert get_fp_property(find_footprint(data, "R2"), "Value") == "33k"

    def test_name_with_space_and_hash_round_trips(self, tools, board_copy):
        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "property_name": "LCSC Part #", "value": "C14663"}],
                ctx=None,
            )
        )
        assert result.get("success") is True, result

        from kcaa.utils.pcb_footprint_utils import find_footprint, get_fp_property
        from kcaa.utils.pcb_sexp_utils import load_pcb

        data = load_pcb(board_copy)
        assert get_fp_property(find_footprint(data, "R1"), "LCSC Part #") == "C14663"
        assert '(property "LCSC Part #" "C14663"' in Path(board_copy).read_text(encoding="utf-8")

    def test_unknown_item_field_rejected(self, tools, board_copy):
        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "property_name": "Value", "value": "22k", "bogus": 1}],
                ctx=None,
            )
        )
        assert "error" in result
        assert "bogus" in result["error"]

    def test_duplicate_references_rejected(self, tools, board_copy):
        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[
                    {"reference": "R1", "property_name": "Value", "value": "22k"},
                    {"reference": "R1", "property_name": "Value", "value": "33k"},
                ],
                ctx=None,
            )
        )
        assert "error" in result
        assert "duplicate" in result["error"]

    def test_mixed_batch_partial_apply(self, tools, board_copy):
        """One missing footprint fails per-item while the valid one is saved."""
        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[
                    {"reference": "R1", "property_name": "Value", "value": "22k"},
                    {"reference": "U99", "property_name": "Value", "value": "x"},
                ],
                ctx=None,
            )
        )
        assert result["success"] is False
        assert result["applied_count"] == 1
        assert result["failure_count"] == 1
        assert "error" in result["results"][1]
        assert result["backup_path"] is not None

        from kcaa.utils.pcb_footprint_utils import find_footprint, get_fp_property
        from kcaa.utils.pcb_sexp_utils import load_pcb

        data = load_pcb(board_copy)
        assert get_fp_property(find_footprint(data, "R1"), "Value") == "22k"

    def test_update_preserves_visible_property(self, tools, board_copy):
        """set_footprint_property changes the value only; an existing visible
        property must stay visible (no hide marker added)."""
        from kcaa.utils.pcb_footprint_utils import (
            _fp_property_is_hidden,
            find_footprint,
            get_fp_property,
            upsert_fp_property,
        )
        from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

        data = load_pcb(board_copy)
        upsert_fp_property(find_footprint(data, "R1"), "placement_group", "usb_c")
        save_pcb(board_copy, data)

        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "property_name": "placement_group", "value": "power"}],
                ctx=None,
            )
        )
        assert result.get("success") is True, result

        data = load_pcb(board_copy)
        fp = find_footprint(data, "R1")
        assert get_fp_property(fp, "placement_group") == "power"
        node = next(
            s
            for s in fp
            if isinstance(s, list)
            and len(s) >= 3
            and str(s[0]) == "property"
            and (s[1] if isinstance(s[1], str) else str(s[1])) == "placement_group"
        )
        assert node is not None
        assert _fp_property_is_hidden(node) is False

    def test_update_preserves_hidden_property(self, tools, board_copy):
        """set_footprint_property must not remove the hide marker from an
        existing hidden property."""
        from kcaa.utils.pcb_footprint_utils import (
            _fp_property_is_hidden,
            find_footprint,
            get_fp_property,
            upsert_fp_property,
        )
        from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

        data = load_pcb(board_copy)
        upsert_fp_property(find_footprint(data, "R1"), "placement_group", "usb_c", hidden=True)
        save_pcb(board_copy, data)

        result = _run(
            tools["set_footprint_property"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "property_name": "placement_group", "value": "power"}],
                ctx=None,
            )
        )
        assert result.get("success") is True, result

        data = load_pcb(board_copy)
        fp = find_footprint(data, "R1")
        assert get_fp_property(fp, "placement_group") == "power"
        node = next(
            s
            for s in fp
            if isinstance(s, list)
            and len(s) >= 3
            and str(s[0]) == "property"
            and (s[1] if isinstance(s[1], str) else str(s[1])) == "placement_group"
        )
        assert node is not None
        assert _fp_property_is_hidden(node) is True


# ---------------------------------------------------------------------------
# set_footprint_text
# ---------------------------------------------------------------------------


def _reference_field_text(board_path: str) -> str:
    """Return the saved disk text of R1's Reference property node."""
    text = Path(board_path).read_text(encoding="utf-8")
    start = text.index('(property "Reference" "R1"')
    end = text.index('(property "Value"', start)
    return text[start:end]


def _read_text_item(query_tools, board_path: str, reference: str, field: str) -> dict:
    result = _run(
        query_tools["get_footprint_text"](pcb_path=board_path, references=[reference], ctx=None)
    )
    return next(item for item in result["items"] if item["field"] == field)


class TestSetFootprintText:
    def test_writes_geometry_and_style(self, tools, query_tools, board_copy):
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[
                    {
                        "reference": "R1",
                        "field": "Reference",
                        "size_mm": 0.6,
                        "thickness_mm": 0.08,
                        "relative_x": 0.0,
                        "relative_y": -1.2,
                        "rotation_deg": 90.0,
                        "justify": ["left"],
                    }
                ],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        assert result["applied_count"] == 1
        assert result["failure_count"] == 0
        assert "previous" in result["results"][0]
        assert "changed" not in result["results"][0]
        assert result["results"][0]["previous"]["size_mm"] == pytest.approx(1.27)

        node_text = _reference_field_text(board_copy)
        assert "(at 0 -1.2 90)" in node_text
        assert "(font (size 0.6 0.6) (thickness 0.08))" in node_text
        assert "(justify left)" in node_text
        assert "02704fc9-d532-4733-8318-063d4f6fcdc7" in node_text

        item = _read_text_item(query_tools, board_copy, "R1", "Reference")
        assert item["size_mm"] == pytest.approx(0.6)
        assert item["size_width_mm"] == pytest.approx(0.6)
        assert item["thickness_mm"] == pytest.approx(0.08)
        assert item["relative_x"] == pytest.approx(0.0)
        assert item["relative_y"] == pytest.approx(-1.2)
        assert item["x"] == pytest.approx(10.0)
        assert item["y"] == pytest.approx(18.8)
        assert item["rotation_deg"] == pytest.approx(90.0)
        assert item["justify"] == ["left"]
        assert item["mirrored"] is False

    def test_zero_thickness_and_empty_justify_remove_tokens(self, tools, query_tools, board_copy):
        _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[
                    {
                        "reference": "R1",
                        "thickness_mm": 0.08,
                        "justify": ["left"],
                    }
                ],
                ctx=None,
            )
        )
        node_text = _reference_field_text(board_copy)
        assert "(thickness 0.08)" in node_text
        assert "(justify left)" in node_text

        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "thickness_mm": 0, "justify": []}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        node_text = _reference_field_text(board_copy)
        assert "(thickness" not in node_text
        assert "(justify" not in node_text
        item = _read_text_item(query_tools, board_copy, "R1", "Reference")
        assert item["thickness_mm"] == pytest.approx(0.0)
        assert item["justify"] == []

    def test_visibility_toggle_hide_marker(self, tools, query_tools, board_copy):
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "visible": False}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        node_text = _reference_field_text(board_copy)
        assert "(hide yes)" in node_text
        assert node_text.index("(layer ") < node_text.index("(hide yes)")
        assert node_text.index("(hide yes)") < node_text.index("(uuid ")
        assert _read_text_item(query_tools, board_copy, "R1", "Reference")["visible"] is False

        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "visible": True}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        node_text = _reference_field_text(board_copy)
        assert "(hide yes)" not in node_text
        assert _read_text_item(query_tools, board_copy, "R1", "Reference")["visible"] is True

    def test_visibility_is_idempotent(self, tools, board_copy):
        # Normalize the saved layout first so byte comparisons reflect the
        # visibility operation, not the initial pretty-printed fixture.
        _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "thickness_mm": 0}],
                ctx=None,
            )
        )
        before_visible = _reference_field_text(board_copy)
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "visible": True}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        assert _reference_field_text(board_copy) == before_visible

        _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "visible": False}],
                ctx=None,
            )
        )
        hidden_node = _reference_field_text(board_copy)
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "visible": False}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        assert _reference_field_text(board_copy) == hidden_node

    def test_absolute_position_on_rotated_footprint(self, tools, query_tools, rotated_board_copy):
        result = _run(
            tools["set_footprint_text"](
                pcb_path=rotated_board_copy,
                items=[{"reference": "R1", "x": 12.0, "y": 18.0}],
                ctx=None,
            )
        )
        assert result["success"] is True, result

        item = _read_text_item(query_tools, rotated_board_copy, "R1", "Reference")
        theta = math.radians(30.0)
        offset_x = 12.0 - 10.0
        offset_y = 18.0 - 20.0
        expected_dx = offset_x * math.cos(theta) - offset_y * math.sin(theta)
        expected_dy = offset_x * math.sin(theta) + offset_y * math.cos(theta)
        assert item["relative_x"] == pytest.approx(expected_dx)
        assert item["relative_y"] == pytest.approx(expected_dy)
        assert item["x"] == pytest.approx(12.0)
        assert item["y"] == pytest.approx(18.0)

    def test_only_target_field_changes(self, tools, query_tools, board_copy):
        before = _run(query_tools["get_footprint_text"](pcb_path=board_copy, ctx=None))["items"]
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "field": "Reference", "size_mm": 0.5}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        after = _run(query_tools["get_footprint_text"](pcb_path=board_copy, ctx=None))["items"]

        before_by_key = {(item["reference"], item["field"]): item for item in before}
        after_by_key = {(item["reference"], item["field"]): item for item in after}
        assert set(before_by_key) == set(after_by_key)
        for key, item in before_by_key.items():
            if key == ("R1", "Reference"):
                assert after_by_key[key]["size_mm"] == pytest.approx(0.5)
            else:
                assert after_by_key[key] == item

    def test_partial_apply_keeps_writing_valid_items(self, tools, query_tools, board_copy):
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[
                    {"reference": "R1", "field": "Reference", "size_mm": 0.5},
                    {"reference": "U99", "size_mm": 0.5},
                    {"reference": "R1", "field": "NoSuchField", "size_mm": 0.5},
                ],
                ctx=None,
            )
        )
        assert result["success"] is False
        assert result["applied_count"] == 1
        assert result["failure_count"] == 2
        assert "error" in result["results"][1]
        assert result["results"][1]["reference"] == "U99"
        assert result["results"][1]["field"] == "Reference"
        assert "get_footprint_text" in result["results"][2]["error"]
        assert result["results"][2]["reference"] == "R1"
        assert result["results"][2]["field"] == "NoSuchField"
        assert result["backup_path"] is not None
        assert os.path.isfile(result["backup_path"])
        item = _read_text_item(query_tools, board_copy, "R1", "Reference")
        assert item["size_mm"] == pytest.approx(0.5)

    def test_all_failures_do_not_write(self, tools, board_copy):
        before = Path(board_copy).read_bytes()
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "U99", "size_mm": 0.5}],
                ctx=None,
            )
        )
        assert result["applied_count"] == 0
        assert result["backup_path"] is None
        assert Path(board_copy).read_bytes() == before
        assert not os.path.exists(board_copy + ".bak")

    @pytest.mark.parametrize(
        "items,match",
        [
            ([{"reference": "R1", "size_mm": 0.5, "bogus": 1}], "bogus"),
            ([{"reference": "R1", "x": 1.0, "relative_y": 0.0}], "must not mix"),
            ([{"reference": "R1", "field": "Reference"}], "at least one"),
            (
                [{"reference": "R1", "justify": ["left", "right"]}],
                "both 'left' and 'right'",
            ),
            ([{"reference": "R1", "justify": ["diagonal"]}], "invalid justify flags"),
            ([{"reference": "R1", "size_mm": 0}], "size_mm must be > 0"),
            (
                [
                    {"reference": "R1", "size_mm": 0.5},
                    {"reference": "R1", "field": "reference", "size_mm": 0.6},
                ],
                "duplicate",
            ),
            (
                [{"reference": "R1", "justify": ["top", "bottom"]}],
                "both 'top' and 'bottom'",
            ),
            ([{"reference": "R1", "thickness_mm": -0.1}], "thickness_mm must be >= 0"),
            ([{"reference": "R1", "visible": "no"}], "visible must be a boolean"),
            (
                [{"reference": "R1", "size_mm": float("nan")}],
                "size_mm must be a finite number",
            ),
            ([{"reference": "R1", "x": float("inf")}], "x must be a finite number"),
        ],
    )
    def test_rejects_invalid_batch_without_writing(self, tools, board_copy, items, match):
        before = Path(board_copy).read_bytes()
        result = _run(tools["set_footprint_text"](pcb_path=board_copy, items=items, ctx=None))
        assert "error" in result, result
        assert match in result["error"]
        if "bogus" in items[0]:
            assert "Valid:" in result["error"]
        assert Path(board_copy).read_bytes() == before

    def test_justify_left_and_mirror(self, tools, query_tools, board_copy):
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "justify": ["left", "mirror"]}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        assert "(justify left mirror)" in _reference_field_text(board_copy)
        item = _read_text_item(query_tools, board_copy, "R1", "Reference")
        assert item["justify"] == ["left", "mirror"]
        assert item["mirrored"] is True

    def test_size_width_only_preserves_height(self, tools, query_tools, board_copy):
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "size_width_mm": 1.45}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        assert "(size 1.27 1.45)" in _reference_field_text(board_copy)
        item = _read_text_item(query_tools, board_copy, "R1", "Reference")
        assert item["size_mm"] == pytest.approx(1.27)
        assert item["size_width_mm"] == pytest.approx(1.45)

        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "size_mm": 0.6, "size_width_mm": 1.45}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        assert "(size 0.6 1.45)" in _reference_field_text(board_copy)
        item = _read_text_item(query_tools, board_copy, "R1", "Reference")
        assert item["size_mm"] == pytest.approx(0.6)
        assert item["size_width_mm"] == pytest.approx(1.45)

    def test_rotation_on_rotated_footprint_keeps_position(
        self, tools, query_tools, rotated_board_copy
    ):
        before = _read_text_item(query_tools, rotated_board_copy, "R1", "Reference")
        result = _run(
            tools["set_footprint_text"](
                pcb_path=rotated_board_copy,
                items=[{"reference": "R1", "rotation_deg": 90}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        assert "(at 0 0 90)" in _reference_field_text(rotated_board_copy)
        after = _read_text_item(query_tools, rotated_board_copy, "R1", "Reference")
        assert after["rotation_deg"] == pytest.approx(90.0)
        assert after["x"] == pytest.approx(before["x"])
        assert after["y"] == pytest.approx(before["y"])
        assert after["relative_x"] == pytest.approx(before["relative_x"])
        assert after["relative_y"] == pytest.approx(before["relative_y"])

    def test_preserves_unknown_tokens(self, tools, board_copy):
        path = Path(board_copy)
        text = path.read_text(encoding="utf-8")
        anchor = '(property "Reference" "R1"\n\t\t\t(at 0 0 0)\n\t\t\t(layer "F.SilkS")'
        assert anchor in text
        path.write_text(text.replace(anchor, anchor + "\n\t\t\t(locked yes)", 1), encoding="utf-8")

        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "size_mm": 0.5}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        node_text = _reference_field_text(board_copy)
        assert "(locked yes)" in node_text
        assert "02704fc9-d532-4733-8318-063d4f6fcdc7" in node_text

    def test_x_only_keeps_y(self, tools, query_tools, board_copy):
        before = _read_text_item(query_tools, board_copy, "R1", "Reference")
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "x": 12.0}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        after = _read_text_item(query_tools, board_copy, "R1", "Reference")
        assert after["x"] == pytest.approx(12.0)
        assert after["y"] == pytest.approx(before["y"])

    def test_field_name_is_case_insensitive(self, tools, query_tools, board_copy):
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "field": "reference", "size_mm": 0.5}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        assert result["results"][0]["field"] == "Reference"
        assert _read_text_item(query_tools, board_copy, "R1", "Reference")["size_mm"] == (
            pytest.approx(0.5)
        )

    def test_justify_duplicates_are_deduped(self, tools, query_tools, board_copy):
        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "justify": ["left", "left"]}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        node_text = _reference_field_text(board_copy)
        assert "(justify left)" in node_text
        assert "(justify left left)" not in node_text
        assert _read_text_item(query_tools, board_copy, "R1", "Reference")["justify"] == ["left"]

    def test_back_side_world_position_and_write_round_trip(self, tools, query_tools, tmp_path):
        # Measured with KiCad 10.0.6 pcbnew for footprint (30, 40) at 30°,
        # B.Cu, field local offset (5, 10):
        #   GetPosition() -> (39.330127, 46.160254)
        #   SetPosition((12, 18)) -> GetFPRelativePosition()
        #                        -> (-4.588457, -28.052559)
        board = tmp_path / "back_side.kicad_pcb"
        board.write_text(
            "(kicad_pcb\n"
            "\t(version 20260206)\n"
            '\t(generator "pcbnew")\n'
            "\t(layers\n"
            '\t\t(0 "F.Cu" signal)\n'
            '\t\t(2 "B.Cu" signal)\n'
            "\t)\n"
            '\t(footprint "Test:R1"\n'
            '\t\t(layer "B.Cu")\n'
            "\t\t(at 30 40 30)\n"
            '\t\t(property "Reference" "R1"\n'
            "\t\t\t(at 5 10 0)\n"
            '\t\t\t(layer "B.SilkS")\n'
            "\t\t\t(effects (font (size 1.27 1.27)))\n"
            "\t\t)\n"
            "\t)\n"
            ")\n",
            encoding="utf-8",
        )
        item = _read_text_item(query_tools, str(board), "R1", "Reference")
        assert item["x"] == pytest.approx(39.330127, abs=1e-6)
        assert item["y"] == pytest.approx(46.160254, abs=1e-6)
        assert item["relative_x"] == pytest.approx(5.0)
        assert item["relative_y"] == pytest.approx(10.0)

        result = _run(
            tools["set_footprint_text"](
                pcb_path=str(board),
                items=[{"reference": "R1", "x": 12.0, "y": 18.0}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        item = _read_text_item(query_tools, str(board), "R1", "Reference")
        assert item["relative_x"] == pytest.approx(-4.588457, abs=1e-6)
        assert item["relative_y"] == pytest.approx(-28.052559, abs=1e-6)
        assert item["x"] == pytest.approx(12.0)
        assert item["y"] == pytest.approx(18.0)

    def test_flip_then_set_angle_compares_mod_180(self, tools, query_tools, board_copy):
        from kcaa.utils.pcb_footprint_utils import find_footprint, flip_fp_geometry
        from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

        _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "rotation_deg": 270}],
                ctx=None,
            )
        )
        data = load_pcb(board_copy)
        flip_fp_geometry(find_footprint(data, "R1"))
        save_pcb(board_copy, data)

        flipped = _read_text_item(query_tools, board_copy, "R1", "Reference")
        # A flip rewrites the stored angle into [0, 180): 270 becomes 90.
        # Raw values differ by 180, but the drawn orientation is identical.
        assert flipped["rotation_deg"] == pytest.approx(90.0)
        assert flipped["rotation_deg"] % 180 == pytest.approx(270.0 % 180)

        result = _run(
            tools["set_footprint_text"](
                pcb_path=board_copy,
                items=[{"reference": "R1", "rotation_deg": 270}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        written = _read_text_item(query_tools, board_copy, "R1", "Reference")
        assert written["rotation_deg"] == pytest.approx(270.0)
        # Raw values need not match across a flip; only mod-180 orientation does.
        assert written["rotation_deg"] % 180 == pytest.approx(270.0 % 180)

    def test_flip_after_local_offset_end_to_end(self, tools, query_tools, tmp_path):
        # Sequence differs from the static B.Cu test: the field local offset
        # (5, 10) is set while the footprint is on F.Cu, then the footprint is
        # flipped.  Measured with KiCad 10.0.6 pcbnew:
        #   before flip: F.Cu, footprint (30, 40, 30), field local (5, 10),
        #                world (39.330127, 46.160254)
        #   Flip():      B.Cu, footprint (30, 40, 150), field local (5, -10),
        #                world (20.669873, 46.160254)
        #   SetPosition((12, 18)) -> GetFPRelativePosition()
        #                -> (26.588457, 10.052559)
        from kcaa.utils.pcb_footprint_utils import (
            find_footprint,
            flip_fp_geometry,
            flip_fp_layers,
            get_fp_at,
            get_fp_layer,
        )
        from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

        board = tmp_path / "flip_sequence.kicad_pcb"
        board.write_text(
            "(kicad_pcb\n"
            "\t(version 20260206)\n"
            '\t(generator "pcbnew")\n'
            "\t(layers\n"
            '\t\t(0 "F.Cu" signal)\n'
            '\t\t(2 "B.Cu" signal)\n'
            "\t)\n"
            '\t(footprint "Test:R1"\n'
            '\t\t(layer "F.Cu")\n'
            "\t\t(at 30 40 30)\n"
            '\t\t(property "Reference" "R1"\n'
            "\t\t\t(at 5 10 0)\n"
            '\t\t\t(layer "F.SilkS")\n'
            "\t\t\t(effects (font (size 1.27 1.27)))\n"
            "\t\t)\n"
            "\t)\n"
            ")\n",
            encoding="utf-8",
        )

        data = load_pcb(str(board))
        fp = find_footprint(data, "R1")
        flip_fp_geometry(fp)
        flip_fp_layers(fp)
        save_pcb(str(board), data)

        fp = find_footprint(load_pcb(str(board)), "R1")
        assert get_fp_layer(fp) == "B.Cu"
        assert get_fp_at(fp) == pytest.approx((30.0, 40.0, 150.0))
        item = _read_text_item(query_tools, str(board), "R1", "Reference")
        assert item["layer"] == "B.SilkS"
        assert item["relative_x"] == pytest.approx(5.0)
        assert item["relative_y"] == pytest.approx(-10.0)
        assert item["x"] == pytest.approx(20.669873, abs=1e-6)
        assert item["y"] == pytest.approx(46.160254, abs=1e-6)

        result = _run(
            tools["set_footprint_text"](
                pcb_path=str(board),
                items=[{"reference": "R1", "x": 12.0, "y": 18.0}],
                ctx=None,
            )
        )
        assert result["success"] is True, result
        item = _read_text_item(query_tools, str(board), "R1", "Reference")
        assert item["relative_x"] == pytest.approx(26.588457, abs=1e-6)
        assert item["relative_y"] == pytest.approx(10.052559, abs=1e-6)
        assert item["x"] == pytest.approx(12.0)
        assert item["y"] == pytest.approx(18.0)
