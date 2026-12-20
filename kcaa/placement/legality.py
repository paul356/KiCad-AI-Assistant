"""Hard legality gate for PCB placement (issue #432).

This module is the single authoritative implementation of the placement
legality rules and of the structured violation metrics the placement tools
report.  It does **not** re-implement any board parsing:

* the Edge.Cuts outline, its openings and the keepout polygons come from
  :mod:`kcaa.router.world_model` — the same parser the router uses;
* courtyard boxes come from
  :func:`kcaa.utils.pcb_board_utils.get_fp_courtyard_bbox`;
* footprint sides and the same-side collision rule come from
  :mod:`kcaa.tools.pcb_placement_helpers`.

Rules
-----

``courtyard_overlap``
    Two courtyards on the same board side overlap with a strictly positive
    area.  Touching edges and zero-area contact are legal, matching
    ``_bboxes_overlap``.  An unknown side collides with both sides.
``outline_violation``
    A courtyard extends outside the board.  On a non-rectangular single
    outline and on a panel the reference is the true Edge.Cuts polygon the
    router fences to (for a panel, the maximum-area face returned by
    ``world_model._board_outline``); on a rectangular or open outline it is
    the Edge.Cuts AABB.
``keepout_violation``
    A courtyard intrudes into a ``(zone (keepout ...))`` polygon whose
    ``(footprints ...)`` flag is ``not_allowed`` or absent.  A keepout zone
    without an explicit ``(footprints allowed)`` therefore blocks placement
    (conservative).  A keepout matches the footprint side through
    ``F.Cu``/``B.Cu``; an inner-copper keepout does not block surface
    placement and an unknown footprint side matches both.
``opening_violation``
    A courtyard intrudes into an internal Edge.Cuts opening (a closed loop
    inside the outer outline).  Openings match every copper layer.  Openings
    are considered in every mode that has a closed outer polygon: a
    non-rectangular ``true_outline`` board, a panel (the selected max-area
    face's interior rings) and a rectangular ``bounding_box`` board all
    enforce them.  An open/absent outline still falls back to the AABB
    without opening enforcement.
``edge_clearance``
    Distance from a tier-1 anchor courtyard (connectors, mounting holes,
    test points, single-pad parts) to the board edge is below the configured
    limit.  This rule is **diagnostic only**: it is never part of
    :data:`BLOCKING_RULES`, because anchors are held fixed by design and the
    absolute-qualification criteria belong to Phase B.

Boundary conventions (all deliberate):

* touching courtyards and zero-area contact are legal;
* an overlap/outline/keepout/opening area of at most ``AREA_EPS_MM2``
  (``1e-9`` mm²) is legal;
* an edge distance exactly equal to the limit is legal;
* reported ``value``/``limit`` and location coordinates are rounded to six
  decimals at the reporting boundary; internal geometry is never rounded.

Outline modes
-------------

``bounding_box``
    Used for a rectangular outline (including a rectangular board with an
    internal cutout, whose openings are still enforced) and for an
    open/absent outline.  Containment stays the historical AABB; a
    rectangular board without cutouts is byte-identical to the previous
    behaviour.
``true_outline``
    Used for a single closed, non-rectangular Edge.Cuts face and for a panel
    with several disjoint faces.  Containment and openings are evaluated
    against the real polygon: for a panel that is the router's usable
    outline, the maximum-area face returned by ``_board_outline``, so a part
    in the gap between panel boards is refused exactly as the router refuses
    copper there.

Arc discretisation is inherited from the router: every arc is sampled into
16 chords through the start/mid/end points, and the sampled endpoints are
pinned to the exact input points.  The chord lies inside the true arc.  For
the **outer** boundary that shrinks the board polygon, so containment
over-reports (conservative); for an **internal opening** the same chords
shrink the hole, so opening intrusion is under-reported by the same amount.
For an arc of radius ``r`` and sweep ``theta`` the sagitta error per segment
is bounded by ``r * (1 - cos(theta / 32))`` (16 chords).  A quarter arc of
``r = 10 mm`` gives ``0.012045 mm``.  Circles are sampled into 32 chords, with
error bounded by ``r * (1 - cos(pi / 32))`` (about ``0.048 mm`` at
``r = 10 mm``).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
import math
from typing import Any, NamedTuple

from shapely.geometry import Point, Polygon
from shapely.geometry import box as _shapely_box
from shapely.ops import nearest_points

from kcaa.router import world_model
from kcaa.tools.pcb_placement_helpers import (
    _bboxes_overlap,
    _classify_footprint,
    _get_board_bounds_or_fallback,
    _get_footprint_sides,
    _sides_can_collide,
)
from kcaa.utils.pcb_board_utils import get_fp_courtyard_bbox
from kcaa.utils.pcb_design_rules import get_effective_design_rules_from_file
from kcaa.utils.pcb_footprint_utils import get_fp_at, get_fp_property
from kcaa.utils.sexp_utils import sym_str as _sym

#: Areas at or below this value are treated as contact, not violation.
AREA_EPS_MM2 = 1e-9

#: Rules that refuse a placement.  ``edge_clearance`` is deliberately absent:
#: it is reported as a diagnostic only.
BLOCKING_RULES = frozenset(
    {
        "courtyard_overlap",
        "outline_violation",
        "keepout_violation",
        "opening_violation",
    }
)

#: KiCad's default ``min_copper_edge_clearance`` in mm.
DEFAULT_EDGE_CLEARANCE_MM = 0.5


@dataclass(frozen=True)
class Violation:
    """One structured legality finding.

    ``value`` is the measured quantity, ``limit`` the configured maximum and
    ``location`` the board point (mm) the finding refers to.  ``extra`` is
    merged into :meth:`to_dict` for rule-specific details.
    """

    reference: str
    rule: str
    value: float
    limit: float
    location: dict[str, float]
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return the reporting form: five stable keys plus ``extra``."""
        payload: dict[str, Any] = {
            "reference": self.reference,
            "rule": self.rule,
            "value": round(float(self.value), 6),
            "limit": round(float(self.limit), 6),
            "location": {key: round(float(value), 6) for key, value in self.location.items()},
        }
        payload.update(self.extra)
        return payload


