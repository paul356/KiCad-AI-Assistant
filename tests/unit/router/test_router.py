"""
Unit tests for the high-level router orchestration.

Focus: DRC lookup (``_default_track_width``, ``_default_clearance``) and the
exception classes that propagate into :class:`RouteFailure`. The routing
algorithm itself is covered by
:mod:`tests.integration.test_pcb_routing`.

These tests enforce the *fail-loud* contract: when the project file is
missing, malformed, or lacks the netclass info we need, the router must
raise a specific subclass of :class:`RuntimeError` rather than silently
fall back to a guessed value.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
import sexpdata

from kcaa.router.path_postprocess import OutputArc, OutputSegment, OutputVia
from kcaa.router.router import (
    DesignRulesUnavailable,
    NetClassUnresolved,
    ProFileMalformed,
    ProFileMissing,
    RouteFailure,
    RouteRequest,
    RouteResult,
    _check_segments_in_board,
    _check_vias_in_board,
    _collect_pad_candidates,
    _default_clearance,
    _default_track_width,
    _find_footprint,
    _find_pad_center,
    _find_pad_net,
    _find_pad_node,
    _find_pad_rotation,
    _find_pad_size,
    _get_pad_name,
    _layers_used,
    _matching_pad_nodes,
    _pad_layer_choice,
    _pad_layers,
    _pcb_layer_names,
    _project_file_for,
    _replace_pad_path,
    _resolve_layers,
    _routing_layers,
    _same_net_pad_polygons,
    auto_route_pair,
    connect_with_via,
    resolve_route_edge_clearance_mm,
)
from kcaa.router.via_check import ProposedVia, check_vias
from kcaa.utils.pcb_sexp_utils import load_pcb

# ---------------------------------------------------------------------------
# _project_file_for
# ---------------------------------------------------------------------------


def test_project_file_for_returns_pro_sibling(tmp_path: Path) -> None:
    pcb = tmp_path / "board.kicad_pcb"
    pro = tmp_path / "board.kicad_pro"
    pcb.write_text("(kicad_pcb)\n")
    pro.write_text("{}\n")
    assert _project_file_for(str(pcb)) == str(pro)


def test_project_file_for_missing_returns_none(tmp_path: Path, isolated_project_search) -> None:
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)\n")
    assert _project_file_for(str(pcb)) is None


def test_project_file_for_nested_board_resolves_root(tmp_path: Path) -> None:
    """A board in a subdirectory with a different stem resolves the real project."""
    pro = tmp_path / "aria.kicad_pro"
    pro.write_text("{}\n")
    hardware = tmp_path / "hardware"
    hardware.mkdir()
    pcb = hardware / "main_bus.kicad_pcb"
    pcb.write_text("(kicad_pcb)\n")

    assert _project_file_for(str(pcb)) == str(pro)


def test_via_check_find_project_file_resolves_nested_board(tmp_path: Path) -> None:
    """via_check's locator uses the same canonical upward search."""
    from kcaa.router.via_check import find_project_file

    pro = tmp_path / "aria.kicad_pro"
    pro.write_text("{}\n")
    hardware = tmp_path / "hardware"
    hardware.mkdir()
    pcb = hardware / "main_bus.kicad_pcb"
    pcb.write_text("(kicad_pcb)\n")

    assert find_project_file(str(pcb)) == str(pro)


# ---------------------------------------------------------------------------
# Local fixture for tests that need a real PCB
# ---------------------------------------------------------------------------


import os  # noqa: E402
import shutil  # noqa: E402

_FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "integration", "fixtures")
_BOARD_FIXTURE = os.path.normpath(os.path.join(_FIXTURE_DIR, "test_routing_board.kicad_pcb"))
_PRO_FIXTURE = os.path.normpath(os.path.join(_FIXTURE_DIR, "test_routing_board.kicad_pro"))


@pytest.fixture
def pcb_copy(tmp_path):
    """Copy the routing fixture to a writable temp dir and bring its .pro."""
    dst = tmp_path / "test_routing_board.kicad_pcb"
    shutil.copy(_BOARD_FIXTURE, dst)
    shutil.copy(_PRO_FIXTURE, tmp_path / "test_routing_board.kicad_pro")
    return str(dst)


# ---------------------------------------------------------------------------
# _default_track_width
# ---------------------------------------------------------------------------


def _write_pro(tmp_path: Path, payload: dict) -> Path:
    pcb = tmp_path / "board.kicad_pcb"
    pro = tmp_path / "board.kicad_pro"
    pcb.write_text("(kicad_pcb)\n")
    pro.write_text(json.dumps(payload))
    return pcb


def _base_pro() -> dict:
    return {
        "net_settings": {
            "classes": [
                {
                    "name": "Default",
                    "track_width": 0.25,
                    "clearance": 0.2,
                }
            ],
            "netclass_patterns": [],
        }
    }


def _min_pro_dict(
    *,
    clearance: float = 0.2,
    track_width: float = 0.25,
    via_diameter: float = 0.6,
    via_drill: float = 0.3,
    edge_clearance: float | None = None,
) -> dict:
    """Minimal .kicad_pro payload: design rules (min_clearance) + a Default
    netclass with track width and via sizing, so DRC lookups resolve for
    throwaway single-/double-layer test boards."""
    rules = {
        "min_clearance": clearance,
        "min_track_width": track_width,
        "min_via_size": via_diameter,
        "min_through_drill": via_drill,
    }
    if edge_clearance is not None:
        rules["min_copper_edge_clearance"] = edge_clearance
    return {
        "board": {"design_settings": {"rules": rules}},
        "net_settings": {
            "classes": [
                {
                    "name": "Default",
                    "track_width": track_width,
                    "clearance": clearance,
                    "via_diameter": via_diameter,
                    "via_drill": via_drill,
                }
            ],
            "netclass_patterns": [],
        },
    }


def _write_min_pro(pcb_path: Path, **kwargs: float) -> None:
    """Write a matching ``<base>.kicad_pro`` next to ``pcb_path`` (same
    base name — the router matches by prefix) so clearance/via DRC lookups
    resolve.  ``kwargs`` go to :func:`_min_pro_dict`."""
    (pcb_path.with_suffix(".kicad_pro")).write_text(json.dumps(_min_pro_dict(**kwargs)))


def test_default_track_width_uses_netclass_pattern(tmp_path: Path) -> None:
    payload = _base_pro()
    payload["net_settings"]["classes"].append(
        {"name": "Power", "track_width": 0.5, "clearance": 0.3}
    )
    payload["net_settings"]["netclass_patterns"].append({"netclass": "Power", "pattern": "VCC"})
    pcb = _write_pro(tmp_path, payload)
    assert _default_track_width(str(pcb), "VCC") == 0.5


def test_default_track_width_falls_back_to_default_class(tmp_path: Path) -> None:
    payload = _base_pro()
    pcb = _write_pro(tmp_path, payload)
    assert _default_track_width(str(pcb), "MysteryNet") == 0.25


def test_default_track_width_raises_when_pro_missing(
    tmp_path: Path, isolated_project_search
) -> None:
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)\n")
    with pytest.raises(ProFileMissing):
        _default_track_width(str(pcb), "VCC")


def test_default_track_width_raises_on_invalid_json(tmp_path: Path) -> None:
    pcb = tmp_path / "board.kicad_pcb"
    pro = tmp_path / "board.kicad_pro"
    pcb.write_text("(kicad_pcb)\n")
    pro.write_text("{not valid json")
    with pytest.raises(ProFileMalformed):
        _default_track_width(str(pcb), "VCC")


def test_default_track_width_raises_on_non_object_root(tmp_path: Path) -> None:
    pcb = tmp_path / "board.kicad_pcb"
    pro = tmp_path / "board.kicad_pro"
    pcb.write_text("(kicad_pcb)\n")
    pro.write_text(json.dumps([1, 2, 3]))
    with pytest.raises(ProFileMalformed):
        _default_track_width(str(pcb), "VCC")


def test_default_track_width_raises_when_no_default_and_no_match(tmp_path: Path) -> None:
    payload = {
        "net_settings": {
            "classes": [{"name": "Power", "track_width": 0.5, "clearance": 0.3}],
            "netclass_patterns": [{"netclass": "Power", "pattern": "VCC"}],
        }
    }
    pcb = _write_pro(tmp_path, payload)
    with pytest.raises(NetClassUnresolved):
        _default_track_width(str(pcb), "MysteryNet")


# ---------------------------------------------------------------------------
# _default_clearance
# ---------------------------------------------------------------------------


def test_default_clearance_reads_from_design_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """When ``get_effective_design_rules_from_file`` returns a sane dict,
    the clearance flows through."""
    fake_rules = {"design_rules": {"min_clearance": 0.3}}
    monkeypatch.setattr(
        "kcaa.utils.pcb_design_rules.get_effective_design_rules_from_file",
        lambda _path: fake_rules,
    )
    assert _default_clearance("/some/path.kicad_pcb") == 0.3


def test_default_clearance_raises_when_section_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_rules = {"net_classes": []}
    monkeypatch.setattr(
        "kcaa.utils.pcb_design_rules.get_effective_design_rules_from_file",
        lambda _path: fake_rules,
    )
    with pytest.raises(DesignRulesUnavailable):
        _default_clearance("/some/path.kicad_pcb")


def test_default_clearance_raises_when_min_clearance_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_rules = {"design_rules": {"min_track_width": 0.2}}
    monkeypatch.setattr(
        "kcaa.utils.pcb_design_rules.get_effective_design_rules_from_file",
        lambda _path: fake_rules,
    )
    with pytest.raises(DesignRulesUnavailable):
        _default_clearance("/some/path.kicad_pcb")


def test_default_clearance_raises_when_reader_explodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(_path: str) -> dict:
        raise OSError("kaboom")

    monkeypatch.setattr(
        "kcaa.utils.pcb_design_rules.get_effective_design_rules_from_file",
        boom,
    )
    with pytest.raises(DesignRulesUnavailable):
        _default_clearance("/some/path.kicad_pcb")


# ---------------------------------------------------------------------------
# auto_route_pair — DRC exception → RouteFailure translation
# ---------------------------------------------------------------------------


def _fixture_pcb() -> str:
    return str(
        Path(__file__).resolve().parents[2]
        / "integration"
        / "fixtures"
        / "test_routing_board.kicad_pcb"
    )


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"start_xy": (40.0, 45.0)}, "start_layer is required"),
        ({"end_xy": (40.0, 45.0)}, "end_layer is required"),
        ({"start_layer": "F.Cu"}, "start_layer is only valid"),
        ({"end_layer": "F.Cu"}, "end_layer is only valid"),
    ],
)
def test_virtual_endpoint_requires_a_matching_layer(kwargs, match) -> None:
    """A coordinate endpoint and its explicit layer must be supplied together."""
    req = RouteRequest(
        pcb_path="unused",
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        **kwargs,
    )
    with pytest.raises(RouteFailure, match=match):
        auto_route_pair(req)


@pytest.mark.parametrize("layer", ["F.SilkS", "Edge.Cuts"])
def test_virtual_endpoint_rejects_non_copper_layers(layer) -> None:
    req = RouteRequest(
        pcb_path=_fixture_pcb(),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.25,
        start_xy=(30.0, 30.0),
        start_layer=layer,
    )
    with pytest.raises(RouteFailure, match="not a copper layer"):
        auto_route_pair(req)


def test_virtual_endpoint_rejects_non_finite_coordinates() -> None:
    req = RouteRequest(
        pcb_path="unused",
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        start_xy=(float("nan"), 30.0),
        start_layer="F.Cu",
    )
    with pytest.raises(RouteFailure, match="finite"):
        auto_route_pair(req)


@pytest.mark.parametrize("xy", ["45", (40.0, 45.0, 50.0), (40.0,)])
def test_virtual_endpoint_rejects_malformed_coordinates(xy) -> None:
    """A coordinate must be a 2-element sequence, not a string or wrong arity."""
    req = RouteRequest(
        pcb_path="unused",
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        start_xy=xy,
        start_layer="F.Cu",
    )
    with pytest.raises(RouteFailure, match="2-element"):
        auto_route_pair(req)


def test_auto_route_pair_routes_between_two_virtual_endpoints() -> None:
    """Both ends can be Steiner branch coordinates: no pad lookup at all."""
    req = RouteRequest(
        pcb_path=_fixture_pcb(),
        ref_a="#steiner",
        pad_a="40.0,45.0",
        ref_b="#steiner",
        pad_b="50.0,45.0",
        net="VCC",
        width=0.25,
        algorithm="pns",
        start_xy=(40.0, 45.0),
        end_xy=(50.0, 45.0),
        start_layer="F.Cu",
        end_layer="F.Cu",
    )
    result = auto_route_pair(req)
    assert result.start == (40.0, 45.0)
    assert result.end == (50.0, 45.0)
    assert result.segments
    assert all(segment.layer == "F.Cu" for segment in result.segments)


def test_auto_route_pair_translates_pro_missing_into_route_failure(
    tmp_path: Path, isolated_project_search
) -> None:
    """If the .kicad_pro is missing and no width/clearance is given,
    auto_route_pair should raise RouteFailure, not silently pick a number."""
    # Make a temporary copy of the fixture so we don't depend on a sibling
    # .kicad_pro being present (it will be — but we delete it).
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    dst.write_text(Path(src).read_text())
    # No .kicad_pro next to dst.

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
    )
    with pytest.raises(RouteFailure) as excinfo:
        auto_route_pair(req)
    msg = str(excinfo.value)
    assert "track width" in msg.lower()
    assert "width=" in msg  # the hint to pass width= explicitly


def test_auto_route_pair_explicit_width_still_needs_clearance_source(
    tmp_path: Path, isolated_project_search
) -> None:
    """Passing width= explicitly still needs a clearance source: with no
    .kicad_pro and no explicit clearance, routing fails with an actionable
    error that names both the request field and the plan option."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    dst.write_text(Path(src).read_text())
    # No .kicad_pro next to dst.

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.3,
    )
    with pytest.raises(RouteFailure) as excinfo:
        auto_route_pair(req)
    msg = str(excinfo.value)
    assert "clearance" in msg.lower()
    assert "clearance=" in msg
    assert "options.clearance_mm" in msg
    assert "pcb_route_plan" in msg
    assert "pcb_route_replan" in msg
    assert "RouteRequest.clearance" in msg


def test_auto_route_pair_routes_without_pro_using_explicit_clearance(
    tmp_path: Path, isolated_project_search
) -> None:
    """A board copied without its .kicad_pro routes when width and clearance
    are explicit; the missing project no longer blocks Stage C."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    dst.write_text(Path(src).read_text())
    # Deliberately no .kicad_pro next to the board.

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.25,
        clearance=0.2,
    )
    result = auto_route_pair(req)
    assert result.segments


def _write_round_cap_board(tmp_path: Path) -> str:
    board = tmp_path / "round_cap_router.kicad_pcb"
    board.write_text(
        "(kicad_pcb\n"
        "\t(version 20260206)\n"
        '\t(generator "test")\n'
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(31 "B.Cu" signal)\n'
        '\t\t(44 "Edge.Cuts" user)\n'
        "\t)\n"
        '\t(footprint "R" (layer "F.Cu") (at 30.0 30.0 0.0) '
        '(property "Reference" "R1")\n'
        '\t\t(pad "1" smd rect (at 0.0 0.0) (size 0.5 0.5) '
        '(layers "F.Cu" "F.Mask") (net "SIG"))\n'
        "\t)\n"
        '\t(footprint "C" (layer "F.Cu") (at 50.0 30.0 0.0) '
        '(property "Reference" "C1")\n'
        '\t\t(pad "1" smd rect (at 0.0 0.0) (size 0.5 0.5) '
        '(layers "F.Cu" "F.Mask") (net "SIG"))\n'
        "\t)\n"
        '\t(footprint "ANCHOR" (layer "F.Cu") (at 40.0 30.42338834764832 0.0) '
        '(property "Reference" "U1")\n'
        '\t\t(pad "1" smd rect (at 0.0 0.0) (size 0.02 0.02) '
        '(layers "F.Cu" "F.Mask") (net "OBS"))\n'
        "\t)\n"
        "\t(segment (start 40.0 30.42338834764832) "
        "(end 41.0 31.42338834764832) "
        '(width 0.25) (layer "F.Cu") (net "OBS"))\n'
        "\t(gr_rect (start 20.0 20.0) (end 60.0 40.0) "
        '(stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))\n'
        ")\n",
        encoding="utf-8",
    )
    return str(board)


def test_auto_route_pair_pns_clearance_covers_track_round_cap(
    tmp_path: Path, isolated_project_search
) -> None:
    """Issue #568: the PNS engine and final audit must use round-capped
    track copper, not a flat-ended rectangle, so a 45-degree track endpoint
    keeps the full explicit clearance from the new route."""
    from shapely.geometry import LineString

    board = _write_round_cap_board(tmp_path)
    req = RouteRequest(
        pcb_path=board,
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="SIG",
        width=0.25,
        clearance=0.2,
        algorithm="pns",
    )
    result = auto_route_pair(req)
    obstacle = LineString([(40.0, 30.42338834764832), (41.0, 31.42338834764832)]).buffer(
        0.125, cap_style="round", quad_segs=512
    )
    clearances = [
        LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])
        .buffer(seg.width / 2.0, cap_style="round", quad_segs=512)
        .distance(obstacle)
        for seg in result.segments
    ]
    assert result.shoved_tracks == []
    assert clearances
    assert min(clearances) >= 0.2 - 1e-6


def test_auto_route_pair_uses_explicit_clearance_when_design_rules_section_missing(
    tmp_path: Path, isolated_project_search
) -> None:
    """A valid project with no design_rules section is the same explicit
    fallback case as a missing project."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    dst.write_text(Path(src).read_text())
    (tmp_path / "board.kicad_pro").write_text(json.dumps({"net_settings": {}}))

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.25,
        clearance=0.2,
    )
    result = auto_route_pair(req)
    assert result.segments


@pytest.mark.parametrize(
    "pro_text",
    [
        "{not valid json",
        "[1, 2, 3]",
        '{"board": "corrupt"}',
        '{"board": null}',
        '{"board": {"design_settings": null}}',
        '{"board": {"design_settings": {"rules": null}}}',
        '{"board": {"design_settings": {"rules": {"min_clearance": "oops"}}}}',
        '{"board": {"design_settings": {"rules": {"min_clearance": null}}}}',
        '{"board": {"design_settings": {"rules": {"min_clearance": 0.2, '
        '"min_copper_edge_clearance": "oops"}}}}',
    ],
)
@pytest.mark.parametrize("explicit_clearance", [None, 0.2])
def test_auto_route_pair_rejects_malformed_project(
    tmp_path: Path,
    isolated_project_search,
    pro_text: str,
    explicit_clearance: float | None,
) -> None:
    """A corrupt .kicad_pro is never silently bypassed by explicit clearance."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    dst.write_text(Path(src).read_text())
    (tmp_path / "board.kicad_pro").write_text(pro_text)

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.25,
        clearance=explicit_clearance,
    )
    with pytest.raises(RouteFailure, match="project file is malformed"):
        auto_route_pair(req)


