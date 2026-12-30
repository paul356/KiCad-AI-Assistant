"""
Copper length measurement over **written board geometry**.

Nothing here looks at a search grid or at
:attr:`kcaa.router.grid_a_star.AStarResult.path_length_mm`; the measured
length is what the ``.kicad_pcb`` file actually contains — track segments,
track arcs and through-vias — plus, with ``pad_to_pad=True``, the
minimum copper tree that joins the net's pads.

Geometry semantics
------------------

* **Segments** contribute their Euclidean length.
* **Arcs** contribute ``r * dtheta`` (the arc, never its chord).  Centre,
  radius and sweep are reconstructed from KiCad's 3-point arc form with
  :class:`kcaa.router.pns.direction45.ArcSeg`, the same helper the world
  model uses.
* **Vias** contribute one board thickness each — a through-via traverses
  the whole board.  The thickness comes from the board's ``(stackup ...)``
  when the file declares one, else from ``(general (thickness ...))``,
  else from :data:`DEFAULT_BOARD_THICKNESS_MM`; the chosen source is
  reported in ``thickness_source``.
* **Pads** are copper: a track endpoint inside a same-net pad's copper
  attaches to that pad's centre at zero additional length, and a plated
  pad joins the layers it declares.  That is what makes ``pad_to_pad=True``
  measure pad-centre to pad-centre along the copper.

Electrical length
-----------------

``delay_ps = 3.3356 * length_mm * sqrt(eps_r_eff)`` (3.3356 ps/mm is the
vacuum propagation constant).  ``eps_r_eff`` is read per copper layer from
the stackup's dielectric ``epsilon_r`` when present (a copper layer uses
the dielectric below it, or the one above when it is the bottom copper
layer), else :data:`DEFAULT_EPS_R`.  A via barrel uses the mean dielectric
``epsilon_r``.

This is a transmission-line approximation, not a field solver: closed-form
impedance (Z0/Zdiff) lives in :mod:`kcaa.router.impedance`; eye diagrams,
insertion loss and field solving are out of scope.

Zones and pours
---------------

A ``zone`` whose ``filled_polygon`` children carry real vertices is copper
for **connectivity**: every copper point a fill covers on that fill's own
``layer`` (track endpoints, pad centres, via sites) is one electrical
island, so pads joined only by a ground or power plane measure as routed.
A pour contributes **no length** — there is no tracked path through it, and
a straight-line distance across a plane is not a copper length.  A net whose
pads are joined only through pours is therefore ``unrouted: False`` with
``unconnected_pads: []``, ``length_mm: None`` and
``length_unavailable_reason: "pour_only_connection"``.

Only real fill geometry counts.  A zone that declares ``(fill yes)`` but has
no ``filled_polygon`` vertices (an unfilled zone) contributes nothing, and a
``(keepout ...)`` zone is not copper.  Each ``filled_polygon`` is attached on
its own ``layer``, which differs from the zone's ``layer`` for a multi-layer
zone, and every ``filled_polygon`` child is used.  Attachment is
boundary-inclusive — copper touching copper is connected.  A track attaches
when one of its endpoints lies on or inside the fill; a pad attaches when the
fill overlaps the pad's real copper outline, so a pad whose centre lies
outside the fill is still connected when its copper reaches in.  A fill that
is not a valid simple ring is repaired (``make_valid``) before any predicate
runs, because an invalid ring reports false negatives.

The pad outline is the pad's real shape: ``rect`` exactly, ``trapezoid``
from the declared size with its corners moved by half ``rect_delta``,
``circle`` as its radius, ``oval`` as a capsule, ``roundrect`` with the
corner radius ``roundrect_rratio * min(width, height)`` (0.25 when the token
is absent, as KiCad loads it), and a chamfered pad's corners cut
``chamfer_ratio * min(width, height)`` mm along each edge.  Arcs are sampled
with inscribed chords, so the polygon never claims copper the pad does not
have.

Limitations
-----------

Connectivity is computed from written track segments, arcs, vias, pad copper
and filled zone polygons.  A track that crosses a pour without an endpoint
inside it is not attached; thermal spokes are not modelled, and a fill's own
thickness and clearance are not measured.  Zone fills are only read: this
module never writes or regenerates them.

A ``custom`` pad contributes its anchor shape (``circle`` or ``rect``) only,
sized exactly as KiCad sizes it (a circle anchor's diameter is ``size.x``);
stroked ``primitives`` are not modelled, so a pour that touches only a
primitive is not seen — an under-connection, never an invented one.  Any pad
shape this module does not model falls back to its rotated bounding
rectangle; no such shape appears in the fixture set.  A pad *centre* inside
another pad's copper (``Pad.contains``) is still decided on that bounding
rectangle: that path attaches written track endpoints, not pours.

Routing state
-------------

A net whose pads are not all in one copper island is ``unrouted: True``
with ``length_mm: None`` — never a short number that looks routed.
``unrouted_reason`` distinguishes ``"no_copper"`` (no track/via at all)
from ``"incomplete_connection"`` (copper exists but does not join every
pad) and ``"no_pads"``.  The raw written copper length is still reported
as ``copper_length_mm``.

``length_mm`` is ``None`` in exactly two states: the net is ``unrouted``, or
it is routed but its pads are joined only through a pour
(``length_unavailable_reason: "pour_only_connection"``).  A net with a
written track path between its pads measures exactly what it measures
without pours: pours extend connectivity, they never enter the measured
tree.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import heapq
import math
from typing import Any

from shapely import make_valid as _shapely_make_valid
from shapely import prepare as _shapely_prepare
from shapely.geometry import GeometryCollection as _ShapelyGeometryCollection
from shapely.geometry import MultiPolygon as _ShapelyMultiPolygon
from shapely.geometry import Point as _ShapelyPoint
from shapely.geometry import Polygon as _ShapelyPolygon

from kcaa.router.pns.direction45 import ArcSeg
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import sym_str as _sym

__all__ = [
    "DEFAULT_BOARD_THICKNESS_MM",
    "DEFAULT_EPS_R",
    "PS_PER_MM",
    "StackupLayer",
    "arc_length_mm",
    "board_nets",
    "measure_board",
    "measure_net",
    "measure_nets",
    "net_polylines",
    "net_segments",
    "pad_to_pad_segments",
    "pads_connected",
    "parse_stackup",
    "points_connected",
    "pour_connected_pads",
    "read_stackup",
]

#: Propagation constant of light in vacuum, in ps/mm (1/c).
PS_PER_MM = 3.3356

#: FR-4 default relative permittivity when the stackup declares none.
DEFAULT_EPS_R = 4.5

#: Board thickness when neither a stackup nor ``(general (thickness))``
#: declares one.
DEFAULT_BOARD_THICKNESS_MM = 1.6


class MeasurementError(ValueError):
    """The measurement model reached an impossible state."""


# Two copper points closer than this are the same electrical node.  KiCad
# writes four decimals, so this is far below any real feature and far above
# float round-off.
_COINCIDENT_MM = 1e-3


# ---------------------------------------------------------------------------
# Stackup
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StackupLayer:
    """One ``(layer ...)`` record of the board's ``(stackup ...)`` block.

    ``kind`` is ``"copper"`` for copper, else the record's raw ``type``
    (``"core"``, ``"prepreg"``, ``"Top Solder Mask", ...) or
    ``"dielectric"`` when the record declares no type.  ``thickness_mm`` and
    ``epsilon_r`` are ``None`` when the record does not declare them.
    """

    name: str
    kind: str
    thickness_mm: float | None
    epsilon_r: float | None


@dataclass(frozen=True)
class Stackup:
    """Board thickness and per-copper-layer dielectric constant."""

    thickness_mm: float
    thickness_source: str  # "stackup" | "general" | "default"
    layer_eps_r: dict[str, float]
    eps_source: str  # "stackup" | "default"
    via_eps_r: float
    layers: tuple[StackupLayer, ...] = ()

    def eps_for(self, layer: str) -> float:
        return self.layer_eps_r.get(layer, DEFAULT_EPS_R)

    def eps_source_for(self, layer: str) -> str:
        return "stackup" if layer in self.layer_eps_r else "default"


def _dvalue(value: float) -> float:
    """Round a reported measurement so JSON output is stable."""
    return round(value, 6)


def _find_top(data: list[Any], tag: str) -> list[Any] | None:
    """Return the first top-level list whose head is *tag*."""
    for item in data:
        if isinstance(item, list) and item and _sym(item[0]) == tag:
            return item
    return None


def _find_sub(node: list[Any], tag: str) -> list[Any] | None:
    """Return the first direct child list of *node* whose head is *tag*."""
    for item in node:
        if isinstance(item, list) and len(item) >= 2 and _sym(item[0]) == tag:
            return item
    return None


def _float_at(node: list[Any], index: int) -> float | None:
    try:
        return float(node[index])
    except (IndexError, TypeError, ValueError):
        return None


def _copper_layers(data: list[Any]) -> list[str]:
    """Return the board's copper layer names in stack order (front to back)."""
    layers_node = _find_top(data, "layers")
    if layers_node is None:
        return []
    out: list[str] = []
    for entry in layers_node[1:]:
        if not (isinstance(entry, list) and len(entry) >= 2):
            continue
        name = _sym(entry[1])
        if name.endswith(".Cu") and not name.startswith("*"):
            out.append(name)
    return out


