"""Tests for placement_helpers (sheet info + internal free-region search)."""

import asyncio
import os
from pathlib import Path
import shutil
import tempfile
from unittest.mock import MagicMock, patch

import pytest

SCHEMATIC_PATH = str(Path(__file__).parent / "fixtures/tools_test.kicad_sch")
TEST_SYM_PATH = str(Path(__file__).parent / "fixtures/test_symbols.kicad_sym")

_LIB_NAME = "Device"
_SYM_NAME = "R_Small"


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _placement_tools() -> dict:
    from kcaa.tools.placement_helpers import register_placement_helpers

    mock = _MockMCP()
    register_placement_helpers(mock)
    return mock.tools


def _component_tools() -> dict:
    from kcaa.tools.symbol_edit_tools import register_symbol_edit_tools

    mock = _MockMCP()
    register_symbol_edit_tools(mock)
    return mock.tools


def _make_temp_copy() -> str:
    tmp = tempfile.NamedTemporaryFile(suffix=".kicad_sch", delete=False)
    tmp.close()
    shutil.copy(SCHEMATIC_PATH, tmp.name)
    return tmp.name


def _make_mock_manager() -> MagicMock:
    mgr = MagicMock()
    lib_rec = MagicMock()
    lib_rec.file_path = TEST_SYM_PATH
    lib_rec.mtime = 0.0
    lib_rec.file_size = 0
    sym_rec = MagicMock()
    sym_rec.file_index = 0
    mgr.get_library_by_name.return_value = lib_rec
    mgr.get_symbol.return_value = sym_rec
    return mgr


@pytest.fixture()
def tmp_sch():
    path = _make_temp_copy()
    yield path
    for p in [path, path + ".bak"]:
        if os.path.exists(p):
            os.unlink(p)


class TestSheetInfo:
    def test_returns_paper_and_drawing_area(self, tmp_sch):
        tools = _placement_tools()
        info = tools["get_schematic_sheet_info"](tmp_sch)
        assert "paper" in info
        assert info["paper"]["width_mm"] > 0
        assert info["paper"]["height_mm"] > 0
        assert info["grid_mm"] == 1.27
        assert info["drawing_area"]["min_x"] == 0.0
        assert info["drawing_area"]["min_y"] == 0.0
        tb = info["title_block_default"]
        rec = info["recommended_area"]
        assert tb["max_x"] == info["paper"]["width_mm"]
        assert rec["max_y"] <= tb["min_y"]
        assert set(tools) == {"get_schematic_sheet_info"}

    def test_missing_file_returns_error(self):
        tools = _placement_tools()
        out = tools["get_schematic_sheet_info"]("/nonexistent.kicad_sch")
        assert "error" in out


class TestFreeRegionHelper:
    def test_returns_grid_aligned_candidates(self, tmp_sch):
        from kcaa.tools.placement_helpers import PlacementHelpers

        out = PlacementHelpers.find_free_region(
            schematic_path=tmp_sch, width=10.0, height=10.0, max_candidates=3
        )
        assert "candidates" in out
        assert len(out["candidates"]) > 0
        for cand in out["candidates"]:
            x = cand["origin"]["x"]
            y = cand["origin"]["y"]
            assert abs(round(x / 1.27) * 1.27 - x) < 1e-6
            assert abs(round(y / 1.27) * 1.27 - y) < 1e-6
            bb = cand["bbox"]
            assert bb["max_x"] - bb["min_x"] == pytest.approx(10.0)
            assert bb["max_y"] - bb["min_y"] == pytest.approx(10.0)

    def test_avoids_existing_components(self, tmp_sch):
        from kcaa.tools.placement_helpers import PlacementHelpers

        comps = _component_tools()
        mgr = _make_mock_manager()
        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            res = asyncio.run(
                comps["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name=_LIB_NAME,
                    symbol_name=_SYM_NAME,
                    x=80.0,
                    y=80.0,
                )
            )
        assert res["success"], res
        bb = res["body_bbox"]
        assert bb is not None

        out = PlacementHelpers.find_free_region(
            schematic_path=tmp_sch, width=5.0, height=5.0, max_candidates=20, margin=2.54
        )
        for cand in out["candidates"]:
            cb = cand["bbox"]
            sep = (
                cb["max_x"] <= bb["min_x"]
                or cb["min_x"] >= bb["max_x"]
                or cb["max_y"] <= bb["min_y"]
                or cb["min_y"] >= bb["max_y"]
            )
            assert sep, f"candidate {cb} overlaps placed bbox {bb}"

    def test_avoids_sheet_symbols(self, tmp_sch):
        sheet_x, sheet_y, sheet_w, sheet_h = 50.0, 50.0, 60.0, 40.0
        mock_sheets = {
            "sheets": [
                {
                    "uuid": "test-uuid",
                    "sheet_name": "TestSheet",
                    "sheet_file": "child.kicad_sch",
                    "position": {"x": sheet_x, "y": sheet_y},
                    "size": {"width": sheet_w, "height": sheet_h},
                    "pins": [],
                }
            ]
        }
        from kcaa.tools.placement_helpers import PlacementHelpers

        with patch("kcaa.tools.sheet_tools._list_sheet_symbols_impl", return_value=mock_sheets):
            out = PlacementHelpers.find_free_region(
                schematic_path=tmp_sch,
                width=5.0,
                height=5.0,
                max_candidates=20,
                margin=2.54,
            )
        assert "candidates" in out
        sheet_bb = {
            "min_x": sheet_x,
            "min_y": sheet_y,
            "max_x": sheet_x + sheet_w,
            "max_y": sheet_y + sheet_h,
        }
        for cand in out["candidates"]:
            cb = cand["bbox"]
            sep = (
                cb["max_x"] <= sheet_bb["min_x"]
                or cb["min_x"] >= sheet_bb["max_x"]
                or cb["max_y"] <= sheet_bb["min_y"]
                or cb["min_y"] >= sheet_bb["max_y"]
            )
            assert sep, f"candidate {cb} overlaps sheet bbox {sheet_bb}"

    def test_invalid_dimensions_error(self, tmp_sch):
        from kcaa.tools.placement_helpers import PlacementHelpers

        out = PlacementHelpers.find_free_region(schematic_path=tmp_sch, width=0.0, height=10.0)
        assert "error" in out

    def test_oversized_request_returns_no_candidates(self, tmp_sch):
        from kcaa.tools.placement_helpers import PlacementHelpers

        out = PlacementHelpers.find_free_region(
            schematic_path=tmp_sch, width=10000.0, height=10000.0
        )
        assert out["candidates"] == []

    def test_prefer_near_bias_returns_valid_candidate(self, tmp_sch):
        from kcaa.tools.placement_helpers import PlacementHelpers

        result = PlacementHelpers.find_free_region(
            schematic_path=tmp_sch,
            width=5.08,
            height=5.08,
            prefer_near={"x": 200.0, "y": 150.0},
            max_candidates=1,
        )
        cand = (result.get("candidates") or [None])[0]
        assert cand is not None
        origin = cand["origin"]
        # The fixture content is near y=100; the biased result should stay in
        # the lower half of the sheet rather than the far-left top-left cell.
        assert origin["y"] > 100.0


