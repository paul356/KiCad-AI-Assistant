"""Tests for ``kcaa/router/layer_count_write.py`` — layer count presets."""

from pathlib import Path

import pytest
import sexpdata

from kcaa.router.layer_count_write import (
    DEFAULT_EPSILON_R,
    set_board_layer_count,
)
from kcaa.router.length import parse_stackup, read_stackup
from kcaa.utils.pcb_footprint_utils import iter_footprint_nodes
from kcaa.utils.pcb_sexp_utils import load_pcb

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


@pytest.mark.parametrize(
    "head",
    [
        "gr_line",
        "gr_arc",
        "gr_circle",
        "gr_rect",
        "gr_poly",
        "gr_curve",
        "gr_text",
        "gr_textbox",
        "dimension",
        "target",
        "rule_area",
    ],
)
def test_removal_guard_refuses_top_level_graphics_on_removed_layer(tmp_path, head):
    extra = f'\t({head}\n\t\t(layer "In1.Cu")\n\t\t(uuid "{head}-1")\n\t)\n'
    path = _write_board(tmp_path, 4, extra=extra, name=f"graphic_{head}")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert result["changed"] is False
    assert result["backup"] is None
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()
    conflict = next(item for item in result["conflicts"] if item["uuid"] == f"{head}-1")
    assert conflict["type"] == head
    assert conflict["head"] == head
    assert conflict["layer"] == "In1.Cu"


def test_removal_guard_refuses_footprint_on_removed_layer(tmp_path):
    extra = (
        '\t(footprint "Test:BAD"\n\t\t(layer "In1.Cu")\n\t\t(at 0 0)\n\t\t(uuid "fp-bad")\n\t)\n'
    )
    path = _write_board(tmp_path, 4, extra=extra, name="fp_bad_layer")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()
    conflict = next(item for item in result["conflicts"] if item["type"] == "footprint")
    assert conflict["head"] == "footprint"
    assert conflict["layer"] == "In1.Cu"
    assert conflict["uuid"] == "fp-bad"


@pytest.mark.parametrize(
    "head",
    ["fp_line", "fp_arc", "fp_circle", "fp_rect", "fp_poly", "fp_text", "fp_textbox"],
)
def test_removal_guard_refuses_footprint_child_on_removed_layer(tmp_path, head):
    extra = (
        '\t(footprint "Test:FPCHILD"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(uuid "fp-child-parent")\n'
        f"\t\t({head}\n"
        '\t\t\t(layer "In2.Cu")\n'
        f'\t\t\t(uuid "{head}-1")\n'
        "\t\t)\n"
        "\t)\n"
    )
    path = _write_board(tmp_path, 4, extra=extra, name=f"fp_child_{head}")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()
    conflict = next(item for item in result["conflicts"] if item["uuid"] == f"{head}-1")
    assert conflict["type"] == head
    assert conflict["head"] == head
    assert conflict["layer"] == "In2.Cu"
    assert conflict["parent_uuid"] == "fp-child-parent"


def test_removal_guard_ignores_non_copper_items(tmp_path):
    extra = (
        '\t(gr_text "SILK"\n'
        "\t\t(at 0 0)\n"
        '\t\t(layer "F.SilkS")\n'
        '\t\t(uuid "silk-gr")\n'
        "\t)\n"
        '\t(footprint "Test:NONCOPPER"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(uuid "fp-noncopper")\n'
        '\t\t(fp_text user "REF"\n'
        "\t\t\t(at 0 0)\n"
        '\t\t\t(layer "F.SilkS")\n'
        '\t\t\t(uuid "fp-silk")\n'
        "\t\t)\n"
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0 0)\n"
        "\t\t\t(size 0.5 0.5)\n"
        '\t\t\t(layers "F.Cu" "*.Mask")\n'
        "\t\t)\n"
        "\t)\n"
    )
    path = _write_board(tmp_path, 4, extra=extra, name="non_copper")

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is True
    assert result["changed"] is True
    assert result["removed_layer_names"] == ["In1.Cu", "In2.Cu"]


def test_removal_guard_refuses_arc_on_removed_layer(tmp_path):
    extra = (
        "\t(arc\n"
        "\t\t(start 0 0)\n"
        "\t\t(mid 1 1)\n"
        "\t\t(end 2 0)\n"
        "\t\t(width 0.25)\n"
        '\t\t(layer "In2.Cu")\n'
        '\t\t(net "N1")\n'
        '\t\t(uuid "arc-1")\n'
        "\t)\n"
    )
    path = _write_board(tmp_path, 4, extra=extra, name="arc_conflict")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert _read_bytes(path) == before
    conflict = next(item for item in result["conflicts"] if item["uuid"] == "arc-1")
    assert conflict["type"] == "arc"
    assert conflict["layer"] == "In2.Cu"
    assert conflict["net"] == "N1"