def _parse_stackup(data: list[Any]) -> Stackup:
    """Read thickness and per-layer ``epsilon_r`` from the board file."""
    eps_by_layer: dict[str, float] = {}
    stackup_thickness = 0.0
    eps_values: list[float] = []
    records: list[StackupLayer] = []

    setup = _find_top(data, "setup")
    stack = _find_sub(setup, "stackup") if setup is not None else None

    if stack is not None:
        entries: list[tuple[str, bool, bool, float | None, float | None, str]] = []
        for child in stack[1:]:
            if not (isinstance(child, list) and len(child) >= 2):
                continue
            if _sym(child[0]) != "layer":
                continue
            name = _sym(child[1])
            layer_type = ""
            thickness: float | None = None
            epsilon: float | None = None
            for sub in child[2:]:
                if not (isinstance(sub, list) and len(sub) >= 2):
                    continue
                key = _sym(sub[0])
                if key == "type":
                    layer_type = _sym(sub[1])
                elif key == "thickness":
                    thickness = _float_at(sub, 1)
                elif key == "epsilon_r":
                    epsilon = _float_at(sub, 1)
            is_copper = layer_type == "copper" or name.endswith(".Cu")
            is_dielectric = layer_type in ("core", "prepreg") or name.startswith("dielectric")
            if is_dielectric and epsilon is not None:
                eps_values.append(epsilon)
            if thickness is not None and (is_copper or is_dielectric):
                stackup_thickness += thickness
            kind = "copper" if is_copper else (layer_type or "dielectric")
            entries.append((name, is_copper, is_dielectric, epsilon, thickness, kind))
            records.append(StackupLayer(name, kind, thickness, epsilon))

        dielectric = [
            (i, eps)
            for i, (_, _, is_dielectric, eps, _, _) in enumerate(entries)
            if is_dielectric and eps is not None
        ]
        # A copper layer is referenced to the dielectric below it (the next
        # one in stack order); the bottom copper layer has none below, so it
        # falls back to the dielectric above it.
        for i, (name, is_copper, _, _, _, _) in enumerate(entries):
            if not is_copper:
                continue
            below = next((eps for j, eps in dielectric if j > i), None)
            above = next((eps for j, eps in reversed(dielectric) if j < i), None)
            eps = below if below is not None else above
            if eps is not None:
                eps_by_layer[name] = eps

    if stackup_thickness > 0:
        thickness_mm = stackup_thickness
        thickness_source = "stackup"
    else:
        general = _find_top(data, "general")
        declared = _find_sub(general, "thickness") if general is not None else None
        declared_mm = _float_at(declared, 1) if declared is not None else None
        if declared_mm is not None and declared_mm > 0:
            thickness_mm = declared_mm
            thickness_source = "general"
        else:
            thickness_mm = DEFAULT_BOARD_THICKNESS_MM
            thickness_source = "default"

    via_eps = sum(eps_values) / len(eps_values) if eps_values else DEFAULT_EPS_R
    return Stackup(
        thickness_mm=thickness_mm,
        thickness_source=thickness_source,
        layer_eps_r=eps_by_layer,
        eps_source="stackup" if eps_by_layer else "default",
        via_eps_r=via_eps,
        layers=tuple(records),
    )


def parse_stackup(pcb_path: str, *, data: list[Any] | None = None) -> Stackup:
    """Return the stackup facts this module measures with, as a :class:`Stackup`.

    This is the same parser :func:`read_stackup` reports from — one
    implementation of the er/stackup rules, not a second one.  Callers that
    need typed per-layer er (the delay-aware tuner) take this; callers that
    need the JSON report shape take :func:`read_stackup`.

    Args:
        pcb_path: Absolute path to the ``.kicad_pcb`` file.
        data: Optional pre-parsed tree of *pcb_path*; when given the file is
            not read.
    """
    tree = data if data is not None else load_pcb(pcb_path)
    return _parse_stackup(tree)


def read_stackup(pcb_path: str, *, data: list[Any] | None = None) -> dict[str, Any]:
    """Return the stackup facts this module measures with.

    Args:
        pcb_path: Absolute path to the ``.kicad_pcb`` file.
        data: Optional pre-parsed tree of *pcb_path*.

    Returns:
        ``{"thickness_mm", "thickness_source", "layer_eps_r",
        "layer_eps_source", "eps_source", "via_eps_r", "default_eps_r",
        "layers"}``.  ``layers`` is the ordered ``(layer ...)`` record list
        (empty when the board declares no stackup).
    """
    tree = data if data is not None else load_pcb(pcb_path)
    stackup = parse_stackup(pcb_path, data=tree)
    copper_layers = _copper_layers(tree)
    return {
        "thickness_mm": _dvalue(stackup.thickness_mm),
        "thickness_source": stackup.thickness_source,
        "layer_eps_r": {layer: stackup.eps_for(layer) for layer in copper_layers},
        "layer_eps_source": {layer: stackup.eps_source_for(layer) for layer in copper_layers},
        "eps_source": stackup.eps_source,
        "via_eps_r": _dvalue(stackup.via_eps_r),
        "default_eps_r": DEFAULT_EPS_R,
        "layers": [
            {
                "name": record.name,
                "kind": record.kind,
                "thickness_mm": None
                if record.thickness_mm is None
                else _dvalue(record.thickness_mm),
                "epsilon_r": record.epsilon_r,
            }
            for record in stackup.layers
        ],
    }


# ---------------------------------------------------------------------------
# Parsed copper and pads
# ---------------------------------------------------------------------------


def _net_name(node: list[Any]) -> str | None:
    """Return a node's net name.

    KiCad 10 writes ``(net "NAME")``; the KiCad <=9 dialect may write
    ``(net <id> "NAME")``.  An id-only reference carries no name and is
    skipped — the same contract as ``kcaa.router.world_model._get_net``.
    """
    sub = _find_sub(node, "net")
    if sub is None or len(sub) < 2:
        return None
    if len(sub) >= 3 and isinstance(sub[2], str):
        return _sym(sub[2])
    if isinstance(sub[1], str):
        return _sym(sub[1])
    return None


def _zone_net(node: list[Any]) -> str | None:
    """Return the net a ``zone`` record pours, or ``None`` for no net.

    A zone writes either the name-only ``(net "GND")`` form or the numbered
    ``(net 2) (net_name "GND")`` form; both must resolve to the name the rest
    of this module keys nets by.  ``(net 0)`` with no ``net_name`` is board
    copper that belongs to no net and is skipped.
    """
    name = _net_name(node)
    if name:
        return name
    sub = _find_sub(node, "net_name")
    if sub is not None and len(sub) >= 2 and isinstance(sub[1], str):
        return _sym(sub[1]) or None
    return None


def _node_xy(node: list[Any], tag: str) -> tuple[float, float] | None:
    sub = _find_sub(node, tag)
    if sub is None:
        return None
    x, y = _float_at(sub, 1), _float_at(sub, 2)
    if x is None or y is None:
        return None
    return x, y


def _node_width(node: list[Any]) -> float:
    sub = _find_sub(node, "width")
    if sub is None:
        return 0.0
    value = _float_at(sub, 1)
    return value if value is not None and value > 0 else 0.0


def _layer_of(node: list[Any]) -> str | None:
    sub = _find_sub(node, "layer")
    if sub is None or len(sub) < 2:
        return None
    return _sym(sub[1])


@dataclass(frozen=True)
class CopperSegment:
    start: tuple[float, float]
    end: tuple[float, float]
    layer: str
    net: str
    length_mm: float
    width: float = 0.0
    # Set when this record is a sub-run of another straight segment: the
    # tuner replaces ``source`` (the file record) but places its meander
    # window on this sub-run only.
    source: CopperSegment | None = None


@dataclass(frozen=True)
class CopperArc:
    start: tuple[float, float]
    mid: tuple[float, float]
    end: tuple[float, float]
    layer: str
    net: str
    length_mm: float
    center: tuple[float, float] | None = None
    radius: float = 0.0
    sweep_rad: float = 0.0
    width: float = 0.0


@dataclass(frozen=True)
class CopperVia:
    x: float
    y: float
    net: str
    layers: tuple[str, ...]
    diameter: float = 0.0


@dataclass(frozen=True)
class CopperPour:
    """One ``filled_polygon``: zone copper for connectivity, never length."""

    layer: str
    points: tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class Pad:
    """A copper pad on one net, in world coordinates."""

    ref: str
    number: str
    x: float
    y: float
    layers: frozenset[str]
    width: float
    height: float
    rotation: float
    shape: str
    #: ``(roundrect_rratio ...)``: corner radius as a fraction of the pad's
    #: smaller dimension, so ``r = rratio * min(width, height)``.  KiCad 10
    #: loads an absent token as 0.25 for a ``roundrect`` pad, so the parser
    #: applies that default; an explicitly written ``0`` stays ``0``.
    roundrect_rratio: float = 0.0
    #: ``(rect_delta dx dy)``: trapezoid corner skew in mm.  Each corner moves
    #: by half the delta, so the left edge spans ``height + dx`` and the top
    #: edge spans ``width - dy``.
    rect_delta: tuple[float, float] = (0.0, 0.0)
    #: ``(options (anchor circle|rect))`` of a custom pad; unused otherwise.
    #: A circle anchor's diameter is the pad's ``width`` (``size.x``).
    anchor: str = ""
    #: ``(chamfer_ratio ...)``: corner cut as a fraction of the pad's smaller
    #: dimension, so a chamfered corner is cut ``ratio * min(width, height)``
    #: mm along each edge.  ``0.0`` means no corner is cut.
    chamfer_ratio: float = 0.0
    #: ``(chamfer top_left ...)``: which corners carry that straight cut.
    chamfer_corners: frozenset[str] = frozenset()

    def contains(self, px: float, py: float) -> bool:
        """True when *(px, py)* lies inside this pad's copper footprint.

        The pad's own ``at`` rotation is an absolute board-space angle
        (KiCad 10), rotated back into the pad frame here.  A circular pad
        is tested against its radius; every other shape is tested against
        its bounding rectangle — a deliberate approximation for attaching a
        track endpoint to a pad.  :func:`_pad_copper` builds the real
        outline for pour attachment and is what decides connectivity.
        """
        dx, dy = _rotate(px - self.x, py - self.y, -self.rotation)
        if self.shape == "circle":
            radius = self.width / 2.0
            return dx * dx + dy * dy <= radius * radius + 1e-9
        return abs(dx) <= self.width / 2.0 + 1e-9 and abs(dy) <= self.height / 2.0 + 1e-9


# A quarter circle of a rounded pad is cut into this many chords.  Chords lie
# inside a convex arc, so the polygon never claims more copper than the pad.
_PAD_ARC_SEGMENTS = 8


