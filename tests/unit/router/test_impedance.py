"""
Known-answer and behaviour tests for :mod:`kcaa.router.impedance`.

Every expected number below is hardcoded from an independent source, never
computed by importing the module under test:

* microstrip (zero thickness) — planex2d published table (FEM-verified),
  reproduced by scikit-rf 2.3.0 ``MLine`` with the Qucs H-J transcription;
* microstrip (finite thickness) — scikit-rf 2.3.0 oracle, ``model=
  "hammerstadjensen"``, ``compatibility_mode="qucs"``, ``disp="none"``;
* stripline / embedded / differential — the closed forms of the taskbook
  (§2.2-§2.4), evaluated independently; the arithmetic is shown in a comment
  so a reviewer can hand-check it.
"""

import math

import pytest

from kcaa.router.impedance import (
    DEFAULT_COPPER_MM,
    ImpedanceError,
    ImpedanceResult,
    diff_microstrip,
    diff_stripline,
    embedded_microstrip,
    microstrip_hj,
    solve_gap_for_zdiff,
    solve_width_for_z0,
    solve_width_for_zdiff,
    symmetric_stripline,
)
from kcaa.router.length import PS_PER_MM


class TestMicrostripHammerstadJensenZeroThickness:
    """planex2d published table, er=4.4, h=1.6 mm, t=0 (tol +-0.05 ohm, +-0.0005 eps)."""

    @pytest.mark.parametrize(
        ("w_mm", "z0", "eps_eff"),
        [
            (0.5, 112.4238, 2.996269),
            (1.0, 87.4811, 3.081718),
            (2.0, 63.5033, 3.218684),
            (3.0, 50.6173, 3.325455),
            (4.0, 42.3081, 3.410556),
            (5.0, 36.4390, 3.480818),
        ],
    )
    def test_anchor(self, w_mm, z0, eps_eff):
        result = microstrip_hj(w_mm, 1.6, 4.4, 0.0)

        assert result.model == "microstrip_hj"
        assert result.z0_ohm == pytest.approx(z0, abs=0.05)
        assert result.eps_r_eff == pytest.approx(eps_eff, abs=0.0005)
        assert result.in_range is True
        assert result.warnings == ()
        assert result.zdiff_ohm is None
        assert result.gap_mm is None


class TestMicrostripHammerstadJensenThickness:
    """scikit-rf 2.3.0 oracle (tol +-0.01 ohm, +-1e-4 eps)."""

    @pytest.mark.parametrize(
        ("w_mm", "h_mm", "er", "t_mm", "z0", "eps_eff"),
        [
            (0.3, 0.2, 4.4, 0.035, 54.5324, 3.127973),
            (0.5, 0.2, 4.4, 0.035, 40.7140, 3.305489),
            (0.2, 0.1, 4.2, 0.018, 47.4674, 3.094504),
            (1.0, 0.8, 3.5, 0.035, 68.6614, 2.597343),
            (0.15, 0.1, 4.5, 0.035, 52.1802, 3.109883),
        ],
    )
    def test_anchor(self, w_mm, h_mm, er, t_mm, z0, eps_eff):
        result = microstrip_hj(w_mm, h_mm, er, t_mm)

        assert result.z0_ohm == pytest.approx(z0, abs=0.01)
        assert result.eps_r_eff == pytest.approx(eps_eff, abs=1e-4)
        assert result.geometry == {
            "w_mm": w_mm,
            "h_mm": h_mm,
            "er": er,
            "t_mm": t_mm,
        }

    def test_thick_copper_degradation_is_a_warning_not_a_refusal(self):
        """t/h = 0.35 is in the width range but far from thin copper."""
        result = microstrip_hj(0.15, 0.1, 4.5, 0.035)

        assert result.z0_ohm == pytest.approx(52.1802, abs=0.01)
        assert result.in_range is True
        assert "thickness_correction_accuracy_degraded" in result.warnings


