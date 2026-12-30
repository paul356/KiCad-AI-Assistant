"""Connectivity guards for ``pcb_route_pad_to_pad`` and ``pcb_route_diff_pair``.

Covers the pre-routing ``already_connected`` rejection, the same-net contact
(loop) rejection with deterministic collision reporting, the opt-in
overrides, strict bool validation, and the post-write connectivity /
attachment rollback contract (#482).
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from kcaa.router.length import pads_connected
from kcaa.router.pair import PairRouteResult
from kcaa.router.path_postprocess import OutputSegment, OutputVia
from kcaa.router.router import RouteResult
from kcaa.utils.net_settings import set_net_class_in_pro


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


def _pad(
    number: str,
    lx: float,
    ly: float,
    net: str,
    *,
    layers: str = '"F.Cu"',
    size: tuple[float, float] = (0.5, 0.5),
) -> str:
    return (
        f'\t\t(pad "{number}" smd rect (at {lx} {ly}) '
        f'(size {size[0]} {size[1]}) (layers {layers}) (net "{net}"))'
    )


def _footprint(ref: str, fx: float, fy: float, pads: list[str]) -> str:
    return (
        '\t(footprint "Test:FP" (layer "F.Cu") '
        f'(at {fx} {fy})\n\t\t(property "Reference" "{ref}")\n' + "\n".join(pads) + "\n\t)"
    )


def _segment(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    net: str,
    *,
    width: float = 0.2,
    layer: str = "F.Cu",
) -> str:
    return (
        f"\t(segment (start {x1} {y1}) (end {x2} {y2}) "
        f'(width {width}) (layer "{layer}") (net "{net}"))'
    )


def _via(
    x: float,
    y: float,
    net: str,
    *,
    size: float = 0.8,
    drill: float = 0.4,
    layers: tuple[str, ...] = ("F.Cu", "B.Cu"),
) -> str:
    layer_text = " ".join(f'"{layer}"' for layer in layers)
    return f'\t(via (at {x} {y}) (size {size}) (drill {drill}) (layers {layer_text}) (net "{net}"))'


def _zone(net: str, points: list[tuple[float, float]], layer: str = "F.Cu") -> str:
    pts = " ".join(f"(xy {x} {y})" for x, y in points)
    return (
        f'\t(zone (net "{net}") (layer "{layer}") (filled_polygon (layer "{layer}") (pts {pts})))'
    )


def _board(
    tmp_path,
    *,
    nets: list[str],
    body: list[str],
    name: str = "board",
    edge: tuple[float, float, float, float] = (20.0, 20.0, 70.0, 60.0),
    copper_layers: list[str] | None = None,
) -> str:
    net_lines = "\n".join(f'\t(net "{net}")' for net in dict.fromkeys(nets))
    x0, y0, x1, y1 = edge
    layer_ids = {"F.Cu": 0, "In1.Cu": 1, "In2.Cu": 2, "B.Cu": 31}
    stack = copper_layers or ["F.Cu", "B.Cu"]
    layer_lines = "\n".join(
        f'\t\t({layer_ids.get(layer, index)} "{layer}" signal)' for index, layer in enumerate(stack)
    )
    text = (
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n'
        "\t(general (thickness 1.6))\n"
        "\t(layers\n"
        f"{layer_lines}\n"
        '\t\t(44 "Edge.Cuts" user)\n'
        "\t)\n"
        f"{net_lines}\n" + "\n".join(body) + "\n"
        f"\t(gr_rect (start {x0} {y0}) (end {x1} {y1}) "
        "(stroke (width 0.1) (type solid)) (fill none) "
        '(layer "Edge.Cuts"))\n'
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
        {"diff_pair_width": 0.2, "diff_pair_gap": 0.2, "diff_pair_via_gap": 0.2},
    )
    return str(pcb)


def _two_pad_body(
    net: str = "N",
    *,
    a: tuple[float, float] = (30.0, 30.0),
    b: tuple[float, float] = (60.0, 30.0),
) -> list[str]:
    return [
        _footprint("A", a[0], a[1], [_pad("1", 0.0, 0.0, net)]),
        _footprint("B", b[0], b[1], [_pad("1", 0.0, 0.0, net)]),
    ]


def _pad_board(
    tmp_path,
    *,
    extra: list[str] = (),
    name: str = "pad",
    copper_layers: list[str] | None = None,
) -> str:
    nets = ["N"]
    return _board(
        tmp_path,
        nets=nets,
        body=_two_pad_body() + list(extra),
        name=name,
        copper_layers=copper_layers,
    )


def _pair_body() -> list[str]:
    pads = [
        _pad("1", 0.0, -1.6, "USB_P"),
        _pad("2", 0.0, 1.6, "USB_N"),
    ]
    return [
        _footprint("J1", 0.0, 0.0, pads),
        _footprint("J2", 20.0, 0.0, pads),
    ]


def _pair_board(tmp_path, *, extra: list[str] = (), name: str = "pair") -> str:
    return _board(
        tmp_path,
        nets=["USB_P", "USB_N"],
        body=_pair_body() + list(extra),
        name=name,
        edge=(-5.0, -5.0, 25.0, 5.0),
    )


def _run(raw):
    result = asyncio.run(raw)
    if isinstance(result, tuple):
        result = result[0]
    if isinstance(result, str):
        result = json.loads(result)
    return result


def _call_pad(tools, board: str, **kwargs):
    params = {
        "pcb_path": board,
        "ref_a": "A",
        "pad_a": "1",
        "ref_b": "B",
        "pad_b": "1",
        "net": "N",
        "ctx": None,
        "width": 0.2,
        "algorithm": "pns",
    }
    params.update(kwargs)
    return _run(tools["pcb_route_pad_to_pad"](**params))


def _call_pair(tools, board: str, **kwargs):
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


def _bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def _pair_detour(net: str, y_pad: float, y_out: float) -> list[str]:
    """Track path joining J1 -> J2 via the board edge (off the pair axis)."""
    return [
        _segment(0.0, y_pad, -2.0, y_pad, net),
        _segment(-2.0, y_pad, -2.0, y_out, net),
        _segment(-2.0, y_out, 22.0, y_out, net),
        _segment(22.0, y_out, 22.0, y_pad, net),
        _segment(22.0, y_pad, 20.0, y_pad, net),
    ]


def _pad_to_pad_detour(net: str, y: float, y_out: float) -> list[str]:
    """Track path joining (30,y) -> (60,y) via the top/bottom board edge."""
    return [
        _segment(30.0, y, 27.0, y, net),
        _segment(27.0, y, 27.0, y_out, net),
        _segment(27.0, y_out, 63.0, y_out, net),
        _segment(63.0, y_out, 63.0, y, net),
        _segment(63.0, y, 60.0, y, net),
    ]


# ---------------------------------------------------------------------------
# pad_to_pad: pre-routing already_connected
# ---------------------------------------------------------------------------


class TestAlreadyConnectedPrecheck:
    def test_direct_connected_rejected_without_backup(self, tools, tmp_path):
        board = _pad_board(
            tmp_path,
            extra=[_segment(30.0, 30.0, 60.0, 30.0, "N")],
            name="direct",
        )
        before = _bytes(board)

        result = _call_pad(tools, board)

        assert result["reason"] == "already_connected"
        assert result["net"] == "N"
        assert result["error"]
        assert result["written"] is False
        assert result["backup_path"] is None
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_direct_connected_keeps_existing_backup_bytes(self, tools, tmp_path):
        board = _pad_board(
            tmp_path,
            extra=[_segment(30.0, 30.0, 60.0, 30.0, "N")],
            name="direct_bak",
        )
        before = _bytes(board)
        old_bak = b"OLD BACKUP BYTES\n"
        with open(board + ".bak", "wb") as fh:
            fh.write(old_bak)

        result = _call_pad(tools, board)

        assert result["reason"] == "already_connected"
        assert _bytes(board) == before
        assert _bytes(board + ".bak") == old_bak

    def test_dry_run_rejects_already_connected_and_writes_nothing(self, tools, tmp_path):
        board = _pad_board(
            tmp_path,
            extra=[_segment(30.0, 30.0, 60.0, 30.0, "N")],
            name="direct_dry",
        )
        before = _bytes(board)

        result = _call_pad(tools, board, dry_run=True)

        assert result["reason"] == "already_connected"
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_multihop_through_third_pad_rejected(self, tools, tmp_path):
        body = _two_pad_body() + [
            _footprint("M", 45.0, 45.0, [_pad("1", 0.0, 0.0, "N")]),
            _segment(30.0, 30.0, 45.0, 45.0, "N"),
            _segment(45.0, 45.0, 60.0, 30.0, "N"),
        ]
        board = _board(tmp_path, nets=["N"], body=body, name="multihop")
        before = _bytes(board)

        result = _call_pad(tools, board)

        assert result["reason"] == "already_connected"
        assert result["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_pour_connected_rejected(self, tools, tmp_path):
        body = _two_pad_body() + [
            _zone("N", [(25.0, 25.0), (65.0, 25.0), (65.0, 35.0), (25.0, 35.0)])
        ]
        board = _board(tmp_path, nets=["N"], body=body, name="pour")
        before = _bytes(board)

        result = _call_pad(tools, board)

        assert result["reason"] == "already_connected"
        assert result["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_allow_redundant_restores_old_behavior(self, tools, tmp_path):
        # Detour keeps the existing connection off the straight route so the
        # same-net contact guard is not what is being tested here.
        board = _pad_board(
            tmp_path,
            extra=_pad_to_pad_detour("N", 30.0, 55.0),
            name="redundant_ok",
        )
        before = _bytes(board)

        result = _call_pad(tools, board, allow_redundant=True)

        assert "error" not in result
        assert "reason" not in result
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True

    def test_allow_redundant_direct_track_writes_without_contact_flag(self, tools, tmp_path):
        board = _pad_board(
            tmp_path,
            extra=[_segment(30.0, 30.0, 60.0, 30.0, "N")],
            name="redundant_direct",
        )
        before = _bytes(board)

        result = _call_pad(tools, board, allow_redundant=True)

        assert "error" not in result, result
        assert "reason" not in result
        assert result["backup_path"] is not None
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True

    def test_allow_redundant_direct_track_dry_run_skips_contact_guard(self, tools, tmp_path):
        board = _pad_board(
            tmp_path,
            extra=[_segment(30.0, 30.0, 60.0, 30.0, "N")],
            name="redundant_direct_dry",
        )
        before = _bytes(board)

        result = _call_pad(tools, board, allow_redundant=True, dry_run=True)

        assert "error" not in result, result
        assert "reason" not in result
        assert result["dry_run"] is True
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")


# ---------------------------------------------------------------------------
# pad_to_pad: unconnected normal route + post-write validation
# ---------------------------------------------------------------------------


class TestNormalRouteAndPostcheck:
    def test_unconnected_routes_writes_and_passes_validation(self, tools, tmp_path):
        board = _pad_board(tmp_path, name="normal")
        before = _bytes(board)

        result = _call_pad(tools, board)

        assert "error" not in result
        assert "reason" not in result
        assert result["segment_count"] > 0
        assert result["backup_path"] is not None
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True

    def test_postwrite_connectivity_error_rolls_back_no_backup(self, tools, tmp_path, monkeypatch):
        board = _pad_board(tmp_path, name="rollback_nobak")
        before = _bytes(board)

        from kcaa.tools import pcb_routing_tools as routing_tools

        monkeypatch.setattr(
            routing_tools,
            "auto_route_pair",
            lambda req, *, cancel=None: RouteResult(
                segments=[
                    OutputSegment(
                        x1=30.0,
                        y1=30.0,
                        x2=60.0,
                        y2=30.0,
                        width=0.2,
                        layer="F.Cu",
                        net="N",
                    )
                ],
                start=(30.0, 30.0),
                end=(60.0, 30.0),
                layers_used=["F.Cu"],
                algorithm="pns",
            ),
        )
        monkeypatch.setattr(
            routing_tools,
            "_connectivity_error",
            lambda before, after, net: "post-write connectivity check failed: synthetic split",
        )

        result = _call_pad(tools, board)

        assert result["reason"] == "connectivity_regression"
        assert "synthetic split" in result["error"]
        assert result["written"] is False
        assert result["restored"] is True
        assert result["backup_path"] is None
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_postwrite_connectivity_error_restores_existing_backup(
        self, tools, tmp_path, monkeypatch
    ):
        board = _pad_board(tmp_path, name="rollback_bak")
        before = _bytes(board)
        old_bak = b"OLD BACKUP BYTES\n"
        with open(board + ".bak", "wb") as fh:
            fh.write(old_bak)

        from kcaa.tools import pcb_routing_tools as routing_tools

        monkeypatch.setattr(routing_tools, "pads_connected", lambda *a, **k: False)

        result = _call_pad(tools, board, allow_redundant=True)

        assert result["reason"] == "connectivity_regression"
        assert "not connected" in result["error"]
        assert result["written"] is False
        assert result["restored"] is True
        assert result["backup_path"] == board + ".bak"
        assert _bytes(board) == before
        assert _bytes(board + ".bak") == old_bak


# ---------------------------------------------------------------------------
# pad_to_pad: same-net contact guard
# ---------------------------------------------------------------------------


class TestSameNetContactGuard:
    def test_track_crossing_is_rejected_with_collision_and_opt_in(self, tools, tmp_path):
        board = _pad_board(
            tmp_path,
            extra=[_segment(45.0, 25.0, 45.0, 35.0, "N")],
            name="track_contact",
        )
        before = _bytes(board)

        result = _call_pad(tools, board)

        assert result["reason"] == "same_net_contact"
        assert result["net"] == "N"
        assert result["error"]
        collision = result["collision"]
        assert collision["kind"] == "track"
        assert collision["layer"] == "F.Cu"
        assert len(collision["location"]) == 2
        assert all(isinstance(v, (int, float)) for v in collision["location"])
        assert abs(collision["location"][0] - 45.0) <= 1.0
        assert abs(collision["location"][1] - 30.0) <= 1.0
        assert result["written"] is False
        assert result["backup_path"] is None
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

        dry = _call_pad(tools, board, dry_run=True)
        assert dry["reason"] == "same_net_contact"
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

        allowed = _call_pad(tools, board, allow_same_net_contact=True)
        assert "error" not in allowed
        assert "reason" not in allowed
        assert _bytes(board) != before

    def test_unconnected_net_with_only_allow_redundant_still_rejects_contact(self, tools, tmp_path):
        board = _pad_board(
            tmp_path,
            extra=[_segment(45.0, 25.0, 45.0, 35.0, "N")],
            name="unconnected_redundant_contact",
        )
        before = _bytes(board)

        result = _call_pad(tools, board, allow_redundant=True)

        assert result["reason"] == "same_net_contact"
        assert result["collision"]["kind"] == "track"
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    def test_via_collision_is_reported_as_via(self, tools, tmp_path):
        board = _pad_board(
            tmp_path,
            extra=[_via(45.0, 30.0, "N")],
            name="via_contact",
        )
        before = _bytes(board)

        result = _call_pad(tools, board)

        assert result["reason"] == "same_net_contact"
        assert result["collision"]["kind"] == "via"
        assert result["collision"]["layer"] in ("F.Cu", "B.Cu")
        assert len(result["collision"]["location"]) == 2
        assert _bytes(board) == before

    def test_third_pad_collision_is_reported_as_pad(self, tools, tmp_path, monkeypatch):
        board = _pad_board(
            tmp_path,
            extra=[_footprint("M", 45.0, 30.0, [_pad("1", 0.0, 0.0, "N")])],
            name="pad_contact",
        )
        before = _bytes(board)

        from kcaa.tools import pcb_routing_tools as routing_tools

        # The router itself avoids same-net pads; stub a path across M so
        # the contact guard's pad classification is exercised directly.
        monkeypatch.setattr(
            routing_tools,
            "auto_route_pair",
            lambda req, *, cancel=None: RouteResult(
                segments=[
                    OutputSegment(
                        x1=30.0,
                        y1=30.0,
                        x2=60.0,
                        y2=30.0,
                        width=0.2,
                        layer="F.Cu",
                        net="N",
                    )
                ],
                start=(30.0, 30.0),
                end=(60.0, 30.0),
                layers_used=["F.Cu"],
                algorithm="pns",
            ),
        )

        result = _call_pad(tools, board)

        assert result["reason"] == "same_net_contact"
        assert result["collision"]["kind"] == "pad"
        assert len(result["collision"]["location"]) == 2
        assert _bytes(board) == before


# ---------------------------------------------------------------------------
# diff_pair: pre-check, same-net contact, post-write rollback
# ---------------------------------------------------------------------------


class TestFourLayerSameNetContact:
    """Through-via barrels must be checked on every copper layer."""

    def test_new_through_via_hits_existing_inner_track(self, tools, tmp_path, monkeypatch):
        board = _pad_board(
            tmp_path,
            extra=[_segment(40.0, 30.0, 50.0, 30.0, "N", layer="In1.Cu")],
            name="four_layer_new_via",
            copper_layers=["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
        )
        before = _bytes(board)
        result_obj = RouteResult(
            segments=[
                OutputSegment(30.0, 30.0, 45.0, 30.0, 0.2, "F.Cu", "N"),
                OutputSegment(45.0, 30.0, 60.0, 30.0, 0.2, "F.Cu", "N"),
            ],
            vias=[
                OutputVia(
                    x=45.0,
                    y=30.0,
                    diameter=0.8,
                    drill=0.4,
                    layers=("F.Cu", "B.Cu"),
                    net="N",
                )
            ],
            start=(30.0, 30.0),
            end=(60.0, 30.0),
            layers_used=["F.Cu"],
            algorithm="pns",
        )
        from kcaa.tools import pcb_routing_tools as routing_tools

        monkeypatch.setattr(
            routing_tools,
            "auto_route_pair",
            lambda req, *, cancel=None: result_obj,
        )

        result = _call_pad(tools, board)

        assert result["reason"] == "same_net_contact"
        assert result["collision"]["kind"] == "via"
        assert result["collision"]["layer"] == "In1.Cu"
        assert "new via touches existing same-net track" in result["error"]
        assert "(collision kind: via)" in result["error"]
        x, y = result["collision"]["location"]
        assert abs(x - 45.0) <= 0.5
        assert abs(y - 30.0) <= 0.5
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

        allowed = _call_pad(tools, board, allow_same_net_contact=True)
        assert "error" not in allowed, allowed
        assert "reason" not in allowed
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True

    def test_new_inner_track_hits_existing_through_via(self, tools, tmp_path, monkeypatch):
        through_pads = [
            _footprint("A", 30.0, 30.0, [_pad("1", 0.0, 0.0, "N", layers='"*.Cu"')]),
            _footprint("B", 60.0, 30.0, [_pad("1", 0.0, 0.0, "N", layers='"*.Cu"')]),
        ]
        board = _board(
            tmp_path,
            nets=["N"],
            body=through_pads + [_via(45.0, 30.0, "N")],
            name="four_layer_inner_track",
            copper_layers=["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
        )
        before = _bytes(board)
        result_obj = RouteResult(
            segments=[OutputSegment(30.0, 30.0, 60.0, 30.0, 0.2, "In1.Cu", "N")],
            start=(30.0, 30.0),
            end=(60.0, 30.0),
            layers_used=["In1.Cu"],
            algorithm="pns",
        )
        from kcaa.tools import pcb_routing_tools as routing_tools

        monkeypatch.setattr(
            routing_tools,
            "auto_route_pair",
            lambda req, *, cancel=None: result_obj,
        )

        result = _call_pad(tools, board)

        assert result["reason"] == "same_net_contact"
        assert result["collision"]["kind"] == "via"
        assert result["collision"]["layer"] == "In1.Cu"
        assert "new track touches existing same-net via" in result["error"]
        assert "(collision kind: via)" in result["error"]
        x, y = result["collision"]["location"]
        assert abs(x - 45.0) <= 0.5
        assert abs(y - 30.0) <= 0.5
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

        allowed = _call_pad(tools, board, allow_same_net_contact=True)
        assert "error" not in allowed, allowed
        assert "reason" not in allowed
        assert _bytes(board) != before
        assert pads_connected(board, "N", ("A", "1"), ("B", "1")) is True

    def test_segment_end_geometry_matches_world_model(self, tmp_path):
        """Round track caps touch when close and leave a real gap open."""
        from kcaa.tools import pcb_routing_tools as routing_tools
        from kcaa.utils.pcb_sexp_utils import load_pcb

        touching = _pad_board(
            tmp_path,
            extra=[_segment(40.0, 30.0, 50.0, 30.0, "N")],
            name="endpoint_touch",
        )
        data = load_pcb(touching)
        result = routing_tools._same_net_contact_payload(
            touching,
            data,
            segments=[OutputSegment(30.0, 30.0, 40.0, 30.0, 0.2, "F.Cu", "N")],
            arcs=[],
            vias=[],
            net_endpoints=[("N", {("A", "1"), ("B", "1")})],
        )
        assert result is not None
        assert result["reason"] == "same_net_contact"
        assert result["collision"]["kind"] == "track"
        assert result["collision"]["layer"] == "F.Cu"
        assert abs(result["collision"]["location"][0] - 40.0) <= 0.5
        assert abs(result["collision"]["location"][1] - 30.0) <= 0.5

        # At 0.05 mm apart the round caps (radius 0.1 each) still overlap:
        # real KiCad copper is touching, unlike flat-ended rectangles.
        cap_overlap = _pad_board(
            tmp_path,
            extra=[_segment(40.05, 30.0, 50.0, 30.0, "N")],
            name="endpoint_cap_overlap",
        )
        overlap_result = routing_tools._same_net_contact_payload(
            cap_overlap,
            load_pcb(cap_overlap),
            segments=[OutputSegment(30.0, 30.0, 40.0, 30.0, 0.2, "F.Cu", "N")],
            arcs=[],
            vias=[],
            net_endpoints=[("N", {("A", "1"), ("B", "1")})],
        )
        assert overlap_result is not None
        assert overlap_result["reason"] == "same_net_contact"

        # A 0.25 mm endpoint gap leaves 0.05 mm between the two caps.
        gapped = _pad_board(
            tmp_path,
            extra=[_segment(40.25, 30.0, 50.0, 30.0, "N")],
            name="endpoint_gap",
        )
        gap_result = routing_tools._same_net_contact_payload(
            gapped,
            load_pcb(gapped),
            segments=[OutputSegment(30.0, 30.0, 40.0, 30.0, 0.2, "F.Cu", "N")],
            arcs=[],
            vias=[],
            net_endpoints=[("N", {("A", "1"), ("B", "1")})],
        )
        assert gap_result is None

    def test_blind_via_keeps_its_explicit_layer_set(self, tmp_path):
        from kcaa.tools import pcb_routing_tools as routing_tools
        from kcaa.utils.pcb_sexp_utils import load_pcb

        board = _pad_board(
            tmp_path,
            extra=[_segment(40.0, 30.0, 50.0, 30.0, "N", layer="In1.Cu")],
            name="blind_via_inner",
            copper_layers=["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
        )
        assert (
            routing_tools._same_net_contact_payload(
                board,
                load_pcb(board),
                segments=[],
                arcs=[],
                vias=[
                    OutputVia(
                        x=45.0,
                        y=30.0,
                        diameter=0.8,
                        drill=0.4,
                        layers=("F.Cu", "In1.Cu"),
                        net="N",
                    )
                ],
                net_endpoints=[("N", {("A", "1"), ("B", "1")})],
            )
            is not None
        )
        inner_only = _pad_board(
            tmp_path,
            extra=[_segment(40.0, 30.0, 50.0, 30.0, "N", layer="In2.Cu")],
            name="blind_via_in2",
            copper_layers=["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
        )
        assert (
            routing_tools._same_net_contact_payload(
                inner_only,
                load_pcb(inner_only),
                segments=[],
                arcs=[],
                vias=[
                    OutputVia(
                        x=45.0,
                        y=30.0,
                        diameter=0.8,
                        drill=0.4,
                        layers=("F.Cu", "In1.Cu"),
                        net="N",
                    )
                ],
                net_endpoints=[("N", {("A", "1"), ("B", "1")})],
            )
            is None
        )


class TestDiffPairGates:
    def test_unconnected_pair_writes_and_validates(self, tools, tmp_path):
        board = _pair_board(tmp_path, name="pair_ok")
        before = _bytes(board)

        result = _call_pair(tools, board)

        assert "error" not in result
        assert "reason" not in result
        assert result["segment_count"] > 0
        assert result["backup_path"] is not None
        assert _bytes(board) != before
        assert pads_connected(board, "USB_P", ("J1", "1"), ("J2", "1")) is True
        assert pads_connected(board, "USB_N", ("J1", "2"), ("J2", "2")) is True

    @pytest.mark.parametrize(
        "net,y_pad,y_out,expected",
        [
            ("USB_P", -1.6, -4.0, "USB_P"),
            ("USB_N", 1.6, 4.0, "USB_N"),
        ],
    )
    def test_member_net_already_connected_rejected_and_opt_in(
        self, tools, tmp_path, net, y_pad, y_out, expected
    ):
        board = _pair_board(
            tmp_path,
            extra=_pair_detour(net, y_pad, y_out),
            name=f"pair_{expected}",
        )
        before = _bytes(board)

        rejected = _call_pair(tools, board)
        assert rejected["reason"] == "already_connected"
        assert rejected["net"] == expected
        assert rejected["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

        allowed = _call_pair(tools, board, allow_redundant=True)
        assert "error" not in allowed
        assert "reason" not in allowed
        assert _bytes(board) != before

    @pytest.mark.parametrize(
        "net,y_pad",
        [
            ("USB_P", -1.6),
            ("USB_N", 1.6),
        ],
    )
    def test_member_direct_track_allow_redundant_alone_writes(
        self, tools, tmp_path, monkeypatch, net, y_pad
    ):
        board = _pair_board(
            tmp_path,
            extra=[_segment(0.0, y_pad, 20.0, y_pad, net)],
            name=f"pair_direct_{net}",
        )
        before = _bytes(board)
        fake_calls: list[int] = []

        def fake_pair(req, *, cancel=None):
            fake_calls.append(1)
            return PairRouteResult(
                segments=[
                    OutputSegment(0.0, -1.6, 20.0, -1.6, 0.2, "F.Cu", "USB_P"),
                    OutputSegment(0.0, 1.6, 20.0, 1.6, 0.2, "F.Cu", "USB_N"),
                ],
                layers_used=["F.Cu"],
                width=0.2,
                gap=0.2,
                via_gap=0.2,
                length_p_mm=20.0,
                length_n_mm=20.0,
            )

        from kcaa.tools import pcb_routing_tools as routing_tools

        monkeypatch.setattr(routing_tools, "route_diff_pair", fake_pair)

        rejected = _call_pair(tools, board)
        assert rejected["reason"] == "already_connected"
        assert rejected["net"] == net
        assert _bytes(board) == before
        assert fake_calls == []

        result = _call_pair(tools, board, allow_redundant=True)
        assert "error" not in result, result
        assert "reason" not in result
        assert fake_calls == [1]
        assert _bytes(board) != before
        assert pads_connected(board, "USB_P", ("J1", "1"), ("J2", "1")) is True
        assert pads_connected(board, "USB_N", ("J1", "2"), ("J2", "2")) is True

    def test_same_net_contact_rejected_then_opt_in(self, tools, tmp_path):
        board = _pair_board(
            tmp_path,
            extra=[_segment(10.0, -4.5, 10.0, 4.5, "USB_P")],
            name="pair_contact",
        )
        before = _bytes(board)

        rejected = _call_pair(tools, board)
        assert rejected["reason"] == "same_net_contact"
        assert rejected["net"] == "USB_P"
        assert rejected["collision"]["kind"] == "track"
        assert len(rejected["collision"]["location"]) == 2
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

        dry = _call_pair(tools, board, dry_run=True)
        assert dry["reason"] == "same_net_contact"
        assert _bytes(board) == before

        allowed = _call_pair(tools, board, allow_same_net_contact=True)
        assert "error" not in allowed
        assert "reason" not in allowed
        assert _bytes(board) != before

    def test_postwrite_regression_rolls_back(self, tools, tmp_path, monkeypatch):
        board = _pair_board(tmp_path, name="pair_rollback")
        before = _bytes(board)

        from kcaa.tools import pcb_routing_tools as routing_tools

        monkeypatch.setattr(
            routing_tools,
            "_connectivity_error",
            lambda before, after, net: f"post-write connectivity check failed: synthetic {net}",
        )

        result = _call_pair(tools, board)

        assert result["reason"] == "connectivity_regression"
        assert "synthetic" in result["error"]
        assert result["written"] is False
        assert result["restored"] is True
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")


# ---------------------------------------------------------------------------
# Strict opt-in validation
# ---------------------------------------------------------------------------


class TestOptInValidation:
    @pytest.mark.parametrize("value", ["yes", 1, 0, None])
    def test_pad_to_pad_rejects_non_bool_opt_ins(self, tools, tmp_path, value):
        board = _pad_board(tmp_path, name="bad_opt_pad")
        before = _bytes(board)

        err = _call_pad(tools, board, allow_redundant=value)
        assert "must be a bool" in err["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

        err = _call_pad(tools, board, allow_same_net_contact=value)
        assert "must be a bool" in err["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

    @pytest.mark.parametrize("value", ["yes", 1, 0, None])
    def test_diff_pair_rejects_non_bool_opt_ins(self, tools, tmp_path, value):
        board = _pair_board(tmp_path, name="bad_opt_pair")
        before = _bytes(board)

        err = _call_pair(tools, board, allow_redundant=value)
        assert "must be a bool" in err["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")

        err = _call_pair(tools, board, allow_same_net_contact=value)
        assert "must be a bool" in err["error"]
        assert _bytes(board) == before
        assert not os.path.exists(board + ".bak")