class KeepoutRule(NamedTuple):
    """A keepout obstacle plus its ``(footprints ...)`` permission flag."""

    obstacle: world_model.Obstacle
    footprints_allowed: bool


@dataclass(frozen=True)
class CourtyardBox:
    """Axis-aligned courtyard box in board coordinates (mm)."""

    min_x: float
    min_y: float
    max_x: float
    max_y: float


@dataclass(frozen=True)
class OutlineGeometry:
    """Board outline used by the legality rules.

    ``polygon`` is set only in ``true_outline`` mode; ``bbox`` is always the
    historical Edge.Cuts bounding box (with the footprint-union fallback).
    """

    mode: str
    bbox: dict[str, float]
    polygon: Polygon | None
    openings: tuple[Polygon, ...]


# ---------------------------------------------------------------------------
# Geometry extraction
# ---------------------------------------------------------------------------


def _face_openings(polygon: Polygon) -> tuple[Polygon, ...]:
    """Return the interior rings of *polygon* as opening polygons.

    Used by the panel branch so opening enforcement is confined to the same
    max-area face the containment check uses.  Same validity filter as
    :func:`kcaa.router.world_model._edge_cuts_openings`.
    """
    openings = (Polygon(ring) for ring in polygon.interiors)
    return tuple(p for p in openings if p.is_valid and not p.is_empty and p.area > 0)


