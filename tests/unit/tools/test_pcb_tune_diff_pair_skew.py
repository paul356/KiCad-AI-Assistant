"""
Unit tests for the ``pcb_tune_diff_pair_skew`` tool.

The fixture is a real pair routed by ``route_diff_pair`` (P1) on a board
built with the repo's own writers; a blocker forces a detour so the two
sides have a genuine skew.
"""

import asyncio
import hashlib
import json
import math
import os

from fastmcp.utilities.types import Image
import pytest
from shapely.geometry import LineString, MultiLineString

from kcaa.router.length import measure_net
from kcaa.router.pair import PairRouteRequest, pair_skew_from_file, route_diff_pair
from kcaa.router.path_postprocess import OutputSegment, emit_arc_nodes, emit_segment_nodes
from kcaa.utils.net_settings import set_net_class_in_pro
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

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
\t(net "USB_P")
\t(net "USB_N")
\t(net "GND")
\t(footprint "Test:J1"
\t\t(layer "F.Cu")
\t\t(at 0 0)
\t\t(property "Reference" "J1")
\t\t(pad "1" smd rect (at 0 -6) (size 0.5 0.5) (layers "F.Cu") (net "USB_P"))
\t\t(pad "2" smd rect (at 0 6) (size 0.5 0.5) (layers "F.Cu") (net "USB_N"))
\t)
\t(footprint "Test:J2"
\t\t(layer "F.Cu")
\t\t(at 20 0)
\t\t(property "Reference" "J2")
\t\t(pad "1" smd rect (at 0 -6) (size 0.5 0.5) (layers "F.Cu") (net "USB_P"))
\t\t(pad "2" smd rect (at 0 6) (size 0.5 0.5) (layers "F.Cu") (net "USB_N"))
\t)
\t(footprint "Test:BLOCK"
\t\t(layer "F.Cu")
\t\t(at 10 0)
\t\t(property "Reference" "D1")
\t\t(pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net "GND"))
\t)
\t(gr_rect (start -10 -12) (end 30 12) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
)
"""

_WIDTH = 0.2
_GAP = 0.2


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


def make_pair_board(tmp_path, *, name="skew"):
    """Route a real P/N pair with a detour-induced skew."""
    pcb = tmp_path / f"{name}.kicad_pcb"
    pcb.write_text(_BOARD, encoding="utf-8")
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
            "diff_pair_width": _WIDTH,
            "diff_pair_gap": _GAP,
            "diff_pair_via_gap": 0.2,
        },
    )
    result = route_diff_pair(
        PairRouteRequest(
            pcb_path=str(pcb),
            ref_p="J1",
            pad_p="1",
            ref_n="J2",
            pad_n="2",
            net_p="USB_P",
            net_n="USB_N",
        )
    )
    assert abs(result.length_p_mm - result.length_n_mm) > 0.1, "fixture needs a real skew"
    data = load_pcb(str(pcb))
    data.extend(emit_segment_nodes(result.segments))
    data.extend(emit_arc_nodes(result.arcs))
    save_pcb(str(pcb), data)
    if os.path.exists(str(pcb) + ".bak"):
        os.remove(str(pcb) + ".bak")
    return str(pcb)


def _hash(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def _append_copper(path, x1, y1, x2, y2, net="USB_P"):
    """Append one straight same-net record, keeping the fixture byte-stable."""
    data = load_pcb(path)
    data.extend(
        emit_segment_nodes(
            [OutputSegment(x1=x1, y1=y1, x2=x2, y2=y2, width=_WIDTH, layer="F.Cu", net=net)]
        )
    )
    save_pcb(path, data)
    if os.path.exists(path + ".bak"):
        os.remove(path + ".bak")


def _point(node, tag):
    for sub in node:
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == tag:
            return float(sub[1]), float(sub[2])
    return None


def _node_net(node):
    for sub in node:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "net":
            return _sym(sub[1])
    return None


def _arc_points(start, mid, end, samples=24):
    ax, ay = start
    bx, by = mid
    cx, cy = end
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return [start, end]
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
    return [
        (
            ux + radius * math.cos(a0 + sweep * k / samples),
            uy + radius * math.sin(a0 + sweep * k / samples),
        )
        for k in range(samples + 1)
    ]


def _records(pcb_path):
    """Every (kind, net, points, width, layer) copper record on the pair."""
    out = []
    for item in load_pcb(pcb_path):
        if not (isinstance(item, list) and item):
            continue
        tag = _sym(item[0])
        net = _node_net(item)
        if tag not in ("segment", "arc") or net not in ("USB_P", "USB_N"):
            continue
        start = _point(item, "start")
        end = _point(item, "end")
        width = None
        layer = None
        for sub in item:
            if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "width":
                width = float(sub[1])
            if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "layer":
                layer = _sym(sub[1])
        if tag == "segment":
            points = [start, end]
        else:
            points = _arc_points(start, _point(item, "mid"), end)
        out.append((tag, net, tuple(points), width, layer))
    return out


def _coupled_records(pcb_path):
    """Records whose length mostly runs at the target pair gap."""
    records = _records(pcb_path)
    by_net = {
        net: MultiLineString([list(rec[2]) for rec in records if rec[1] == net])
        for net in ("USB_P", "USB_N")
    }
    out = set()
    for kind, net, points, width, layer in records:
        other = by_net["USB_N" if net == "USB_P" else "USB_P"]
        line = LineString(list(points))
        steps = max(4, int(math.ceil(line.length / 0.1)))
        step = line.length / steps
        coupled = 0.0
        for k in range(steps):
            distance = line.interpolate((k + 0.5) * step).distance(other)
            if abs(distance - (_WIDTH + _GAP)) <= 0.01:
                coupled += step
        if coupled / line.length >= 0.8:
            out.add((kind, net, points, width, layer))
    return out


def _run(raw):
    result = asyncio.run(raw)
    if isinstance(result, tuple):
        return json.loads(result[0]), result[1]
    if isinstance(result, str):
        return json.loads(result), None
    return result, None


def _call(tools, board, items, **kwargs):
    return tools["pcb_tune_diff_pair_skew"](pcb_path=board, pairs=items, ctx=None, **kwargs)


class TestSkewTuning:
    def test_tunes_only_the_short_side_into_the_band(self, tools, tmp_path, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_pair_board(tmp_path)
        before = pair_skew_from_file(board, "USB_P", "USB_N")
        long_net = "USB_P" if before["length_p_mm"] > before["length_n_mm"] else "USB_N"

        payload, image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        (item,) = payload["items"]
        assert item["short_net"] == "USB_N"
        assert payload["success"] is True
        assert payload["written"] is True
        assert item["status"] == "tuned"
        assert item["long_net"] == long_net
        assert item["skew_before_mm"] == pytest.approx(
            abs(before["length_p_mm"] - before["length_n_mm"]), abs=1e-6
        )
        assert abs(item["skew_after_mm"]) <= 0.01 + 1e-9
        assert item["added_mm"] > 0

        after = pair_skew_from_file(board, "USB_P", "USB_N")
        long_before = max(before["length_p_mm"], before["length_n_mm"])
        long_after = max(after["length_p_mm"], after["length_n_mm"])
        short_before = min(before["length_p_mm"], before["length_n_mm"])
        short_after = min(after["length_p_mm"], after["length_n_mm"])
        assert long_after == pytest.approx(long_before, abs=1e-9)
        assert short_after - short_before == pytest.approx(item["added_mm"], abs=1e-6)
        assert abs(after["skew_mm"]) <= 0.01 + 1e-9
        assert isinstance(image, Image)
        assert image.data[:8] == b"\x89PNG\r\n\x1a\n"

    def test_coupled_span_record_set_is_unchanged(self, tools, tmp_path):
        """Acceptance 1: the coupled segment/arc record set is identical."""
        board = make_pair_board(tmp_path, name="coupled")
        before = pair_skew_from_file(board, "USB_P", "USB_N")
        long_net = "USB_P" if before["length_p_mm"] > before["length_n_mm"] else "USB_N"
        records_before = _records(board)
        long_before = [rec for rec in records_before if rec[1] == long_net]
        coupled_before = _coupled_records(board)
        assert coupled_before, "fixture must have a coupled span"

        payload, _image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 50.0},
            )
        )
        assert payload["written"] is True
        assert payload["items"][0]["long_net"] == long_net

        coupled_after = _coupled_records(board)
        assert coupled_after == coupled_before
        # The long side is entirely untouched, not merely its coupled span.
        long_after = [rec for rec in _records(board) if rec[1] == long_net]
        assert long_after == long_before

    def test_uncoupled_limit_refuses_and_writes_nothing(self, tools, tmp_path, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_pair_board(tmp_path, name="uncoupled_limit")
        before_hash = _hash(board)

        payload, image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 11.9},
            )
        )

        assert payload["success"] is False
        assert payload["written"] is False
        (item,) = payload["items"]
        assert item["status"] == "refused"
        assert item["reason"] == "uncoupled limit exceeded"
        assert item["uncoupled_mm"] > 11.9
        assert item["max_uncoupled_mm"] == pytest.approx(11.9)
        assert isinstance(image, Image)
        assert _hash(board) == before_hash

    def test_noop_when_already_within_the_band(self, tools, tmp_path):
        board = make_pair_board(tmp_path, name="noop")
        before_hash = _hash(board)

        payload, _image = _run(_call(tools, board, [{"pair": "USB_P", "max_skew_mm": 1.0}]))

        assert payload["success"] is True
        assert payload["written"] is False
        (item,) = payload["items"]
        assert item["status"] == "noop"
        assert item["added_mm"] == 0.0
        assert _hash(board) == before_hash

    def test_second_identical_call_is_a_noop(self, tools, tmp_path):
        board = make_pair_board(tmp_path, name="idempotent")
        items = [{"pair": "USB_P", "max_skew_mm": 0.01}]
        first, _ = _run(_call(tools, board, items, options={"max_uncoupled_mm": 50.0}))
        assert first["written"] is True
        after_first = _hash(board)

        second, _ = _run(_call(tools, board, items, options={"max_uncoupled_mm": 50.0}))

        assert second["success"] is True
        assert second["written"] is False
        assert second["items"][0]["status"] == "noop"
        assert _hash(board) == after_first

    def test_insufficient_amplitude_shape(self, tools, tmp_path, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_pair_board(tmp_path, name="amplitude")
        before_hash = _hash(board)

        payload, image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"amplitude_mm": 0.05},
            )
        )

        assert payload["success"] is False
        assert payload["reason"] == "insufficient amplitude"
        assert payload["max_amplitude_mm"] is not None
        assert payload["shortfall_mm"] > 0
        assert payload["items"][0]["status"] == "refused"
        assert isinstance(image, Image)
        assert _hash(board) == before_hash

    def test_slash_identifier_form(self, tools, tmp_path):
        board = make_pair_board(tmp_path, name="slash")
        payload, _image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_N/USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 50.0},
            )
        )
        assert payload["success"] is True
        assert payload["items"][0]["status"] == "tuned"

    def test_dry_run_writes_nothing(self, tools, tmp_path, monkeypatch):
        monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
        board = make_pair_board(tmp_path, name="dry")
        before_hash = _hash(board)

        payload, image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                dry_run=True,
                options={"max_uncoupled_mm": 50.0},
            )
        )

        assert payload["success"] is True
        assert payload["written"] is False
        assert payload["dry_run"] is True
        assert payload["items"][0]["added_mm"] > 0
        assert isinstance(image, Image)
        assert _hash(board) == before_hash


_REASON_PADS = """\t(footprint "Test:J1"
\t\t(layer "F.Cu")
\t\t(at 10 10)
\t\t(property "Reference" "J1")
\t\t(pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net "TST_P"))
\t)
\t(footprint "Test:J2"
\t\t(layer "F.Cu")
\t\t(at 12 10)
\t\t(property "Reference" "J2")
\t\t(pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net "TST_P"))
\t)
\t(footprint "Test:J3"
\t\t(layer "F.Cu")
\t\t(at 10 20)
\t\t(property "Reference" "J3")
\t\t(pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net "TST_N"))
\t)
\t(footprint "Test:J4"
\t\t(layer "F.Cu")
\t\t(at 12 20)
\t\t(property "Reference" "J4")
\t\t(pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net "TST_N"))
\t)
"""

_REASON_TRACK = '\t(segment (start 10 20) (end 12 20) (width 0.2) (layer "F.Cu") (net "TST_N"))\n'

_REASON_ZONE = """\t(zone
\t\t(net "TST_P")
\t\t(layer "F.Cu")
\t\t(hatch edge 0.5)
\t\t(connect_pads yes (clearance 0.2))
\t\t(min_thickness 0.25)
\t\t(fill yes)
\t\t(polygon (pts (xy 9 9) (xy 13 9) (xy 13 11) (xy 9 11)))
\t\t(filled_polygon
\t\t\t(layer "F.Cu")
\t\t\t(pts (xy 9 9) (xy 13 9) (xy 13 11) (xy 9 11))
\t\t)
\t)
"""


def _write_reason_board(tmp_path, name, *, pour, track):
    """A TST_P/TST_N pair: TST_P joined by a pour or not, TST_N tracked or not."""
    text = (
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n'
        "\t(general (thickness 1.6))\n"
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(2 "B.Cu" signal)\n'
        "\t)\n"
        + _REASON_PADS
        + (_REASON_TRACK if track else "")
        + (_REASON_ZONE if pour else "")
        + "\t(gr_rect (start 0 0) (end 20 30) (stroke (width 0.1) (type solid)) "
        '(fill none) (layer "Edge.Cuts"))\n'
        ")\n"
    )
    pcb = tmp_path / f"{name}.kicad_pcb"
    pcb.write_text(text, encoding="utf-8")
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
        {"diff_pair_width": _WIDTH, "diff_pair_gap": _GAP, "diff_pair_via_gap": 0.2},
    )
    return str(pcb)


class TestRefusalReasons:
    """Pour-only pairs are refused with an accurate reason."""

    def test_pour_only_pair_is_refused_without_claiming_it_is_unrouted(self, tools, tmp_path):
        board = _write_reason_board(tmp_path, "skew_pour", pour=True, track=True)
        measured = measure_net(board, "TST_P")
        assert measured["unrouted"] is False
        assert measured["length_mm"] is None
        assert measured["length_unavailable_reason"] == "pour_only_connection"

        payload, _image = _run(_call(tools, board, [{"pair": "TST_P", "max_skew_mm": 0.05}]))

        (item,) = payload["items"]
        assert item["status"] == "error"
        assert item["error"] == (
            "pair 'TST_P/TST_N' is routed only through a pour; no measured length to compare"
        )
        assert payload["written"] is False

    def test_unrouted_pair_keeps_the_existing_wording(self, tools, tmp_path):
        board = _write_reason_board(tmp_path, "skew_open", pour=False, track=False)
        assert measure_net(board, "TST_P")["unrouted"] is True
        assert measure_net(board, "TST_N")["unrouted"] is True

        payload, _image = _run(_call(tools, board, [{"pair": "TST_P", "max_skew_mm": 0.05}]))

        (item,) = payload["items"]
        assert item["status"] == "error"
        assert item["error"] == "pair 'TST_P/TST_N' is not fully routed"


class TestErrorsAndAtomicity:
    def test_unknown_pair_is_a_per_item_error_and_blocks_the_write(self, tools, tmp_path):
        board = make_pair_board(tmp_path, name="unknown")
        before_hash = _hash(board)

        payload, _image = _run(
            _call(
                tools,
                board,
                [
                    {"pair": "NOPE", "max_skew_mm": 0.01},
                    {"pair": "USB_P", "max_skew_mm": 0.01},
                ],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        assert payload["success"] is False
        assert payload["written"] is False
        statuses = {item["pair"]: item["status"] for item in payload["items"]}
        assert statuses["NOPE"] == "error"
        assert statuses["USB_P"] == "tuned"
        assert _hash(board) == before_hash

    def test_missing_max_skew_and_boolean_are_errors(self, tools, tmp_path):
        board = make_pair_board(tmp_path, name="bad_items")
        payload, _image = _run(
            _call(
                tools,
                board,
                [
                    {"pair": "USB_P"},
                    {"pair": "USB_P", "max_skew_mm": True},
                ],
            )
        )
        assert payload["success"] is False
        assert all(item["status"] == "error" for item in payload["items"])
        assert "max_skew_mm" in payload["items"][0]["error"]

    def test_options_are_validated(self, tools, tmp_path):
        board = make_pair_board(tmp_path, name="bad_options")
        bad, _ = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"amplitude": 2.0},
            )
        )
        assert "Unknown option" in bad["error"]
        bad_style, _ = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"style": "sawtooth"},
            )
        )
        assert "style must be" in bad_style["error"]

    def test_cancelled_worker_propagates_and_writes_nothing(self, tools, tmp_path, monkeypatch):
        import kcaa.tools.pcb_routing_tools as routing_tools
        from kcaa.utils.cancellation import RouteCancelled

        board = make_pair_board(tmp_path, name="cancelled")
        before_hash = _hash(board)

        def _cancelled(*_args, **_kwargs):
            raise RouteCancelled("synthetic")

        monkeypatch.setattr(routing_tools, "_skew_sync", _cancelled)

        with pytest.raises(RouteCancelled):
            asyncio.run(_call(tools, board, [{"pair": "USB_P", "max_skew_mm": 0.01}]))
        assert _hash(board) == before_hash


# ---------------------------------------------------------------------------
# Coupled classifier / uncoupled sub-run unit tests (review B4)
# ---------------------------------------------------------------------------


def _segment(start, end, net="A", layer="F.Cu", width=0.2):
    from kcaa.router.length import CopperSegment

    length = math.hypot(end[0] - start[0], end[1] - start[1])
    return CopperSegment(start=start, end=end, layer=layer, net=net, length_mm=length, width=width)


def _write_two_net_board(tmp_path, name, a_segments, b_segments):
    from kcaa.utils.pcb_sexp_utils import save_pcb

    pcb = tmp_path / f"{name}.kicad_pcb"
    segments = "".join(
        f'\t(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.2) (layer "F.Cu") (net "{net}"))\n'
        for net, items in (("A", a_segments), ("B", b_segments))
        for x1, y1, x2, y2 in items
    )
    pcb.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n'
        "\t(general\n\t\t(thickness 1.6)\n\t)\n"
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(31 "B.Cu" signal)\n'
        "\t)\n"
        '\t(net "A")\n'
        '\t(net "B")\n'
        f"{segments}"
        ")\n",
        encoding="utf-8",
    )
    save_pcb(str(pcb), load_pcb(str(pcb)))
    if os.path.exists(str(pcb) + ".bak"):
        os.remove(str(pcb) + ".bak")
    return str(pcb)


class TestCoupledClassifier:
    def test_zero_length_record_is_zero(self):
        from shapely.geometry import MultiLineString

        from kcaa.tools.pcb_routing_tools import _coupled_fraction

        segment = _segment((1.0, 1.0), (1.0, 1.0))
        other = MultiLineString([[(0.0, 1.4), (10.0, 1.4)]])
        assert _coupled_fraction(segment, other, 0.4) == 0.0

    def test_fully_coupled_record_is_one(self):
        from shapely.geometry import MultiLineString

        from kcaa.tools.pcb_routing_tools import _coupled_fraction

        segment = _segment((0.0, 0.0), (10.0, 0.0))
        other = MultiLineString([[(0.0, 0.4), (10.0, 0.4)]])
        assert _coupled_fraction(segment, other, 0.4) == pytest.approx(1.0, abs=1e-9)

    def test_fully_uncoupled_record_is_zero(self):
        from shapely.geometry import MultiLineString

        from kcaa.tools.pcb_routing_tools import _coupled_fraction

        segment = _segment((0.0, 0.0), (10.0, 0.0))
        other = MultiLineString([[(0.0, 5.0), (10.0, 5.0)]])
        assert _coupled_fraction(segment, other, 0.4) == pytest.approx(0.0, abs=1e-9)

    def test_mixed_record_is_half(self):
        from shapely.geometry import MultiLineString

        from kcaa.tools.pcb_routing_tools import _coupled_fraction

        segment = _segment((0.0, 0.0), (10.0, 0.0))
        other = MultiLineString([[(0.0, 0.4), (5.0, 0.4)]])
        assert _coupled_fraction(segment, other, 0.4) == pytest.approx(0.5, abs=0.02)


class TestUncoupledSubRuns:
    def test_partly_coupled_record_yields_only_its_uncoupled_run(self, tmp_path):
        from kcaa.tools.pcb_routing_tools import _uncoupled_segments

        pcb = _write_two_net_board(
            tmp_path,
            "partial",
            [(0.0, 0.0, 10.0, 0.0)],
            [(0.0, 0.4, 5.0, 0.4)],
        )

        runs = _uncoupled_segments(pcb, "A", "B", 0.2, 0.2, None)

        assert len(runs) == 1
        run = runs[0]
        assert run.start[0] == pytest.approx(5.0, abs=0.11)
        assert run.start[1] == pytest.approx(0.0, abs=1e-9)
        assert run.end[0] == pytest.approx(10.0, abs=1e-9)
        assert run.length_mm == pytest.approx(5.0, abs=0.11)
        assert run.source is not None
        assert run.source.start == pytest.approx((0.0, 0.0))
        assert run.source.end == pytest.approx((10.0, 0.0))

    def test_fully_coupled_record_has_no_sub_run(self, tmp_path):
        from kcaa.tools.pcb_routing_tools import _uncoupled_segments

        pcb = _write_two_net_board(
            tmp_path,
            "fully_coupled",
            [(0.0, 0.0, 10.0, 0.0)],
            [(0.0, 0.4, 10.0, 0.4)],
        )
        assert _uncoupled_segments(pcb, "A", "B", 0.2, 0.2, None) == []

    def test_fully_uncoupled_record_is_one_whole_sub_run(self, tmp_path):
        from kcaa.tools.pcb_routing_tools import _uncoupled_segments

        pcb = _write_two_net_board(
            tmp_path,
            "fully_uncoupled",
            [(0.0, 0.0, 10.0, 0.0)],
            [(0.0, 5.0, 10.0, 5.0)],
        )
        runs = _uncoupled_segments(pcb, "A", "B", 0.2, 0.2, None)
        assert len(runs) == 1
        assert runs[0].length_mm == pytest.approx(10.0, abs=1e-9)
        assert runs[0].source is not None


# ---------------------------------------------------------------------------
# Synthetic pair whose coupled run has the largest capacity (review B4)
# ---------------------------------------------------------------------------

_SYNTHETIC_PAIR = """(kicad_pcb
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
\t(net "USB_P")
\t(net "USB_N")
\t(footprint "Test:J1"
\t\t(layer "F.Cu")
\t\t(at 0 0)
\t\t(property "Reference" "J1")
\t\t(pad "1" smd rect (at 0 -4) (size 0.5 0.5) (layers "F.Cu") (net "USB_P"))
\t\t(pad "2" smd rect (at 0 4) (size 0.5 0.5) (layers "F.Cu") (net "USB_N"))
\t)
\t(footprint "Test:J2"
\t\t(layer "F.Cu")
\t\t(at 20 0)
\t\t(property "Reference" "J2")
\t\t(pad "1" smd rect (at 0 -4) (size 0.5 0.5) (layers "F.Cu") (net "USB_P"))
\t\t(pad "2" smd rect (at 0 4) (size 0.5 0.5) (layers "F.Cu") (net "USB_N"))
\t)
\t(segment (start 0 -4) (end 0 -0.2) (width 0.2) (layer "F.Cu") (net "USB_P"))
\t(segment (start 0 -0.2) (end 20 -0.2) (width 0.2) (layer "F.Cu") (net "USB_P"))
\t(segment (start 20 -0.2) (end 20 -4) (width 0.2) (layer "F.Cu") (net "USB_P"))
\t(segment (start 0 4) (end 0 0.2) (width 0.2) (layer "F.Cu") (net "USB_N"))
\t(segment (start 0 0.2) (end 19 0.2) (width 0.2) (layer "F.Cu") (net "USB_N"))
\t(segment (start 19 0.2) (end 19 1.2) (width 0.2) (layer "F.Cu") (net "USB_N"))
\t(segment (start 19 1.2) (end 20 0.2) (width 0.2) (layer "F.Cu") (net "USB_N"))
\t(segment (start 20 0.2) (end 20 4) (width 0.2) (layer "F.Cu") (net "USB_N"))
\t(gr_rect (start -5 -8) (end 25 8) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
)
"""


def make_synthetic_pair(tmp_path, *, name="synthetic_pair"):
    from kcaa.utils.pcb_sexp_utils import save_pcb

    pcb = tmp_path / f"{name}.kicad_pcb"
    pcb.write_text(_SYNTHETIC_PAIR, encoding="utf-8")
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
    set_net_class_in_pro(
        str(pro),
        "Default",
        {"diff_pair_width": 0.2, "diff_pair_gap": 0.2, "diff_pair_via_gap": 0.2},
    )
    return str(pcb)


class TestCoupledSpanSelection:
    def test_largest_capacity_coupled_run_is_not_used(self, tools, tmp_path):
        """The coupled run is the roomiest span; selection must skip it."""
        board = make_synthetic_pair(tmp_path)
        coupled_before = _coupled_records(board)
        assert coupled_before

        payload, _image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        assert payload["success"] is True
        assert payload["written"] is True
        (item,) = payload["items"]
        assert item["short_net"] == "USB_P"
        assert abs(item["skew_after_mm"]) <= 0.01 + 1e-9
        assert _coupled_records(board) == coupled_before

    def test_guard_rejects_a_coupled_replacement(self, tools, tmp_path, monkeypatch):
        """Even a bad eligibility list cannot meander a coupled span."""
        import kcaa.tools.pcb_routing_tools as routing_tools

        board = make_synthetic_pair(tmp_path, name="guard_pair")
        before = _hash(board)
        coupled = [
            record for record in _records(board) if record[1] == "USB_P" and len(record[2]) == 2
        ]
        # The 20 mm straight coupled run is the target of the bad filter.
        target = max(coupled, key=lambda record: LineString(record[2]).length)

        from kcaa.router.length import CopperSegment

        points = target[2]
        segment = CopperSegment(
            start=points[0],
            end=points[-1],
            layer="F.Cu",
            net="USB_P",
            length_mm=LineString(points).length,
            width=0.2,
        )
        monkeypatch.setattr(routing_tools, "_uncoupled_segments", lambda *a, **k: [segment])

        payload, _image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        assert payload["success"] is False
        assert "would replace coupled copper" in payload["items"][0]["error"]
        assert _hash(board) == before


class TestPostWriteValidation:
    def test_post_write_skew_violation_is_surfaced(self, tools, tmp_path, monkeypatch):
        """A wrong plan accounting cannot be reported as success."""
        from dataclasses import replace

        import kcaa.tools.pcb_routing_tools as routing_tools

        board = make_pair_board(tmp_path, name="post_write")
        before = _hash(board)
        real_plan = routing_tools.plan_tuning

        def fudged(pcb_path, item, current_mm, **kwargs):
            partial = replace(item, target_mm=current_mm + 0.6)
            plan = real_plan(pcb_path, partial, current_mm, **kwargs)
            if plan is not None:
                # Claim the full correction while writing only the partial one.
                plan.added_mm = item.target_mm - current_mm
                plan.achieved_mm = item.target_mm
            return plan

        monkeypatch.setattr(routing_tools, "plan_tuning", fudged)

        payload, _image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        assert payload["success"] is False
        assert payload["written"] is False
        assert payload["backup_path"] is None
        (item,) = payload["items"]
        assert item["status"] == "error"
        assert "post-write skew" in item["error"]
        assert "restored" in payload["error"]
        assert item["written_skew_mm"] > 0.01
        # skew_after_mm describes the board that remains (restored); the
        # discarded write's measurement is kept in written_skew_mm.
        assert item["written_skew_mm"] == pytest.approx(0.028318, abs=1e-4)
        assert item["skew_after_mm"] == pytest.approx(0.628318, abs=1e-3)
        restored = pair_skew_from_file(board, "USB_P", "USB_N")
        assert restored["skew_mm"] == pytest.approx(0.628318, abs=1e-3)
        # The failed call must leave the board byte-identical, no stray .bak.
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    def _fudge(self, monkeypatch):
        from dataclasses import replace

        import kcaa.tools.pcb_routing_tools as routing_tools

        real_plan = routing_tools.plan_tuning

        def fudged(pcb_path, item, current_mm, **kwargs):
            partial = replace(item, target_mm=current_mm + 0.6)
            plan = real_plan(pcb_path, partial, current_mm, **kwargs)
            if plan is not None:
                plan.added_mm = item.target_mm - current_mm
                plan.achieved_mm = item.target_mm
            return plan

        monkeypatch.setattr(routing_tools, "plan_tuning", fudged)

    def test_a_real_stub_on_the_uncoupled_fanout_is_cut(self, tools, tmp_path):
        """A same-net stub inside the uncoupled window is cut for real.

        The stub touches the short side's fanout at its midpoint (0.15 mm,
        one island) and the meander replaces that fanout, so the post-write
        measurement sees two islands.  Nothing is mocked.
        """
        from kcaa.router.length import copper_component_count

        board = make_synthetic_pair(tmp_path, name="skew_real_cut")
        _append_copper(board, -1.05, -2.1, -0.15, -2.1)
        before = _hash(board)
        assert copper_component_count(board, "USB_P") == 1

        payload, _image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        (item,) = payload["items"]
        assert payload["success"] is False
        assert payload["written"] is False
        assert "connectivity check failed" in payload["error"]
        assert "has 2 copper islands, was 1" in item["error"]
        assert item["added_mm"] == 0.0
        assert item["planned_added_mm"] > 0.0
        assert item["written_skew_mm"] == pytest.approx(0.0, abs=1e-9)
        assert _hash(board) == before
        assert copper_component_count(board, "USB_P") == 1
        assert not os.path.exists(board + ".bak")

    def test_a_cut_masked_by_a_merge_is_still_caught(self, tools, tmp_path):
        """P2-3: the count can stay flat while one island splits.

        The stub (left of the fanout) is cut, and the meander's apex touches
        and merges a separate same-net island on the right, so the island
        count is 2 before and 2 after.  The partition comparison must still
        fail: the error names an island that split, which the count branch
        cannot produce once the totals are equal.
        """
        from kcaa.router.length import copper_component_count

        board = make_synthetic_pair(tmp_path, name="skew_double_event")
        _append_copper(board, -1.05, -2.1, -0.15, -2.1)  # will be cut
        _append_copper(board, 1.0288, -2.1, 1.9288, -2.1)  # apex touches this
        before = _hash(board)
        assert copper_component_count(board, "USB_P") == 2

        payload, _image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        (item,) = payload["items"]
        assert payload["success"] is False
        assert payload["written"] is False
        assert "had one copper island that is now 2" in item["error"]
        assert "has 3 copper islands" not in item["error"]
        assert item["added_mm"] == 0.0
        assert _hash(board) == before
        assert not os.path.exists(board + ".bak")

    def test_rollback_preserves_a_preexisting_backup(self, tools, tmp_path, monkeypatch):
        board = make_pair_board(tmp_path, name="backup_keep")
        old_backup = b"the caller's backup, not a board\n"
        with open(board + ".bak", "wb") as fh:
            fh.write(old_backup)
        before = _hash(board)
        self._fudge(monkeypatch)

        payload, _image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        assert payload["success"] is False
        assert payload["written"] is False
        assert payload["total_added_mm"] == 0.0
        assert payload["backup_path"] == board + ".bak"
        with open(board + ".bak", "rb") as fh:
            assert fh.read() == old_backup
        assert _hash(board) == before
        # P2-A: the discarded plan is reported as a plan, not as copper.
        (item,) = payload["items"]
        assert item["status"] == "error"
        assert item["added_mm"] == 0.0
        assert item["planned_added_mm"] > 0.0
        assert item["written_skew_mm"] is not None

    def test_failed_restore_keeps_the_backup_and_reports_it(self, tools, tmp_path, monkeypatch):
        import kcaa.tools.pcb_routing_tools as routing_tools

        board = make_pair_board(tmp_path, name="backup_restore_fail")
        before = _hash(board)
        before_bytes = open(board, "rb").read()
        self._fudge(monkeypatch)
        real_write = routing_tools.atomic_write_with

        def failing_restore(path, writer, *, create_backup=True, **kwargs):
            if not create_backup and path == board:
                raise OSError("simulated restore failure")
            return real_write(path, writer, create_backup=create_backup, **kwargs)

        monkeypatch.setattr(routing_tools, "atomic_write_with", failing_restore)

        payload, _image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        assert payload["success"] is False
        assert payload["written"] is True
        assert payload["backup_path"] == board + ".bak"
        assert "could not be restored" in payload["error"]
        # P2-C: the validation reason travels with the restore failure.
        assert "USB_P" in payload["error"]
        assert "post-write skew" in payload["error"]
        # ``.bak`` was created by this call and holds the pre-call board.
        with open(board + ".bak", "rb") as fh:
            assert fh.read() == before_bytes
        assert _hash(board) != before
        # The board that remains is the write that could not be rolled back.
        (item,) = payload["items"]
        assert item["skew_after_mm"] == pytest.approx(item["written_skew_mm"])

    def test_a_failed_backup_restore_preserves_the_callers_bytes(
        self, tools, tmp_path, monkeypatch
    ):
        """P2-B: losing the caller's ``.bak`` is reported, never silent."""
        import kcaa.tools.pcb_routing_tools as routing_tools

        board = make_pair_board(tmp_path, name="backup_recovered")
        caller = b"the caller's backup, not a board\n"
        with open(board + ".bak", "wb") as fh:
            fh.write(caller)
        before = _hash(board)
        self._fudge(monkeypatch)
        real_write = routing_tools.atomic_write_with

        def failing_backup(path, writer, *, create_backup=True, **kwargs):
            if not create_backup and path == board + ".bak":
                raise OSError("simulated backup restore failure")
            return real_write(path, writer, create_backup=create_backup, **kwargs)

        monkeypatch.setattr(routing_tools, "atomic_write_with", failing_backup)

        payload, _image = _run(
            _call(
                tools,
                board,
                [{"pair": "USB_P", "max_skew_mm": 0.01}],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        assert payload["success"] is False
        assert payload["written"] is False
        assert _hash(board) == before
        assert "warning" in payload
        assert board + ".bak.recovered" in payload["warning"]
        with open(board + ".bak.recovered", "rb") as fh:
            assert fh.read() == caller


class TestDuplicatePairs:
    def test_alias_form_of_the_same_pair_is_also_a_duplicate(self, tools, tmp_path):
        board = make_pair_board(tmp_path, name="alias_duplicate")
        before = _hash(board)

        payload, _image = _run(
            _call(
                tools,
                board,
                [
                    {"pair": "USB_P", "max_skew_mm": 0.01},
                    {"pair": "USB_N/USB_P", "max_skew_mm": 0.01},
                ],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        assert "items" in payload, payload.get("error")
        assert len(payload["items"]) == 2
        assert payload["success"] is False
        assert payload["items"][1]["status"] == "error"
        assert "duplicate pair item" in payload["items"][1]["error"]
        assert payload["written"] is False
        assert _hash(board) == before

    def test_duplicate_pair_items_are_rejected_up_front(self, tools, tmp_path):
        board = make_pair_board(tmp_path, name="duplicate_pairs")
        before = _hash(board)

        payload, _image = _run(
            _call(
                tools,
                board,
                [
                    {"pair": "USB_P", "max_skew_mm": 0.01},
                    {"pair": "USB_P", "max_skew_mm": 0.01},
                ],
                options={"max_uncoupled_mm": 50.0},
            )
        )

        assert "items" in payload, payload.get("error")
        assert len(payload["items"]) == 2
        assert payload["success"] is False
        assert payload["items"][0]["status"] == "tuned"
        assert payload["items"][1]["status"] == "error"
        assert "duplicate pair item" in payload["items"][1]["error"]
        assert payload["written"] is False
        assert _hash(board) == before