def _pad_local_outline(pad: Pad) -> list[tuple[float, float]] | None:
    """The pad's copper outline in its own frame (centred on the pad origin).

    Exact for ``rect`` and ``trapezoid``; ``roundrect`` and ``oval`` are
    built from arc chords, which lie inside the true copper.  ``custom``
    pads contribute their anchor shape only (see the module limitations).
    """
    width, height = pad.width, pad.height
    if width <= 0 or height <= 0:
        return None
    half_w, half_h = width / 2.0, height / 2.0
    smaller = min(width, height)
    if pad.chamfer_corners:
        # KiCad upgrades any pad that carries (chamfer <corners>) to a
        # chamfered rectangle and drops its declared shape's geometry:
        # rect_delta, the oval capsule, the circle radius and a custom pad's
        # anchor are all ignored (measured against pcbnew 10.0.6).  A selected
        # corner is cut, never rounded, so a zero ratio leaves it sharp.
        radius = max(0.0, min(pad.roundrect_rratio * smaller, smaller / 2.0))
        return _roundrect_outline(
            half_w, half_h, radius, pad.chamfer_ratio * smaller, pad.chamfer_corners
        )
    shape = pad.shape
    if shape == "custom":
        shape = pad.anchor if pad.anchor in ("circle", "rect") else "rect"
        if shape == "circle":
            # KiCad's custom circle anchor is sized by size.x, not by the
            # smaller dimension (measured against pcbnew 10.0.6).
            return _circle_outline(width / 2.0)
    if shape == "trapezoid":
        dx, dy = pad.rect_delta
        return [
            (-half_w + dy / 2.0, -half_h - dx / 2.0),
            (half_w - dy / 2.0, -half_h + dx / 2.0),
            (half_w + dy / 2.0, half_h - dx / 2.0),
            (-half_w - dy / 2.0, half_h + dx / 2.0),
        ]
    if shape in ("roundrect", "chamfered_rect"):
        radius = max(0.0, min(pad.roundrect_rratio * smaller, smaller / 2.0))
        if radius <= 0:
            return [(-half_w, -half_h), (half_w, -half_h), (half_w, half_h), (-half_w, half_h)]
        return _roundrect_outline(half_w, half_h, radius)
    if shape == "oval":
        return _oval_outline(half_w, half_h)
    return [(-half_w, -half_h), (half_w, -half_h), (half_w, half_h), (-half_w, half_h)]


def _arc_points(
    cx: float,
    cy: float,
    radius: float,
    start_deg: float,
    end_deg: float,
    segments: int,
) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for step in range(segments + 1):
        angle = math.radians(start_deg + (end_deg - start_deg) * step / segments)
        points.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
    return points


def _roundrect_outline(
    half_w: float,
    half_h: float,
    radius: float,
    chamfer: float = 0.0,
    chamfered: frozenset[str] = frozenset(),
) -> list[tuple[float, float]]:
    """A rounded rectangle, with the named corners cut straight instead.

    KiCad writes a chamfered pad as ``roundrect`` plus ``(chamfer_ratio …)``
    and ``(chamfer <corners>)``; a cut corner keeps the two points where the
    cut meets the edges, ``chamfer`` mm from the corner along each edge
    (measured against pcbnew 10.0.6).
    """
    inner_x, inner_y = half_w - radius, half_h - radius
    points: list[tuple[float, float]] = []
    for sign_x, sign_y, cx, cy, start, end, vertical_first, name in (
        (-1.0, -1.0, -inner_x, -inner_y, 180.0, 270.0, True, "top_left"),
        (1.0, -1.0, inner_x, -inner_y, 270.0, 360.0, False, "top_right"),
        (1.0, 1.0, inner_x, inner_y, 0.0, 90.0, True, "bottom_right"),
        (-1.0, 1.0, -inner_x, inner_y, 90.0, 180.0, False, "bottom_left"),
    ):
        if name in chamfered:
            if chamfer <= 0:
                points.append((sign_x * half_w, sign_y * half_h))
                continue
            on_vertical = (sign_x * half_w, sign_y * (half_h - chamfer))
            on_horizontal = (sign_x * (half_w - chamfer), sign_y * half_h)
            points.extend(
                (on_vertical, on_horizontal) if vertical_first else (on_horizontal, on_vertical)
            )
        elif radius <= 0:
            points.append((sign_x * half_w, sign_y * half_h))
        else:
            points.extend(_arc_points(cx, cy, radius, start, end, _PAD_ARC_SEGMENTS))
    return points


def _circle_outline(radius: float) -> list[tuple[float, float]]:
    return _arc_points(0.0, 0.0, radius, 0.0, 360.0, 4 * _PAD_ARC_SEGMENTS)[:-1]


def _oval_outline(half_w: float, half_h: float) -> list[tuple[float, float]]:
    if abs(half_w - half_h) < 1e-12:
        return _circle_outline(half_w)
    if half_w > half_h:  # capsule along X
        inner, radius = half_w - half_h, half_h
        points = _arc_points(inner, 0.0, radius, -90.0, 90.0, _PAD_ARC_SEGMENTS)
        points.extend(_arc_points(-inner, 0.0, radius, 90.0, 270.0, _PAD_ARC_SEGMENTS))
        return points
    inner, radius = half_h - half_w, half_w
    points = _arc_points(0.0, inner, radius, 0.0, 180.0, _PAD_ARC_SEGMENTS)
    points.extend(_arc_points(0.0, -inner, radius, 180.0, 360.0, _PAD_ARC_SEGMENTS))
    return points


def _pad_copper(pad: Pad) -> Any:
    """The pad's copper footprint as a shapely polygon, or ``None``.

    The outline is the pad's real shape (see :func:`_pad_local_outline`),
    rotated by the pad's ``at`` angle and moved to its board position.  A
    polygon that misses the real copper would cut a genuine pour
    connection; one that overshoots it would invent one, so rounded shapes
    use inscribed arc chords and an unmodelled shape falls back to its
    bounding rectangle (documented in the module limitations).
    """
    if pad.width <= 0 or pad.height <= 0:
        return None
    if pad.shape == "circle" and not pad.chamfer_corners:
        return _ShapelyPoint(pad.x, pad.y).buffer(pad.width / 2.0, quad_segs=16)
    outline = _pad_local_outline(pad)
    if outline is None:
        return None
    points: list[tuple[float, float]] = []
    for dx, dy in outline:
        rx, ry = _rotate(dx, dy, pad.rotation)
        points.append((pad.x + rx, pad.y + ry))
    return _ShapelyPolygon(points)


def _rotate(x: float, y: float, deg: float) -> tuple[float, float]:
    """Rotate (x, y) by ``deg`` (CCW-positive on screen, KiCad convention).

    Same convention as :func:`kcaa.router.world_model._rotate_ccw_on_screen`
    and :func:`kcaa.router.router._rotate`.
    """
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    return c * x + s * y, -s * x + c * y


def _footprint_ref(fp: list[Any]) -> str:
    for sub in fp:
        if (
            isinstance(sub, list)
            and len(sub) >= 3
            and _sym(sub[0]) == "property"
            and _sym(sub[1]) == "Reference"
        ):
            return _sym(sub[2])
    return ""


def _footprint_at(fp: list[Any]) -> tuple[float, float, float]:
    sub = _find_sub(fp, "at")
    if sub is None:
        return 0.0, 0.0, 0.0
    return (
        _float_at(sub, 1) or 0.0,
        _float_at(sub, 2) or 0.0,
        _float_at(sub, 3) or 0.0,
    )


def _pad_copper_layers(pad: list[Any], copper_layers: list[str]) -> frozenset[str]:
    sub = _find_sub(pad, "layers")
    if sub is None:
        return frozenset()
    names = {_sym(v) for v in sub[1:]}
    if "*.Cu" in names:
        return frozenset(copper_layers) or frozenset({"F.Cu", "B.Cu"})
    return frozenset(name for name in names if name.endswith(".Cu"))


def arc_length_mm(
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
) -> float:
    """Exact arc length ``r * |dtheta|`` for KiCad's 3-point arc form.

    The chord is returned only for a degenerate arc (collinear or
    zero-radius points), which has no curvature to measure.
    """
    chord = math.hypot(end[0] - start[0], end[1] - start[1])
    try:
        arc = ArcSeg(start=start, mid=mid, end=end, radius=0.0)
        centre = arc.center()
    except ValueError:
        return chord
    radius = math.hypot(start[0] - centre[0], start[1] - centre[1])
    if radius <= 1e-9:
        return chord
    return abs(ArcSeg(start=start, mid=mid, end=end, radius=radius).total_sweep() * radius)


def _arc_geometry(node: list[Any]) -> tuple[float, float] | None:
    """Return (radius, sweep) for a 3-point board arc.

    ``None`` for a degenerate (collinear or zero-radius) arc; its length is
    then the straight endpoint distance, which is what a zero-radius arc
    physically is.
    """
    start = _node_xy(node, "start")
    mid = _node_xy(node, "mid")
    end = _node_xy(node, "end")
    if start is None or mid is None or end is None:
        return None
    try:
        arc = ArcSeg(start=start, mid=mid, end=end, radius=0.0)
        center = arc.center()
    except ValueError:
        return None
    radius = math.hypot(start[0] - center[0], start[1] - center[1])
    if radius <= 1e-9:
        return None
    return radius, arc.total_sweep()


@dataclass
class _Geometry:
    stackup: Stackup
    copper_layers: list[str]
    segments: dict[str, list[CopperSegment]] = field(default_factory=dict)
    arcs: dict[str, list[CopperArc]] = field(default_factory=dict)
    vias: dict[str, list[CopperVia]] = field(default_factory=dict)
    pads: dict[str, list[Pad]] = field(default_factory=dict)
    pours: dict[str, list[CopperPour]] = field(default_factory=dict)

    def nets(self) -> list[str]:
        names = set(self.segments) | set(self.arcs) | set(self.vias) | set(self.pads)
        return sorted(names)