class TestSymmetricStripline:
    """IPC-2141A, Z0 = 60/sqrt(er) ln(4b/(0.67 pi (0.8w + t))); tol +-0.01 ohm."""

    @pytest.mark.parametrize(
        ("w_mm", "b_mm", "er", "t_mm", "z0"),
        [
            # 100nf mil worked example (published 57.2 +-0.3):
            # w=5 mil, b=20 mil, t=1.378 mil; ln(4*0.508/(0.67 pi (0.8*0.127+0.035001)))
            (0.127, 0.508, 4.2, 0.035001, 57.2499),
            # 60/sqrt(4.2) ln(2.4/(0.67 pi * 0.155)) = 29.277 * 1.9957
            (0.15, 0.6, 4.2, 0.035, 58.4236),
            # 60/sqrt(4.5) ln(2.0/(0.67 pi * 0.114)) = 28.284 * 2.1206
            (0.12, 0.5, 4.5, 0.018, 59.9754),
            # 60/sqrt(3.8) ln(3.2/(0.67 pi * 0.195)) = 30.779 * 2.0537
            (0.2, 0.8, 3.8, 0.035, 63.2101),
        ],
    )
    def test_anchor(self, w_mm, b_mm, er, t_mm, z0):
        result = symmetric_stripline(w_mm, b_mm, er, t_mm)

        assert result.model == "symmetric_stripline"
        assert result.z0_ohm == pytest.approx(z0, abs=0.01)
        assert result.eps_r_eff == er  # homogeneous dielectric, exactly
        assert result.in_range is True
        assert result.geometry["b_mm"] == pytest.approx(b_mm)


class TestEmbeddedMicrostrip:
    """IPC-2141A 4.2.3 locked reading; tol +-0.01 ohm, +-1e-4 eps."""

    @pytest.mark.parametrize(
        ("w_mm", "h_mm", "cover_mm", "er", "t_mm", "z0", "eps_eff"),
        [
            # hp = 0.25: eps = 4.4(1-exp(-1.55*1.25)) = 3.76612;
            # 60/sqrt(3.76612) ln(5.98*0.2/(0.8*0.3+0.035)) = 30.923 * 1.4697
            (0.3, 0.2, 0.05, 4.4, 0.035, 45.4477, 3.76612),
            # hp = 0.4: eps = 4.4(1-exp(-3.1)) = 4.201784
            (0.3, 0.2, 0.2, 4.4, 0.035, 43.0271, 4.201784),
            # hp = 1.0: eps = 4.2(1-exp(-5.1667)) = 4.176045
            (0.5, 0.3, 0.7, 4.2, 0.035, 41.6001, 4.176045),
        ],
    )
    def test_anchor(self, w_mm, h_mm, cover_mm, er, t_mm, z0, eps_eff):
        result = embedded_microstrip(w_mm, h_mm, cover_mm, er, t_mm)

        assert result.model == "embedded_microstrip"
        assert result.z0_ohm == pytest.approx(z0, abs=0.01)
        assert result.eps_r_eff == pytest.approx(eps_eff, abs=1e-4)
        assert result.in_range is True
        assert "no_cover_use_bare_microstrip" not in result.warnings
        assert result.geometry["cover_mm"] == pytest.approx(cover_mm)


class TestDifferentialMicrostrip:
    """Zdiff = 2 Z0 (1 - 0.48 exp(-0.96 s/h)); tol +-0.02 ohm."""

    @pytest.mark.parametrize(
        ("gap_mm", "zdiff"),
        [
            # 2*54.5324*(1-0.48 exp(-0.48)) = 109.0648 * 0.70298
            (0.1, 76.6708),
            # 109.0648*(1-0.48 exp(-0.96)) = 109.0648 * 0.81624
            (0.2, 89.0199),
            # 109.0648*(1-0.48 exp(-1.44)) = 109.0648 * 0.88648
            (0.3, 96.6614),
        ],
    )
    def test_anchor(self, gap_mm, zdiff):
        result = diff_microstrip(0.3, 0.2, gap_mm, 4.4, 0.035)

        assert result.model == "diff_microstrip"
        assert result.zdiff_ohm == pytest.approx(zdiff, abs=0.02)
        assert result.z0_ohm == pytest.approx(54.5324, abs=0.01)
        assert result.eps_r_eff == pytest.approx(3.127973, abs=1e-4)
        assert result.gap_mm == pytest.approx(gap_mm)
        assert result.in_range is True


