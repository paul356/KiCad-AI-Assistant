"""
Unit tests for the ``pcb_route_diff_pair`` tool.

Fixtures are minimal pad skeletons persisted through the product's own
``save_pcb``; netclass values are written with
:func:`kcaa.utils.net_settings.set_net_class_in_pro`.
"""

import asyncio
import hashlib
import json
import math
import os

from fastmcp.utilities.types import Image
import pytest

FIXTURE_STEM = "pair"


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


def _pad_pair(ref, x, *, tht=False):
    pad_kind = "thru_hole circle" if tht else "smd rect"
    layers = '"*.Cu" "*.Mask"' if tht else '"F.Cu"'
    drill = " (drill 0.4)" if tht else ""
    size = "0.8 0.8" if tht else "0.5 0.5"
    return f"""\t(footprint "Test:PAIR"
\t\t(layer "F.Cu")
\t\t(at {x} 0)
\t\t(property "Reference" "{ref}")
\t\t(pad "1" {pad_kind} (at 0 -1.6) (size {size}){drill} (layers {layers}) (net "USB_P"))
\t\t(pad "2" {pad_kind} (at 0 1.6) (size {size}){drill} (layers {layers}) (net "USB_N"))
\t)
"""


def make_board(tmp_path, *, tht=False, name=FIXTURE_STEM):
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
        '\t(net "USB_P")\n'
        '\t(net "USB_N")\n'
        + _pad_pair("J1", 0, tht=tht)
        + _pad_pair("J2", 20, tht=tht)
        + "\t(gr_rect (start -5 -5) (end 25 5) (stroke (width 0.1) (type solid)) "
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
                    "design_settings": {
                        "rules": {
                            "min_clearance": 0.2,
                            "min_track_width": 0.15,
                            "min_via_size": 0.5,
                            "min_through_drill": 0.25,
                        }
                    }
                },
                "net_settings": {
                    "classes": [
                        {
                            "name": "Default",
                            "clearance": 0.2,
                            "track_width": 0.2,
                            "via_diameter": 0.6,
                            "via_drill": 0.3,
                        }
                    ],
                    "netclass_patterns": [],
                },
            }
        ),
        encoding="utf-8",
    )
    set_net_class_in_pro(
        str(pro),
        "Default",
        {
            "diff_pair_width": 0.2,
            "diff_pair_gap": 0.2,
            "diff_pair_via_gap": 0.2,
        },
    )
    return str(pcb)


def _run(raw):
    result = asyncio.run(raw)
    if isinstance(result, tuple):
        return json.loads(result[0]), result[1]
    if isinstance(result, str):
        return json.loads(result), None
    return result, None


def _call(tools, board, **kwargs):
    params = {
        "pcb_path": board,
        "ref_p": "J1",
        "pad_p": "1",
        "ref_n": "J2",
        "pad_n": "2",
        "net_p": "USB_P",
        "net_n": "USB_N",
        "ctx": None,
    }
    params.update(kwargs)
    return tools["pcb_route_diff_pair"](**params)