def _parse_pads(data: list[Any], copper_layers: list[str]) -> dict[str, list[Pad]]:
    out: dict[str, list[Pad]] = {}
    for item in data:
        if not (isinstance(item, list) and item and _sym(item[0]) == "footprint"):
            continue
        ref = _footprint_ref(item)
        fp_x, fp_y, fp_rot = _footprint_at(item)
        for sub in item:
            if not (isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "pad"):
                continue
            if _sym(sub[2]) == "np_thru_hole":
                continue  # no copper ring
            net = _net_name(sub)
            if not net:
                continue
            layers = _pad_copper_layers(sub, copper_layers)
            if not layers:
                continue
            at = _find_sub(sub, "at")
            size = _find_sub(sub, "size")
            if at is None or size is None:
                continue
            lx, ly = _float_at(at, 1), _float_at(at, 2)
            pw, ph = _float_at(size, 1), _float_at(size, 2)
            if lx is None or ly is None or pw is None or ph is None:
                continue
            pad_rot = _float_at(at, 3) or 0.0
            ox, oy = _rotate(lx, ly, fp_rot)
            shape = _sym(sub[3]) if len(sub) > 3 else "rect"
            chamfer = _find_sub(sub, "chamfer")
            chamfer_corners = (
                frozenset(_sym(value) for value in chamfer[1:])
                if chamfer is not None and len(chamfer) >= 2
                else frozenset()
            )
            chamfer_ratio_node = _find_sub(sub, "chamfer_ratio")
            declared_chamfer_ratio = (
                _float_at(chamfer_ratio_node, 1) if chamfer_ratio_node is not None else None
            )
            # KiCad 10 cuts with ratio 0.2 when (chamfer ...) is present and
            # the ratio is not written; no selected corner means no cut.
            chamfer_ratio = (
                (0.2 if declared_chamfer_ratio is None else declared_chamfer_ratio)
                if chamfer_corners
                else 0.0
            )
            rratio = _find_sub(sub, "roundrect_rratio")
            declared_rratio = _float_at(rratio, 1) if rratio is not None else None
            # KiCad 10 loads an absent roundrect_rratio as 0.25 for a roundrect
            # pad *and* for any pad carrying chamfer tokens (it upgrades those
            # to a chamfered rectangle); an explicit 0 stays 0, which `or`
            # could not tell apart from absence.
            roundrect_rratio = (
                (0.25 if shape in ("roundrect", "chamfered_rect") or chamfer_corners else 0.0)
                if declared_rratio is None
                else declared_rratio
            )
            delta = _find_sub(sub, "rect_delta")
            options = _find_sub(sub, "options")
            anchor_node = _find_sub(options, "anchor") if options is not None else None
            out.setdefault(net, []).append(
                Pad(
                    ref=ref,
                    number=_sym(sub[1]),
                    x=fp_x + ox,
                    y=fp_y + oy,
                    layers=layers,
                    width=pw,
                    height=ph,
                    rotation=pad_rot,
                    shape=shape,
                    roundrect_rratio=roundrect_rratio,
                    rect_delta=(
                        (_float_at(delta, 1) or 0.0, _float_at(delta, 2) or 0.0)
                        if delta is not None
                        else (0.0, 0.0)
                    ),
                    anchor=_sym(anchor_node[1])
                    if anchor_node is not None and len(anchor_node) >= 2
                    else "",
                    chamfer_ratio=chamfer_ratio,
                    chamfer_corners=chamfer_corners,
                )
            )
    return out


def _parse_pours(data: list[Any]) -> dict[str, list[CopperPour]]:
    """Parse every filled zone polygon, keyed by net.

    Only real fill geometry is copper: a ``zone`` contributes through its
    ``filled_polygon`` children, each on that child's own ``layer`` (a
    multi-layer zone writes one fill per copper layer).  A zone that declares
    ``(fill yes)`` but carries no fill vertices — an outline that was never
    filled — contributes nothing, and a ``(keepout ...)`` zone is not copper
    at all.
    """
    out: dict[str, list[CopperPour]] = {}
    for item in data:
        if not (isinstance(item, list) and item and _sym(item[0]) == "zone"):
            continue
        if _find_sub(item, "keepout") is not None:
            continue
        net = _zone_net(item)
        if not net:
            continue
        zone_layer = _layer_of(item)
        for child in item:
            if not (isinstance(child, list) and child and _sym(child[0]) == "filled_polygon"):
                continue
            layer = _layer_of(child) or zone_layer
            if layer is None:
                continue
            pts = _find_sub(child, "pts")
            if pts is None:
                continue
            points: list[tuple[float, float]] = []
            for entry in pts[1:]:
                if not (isinstance(entry, list) and len(entry) >= 3 and _sym(entry[0]) == "xy"):
                    continue
                x, y = _float_at(entry, 1), _float_at(entry, 2)
                if x is None or y is None:
                    continue
                points.append((x, y))
            if len(points) < 3:
                continue  # no polygon, no copper
            out.setdefault(net, []).append(CopperPour(layer=layer, points=tuple(points)))
    return out


def _pour_polygon(pour: CopperPour) -> Any:
    """The fill as a prepared, valid polygonal geometry, or ``None``.

    An invalid ring is repaired rather than trusted: predicates on an
    invalid polygon report false negatives (a double-wound square excludes
    the point it encloses), and a fill is real copper either way.
    ``make_valid`` may return a ``MultiPolygon`` or a collection whose
    linear parts are not copper, so only the polygonal parts are kept.
    """
    try:
        shape = _ShapelyPolygon(pour.points)
    except (TypeError, ValueError):  # degenerate vertex list
        return None
    if shape.is_empty:
        return None
    if not shape.is_valid:
        shape = _polygonal(_shapely_make_valid(shape))
        if shape is None:
            return None
    _shapely_prepare(shape)
    return shape


def _polygonal(shape: Any) -> Any:
    """The polygonal part of a shapely geometry, or ``None``."""
    if shape.is_empty:
        return None
    if isinstance(shape, _ShapelyPolygon):
        return shape
    if isinstance(shape, _ShapelyMultiPolygon):
        return shape
    if isinstance(shape, _ShapelyGeometryCollection):
        parts: list[Any] = []
        for part in shape.geoms:
            polygonal = _polygonal(part)
            if polygonal is None:
                continue
            if isinstance(polygonal, _ShapelyMultiPolygon):
                parts.extend(polygonal.geoms)
            else:
                parts.append(polygonal)
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else _ShapelyMultiPolygon(parts)
    return None  # points and lines carry no copper area


def _pour_shapes(pours: list[CopperPour]) -> list[tuple[str, Any]]:
    """``(layer, prepared fill)`` for every fill that has usable geometry."""
    shapes: list[tuple[str, Any]] = []
    for pour in pours:
        shape = _pour_polygon(pour)
        if shape is not None:
            shapes.append((pour.layer, shape))
    return shapes


def _pour_attaches_pad(shape: Any, layer: str, pad: Pad, copper: Any = None) -> bool:
    """True when the fill's copper overlaps *pad*'s copper on *layer*."""
    if layer not in pad.layers:
        return False
    min_x, min_y, max_x, max_y = shape.bounds
    if copper is None:
        copper = _pad_copper(pad)
    if copper is None:
        return False
    # Reject on the real copper's bounds, not on the pad's size: a trapezoid's
    # ``rect_delta`` can push copper outside the size box.
    pad_min_x, pad_min_y, pad_max_x, pad_max_y = copper.bounds
    if pad_max_x < min_x or pad_min_x > max_x or pad_max_y < min_y or pad_min_y > max_y:
        return False
    return shape.intersects(copper)


def pour_connected_pads(pcb_path: str, *, data: list[Any] | None = None) -> dict[str, list[Pad]]:
    """Pads joined to a same-net filled zone, keyed by net name.

    This is the pour rule :func:`measure_net` applies, exposed so a caller
    (``get_ratsnest``) does not need a second zone parser: a fill covers
    points on its own layer (boundary included) and attaches every pad whose
    copper it overlaps.
    """
    geom = _build_geometry(pcb_path, data)
    out: dict[str, list[Pad]] = {}
    for net, pours in geom.pours.items():
        shapes = _pour_shapes(pours)
        if not shapes:
            continue
        for pad in geom.pads.get(net, ()):
            copper = _pad_copper(pad)
            if copper is None:
                continue
            if any(_pour_attaches_pad(shape, layer, pad, copper) for layer, shape in shapes):
                out.setdefault(net, []).append(pad)
    return out


def _build_geometry(pcb_path: str, data: list[Any] | None) -> _Geometry:
    tree = data if data is not None else load_pcb(pcb_path)
    copper_layers = _copper_layers(tree)
    geom = _Geometry(
        stackup=_parse_stackup(tree),
        copper_layers=copper_layers,
        pads=_parse_pads(tree, copper_layers),
        pours=_parse_pours(tree),
    )
    for item in tree:
        if not (isinstance(item, list) and item):
            continue
        tag = _sym(item[0])
        net = _net_name(item)
        if not net:
            continue
        if tag == "segment":
            start = _node_xy(item, "start")
            end = _node_xy(item, "end")
            layer = _layer_of(item)
            if start is None or end is None or layer is None:
                continue
            geom.segments.setdefault(net, []).append(
                CopperSegment(
                    start=start,
                    end=end,
                    layer=layer,
                    net=net,
                    length_mm=math.hypot(end[0] - start[0], end[1] - start[1]),
                    width=_node_width(item),
                )
            )
        elif tag == "arc":
            start = _node_xy(item, "start")
            end = _node_xy(item, "end")
            layer = _layer_of(item)
            if start is None or end is None or layer is None:
                continue
            parsed = _arc_geometry(item)
            mid = _node_xy(item, "mid") or start
            length = arc_length_mm(start, mid, end)
            if parsed is not None:
                radius, sweep = parsed
                center = ArcSeg(start=start, mid=mid, end=end, radius=radius).center()
            else:
                center = None
                radius = 0.0
                sweep = 0.0
            geom.arcs.setdefault(net, []).append(
                CopperArc(
                    start=start,
                    mid=mid,
                    end=end,
                    layer=layer,
                    net=net,
                    length_mm=length,
                    center=center,
                    radius=radius,
                    sweep_rad=sweep,
                    width=_node_width(item),
                )
            )
        elif tag == "via":
            at = _find_sub(item, "at")
            x = _float_at(at, 1) if at is not None else None
            y = _float_at(at, 2) if at is not None else None
            if x is None or y is None:
                continue
            layers_node = _find_sub(item, "layers")
            layers = tuple(_sym(v) for v in layers_node[1:]) if layers_node is not None else ()
            size_node = _find_sub(item, "size")
            diameter = _float_at(size_node, 1) if size_node is not None else None
            geom.vias.setdefault(net, []).append(
                CopperVia(
                    x=x,
                    y=y,
                    net=net,
                    layers=layers,
                    diameter=diameter if diameter is not None and diameter > 0 else 0.0,
                )
            )
    return geom


# ---------------------------------------------------------------------------
# Connectivity graph
# ---------------------------------------------------------------------------


