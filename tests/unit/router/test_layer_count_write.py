"""Tests for ``kcaa/router/layer_count_write.py`` — layer count presets."""

from pathlib import Path

import pytest
import sexpdata

from kcaa.router.layer_count_write import (
    DEFAULT_EPSILON_R,
    set_board_layer_count,
)
from kcaa.router.length import parse_stackup, read_stackup

_PRESETS = {
    2: [(0, "F.Cu", "signal"), (2, "B.Cu", "signal")],
    4: [
        (0, "F.Cu", "signal"),
        (4, "In1.Cu", "power"),
        (6, "In2.Cu", "power"),
        (2, "B.Cu", "signal"),
    ],
    6: [
        (0, "F.Cu", "signal"),
        (4, "In1.Cu", "power"),
        (6, "In2.Cu", "signal"),
        (8, "In3.Cu", "signal"),
        (10, "In4.Cu", "power"),
        (2, "B.Cu", "signal"),
    ],
}

_STACKUP_2 = (
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) '
    '(material "FR4") (epsilon_r 4.2) (loss_tangent 0.02))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
)

_STACKUP_WITH_COVERS = (
    '\t\t\t(layer "F.SilkS" (type "Top Silk Screen"))\n'
    '\t\t\t(layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))\n'
    '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) '
    '(material "FR4") (epsilon_r 4.2) (loss_tangent 0.02))\n'
    '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    '\t\t\t(layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))\n'
    '\t\t\t(copper_finish "None")\n'
    "\t\t\t(dielectric_constraints no)\n"
)

_TAIL = (
    '\t(footprint "Test:PAD"\n'
    '\t\t(layer "F.Cu")\n'
    "\t\t(at 0 0)\n"
    '\t\t(pad "1" smd rect\n'
    "\t\t\t(at 0 0)\n"
    "\t\t\t(size 0.5 0.5)\n"
    '\t\t\t(layers "F.Cu")\n'
    '\t\t\t(net "N1")\n'
    "\t\t)\n"
    "\t)\n"
)


def _layer_lines(preset):
    return "".join(f'\t\t({lid} "{name}" {role})\n' for lid, name, role in preset)


def _write_board(
    tmp_path,
    layer_count,
    *,
    name="board",
    stackup=_STACKUP_2,
    include_setup=True,
    extra="",
):
    preset = _PRESETS[layer_count]
    layers = _layer_lines(preset) + (
        '\t\t(5 "F.SilkS" user "F.Silkscreen")\n\t\t(25 "Edge.Cuts" user)\n'
    )
    if not include_setup:
        setup = ""
    elif stackup is None:
        setup = "\t(setup\n\t\t(pad_to_mask_clearance 0)\n\t)\n"
    else:
        setup = f"\t(setup\n\t\t(stackup\n{stackup}\t\t)\n\t\t(pad_to_mask_clearance 0)\n\t)\n"
    text = (
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "pcbnew")\n'
        '\t(generator_version "10.0")\n'
        "\t(general\n"
        "\t\t(thickness 1.6)\n"
        "\t)\n"
        '\t(paper "A4")\n'
        "\t(layers\n"
        f"{layers}"
        "\t)\n"
        f"{setup}"
        f"{extra}"
        f"{_TAIL}"
        ")\n"
    )
    path = tmp_path / f"{name}.kicad_pcb"
    path.write_text(text, encoding="utf-8")
    return str(path)


def _read_bytes(path):
    return Path(path).read_bytes()


def _board_layer_table(path):
    tree = sexpdata.loads(Path(path).read_text(encoding="utf-8"))
    layers = next(item for item in tree if isinstance(item, list) and str(item[0]) == "layers")
    out = []
    for entry in layers[1:]:
        if not isinstance(entry, list) or len(entry) < 3:
            continue
        name = str(entry[1])
        if name.endswith(".Cu") and not name.startswith("*"):
            out.append((entry[0], name, str(entry[2])))
    return out