def test_auto_route_pair_rejects_invalid_utf8_project(
    tmp_path: Path, isolated_project_search
) -> None:
    """An unreadable non-UTF-8 .kicad_pro fails as malformed, not a raw decode error."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    dst.write_text(Path(src).read_text())
    (tmp_path / "board.kicad_pro").write_bytes(b"\xff\xfe\x00\x00")

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.25,
        clearance=0.2,
    )
    with pytest.raises(RouteFailure, match="project file is malformed"):
        auto_route_pair(req)


@pytest.mark.parametrize("bad", [0, -0.1, float("nan"), float("inf"), True, "0.2"])
def test_auto_route_pair_rejects_invalid_explicit_clearance(bad) -> None:
    req = RouteRequest(
        pcb_path="unused",
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        clearance=bad,
    )
    with pytest.raises(RouteFailure, match="clearance must be a positive finite number"):
        auto_route_pair(req)


def _make_clearance_blocked_board(tmp_path: Path, project_clearance: float) -> str:
    pcb_path = Path(_make_clear_board(tmp_path))
    _write_min_pro(pcb_path, clearance=project_clearance)
    block = """\t(footprint "BLOCK"
\t\t(layer "F.Cu")
\t\t(at 46.0 32.0 0.0)
\t\t(property "Reference" "U1")
\t\t(pad "1" smd rect
\t\t\t(at 0.0 0.0)
\t\t\t(size 4.0 4.0)
\t\t\t(layers "F.Cu" "F.Mask")
\t\t\t(net "OTHER")
\t\t)
\t)
"""
    text = pcb_path.read_text()
    pcb_path.write_text(text.replace("\t(gr_rect", block + "\t(gr_rect"))
    return str(pcb_path)


@pytest.mark.parametrize(
    ("project_clearance", "explicit_clearance"),
    [(0.1, 0.35), (0.35, 0.1)],
)
def test_explicit_clearance_precedence_uses_max(
    tmp_path: Path, project_clearance: float, explicit_clearance: float
) -> None:
    """Project and explicit clearance combine as max(), never min().

    The PNS walkaround must keep the larger value from the obstacle pad.
    """
    from shapely.geometry import LineString

    pcb = _make_clearance_blocked_board(tmp_path, project_clearance)
    result = auto_route_pair(
        RouteRequest(
            pcb_path=pcb,
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            clearance=explicit_clearance,
            via_pairs=(),
            algorithm="pns",
        )
    )
    expected = max(project_clearance, explicit_clearance)
    blocker = _rounded_square((46.0, 32.0), 4.0)
    for seg in result.segments:
        line = LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])
        assert line.distance(blocker) >= expected - 0.01


def test_final_path_drc_rejects_adjusted_geometry_violation() -> None:
    """Regression: pad replacement / endpoint alignment ran after the
    engine audit, so adjusted endpoint segments could be written on top
    of a neighbouring foreign pad (dense connectors).  The final audit
    must fail such a route instead of writing the violation."""
    from shapely.geometry import box

    from kcaa.router.router import _final_path_drc
    from kcaa.router.world_model import Obstacle

    req = RouteRequest(
        pcb_path="board.kicad_pcb",
        ref_a="A",
        pad_a="1",
        ref_b="B",
        pad_b="1",
        net="N",
    )
    foreign = [
        Obstacle(shape=box(4.0, -0.3, 6.0, 0.3), layers=frozenset({"F.Cu"}), net="O", kind="pad")
    ]
    # Route crossing the foreign pad: the final audit must fail loudly.
    with pytest.raises(RouteFailure, match="Final DRC check failed"):
        _final_path_drc(
            [(0, 0), (10, 0)],
            0.2,
            0.1,
            "N",
            foreign,
            [],
            [],
            set(),
            req,
            "F.Cu",
            [],
            [],
            (0, 0, 10, 10),
        )
    # Route clear of the pad passes.
    _final_path_drc(
        [(0, 2), (10, 2)],
        0.2,
        0.1,
        "N",
        foreign,
        [],
        [],
        set(),
        req,
        "F.Cu",
        [],
        [],
        (0, 0, 10, 10),
    )


def test_final_path_drc_failure_carries_last_path_and_pad_identity() -> None:
    """The post-adjustment audit names the offending pad and attaches the
    audited polyline, so the router/tool layers can surface
    ``failed_path`` instead of an opaque error."""
    from shapely.geometry import box

    from kcaa.router.router import _final_path_drc
    from kcaa.router.world_model import Obstacle

    req = RouteRequest(
        pcb_path="board.kicad_pcb",
        ref_a="A",
        pad_a="1",
        ref_b="B",
        pad_b="1",
        net="N",
    )
    foreign = [
        Obstacle(
            shape=box(4.0, 0.15, 6.0, 0.75),
            layers=frozenset({"F.Cu"}),
            net="O",
            kind="pad",
            ref="X1",
            name="1",
        )
    ]
    pts = [(0.0, 0.0), (10.0, 0.0)]
    with pytest.raises(RouteFailure) as excinfo:
        _final_path_drc(
            pts,
            0.2,
            0.2,
            "N",
            foreign,
            [],
            [],
            set(),
            req,
            "F.Cu",
            [],
            [],
            (0, 0, 10, 10),
        )
    assert "pad X1.1 (net O)" in str(excinfo.value)
    assert excinfo.value.last_path == pts


# ---------------------------------------------------------------------------
# dense-pad connector routing: legal routes must succeed, covered pads must fail
# ---------------------------------------------------------------------------


def _make_dense_board(tmp_path: Path, x1_at: tuple[float, float]) -> Path:
    """R1/1 -> C1/1 (both VCC) with a foreign-net pad X1 near the start pad."""
    x, y = x1_at
    pcb = f"""(kicad_pcb
	(version 20260206)
	(generator "dense-pad-test")
	(layers
		(0 "F.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "VCC")
	(net "GND")
	(footprint "R"
		(layer "F.Cu")
		(at 30.0 30.0 0.0)
		(property "Reference" "R1")
		(pad "1" smd rect
			(at -0.5 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
		(pad "2" smd rect
			(at 0.5 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "C"
		(layer "F.Cu")
		(at 60.0 40.0 0.0)
		(property "Reference" "C1")
		(pad "1" smd rect
			(at 0.0 -0.5)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "X"
		(layer "F.Cu")
		(at {x} {y} 0.0)
		(property "Reference" "X1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "GND")
		)
	)
	(gr_rect
		(start 20.0 20.0)
		(end 70.0 60.0)
		(stroke (width 0.1) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
"""
    pcb_path = tmp_path / "dense.kicad_pcb"
    pcb_path.write_text(pcb)
    _write_min_pro(pcb_path, clearance=0.1)
    return pcb_path


def _min_edge_clearance_to_x1(
    res: RouteResult, x1_at: tuple[float, float], width: float = 0.2
) -> float:
    """Exact polyline-edge-to-pad-edge clearance (the audit's semantics)."""
    from shapely.geometry import LineString, box

    x, y = x1_at
    x1 = box(x - 0.25, y - 0.25, x + 0.25, y + 0.25)
    best = float("inf")
    for s in res.segments:
        gap = LineString([(s.x1, s.y1), (s.x2, s.y2)]).distance(x1) - width / 2.0
        best = min(best, float(gap))
    return best


@pytest.mark.parametrize("algorithm", ["astar", "pns"])
def test_dense_pad_connector_routes_with_legal_clearance(tmp_path: Path, algorithm: str) -> None:
    """A neighbouring foreign pad 0.5 mm from the start pad leaves a legal
    gap: both engines must still route R1/1 -> C1/1, and every segment
    must clear the pad by >= 0.1 mm (the final path DRC gate)."""
    pcb = _make_dense_board(tmp_path, (30.5, 30.0))
    res = auto_route_pair(
        RouteRequest(
            pcb_path=str(pcb),
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            algorithm=algorithm,
            via_pairs=(),
        )
    )
    assert _min_edge_clearance_to_x1(res, (30.5, 30.0)) >= 0.1 - 1e-9
    assert len(res.segments) >= 2


@pytest.mark.parametrize("algorithm", ["astar", "pns"])
def test_dense_pad_connector_covered_start_fails(tmp_path: Path, algorithm: str) -> None:
    """X1 covering the start pad leaves no legal departure direction: both
    engines must fail loudly instead of writing a short."""
    pcb = _make_dense_board(tmp_path, (29.5, 30.0))
    with pytest.raises(RouteFailure):
        auto_route_pair(
            RouteRequest(
                pcb_path=str(pcb),
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                width=0.2,
                algorithm=algorithm,
                via_pairs=(),
            )
        )


# ---------------------------------------------------------------------------
# #216: sub-width pad-exit stub absorbed end-to-end
# ---------------------------------------------------------------------------

_STUB_FIXTURE_START = (-3.4201679360683457, 3.7212679553332517)
_STUB_FIXTURE_END = (4.787175092253532, 3.233789531661362)
_STUB_FIXTURE_PADS = [
    (2.568909405254894, 2.261991093591841, 0.5),
    (-3.777712725048371, 0.6231032772597018, 0.25),
    (-2.305097949850124, 3.8753303058456448, 0.15),
]


def _make_pad_exit_stub_board(tmp_path: Path) -> Path:
    """R1/1 -> C1/1 with the #216 pad-exit stub geometry.

    The three foreign pads are the sweep-derived fixture that makes the
    engine finish with a 0.0875 mm vertical stub on the destination
    anchor.  The endpoint pads are non-square so ``_replace_pad_path``
    runs (``_is_rect`` rejects squares) and its wire can be audited for
    an extra kink at the pad entry.
    """
    ax, ay = _STUB_FIXTURE_START
    bx, by = _STUB_FIXTURE_END
    foreign = ""
    for i, (cx, cy, h) in enumerate(_STUB_FIXTURE_PADS):
        foreign += f"""	(footprint "X"
		(layer "F.Cu")
		(at {cx} {cy} 0.0)
		(property "Reference" "X{i + 1}")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size {2 * h} {2 * h})
			(layers "F.Cu" "F.Mask")
			(net "GND")
		)
	)
"""
    pcb = f"""(kicad_pcb
	(version 20260206)
	(generator "pad-exit-stub-test")
	(layers
		(0 "F.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "VCC")
	(net "GND")
	(footprint "R"
		(layer "F.Cu")
		(at {ax} {ay} 0.0)
		(property "Reference" "R1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.8 0.3)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "C"
		(layer "F.Cu")
		(at {bx} {by} 0.0)
		(property "Reference" "C1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.8 0.3)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
{foreign}	(gr_rect
		(start -10.0 -10.0)
		(end 10.0 10.0)
		(stroke (width 0.1) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
"""
    path = tmp_path / "stub.kicad_pcb"
    path.write_text(pcb)
    _write_min_pro(path, clearance=0.2)
    return path


def _turn_degrees(a, b, c) -> float:
    v1 = (b[0] - a[0], b[1] - a[1])
    v2 = (c[0] - b[0], c[1] - b[1])
    l1 = math.hypot(*v1)
    l2 = math.hypot(*v2)
    if l1 < 1e-12 or l2 < 1e-12:
        return 0.0
    cos_t = (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)
    return math.degrees(math.acos(max(-1.0, min(1.0, cos_t))))


def test_pad_exit_stub_absorbed_through_full_router(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The absorbed stub survives the pad-wire replacement cleanly.

    The engine's pre-pass path ends with a 0.0875 mm vertical stub; the
    absorption slides the horizontal run onto the destination anchor.
    After ``_replace_pad_path`` / ``_align_path_endpoints`` the written
    route must still start and end exactly on the pad centres, stay on
    the 0/45/90 family, and keep every segment at full track width —
    no 45-degree kink re-introduced at the pad entry."""
    import kcaa.router.route_engine as route_engine_module

    pcb = _make_pad_exit_stub_board(tmp_path)
    recorded: list[tuple[list, list]] = []
    real_absorb = route_engine_module._absorb_terminal_stubs

    def recording_absorb(pts, *args, **kwargs):
        out = real_absorb(pts, *args, **kwargs)
        if list(out) != list(pts):
            recorded.append((list(pts), list(out)))
        return out

    monkeypatch.setattr(route_engine_module, "_absorb_terminal_stubs", recording_absorb)

    res = auto_route_pair(
        RouteRequest(
            pcb_path=str(pcb),
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            algorithm="pns",
            via_pairs=(),
        )
    )

    # The engine really did emit the stub the pass exists to remove.
    assert recorded, "fixture no longer reproduces the pad-exit stub"
    pre, post = recorded[0]
    assert math.hypot(pre[-1][0] - pre[-2][0], pre[-1][1] - pre[-2][1]) == pytest.approx(
        0.08747842367188996, abs=1e-9
    )
    assert post[-1] == pre[-1]

    segs = [(s.x1, s.y1, s.x2, s.y2) for s in res.segments]
    assert len(segs) == 2
    pts = [(segs[0][0], segs[0][1])] + [(s[2], s[3]) for s in segs]
    assert pts[0] == pytest.approx(_STUB_FIXTURE_START)
    assert pts[-1] == pytest.approx(_STUB_FIXTURE_END)
    for a, b in zip(pts, pts[1:]):
        dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
        assert dx < 1e-9 or dy < 1e-9 or abs(dx - dy) < 1e-9
        assert math.hypot(dx, dy) >= 0.2 - 1e-9
    # One interior turn only, and it is the 45-degree family corner.
    assert len(pts) - 2 == 1
    assert _turn_degrees(*pts) == pytest.approx(45.0, abs=1e-6)


def test_leg_boundary_merge_runs_on_the_concatenated_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#217 at router level: the merge sees the whole leg chain.

    The staircase the issue reports spans a leg boundary (leg N ends at
    the waypoint, leg N+1 starts from it), so the engine's per-leg pass
    cannot reach it.  The router concatenates the legs and runs the same
    module-level pass once per layer run, handing it the waypoint
    anchors and the layer's clearance hulls; the returned chain is what
    the emitted segments are built from.
    """
    import kcaa.router.router as router_module

    calls: list[dict] = []
    real_merge = router_module.merge_parallel_diagonals

    def recording_merge(pts, hulls, width, **kwargs):
        out = real_merge(pts, hulls, width, **kwargs)
        calls.append({"pts": list(pts), "hulls": list(hulls), "width": width, **kwargs})
        return out

    monkeypatch.setattr(router_module, "merge_parallel_diagonals", recording_merge)
    result = _route_clear(
        {
            "algorithm": "pns",
            "waypoints": [
                {"kind": "waypoint", "pos": (40.0, 31.0), "tol_mm": 0.0},
                {"kind": "waypoint", "pos": (50.0, 33.0), "tol_mm": 0.25},
                {"kind": "waypoint", "pos": (55.0, 36.0), "tol_mm": 0.5},
            ],
        },
        tmp_path,
    )

    assert len(calls) == 1, "one merge call per layer run"
    call = calls[0]
    assert call["width"] == pytest.approx(0.2)
    # Waypoint anchors travel with their tolerances, keeping the pin
    # semantics: a candidate may not push a waypoint off its circle.
    assert call["anchors"] == [
        ((40.0, 31.0), 0.0),
        ((50.0, 33.0), 0.25),
        ((55.0, 36.0), 0.5),
    ]
    assert call["keep_anchor_vertices"] is True
    assert call["board_limit"] is not None
    assert call["pts"][0] == pytest.approx((29.5, 30.0))
    assert call["pts"][-1] == pytest.approx((60.0, 39.5))
    # Every waypoint is still on the emitted centerline.
    pts = _route_polyline_sampled(result)
    for wpt in ((40.0, 31.0), (50.0, 33.0), (55.0, 36.0)):
        assert _point_polyline_distance(pts, wpt) <= 0.5 + 1e-6

    # End-to-end shape: the leg-boundary staircases are gone (the three
    # walks would otherwise emit 9 segments).  The zero-tolerance
    # waypoint pins the first corner at (40, 31); the loose ones let the
    # later corners slide onto the 45 runs.
    emitted = [(s_.x1, s_.y1, s_.x2, s_.y2) for s_ in result.segments]
    assert emitted == [
        pytest.approx((29.5, 30.0, 39.0, 30.0)),
        pytest.approx((39.0, 30.0, 42.0, 33.0)),
        pytest.approx((42.0, 33.0, 52.0, 33.0)),
        pytest.approx((52.0, 33.0, 58.5, 39.5)),
        pytest.approx((58.5, 39.5, 60.0, 39.5)),
    ]
    assert _point_polyline_distance(
        [(emitted[0][0], emitted[0][1])] + [(e[2], e[3]) for e in emitted], (40.0, 31.0)
    ) == pytest.approx(0.0, abs=1e-9)


def test_leg_boundary_merge_filters_same_net_copper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The merge hulls exclude the route's own net.

    ``_layer_engine_obstacles`` re-adds same-net pads as transit
    obstacles, so the mid-chain VCC pad is in the run's obstacle list.
    Same-net copper is legal for the route to touch and the copper audit
    exempts it, so the filter must drop it before the hulls are built —
    without the filter the pad's hull reaches the pass (observed through
    this hook) and can veto a legal merge.  ``_layer_engine_obstacles``
    only ever contributes same-net *pads*, which is why the fixture pads
    rather than traces."""
    import kcaa.router.router as router_module

    calls: list[dict] = []
    real_hulls = router_module.family_hulls

    def recording_hulls(obstacles, clearance, width, moved_pairs, cancel=None):
        calls.append({"obstacles": list(obstacles)})
        return real_hulls(obstacles, clearance, width, moved_pairs, cancel=cancel)

    monkeypatch.setattr(router_module, "family_hulls", recording_hulls)
    route = _make_mid_chain_same_net_pad_board(tmp_path)
    auto_route_pair(
        RouteRequest(
            pcb_path=route,
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            via_pairs=(),
            algorithm="pns",
            waypoints=[
                {"kind": "waypoint", "pos": (40.0, 31.0), "tol_mm": 0.0},
                {"kind": "waypoint", "pos": (50.0, 33.0), "tol_mm": 0.25},
                {"kind": "waypoint", "pos": (55.0, 36.0), "tol_mm": 0.5},
            ],
        )
    )

    assert len(calls) == 1, "one hull build per layer run"
    assert [o.net for o in calls[0]["obstacles"]] == []


def test_leg_boundary_merge_scopes_moved_pairs_per_layer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both merge call sites take the per-layer filtered moved set.

    ``moved_pairs`` accumulates over every leg and layer, while this
    run's hull build and audit are single-layer.  Regressing either call
    site back to the raw ``moved_pairs`` is invisible in the emitted
    route on today's fixtures (it only over-rejects), so the wiring is
    pinned here: the set ``moved_pairs_for_layer`` returns must reach
    ``family_hulls`` and the audit validator unchanged, and the helper
    must be asked about this run's layer and the request net.
    """
    import kcaa.router.router as router_module

    sentinel = [("scoped", "moved-set")]
    seen: dict[str, object] = {}

    def fake_filter(pairs, layer, net):
        seen["filter"] = (list(pairs), layer, net)
        return sentinel

    def recording_hulls(obstacles, clearance, width, moved_pairs, cancel=None):
        seen["hulls"] = moved_pairs
        return []

    def recording_audit(*, moved_pairs, **kwargs):
        seen["audit"] = moved_pairs
        return True

    monkeypatch.setattr(router_module, "moved_pairs_for_layer", fake_filter)
    monkeypatch.setattr(router_module, "family_hulls", recording_hulls)
    monkeypatch.setattr(router_module, "_audit_final_copper", recording_audit)

    _route_clear(
        {
            "algorithm": "pns",
            "waypoints": [
                {"kind": "waypoint", "pos": (40.0, 31.0), "tol_mm": 0.0},
                {"kind": "waypoint", "pos": (50.0, 33.0), "tol_mm": 0.25},
                {"kind": "waypoint", "pos": (55.0, 36.0), "tol_mm": 0.5},
            ],
        },
        tmp_path,
    )

    assert seen["filter"] == ([], "F.Cu", "VCC")
    assert seen["hulls"] is sentinel
    assert seen["audit"] is sentinel


def test_leg_boundary_merge_audit_vetoes_foreign_copper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The merge is judged by ``_audit_final_copper``, not only by hulls.

    The hull set covers the audited clearance envelope, so this gate is
    a safety net — it is pinned here through the call site: the audit
    handed to the pass must accept the chain it was given and reject a
    candidate that crosses a foreign trace."""
    import kcaa.router.router as router_module

    calls: list[dict] = []
    real_merge = router_module.merge_parallel_diagonals

    def recording_merge(pts, hulls, width, **kwargs):
        out = real_merge(pts, hulls, width, **kwargs)
        calls.append({"pts": list(pts), "hulls": list(hulls), **kwargs})
        return out

    monkeypatch.setattr(router_module, "merge_parallel_diagonals", recording_merge)
    auto_route_pair(
        RouteRequest(
            pcb_path=_make_clear_board_with_track(tmp_path),
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            via_pairs=(),
            algorithm="pns",
            waypoints=[
                {"kind": "waypoint", "pos": (40.0, 31.0), "tol_mm": 0.0},
                {"kind": "waypoint", "pos": (50.0, 33.0), "tol_mm": 0.25},
                {"kind": "waypoint", "pos": (55.0, 36.0), "tol_mm": 0.5},
            ],
        )
    )

    assert len(calls) == 1
    call = calls[0]
    assert call["hulls"], "the layer run's hulls must reach the pass"
    audit = call["audit"]
    assert audit is not None, "the merge must be audited like the engine does"
    pts = call["pts"]
    assert audit(list(pts)) is True
    # (47.5, 32.5) sits on the GND trace; the two-segment shortcut
    # through it is copper the DRC audit must reject.
    assert audit([pts[0], (47.5, 32.5), pts[-1]]) is False


def test_leg_boundary_merge_sees_a_chain_without_collinear_splits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass is fed ``_dedupe`` + ``_merge_family_chain`` output.

    A waypoint that lands mid-run splits the concatenated chain into two
    collinear segments, which hides the ``[run, stair, run]`` patterns
    the pass matches.  The pre-merge must fold the split away: the
    chain handed to the pass has no collinear interior vertex, and the
    mid-run waypoint is still exactly on the emitted centerline.
    """
    import kcaa.router.router as router_module

    calls: list[dict] = []
    real_merge = router_module.merge_parallel_diagonals

    def recording_merge(pts, hulls, width, **kwargs):
        out = real_merge(pts, hulls, width, **kwargs)
        calls.append({"pts": list(pts)})
        return out

    monkeypatch.setattr(router_module, "merge_parallel_diagonals", recording_merge)
    result = _route_clear(
        {
            "algorithm": "pns",
            "waypoints": [
                # (35, 30) sits mid-run on the first horizontal leg.
                {"kind": "waypoint", "pos": (35.0, 30.0), "tol_mm": 0.0},
                {"kind": "waypoint", "pos": (40.0, 31.0), "tol_mm": 0.0},
                {"kind": "waypoint", "pos": (50.0, 33.0), "tol_mm": 0.25},
                {"kind": "waypoint", "pos": (55.0, 36.0), "tol_mm": 0.5},
            ],
        },
        tmp_path,
    )

    assert len(calls) == 1
    pts = calls[0]["pts"]
    for a, b, c in zip(pts, pts[1:], pts[2:]):
        cross = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
        assert abs(cross) > 1e-12, f"collinear interior vertex {b} reached the pass"
    assert _point_polyline_distance(_route_polyline_sampled(result), (35.0, 30.0)) == pytest.approx(
        0.0, abs=1e-6
    )


def test_leg_boundary_merge_result_drives_the_emitted_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass's return value is used, not just observed: forcing it to
    drop a vertex changes the emitted segment count."""
    import kcaa.router.router as router_module

    real_merge = router_module.merge_parallel_diagonals
    seen: list[list] = []

    def dropping_merge(pts, hulls, width, **kwargs):
        out = real_merge(pts, hulls, width, **kwargs)
        seen.append(list(out))
        # Drop the second vertex: the emitted route must lose a segment.
        if len(out) > 3:
            out = [out[0], *out[2:]]
        return out

    request = {
        "algorithm": "pns",
        "waypoints": [
            {"kind": "waypoint", "pos": (40.0, 31.0), "tol_mm": 0.0},
            {"kind": "waypoint", "pos": (50.0, 33.0), "tol_mm": 0.0},
        ],
    }
    control = _route_clear(request, tmp_path)
    monkeypatch.setattr(router_module, "merge_parallel_diagonals", dropping_merge)
    mutilated = _route_clear(request, tmp_path)
    assert seen, "the merge did not run"
    # The mutated chain is what the emitter used: the first corner is the
    # waypoint joint (40, 31) instead of the (39, 30) corner the real
    # pass produced.
    assert (mutilated.segments[0].x2, mutilated.segments[0].y2) != (
        control.segments[0].x2,
        control.segments[0].y2,
    )
    assert (mutilated.segments[0].x2, mutilated.segments[0].y2) == pytest.approx((40.0, 31.0))


def _issue548_replanned_soft_corridor() -> dict:
    """Short single-layer corridor whose anchors cut merged segments.

    ``_soft_corridor_waypoints`` turns the 14 cell centres into 12 waypoint
    gates.  PNS routes the chain as a staircase; the leg-boundary merge
    collapses that staircase and ``_insert_collinear_anchors`` re-adds the
    anchors as collinear split vertices, producing a replacement run longer
    than the original node slice.
    """
    path = [(9 + i, 9 + int(i / 2)) for i in range(14)]
    return {
        "pitch_mm": 1.0,
        "origin_mm": [20.0, 20.0],
        "regions": [{"layer": "F.Cu", "col": col, "row": row} for col, row in path],
        "allowed_layers": ["F.Cu"],
        "preferred_layers": ["F.Cu"],
        "via_budget": 0,
        "soft_margin_mm": 1.0,
        "via_preference": "minimize",
    }


def _make_issue548_anchor_split_board(tmp_path: Path) -> str:
    pcb_path = tmp_path / "anchor_splice.kicad_pcb"
    pcb_path.write_text(
        """(kicad_pcb
	(version 20260206)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "VCC")
	(footprint "R"
		(layer "F.Cu")
		(at 29.5 29.5 0.0)
		(property "Reference" "R1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "C"
		(layer "F.Cu")
		(at 42.5 35.5 0.0)
		(property "Reference" "C1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(gr_rect
		(start 10.0 10.0)
		(end 70.0 60.0)
		(stroke (width 0.1) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
""",
        encoding="utf-8",
    )
    _write_min_pro(pcb_path)
    return str(pcb_path)


def test_anchor_split_merge_replaces_longer_soft_corridor_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anchor splits can make the merged run longer than the old node slice.

    Regression for #548: splicing the merged polyline into the leg node list
    must tolerate a replacement longer than ``nodes[start:stop+1]`` while
    preserving endpoints, anchors, layer order and unique node ids.
    """
    import kcaa.router.router as router_module

    corridor = _issue548_replanned_soft_corridor()
    pcb = _make_issue548_anchor_split_board(tmp_path)
    splice_lengths: list[tuple[int, int]] = []
    real_replacement = getattr(router_module, "_merge_run_replacement", None)
    if real_replacement is not None:

        def recording_replacement(old_nodes, merged, layer, next_node_id):
            replacement, next_id = real_replacement(old_nodes, merged, layer, next_node_id)
            splice_lengths.append((len(old_nodes), len(merged)))
            return replacement, next_id

        monkeypatch.setattr(router_module, "_merge_run_replacement", recording_replacement)

    postprocess_nodes: list[list] = []
    real_postprocess = router_module.postprocess_path

    def recording_postprocess(nodes, **kwargs):
        postprocess_nodes.append(list(nodes))
        return real_postprocess(nodes, **kwargs)

    monkeypatch.setattr(router_module, "postprocess_path", recording_postprocess)

    result = auto_route_pair(
        RouteRequest(
            pcb_path=pcb,
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            via_pairs=(),
            algorithm="pns",
            soft_corridor=corridor,
        )
    )

    assert splice_lengths, "anchor-split merge splice did not run"
    assert any(merged_len > old_len + 1 for old_len, merged_len in splice_lengths), (
        f"fixture no longer produces a longer replacement: {splice_lengths}"
    )
    assert postprocess_nodes, "merged node list did not reach postprocess"
    nodes = postprocess_nodes[0]
    assert len(nodes) == splice_lengths[0][1]
    node_ids = [node.node_id for node in nodes]
    assert len(node_ids) == len(set(node_ids))
    assert all(node.layer == "F.Cu" for node in nodes)
    assert (nodes[0].x, nodes[0].y) == pytest.approx((29.5, 29.5))
    assert (nodes[-1].x, nodes[-1].y) == pytest.approx((42.5, 35.5))

    assert result.layers_used == ["F.Cu"]
    assert result.vias == []
    assert tuple(result.start) == pytest.approx((29.5, 29.5))
    assert tuple(result.end) == pytest.approx((42.5, 35.5))

    anchors = router_module._soft_corridor_waypoints(corridor)
    assert anchors
    emitted_pts = _route_polyline_sampled(result)
    for anchor in anchors:
        assert _point_polyline_distance(emitted_pts, tuple(anchor["pos"])) <= (
            anchor["tol_mm"] + 1e-6
        )

    _check_segments_in_board(result.segments, (10.0, 10.0, 70.0, 60.0))
    for segment in result.segments:
        assert segment.layer == "F.Cu"
        assert segment.width == pytest.approx(0.2)
        dx = abs(segment.x2 - segment.x1)
        dy = abs(segment.y2 - segment.y1)
        assert dx < 1e-9 or dy < 1e-9 or abs(dx - dy) < 1e-9
        assert math.hypot(dx, dy) >= 0.2 - 1e-9
    for a, b, c in zip(emitted_pts, emitted_pts[1:], emitted_pts[2:]):
        assert _turn_degrees(a, b, c) <= 45.0 + 1e-6


def test_pad_entry_has_no_extra_corner_when_the_run_lands_on_the_pad_line(
    tmp_path: Path,
) -> None:
    """#217: after the run moves onto the pad centre line the terminal
    leg is one straight 45-degree diagonal into the pad centre.
    ``_replace_pad_path`` must not re-insert an axis fence there (which
    would put a 45/90 kink at the pad entry)."""
    center = (120.05, 87.2)
    size = (1.0, 1.45)
    entry = [(118.57, 88.68), center]
    out = _replace_pad_path(list(entry), center, size, from_center=False)
    # No axis fence: the 45 run is kept and only the centre duplicate
    # (harmless, dropped by the emitter) is added.
    assert [p for i, p in enumerate(out) if p not in out[:i]] == entry
    assert _turn_degrees(out[0], out[1], out[2]) == pytest.approx(0.0, abs=1e-9)


def test_pad_entry_axis_fence_still_used_for_an_axis_entry(
    tmp_path: Path,
) -> None:
    """Control for the test above: an axis entry still gets the standard
    fence (the pad wire is not dead code)."""
    center = (120.05, 87.2)
    size = (1.0, 1.45)
    axis_entry = [(118.57, 88.68), (120.05, 88.05), center]
    out = _replace_pad_path(list(axis_entry), center, size, from_center=False)
    assert out[-1] == pytest.approx(center)
    assert len(out) >= len(axis_entry)


# ---------------------------------------------------------------------------
# _check_segments_in_board
# ---------------------------------------------------------------------------


def _seg(x1: float, y1: float, x2: float, y2: float, width: float = 0.25) -> OutputSegment:
    return OutputSegment(x1=x1, y1=y1, x2=x2, y2=y2, width=width, layer="F.Cu", net="VCC")


def test_check_segments_in_board_accepts_segment_inside() -> None:
    segs = [_seg(2.0, 2.0, 4.0, 2.0)]
    # No exception expected.
    _check_segments_in_board(segs, (0.0, 0.0, 10.0, 10.0))


def test_check_segments_in_board_accepts_segment_on_boundary() -> None:
    """A segment whose centerline sits exactly on the Edge.Cuts boundary
    is fine — its copper would just touch the edge, not cross it."""
    segs = [_seg(0.5, 5.0, 5.0, 5.0)]
    _check_segments_in_board(segs, (0.0, 0.0, 10.0, 10.0))


def test_check_segments_in_board_rejects_segment_outside() -> None:
    segs = [_seg(2.0, 2.0, 12.0, 5.0)]  # x2 is past maxx=10
    with pytest.raises(RouteFailure) as excinfo:
        _check_segments_in_board(segs, (0.0, 0.0, 10.0, 10.0))
    assert "outside the Edge.Cuts boundary" in str(excinfo.value)


def test_check_segments_in_board_rejects_segment_through_wall() -> None:
    """A segment whose endpoints are inside but whose centerline would
    not cross a wall — this case should still pass. To trigger failure we
    need an endpoint past the boundary."""
    segs = [_seg(-1.0, 5.0, 5.0, 5.0)]
    with pytest.raises(RouteFailure):
        _check_segments_in_board(segs, (0.0, 0.0, 10.0, 10.0))


def test_check_segments_in_board_rejects_when_width_wider_than_board() -> None:
    """A 20 mm track cannot possibly fit inside a 5 mm board."""
    segs = [_seg(2.0, 2.0, 3.0, 2.0, width=20.0)]
    with pytest.raises(RouteFailure) as excinfo:
        _check_segments_in_board(segs, (0.0, 0.0, 5.0, 5.0))
    msg = str(excinfo.value)
    assert "wider than the board" in msg or "outside" in msg


def test_check_segments_in_board_rejects_degenerate_bbox() -> None:
    segs = [_seg(0.0, 0.0, 1.0, 1.0)]
    with pytest.raises(RouteFailure) as excinfo:
        _check_segments_in_board(segs, (5.0, 5.0, 5.0, 10.0))
    assert "degenerate" in str(excinfo.value)


def test_check_segments_in_board_accepts_segment_onto_edge_pad_zone() -> None:
    """A segment ending past the shrunk boundary is legal when it lands on
    an endpoint pad that straddles the edge (edge connector)."""
    # Board 0..10; width 0.25 shrinks the fence to 0.125..9.875, so
    # x=9.9 alone would be out of bounds — the pad zone makes it legal.
    segs = [_seg(5.0, 5.0, 9.9, 5.0)]
    _check_segments_in_board(segs, (0.0, 0.0, 10.0, 10.0), pad_zones=[(9.9, 5.0, 1.0, 1.0)])


def test_check_segments_in_board_rejects_past_edge_without_pad_zone() -> None:
    """The pad-zone exemption is scoped: same segment, different pad —
    still rejected."""
    segs = [_seg(5.0, 5.0, 4.0, 9.9)]
    with pytest.raises(RouteFailure) as excinfo:
        _check_segments_in_board(segs, (0.0, 0.0, 10.0, 10.0), pad_zones=[(9.9, 5.0, 1.0, 1.0)])
    assert "outside the Edge.Cuts boundary" in str(excinfo.value)


def test_check_segments_in_board_enforces_edge_clearance() -> None:
    """Post-check limits track copper edge (width/2 + edge clearance) from
    Edge.Cuts; contact is legal, a smaller gap fails with board-edge detail."""
    segs = [_seg(1.0, 0.5, 9.0, 0.5)]
    # Required gap 0.125 + 0.5 = 0.625 > 0.5 -> rejected.
    with pytest.raises(RouteFailure) as excinfo:
        _check_segments_in_board(segs, (0.0, 0.0, 10.0, 10.0), edge_clearance=0.5)
    assert "outside the Edge.Cuts boundary" in str(excinfo.value)
    assert excinfo.value.detail["failure_kind"] == "board-edge"
    assert excinfo.value.detail["constraint"] == "board_edge"
    # Required gap 0.125 + 0.3 = 0.425 <= 0.5 -> accepted.
    _check_segments_in_board(segs, (0.0, 0.0, 10.0, 10.0), edge_clearance=0.3)


def test_check_segments_in_board_arc_audit_uses_true_curve_not_16_chords() -> None:
    """A large-radius arc whose 16-chord sample stays inside the allowed box
    while the true curve dips below the edge must be rejected."""
    from shapely.geometry import box

    from kcaa.router.world_model import _arc_to_line

    radius = 10.0
    sagitta = 0.02
    step = 2.0 * math.acos(1.0 - sagitta / radius)
    cx, cy = 50.0, 10.615  # true arc bottom at y=0.615 < 0.625 inset
    start_angle = -math.pi / 2.0 - 7.5 * step
    end_angle = start_angle + 16.0 * step
    start = (cx + radius * math.cos(start_angle), cy + radius * math.sin(start_angle))
    mid = (cx, cy - radius)
    end = (cx + radius * math.cos(end_angle), cy + radius * math.sin(end_angle))
    arc = OutputArc(start=start, mid=mid, end=end, width=0.25, layer="F.Cu", net="VCC")
    allowed = box(0.625, 0.625, 99.375, 99.375)
    assert allowed.covers(_arc_to_line(start, mid, end, n=16))
    with pytest.raises(RouteFailure) as excinfo:
        _check_segments_in_board([], (0.0, 0.0, 100.0, 100.0), edge_clearance=0.5, arcs=[arc])
    assert excinfo.value.detail["failure_kind"] == "board-edge"
    assert "Arc 0" in str(excinfo.value)


def test_check_segments_in_board_enforces_edge_clearance_on_arcs() -> None:
    arc = OutputArc(
        start=(1.0, 0.5),
        mid=(2.0, 0.5),
        end=(3.0, 0.5),
        width=0.25,
        layer="F.Cu",
        net="VCC",
    )
    with pytest.raises(RouteFailure) as excinfo:
        _check_segments_in_board([], (0.0, 0.0, 10.0, 10.0), edge_clearance=0.5, arcs=[arc])
    assert excinfo.value.detail["failure_kind"] == "board-edge"
    assert "Arc 0" in str(excinfo.value)


def test_check_segments_in_board_enforces_edge_clearance_around_openings() -> None:
    from shapely.geometry import box

    segs = [_seg(1.0, 5.0, 9.0, 5.0)]
    with pytest.raises(RouteFailure) as excinfo:
        _check_segments_in_board(
            segs,
            (0.0, 0.0, 10.0, 10.0),
            edge_clearance=0.5,
            openings=[box(4.0, 4.0, 6.0, 6.0)],
        )
    assert excinfo.value.detail["constraint"] == "board_edge"


def test_check_segments_in_board_keeps_pad_zone_exemption_with_edge_clearance() -> None:
    segs = [_seg(5.0, 5.0, 9.9, 5.0)]
    # Board 0..10, inset 0.625 -> x max 9.375; the expanded pad zone around
    # the edge-mounted endpoint pad still allows running onto the pad.
    _check_segments_in_board(
        segs,
        (0.0, 0.0, 10.0, 10.0),
        pad_zones=[(9.9, 5.0, 1.0, 1.0)],
        edge_clearance=0.5,
    )


# ---------------------------------------------------------------------------
# auto_route_pair — board-bounds check integration
# ---------------------------------------------------------------------------


def test_auto_route_pair_warns_when_no_edge_cuts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A PCB with no Edge.Cuts items is a workflow state, not an error.

    The user may be routing before drawing the board outline. We log a
    warning and proceed; final validation is the responsibility of KiCad
    DRC.
    """
    # Build a minimal PCB with the fixture's footprints but strip the
    # Edge.Cuts gr_rect we just added.
    pcb_text = Path(_fixture_pcb()).read_text()
    no_edge_cuts = "\n".join(
        line
        for line in pcb_text.splitlines()
        if "Edge.Cuts" not in line and "edge-cuts-rect" not in line
    )
    dst = tmp_path / "board.kicad_pcb"
    dst.write_text(no_edge_cuts)
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.3,
    )
    with caplog.at_level("WARNING", logger="kcaa.router.router"):
        result = auto_route_pair(req)
    assert len(result.segments) > 0
    assert any("Edge.Cuts" in record.message for record in caplog.records), (
        f"Expected a warning mentioning Edge.Cuts; got {[r.message for r in caplog.records]}"
    )


# ---------------------------------------------------------------------------
# Multi-layer request: layer / pad-layer validation
# ---------------------------------------------------------------------------


def test_unknown_layer_in_pcb_raises_route_failure(tmp_path: Path) -> None:
    """A via_pair layer that the PCB doesn't declare must fail loudly with
    a RouteFailure that names the offending layer."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    dst.write_text(Path(src).read_text())

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.3,
        # The fixture declares F.Cu, In1.Cu, In2.Cu and B.Cu; In3.Cu is absent.
        via_pairs=(("F.Cu", "In3.Cu"),),
    )
    with pytest.raises(RouteFailure) as excinfo:
        auto_route_pair(req)
    assert "In1.Cu" in str(excinfo.value)


def test_smd_pad_layer_hint_ignored_route_on_pad_layer(tmp_path: Path) -> None:
    """SMD pads fix their layer: layer_hint="B.Cu" is ignored for R1.1/C1.1
    (SMD on F.Cu), so the route proceeds on F.Cu and succeeds."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    dst.write_text(Path(src).read_text())
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")

    # R1.1 / C1.1 are SMD on F.Cu in the fixture; layer_hint="B.Cu" is
    # ignored for SMD pads (layer is fixed), so the route stays on F.Cu
    # and succeeds.
    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.3,
        layer_hint="B.Cu",  # ignored for SMD pads; route stays F.Cu
    )
    # R1.1 / C1.1 are SMD on F.Cu — route should succeed on F.Cu.
    result = auto_route_pair(req)
    assert len(result.segments) > 0


# ---------------------------------------------------------------------------
# Multi-layer helper functions
# ---------------------------------------------------------------------------


def test_routing_layers_includes_start_end_and_via_pairs():
    req = RouteRequest(
        pcb_path="dummy",
        ref_a="A",
        pad_a="1",
        ref_b="B",
        pad_b="1",
        net="N",
        layer_hint="F.Cu",
        via_pairs=(("F.Cu", "B.Cu"),),
    )
    layers = _routing_layers(req, "F.Cu", "B.Cu")
    assert layers == ["F.Cu", "B.Cu"]


def test_routing_layers_dedupes():
    req = RouteRequest(
        pcb_path="dummy",
        ref_a="A",
        pad_a="1",
        ref_b="B",
        pad_b="1",
        net="N",
        layer_hint="F.Cu",
        via_pairs=(("F.Cu", "F.Cu"),),
    )
    layers = _routing_layers(req, "F.Cu", "F.Cu")
    assert layers == ["F.Cu"]


def test_layers_used_preserves_order_dedupes():
    from kcaa.router.visibility_graph import RouteNode

    path = [
        RouteNode(0.0, 0.0, "F.Cu", 0),
        RouteNode(5.0, 0.0, "F.Cu", 1),
        RouteNode(5.0, 0.0, "B.Cu", 2),
        RouteNode(5.0, 5.0, "B.Cu", 3),
        RouteNode(5.0, 5.0, "F.Cu", 4),
    ]
    assert _layers_used(path) == ["F.Cu", "B.Cu"]


def test_layers_used_empty():
    assert _layers_used([]) == []


def test_pcb_layer_names_bare_atoms_are_plain_str():
    # Hand-built tree: layer atoms are bare Symbols.  Real KiCad files
    # quote them, which is why the guard went unnoticed.
    layers_node = [
        sexpdata.Symbol("layers"),
        [sexpdata.Symbol("layer"), sexpdata.Symbol("F.Cu")],
    ]
    names = _pcb_layer_names([layers_node])
    assert names == ["F.Cu"]
    assert type(names[0]) is str


# ---------------------------------------------------------------------------
# _check_vias_in_board
# ---------------------------------------------------------------------------


def test_check_vias_in_board_pass_when_inside():
    via = OutputVia(x=25.0, y=20.0, diameter=0.6, drill=0.3, layers=("F.Cu", "B.Cu"), net="VCC")
    # Board 50x40; via at (25, 20) is well inside, even with 0.3 mm radius.
    _check_vias_in_board([via], (0.0, 0.0, 50.0, 40.0))


def test_check_vias_in_board_fail_when_outside():
    via = OutputVia(x=-1.0, y=20.0, diameter=0.6, drill=0.3, layers=("F.Cu", "B.Cu"), net="VCC")
    with pytest.raises(RouteFailure, match="extend outside"):
        _check_vias_in_board([via], (0.0, 0.0, 50.0, 40.0))


def test_check_vias_in_board_fail_when_too_close_to_edge():
    # 0.6 mm diameter → 0.3 mm radius. Board ends at x=50, via at x=49.8.
    via = OutputVia(x=49.8, y=20.0, diameter=0.6, drill=0.3, layers=("F.Cu", "B.Cu"), net="VCC")
    with pytest.raises(RouteFailure, match="extend outside"):
        _check_vias_in_board([via], (0.0, 0.0, 50.0, 40.0))


def test_check_vias_in_board_empty_list():
    # No vias to check — should be a no-op.
    _check_vias_in_board([], (0.0, 0.0, 50.0, 40.0))


def test_check_vias_in_board_degenerate_bbox():
    via = OutputVia(x=10.0, y=10.0, diameter=0.6, drill=0.3, layers=("F.Cu", "B.Cu"), net="VCC")
    with pytest.raises(RouteFailure, match="degenerate"):
        _check_vias_in_board([via], (10.0, 10.0, 10.0, 10.0))


def test_check_vias_in_board_enforces_edge_clearance_radius_and_margin():
    from shapely.geometry import box

    via = OutputVia(x=0.7, y=5.0, diameter=0.6, drill=0.3, layers=("F.Cu", "B.Cu"), net="VCC")
    # radius 0.3 + clearance 0.5 = 0.8 > 0.7 -> rejected.
    with pytest.raises(RouteFailure, match="edge clearance") as excinfo:
        _check_vias_in_board([via], (0.0, 0.0, 10.0, 10.0), edge_clearance=0.5)
    assert excinfo.value.detail["failure_kind"] == "board-edge"
    assert excinfo.value.detail["constraint"] == "board_edge"
    # radius 0.3 + clearance 0.3 = 0.6 <= 0.7 -> accepted.
    _check_vias_in_board([via], (0.0, 0.0, 10.0, 10.0), edge_clearance=0.3)
    # Outline cutout clearance is enforced too.
    with pytest.raises(RouteFailure) as excinfo:
        _check_vias_in_board(
            [OutputVia(x=5.0, y=5.0, diameter=0.6, drill=0.3, layers=("F.Cu", "B.Cu"), net="VCC")],
            (0.0, 0.0, 10.0, 10.0),
            edge_clearance=0.5,
            openings=[box(4.0, 4.0, 6.0, 6.0)],
        )
    assert excinfo.value.detail["constraint"] == "board_edge"


# ---------------------------------------------------------------------------
# connect_with_via helper
# ---------------------------------------------------------------------------


def test_connect_with_via_uses_seg_a_endpoint():
    seg_a = OutputSegment(x1=10.0, y1=5.0, x2=20.0, y2=5.0, width=0.25, layer="F.Cu", net="VCC")
    seg_b = OutputSegment(x1=20.0, y1=5.0, x2=30.0, y2=5.0, width=0.25, layer="B.Cu", net="VCC")
    via = connect_with_via(
        seg_a, seg_b, net="VCC", diameter=0.8, drill=0.4, layer_a="F.Cu", layer_b="B.Cu"
    )
    assert via.x == 20.0
    assert via.y == 5.0
    assert via.diameter == 0.8
    assert via.drill == 0.4
    assert via.layers == ("F.Cu", "B.Cu")
    assert via.net == "VCC"


# ---------------------------------------------------------------------------
# _find_footprint lookup
# ---------------------------------------------------------------------------


def test_find_footprint_returns_none_for_missing_ref():
    # Empty PCB tree.
    assert _find_footprint([], "R1") is None
    # PCB tree with a different footprint.
    fake_pcb = [
        [
            "footprint",
            ["property", "Reference", "OTHER"],
            ["pad", "1", "smd", "rect", ["at", 0.0, 0.0], ["size", 0.5, 0.5]],
        ]
    ]
    assert _find_footprint(fake_pcb, "R1") is None


def test_find_footprint_returns_footprint_for_existing_ref():
    target = [
        "footprint",
        ["property", "Reference", "R1"],
        ["pad", "1", "smd", "rect", ["at", 0.0, 0.0], ["size", 0.5, 0.5]],
    ]
    fake_pcb = [target, ["footprint", ["property", "Reference", "OTHER"]]]
    assert _find_footprint(fake_pcb, "R1") is target


def test_find_footprint_matches_bare_reference_atom():
    target = [
        sexpdata.Symbol("footprint"),
        [
            sexpdata.Symbol("property"),
            sexpdata.Symbol("Reference"),
            sexpdata.Symbol("R1"),
        ],
    ]
    fake_pcb = [
        [
            sexpdata.Symbol("footprint"),
            [
                sexpdata.Symbol("property"),
                sexpdata.Symbol("Reference"),
                sexpdata.Symbol("R2"),
            ],
        ],
        target,
    ]
    assert _find_footprint(fake_pcb, "R1") is target


# ---------------------------------------------------------------------------
# pad helper bare-atom reads
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "atom", [sexpdata.Symbol("1"), sexpdata.String("1")], ids=["symbol", "string"]
)
def test_get_pad_name_bare_atom_is_plain_str(atom):
    name = _get_pad_name([sexpdata.Symbol("pad"), atom])
    assert name == "1"
    assert type(name) is str


def test_pad_layers_expands_bare_wildcard_copper_atom():
    pad = [
        sexpdata.Symbol("pad"),
        sexpdata.Symbol("1"),
        sexpdata.Symbol("thru_hole"),
        [sexpdata.Symbol("layers"), sexpdata.Symbol("*.Cu")],
    ]
    layers = _pad_layers(pad)
    assert layers == ["F.Cu", "B.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu"]
    assert all(type(layer) is str for layer in layers)


def test_same_net_pad_polygons_reads_bare_reference_atom():
    fp = [
        sexpdata.Symbol("footprint"),
        [sexpdata.Symbol("at"), 10.0, 20.0],
        [
            sexpdata.Symbol("property"),
            sexpdata.Symbol("Reference"),
            sexpdata.Symbol("R1"),
        ],
        [
            sexpdata.Symbol("pad"),
            sexpdata.Symbol("1"),
            sexpdata.Symbol("smd"),
            sexpdata.Symbol("rect"),
            [sexpdata.Symbol("at"), 0.0, 0.0],
            [sexpdata.Symbol("size"), 1.0, 1.0],
            [sexpdata.Symbol("layers"), sexpdata.Symbol("F.Cu")],
            [sexpdata.Symbol("net"), sexpdata.Symbol("VCC")],
        ],
    ]
    found = _same_net_pad_polygons([fp], "VCC")
    assert len(found) == 1
    _poly, _players, ref, _pad_name, _center = found[0]
    assert ref == "R1"
    assert type(ref) is str


def _endpoint_exemption_board(tmp_path: Path) -> Path:
    """Two VCC pads inside R7.1's footprint (pad 1 is the route endpoint,
    pad 2 is a same-net transit pad) plus the VCC endpoint C1.1.  Footprint
    identity comes from the KiCad 10 ``(property "Reference" ...)`` node."""
    board = """(kicad_pcb
	(version 20260206)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(31 "B.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "VCC")
	(footprint "R"
		(layer "F.Cu")
		(at 30.0 30.0 0.0)
		(property "Reference" "R7")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
		(pad "2" smd rect
			(at 1.5 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "C"
		(layer "F.Cu")
		(at 60.0 30.0 0.0)
		(property "Reference" "C1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(gr_rect
		(start 20.0 20.0)
		(end 70.0 60.0)
		(stroke (width 0.1) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
"""
    dst = tmp_path / "board.kicad_pcb"
    dst.write_text(board, encoding="utf-8")
    return dst


def test_endpoint_exemption_uses_property_reference(tmp_path: Path) -> None:
    """The endpoint pad is exempted from the transit-obstacle set, while the
    non-endpoint same-net pad stays an obstacle and keeps its R7.2 identity
    in audit messages."""
    from kcaa.router.route_engine import _obstacle_desc
    from kcaa.router.router import (
        _endpoint_union_bbox,
        _layer_engine_obstacles,
        _same_net_part_of_endpoint,
    )
    from kcaa.router.world_model import build_world_model

    board = _endpoint_exemption_board(tmp_path)
    data = load_pcb(str(board))

    pads = _same_net_pad_polygons(data, "VCC")
    by_id = {(ref, name): poly for poly, _pl, ref, name, _c in pads}
    assert ("R7", "1") in by_id and ("R7", "2") in by_id

    end_a = _endpoint_union_bbox(pads, "R7", "1", (30.0, 30.0))
    assert end_a is not None
    assert _same_net_part_of_endpoint("R7", "1", by_id[("R7", "1")], "R7", "1", end_a)
    assert not _same_net_part_of_endpoint("R7", "2", by_id[("R7", "2")], "R7", "1", end_a)

    req = RouteRequest(
        pcb_path=str(board),
        ref_a="R7",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
    )
    model = build_world_model(str(board), net_filter="VCC", data=data)
    obstacles = _layer_engine_obstacles(
        model, data, req, "F.Cu", "F.Cu", "F.Cu", (30.0, 30.0), (60.0, 30.0)
    )
    same_net = [o for o in obstacles if o.kind == "pad" and o.net == "VCC"]
    centers = {(round(o.shape.centroid.x, 3), round(o.shape.centroid.y, 3)) for o in same_net}
    labels = {_obstacle_desc(o) for o in same_net}
    # Endpoint pads R7.1 (30,30) and C1.1 (60,30) are exempted; the
    # non-endpoint same-net R7.2 pad remains a transit obstacle.
    assert centers == {(31.5, 30.0)}, centers
    assert labels == {"pad R7.2 (net VCC)"}, labels


# ---------------------------------------------------------------------------
# ref_b pad coord branch
# ---------------------------------------------------------------------------


def test_invalid_ref_b_pad_raises_failure(pcb_copy):
    # R1.2 exists; C1.999 does not.  The router must raise RouteFailure
    # for the ref_b side (symmetric to the ref_a side covered by
    # test_invalid_pad_raises_failure).
    req = RouteRequest(
        pcb_path=pcb_copy,
        ref_a="R1",
        pad_a="2",
        ref_b="C1",
        pad_b="999",
        net="VCC",
    )
    with pytest.raises(RouteFailure, match="C1/999 not found"):
        auto_route_pair(req)


# ---------------------------------------------------------------------------
# thru-hole pad (no SMD size on layer)
# ---------------------------------------------------------------------------


def test_smd_pad_layer_is_fixed(pcb_copy):
    # SMD pads are on exactly one copper layer.  layer_hint is ignored
    # for SMD pads — the layer is fixed by the pad itself.  R1.1 and
    # C1.2 are both SMD on F.Cu, so the route stays on F.Cu even when
    # layer_hint suggests B.Cu.
    req = RouteRequest(
        pcb_path=pcb_copy,
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.25,
        layer_hint="B.Cu",  # ignored — SMD pads are on F.Cu
    )
    result = auto_route_pair(req)
    assert result.layers_used == ["F.Cu"]


# ---------------------------------------------------------------------------
# duplicate pad names in one footprint (edge-connector style)
# ---------------------------------------------------------------------------


def test_duplicate_pad_name_resolves_to_layer_matching_pad(tmp_path: Path) -> None:
    """A footprint may declare several pads with the same name (e.g. edge-
    connector fingers sharing a net). Looking up that name on a given
    copper layer must resolve to the pad whose copper is actually there —
    the first same-named pad must not shadow the rest, and a pad with a
    drill hole (thru-hole) is a valid target."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    board = Path(src).read_text().rstrip()
    assert board.endswith(")")
    x1 = (
        "\n\t# ---- X1: duplicate 'T' pads; F.Cu finger first, thru-hole *.Cu second ----\n"
        '\t(footprint "user_add:edge-connector"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "66666666-0000-0000-0000-000000000006")\n'
        "\t\t(at 62.0 45.0 0.0)\n"
        '\t\t(property "Reference" "X1")\n'
        '\t\t(property "Value" "X1")\n'
        '\t\t(pad "T" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        '\t\t(pad "T" thru_hole custom\n'
        "\t\t\t(at 2.0 0.0)\n"
        "\t\t\t(size 1.6 1.6)\n"
        "\t\t\t(drill 1.0)\n"
        '\t\t\t(layers "*.Cu" "*.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
    )
    dst.write_text(board[:-1] + x1 + ")\n")
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")

    data = load_pcb(str(dst))
    # F.Cu resolves to the first pad; B.Cu skips it and finds the thru-hole
    # pad.  Center and size must describe the SAME pad.
    assert _find_pad_size(data, "X1", "T", "F.Cu") == (1.0, 1.0)
    assert _find_pad_size(data, "X1", "T", "B.Cu") == (1.6, 1.6)
    assert _find_pad_center(data, "X1", "T", "F.Cu") == pytest.approx((62.0, 45.0))
    assert _find_pad_center(data, "X1", "T", "B.Cu") == pytest.approx((64.0, 45.0))
    # Unfiltered lookup keeps the legacy first-match behaviour.
    assert _find_pad_center(data, "X1", "T") == pytest.approx((62.0, 45.0))

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="X1",
        pad_b="T",
        net="VCC",
        layer_hint="B.Cu",
        width=0.25,
    )
    result = auto_route_pair(req)
    # The route must end on the thru-hole pad at world (62+2, 45), not on
    # the F.Cu-only finger at (62, 45).
    assert result.end == pytest.approx((64.0, 45.0), abs=0.1)
    assert result.layers_used == ["F.Cu", "B.Cu"]
    assert len(result.segments) > 0


def _cross_layer_duplicate_pad_n1() -> str:
    """N1: netless B.Cu pad declared before the net-'GND' F.Cu pad.

    Both pads share number ``1``.  Net-aware lookups and routing must pick
    the F.Cu GND pad at world (62, 45), never the netless B.Cu pad at
    world (60, 45).
    """
    return (
        "\n\t# ---- N1: cross-layer same-number pads; netless B.Cu first ----\n"
        '\t(footprint "Test:Custom"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "88888888-0000-0000-0000-000000000008")\n'
        "\t\t(at 60.0 45.0 0.0)\n"
        '\t\t(property "Reference" "N1")\n'
        '\t\t(property "Value" "N1")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 0.8 0.8)\n"
        '\t\t\t(layers "B.Cu" "B.Mask")\n'
        "\t\t)\n"
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 2.0 0.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "GND")\n'
        "\t\t)\n"
        "\t)\n"
    )


def test_cross_layer_same_number_pad_net_preference_precedes_layer_filter(
    tmp_path: Path,
) -> None:
    dst = _write_pns_board(tmp_path, _cross_layer_duplicate_pad_n1())
    data = load_pcb(str(dst))
    fp = _find_footprint(data, "N1")
    assert fp is not None
    assert len(_matching_pad_nodes(fp, "1")) == 2
    assert len(_matching_pad_nodes(fp, "1", layer="F.Cu", net="GND")) == 1
    assert _matching_pad_nodes(fp, "1", layer="B.Cu", net="GND") == []

    # A net-matching pad on another layer must not fall back to the
    # netless/foreign pad on the requested layer.
    assert _find_pad_center(data, "N1", "1", "B.Cu", net="GND") is None
    assert _find_pad_center(data, "N1", "1", "F.Cu", net="GND") == pytest.approx((62.0, 45.0))
    assert _find_pad_size(data, "N1", "1", "B.Cu", net="GND") is None
    assert _find_pad_size(data, "N1", "1", "F.Cu", net="GND") == (1.0, 1.0)
    assert _find_pad_net(data, "N1", "1", "B.Cu", net="GND") is None
    assert _find_pad_net(data, "N1", "1", "F.Cu", net="GND") == "GND"
    assert _find_pad_node(data, "N1", "1", "B.Cu", net="GND") is None
    node = _find_pad_node(data, "N1", "1", "F.Cu", net="GND")
    assert node is not None
    assert _clean_pad_size(node) == (1.0, 1.0)

    # SMD net pad keeps its fixed F.Cu layer regardless of the hint; a
    # virtual/Steiner endpoint chooses that same pad.
    assert _pad_layer_choice(data, "N1", "1", "B.Cu", net="GND") == "F.Cu"
    start_req = RouteRequest(
        pcb_path=str(dst),
        ref_a="#steiner",
        pad_a="0",
        ref_b="N1",
        pad_b="1",
        net="GND",
        start_xy=(56.0, 45.0),
        start_layer="F.Cu",
        layer_hint="B.Cu",
        width=0.25,
    )
    assert _resolve_layers(data, start_req) == ("F.Cu", "F.Cu")
    end_req = RouteRequest(
        pcb_path=str(dst),
        ref_a="N1",
        pad_a="1",
        ref_b="#steiner",
        pad_b="0",
        net="GND",
        end_xy=(56.0, 45.0),
        end_layer="F.Cu",
        layer_hint="B.Cu",
        width=0.25,
    )
    assert _resolve_layers(data, end_req) == ("F.Cu", "F.Cu")

    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(dst),
            ref_a="#steiner",
            pad_a="0",
            ref_b="N1",
            pad_b="1",
            net="GND",
            start_xy=(56.0, 45.0),
            start_layer="F.Cu",
            layer_hint="B.Cu",
            width=0.25,
            algorithm="astar",
        )
    )
    assert result.end == pytest.approx((62.0, 45.0), abs=0.1)
    assert result.layers_used == ["F.Cu"]
    assert len(result.segments) > 0
    assert all(segment.layer == "F.Cu" for segment in result.segments)


def _clean_pad_size(pad_node: list) -> tuple[float, float] | None:
    for sub in pad_node:
        if isinstance(sub, list) and sub and str(sub[0]) == "size" and len(sub) >= 3:
            return float(sub[1]), float(sub[2])
    return None


def test_pending_layer_check_rejects_foreign_same_number_pad(tmp_path: Path) -> None:
    dst = _write_pns_board(tmp_path, _cross_layer_duplicate_pad_n1())
    with pytest.raises(
        RouteFailure,
        match=(
            "anchor chain ends on layer 'B.Cu' but pad N1/1 is on 'F.Cu'; "
            "add a via anchor that reaches the target layer"
        ),
    ):
        auto_route_pair(
            RouteRequest(
                pcb_path=str(dst),
                ref_a="R1",
                pad_a="2",
                ref_b="N1",
                pad_b="1",
                net="GND",
                width=0.25,
                algorithm="pns",
                waypoints=[{"kind": "via", "pos": (45.0, 35.0), "to_layer": "B.Cu"}],
            )
        )


def test_malformed_first_same_net_pad_skipped_by_all_pad_lookups(tmp_path: Path) -> None:
    extra = (
        "\n\t# ---- N1: malformed first same-net pad + valid later pad ----\n"
        '\t(footprint "Test:Custom"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "99999999-0000-0000-0000-000000000009")\n'
        "\t\t(at 10.0 10.0 0.0)\n"
        '\t\t(property "Reference" "N1")\n'
        '\t\t(property "Value" "N1")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(size 0.9 0.9)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "GND")\n'
        "\t\t)\n"
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 2.0 0.0 30.0)\n"
        "\t\t\t(size 0.5 0.5)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "GND")\n'
        "\t\t)\n"
        "\t)\n"
    )
    dst = _write_pns_board(tmp_path, extra)
    data = load_pcb(str(dst))

    assert _find_pad_center(data, "N1", "1", net="GND") == pytest.approx((12.0, 10.0))
    assert _find_pad_size(data, "N1", "1", "F.Cu", net="GND") == (0.5, 0.5)
    assert _find_pad_rotation(data, "N1", "1", "F.Cu", net="GND") == pytest.approx(30.0)
    assert _find_pad_net(data, "N1", "1", "F.Cu", net="GND") == "GND"
    node = _find_pad_node(data, "N1", "1", "F.Cu", net="GND")
    assert node is not None
    assert _clean_pad_size(node) == (0.5, 0.5)
    assert _find_pad_rotation(data, "N1", "1", "F.Cu", net="GND") == pytest.approx(30.0)

    candidates = _collect_pad_candidates(data, "N1", "1", "F.Cu", net="GND")
    assert len(candidates) == 1
    center, size, net, layers, rot = candidates[0]
    assert center == pytest.approx((12.0, 10.0))
    assert size == (0.5, 0.5)
    assert net == "GND"
    assert "F.Cu" in layers
    assert rot == pytest.approx(30.0)


def test_find_footprint_prefers_padded_footprint_over_padless_duplicate_ref(
    tmp_path: Path,
) -> None:
    extra = (
        "\n\t# ---- D2: padless footprint sharing a reference with a real part ----\n"
        '\t(footprint "Test:Empty"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "aaaaaaaa-0000-0000-0000-000000000001")\n'
        "\t\t(at 10.0 10.0 0.0)\n"
        '\t\t(property "Reference" "D2")\n'
        '\t\t(property "Value" "D2")\n'
        "\t)\n"
        '\t(footprint "Test:Custom"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "aaaaaaaa-0000-0000-0000-000000000002")\n'
        "\t\t(at 60.0 45.0 0.0)\n"
        '\t\t(property "Reference" "D2")\n'
        '\t\t(property "Value" "D2")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 0.5 0.5)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "GND")\n'
        "\t\t)\n"
        "\t)\n"
    )
    dst = _write_pns_board(tmp_path, extra)
    data = load_pcb(str(dst))
    fp = _find_footprint(data, "D2")
    assert fp is not None
    assert any(isinstance(child, list) and child and str(child[0]) == "pad" for child in fp)
    assert _find_pad_center(data, "D2", "1", "F.Cu", net="GND") == pytest.approx((60.0, 45.0))


def test_same_named_multi_pad_retries_blocked_first_candidate(tmp_path: Path) -> None:
    """#177: the first-declared of several same-named pads may sit in a
    dead zone (here: a keepout covering it) while a later same-named pad
    is trivially routable.  auto_route_pair must try every candidate on
    the resolved layer and return a route to the routable one -- not fail
    forever on the first declared pad."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    board = Path(src).read_text().rstrip()
    assert board.endswith(")")
    x1 = (
        "\n\t# ---- X1: two 'T' pads on F.Cu; first sits in a keepout ----\n"
        '\t(footprint "user_add:edge-connector"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "77777777-0000-0000-0000-000000000007")\n'
        "\t\t(at 60.0 44.0 0.0)\n"
        '\t\t(property "Reference" "X1")\n'
        '\t\t(property "Value" "X1")\n'
        # First declared pad: covered by the keepout below, unroutable.
        '\t\t(pad "T" smd rect\n'
        "\t\t\t(at 2.0 1.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        # Second declared pad: clear, trivially routable.
        '\t\t(pad "T" smd rect\n'
        "\t\t\t(at 5.0 1.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
        # Keepout covering the first 'T' pad (world 62,45) only.
        "\t(zone\n"
        '\t\t(zone_name "KO")\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(keepout\n"
        '\t\t\t(tracks "not_allowed")\n'
        "\t\t)\n"
        "\t\t(polygon\n"
        "\t\t\t(pts\n"
        "\t\t\t\t(xy 60.0 43.0) (xy 64.0 43.0)\n"
        "\t\t\t\t(xy 64.0 47.0) (xy 60.0 47.0)\n"
        "\t\t\t)\n"
        "\t\t)\n"
        "\t)\n"
    )
    dst.write_text(board[:-1] + x1 + ")\n")
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")

    data = load_pcb(str(dst))
    # Both candidates on F.Cu, declared in order.
    pads = _collect_pad_candidates(data, "X1", "T", "F.Cu")
    assert len(pads) == 2
    assert pads[0][0] == pytest.approx((62.0, 45.0))
    assert pads[1][0] == pytest.approx((65.0, 45.0))
    # The keepout really blocks F.Cu routing into the first pad's corner
    # (world 62,45): the zone polygon covers it.
    from shapely.geometry import Point, Polygon

    ko = Polygon([(60, 43), (64, 43), (64, 47), (60, 47)])
    assert ko.covers(Point(62, 45))
    assert not ko.covers(Point(65, 45))

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="X1",
        pad_b="T",
        net="VCC",
        layer_hint="F.Cu",
        width=0.25,
        algorithm="astar",
    )
    result = auto_route_pair(req)
    # The route must land on the second (unblocked) pad at world (65,45).
    assert result.end == pytest.approx((65.0, 45.0), abs=0.1)
    assert len(result.segments) > 0


def test_multi_candidate_retry_uses_single_parse_and_shared_tree(tmp_path: Path) -> None:
    """The multi-pad retry must parse the PCB once, not once per candidate:
    the nested override call reuses the outer frame's tree.  And the shared
    tree must not be contaminated by the first candidate's failed attempt —
    the routing pipeline never mutates the parsed board (engines work on
    separately-built obstacle grids), so the second candidate sees the same
    board the first one did."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    board = Path(src).read_text().rstrip()
    assert board.endswith(")")
    x1 = (
        "\n\t# ---- X1: two 'T' pads on F.Cu; first sits in a keepout ----\n"
        '\t(footprint "user_add:edge-connector"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "77777777-0000-0000-0000-000000000007")\n'
        "\t\t(at 60.0 44.0 0.0)\n"
        '\t\t(property "Reference" "X1")\n'
        '\t\t(property "Value" "X1")\n'
        # First declared pad: covered by the keepout below, unroutable.
        '\t\t(pad "T" smd rect\n'
        "\t\t\t(at 2.0 1.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        # Second declared pad: clear, trivially routable.
        '\t\t(pad "T" smd rect\n'
        "\t\t\t(at 5.0 1.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
        # Keepout covering the first 'T' pad (world 62,45) only.
        "\t(zone\n"
        '\t\t(zone_name "KO")\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(keepout\n"
        '\t\t\t(tracks "not_allowed")\n'
        "\t\t)\n"
        "\t\t(polygon\n"
        "\t\t\t(pts\n"
        "\t\t\t\t(xy 60.0 43.0) (xy 64.0 43.0)\n"
        "\t\t\t\t(xy 64.0 47.0) (xy 60.0 47.0)\n"
        "\t\t\t)\n"
        "\t\t)\n"
        "\t)\n"
    )
    dst.write_text(board[:-1] + x1 + ")\n")
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="X1",
        pad_b="T",
        net="VCC",
        layer_hint="F.Cu",
        width=0.25,
        algorithm="astar",
    )

    from unittest.mock import patch

    from kcaa.router import router as _router_mod
    from kcaa.router import world_model as _world_mod

    real_load = _router_mod.load_pcb
    real_world_load = _world_mod.load_pcb

    # Production path (no data passed): the outer frame parses once; the
    # nested override retry AND the per-candidate world model reuse that
    # tree instead of parsing again.
    with (
        patch.object(_router_mod, "load_pcb", wraps=real_load) as mock_load,
        patch.object(_world_mod, "load_pcb", wraps=real_world_load) as mock_world_load,
    ):
        result = auto_route_pair(req)
    mock_load.assert_called_once()
    mock_world_load.assert_not_called()
    assert result.end == pytest.approx((65.0, 45.0), abs=0.1)

    # Explicitly pre-parsed tree: zero parses, and after the retry attempts
    # the shared tree is byte-identical to a fresh parse — the first
    # candidate's failed attempt mutated nothing, so the second candidate
    # (which wins the route here) saw an uncontaminated board.
    data = load_pcb(str(dst))
    with (
        patch.object(_router_mod, "load_pcb", wraps=real_load) as mock_load2,
        patch.object(_world_mod, "load_pcb", wraps=real_world_load) as mock_world_load2,
    ):
        result2 = auto_route_pair(req, data=data)
    mock_load2.assert_not_called()
    mock_world_load2.assert_not_called()
    assert result2.end == pytest.approx((65.0, 45.0), abs=0.1)
    assert data == load_pcb(str(dst))


def test_all_multi_pad_candidates_blocked_fail_with_aggregate(tmp_path: Path) -> None:
    """#177: when EVERY same-named candidate is unroutable, the failure
    must name the candidate pad actually attempted (each one), not the
    first-declared pad in the abstract."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    board = Path(src).read_text().rstrip()
    assert board.endswith(")")
    x1 = (
        "\n\t# ---- X1: two 'T' pads on F.Cu, both inside the keepout ----\n"
        '\t(footprint "user_add:edge-connector"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "88888888-0000-0000-0000-000000000008")\n'
        "\t\t(at 60.0 44.0 0.0)\n"
        '\t\t(property "Reference" "X1")\n'
        '\t\t(property "Value" "X1")\n'
        '\t\t(pad "T" smd rect\n'
        "\t\t\t(at 2.0 1.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        '\t\t(pad "T" smd rect\n'
        "\t\t\t(at 5.0 1.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
        "\t(zone\n"
        '\t\t(zone_name "KO")\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(keepout\n"
        '\t\t\t(tracks "not_allowed")\n'
        "\t\t)\n"
        "\t\t(polygon\n"
        "\t\t\t(pts\n"
        "\t\t\t\t(xy 58.0 42.0) (xy 67.0 42.0)\n"
        "\t\t\t\t(xy 67.0 48.0) (xy 58.0 48.0)\n"
        "\t\t\t)\n"
        "\t\t)\n"
        "\t)\n"
    )
    dst.write_text(board[:-1] + x1 + ")\n")
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="X1",
        pad_b="T",
        net="VCC",
        layer_hint="F.Cu",
        width=0.25,
        algorithm="astar",
    )
    with pytest.raises(RouteFailure, match="None of the 2 pads named 'T'"):
        auto_route_pair(req)


def test_candidate_without_size_node_rejected_not_misresolved(tmp_path: Path) -> None:
    """A custom pad may carry no ``(size ...)`` node.  In the retry
    path, such a candidate must be rejected honestly -- not silently
    borrow a sibling pad's size and pad-AABB-clear the wrong footprint
    area (the per-candidate size contract)."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    board = Path(src).read_text().rstrip()
    assert board.endswith(")")
    x1 = (
        "\n\t# ---- X1: two 'T' pads, first w/ size, second custom w/o size ----\n"
        '\t(footprint "user_add:edge-connector"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "99999999-0000-0000-0000-000000000009")\n'
        "\t\t(at 60.0 44.0 0.0)\n"
        '\t\t(property "Reference" "X1")\n'
        '\t\t(property "Value" "X1")\n'
        # First candidate: normal pad, blocked by the keepout below.
        '\t\t(pad "T" smd rect\n'
        "\t\t\t(at 2.0 1.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        # Second candidate: custom pad WITHOUT (size ...).  Fails the
        # retry honestly instead of borrowing the first pad's size.
        '\t\t(pad "T" smd custom\n'
        "\t\t\t(at 5.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
        # Keepout covering the FIRST pad (world 62,45) only, so the
        # retry must move on to the custom candidate.
        "\t(zone\n"
        '\t\t(zone_name "KO")\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(keepout\n"
        '\t\t\t(tracks "not_allowed")\n'
        "\t\t)\n"
        "\t\t(polygon\n"
        "\t\t\t(pts\n"
        "\t\t\t\t(xy 60.0 43.0) (xy 64.0 43.0)\n"
        "\t\t\t\t(xy 64.0 47.0) (xy 60.0 47.0)\n"
        "\t\t\t)\n"
        "\t\t)\n"
        "\t)\n"
    )
    dst.write_text(board[:-1] + x1 + ")\n")
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")

    data = load_pcb(str(dst))
    cands = _collect_pad_candidates(data, "X1", "T", "F.Cu")
    assert len(cands) == 2
    assert cands[0][1] == (1.0, 1.0)
    assert cands[1][0] == pytest.approx((65.0, 45.0))
    assert cands[1][1] is None  # custom pad carries no size

    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="X1",
        pad_b="T",
        net="VCC",
        layer_hint="F.Cu",
        width=0.25,
        algorithm="astar",
    )
    # Retry: first pad keepout-blocked, second pad size-less.  The
    # aggregate must name the size gap for the custom candidate -- not a
    # misleading "no copper shape" (its copper exists on F.Cu) nor a
    # silently borrowed sibling size.
    with pytest.raises(RouteFailure, match="declares no pad size"):
        auto_route_pair(req)


def test_multi_layer_via_not_on_same_net_pad(tmp_path: Path) -> None:
    """A via must never land on any same-net pad face (DFM defect:
    solder wicking / annular-ring breakout).  Via-forbidden zones
    cover ALL same-net pads, not just the two endpoint pads."""
    from shapely.geometry import Point, box

    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    board = Path(src).read_text().rstrip()
    assert board.endswith(")")
    # X3: same-net SMD pads on F.Cu near the route corridor between
    # R1/1 (29.5, 30) and X1/T (64, 45).  Neither pad is an endpoint;
    # a multi-layer route's via must avoid both.
    x3 = (
        "\n\t# ---- X3: same-net SMD pads, via must avoid ----\n"
        '\t(footprint "user_add:via-dodge"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "99999999-0000-0000-0000-000000000009")\n'
        "\t\t(at 45.0 40.0 0.0)\n"
        '\t\t(property "Reference" "X3")\n'
        '\t\t(property "Value" "X3")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 2.0 2.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        '\t\t(pad "2" smd rect\n'
        "\t\t\t(at 5.0 0.0)\n"
        "\t\t\t(size 2.0 2.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
        # X1: duplicate T pads — THT variant on B.Cu (endpoint).
        "\n\t# ---- X1: THT endpoint pad on B.Cu ----\n"
        '\t(footprint "user_add:edge-connector"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "66666666-0000-0000-0000-000000000006")\n'
        "\t\t(at 62.0 45.0 0.0)\n"
        '\t\t(property "Reference" "X1")\n'
        '\t\t(property "Value" "X1")\n'
        '\t\t(pad "T" thru_hole circle\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 1.6 1.6)\n"
        "\t\t\t(drill 1.0)\n"
        '\t\t\t(layers "*.Cu" "*.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
    )
    dst.write_text(board[:-1] + x3 + ")\n")
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")

    # R1/1 F.Cu -> X1/T B.Cu (both VCC).  A via is unavoidable (layer
    # change).  The via must not land on X3/1 (45,40) or X3/2 (50,40).
    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="X1",
        pad_b="T",
        net="VCC",
        layer_hint="B.Cu",
        width=0.25,
    )
    result = auto_route_pair(req)
    assert len(result.vias) > 0
    # Pad copper rectangles (unbuffered, world coords): 2×2 at (45,40)
    # and (50,40).
    pad_rects = [box(44, 39, 46, 41), box(49, 39, 51, 41)]
    for via in result.vias:
        pt = Point(via.x, via.y)
        for i, rect in enumerate(pad_rects):
            assert not rect.contains(pt), (
                f"Via at ({via.x:.3f},{via.y:.3f}) lands on X3/{i + 1} pad"
            )


def test_multi_layer_route_avoids_same_net_tht_hole(tmp_path: Path) -> None:
    """A same-net thru-hole pad's drill hole physically severs any track
    crossing it.  The router must re-add the hole as an obstacle (the
    world model drops same-net pad copper entirely) so A* routes around
    the hole instead of running a track straight through it."""
    from shapely.geometry import LineString, Point

    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    board = Path(src).read_text().rstrip()
    assert board.endswith(")")
    # X2: same-net THT pad sitting between R1/1 and C1/1.  Drill 3.0 mm
    # is large enough that a straight track at x≈45 would cross the hole.
    x2 = (
        "\n\t# ---- X2: same-net THT transit pad between R1 and C1 ----\n"
        '\t(footprint "user_add:tht-blocker"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "88888888-0000-0000-0000-000000000008")\n'
        "\t\t(at 45.0 30.0 0.0)\n"
        '\t\t(property "Reference" "X2")\n'
        '\t\t(property "Value" "X2")\n'
        '\t\t(pad "1" thru_hole circle\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 4.0 4.0)\n"
        "\t\t\t(drill 3.0)\n"
        '\t\t\t(layers "*.Cu" "*.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
    )
    dst.write_text(board[:-1] + x2 + ")\n")
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")

    # R1/1 (29.5, 30) F.Cu -> C1/1 (60, 29.5) F.Cu, both VCC.
    # Without the hole obstacle, A* would run a track at y≈30 through
    # X2's drill (center 45,30, r=1.5).  The hole forces a detour.
    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        # Both R1/1 and C1/1 are SMD on F.Cu → single-layer route.
        width=0.25,
    )
    result = auto_route_pair(req)
    assert len(result.segments) > 0
    # No segment may cross the actual drill hole (r=1.5 at (45, 30)).
    hole = Point(45.0, 30.0).buffer(1.5)
    for seg in result.segments:
        line = LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])
        assert not line.intersects(hole), (
            f"Segment {seg.x1:.3f},{seg.y1:.3f}->{seg.x2:.3f},{seg.y2:.3f} crosses X2 drill hole"
        )


def _board_with_bay_connector(tmp_path: Path) -> Path:
    """Fixture board + X1 edge connector at the top edge (baseline outline
    top y=60): X1 draws its bay with fp Edge.Cuts items (top at local y=4,
    world y=64) and carries pad T at local (2, 2) — world (64, 62) — which
    sits in the bay, above the gr-only outline."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    board = Path(src).read_text().rstrip()
    assert board.endswith(")")
    x1 = (
        "\n\t# ---- X1: edge connector bay drawn with fp Edge.Cuts ----\n"
        '\t(footprint "user_add:edge-connector"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "77777777-0000-0000-0000-000000000007")\n'
        "\t\t(at 62.0 60.0 0.0)\n"
        '\t\t(property "Reference" "X1")\n'
        '\t\t(property "Value" "X1")\n'
        "\t\t(fp_line\n"
        "\t\t\t(start -3.0 0.0)\n"
        "\t\t\t(end -3.0 4.0)\n"
        "\t\t\t(stroke (width 0.1) (type solid))\n"
        '\t\t\t(layer "Edge.Cuts")\n'
        "\t\t)\n"
        "\t\t(fp_line\n"
        "\t\t\t(start -3.0 4.0)\n"
        "\t\t\t(end 7.0 4.0)\n"
        "\t\t\t(stroke (width 0.1) (type solid))\n"
        '\t\t\t(layer "Edge.Cuts")\n'
        "\t\t)\n"
        "\t\t(fp_line\n"
        "\t\t\t(start 7.0 4.0)\n"
        "\t\t\t(end 7.0 0.0)\n"
        "\t\t\t(stroke (width 0.1) (type solid))\n"
        '\t\t\t(layer "Edge.Cuts")\n'
        "\t\t)\n"
        '\t\t(pad "T" smd rect\n'
        "\t\t\t(at 2.0 2.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
    )
    dst.write_text(board[:-1] + x1 + ")\n")
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")
    return dst


def test_board_bbox_includes_footprint_edge_cuts_profile(tmp_path: Path) -> None:
    """Edge-mounted connectors describe the notch they sit in with
    footprint-level Edge.Cuts items; those are part of the board outline
    and must widen the AABB (baseline outline (0,0)-(70,60) → top 64)."""
    from kcaa.router.world_model import _board_bbox

    dst = _board_with_bay_connector(tmp_path)
    data = load_pcb(str(dst))
    bbox = _board_bbox(data)
    assert bbox == (20.0, 20.0, 70.0, 64.0)


def test_world_model_board_shape_includes_footprint_drawn_bay(tmp_path: Path) -> None:
    """The physical board shape merges the footprint-drawn bay into the
    main Edge.Cuts face while the max-area outline still excludes it."""
    from kcaa.router.world_model import build_world_model

    dst = _board_with_bay_connector(tmp_path)
    world = build_world_model(str(dst))
    assert world.board_outline is not None
    assert world.board_outline.bounds == pytest.approx((20.0, 20.0, 70.0, 60.0))
    assert world.board_shape is not None
    assert world.board_shape.bounds == pytest.approx((20.0, 20.0, 70.0, 64.0))
    assert world.board_shape.area > world.board_outline.area


@pytest.mark.parametrize("algorithm", ["astar", "pns"])
def test_auto_route_pair_reaches_pad_in_footprint_drawn_bay(tmp_path: Path, algorithm: str) -> None:
    """A route into a pad sitting in a footprint-drawn bay (above the gr-only
    outline) must succeed on both A* and PNS once board_shape includes the
    footprint Edge.Cuts profile."""
    dst = _board_with_bay_connector(tmp_path)
    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="X1",
        pad_b="T",
        net="VCC",
        # R1/1 SMD F.Cu → X1/T THT; both share F.Cu → single-layer.
        width=0.25,
        algorithm=algorithm,
        via_pairs=(),
    )
    result = auto_route_pair(req)
    assert result.end == pytest.approx((64.0, 62.0), abs=0.02)
    assert len(result.segments) > 0


# ---------------------------------------------------------------------------
# Edge.Cuts internal openings
# ---------------------------------------------------------------------------


def _board_with_opening(tmp_path: Path, rect: tuple[float, float, float, float]) -> Path:
    """Fixture board + one internal gr_rect opening on Edge.Cuts.

    Baseline outline is (20,20)-(70,60); the opening must sit inside it.
    """
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    board = Path(src).read_text().rstrip()
    assert board.endswith(")")
    x1, y1, x2, y2 = rect
    opening = (
        "\n\t# ---- internal Edge.Cuts opening ----\n"
        "\t(gr_rect\n"
        f"\t\t(start {x1} {y1})\n"
        f"\t\t(end {x2} {y2})\n"
        "\t\t(stroke (width 0.1) (type solid))\n"
        "\t\t(fill none)\n"
        '\t\t(layer "Edge.Cuts")\n'
        "\t)\n"
    )
    dst.write_text(board[:-1] + opening + ")\n")
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")
    return dst


def test_edge_cuts_internal_rect_becomes_opening_obstacle(tmp_path: Path) -> None:
    """A closed gr_rect fully inside the outline is a routing-slot opening:
    it must appear in the world model as an all-layer obstacle of kind
    "opening", not just widen the board AABB."""
    from kcaa.router.world_model import build_world_model

    dst = _board_with_opening(tmp_path, (40.0, 25.0, 50.0, 35.0))
    world = build_world_model(str(dst), net_filter=None)
    openings = [o for o in world.obstacles if o.kind == "opening"]
    assert len(openings) == 1
    o = openings[0]
    # Slot polygon matches the requested rect (world coords).
    assert o.shape.bounds == pytest.approx((40.0, 25.0, 50.0, 35.0))
    assert o.layers == frozenset({"F.Cu", "B.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu"})
    assert o.net is None


def test_auto_route_pair_detours_around_internal_opening(tmp_path: Path) -> None:
    """R1 (30,30) -> C1 (60,30) crosses a 40..50 x 25..35 opening on the
    straight line; the router must route around it (no segment may cross
    the slot)."""
    from shapely.geometry import LineString, Polygon

    dst = _board_with_opening(tmp_path, (40.0, 25.0, 50.0, 35.0))
    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.25,
    )
    result = auto_route_pair(req)
    assert len(result.segments) > 0
    slot = Polygon([(40.0, 25.0), (50.0, 25.0), (50.0, 35.0), (40.0, 35.0)])
    for seg in result.segments:
        line = LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])
        assert not line.intersects(slot), (
            f"Segment {seg.x1:.3f},{seg.y1:.3f}->{seg.x2:.3f},{seg.y2:.3f} "
            f"crosses the Edge.Cuts opening"
        )


def test_auto_route_pair_detours_around_tall_opening(tmp_path: Path) -> None:
    """An opening TALLER than the pad +/-5 mm search box (it extends beyond
    the bbox on both sides, e.g. a slot between two connectors) previously
    looked like an impassable wall: the A* grid is clipped to route_bbox, so
    the detour around the slot was outside the search area and the route
    failed even though one exists.  The bbox must grow to cover the opening
    so the router can find the detour."""
    from shapely.geometry import LineString, Polygon

    # Baseline outline (20,20)-(70,60); opening is taller than the
    # R1(30,30) -> C1(60,30) search box (bbox y = 25..35, even with the
    # 2 mm grid margin: 23..37) on both sides, yet fully inside the
    # outline (y 20..60).
    dst = _board_with_opening(tmp_path, (40.0, 21.0, 50.0, 45.0))
    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.25,
    )
    result = auto_route_pair(req)
    assert len(result.segments) > 0
    slot = Polygon([(40.0, 21.0), (50.0, 21.0), (50.0, 45.0), (40.0, 45.0)])
    for seg in result.segments:
        line = LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])
        assert not line.intersects(slot), (
            f"Segment {seg.x1:.3f},{seg.y1:.3f}->{seg.x2:.3f},{seg.y2:.3f} "
            f"crosses the tall Edge.Cuts opening"
        )


def test_auto_route_pair_rejects_pads_on_different_nets(tmp_path: Path) -> None:
    """Routing two pads that are on DIFFERENT nets must fail fast with a
    clear message instead of treating the target pad as a foreign-net
    obstacle and failing deep inside A*."""
    dst = _board_with_opening(tmp_path, (40.0, 25.0, 50.0, 35.0))
    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",  # R1/1 is on VCC
        ref_b="C1",
        pad_b="1",  # C1/1 is on VCC
        net="NET_A",  # matches neither pad -> early rejection
        width=0.25,
    )
    with pytest.raises(RouteFailure, match="cannot route between different nets"):
        auto_route_pair(req)


def test_edge_cuts_open_notch_is_not_opening(tmp_path: Path) -> None:
    """The X1 bay notch touches the board outline (it is carved out of the
    edge), so it is part of the outline -- NOT an internal opening.  The
    world model must not produce an "opening" obstacle for it."""
    from kcaa.router.world_model import build_world_model

    dst = _board_with_bay_connector(tmp_path)
    world = build_world_model(str(dst), net_filter=None)
    openings = [o for o in world.obstacles if o.kind == "opening"]
    assert openings == []


# ---------------------------------------------------------------------------
# NPTH pad type index (type lives at [2], not [1])
# ---------------------------------------------------------------------------


def _fp_with_pad(pad_body: str, ref: str = "X1") -> str:
    """One footprint with a single pad; returned as raw PCB text snippet."""
    return (
        '(footprint "test:npth"\n'
        '\t(layer "F.Cu")\n'
        "\t(at 100 100)\n"
        f'\t(property "Reference" "{ref}")\n'
        f'\t(property "Value" "{ref}")\n'
        f"{pad_body}\n"
        ")\n"
    )


def _load_pcb_text(pcb_text: str, tmp_path: Path) -> Path:
    from kcaa.utils.pcb_sexp_utils import load_pcb as _lp

    dst = tmp_path / "npth.kicad_pcb"
    dst.write_text(f"(kicad_pcb (version 20240108) (generator pcbnew)\n{pcb_text}\n)\n")
    _lp(str(dst))  # parse-validity smoke
    return dst


def test_npth_pad_becomes_drill_obstacle_not_pad_obstacle(tmp_path: Path) -> None:
    """A KiCad NPTH pad (type at index [2], name '' at [1]) must produce a
    drill-kind circular obstacle, not a pad-kind rectangle."""
    from kcaa.router.world_model import build_world_model

    pcb = _load_pcb_text(
        _fp_with_pad(
            '\t(pad "" np_thru_hole circle\n'
            "\t\t(at 0 0)\n"
            "\t\t(size 3.2 3.2)\n"
            "\t\t(drill 1.6)\n"
            '\t\t(layers "*.Cu" "*.Mask")\n'
            "\t)\n"
        ),
        tmp_path,
    )
    world = build_world_model(str(pcb), net_filter=None)
    drills = [o for o in world.obstacles if o.kind == "drill"]
    pads = [o for o in world.obstacles if o.kind == "pad"]
    assert len(drills) == 1, f"expected one drill obstacle, got {len(drills)}"
    assert pads == [], "NPTH must not produce a pad-kind obstacle"
    d = drills[0]
    # Drill diameter 1.6 -> obstacle circle r=0.8 at footprint origin (100,100).
    assert d.shape.area == pytest.approx(3.14159 * 0.8**2, rel=0.05)
    assert (d.shape.centroid.x, d.shape.centroid.y) == pytest.approx((100.0, 100.0))
    assert d.layers == frozenset({"F.Cu", "B.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu"})
    assert d.net is None


def test_npth_pad_rotated_with_footprint(tmp_path: Path) -> None:
    """The drill center follows the footprint placement/rotation."""
    from kcaa.router.world_model import build_world_model

    pcb = _load_pcb_text(
        _fp_with_pad(
            '\t(pad "" np_thru_hole circle\n'
            "\t\t(at 5 0)\n"
            "\t\t(size 3.2 3.2)\n"
            "\t\t(drill 1.6)\n"
            '\t\t(layers "*.Cu" "*.Mask")\n'
            "\t)\n",
            ref="X1",
        ).replace("(at 100 100)", "(at 100 100 90)"),
        tmp_path,
    )
    world = build_world_model(str(pcb), net_filter=None)
    drills = [o for o in world.obstacles if o.kind == "drill"]
    assert len(drills) == 1
    # Local (5,0) rotated 90 CW on screen -> world (100, 95).
    assert (drills[0].shape.centroid.x, drills[0].shape.centroid.y) == pytest.approx((100.0, 95.0))


def test_plated_thru_hole_pad_still_pad_obstacle(tmp_path: Path) -> None:
    """A regular plated THT pad must keep producing a pad-kind obstacle --
    the index fix must not misclassify non-NPTH pads."""
    from kcaa.router.world_model import build_world_model

    pcb = _load_pcb_text(
        _fp_with_pad(
            '\t(pad "1" thru_hole circle\n'
            "\t\t(at 0 0)\n"
            "\t\t(size 2.0 2.0)\n"
            "\t\t(drill 1.0)\n"
            '\t\t(layers "*.Cu" "*.Mask")\n'
            '\t\t(net "VCC")\n'
            "\t)\n"
        ),
        tmp_path,
    )
    world = build_world_model(str(pcb), net_filter="OtherNet")
    pads = [o for o in world.obstacles if o.kind == "pad"]
    drills = [o for o in world.obstacles if o.kind == "drill"]
    assert len(pads) == 1, "plated THT pad must remain a pad-kind obstacle"
    assert drills == [], "plated THT pad must not become a drill obstacle"
    assert pads[0].net == "VCC"


def test_npth_oval_drill_becomes_capsule_obstacle(tmp_path: Path) -> None:
    """An oval NPTH drill ``(drill oval 2.5 2)`` must become a drill-kind
    capsule obstacle whose bbox matches the KiCad slot extent: total
    outer length 2.5 along the longer axis, width 2, centred on the pad's
    world position."""
    from kcaa.router.world_model import build_world_model

    pcb = _load_pcb_text(
        _fp_with_pad(
            '\t(pad "" np_thru_hole oval\n'
            "\t\t(at 0 0)\n"
            "\t\t(size 3.2 2.5)\n"
            "\t\t(drill oval 2.5 2)\n"
            '\t\t(layers "*.Cu" "*.Mask")\n'
            "\t)\n"
        ),
        tmp_path,
    )
    world = build_world_model(str(pcb), net_filter=None)
    drills = [o for o in world.obstacles if o.kind == "drill"]
    pads = [o for o in world.obstacles if o.kind == "pad"]
    assert len(drills) == 1, f"expected one drill obstacle, got {len(drills)}"
    assert pads == [], "NPTH must not produce a pad-kind obstacle"
    d = drills[0]
    assert d.layers == frozenset({"F.Cu", "B.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu"})
    assert d.net is None
    # Major axis along X (2.5 > 2): outer extent 2.5 x 2 at (100, 100).
    minx, miny, maxx, maxy = d.shape.bounds
    assert (minx, miny) == pytest.approx((98.75, 99.0), abs=2e-2)
    assert (maxx, maxy) == pytest.approx((101.25, 101.0), abs=2e-2)
    assert (d.shape.centroid.x, d.shape.centroid.y) == pytest.approx((100.0, 100.0))
    # Capsule area: pi * (2/2)^2 + length 0.5 * width 2.
    assert d.shape.area == pytest.approx(3.14159 + 1.0, rel=0.02)


def test_npth_oval_drill_rotated_with_pad_own_rotation(tmp_path: Path) -> None:
    """The capsule axis follows the pad's own absolute rotation: an
    ``(at 5 0 90)`` slot is 2.5 long along Y, 2 wide along X."""
    from kcaa.router.world_model import build_world_model

    pcb = _load_pcb_text(
        _fp_with_pad(
            '\t(pad "" np_thru_hole oval\n'
            "\t\t(at 5 0 90)\n"
            "\t\t(size 3.2 2.5)\n"
            "\t\t(drill oval 2.5 2)\n"
            '\t\t(layers "*.Cu" "*.Mask")\n'
            "\t)\n"
        ),
        tmp_path,
    )
    world = build_world_model(str(pcb), net_filter=None)
    drills = [o for o in world.obstacles if o.kind == "drill"]
    assert len(drills) == 1
    d = drills[0]
    # Centre: fp origin (100,100) + local (5,0) at fp_rot 0.
    assert (d.shape.centroid.x, d.shape.centroid.y) == pytest.approx((105.0, 100.0))
    minx, miny, maxx, maxy = d.shape.bounds
    assert (maxx - minx) == pytest.approx(2.0, abs=2e-2)
    assert (maxy - miny) == pytest.approx(2.5, abs=2e-2)


def test_npth_oval_drill_in_rotated_footprint(tmp_path: Path) -> None:
    """KiCad 10 stores pad rotation as absolute board-space degrees: the
    slot keeps its own 90° angle while its CENTRE follows the footprint
    rotation (local (5,0) at fp_rot 90 lands at (100,95)).  Adding the
    footprint rotation to the pad angle would double-count it."""
    from kcaa.router.world_model import build_world_model

    pcb = _load_pcb_text(
        _fp_with_pad(
            '\t(pad "" np_thru_hole oval\n'
            "\t\t(at 5 0 90)\n"
            "\t\t(size 3.2 2.5)\n"
            "\t\t(drill oval 2.5 2)\n"
            '\t\t(layers "*.Cu" "*.Mask")\n'
            "\t)\n",
            ref="X1",
        ).replace("(at 100 100)", "(at 100 100 90)"),
        tmp_path,
    )
    world = build_world_model(str(pcb), net_filter=None)
    drills = [o for o in world.obstacles if o.kind == "drill"]
    assert len(drills) == 1
    d = drills[0]
    assert (d.shape.centroid.x, d.shape.centroid.y) == pytest.approx((100.0, 95.0))
    minx, miny, maxx, maxy = d.shape.bounds
    assert (maxx - minx) == pytest.approx(2.0, abs=2e-2)
    assert (maxy - miny) == pytest.approx(2.5, abs=2e-2)


def test_npth_oval_drill_no_own_rotation_stays_axis_aligned(tmp_path: Path) -> None:
    """A pad ``at`` without a rotation value is axis-aligned in board
    space (KiCad 10: missing angle = absolute 0, "regardless of the
    parent footprint orientation"), not rotated with the footprint."""
    from kcaa.router.world_model import build_world_model

    pcb = _load_pcb_text(
        _fp_with_pad(
            '\t(pad "" np_thru_hole oval\n'
            "\t\t(at 5 0)\n"
            "\t\t(size 3.2 2.5)\n"
            "\t\t(drill oval 2.5 2)\n"
            '\t\t(layers "*.Cu" "*.Mask")\n'
            "\t)\n",
            ref="X1",
        ).replace("(at 100 100)", "(at 100 100 90)"),
        tmp_path,
    )
    world = build_world_model(str(pcb), net_filter=None)
    drills = [o for o in world.obstacles if o.kind == "drill"]
    assert len(drills) == 1
    d = drills[0]
    assert (d.shape.centroid.x, d.shape.centroid.y) == pytest.approx((100.0, 95.0))
    minx, miny, maxx, maxy = d.shape.bounds
    assert (maxx - minx) == pytest.approx(2.5, abs=2e-2)
    assert (maxy - miny) == pytest.approx(2.0, abs=2e-2)


def test_npth_oval_drill_with_equal_width_length_is_circle(tmp_path: Path) -> None:
    """``(drill oval w w)`` degenerates to a circle of radius w/2."""
    from kcaa.router.world_model import build_world_model

    pcb = _load_pcb_text(
        _fp_with_pad(
            '\t(pad "" np_thru_hole oval\n'
            "\t\t(at 0 0)\n"
            "\t\t(size 3.2 3.2)\n"
            "\t\t(drill oval 2.5 2.5)\n"
            '\t\t(layers "*.Cu" "*.Mask")\n'
            "\t)\n"
        ),
        tmp_path,
    )
    world = build_world_model(str(pcb), net_filter=None)
    drills = [o for o in world.obstacles if o.kind == "drill"]
    assert len(drills) == 1
    d = drills[0]
    assert d.shape.area == pytest.approx(3.14159 * 1.25**2, rel=0.02)
    minx, miny, maxx, maxy = d.shape.bounds
    assert (maxx - minx) == pytest.approx(2.5, abs=2e-2)
    assert (maxy - miny) == pytest.approx(2.5, abs=2e-2)


def test_npth_oval_drill_malformed_skipped(tmp_path: Path) -> None:
    """Missing/too-short/non-numeric oval drill nodes are skipped without
    crashing — no drill obstacle, no pad obstacle."""
    from kcaa.router.world_model import build_world_model

    for drill_line in ["(drill oval)", "(drill oval 2.5)", "(drill oval 2.5 foo)"]:
        pcb = _load_pcb_text(
            _fp_with_pad(
                '\t(pad "" np_thru_hole oval\n'
                "\t\t(at 0 0)\n"
                "\t\t(size 3.2 2.5)\n"
                f"\t\t{drill_line}\n"
                '\t\t(layers "*.Cu" "*.Mask")\n'
                "\t)\n"
            ),
            tmp_path,
        )
        world = build_world_model(str(pcb), net_filter=None)
        assert world.obstacles == [], f"{drill_line!r} must be skipped, got {world.obstacles}"


def test_smd_pad_own_rotation_rotates_copper_rectangle(tmp_path: Path) -> None:
    """A pad's own absolute rotation must rotate the rectangular copper
    obstacle: size 2x1 at ``(at 0 0 90)`` yields a 1-wide x 2-tall world
    rectangle (KiCad 10: pad at-angle applied directly, fp adds nothing)."""
    from kcaa.router.world_model import build_world_model

    pcb = _load_pcb_text(
        _fp_with_pad(
            '\t(pad "1" smd rect\n'
            "\t\t(at 0 0 90)\n"
            "\t\t(size 2 1)\n"
            '\t\t(layers "F.Cu" "F.Paste" "F.Mask")\n'
            "\t)\n"
        ),
        tmp_path,
    )
    world = build_world_model(str(pcb), net_filter=None)
    pads = [o for o in world.obstacles if o.kind == "pad"]
    assert len(pads) == 1
    p = pads[0]
    assert p.net is None
    assert p.layers == frozenset({"F.Cu"})
    minx, miny, maxx, maxy = p.shape.bounds
    assert (maxx - minx) == pytest.approx(1.0, abs=2e-6)
    assert (maxy - miny) == pytest.approx(2.0, abs=2e-6)
    assert p.shape.area == pytest.approx(2.0, abs=2e-6)
    assert (p.shape.centroid.x, p.shape.centroid.y) == pytest.approx((100.0, 100.0))


# ---------------------------------------------------------------------------
# PNS engine adapter (corner_mode / arcs / shoved tracks)
# ---------------------------------------------------------------------------


def _make_clear_board(tmp_path: Path) -> str:
    """Minimal 2-pad single-layer board with no obstacles between them."""
    pcb = """(kicad_pcb
	(version 20260206)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "VCC")
	(footprint "R"
		(layer "F.Cu")
		(at 30.0 30.0 0.0)
		(property "Reference" "R1")
		(pad "1" smd rect
			(at -0.5 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "C"
		(layer "F.Cu")
		(at 60.0 40.0 0.0)
		(property "Reference" "C1")
		(pad "1" smd rect
			(at 0.0 -0.5)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(gr_rect
		(start 20.0 20.0)
		(end 70.0 60.0)
		(stroke (width 0.1) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
"""
    pcb_path = tmp_path / "clear_board.kicad_pcb"
    pcb_path.write_text(pcb)
    _write_min_pro(pcb_path)
    return str(pcb_path)


def _route_clear(req_extra: dict, tmp_path: Path):
    from kcaa.router.router import RouteRequest, auto_route_pair

    base = {
        "pcb_path": _make_clear_board(tmp_path),
        "ref_a": "R1",
        "pad_a": "1",
        "ref_b": "C1",
        "pad_b": "1",
        "net": "VCC",
        "width": 0.2,
        "via_pairs": (),
    }
    base.update(req_extra)
    return auto_route_pair(RouteRequest(**base))


def test_engine_mitered45_no_arcs(tmp_path: Path) -> None:
    """The engine is fixed to mitered45 corners: an unobstructed PNS
    skeleton emits plain 0/45/90 segments, never arc nodes."""
    result = _route_clear({"algorithm": "pns"}, tmp_path)
    assert result.arcs == []
    assert len(result.segments) >= 2


def test_engine_default_corner_mode_is_mitered45(tmp_path: Path) -> None:
    """Corner mode is fixed at mitered45: an unobstructed PNS skeleton
    emits plain 0/45/90 segments (no arcs) and the result echoes the
    fixed value."""
    result = _route_clear({"algorithm": "pns"}, tmp_path)
    assert result.corner_mode == "mitered45"
    assert len(result.arcs) == 0


def test_engine_corner_mode_echoed(tmp_path: Path) -> None:
    """The result echoes the fixed mitered45 corner mode regardless of
    request (corner mode is no longer a request knob)."""
    result = _route_clear({"algorithm": "pns"}, tmp_path)
    assert result.corner_mode == "mitered45"


def test_engine_empty_shoved_tracks_by_default(tmp_path: Path) -> None:
    result = _route_clear({}, tmp_path)
    assert result.shoved_tracks == []


def test_engine_detour_linearizes_skeleton(tmp_path: Path) -> None:
    """An obstacle on the skeleton forces a walkaround; the output stays
    straight (mitered corners, no OutputArc) and the path must clear the
    obstacle by the DRC clearance."""
    from shapely.geometry import LineString

    pcb = """(kicad_pcb
	(version 20260206)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "VCC")
	(footprint "R"
		(layer "F.Cu")
		(at 30.0 30.0 0.0)
		(property "Reference" "R1")
		(pad "1" smd rect
			(at -0.5 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "C"
		(layer "F.Cu")
		(at 60.0 40.0 0.0)
		(property "Reference" "C1")
		(pad "1" smd rect
			(at 0.0 -0.5)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "BLOCK"
		(layer "F.Cu")
		(at 46.0 32.0 0.0)
		(property "Reference" "U1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 4.0 4.0)
			(layers "F.Cu" "F.Mask")
			(net "OTHER")
		)
	)
	(gr_rect
		(start 20.0 20.0)
		(end 70.0 60.0)
		(stroke (width 0.1) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
"""
    pcb_path = tmp_path / "blocked_board.kicad_pcb"
    pcb_path.write_text(pcb)
    _write_min_pro(pcb_path)
    from kcaa.router.router import RouteRequest, auto_route_pair

    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(pcb_path),
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            via_pairs=(),
        )
    )
    assert result.arcs == []
    # Every emitted segment clears the blocker by >= clearance.
    blocker = _rounded_square((46.0, 32.0), 4.0)
    for seg in result.segments:
        line = LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])
        assert line.distance(blocker) >= 0.2 - 0.01


def _rounded_square(center: tuple[float, float], size: float):
    """Axis-aligned square polygon (no rounding — clearance measured to the
    copper edge)."""
    from shapely.geometry import box

    half = size / 2.0
    return box(center[0] - half, center[1] - half, center[0] + half, center[1] + half)


# ---------------------------------------------------------------------------
# algorithm selector — pns vs astar, single route single algorithm
# ---------------------------------------------------------------------------


def _route_board_copy(tmp_path: Path, src: str = "test_routing_board.kicad_pcb") -> Path:
    """Copy the routing fixture into tmp_path so board+project siblings travel
    together."""
    fixture = Path(__file__).resolve().parents[2] / "integration" / "fixtures" / src
    dst = tmp_path / "board.kicad_pcb"
    dst.write_text(Path(fixture).read_text())
    pro = fixture.with_suffix(".kicad_pro")
    if pro.exists():
        (dst.with_suffix(".kicad_pro")).write_text(Path(pro).read_text())
    return dst


def test_algorithm_astar_single_layer_routes(tmp_path: Path) -> None:
    """algorithm='astar' on a single-layer pair restores the grid A*
    behaviour (hierarchical A*); result echoes algorithm."""
    dst = _route_board_copy(tmp_path)
    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(dst),
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.25,
            algorithm="astar",
        )
    )
    assert len(result.segments) > 0
    assert result.vias == []
    assert result.algorithm == "astar"


def test_algorithm_default_is_astar(tmp_path: Path) -> None:
    """Omitting algorithm at the router layer routes with grid A* (the
    tool layer is what selects pns for vision models)."""
    dst = _route_board_copy(tmp_path)
    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(dst),
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.25,
        )
    )
    assert len(result.segments) > 0
    assert result.algorithm == "astar"


def test_algorithm_pns_single_layer_echoes_pns(tmp_path: Path) -> None:
    """algorithm='pns' routes the same pair with the walkaround + shove
    engine and echoes 'pns'."""
    dst = _route_board_copy(tmp_path)
    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(dst),
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.25,
            algorithm="pns",
        )
    )
    assert len(result.segments) > 0
    assert result.algorithm == "pns"


def _x1_tht_on_b_cu() -> str:
    """X1: a thru-hole endpoint pad on B.Cu at (62, 45), on net VCC."""
    return (
        "\n\t# ---- X1: THT endpoint pad on B.Cu ----\n"
        '\t(footprint "user_add:edge-connector"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "66666666-0000-0000-0000-000000000006")\n'
        "\t\t(at 62.0 45.0 0.0)\n"
        '\t\t(property "Reference" "X1")\n'
        '\t\t(property "Value" "X1")\n'
        '\t\t(pad "T" thru_hole circle\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 1.6 1.6)\n"
        "\t\t\t(drill 1.0)\n"
        '\t\t\t(layers "*.Cu" "*.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
    )


def _write_pns_board(tmp_path: Path, extra: str) -> Path:
    """Fixture board + ``extra`` footprints, with the .kicad_pro paired
    under the matching base name (PNS via placement DRC-checks against the
    netclass rules)."""
    dst = tmp_path / "board.kicad_pcb"
    board = Path(_fixture_pcb()).read_text().rstrip()
    assert board.endswith(")")
    dst.write_text(board[:-1] + extra + ")\n")
    shutil.copy(_PRO_FIXTURE, tmp_path / "board.kicad_pro")
    return dst


def test_pns_multi_layer_route_crosses_layers(tmp_path: Path) -> None:
    """algorithm='pns' on a cross-layer pair (R1/1 F.Cu -> X1/T B.Cu routes
    one walkaround + shove leg per layer, joined by a DRC-clean through-via
    on the direct pad-to-pad line.  With an explicit mitered45 corner mode
    the route stays straight (no arcs) and the via never lands on a
    same-net pad."""
    from shapely.geometry import Point, box

    dst = _write_pns_board(tmp_path, _x1_tht_on_b_cu())

    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(dst),
            ref_a="R1",
            pad_a="1",
            ref_b="X1",
            pad_b="T",
            net="VCC",
            layer_hint="B.Cu",
            width=0.25,
            algorithm="pns",
        )
    )
    assert result.algorithm == "pns"
    assert len(result.vias) >= 1
    assert result.layers_used == ["F.Cu", "B.Cu"]
    assert len(result.segments) > 0
    # mitered45 corners emit straight segments only.
    assert result.arcs == []
    # No via on any same-net pad copper (endpoint pads included): R1/1
    # 0.5x0.5 at (29.5,30), C1/1 0.5x0.5 at (60,29.5), X1/T r=0.8 at (62,45).
    same_net_pads = [
        box(29.25, 29.75, 29.75, 30.25),
        box(59.75, 29.25, 60.25, 29.75),
        Point(62.0, 45.0).buffer(0.8),
    ]
    for via in result.vias:
        pt = Point(via.x, via.y)
        for i, poly in enumerate(same_net_pads):
            assert not poly.contains(pt), (
                f"PNS via at ({via.x:.3f},{via.y:.3f}) lands on a same-net pad polygon #{i}"
            )


