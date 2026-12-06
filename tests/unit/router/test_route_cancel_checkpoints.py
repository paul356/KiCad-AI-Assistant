"""Router cancellation checkpoints.

A preset token must stop the route before any work; a token set from
another thread must interrupt a running route within the checkpoint
budget; every engine stage must leave its checkpoint label behind.
"""

from __future__ import annotations

import os
import shutil
import threading
import time

import pytest

from kcaa.router.grid_a_star import build_grid_map, grid_a_star
from kcaa.router.router import RouteRequest, auto_route_pair
from kcaa.router.world_model import build_world_model
from kcaa.utils.cancellation import CancelToken, RouteCancelled

_FIXTURE_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "integration", "fixtures")
)
_BOARD_FIXTURE = os.path.join(_FIXTURE_DIR, "test_routing_board.kicad_pcb")
_PRO_FIXTURE = os.path.join(_FIXTURE_DIR, "test_routing_board.kicad_pro")

# Minimal board for the PNS checkpoint label: R1 and C1 are aligned with a
# tall foreign-net pad wall between them, so the direct line, every family
# parallel lane and the visibility graph all see a fixed solid -- the
# walkaround stage runs.
_WALL_BOARD = """(kicad_pcb
\t(version 20260206)
\t(generator "test")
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
\t\t(at 30.0 30.0 0.0)
\t\t(property "Reference" "R1")
\t\t(pad "1" smd rect
\t\t\t(at -0.5 0.0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu" "F.Mask")
\t\t\t(net 1 "VCC")
\t\t)
\t)
\t(footprint "C"
\t\t(layer "F.Cu")
\t\t(at 60.0 30.0 0.0)
\t\t(property "Reference" "C1")
\t\t(pad "1" smd rect
\t\t\t(at 0.0 0.0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu" "F.Mask")
\t\t\t(net 1 "VCC")
\t\t)
\t)
\t(footprint "U"
\t\t(layer "F.Cu")
\t\t(at 45.0 30.0 0.0)
\t\t(property "Reference" "U1")
\t\t(pad "1" smd rect
\t\t\t(at 0.0 0.0)
\t\t\t(size 2.0 40.0)
\t\t\t(layers "F.Cu" "F.Mask")
\t\t\t(net 2 "GND")
\t\t)
\t)
\t(gr_rect
\t\t(start 20.0 20.0)
\t\t(end 70.0 60.0)
\t\t(stroke (width 0.1) (type solid))
\t\t(fill none)
\t\t(layer "Edge.Cuts")
\t)
)
"""

_MIN_PRO = """{
  "board": {"design_settings": {"rules": {"min_clearance": 0.2, "min_track_width": 0.2}}},
  "net_settings": {"classes": [{"name": "Default", "clearance": 0.2,
    "track_width": 0.25, "via_diameter": 0.6, "via_drill": 0.3}]}
}
"""


@pytest.fixture
def pcb_copy(tmp_path):
    dst = tmp_path / "test_routing_board.kicad_pcb"
    shutil.copy(_BOARD_FIXTURE, dst)
    shutil.copy(_PRO_FIXTURE, tmp_path / "test_routing_board.kicad_pro")
    return str(dst)


@pytest.fixture
def wall_board(tmp_path):
    dst = tmp_path / "wall.kicad_pcb"
    dst.write_text(_WALL_BOARD, encoding="utf-8")
    (tmp_path / "wall.kicad_pro").write_text(_MIN_PRO, encoding="utf-8")
    return str(dst)


class _RecordingToken(CancelToken):
    """Collects every checkpoint label; never cancels."""

    def __init__(self) -> None:
        super().__init__()
        self.where: list[str] = []

    def check(self, where: str = "") -> None:
        self.where.append(where)
        super().check(where)


class _RaiseAtCheckToken(CancelToken):
    """Cancels and raises at the Nth checkpoint."""

    def __init__(self, nth: int) -> None:
        super().__init__()
        self.nth = nth
        self.where: list[str] = []

    def check(self, where: str = "") -> None:
        super().check(where)
        self.where.append(where)
        if len(self.where) == self.nth:
            self.cancel()
            raise RouteCancelled(where)


def _req(pcb_path: str, algorithm: str) -> RouteRequest:
    return RouteRequest(
        pcb_path=pcb_path,
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        algorithm=algorithm,
    )


def test_preset_token_stops_before_any_work(pcb_copy) -> None:
    before = open(pcb_copy, "rb").read()
    token = CancelToken()
    token.cancel()
    with pytest.raises(RouteCancelled):
        auto_route_pair(_req(pcb_copy, "astar"), cancel=token)
    assert open(pcb_copy, "rb").read() == before


def test_cancel_from_another_thread_stops_running_route(pcb_copy) -> None:
    token = CancelToken()
    timer = threading.Timer(0.05, token.cancel)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(RouteCancelled):
            auto_route_pair(_req(pcb_copy, "astar"), cancel=token)
    finally:
        timer.cancel()
    elapsed = time.monotonic() - started
    assert elapsed < 0.5, f"route ignored cancellation for {elapsed:.3f}s"

    # The same request without a token still routes normally.
    result = auto_route_pair(_req(pcb_copy, "astar"))
    assert result.segments


def test_checkpoint_labels_cover_engine_stages(pcb_copy, wall_board) -> None:
    astar_token = _RecordingToken()
    auto_route_pair(_req(pcb_copy, "astar"), cancel=astar_token)
    assert {"candidate", "world-model", "astar"} <= set(astar_token.where)

    pns_token = _RecordingToken()
    auto_route_pair(_req(wall_board, "pns"), cancel=pns_token)
    assert {"candidate", "world-model", "walkaround"} <= set(pns_token.where)
    # This fixture also forces the visibility-graph detour.
    assert "visgraph" in set(pns_token.where)


