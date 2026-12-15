"""
Unit tests for kcaa/router/meander.py — amplitude fitting, G1 arc
synthesis, exact added length and the local clearance audit.
"""

import json
import math
import os

import pytest
from shapely.geometry import LineString

from kcaa.router.length import measure_net
from kcaa.router.meander import (
    MeanderError,
    MeanderPlan,
    MeanderRefused,
    TuneItem,
    _audit_elements,
    apply_plans,
    plan_tuning,
)
from kcaa.router.path_postprocess import OutputSegment
from kcaa.router.pns.direction45 import ArcSeg
from kcaa.utils.net_settings import set_net_class_in_pro
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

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
\t(net "GND")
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
\t(segment (start 0 0) (end 20 0) (width 0.2) (layer "F.Cu") (net "N1"))
\t(gr_rect (start -10 -10) (end 30 10) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
)
"""


def write_board(tmp_path, *, name="tune", blockers=()):
    pcb = tmp_path / f"{name}.kicad_pcb"
    text = _BOARD
    for x, y, size in blockers:
        text = text.replace(
            "\t(gr_rect",
            f'\t(footprint "Test:BLOCK"\n\t\t(layer "F.Cu")\n\t\t(at {x} {y})\n'
            '\t\t(property "Reference" "D1")\n'
            f'\t\t(pad "1" smd rect (at 0 0) (size {size} {size}) '
            '(layers "F.Cu") (net "GND"))\n\t)\n\t(gr_rect',
            1,
        )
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
                    "classes": [
                        {
                            "name": "Default",
                            "clearance": 0.2,
                            "track_width": 0.2,
                        }
                    ],
                    "netclass_patterns": [],
                },
            }
        ),
        encoding="utf-8",
    )
    set_net_class_in_pro(str(pro), "Default", {"track_width": 0.2})
    return str(pcb)


def _current(pcb):
    return measure_net(pcb, "N1", pad_to_pad=False)["length_mm"]


def _independent_added(plan: MeanderPlan) -> float:
    new = 0.0
    for seg in plan.segments:
        new += math.hypot(seg.x2 - seg.x1, seg.y2 - seg.y1)
    for arc in plan.arcs:
        raw = ArcSeg(start=arc.start, mid=arc.mid, end=arc.end, radius=0.0)
        centre = raw.center()
        radius = math.hypot(arc.start[0] - centre[0], arc.start[1] - centre[1])
        new += abs(
            ArcSeg(start=arc.start, mid=arc.mid, end=arc.end, radius=radius).total_sweep() * radius
        )
    removed = sum(seg.length_mm for seg in plan.removed)
    return new - removed


def _tangent(element, at_end):
    if isinstance(element, OutputSegment):
        dx, dy = element.x2 - element.x1, element.y2 - element.y1
        n = math.hypot(dx, dy)
        point = (element.x2, element.y2) if at_end else (element.x1, element.y1)
        return point, (dx / n, dy / n)
    raw = ArcSeg(start=element.start, mid=element.mid, end=element.end, radius=0.0)
    centre = raw.center()
    r_start = (element.start[0] - centre[0], element.start[1] - centre[1])
    r_mid = (element.mid[0] - centre[0], element.mid[1] - centre[1])
    r_end = (element.end[0] - centre[0], element.end[1] - centre[1])
    sign = 1 if r_start[0] * r_mid[1] - r_start[1] * r_mid[0] > 0 else -1
    radius = math.hypot(*r_start)
    radial = r_end if at_end else r_start
    point = element.end if at_end else element.start
    return point, (sign * -radial[1] / radius, sign * radial[0] / radius)


class TestExactAddedLength:
    @pytest.mark.parametrize("style", ["trombone", "accordion", "round"])
    def test_added_equals_geometric_delta(self, tmp_path, style):
        pcb = write_board(tmp_path, name=f"exact_{style}")
        current = _current(pcb)
        plan = plan_tuning(pcb, TuneItem("N1", current + 5.0, 0.01), current, style=style)
        assert plan is not None
        assert plan.added_mm == pytest.approx(5.0, abs=1e-6)
        assert _independent_added(plan) == pytest.approx(plan.added_mm, abs=1e-6)
        assert plan.achieved_mm == pytest.approx(current + 5.0, abs=1e-6)

    def test_spacing_does_not_change_added_length(self, tmp_path):
        pcb = write_board(tmp_path, name="spacing")
        current = _current(pcb)
        plan = plan_tuning(
            pcb,
            TuneItem("N1", current + 4.0, 0.01),
            current,
            style="trombone",
            spacing_mm=1.0,
        )
        assert plan.added_mm == pytest.approx(4.0, abs=1e-6)
        assert _independent_added(plan) == pytest.approx(4.0, abs=1e-6)

    def test_noop_within_tolerance(self, tmp_path):
        pcb = write_board(tmp_path, name="noop")
        current = _current(pcb)
        assert plan_tuning(pcb, TuneItem("N1", current + 0.005, 0.01), current) is None

    def test_shortening_target_is_refused(self, tmp_path):
        pcb = write_board(tmp_path, name="shorter")
        current = _current(pcb)
        with pytest.raises(MeanderError) as excinfo:
            plan_tuning(pcb, TuneItem("N1", current - 2.0, 0.01), current)
        assert "shortening" in str(excinfo.value)


class TestG1Corners:
    @pytest.mark.parametrize("style", ["trombone", "accordion", "round"])
    def test_every_join_matches_point_and_tangent(self, tmp_path, style):
        pcb = write_board(tmp_path, name=f"g1_{style}")
        current = _current(pcb)
        plan = plan_tuning(
            pcb,
            TuneItem("N1", current + 5.0, 0.01),
            current,
            style=style,
            spacing_mm=0.5 if style != "round" else 0.0,
        )
        assert len(plan.chain) >= 5
        for first, second in zip(plan.chain, plan.chain[1:]):
            point_a, tangent_a = _tangent(first, True)
            point_b, tangent_b = _tangent(second, False)
            assert math.hypot(point_a[0] - point_b[0], point_a[1] - point_b[1]) <= 1e-6
            assert tangent_a[0] * tangent_b[0] + tangent_a[1] * tangent_b[1] >= 1 - 1e-6


class TestAmplitudeAndClearance:
    def test_foreign_copper_bounds_the_amplitude(self, tmp_path):
        # Blockers at y=+/-1 leave ~1.0 - clearance - width/2 = 0.7 mm.
        pcb = write_board(
            tmp_path,
            name="bounded",
            blockers=[(5.0, 1.0, 0.4), (5.0, -1.0, 0.4), (12.0, 1.0, 0.4), (12.0, -1.0, 0.4)],
        )
        current = _current(pcb)
        with pytest.raises(MeanderRefused) as excinfo:
            plan_tuning(pcb, TuneItem("N1", current + 40.0, 0.01), current)
        assert excinfo.value.reason == "insufficient amplitude"
        # Blockers span y in [0.8, 1.2]; copper (width/2) plus clearance
        # leaves 0.8 - 0.2 - 0.1 = 0.5 mm of envelope.
        assert excinfo.value.max_amplitude_mm == pytest.approx(0.5, abs=0.01)
        assert excinfo.value.shortfall_mm > 0

    def test_explicit_amplitude_must_pass_the_audit(self, tmp_path):
        pcb = write_board(
            tmp_path,
            name="explicit_bounded",
            blockers=[(10.0, 1.0, 0.4), (10.0, -1.0, 0.4)],
        )
        current = _current(pcb)
        with pytest.raises(MeanderRefused):
            plan_tuning(
                pcb,
                TuneItem("N1", current + 10.0, 0.01),
                current,
                amplitude_mm=3.0,
            )

    def test_audit_rejects_copper_over_a_foreign_pad(self):
        pad = LineString([(5.0, 0.5), (6.0, 0.5)]).buffer(0.25, cap_style="round")
        segment = OutputSegment(x1=5.0, y1=0.5, x2=6.0, y2=0.5, width=0.2, layer="F.Cu", net="N1")
        assert not _audit_elements([segment], [], 0.2, 0.2, pad, None, None)
        clear = OutputSegment(x1=0.0, y1=0.0, x2=1.0, y2=0.0, width=0.2, layer="F.Cu", net="N1")
        assert _audit_elements([clear], [], 0.2, 0.2, pad, None, None)


class TestRegion:
    def test_window_is_clipped_to_the_region(self, tmp_path):
        pcb = write_board(tmp_path, name="region")
        current = _current(pcb)
        region = (2.0, -3.0, 18.0, 3.0)
        plan = plan_tuning(pcb, TuneItem("N1", current + 3.0, 0.01, region=region), current)
        assert plan.added_mm == pytest.approx(3.0, abs=1e-6)
        for point in plan.points:
            assert region[0] - 1e-6 <= point[0] <= region[2] + 1e-6
            assert region[1] - 1e-6 <= point[1] <= region[3] + 1e-6

    def test_impossible_window_refuses(self, tmp_path):
        pcb = write_board(tmp_path, name="tiny_region")
        current = _current(pcb)
        with pytest.raises(MeanderRefused) as excinfo:
            plan_tuning(
                pcb,
                TuneItem("N1", current + 5.0, 0.01, region=(4.0, 1.0, 6.0, 2.0)),
                current,
            )
        assert excinfo.value.shortfall_mm == pytest.approx(5.0, abs=1e-6)


class TestImpossibleTarget:
    def test_shortfall_and_max_amplitude_reported(self, tmp_path):
        pcb = write_board(tmp_path, name="impossible")
        current = _current(pcb)
        with pytest.raises(MeanderRefused) as excinfo:
            plan_tuning(pcb, TuneItem("N1", current + 2000.0, 0.01), current)
        assert excinfo.value.reason == "insufficient amplitude"
        assert excinfo.value.max_amplitude_mm == pytest.approx(9.9, abs=0.01)
        # Window 19 mm, 0.8 mm per unit -> 23 units; each adds
        # 2*9.9 + (2*pi - 8)*0.2 mm at the measured amplitude ceiling.
        capacity = 23 * (2 * 9.9 + (2 * math.pi - 8) * 0.2)
        assert excinfo.value.shortfall_mm == pytest.approx(2000.0 - capacity, abs=0.01)


class TestApplyPlans:
    def test_removes_original_and_appends_exact_geometry(self, tmp_path):
        pcb = write_board(tmp_path, name="apply")
        current = _current(pcb)
        plan = plan_tuning(pcb, TuneItem("N1", current + 5.0, 0.01), current)
        data = load_pcb(pcb)
        stats = apply_plans(data, [plan])
        save_pcb(pcb, data)
        assert stats["removed"] == 1
        assert measure_net(pcb, "N1", pad_to_pad=False)["length_mm"] == pytest.approx(
            plan.achieved_mm, abs=1e-6
        )

    def test_missing_original_segment_is_an_error(self, tmp_path):
        pcb = write_board(tmp_path, name="missing")
        current = _current(pcb)
        plan = plan_tuning(pcb, TuneItem("N1", current + 5.0, 0.01), current)
        data = load_pcb(pcb)
        data = [
            item
            for item in data
            if not (isinstance(item, list) and item and str(item[0]) == "segment")
        ]
        with pytest.raises(MeanderError):
            apply_plans(data, [plan])


class TestStyleDistinctness:
    def test_round_uses_larger_fillet_than_trombone(self, tmp_path):
        pcb = write_board(tmp_path, name="styles")
        current = _current(pcb)
        trombone = plan_tuning(pcb, TuneItem("N1", current + 5.0, 0.01), current, style="trombone")
        round_plan = plan_tuning(pcb, TuneItem("N1", current + 5.0, 0.01), current, style="round")
        assert trombone.amplitude_mm != round_plan.amplitude_mm
        assert trombone.added_mm == pytest.approx(round_plan.added_mm, abs=1e-6)


class TestAddedDeltaGuard:
    def test_added_delta_subtracts_the_removed_copper(self, tmp_path):
        """Direct low-level check: added = new copper - replaced copper."""
        from kcaa.router.length import net_segments
        from kcaa.router.meander import (
            _fit_segment,
            _foreign_geometry,
            _measure_segment,
        )
        from kcaa.router.router import _default_clearance

        pcb = write_board(tmp_path, name="delta_guard")
        segment = net_segments(pcb, "N1")[0]
        foreign, outline = _foreign_geometry(pcb, "N1", None)
        clearance = _default_clearance(pcb, net="N1")
        fit = _measure_segment(
            segment,
            "trombone",
            None,
            0.0,
            segment.width,
            clearance,
            foreign,
            outline,
            None,
        )
        plan = _fit_segment(
            fit,
            5.0,
            0.01,
            "trombone",
            None,
            0.0,
            clearance,
            foreign,
            outline,
            None,
            None,
        )

        assert plan.added_mm == pytest.approx(5.0, abs=1e-6)
        assert _independent_added(plan) == pytest.approx(5.0, abs=1e-6)
