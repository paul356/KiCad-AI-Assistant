"""Unit tests for the hard legality gate primitives (issue #432).

Every number is pinned: overlap/outline/keepout areas, distances and the
boundary conventions (touching, zero-area contact, area threshold, exact
edge-distance threshold).
"""

from __future__ import annotations

import math
from pathlib import Path

import sexpdata

from kcaa.placement.legality import (
    AREA_EPS_MM2,
    BLOCKING_RULES,
    CourtyardBox,
    Violation,
    courtyard_overlap_area,
    hard_gate,
    keepout_matches_side,
    keepout_rules,
    measure_violations,
    opening_intrusion_area,
    outline_excess_area,
    outline_geometry,
    placement_clear,
    resolve_edge_clearance_mm,
)
from kcaa.placement.legalizer import _is_clear, _Item
from kcaa.router.world_model import _board_outline, build_world_model
from kcaa.utils.pcb_sexp_utils import load_pcb

FIXTURE_DIR = Path(__file__).parent / "fixtures"
NONRECT_FIXTURE = FIXTURE_DIR / "board_nonrect_arc.kicad_pcb"
KEEPOUT_FIXTURE = FIXTURE_DIR / "board_keepout_L.kicad_pcb"
MOZC_FIXTURE = FIXTURE_DIR / "board_mozc_dial.kicad_pcb"


def _outline_rect(width: float = 40.0, height: float = 40.0) -> str:
    return f"""
    (gr_line (start 0 0) (end {width} 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start {width} 0) (end {width} {height}) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start {width} {height}) (end 0 {height}) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 0 {height}) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    """


def _outline_open() -> str:
    return """
    (gr_line (start 0 0) (end 40 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 40 0) (end 40 40) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 40 40) (end 0 40) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    """


def _outline_panel() -> str:
    # Rebuild the second rectangle explicitly.
    second = """
    (gr_line (start 60 0) (end 100 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 100 0) (end 100 40) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 100 40) (end 60 40) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 60 40) (end 60 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    """
    return _outline_rect() + second


def _outline_uneven_panel_face() -> str:
    """Smaller 40x30 disjoint face at (60,0)-(100,30)."""
    return """
    (gr_line (start 60 0) (end 100 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 100 0) (end 100 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 100 30) (end 60 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 60 30) (end 60 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    """


def _outline_uneven_panel() -> str:
    """Two disjoint faces; the left 40x40 face has the larger area.

    The router's usable outline is the left face, so the right 40x30 face and
    the x in (40, 60) gap are both outside the confined containment region.
    """
    return _outline_rect() + _outline_uneven_panel_face()


def _outline_holey_rect() -> str:
    return (
        _outline_rect()
        + """
    (gr_rect (start 10 10) (end 20 20) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    """
    )


def _outline_panel_with_cutout() -> str:
    """Panel whose max-area face is the 40x40 face with a 10x10 cutout.

    The smaller 40x30 face is disjoint, so the panel branch fires and face A
    is the selected max-area face; the cutout is one of its interior rings.
    """
    return _outline_holey_rect() + _outline_uneven_panel_face()


def _fp(
    reference: str,
    x: float,
    y: float,
    *,
    layer: str = "F.Cu",
    half: float = 1.0,
    rotation: float = 0.0,
    pads: int = 2,
) -> str:
    pad_nodes = "".join(
        f"""
        (pad "{index + 1}" smd rect
            (at {index * 0.5} 0)
            (size 0.4 0.4)
            (layers "F.Cu" "F.Mask")
        )
        """
        for index in range(pads)
    )
    return f"""
    (footprint "Fixture:R_0402"
        (layer "{layer}")
        (at {x!r} {y!r} {rotation!r})
        (property "Reference" "{reference}")
        {pad_nodes}
        (fp_rect
            (start {-half!r} {-half!r})
            (end {half!r} {half!r})
            (stroke (width 0.05) (type solid))
            (fill no)
            (layer "F.CrtYd")
        )
    )
    """