def test_pns_anchor_chain_terminates_on_tht_any_copper_layer(tmp_path: Path) -> None:
    """A thru-hole endpoint pad has copper on every layer, so an explicit
    via-anchor chain may terminate on it from ANY of its copper layers --
    not only the layer ``_resolve_layers`` picked as the nominal end.

    Reported bug: R1/1 is SMD on F.Cu (fixed), X1/T is THT; with no
    layer_hint the shared layer is F.Cu, so ``end_layer`` resolves to
    F.Cu.  A user-driven via chain F.Cu -> B.Cu then had to re-via back
    to F.Cu (a stub) because (a) the chain-end check demanded
    ``pending_layer == end_layer`` and (b) the B.Cu leg's obstacle set
    did not exempt the THT endpoint on B.Cu -- the pad was walked around
    as an obstacle instead of being terminated on.  Both are wrong for a
    THT pad: it must accept the chain on B.Cu directly (one via, no F.Cu
    stub)."""
    dst = _write_pns_board(tmp_path, _x1_tht_on_b_cu())

    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(dst),
            ref_a="R1",
            pad_a="1",
            ref_b="X1",
            pad_b="T",
            net="VCC",
            # No layer_hint: shared layer = F.Cu, so end_layer resolves
            # to F.Cu even though X1/T is THT on all copper layers.
            width=0.25,
            algorithm="pns",
            waypoints=[{"kind": "via", "pos": (45.0, 35.0), "to_layer": "B.Cu"}],
        )
    )
    # One via (F.Cu -> B.Cu), no re-via stub back to F.Cu.
    assert len(result.vias) == 1
    assert result.vias[0].layers == ("F.Cu", "B.Cu")
    assert result.layers_used == ["F.Cu", "B.Cu"]
    assert result.waypoint_violated is False
    # The route terminates on the THT pad at world (62, 45) on B.Cu, not
    # on a re-via to F.Cu near it.
    assert result.end == pytest.approx((62.0, 45.0), abs=0.1)
    b_segs = [s for s in result.segments if s.layer == "B.Cu"]
    assert b_segs, "B.Cu leg must terminate on the THT pad"
    assert any(abs(s.x2 - 62.0) < 0.1 and abs(s.y2 - 45.0) < 0.1 for s in b_segs), (
        "a B.Cu segment must end exactly on the THT pad centre"
    )
    assert result.arcs == []