class _PointIndex:
    """Spatial hash merging copper points closer than ``_COINCIDENT_MM``."""

    def __init__(self) -> None:
        self.points: list[tuple[float, float]] = []
        self._cells: dict[tuple[int, int], list[int]] = {}

    def _cell(self, x: float, y: float) -> tuple[int, int]:
        return (math.floor(x / _COINCIDENT_MM), math.floor(y / _COINCIDENT_MM))

    def add(self, x: float, y: float) -> int:
        cx, cy = self._cell(x, y)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx in self._cells.get((cx + dx, cy + dy), ()):
                    px, py = self.points[idx]
                    if math.hypot(px - x, py - y) <= _COINCIDENT_MM:
                        return idx
        idx = len(self.points)
        self.points.append((x, y))
        self._cells.setdefault((cx, cy), []).append(idx)
        return idx

    def find(self, x: float, y: float) -> int | None:
        """Return the coincident point index without creating one."""
        cx, cy = self._cell(x, y)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx in self._cells.get((cx + dx, cy + dy), ()):
                    px, py = self.points[idx]
                    if math.hypot(px - x, py - y) <= _COINCIDENT_MM:
                        return idx
        return None


class _DisjointSet:
    def __init__(self) -> None:
        self._parent: list[int] = []

    def add(self) -> int:
        self._parent.append(len(self._parent))
        return len(self._parent) - 1

    def find(self, node: int) -> int:
        parent = self._parent
        root = node
        while parent[root] != root:
            root = parent[root]
        while parent[node] != root:
            parent[node], node = root, parent[node]
        return root

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[rb] = ra


@dataclass(frozen=True)
class _Edge:
    length_mm: float
    layer: str | None  # None for via barrels and pad connectors
    kind: str  # "segment" | "arc" | "via" | "pad"
    source: CopperSegment | None = None
    # For straight records split at touch points: this edge's true start/end
    # along the source record (the on-tree piece the tuner may use).
    piece: tuple[tuple[float, float], tuple[float, float]] | None = None


# Coarse grid (mm) for "which copper points lie inside this pad" queries.
_QUERY_GRID_MM = 1.0


class _NetGraph:
    """Copper graph of one net, with pads as zero-cost terminals."""

    def __init__(self, stackup: Stackup, copper_layers: list[str]) -> None:
        self.stackup = stackup
        self.copper_layers = copper_layers
        self._index = _PointIndex()
        self._node_of: dict[tuple[str, int], int] = {}
        self._grid: dict[tuple[str, int, int], list[tuple[float, float, int]]] = {}
        self.adj: list[list[tuple[int, int]]] = []  # (neighbour, edge id)
        self.edges: list[_Edge] = []
        self.dsu = _DisjointSet()
        # Node groups a filled zone covers.  Pours are connectivity only:
        # they never become graph edges, so no measured path runs through one.
        self.pour_groups: list[list[int]] = []
        self.pads: list[tuple[Pad, list[int]]] = []
        self.track_by_layer: dict[str, float] = {}
        self.arc_by_layer: dict[str, float] = {}
        self.via_length_mm = 0.0
        self.via_count = 0
        self.vias_assumed_through = False
        self.copper_items = 0

    def node(self, layer: str, x: float, y: float) -> int:
        point = self._index.add(x, y)
        key = (layer, point)
        node = self._node_of.get(key)
        if node is None:
            node = len(self.adj)
            self._node_of[key] = node
            self.adj.append([])
            self.dsu.add()
            px, py = self._index.points[point]
            cell = (
                layer,
                math.floor(px / _QUERY_GRID_MM),
                math.floor(py / _QUERY_GRID_MM),
            )
            self._grid.setdefault(cell, []).append((px, py, node))
        return node

    def _nodes_inside(self, pad: Pad, layer: str) -> list[int]:
        """Nodes on *layer* whose copper point lies inside *pad*."""
        reach = math.hypot(pad.width, pad.height) / 2.0
        found: list[int] = []
        for cx in range(
            math.floor((pad.x - reach) / _QUERY_GRID_MM),
            math.floor((pad.x + reach) / _QUERY_GRID_MM) + 1,
        ):
            for cy in range(
                math.floor((pad.y - reach) / _QUERY_GRID_MM),
                math.floor((pad.y + reach) / _QUERY_GRID_MM) + 1,
            ):
                for px, py, node in self._grid.get((layer, cx, cy), ()):
                    if pad.contains(px, py):
                        found.append(node)
        return found

    def connect(
        self,
        a: int,
        b: int,
        length_mm: float,
        layer: str | None,
        kind: str,
        source: CopperSegment | None = None,
        piece: tuple[tuple[float, float], tuple[float, float]] | None = None,
    ) -> None:
        edge_id = len(self.edges)
        self.edges.append(
            _Edge(
                length_mm=length_mm,
                layer=layer,
                kind=kind,
                source=source,
                piece=piece,
            )
        )
        self.adj[a].append((b, edge_id))
        self.adj[b].append((a, edge_id))
        self.dsu.union(a, b)

    def add_copper(
        self,
        segments: list[CopperSegment],
        arcs: list[CopperArc],
        vias: list[CopperVia],
        thickness_mm: float,
        pads: list[Pad] | None = None,
    ) -> None:
        # Touch points per layer: every record endpoint, via site and pad
        # centre.  A record whose *interior* contains one of them is split
        # there, so a track ending on another track's body (a T-junction) is
        # one copper island — KiCad connects copper that touches, and the
        # graph must not call such a net unrouted.
        touch: dict[str, list[tuple[tuple[float, float], float]]] = {}

        def add_touch(layer: str, point: tuple[float, float], half_width: float = 0.0) -> None:
            touch.setdefault(layer, []).append(((float(point[0]), float(point[1])), half_width))

        for seg in segments:
            half = seg.width / 2.0 if seg.width > 0 else 0.0
            add_touch(seg.layer, seg.start, half)
            add_touch(seg.layer, seg.end, half)
        for arc in arcs:
            half = arc.width / 2.0 if arc.width > 0 else 0.0
            add_touch(arc.layer, arc.start, half)
            add_touch(arc.layer, arc.end, half)
        for via in vias:
            for layer in via.layers:
                add_touch(layer, (via.x, via.y))
        for pad in pads or []:
            for layer in pad.layers:
                add_touch(layer, (pad.x, pad.y))

        for seg in segments:
            self.copper_items += 1
            self.track_by_layer[seg.layer] = self.track_by_layer.get(seg.layer, 0.0) + seg.length_mm
            self._split_linear(
                seg.start,
                seg.end,
                seg.length_mm,
                seg.layer,
                touch.get(seg.layer, ()),
                "segment",
                source=seg,
            )
        for arc in arcs:
            self.copper_items += 1
            self.arc_by_layer[arc.layer] = self.arc_by_layer.get(arc.layer, 0.0) + arc.length_mm
            self._split_arc(arc, touch.get(arc.layer, ()))
        for via in vias:
            self.copper_items += 1
            self.via_count += 1
            self.via_length_mm += thickness_mm
            self._add_via(via, thickness_mm)

    def _split_linear(
        self,
        start: tuple[float, float],
        end: tuple[float, float],
        length_mm: float,
        layer: str,
        points: Any,
        kind: str,
        source: CopperSegment | None = None,
    ) -> None:
        """Add a straight edge, split at every touch point on its interior."""
        a = self.node(layer, *start)
        b = self.node(layer, *end)
        if a == b or length_mm <= 0:
            return
        ux, uy = _unit(start, end)
        splits: list[tuple[float, tuple[float, float]]] = []
        for point, other_half in points:
            dx, dy = point[0] - start[0], point[1] - start[1]
            along = dx * ux + dy * uy
            perpendicular = abs(dx * uy - dy * ux)
            # Touch when the branch endpoint lies inside this record's copper
            # (the two half-widths), not only exactly on its centreline.
            this_half = (source.width / 2.0) if source is not None and source.width > 0 else 0.0
            if (
                perpendicular <= this_half + other_half + 1e-9
                and _COINCIDENT_MM < along < length_mm - _COINCIDENT_MM
            ):
                splits.append((along, point))
        splits.sort(key=lambda item: item[0])
        previous = a
        previous_s = 0.0
        previous_point = start
        for along, point in splits:
            if along - previous_s <= _COINCIDENT_MM:
                continue
            node = self.node(layer, *point)
            if node != previous:
                self.connect(
                    previous,
                    node,
                    along - previous_s,
                    layer,
                    kind,
                    source=source,
                    # The piece is where the tuner may place copper: it must
                    # lie on the SOURCE record's centreline, not on a
                    # width-touching record's line.
                    piece=(
                        previous_point,
                        (start[0] + ux * along, start[1] + uy * along),
                    ),
                )
            previous, previous_s = node, along
            previous_point = (start[0] + ux * along, start[1] + uy * along)
        if length_mm - previous_s > _COINCIDENT_MM and previous != b:
            self.connect(
                previous,
                b,
                length_mm - previous_s,
                layer,
                kind,
                source=source,
                piece=(previous_point, end),
            )

    def _split_arc(self, arc: CopperArc, points: Any) -> None:
        """Add an arc edge, split at every touch point on its interior."""
        centre = arc.center
        if centre is None or arc.radius <= 0 or arc.sweep_rad == 0:
            # Degenerate 3-point arc: the copper is the chord.
            self._split_linear(arc.start, arc.end, arc.length_mm, arc.layer, points, "arc")
            return
        a = self.node(arc.layer, *arc.start)
        b = self.node(arc.layer, *arc.end)
        if a == b:
            return
        cx, cy = centre
        radius = arc.radius
        sweep = arc.sweep_rad
        a0 = math.atan2(arc.start[1] - cy, arc.start[0] - cx)
        tolerance = _COINCIDENT_MM / radius
        splits: list[tuple[float, tuple[float, float]]] = []
        for point, other_half in points:
            distance = math.hypot(point[0] - cx, point[1] - cy)
            radial_tolerance = arc.width / 2.0 + other_half + 1e-9
            if abs(distance - radius) > max(radial_tolerance, _COINCIDENT_MM):
                continue
            angle = math.atan2(point[1] - cy, point[0] - cx)
            delta = (angle - a0) % (2.0 * math.pi)
            if sweep < 0:
                delta = (2.0 * math.pi - delta) % (2.0 * math.pi)
            if tolerance < delta < abs(sweep) - tolerance:
                splits.append((delta, point))
        splits.sort(key=lambda item: item[0])
        previous = a
        previous_d = 0.0
        for delta, point in splits:
            if delta - previous_d <= tolerance:
                continue
            node = self.node(arc.layer, *point)
            if node != previous:
                self.connect(previous, node, (delta - previous_d) * radius, arc.layer, "arc")
            previous, previous_d = node, delta
        if abs(sweep) - previous_d > tolerance and previous != b:
            self.connect(previous, b, (abs(sweep) - previous_d) * radius, arc.layer, "arc")

    def _add_via(self, via: CopperVia, thickness_mm: float) -> None:
        via_layers = [layer for layer in via.layers if layer in self.copper_layers]
        if len(via_layers) >= 2 and self.copper_layers:
            lo = self.copper_layers.index(via_layers[0])
            hi = self.copper_layers.index(via_layers[-1])
            span = self.copper_layers[min(lo, hi) : max(lo, hi) + 1]
        else:
            span = via_layers
        if not span:
            return
        # Every via is counted as one full board thickness.  When its
        # declared span is narrower than the copper stack (blind/buried),
        # the depth is an assumption: flag it in the result.
        if self.copper_layers and set(span) != set(self.copper_layers):
            self.vias_assumed_through = True
        # A through-via's barrel totals one board thickness; the span's
        # layer nodes are chained so an inner-layer track at the via site is
        # electrically joined too.
        nodes = [self.node(layer, via.x, via.y) for layer in span]
        for i in range(1, len(nodes)):
            self.connect(
                nodes[i - 1],
                nodes[i],
                thickness_mm if i == 1 else 0.0,
                None,
                "via",
            )

    def add_pads(self, pads: list[Pad]) -> None:
        for pad in pads:
            if not pad.layers:
                continue
            layers = sorted(pad.layers)
            nodes = [self.node(layer, pad.x, pad.y) for layer in layers]
            for node in nodes[1:]:
                # A plated pad joins its layers like a via barrel, at zero
                # length (the pad itself is the copper).
                self.connect(nodes[0], node, 0.0, None, "pad")
            for layer, node in zip(layers, nodes):
                for other in self._nodes_inside(pad, layer):
                    if other != node:
                        self.connect(node, other, 0.0, None, "pad")
            self.pads.append((pad, nodes))

    def add_pours(self, pours: list[CopperPour]) -> None:
        """Record which copper each filled zone covers.

        A fill joins every copper point it covers on its own layer, and every
        pad whose copper it overlaps.  The pad rule is overlap, not centre
        containment: a pad's centre can lie outside the fill while its copper
        still touches it.  :func:`_pour_attaches_pad` is the one predicate
        both this graph and :func:`pour_connected_pads` use.

        Nothing here becomes a graph edge, so the measured copper tree and
        every length stay track-based.
        """
        if not pours:
            return
        fills: list[tuple[str, list[int], Any]] = []
        for layer, shape in _pour_shapes(pours):
            fills.append((layer, self._nodes_covered(layer, shape), shape))

        for pad, pad_nodes in self.pads:
            if not pad_nodes:
                continue
            copper = None
            for layer, nodes, shape in fills:
                if copper is None:
                    copper = _pad_copper(pad)
                if _pour_attaches_pad(shape, layer, pad, copper):
                    nodes.append(pad_nodes[0])

        for _, nodes, _ in fills:
            if len(nodes) > 1:
                self.pour_groups.append(nodes)

    def _nodes_covered(self, layer: str, shape: Any) -> list[int]:
        """Node ids on *layer* that the fill covers, boundary included.

        The copper-point grid (:attr:`_grid`, 1 mm cells, already used for
        pad queries) narrows the search to the fill's own cells, so a fill
        costs its area rather than a scan of every point on the layer.  The
        exact predicate still decides: copper touching copper is connected,
        so a point exactly on the fill's edge attaches.
        """
        min_x, min_y, max_x, max_y = shape.bounds
        nodes: list[int] = []
        for cx in range(math.floor(min_x / _QUERY_GRID_MM), math.floor(max_x / _QUERY_GRID_MM) + 1):
            for cy in range(
                math.floor(min_y / _QUERY_GRID_MM), math.floor(max_y / _QUERY_GRID_MM) + 1
            ):
                for px, py, node in self._grid.get((layer, cx, cy), ()):
                    if min_x <= px <= max_x and min_y <= py <= max_y:
                        if shape.covers(_ShapelyPoint(px, py)):
                            nodes.append(node)
        return nodes

    def connectivity(self) -> _DisjointSet:
        """Union-find over track copper *and* filled pours.

        ``self.dsu`` holds only written track/arc/via/pad joints; a pour
        bridges islands without contributing an edge, so the two are
        combined here rather than in the graph the length runs on.  With no
        pour on the net the track partition is already the answer.
        """
        if not self.pour_groups:
            return self.dsu
        dsu = _DisjointSet()
        for _ in self.adj:
            dsu.add()
        for node in range(len(self.adj)):
            dsu.union(node, self.dsu.find(node))
        for group in self.pour_groups:
            for other in group[1:]:
                dsu.union(group[0], other)
        return dsu

    def terminal_nodes(self) -> list[int]:
        return [nodes[0] for _, nodes in self.pads if nodes]

    def all_pads_connected(self) -> bool:
        """True when every pad is in one island of this graph.

        Pours join islands only when :meth:`add_pours` was given them.  The
        length-tree caller (:func:`pad_to_pad_segments`) never parses them,
        so there this is the written-track partition.
        """
        return _terminals_joined(self.terminal_nodes(), self.connectivity())

    def track_connected(self) -> bool:
        """True when written track copper alone joins every pad."""
        return _terminals_joined(self.terminal_nodes(), self.dsu)