class TestDifferentialStripline:
    """Zdiff = 2 Z0 (1 - 0.374 exp(-2.9 s/b)); tol +-0.02 ohm."""

    @pytest.mark.parametrize(
        ("gap_mm", "zdiff"),
        [
            # 2*58.4236*(1-0.374 exp(-0.725)) = 116.8472 * 0.81882
            (0.15, 95.6818),
            # 116.8472*(1-0.374 exp(-1.45)) = 116.8472 * 0.91225
            (0.3, 106.5963),
            # 116.8472*(1-0.374 exp(-2.9)) = 116.8472 * 0.97934
            (0.6, 114.4427),
        ],
    )
    def test_anchor(self, gap_mm, zdiff):
        result = diff_stripline(0.15, 0.6, gap_mm, 4.2, 0.035)

        assert result.model == "diff_stripline"
        assert result.zdiff_ohm == pytest.approx(zdiff, abs=0.02)
        assert result.eps_r_eff == 4.2
        assert result.in_range is True


class TestBehaviour:
    def test_wider_trace_lowers_microstrip_z0(self):
        widths = [0.2, 0.4, 0.8, 1.6, 3.2]
        impedances = [microstrip_hj(w, 0.8, 4.4, 0.035).z0_ohm for w in widths]

        assert impedances == sorted(impedances, reverse=True)
        assert len(set(impedances)) == len(impedances)

    def test_tighter_gap_lowers_zdiff(self):
        gaps = [0.3, 0.2, 0.15, 0.1]
        impedances = [diff_microstrip(0.3, 0.2, gap, 4.4, 0.035).zdiff_ohm for gap in gaps]

        assert impedances == sorted(impedances, reverse=True)

    def test_thinner_copper_approaches_the_zero_thickness_model(self):
        """t -> 0 must reproduce the zero-thickness form (+-1e-6 ohm)."""
        zero = microstrip_hj(0.3, 0.2, 4.4, 0.0)
        thin = microstrip_hj(0.3, 0.2, 4.4, 1e-9)

        assert thin.z0_ohm == pytest.approx(zero.z0_ohm, abs=1e-6)
        assert thin.eps_r_eff == pytest.approx(zero.eps_r_eff, abs=1e-6)

    def test_large_gap_approaches_twice_the_single_ended_impedance(self):
        result = diff_microstrip(0.3, 0.2, 100.0, 4.4, 0.035)

        assert result.zdiff_ohm == pytest.approx(2 * result.z0_ohm, rel=0.005)
        # 100 mm >> 3h, so the pair fit range is reported as violated.
        assert result.in_range is False
        assert "s_over_h_out_of_range" in result.warnings

    def test_thick_cover_approaches_the_bulk_permittivity(self):
        thin = embedded_microstrip(0.3, 0.2, 0.05, 4.4, 0.035)
        thick = embedded_microstrip(0.3, 0.2, 2.0, 4.4, 0.035)

        assert thick.eps_r_eff == pytest.approx(4.4, rel=0.01)
        assert thick.eps_r_eff > thin.eps_r_eff
        assert thick.z0_ohm < thin.z0_ohm

    def test_delay_uses_the_reported_effective_permittivity(self):
        results = [
            microstrip_hj(0.3, 0.2, 4.4, 0.035),
            symmetric_stripline(0.15, 0.6, 4.2, 0.035),
            embedded_microstrip(0.3, 0.2, 0.05, 4.4, 0.035),
        ]

        for result in results:
            expected = PS_PER_MM * math.sqrt(result.eps_r_eff)
            assert result.delay_ps_per_mm == pytest.approx(expected, abs=1e-6)

    def test_validity_reports_the_model_fit_range(self):
        result = microstrip_hj(0.3, 0.2, 4.4, 0.035)

        assert result.validity == {"w_over_h": [0.1, 100.0], "er": [1.0, 128.0]}
        assert isinstance(result, ImpedanceResult)