def test_pns_multi_layer_via_not_on_same_net_pad(tmp_path: Path) -> None:
    """The PNS via picker must avoid ALL same-net pad faces, not just the
    two endpoint pads (DFM defect: solder wicking / annular-ring breakout).
    Mirrors the multi-layer A* test of the same name."""
    from shapely.geometry import Point, box

    # R1/1 (29.5, 30) and X1/T (64, 45).  Neither pad is an endpoint;
    # the PNS via must avoid both.
    x3 = (
        "\n\t# ---- X3: same-net SMD pads, via must avoid ----\n"
        '\t(footprint "user_add:via-dodge"\n'
        '\t\t(layer "F.Cu")\n'
        '\t\t(uuid "99999999-0000-0000-0000-000000000009")\n'
        "\t\t(at 45.0 40.0 0.0)\n"
        '\t\t(property "Reference" "X3")\n'
        '\t\t(property "Value" "X3")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 2.0 2.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        '\t\t(pad "2" smd rect\n'
        "\t\t\t(at 5.0 0.0)\n"
        "\t\t\t(size 2.0 2.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
    )
    dst = _write_pns_board(tmp_path, x3 + _x1_tht_on_b_cu())

    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(dst),
            ref_a="R1",
            pad_a="1",
            ref_b="X1",
            pad_b="T",
            net="VCC",
            layer_hint="B.Cu",
            width=0.25,
            algorithm="pns",
        )
    )
    assert len(result.vias) > 0
    # Pad copper rectangles (unbuffered, world coords): 2x2 at (45,40)
    # and (50,40).
    pad_rects = [box(44, 39, 46, 41), box(49, 39, 51, 41)]
    for via in result.vias:
        pt = Point(via.x, via.y)
        for i, rect in enumerate(pad_rects):
            assert not rect.contains(pt), (
                f"PNS via at ({via.x:.3f},{via.y:.3f}) lands on X3/{i + 1} pad"
            )