def _zone(
    polygon: list[tuple[float, float]],
    *,
    layer: str = "F.Cu",
    layers: tuple[str, ...] | None = None,
    footprints: str | None = "not_allowed",
) -> str:
    flags = "".join(f"({name} not_allowed)" for name in ("tracks", "vias", "pads", "copperpour"))
    if footprints is not None:
        flags += f"(footprints {footprints})"
    points = " ".join(f"(xy {x!r} {y!r})" for x, y in polygon)
    if layers is None:
        layer_node = f'(layer "{layer}")'
    else:
        layer_node = "(layers " + " ".join(f'"{name}"' for name in layers) + ")"
    return f"""
    (zone
        (net 0 "")
        {layer_node}
        (keepout
            {flags}
        )
        (hatch edge 0.5)
        (polygon
            (pts {points})
        )
    )
    """


def _board(outline: str, footprints: str = "", zones: str = "") -> list:
    return sexpdata.loads(
        f'(kicad_pcb (version 20260206) (generator "pcbnew") '
        f'(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user)) '
        f"{outline} {zones} {footprints})"
    )


def _violations(
    board: list,
    positions: dict[str, tuple[float, float]],
    *,
    limit: float = 0.5,
    movable: set[str] | None = None,
) -> list[dict]:
    return [
        violation.to_dict()
        for violation in measure_violations(
            board,
            positions,
            edge_clearance_mm=limit,
            movable=movable or set(),
        )
    ]


def _rules(payloads: list[dict]) -> list[str]:
    return [payload["rule"] for payload in payloads]


# ---------------------------------------------------------------------------
# Courtyard overlap
# ---------------------------------------------------------------------------


def test_overlap_area_is_the_exact_intersection() -> None:
    """Two 2x2 boxes offset by (1, 1) overlap by exactly 1.0 mm²."""
    board = _board(_outline_rect(), _fp("R1", 10, 10) + _fp("R2", 11, 11))

    payloads = _violations(board, {})

    assert _rules(payloads) == ["courtyard_overlap"]
    assert payloads[0]["reference"] == "R2"
    assert payloads[0]["other_reference"] == "R1"
    assert payloads[0]["value"] == 1.0
    assert payloads[0]["limit"] == 0.0
    assert payloads[0]["location"] == {"x": 10.5, "y": 10.5}


def test_overlap_offset_on_one_axis_doubles_the_area() -> None:
    """Two 2x2 boxes offset by (1, 0) overlap by exactly 2.0 mm²."""
    board = _board(_outline_rect(), _fp("R1", 10, 10) + _fp("R2", 11, 10))

    payloads = _violations(board, {})

    assert payloads[0]["value"] == 2.0
    assert payloads[0]["location"] == {"x": 10.5, "y": 10.0}


def test_touching_edges_and_zero_area_contact_are_legal() -> None:
    """Touching edges are legal, matching ``_bboxes_overlap``."""
    board = _board(_outline_rect(), _fp("R1", 10, 10) + _fp("R2", 12, 10))

    assert _violations(board, {}) == []
    assert courtyard_overlap_area(CourtyardBox(0, 0, 2, 2), CourtyardBox(2, 0, 4, 2)) == 0.0


