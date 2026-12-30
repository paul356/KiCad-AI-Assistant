"""Unit tests for kcaa/tools/render_board_tools.py.

Covers the #152 render enhancements (pad-label drawing baseline with
short labels and an in-frame flip near the frame edges, label collision
avoidance, region / zoom rendering, footprint reference labels and
pad-coordinate reporting) and circle shape support (gr_circle / fp_circle
parsing with center coordinate, bounding box with circular geometry,
multi-layer rendering, and robust drawing of malformed entries).
"""

import ast
import asyncio
import inspect
import math
import os
import struct

import matplotlib.colors as mcolors
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import pytest

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
BOARD_FIXTURE = os.path.join(FIXTURE_DIR, "test_board.kicad_pcb")
SIDES_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_sides.kicad_pcb")

from kcaa.tools import pcb_query_tools as _pcb_query_module  # noqa: E402
from kcaa.tools import render_board_tools as _render_module  # noqa: E402
from kcaa.tools.render_board_tools import (  # noqa: E402
    _BG_COLOR,
    _MAX_RENDER_WIDTH_PX,
    _SILK_COLOR,
    BoardData,
    _board_outline,
    _bounds,
    _draw_arc,
    _draw_board_layers,
    _draw_shape,
    _new_board_figure,
    _parse_shape,
    estimate_image_token_cost,
    parse_board,
    render_board,
)

FIXTURE_PADS = 6  # R1.1/2, C1.1/2 (F.Cu), J1.1/2 (thru-hole, full stack)


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.render_board_tools import register_render_board_tools

    mock = _MockMCP()
    register_render_board_tools(mock)
    return mock.tools


def _run(coro) -> tuple[str, object]:
    return asyncio.run(coro)


def _png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "expected a PNG payload"
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _signed_deg(deg: float) -> float:
    """Map matplotlib's [0, 360) artist rotation back to (-180, 180].

    matplotlib stores ``ax.text(rotation=-45)`` as 315; the render code
    speaks in signed degrees, so compare in that domain.
    """
    deg %= 360.0
    return deg - 360.0 if deg > 180.0 else deg


def _write_synthetic_board(path: str, pad_specs: list[tuple[str, float, float]]) -> str:
    """Write a tiny board with one footprint per ``(ref, x, y)`` pad spec.

    Pads are 0.5 mm square on F.Cu at the given world position (footprint
    at origin).  Position nearly-identical pads to force label collisions.
    """
    lines = [
        "(kicad_pcb",
        "\t(version 20260206)",
        '\t(generator "pcbnew")',
        '\t(generator_version "10.0")',
        "\t(general",
        "\t\t(thickness 1.6)",
        "\t)",
        '\t(paper "A4")',
        "\t(layers",
        '\t\t(0 "F.Cu" signal)',
        '\t\t(31 "B.Cu" signal)',
        "\t)",
    ]
    for i, (ref, x, y) in enumerate(pad_specs):
        lines.extend(
            [
                '\t(footprint "Resistor_SMD:R_0402_1005Metric"',
                '\t\t(layer "F.Cu")',
                f'\t\t(uuid "00000000-0000-0000-0000-{i:012d}")',
                "\t\t(at 0 0 0)",
                f'\t\t(property "Reference" "{ref}")',
                '\t\t(property "Value" "R")',
                '\t\t(pad "1" smd rect',
                f"\t\t\t(at {x} {y})",
                "\t\t\t(size 0.5 0.5)",
                '\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")',
                "\t\t)",
                "\t)",
            ]
        )
    lines.append(")")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return str(path)


def _dense_board_path(tmp_path) -> str:
    # 12 pads packed at 0.25 mm pitch in a row: labels (0.6 mm offset,
    # ~1.2 mm wide) are guaranteed to overlap regardless of side chosen.
    return _write_synthetic_board(
        str(tmp_path / "dense.kicad_pcb"), [("U11", i * 0.25, 0.0) for i in range(12)]
    )


def _sparse_board_path(tmp_path) -> str:
    # 4 pads 10 mm apart: labels can never collide.
    return _write_synthetic_board(
        str(tmp_path / "sparse.kicad_pcb"),
        [("R1", 0.0, 0.0), ("R2", 10.0, 0.0), ("R3", 0.0, 10.0), ("R4", 10.0, 10.0)],
    )


def test_parse_gr_circle():
    """Verify gr_circle parses center, end, and aliases start."""
    circle_node = [
        "gr_circle",
        ["center", 25.0, 20.0],
        ["end", 27.0, 20.0],
        ["stroke", ["width", 0.1], ["type", "solid"]],
        ["layer", "Edge.Cuts"],
    ]
    entry = _parse_shape(circle_node, (0.0, 0.0, 0.0))
    assert entry is not None
    assert entry["kind"] == "gr_circle"
    assert entry["layer"] == "Edge.Cuts"
    assert entry["center"] == (25.0, 20.0)
    assert entry["start"] == (25.0, 20.0)
    assert entry["end"] == (27.0, 20.0)


def test_parse_fp_circle_with_transform():
    """Verify fp_circle applies footprint offset and rotation to center and end."""
    # Footprint at (10, 10), rotated 90 degrees CCW
    fp_at = (10.0, 10.0, 90.0)
    circle_node = [
        "fp_circle",
        ["center", 5.0, 0.0],
        ["end", 5.0, 2.0],
        ["stroke", ["width", 0.15], ["type", "solid"]],
        ["layer", "F.CrtYd"],
    ]
    entry = _parse_shape(circle_node, fp_at)
    assert entry is not None
    assert entry["kind"] == "fp_circle"
    assert entry["layer"] == "F.CrtYd"
    # (5, 0) rotated 90 deg -> (0, -5) in Y-down -> world (10, 5)
    assert math.isclose(entry["center"][0], 10.0, abs_tol=1e-5)
    assert math.isclose(entry["center"][1], 5.0, abs_tol=1e-5)
    assert entry["start"] == entry["center"]
    # Radius must be invariant under rigid transform
    r = math.hypot(entry["end"][0] - entry["center"][0], entry["end"][1] - entry["center"][1])
    assert math.isclose(r, 2.0, abs_tol=1e-5)


def test_parse_circle_legacy_start_fallback():
    """Verify circle with start node (legacy) still populates center."""
    circle_node = [
        "gr_circle",
        ["start", 15.0, 30.0],
        ["end", 18.0, 30.0],
        ["layer", "Edge.Cuts"],
    ]
    entry = _parse_shape(circle_node, (0.0, 0.0, 0.0))
    assert entry is not None
    assert entry["center"] == (15.0, 30.0)
    assert entry["start"] == (15.0, 30.0)
    assert entry["end"] == (18.0, 30.0)


def test_draw_shape_circle():
    """Verify _draw_shape places a matplotlib Circle patch at center with radius."""
    fig, ax = plt.subplots()
    entry = {
        "kind": "gr_circle",
        "layer": "Edge.Cuts",
        "center": (12.0, 15.0),
        "start": (12.0, 15.0),
        "end": (15.0, 19.0),  # dx=3, dy=4 -> radius=5
    }
    _draw_shape(ax, entry, color="green", lw=1.0, alpha=1.0, zorder=1)
    assert len(ax.patches) == 1
    patch = ax.patches[0]
    assert patch.center == (12.0, 15.0)
    assert math.isclose(patch.radius, 5.0, abs_tol=1e-5)
    plt.close(fig)


def test_draw_shape_malformed_does_not_crash():
    """Verify _draw_shape handles entries missing coordinates gracefully."""
    fig, ax = plt.subplots()
    # Missing end
    _draw_shape(ax, {"kind": "gr_circle", "center": (0.0, 0.0)}, "red", 1.0, 1.0, 1)
    # Missing start/center
    _draw_shape(ax, {"kind": "gr_circle", "end": (1.0, 1.0)}, "red", 1.0, 1.0, 1)
    # Malformed line or rect
    _draw_shape(ax, {"kind": "gr_line"}, "red", 1.0, 1.0, 1)
    _draw_shape(ax, {"kind": "gr_rect"}, "red", 1.0, 1.0, 1)
    _draw_shape(ax, {"kind": "gr_arc"}, "red", 1.0, 1.0, 1)
    assert len(ax.patches) == 0
    plt.close(fig)