def test_removal_guard_refuses_pad_on_removed_layer(tmp_path):
    extra = (
        '\t(footprint "Test:PADBAD"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(uuid "fp-pad-parent")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0 0)\n"
        "\t\t\t(size 0.5 0.5)\n"
        '\t\t\t(layers "In1.Cu")\n'
        '\t\t\t(net "N1")\n'
        '\t\t\t(uuid "pad-in1")\n'
        "\t\t)\n"
        "\t)\n"
    )
    path = _write_board(tmp_path, 4, extra=extra, name="pad_conflict")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert _read_bytes(path) == before
    conflict = next(item for item in result["conflicts"] if item["uuid"] == "pad-in1")
    assert conflict["type"] == "pad"
    assert conflict["head"] == "pad"
    assert conflict["layer"] == "In1.Cu"
    assert conflict["net"] == "N1"
    assert conflict["parent_uuid"] == "fp-pad-parent"


def test_removal_guard_refuses_blind_buried_via_on_removed_layers(tmp_path):
    extra = (
        "\t(via\n"
        "\t\t(at 1 0)\n"
        "\t\t(size 0.6)\n"
        "\t\t(drill 0.3)\n"
        '\t\t(layers "In1.Cu" "In2.Cu")\n'
        '\t\t(net "N1")\n'
        '\t\t(uuid "via-blind-1")\n'
        "\t)\n"
    )
    path = _write_board(tmp_path, 4, extra=extra, name="blind_via")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert _read_bytes(path) == before
    conflict = next(item for item in result["conflicts"] if item["uuid"] == "via-blind-1")
    assert conflict["type"] == "via"
    assert conflict["layer"] == "In1.Cu"
    assert conflict["layers"] == ["In1.Cu", "In2.Cu"]


def test_removal_guard_refuses_wildcard_copper_zone(tmp_path):
    extra = '\t(zone\n\t\t(net "N1")\n\t\t(layer "*.Cu")\n\t\t(uuid "zone-star")\n\t)\n'
    path = _write_board(tmp_path, 4, extra=extra, name="zone_wildcard")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert _read_bytes(path) == before
    conflict = next(item for item in result["conflicts"] if item["uuid"] == "zone-star")
    assert conflict["type"] == "zone"
    assert conflict["layer"] == "In1.Cu"
    assert conflict["layers"] == ["In1.Cu", "In2.Cu"]
    assert conflict["layer_patterns"] == ["*.Cu"]


def test_removal_guard_allows_through_hole_wildcard_pads(tmp_path):
    extra = (
        '\t(footprint "Test:THT"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(uuid "fp-tht-parent")\n'
        '\t\t(pad "1" thru_hole circle (at 0 0) (size 1.2 1.2) (drill 0.6) '
        '(layers "*.Cu" "*.Mask") (net "N1") (uuid "pad-tht"))\n'
        "\t)\n"
    )
    path = _write_board(tmp_path, 4, name="tht", extra=extra)
    result = set_board_layer_count(path, 2, dry_run=False)
    assert result["success"] is True
    assert result["changed"] is True
    assert "conflicts" not in result
    assert [layer["name"] for layer in result["layers"]] == ["F.Cu", "B.Cu"]
    text = Path(path).read_text(encoding="utf-8")
    assert '"*.Cu"' in text


@pytest.mark.parametrize(
    ("current_count", "target_count", "removed_names"),
    [
        (4, 2, ["In1.Cu", "In2.Cu"]),
        (6, 4, ["In3.Cu", "In4.Cu"]),
    ],
)
def test_removal_guard_allows_fb_copper_for_inner_layer_removal(
    tmp_path, current_count, target_count, removed_names
):
    extra = (
        "\t(gr_line\n"
        "\t\t(start 1 1)\n"
        "\t\t(end 2 2)\n"
        "\t\t(stroke (width 0.1) (type default))\n"
        '\t\t(layer "F&B.Cu")\n'
        '\t\t(uuid "gr-fb")\n'
        "\t)\n"
        '\t(footprint "Test:FB"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(uuid "fp-fb")\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) '
        '(layers "F&B.Cu") (net "N1") (uuid "pad-fb"))\n'
        "\t)\n"
    )
    path = _write_board(tmp_path, current_count, extra=extra, name="fb_wildcard")
    before = _read_bytes(path)

    result = set_board_layer_count(path, target_count, dry_run=False)

    _assert_preset(path, target_count, result)
    assert result["removed_layer_names"] == removed_names
    assert "conflicts" not in result
    assert _read_bytes(path) != before
    text = Path(path).read_text(encoding="utf-8")
    assert text.count('"F&B.Cu"') == 2