def test_area_at_or_below_epsilon_is_legal() -> None:
    """A sub-threshold sliver (8e-10 mm²) is legal; 1.2e-9 mm² is reported."""
    below = _zone([(11 - 4e-10, 8), (20, 8), (20, 12), (11 - 4e-10, 12)])
    above = _zone([(11 - 6e-10, 8), (20, 8), (20, 12), (11 - 6e-10, 12)])
    tiny = _board(_outline_rect(), _fp("R1", 10, 10), below)
    over = _board(_outline_rect(), _fp("R1", 10, 10), above)

    assert _violations(tiny, {}) == []
    raw = measure_violations(over, {}, edge_clearance_mm=0.5)
    assert _rules([violation.to_dict() for violation in raw]) == ["keepout_violation"]
    # The raw measurement is above the epsilon; reporting rounds to 6 decimals.
    assert 1.2e-9 - 1e-12 <= raw[0].value <= 1.2e-9 + 1e-12
    assert raw[0].to_dict()["value"] == 0.0

    # The box predicate itself agrees with the epsilon boundary.
    assert (
        courtyard_overlap_area(CourtyardBox(0, 0, 2, 2), CourtyardBox(2 - 4e-10, 0, 4, 2))
        <= AREA_EPS_MM2
    )
    assert (
        courtyard_overlap_area(CourtyardBox(0, 0, 2, 2), CourtyardBox(2 - 6e-10, 0, 4, 2))
        > AREA_EPS_MM2
    )


def test_opposite_sides_never_overlap_and_unknown_side_hits_both() -> None:
    """Same-side only: F/B may share XY; an unknown side collides with both."""
    board = _board(
        _outline_rect(),
        _fp("R1", 10, 10, layer="F.Cu") + _fp("R2", 10, 10, layer="B.Cu"),
    )
    assert _violations(board, {}) == []

    unknown = _board(
        _outline_rect(),
        _fp("R1", 10, 10, layer="F.Cu") + _fp("R2", 10, 10, layer="In1.Cu"),
    )
    payloads = _violations(unknown, {})
    assert [payload["rule"] for payload in payloads] == ["courtyard_overlap"]


def test_movable_side_is_the_reported_reference() -> None:
    """A movable/fixed pair is reported under the movable reference."""
    board = _board(_outline_rect(), _fp("R1", 10, 10) + _fp("R2", 11, 10))

    payloads = _violations(board, {}, movable={"R2"})

    assert payloads[0]["reference"] == "R2"
    assert payloads[0]["other_reference"] == "R1"
    assert hard_gate(measure_violations(board, {}, edge_clearance_mm=0.5, movable={"R2"}), {"R2"})
    assert not hard_gate(
        measure_violations(board, {}, edge_clearance_mm=0.5, movable={"R2"}), {"R1"}
    )


def test_scan_and_gate_agree_on_the_overlap_epsilon() -> None:
    """The candidate scan uses the same AREA_EPS_MM2 as the reported rule."""
    geometry = outline_geometry(_board(_outline_rect()))
    keepouts = keepout_rules(_board(_outline_rect()))
    item = _Item(
        reference="R1",
        x=0.0,
        y=0.0,
        rotation=0.0,
        side="F",
        offset=(0.0, 0.0, 0.0, 0.0),
        has_geometry=True,
        movable=True,
    )
    candidate = CourtyardBox(0.0, 0.0, 2.0, 2.0)
    below = _Item(
        reference="R2",
        x=2.0 - 4e-10,
        y=0.0,
        rotation=0.0,
        side="F",
        offset=(0.0, 0.0, 2.0, 2.0),
        has_geometry=True,
        movable=True,
    )
    above = _Item(
        reference="R2",
        x=2.0 - 6e-10,
        y=0.0,
        rotation=0.0,
        side="F",
        offset=(0.0, 0.0, 2.0, 2.0),
        has_geometry=True,
        movable=True,
    )

    assert _is_clear(item, candidate, [below], geometry, keepouts)
    assert not _is_clear(item, candidate, [above], geometry, keepouts)


# ---------------------------------------------------------------------------
# Outline containment
# ---------------------------------------------------------------------------


def test_outline_violation_area_and_corner_distance() -> None:
    """A half-out 2x2 courtyard reports 1.0 mm² outside and 0.5 mm max distance."""
    board = _board(_outline_rect(), _fp("R1", 39.5, 10))

    payloads = _violations(board, {})

    assert _rules(payloads) == ["outline_violation"]
    assert payloads[0]["value"] == 1.0
    assert payloads[0]["location"] == {"x": 40.25, "y": 10.0}
    assert payloads[0]["max_distance_mm"] == 0.5