def test_bounds_with_circle():
    """Verify _bounds expands bounding box according to circle center and radius."""
    board = BoardData()
    board.edges = [
        {
            "kind": "gr_circle",
            "layer": "Edge.Cuts",
            "center": (50.0, 50.0),
            "end": (60.0, 50.0),  # radius = 10 -> x in [40, 60], y in [40, 60]
        }
    ]
    xmin, ymin, xmax, ymax = _bounds(board, [])
    # _bounds applies pad = 2.0
    assert math.isclose(xmin, 40.0 - 2.0, abs_tol=1e-5)
    assert math.isclose(ymin, 40.0 - 2.0, abs_tol=1e-5)
    assert math.isclose(xmax, 60.0 + 2.0, abs_tol=1e-5)
    assert math.isclose(ymax, 60.0 + 2.0, abs_tol=1e-5)


def test_render_board_with_circles(tmp_path):
    """Verify render_board completes without error across all layer views for board with circles."""
    board_sexp = """(kicad_pcb
  (version 20240108)
  (generator "kicad_ai_assistant_test")
  (generator_version "10.0")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (36 "B.SilkS" user)
    (37 "F.SilkS" user)
    (44 "Edge.Cuts" user)
    (48 "B.CrtYd" user)
    (49 "F.CrtYd" user)
  )
  (gr_line (start 0 0) (end 100 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 100 0) (end 100 80) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 100 80) (end 0 80) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 0 80) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_circle (center 10 10) (end 12 10) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_circle (center 90 10) (end 92 10) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (footprint "Test:CircleMount"
    (layer "F.Cu")
    (at 50 40 0)
    (fp_circle (center 0 0) (end 3 0) (stroke (width 0.15) (type solid)) (layer "Edge.Cuts"))
    (fp_circle (center 0 0) (end 5 0) (stroke (width 0.15) (type solid)) (layer "F.CrtYd"))
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))
  )
)
"""
    pcb_file = tmp_path / "circle_test.kicad_pcb"
    pcb_file.write_text(board_sexp)

    for layer in (None, "F.Cu", "B.Cu"):
        lines, png, report = render_board(str(pcb_file), layer=layer)
        assert len(png) > 1000
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        assert report["copper_layers"] == ["F.Cu", "B.Cu"]


def _silk_ref_board_path(tmp_path) -> str:
    """One footprint ("U7") with pads at (10,0)/(20,0) and a silkscreen
    reference text anchored at (0,0) — away from the pads, so a region zoom
    around the pads excludes the silk text while full-board views show it.
    """
    lines = [
        "(kicad_pcb",
        "\t(version 20260206)",
        '\t(generator "pcbnew")',
        '\t(generator_version "10.0")',
        "\t(general",
        "\t\t(thickness 1.6)",
        "\t)",
        '\t(paper "A4")',
        "\t(layers",
        '\t\t(0 "F.Cu" signal)',
        '\t\t(31 "B.Cu" signal)',
        "\t)",
        '\t(footprint "Resistor_SMD:R_0402_1005Metric"',
        '\t\t(layer "F.Cu")',
        '\t\t(uuid "00000000-0000-0000-0000-0000000000f0")',
        "\t\t(at 0 0 0)",
        '\t\t(property "Reference" "U7" (at 0 0) (layer "F.SilkS")',
        "\t\t\t(effects (font (size 1 1) (thickness 0.15)))",
        "\t\t)",
        '\t\t(property "Value" "R")',
        '\t\t(pad "1" smd rect',
        "\t\t\t(at 10 0)",
        "\t\t\t(size 0.5 0.5)",
        '\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")',
        "\t\t)",
        '\t\t(pad "2" smd rect',
        "\t\t\t(at 20 0)",
        "\t\t\t(size 0.5 0.5)",
        '\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")',
        "\t\t)",
        "\t)",
        ")",
    ]
    path = tmp_path / "silk_ref.kicad_pcb"
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return str(path)


def _cutout_board_path(tmp_path) -> str:
    """Board with a rect outline (gr_line chain), an internal gr_rect
    opening, a footprint-level fp_rect opening (LED window), plus a corner
    gr_circle sitting exactly on the outline corner (a rounding, not a
    hole) — the fixture for Edge.Cuts cutout rendering.
    """
    lines = [
        "(kicad_pcb",
        "\t(version 20260206)",
        '\t(generator "pcbnew")',
        '\t(generator_version "10.0")',
        "\t(general",
        "\t\t(thickness 1.6)",
        "\t)",
        '\t(paper "A4")',
        "\t(layers",
        '\t\t(0 "F.Cu" signal)',
        '\t\t(31 "B.Cu" signal)',
        '\t\t(44 "Edge.Cuts" user)',
        "\t)",
        # Outer outline: 100 x 60 mm rectangle.
        '\t(gr_line (start 0 0) (end 100 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))',
        '\t(gr_line (start 100 0) (end 100 60) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))',
        '\t(gr_line (start 100 60) (end 0 60) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))',
        '\t(gr_line (start 0 60) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))',
        # Corner rounding circle: center on the outline corner.
        '\t(gr_circle (center 0 0) (end 5 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))',
        # Internal rectangular opening.
        '\t(gr_rect (start 40 20) (end 50 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))',
        # Internal circular opening.
        '\t(gr_circle (center 80 50) (end 83 50) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))',
        # Footprint-level rectangular opening (Smart LED window).
        '\t(footprint "Test:LED"',
        '\t\t(layer "F.Cu")',
        '\t\t(uuid "00000000-0000-0000-0000-0000000000a1")',
        "\t\t(at 70 40 0)",
        '\t\t(fp_rect (start -3 -2) (end 3 2) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))',
        "\t)",
        ")",
    ]
    path = tmp_path / "cutout.kicad_pcb"
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return str(path)


class TestEdgeCutoutHoles:
    """Edge.Cuts internal openings render as background-colored holes."""

    @pytest.fixture
    def board(self, tmp_path):
        return parse_board(_cutout_board_path(tmp_path))

    def _bg_filled(self, ax):
        bg = mcolors.to_rgba(_BG_COLOR)
        return [p for p in ax.patches if p.get_fill() and p.get_facecolor() == bg]

    def test_outline_recovered_with_cutouts(self, board):
        # gr_circle/gr_rect among the edges must not break outline recovery.
        outline = _board_outline(board)
        assert outline is not None
        xs = [p[0] for p in outline]
        ys = [p[1] for p in outline]
        assert min(xs) == 0.0 and max(xs) == 100.0
        assert min(ys) == 0.0 and max(ys) == 60.0

    def test_internal_rects_filled_with_background(self, board):
        fig, ax = plt.subplots()
        _draw_board_layers(ax, board)
        rects = [p for p in self._bg_filled(ax) if isinstance(p, mpatches.Rectangle)]
        # gr_rect (40,20)-(50,30) and fp_rect (67,38)-(73,42) both filled.
        assert len(rects) == 2
        xys = sorted((p.get_xy()[0], p.get_xy()[1]) for p in rects)
        assert xys == [(40.0, 20.0), (67.0, 38.0)]
        plt.close(fig)

    def test_internal_circle_filled_with_background(self, board):
        fig, ax = plt.subplots()
        _draw_board_layers(ax, board)
        fills = [p for p in self._bg_filled(ax) if isinstance(p, mpatches.Circle)]
        assert len(fills) == 1
        assert fills[0].center == (80.0, 50.0)
        plt.close(fig)

    def test_outline_corner_circle_not_filled(self, board):
        fig, ax = plt.subplots()
        _draw_board_layers(ax, board)
        corner = [
            p for p in ax.patches if isinstance(p, mpatches.Circle) and p.center == (0.0, 0.0)
        ]
        assert len(corner) == 1
        assert not corner[0].get_fill()  # ring only — no hole on the outline
        filled_circles = [p for p in self._bg_filled(ax) if isinstance(p, mpatches.Circle)]
        assert all(p.center != (0.0, 0.0) for p in filled_circles)
        plt.close(fig)