def outline_geometry(data: list[Any]) -> OutlineGeometry:
    """Classify the board outline and return the geometry the rules use."""
    bbox = _get_board_bounds_or_fallback(data)
    polygon = world_model._board_outline(data)
    faces = world_model._edge_cuts_faces(data)
    if polygon is None:
        # Open or absent outline: keep the historical AABB behaviour.
        return OutlineGeometry(mode="bounding_box", bbox=bbox, polygon=None, openings=())

    shell = Polygon(polygon.exterior)
    if any(not shell.covers(face) for face in faces):
        # A face outside the largest face's shell means a panel with several
        # disjoint outlines, not one board.  Internal cutout loops are faces
        # fully covered by the shell and therefore do not trigger this.
        #
        # Confine containment to the router's usable outline: ``_board_outline``
        # returned the maximum-area face, and the router fences copper to that
        # same polygon.  A courtyard in the gap between panel faces is outside
        # it, so placement refuses exactly the positions the router refuses.
        # Openings are the selected face's interior rings, matching the face
        # the containment check uses.
        return OutlineGeometry(
            mode="true_outline",
            bbox=bbox,
            polygon=polygon,
            openings=_face_openings(polygon),
        )

    bbox_box = _shapely_box(bbox["min_x"], bbox["min_y"], bbox["max_x"], bbox["max_y"])
    if shell.symmetric_difference(bbox_box).area <= AREA_EPS_MM2:
        # Outer edge is the AABB: keep bounding_box mode and polygon=None so
        # the outer containment stays the historical AABB.  Internal cutouts
        # are still enforced as openings (issue #443).
        openings = tuple(world_model._edge_cuts_openings(data)) if polygon.interiors else ()
        return OutlineGeometry(mode="bounding_box", bbox=bbox, polygon=None, openings=openings)

    openings = tuple(world_model._edge_cuts_openings(data))
    return OutlineGeometry(
        mode="true_outline",
        bbox=bbox,
        polygon=polygon,
        openings=openings,
    )


def keepout_rules(data: list[Any]) -> tuple[KeepoutRule, ...]:
    """Return every keepout zone and whether it permits footprints.

    Uses the router's :func:`kcaa.router.world_model._keepout_obstacle` for
    the polygon/layer parsing, so placement and routing see the same
    keepouts.  A missing ``(footprints ...)`` flag is conservatively treated
    as ``not_allowed``.
    """
    rules: list[KeepoutRule] = []
    for node in data:
        if not (isinstance(node, list) and node and _sym(node[0]) == "zone"):
            continue
        obstacle = world_model._keepout_obstacle(node)
        if obstacle is None:
            continue
        keepout = world_model._get_sub(node, "keepout")
        flag = world_model._get_sub(keepout, "footprints") if keepout is not None else None
        allowed = bool(isinstance(flag, list) and len(flag) >= 2 and _sym(flag[1]) == "allowed")
        rules.append(KeepoutRule(obstacle=obstacle, footprints_allowed=allowed))
    return tuple(rules)


def courtyard_box_at(
    fp_node: list[Any],
    x: float,
    y: float,
    rotation: float,
) -> CourtyardBox | None:
    """Return the world-coordinate courtyard AABB of *fp_node* at ``(x, y)``."""
    bbox = get_fp_courtyard_bbox(fp_node, x, y, rotation)
    if bbox is None:
        return None
    return CourtyardBox(
        min_x=bbox["min_x"],
        min_y=bbox["min_y"],
        max_x=bbox["max_x"],
        max_y=bbox["max_y"],
    )


def courtyard_polygon(box: CourtyardBox) -> Polygon:
    """Return the box as a shapely polygon."""
    return _shapely_box(box.min_x, box.min_y, box.max_x, box.max_y)


def courtyard_overlap_area(a: CourtyardBox, b: CourtyardBox) -> float:
    """Overlap area of two boxes; touching edges yield ``0.0``.

    Uses the shared ``_bboxes_overlap`` predicate so the reported metric and
    the candidate scan agree on what "overlap" means (touching is legal).
    """
    box_a = {"min_x": a.min_x, "min_y": a.min_y, "max_x": a.max_x, "max_y": a.max_y}
    box_b = {"min_x": b.min_x, "min_y": b.min_y, "max_x": b.max_x, "max_y": b.max_y}
    if not _bboxes_overlap(box_a, box_b):
        return 0.0
    return courtyard_polygon(a).intersection(courtyard_polygon(b)).area


# ---------------------------------------------------------------------------
# Rule predicates shared by the legalizer and find_free_pcb_area
# ---------------------------------------------------------------------------


def _outline_shape(geometry: OutlineGeometry) -> Polygon:
    """Board boundary used by the outline rule.

    In ``true_outline`` mode this is the **exterior ring only**: internal
    cutouts are reported by ``opening_violation`` instead, so one physical
    intrusion is never counted as both an outline and an opening finding.
    """
    if geometry.polygon is not None:
        return Polygon(geometry.polygon.exterior)
    b = geometry.bbox
    return _shapely_box(b["min_x"], b["min_y"], b["max_x"], b["max_y"])