class TestAddSymbolBodyBbox:
    def test_add_returns_body_bbox(self, tmp_sch):
        comps = _component_tools()
        mgr = _make_mock_manager()
        with patch("kcaa.tools.symbol_edit_tools._get_index_manager", return_value=mgr):
            res = asyncio.run(
                comps["add_symbol_to_schematic"](
                    schematic_path=tmp_sch,
                    library_name=_LIB_NAME,
                    symbol_name=_SYM_NAME,
                    x=100.0,
                    y=100.0,
                )
            )
        assert res["success"], res
        bb = res["body_bbox"]
        assert bb is not None
        assert bb["max_x"] > bb["min_x"]
        assert bb["max_y"] > bb["min_y"]


_HPWL_BOARD = """(kicad_pcb
    (version 20260206)
    (generator "pcbnew")
    (generator_version "10.0")
    (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
    (footprint "Test:U1"
        (layer "F.Cu")
        (at 10 10)
        (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "A"))
        (pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net "B"))
        (pad "3" smd rect (at 4 0) (size 0.5 0.5) (layers "F.Cu") (net "ONLY"))
    )
    (footprint "Test:U2"
        (layer "F.Cu")
        (at 30 20)
        (property "Reference" "U2" (at 0 0 0) (layer "F.SilkS"))
        (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "A"))
        (pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net "B"))
    )
)
"""


def test_per_net_hpwl_is_encounter_ordered_and_skips_single_pad_nets(tmp_path: Path) -> None:
    """Each net is one bbox; single-pad nets are absent from the dict."""
    from kcaa.tools.pcb_placement_helpers import per_net_hpwl
    from kcaa.utils.pcb_sexp_utils import load_pcb

    path = tmp_path / "board.kicad_pcb"
    path.write_text(_HPWL_BOARD, encoding="utf-8")

    assert per_net_hpwl(load_pcb(str(path))) == {"A": 30.0, "B": 30.0}


def test_board_net_names_includes_single_pad_and_sorts(tmp_path: Path) -> None:
    """The report surface covers every pad net, sorted and unique."""
    from kcaa.tools.pcb_placement_helpers import board_net_names
    from kcaa.utils.pcb_sexp_utils import load_pcb

    path = tmp_path / "board.kicad_pcb"
    path.write_text(_HPWL_BOARD, encoding="utf-8")

    assert board_net_names(load_pcb(str(path))) == ["A", "B", "ONLY"]


def test_system_prompt_mentions_skill_catalog_and_core_rules():
    from kicad_plugin.llm_client import build_system_prompt

    rendered = build_system_prompt("CTX")
    for needle in (
        "schematic_plan_placement",
        "schematic_apply_placement_plan",
        "1.27",
        "Y DOWN",
        "get_schematic_sheet_info",
        "list_skills()",
        "get_skill(name)",
        "# Skills",
        "schematic-placement",
        "schematic-wiring",
        "pcb-query",
        "pcb-placement",
        "pcb-outline",
        "pcb-footprint-library",
    ):
        assert needle in rendered, f"prompt missing {needle!r}"
    for forbidden in (
        "# Geometry you get for free",
        "# Recommended placement workflow",
        "# Wiring strategy",
        "# Spacing & layout rules",
        "# PCB query workflow",
        "# PCB placement workflow",
        "# PCB group operations",
        "# Board outline workflow",
        "# Footprint library workflow",
        "add_wire(",
        "create_junction",
    ):
        assert forbidden not in rendered, f"prompt still references {forbidden!r}"
    assert "CTX" in rendered