class TestRenderBoardBaseline:
    def test_default_render_report_keys(self):
        lines, png, report = render_board(BOARD_FIXTURE)
        assert report["pads"] == FIXTURE_PADS
        assert report["copper_layers"] == ["F.Cu", "B.Cu"]
        # Unchanged baseline fields.
        assert report["connect_pads_requested"] == 0
        assert report["missing_pads"] == []
        assert report["pending_nets"] == []
        assert report["routed_nets"] == []
        # #152 additions, present by default.
        assert report["pad_labels"] > 0
        assert report["label_collisions"] >= 0
        assert isinstance(report["label_skipped"], list)
        # KiCad writes every Reference property on F.SilkS, so the silk text
        # itself is drawn and no fallback label is duplicated (was 3 when the
        # hand-written fixture carried no renderable silk reference).
        assert report["footprint_refs"] == 0
        assert report["footprint_refs_skipped"] == []
        assert len(report["region_bbox"]) == 4
        assert _png_size(png)[0] > 0
        assert len(lines) >= 1

    def test_show_pad_labels_false_draws_none(self):
        _, _, report = render_board(BOARD_FIXTURE, show_pad_labels=False)
        assert report["pad_labels"] == 0
        assert report["label_collisions"] == 0
        assert report["label_skipped"] == []
        # Pad labels stay off; the footprint references are silk text already.
        assert report["footprint_refs"] == 0

    def test_connect_pads_and_layer_still_work(self):
        lines, _, report = render_board(BOARD_FIXTURE, connect_pads=["R1.1", "C1.1"], layer="F.Cu")
        # VCC has no copper track on the regenerated board, so R1.1 and C1.1
        # stay unconnected and the renderer must draw the ratsnest between
        # them instead of reporting the net as already routed.
        assert report["pending_nets"] == ["VCC"]
        assert report["routed_nets"] == []
        assert report["missing_pads"] == []
        assert report["connect_pads_requested"] == 2
        assert any("pending (unrouted) nets=['VCC']" in line for line in lines)
        # Layer filter does not change pad-label collision behavior.
        assert report["pads"] == FIXTURE_PADS

    def test_label_scale_accepted(self):
        _, _, report = render_board(BOARD_FIXTURE, label_scale=0.5)
        assert report["pad_labels"] > 0


class TestExcludeNets:
    """#392: selected nets are dropped from the ratsnest, pads stay drawn.

    Fixture nets: GND (R1.2, J1.1 — already routed by the fixture track),
    VCC (R1.1, C1.1 — unrouted) and NET_A (C1.2, J1.2 — unrouted).
    """

    GND_PADS = ["R1.2", "J1.1"]
    VCC_PADS = ["R1.1", "C1.1"]

    def _render(self, exclude_nets, **kwargs):
        kwargs.setdefault("connect_pads", [*self.GND_PADS, *self.VCC_PADS])
        return render_board(BOARD_FIXTURE, exclude_nets=exclude_nets, **kwargs)

    def test_exact_name_drops_net(self):
        lines, _, report = self._render(["GND"])
        assert report["excluded_nets"] == ["GND"]
        assert report["exclude_nets_unmatched"] == []
        # GND would otherwise be reported as routed; it is dropped whole.
        assert report["routed_nets"] == []
        assert report["pending_nets"] == ["VCC"]
        assert "excluded 1 net(s) (GND)" in "\n".join(lines)

    @pytest.mark.parametrize(
        ("pattern", "hit"),
        [("G*", "GND"), ("G?D", "GND"), ("*CC", "VCC"), ("*C?", "VCC")],
    )
    def test_glob_patterns_drop_net(self, pattern, hit):
        _, _, report = self._render([pattern])
        assert report["excluded_nets"] == [hit]
        assert report["exclude_nets_unmatched"] == []
        assert hit not in report["pending_nets"]
        assert hit not in report["routed_nets"]

    def test_matching_is_case_sensitive(self):
        _, _, report = self._render(["gnd"])
        assert report["excluded_nets"] == []
        assert report["exclude_nets_unmatched"] == ["gnd"]
        assert report["routed_nets"] == ["GND"]  # GND untouched

    def test_unmatched_patterns_keep_input_order(self):
        _, _, report = self._render(["/NOPE", "GND", "/NOPE"])
        assert report["exclude_nets_unmatched"] == ["/NOPE"]
        assert report["excluded_nets"] == ["GND"]

    def test_none_leaves_report_and_lines_unchanged(self):
        kwargs = {"connect_pads": [*self.GND_PADS, *self.VCC_PADS], "include_pad_coords": True}
        baseline_lines, _, baseline = render_board(BOARD_FIXTURE, **kwargs)
        lines, _, explicit = render_board(BOARD_FIXTURE, exclude_nets=None, **kwargs)
        assert explicit == baseline
        assert lines == baseline_lines
        assert "excluded_nets" not in explicit
        assert "exclude_nets_unmatched" not in explicit
        assert not any(line.startswith("exclude_nets:") for line in lines)

    def test_excluded_net_pads_stay_visible(self):
        baseline = self._render(None, include_pad_coords=True)[2]
        filtered = self._render(["GND"], include_pad_coords=True)[2]
        gnd_pads = [p for p in filtered["pads_coords"] if p["net"] == "GND"]
        assert len(gnd_pads) == 2
        assert gnd_pads == [p for p in baseline["pads_coords"] if p["net"] == "GND"]
        assert filtered["pads_coords"] == baseline["pads_coords"]
        assert filtered["pad_labels"] == baseline["pad_labels"]
        assert filtered["pads"] == baseline["pads"]

    def test_reports_all_matched_board_nets(self):
        # `excluded_nets` is board-scoped, like get_ratsnest: patterns are
        # reported even when connect_pads requested no pad of that net.
        _, _, report = render_board(BOARD_FIXTURE, exclude_nets=["GND", "/NOPE"])
        assert report["excluded_nets"] == ["GND"]
        assert report["exclude_nets_unmatched"] == ["/NOPE"]
        assert report["pending_nets"] == []
        assert report["routed_nets"] == []

    def test_partial_connect_pads_still_reports_every_excluded_net(self):
        # connect_pads covers VCC only; GND is still reported as excluded.
        _, _, report = self._render(["GND"], connect_pads=self.VCC_PADS)
        assert report["excluded_nets"] == ["GND"]
        assert report["exclude_nets_unmatched"] == []
        assert report["pending_nets"] == ["VCC"]


class TestPadLabelCollision:
    def test_dense_pads_skip_overlapping_labels(self, tmp_path):
        lines, _, report = render_board(_dense_board_path(tmp_path))
        assert report["pads"] == 12
        assert report["label_collisions"] > 0
        assert len(report["label_skipped"]) == report["label_collisions"]
        assert report["pad_labels"] == report["pads"] - report["label_collisions"]
        # Skipped refs are real pads of the board.
        labels = {f"U11.{i}" for i in range(1, 13)}
        assert all(s in labels for s in report["label_skipped"])
        # The human report tells the caller about the skips.
        assert any("skipped" in line for line in lines)

    def test_sparse_pads_draw_every_label(self, tmp_path):
        _, _, report = render_board(_sparse_board_path(tmp_path))
        assert report["pads"] == 4
        assert report["label_collisions"] == 0
        assert report["label_skipped"] == []
        assert report["pad_labels"] == 4

    def test_collision_count_is_deterministic(self, tmp_path):
        path = _dense_board_path(tmp_path)
        _, _, first = render_board(path)
        _, _, second = render_board(path)
        assert first["label_collisions"] == second["label_collisions"]
        assert first["label_skipped"] == second["label_skipped"]


class TestRegionRendering:
    def test_region_overrides_rendered_bbox(self, tmp_path):
        region = [5.0, 10.0, 25.0, 35.0]
        lines, png, report = render_board(_sparse_board_path(tmp_path), region=region)
        assert report["region_bbox"] == region
        width, height = _png_size(png)
        assert width > 0 and height > 0
        assert len(lines) >= 1

    def test_default_region_bbox_is_full_board(self, tmp_path):
        _, _, default = render_board(_sparse_board_path(tmp_path))
        board = parse_board(_sparse_board_path(tmp_path))
        from kcaa.tools.render_board_tools import _bounds

        xmin, ymin, xmax, ymax = _bounds(board, [])
        assert default["region_bbox"] == pytest.approx([xmin, ymin, xmax, ymax])

    def test_narrow_region_renders_at_full_board_sharpness(self, tmp_path):
        # A 0.5 mm-wide region of a 40 mm-wide board must still render
        # >= ~1600 px wide (dpi floor scales with the rendered width).
        _, png, _ = render_board(_sparse_board_path(tmp_path), region=[0.0, 0.0, 0.5, 0.5])
        width, _ = _png_size(png)
        assert width >= 1590  # int(1600 / fig_w_in) truncates one px at most

    @pytest.mark.parametrize(
        "bad",
        [
            [1.0, 1.0, 1.0],  # wrong length
            [5.0, 5.0, 2.0, 9.0],  # x_min >= x_max
            [5.0, 9.0, 25.0, 2.0],  # y_min >= y_max
        ],
    )
    def test_invalid_region_raises(self, tmp_path, bad):
        with pytest.raises(ValueError, match="region"):
            render_board(_sparse_board_path(tmp_path), region=bad)


