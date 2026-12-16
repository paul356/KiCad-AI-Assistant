"""Unit tests for kcaa.router.congestion (Stage-A coarse congestion map)."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import pytest
from shapely.geometry import box

from kcaa.router.congestion import build_congestion_map
from kcaa.router.world_model import build_world_model
from kcaa.utils.cancellation import CancelToken, RouteCancelled

_UNIT_DIR = Path(__file__).resolve().parents[1]
_TESTS_DIR = Path(__file__).resolve().parents[2]
_FIXTURE_DIR = _UNIT_DIR / "tools" / "fixtures"
_INTEGRATION_FIXTURE = _TESTS_DIR / "integration" / "fixtures" / "test_routing_board.kicad_pcb"

_FOUR_LAYER_FIXTURE = _FIXTURE_DIR / "test_board_four_layers.kicad_pcb"
_ZONES_FIXTURE = _FIXTURE_DIR / "test_board_with_zones.kicad_pcb"
_BASIC_FIXTURE = _FIXTURE_DIR / "test_board.kicad_pcb"

_TRACK_WIDTH = 0.25
_CLEARANCE = 0.2
_PITCH = 1.0


def _build(
    path: Path | str,
    *,
    pitch_mm: float = _PITCH,
    track_width_mm: float = _TRACK_WIDTH,
    clearance_mm: float = _CLEARANCE,
    **kwargs,
) -> dict:
    return build_congestion_map(
        str(path),
        pitch_mm=pitch_mm,
        track_width_mm=track_width_mm,
        clearance_mm=clearance_mm,
        **kwargs,
    )


def _edge(layer_payload: dict, a: tuple[int, int], b: tuple[int, int]) -> dict:
    for edge in layer_payload["edges"]:
        if tuple(edge["a"]) == a and tuple(edge["b"]) == b:
            return edge
    raise AssertionError(f"edge {a}->{b} not found")


def _region(layer_payload: dict, col: int, row: int) -> dict:
    for region in layer_payload["regions"]:
        if (region["col"], region["row"]) == (col, row):
            return region
    raise AssertionError(f"region ({col}, {row}) not found")


def _board_with_cutouts(tmp_path: Path, rects: list[tuple[float, float, float, float]]) -> Path:
    """Copy the real routing board and add Edge.Cuts windows to the copy."""
    text = _INTEGRATION_FIXTURE.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    nodes = []
    for index, (x0, y0, x1, y1) in enumerate(rects):
        nodes.append(
            "\t(gr_rect\n"
            f"\t\t(start {x0} {y0})\n"
            f"\t\t(end {x1} {y1})\n"
            "\t\t(stroke\n"
            "\t\t\t(width 0.1)\n"
            "\t\t\t(type solid)\n"
            "\t\t)\n"
            "\t\t(fill no)\n"
            '\t\t(layer "Edge.Cuts")\n'
            f'\t\t(uuid "00000000-0000-0000-0000-{index:012d}")\n'
            "\t)\n"
        )
    path = tmp_path / "cutouts.kicad_pcb"
    path.write_text(text[:-1] + "\n" + "".join(nodes) + ")\n", encoding="utf-8")
    return path


def _copy_with_outline(
    source: Path,
    tmp_path: Path,
    rect: tuple[float, float, float, float],
    name: str,
) -> Path:
    """Copy a fixture that has no Edge.Cuts and give the copy a board outline."""
    text = source.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    x0, y0, x1, y1 = rect
    node = (
        "\t(gr_rect\n"
        f"\t\t(start {x0} {y0})\n"
        f"\t\t(end {x1} {y1})\n"
        "\t\t(stroke\n"
        "\t\t\t(width 0.1)\n"
        "\t\t\t(type solid)\n"
        "\t\t)\n"
        "\t\t(fill no)\n"
        '\t\t(layer "Edge.Cuts")\n'
        '\t\t(uuid "00000000-0000-0000-0000-999999999999")\n'
        "\t)\n"
    )
    path = tmp_path / name
    path.write_text(text[:-1] + "\n" + node + ")\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Criterion 1 — per-layer coverage
# ---------------------------------------------------------------------------


class TestLayerCoverage:
    def test_layer_keys_are_the_layer_table_copper_layers(self):
        four = _build(_FOUR_LAYER_FIXTURE)
        assert list(four["layers"]) == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
        assert set(four["layers"]) == {"F.Cu", "B.Cu", "In1.Cu", "In2.Cu"}

        # The four-layer fixture has no Edge.Cuts, so there is no board area.
        assert four["origin"] == [0.0, 0.0]
        for layer in four["layers"].values():
            assert (layer["cols"], layer["rows"]) == (0, 0)
            assert layer["regions"] == []
            assert layer["edges"] == []

        # test_board has a thru-hole pad on "*.Cu" (which expands to In1..In4)
        # but only two copper layers in its table: the table must win.
        basic = _build(_BASIC_FIXTURE)
        assert set(basic["layers"]) == {"F.Cu", "B.Cu"}

        zones = _build(_ZONES_FIXTURE)
        assert set(zones["layers"]) == {"F.Cu", "B.Cu"}

    def test_grid_dims_match_origin_pitch_and_board_bbox(self):
        payload = _build(_INTEGRATION_FIXTURE, pitch_mm=1.0)
        assert payload["pitch_mm"] == 1.0
        assert payload["origin"] == [20.0, 20.0]

        min_x, min_y, max_x, max_y = 20.0, 20.0, 70.0, 60.0
        expected_cols = math.ceil((max_x - min_x) / payload["pitch_mm"])
        expected_rows = math.ceil((max_y - min_y) / payload["pitch_mm"])
        assert (expected_cols, expected_rows) == (50, 40)

        for layer in payload["layers"].values():
            assert layer["cols"] == expected_cols
            assert layer["rows"] == expected_rows
            assert len(layer["regions"]) == expected_cols * expected_rows

    def test_four_layer_fixture_dims_with_outline(self, tmp_path):
        board = _copy_with_outline(
            _FOUR_LAYER_FIXTURE,
            tmp_path,
            (0.0, 0.0, 60.0, 40.0),
            "four_layers_outlined.kicad_pcb",
        )
        payload = _build(board, pitch_mm=1.0)
        assert set(payload["layers"]) == {"F.Cu", "B.Cu", "In1.Cu", "In2.Cu"}
        assert payload["origin"] == [0.0, 0.0]
        for layer in payload["layers"].values():
            assert (layer["cols"], layer["rows"]) == (60, 40)
            assert len(layer["regions"]) == 60 * 40


# ---------------------------------------------------------------------------
# Criterion 2 — exact capacity arithmetic in open board area
# ---------------------------------------------------------------------------


class TestCapacity:
    def test_open_boundary_capacity_is_exactly_pitch_over_width_plus_clearance(self):
        payload = _build(
            _INTEGRATION_FIXTURE,
            pitch_mm=1.0,
            track_width_mm=0.25,
            clearance_mm=0.2,
        )
        edge = _edge(payload["layers"]["F.Cu"], (4, 25), (5, 25))

        # Boundary x = 20 + (4 + 1) * 1.0 = 25, y in [45, 46]: entirely open
        # board, no obstacle within clearance.  Length is the pitch.
        assert edge["usable_mm"] == pytest.approx(1.0, rel=1e-9)
        assert edge["capacity"] == pytest.approx(1.0 / (0.25 + 0.2), rel=1e-9)


@pytest.mark.parametrize("value", [0.4, 1.1])
def test_pitch_outside_issue_range_is_rejected(value):
    with pytest.raises(ValueError, match="pitch_mm"):
        _build(_INTEGRATION_FIXTURE, pitch_mm=value)


def test_pad_adjacent_edge_uses_raw_pad_plus_clearance():
    payload = _build(_INTEGRATION_FIXTURE)
    edge = _edge(payload["layers"]["F.Cu"], (39, 9), (40, 9))
    # C1 pad 1 is 0.5 x 0.5 at (60, 29.5); the raw pad plus 0.2 mm
    # clearance leaves 0.1 mm of the y in [29,30] boundary usable.
    assert edge["usable_mm"] == pytest.approx(0.1, rel=1e-9)
    assert edge["capacity"] == pytest.approx(0.1 / (0.25 + 0.2), rel=1e-9)


# ---------------------------------------------------------------------------
# Criterion 3 — obstacles subtract; fully blocked is exactly zero
# ---------------------------------------------------------------------------


class TestObstacles:
    def test_keepout_fully_blocks_boundary_to_exactly_zero(self):
        payload = _build(_INTEGRATION_FIXTURE)
        layer = payload["layers"]["F.Cu"]

        # The real keepout is (38, 36)-(42, 40).  Regions (18, 17) and
        # (19, 17) share x = 39, y in [37, 38], wholly inside it.
        edge = _edge(layer, (18, 17), (19, 17))
        assert edge["usable_mm"] == 0.0
        assert edge["capacity"] == 0.0
        assert _region(layer, 18, 17)["free_fraction"] == 0.0
        assert _region(layer, 19, 17)["free_fraction"] == 0.0
        assert layer["zero_capacity_edges"] >= 1

    def test_named_zones_fixture_keepout_fully_blocks_boundary(self, tmp_path):
        board = _copy_with_outline(
            _ZONES_FIXTURE,
            tmp_path,
            (0.0, 0.0, 60.0, 60.0),
            "zones_outlined.kicad_pcb",
        )
        payload = _build(board)
        layer = payload["layers"]["F.Cu"]

        # The fixture's real keepout is (30, 30)-(50, 50).  Regions (39, 39)
        # and (40, 39) share x = 40, y in [39, 40], wholly inside it.
        edge = _edge(layer, (39, 39), (40, 39))
        assert edge["usable_mm"] == 0.0
        assert edge["capacity"] == 0.0
        assert _region(layer, 39, 39)["free_fraction"] == 0.0

        # The keepout is F.Cu-only: the same boundary stays fully open on B.Cu.
        assert _edge(payload["layers"]["B.Cu"], (39, 39), (40, 39))["usable_mm"] == pytest.approx(
            1.0, rel=1e-9
        )

    def test_track_partially_blocks_boundary(self):
        payload = _build(_INTEGRATION_FIXTURE)
        layer = payload["layers"]["F.Cu"]

        # The real track spans x in [28.5, 29.5] along y = 30 (already buffered
        # by half its width).  The horizontal boundary between (8, 9) and
        # (8, 10) is x in [28, 29] at y = 30, so the buffered track covers
        # part of it.
        edge = _edge(layer, (8, 9), (8, 10))
        assert 0.0 < edge["usable_mm"] < 1.0
        assert 0.0 < edge["capacity"] < 1.0 / (0.25 + 0.2)


# ---------------------------------------------------------------------------
# Criterion 4 — outline clipping
# ---------------------------------------------------------------------------


class TestOutlineClipping:
    def test_outline_clipping_drops_cutout_regions_and_zeroes_cutout_boundary(self, tmp_path):
        # Two real mechanical windows cut into a copy of the real board:
        #  * (23.5,44.5)-(26.5,46.5) fully contains regions (4,25) and (5,25);
        #  * (29.8,44.8)-(30.2,46.2) contains the shared boundary of (9,25)
        #    and (10,25) but leaves both regions with board area.
        board = _board_with_cutouts(
            tmp_path,
            [(23.5, 44.5, 26.5, 46.5), (29.8, 44.8, 30.2, 46.2)],
        )
        payload = _build(board)
        layer = payload["layers"]["F.Cu"]
        present = {(region["col"], region["row"]) for region in layer["regions"]}

        assert (4, 25) not in present
        assert (5, 25) not in present

        model = build_world_model(str(board))
        assert model.board_outline is not None
        for region in layer["regions"]:
            assert box(*region["bbox"]).intersection(model.board_outline).area > 0.0

        edge = _edge(layer, (9, 25), (10, 25))
        assert edge["usable_mm"] == 0.0
        assert edge["capacity"] == 0.0


# ---------------------------------------------------------------------------
# Criterion 5 — determinism and pinned ordering
# ---------------------------------------------------------------------------


class TestDeterminism:
    def test_two_builds_are_byte_identical_with_sorted_regions_and_edges(self):
        first = _build(_INTEGRATION_FIXTURE)
        second = _build(_INTEGRATION_FIXTURE)
        assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)

        for layer in first["layers"].values():
            region_keys = [(region["col"], region["row"]) for region in layer["regions"]]
            assert region_keys == sorted(region_keys)

            edge_keys = [(tuple(edge["a"]), tuple(edge["b"])) for edge in layer["edges"]]
            assert edge_keys == sorted(edge_keys)
            assert all(a < b for a, b in edge_keys)


# ---------------------------------------------------------------------------
# Criterion 6 — read-only
# ---------------------------------------------------------------------------


class TestReadOnly:
    def test_build_does_not_modify_or_add_files_beside_the_board(self):
        board = _INTEGRATION_FIXTURE
        before_hash = hashlib.sha256(board.read_bytes()).hexdigest()
        before_mtime = board.stat().st_mtime_ns
        before_names = {path.name for path in board.parent.iterdir()}

        _build(board)

        assert hashlib.sha256(board.read_bytes()).hexdigest() == before_hash
        assert board.stat().st_mtime_ns == before_mtime
        assert {path.name for path in board.parent.iterdir()} == before_names
        assert not list(board.parent.glob(board.name + ".*"))


# ---------------------------------------------------------------------------
# Criterion 7 — cancellation
# ---------------------------------------------------------------------------


class TestCancellation:
    def test_pre_cancelled_token_raises_route_cancelled_from_the_grid_loop(self):
        token = CancelToken()
        token.cancel()
        with pytest.raises(RouteCancelled) as excinfo:
            _build(_INTEGRATION_FIXTURE, cancel=token)
        assert excinfo.value.where == "congestion-map"
        assert token.checks >= 1


# ---------------------------------------------------------------------------
# Criterion 8 — input validation
# ---------------------------------------------------------------------------

_INVALID_VALUES = [0, -1.0, True, "1.0", float("nan"), float("inf")]


class TestValidation:
    @pytest.mark.parametrize("name", ["pitch_mm", "track_width_mm", "clearance_mm"])
    @pytest.mark.parametrize("value", _INVALID_VALUES)
    def test_invalid_numeric_arguments_raise_value_error_naming_the_argument(self, name, value):
        kwargs = {
            "pitch_mm": 1.0,
            "track_width_mm": 0.25,
            "clearance_mm": 0.2,
        }
        kwargs[name] = value
        with pytest.raises(ValueError, match=name):
            build_congestion_map(str(_INTEGRATION_FIXTURE), **kwargs)


# ---------------------------------------------------------------------------
# Criterion 9 — no parallel geometry path
# ---------------------------------------------------------------------------


class TestWorldModelReuse:
    def test_reuses_build_world_model_and_world_model_on_layer(self, monkeypatch):
        from kcaa.router import congestion

        world_calls: list[list | None] = []
        real_build = congestion.build_world_model

        def spy_build(*args, **kwargs):
            world_calls.append(kwargs.get("data"))
            return real_build(*args, **kwargs)

        layer_calls: list[str] = []
        real_on_layer = congestion.WorldModel.on_layer

        def spy_on_layer(self, layer):
            layer_calls.append(layer)
            return real_on_layer(self, layer)

        monkeypatch.setattr(congestion, "build_world_model", spy_build)
        monkeypatch.setattr(congestion.WorldModel, "on_layer", spy_on_layer)

        payload = _build(_INTEGRATION_FIXTURE)

        assert len(world_calls) == 1
        assert world_calls[0] is not None
        assert sorted(layer_calls) == sorted(payload["layers"])


# ---------------------------------------------------------------------------
# Payload shape
# ---------------------------------------------------------------------------


class TestPayloadShape:
    def test_payload_shape_and_aggregates(self):
        payload = _build(_INTEGRATION_FIXTURE)
        assert set(payload) == {
            "pitch_mm",
            "track_width_mm",
            "clearance_mm",
            "origin",
            "layers",
        }
        assert isinstance(payload["origin"], list)

        for layer in payload["layers"].values():
            assert set(layer) == {
                "cols",
                "rows",
                "regions",
                "edges",
                "total_capacity",
                "zero_capacity_edges",
            }
            assert layer["total_capacity"] == sum(edge["capacity"] for edge in layer["edges"])
            assert layer["zero_capacity_edges"] == sum(
                1 for edge in layer["edges"] if edge["capacity"] == 0.0
            )
            for region in layer["regions"]:
                assert 0.0 <= region["free_fraction"] <= 1.0