def keepout_matches_side(rule: KeepoutRule, side: str | None) -> bool:
    """True when a keepout applies to a footprint on *side*."""
    layers = rule.obstacle.layers
    if side == "F":
        return "F.Cu" in layers
    if side == "B":
        return "B.Cu" in layers
    # Unknown side conservatively matches both outer copper layers.
    return bool(layers & {"F.Cu", "B.Cu"})


def _matched_keepout_layer(rule: KeepoutRule, side: str | None) -> str:
    """Copper layer of *rule* that applies to a footprint on *side*.

    A single-layer zone yields its only layer (the historical output).  A
    multi-layer zone yields the outer layer matching the footprint side, or
    the first outer layer for an unknown side.
    """
    layers = rule.obstacle.layers
    if side == "F" and "F.Cu" in layers:
        return "F.Cu"
    if side == "B" and "B.Cu" in layers:
        return "B.Cu"
    outer = layers & {"F.Cu", "B.Cu"}
    if outer:
        return sorted(outer)[0]
    return sorted(layers)[0]


def outline_excess_area(box: CourtyardBox, geometry: OutlineGeometry) -> float:
    """Area of *box* outside the board outline."""
    return courtyard_polygon(box).difference(_outline_shape(geometry)).area


def keepout_intrusion_area(
    box: CourtyardBox,
    side: str | None,
    rules: tuple[KeepoutRule, ...],
) -> float:
    """Largest intrusion area of *box* into a blocking keepout on *side*."""
    polygon = courtyard_polygon(box)
    worst = 0.0
    for rule in rules:
        if rule.footprints_allowed or not keepout_matches_side(rule, side):
            continue
        worst = max(worst, polygon.intersection(rule.obstacle.shape).area)
    return worst


def opening_intrusion_area(box: CourtyardBox, geometry: OutlineGeometry) -> float:
    """Largest intrusion area of *box* into an internal Edge.Cuts opening."""
    if not geometry.openings:
        return 0.0
    polygon = courtyard_polygon(box)
    return max(polygon.intersection(opening).area for opening in geometry.openings)


def placement_clear(
    box: CourtyardBox,
    side: str | None,
    geometry: OutlineGeometry,
    rules: tuple[KeepoutRule, ...],
) -> bool:
    """True when *box* is clear of every blocking geometry rule.

    Courtyard/courtyard overlap is not part of this predicate; the caller
    combines it with its own placed-footprint set.  ``bounding_box`` mode
    skips the outline check (the caller clamps to the same AABB by
    construction) but still enforces internal openings, so a rectangular
    board with a cutout rejects candidates inside it.  On a rectangular
    board with no cutouts and no keepouts this predicate is a no-op.
    """
    if geometry.mode == "true_outline":
        if outline_excess_area(box, geometry) > AREA_EPS_MM2:
            return False
    if opening_intrusion_area(box, geometry) > AREA_EPS_MM2:
        return False
    if keepout_intrusion_area(box, side, rules) > AREA_EPS_MM2:
        return False
    return True


# ---------------------------------------------------------------------------
# Structured measurement
# ---------------------------------------------------------------------------


def _region_point(region: Any) -> dict[str, float]:
    """Centroid of *region*, falling back to a representative point."""
    centroid = region.centroid
    if region.covers(centroid):
        return {"x": float(centroid.x), "y": float(centroid.y)}
    point = region.representative_point()
    return {"x": float(point.x), "y": float(point.y)}


def _box_corners(box: CourtyardBox) -> list[Point]:
    return [
        Point(box.min_x, box.min_y),
        Point(box.max_x, box.min_y),
        Point(box.max_x, box.max_y),
        Point(box.min_x, box.max_y),
    ]


def _pair_reference(a: str, b: str, movable: set[str]) -> tuple[str, str]:
    """Choose the reported reference and its ``other_reference`` partner."""
    a_movable = a in movable
    b_movable = b in movable
    if a_movable and not b_movable:
        return a, b
    if b_movable and not a_movable:
        return b, a
    if a <= b:
        return b, a
    return a, b


@dataclass(frozen=True)
class _Entry:
    reference: str
    box: CourtyardBox
    side: str | None
    pad_count: int