class TestEstimateImageTokenCost:
    """Per-image context accounting for renders attached to tool results."""

    def _png(self, tmp_path):
        _, png, _ = render_board(_sparse_board_path(tmp_path))
        return png

    def test_reports_geometry_and_bytes(self, tmp_path):
        png = self._png(tmp_path)
        cost = estimate_image_token_cost(png)
        width, height = _png_size(png)
        assert cost["width"] == width
        assert cost["height"] == height
        assert cost["png_bytes"] == len(png)
        assert width >= 1590  # default render: 1600 sharpness floor

    def test_text_token_equivalent(self, tmp_path):
        png = self._png(tmp_path)
        cost = estimate_image_token_cost(png)
        # base64: 4 chars per 3 bytes; each 4-char group ≈ 1 token.
        assert cost["base64_text_tokens"] == math.ceil(len(png) / 3)

    def test_vision_range_scales_with_pixels(self, tmp_path):
        png = self._png(tmp_path)
        cost = estimate_image_token_cost(png)
        ratio = (cost["width"] * cost["height"]) / (1600 * 1490)
        assert cost["vision_tokens_low"] == max(1, round(1500 * ratio))
        assert cost["vision_tokens_high"] == max(1, round(4000 * ratio))
        assert cost["vision_tokens_low"] <= cost["vision_tokens_high"]


class TestMinRenderWidth:
    """The ``min_width_px`` downscaling knob (default behavior unchanged)."""

    def render(self, tmp_path, **kwargs):
        return render_board(_sparse_board_path(tmp_path), **kwargs)

    def test_default_renders_at_1600_floor(self, tmp_path):
        _, png, report = self.render(tmp_path)
        width, _ = _png_size(png)
        assert width >= 1590  # 1600 floor; int() truncates one px at most
        assert report["render_width_px"] == width  # audit field matches bytes

    def test_none_behaves_like_default(self, tmp_path):
        default = self.render(tmp_path)
        explicit_none = self.render(tmp_path, min_width_px=None)
        assert explicit_none[1] == default[1]
        assert explicit_none[2] == default[2]

    def test_downscaled_render_in_range_and_report_unchanged(self, tmp_path):
        default_lines, default_png, default_report = self.render(tmp_path)
        lines, png, report = self.render(tmp_path, min_width_px=1024)
        width, _ = _png_size(png)
        # Downscaled: strictly below the 1600 floor but at the 1024 target
        # (int() dpi truncation can shave one px, same slack as the 1590
        # default-floor assertion).
        assert 1023 <= width < 1600
        assert report["render_width_px"] == width
        # The text envelope stays authoritative: pad labels / net info are
        # identical to the default render regardless of image size.
        assert lines == default_lines
        assert report["pads"] == default_report["pads"]
        assert report["pad_labels"] == default_report["pad_labels"]

    def test_downscaled_render_keeps_pad_coords(self, tmp_path):
        _, _, default_report = self.render(tmp_path, include_pad_coords=True)
        _, _, report = self.render(tmp_path, min_width_px=1024, include_pad_coords=True)
        assert report["pads_coords"] == default_report["pads_coords"]

    @pytest.mark.parametrize("min_width_px", [1, 0, -5])
    def test_degenerate_floor_clamped_without_crash(self, tmp_path, min_width_px):
        # A floor below the natural dpi render must not crash; it collapses
        # to a 1 px floor (no dpi bump, no figure growth) and stays small.
        _, png, report = self.render(tmp_path, min_width_px=min_width_px)
        width, _ = _png_size(png)
        assert 0 < width < 1600
        assert report["render_width_px"] == width
        # All degenerate values land on the same clamped render.
        _, ref_png, _ = self.render(tmp_path, min_width_px=1)
        assert png == ref_png

    @pytest.mark.parametrize("min_width_px", [8_000, 100_000])
    def test_extreme_floor_clamped_to_max_width(self, tmp_path, min_width_px):
        # The figure-growth branch would otherwise honor a 100000 px floor
        # (32 GB RGBA buffer -> OOM) even though the dpi clamp capped the
        # resolution; the floor must be capped at _MAX_RENDER_WIDTH_PX.
        _, png, report = self.render(tmp_path, min_width_px=min_width_px)
        width, _ = _png_size(png)
        assert min_width_px > _MAX_RENDER_WIDTH_PX > 1600  # inputs exceed the ceiling
        assert width <= _MAX_RENDER_WIDTH_PX
        assert report["render_width_px"] == width
        # Any value past the ceiling lands on the same capped render.
        _, ref_png, _ = self.render(tmp_path, min_width_px=_MAX_RENDER_WIDTH_PX + 1)
        assert png == ref_png


class TestPadCoords:
    def test_centers_match_parsed_board(self, tmp_path):
        path = _sparse_board_path(tmp_path)
        _, _, report = render_board(path, include_pad_coords=True)
        board = parse_board(path)
        expected = {(p.ref, p.number): p for p in board.pads}
        assert len(report["pads_coords"]) == len(board.pads)
        for entry in report["pads_coords"]:
            pad = expected[(entry["ref"], entry["number"])]
            assert entry["net"] == pad.net
            assert entry["center"][0] == pytest.approx(pad.center[0], abs=1e-6)
            assert entry["center"][1] == pytest.approx(pad.center[1], abs=1e-6)
            assert entry["layer"] == (pad.copper_layers[0] if pad.copper_layers else None)

    def test_coords_absent_by_default(self, tmp_path):
        _, _, report = render_board(_sparse_board_path(tmp_path))
        assert "pads_coords" not in report

    def test_coords_filtered_to_rendered_layer(self):
        _, _, report = render_board(BOARD_FIXTURE, layer="B.Cu", include_pad_coords=True)
        refs = {(c["ref"], c["number"]) for c in report["pads_coords"]}
        # Only thru-hole J1 pads span B.Cu (R1/C1 are F.Cu-only).
        assert refs == {("J1", "1"), ("J1", "2")}
        board = parse_board(BOARD_FIXTURE)
        by_ref = {(p.ref, p.number): p for p in board.pads}
        for c in report["pads_coords"]:
            assert "B.Cu" in by_ref[(c["ref"], c["number"])].copper_layers
            # Single-layer render reports the layer it actually shows.
            assert c["layer"] == "B.Cu"

    def test_coords_filtered_to_region(self, tmp_path):
        # Sparse pads at (0,0), (10,0), (0,10), (10,10): only R2.1 fits the box.
        _, _, report = render_board(
            _sparse_board_path(tmp_path),
            include_pad_coords=True,
            region=[5.5, -1.0, 15.5, 1.0],
        )
        assert [(c["ref"], c["number"]) for c in report["pads_coords"]] == [("R2", "1")]
        assert report["pads_coords"][0]["layer"] == "F.Cu"


class TestPadLabelPlacement:
    """The label flips stay in-frame when a pad sits near the frame edge.

    The y axis is inverted (KiCad +Y down): "up" is decreasing data y, so a
    right-up label box spans x [cx+off, cx+off+w], y [cy-off-h, cy-off].
    """

    REGION = (0.0, 0.0, 20.0, 20.0)

    def _box(self, cx: float, cy: float) -> tuple[float, float, float, float]:
        import matplotlib.pyplot as plt

        from kcaa.tools.render_board_tools import (
            Pad,
            _draw_pad_label,
            _label_data_bbox,
            _new_board_figure,
        )

        xmin, ymin, xmax, ymax = self.REGION
        fig, ax, _, _ = _new_board_figure(xmin, ymin, xmax, ymax, 200)
        try:
            renderer = fig.canvas.get_renderer()
            pad = Pad(
                ref="R",
                number="10",
                net=None,
                center=(cx, cy),
                copper_layers=["F.Cu"],
                shape=None,
            )
            artist = _draw_pad_label(ax, pad)
            return _label_data_bbox(ax, artist, renderer)
        finally:
            plt.close(fig)

    def _assert_in_frame(self, box) -> None:
        xmin, ymin, xmax, ymax = self.REGION
        assert box[0] >= xmin and box[2] <= xmax, f"label out of x range: {box}"
        assert box[1] >= ymin and box[3] <= ymax, f"label out of y range: {box}"

    def test_interior_pad_label_right_of_and_above_center(self):
        box = self._box(10.0, 10.0)
        # Right-up box: left edge right of the pad, top edge above it.
        assert box[0] >= 10.0 and box[3] <= 10.0
        self._assert_in_frame(box)

    def test_near_right_edge_flips_left_down(self):
        box = self._box(19.4, 10.0)  # right-up would poke past x_max
        assert box[2] <= 19.4 and box[1] >= 10.0
        self._assert_in_frame(box)

    def test_near_top_edge_flips_left_down(self):
        box = self._box(10.0, 0.4)  # right-up would poke past y_min
        assert box[2] <= 10.0 and box[1] >= 0.4  # left of / below the pad
        self._assert_in_frame(box)

    def test_top_left_corner_stays_in_frame(self):
        box = self._box(0.4, 0.4)  # both primary sides poke out -> right-down
        self._assert_in_frame(box)

    def test_top_right_corner_stays_in_frame(self):
        box = self._box(19.4, 0.4)
        self._assert_in_frame(box)

    def test_bottom_right_corner_stays_in_frame(self):
        box = self._box(19.6, 19.6)  # both primary sides poke out -> left-up
        self._assert_in_frame(box)

    def test_near_left_edge_keeps_right_up(self):
        box = self._box(0.4, 10.0)  # right-up extends right: still fits
        assert box[0] >= 0.4 and box[3] <= 10.0
        self._assert_in_frame(box)

    def test_near_bottom_edge_keeps_right_up(self):
        box = self._box(10.0, 19.6)  # right-up extends up: still fits
        assert box[0] >= 10.0 and box[3] <= 19.6
        self._assert_in_frame(box)