def test_courtyard_fully_inside_has_no_outline_violation() -> None:
    board = _board(_outline_rect(), _fp("R1", 10, 10))
    assert _violations(board, {}) == []


# ---------------------------------------------------------------------------
# Keepout intrusion
# ---------------------------------------------------------------------------


def test_keepout_intrusion_area() -> None:
    """A 2x2 courtyard fully inside an F.Cu keepout reports 4.0 mm²."""
    zone = _zone([(15, 3), (30, 3), (30, 12), (15, 12)])
    board = _board(_outline_rect(), _fp("R1", 20, 7), zone)

    payloads = _violations(board, {})

    assert _rules(payloads) == ["keepout_violation"]
    assert payloads[0]["value"] == 4.0
    assert payloads[0]["keepout_layer"] == "F.Cu"
    assert payloads[0]["location"] == {"x": 20.0, "y": 7.0}


def test_keepout_footprints_allowed_does_not_block() -> None:
    zone = _zone([(15, 3), (30, 3), (30, 12), (15, 12)], footprints="allowed")
    board = _board(_outline_rect(), _fp("R1", 20, 7), zone)

    assert _violations(board, {}) == []


def test_missing_footprints_flag_blocks_conservatively() -> None:
    zone = _zone([(15, 3), (30, 3), (30, 12), (15, 12)], footprints=None)
    board = _board(_outline_rect(), _fp("R1", 20, 7), zone)

    assert [rule.footprints_allowed for rule in keepout_rules(board)] == [False]
    assert _rules(_violations(board, {})) == ["keepout_violation"]


def test_keepout_layer_matching() -> None:
    """B.Cu keepout ignores F footprints; inner-copper keepout ignores both."""
    zone_b = _zone([(15, 3), (30, 3), (30, 12), (15, 12)], layer="B.Cu")
    front = _board(_outline_rect(), _fp("R1", 20, 7, layer="F.Cu"), zone_b)
    back = _board(_outline_rect(), _fp("R1", 20, 7, layer="B.Cu"), zone_b)
    assert _violations(front, {}) == []
    assert _rules(_violations(back, {})) == ["keepout_violation"]

    zone_inner = _zone([(15, 3), (30, 3), (30, 12), (15, 12)], layer="In1.Cu")
    assert len(keepout_rules(_board(_outline_rect(), "", zone_inner))) == 1
    inner_front = _board(_outline_rect(), _fp("R1", 20, 7, layer="F.Cu"), zone_inner)
    assert _violations(inner_front, {}) == []


def test_multi_layer_keepout_is_enforced() -> None:
    """A (layers ...) keepout blocks a footprint on a matching side."""
    zone = _zone(
        [(15, 3), (30, 3), (30, 12), (15, 12)],
        layers=("F.Cu", "B.Cu"),
    )
    board = _board(_outline_rect(), _fp("R1", 20, 7), zone)

    rules = keepout_rules(board)
    assert len(rules) == 1
    assert rules[0].obstacle.layers == frozenset({"F.Cu", "B.Cu"})

    payloads = _violations(board, {})

    assert _rules(payloads) == ["keepout_violation"]
    assert payloads[0]["value"] == 4.0
    assert payloads[0]["keepout_layer"] == "F.Cu"


def test_multi_layer_keepout_blocks_both_outer_sides() -> None:
    """The same (F.Cu, B.Cu) zone blocks F- and B-side footprints."""
    zone = _zone([(15, 3), (30, 3), (30, 12), (15, 12)], layers=("F.Cu", "B.Cu"))

    front = _board(_outline_rect(), _fp("R1", 20, 7, layer="F.Cu"), zone)
    front_payloads = _violations(front, {})
    assert _rules(front_payloads) == ["keepout_violation"]
    assert front_payloads[0]["keepout_layer"] == "F.Cu"

    back = _board(_outline_rect(), _fp("R1", 20, 7, layer="B.Cu"), zone)
    back_payloads = _violations(back, {})
    assert _rules(back_payloads) == ["keepout_violation"]
    assert back_payloads[0]["keepout_layer"] == "B.Cu"


