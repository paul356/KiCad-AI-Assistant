"""
Unit tests for the ``pcb_tune_length`` tool.

Fixtures are minimal pad skeletons persisted through ``save_pcb``;
netclass values are written with ``set_net_class_in_pro``.
"""

import asyncio
import hashlib
import json
import math
import os

from fastmcp.utilities.types import Image
import pytest

from kcaa.router.length import measure_net

_BOARD = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general
\t\t(thickness 1.6)
\t)
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(31 "B.Cu" signal)
\t\t(44 "Edge.Cuts" user)
\t)
\t(net "N1")
\t(net "N2")
\t(footprint "Test:J1"
\t\t(layer "F.Cu")
\t\t(at 0 0)
\t\t(property "Reference" "J1")
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
\t)
\t(footprint "Test:J2"
\t\t(layer "F.Cu")
\t\t(at 20 0)
\t\t(property "Reference" "J2")
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))
\t)
\t(footprint "Test:K1"
\t\t(layer "F.Cu")
\t\t(at 0 5)
\t\t(property "Reference" "K1")
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
\t)
\t(footprint "Test:K2"
\t\t(layer "F.Cu")
\t\t(at 15 5)
\t\t(property "Reference" "K2")
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N2"))
\t)
\t(segment (start 0 0) (end 20 0) (width 0.2) (layer "F.Cu") (net "N1"))
\t(segment (start 0 5) (end 15 5) (width 0.2) (layer "F.Cu") (net "N2"))
\t(gr_rect (start -10 -10) (end 30 15) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
)
"""


class _MockMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(scope="module")
def tools():
    from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools

    mock = _MockMCP()
    register_pcb_routing_tools(mock)
    return mock.tools


_POUR_BOARD = """(kicad_pcb
	(version 20260206)
	(generator "pcbnew")
	(generator_version "10.0")
	(general (thickness 1.6))
	(layers
		(0 "F.Cu" signal)
		(2 "B.Cu" signal)
	)
	(footprint "Test:PA"
		(layer "F.Cu")
		(at 10 10)
		(property "Reference" "PA")
		(pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net "POUR"))
	)
	(footprint "Test:PB"
		(layer "F.Cu")
		(at 12 10)
		(property "Reference" "PB")
		(pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net "POUR"))
	)
	(footprint "Test:OA"
		(layer "F.Cu")
		(at 10 20)
		(property "Reference" "OA")
		(pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net "OPEN"))
	)
	(footprint "Test:OB"
		(layer "F.Cu")
		(at 12 20)
		(property "Reference" "OB")
		(pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net "OPEN"))
	)
	(zone
		(net "POUR")
		(layer "F.Cu")
		(hatch edge 0.5)
		(connect_pads yes (clearance 0.2))
		(min_thickness 0.25)
		(fill yes)
		(polygon (pts (xy 9 9) (xy 13 9) (xy 13 11) (xy 9 11)))
		(filled_polygon
			(layer "F.Cu")
			(pts (xy 9 9) (xy 13 9) (xy 13 11) (xy 9 11))
		)
	)
	(gr_rect (start 0 0) (end 20 30) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
)
"""


class TestRefusalReasons:
    """A pour-only net is routed, and its refusal must not say otherwise."""

    @pytest.fixture
    def board(self, tmp_path):
        return make_board_from_text(tmp_path, name="pour_reasons", text=_POUR_BOARD)

    def test_pour_only_net_is_refused_without_claiming_it_is_unrouted(self, tools, board):
        measured = measure_net(board, "POUR")
        assert measured["unrouted"] is False
        assert measured["length_mm"] is None
        assert measured["length_unavailable_reason"] == "pour_only_connection"

        payload, _image = _run(
            _call(tools, board, [{"net": "POUR", "target_mm": 20.0, "tolerance_mm": 0.01}])
        )

        (item,) = payload["items"]
        assert item["status"] == "error"
        assert item["error"] == (
            "net 'POUR' is routed only through a pour; no measured track length to tune"
        )
        assert payload["written"] is False

    def test_unrouted_net_keeps_the_existing_wording(self, tools, board):
        measured = measure_net(board, "OPEN")
        assert measured["unrouted"] is True

        payload, _image = _run(
            _call(tools, board, [{"net": "OPEN", "target_mm": 20.0, "tolerance_mm": 0.01}])
        )

        (item,) = payload["items"]
        assert item["status"] == "error"
        assert item["error"] == "net 'OPEN' has no routed copper to tune"


def make_board(tmp_path, *, name="tune", stub=None):
    text = _BOARD
    if stub is not None:
        x1, y1, x2, y2 = stub
        text = (
            text.rstrip()[:-1] + f"\t(segment (start {x1} {y1}) (end {x2} {y2}) "
            f'(width 0.2) (layer "F.Cu") (net "N1"))\n)\n'
        )
    return make_board_from_text(tmp_path, name=name, text=text)


def make_board_from_text(tmp_path, *, name="tune", text):
    from kcaa.utils.net_settings import set_net_class_in_pro
    from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

    pcb = tmp_path / f"{name}.kicad_pcb"
    pcb.write_text(text, encoding="utf-8")
    save_pcb(str(pcb), load_pcb(str(pcb)))
    if os.path.exists(str(pcb) + ".bak"):
        os.remove(str(pcb) + ".bak")
    pro = tmp_path / f"{name}.kicad_pro"
    pro.write_text(
        json.dumps(
            {
                "board": {
                    "design_settings": {"rules": {"min_clearance": 0.2, "min_track_width": 0.15}}
                },
                "net_settings": {
                    "classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.2}],
                    "netclass_patterns": [],
                },
            }
        ),
        encoding="utf-8",
    )
    set_net_class_in_pro(str(pro), "Default", {"track_width": 0.2})
    return str(pcb)


def _hash(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def _net_length_from_file(pcb_path, net):
    """Independent length: sum segments + 3-point arcs, no length.py."""
    from kcaa.utils.pcb_sexp_utils import load_pcb
    from kcaa.utils.sexp_utils import sym_str as _sym

    def point(node, tag):
        for sub in node:
            if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == tag:
                return float(sub[1]), float(sub[2])
        return None

    def node_net(node):
        for sub in node:
            if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "net":
                return _sym(sub[1])
        return None

    total = 0.0
    for item in load_pcb(pcb_path):
        if not (isinstance(item, list) and item) or node_net(item) != net:
            continue
        tag = _sym(item[0])
        if tag == "segment":
            (x1, y1), (x2, y2) = point(item, "start"), point(item, "end")
            total += math.hypot(x2 - x1, y2 - y1)
        elif tag == "arc":
            start, mid, end = point(item, "start"), point(item, "mid"), point(item, "end")
            ax, ay = start
            bx, by = mid
            cx, cy = end
            d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
            assert abs(d) > 1e-12
            ux = (
                (ax * ax + ay * ay) * (by - cy)
                + (bx * bx + by * by) * (cy - ay)
                + (cx * cx + cy * cy) * (ay - by)
            ) / d
            uy = (
                (ax * ax + ay * ay) * (cx - bx)
                + (bx * bx + by * by) * (ax - cx)
                + (cx * cx + cy * cy) * (bx - ax)
            ) / d
            radius = math.hypot(ax - ux, ay - uy)
            a0 = math.atan2(ay - uy, ax - ux)
            am = math.atan2(by - uy, bx - ux)
            a1 = math.atan2(cy - uy, cx - ux)
            tau = 2.0 * math.pi
            ccw = (a1 - a0) % tau
            mid_off = (am - a0) % tau
            sweep = ccw if mid_off <= ccw else ccw - tau
            total += abs(sweep) * radius
    return total


def _run(raw):
    result = asyncio.run(raw)
    if isinstance(result, tuple):
        return json.loads(result[0]), result[1]
    if isinstance(result, str):
        return json.loads(result), None
    return result, None


def _call(tools, board, items, **kwargs):
    return tools["pcb_tune_length"](pcb_path=board, nets=items, ctx=None, **kwargs)


class TestExplicitTarget:
    def test_tunes_to_target_and_reports_exact_delta(self, tools, tmp_path, monkeypatch):
        """Acceptance 1 + 2: achieved in tolerance; added == file delta."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_board(tmp_path)
        before = _net_length_from_file(board, "N1")
        assert before == pytest.approx(20.0, abs=1e-9)

        # Low-level pin: added_mm is new copper minus replaced copper, so a
        # sign error fails here naming the quantity (not on a later flag).
        from kcaa.router.length import net_segments
        from kcaa.router.meander import (
            _fit_segment,
            _foreign_geometry,
            _measure_segment,
        )
        from kcaa.router.router import _default_clearance

        plan_segment = net_segments(board, "N1")[0]
        plan_foreign, plan_outline = _foreign_geometry(board, "N1", None)
        plan_clearance = _default_clearance(board, net="N1")
        plan_fit = _measure_segment(
            plan_segment,
            "trombone",
            None,
            0.0,
            plan_segment.width,
            plan_clearance,
            plan_foreign,
            plan_outline,
            None,
        )
        plan = _fit_segment(
            plan_fit,
            5.0,
            0.01,
            "trombone",
            None,
            0.0,
            plan_clearance,
            plan_foreign,
            plan_outline,
            None,
            None,
        )
        assert plan.added_mm == pytest.approx(5.0, abs=1e-6)

        payload, image = _run(
            _call(
                tools,
                board,
                [{"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.01}],
            )
        )

        assert payload["success"] is True
        assert payload["written"] is True
        (item,) = payload["items"]
        assert item["status"] == "tuned"
        assert item["current_mm"] == pytest.approx(20.0, abs=1e-9)
        assert item["achieved_mm"] == pytest.approx(25.0, abs=0.01)
        assert item["added_mm"] == pytest.approx(5.0, abs=1e-6)
        assert payload["backup_path"] is not None
        assert isinstance(image, Image)
        assert image.data[:8] == b"\x89PNG\r\n\x1a\n"

        after = _net_length_from_file(board, "N1")
        assert after == pytest.approx(item["achieved_mm"], abs=1e-6)
        assert after - before == pytest.approx(item["added_mm"], abs=1e-6)

    def test_dry_run_writes_nothing_but_reports_plans_and_png(self, tools, tmp_path, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_board(tmp_path, name="dry")
        before = _hash(board)

        payload, image = _run(
            _call(
                tools,
                board,
                [{"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.01}],
                dry_run=True,
            )
        )

        assert payload["success"] is True
        assert payload["written"] is False
        assert payload["dry_run"] is True
        assert payload["items"][0]["added_mm"] == pytest.approx(5.0, abs=1e-6)
        assert isinstance(image, Image)
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    @pytest.mark.parametrize("style", ["trombone", "accordion", "round"])
    def test_all_styles_tune(self, tools, tmp_path, style):
        board = make_board(tmp_path, name=f"style_{style}")
        payload, _image = _run(
            _call(
                tools,
                board,
                [{"net": "N1", "target_mm": 23.0, "tolerance_mm": 0.01}],
                options={"style": style},
            )
        )
        assert payload["success"] is True
        assert payload["items"][0]["added_mm"] == pytest.approx(3.0, abs=1e-6)
        assert payload["items"][0]["achieved_mm"] == pytest.approx(23.0, abs=0.01)

    def test_region_keeps_meanders_inside(self, tools, tmp_path):
        board = make_board(tmp_path, name="region")
        region = [2.0, -3.0, 18.0, 3.0]

        payload, _image = _run(
            _call(
                tools,
                board,
                [
                    {
                        "net": "N1",
                        "target_mm": 23.0,
                        "tolerance_mm": 0.1,
                        "region": region,
                    }
                ],
            )
        )

        assert payload["success"] is True
        from kcaa.utils.pcb_sexp_utils import load_pcb
        from kcaa.utils.sexp_utils import sym_str as _sym

        data = load_pcb(board)
        arcs = [item for item in data if isinstance(item, list) and item and _sym(item[0]) == "arc"]
        assert arcs, "expected a meander"
        for arc in arcs:
            for tag in ("start", "mid", "end"):
                for sub in arc:
                    if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == tag:
                        assert region[0] - 1e-6 <= float(sub[1]) <= region[2] + 1e-6
                        assert region[1] - 1e-6 <= float(sub[2]) <= region[3] + 1e-6


class TestIdempotence:
    def test_second_identical_call_changes_nothing(self, tools, tmp_path, monkeypatch):
        """Acceptance 3: the board stays byte-identical on the second call."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_board(tmp_path, name="idempotent")
        items = [{"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.01}]

        first, _ = _run(_call(tools, board, items))
        assert first["written"] is True
        after_first = _hash(board)

        second, _ = _run(_call(tools, board, items))
        assert second["items"][0].get("added_mm") == 0.0
        assert second["success"] is True
        assert second["written"] is False
        assert second["items"][0]["status"] == "noop"
        assert second["items"][0]["added_mm"] == 0.0
        assert _hash(board) == after_first


class TestRefusal:
    def test_impossible_target_keeps_board_byte_identical(self, tools, tmp_path, monkeypatch):
        """Acceptance 4 + 5: refusal writes nothing and still renders."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_board(tmp_path, name="impossible")
        before = _hash(board)

        payload, image = _run(
            _call(
                tools,
                board,
                [{"net": "N1", "target_mm": 2000.0, "tolerance_mm": 0.01}],
            )
        )

        assert payload["success"] is False
        assert payload["reason"] == "insufficient amplitude"
        assert payload["max_amplitude_mm"] == pytest.approx(9.9, abs=0.01)
        assert payload["shortfall_mm"] > 0
        assert payload["written"] is False
        assert payload["items"][0]["status"] == "refused"
        assert isinstance(image, Image)
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    def test_one_refusal_blocks_the_whole_call(self, tools, tmp_path, monkeypatch):
        """All-or-nothing: the tunable item is not written either."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_board(tmp_path, name="all_or_nothing")
        before = _hash(board)

        payload, image = _run(
            _call(
                tools,
                board,
                [
                    {"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.01},
                    {"net": "N2", "target_mm": 2000.0, "tolerance_mm": 0.01},
                ],
            )
        )

        assert payload["written"] is False
        assert payload["success"] is False
        assert payload["reason"] == "insufficient amplitude"
        statuses = {item["net"]: item["status"] for item in payload["items"]}
        assert statuses == {"N1": "tuned", "N2": "refused"}
        assert isinstance(image, Image)
        assert _hash(board) == before
        assert _net_length_from_file(board, "N1") == pytest.approx(20.0, abs=1e-9)


class TestGroupMatching:
    def test_longest_targets_the_longest_submitted_net(self, tools, tmp_path):
        board = make_board(tmp_path, name="longest")
        items = [
            {"net": "N1", "target_mm": "longest", "tolerance_mm": 0.01},
            {"net": "N2", "target_mm": "longest", "tolerance_mm": 0.01},
        ]

        payload, _image = _run(_call(tools, board, items))

        assert payload["success"] is True
        assert payload["written"] is True
        statuses = {item["net"]: item for item in payload["items"]}
        assert statuses["N1"]["status"] == "noop"
        assert statuses["N1"]["target_mm"] == pytest.approx(20.0, abs=1e-9)
        assert statuses["N2"]["status"] == "tuned"
        assert statuses["N2"]["target_mm"] == pytest.approx(20.0, abs=1e-9)
        assert statuses["N2"]["added_mm"] == pytest.approx(5.0, abs=1e-6)
        assert _net_length_from_file(board, "N2") == pytest.approx(20.0, abs=0.01)

    def test_single_item_longest_is_a_noop_success(self, tools, tmp_path):
        board = make_board(tmp_path, name="single_longest")
        before = _hash(board)

        payload, _image = _run(
            _call(
                tools,
                board,
                [{"net": "N1", "target_mm": "longest", "tolerance_mm": 0.01}],
            )
        )

        assert payload["success"] is True
        assert payload["written"] is False
        assert payload["items"][0]["status"] == "noop"
        assert _hash(board) == before


class TestItemErrors:
    def test_unknown_net_and_missing_tolerance_are_reported_per_item(self, tools, tmp_path):
        board = make_board(tmp_path, name="item_errors")
        before = _hash(board)

        payload, _image = _run(
            _call(
                tools,
                board,
                [
                    {"net": "NOPE", "target_mm": 25.0, "tolerance_mm": 0.01},
                    {"net": "N1", "target_mm": 25.0},
                    {"net": "N2", "target_mm": 5.0, "tolerance_mm": 0.01},
                ],
            )
        )

        assert payload["success"] is False
        assert payload["written"] is False
        statuses = {item["net"]: item for item in payload["items"]}
        assert statuses["NOPE"]["status"] == "error"
        assert statuses["N1"]["status"] == "error"
        assert "tolerance_mm" in statuses["N1"]["error"]
        assert statuses["N2"]["status"] == "refused"
        assert "shortening" in statuses["N2"]["reason"]
        assert _hash(board) == before

    def test_boolean_numeric_slots_are_rejected(self, tools, tmp_path):
        board = make_board(tmp_path, name="bool")
        payload, _image = _run(
            _call(
                tools,
                board,
                [{"net": "N1", "target_mm": True, "tolerance_mm": 0.01}],
            )
        )
        assert payload["success"] is False
        assert payload["items"][0]["status"] == "error"

        payload2, _image2 = _run(
            _call(
                tools,
                board,
                [{"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.01}],
                options={"amplitude_mm": True},
            )
        )
        assert "must be a number" in payload2["error"]

    def test_options_are_validated(self, tools, tmp_path):
        board = make_board(tmp_path, name="options")
        bad_style, _ = _run(
            _call(
                tools,
                board,
                [{"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.01}],
                options={"style": "zigzag"},
            )
        )
        assert "style must be" in bad_style["error"]
        unknown, _ = _run(
            _call(
                tools,
                board,
                [{"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.01}],
                options={"amplitude": 2.0},
            )
        )
        assert "Unknown option" in unknown["error"]


class TestCancellation:
    def test_cancelled_worker_propagates_and_writes_nothing(self, tools, tmp_path, monkeypatch):
        import kcaa.tools.pcb_routing_tools as routing_tools
        from kcaa.utils.cancellation import RouteCancelled

        board = make_board(tmp_path, name="cancelled")
        before = _hash(board)

        def _cancelled(*_args, **_kwargs):
            raise RouteCancelled("synthetic")

        monkeypatch.setattr(routing_tools, "_tune_sync", _cancelled)

        with pytest.raises(RouteCancelled):
            asyncio.run(
                _call(
                    tools,
                    board,
                    [{"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.01}],
                )
            )

        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")


class TestPadToPadBasis:
    def test_target_and_current_are_pad_to_pad(self, tools, tmp_path, monkeypatch):
        """A dangling stub is copper, but it is not part of the target basis."""
        from kcaa.router.length import measure_net

        board = make_board(tmp_path, name="stub", stub=(10.0, 0.0, 10.0, 4.0))
        before = measure_net(board, "N1", pad_to_pad=True)
        copper_before = measure_net(board, "N1", pad_to_pad=False)
        assert before["length_mm"] == pytest.approx(20.0, abs=1e-6)
        assert copper_before["copper_length_mm"] == pytest.approx(24.0, abs=1e-6)

        payload, _image = _run(
            _call(tools, board, [{"net": "N1", "target_mm": 30.0, "tolerance_mm": 0.01}])
        )

        assert payload["success"] is True
        (item,) = payload["items"]
        assert item["current_mm"] == pytest.approx(20.0, abs=1e-6)
        assert item["copper_length_mm"] == pytest.approx(24.0, abs=1e-6)
        assert item["added_mm"] == pytest.approx(10.0, abs=1e-6)
        assert item["achieved_mm"] == pytest.approx(30.0, abs=1e-6)

        after = measure_net(board, "N1", pad_to_pad=True)
        copper_after = measure_net(board, "N1", pad_to_pad=False)
        assert after["length_mm"] == pytest.approx(30.0, abs=0.01)
        assert copper_after["copper_length_mm"] == pytest.approx(34.0, abs=0.01)

    def test_off_tree_only_segment_refuses_with_reason(self, tools, tmp_path):
        """A long stub off the pad-to-pad tree cannot supply the added length."""
        from kcaa.utils.net_settings import set_net_class_in_pro
        from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

        pcb = tmp_path / "short_tree.kicad_pcb"
        pcb.write_text(
            "(kicad_pcb\n"
            "\t(version 20260206)\n"
            '\t(generator "pcbnew")\n'
            '\t(generator_version "10.0")\n'
            "\t(general\n\t\t(thickness 1.6)\n\t)\n"
            '\t(layers\n\t\t(0 "F.Cu" signal)\n\t\t(31 "B.Cu" signal)\n\t)\n'
            '\t(net "N1")\n'
            '\t(footprint "Test:A"\n\t\t(layer "F.Cu")\n\t\t(at 0 0)\n'
            '\t\t(property "Reference" "A")\n'
            '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))\n\t)\n'
            '\t(footprint "Test:B"\n\t\t(layer "F.Cu")\n\t\t(at 1 0)\n'
            '\t\t(property "Reference" "B")\n'
            '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))\n\t)\n'
            '\t(segment (start 0 0) (end 1 0) (width 0.2) (layer "F.Cu") (net "N1"))\n'
            '\t(segment (start 0.5 0) (end 0.5 30) (width 0.2) (layer "F.Cu") (net "N1"))\n'
            ")\n",
            encoding="utf-8",
        )
        save_pcb(str(pcb), load_pcb(str(pcb)))
        if os.path.exists(str(pcb) + ".bak"):
            os.remove(str(pcb) + ".bak")
        pro = tmp_path / "short_tree.kicad_pro"
        pro.write_text(
            json.dumps(
                {
                    "board": {
                        "design_settings": {
                            "rules": {"min_clearance": 0.2, "min_track_width": 0.15}
                        }
                    },
                    "net_settings": {
                        "classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.2}],
                        "netclass_patterns": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        set_net_class_in_pro(str(pro), "Default", {"track_width": 0.2})
        before = _hash(str(pcb))

        payload, _image = _run(
            _call(
                tools,
                str(pcb),
                [{"net": "N1", "target_mm": 5.0, "tolerance_mm": 0.01}],
            )
        )

        assert payload["success"] is False
        (item,) = payload["items"]
        assert item["status"] == "refused"
        assert item["reason"] == "segment_not_on_pad_to_pad_path"
        assert _hash(str(pcb)) == before


class TestDuplicateItems:
    def test_duplicate_net_is_rejected_up_front(self, tools, tmp_path):
        board = make_board(tmp_path, name="duplicate")
        before = _hash(board)

        payload, _image = _run(
            _call(
                tools,
                board,
                [
                    {"net": "N1", "target_mm": 25.0, "tolerance_mm": 0.01},
                    {"net": "N1", "target_mm": 26.0, "tolerance_mm": 0.01},
                ],
            )
        )

        assert payload["success"] is False
        assert payload["written"] is False
        assert payload["items"][0]["status"] == "tuned"
        assert payload["items"][1]["status"] == "error"
        assert "duplicate tuning item" in payload["items"][1]["error"]
        assert _hash(board) == before


def _long_record_board(tmp_path, *, pad_b, name):
    """Two pads on one 100 mm straight record; the rest is a dangling branch."""
    from kcaa.utils.net_settings import set_net_class_in_pro
    from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

    pcb = tmp_path / f"{name}.kicad_pcb"
    pcb.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n'
        "\t(general\n\t\t(thickness 1.6)\n\t)\n"
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(31 "B.Cu" signal)\n'
        '\t\t(44 "Edge.Cuts" user)\n'
        "\t)\n"
        '\t(net "N1")\n'
        '\t(footprint "Test:A"\n\t\t(layer "F.Cu")\n\t\t(at 0 0)\n'
        '\t\t(property "Reference" "A")\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))\n\t)\n'
        f'\t(footprint "Test:B"\n\t\t(layer "F.Cu")\n\t\t(at {pad_b} 0)\n'
        '\t\t(property "Reference" "B")\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))\n\t)\n'
        '\t(segment (start 0 0) (end 100 0) (width 0.2) (layer "F.Cu") (net "N1"))\n'
        "\t(gr_rect (start -10 -20) (end 110 20) (stroke (width 0.1) (type solid)) "
        '(fill none) (layer "Edge.Cuts"))\n)\n',
        encoding="utf-8",
    )
    save_pcb(str(pcb), load_pcb(str(pcb)))
    if os.path.exists(str(pcb) + ".bak"):
        os.remove(str(pcb) + ".bak")
    pro = tmp_path / f"{name}.kicad_pro"
    pro.write_text(
        json.dumps(
            {
                "board": {
                    "design_settings": {"rules": {"min_clearance": 0.2, "min_track_width": 0.15}}
                },
                "net_settings": {
                    "classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.2}],
                    "netclass_patterns": [],
                },
            }
        ),
        encoding="utf-8",
    )
    set_net_class_in_pro(str(pro), "Default", {"track_width": 0.2})
    return str(pcb)


class TestPadLessSameNetStub:
    """P1: same-net copper that is not on the tree must survive the tune."""

    @staticmethod
    def _board(tmp_path, name):
        text = _BOARD.replace("(at 20 0)", "(at 100 0)").replace("(end 20 0)", "(end 100 0)")
        text = text.replace("(end 30 15)", "(end 120 15)")
        text = text.replace(
            "\t(segment (start 0 5)",
            '\t(segment (start 50 0.15) (end 50 10) (width 0.2) (layer "F.Cu") (net "N1"))\n'
            "\t(segment (start 0 5)",
        )
        return make_board_from_text(tmp_path, name=name, text=text)

    def test_a_stub_at_the_pieces_boundary_stays_attached(self, tools, tmp_path):
        """The reviewer's board: pads 0/100, stub at x=50, target 110."""
        from kcaa.router.length import copper_component_count, measure_net

        board = self._board(tmp_path, "stub_at_half")
        before = _hash(board)
        assert copper_component_count(board, "N1") == 1

        payload, _image = _run(
            _call(tools, board, [{"net": "N1", "target_mm": 110.0, "tolerance_mm": 0.01}])
        )

        # One window per record: the units go on one piece, the other piece is
        # re-emitted straight through x=50, so the stub is still connected.
        assert payload["success"] is True, payload.get("error")
        (item,) = payload["items"]
        assert item["status"] == "tuned"
        assert item["achieved_mm"] == pytest.approx(110.0, abs=0.01)
        assert item["written_length_mm"] == pytest.approx(110.0, abs=0.01)
        assert _hash(board) != before
        assert measure_net(board, "N1", pad_to_pad=True)["length_mm"] == pytest.approx(
            110.0, abs=0.01
        )
        # 0.15 mm is inside the two half-widths: one net, not two islands.
        assert copper_component_count(board, "N1") == 1

    def test_a_window_spanning_the_stub_is_rolled_back(self, tools, tmp_path, monkeypatch):
        """Backstop: if a window ever covers the branch, the write is undone."""
        from kcaa.router.length import CopperSegment, copper_component_count
        import kcaa.router.meander as meander

        def merged(segments):
            groups: dict[int, list] = {}
            order: list[int] = []
            for segment in segments:
                key = id(segment.source) if segment.source is not None else id(segment)
                if key not in groups:
                    groups[key] = []
                    order.append(key)
                groups[key].append(segment)
            windows = []
            for key in order:
                pieces = groups[key]
                source = pieces[0].source
                if len(pieces) == 1 or source is None:
                    windows.extend(pieces)
                    continue
                ux = source.end[0] - source.start[0]
                uy = source.end[1] - source.start[1]

                def along(point, *, begin=source.start, dx=ux, dy=uy):
                    return (point[0] - begin[0]) * dx + (point[1] - begin[1]) * dy

                first = min(pieces, key=lambda piece: along(piece.start))
                last = max(pieces, key=lambda piece: along(piece.end))
                windows.append(
                    CopperSegment(
                        start=first.start,
                        end=last.end,
                        layer=first.layer,
                        net=first.net,
                        length_mm=sum(piece.length_mm for piece in pieces),
                        width=first.width,
                        source=source,
                    )
                )
            return windows

        monkeypatch.setattr(meander, "_window_per_record", merged)
        board = self._board(tmp_path, "stub_spanned")
        before = _hash(board)

        payload, _image = _run(
            _call(tools, board, [{"net": "N1", "target_mm": 110.0, "tolerance_mm": 0.01}])
        )

        (item,) = payload["items"]
        assert payload["success"] is False
        assert payload["written"] is False
        assert "connectivity check failed" in payload["error"]
        assert "connectivity check failed" in item["error"]
        assert "same-net branch was cut" in item["error"]
        # The length matched; only the island count caught the damage.
        assert item["written_length_mm"] == pytest.approx(110.0, abs=0.01)
        assert item["achieved_mm"] == pytest.approx(100.0, abs=0.01)
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")
        assert copper_component_count(board, "N1") == 1


class TestRolledBackCalls:
    """P2-A/P2-B/P2-C: a call that writes nothing reports nothing tuned."""

    @staticmethod
    def _shortcut_board(tmp_path, name):
        text = _BOARD.replace("(at 20 0)", "(at 10 0)").replace("(end 20 0)", "(end 10 0)")
        text = text.replace(
            "\t(segment (start 0 5)",
            '\t(segment (start 0 0) (end 10 0) (width 0.2) (layer "F.Cu") (net "N1"))\n'
            "\t(segment (start 0 5)",
        )
        return make_board_from_text(tmp_path, name=name, text=text)

    @staticmethod
    def _call(tools, board):
        return _call(
            tools,
            board,
            [
                {"net": "N1", "target_mm": 15.0, "tolerance_mm": 0.01},
                {"net": "N2", "target_mm": 20.0, "tolerance_mm": 0.01},
            ],
        )

    def test_validation_failure_rolls_back_every_tuned_item(self, tools, tmp_path):
        board = self._shortcut_board(tmp_path, "shortcut_rollback")
        before = _hash(board)

        payload, _image = _run(self._call(tools, board))

        assert payload["success"] is False
        assert payload["written"] is False
        assert payload["total_added_mm"] == 0.0
        n1, n2 = payload["items"]
        assert n1["status"] == "error"
        # N2 had a legal plan; it must not stay `tuned` with added copper.
        assert n2["status"] == "error"
        assert n2["added_mm"] == 0.0
        assert n2["planned_added_mm"] == pytest.approx(5.0)
        assert n2["written_length_mm"] == pytest.approx(20.0, abs=0.01)
        assert n2["achieved_mm"] == pytest.approx(15.0, abs=0.01)
        assert "rolled back; nothing written" in n2["error"]
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    def test_write_failure_marks_every_item_error(self, tools, tmp_path, monkeypatch):
        import kcaa.tools.pcb_routing_tools as routing_tools

        board = self._shortcut_board(tmp_path, "write_fail")
        before = _hash(board)

        def boom(*args, **kwargs):
            raise OSError("simulated disk full")

        monkeypatch.setattr(routing_tools, "save_pcb", boom)

        payload, _image = _run(self._call(tools, board))

        assert payload["success"] is False
        assert payload["written"] is False
        assert payload["total_added_mm"] == 0.0
        for item in payload["items"]:
            assert item["status"] == "error"
            assert item["added_mm"] == 0.0
            assert "rolled back; nothing written" in item["error"]
            assert item["written_length_mm"] is None
        assert payload["items"][1]["planned_added_mm"] == pytest.approx(5.0)
        assert _hash(board) == before

    def test_validation_exception_marks_every_item_error(self, tools, tmp_path, monkeypatch):
        import kcaa.tools.pcb_routing_tools as routing_tools

        board = self._shortcut_board(tmp_path, "validation_raise")
        before = _hash(board)
        real_save = routing_tools.save_pcb
        real_measure = routing_tools.measure_net
        armed = {"on": False}

        def save_then_arm(path, data):
            written = real_save(path, data)
            armed["on"] = True
            return written

        def raising_measure(path, net, **kwargs):
            if armed["on"]:
                armed["on"] = False
                raise RuntimeError("simulated measurement failure")
            return real_measure(path, net, **kwargs)

        monkeypatch.setattr(routing_tools, "save_pcb", save_then_arm)
        monkeypatch.setattr(routing_tools, "measure_net", raising_measure)

        payload, _image = _run(self._call(tools, board))

        assert payload["success"] is False
        assert payload["written"] is False
        assert "post-write validation raised" in payload["error"]
        for item in payload["items"]:
            assert item["status"] == "error"
            assert item["added_mm"] == 0.0
            assert item["written_length_mm"] is None
            assert "rolled back; nothing written" in item["error"]
        assert _hash(board) == before

    def test_a_failed_board_restore_reports_the_backup(self, tools, tmp_path, monkeypatch):
        """P2-B/P2-C: the error keeps the reason and the backup is named."""
        import kcaa.tools.pcb_routing_tools as routing_tools

        board = self._shortcut_board(tmp_path, "restore_fail")
        caller = b"the caller's backup, not a board\n"
        with open(board + ".bak", "wb") as fh:
            fh.write(caller)
        before_board = open(board, "rb").read()
        real_write = routing_tools.atomic_write_with

        def failing_restore(path, writer, *, create_backup=True, **kwargs):
            if not create_backup and path == board:
                raise OSError("simulated restore failure")
            return real_write(path, writer, create_backup=create_backup, **kwargs)

        monkeypatch.setattr(routing_tools, "atomic_write_with", failing_restore)

        payload, _image = _run(self._call(tools, board))

        assert payload["success"] is False
        assert payload["written"] is True
        assert "could not be restored" in payload["error"]
        # P2-C: the failure reason travels with the restore failure.
        assert "post-write" in payload["error"] and "N1" in payload["error"]
        assert "warning" in payload
        assert "now holds the pre-call board" in payload["warning"]
        with open(board + ".bak", "rb") as fh:
            assert fh.read() == before_board

    def test_a_failed_backup_restore_preserves_the_callers_bytes(
        self, tools, tmp_path, monkeypatch
    ):
        import kcaa.tools.pcb_routing_tools as routing_tools

        board = self._shortcut_board(tmp_path, "backup_recover")
        caller = b"the caller's backup, not a board\n"
        with open(board + ".bak", "wb") as fh:
            fh.write(caller)
        before = _hash(board)
        real_write = routing_tools.atomic_write_with

        def failing_backup(path, writer, *, create_backup=True, **kwargs):
            if not create_backup and path == board + ".bak":
                raise OSError("simulated backup restore failure")
            return real_write(path, writer, create_backup=create_backup, **kwargs)

        monkeypatch.setattr(routing_tools, "atomic_write_with", failing_backup)

        payload, _image = _run(self._call(tools, board))

        assert payload["success"] is False
        assert payload["written"] is False
        assert _hash(board) == before
        assert "warning" in payload
        assert board + ".bak.recovered" in payload["warning"]
        with open(board + ".bak.recovered", "rb") as fh:
            assert fh.read() == caller

    def test_a_failed_backup_restore_keeps_an_older_recovery(self, tools, tmp_path, monkeypatch):
        """P2-1: an existing recovery file is never overwritten."""
        import kcaa.tools.pcb_routing_tools as routing_tools

        board = self._shortcut_board(tmp_path, "backup_older_recovery")
        caller = b"the caller's backup, not a board\n"
        older = b"previous recovery\n"
        with open(board + ".bak", "wb") as fh:
            fh.write(caller)
        with open(board + ".bak.recovered", "wb") as fh:
            fh.write(older)
        before = _hash(board)
        real_write = routing_tools.atomic_write_with

        def failing_backup(path, writer, *, create_backup=True, **kwargs):
            if not create_backup and path == board + ".bak":
                raise OSError("simulated backup restore failure")
            return real_write(path, writer, create_backup=create_backup, **kwargs)

        monkeypatch.setattr(routing_tools, "atomic_write_with", failing_backup)

        payload, _image = _run(self._call(tools, board))

        recovery = board + ".bak.recovered.1"
        assert payload["success"] is False
        assert payload["written"] is False
        assert _hash(board) == before
        assert recovery in payload["warning"]
        assert "was left in place" in payload["warning"]
        with open(board + ".bak.recovered", "rb") as fh:
            assert fh.read() == older
        with open(recovery, "rb") as fh:
            assert fh.read() == caller

    def test_a_failed_board_restore_preserves_the_callers_backup(
        self, tools, tmp_path, monkeypatch
    ):
        """P2-1: the failed-rollback path also keeps the caller's .bak bytes."""
        import kcaa.tools.pcb_routing_tools as routing_tools

        board = self._shortcut_board(tmp_path, "restore_lost_backup")
        caller = b"the caller's backup, not a board\n"
        older = b"previous recovery\n"
        with open(board + ".bak", "wb") as fh:
            fh.write(caller)
        with open(board + ".bak.recovered", "wb") as fh:
            fh.write(older)
        before_board = open(board, "rb").read()
        real_write = routing_tools.atomic_write_with

        def failing_restore(path, writer, *, create_backup=True, **kwargs):
            if not create_backup and path == board:
                raise OSError("simulated restore failure")
            return real_write(path, writer, create_backup=create_backup, **kwargs)

        monkeypatch.setattr(routing_tools, "atomic_write_with", failing_restore)

        payload, _image = _run(self._call(tools, board))

        recovery = board + ".bak.recovered.1"
        assert payload["success"] is False
        assert payload["written"] is True
        assert recovery in payload["warning"]
        assert "the caller's older backup was preserved" in payload["warning"]
        assert "was left in place" in payload["warning"]
        # The .bak now holds the pre-call board; the caller's older bytes
        # are the recovery file, and the older recovery file is untouched.
        with open(board + ".bak", "rb") as fh:
            assert fh.read() == before_board
        with open(recovery, "rb") as fh:
            assert fh.read() == caller
        with open(board + ".bak.recovered", "rb") as fh:
            assert fh.read() == older

    def test_a_failed_board_restore_without_a_backup_still_warns(
        self, tools, tmp_path, monkeypatch
    ):
        """P2-2: the warning names the .bak even when none pre-existed."""
        import kcaa.tools.pcb_routing_tools as routing_tools

        board = self._shortcut_board(tmp_path, "restore_no_backup")
        assert not os.path.exists(board + ".bak")
        real_write = routing_tools.atomic_write_with

        def failing_restore(path, writer, *, create_backup=True, **kwargs):
            if not create_backup and path == board:
                raise OSError("simulated restore failure")
            return real_write(path, writer, create_backup=create_backup, **kwargs)

        monkeypatch.setattr(routing_tools, "atomic_write_with", failing_restore)

        payload, _image = _run(self._call(tools, board))

        assert payload["success"] is False
        assert payload["written"] is True
        assert "warning" in payload
        assert board + ".bak" in payload["warning"]
        assert "now holds the pre-call board" in payload["warning"]
        assert "recovered" not in payload["warning"]


class TestPartlyOnTreeRecord:
    def test_off_tree_remainder_cannot_absorb_the_target(self, tools, tmp_path):
        board = _long_record_board(tmp_path, pad_b=1.0, name="mostly_off_tree")
        before = _hash(board)

        payload, _image = _run(
            _call(tools, board, [{"net": "N1", "target_mm": 6.0, "tolerance_mm": 0.01}])
        )

        assert payload["success"] is False
        (item,) = payload["items"]
        assert item["status"] == "refused"
        assert item["reason"] == "segment_not_on_pad_to_pad_path"
        assert _hash(board) == before
        from kcaa.router.length import measure_net

        assert measure_net(board, "N1", pad_to_pad=True)["length_mm"] == pytest.approx(
            1.0, abs=1e-6
        )

    def test_tune_uses_only_the_on_tree_piece_and_repeats_as_noop(self, tools, tmp_path):
        board = _long_record_board(tmp_path, pad_b=50.0, name="half_on_tree")
        from kcaa.router.length import measure_net
        from kcaa.utils.pcb_sexp_utils import load_pcb
        from kcaa.utils.sexp_utils import sym_str as _sym

        before = measure_net(board, "N1", pad_to_pad=True)
        assert before["length_mm"] == pytest.approx(50.0, abs=1e-6)
        assert before["copper_length_mm"] == pytest.approx(100.0, abs=1e-6)

        payload, _image = _run(
            _call(tools, board, [{"net": "N1", "target_mm": 55.0, "tolerance_mm": 0.01}])
        )

        assert payload["success"] is True
        (item,) = payload["items"]
        assert item["added_mm"] == pytest.approx(5.0, abs=1e-6)
        after = measure_net(board, "N1", pad_to_pad=True)
        assert after["length_mm"] == pytest.approx(55.0, abs=0.01)
        assert after["length_mm"] == pytest.approx(item["achieved_mm"], abs=1e-6)
        assert after["copper_length_mm"] == pytest.approx(105.0, abs=0.01)

        # Every meander element lies on the on-tree piece (x <= 50); the
        # dangling remainder stays a straight record.
        for node in load_pcb(board):
            if not (isinstance(node, list) and node):
                continue
            tag = _sym(node[0])
            if tag not in ("segment", "arc"):
                continue
            xs = []
            ys = []
            for sub in node:
                if (
                    isinstance(sub, list)
                    and len(sub) >= 3
                    and _sym(sub[0])
                    in (
                        "start",
                        "mid",
                        "end",
                    )
                ):
                    xs.append(float(sub[1]))
                    ys.append(float(sub[2]))
            if tag == "arc" or any(abs(y) > 1e-6 for y in ys):
                assert max(xs) <= 50.0 + 1e-6

        after_hash = _hash(board)
        repeat, _image = _run(
            _call(tools, board, [{"net": "N1", "target_mm": 55.0, "tolerance_mm": 0.01}])
        )
        assert repeat["success"] is True
        assert repeat["written"] is False
        assert repeat["items"][0]["status"] == "noop"
        assert _hash(board) == after_hash


class TestSameNetShortcuts:
    def _parallel_board(self, tmp_path):
        text = _BOARD.replace("(at 20 0)", "(at 10 0)").replace("(end 20 0)", "(end 10 0)")
        text = text.replace(
            "\t(segment (start 0 5)",
            '\t(segment (start 2 0.15) (end 8 0.15) (width 0.2) (layer "F.Cu") (net "N1"))\n'
            "\t(segment (start 0 5)",
        )
        return make_board_from_text(tmp_path, name="parallel", text=text)

    def test_parallel_same_net_track_cannot_bypass_the_meander(self, tools, tmp_path):
        """The reviewer's board: byte-identical restore, pieces on the source."""
        from kcaa.router.length import measure_net, pad_to_pad_segments

        board = self._parallel_board(tmp_path)
        before = _hash(board)
        pieces = pad_to_pad_segments(board, "N1")
        assert len(pieces) >= 2
        # The width-touching parallel record must not lend its line to the
        # source record's placement window.
        for piece in pieces:
            assert piece.start[1] == pytest.approx(0.0, abs=1e-9)
            assert piece.end[1] == pytest.approx(0.0, abs=1e-9)

        payload, _image = _run(
            _call(tools, board, [{"net": "N1", "target_mm": 15.0, "tolerance_mm": 0.01}])
        )

        # The parallel track is a real shortcut: no meander on the source can
        # grow the measured tree, so the call must restore, never report 15.
        (item,) = payload["items"]
        assert item["written_length_mm"] == pytest.approx(10.0, abs=0.01)
        assert item["achieved_mm"] == pytest.approx(10.0, abs=0.01)
        assert payload["success"] is False, payload
        assert payload["written"] is False
        assert "restored" in payload["error"]
        assert item["status"] == "error"
        assert measure_net(board, "N1", pad_to_pad=True)["length_mm"] == pytest.approx(
            10.0, abs=0.01
        )
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    def test_width_touching_stub_does_not_move_the_meander_off_the_source(self, tools, tmp_path):
        """A one-ended same-net stub splits the record; the tune still lands."""
        from kcaa.router.length import measure_net, pad_to_pad_segments

        text = _BOARD.replace("(at 20 0)", "(at 10 0)").replace("(end 20 0)", "(end 10 0)")
        text = text.replace(
            "	(segment (start 0 5)",
            '	(segment (start 2 0.15) (end 8 1.5) (width 0.2) (layer "F.Cu") (net "N1"))\n'
            "	(segment (start 0 5)",
        )
        board = make_board_from_text(tmp_path, name="stub", text=text)
        pieces = pad_to_pad_segments(board, "N1")
        assert len(pieces) >= 2
        for piece in pieces:
            assert piece.start[1] == pytest.approx(0.0, abs=1e-9)
            assert piece.end[1] == pytest.approx(0.0, abs=1e-9)

        payload, _image = _run(
            _call(tools, board, [{"net": "N1", "target_mm": 15.0, "tolerance_mm": 0.01}])
        )

        assert payload["success"] is True
        (item,) = payload["items"]
        assert item["status"] == "tuned"
        assert item["achieved_mm"] == pytest.approx(15.0, abs=0.01)
        assert item["written_length_mm"] == pytest.approx(15.0, abs=0.01)
        assert measure_net(board, "N1", pad_to_pad=True)["length_mm"] == pytest.approx(
            15.0, abs=0.01
        )

        after_hash = _hash(board)
        repeat, _image = _run(
            _call(tools, board, [{"net": "N1", "target_mm": 15.0, "tolerance_mm": 0.01}])
        )
        assert repeat["success"] is True
        assert repeat["written"] is False
        assert repeat["items"][0]["status"] == "noop"
        assert _hash(board) == after_hash

    def test_untouched_duplicate_record_is_caught_after_the_write(self, tools, tmp_path):
        """A same-net shortcut that survives the meander restores the board."""
        from kcaa.router.length import measure_net

        text = _BOARD.replace("(at 20 0)", "(at 10 0)").replace("(end 20 0)", "(end 10 0)")
        text = text.replace(
            "\t(segment (start 0 5)",
            '\t(segment (start 0 0) (end 10 0) (width 0.2) (layer "F.Cu") (net "N1"))\n'
            "\t(segment (start 0 5)",
        )
        board = make_board_from_text(tmp_path, name="shortcut", text=text)
        before = _hash(board)

        payload, _image = _run(
            _call(tools, board, [{"net": "N1", "target_mm": 15.0, "tolerance_mm": 0.01}])
        )

        (item,) = payload["items"]
        assert item["written_length_mm"] == pytest.approx(10.0, abs=0.01)
        assert item["achieved_mm"] == pytest.approx(10.0, abs=0.01)
        assert payload["success"] is False, payload
        assert payload["written"] is False
        assert "restored" in payload["error"]
        assert item["status"] == "error"
        assert measure_net(board, "N1", pad_to_pad=True)["length_mm"] == pytest.approx(
            10.0, abs=0.01
        )
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    def test_two_pieces_of_one_record_do_not_fail_at_apply(self, tools, tmp_path):
        """Pads at 0/50/100: one plan per record, reported per item."""
        from kcaa.router.length import pad_to_pad_segments

        text = _BOARD.replace("(at 20 0)", "(at 100 0)").replace("(end 20 0)", "(end 100 0)")
        text = text.replace("(end 30 15)", "(end 120 15)")
        text = text.replace(
            '\t(footprint "Test:K1"',
            '\t(footprint "Test:J3"\n\t\t(layer "F.Cu")\n\t\t(at 50 0)\n'
            '\t\t(property "Reference" "J3")\n'
            '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net "N1"))\n\t)\n'
            '\t(footprint "Test:K1"',
        )
        board = make_board_from_text(tmp_path, name="three_pads", text=text)
        pieces = pad_to_pad_segments(board, "N1")
        assert len({id(piece.source) for piece in pieces}) == 1
        assert len(pieces) >= 2
        before = _hash(board)

        payload, _image = _run(
            _call(tools, board, [{"net": "N1", "target_mm": 3000.0, "tolerance_mm": 0.01}])
        )

        # The old failure was a late apply_plans error with no item reporting.
        assert "items" in payload, payload.get("error")
        assert len(payload["items"]) == 1
        assert "no longer on the board" not in payload.get("error", "")
        assert payload["items"][0]["status"] == "refused"
        # P2-E: the refusal names the rule that explains it.
        assert "one meander window" in payload["items"][0]["hint"]
        assert payload["written"] is False
        assert _hash(board) == before