def _terminals_joined(terminals: list[int], dsu: _DisjointSet) -> bool:
    roots = {dsu.find(node) for node in terminals}
    return len(roots) <= 1


def _unit(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = math.hypot(dx, dy)
    if n < 1e-12:
        return (1.0, 0.0)
    return (dx / n, dy / n)


def _dijkstra_to_tree(
    adj: list[list[tuple[int, int]]],
    edges: list[_Edge],
    tree: set[int],
    targets: set[int],
) -> tuple[int | None, dict[int, tuple[int, int]]]:
    """Nearest *target* from any node already in *tree*.

    Returns ``(target, parent)`` with ``parent[n] = (prev_node, edge_id)``.
    The search stops as soon as a target is settled; ``target`` is ``None``
    when no target is reachable.
    """
    dist: dict[int, float] = {}
    parent: dict[int, tuple[int, int]] = {}
    heap: list[tuple[float, int]] = []
    for node in tree:
        dist[node] = 0.0
        heap.append((0.0, node))
    heapq.heapify(heap)
    while heap:
        d, node = heapq.heappop(heap)
        if d > dist.get(node, math.inf):
            continue
        if node in targets:
            return node, parent
        for neighbour, edge_id in adj[node]:
            nd = d + edges[edge_id].length_mm
            if nd < dist.get(neighbour, math.inf):
                dist[neighbour] = nd
                parent[neighbour] = (node, edge_id)
                heapq.heappush(heap, (nd, neighbour))
    return None, parent


def _connect_terminals(
    adj: list[list[tuple[int, int]]],
    edges: list[_Edge],
    terminals: list[int],
) -> set[int] | None:
    """Edge ids of a minimum copper tree joining *terminals*.

    Shortest-path Steiner heuristic: grow the tree from the first terminal,
    each round attaching the nearest not-yet-connected terminal by its
    shortest path.  Every terminal lies in one copper island (the caller
    checks that first); ``None`` means a terminal was unreachable.
    """
    unique = list(dict.fromkeys(terminals))
    if len(unique) < 2:
        return set()
    tree = {unique[0]}
    tree_edges: set[int] = set()
    remaining = set(unique[1:])
    while remaining:
        target, parent = _dijkstra_to_tree(adj, edges, tree, remaining)
        if target is None:
            return None
        node = target
        while node not in tree:
            prev, edge_id = parent[node]
            tree_edges.add(edge_id)
            tree.add(node)
            node = prev
        remaining.discard(target)
    return tree_edges


def _edge_delay_ps(edge: _Edge, stackup: Stackup) -> float:
    eps = stackup.via_eps_r if edge.kind == "via" else stackup.eps_for(edge.layer or "")
    return PS_PER_MM * edge.length_mm * math.sqrt(eps)


# ---------------------------------------------------------------------------
# Net measurement
# ---------------------------------------------------------------------------


def _layer_order(graph: _NetGraph, copper_layers: list[str]) -> list[str]:
    present = set(graph.track_by_layer) | set(graph.arc_by_layer)
    ordered = [layer for layer in copper_layers if layer in present]
    ordered.extend(sorted(layer for layer in present if layer not in ordered))
    return ordered


def _measure(graph: _NetGraph, net: str, pad_to_pad: bool, per_layer: bool) -> dict[str, Any]:
    stackup = graph.stackup
    pads = [pad for pad, _ in graph.pads]
    terminals = graph.terminal_nodes()

    track_total = math.fsum(graph.track_by_layer.values())
    arc_total = math.fsum(graph.arc_by_layer.values())
    copper_total = track_total + arc_total + graph.via_length_mm

    pad_count = len(pads)
    combined = graph.connectivity()
    if pad_count == 0:
        unrouted, reason = True, "no_pads"
    elif pad_count == 1:
        unrouted, reason = False, None
    elif _terminals_joined(terminals, combined):
        unrouted, reason = False, None
    elif graph.copper_items == 0:
        unrouted, reason = True, "no_copper"
    else:
        unrouted, reason = True, "incomplete_connection"

    # A pour is connectivity, never length: when the written track copper
    # cannot join the pads on its own, the pour is the only bridge and no
    # measured path exists.  Never substitute a distance across the plane.
    length_unavailable_reason: str | None = None
    length_available = not unrouted
    if length_available and not graph.track_connected():
        length_available = False
        length_unavailable_reason = "pour_only_connection"

    tree_edges: set[int] | None = None
    if length_available and pad_to_pad:
        tree_edges = _connect_terminals(graph.adj, graph.edges, terminals)

    measured_mm: float | None
    delay_ps: float | None
    if not length_available:
        measured_mm = None
        delay_ps = None
    elif pad_to_pad:
        if tree_edges is None:
            raise MeasurementError("pad-to-pad tree missing for a net whose pads are connected")
        measured_mm = math.fsum(graph.edges[e].length_mm for e in tree_edges)
        delay_ps = math.fsum(_edge_delay_ps(graph.edges[e], stackup) for e in tree_edges)
    else:
        measured_mm = copper_total
        delay_ps = math.fsum(
            PS_PER_MM * length * math.sqrt(stackup.eps_for(layer))
            for layer, length in (
                *graph.track_by_layer.items(),
                *graph.arc_by_layer.items(),
            )
        ) + PS_PER_MM * graph.via_length_mm * math.sqrt(stackup.via_eps_r)

    unconnected: list[dict[str, Any]] = []
    if unrouted and pad_count > 1:
        main_root = combined.find(terminals[0]) if terminals else None
        for pad, nodes in graph.pads:
            if nodes and combined.find(nodes[0]) != main_root:
                unconnected.append(
                    {
                        "ref": pad.ref,
                        "pad": pad.number,
                        "x": _dvalue(pad.x),
                        "y": _dvalue(pad.y),
                    }
                )

    result: dict[str, Any] = {
        "name": net,
        "pad_count": pad_count,
        "unrouted": unrouted,
        "unrouted_reason": reason,
        "length_unavailable_reason": length_unavailable_reason,
        "length_mm": None if measured_mm is None else _dvalue(measured_mm),
        "copper_length_mm": _dvalue(copper_total),
        "track_length_mm": _dvalue(track_total),
        "arc_length_mm": _dvalue(arc_total),
        "via_length_mm": _dvalue(graph.via_length_mm),
        "via_count": graph.via_count,
        "vias_assumed_through": graph.vias_assumed_through,
        "copper_items": graph.copper_items,
        "delay_ps": None if delay_ps is None else _dvalue(delay_ps),
        "unconnected_pads": unconnected,
    }

    if per_layer:
        routed_by_layer: dict[str, float] = {}
        routed_via_mm = 0.0
        if tree_edges is not None:
            for edge_id in tree_edges:
                edge = graph.edges[edge_id]
                if edge.layer is not None:
                    routed_by_layer[edge.layer] = (
                        routed_by_layer.get(edge.layer, 0.0) + edge.length_mm
                    )
                elif edge.kind == "via":
                    routed_via_mm += edge.length_mm
        elif length_available:
            routed_by_layer = dict(graph.track_by_layer)
            for layer, length in graph.arc_by_layer.items():
                routed_by_layer[layer] = routed_by_layer.get(layer, 0.0) + length
            routed_via_mm = graph.via_length_mm
        layers: list[dict[str, Any]] = []
        for layer in _layer_order(graph, graph.copper_layers):
            track = graph.track_by_layer.get(layer, 0.0)
            arc = graph.arc_by_layer.get(layer, 0.0)
            eps = stackup.eps_for(layer)
            measured: float | None = (
                None if not length_available else routed_by_layer.get(layer, 0.0)
            )
            # The per-layer rows describe the *measured* length (so their
            # delays sum to the net's delay); track_mm/arc_mm and
            # copper_delay_ps describe all written copper on the layer.
            layers.append(
                {
                    "layer": layer,
                    "length_mm": None if measured is None else _dvalue(measured),
                    "track_mm": _dvalue(track),
                    "arc_mm": _dvalue(arc),
                    "measured_mm": None if measured is None else _dvalue(measured),
                    "delay_ps": (
                        None if measured is None else _dvalue(PS_PER_MM * measured * math.sqrt(eps))
                    ),
                    "copper_delay_ps": _dvalue(PS_PER_MM * (track + arc) * math.sqrt(eps)),
                    "eps_r": eps,
                    "eps_source": stackup.eps_source_for(layer),
                }
            )
        if routed_via_mm > 0 and length_available:
            layers.append(
                {
                    "layer": "vias",
                    "length_mm": _dvalue(routed_via_mm),
                    "track_mm": 0.0,
                    "arc_mm": 0.0,
                    "measured_mm": _dvalue(routed_via_mm),
                    "delay_ps": _dvalue(PS_PER_MM * routed_via_mm * math.sqrt(stackup.via_eps_r)),
                    "copper_delay_ps": _dvalue(
                        PS_PER_MM * graph.via_length_mm * math.sqrt(stackup.via_eps_r)
                    ),
                    "eps_r": stackup.via_eps_r,
                    "eps_source": ("stackup" if stackup.eps_source == "stackup" else "default"),
                }
            )
        result["per_layer"] = layers

    return result


def _measure_all(
    geom: _Geometry,
    nets: list[str],
    pad_to_pad: bool,
    per_layer: bool,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for net in nets:
        graph = _NetGraph(geom.stackup, geom.copper_layers)
        graph.add_copper(
            geom.segments.get(net, []),
            geom.arcs.get(net, []),
            geom.vias.get(net, []),
            geom.stackup.thickness_mm,
            pads=geom.pads.get(net, []),
        )
        graph.add_pads(geom.pads.get(net, []))
        graph.add_pours(geom.pours.get(net, []))
        out.append(_measure(graph, net, pad_to_pad, per_layer))
    return out


def _arc_sample(arc: CopperArc, arc_points: int) -> list[tuple[float, float]]:
    """Sample an arc's centreline, pinning the exact start/end points."""
    if arc.center is None or arc.radius <= 0 or arc.sweep_rad == 0:
        return [arc.start, arc.end]
    cx, cy = arc.center
    a0 = math.atan2(arc.start[1] - cy, arc.start[0] - cx)
    n = max(2, arc_points)
    pts = [
        (
            cx + arc.radius * math.cos(a0 + arc.sweep_rad * k / n),
            cy + arc.radius * math.sin(a0 + arc.sweep_rad * k / n),
        )
        for k in range(n + 1)
    ]
    pts[0] = arc.start
    pts[-1] = arc.end
    return pts


def net_polylines(
    pcb_path: str,
    net: str,
    *,
    data: list[Any] | None = None,
    arc_points: int = 16,
) -> list[list[tuple[float, float]]]:
    """Return a net's written centreline(s) as polylines.

    Segments contribute their two endpoints; arcs are sampled on their
    real circle (never the chord).  This is the same parsed geometry
    :func:`measure_net` measures, exposed so callers (pair coupling,
    rendering) do not need a second board parser.
    """
    geom = _build_geometry(pcb_path, data)
    out: list[list[tuple[float, float]]] = [
        [seg.start, seg.end] for seg in geom.segments.get(net, [])
    ]
    out.extend(_arc_sample(arc, arc_points) for arc in geom.arcs.get(net, []))
    return out


def net_segments(pcb_path: str, net: str, *, data: list[Any] | None = None) -> list[CopperSegment]:
    """Return a net's written straight segments (with width and layer).

    Uses the same parsed geometry :func:`measure_net` measures.  The
    meander tuner replaces one or more of these segments and needs their
    exact identity (endpoints, layer, width) to delete and re-emit them.
    """
    return list(_build_geometry(pcb_path, data).segments.get(net, []))


def copper_components(
    pcb_path: str, net: str, *, data: list[Any] | None = None
) -> list[frozenset[tuple[str, float, float]]]:
    """The net's copper islands, each as its node set ``(layer, x, y)``.

    Records and pads belong to one island when their copper touches — the
    same half-width rule :func:`measure_net` uses.  A tuner that replaces a
    record must not cut an island: a same-net branch that is not on the
    pad-to-pad tree can be cut without changing the measured length, and
    the length check alone would then report success over an island.

    Node coordinates are identical across two parses of unchanged copper,
    so a caller can compare the pre-write and post-write partitions and
    detect a split even when the number of islands is unchanged (a cut
    offset by a merge).  Pads are nodes at their centres.  Filled zones are
    connectivity for :func:`measure_net` but are not part of this partition
    of written copper: replacing a record must not cut the copper it writes.
    """
    geom = _build_geometry(pcb_path, data)
    graph = _NetGraph(geom.stackup, geom.copper_layers)
    pads = geom.pads.get(net, [])
    graph.add_copper(
        geom.segments.get(net, []),
        geom.arcs.get(net, []),
        geom.vias.get(net, []),
        geom.stackup.thickness_mm,
        pads=pads,
    )
    graph.add_pads(pads)
    node_point = {node: key[1] for key, node in graph._node_of.items()}
    node_layer = {node: key[0] for key, node in graph._node_of.items()}
    groups: dict[int, set[tuple[str, float, float]]] = {}
    for node in range(len(graph.adj)):
        x, y = graph._index.points[node_point[node]]
        groups.setdefault(graph.dsu.find(node), set()).add((node_layer[node], x, y))
    return [frozenset(nodes) for nodes in groups.values()]


def copper_component_count(pcb_path: str, net: str, *, data: list[Any] | None = None) -> int:
    """Number of disjoint copper islands of *net*."""
    return len(copper_components(pcb_path, net, data=data))


def _via_span_layers(declared: Sequence[str], copper_layers: Sequence[str]) -> frozenset[str]:
    """Copper layers a via barrel occupies on a board (through vs blind/buried).

    A through via declares the outer copper layers (``F.Cu``/``B.Cu``) and
    spans the whole copper stack; a blind/buried via keeps its explicit
    layer set.  Mirrors ``_NetGraph._add_via``.
    """
    declared_set = {layer for layer in declared if layer}
    stack = list(copper_layers)
    if not declared_set:
        return frozenset(stack)
    if {"F.Cu", "B.Cu"}.issubset(declared_set) or "*.Cu" in declared_set:
        return frozenset(stack) if stack else frozenset(declared_set)
    if not stack:
        return frozenset(declared_set)
    return frozenset(layer for layer in declared_set if layer in stack) or frozenset(declared_set)


def _point_segment_distance(
    x: float, y: float, start: tuple[float, float], end: tuple[float, float]
) -> float:
    dx, dy = end[0] - start[0], end[1] - start[1]
    denom = dx * dx + dy * dy
    if denom <= 1e-18:
        return math.hypot(x - start[0], y - start[1])
    t = ((x - start[0]) * dx + (y - start[1]) * dy) / denom
    tc = min(1.0, max(0.0, t))
    qx, qy = start[0] + tc * dx, start[1] + tc * dy
    return math.hypot(x - qx, y - qy)


def _point_arc_distance(arc: CopperArc, x: float, y: float) -> float:
    """Distance to a 3-point arc's true curve (never the chord)."""
    if arc.center is None or arc.radius <= 0 or abs(arc.sweep_rad) <= 1e-12:
        return _point_segment_distance(x, y, arc.start, arc.end)
    cx, cy = arc.center
    distance = math.hypot(x - cx, y - cy)
    start_angle = math.atan2(arc.start[1] - cy, arc.start[0] - cx)
    angle = math.atan2(y - cy, x - cx)
    tau = 2.0 * math.pi
    if arc.sweep_rad >= 0:
        delta = (angle - start_angle) % tau
    else:
        delta = (start_angle - angle) % tau
    if delta <= abs(arc.sweep_rad) + 1e-12:
        return abs(distance - arc.radius)
    return min(
        math.hypot(x - arc.start[0], y - arc.start[1]),
        math.hypot(x - arc.end[0], y - arc.end[1]),
    )


def points_connected(
    pcb_path: str,
    net: str,
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    start_layer: str,
    end_layer: str,
    data: list[Any] | None = None,
    tol: float = 0.01,
) -> bool:
    """True when two arbitrary copper points are electrically connected on *net*.

    Each point is attached to the graph nodes of ``net`` whose copper covers
    it on its declared layer: pads (``Pad.contains`` and a matching layer),
    segments and arcs (distance to the true copper curve <= width / 2 + *tol*),
    and vias (inside the copper disk on a layer the barrel spans).  Filled
    pours count: a point covered by a fill joins that fill's nodes, and two
    points covered by the same fill connect even when that fill has no graph
    node of its own.  A missing layer / off-copper point simply contributes
    no nodes (returns ``False`` unless the other point shares a fill).
    """
    geom = _build_geometry(pcb_path, data)
    graph = _NetGraph(geom.stackup, geom.copper_layers)
    pads = geom.pads.get(net, [])
    graph.add_copper(
        geom.segments.get(net, []),
        geom.arcs.get(net, []),
        geom.vias.get(net, []),
        geom.stackup.thickness_mm,
        pads=pads,
    )
    graph.add_pads(pads)
    pours = geom.pours.get(net, [])
    graph.add_pours(pours)
    dsu = graph.connectivity()

    fills = _pour_shapes(pours)
    fill_nodes: list[set[int]] = []
    for layer, shape in fills:
        covered = set(graph._nodes_covered(layer, shape))
        for pad, pad_nodes in graph.pads:
            if pad_nodes and _pour_attaches_pad(shape, layer, pad, _pad_copper(pad)):
                covered.add(pad_nodes[0])
        fill_nodes.append(covered)

    def _node_at(layer: str, x: float, y: float) -> int | None:
        point_index = graph._index.find(x, y)
        if point_index is None:
            return None
        return graph._node_of.get((layer, point_index))

    def _coverage(point: tuple[float, float], layer: str) -> tuple[set[int], set[int]]:
        px, py = float(point[0]), float(point[1])
        nodes: set[int] = set()
        covered_fills: set[int] = set()
        for pad, pad_nodes in graph.pads:
            if layer in pad.layers and pad.contains(px, py):
                nodes.update(pad_nodes)
        for seg in geom.segments.get(net, []):
            if seg.layer != layer:
                continue
            if _point_segment_distance(px, py, seg.start, seg.end) <= seg.width / 2.0 + tol:
                for endpoint in (seg.start, seg.end):
                    node = _node_at(layer, endpoint[0], endpoint[1])
                    if node is not None:
                        nodes.add(node)
        for arc in geom.arcs.get(net, []):
            if arc.layer != layer:
                continue
            if _point_arc_distance(arc, px, py) <= arc.width / 2.0 + tol:
                for endpoint in (arc.start, arc.end):
                    node = _node_at(layer, endpoint[0], endpoint[1])
                    if node is not None:
                        nodes.add(node)
        for via in geom.vias.get(net, []):
            if via.diameter <= 0:
                continue
            span = _via_span_layers(via.layers, geom.copper_layers)
            if layer not in span:
                continue
            if math.hypot(px - via.x, py - via.y) > via.diameter / 2.0 + tol:
                continue
            for via_layer in span:
                node = _node_at(via_layer, via.x, via.y)
                if node is not None:
                    nodes.add(node)
        point_shape = _ShapelyPoint(px, py)
        for index, ((layer_i, shape), covered_nodes) in enumerate(zip(fills, fill_nodes)):
            if layer_i != layer:
                continue
            if shape.distance(point_shape) <= tol:
                covered_fills.add(index)
                nodes.update(covered_nodes)
        return nodes, covered_fills

    start_nodes, start_fills = _coverage(start, start_layer)
    end_nodes, end_fills = _coverage(end, end_layer)
    if start_fills & end_fills:
        return True
    if not start_nodes or not end_nodes:
        return False
    start_roots = {dsu.find(node) for node in start_nodes}
    end_roots = {dsu.find(node) for node in end_nodes}
    return bool(start_roots & end_roots)


def pads_connected(
    pcb_path: str,
    net: str,
    pad_a: tuple[str, str],
    pad_b: tuple[str, str],
    *,
    data: list[Any] | None = None,
) -> bool:
    """True when two pads of *net* are electrically connected.

    ``pad_a``/``pad_b`` are ``(reference, pad_number)`` pairs.  Connectivity
    uses the same copper graph as :func:`measure_net` (track/arc/via/pad
    joins by half-width) plus the pour-bridging rule from :func:`measure_net`
    and :func:`pour_connected_pads`: a filled zone on the net joins every
    pad whose copper it overlaps and every copper point it covers.  A pad
    that is missing from *net* (or not present at all) is not connected.
    """
    geom = _build_geometry(pcb_path, data)
    graph = _NetGraph(geom.stackup, geom.copper_layers)
    pads = geom.pads.get(net, [])
    graph.add_copper(
        geom.segments.get(net, []),
        geom.arcs.get(net, []),
        geom.vias.get(net, []),
        geom.stackup.thickness_mm,
        pads=pads,
    )
    graph.add_pads(pads)
    graph.add_pours(geom.pours.get(net, []))

    def _node_of(pad_id: tuple[str, str]) -> int | None:
        for pad, nodes in graph.pads:
            if (pad.ref, pad.number) == pad_id and nodes:
                return nodes[0]
        return None

    node_a = _node_of(pad_a)
    node_b = _node_of(pad_b)
    if node_a is None or node_b is None:
        return False
    dsu = graph.connectivity()
    return dsu.find(node_a) == dsu.find(node_b)


def pad_to_pad_segments(
    pcb_path: str, net: str, *, data: list[Any] | None = None
) -> list[CopperSegment]:
    """Straight segments whose copper lies on the net's pad-to-pad tree.

    ``measure_net(pad_to_pad=True)`` builds a minimum copper tree joining
    the pad centres; adding copper on a segment outside that tree cannot
    change the measured length.  The length tuner uses this to stay on the
    path it is tuning.  Returns ``[]`` when the net is unrouted, has fewer
    than two pads, or is joined only through a pour — a pour carries no
    segment, so such a net has no measured tree to return.
    """
    geom = _build_geometry(pcb_path, data)
    graph = _NetGraph(geom.stackup, geom.copper_layers)
    graph.add_copper(
        geom.segments.get(net, []),
        geom.arcs.get(net, []),
        geom.vias.get(net, []),
        geom.stackup.thickness_mm,
        pads=geom.pads.get(net, []),
    )
    graph.add_pads(geom.pads.get(net, []))
    terminals = graph.terminal_nodes()
    if len(terminals) < 2 or not graph.all_pads_connected():
        return []
    tree = _connect_terminals(graph.adj, graph.edges, terminals)
    if tree is None:
        return []
    out: list[CopperSegment] = []
    seen: set[tuple] = set()
    for edge_id in tree:
        edge = graph.edges[edge_id]
        source = edge.source
        if source is None or edge.kind != "segment" or edge.piece is None:
            continue
        start, end = edge.piece
        key = (
            round(start[0], 6),
            round(start[1], 6),
            round(end[0], 6),
            round(end[1], 6),
            edge.layer,
            round(source.width, 6),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(
            CopperSegment(
                start=start,
                end=end,
                layer=source.layer,
                net=source.net,
                length_mm=edge.length_mm,
                width=source.width,
                source=source,
            )
        )
    return out


def board_nets(pcb_path: str, *, data: list[Any] | None = None) -> list[str]:
    """Return every net that owns pads or written copper on the board."""
    return _build_geometry(pcb_path, data).nets()


def measure_nets(
    pcb_path: str,
    nets: list[str],
    *,
    pad_to_pad: bool = True,
    per_layer: bool = False,
    data: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Measure each net in *nets*; see :func:`measure_net`."""
    return _measure_all(_build_geometry(pcb_path, data), nets, pad_to_pad, per_layer)


def measure_net(
    pcb_path: str,
    net: str,
    *,
    pad_to_pad: bool = True,
    per_layer: bool = False,
    data: list[Any] | None = None,
) -> dict[str, Any]:
    """Measure one net's written copper.

    Args:
        pcb_path: Absolute path to the ``.kicad_pcb`` file.
        net: Net name.
        pad_to_pad: ``True`` (default) measures the minimum copper tree
            joining the net's pad centres (dangling stubs excluded);
            ``False`` measures every written segment/arc/via on the net.
        per_layer: When ``True``, also break the totals down by copper layer.
        data: Optional pre-parsed tree of *pcb_path*.

    Returns:
        A measurement dict; see the module docstring for the routing-state
        fields.  ``length_mm`` is ``None`` when the net is unrouted, or when
        its pads are joined only through a filled zone
        (``length_unavailable_reason: "pour_only_connection"``).
    """
    return measure_nets(pcb_path, [net], pad_to_pad=pad_to_pad, per_layer=per_layer, data=data)[0]


def measure_board(
    pcb_path: str,
    *,
    pad_to_pad: bool = True,
    per_layer: bool = False,
    data: list[Any] | None = None,
) -> dict[str, Any]:
    """Measure every net on the board.

    Returns:
        ``{"nets": [...], "count": n, "totals": {...}}``.  Totals sum only
        routed nets for ``length_mm``/``delay_ps`` — a net joined only
        through a pour has no measured length and contributes nothing there;
        ``copper_length_mm`` sums all written copper, routed or not.
    """
    geom = _build_geometry(pcb_path, data)
    nets = _measure_all(geom, geom.nets(), pad_to_pad, per_layer)
    routed = [n for n in nets if not n["unrouted"]]
    totals = {
        "length_mm": _dvalue(math.fsum(n["length_mm"] or 0.0 for n in routed)),
        "copper_length_mm": _dvalue(math.fsum(n["copper_length_mm"] for n in nets)),
        "delay_ps": _dvalue(math.fsum(n["delay_ps"] or 0.0 for n in routed)),
        "routed_nets": len(routed),
        "unrouted_nets": len(nets) - len(routed),
    }
    return {"nets": nets, "count": len(nets), "totals": totals}