def test_multi_layer_inner_keepout_does_not_block_surface_footprints() -> None:
    """An (In1.Cu, In2.Cu) zone is parsed but does not block a surface part."""
    zone = _zone([(15, 3), (30, 3), (30, 12), (15, 12)], layers=("In1.Cu", "In2.Cu"))
    board = _board(_outline_rect(), _fp("R1", 20, 7, layer="F.Cu"), zone)

    rules = keepout_rules(board)
    assert len(rules) == 1
    assert rules[0].obstacle.layers == frozenset({"In1.Cu", "In2.Cu"})
    assert not keepout_matches_side(rules[0], "F")
    assert not keepout_matches_side(rules[0], "B")

    assert _violations(board, {}) == []


def test_multi_layer_keepout_footprints_allowed_does_not_block() -> None:
    """The (footprints allowed) flag is honored for multi-layer keepouts."""
    zone = _zone(
        [(15, 3), (30, 3), (30, 12), (15, 12)],
        layers=("F.Cu", "B.Cu"),
        footprints="allowed",
    )
    board = _board(_outline_rect(), _fp("R1", 20, 7), zone)

    assert [rule.footprints_allowed for rule in keepout_rules(board)] == [True]
    assert _violations(board, {}) == []


def test_placement_and_routing_agree_on_a_multi_layer_keepout() -> None:
    """One fixture: both sides see the same layers/polygon and conclusion."""
    zone = _zone([(15, 3), (30, 3), (30, 12), (15, 12)], layers=("F.Cu", "B.Cu"))
    board = _board(_outline_rect(), _fp("R1", 20, 7, layer="F.Cu"), zone)

    rules = keepout_rules(board)
    assert len(rules) == 1
    placement_obstacle = rules[0].obstacle
    assert placement_obstacle.layers == frozenset({"F.Cu", "B.Cu"})

    world = build_world_model("<in-memory>", data=board)
    routing_keepouts = [o for o in world.obstacles if o.kind == "keepout"]
    assert len(routing_keepouts) == 1
    routing_obstacle = routing_keepouts[0]
    assert routing_obstacle.layers == placement_obstacle.layers
    assert routing_obstacle.shape.symmetric_difference(placement_obstacle.shape).area == 0.0

    assert routing_obstacle in world.on_layer("F.Cu")
    assert routing_obstacle in world.on_layer("B.Cu")
    assert world.on_layer("In1.Cu") == []
    assert keepout_matches_side(rules[0], "F")
    assert keepout_matches_side(rules[0], "B")

    assert _rules(_violations(board, {})) == ["keepout_violation"]


def test_keepout_unknown_side_blocks_both() -> None:
    zone_b = _zone([(15, 3), (30, 3), (30, 12), (15, 12)], layer="B.Cu")
    board = _board(_outline_rect(), _fp("R1", 20, 7, layer="In1.Cu"), zone_b)

    assert _rules(_violations(board, {})) == ["keepout_violation"]


# ---------------------------------------------------------------------------
# Edge clearance (diagnostic only)
# ---------------------------------------------------------------------------


def test_edge_clearance_reports_tier1_distance() -> None:
    board = _board(_outline_rect(), _fp("J1", 2, 10, pads=1))

    payloads = _violations(board, {}, limit=1.5)

    assert _rules(payloads) == ["edge_clearance"]
    assert payloads[0]["value"] == 1.0
    assert payloads[0]["limit"] == 1.5
    # The nearest point is on a tie along the left edge; x is pinned and y
    # lies on the courtyard's left edge.
    assert payloads[0]["location"]["x"] == 0.0
    assert 9.0 <= payloads[0]["location"]["y"] <= 11.0
    assert payloads[0]["classification"] == "tier1_anchor"
    assert "edge_clearance" not in BLOCKING_RULES