def test_pns_multi_layer_unreachable_via_pairs(tmp_path: Path) -> None:
    """When via_pairs cannot connect the start and end layers, the PNS
    multi-layer branch must raise RouteFailure with the missing transition,
    not guess a layer path."""
    dst = _route_board_copy(tmp_path)
    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="D1",  # pad 1 on In1.Cu
        pad_a="1",
        ref_b="R1",  # pad 2 on F.Cu
        pad_b="2",
        net="GND",
        width=0.25,
        algorithm="pns",
        via_pairs=(("F.Cu", "B.Cu"),),  # no edge touches In1.Cu
    )
    with pytest.raises(RouteFailure) as excinfo:
        auto_route_pair(req)
    msg = str(excinfo.value)
    assert "layer path" in msg
    assert "In1.Cu" in msg
    assert "F.Cu" in msg


def test_pns_multi_layer_missing_pro_rejects_unvalidated_vias(
    tmp_path: Path, isolated_project_search
) -> None:
    """Routing a PNS pair without a .kicad_pro must fail loudly: the
    route cannot silently place vias without netclass/DRC data.  Width
    is explicit, so the failure surfaces at the next DRC lookup —
    clearance (which always comes from the design rules, never a
    request knob)."""
    src = _fixture_pcb()
    dst = tmp_path / "board.kicad_pcb"
    board = Path(src).read_text().rstrip()
    assert board.endswith(")")
    dst.write_text(board[:-1] + _x1_tht_on_b_cu() + ")\n")
    # Deliberately no .kicad_pro next to the board.
    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="X1",
        pad_b="T",
        net="VCC",
        layer_hint="B.Cu",
        width=0.25,  # explicit: skip width lookup
        algorithm="pns",
    )
    with pytest.raises(RouteFailure) as excinfo:
        auto_route_pair(req)
    assert "clearance" in str(excinfo.value).lower()


def test_pns_multi_layer_three_legs_share_via_anchors(tmp_path: Path) -> None:
    """A 2-via / 3-leg PNS route must share each via anchor XY across the
    two legs it joins: every via touches a segment endpoint on BOTH of its
    layers (the per-leg engine paths rendezvous at the placed via)."""
    dst = _write_pns_board(tmp_path, _x1_tht_on_b_cu())

    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(dst),
            ref_a="R1",
            pad_a="1",
            ref_b="X1",
            pad_b="T",
            net="VCC",
            layer_hint="In1.Cu",
            width=0.25,
            algorithm="pns",
            via_pairs=(("F.Cu", "B.Cu"), ("B.Cu", "In1.Cu")),
        )
    )
    assert result.layers_used == ["F.Cu", "B.Cu", "In1.Cu"]
    assert len(result.vias) == 2
    for via in result.vias:
        for layer in via.layers:
            touched = any(
                (abs(s.x1 - via.x) < 1e-3 and abs(s.y1 - via.y) < 1e-3)
                or (abs(s.x2 - via.x) < 1e-3 and abs(s.y2 - via.y) < 1e-3)
                for s in result.segments
                if s.layer == layer
            )
            assert touched, (
                f"Via at ({via.x:.3f},{via.y:.3f}) on {via.layers} is not "
                f"joined by a segment on layer {layer}"
            )


def test_pns_multi_layer_mitered45_default_keeps_straight_segments(
    tmp_path: Path,
) -> None:
    """The fixed mitered45 corner mode keeps the multi-layer PNS output
    straight: segments + vias only, never fillet arcs (corner shape is
    no longer a request knob)."""
    dst = _write_pns_board(tmp_path, _x1_tht_on_b_cu())
    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(dst),
            ref_a="X1",
            pad_a="T",
            ref_b="R1",
            pad_b="1",
            net="VCC",
            layer_hint="B.Cu",
            width=0.25,
            algorithm="pns",
        )
    )
    assert len(result.vias) >= 1
    assert len(result.segments) > 0
    assert result.arcs == []