def _footprint_entries(
    data: list[Any],
    positions: dict[str, tuple[float, float]],
    sides: dict[str, str | None],
    rotations: Mapping[str, float] | None = None,
) -> list[_Entry]:
    entries: list[_Entry] = []
    for node in data:
        if not (isinstance(node, list) and node and _sym(node[0]) == "footprint"):
            continue
        reference = get_fp_property(node, "Reference") or ""
        x, y, rotation = get_fp_at(node)
        if reference in positions:
            x, y = positions[reference]
        if rotations is not None and reference in rotations:
            rotation = rotations[reference]
        box = courtyard_box_at(node, x, y, rotation)
        if box is None:
            continue
        pad_count = sum(
            1 for sub in node if isinstance(sub, list) and len(sub) >= 4 and _sym(sub[0]) == "pad"
        )
        entries.append(
            _Entry(
                reference=reference,
                box=box,
                side=sides.get(reference),
                pad_count=pad_count,
            )
        )
    return entries


def measure_violations(
    data: list[Any],
    positions: dict[str, tuple[float, float]],
    *,
    edge_clearance_mm: float,
    movable: Collection[str] = (),
    rotations: Mapping[str, float] | None = None,
) -> list[Violation]:
    """Measure every legality rule and return structured violations.

    Args:
        data: Parsed PCB S-expression tree.
        positions: Reference -> ``(x, y)`` anchor overrides.  References not
            present keep their current board position.
        edge_clearance_mm: Board-edge clearance limit in mm.  Used by the
            diagnostic ``edge_clearance`` rule only.
        movable: References the caller may move.  Used to pick the reported
            reference of a courtyard-overlap pair (the movable side is
            reported).  When neither or both are movable, the later reference
            in sort order is reported.
        rotations: Optional reference -> rotation override in degrees.  A
            reference absent from the mapping (or a ``None`` mapping) uses the
            footprint's current board rotation.
    """
    geometry = outline_geometry(data)
    rules = keepout_rules(data)
    sides = _get_footprint_sides(data)
    entries = _footprint_entries(data, positions, sides, rotations)
    movable_set = set(movable)
    outline_shape = _outline_shape(geometry)
    outline_exterior = outline_shape.exterior
    violations: list[Violation] = []

    # 1. Same-side courtyard overlap.
    for index, first in enumerate(entries):
        for second in entries[index + 1 :]:
            if not _sides_can_collide(first.side, second.side):
                continue
            if (
                first.box.max_x <= second.box.min_x
                or second.box.max_x <= first.box.min_x
                or first.box.max_y <= second.box.min_y
                or second.box.max_y <= first.box.min_y
            ):
                continue
            intersection = courtyard_polygon(first.box).intersection(courtyard_polygon(second.box))
            if intersection.area <= AREA_EPS_MM2:
                continue
            reference, other = _pair_reference(first.reference, second.reference, movable_set)
            violations.append(
                Violation(
                    reference=reference,
                    rule="courtyard_overlap",
                    value=float(intersection.area),
                    limit=0.0,
                    location=_region_point(intersection),
                    extra={"other_reference": other},
                )
            )

    for entry in entries:
        box = entry.box
        polygon = courtyard_polygon(box)

        # 2. Outside the board outline.
        excess = polygon.difference(outline_shape)
        if excess.area > AREA_EPS_MM2:
            max_distance = max(outline_shape.distance(corner) for corner in _box_corners(box))
            violations.append(
                Violation(
                    reference=entry.reference,
                    rule="outline_violation",
                    value=float(excess.area),
                    limit=0.0,
                    location=_region_point(excess),
                    extra={"max_distance_mm": float(max_distance)},
                )
            )

        # 3. Keepout intrusion (blocking keepouts on the matching side).
        for rule in rules:
            if rule.footprints_allowed or not keepout_matches_side(rule, entry.side):
                continue
            intersection = polygon.intersection(rule.obstacle.shape)
            if intersection.area <= AREA_EPS_MM2:
                continue
            violations.append(
                Violation(
                    reference=entry.reference,
                    rule="keepout_violation",
                    value=float(intersection.area),
                    limit=0.0,
                    location=_region_point(intersection),
                    extra={"keepout_layer": _matched_keepout_layer(rule, entry.side)},
                )
            )

        # 4. Internal opening intrusion (true-outline and rectangular modes).
        for opening in geometry.openings:
            intersection = polygon.intersection(opening)
            if intersection.area <= AREA_EPS_MM2:
                continue
            violations.append(
                Violation(
                    reference=entry.reference,
                    rule="opening_violation",
                    value=float(intersection.area),
                    limit=0.0,
                    location=_region_point(intersection),
                )
            )

        # 5. Tier-1 anchor edge clearance (diagnostic only).
        if _classify_footprint(entry.reference, entry.pad_count) != 1:
            continue
        if geometry.mode == "true_outline":
            clearance = polygon.exterior.distance(outline_exterior)
        else:
            b = geometry.bbox
            clearance = min(
                box.min_x - b["min_x"],
                box.min_y - b["min_y"],
                b["max_x"] - box.max_x,
                b["max_y"] - box.max_y,
            )
        if clearance >= edge_clearance_mm - 1e-9:
            continue
        near_box, near_outline = nearest_points(polygon.exterior, outline_exterior)
        violations.append(
            Violation(
                reference=entry.reference,
                rule="edge_clearance",
                value=float(clearance),
                limit=float(edge_clearance_mm),
                location={"x": float(near_outline.x), "y": float(near_outline.y)},
                extra={"classification": "tier1_anchor"},
            )
        )

    return violations