class TestValidityPolicy:
    def test_out_of_fit_range_returns_a_number_but_says_so(self):
        # w/h = 200, far past the 0.1..100 fit range.
        result = microstrip_hj(320.0, 1.6, 4.4, 0.0)

        assert result.in_range is False
        assert "w_over_h_out_of_range" in result.warnings
        assert result.z0_ohm > 0

    def test_out_of_fit_permittivity_is_reported(self):
        with pytest.raises(ImpedanceError):
            microstrip_hj(1.0, 1.6, 0.9, 0.0)

        wide_er = symmetric_stripline(0.15, 0.6, 20.0, 0.035)
        assert wide_er.in_range is False
        assert "er_out_of_range" in wide_er.warnings

    def test_reported_er_bound_is_the_enforced_one(self):
        """validity says er <= 128 and in_range agrees (no off-by-one at 128)."""
        result = microstrip_hj(0.5, 1.0, 128.0, 0.0)

        assert result.validity["er"] == [1.0, 128.0]
        assert result.in_range is True
        assert "er_out_of_range" not in result.warnings

    def test_zero_cover_warns_to_prefer_bare_microstrip(self):
        result = embedded_microstrip(0.3, 0.2, 0.0, 4.4, 0.035)

        assert "no_cover_use_bare_microstrip" in result.warnings
        assert result.in_range is True

    def test_thick_stripline_copper_is_reported(self):
        # t/b = 0.35 > 0.25 while w/(b-t) = 0.154 stays in the width range.
        result = symmetric_stripline(0.01, 0.1, 4.2, 0.035)

        assert result.in_range is False
        assert "t_over_b_out_of_range" in result.warnings

    @pytest.mark.parametrize(
        "call",
        [
            lambda: microstrip_hj(0.0, 1.6, 4.4),
            lambda: microstrip_hj(1.0, 0.0, 4.4),
            lambda: microstrip_hj(1.0, 1.6, 0.5),
            lambda: microstrip_hj(1.0, 1.6, 4.4, -0.035),
            lambda: symmetric_stripline(0.0, 0.6, 4.2, 0.035),
            lambda: symmetric_stripline(0.15, 0.0, 4.2, 0.035),
            lambda: symmetric_stripline(0.15, 0.03, 4.2, 0.035),
            lambda: symmetric_stripline(0.15, 0.035, 4.2, 0.035),
            lambda: embedded_microstrip(0.3, 0.2, -0.01, 4.4, 0.035),
            lambda: embedded_microstrip(0.3, 0.0, 0.05, 4.4, 0.035),
            lambda: diff_microstrip(0.3, 0.2, 0.0, 4.4, 0.035),
            lambda: diff_stripline(0.15, 0.6, -0.1, 4.2, 0.035),
        ],
    )
    def test_physical_domain_violation_raises(self, call):
        with pytest.raises(ImpedanceError):
            call()