def test_edge_distance_exactly_at_the_limit_is_legal() -> None:
    board = _board(_outline_rect(), _fp("J1", 2, 10, pads=1))

    assert _violations(board, {}, limit=1.0) == []


def test_edge_clearance_ignores_non_tier1() -> None:
    board = _board(_outline_rect(), _fp("R1", 2, 10))

    assert _violations(board, {}, limit=2.0) == []


# ---------------------------------------------------------------------------
# Outline modes
# ---------------------------------------------------------------------------


def test_mode_rectangular_board_uses_bounding_box() -> None:
    geometry = outline_geometry(_board(_outline_rect()))
    assert geometry.mode == "bounding_box"
    assert geometry.openings == ()
    fixture = outline_geometry(load_pcb(str(MOZC_FIXTURE)))
    assert fixture.mode == "bounding_box"
    assert fixture.openings == ()


def test_mode_nonrectangular_board_uses_true_outline() -> None:
    geometry = outline_geometry(load_pcb(str(NONRECT_FIXTURE)))
    assert geometry.mode == "true_outline"
    assert geometry.polygon is not None
    assert geometry.openings == ()


def test_mode_panel_confines_containment_to_the_router_outline() -> None:
    """A panel is contained to the max-area face, exactly like the router."""
    board = _board(_outline_panel())
    panel = outline_geometry(board)

    assert panel.mode == "true_outline"
    assert panel.polygon is not None
    assert panel.polygon.equals(_board_outline(board))
    assert panel.openings == ()


def test_mode_open_outline_falls_back_to_bounding_box() -> None:
    open_ = outline_geometry(_board(_outline_open()))
    assert open_.mode == "bounding_box"
    assert open_.polygon is None
    assert open_.openings == ()


def test_panel_gap_courtyard_is_an_outline_violation_and_is_refused() -> None:
    """A part between disjoint panel faces is outside the router's outline."""
    board = _board(_outline_uneven_panel())
    geometry = outline_geometry(board)
    # Gap courtyard (49,14)-(51,16): wholly between the x=40 and x=60 edges.
    box = CourtyardBox(min_x=49.0, min_y=14.0, max_x=51.0, max_y=16.0)

    assert outline_excess_area(box, geometry) == 4.0
    assert not placement_clear(box, "F", geometry, keepout_rules(board))

    payloads = _violations(_board(_outline_uneven_panel(), _fp("R1", 50, 15)), {})

    assert _rules(payloads) == ["outline_violation"]
    assert payloads[0]["reference"] == "R1"
    assert payloads[0]["value"] == 4.0
    assert payloads[0]["location"] == {"x": 50.0, "y": 15.0}


def test_panel_part_on_the_max_area_face_is_accepted() -> None:
    """A courtyard wholly on the selected face has no outline finding."""
    board = _board(_outline_uneven_panel(), _fp("R1", 20, 20))
    geometry = outline_geometry(board)
    box = CourtyardBox(min_x=19.0, min_y=19.0, max_x=21.0, max_y=21.0)

    assert outline_excess_area(box, geometry) == 0.0
    assert placement_clear(box, "F", geometry, keepout_rules(board))
    assert _violations(board, {}) == []


def test_panel_part_on_the_smaller_face_is_refused_like_the_router() -> None:
    """The non-selected face gets no copper from the router, so no part either."""
    board = _board(_outline_uneven_panel(), _fp("R1", 80, 15))
    geometry = outline_geometry(board)
    box = CourtyardBox(min_x=79.0, min_y=14.0, max_x=81.0, max_y=16.0)

    assert outline_excess_area(box, geometry) == 4.0
    assert not placement_clear(box, "F", geometry, keepout_rules(board))
    assert _rules(_violations(board, {})) == ["outline_violation"]