def _hash(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


class TestSuccess:
    def test_writes_complete_pair_with_png(self, tools, tmp_path, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_board(tmp_path)
        before = _hash(board)

        payload, image = _run(_call(tools, board))

        assert "error" not in payload
        assert payload["pair"] == {"p": "USB_P", "n": "USB_N"}
        assert payload["width"] == pytest.approx(0.2)
        assert payload["gap"] == pytest.approx(0.2)
        assert payload["gap_source"] == "netclass:diff_pair_gap"
        assert payload["width_source"] == "netclass:diff_pair_width"
        assert payload["measured_gap_mm"] == pytest.approx(0.2, abs=5e-6)
        assert payload["skew_mm"] == pytest.approx(0.0, abs=1e-6)
        assert payload["uncoupled_mm"] == pytest.approx(2.8, abs=1e-6)
        assert payload["backup_path"] is not None
        assert payload["dry_run"] is False
        assert isinstance(image, Image)
        assert image.data[:8] == b"\x89PNG\r\n\x1a\n"
        assert _hash(board) != before

        # Both nets and all geometry are on the board (one write).
        from kcaa.utils.pcb_sexp_utils import load_pcb
        from kcaa.utils.sexp_utils import sym_str as _sym

        data = load_pcb(board)
        segments = [item for item in data if isinstance(item, list) and _sym(item[0]) == "segment"]
        nets = {
            _sym(sub[1])
            for item in segments
            for sub in item
            if isinstance(sub, list) and _sym(sub[0]) == "net"
        }
        assert nets == {"USB_P", "USB_N"}
        assert len(segments) == payload["segment_count"] == 6

    def test_no_png_without_render_opt_in(self, tools, tmp_path, monkeypatch):
        monkeypatch.delenv("KICAD_MCP_RENDER_ROUTE_PNG", raising=False)
        board = make_board(tmp_path, name="no_png")

        payload, image = _run(_call(tools, board))

        assert "error" not in payload
        assert image is None

    def test_dry_run_writes_nothing_but_returns_geometry_and_png(
        self, tools, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_board(tmp_path, name="dry")
        before = _hash(board)

        payload, image = _run(_call(tools, board, dry_run=True))

        assert "error" not in payload
        assert payload["dry_run"] is True
        assert payload["backup_path"] is None
        assert payload["segment_count"] == 6
        assert payload["measured_gap_mm"] == pytest.approx(0.2, abs=5e-6)
        assert isinstance(image, Image)
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    def test_paired_vias_are_written_together(self, tools, tmp_path, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_board(tmp_path, name="vias", tht=True)

        payload, _image = _run(
            _call(
                tools,
                board,
                waypoints=[{"kind": "via", "pos": [10.0, 0.0], "to_layer": "B.Cu"}],
            )
        )

        assert "error" not in payload
        assert payload["via_count"] == 2
        assert payload["layers_used"] == ["F.Cu", "B.Cu"]
        p_via = next(v for v in payload["vias"] if v["net"] == "USB_P")
        n_via = next(v for v in payload["vias"] if v["net"] == "USB_N")
        centroid_gap = math.hypot(p_via["x"] - n_via["x"], p_via["y"] - n_via["y"])
        edge_gap = centroid_gap - (p_via["diameter"] / 2 + n_via["diameter"] / 2)
        assert edge_gap == pytest.approx(0.2, abs=1e-6)


class TestHandledFailure:
    def test_uncoupled_limit_fails_and_writes_nothing(self, tools, tmp_path, monkeypatch):
        """Acceptance 5 + 4: handled failure renders, board stays byte-identical."""
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_board(tmp_path, name="uncoupled_limit")
        before = _hash(board)

        payload, image = _run(_call(tools, board, options={"max_uncoupled_mm": 0.5}))

        assert "uncoupled length" in payload["error"]
        assert payload["failed_path"]
        assert isinstance(image, Image)
        assert image.data[:8] == b"\x89PNG\r\n\x1a\n"
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    def test_equal_nets_is_a_hard_error_with_render(self, tools, tmp_path, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_board(tmp_path, name="equal_nets")
        before = _hash(board)

        payload, image = _run(_call(tools, board, net_n="USB_P"))

        assert "must differ" in payload["error"]
        assert isinstance(image, Image)
        assert _hash(board) == before

    def test_boolean_numeric_is_rejected_and_writes_nothing(self, tools, tmp_path, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_board(tmp_path, name="bool_width")
        before = _hash(board)

        payload, _image = _run(_call(tools, board, width=True))

        assert "boolean" in payload["error"]
        assert _hash(board) == before

    def test_missing_pad_is_named_in_the_error(self, tools, tmp_path):
        board = make_board(tmp_path, name="missing_pad")
        before = _hash(board)

        payload, _image = _run(_call(tools, board, pad_n="9"))

        assert "J2/9" in payload["error"]
        assert _hash(board) == before

    def test_unknown_option_is_rejected_before_routing(self, tools, tmp_path):
        board = make_board(tmp_path, name="bad_option")
        payload, image = _run(_call(tools, board, options={"gap_mm": 0.2}))

        assert "Unknown option" in payload["error"]
        assert image is None


class TestCancellation:
    def test_worker_cancellation_propagates_and_writes_nothing(self, tools, tmp_path, monkeypatch):
        import kcaa.tools.pcb_routing_tools as routing_tools
        from kcaa.utils.cancellation import RouteCancelled

        board = make_board(tmp_path, name="cancelled")
        before = _hash(board)

        def _cancelled(req, *, cancel=None):
            raise RouteCancelled("synthetic")

        monkeypatch.setattr(routing_tools, "route_diff_pair", _cancelled)

        with pytest.raises(RouteCancelled):
            asyncio.run(_call(tools, board))

        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    def test_cancelled_token_route_writes_nothing(self, tools, tmp_path):
        """A token cancelled mid-flight is observed inside the engine."""
        board = make_board(tmp_path, name="token_cancelled")
        before = _hash(board)
        from kcaa.router.pair import PairRouteRequest, route_diff_pair
        from kcaa.utils.cancellation import CancelToken, RouteCancelled

        token = CancelToken()
        token.cancel()
        with pytest.raises(RouteCancelled):
            route_diff_pair(
                PairRouteRequest(
                    pcb_path=board,
                    ref_p="J1",
                    pad_p="1",
                    ref_n="J2",
                    pad_n="2",
                    net_p="USB_P",
                    net_n="USB_N",
                ),
                cancel=token,
            )
        assert _hash(board) == before