def hard_gate(
    violations: Collection[Violation],
    movable_refs: Collection[str],
) -> list[Violation]:
    """Filter *violations* down to the blocking findings for movable refs."""
    movable = set(movable_refs)
    return [
        violation
        for violation in violations
        if violation.rule in BLOCKING_RULES and violation.reference in movable
    ]


def legality_payload(
    violations: Collection[Violation],
    *,
    gate_passed: bool,
    edge_clearance_mm: float,
    outline_mode: str,
) -> dict[str, Any]:
    """Build the public legality payload shared by score and the placement job.

    ``gate_passed`` is supplied by each caller: ``score_placement`` uses "no
    blocking finding for any reference", while the job uses "no blocking
    finding for a movable reference".  The other four fields are identical.
    """
    return {
        "gate_passed": bool(gate_passed),
        "violations": [violation.to_dict() for violation in violations],
        "violation_count": len(violations),
        "edge_clearance_mm": edge_clearance_mm,
        "outline_mode": outline_mode,
    }


# ---------------------------------------------------------------------------
# Threshold resolution
# ---------------------------------------------------------------------------


def resolve_edge_clearance_mm(
    pcb_path: str | None,
    override: float | None,
) -> float:
    """Return the edge-clearance limit to use for one tool call.

    An explicit *override* must be a finite, non-negative real number and is
    validated here (``bool`` is rejected even though it is an ``int``).
    Without an override the board's project design rules are consulted
    (the user-facing ``copper_edge_clearance`` key, sourced from KiCad's
    ``min_copper_edge_clearance``); the value defaults to
    :data:`DEFAULT_EDGE_CLEARANCE_MM` when no project or no value is
    available.
    """
    if override is not None:
        if isinstance(override, bool) or not isinstance(override, int | float):
            raise ValueError(
                f"edge_clearance_mm must be a non-negative finite number, got {override!r}"
            )
        value = float(override)
        if not math.isfinite(value) or value < 0.0:
            raise ValueError(
                f"edge_clearance_mm must be a non-negative finite number, got {override!r}"
            )
        return value

    if pcb_path is not None:
        try:
            result = get_effective_design_rules_from_file(pcb_path)
        except Exception:  # noqa: BLE001 - a broken project must not block placement
            result = {"success": False}
        if result.get("success"):
            rules = result.get("design_rules") or {}
            # ``get_effective_design_rules_from_file`` exposes the user-facing
            # name (``copper_edge_clearance``); accept the raw KiCad key too
            # for callers that build the mapping themselves.
            raw = rules.get("copper_edge_clearance")
            if raw is None:
                raw = rules.get("min_copper_edge_clearance")
            if (
                isinstance(raw, int | float)
                and not isinstance(raw, bool)
                and math.isfinite(float(raw))
                and float(raw) >= 0.0
            ):
                return float(raw)
    return DEFAULT_EDGE_CLEARANCE_MM
