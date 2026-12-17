"""
Stackup layer records and stackup-derived transmission-line geometry.

Complements ``tests/unit/router/test_length.py`` (which pins the existing
``thickness``/``er`` behaviour and is deliberately left untouched): these
tests cover the additive ``Stackup.layers`` records and
:func:`kcaa.router.impedance.layer_geometry`.
"""

import pytest

from kcaa.router.impedance import DEFAULT_COPPER_MM, ImpedanceError, layer_geometry
from kcaa.router.length import DEFAULT_EPS_R, StackupLayer, parse_stackup, read_stackup

_LAYERS_2L = '\t\t(0 "F.Cu" signal)\n\t\t(31 "B.Cu" signal)\n'
_LAYERS_4L = (
    '\t\t(0 "F.Cu" signal)\n'
    '\t\t(1 "In1.Cu" power)\n'
    '\t\t(2 "In2.Cu" power)\n'
    '\t\t(31 "B.Cu" signal)\n'
)
_COPPER_2L = ["F.Cu", "B.Cu"]
_COPPER_4L = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]

_STACKUP_PLAIN_2L = (
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) '
    '(material "FR4") (epsilon_r 4.2))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
)
# A mask above the top copper is a declared cover: embedded microstrip.
_STACKUP_MASK_2L = (
    '\t\t\t(layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))\n'
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) (epsilon_r 4.2))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))\n'
)
# In1 sits between equal dielectrics (symmetric stripline, mixed er);
# In2 sits between 0.4 and 0.6 mm (asymmetric -> refused).
_STACKUP_4L = (
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "prepreg") (thickness 0.4) (epsilon_r 4.3))\n'
    '\t\t\t(layer "In1.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 2" (type "core") (thickness 0.4) (epsilon_r 4.5))\n'
    '\t\t\t(layer "In2.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 3" (type "prepreg") (thickness 0.6) (epsilon_r 4.3))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
)


def _write_board(tmp_path, *, name="board", copper_layers=_LAYERS_2L, stackup=None):
    """Write a minimal board with an optional ``(setup (stackup ...))`` block."""
    setup = f"\t(setup\n\t\t(stackup\n{stackup}\t\t)\n\t)\n" if stackup else ""
    text = (
        '(kicad_pcb\n\t(version 20260206)\n\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n\t(general\n\t\t(thickness 1.6)\n\t)\n'
        f"\t(layers\n{copper_layers}\t)\n{setup})\n"
    )
    path = tmp_path / f"{name}.kicad_pcb"
    path.write_text(text, encoding="utf-8")
    return str(path)


class TestStackupLayerRecords:
    def test_records_are_ordered_and_typed(self, tmp_path):
        path = _write_board(tmp_path, copper_layers=_LAYERS_4L, stackup=_STACKUP_4L)

        stackup = parse_stackup(path)

        assert [record.name for record in stackup.layers] == [
            "F.Cu",
            "dielectric 1",
            "In1.Cu",
            "dielectric 2",
            "In2.Cu",
            "dielectric 3",
            "B.Cu",
        ]
        assert [record.kind for record in stackup.layers] == [
            "copper",
            "prepreg",
            "copper",
            "core",
            "copper",
            "prepreg",
            "copper",
        ]
        assert [record.thickness_mm for record in stackup.layers] == [
            0.035,
            0.4,
            0.035,
            0.4,
            0.035,
            0.6,
            0.035,
        ]
        assert [record.epsilon_r for record in stackup.layers] == [
            None,
            4.3,
            None,
            4.5,
            None,
            4.3,
            None,
        ]
        assert all(isinstance(record, StackupLayer) for record in stackup.layers)

    def test_read_stackup_exposes_the_same_records(self, tmp_path):
        path = _write_board(tmp_path, stackup=_STACKUP_MASK_2L)

        reported = read_stackup(path)

        assert [layer["name"] for layer in reported["layers"]] == [
            "F.Mask",
            "F.Cu",
            "dielectric 1",
            "B.Cu",
            "B.Mask",
        ]
        assert reported["layers"][0] == {
            "name": "F.Mask",
            "kind": "Top Solder Mask",
            "thickness_mm": 0.01,
            "epsilon_r": None,
        }
        assert reported["layers"][1]["kind"] == "copper"
        assert reported["layers"][2]["epsilon_r"] == 4.2
        # The pre-existing keys keep their meaning: thickness sums copper and
        # core/prepreg records only, per copper layer er keeps the below/above
        # convention.
        assert reported["thickness_mm"] == pytest.approx(1.6)
        assert reported["layer_eps_r"]["F.Cu"] == pytest.approx(4.2)
        assert reported["layer_eps_r"]["B.Cu"] == pytest.approx(4.2)

    def test_board_without_stackup_has_no_records(self, tmp_path):
        path = _write_board(tmp_path)

        assert parse_stackup(path).layers == ()
        assert read_stackup(path)["layers"] == []


