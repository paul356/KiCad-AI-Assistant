"""Cancellation-budget regression: board-sized A* bbox must stay responsive.

The route bbox is grown to the whole board by intersecting obstacles, so
``build_grid_map`` rasterises a board-sized grid (the B1 blind spot).  The
pads are close so A* itself is cheap; the test is about checkpoint gaps in
the grid build, not search time.
"""

from __future__ import annotations

import time

from kcaa.router.router import RouteRequest, auto_route_pair
from kcaa.utils.cancellation import CancelToken

_W, _H = 800.0, 600.0

_BOARD = f"""(kicad_pcb
\t(version 20260206)
\t(generator "budget")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(31 "B.Cu" signal)
\t\t(44 "Edge.Cuts" user)
\t)
\t(net 0 "")
\t(net 1 "VCC")
\t(net 2 "GND")
\t(footprint "R"
\t\t(layer "F.Cu")
\t\t(at 400.0 30.0 0.0)
\t\t(property "Reference" "A1")
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask") (net 1 "VCC"))
\t)
\t(footprint "R"
\t\t(layer "F.Cu")
\t\t(at 402.0 30.0 0.0)
\t\t(property "Reference" "B1")
\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask") (net 1 "VCC"))
\t)
\t(segment (start 400.0 34.0) (end 30.0 34.0) (width 0.25) (layer "F.Cu") (net 2 "GND"))
\t(segment (start 30.0 34.0) (end 30.0 585.0) (width 0.25) (layer "F.Cu") (net 2 "GND"))
\t(segment (start 30.0 570.0) (end 780.0 570.0) (width 0.25) (layer "F.Cu") (net 2 "GND"))
\t(gr_rect (start 0 0) (end {_W} {_H}) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
)
"""

_PRO = """{
  "board": {"design_settings": {"rules": {"min_clearance": 0.2, "min_track_width": 0.2}}},
  "net_settings": {"classes": [{"name": "Default", "clearance": 0.2,
    "track_width": 0.25, "via_diameter": 0.6, "via_drill": 0.3}]}
}
"""


class _TimedToken(CancelToken):
    def __init__(self) -> None:
        super().__init__()
        self.times: list[float] = []

    def check(self, where: str = "") -> None:
        self.times.append(time.monotonic())
        super().check(where)


def test_board_sized_grid_route_respects_checkpoint_budget(tmp_path, monkeypatch):
    board = tmp_path / "budget.kicad_pcb"
    board.write_text(_BOARD, encoding="utf-8")
    board.with_suffix(".kicad_pro").write_text(_PRO, encoding="utf-8")

    import kcaa.router.router as router_module

    original_load = router_module.load_pcb
    parse_windows: list[tuple[float, float]] = []

    def timed_load(path):
        start = time.monotonic()
        data = original_load(path)
        parse_windows.append((start, time.monotonic()))
        return data

    monkeypatch.setattr(router_module, "load_pcb", timed_load)

    token = _TimedToken()
    req = RouteRequest(
        pcb_path=str(board),
        ref_a="A1",
        pad_a="1",
        ref_b="B1",
        pad_b="1",
        net="VCC",
        algorithm="astar",
    )
    t0 = time.monotonic()
    result = auto_route_pair(req, cancel=token)
    end = time.monotonic()

    assert result.segments

    points = list(zip(token.times, [""] * len(token.times))) + [(end, "end")]
    gaps: list[float] = []
    for (a, _), (b, _) in zip(points, points[1:]):
        overlap = sum(max(0.0, min(b, p1) - max(a, p0)) for p0, p1 in parse_windows)
        gaps.append((b - a) - overlap)
    max_gap = max(gaps)
    elapsed = end - t0

    assert max_gap < 0.150, (
        f"max checkpoint gap {max_gap * 1000:.0f} ms over a board-sized grid "
        f"({elapsed * 1000:.0f} ms route)"
    )