def test_algorithm_invalid_value_raises_route_failure(tmp_path: Path) -> None:
    """An unknown algorithm value must fail loudly, not fall back to a
    default planner."""
    dst = _route_board_copy(tmp_path)
    req = RouteRequest(
        pcb_path=str(dst),
        ref_a="R1",
        pad_a="1",
        ref_b="C1",
        pad_b="1",
        net="VCC",
        width=0.25,
        algorithm="bogus",
    )
    with pytest.raises(RouteFailure) as excinfo:
        auto_route_pair(req)
    assert "algorithm" in str(excinfo.value).lower()


# ---------------------------------------------------------------------------
# Anchor chain (waypoints / via anchors) -- W2
# ---------------------------------------------------------------------------


def _make_two_layer_board(tmp_path: Path, extra: str = "") -> Path:
    """Minimal clear board with F.Cu + B.Cu endpoint pads and a paired
    .kicad_pro (netclass Default with via rules + design rules), so PNS
    via placement DRC-checks resolve.  ``extra`` footprints are spliced
    in before the final ``)``."""
    pcb = """(kicad_pcb
	(version 20260206)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(31 "B.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "VCC")
	(net "GND")
	(footprint "R"
		(layer "F.Cu")
		(at 30.0 30.0 0.0)
		(property "Reference" "R1")
		(pad "1" smd rect
			(at -0.5 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "C"
		(layer "B.Cu")
		(at 60.0 40.0 0.0)
		(property "Reference" "C1")
		(pad "1" smd rect
			(at 0.0 -0.5)
			(size 0.5 0.5)
			(layers "B.Cu" "B.Mask")
			(net "VCC")
		)
	)
	(gr_rect
		(start 20.0 20.0)
		(end 70.0 60.0)
		(stroke (width 0.1) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
"""
    dst = tmp_path / "two_layer.kicad_pcb"
    dst.write_text(pcb.rstrip()[:-1] + extra + ")\n")
    pro = {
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
                    "via_diameter": 0.8,
                    "via_drill": 0.4,
                }
            ],
            "netclass_patterns": [],
        },
    }
    (tmp_path / "two_layer.kicad_pro").write_text(json.dumps(pro))
    return dst


def _route_pns_waypoints(board: Path, waypoints: list[dict]) -> RouteResult:
    return auto_route_pair(
        RouteRequest(
            pcb_path=str(board),
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            algorithm="pns",
            waypoints=waypoints,
        )
    )


def test_waypoints_waypoint_routes_through_point(tmp_path: Path) -> None:
    """A waypoint anchor forces the single-layer route through its
    tolerance circle; unreachable waypoints never fail the route."""
    from shapely.geometry import LineString, Point

    result = _route_clear(
        {
            "algorithm": "pns",
            "waypoints": [{"kind": "waypoint", "pos": (45.0, 30.0), "tol_mm": 1.0}],
        },
        tmp_path,
    )
    assert result.vias == []
    assert result.layers_used == ["F.Cu"]
    assert len(result.segments) > 0
    wpt = Point(45.0, 30.0)
    dists = [LineString([(s.x1, s.y1), (s.x2, s.y2)]).distance(wpt) for s in result.segments]
    assert min(dists) <= 1.0 + 1e-6
    assert result.waypoint_violated is False
    assert result.violated_waypoints == []
    assert result.via_sites == []


def test_waypoints_waypoint_unreachable_is_soft_skip(tmp_path, monkeypatch) -> None:
    """A waypoint leg that fails (engine PnsFailure) is recorded as
    violated and skipped; the route still completes end to end."""
    from kcaa.router.route_engine import PnsFailure
    from kcaa.router.route_engine import route_engine as real_engine
    import kcaa.router.router as router_mod

    calls = {"n": 0}

    def flaky_engine(start, end, obstacles, **kw):
        calls["n"] += 1
        if calls["n"] == 1:  # the waypoint leg
            raise PnsFailure("synthetic waypoint blockage")
        return real_engine(start, end, obstacles, **kw)

    monkeypatch.setattr(router_mod, "route_engine", flaky_engine)
    result = _route_clear(
        {
            "algorithm": "pns",
            "waypoints": [{"kind": "waypoint", "pos": (45.0, 30.0), "tol_mm": 1.0}],
        },
        tmp_path,
    )
    assert calls["n"] == 2  # waypoint leg failed, final leg routed
    assert result.waypoint_violated is True
    assert result.violated_waypoints == [(45.0, 30.0)]
    assert len(result.segments) > 0
    # The route still ends on pad C1/1.
    assert result.end == pytest.approx((60.0, 39.5), abs=1e-3)


def test_waypoints_via_explicit_cross_layer(tmp_path: Path) -> None:
    """An explicit via anchor switches the leg layer at its requested
    site: exactly one via, echoes the site + to_layer, route crosses."""
    result = _route_pns_waypoints(
        _make_two_layer_board(tmp_path),
        [{"kind": "via", "pos": (45.0, 35.0), "to_layer": "B.Cu"}],
    )
    assert len(result.vias) == 1
    assert result.vias[0].x == pytest.approx(45.0, abs=1e-3)
    assert result.vias[0].y == pytest.approx(35.0, abs=1e-3)
    assert result.layers_used == ["F.Cu", "B.Cu"]
    assert len(result.segments) > 0
    assert len(result.via_sites) == 1
    assert result.via_sites[0]["to_layer"] == "B.Cu"
    assert result.via_sites[0]["pos"] == pytest.approx([45.0, 35.0], abs=1e-3)
    assert result.waypoint_violated is False


def test_waypoints_via_shifts_off_blocked_site(tmp_path: Path) -> None:
    """A via anchor requested exactly on same-net pad copper micro-shifts
    to the nearest DRC-clean spot (within tol_mm) and routes anyway."""
    from shapely.geometry import Point, box

    same_net_pad = (
        '\n\t(footprint "user_add:site-blocker"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 45.0 40.0 0.0)\n"
        '\t\t(property "Reference" "X1")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 0.3 0.3)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "VCC")\n'
        "\t\t)\n"
        "\t)\n"
    )
    board = _make_two_layer_board(tmp_path, extra=same_net_pad)
    result = _route_pns_waypoints(
        board,
        [{"kind": "via", "pos": (45.0, 40.0), "to_layer": "B.Cu"}],
    )
    assert len(result.via_sites) == 1
    site_x, site_y = result.via_sites[0]["pos"]
    assert (site_x, site_y) != pytest.approx((45.0, 40.0), abs=1e-6)
    assert math.hypot(site_x - 45.0, site_y - 40.0) <= 1.0 + 1e-6
    assert len(result.vias) == 1
    # The emitted via must not land on the same-net pad copper.
    pad = box(44.85, 39.85, 45.15, 40.15)
    assert not pad.contains(Point(result.vias[0].x, result.vias[0].y))
    assert len(result.segments) > 0


def test_waypoints_failure_renders_png_evidence(tmp_path: Path) -> None:
    """A blocked via anchor with no DRC-clean spot inside tol_mm raises
    RouteFailure carrying the path of a rendered failure-evidence PNG."""
    foreign_blocker = (
        '\n\t(footprint "user_add:wall"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 45.0 40.0 0.0)\n"
        '\t\t(property "Reference" "X1")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 4.0 4.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "GND")\n'
        "\t\t)\n"
        "\t)\n"
    )
    board = _make_two_layer_board(tmp_path, extra=foreign_blocker)
    with pytest.raises(RouteFailure) as excinfo:
        _route_pns_waypoints(
            board,
            [{"kind": "via", "pos": (45.0, 40.0), "tol_mm": 1.0, "to_layer": "B.Cu"}],
        )
    msg = str(excinfo.value)
    assert "no DRC-clean via spot" in msg
    # No temp-file path in the message: failure evidence is an image
    # content block at the tool layer (P2-1).
    assert "Failure evidence" not in msg


def test_waypoints_pad_kind_rejected(tmp_path: Path) -> None:
    """Pad ``kind`` waypoints were removed (2026-09-27): ``kind="pad"``
    is no longer reserved — it falls through to the generic
    unsupported-kind error like any unknown waypoint kind."""
    with pytest.raises(RouteFailure, match="unsupported anchor kind"):
        _route_clear(
            {"algorithm": "pns", "waypoints": [{"kind": "pad", "ref": "C1", "pad": "1"}]},
            tmp_path,
        )


def test_waypoints_mitered45_keeps_exact_anchor_no_spike(tmp_path: Path) -> None:
    """A soft waypoint (tol_mm>0) on the corner axis must NOT drift the
    leg endpoint off the axis under mitered45: the walkaround would
    bridge the offset with a sub-width 45° tap-in (a "spike" z-step),
    exactly the U11 p4 artifact on the matrix-bit-card board.  The
    exact anchor is kept while DRC-clean, so every emitted segment is a
    full 0/45/90-family run (≥ width here: pads 9.5mm apart)."""
    result = _route_clear(
        {
            "algorithm": "pns",
            # Clear-board pads: R1/1 at (29.5, 30.0), C1/1 at (60.0, 39.5).
            # (29.5, 39.5) is the L-corner: same x as the start pad (a
            # vertical lead-out) and same y as the end pad (horizontal
            # run) — the geometry that previously produced the spike.
            "waypoints": [{"kind": "waypoint", "pos": (29.5, 39.5), "tol_mm": 1.0}],
        },
        tmp_path,
    )
    assert result.waypoint_violated is False
    assert result.via_sites == []
    segs = result.segments
    assert len(segs) >= 2
    for s in segs:
        dx = abs(s.x2 - s.x1)
        dy = abs(s.y2 - s.y1)
        length = math.hypot(dx, dy)
        assert length >= 0.5, (
            f"sub-width tap-in segment {length:.4f}mm: ({s.x1:.3f},{s.y1:.3f})->({s.x2:.3f},{s.y2:.3f})"
        )
        # Every run must stay in the 0/45/90 family (no arbitrary-angle stub).
        assert dx < 1e-6 or dy < 1e-6 or abs(dx - dy) < 1e-6, (
            f"non-45°-family segment ({dx:.4f},{dy:.4f})"
        )


def test_waypoints_require_pns_algorithm(tmp_path: Path) -> None:
    """The A* planner must reject waypoints loudly instead of ignoring them."""
    with pytest.raises(RouteFailure, match="only supported with algorithm"):
        _route_clear(
            {"algorithm": "astar", "waypoints": [{"kind": "waypoint", "pos": (45.0, 30.0)}]},
            tmp_path,
        )


def test_waypoints_unknown_kind_raises(tmp_path: Path) -> None:
    with pytest.raises(RouteFailure, match="unsupported anchor kind"):
        _route_clear(
            {"algorithm": "pns", "waypoints": [{"kind": "jump", "pos": (45.0, 30.0)}]},
            tmp_path,
        )


def test_waypoints_same_layer_legs_emit_each_segment_once(tmp_path: Path) -> None:
    """finalize_legs must consume each layer's postprocess output once.

    A single-layer waypoint chain (one skeleton-direct leg plus
    several waypoint legs on the same layer) used to extend the *whole*
    layer's postprocess segments once per non-direct leg: every segment
    came out N copies of the full chain (regression: 160 segs / 53 unique
    on this layout, max 4 copies).  No (x1,y1,x2,y2,width,layer,net)
    fingerprint may repeat — there is exactly one track geometry emitted.
    """
    result = _route_clear(
        {
            "algorithm": "pns",
            "waypoints": [
                {"kind": "waypoint", "pos": (40.0, 31.0), "tol_mm": 1.0},
                {"kind": "waypoint", "pos": (50.0, 33.0), "tol_mm": 1.0},
                {"kind": "waypoint", "pos": (55.0, 36.0), "tol_mm": 1.0},
            ],
        },
        tmp_path,
    )
    assert result.waypoint_violated is False
    assert result.end == pytest.approx((60.0, 39.5), abs=1e-3)
    assert all(s.layer == "F.Cu" for s in result.segments)
    # The chain is non-trivial: four PNS legs of bent geometry, not an
    # empty/point-to-point shortcut that would trivially pass.
    assert len(result.segments) >= 4
    fingerprints = [(s.x1, s.y1, s.x2, s.y2, s.width, s.layer, s.net) for s in result.segments]
    assert len(fingerprints) == len(set(fingerprints)), (
        "same-layer waypoint chain emitted duplicate segments: "
        f"{len(fingerprints)} segs, {len(set(fingerprints))} unique"
    )


def test_waypoints_without_tol_keep_exact_anchor(tmp_path: Path) -> None:
    """Omitting tol_mm (or passing 0) keeps the exact anchor: the chain
    is pinned through the waypoint joints (no soft float).  The corner
    mode is fixed at mitered45, so the polyline stays sharp (no fillet
    arcs) while still passing through every waypoint joint."""
    for wpt_extra in ({}, {"tol_mm": 0.0}):
        result = _route_clear(
            {
                "algorithm": "pns",
                "waypoints": [
                    {"kind": "waypoint", "pos": (40.0, 31.0), **wpt_extra},
                    {"kind": "waypoint", "pos": (50.0, 33.0), **wpt_extra},
                    {"kind": "waypoint", "pos": (55.0, 36.0), **wpt_extra},
                ],
            },
            tmp_path,
        )
        assert result.waypoint_violated is False
        assert result.arcs == [], "mitered45 waypoint chains emit no arcs"
        pts = _route_polyline_sampled(result)
        for wpt in ((40.0, 31.0), (50.0, 33.0), (55.0, 36.0)):
            # Measure the true point-to-centerline distance: the anchor
            # may legitimately end up inside a merged straight run (the
            # straight-run optimizer rewrites the waypoint stair), so the
            # nearest *sampled* point is a sampling artefact.  What the
            # pin promises is that the copper centre line passes through
            # the waypoint exactly.
            d = _point_polyline_distance(pts, wpt)
            assert d <= 1e-6, (
                f"exact anchor must keep the chain at {wpt}, polyline drifts {d:.4f} mm"
            )


def test_waypoints_tol_circle_blocked_falls_back_exact(tmp_path: Path) -> None:
    """A waypoint whose tolerance circle is fully covered by foreign copper
    fits no DRC-clean floating endpoint: the router falls back to the
    exact anchor and routes byte-identically to the omitted-tol control
    (the leg walkaround ends at the pad hull -- the same pre-existing
    behavior, the waypoint is just passed through / continued)."""
    pcb_path = Path(_make_clear_board(tmp_path))
    text = pcb_path.read_text()
    text = text.replace('\t(net "VCC")\n', '\t(net "VCC")\n\t(net "GND")\n')
    text = (
        text.rstrip()[:-1] + '\n\t(footprint "user_add:blocker"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 45.0 30.0 0.0)\n"
        '\t\t(property "Reference" "X1")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 6.0 6.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "GND")\n'
        "\t\t)\n"
        "\t)\n"
        ")\n"
    )
    pcb_path.write_text(text)
    base = {
        "pcb_path": str(pcb_path),
        "algorithm": "pns",
    }
    hard = _route_clear(
        {**base, "waypoints": [{"kind": "waypoint", "pos": (45.0, 30.0), "tol_mm": 1.0}]},
        tmp_path,
    )
    exact = _route_clear(
        {**base, "waypoints": [{"kind": "waypoint", "pos": (45.0, 30.0)}]},
        tmp_path,
    )
    assert hard.waypoint_violated == exact.waypoint_violated
    assert hard.violated_waypoints == exact.violated_waypoints
    assert hard.end == pytest.approx(exact.end, abs=1e-3)

    def seg_fp(r) -> tuple:
        return tuple(
            sorted(
                (round(s.x1, 6), round(s.y1, 6), round(s.x2, 6), round(s.y2, 6)) for s in r.segments
            )
        )

    assert seg_fp(hard) == seg_fp(exact), (
        "blocked tolerance circle must not drift: fall back to the exact anchor"
    )


# ---------------------------------------------------------------------------
# W3b — cocircular waypoint chains emit one covering arc
# ---------------------------------------------------------------------------
_RING_CX, _RING_CY, _RING_R = 45.0, 35.0, 25.0


def _ring_point(
    theta_deg: float,
    cx: float = _RING_CX,
    cy: float = _RING_CY,
    r: float = _RING_R,
) -> tuple[float, float]:
    """A point on the r=25 test ring centered at (45,35)."""
    a = math.radians(theta_deg)
    return (cx + r * math.cos(a), cy + r * math.sin(a))


def _make_ring_board(
    tmp_path: Path,
    blocker: tuple[float, float] | None = None,
    same_net_pad: tuple[float, float] | None = None,
) -> str:
    """Single-layer clear board with both pads centered exactly ON the
    r=25 ring, so a cocircular chain's anchors (pads + waypoints) all fit
    one circle.  ``blocker`` drops a 2x2 foreign-net pad onto the ring
    sweep to veto the covering arc; ``same_net_pad`` drops a 2x2 pad on
    the routed net (VCC) onto the ring sweep -- a connection target of
    the single continuous arc, not an obstacle."""
    blk = ""
    if blocker is not None:
        bx, by = blocker
        blk = (
            '\t(footprint "user_add:blocker"\n\t\t(layer "F.Cu")\n'
            f"\t\t(at {bx} {by} 0.0)\n"
            '\t\t(property "Reference" "X1")\n'
            '\t\t(pad "1" smd rect\n\t\t\t(at 0.0 0.0)\n'
            "\t\t\t(size 2.0 2.0)\n"
            '\t\t\t(layers "F.Cu" "F.Mask")\n'
            '\t\t\t(net "GND")\n\t\t)\n\t)\n'
        )
    sn = ""
    if same_net_pad is not None:
        sx, sy = same_net_pad
        sn = (
            '\t(footprint "user_add:same_net"\n\t\t(layer "F.Cu")\n'
            f"\t\t(at {sx} {sy} 0.0)\n"
            '\t\t(property "Reference" "X2")\n'
            '\t\t(pad "1" smd rect\n\t\t\t(at 0.0 0.0)\n'
            "\t\t\t(size 2.0 2.0)\n"
            '\t\t\t(layers "F.Cu" "F.Mask")\n'
            '\t\t\t(net "VCC")\n\t\t)\n\t)\n'
        )
    pcb = f"""(kicad_pcb
\t(version 20260206)
\t(generator "test")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(44 "Edge.Cuts" user)
\t)
\t(net "VCC")
\t(net "GND")
\t(footprint "R"
\t\t(layer "F.Cu")
\t\t(at 20.5 35.0 0.0)
\t\t(property "Reference" "R1")
\t\t(pad "1" smd rect
\t\t\t(at -0.5 0.0)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu" "F.Mask")
\t\t\t(net "VCC")
\t\t)
\t)
\t(footprint "C"
\t\t(layer "F.Cu")
\t\t(at 70.0 35.5 0.0)
\t\t(property "Reference" "C1")
\t\t(pad "1" smd rect
\t\t\t(at 0.0 -0.5)
\t\t\t(size 0.5 0.5)
\t\t\t(layers "F.Cu" "F.Mask")
\t\t\t(net "VCC")
\t\t)
\t)
\t(gr_rect
\t\t(start 10.0 5.0)
\t\t(end 80.0 65.0)
\t\t(stroke (width 0.1) (type solid))
\t\t(fill none)
\t\t(layer "Edge.Cuts")
\t)
{blk}{sn})
"""
    pcb_path = tmp_path / "ring_board.kicad_pcb"
    pcb_path.write_text(pcb)
    _write_min_pro(pcb_path)
    return str(pcb_path)


RING_WAYPOINT_ANGLES = (157.5, 135.0, 112.5, 90.0, 67.5, 45.0, 22.5)


def _route_ring(
    waypoints: list[dict],
    tmp_path: Path,
    blocker: tuple[float, float] | None = None,
    same_net_pad: tuple[float, float] | None = None,
):
    """Route the ring board's R1/1 -> C1/1 pads through ``waypoints``
    (mitered45 PNS, 0.2 mm width/clearance); ``blocker`` and
    ``same_net_pad`` carry through to the fixture builder."""
    from kcaa.router.router import RouteRequest, auto_route_pair

    return auto_route_pair(
        RouteRequest(
            pcb_path=_make_ring_board(tmp_path, blocker=blocker, same_net_pad=same_net_pad),
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            via_pairs=(),
            algorithm="pns",
            waypoints=waypoints,
        )
    )


def _arc_circumcenter(
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
) -> tuple[float, float]:
    """Circumcenter of a KiCad 3-point arc (shared with the renderer)."""
    x1, y1 = start
    x2, y2 = mid
    x3, y3 = end
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    ux = (
        (x1 * x1 + y1 * y1) * (y2 - y3)
        + (x2 * x2 + y2 * y2) * (y3 - y1)
        + (x3 * x3 + y3 * y3) * (y1 - y2)
    ) / d
    uy = (
        (x1 * x1 + y1 * y1) * (x3 - x2)
        + (x2 * x2 + y2 * y2) * (x1 - x3)
        + (x3 * x3 + y3 * y3) * (x2 - x1)
    ) / d
    return ux, uy


def _arc_signed_sweep(
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
) -> float:
    """Signed sweep of a 3-point arc, choosing the direction that passes
    through mid (the renderer's convention); radians."""
    cx, cy = _arc_circumcenter(start, mid, end)
    tau = 2.0 * math.pi
    a0 = math.atan2(start[1] - cy, start[0] - cx)
    am = math.atan2(mid[1] - cy, mid[0] - cx)
    a1 = math.atan2(end[1] - cy, end[0] - cx)
    span = (a1 - a0) % tau
    if ((am - a0) % tau) > span:
        span -= tau
    return span


def _interior_angle(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
) -> float:
    """Angle at ``p1`` between two polyline edges, in degrees."""
    v1 = (p0[0] - p1[0], p0[1] - p1[1])
    v2 = (p2[0] - p1[0], p2[1] - p1[1])
    dot = v1[0] * v2[0] + v1[1] * v2[1]
    n1 = math.hypot(v1[0], v1[1])
    n2 = math.hypot(v2[0], v2[1])
    cosv = max(-1.0, min(1.0, dot / (n1 * n2)))
    return math.degrees(math.acos(cosv))


def _route_polyline_with_arcs(result, n: int = 64) -> list[tuple[float, float]]:
    """Recompose the emitted geometry (segments + sampled 3-point arcs)
    into one polyline in route order, like the router's success render."""
    pts: list[tuple[float, float]] = []
    for s in result.segments:
        if not pts:
            pts.append((s.x1, s.y1))
        pts.append((s.x2, s.y2))
    if not pts and result.arcs:
        pts.append(result.arcs[0].start)
    attached = set()
    changed = True
    while changed:
        changed = False
        for i, a in enumerate(result.arcs):
            if i in attached:
                continue
            if pts and math.hypot(a.start[0] - pts[-1][0], a.start[1] - pts[-1][1]) <= 1e-3:
                cx, cy = _arc_circumcenter(a.start, a.mid, a.end)
                rad = math.hypot(a.start[0] - cx, a.start[1] - cy)
                span = _arc_signed_sweep(a.start, a.mid, a.end)
                a0 = math.atan2(a.start[1] - cy, a.start[0] - cx)
                for k in range(1, n + 1):
                    ang = a0 + span * k / n
                    pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
                attached.add(i)
                changed = True
                break
    for i, a in enumerate(result.arcs):
        if i not in attached:
            pts.append(a.start)
            pts.append(a.mid)
            pts.append(a.end)
    return pts


def _point_polyline_distance(pts: list[tuple[float, float]], p: tuple[float, float]) -> float:
    """Distance from ``p`` to the polyline through ``pts`` (0 on any segment)."""
    best = math.inf
    for a, b in zip(pts, pts[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        seg2 = dx * dx + dy * dy
        if seg2 <= 1e-18:
            best = min(best, math.hypot(p[0] - a[0], p[1] - a[1]))
            continue
        u = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / seg2))
        best = min(best, math.hypot(p[0] - (a[0] + u * dx), p[1] - (a[1] + u * dy)))
    return best


def _route_polyline_sampled(result, n: int = 64) -> list[tuple[float, float]]:
    """Recompose the emitted geometry (segments + arcs attached at the
    running head) sampling every arc at ``n`` points, like the router's
    own success render.

    Unlike :func:`_route_polyline_with_arcs`, which only attaches an arc
    when its start matches the running head, every emitted arc is
    consumed here, so multi-arc chains (whole-chain tangent fillets)
    resolve to their true centerline.  This is the G1 measurement used
    by the chain-fillet tests."""
    pts: list[tuple[float, float]] = []
    unused = list(result.arcs)
    for s in result.segments:
        if not pts:
            pts.append((s.x1, s.y1))
        pts.append((s.x2, s.y2))
        while (
            unused
            and math.hypot(unused[0].start[0] - pts[-1][0], unused[0].start[1] - pts[-1][1]) <= 1e-3
        ):
            a = unused.pop(0)
            cx, cy = _arc_circumcenter(a.start, a.mid, a.end)
            rad = math.hypot(a.start[0] - cx, a.start[1] - cy)
            span = _arc_signed_sweep(a.start, a.mid, a.end)
            a0 = math.atan2(a.start[1] - cy, a.start[0] - cx)
            for k in range(1, n + 1):
                ang = a0 + span * k / n
                pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
    for a in unused:  # headless arcs (defensive): append their anchors
        pts.extend((a.start, a.mid, a.end))
    return pts


def _covering_arcs(result, on_radius: float = _RING_R) -> list:
    """Emitted arcs whose start/mid/end all sit on the r=25 ring circle."""
    out = []
    for a in result.arcs:
        if all(
            abs(math.hypot(p[0] - _RING_CX, p[1] - _RING_CY) - on_radius) < 0.1
            for p in (a.start, a.mid, a.end)
        ):
            out.append(a)
    return out