class TestPadLabelFormats:
    def _texts(self, tmp_path, label_format: str = "number") -> set[str]:
        import matplotlib.pyplot as plt

        from kcaa.tools.render_board_tools import (
            _bounds,
            _draw_board_layers,
            _new_board_figure,
        )

        board = parse_board(_sparse_board_path(tmp_path))
        xmin, ymin, xmax, ymax = _bounds(board, [])
        fig, ax, _, _ = _new_board_figure(xmin, ymin, xmax, ymax, 200)
        try:
            _draw_board_layers(ax, board, show_pad_labels=True, label_format=label_format)
            return {t.get_text() for t in ax.texts}
        finally:
            plt.close(fig)

    def test_default_labels_are_short_numbers(self, tmp_path):
        texts = self._texts(tmp_path)
        assert "1" in texts  # short number label
        assert "R1.1" not in texts
        assert all("." not in t for t in texts)

    def test_ref_number_format_keeps_legacy_labels(self, tmp_path):
        texts = self._texts(tmp_path, label_format="ref.number")
        assert "R1.1" in texts
        assert any("." in t for t in texts)

    def test_unknown_format_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="label_format"):
            self._texts(tmp_path, label_format="bogus")


class TestFootprintRefs:
    # test_board.kicad_pcb is real KiCad output, so each footprint's Reference
    # is a visible F.SilkS property.  A full-board render draws that silk text
    # and must not duplicate it with a fallback label.
    def test_silk_reference_is_not_redrawn(self):
        _, _, report = render_board(BOARD_FIXTURE)
        assert report["footprint_refs"] == 0
        assert report["footprint_refs_skipped"] == []

    def test_disabled_flag_zeroes_refs(self):
        _, _, report = render_board(BOARD_FIXTURE, show_footprint_refs=False)
        assert report["footprint_refs"] == 0
        assert report["footprint_refs_skipped"] == []

    def test_refs_only_for_footprints_with_rendered_pads(self):
        # B.Cu render keeps only thru-hole J1 pads -> only J1 gets a ref.
        _, _, report = render_board(BOARD_FIXTURE, layer="B.Cu")
        assert report["footprint_refs"] == 1

    def test_fallback_drawn_for_b_side_without_silk_refs(self):
        # test_board_sides writes every Reference on F.SilkS.  A B.Cu render
        # filters those silk texts out, so R2/R4 (the B-side pads) must get
        # fallback labels instead of silently losing their designators.
        _, _, report = render_board(SIDES_FIXTURE, layer="B.Cu")
        assert report["footprint_refs"] == 2
        assert report["footprint_refs_skipped"] == []

    def test_fallback_suppressed_for_f_side_silk_refs(self):
        # The same board rendered on F.Cu draws its F.SilkS references, so the
        # fallback branch must add nothing: both halves of the rule are pinned.
        _, _, report = render_board(SIDES_FIXTURE, layer="F.Cu")
        assert report["footprint_refs"] == 0
        assert report["footprint_refs_skipped"] == []

    def test_deduped_against_visible_silkscreen_ref(self, tmp_path):
        _, _, report = render_board(_silk_ref_board_path(tmp_path))
        assert report["footprint_refs"] == 0  # silk "U7" already on screen

    def test_redrawn_when_region_excludes_silk_ref(self, tmp_path):
        # Region box holds only U7's pads; the silk text anchored at (0,0)
        # is filtered out, so the ref is re-drawn above the pad centroid.
        _, _, report = render_board(_silk_ref_board_path(tmp_path), region=[8.0, -2.0, 22.0, 2.0])
        assert report["footprint_refs"] == 1


class TestSilkTextRotation:
    """Silk text is drawn at its stored angle folded into (-90, 90] (#385).

    KiCad draws ``(at x y a)`` footprint text at the upright representative
    of ``a``: 180 reads like 0, 270 is vertical like 90, 135 like -45 and
    100 like -80.  ``silk_text_angles.kicad_pcb`` was saved by KiCad 10.0.6
    pcbnew with its seven Reference property angles set to
    0/90/180/270/135/314.5/100, so these are exactly the angles KiCad
    itself writes.
    """

    FIXTURE = os.path.normpath(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "integration",
            "fixtures",
            "silk_text_angles.kicad_pcb",
        )
    )

    def test_stored_angles_fold_to_upright_or_vertical(self):
        board = parse_board(self.FIXTURE)
        xmin, ymin, xmax, ymax = _bounds(board, [])
        fig, ax, _, _ = _new_board_figure(xmin, ymin, xmax, ymax, 200)
        try:
            _draw_board_layers(ax, board, show_footprint_refs=False)
            rotations = {t.get_text(): _signed_deg(t.get_rotation()) for t in ax.texts}
        finally:
            plt.close(fig)
        assert rotations == {
            "R1": 0.0,
            "R2": 90.0,
            "R3": 0.0,
            "R4": 90.0,
            "R5": -45.0,
            "R6": -45.5,
            "R7": -80.0,
        }


class TestTextVariableExpansion:
    def test_fp_text_user_expands_reference_and_value(self, tmp_path):
        """KiCad text variables in ``fp_text user`` labels are expanded; a
        plain user label is left untouched."""
        board_path = tmp_path / "user_vars.kicad_pcb"
        board_path.write_text(
            "(kicad_pcb\n"
            "\t(version 20260206)\n"
            '\t(generator "pcbnew")\n'
            "\t(layers\n"
            '\t\t(0 "F.Cu" signal)\n'
            '\t\t(31 "B.Cu" signal)\n'
            "\t)\n"
            '\t(footprint "Test:R7"\n'
            '\t\t(layer "F.Cu")\n'
            "\t\t(at 10 20)\n"
            '\t\t(property "Reference" "R7")\n'
            '\t\t(property "Value" "10k")\n'
            '\t\t(fp_text reference "LEGACY_REF" (at 0 -3) (layer "F.SilkS")'
            " (effects (font (size 1 1))))\n"
            '\t\t(fp_text value "LEGACY_VAL" (at 0 3) (layer "F.SilkS")'
            " (effects (font (size 1 1))))\n"
            '\t\t(fp_text user "${REFERENCE}" (at 0 -1) (layer "F.SilkS")'
            " (effects (font (size 1 1))))\n"
            '\t\t(fp_text user "${VALUE}" (at 0 1) (layer "F.SilkS")'
            " (effects (font (size 1 1))))\n"
            '\t\t(fp_text user "CUSTOM" (at 0 0) (layer "F.SilkS")'
            " (effects (font (size 1 1))))\n"
            "\t)\n"
            ")\n",
            encoding="utf-8",
        )
        board = parse_board(str(board_path))
        labels = {t["label"] for t in board.texts if t["text_kind"] == "user"}
        assert labels == {"R7", "10k", "CUSTOM"}
        all_labels = {t["label"] for t in board.texts}
        assert "LEGACY_REF" not in all_labels
        assert "LEGACY_VAL" not in all_labels

    def test_fp_text_user_expands_normalized_legacy_reference_and_value(self, tmp_path):
        """A KiCad 6/7-shaped footprint with only ``fp_text reference/value``
        is normalized to properties on load; reference/value labels and text
        variables use the normalized values."""
        board_path = tmp_path / "legacy_only.kicad_pcb"
        board_path.write_text(
            "(kicad_pcb\n"
            "\t(version 20260206)\n"
            '\t(generator "pcbnew")\n'
            "\t(layers\n"
            '\t\t(0 "F.Cu" signal)\n'
            '\t\t(31 "B.Cu" signal)\n'
            "\t)\n"
            '\t(footprint "Test:R7"\n'
            '\t\t(layer "F.Cu")\n'
            "\t\t(at 10 20)\n"
            '\t\t(fp_text reference "LEGACY_REF" (at 0 -3) (layer "F.SilkS")'
            " (effects (font (size 1 1))))\n"
            '\t\t(fp_text value "LEGACY_VAL" (at 0 3) (layer "F.SilkS")'
            " (effects (font (size 1 1))))\n"
            '\t\t(fp_text user "${REFERENCE}" (at 0 -1) (layer "F.SilkS")'
            " (effects (font (size 1 1))))\n"
            '\t\t(fp_text user "${VALUE}" (at 0 1) (layer "F.SilkS")'
            " (effects (font (size 1 1))))\n"
            "\t)\n"
            ")\n",
            encoding="utf-8",
        )
        board = parse_board(str(board_path))
        user_labels = {t["label"] for t in board.texts if t["text_kind"] == "user"}
        assert user_labels == {"LEGACY_REF", "LEGACY_VAL"}
        all_labels = {t["label"] for t in board.texts}
        assert {"LEGACY_REF", "LEGACY_VAL"} <= all_labels


