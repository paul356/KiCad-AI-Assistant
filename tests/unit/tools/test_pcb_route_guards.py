"""Unit tests for the routing connectivity and same-net contact guards (#482).

Synthetic boards are written through the product's own ``save_pcb``.  Where
the exact route geometry matters, ``auto_route_pair`` / ``route_diff_pair``
are replaced with deterministic stubs returning real ``RouteResult`` /
``PairRouteResult`` objects.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os

import pytest

from kcaa.router.length import pads_connected
from kcaa.router.pair import PairRouteResult
from kcaa.router.path_postprocess import OutputSegment, OutputVia
from kcaa.router.router import RouteResult
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb


class _MockMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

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


_PRO = {
    "board": {
        "design_settings": {
            "rules": {
                "min_clearance": 0.2,
                "min_track_width": 0.2,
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
                "track_width": 0.25,
                "via_diameter": 0.6,
                "via_drill": 0.3,
            }
        ],
        "netclass_patterns": [],
    },
}


def _fp(
    ref: str,
    x: float,
    y: float,
    pads: list[tuple[str, float, float, str, float]],
    *,
    pad_layer: str = "F.Cu",
) -> str:
    """One footprint with SMD pads at local (dx, dy)."""
    lines = [
        '\t(footprint "Test:FP"',
        '\t\t(layer "F.Cu")',
        f"\t\t(at {x} {y} 0)",
        f'\t\t(property "Reference" "{ref}")',
    ]
    pad_layers = f'"{pad_layer}"' + (' "F.Mask"' if pad_layer == "F.Cu" else "")
    for number, dx, dy, net, size in pads:
        lines.append(
            f'\t\t(pad "{number}" smd rect (at {dx} {dy}) '
            f'(size {size} {size}) (layers {pad_layers}) (net "{net}"))'
        )
    lines.append("\t)")
    return "\n".join(lines) + "\n"


def _segment(x1, y1, x2, y2, net="VCC", layer="F.Cu", width=0.2) -> str:
    return (
        f"\t(segment (start {x1} {y1}) (end {x2} {y2}) "
        f'(width {width}) (layer "{layer}") (net "{net}"))\n'
    )


def _arc(start, mid, end, net="VCC", layer="F.Cu", width=0.2) -> str:
    return (
        f"\t(arc (start {start[0]} {start[1]}) (mid {mid[0]} {mid[1]}) "
        f"(end {end[0]} {end[1]}) (width {width}) "
        f'(layer "{layer}") (net "{net}"))\n'
    )


def _via(x, y, net="VCC", diameter=0.8, drill=0.4) -> str:
    return (
        f"\t(via (at {x} {y}) (size {diameter}) (drill {drill}) "
        f'(layers "F.Cu" "B.Cu") (net "{net}"))\n'
    )


def _pour(net="VCC", layer="F.Cu", box=(-1, -1, 11, 11)) -> str:
    x0, y0, x1, y1 = box
    return (
        f'\t(zone (net "{net}") (layer "{layer}")\n'
        f'\t\t(filled_polygon (layer "{layer}") (pts '
        f"(xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1})))\n"
        "\t)\n"
    )


def _board(
    tmp_path,
    *,
    name,
    footprints,
    extras="",
    nets=("VCC",),
    outline=None,
    copper_layers=("F.Cu", "B.Cu"),
    stackup="",
):
    """Write a minimal synthetic board (and matching .kicad_pro)."""
    net_lines = "".join(f'\t(net "{net}")\n' for net in nets)
    edge = ""
    if outline is not None:
        x0, y0, x1, y1 = outline
        edge = (
            f"\t(gr_rect (start {x0} {y0}) (end {x1} {y1}) "
            '(stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))\n'
        )
    if tuple(copper_layers) == ("F.Cu", "B.Cu"):
        layer_lines = '\t\t(0 "F.Cu" signal)\n\t\t(31 "B.Cu" signal)\n'
    else:
        layer_ids = {"F.Cu": 0, "In1.Cu": 4, "In2.Cu": 6, "B.Cu": 2}
        layer_lines = "".join(
            f'\t\t({layer_ids[layer]} "{layer}" signal)\n' for layer in copper_layers
        )
    setup = f"\t(setup\n\t\t(stackup\n{stackup}\t\t)\n\t)\n" if stackup else ""
    text = (
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n'
        "\t(general (thickness 1.6))\n"
        "\t(layers\n" + layer_lines + '\t\t(44 "Edge.Cuts" user)\n'
        "\t)\n" + setup + net_lines + "".join(footprints) + extras + edge + ")\n"
    )
    path = tmp_path / f"{name}.kicad_pcb"
    path.write_text(text, encoding="utf-8")
    save_pcb(str(path), load_pcb(str(path)))
    bak = str(path) + ".bak"
    if os.path.exists(bak):
        os.remove(bak)
    pro = str(path).removesuffix(".kicad_pcb") + ".kicad_pro"
    with open(pro, "w", encoding="utf-8") as fh:
        json.dump(_PRO, fh)
    return str(path)


_COPPER_4L = ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")
_STACKUP_4L = (
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "prepreg") (thickness 0.4) (epsilon_r 4.3))\n'
    '\t\t\t(layer "In1.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 2" (type "core") (thickness 0.4) (epsilon_r 4.5))\n'
    '\t\t\t(layer "In2.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 3" (type "prepreg") (thickness 0.6) (epsilon_r 4.3))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
)


def _two_pad_board(tmp_path, *, name, extras="", pos_a=(0, 0), pos_b=(10, 0)):
    return _board(
        tmp_path,
        name=name,
        footprints=[
            _fp("A1", pos_a[0], pos_a[1], [("1", 0, 0, "VCC", 0.5)]),
            _fp("B1", pos_b[0], pos_b[1], [("1", 0, 0, "VCC", 0.5)]),
        ],
        extras=extras,
    )


def _four_layer_board(tmp_path, *, name, extras="", footprints=None):
    if footprints is None:
        footprints = [
            _fp("A1", 0, 0, [("1", 0, 0, "VCC", 0.5)]),
            _fp("B1", 10, 0, [("1", 0, 0, "VCC", 0.5)]),
        ]
    return _board(
        tmp_path,
        name=name,
        footprints=footprints,
        extras=extras,
        copper_layers=_COPPER_4L,
        stackup=_STACKUP_4L,
    )


def _pair_board(tmp_path, *, name, extras=""):
    return _board(
        tmp_path,
        name=name,
        footprints=[
            _fp(
                "J1",
                0,
                0,
                [("1", 0, 0, "USB_P", 0.5), ("2", 0, 1, "USB_N", 0.5)],
            ),
            _fp(
                "J2",
                10,
                0,
                [("1", 0, 0, "USB_P", 0.5), ("2", 0, 1, "USB_N", 0.5)],
            ),
        ],
        nets=("USB_P", "USB_N"),
        extras=extras,
    )


def _run(raw):
    result = asyncio.run(raw)
    if isinstance(result, tuple):
        result = result[0]
    if isinstance(result, str):
        return json.loads(result)
    return result


def _sha(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _pad_call(tools, board: str, **kwargs):
    params = {
        "pcb_path": board,
        "ref_a": "A1",
        "pad_a": "1",
        "ref_b": "B1",
        "pad_b": "1",
        "net": "VCC",
        "ctx": None,
        "width": 0.2,
        "algorithm": "astar",
    }
    params.update(kwargs)
    return _run(tools["pcb_route_pad_to_pad"](**params))


def _pair_call(tools, board: str, **kwargs):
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
    return _run(tools["pcb_route_diff_pair"](**params))


def _single_route(segments=(), arcs=(), vias=()) -> RouteResult:
    return RouteResult(
        segments=list(segments),
        arcs=list(arcs),
        vias=list(vias),
        algorithm="astar",
        layers_used=["F.Cu"],
    )


def _install_single_route(monkeypatch, result: RouteResult) -> None:
    monkeypatch.setattr(
        "kcaa.tools.pcb_routing_tools.auto_route_pair",
        lambda req, *, cancel=None: result,
    )


def _pair_route(segments=(), arcs=(), vias=()) -> PairRouteResult:
    return PairRouteResult(
        segments=list(segments),
        arcs=list(arcs),
        vias=list(vias),
        width=0.2,
        gap=0.2,
        via_gap=0.2,
        width_source="explicit",
        gap_source="explicit",
        via_gap_source="explicit",
        layers_used=["F.Cu"],
    )


def _install_pair_route(monkeypatch, result: PairRouteResult) -> None:
    monkeypatch.setattr(
        "kcaa.tools.pcb_routing_tools.route_diff_pair",
        lambda req, *, cancel=None: result,
    )


def _seg(x1, y1, x2, y2, net="VCC", layer="F.Cu") -> OutputSegment:
    return OutputSegment(x1=x1, y1=y1, x2=x2, y2=y2, width=0.2, layer=layer, net=net)


def _via_result(x, y, net="VCC") -> OutputVia:
    return OutputVia(
        x=x,
        y=y,
        diameter=0.8,
        drill=0.4,
        layers=("F.Cu", "B.Cu"),
        net=net,
    )


# ---------------------------------------------------------------------------
# pads_connected
# ---------------------------------------------------------------------------


class TestPadsConnected:
    def test_direct_track(self, tmp_path):
        board = _two_pad_board(
            tmp_path,
            name="direct",
            extras=_segment(0, 0, 10, 0),
        )
        assert pads_connected(board, "VCC", ("A1", "1"), ("B1", "1")) is True

    def test_multi_hop_through_third_pad(self, tmp_path):
        board = _board(
            tmp_path,
            name="multihop",
            footprints=[
                _fp("A1", 0, 0, [("1", 0, 0, "VCC", 0.5)]),
                _fp("M1", 5, 0, [("1", 0, 0, "VCC", 0.5)]),
                _fp("B1", 10, 0, [("1", 0, 0, "VCC", 0.5)]),
            ],
            extras=_segment(0, 0, 5, 0) + _segment(5, 0, 10, 0),
        )
        assert pads_connected(board, "VCC", ("A1", "1"), ("B1", "1")) is True

    def test_filled_pour_only(self, tmp_path):
        board = _two_pad_board(tmp_path, name="pour", extras=_pour())
        assert pads_connected(board, "VCC", ("A1", "1"), ("B1", "1")) is True

    def test_unconnected_and_missing_pad(self, tmp_path):
        board = _two_pad_board(tmp_path, name="open")
        assert pads_connected(board, "VCC", ("A1", "1"), ("B1", "1")) is False
        assert pads_connected(board, "VCC", ("A1", "1"), ("NO", "1")) is False


# ---------------------------------------------------------------------------
# D1: pre-route connectivity guard
# ---------------------------------------------------------------------------


class TestPreRouteConnectivity:
    def test_direct_track_rejected_then_allow_redundant_writes(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(
            tmp_path,
            name="connected_direct",
            extras=(_segment(0, 0, 0, 5) + _segment(0, 5, 10, 5) + _segment(10, 5, 10, 0)),
        )
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "already_connected"
        assert result["error"]
        assert "allow_redundant=True" in result["error"]
        assert "VCC" in result["error"]
        assert result["net"] == "VCC"
        assert result["pads"] == [
            {"ref": "A1", "pad": "1"},
            {"ref": "B1", "pad": "1"},
        ]
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

        _install_single_route(monkeypatch, _single_route([_seg(0, 0, 10, 0)]))
        forced = _pad_call(tools, board, dry_run=False, allow_redundant=True)

        assert "error" not in forced
        assert forced["backup_path"] is not None
        assert _sha(board) != before
        from kcaa.tools.pcb_routing_tools import _segment_fields

        payload = load_pcb(board)
        segments = [
            fields
            for node in payload
            if (fields := _segment_fields(node)) is not None and fields["net"] == "VCC"
        ]
        assert len(segments) >= 4

    def test_multi_hop_rejected(self, tools, tmp_path):
        board = _board(
            tmp_path,
            name="connected_multihop",
            footprints=[
                _fp("A1", 0, 0, [("1", 0, 0, "VCC", 0.5)]),
                _fp("M1", 5, 0, [("1", 0, 0, "VCC", 0.5)]),
                _fp("B1", 10, 0, [("1", 0, 0, "VCC", 0.5)]),
            ],
            extras=_segment(0, 0, 5, 0) + _segment(5, 0, 10, 0),
        )
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "already_connected"
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

    def test_pour_connectivity_rejected(self, tools, tmp_path):
        board = _two_pad_board(tmp_path, name="connected_pour", extras=_pour())
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "already_connected"
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

    def test_unconnected_pads_route_and_write(self, tools, tmp_path):
        board = _board(
            tmp_path,
            name="routable",
            footprints=[
                _fp("A1", 30, 30, [("1", 0, 0, "VCC", 0.5)]),
                _fp("B1", 40, 30, [("1", 0, 0, "VCC", 0.5)]),
            ],
            outline=(20, 20, 70, 60),
        )
        before = _sha(board)

        result = _run(
            tools["pcb_route_pad_to_pad"](
                pcb_path=board,
                ref_a="A1",
                pad_a="1",
                ref_b="B1",
                pad_b="1",
                net="VCC",
                ctx=None,
                width=0.2,
                algorithm="astar",
                dry_run=False,
            )
        )

        assert "error" not in result
        assert result["backup_path"] is not None
        assert _sha(board) != before
        assert pads_connected(board, "VCC", ("A1", "1"), ("B1", "1")) is True


# ---------------------------------------------------------------------------
# D2: same-net contact guard
# ---------------------------------------------------------------------------


class TestSameNetContact:
    def test_mid_track_contact_rejected_then_forced(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(
            tmp_path,
            name="contact_track",
            extras=_segment(4, 0, 6, 0),
        )
        _install_single_route(monkeypatch, _single_route([_seg(0, 0, 10, 0)]))
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "same_net_contact"
        assert "track" in result["error"]
        assert "VCC" in result["error"]
        assert "allow_same_net_contact=True" in result["error"]
        collisions = result["collisions"]
        assert collisions
        track_hit = next(c for c in collisions if c["kind"] == "track")
        assert track_hit["net"] == "VCC"
        assert track_hit["layer"] == "F.Cu"
        assert track_hit["x"] == pytest.approx(5.0, abs=0.05)
        assert track_hit["y"] == pytest.approx(0.0, abs=0.05)
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

        forced = _pad_call(tools, board, dry_run=False, allow_same_net_contact=True)

        assert "error" not in forced
        assert forced["backup_path"] is not None
        assert _sha(board) != before

    def test_via_contact_reported(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(
            tmp_path,
            name="contact_via",
            extras=_via(5, 0),
        )
        _install_single_route(monkeypatch, _single_route([_seg(0, 0, 10, 0)]))
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "same_net_contact"
        via_hits = [c for c in result["collisions"] if c["kind"] == "via"]
        assert via_hits
        assert via_hits[0]["net"] == "VCC"
        assert via_hits[0]["layer"] == "F.Cu"
        assert via_hits[0]["x"] == pytest.approx(5.0, abs=0.05)
        assert via_hits[0]["y"] == pytest.approx(0.0, abs=0.05)
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

    def test_inner_layer_segment_touching_through_via_rejected(self, tools, tmp_path, monkeypatch):
        board = _four_layer_board(
            tmp_path,
            name="contact_via_inner_segment",
            extras=_via(5, 0),
        )
        _install_single_route(
            monkeypatch,
            _single_route(
                [
                    _seg(0, 0, 0, 4),
                    _seg(0, 4, 10, 4),
                    _seg(10, 4, 10, 0),
                    _seg(4, 0, 6, 0, layer="In1.Cu"),
                ]
            ),
        )
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "same_net_contact"
        inner_hits = [
            collision
            for collision in result["collisions"]
            if collision["kind"] == "via" and collision["layer"] == "In1.Cu"
        ]
        assert inner_hits
        assert inner_hits[0]["net"] == "VCC"
        assert inner_hits[0]["x"] == pytest.approx(5.0, abs=0.05)
        assert inner_hits[0]["y"] == pytest.approx(0.0, abs=0.05)
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

        forced = _pad_call(tools, board, dry_run=False, allow_same_net_contact=True)
        assert "error" not in forced
        assert forced["backup_path"] is not None
        assert _sha(board) != before

    def test_new_through_via_touching_inner_layer_track_rejected(
        self, tools, tmp_path, monkeypatch
    ):
        board = _four_layer_board(
            tmp_path,
            name="contact_new_via_inner_track",
            extras=_segment(4, 0, 6, 0, layer="In1.Cu"),
        )
        _install_single_route(
            monkeypatch,
            _single_route(
                [
                    _seg(0, 0, 0, 4),
                    _seg(0, 4, 10, 4),
                    _seg(10, 4, 10, 0),
                ],
                vias=[_via_result(5, 0)],
            ),
        )
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "same_net_contact"
        inner_hits = [
            collision
            for collision in result["collisions"]
            if collision["kind"] == "track" and collision["layer"] == "In1.Cu"
        ]
        assert inner_hits
        assert inner_hits[0]["net"] == "VCC"
        assert inner_hits[0]["x"] == pytest.approx(5.0, abs=0.05)
        assert inner_hits[0]["y"] == pytest.approx(0.0, abs=0.05)
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

        forced = _pad_call(tools, board, dry_run=False, allow_same_net_contact=True)
        assert "error" not in forced
        assert _sha(board) != before

    def test_new_through_via_touching_inner_layer_pad_rejected(self, tools, tmp_path, monkeypatch):
        board = _four_layer_board(
            tmp_path,
            name="contact_new_via_inner_pad",
            footprints=[
                _fp("A1", 0, 0, [("1", 0, 0, "VCC", 0.5)]),
                _fp("C1", 5, 0, [("1", 0, 0, "VCC", 0.8)], pad_layer="In1.Cu"),
                _fp("B1", 10, 0, [("1", 0, 0, "VCC", 0.5)]),
            ],
        )
        _install_single_route(
            monkeypatch,
            _single_route(
                [
                    _seg(0, 0, 0, 4),
                    _seg(0, 4, 10, 4),
                    _seg(10, 4, 10, 0),
                ],
                vias=[_via_result(5, 0)],
            ),
        )
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "same_net_contact"
        inner_hits = [
            collision
            for collision in result["collisions"]
            if collision["kind"] == "pad" and collision["layer"] == "In1.Cu"
        ]
        assert inner_hits
        assert inner_hits[0]["ref"] == "C1"
        assert inner_hits[0]["pad"] == "1"
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

        forced = _pad_call(tools, board, dry_run=False, allow_same_net_contact=True)
        assert "error" not in forced
        assert _sha(board) != before

    def test_non_endpoint_pad_contact_reported(self, tools, tmp_path, monkeypatch):
        board = _board(
            tmp_path,
            name="contact_pad",
            footprints=[
                _fp("A1", 0, 0, [("1", 0, 0, "VCC", 0.5)]),
                _fp("C1", 5, 0, [("1", 0, 0, "VCC", 0.8)]),
                _fp("B1", 10, 0, [("1", 0, 0, "VCC", 0.5)]),
            ],
        )
        _install_single_route(monkeypatch, _single_route([_seg(0, 0, 10, 0)]))
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "same_net_contact"
        pad_hits = [c for c in result["collisions"] if c["kind"] == "pad"]
        assert pad_hits
        assert pad_hits[0]["ref"] == "C1"
        assert pad_hits[0]["pad"] == "1"
        assert pad_hits[0]["net"] == "VCC"
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

    def test_arc_contact_uses_the_curve_not_its_chord(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(
            tmp_path,
            name="contact_arc",
            extras=_arc((-2, 0), (0, 2), (2, 0)),
            pos_a=(-3, 1.8),
            pos_b=(3, 1.8),
        )
        _install_single_route(monkeypatch, _single_route([_seg(-3, 1.8, 3, 1.8)]))
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "same_net_contact"
        arc_hits = [c for c in result["collisions"] if c["kind"] == "arc"]
        assert arc_hits, "curved arc copper must be tested, not its chord"
        assert arc_hits[0]["layer"] == "F.Cu"
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

    def test_track_outside_endpoint_pad_still_collides(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(
            tmp_path,
            name="track_off_pad",
            extras=_segment(0, 0, 4, 0),
        )
        _install_single_route(monkeypatch, _single_route([_seg(0, 0, 10, 0)]))

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "same_net_contact"
        assert any(c["kind"] == "track" for c in result["collisions"])

    def test_pad_only_touch_is_exempt(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(
            tmp_path,
            name="endpoint_touch",
            extras=_segment(10, 0, 10, 5),
        )
        _install_single_route(monkeypatch, _single_route([_seg(0, 0, 10, 0)]))
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert "error" not in result
        assert _sha(board) != before


class TestViaSpanExpansion:
    def test_via_contact_shapes_expand_to_contiguous_inner_copper(self):
        from kcaa.router.length import _via_contact_shapes

        copper = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]

        def layers_names(via_layers, stack=copper):
            return [layer for layer, _shape in _via_contact_shapes(0, 0, 0.8, via_layers, stack)]

        assert layers_names(("F.Cu", "B.Cu")) == copper
        assert layers_names(("B.Cu", "F.Cu")) == copper
        assert layers_names(("F.Cu", "In1.Cu")) == ["F.Cu", "In1.Cu"]
        assert layers_names(("In1.Cu", "In2.Cu")) == ["In1.Cu", "In2.Cu"]
        assert layers_names(("*.Cu",)) == copper
        assert layers_names(("F.Cu", "*.Cu", "B.Cu")) == copper
        assert layers_names(("F.Cu", "B.Cu"), ["F.Cu", "B.Cu"]) == ["F.Cu", "B.Cu"]


# ---------------------------------------------------------------------------
# D3: post-write validation
# ---------------------------------------------------------------------------


class TestPostWriteValidation:
    def test_disconnected_island_restores_bytes_and_removes_new_bak(
        self, tools, tmp_path, monkeypatch
    ):
        board = _two_pad_board(tmp_path, name="postcheck_island")
        _install_single_route(
            monkeypatch,
            _single_route(
                [
                    _seg(0, 0, 10, 0),
                    _seg(0, 20, 2, 20),
                    _seg(5, 20, 7, 20),
                ]
            ),
        )
        before = _sha(board)
        assert not os.path.exists(board + ".bak")

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "post_write_connectivity"
        assert result["written"] is False
        assert result["restored"] is True
        assert result["backup_path"] is None
        assert result["warning"] is None
        assert result["error"].startswith("post-write validation failed")
        assert "copper islands" in result["error"]
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

    def test_preexisting_bak_is_restored_on_failure(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(tmp_path, name="postcheck_bak")
        bak = board + ".bak"
        old_backup = b"pre-existing backup bytes\n"
        with open(bak, "wb") as fh:
            fh.write(old_backup)
        _install_single_route(
            monkeypatch,
            _single_route([_seg(0, 0, 10, 0), _seg(0, 20, 2, 20), _seg(5, 20, 7, 20)]),
        )
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "post_write_connectivity"
        assert result["written"] is False
        assert result["restored"] is True
        assert result["backup_path"] == bak
        assert _sha(board) == before
        with open(bak, "rb") as fh:
            assert fh.read() == old_backup

    def test_endpoint_not_connected_rolls_back(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(tmp_path, name="postcheck_open_endpoint")
        _install_single_route(monkeypatch, _single_route([_seg(0, 0, 5, 0)]))
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=False)

        assert result["reason"] == "post_write_connectivity"
        assert result["written"] is False
        assert result["restored"] is True
        assert "not connected" in result["error"]
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")


# ---------------------------------------------------------------------------
# dry_run behaviour
# ---------------------------------------------------------------------------


class TestDryRunGuards:
    def test_dry_run_already_connected_rejects_and_forced_writes_nothing(
        self, tools, tmp_path, monkeypatch
    ):
        board = _two_pad_board(
            tmp_path,
            name="dry_connected",
            extras=(_segment(0, 0, 0, 5) + _segment(0, 5, 10, 5) + _segment(10, 5, 10, 0)),
        )
        before = _sha(board)

        rejected = _pad_call(tools, board, dry_run=True)
        assert rejected["reason"] == "already_connected"
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

        _install_single_route(monkeypatch, _single_route([_seg(0, 0, 10, 0)]))
        forced = _pad_call(tools, board, dry_run=True, allow_redundant=True)
        assert "error" not in forced
        assert forced["dry_run"] is True
        assert forced["backup_path"] is None
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

    def test_dry_run_contact_rejects_and_forced_writes_nothing(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(
            tmp_path,
            name="dry_contact",
            extras=_segment(4, 0, 6, 0),
        )
        _install_single_route(monkeypatch, _single_route([_seg(0, 0, 10, 0)]))
        before = _sha(board)

        rejected = _pad_call(tools, board, dry_run=True)
        assert rejected["reason"] == "same_net_contact"
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

        forced = _pad_call(tools, board, dry_run=True, allow_same_net_contact=True)
        assert "error" not in forced
        assert forced["dry_run"] is True
        assert forced["backup_path"] is None
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

    def test_dry_run_normal_route_writes_nothing(self, tools, tmp_path, monkeypatch):
        board = _two_pad_board(tmp_path, name="dry_normal")
        _install_single_route(monkeypatch, _single_route([_seg(0, 0, 10, 0)]))
        before = _sha(board)

        result = _pad_call(tools, board, dry_run=True)

        assert "error" not in result
        assert result["dry_run"] is True
        assert result["backup_path"] is None
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")


# ---------------------------------------------------------------------------
# Differential-pair tool guards
# ---------------------------------------------------------------------------


class TestDiffPairGuards:
    def test_already_connected_rejected_then_allow_redundant_writes(
        self, tools, tmp_path, monkeypatch
    ):
        # Only the P net is already connected; that is enough to reject.
        board = _pair_board(
            tmp_path,
            name="pair_connected",
            extras=_segment(0, 0, 10, 0, net="USB_P"),
        )
        before = _sha(board)

        def _must_not_route(req, *, cancel=None):
            raise AssertionError("pair routing ran despite already-connected endpoints")

        monkeypatch.setattr("kcaa.tools.pcb_routing_tools.route_diff_pair", _must_not_route)

        rejected = _pair_call(tools, board, dry_run=False)

        assert rejected["reason"] == "already_connected"
        assert rejected["pair"] == {"p": "USB_P", "n": "USB_N"}
        assert rejected["connected_nets"] == ["USB_P"]
        assert "allow_redundant=True" in rejected["error"]
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

        _install_pair_route(
            monkeypatch,
            _pair_route([_seg(0, 1, 10, 1, net="USB_N")]),
        )
        forced = _pair_call(tools, board, dry_run=False, allow_redundant=True)

        assert "error" not in forced
        assert forced["backup_path"] is not None
        assert _sha(board) != before

    def test_unconnected_pair_routes_successfully(self, tools, tmp_path, monkeypatch):
        board = _pair_board(tmp_path, name="pair_open")
        _install_pair_route(
            monkeypatch,
            _pair_route(
                [
                    _seg(0, 0, 10, 0, net="USB_P"),
                    _seg(0, 1, 10, 1, net="USB_N"),
                ]
            ),
        )
        before = _sha(board)

        result = _pair_call(tools, board, dry_run=False)

        assert "error" not in result
        assert result["backup_path"] is not None
        assert _sha(board) != before
        assert pads_connected(board, "USB_P", ("J1", "1"), ("J2", "1")) is True
        assert pads_connected(board, "USB_N", ("J1", "2"), ("J2", "2")) is True

    def test_same_net_contact_on_both_nets_rejected_then_forced(self, tools, tmp_path, monkeypatch):
        board = _pair_board(
            tmp_path,
            name="pair_contact",
            extras=(_segment(4, 0, 6, 0, net="USB_P") + _segment(4, 1, 6, 1, net="USB_N")),
        )
        _install_pair_route(
            monkeypatch,
            _pair_route(
                [
                    _seg(0, 0, 10, 0, net="USB_P"),
                    _seg(0, 1, 10, 1, net="USB_N"),
                ]
            ),
        )
        before = _sha(board)

        result = _pair_call(tools, board, dry_run=False)

        assert result["reason"] == "same_net_contact"
        assert result["pair"] == {"p": "USB_P", "n": "USB_N"}
        assert "allow_same_net_contact=True" in result["error"]
        collisions = result["collisions"]
        assert {c["net"] for c in collisions} == {"USB_P", "USB_N"}
        assert all(c["kind"] == "track" for c in collisions)
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

        forced = _pair_call(tools, board, dry_run=False, allow_same_net_contact=True)
        assert "error" not in forced
        assert _sha(board) != before

    def test_post_write_validation_failure_restores_pair(self, tools, tmp_path, monkeypatch):
        board = _pair_board(tmp_path, name="pair_postcheck")
        # Only P gets copper; N endpoints remain unconnected -> rollback.
        _install_pair_route(
            monkeypatch,
            _pair_route([_seg(0, 0, 10, 0, net="USB_P")]),
        )
        before = _sha(board)

        result = _pair_call(tools, board, dry_run=False)

        assert result["reason"] == "post_write_connectivity"
        assert result["pair"] == {"p": "USB_P", "n": "USB_N"}
        assert result["written"] is False
        assert result["restored"] is True
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

    def test_dry_run_pair_rejections_write_nothing(self, tools, tmp_path, monkeypatch):
        connected = _pair_board(
            tmp_path,
            name="pair_dry_connected",
            extras=_segment(0, 0, 10, 0, net="USB_P"),
        )
        before = _sha(connected)
        rejected = _pair_call(tools, connected, dry_run=True)
        assert rejected["reason"] == "already_connected"
        assert _sha(connected) == before
        assert not os.path.exists(connected + ".bak")

        contact = _pair_board(
            tmp_path,
            name="pair_dry_contact",
            extras=_segment(4, 0, 6, 0, net="USB_P"),
        )
        _install_pair_route(
            monkeypatch,
            _pair_route([_seg(0, 0, 10, 0, net="USB_P"), _seg(0, 1, 10, 1, net="USB_N")]),
        )
        before = _sha(contact)
        rejected_contact = _pair_call(tools, contact, dry_run=True)
        assert rejected_contact["reason"] == "same_net_contact"
        assert _sha(contact) == before
        assert not os.path.exists(contact + ".bak")


class TestArgumentValidation:
    @pytest.mark.parametrize(
        "flag,value",
        [
            ("allow_redundant", 1),
            ("allow_redundant", "yes"),
            ("allow_same_net_contact", 0),
            ("allow_same_net_contact", None),
        ],
    )
    def test_pad_tool_rejects_non_bool_before_routing(
        self, tools, tmp_path, monkeypatch, flag, value
    ):
        board = _two_pad_board(tmp_path, name=f"bad_{flag}_{value}")
        before = _sha(board)

        def _must_not_route(req, *, cancel=None):
            raise AssertionError("routing ran before flag validation")

        monkeypatch.setattr("kcaa.tools.pcb_routing_tools.auto_route_pair", _must_not_route)

        result = _pad_call(tools, board, dry_run=False, **{flag: value})

        assert result["reason"] == "invalid_argument"
        assert result["error"]
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")

    @pytest.mark.parametrize(
        "flag,value",
        [
            ("allow_redundant", 1),
            ("allow_same_net_contact", "true"),
        ],
    )
    def test_pair_tool_rejects_non_bool_before_routing(
        self, tools, tmp_path, monkeypatch, flag, value
    ):
        board = _pair_board(tmp_path, name=f"pair_bad_{flag}_{value}")
        before = _sha(board)

        def _must_not_route(req, *, cancel=None):
            raise AssertionError("pair routing ran before flag validation")

        monkeypatch.setattr("kcaa.tools.pcb_routing_tools.route_diff_pair", _must_not_route)

        result = _pair_call(tools, board, dry_run=False, **{flag: value})

        assert result["reason"] == "invalid_argument"
        assert result["error"]
        assert _sha(board) == before
        assert not os.path.exists(board + ".bak")