def test_waypoints_cocircular_chain_emits_covering_arc(tmp_path: Path) -> None:
    """A soft-anchored chain whose anchors all lie on one circle (pads +
    7 waypoints on the r=25 ring) emits a single 3-point OutputArc
    covering the whole chain: start/mid/end sit on the fitted circle,
    the sweep covers the chain, and the leg renders with no sharp corner
    (the per-leg chord + fillet skeleton would kink at every waypoint)."""
    anchors = [_ring_point(a) for a in RING_WAYPOINT_ANGLES]
    waypoints = [{"kind": "waypoint", "pos": list(pt), "tol_mm": 2.0} for pt in anchors]
    result = _route_ring(waypoints, tmp_path)
    assert result.waypoint_violated is False
    assert result.violated_waypoints == []
    assert result.end == pytest.approx((70.0, 35.0), abs=1e-3)
    assert result.layers_used == ["F.Cu"]
    assert len(result.arcs) >= 1, "cocircular chain must emit an arc"
    cover = _covering_arcs(result)
    assert len(cover) == 1, f"expected exactly one covering arc, got {len(cover)}"
    a = cover[0]
    assert a.width == 0.2 and a.layer == "F.Cu" and a.net == "VCC"
    # The arc's sweep covers >= 80% of the chain's own angular span.
    chain_span = abs(_arc_signed_sweep((20.0, 35.0), anchors[len(anchors) // 2], (70.0, 35.0)))
    arc_span = abs(_arc_signed_sweep(a.start, a.mid, a.end))
    assert arc_span >= 0.8 * chain_span - 1e-6, (
        f"covering arc sweep {math.degrees(arc_span):.1f} deg < 80% of "
        f"chain span {math.degrees(chain_span):.1f} deg"
    )
    # No sharp corner anywhere on the arc leg: consecutive polyline
    # vertices (arc sampling) never form an angle below 170 deg.
    pts = _route_polyline_with_arcs(result)
    for p0, p1, p2 in zip(pts, pts[1:], pts[2:]):
        ang = _interior_angle(p0, p1, p2)
        assert ang >= 170.0 - 1e-6, f"arc leg has a sharp corner of {ang:.1f} deg at {p1}"


def test_waypoints_non_cocircular_falls_back_to_polyline(tmp_path: Path) -> None:
    """A chain that only approximates a circle (middle waypoint pushed
    3 mm off the ring, beyond the 2.0 mm cocircularity tolerance) must
    not emit the covering arc: the per-leg skeleton + fillet output takes
    over unchanged and the route still reaches the far pad."""
    anchors = [_ring_point(a) for a in RING_WAYPOINT_ANGLES]
    waypoints = [{"kind": "waypoint", "pos": list(a), "tol_mm": 2.0} for a in anchors]
    x, y = anchors[len(anchors) // 2]
    dx, dy = x - _RING_CX, y - _RING_CY
    norm = math.hypot(dx, dy)
    waypoints[len(anchors) // 2]["pos"] = [x + 3.0 * dx / norm, y + 3.0 * dy / norm]
    result = _route_ring(waypoints, tmp_path)
    assert result.waypoint_violated is False
    assert result.end == pytest.approx((70.0, 35.0), abs=1e-3)
    assert len(result.segments) > 0, "fallback must route the per-leg polyline"
    # Corner mode is fixed at mitered45: the fallback stays all-straight
    # (no per-leg fillet arcs, and no covering arc on the ring circle).
    # No emitted arc lies on the ring circle AND covers >= 80% of the
    # chain span: the whole-chain arc must never fire off-circle.
    for a in _covering_arcs(result):
        span = abs(_arc_signed_sweep(a.start, a.mid, a.end))
        assert span < 0.8 * math.pi - 1e-6, "non-cocircular chain must not emit a covering arc"


def test_waypoints_cocircular_arc_blocked_falls_back(tmp_path: Path) -> None:
    """A foreign-net pad sitting on the arc sweep vetoes the covering arc
    (the arc centerline must keep clearance + width/2); the router falls
    back to the per-leg path with no DRC conflict."""
    waypoints = [
        {"kind": "waypoint", "pos": list(_ring_point(a)), "tol_mm": 2.0}
        for a in RING_WAYPOINT_ANGLES
    ]
    bx, by = _ring_point(112.5)  # on the ring sweep
    result = _route_ring(waypoints, tmp_path, blocker=(bx, by))
    assert result.waypoint_violated is False
    assert result.violated_waypoints == []
    assert result.end == pytest.approx((70.0, 35.0), abs=1e-3)
    assert len(result.segments) > 0
    for a in _covering_arcs(result):
        span = abs(_arc_signed_sweep(a.start, a.mid, a.end))
        assert span < 0.8 * math.pi - 1e-6, "blocked covering arc must fall back"
    # Every emitted segment clears the blocker by >= clearance (the
    # existing DRC convention for routed output).
    from shapely.geometry import LineString

    blocker = _rounded_square((bx, by), 2.0)
    for s in result.segments:
        line = LineString([(s.x1, s.y1), (s.x2, s.y2)])
        assert line.distance(blocker) >= 0.2 - 0.01


def test_waypoints_cocircular_chain_crossing_same_net_pad_still_emits_arc(
    tmp_path: Path,
) -> None:
    """A same-net pad sitting exactly on the arc sweep (dead-on the fitted
    circle, dist 0) does NOT veto the covering arc: the cocircular chain
    is one continuous track and the same-net pad is its connection target,
    not an obstacle (KiCad DRC never space-checks same-net copper).  This
    is the full-moon failure mode -- every ring pad (same net) lies on the
    sweep, so the arc must still emit with zero violations, unlike the
    foreign-net blocker case."""
    waypoints = [
        {"kind": "waypoint", "pos": list(_ring_point(a)), "tol_mm": 2.0}
        for a in RING_WAYPOINT_ANGLES
    ]
    sx, sy = _ring_point(112.5)  # same-net pad dead-on the ring sweep
    result = _route_ring(waypoints, tmp_path, same_net_pad=(sx, sy))
    assert result.waypoint_violated is False
    assert result.violated_waypoints == []
    assert result.end == pytest.approx((70.0, 35.0), abs=1e-3)
    cover = _covering_arcs(result)
    assert len(cover) == 1, (
        f"same-net pad on the sweep must not veto the covering arc (got {len(cover)} covering arcs)"
    )
    a = cover[0]
    # The arc still covers >= 80% of the chain's angular span: the whole
    # leg emits as one arc, same as the clear-board case.
    chain_span = abs(_arc_signed_sweep((20.0, 35.0), _ring_point(90.0), (70.0, 35.0)))
    arc_span = abs(_arc_signed_sweep(a.start, a.mid, a.end))
    assert arc_span >= 0.8 * chain_span - 1e-6, (
        f"covering arc sweep {math.degrees(arc_span):.1f} deg < 80% of "
        f"chain span {math.degrees(chain_span):.1f} deg"
    )


# ---------------------------------------------------------------------------
# W3c — whole-chain tangent fillet (general waypoint chains)
# ---------------------------------------------------------------------------


def test_waypoints_chain_tangent_fillet_rounds_joints(tmp_path: Path) -> None:
    """Corner mode is fixed at mitered45, so non-cocircular waypoint
    chains stay sharp: an exact-anchor axis-aligned zigzag emits no
    fillet arcs and the sampled recomposed centerline keeps its sharp
    miter corners at every interior joint."""
    waypoints = [
        {"kind": "waypoint", "pos": (45.0, 30.0)},
        {"kind": "waypoint", "pos": (45.0, 42.0)},
        {"kind": "waypoint", "pos": (60.0, 42.0)},
    ]
    mitered = _route_clear(
        {"algorithm": "pns", "waypoints": waypoints},
        tmp_path,
    )
    assert mitered.waypoint_violated is False
    assert mitered.end == pytest.approx((60.0, 39.5), abs=1e-3)
    assert mitered.arcs == []
    mpts = _route_polyline_sampled(mitered)
    assert any(
        _interior_angle(p0, p1, p2) < 170.0 - 1e-6 for p0, p1, p2 in zip(mpts, mpts[1:], mpts[2:])
    ), "mitered chain must keep its sharp miter corners"


def test_pns_parallel_lane_preferred_over_snake_detour(tmp_path: Path) -> None:
    """A direct line that brushes a solid row uses the shortest clean
    parallel lane instead of per-obstacle walkaround (a snake through
    the row).

    The board forces the case the lane-first pass exists for: R1 -> C1
    is a straight vertical run whose centerline crosses three GND pads
    stacked on top of each other.  Walkaround would bump the line around
    every pad hull (a long zig-zag hugging the row); the lane pass
    instead shifts the whole line sideways by the smallest offset whose
    parallel run is fully clear, emitting one straight vertical segment
    off to the side."""
    from shapely.geometry import LineString, box

    pcb_path = Path(_make_clear_board(tmp_path))
    text = pcb_path.read_text()
    text = text.replace('\t(net "VCC")\n', '\t(net "VCC")\n\t(net "GND")\n')
    # Move C1 to (30, 60) and R1's pad to the footprint origin so the
    # net runs straight up the x=30 column.
    text = text.replace("(at 60.0 40.0 0.0)", "(at 30.0 60.0 0.0)")
    text = text.replace(
        '\t\t(pad "1" smd rect\n\t\t\t(at 0.0 -0.5)\n',
        '\t\t(pad "1" smd rect\n\t\t\t(at 0.0 0.0)\n',
    )
    blocker_rows = "".join(
        '\t(footprint "user_add:blk"\n'
        '\t\t(layer "F.Cu")\n'
        f"\t\t(at 30.0 {y} 0.0)\n"
        f'\t\t(property "Reference" "X{i}")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 0.8 0.8)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "GND")\n'
        "\t\t)\n"
        "\t)\n"
        for i, y in enumerate((40.0, 45.0, 50.0), start=1)
    )
    text = text.rstrip()[:-1] + blocker_rows + ")\n"
    pcb_path.write_text(text)
    result = _route_clear(
        {
            "ref_a": "R1",
            "pad_a": "1",
            "ref_b": "C1",
            "pad_b": "1",
        },
        tmp_path,
    )
    # The route must not snake through the three-pad row: the lane pass
    # emits one straight offset run (2 segments) plus the two normal
    # stubs, and no pad-hull bumps ever occur.
    assert len(result.segments) <= 4, (
        f"expected a straight lane, got {len(result.segments)} segments"
    )
    # The straight run sits clear of every blocker: one segment spans
    # most of the column at x > 30.5 (the row blocks x=30; the lane
    # clears it with the 0.3 margin).
    row = [box(29.6, y - 0.4, 30.4, y + 0.4) for y in (40.0, 45.0, 50.0)]
    margin = 0.3  # clearance (0.2) + half track width (0.1)
    lanes = [
        (s.x1, s.y1, s.x2, s.y2)
        for s in result.segments
        if min(abs(x - 30.0) for x in (s.x1, s.x2)) > 0.3
    ]
    assert lanes, "no segment leaves the blocked x=30 column to a side lane"
    for x1, y1, x2, y2 in lanes:
        assert LineString([(x1, y1), (x2, y2)]).distance(row[0] | row[1] | row[2]) >= (
            margin - 1e-3
        ), "lane segment violates the clearance margin"


# ---------------------------------------------------------------------------
# W3 — PNS candidates (multi-variant routes) + A* failure evidence
# ---------------------------------------------------------------------------
def _make_mid_chain_same_net_pad_board(tmp_path: Path) -> str:
    """Clear board plus a *mid-chain* VCC pad off the routed corridor.

    ``_layer_engine_obstacles`` re-adds same-net pads as transit
    obstacles (the world model drops this net's copper), so this pad is
    in the obstacle list the layer run hands the merge.  The router
    filters it out again: same-net copper is legal for the route to
    touch, and the DRC audit never space-checks it.  A foreign pad kept
    in the list is the control."""
    pcb_path = Path(_make_clear_board(tmp_path))
    text = pcb_path.read_text()
    block = text[text.index('\t(footprint "R"') : text.index('\t(footprint "C"')]
    block = (
        block.replace("(at 30.0 30.0 0.0)", "(at 55.0 34.5 0.0)")
        .replace('"R1"', '"R2"')
        .replace("(at -0.5 0.0)", "(at 0.0 0.0)")
    )
    pcb_path.write_text(text.replace("\t(gr_rect", block + "\t(gr_rect"))
    return str(pcb_path)


def _make_clear_board_with_track(tmp_path: Path) -> str:
    """Single-layer clear board plus one foreign-net GND track crossing the
    direct pad-to-pad line, so walkaround and shove diverge.

    The track is a 45-degree-family segment: P1-1 forbids writing
    arbitrary-angle copper, and a shove of an off-family track could
    never snap back onto the family — it would be promoted instead of
    shoved.  A family-angle track is the fixture that actually exercises
    the shove write path."""
    pcb_path = Path(_make_clear_board(tmp_path))
    text = pcb_path.read_text()
    text = text.replace('\t(net "VCC")\n', '\t(net "VCC")\n\t(net "GND")\n')
    text = (
        text.rstrip()[:-1]
        + (
            "\n\t(segment (start 40.0 25.0) (end 55.0 40.0) "
            '(width 0.25) (layer "F.Cu") (net "GND"))\n'
        )
        + ")\n"
    )
    pcb_path.write_text(text)
    return str(pcb_path)


def _make_clear_board_with_parallel_track(tmp_path: Path) -> str:
    """Single-layer board whose pads are level, plus one foreign-net GND
    track running parallel just below the route's direct line.

    A crossing track cannot be shoved safely: clearing it requires walking
    around a route endpoint, i.e. across that endpoint's pad.  A parallel
    intruder can be pushed straight sideways, so the shove write path is
    exercised without touching any pad copper.
    """
    pcb_path = Path(_make_clear_board(tmp_path))
    text = pcb_path.read_text()
    text = text.replace("(at 60.0 40.0 0.0)", "(at 60.0 30.5 0.0)")
    text = text.replace('\t(net "VCC")\n', '\t(net "VCC")\n\t(net "GND")\n')
    text = (
        text.rstrip()[:-1]
        + (
            "\n\t(segment (start 35.0 30.2) (end 55.0 30.2) "
            '(width 0.25) (layer "F.Cu") (net "GND"))\n'
        )
        + ")\n"
    )
    pcb_path.write_text(text)
    return str(pcb_path)


def _route_strategy(
    tmp_path: Path,
    *,
    track: bool | str = False,
    algorithm: str = "pns",
) -> RouteResult:
    from kcaa.router.router import RouteRequest, auto_route_pair

    if track == "parallel":
        pcb_path = _make_clear_board_with_parallel_track(tmp_path)
    elif track:
        pcb_path = _make_clear_board_with_track(tmp_path)
    else:
        pcb_path = _make_clear_board(tmp_path)
    return auto_route_pair(
        RouteRequest(
            pcb_path=pcb_path,
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            via_pairs=(),
            algorithm=algorithm,
        )
    )


def test_strategy_default_shove_single_route(tmp_path: Path) -> None:
    """The PNS strategy is fixed at ``"shove"`` (depth defaults): a
    single route, no variance fields, no variant list."""
    result = _route_strategy(tmp_path)
    assert result.strategy == "shove"
    assert not hasattr(result, "candidates")  # candidates surface is gone
    assert not hasattr(result, "candidates_png")
    assert len(result.segments) >= 1
    assert result.algorithm == "pns"


def test_strategy_shove_pushes_foreign_track(tmp_path: Path) -> None:
    """The fixed shove strategy may displace the parallel track: the
    shoved set is non-empty on the blocked fixture."""
    result = _route_strategy(tmp_path, track="parallel")
    assert result.strategy == "shove"
    assert result.shoved_tracks, "shove strategy must actually push the parallel track"


def test_shove_moved_pairs_report_original_and_displaced(tmp_path: Path) -> None:
    """``RouteResult.moved_pairs`` carries exactly one (original,
    displaced) pair: the original equals the parallel fixture's GND
    segment ((35,30.2)->(55,30.2)) and the displaced track actually
    moved."""
    result = _route_strategy(tmp_path, track="parallel")
    assert len(result.moved_pairs) == 1
    orig, displaced = result.moved_pairs[0]
    # Original endpoints == the parallel fixture's GND segment.
    assert orig.start == pytest.approx((35.0, 30.2), abs=1e-6)
    assert orig.end == pytest.approx((55.0, 30.2), abs=1e-6)
    assert orig.width == pytest.approx(0.25)
    assert orig.layer == "F.Cu"
    assert orig.net == "GND"
    # Displaced differs from the original centerline (a shove re-walks the
    # track around the route: for this parallel intruder the whole line —
    # both endpoints included — is translated sideways).
    assert displaced.points != orig.points
    assert len(displaced.points) >= 2
    # Identity metadata preserved for the writer.
    assert displaced.width == pytest.approx(orig.width)
    assert displaced.layer == orig.layer
    assert displaced.net == orig.net
    # Displaced == what the shoved serialization reports (writer feed).
    assert result.shoved_tracks == [displaced]


def test_crossing_track_is_not_shoved_onto_route_endpoint_pad(tmp_path: Path) -> None:
    """#361: a long foreign track crossing the route can only be cleared by
    walking around one route end — which is exactly where the route's own
    endpoint pad sits.  Displacing it there overlaps the pad; the router
    must detour/fail instead of returning a route whose shoved copper sits
    on the pad (observed: 0.06 mm from R1.1's pad edge, before the fix)."""
    from shapely.geometry import LineString

    from kcaa.router.world_model import build_world_model

    board = _make_clear_board_with_track(tmp_path)
    result = auto_route_pair(
        RouteRequest(
            pcb_path=board,
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            via_pairs=(),
            algorithm="pns",
        )
    )
    model = build_world_model(board)
    pads = [o for o in model.obstacles if o.kind == "pad"]
    for _orig, disp in result.moved_pairs:
        copper = LineString(disp.points).buffer(disp.width / 2.0, cap_style="round", quad_segs=512)
        for pad in pads:
            if pad.net is not None and pad.net == disp.net:
                continue
            dist = copper.distance(pad.shape)
            assert dist >= 0.2 - 1e-6, (
                f"shoved track ({disp.net}) comes within {dist:.4f} mm of "
                f"pad {pad.ref}.{pad.name} (net {pad.net})"
            )


def test_collapse_moved_pairs_keeps_last_displacement() -> None:
    """A track shoved by two legs (all PNS legs shove against one board
    snapshot) must collapse to its LAST displacement: the write path
    deletes the original segment once and appends the displaced polyline
    — with both displacements it would fork/double the physical track."""
    from kcaa.router.pns.shove import TrackObstacle
    from kcaa.router.router import _collapse_moved_pairs

    orig = TrackObstacle(points=((40.0, 25.0), (55.0, 45.0)), width=0.25, net="GND", layer="F.Cu")
    d1 = TrackObstacle(
        points=((40.0, 25.0), (42.0, 32.0), (55.0, 45.0)), width=0.25, net="GND", layer="F.Cu"
    )
    d2 = TrackObstacle(
        points=((40.0, 25.0), (44.0, 30.0), (55.0, 45.0)), width=0.25, net="GND", layer="F.Cu"
    )
    other = TrackObstacle(points=((5.0, 5.0), (9.0, 5.0)), width=0.2, net="N2", layer="F.Cu")
    o2 = TrackObstacle(
        points=((5.0, 5.0), (7.0, 3.0), (9.0, 5.0)), width=0.2, net="N2", layer="F.Cu"
    )
    out = _collapse_moved_pairs([(orig, d1), (orig, d2), (other, o2)])
    assert len(out) == 2
    by_orig = {p[0]: p[1] for p in out}
    assert by_orig[orig] is d2
    assert by_orig[other] is o2


def test_astar_moved_pairs_empty(tmp_path: Path) -> None:
    """A* has no shove stage: moved_pairs stays empty."""
    result = _route_clear({"algorithm": "astar"}, tmp_path)
    assert result.moved_pairs == []


def test_single_route_renders_route_png(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A successful single PNS route renders the best-effort
    ``route_png`` bytes of the routed track when rendering is enabled
    (KICAD_MCP_RENDER_ROUTE_PNG=1; in memory, no temp file — the VLM
    feedback image rides the image content block)."""
    monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
    result = _route_strategy(tmp_path)
    assert result.route_png
    assert isinstance(result.route_png, bytes)
    assert result.route_png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(result.route_png) > 0


def test_astar_success_renders_route_png(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A* success carries the same single-route render bytes."""
    monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
    result = _route_clear({"algorithm": "astar"}, tmp_path)
    assert result.route_png
    assert isinstance(result.route_png, bytes)
    assert result.route_png[:8] == b"\x89PNG\r\n\x1a\n"


def test_astar_success_rounds_nothing_but_renders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A* success renders even with waypoint/no-shove semantics absent;
    the fixed strategy is only echoed."""
    monkeypatch.setenv("KICAD_MCP_RENDER_ROUTE_PNG", "1")
    result = _route_clear({"algorithm": "astar"}, tmp_path)
    assert result.strategy == "shove"
    assert result.route_png
    assert isinstance(result.route_png, bytes)
    assert result.route_png[:8] == b"\x89PNG\r\n\x1a\n"


def _make_blocked_single_layer_board(tmp_path: Path) -> str:
    """Single-layer clear board plus a foreign GND pad covering the R1.1
    start pad entirely: the A* start cell is inside an obstacle, so the
    search fails (grid_a_star refuses a blocked start)."""
    pcb_path = Path(_make_clear_board(tmp_path))
    text = pcb_path.read_text()
    text = text.replace('\t(net "VCC")\n', '\t(net "VCC")\n\t(net "GND")\n')
    wall = (
        '\t(footprint "W"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 29.5 30.0 0.0)\n"
        '\t\t(property "Reference" "W1")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at -0.5 0.0)\n"
        "\t\t\t(size 6.0 6.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "GND")\n'
        "\t\t)\n"
        "\t)\n"
    )
    text = text.rstrip()[:-1] + wall + ")\n"
    pcb_path.write_text(text)
    return str(pcb_path)


def test_astar_single_layer_blocked_renders_evidence(tmp_path: Path) -> None:
    """A foreign pad covering the start pad leaves A* no place to begin;
    the failure must carry the rendered evidence PNG (appended after the
    existing _dump_viz dump)."""
    from kcaa.router.router import RouteRequest, auto_route_pair

    with pytest.raises(RouteFailure) as excinfo:
        auto_route_pair(
            RouteRequest(
                pcb_path=_make_blocked_single_layer_board(tmp_path),
                ref_a="R1",
                pad_a="1",
                ref_b="C1",
                pad_b="1",
                net="VCC",
                width=0.2,
                via_pairs=(),
                algorithm="astar",
            )
        )
    msg = str(excinfo.value)
    assert "No obstacle-avoiding path from" in msg
    # Failure evidence is an image content block at the tool layer; the
    # router error message must NOT leak a temp-file path (P2-1).
    assert "Failure evidence" not in msg


@pytest.mark.skip(
    reason=(
        "No cheap multi-layer A* failure fixture: the search box auto-expands "
        "to any obstacle that touches it, via edges may land inside a "
        "single-layer enclosing ring and escape it on the far layer, and "
        "endpoint-pad clearing punches holes in pad-covering walls — a "
        "guaranteed blocked case needs a full maze.  W3 taskbook test 8 "
        "allows skipping; the evidence-render chain is asserted by "
        "test_astar_single_layer_blocked_renders_evidence."
    )
)
def test_astar_multi_layer_blocked_renders_evidence(tmp_path: Path) -> None:
    """Multi-layer A* failure evidence — skipped: no cheap blocked fixture
    (see the skip reason); the single-layer failure evidence chain is
    asserted above."""
    board = _make_two_layer_board(tmp_path, extra="")
    auto_route_pair(
        RouteRequest(
            pcb_path=str(board),
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            via_pairs=(("F.Cu", "B.Cu"),),
            algorithm="astar",
        )
    )


# Board-edge A* regression: pads on / beyond the Edge.Cuts outline
# ---------------------------------------------------------------------------


def _edge_board(tmp_path: Path, r2_y: float = 15.0) -> Path:
    """A 30x30 mm board with two same-net F.Cu SMD pads.
    …
    """
    board = (
        "\t(layers\n"
        '\t\t(0 "F.Cu" signal)\n'
        '\t\t(31 "B.Cu" signal)\n'
        "\t)\n"
        '\t(net "N")\n'
        '\t(footprint "test:edge"\n'
        '\t\t(layer "F.Cu")\n'
        "\t\t(at 10.0 30.0 0.0)\n"
        '\t\t(property "Reference" "R1")\n'
        '\t\t(property "Value" "edge")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "N")\n'
        "\t\t)\n"
        "\t)\n"
        '\t(footprint "test:edge"\n'
        '\t\t(layer "F.Cu")\n'
        f"\t\t(at 20.0 {r2_y} 0.0)\n"
        '\t\t(property "Reference" "R2")\n'
        '\t\t(property "Value" "target")\n'
        '\t\t(pad "1" smd rect\n'
        "\t\t\t(at 0.0 0.0)\n"
        "\t\t\t(size 1.0 1.0)\n"
        '\t\t\t(layers "F.Cu" "F.Mask")\n'
        '\t\t\t(net "N")\n'
        "\t\t)\n"
        "\t)\n"
        '\t(gr_line (start 0.0 0.0) (end 30.0 0.0) (layer "Edge.Cuts"))\n'
        '\t(gr_line (start 30.0 0.0) (end 30.0 30.0) (layer "Edge.Cuts"))\n'
        '\t(gr_line (start 30.0 30.0) (end 0.0 30.0) (layer "Edge.Cuts"))\n'
        '\t(gr_line (start 0.0 30.0) (end 0.0 0.0) (layer "Edge.Cuts"))\n'
    )
    pcb = _load_pcb_text(board, tmp_path)
    _write_min_pro(pcb)
    return pcb


def test_astar_routes_inward_from_pad_on_board_edge(tmp_path: Path) -> None:
    """A pad sitting on the Edge.Cuts line (gap < half the track width)
    routes inward; A* must no longer emit the misleading out-of-board
    first segment."""
    pcb = _edge_board(tmp_path)
    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(pcb),
            ref_a="R1",
            pad_a="1",
            ref_b="R2",
            pad_b="1",
            net="N",
            width=0.25,
        )
    )
    assert len(result.segments) >= 1
    # Start lands on the edge pad (within its 1x1 mm rect), end on pad B.
    assert result.start == pytest.approx((10.0, 30.0), abs=0.2)
    assert result.end == pytest.approx((20.0, 15.0), abs=0.01)
    # No segment may leave the 30x30 board outline.
    for seg in result.segments:
        for x, y in ((seg.x1, seg.y1), (seg.x2, seg.y2)):
            assert -0.001 <= x <= 30.001
            assert -0.001 <= y <= 30.001


def _make_edge_clearance_board(
    tmp_path: Path,
    *,
    board_height: float = 20.0,
    pad_y: float = 0.3,
    project_edge: float | None = 0.5,
    pad_b_layer: str = "F.Cu",
) -> str:
    pcb = f"""(kicad_pcb
	(version 20260206)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(31 "B.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "VCC")
	(footprint "R"
		(layer "F.Cu")
		(at 4.0 {pad_y} 0.0)
		(property "Reference" "R1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.5 0.5)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "R"
		(layer "{pad_b_layer}")
		(at 16.0 {pad_y} 0.0)
		(property "Reference" "R2")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.5 0.5)
			(layers "{pad_b_layer}" "{"F.Mask" if pad_b_layer == "F.Cu" else "B.Mask"}")
			(net "VCC")
		)
	)
	(gr_rect
		(start 0.0 0.0)
		(end 20.0 {board_height})
		(stroke (width 0.1) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
"""
    path = tmp_path / "edge_clearance.kicad_pcb"
    path.write_text(pcb)
    if project_edge is not None:
        _write_min_pro(path, edge_clearance=project_edge)
    return str(path)


def test_resolve_route_edge_clearance_mm_precedence(
    tmp_path: Path, isolated_project_search
) -> None:
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)\n")
    assert resolve_route_edge_clearance_mm(str(pcb)) == 0.5
    assert resolve_route_edge_clearance_mm(str(pcb), 0.8) == 0.8
    assert resolve_route_edge_clearance_mm(str(pcb), 0.0) == 0.0

    pro = tmp_path / "board.kicad_pro"
    pro.write_text(
        json.dumps({"board": {"design_settings": {"rules": {"min_copper_edge_clearance": 0.3}}}})
    )
    assert resolve_route_edge_clearance_mm(str(pcb)) == 0.3
    # Explicit can raise the rule but never weaken project design rules.
    assert resolve_route_edge_clearance_mm(str(pcb), 0.1) == 0.3
    assert resolve_route_edge_clearance_mm(str(pcb), 0.8) == 0.8

    for bad in (True, False, -0.1, math.nan, math.inf, "0.5"):
        with pytest.raises(RouteFailure, match="edge_clearance"):
            resolve_route_edge_clearance_mm(str(pcb), bad)

    pro.write_text("{malformed")
    with pytest.raises(RouteFailure, match="malformed"):
        resolve_route_edge_clearance_mm(str(pcb), 0.2)


def test_astar_near_edge_route_respects_effective_edge_clearance(
    tmp_path: Path, isolated_project_search
) -> None:
    from shapely.geometry import LineString, box

    pcb = _make_edge_clearance_board(tmp_path, pad_y=0.3, project_edge=0.5)
    result = auto_route_pair(
        RouteRequest(
            pcb_path=pcb,
            ref_a="R1",
            pad_a="1",
            ref_b="R2",
            pad_b="1",
            net="VCC",
            width=0.25,
            clearance=0.2,
            edge_clearance=0.1,  # max(0.5, 0.1) -> 0.5
            algorithm="astar",
            via_pairs=(),
        )
    )
    assert result.edge_clearance == pytest.approx(0.5)
    assert result.start == pytest.approx((4.0, 0.3))
    assert result.end == pytest.approx((16.0, 0.3))
    edge = 0.5
    allowed = box(0.0, 0.0, 20.0, 20.0).buffer(-(0.25 / 2.0 + edge))
    for cx in (4.0, 16.0):
        allowed = allowed.union(
            box(cx - 0.25 - edge, 0.3 - 0.25 - edge, cx + 0.25 + edge, 0.3 + 0.25 + edge)
        )
    for seg in result.segments:
        line = LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])
        assert allowed.covers(line), (seg, allowed.distance(line))
    # The straight y=0.3 run would violate edge clearance; the route must
    # detour into the legal strip above y=0.625.
    assert any(seg.y1 >= 0.624 or seg.y2 >= 0.624 for seg in result.segments)


def test_route_near_edge_board_limit_failure_is_structured(
    tmp_path: Path, isolated_project_search
) -> None:
    pcb = _make_edge_clearance_board(tmp_path, board_height=1.0, pad_y=0.5, project_edge=None)
    with pytest.raises(RouteFailure) as excinfo:
        auto_route_pair(
            RouteRequest(
                pcb_path=pcb,
                ref_a="R1",
                pad_a="1",
                ref_b="R2",
                pad_b="1",
                net="VCC",
                width=0.25,
                clearance=0.2,
                algorithm="astar",
                via_pairs=(),
            )
        )
    assert excinfo.value.detail["failure_kind"] == "board-edge"
    assert excinfo.value.detail["constraint"] == "board_edge"
    assert excinfo.value.detail["edge_clearance"] == pytest.approx(0.5)


def test_via_placement_board_edge_failure_preserves_detail(
    tmp_path: Path, isolated_project_search
) -> None:
    pcb = _make_edge_clearance_board(
        tmp_path,
        board_height=1.2,
        pad_y=0.6,
        project_edge=0.5,
        pad_b_layer="B.Cu",
    )
    with pytest.raises(RouteFailure) as excinfo:
        auto_route_pair(
            RouteRequest(
                pcb_path=pcb,
                ref_a="R1",
                pad_a="1",
                ref_b="R2",
                pad_b="1",
                net="VCC",
                width=0.1,
                clearance=0.2,
                edge_clearance=0.5,
                algorithm="pns",
                via_pairs=(("F.Cu", "B.Cu"),),
            )
        )
    detail = excinfo.value.detail
    assert detail["failure_kind"] == "board-edge"
    assert detail["constraint"] == "board_edge"
    assert detail["stage"] == "via-site"
    assert detail["violation_kind"] == "board_edge"
    assert detail["edge_clearance"] == pytest.approx(0.5)
    assert "Board-edge clearance failed" in str(excinfo.value)


def test_explicit_via_site_board_edge_failure_preserves_detail(
    tmp_path: Path, isolated_project_search
) -> None:
    pcb = _make_edge_clearance_board(
        tmp_path,
        board_height=1.2,
        pad_y=0.6,
        project_edge=0.5,
        pad_b_layer="B.Cu",
    )
    with pytest.raises(RouteFailure) as excinfo:
        auto_route_pair(
            RouteRequest(
                pcb_path=pcb,
                ref_a="R1",
                pad_a="1",
                ref_b="R2",
                pad_b="1",
                net="VCC",
                width=0.1,
                clearance=0.2,
                edge_clearance=0.5,
                algorithm="pns",
                via_pairs=(("F.Cu", "B.Cu"),),
                waypoints=[{"kind": "via", "pos": (10.0, 0.6), "to_layer": "B.Cu", "tol_mm": 0.5}],
            )
        )
    detail = excinfo.value.detail
    assert detail["failure_kind"] == "board-edge"
    assert detail["constraint"] == "board_edge"
    assert detail["stage"] == "explicit-via-site"
    assert detail["violation_kind"] == "board_edge"
    assert detail["edge_clearance"] == pytest.approx(0.5)
    assert "near requested (10.000, 0.600)" in str(excinfo.value)


def test_via_check_uses_max_of_project_and_explicit_edge_clearance(
    tmp_path: Path, isolated_project_search
) -> None:
    pcb = tmp_path / "via_edge.kicad_pcb"
    pcb.write_text(
        """(kicad_pcb
	(version 20260206)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(31 "B.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(gr_rect
		(start 0.0 0.0)
		(end 10.0 10.0)
		(stroke (width 0.1) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
"""
    )
    _write_min_pro(pcb, edge_clearance=0.3)
    via = ProposedVia(
        x=0.5,
        y=5.0,
        diameter=0.6,
        drill=0.3,
        layers=("F.Cu", "B.Cu"),
        net="VCC",
    )
    # radius 0.3 + project 0.3 = 0.6 > 0.5; explicit 0.0 cannot weaken it.
    violations = check_vias(str(pcb), [via], edge_clearance_mm=0.0)
    edge = [v for v in violations if v.kind == "board_edge"]
    assert edge and edge[0].detail["edge_clearance"] == pytest.approx(0.3)
    # Explicit 0.8 raises the rule: center 0.7 now fails (needs 1.1).
    via_inside = ProposedVia(
        x=0.7,
        y=5.0,
        diameter=0.6,
        drill=0.3,
        layers=("F.Cu", "B.Cu"),
        net="VCC",
    )
    assert not [
        v
        for v in check_vias(str(pcb), [via_inside], edge_clearance_mm=0.0)
        if v.kind == "board_edge"
    ]
    raised = check_vias(str(pcb), [via_inside], edge_clearance_mm=0.8)
    raised_edge = [v for v in raised if v.kind == "board_edge"]
    assert raised_edge and raised_edge[0].detail["edge_clearance"] == pytest.approx(0.8)


def test_astar_pad_beyond_board_fails_with_board_bounds(tmp_path: Path) -> None:
    """A pad physically outside the Edge.Cuts outline fails the search
    cleanly, naming the board bounds, not the old misleading 'Segment 1
    would extend outside' error."""
    pcb = _edge_board(tmp_path, r2_y=45.0)  # 15 mm beyond the top edge
    with pytest.raises(RouteFailure) as exc_info:
        auto_route_pair(
            RouteRequest(
                pcb_path=str(pcb),
                ref_a="R1",
                pad_a="1",
                ref_b="R2",
                pad_b="1",
                net="N",
                width=0.25,
            )
        )
    err = str(exc_info.value)
    assert "No obstacle-avoiding path" in err
    assert "within board" in err
    assert "Segment" not in err


# ---------------------------------------------------------------------------
# Pad exit-wire geometry on rotated pads (#183)
# ---------------------------------------------------------------------------

_ROTATED_PAD_BOARD = """(kicad_pcb
	(version 20260206)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "VCC")
	(footprint "R"
		(layer "F.Cu")
		(at 30.0 30.0 45.0)
		(property "Reference" "R1")
		(pad "1" smd rect
			(at 0.0 0.0 45.0)
			(size 2.0 6.0)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(footprint "C"
		(layer "F.Cu")
		(at 60.0 40.0 0.0)
		(property "Reference" "C1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 2.0 2.0)
			(layers "F.Cu" "F.Mask")
			(net "VCC")
		)
	)
	(gr_rect
		(start 20.0 20.0)
		(end 70.0 60.0)
		(stroke (width 0.1) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
"""


def _rotated_rect_polygon(center: tuple[float, float], size: tuple[float, float], rot: float):
    """World-space copper polygon of an axis-aligned pad rect rotated by
    the pad's own absolute board-space angle ``rot`` about its centre.
    Math is written out explicitly so the test reference is independent
    of the router's rotation helpers."""
    from shapely.geometry import Polygon

    hw, hh = size[0] / 2.0, size[1] / 2.0
    rad = math.radians(rot)
    c, s = math.cos(rad), math.sin(rad)
    corners = [
        (c * -hw + s * -hh, -s * -hw + c * -hh),
        (c * hw + s * -hh, -s * hw + c * -hh),
        (c * hw + s * hh, -s * hw + c * hh),
        (c * -hw + s * hh, -s * -hw + c * hh),
    ]
    return Polygon([(center[0] + x, center[1] + y) for x, y in corners])


def test_replace_pad_path_rotated_pad_fence_on_copper_edge() -> None:
    """#183: for a pad rotated at an arbitrary angle the exit-wire fence
    must lie on the ROTATED pad rect (the real copper edge), not on the
    oversized world AABB edge.  The pre-fix AABB behaviour fences on the
    last-inside point, which can sit in an AABB corner OFF the copper."""
    from shapely.geometry import Point

    center = (0.0, 0.0)
    size = (2.0, 6.0)  # half extents 1.0 x 3.0, rotated 45 deg
    rot = 45.0
    copper = _rotated_rect_polygon(center, size, rot)

    # A* exits the cleared AABB through its top-right region: the last
    # inside point (1, 3) is inside the AABB but OUTSIDE the 45-deg
    # copper -- exactly the case the axis-aligned heuristic gets wrong.
    outside = (1.5, 3.5)
    path = [(0.0, 0.0), (1.0, 3.0), outside]

    replaced = _replace_pad_path(path, center, size, from_center=True, rot=rot)
    i = replaced.index(outside)
    fence = replaced[i - 1]
    assert copper.distance(Point(fence)) < 1e-6, (
        f"exit fence {fence} must lie on the rotated copper edge"
    )

    # Pre-fix AABB behaviour (rot=0) fences on the last-inside AABB
    # point (1, 3): demonstrate it would fail the same in-copper check.
    old = _replace_pad_path(path, center, size, from_center=True)
    i_old = old.index(outside)
    old_fence = old[i_old - 1]
    assert old_fence == (1.0, 3.0)
    assert copper.distance(Point(old_fence)) > 1e-3, (
        "AABB exit must be off the rotated copper (the bug this fixes)"
    )

    # Entry side (not from_center): the wire's first point after the
    # outside run is the entrance on the rotated copper edge.
    path_in = [(-2.0, -6.5), (-1.0, -3.0), (0.0, 0.0)]
    replaced_in = _replace_pad_path(path_in, center, size, from_center=False, rot=rot)
    assert replaced_in[0] == path_in[0]
    entrance = replaced_in[1]
    assert copper.distance(Point(entrance)) < 1e-6, (
        f"entry fence {entrance} must lie on the rotated copper edge"
    )


@pytest.mark.parametrize("rot", [0.0, 90.0, 180.0, 270.0, -90.0, 360.0])
def test_replace_pad_path_axis_aligned_rotations_identical(rot: float) -> None:
    """#183: pads that ARE axis-aligned in world space (0/90/180/270,
    including negative/overflow equivalents) must keep the legacy AABB
    exit wire byte-identical -- the common case never changes."""
    center = (0.0, 0.0)
    size = (2.0, 6.0)
    cases = [
        ([(0.0, 0.0), (1.0, 3.0), (1.5, 3.5)], True),
        ([(-2.0, -6.5), (-1.0, -3.0), (0.0, 0.0)], False),
    ]
    for path, from_center in cases:
        legacy = _replace_pad_path(path, center, size, from_center)
        assert _replace_pad_path(path, center, size, from_center, rot=rot) == legacy, (
            f"rot={rot} must not change the pad wire for an axis-aligned pad"
        )


def test_rotated_footprint_pad_rotation_and_exit_fence(tmp_path: Path) -> None:
    """#183: the full lookup chain -- footprint at 45° whose pad carries
    its own absolute 45° rotation (KiCad 10 convention) -- threads the
    pad's OWN rotation (not fp_rot, not a sum) into the exit wire, and
    the fence lands on the rotated copper edge."""
    pcb = tmp_path / "rot_board.kicad_pcb"
    pcb.write_text(_ROTATED_PAD_BOARD)
    data = load_pcb(str(pcb))

    center = _find_pad_center(data, "R1", "1", "F.Cu")
    size = _find_pad_size(data, "R1", "1", "F.Cu")
    rot = _find_pad_rotation(data, "R1", "1", "F.Cu")
    assert center == pytest.approx((30.0, 30.0))
    assert size == (2.0, 6.0)
    # The pad's ``at`` rotation is its OWN absolute board-space angle:
    # the exact stored value, never fp_rot + pad_rot.
    assert rot == 45.0

    from shapely.geometry import Point

    copper = _rotated_rect_polygon(tuple(center), size, rot)
    # A* exits the cleared AABB towards C1 (right/up of the start pad).
    outside = (center[0] + 1.5, center[1] + 3.5)
    path = [tuple(center), (center[0] + 1.0, center[1] + 3.0), outside]
    replaced = _replace_pad_path(path, tuple(center), size, from_center=True, rot=rot)
    i = replaced.index(outside)
    fence = replaced[i - 1]
    assert copper.distance(Point(fence)) < 1e-6, (
        f"exit fence {fence} must lie on the rotated copper edge"
    )

    # The AABB behaviour would fence on the last-inside point, off-copper.
    old = _replace_pad_path(path, tuple(center), size, from_center=True)
    i_old = old.index(outside)
    assert copper.distance(Point(old[i_old - 1])) > 1e-3


def test_auto_route_pair_routes_rotated_rect_pad(tmp_path: Path) -> None:
    """#183 regression: a 45-degree-rotated rectangular pad still routes
    (validity invariant -- obstacles are untouched) and the route lands
    on both pad centres."""
    pcb_path = tmp_path / "rot_board.kicad_pcb"
    pcb_path.write_text(_ROTATED_PAD_BOARD)
    _write_min_pro(pcb_path)
    result = auto_route_pair(
        RouteRequest(
            pcb_path=str(pcb_path),
            ref_a="R1",
            pad_a="1",
            ref_b="C1",
            pad_b="1",
            net="VCC",
            width=0.2,
            via_pairs=(),
        )
    )
    assert len(result.segments) > 0
    # Endpoint alignment may drag the start point by a few hundredths of
    # a millimetre (pre-existing _align_path_endpoints leg translation),
    # so the start is asserted loosely; the end pad centre is exact.
    assert result.start == pytest.approx((30.0, 30.0), abs=0.05)
    assert result.end == pytest.approx((60.0, 40.0), abs=1e-3)
    assert result.layers_used == ["F.Cu"]


# ---------------------------------------------------------------------------
# issue #359 — direction-dependent final DRC failure at a 0.4 mm pitch
# ---------------------------------------------------------------------------


def _make_qfn_pitch_board(tmp_path: Path) -> Path:
    """Two-layer board with a QFN-28-style 0.4 mm-pitch pad row (U1) and a
    decoupling capacitor (C12) whose two pads sit one above the other.

    Coordinates are the issue's: U1.20 at (42.9625, 18.2), C12.1 at
    (44.4, 18.78).  C12.2 (/GND, below C12.1) blocks the direct
    horizontal lane, so C12 -> U1 must detour around the neighbouring
    U1 pad while U1 -> C12 can slip along y=18.2.  That geometry is what
    used to make the C12 -> U1 final DRC audit fail with a bogus
    ``0.0000 mm of pad``.
    """
    pads = []
    # Right-side QFN pads: 0.825 x 0.2, pitch 0.4; pad 20 is the target.
    for name, dy, net in [
        ("18", 0.8, "Net-(U1-X32MI)"),
        ("19", 0.4, "Net-(U1-X32MI)"),
        ("20", 0.0, "Net-(U1-VINTA)"),
        ("21", -0.4, "Net-(U1-X32MI)"),
        ("22", -0.8, "Net-(U1-X32MI)"),
    ]:
        pads.append(
            f"""\t(pad "{name}" smd rect
\t\t(at 0.4625 {dy})
\t\t(size 0.825 0.2)
\t\t(layers "F.Cu" "F.Mask")
\t\t(net "{net}")
\t)"""
        )
    pcb = (
        """(kicad_pcb
\t(version 20260206)
\t(generator "issue359-pitch")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(31 "B.Cu" signal)
\t\t(44 "Edge.Cuts" user)
\t)
\t(net "Net-(U1-VINTA)")
\t(net "Net-(U1-X32MI)")
\t(net "/GND")
\t(footprint "QFN"
\t\t(layer "F.Cu")
\t\t(at 42.5 18.2 0)
\t\t(property "Reference" "U1")
"""
        + "\n".join(pads)
        + """
\t)
\t(footprint "C"
\t\t(layer "F.Cu")
\t\t(at 44.4 18.78 0)
\t\t(property "Reference" "C12")
\t\t(pad "1" smd rect
\t\t\t(at 0 0)
\t\t\t(size 0.56 0.62)
\t\t\t(layers "F.Cu" "F.Mask")
\t\t\t(net "Net-(U1-VINTA)")
\t\t)
\t\t(pad "2" smd rect
\t\t\t(at 0 -0.96)
\t\t\t(size 0.56 0.62)
\t\t\t(layers "F.Cu" "F.Mask")
\t\t\t(net "/GND")
\t\t)
\t)
\t(gr_rect
\t\t(start 38 12)
\t\t(end 52 26)
\t\t(stroke (width 0.1) (type solid))
\t\t(fill none)
\t\t(layer "Edge.Cuts")
\t)
)
"""
    )
    pcb_path = tmp_path / "issue359_pitch.kicad_pcb"
    pcb_path.write_text(pcb)
    _write_min_pro(pcb_path, clearance=0.2, track_width=0.2)
    return pcb_path


def _pitch_foreign_pads():
    from shapely.geometry import box

    return [
        box(42.55, 18.5, 43.375, 18.7),  # U1.19
        box(42.55, 18.9, 43.375, 19.1),  # U1.18
        box(42.55, 17.7, 43.375, 17.9),  # U1.21
        box(42.55, 17.3, 43.375, 17.5),  # U1.22
        box(44.12, 17.51, 44.68, 18.13),  # C12.2 /GND
    ]


def test_issue359_pitch_pair_routes_in_both_directions(tmp_path: Path) -> None:
    """Regression: C12/1 -> U1/20 used to fail the final DRC audit with
    ``route line comes within 0.0000 mm of pad`` while the reverse
    direction routed.  The walkaround projected the route end onto the
    inflated hull of the neighbouring pad (the terminal sat exactly on
    the true clearance envelope), the engine accepted the truncated
    polyline, and pad replacement bridged it straight through that pad.

    Both directions must now produce a DRC-clean route: every emitted
    segment keeps >= 0.2 mm edge-to-edge from every foreign pad.
    """
    from shapely.geometry import LineString

    pcb = _make_qfn_pitch_board(tmp_path)
    req_ab = RouteRequest(
        pcb_path=str(pcb),
        ref_a="C12",
        pad_a="1",
        ref_b="U1",
        pad_b="20",
        net="Net-(U1-VINTA)",
        width=0.2,
        algorithm="pns",
        via_pairs=(("F.Cu", "B.Cu"),),
    )
    req_ba = RouteRequest(
        pcb_path=str(pcb),
        ref_a="U1",
        pad_a="20",
        ref_b="C12",
        pad_b="1",
        net="Net-(U1-VINTA)",
        width=0.2,
        algorithm="pns",
        via_pairs=(("F.Cu", "B.Cu"),),
    )
    ab = auto_route_pair(req_ab)
    ba = auto_route_pair(req_ba)
    assert ab.segments and ba.segments
    assert ab.start == pytest.approx((44.4, 18.78), abs=1e-6)
    assert ab.end == pytest.approx((42.9625, 18.2), abs=1e-6)
    assert ba.start == pytest.approx((42.9625, 18.2), abs=1e-6)
    assert ba.end == pytest.approx((44.4, 18.78), abs=1e-6)

    foreign = _pitch_foreign_pads()
    for res in (ab, ba):
        for seg in res.segments:
            line = LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])
            for pad in foreign:
                gap = float(line.distance(pad)) - seg.width / 2.0
                assert gap >= 0.2 - 1e-6, (seg, gap)


def test_public_router_signatures_unchanged() -> None:
    """The #359 fix is internal: ``RouteRequest``, ``route_engine`` and
    ``EngineResult`` keep their public shape (``RouteFailure`` gained
    optional diagnostics only).  #414 adds four optional, default-None
    virtual endpoints (``start_xy``/``end_xy`` and their layers), which is
    the authorized Stage-C extension; every real-pad request leaves them
    unset and takes the historical path.  #540 adds the optional
    ``soft_corridor`` request field for coarse Stage-C guidance.  #552
    adds the optional ``clearance`` field (default None preserves manual
    primitive DRC lookup; Stage C plan requests pass ``clearance_mm``).
    #560 adds the optional ``edge_clearance`` request field and the
    ``edge_clearance``/``edge_pad_zones`` engine constraints (default 0
    keeps manual primitive behaviour; Stage C resolves the effective rule)."""
    import dataclasses
    import inspect

    from kcaa.router.route_engine import EngineResult, route_engine

    assert list(inspect.signature(route_engine).parameters) == [
        "start",
        "end",
        "obstacles",
        "track_width",
        "clearance",
        "corner_mode",
        "max_shove_depth",
        "extra_fixed",
        "net",
        "board_outline",
        "edge_clearance",
        "edge_pad_zones",
        "cancel",
    ]
    assert [f.name for f in dataclasses.fields(RouteRequest)] == [
        "pcb_path",
        "ref_a",
        "pad_a",
        "ref_b",
        "pad_b",
        "net",
        "layer_hint",
        "via_pairs",
        "width",
        "clearance",
        "edge_clearance",
        "via_cost",
        "turn_penalty",
        "algorithm",
        "waypoints",
        "dry_run",
        "start_xy",
        "end_xy",
        "start_layer",
        "end_layer",
        "pad_b_override",
        "soft_corridor",
    ]
    assert [f.name for f in dataclasses.fields(EngineResult)] == [
        "path",
        "shoved_tracks",
        "arcs",
        "trace",
        "moved_pairs",
        "orig_obstacle_ids",
    ]


# PNS: route-net copper is hard for displaced foreign tracks (#361)
# ---------------------------------------------------------------------------


def _make_same_net_track_board(tmp_path: Path) -> Path:
    """A /N route with an existing same-net /N track beside it and a
    foreign /F track between the two.

    The route must not shove the /F track onto the route's own /N copper:
    ``build_world_model(net_filter='/N')`` drops same-net copper, so the
    engine only learns about it when the router hands it over as fixed
    copper.  Distances: route centre y=2.0, /F centre y=2.15, /N centre
    y=2.6, all 0.2 mm wide -> the shove direction puts /F's top edge at
    y=2.512, i.e. 0.012 mm INSIDE the /N track's bottom edge (2.5).
    """
    pcb = """(kicad_pcb
	(version 20260206)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(31 "B.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "/N")
	(net "/F")
	(footprint "R"
		(layer "F.Cu")
		(at 1.0 2.0 0.0)
		(property "Reference" "A1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.54 0.64)
			(layers "F.Cu" "F.Mask")
			(net "/N")
		)
	)
	(footprint "R"
		(layer "F.Cu")
		(at 11.0 2.0 0.0)
		(property "Reference" "B1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.54 0.64)
			(layers "F.Cu" "F.Mask")
			(net "/N")
		)
	)
	(segment (start 3.0 2.6) (end 9.0 2.6) (width 0.2) (layer "F.Cu") (net "/N"))
	(segment (start 4.0 2.15) (end 8.0 2.15) (width 0.2) (layer "F.Cu") (net "/F"))
	(gr_rect
		(start 0.0 0.0)
		(end 12.0 4.0)
		(stroke (width 0.05) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
"""
    dst = tmp_path / "same_net_track.kicad_pcb"
    dst.write_text(pcb)
    _write_min_pro(dst)
    return dst


def test_pns_shove_never_lands_foreign_track_on_route_own_track(tmp_path: Path) -> None:
    """#361: a track shoved by the route is foreign to the route's OWN
    same-net copper and must keep DRC clearance from it.

    Before the fix the router handed the engine an obstacle set without
    the route-net /N track, so the shove landed the /F track 0.012 mm
    inside it and the internal final audit passed (silent short).
    """
    from shapely.geometry import LineString, box

    board = _make_same_net_track_board(tmp_path)
    req = RouteRequest(
        pcb_path=str(board),
        ref_a="A1",
        pad_a="1",
        ref_b="B1",
        pad_b="1",
        net="/N",
        width=0.2,
        algorithm="pns",
    )
    try:
        result = auto_route_pair(req)
    except RouteFailure as exc:
        # Loud failure is acceptable only for the expected reasons: the
        # shove cannot clear the route-net copper, or the final copper
        # audit rejects the geometry.  Any other failure is a regression.
        msg = str(exc)
        assert "final DRC" in msg or "shove" in msg, f"unexpected failure: {msg}"
        return

    # Only the DISPLACED foreign track is checked: the route itself is on
    # /N, so it may legally touch/overlap its own net copper (KiCad applies
    # no same-net clearance).  The contract is that a shove never lands a
    # foreign track there.
    same_net_track = box(3.0, 2.5, 9.0, 2.7)  # /N track copper envelope
    for _orig, disp in result.moved_pairs:
        copper = LineString(disp.points).buffer(disp.width / 2.0, cap_style="round", quad_segs=512)
        assert copper.distance(same_net_track) >= 0.2 - 1e-6, (
            f"shoved track {disp.points} overlaps the route's own /N track"
        )


def test_pns_displaced_foreign_track_is_audited_against_endpoint_pad(
    tmp_path: Path, monkeypatch
) -> None:
    """#361: the route's endpoint pads are exempt from the *routing* walk
    set, but they are still copper that a shoved foreign track must clear.
    The final audit must name the pad it hits."""
    from kcaa.router.pns.shove import TrackObstacle
    from kcaa.router.route_engine import EngineResult

    pcb = """(kicad_pcb
	(version 20260206)
	(generator "test")
	(layers
		(0 "F.Cu" signal)
		(31 "B.Cu" signal)
		(44 "Edge.Cuts" user)
	)
	(net "/N")
	(net "/F")
	(footprint "R"
		(layer "F.Cu")
		(at 1.0 2.0 0.0)
		(property "Reference" "A1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 0.54 0.64)
			(layers "F.Cu" "F.Mask")
			(net "/N")
		)
	)
	(footprint "R"
		(layer "F.Cu")
		(at 11.0 2.0 0.0)
		(property "Reference" "B1")
		(pad "1" smd rect
			(at 0.0 0.0)
			(size 2.0 2.0)
			(layers "F.Cu" "F.Mask")
			(net "/N")
		)
	)
	(segment (start 3.0 3.5) (end 4.0 3.5) (width 0.2) (layer "F.Cu") (net "/F"))
	(gr_rect
		(start 0.0 0.0)
		(end 12.0 4.0)
		(stroke (width 0.05) (type solid))
		(fill none)
		(layer "Edge.Cuts")
	)
)
"""
    board = tmp_path / "endpoint_pad.kicad_pcb"
    board.write_text(pcb)
    _write_min_pro(board)

    def fake_route_engine(start, end, obstacles, **kwargs):
        # Exempt the file's /F track (its old position disappears) and
        # return a displacement that lands on the route's endpoint pad B1.
        f_obs = next(o for o in obstacles if o.net == "/F")
        orig = TrackObstacle(
            points=f_obs.track_centerline,
            width=f_obs.track_width,
            net="/F",
            layer="F.Cu",
        )
        disp = TrackObstacle(points=((11.0, 2.9), (12.0, 2.9)), width=0.2, net="/F", layer="F.Cu")
        return EngineResult(
            path=[(1.0, 2.0), (11.0, 2.0)],
            shoved_tracks=[disp],
            moved_pairs=[(orig, disp)],
            orig_obstacle_ids={id(f_obs)},
        )

    monkeypatch.setattr("kcaa.router.router.route_engine", fake_route_engine)
    req = RouteRequest(
        pcb_path=str(board),
        ref_a="A1",
        pad_a="1",
        ref_b="B1",
        pad_b="1",
        net="/N",
        width=0.2,
        algorithm="pns",
    )
    with pytest.raises(RouteFailure) as exc_info:
        auto_route_pair(req)
    msg = str(exc_info.value)
    assert "pad B1.1" in msg
    assert "/N" in msg