def test_panel_cutout_in_the_max_area_face_reports_an_opening_violation() -> None:
    """Openings are the selected face's interior rings, not any face's."""
    board = _board(_outline_panel_with_cutout(), _fp("R1", 15, 15))
    geometry = outline_geometry(board)

    assert geometry.mode == "true_outline"
    assert len(geometry.openings) == 1
    # Courtyard (14,14)-(16,16) sits wholly inside the 10x10 cutout.
    box = CourtyardBox(min_x=14.0, min_y=14.0, max_x=16.0, max_y=16.0)
    assert opening_intrusion_area(box, geometry) == 4.0
    assert outline_excess_area(box, geometry) == 0.0
    assert not placement_clear(box, "F", geometry, keepout_rules(board))

    payloads = _violations(board, {})

    assert _rules(payloads) == ["opening_violation"]
    assert payloads[0]["reference"] == "R1"
    assert payloads[0]["value"] == 4.0
    assert payloads[0]["location"] == {"x": 15.0, "y": 15.0}


def test_panel_part_on_the_max_area_face_outside_its_cutout_is_accepted() -> None:
    """The face's exterior is not its opening: a part beside the cutout is legal."""
    board = _board(_outline_panel_with_cutout(), _fp("R1", 30, 30))
    geometry = outline_geometry(board)
    box = CourtyardBox(min_x=29.0, min_y=29.0, max_x=31.0, max_y=31.0)

    assert geometry.mode == "true_outline"
    assert len(geometry.openings) == 1
    assert opening_intrusion_area(box, geometry) == 0.0
    assert outline_excess_area(box, geometry) == 0.0
    assert placement_clear(box, "F", geometry, keepout_rules(board))
    assert _violations(board, {}) == []


def test_panel_placement_outline_matches_the_router_usable_outline() -> None:
    """Cross-validation: placement and routing confine to the same polygon."""
    board = _board(_outline_uneven_panel())
    geometry = outline_geometry(board)
    world = build_world_model("<in-memory>", data=board)

    assert world.board_outline is not None
    assert geometry.polygon is not None
    assert geometry.polygon.equals(world.board_outline)
    assert geometry.polygon.symmetric_difference(world.board_outline).area == 0.0
    assert geometry.polygon.equals(_board_outline(board))


def test_mode_rectangular_board_with_cutout_stays_bounding_box_and_enforces_openings() -> None:
    """A rectangular board keeps the AABB outer edge but now enforces cutouts."""
    geometry = outline_geometry(_board(_outline_holey_rect()))
    assert geometry.mode == "bounding_box"
    assert geometry.polygon is None
    assert len(geometry.openings) == 1


def test_rectangular_cutout_intrusion_reports_opening_violation() -> None:
    """A courtyard inside a rectangular board's cutout is a blocking finding."""
    board = _board(_outline_holey_rect(), _fp("R1", 15, 15))
    geometry = outline_geometry(board)
    assert geometry.mode == "bounding_box"
    assert len(geometry.openings) == 1

    payloads = _violations(board, {})

    assert _rules(payloads) == ["opening_violation"]
    assert payloads[0]["reference"] == "R1"
    assert payloads[0]["value"] == 4.0
    assert payloads[0]["limit"] == 0.0
    assert payloads[0]["location"] == {"x": 15.0, "y": 15.0}


def test_rectangular_board_without_cutout_reports_no_openings() -> None:
    """A rectangular board with no cutout stays on the legacy no-opening path."""
    board = _board(_outline_rect(), _fp("R1", 10, 10))
    geometry = outline_geometry(board)
    assert geometry.mode == "bounding_box"
    assert geometry.openings == ()
    assert _violations(board, {}) == []