def _stackup_copper_names(path):
    return [
        record.name
        for record in parse_stackup(path).layers
        if record.kind == "copper" or record.name.endswith(".Cu")
    ]


def _stackup_dielectrics(path):
    return [
        record
        for record in parse_stackup(path).layers
        if record.kind in ("core", "prepreg", "dielectric") or record.name.startswith("dielectric")
    ]


def _assert_preset(path, layer_count, result):
    expected = _PRESETS[layer_count]
    assert result["success"] is True
    assert result["changed"] is True
    assert result["layer_count"] == layer_count
    assert [(layer["id"], layer["name"], layer["role"]) for layer in result["layers"]] == expected
    assert _board_layer_table(path) == expected
    assert _stackup_copper_names(path) == [name for _lid, name, _role in expected]
    assert len(_stackup_dielectrics(path)) == layer_count - 1
    reported = read_stackup(path)
    assert reported["thickness_source"] == "stackup"
    assert len(reported["layers"]) >= layer_count


def test_two_to_four_updates_layers_table_and_stackup(tmp_path):
    path = _write_board(tmp_path, 2)
    before = _read_bytes(path)

    result = set_board_layer_count(path, 4, dry_run=False)

    _assert_preset(path, 4, result)
    assert result["backup"] == path + ".bak"
    assert Path(result["backup"]).read_bytes() == before
    assert _read_bytes(path) != before


def test_two_to_six_updates_layers_table_and_stackup(tmp_path):
    path = _write_board(tmp_path, 2)

    result = set_board_layer_count(path, 6, dry_run=False)

    _assert_preset(path, 6, result)
    assert [record.name for record in _stackup_dielectrics(path)] == [
        "dielectric 1",
        "dielectric 2",
        "dielectric 3",
        "dielectric 4",
        "dielectric 5",
    ]


def test_four_to_six_updates_layers_table_and_stackup(tmp_path):
    path = _write_board(tmp_path, 4)

    result = set_board_layer_count(path, 6, dry_run=False)

    _assert_preset(path, 6, result)


def test_four_to_two_without_conflicts_updates_layers_table_and_stackup(tmp_path):
    path = _write_board(tmp_path, 4)

    result = set_board_layer_count(path, 2, dry_run=False)

    _assert_preset(path, 2, result)
    assert [record.name for record in _stackup_dielectrics(path)] == ["dielectric 1"]
    assert set(result["removed_layer_names"]) == {"In1.Cu", "In2.Cu"}
    assert result["added_layer_names"] == []


def test_board_without_stackup_gets_one_created(tmp_path):
    path = _write_board(tmp_path, 2, stackup=None, name="no_stackup")

    result = set_board_layer_count(path, 4, dry_run=False)

    _assert_preset(path, 4, result)
    assert "(stackup" in Path(path).read_text(encoding="utf-8")


def test_board_without_setup_gets_setup_and_stackup_created(tmp_path):
    path = _write_board(tmp_path, 2, stackup=None, include_setup=False, name="no_setup")

    result = set_board_layer_count(path, 4, dry_run=False)

    _assert_preset(path, 4, result)
    text = Path(path).read_text(encoding="utf-8")
    assert "\t(setup\n" in text
    assert "(stackup" in text


def test_existing_stackup_is_rewritten_in_place_preserving_other_records(tmp_path):
    path = _write_board(tmp_path, 2, stackup=_STACKUP_WITH_COVERS, name="with_stackup")
    text = Path(path).read_text(encoding="utf-8")

    result = set_board_layer_count(path, 6, dry_run=False)

    _assert_preset(path, 6, result)
    after = Path(path).read_text(encoding="utf-8")
    # Non-copper stackup records and the rest of the board are preserved.
    assert after.split("(stackup", 1)[0] == text.split("(stackup", 1)[0].replace(
        '(2 "B.Cu" signal)',
        '(4 "In1.Cu" power)\n\t\t(6 "In2.Cu" signal)\n'
        '\t\t(8 "In3.Cu" signal)\n\t\t(10 "In4.Cu" power)\n\t\t(2 "B.Cu" signal)',
    )
    assert '(layer "F.SilkS" (type "Top Silk Screen"))' in after
    assert '(layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))' in after
    assert '(layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))' in after
    assert '(copper_finish "None")' in after
    assert "(dielectric_constraints no)" in after
    assert after.endswith(_TAIL + ")\n")