class TestLayerGeometry:
    def test_top_copper_is_microstrip_to_the_dielectric_below(self, tmp_path):
        path = _write_board(tmp_path, stackup=_STACKUP_PLAIN_2L)

        geometry = layer_geometry(parse_stackup(path), "F.Cu", copper_layers=_COPPER_2L)

        assert geometry.model == "microstrip_hj"
        assert geometry.h_mm == pytest.approx(1.53)
        assert geometry.er == pytest.approx(4.2)
        assert geometry.t_mm == pytest.approx(0.035)
        assert geometry.cover_mm is None
        assert geometry.b_mm is None
        assert geometry.geometry_source == "stackup"
        assert "reference_plane_assumed" in geometry.warnings

    def test_top_copper_with_mask_above_is_embedded(self, tmp_path):
        path = _write_board(tmp_path, stackup=_STACKUP_MASK_2L)

        geometry = layer_geometry(parse_stackup(path), "F.Cu", copper_layers=_COPPER_2L)

        assert geometry.model == "embedded_microstrip"
        assert geometry.h_mm == pytest.approx(1.53)
        assert geometry.cover_mm == pytest.approx(0.01)

    def test_bottom_copper_uses_the_dielectric_above_it(self, tmp_path):
        """Mirrors length.py's bottom-copper convention: substrate is above."""
        path = _write_board(tmp_path, copper_layers=_LAYERS_4L, stackup=_STACKUP_4L)

        geometry = layer_geometry(parse_stackup(path), "B.Cu", copper_layers=_COPPER_4L)

        assert geometry.model == "microstrip_hj"
        assert geometry.h_mm == pytest.approx(0.6)
        assert geometry.er == pytest.approx(4.3)
        assert geometry.cover_mm is None

    def test_inner_copper_is_a_symmetric_stripline(self, tmp_path):
        path = _write_board(tmp_path, copper_layers=_LAYERS_4L, stackup=_STACKUP_4L)

        geometry = layer_geometry(parse_stackup(path), "In1.Cu", copper_layers=_COPPER_4L)

        # b = h_above + t + h_below = 0.4 + 0.035 + 0.4
        assert geometry.model == "symmetric_stripline"
        assert geometry.b_mm == pytest.approx(0.835)
        assert geometry.h_mm is None
        assert geometry.cover_mm is None
        # er = (0.4*4.3 + 0.4*4.5) / 0.8 = 4.4
        assert geometry.er == pytest.approx(4.4)
        assert "asymmetric_er_averaged" in geometry.warnings

    def test_asymmetric_inner_copper_is_refused(self, tmp_path):
        path = _write_board(tmp_path, copper_layers=_LAYERS_4L, stackup=_STACKUP_4L)

        with pytest.raises(ImpedanceError) as excinfo:
            layer_geometry(parse_stackup(path), "In2.Cu", copper_layers=_COPPER_4L)

        assert "asymmetric_stripline_unsupported" in str(excinfo.value)

    def test_missing_copper_thickness_is_defaulted_and_flagged(self, tmp_path):
        stackup = (
            '\t\t\t(layer "F.Cu" (type "copper"))\n'
            '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) (epsilon_r 4.2))\n'
            '\t\t\t(layer "B.Cu" (type "copper"))\n'
        )
        path = _write_board(tmp_path, stackup=stackup)

        geometry = layer_geometry(parse_stackup(path), "F.Cu", copper_layers=_COPPER_2L)

        assert geometry.t_mm == pytest.approx(DEFAULT_COPPER_MM)
        assert "copper_thickness_defaulted" in geometry.warnings

    def test_missing_dielectric_er_is_defaulted_and_flagged(self, tmp_path):
        stackup = (
            '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
            '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53))\n'
            '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
        )
        path = _write_board(tmp_path, stackup=stackup)

        geometry = layer_geometry(parse_stackup(path), "F.Cu", copper_layers=_COPPER_2L)

        assert geometry.er == pytest.approx(DEFAULT_EPS_R)
        assert "eps_defaulted" in geometry.warnings

    def test_no_dielectric_between_coppers_is_refused(self, tmp_path):
        stackup = (
            '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
            '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
        )
        path = _write_board(tmp_path, stackup=stackup)

        with pytest.raises(ImpedanceError) as excinfo:
            layer_geometry(parse_stackup(path), "F.Cu", copper_layers=_COPPER_2L)

        assert "missing_substrate_height" in str(excinfo.value)

    def test_single_copper_stackup_needs_a_reference_plane(self, tmp_path):
        stackup = (
            '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
            '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) (epsilon_r 4.2))\n'
        )
        path = _write_board(tmp_path, stackup=stackup)

        with pytest.raises(ImpedanceError) as excinfo:
            layer_geometry(parse_stackup(path), "F.Cu", copper_layers=_COPPER_2L)

        assert "reference_plane_required" in str(excinfo.value)

    def test_unknown_layer_is_refused(self, tmp_path):
        path = _write_board(tmp_path, stackup=_STACKUP_PLAIN_2L)

        with pytest.raises(ImpedanceError):
            layer_geometry(parse_stackup(path), "In9.Cu", copper_layers=_COPPER_2L)

    def test_stackup_without_the_target_layer_is_refused(self, tmp_path):
        path = _write_board(tmp_path, copper_layers=_LAYERS_4L, stackup=_STACKUP_PLAIN_2L)

        with pytest.raises(ImpedanceError):
            layer_geometry(parse_stackup(path), "In1.Cu", copper_layers=_COPPER_4L)