def test_cancel_inside_hot_loop_reports_engine_label() -> None:
    # The A* expansion loop itself (not just stage boundaries) must be
    # cancellable: a mid-search checkpoint is the only one this token sees.
    grid = build_grid_map([], (-20.0, -20.0, 20.0, 20.0), resolution=0.1)
    grid_token = _RaiseAtCheckToken(1)
    with pytest.raises(RouteCancelled) as grid_exc:
        grid_a_star([grid], (-19.5, -19.5), (19.5, 19.5), cancel=grid_token)
    assert grid_exc.value.where == "astar"


def test_no_cancel_result_matches_unchanged_route(pcb_copy) -> None:
    plain = auto_route_pair(_req(pcb_copy, "astar"))
    monitored = auto_route_pair(_req(pcb_copy, "astar"), cancel=_RecordingToken())
    assert monitored.segments == plain.segments
    assert monitored.arcs == plain.arcs
    assert monitored.vias == plain.vias
    assert monitored.moved_pairs == plain.moved_pairs
    assert monitored.layers_used == plain.layers_used
    assert monitored.start == plain.start
    assert monitored.end == plain.end


def _synthetic_board(path, footprints: int, tracks: int) -> None:
    """A parse-heavy board: ``footprints`` pads plus ``tracks`` segments."""
    parts = [
        '(kicad_pcb\n\t(version 20260206)\n\t(generator "synthetic")\n',
        '\t(layers\n\t\t(0 "F.Cu" signal)\n\t\t(31 "B.Cu" signal)\n'
        '\t\t(44 "Edge.Cuts" user)\n\t)\n',
        '\t(net 0 "")\n\t(net 1 "VCC")\n\t(net 2 "GND")\n',
    ]
    for i in range(footprints):
        x = 10.0 + (i % 20) * 9.0
        y = 10.0 + (i // 20) * 9.0
        net = 1 if i < 2 else 2
        name = "VCC" if net == 1 else "GND"
        parts.append(
            f'\t(footprint "R"\n\t\t(layer "F.Cu")\n\t\t(at {x} {y} 0.0)\n'
            f'\t\t(property "Reference" "R{i:03d}")\n'
            f'\t\t(pad "1" smd rect\n\t\t\t(at 0 0)\n\t\t\t(size 0.5 0.5)\n'
            f'\t\t\t(layers "F.Cu" "F.Mask")\n\t\t\t(net {net} "{name}")\n\t\t)\n\t)\n'
        )
    for i in range(tracks):
        y = 100.0 + (i % 20) * 1.0
        x = 5.0 + (i * 37 % 150)
        parts.append(
            f"\t(segment (start {x} {y}) (end {x + 1.0} {y}) (width 0.25) "
            f'(layer "F.Cu") (net 2 "GND"))\n'
        )
    parts.append(
        "\t(gr_rect\n\t\t(start 0.0 0.0)\n\t\t(end 200.0 130.0)\n"
        "\t\t(stroke (width 0.1) (type solid))\n\t\t(fill none)\n"
        '\t\t(layer "Edge.Cuts")\n\t)\n)\n'
    )
    path.write_text("".join(parts), encoding="utf-8")


def test_every_named_stage_has_a_checkpoint(pcb_copy, wall_board) -> None:
    astar_token = _RecordingToken()
    auto_route_pair(_req(pcb_copy, "astar"), cancel=astar_token)
    astar_labels = set(astar_token.where)
    assert {"candidate", "world-model", "astar", "postprocess"} <= astar_labels

    pns_token = _RecordingToken()
    auto_route_pair(_req(pcb_copy, "pns"), cancel=pns_token)
    pns_labels = set(pns_token.where)
    # ``candidate`` is the candidate/via-pair retry loop.
    assert {"candidate", "world-model", "shove-round", "postprocess"} <= pns_labels
    assert "walkaround" in pns_labels

    wall_token = _RecordingToken()
    auto_route_pair(_req(wall_board, "pns"), cancel=wall_token)
    wall_labels = set(wall_token.where)
    assert {"world-model", "walkaround", "visgraph"} <= wall_labels


def test_world_model_in_loop_cancel_is_observable(tmp_path) -> None:
    """A stage-boundary token cannot satisfy this: the only router check
    here is the one inside ``build_world_model``'s item loop."""
    board = tmp_path / "large.kicad_pcb"
    _synthetic_board(board, footprints=120, tracks=300)
    token = _RaiseAtCheckToken(1)
    with pytest.raises(RouteCancelled) as excinfo:
        build_world_model(str(board), cancel=token)
    assert excinfo.value.where == "world-model"
    assert token.checks == 1


def test_world_model_checkpoints_scale_with_obstacle_count(tmp_path) -> None:
    small = tmp_path / "small.kicad_pcb"
    large = tmp_path / "large.kicad_pcb"
    _synthetic_board(small, footprints=8, tracks=8)
    _synthetic_board(large, footprints=120, tracks=300)

    small_token = _RecordingToken()
    build_world_model(str(small), cancel=small_token)
    large_token = _RecordingToken()
    large_model = build_world_model(str(large), cancel=large_token)

    assert large_token.checks >= len(large_model.obstacles) // 64
    assert large_token.checks > small_token.checks