def test_bytes_outside_the_edited_spans_are_unchanged(tmp_path):
    path = _write_board(tmp_path, 2, name="bytes")
    before = Path(path).read_text(encoding="utf-8")
    old_stackup_core = (
        '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '\t\t\t(layer "dielectric 1" (type "core") (thickness 1.53) '
        '(material "FR4") (epsilon_r 4.2) (loss_tangent 0.02))\n'
        '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    )
    new_stackup_core = (
        '\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '\t\t\t(layer "dielectric 1" (type "prepreg") (thickness 0.2) '
        '(material "FR4") (epsilon_r 4.5) (loss_tangent 0.02))\n'
        '\t\t\t(layer "In1.Cu" (type "copper") (thickness 0.035))\n'
        '\t\t\t(layer "dielectric 2" (type "core") (thickness 1.06) '
        '(material "FR4") (epsilon_r 4.5) (loss_tangent 0.02))\n'
        '\t\t\t(layer "In2.Cu" (type "copper") (thickness 0.035))\n'
        '\t\t\t(layer "dielectric 3" (type "prepreg") (thickness 0.2) '
        '(material "FR4") (epsilon_r 4.5) (loss_tangent 0.02))\n'
        '\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))\n'
    )
    expected = before.replace(
        '(2 "B.Cu" signal)',
        '(4 "In1.Cu" power)\n\t\t(6 "In2.Cu" power)\n\t\t(2 "B.Cu" signal)',
    ).replace(old_stackup_core, new_stackup_core)

    result = set_board_layer_count(path, 4, dry_run=False)

    assert result["success"] is True
    assert Path(path).read_text(encoding="utf-8") == expected


def test_removal_guard_refuses_and_lists_tracks_vias_and_zone_fills(tmp_path):
    extra = (
        "\t(segment\n"
        "\t\t(start 0 0)\n"
        "\t\t(end 1 0)\n"
        "\t\t(width 0.25)\n"
        '\t\t(layer "In1.Cu")\n'
        '\t\t(net "N1")\n'
        '\t\t(uuid "seg-1")\n'
        "\t)\n"
        "\t(via\n"
        "\t\t(at 1 0)\n"
        "\t\t(size 0.6)\n"
        "\t\t(drill 0.3)\n"
        '\t\t(layers "F.Cu" "In2.Cu")\n'
        '\t\t(net "N1")\n'
        '\t\t(uuid "via-1")\n'
        "\t)\n"
        "\t(zone\n"
        '\t\t(net "N1")\n'
        '\t\t(layer "In2.Cu")\n'
        "\t\t(filled_polygon\n"
        "\t\t\t(pts (xy 0 0) (xy 1 0) (xy 1 1))\n"
        '\t\t\t(layer "In2.Cu")\n'
        "\t\t)\n"
        "\t)\n"
    )
    path = _write_board(tmp_path, 4, extra=extra, name="conflict")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert result["changed"] is False
    assert result["backup"] is None
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()
    conflicts = result["conflicts"]
    assert {(item["type"], item["layer"]) for item in conflicts} >= {
        ("segment", "In1.Cu"),
        ("via", "In2.Cu"),
        ("zone", "In2.Cu"),
    }
    assert "In1.Cu" in result["error"]
    assert result["errors"]


def test_same_layer_count_is_a_noop_and_keeps_bytes_and_backup(tmp_path):
    path = _write_board(tmp_path, 4, name="noop")
    Path(path + ".bak").write_bytes(b"sentinel")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 4, dry_run=False)

    assert result["success"] is True
    assert result["changed"] is False
    assert result["dry_run"] is False
    assert result["backup"] is None
    assert result["errors"] == []
    assert _read_bytes(path) == before
    assert Path(path + ".bak").read_bytes() == b"sentinel"


def test_same_count_on_board_without_stackup_is_still_a_noop(tmp_path):
    path = _write_board(tmp_path, 2, stackup=None, name="noop_no_stackup")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is True
    assert result["changed"] is False
    assert _read_bytes(path) == before
    assert result["stackup"] == []


def test_dry_run_default_reports_changes_without_writing(tmp_path):
    path = _write_board(tmp_path, 2, name="dry")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 4, dielectric_thickness_mm=0.15, epsilon_r=4.3)

    assert result["success"] is True
    assert result["changed"] is True
    assert result["dry_run"] is True
    assert result["backup"] is None
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()
    assert [layer["name"] for layer in result["layers"]] == [
        "F.Cu",
        "In1.Cu",
        "In2.Cu",
        "B.Cu",
    ]
    assert set(result["added_layer_names"]) == {"In1.Cu", "In2.Cu"}
    dielectrics = [item for item in result["stackup"] if item["kind"] in ("core", "prepreg")]
    assert len(dielectrics) == 3
    assert all(item["thickness_mm"] == pytest.approx(0.15) for item in dielectrics)
    assert all(item["epsilon_r"] == pytest.approx(4.3) for item in dielectrics)


@pytest.mark.parametrize("layer_count", [0, 3, 5, 8, 31, True, "4", 4.0])
def test_invalid_layer_count_is_refused_without_touching_the_file(tmp_path, layer_count):
    path = _write_board(tmp_path, 2, name="invalid")
    before = _read_bytes(path)

    result = set_board_layer_count(path, layer_count, dry_run=False)

    assert result["success"] is False
    assert result["changed"] is False
    assert result["errors"]
    assert "layer_count" in result["error"]
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"dielectric_thickness_mm": 0}, "dielectric_thickness_mm"),
        ({"dielectric_thickness_mm": -1}, "dielectric_thickness_mm"),
        ({"dielectric_thickness_mm": float("nan")}, "dielectric_thickness_mm"),
        ({"epsilon_r": 0.5}, "epsilon_r"),
        ({"epsilon_r": float("inf")}, "epsilon_r"),
    ],
)
def test_invalid_dielectric_overrides_are_refused(tmp_path, kwargs, message):
    path = _write_board(tmp_path, 2, name="bad_value")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 4, dry_run=False, **kwargs)

    assert result["success"] is False
    assert message in result["error"]
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()


def test_overrides_are_written_to_every_dielectric(tmp_path):
    path = _write_board(tmp_path, 2, name="override")

    result = set_board_layer_count(
        path, 6, dielectric_thickness_mm=0.25, epsilon_r=4.8, dry_run=False
    )

    assert result["success"] is True
    dielectrics = _stackup_dielectrics(path)
    assert len(dielectrics) == 5
    for record in dielectrics:
        assert record.thickness_mm == pytest.approx(0.25)
        assert record.epsilon_r == pytest.approx(4.8)
    assert all(
        item["epsilon_r"] == pytest.approx(4.8)
        for item in result["stackup"]
        if item["kind"] in ("core", "prepreg")
    )


def test_default_epsilon_r_is_reported_and_matches_fr4_default(tmp_path):
    path = _write_board(tmp_path, 2, name="defaults")

    result = set_board_layer_count(path, 4, dry_run=False)

    assert pytest.approx(4.5) == DEFAULT_EPSILON_R
    dielectrics = [item for item in result["stackup"] if item["kind"] in ("core", "prepreg")]
    assert all(item["epsilon_r"] == pytest.approx(DEFAULT_EPSILON_R) for item in dielectrics)