class TestNoStackupDefaults:
    def test_two_layer_board_splits_the_thickness_and_flags_it(self, tmp_path):
        path = _write_board(tmp_path)

        geometry = layer_geometry(parse_stackup(path), "F.Cu", copper_layers=_COPPER_2L)

        assert geometry.model == "microstrip_hj"
        # 1.6 board - 2 * 0.035 copper
        assert geometry.h_mm == pytest.approx(1.53)
        assert geometry.er == pytest.approx(DEFAULT_EPS_R)
        assert geometry.t_mm == pytest.approx(DEFAULT_COPPER_MM)
        assert geometry.geometry_source == "default"
        assert "no_stackup_default_geometry" in geometry.warnings
        assert "copper_thickness_defaulted" in geometry.warnings
        assert "thickness_source_general" in geometry.warnings
        assert "eps_source_default" in geometry.warnings
        assert "reference_plane_assumed" not in geometry.warnings

    def test_four_layer_board_without_a_stackup_is_refused(self, tmp_path):
        path = _write_board(tmp_path, copper_layers=_LAYERS_4L)

        with pytest.raises(ImpedanceError) as excinfo:
            layer_geometry(parse_stackup(path), "In1.Cu", copper_layers=_COPPER_4L)

        assert "stackup_required_for_multilayer" in str(excinfo.value)