class TestSolveWidthForZ0:
    def _geometry(self, **extra):
        geometry = {"model": "microstrip_hj", "h_mm": 1.6, "er": 4.4, "t_mm": 0.0}
        geometry.update(extra)
        return geometry

    def test_round_trip_50_ohm(self):
        result = solve_width_for_z0(50.0, geometry=self._geometry(), w_min_mm=0.1, w_max_mm=10.0)

        assert result.solved is True
        assert result.reason is None
        assert result.solved_gap_mm is None
        assert result.solved_width_mm is not None
        assert abs(result.residual_ohm) <= 1e-4
        assert result.achieved_ohm == pytest.approx(50.0, abs=1e-4)
        recomputed = microstrip_hj(result.solved_width_mm, 1.6, 4.4, 0.0)
        assert recomputed.z0_ohm == pytest.approx(50.0, abs=1e-3)
        assert result.iterations > 0

    def test_round_trip_50_ohm_stripline(self):
        geometry = {"model": "symmetric_stripline", "b_mm": 0.835, "er": 4.4, "t_mm": 0.035}
        result = solve_width_for_z0(60.0, geometry=geometry, w_min_mm=0.05, w_max_mm=0.5)

        assert result.solved is True
        assert result.achieved_ohm == pytest.approx(60.0, abs=1e-4)
        recomputed = symmetric_stripline(result.solved_width_mm, 0.835, 4.4, 0.035)
        assert recomputed.z0_ohm == pytest.approx(60.0, abs=1e-3)
        assert recomputed.in_range is True

    def test_upper_fit_bound_stops_the_search(self):
        """A target below Z(100h) is unreachable, not solved at 1000h.

        Widening the bracket to 1000h (a mutant) would make this target
        reachable and return a width far outside the model.
        """
        # Z(160 mm) = 1.7431 ohm is the lowest impedance 100h = 160 mm can
        # produce; Z(320 mm) = 0.8832 ohm lies below it.
        result = solve_width_for_z0(
            0.8832, geometry=self._geometry(), w_min_mm=0.01, w_max_mm=1000.0
        )

        assert result.solved is False
        assert result.reason == "unreachable"
        assert result.reachable_ohm[0] == pytest.approx(1.7431, abs=1e-3)

    def test_stripline_upper_fit_bound_stops_the_search(self):
        """w/(b-t) < 0.35: a lower target must not be solved at 1.0*(b-t)."""
        geometry = {"model": "symmetric_stripline", "b_mm": 0.3, "er": 4.4, "t_mm": 0.015}
        # The widest in-range trace (w = 0.35*(b-t) = 0.09975) bottoms out at
        # 51.3169 ohm; 40 ohm would need w = 0.19 mm, ratio 0.67 (out of range).
        result = solve_width_for_z0(40.0, geometry=geometry, w_min_mm=0.01, w_max_mm=1.0)

        assert result.solved is False
        assert result.reason == "unreachable"
        assert result.reachable_ohm[0] == pytest.approx(51.3169, abs=1e-3)

    @pytest.mark.parametrize(
        ("b_mm", "t_mm", "target"),
        [
            # 0.35*(0.3-0.015) = 0.09975 needs the floored grid (round(...,6)
            # would land on 0.09975 = exactly w/(b-t) = 0.35).
            (0.3, 0.015, 51.31693283460321),  # Z at w = 0.09975, er 4.4
            # 0.35*(0.8-0.035) = 0.26775 is exactly representable on the 1e-6
            # grid, so the floor is exercised on a grid-exact bound too.
            (0.8, 0.035, 51.72719468692534),  # Z at w = 0.26775, er 4.4
        ],
    )
    def test_solve_at_the_fit_boundary_returns_an_in_range_width(self, b_mm, t_mm, target):
        """The widest answer stays strictly inside the fit range, on the grid.

        The reported width must be a 1e-6 mm grid point (the old clamp returned
        the bracket end, an off-grid float) and strictly below the ratio bound.
        """
        geometry = {"model": "symmetric_stripline", "b_mm": b_mm, "er": 4.4, "t_mm": t_mm}
        result = solve_width_for_z0(
            target, geometry=geometry, w_min_mm=0.01, w_max_mm=1.0, tol_ohm=1e-9
        )

        assert result.solved_width_mm is not None
        assert result.solved_width_mm == round(result.solved_width_mm, 6)
        assert result.solved_width_mm / (b_mm - t_mm) < 0.35
        assert symmetric_stripline(result.solved_width_mm, b_mm, 4.4, t_mm).in_range is True
        assert result.solved or result.reason is not None

    def test_width_bracket_ends_are_strictly_inside_the_fit_range(self):
        """The bracket itself is pinned, not only the reported grid point.

        ``_width_bounds`` must step the fit-range *ratio* before scaling: for
        ``b-t = 0.285`` and ``b-t = 0.765`` the raw ``0.35*(b-t)`` product
        recomputes to exactly 0.35, which the strict stripline bound rejects.
        ``_quantize`` independently keeps the *reported* width inside, so an
        end-to-end solve cannot see this branch — hence the direct check.
        """
        from kcaa.router.impedance import _width_bounds

        stripline = [
            (0.3, 0.015, 0.285),
            (0.8, 0.035, 0.765),
        ]
        for b_mm, t_mm, scale in stripline:
            geometry = {"model": "symmetric_stripline", "b_mm": b_mm, "er": 4.4, "t_mm": t_mm}
            low, high = _width_bounds("symmetric_stripline", geometry)
            assert high / scale < 0.35
            assert low > 0

        micro = {"model": "microstrip_hj", "h_mm": 1.6, "er": 4.4, "t_mm": 0.0}
        low, high = _width_bounds("microstrip_hj", micro)
        assert low / 1.6 > 0.1
        assert high / 1.6 < 100.0

        embedded = {
            "model": "embedded_microstrip",
            "h_mm": 0.2,
            "cover_mm": 0.05,
            "er": 4.4,
            "t_mm": 0.0,
        }
        low, high = _width_bounds("embedded_microstrip", embedded)
        assert low / 0.2 > 0.1
        assert high / 0.2 < 2.0

    def test_microstrip_solve_at_the_fit_boundary_is_in_range(self):
        geometry = self._geometry()
        # Z(100h = 160 mm) = 1.7431 ohm: the widest point of the range.
        result = solve_width_for_z0(1.7432, geometry=geometry, w_min_mm=0.01, w_max_mm=1000.0)

        assert result.solved_width_mm is not None
        assert result.solved_width_mm / 1.6 < 100.0
        assert microstrip_hj(result.solved_width_mm, 1.6, 4.4, 0.0).in_range is True

    def test_target_outside_the_reachable_span_is_unreachable(self):
        # w=0.16 mm (the 0.1h bracket end) tops out at 153.95 ohm.
        result = solve_width_for_z0(170.0, geometry=self._geometry(), w_min_mm=0.01, w_max_mm=10.0)

        assert result.solved is False
        assert result.reason == "unreachable"
        assert result.solved_width_mm is None
        assert result.reachable_ohm is not None
        low_x, high_x = result.reachable_ohm
        assert low_x == pytest.approx(21.7522, abs=0.01)  # Z at w_max
        assert high_x == pytest.approx(153.9470, abs=0.01)  # Z at w_min (0.1h)

    @pytest.mark.parametrize(
        "geometry",
        [
            {"model": "microstrip_hj", "h_mm": 0.0, "er": 4.4, "t_mm": 0.0},
            {"model": "microstrip_hj", "h_mm": -0.2, "er": 4.4, "t_mm": 0.0},
            {"model": "embedded_microstrip", "h_mm": 0.0, "cover_mm": 0.05, "er": 4.4, "t_mm": 0.0},
            {
                "model": "embedded_microstrip",
                "h_mm": -0.2,
                "cover_mm": 0.05,
                "er": 4.4,
                "t_mm": 0.0,
            },
            {"model": "symmetric_stripline", "b_mm": 0.0, "er": 4.4, "t_mm": 0.0},
            {"model": "symmetric_stripline", "b_mm": -0.5, "er": 4.4, "t_mm": 0.0},
        ],
    )
    def test_non_positive_substrate_is_a_structured_failure(self, geometry):
        """h <= 0 / b <= 0 is a physical-domain violation, not a ZeroDivisionError."""
        result = solve_width_for_z0(50.0, geometry=geometry, w_min_mm=0.1, w_max_mm=10.0)

        assert result.solved is False
        assert result.reason == "invalid_constraints"
        assert result.solved_width_mm is None

    def test_non_positive_substrate_is_refused_by_the_pair_solvers(self):
        flat = {"model": "microstrip_hj", "h_mm": 0.0, "er": 4.4, "t_mm": 0.0}

        gap = solve_gap_for_zdiff(90.0, geometry=flat, w_mm=0.3, gap_min_mm=0.05, gap_max_mm=5.0)
        width = solve_width_for_zdiff(90.0, geometry=flat, gap_mm=0.2, w_min_mm=0.05, w_max_mm=5.0)

        assert (gap.solved, gap.reason) == (False, "invalid_constraints")
        assert (width.solved, width.reason) == (False, "invalid_constraints")

    def test_empty_bracket_is_invalid_constraints(self):
        result = solve_width_for_z0(50.0, geometry=self._geometry(), w_min_mm=5.0, w_max_mm=1.0)

        assert result.solved is False
        assert result.reason == "invalid_constraints"
        assert result.reachable_ohm is None

    def test_model_fit_range_failure_is_invalid_constraints(self):
        geometry = self._geometry(er=0.5)

        result = solve_width_for_z0(50.0, geometry=geometry, w_min_mm=0.1, w_max_mm=10.0)

        assert result.solved is False
        assert result.reason == "invalid_constraints"