def test_removal_guard_refuses_star_copper_wildcard_graphics(tmp_path):
    extra = (
        "\t(gr_line\n"
        "\t\t(start 1 1)\n"
        "\t\t(end 2 2)\n"
        "\t\t(stroke (width 0.1) (type default))\n"
        '\t\t(layer "*.Cu")\n'
        '\t\t(uuid "gr-star")\n'
        "\t)\n"
    )
    path = _write_board(tmp_path, 4, extra=extra, name="star_graphic")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert _read_bytes(path) == before
    conflict = next(item for item in result["conflicts"] if item["uuid"] == "gr-star")
    assert conflict["type"] == "gr_line"
    assert conflict["layer"] == "In1.Cu"
    assert conflict["layers"] == ["In1.Cu", "In2.Cu"]
    assert conflict["layer_patterns"] == ["*.Cu"]


def test_removal_guard_refuses_wildcard_copper_pad(tmp_path):
    extra = (
        '\t(footprint "Test:WILDCARD"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(uuid "fp-wildcard")\n'
        '\t\t(pad "1" thru_hole circle\n'
        "\t\t\t(at 0 0)\n"
        "\t\t\t(size 0.5 0.5)\n"
        '\t\t\t(layers "*.Cu" "*.Mask")\n'
        '\t\t\t(uuid "pad-wildcard")\n'
        "\t\t)\n"
        "\t)\n"
    )
    path = _write_board(tmp_path, 4, extra=extra, name="wildcard_pad")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert _read_bytes(path) == before
    conflict = next(item for item in result["conflicts"] if item["uuid"] == "pad-wildcard")
    assert conflict["type"] == "pad"
    assert conflict["layer"] == "In1.Cu"
    assert set(conflict["layers"]) == {"In1.Cu", "In2.Cu"}
    assert conflict["layer_patterns"] == ["*.Cu"]


def test_removal_guard_conservatively_refuses_unknown_copper_wildcard(tmp_path):
    extra = (
        '\t(footprint "Test:UNKNOWN"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(uuid "fp-unknown")\n'
        '\t\t(pad "1" smd rect (at 0 0) (size 0.5 0.5) '
        '(layers "X*.Cu") (net "N1") (uuid "pad-unknown"))\n'
        "\t)\n"
    )
    path = _write_board(tmp_path, 4, extra=extra, name="unknown_wildcard")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert _read_bytes(path) == before
    conflict = next(item for item in result["conflicts"] if item["uuid"] == "pad-unknown")
    assert conflict["type"] == "pad"
    assert conflict["layer"] == "In1.Cu"
    assert conflict["layers"] == ["In1.Cu", "In2.Cu"]
    assert conflict["layer_patterns"] == ["X*.Cu"]


def test_removal_guard_refuses_through_hole_pad_with_inner_only_wildcard(tmp_path):
    extra = (
        '\t(footprint "Test:THTINNER"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 0 0)\n"
        '\t\t(uuid "fp-tht-inner")\n'
        '\t\t(pad "1" thru_hole circle (at 0 0) (size 1.2 1.2) (drill 0.6) '
        '(layers "In*.Cu") (net "N1") (uuid "pad-tht-inner"))\n'
        "\t)\n"
    )
    path = _write_board(tmp_path, 4, extra=extra, name="tht_inner_wildcard")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert _read_bytes(path) == before
    conflict = next(item for item in result["conflicts"] if item["uuid"] == "pad-tht-inner")
    assert conflict["type"] == "pad"
    assert conflict["layer"] == "In1.Cu"
    assert conflict["layers"] == ["In1.Cu", "In2.Cu"]
    assert conflict["layer_patterns"] == ["In*.Cu"]


def test_removal_guard_refuses_top_level_layers_field(tmp_path):
    extra = '\t(rule_area\n\t\t(layers "In1.Cu" "In2.Cu")\n\t\t(uuid "rule-layers-1")\n\t)\n'
    path = _write_board(tmp_path, 4, extra=extra, name="rule_layers")
    before = _read_bytes(path)

    result = set_board_layer_count(path, 2, dry_run=False)

    assert result["success"] is False
    assert _read_bytes(path) == before
    conflict = next(item for item in result["conflicts"] if item["uuid"] == "rule-layers-1")
    assert conflict["type"] == "rule_area"
    assert conflict["layer"] == "In1.Cu"
    assert conflict["layers"] == ["In1.Cu", "In2.Cu"]


