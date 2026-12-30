---
name: pcb-query
priority: 50
description: "PCB query workflow: get_board_info, list_footprints, ratsnest, nets"
tools: [get_board_info, list_footprints, get_footprint, list_nets, list_vias]
---
# PCB query workflow
1. Call **get_board_info** to learn layer stack, copper layer count, footprint
   count, net count, and board generator.
2. Call **list_footprints** to get every footprint's reference, value, x/y
   (world mm), rotation (CCW+), and layer.  Optionally filter with
   ``ref_prefix`` (e.g. ``"R"``) when you only need a subset of references.
3. Call **get_footprint** (batch: `references` list) for detailed info on one
   or more footprints: pad numbers/types/nets, all properties, local pad
   coordinates, and
   `edge_cuts` (fp_line/fp_arc/fp_circle/fp_curve items on the
   footprint's Edge.Cuts layer, in footprint-local mm — transform to
   world the same way as pads: CCW+ rotation, +Y down).
   Note: pad coordinates from get_footprint are *local* (footprint-relative).
   Use **get_ratsnest** when you need world-coordinate pad positions.
4. Call **list_nets** to enumerate nets with their pad counts
   (``classify=True`` adds netclass/type).  **list_vias** accepts a
   ``net`` filter.  KiCad 10 boards only: a pre-KiCad-10 board (old version
   header, numbered net references, or board/object-level ``(tstamp ...)``
   ids outside footprints; footprint-local legacy tstamp tokens are ignored)
   returns ``success: false``, ``reason: "unsupported_board_format"`` with
   ``board_version``/``format_dialect`` instead of an empty list.
5. Call **get_ratsnest** to identify unconnected pads.  It rejects unsupported
   pre-KiCad-10 formats the same way (never reports ``fully_routed: true`` for
   a board whose nets could not be extracted).  Each unconnected
   pad yields one directed record: ``from`` is the unconnected pad and
   ``to`` is the nearest already-connected pad on the same net.  When the
   net has no connected pad at all, ``to`` points at another unconnected
   pad, so such a net produces records in opposite pairs.
   ``unconnected_count`` counts pads, not pairs.  An empty result means
   the board is fully routed.  Pad x/y in the ratsnest response are
   already in world coordinates (rotation applied).