class TestSolveToleranceReporting:
    def test_grid_limited_answer_carries_a_reason(self):
        """h=0.1 mm moves ~200 ohm/mm, so the 1e-6 grid cannot meet 1e-4 ohm."""
        geometry = {"model": "microstrip_hj", "h_mm": 0.1, "er": 4.2, "t_mm": 0.035}
        result = solve_width_for_z0(60.0, geometry=geometry, w_min_mm=0.05, w_max_mm=5.0)

        assert result.solved is False
        assert result.reason == "tolerance_not_met"
        # The closest grid point and its accuracy are still reported.
        assert result.solved_width_mm == pytest.approx(0.118955, abs=1e-6)
        assert result.achieved_ohm == pytest.approx(60.0, abs=1e-2)
        assert result.residual_ohm is not None
        assert abs(result.residual_ohm) > 1e-4

    def test_unsolved_results_always_carry_a_reason(self):
        micro = {"model": "microstrip_hj", "h_mm": 1.6, "er": 4.4, "t_mm": 0.0}
        thin = {"model": "microstrip_hj", "h_mm": 0.1, "er": 4.2, "t_mm": 0.035}
        results = [
            solve_width_for_z0(5.0, geometry=micro, w_min_mm=0.1, w_max_mm=10.0),
            solve_width_for_z0(60.0, geometry=thin, w_min_mm=0.05, w_max_mm=5.0),
            solve_width_for_z0(
                50.0,
                geometry={"model": "microstrip_hj", "h_mm": 0.0, "er": 4.4, "t_mm": 0.0},
                w_min_mm=0.1,
                w_max_mm=10.0,
            ),
        ]

        assert [result.solved for result in results] == [False, False, False]
        assert [result.reason for result in results] == [
            "unreachable",
            "tolerance_not_met",
            "invalid_constraints",
        ]