class TestToolRegistration:
    def test_export_pcb_layer_image_exposes_new_params(self):
        tools = _get_tools()
        assert "export_pcb_layer_image" in tools
        sig = inspect.signature(tools["export_pcb_layer_image"])
        for param in (
            "show_pad_labels",
            "label_scale",
            "region",
            "include_pad_coords",
            "label_format",
            "show_footprint_refs",
            "min_width_px",
            "exclude_nets",
        ):
            assert param in sig.parameters
        assert sig.parameters["show_pad_labels"].default is True
        assert sig.parameters["include_pad_coords"].default is False
        assert sig.parameters["label_format"].default == "number"
        assert sig.parameters["show_footprint_refs"].default is True
        assert sig.parameters["min_width_px"].default is None
        assert sig.parameters["exclude_nets"].default is None

    def test_tool_returns_report_and_image(self, tmp_path):
        tools = _get_tools()
        report_text, img = _run(
            tools["export_pcb_layer_image"](
                pcb_path=_sparse_board_path(tmp_path),
                include_pad_coords=True,
                ctx=None,
            )
        )
        assert "report=" in report_text
        assert "pads_coords" in report_text
        assert img.data[:8] == b"\x89PNG\r\n\x1a\n"

    def test_tool_forwards_exclude_nets(self):
        tools = _get_tools()
        report_text, _ = _run(
            tools["export_pcb_layer_image"](
                pcb_path=BOARD_FIXTURE,
                connect_pads=["R1.2", "J1.1"],
                exclude_nets=["GND", "/NOPE"],
                ctx=None,
            )
        )
        assert "'excluded_nets': ['GND']" in report_text
        assert "'exclude_nets_unmatched': ['/NOPE']" in report_text

    def test_tool_downscales_image_but_keeps_text_report(self, tmp_path):
        tools = _get_tools()
        report_text, img = _run(
            tools["export_pcb_layer_image"](
                pcb_path=_sparse_board_path(tmp_path),
                include_pad_coords=True,
                min_width_px=1024,
                ctx=None,
            )
        )
        width, _ = _png_size(img.data)
        assert 1023 <= width < 1600
        # The text-envelope report agrees with the actual PNG bytes.
        tail = report_text.split("report=", 1)[1]
        assert ast.literal_eval(tail)["render_width_px"] == width
        # Pad coordinates / net info stay in the text envelope.
        assert "pads_coords" in report_text
        assert "R1" in report_text
        assert "Rendered" in report_text
        assert "report=" in report_text