def test_missing_file_returns_structured_error(tmp_path):
    path = tmp_path / "missing.kicad_pcb"

    result = set_board_layer_count(str(path), 4, dry_run=False)

    assert result["success"] is False
    assert result["backup"] is None
    assert result["errors"][0]["type"] == "file_not_found"
    assert not path.exists()
    assert not Path(str(path) + ".bak").exists()


def _nest_footprint_inside_existing(path):
    text = Path(path).read_text(encoding="utf-8")
    tail = "\t)\n)\n"
    assert text.endswith(tail)
    nested = (
        '\t\t(footprint "Test:NESTED"\n'
        '\t\t\t(layer "F.Cu")\n'
        "\t\t\t(at 20 20)\n"
        '\t\t\t(pad "1" smd rect (at 20 20) (size 0.5 0.5) (layers "F.Cu"))\n'
        "\t\t)\n"
    )
    Path(path).write_text(text[: -len(tail)] + nested + tail, encoding="utf-8")
    return path


def test_nested_footprint_board_is_rejected_before_write(tmp_path):
    path = _nest_footprint_inside_existing(_write_board(tmp_path, 2, name="nested"))
    before = _read_bytes(path)

    result = set_board_layer_count(path, 4, dry_run=False)

    assert result["success"] is False
    assert result["errors"][0]["type"] == "parse_error"
    assert "nested" in result["errors"][0]["message"]
    assert result["changed"] is False
    assert result["backup"] is None
    assert result["backup_path"] is None
    assert _read_bytes(path) == before
    assert not Path(path + ".bak").exists()


def test_legacy_module_board_is_accepted_and_upgraded(tmp_path):
    path = _write_board(tmp_path, 2, name="legacy_module")
    text = Path(path).read_text(encoding="utf-8")
    legacy = text.replace('\t(footprint "Test:PAD"\n', '\t(module "Test:PAD"\n', 1)
    assert legacy != text
    Path(path).write_text(legacy, encoding="utf-8")

    result = set_board_layer_count(path, 4, dry_run=False)

    assert result["success"] is True, result
    after = Path(path).read_text(encoding="utf-8")
    assert '(module "Test:PAD"' in after
    assert '\t\t(4 "In1.Cu" power)\n' in after
    fps = list(iter_footprint_nodes(load_pcb(path)))
    assert len(fps) == 1
    assert str(fps[0][0]) == "footprint"
    assert fps[0][1] == "Test:PAD"


def test_malformed_sexp_returns_structured_error(tmp_path):
    path = tmp_path / "malformed.kicad_pcb"
    path.write_text("(kicad_pcb\n\t(layers\n", encoding="utf-8")
    before = _read_bytes(path)

    result = set_board_layer_count(str(path), 4, dry_run=False)

    assert result["success"] is False
    assert result["errors"][0]["type"] == "parse_error"
    assert _read_bytes(path) == before
    assert not Path(str(path) + ".bak").exists()


def test_non_utf8_file_returns_structured_error(tmp_path):
    path = tmp_path / "binary.kicad_pcb"
    data = b"\xff\xfe(kicad_pcb)\n"
    path.write_bytes(data)

    result = set_board_layer_count(str(path), 4, dry_run=False)

    assert result["success"] is False
    assert result["errors"][0]["type"] == "decode_error"
    assert _read_bytes(path) == data
    assert not Path(str(path) + ".bak").exists()


def test_missing_layers_table_returns_structured_error(tmp_path):
    path = tmp_path / "no_layers.kicad_pcb"
    path.write_text(
        '(kicad_pcb\n\t(version 20260206)\n\t(generator "pcbnew")\n)\n',
        encoding="utf-8",
    )
    before = _read_bytes(path)

    result = set_board_layer_count(str(path), 4, dry_run=False)

    assert result["success"] is False
    assert result["errors"][0]["type"] == "missing_layers"
    assert _read_bytes(path) == before
    assert not Path(str(path) + ".bak").exists()


def test_directory_path_returns_structured_error(tmp_path):
    directory = tmp_path / "board_dir"
    directory.mkdir()

    result = set_board_layer_count(str(directory), 4, dry_run=False)

    assert result["success"] is False
    assert result["backup"] is None
    assert result["errors"]
    assert isinstance(result["errors"][0], dict)
    assert result["errors"][0]["type"] == "file_not_found"
    assert result["errors"][0]["message"]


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
    assert result["added_layers"] == []
    assert result["removed_layers"] == []
    assert result["added_layer_names"] == []
    assert result["removed_layer_names"] == []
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
    assert result["removed_layer_names"] == []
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