class TestSolveDifferential:
    def test_gap_round_trip_90_ohm(self):
        geometry = {"model": "microstrip_hj", "h_mm": 0.2, "er": 4.4, "t_mm": 0.035}
        result = solve_gap_for_zdiff(
            90.0,
            geometry=geometry,
            w_mm=0.3,
            gap_min_mm=0.05,
            gap_max_mm=5.0,
        )

        assert result.solved is True
        assert result.solved_width_mm is None
        assert result.solved_gap_mm == pytest.approx(0.210443, abs=1e-5)
        recomputed = diff_microstrip(0.3, 0.2, result.solved_gap_mm, 4.4, 0.035)
        assert recomputed.zdiff_ohm == pytest.approx(90.0, abs=1e-3)

    def test_width_round_trip_at_fixed_gap(self):
        geometry = {"model": "microstrip_hj", "h_mm": 0.2, "er": 4.4, "t_mm": 0.035}
        result = solve_width_for_zdiff(
            90.0,
            geometry=geometry,
            gap_mm=0.2,
            w_min_mm=0.05,
            w_max_mm=5.0,
        )

        assert result.solved is True
        assert result.solved_width_mm == pytest.approx(0.293738, abs=1e-5)
        recomputed = diff_microstrip(0.293738, 0.2, 0.2, 4.4, 0.035)
        assert recomputed.zdiff_ohm == pytest.approx(90.0, abs=1e-3)

    def test_unreachable_pair_target_reports_the_span(self):
        geometry = {"model": "microstrip_hj", "h_mm": 0.2, "er": 4.4, "t_mm": 0.035}

        result = solve_gap_for_zdiff(
            150.0, geometry=geometry, w_mm=0.3, gap_min_mm=0.05, gap_max_mm=5.0
        )

        assert result.solved is False
        assert result.reason == "unreachable"
        # The bracket is [gap_min=0.05, s/h=3 -> 0.6]: Zdiff 67.8840 .. 106.1261.
        assert result.reachable_ohm[0] == pytest.approx(106.1261, abs=1e-3)
        assert result.reachable_ohm[1] == pytest.approx(67.8840, abs=1e-3)

    def test_fixed_width_outside_the_fit_range_is_invalid(self):
        geometry = {"model": "microstrip_hj", "h_mm": 0.2, "er": 4.4, "t_mm": 0.035}

        result = solve_gap_for_zdiff(
            90.0, geometry=geometry, w_mm=0.001, gap_min_mm=0.05, gap_max_mm=5.0
        )

        assert result.solved is False
        assert result.reason == "invalid_constraints"

    def test_embedded_pair_solving_is_refused(self):
        geometry = {
            "model": "embedded_microstrip",
            "h_mm": 0.2,
            "cover_mm": 0.05,
            "er": 4.4,
            "t_mm": 0.035,
        }

        result = solve_gap_for_zdiff(
            90.0, geometry=geometry, w_mm=0.3, gap_min_mm=0.05, gap_max_mm=5.0
        )

        assert result.solved is False
        assert result.reason == "invalid_constraints"


def test_default_copper_thickness_is_one_ounce():
    assert DEFAULT_COPPER_MM == 0.035