class TestExportPcbLayerImageVisionGate:
    """export_pcb_layer_image: image block gated on the model's vision
    capability (KICAD_MCP_SUPPORTS_VISION), set by the plugin from its
    llm_supports_vision setting."""

    FIXTURE = os.path.normpath(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "integration",
            "fixtures",
            "test_routing_board.kicad_pcb",
        )
    )

    def _make_mcp(self):
        pytest.importorskip("fastmcp")
        from fastmcp import FastMCP

        from kcaa.tools.render_board_tools import register_render_board_tools

        mcp = FastMCP(name="test-render")
        register_render_board_tools(mcp)
        return mcp

    def _call(self, pcb_path: str):
        mcp = self._make_mcp()
        tool = asyncio.run(mcp.get_tool("export_pcb_layer_image"))
        return asyncio.run(tool.fn(pcb_path=pcb_path))

    def test_omits_image_for_text_only_model(self, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_SUPPORTS_VISION", "0")
        raw = self._call(self.FIXTURE)
        assert isinstance(raw, str), f"expected a bare text report, got {type(raw).__name__}"
        assert "report=" in raw

    def test_returns_image_by_default(self):
        # Absent flag (standalone MCP clients): keep the image — the
        # plugin is the one that knows the model and always sets it.
        raw = self._call(self.FIXTURE)
        assert isinstance(raw, tuple) and len(raw) == 2
        from fastmcp.utilities.types import Image

        assert isinstance(raw[1], Image)
        assert raw[1].data[:8] == b"\x89PNG\r\n\x1a\n"


def _net_exclusion_helper_dump(module) -> str:
    """AST dump of ``_resolve_excluded_nets`` with its docstring normalized.

    The two tool modules cannot import one another, so each carries its own
    copy of the helper; that copy's docstring deliberately names the *other*
    module, which is why only the docstring is normalized away here.
    """
    with open(module.__file__, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_resolve_excluded_nets":
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body[0] = ast.Expr(value=ast.Constant(value="<docstring>"))
            return ast.dump(node, include_attributes=False)
    raise AssertionError(f"_resolve_excluded_nets not found in {module.__file__}")


def test_net_exclusion_helper_stays_in_sync():
    """#392: the duplicated helper must not drift between the two modules."""
    assert _net_exclusion_helper_dump(_render_module) == _net_exclusion_helper_dump(
        _pcb_query_module
    )


# --- #401: gr_arc sweep direction -------------------------------------------
# A KiCad arc carries start/mid/end; the mid point alone decides whether the
# arc runs counter-clockwise or clockwise.  The drawing path used to normalise
# the end azimuth into [t1, t1 + 2pi) and stretch it to mid, which can only
# express counter-clockwise sweeps, so a clockwise 90 deg fillet was drawn as
# its 315 deg complement and stopped at mid.  The tests below pin the direction
# against literal sweep angles, not against the code under test.


class _RecordingAxes:
    """Minimal Axes stand-in that records every plotted polyline."""

    def __init__(self) -> None:
        self.lines: list[tuple[list[float], list[float]]] = []

    def plot(self, xs, ys, **kwargs) -> None:
        self.lines.append((list(xs), list(ys)))


def _plotted_arc(entry: dict) -> list[tuple[float, float]]:
    ax = _RecordingAxes()
    _draw_arc(ax, entry, "green", 1.0, 1.0, 1)
    assert len(ax.lines) == 1, f"expected one polyline, got {len(ax.lines)}"
    xs, ys = ax.lines[0]
    return list(zip(xs, ys))


def _signed_sweep_deg(pts: list[tuple[float, float]], center: tuple[float, float]) -> float:
    """Total signed angular travel of a sampled arc about ``center``.

    Positive is counter-clockwise.  Each step is wrapped into (-180, 180] so
    the sum is the real accumulated sweep rather than a net displacement.
    """
    cx, cy = center
    prev = math.atan2(pts[0][1] - cy, pts[0][0] - cx)
    total = 0.0
    for x, y in pts[1:]:
        cur = math.atan2(y - cy, x - cx)
        step = cur - prev
        while step > math.pi:
            step -= 2 * math.pi
        while step < -math.pi:
            step += 2 * math.pi
        total += step
        prev = cur
    return math.degrees(total)


def _circle_point(center: tuple[float, float], radius: float, deg: float) -> tuple[float, float]:
    a = math.radians(deg)
    return (center[0] + radius * math.cos(a), center[1] + radius * math.sin(a))


def _arc_triplet(
    center: tuple[float, float], radius: float, start_deg: float, mid_deg: float, end_deg: float
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]]:
    return (
        _circle_point(center, radius, start_deg),
        _circle_point(center, radius, mid_deg),
        _circle_point(center, radius, end_deg),
    )


def _min_distance(pt: tuple[float, float], pts: list[tuple[float, float]]) -> float:
    return min(math.hypot(pt[0] - x, pt[1] - y) for x, y in pts)


def test_draw_arc_clockwise_quarter_sweeps_90_degrees():
    """#401: an R1 clockwise corner fillet renders as 90 deg, not 315 deg."""
    start = (100.33, 11.16)
    mid = (100.037107, 10.452893)
    end = (99.33, 10.16)
    center = (99.33, 11.16)

    pts = _plotted_arc({"start": start, "mid": mid, "end": end})

    # n = max(8, int((pi/2) / (pi/90))) = 45, so 46 sampled points.
    assert len(pts) == 46
    assert math.isclose(pts[0][0], start[0], abs_tol=1e-9)
    assert math.isclose(pts[0][1], start[1], abs_tol=1e-9)
    assert math.isclose(pts[-1][0], end[0], abs_tol=1e-9)
    assert math.isclose(pts[-1][1], end[1], abs_tol=1e-9)
    sweep = _signed_sweep_deg(pts, center)
    assert math.isclose(sweep, -90.0, abs_tol=0.5), f"swept {sweep:.3f} deg, expected -90"


def _pre_fix_draw_arc_points(
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
) -> list[tuple[float, float]]:
    """Sampling arithmetic of ``_draw_arc`` at commit 2c6bae8 — the oracle.

    Frozen on purpose.  It normalises the end azimuth into [t1, t1 + 2pi)
    and stretches it to mid, which is only correct where mid already lies on
    the counter-clockwise sweep; it exists solely to prove that
    counter-clockwise output is unchanged bit-for-bit.
    """
    (x1, y1), (x2, y2), (x3, y3) = start, mid, end
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return [start, end]
    ux = (
        (x1 * x1 + y1 * y1) * (y2 - y3)
        + (x2 * x2 + y2 * y2) * (y3 - y1)
        + (x3 * x3 + y3 * y3) * (y1 - y2)
    ) / d
    uy = (
        (x1 * x1 + y1 * y1) * (x3 - x2)
        + (x2 * x2 + y2 * y2) * (x1 - x3)
        + (x3 * x3 + y3 * y3) * (x2 - x1)
    ) / d
    r = math.hypot(x1 - ux, y1 - uy)
    t1 = math.atan2(y1 - uy, x1 - ux)
    t2 = math.atan2(y3 - uy, x3 - ux)
    tm = math.atan2(y2 - uy, x2 - ux)
    while tm < t1:
        tm += 2 * math.pi
    while t2 < t1:
        t2 += 2 * math.pi
    if tm > t2:
        t2 = tm
    n = max(8, int(abs(t2 - t1) / (math.pi / 90)))
    ts = [t1 + (t2 - t1) * i / n for i in range(n + 1)]
    return [(ux + r * math.cos(t), uy + r * math.sin(t)) for t in ts]


_CCW_ARCS = [
    # 90 deg, from -90 to 0.
    _arc_triplet((0.0, 0.0), 10.0, -90.0, -45.0, 0.0),
    # 45 deg, from 0 to 45.
    _arc_triplet((0.0, 0.0), 10.0, 0.0, 22.5, 45.0),
    # 30 deg whose start is not at angle 0.
    _arc_triplet((0.0, 0.0), 10.0, 180.0, 195.0, 210.0),
    # 20 deg crossing the atan2 branch cut: the raw end azimuth is below the
    # start azimuth even though the arc runs counter-clockwise.
    _arc_triplet((0.0, 0.0), 10.0, 170.0, 180.0, 190.0),
]


@pytest.mark.parametrize("start,mid,end", _CCW_ARCS)
def test_draw_arc_counter_clockwise_matches_previous_sampling(start, mid, end):
    """Counter-clockwise arcs must sample exactly as they did before #401."""
    pts = _plotted_arc({"start": start, "mid": mid, "end": end})
    assert pts == _pre_fix_draw_arc_points(start, mid, end)
    assert _signed_sweep_deg(pts, (0.0, 0.0)) > 0


_DIRECTION_ARCS = [
    # 60 deg clockwise about the origin, R5: mid sits 30 deg after start.
    ((0.0, 0.0), *_arc_triplet((0.0, 0.0), 5.0, 60.0, 30.0, 0.0), -60.0),
    # The same 60 deg arc traversed counter-clockwise.
    ((10.0, 5.0), *_arc_triplet((10.0, 5.0), 5.0, -30.0, 0.0, 30.0), 60.0),
    # 120 deg clockwise whose start is not at angle 0.
    ((10.0, 5.0), *_arc_triplet((10.0, 5.0), 5.0, 200.0, 140.0, 80.0), -120.0),
]


@pytest.mark.parametrize("center,start,mid,end,expected_sweep", _DIRECTION_ARCS)
def test_draw_arc_direction_follows_mid_side(center, start, mid, end, expected_sweep):
    """The sweep sign must follow the side of the start->end chord mid is on."""
    pts = _plotted_arc({"start": start, "mid": mid, "end": end})

    assert math.isclose(pts[0][0], start[0], abs_tol=1e-9)
    assert math.isclose(pts[0][1], start[1], abs_tol=1e-9)
    assert math.isclose(pts[-1][0], end[0], abs_tol=1e-9)
    assert math.isclose(pts[-1][1], end[1], abs_tol=1e-9)
    sweep = _signed_sweep_deg(pts, center)
    assert math.isclose(sweep, expected_sweep, abs_tol=0.5), (
        f"swept {sweep:.3f} deg, expected {expected_sweep:.0f}"
    )
    # A dropped or mirrored direction would leave mid off the polyline.
    assert _min_distance(mid, pts) < 1e-6, "mid point is not on the sampled arc"


# 10 x 6 mm board with R1 fillets at every corner, in KiCad's 3-point form.
_ROUNDED_BOARD = """(kicad_pcb
  (version 20260206)
  (generator "pcbnew")
  (generator_version "10.0")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (gr_line (start 1 0) (end 9 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 10 1) (end 10 5) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 9 6) (end 1 6) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 0 5) (end 0 1) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_arc (start 1 0) (mid 0.292893218813452 0.292893218813452) (end 0 1)
    (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_arc (start 10 1) (mid 9.707106781186548 0.292893218813452) (end 9 0)
    (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_arc (start 9 6) (mid 9.707106781186548 5.707106781186548) (end 10 5)
    (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_arc (start 0 5) (mid 0.292893218813452 5.707106781186548) (end 1 6)
    (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
)
"""


def test_rounded_board_outline_arcs_meet_straight_edges(tmp_path):
    """#401: every fillet must end on the straight edge it joins."""
    board_path = tmp_path / "rounded.kicad_pcb"
    board_path.write_text(_ROUNDED_BOARD, encoding="utf-8")
    board = parse_board(str(board_path))

    fig, ax = plt.subplots()
    try:
        _draw_board_layers(ax, board)
        arc_lines: list[list[tuple[float, float]]] = []
        straight_ends: list[tuple[float, float]] = []
        for line in ax.lines:
            xs = [float(v) for v in line.get_xdata()]
            ys = [float(v) for v in line.get_ydata()]
            if len(xs) > 2:
                arc_lines.append(list(zip(xs, ys)))
            else:
                straight_ends.extend([(xs[0], ys[0]), (xs[-1], ys[-1])])
    finally:
        plt.close(fig)

    assert len(arc_lines) == 4, f"expected four fillets, drew {len(arc_lines)}"
    assert len(straight_ends) == 8
    worst = 0.0
    for arc in arc_lines:
        for p in (arc[0], arc[-1]):
            worst = max(worst, _min_distance(p, straight_ends))
    assert worst < 1e-6, f"arc endpoint is {worst:.6f} mm from the nearest straight edge end"


# --- #402: board-level gr_text rendering -----------------------------------
# Board-level text (gr_text) is not a footprint property, so the footprint
# text parser never saw it.  These tests pin the parse (layer, anchor, file
# angle) and the drawn rotation sign: the file angle is CCW-positive on
# screen, so a 90 deg item must advance upwards on a +Y-down canvas.

TEXT_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_with_text.kicad_pcb")


def _board_text_layer(layer=None, xmax=50.0, ymax=40.0):
    board = parse_board(TEXT_FIXTURE)
    fig, ax, _, _ = _new_board_figure(0.0, 0.0, xmax, ymax, 100)
    try:
        _draw_board_layers(
            ax,
            board,
            layer=layer,
            show_pad_labels=False,
            show_footprint_refs=False,
        )
    finally:
        plt.close(fig)
    return board, ax


class TestBoardTextRendering:
    def test_parse_board_text_items(self):
        board = parse_board(TEXT_FIXTURE)
        texts = {(t["layer"], t["label"]): t for t in board.texts if t.get("text_kind") == "board"}
        assert ("F.SilkS", "SILK TOP") in texts
        top = texts[("F.SilkS", "SILK TOP")]
        assert top["at"] == (25.0, 10.0)
        assert top["rot"] == 0.0
        assert top["size"] == 1.0
        assert top["mirror"] is False

        assert ("B.SilkS", "SILK BOTTOM") in texts
        bottom = texts[("B.SilkS", "SILK BOTTOM")]
        assert bottom["at"] == (25.0, 30.0)
        assert bottom["rot"] == 90.0
        assert bottom["mirror"] is True

    def test_silk_layer_draws_board_text(self):
        _board, ax = _board_text_layer(layer="F.SilkS")
        labels = {t.get_text() for t in ax.texts}
        assert {"SILK TOP", "UP"} <= labels
        # Back-side, fab and user text are filtered out of an F.SilkS render.
        assert not {"SILK BOTTOM", "B SILK", "FAB NOTE", "DWG", "U1"} & labels

    def test_ninety_degree_text_reads_bottom_to_top(self):
        _board, ax = _board_text_layer(layer="F.SilkS")
        up = next(t for t in ax.texts if t.get_text() == "UP")
        assert up.get_rotation() == 90.0

        # On the +Y-down board canvas the text's advance direction is
        # (cos θ, -sin θ): 90 deg gives (0, -1), i.e. upwards on screen,
        # which is reading bottom→top.  A -90 deg rotation would give
        # (0, +1) and read top→bottom instead.  Both assertions are font-
        # and backend-independent by construction.
        theta = math.radians(up.get_rotation())
        assert (math.cos(theta), -math.sin(theta)) == pytest.approx((0.0, -1.0))

    def test_mirrored_text_is_drawn_with_reflected_glyphs(self, tmp_path):
        # Rotation 0 keeps the composite transform's X column sign readable.
        source = open(TEXT_FIXTURE, encoding="utf-8").read()
        board_path = tmp_path / "mirrored.kicad_pcb"
        board_path.write_text(source.replace("(at 25 30 90)", "(at 25 30)"), encoding="utf-8")

        board = parse_board(str(board_path))
        fig, ax, _, _ = _new_board_figure(0.0, 0.0, 50.0, 40.0, 100)
        try:
            _draw_board_layers(
                ax,
                board,
                layer=None,
                show_pad_labels=False,
                show_footprint_refs=False,
            )
            # Mirrored text cannot be a Text artist: it is a reflected path.
            assert not any(t.get_text() == "SILK BOTTOM" for t in ax.texts)
            silk = [
                p
                for p in ax.patches
                if isinstance(p, mpatches.PathPatch)
                and mcolors.to_hex(p.get_facecolor()).lower() == _SILK_COLOR.lower()
            ]
            assert silk, "mirrored board text was not drawn as a path patch"
            matrix = silk[0].get_transform().get_matrix()
            assert matrix[0][0] < 0, "glyphs are not reflected horizontally"
        finally:
            plt.close(fig)

    def test_justify_maps_to_text_alignment(self, tmp_path):
        board_path = tmp_path / "justify.kicad_pcb"
        board_path.write_text(_JUSTIFIED_BOARD, encoding="utf-8")
        board = parse_board(str(board_path))
        assert board.texts[0]["justify"] == ["left", "top"]

        fig, ax, _, _ = _new_board_figure(0.0, 0.0, 40.0, 30.0, 100)
        try:
            _draw_board_layers(
                ax,
                board,
                layer="F.SilkS",
                show_pad_labels=False,
                show_footprint_refs=False,
            )
            text = next(t for t in ax.texts if t.get_text() == "J")
            assert text.get_ha() == "left"
            assert text.get_va() == "top"
        finally:
            plt.close(fig)


_JUSTIFIED_BOARD = """(kicad_pcb
	(version 20260206)
	(generator "pcbnew")
	(generator_version "10.0")
	(layers
		(0 "F.Cu" signal)
		(2 "B.Cu" signal)
		(25 "Edge.Cuts" user)
	)
	(gr_text "J"
		(at 10 20)
		(layer "F.SilkS")
		(uuid "aaaaaaaa-0000-0000-0000-0000000000ff")
		(effects
			(font
				(size 1 1)
			)
			(justify left top)
		)
	)
	(embedded_fonts no)
)
"""


def test_fab_text_not_drawn_in_silk_render():
    _board, ax = _board_text_layer(layer="F.SilkS")
    labels = {t.get_text() for t in ax.texts}
    assert "SILK TOP" in labels
    assert "FAB NOTE" not in labels
    assert not {"DWG", "U1"} & labels


def test_fab_text_drawn_in_fab_render_only():
    _board, ax = _board_text_layer(layer="F.Fab")
    labels = {t.get_text() for t in ax.texts}
    assert "FAB NOTE" in labels
    # Neither the other-side silk nor any user-layer board text is drawn.
    assert not {"SILK TOP", "UP", "SILK BOTTOM", "B SILK", "DWG", "U1"} & labels


def test_full_board_render_draws_all_board_text():
    _board, ax = _board_text_layer(layer=None)
    labels = {t.get_text() for t in ax.texts}
    assert {"SILK TOP", "UP", "FAB NOTE", "B SILK", "DWG", "U1"} <= labels


def _silk_text_patches(ax):
    return [
        p
        for p in ax.patches
        if isinstance(p, mpatches.PathPatch)
        and mcolors.to_hex(p.get_facecolor()).lower() == _SILK_COLOR.lower()
    ]


def test_front_copper_render_keeps_front_silk_text():
    _board, ax = _board_text_layer(layer="F.Cu")
    labels = {t.get_text() for t in ax.texts}
    assert {"SILK TOP", "UP"} <= labels
    # The opposite side, fab and user text are not reference silkscreen.
    assert not {"B SILK", "SILK BOTTOM", "FAB NOTE", "DWG", "U1"} & labels
    # No mirrored back-side silk path is drawn either.
    assert _silk_text_patches(ax) == []


def test_back_copper_render_keeps_back_silk_text():
    _board, ax = _board_text_layer(layer="B.Cu")
    labels = {t.get_text() for t in ax.texts}
    assert "B SILK" in labels
    assert not {"SILK TOP", "UP", "FAB NOTE", "DWG", "U1"} & labels
    # The mirrored back-side silk item is kept as reference (drawn as a path).
    assert _silk_text_patches(ax)


def test_user_drawings_render_shows_only_its_layer():
    for requested in ("User.Drawings", "Dwgs.User"):
        _board, ax = _board_text_layer(layer=requested)
        assert {t.get_text() for t in ax.texts} == {"DWG"}


def test_user_1_render_shows_only_its_layer():
    _board, ax = _board_text_layer(layer="User.1")
    assert {t.get_text() for t in ax.texts} == {"U1"}


def test_mirrored_text_at_ninety_degrees():
    """Mirror + rotation: the reflected block advances down-screen.

    A non-mirrored 90 deg item advances up-screen (covered above); the
    reflection reverses the block, so its local +X maps to the opposite
    screen direction.  The composite transform's first column is the
    display-space image of that local axis.
    """
    _board, ax = _board_text_layer(layer="B.SilkS")
    assert not any(t.get_text() == "SILK BOTTOM" for t in ax.texts)

    silk = [
        p
        for p in ax.patches
        if isinstance(p, mpatches.PathPatch)
        and mcolors.to_hex(p.get_facecolor()).lower() == _SILK_COLOR.lower()
    ]
    assert silk, "mirrored board text was not drawn as a path patch"
    matrix = silk[0].get_transform().get_matrix()
    assert abs(matrix[0][0]) < 1e-9, "90 deg item must not advance horizontally"
    assert matrix[1][0] < 0, "mirrored 90 deg text must advance down-screen"