def test_rectangular_cutout_touching_edge_is_legal_but_straddling_reports() -> None:
    """Boundary contact follows the ``opening_violation`` area convention."""
    touching = _board(_outline_holey_rect(), _fp("R1", 21, 15))
    assert _violations(touching, {}) == []

    # Courtyard (19,14)-(21,16) straddles the cutout's x=20 edge: 2 mm² inside.
    straddling = _board(_outline_holey_rect(), _fp("R1", 20, 15))
    payloads = _violations(straddling, {})

    assert _rules(payloads) == ["opening_violation"]
    assert payloads[0]["value"] == 2.0


def test_true_outline_openings_are_reported() -> None:
    """A non-rectangular outline with an internal loop reports opening rules."""
    outline = """
    (gr_line (start 0 0) (end 40 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 40 0) (end 40 20) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 40 20) (end 30 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 30 30) (end 0 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 0 30) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_rect (start 10 10) (end 20 20) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    """
    board = _board(outline, _fp("R1", 15, 15))
    geometry = outline_geometry(board)
    assert geometry.mode == "true_outline"
    assert len(geometry.openings) == 1

    payloads = _violations(board, {})
    assert _rules(payloads) == ["opening_violation"]
    assert payloads[0]["value"] == 4.0


def test_true_outline_straddling_an_opening_reports_it_once() -> None:
    """The outline rule uses the exterior only, so the opening is not double-reported."""
    outline = """
    (gr_line (start 0 0) (end 40 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 40 0) (end 40 20) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 40 20) (end 30 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 30 30) (end 0 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_line (start 0 30) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    (gr_rect (start 10 10) (end 20 20) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
    """
    # Courtyard (19,14)-(21,16) straddles the opening's x=20 edge: 2 mm² inside.
    board = _board(outline, _fp("R1", 20, 15))

    payloads = _violations(board, {})

    assert _rules(payloads) == ["opening_violation"]
    assert payloads[0]["value"] == 2.0


# ---------------------------------------------------------------------------
# Reporting shape and thresholds
# ---------------------------------------------------------------------------


def test_violation_to_dict_rounds_at_the_boundary() -> None:
    violation = Violation(
        reference="R1",
        rule="outline_violation",
        value=1.0 / 3.0,
        limit=0.0,
        location={"x": 1.0 / 3.0, "y": 2.0 / 3.0},
        extra={"max_distance_mm": 1.0 / 3.0},
    )

    payload = violation.to_dict()

    assert payload["value"] == 0.333333
    assert payload["location"] == {"x": 0.333333, "y": 0.666667}
    assert set(payload) >= {"reference", "rule", "value", "limit", "location"}
    assert payload["max_distance_mm"] == 1.0 / 3.0


def test_resolve_threshold_defaults_to_kicad_default_without_project() -> None:
    assert resolve_edge_clearance_mm(str(MOZC_FIXTURE), None) == 0.5


def test_resolve_threshold_reads_project_design_rules(tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    board.write_text(MOZC_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "board.kicad_pro").write_text(
        '{"board": {"design_settings": {"rules": {"min_copper_edge_clearance": 0.3}}}}',
        encoding="utf-8",
    )

    assert resolve_edge_clearance_mm(str(board), None) == 0.3
    assert resolve_edge_clearance_mm(str(board), 0.7) == 0.7


def test_resolve_threshold_rejects_invalid_overrides() -> None:
    for bad in (True, False, -0.1, math.nan, math.inf):
        try:
            resolve_edge_clearance_mm(str(MOZC_FIXTURE), bad)
        except ValueError as exc:
            assert "edge_clearance_mm" in str(exc)
        else:  # pragma: no cover - failure path
            raise AssertionError(f"accepted invalid edge_clearance_mm {bad!r}")
    assert resolve_edge_clearance_mm(str(MOZC_FIXTURE), 0) == 0.0
    assert resolve_edge_clearance_mm(str(MOZC_FIXTURE), 2) == 2.0
