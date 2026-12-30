---
name: pcb-routing
priority: 95
description: "PCB routing: plan/execute, pad-to-pad, points, diff-pair, ratsnest, layer image, length/skew tuning, impedance"
tools: [get_ratsnest, export_pcb_layer_image, pcb_route_pad_to_pad, pcb_route_points, pcb_route_plan, pcb_route_preflight, pcb_route_replan, pcb_route_execute, pcb_add_vias, pcb_delete_vias, list_tracks, pcb_delete_tracks, pcb_get_length_report, pcb_review_routing, pcb_route_diff_pair, pcb_tune_length, pcb_tune_diff_pair_skew, pcb_get_impedance, pcb_solve_impedance, set_stackup_layer, set_board_layer_count]
---
# PCB routing workflow
Connect pads belonging to the same net with DRC-clean tracks.

> **If the active model is not a vision model, do NOT call export_pcb_layer_image.**

**Review before deciding the next step:** call `pcb_review_routing` for a
read-only report covering DRC (grouped with net/reference attribution),
unconnected ratsnest pairs, length/skew rule failures and per-net state.
It never writes the board or creates a `.bak`, and it performs no automatic
rework — use its evidence to decide which explicit routing tool to call next.

> **KiCad 10 boards only.** `pcb_route_plan`, `pcb_route_preflight`,
> `pcb_route_replan` and `pcb_route_execute` reject pre-KiCad-10 boards
> (version < 20251028, numbered `(net <id> ...)` references, or board/object
> `(tstamp ...)` ids outside footprints) with `success: false`,
> `reason: "unsupported_board_format"` plus `board_version`/`format_dialect`;
> never convert or partially parse them.  Legacy footprint-local
> `(tstamp ...)` tokens from allowed `.kicad_mod` seeds are ignored.  A
> zero-subnet plan executes as a no-op with `checkpoint_id: null` and creates
> no checkpoint.

1. Call **get_ratsnest** to list the real unrouted pads (world
   coordinates, net names).  Each unconnected pad yields one directed
   record: ``from`` is the unrouted pad and ``to`` is the nearest
   already-connected pad on the net.  When the net has no connected pad
   at all, ``to`` points at another unrouted pad, so the pair shows up as
   two opposite records.  ``unconnected_count`` counts pads, not pairs.
   Never guess — use this data source.
2. Call **export_pcb_layer_image** to see the current board state: by default
   it renders all copper layers stacked in physical order (F.Cu red, B.Cu
   blue, inner layers green/amber/purple) plus courtyards, edge, and
   silkscreen on a dark KiCad-style background.  Pass ``layer="F.Cu"`` etc.
   for a single copper layer, or ``connect_pads=["J1.2", "J2.2"]`` to overlay
   green ratsnest lines on the pads that still need connecting.  The tool
   returns the board PNG — inspect the image before routing.
3. Connect ONE pad pair at a time with **pcb_route_pad_to_pad**:
   ``ref_a``/``pad_a``/``ref_b``/``pad_b``/``net`` are required; pass
   ``width`` when a non-netclass width is needed, and ``algorithm`` to
   pick the engine: omitted, ``pcb_route_pad_to_pad`` auto-selects by
   model — vision-capable models get ``pns`` (walkaround + shove),
   text-only models get ``astar`` (grid A*); pass ``algorithm``
   explicitly to override.  The VLM control knobs are top-level:
   ``waypoints=[...]`` (waypoint/via anchor chain), ``dry_run=True``
   (route + render without writing).  Board-stable config and rare
   tweaks go in the optional ``options`` dict — omit it for defaults:
   ``options={"layer_hint": ...}`` for thru-hole pads,
   ``options={"via_pairs": (("F.Cu", "B.Cu"),)}`` to allow layer
   transitions, ``options={"turn_penalty": 0.0}`` for pure
   shortest-path routing.  Clearance resolves from the board's design
   rules by default; pass top-level ``clearance=`` for an explicit
   minimum/fallback (for a `.kicad_pcb`-only/reference board without
   `.kicad_pro`, pass both ``width`` and ``clearance``).  With project
   rules the effective clearance is ``max(project, explicit)`` — never
   smaller than either; without rules the explicit value is used
   directly; a malformed `.kicad_pro` still fails loudly; default
   ``None`` keeps design-rule-only behavior.  Invalid values are rejected
   before board lock/write: MCP schema validation rejects booleans/strings
   before the handler, while admitted non-positive numbers (and all
   invalid direct-call values) return the structured error.  Via sizing,
   corner shape and shove depth remain fixed design-rule/engine values —
   no other knobs.
4. On a route failure, read the error message, look at the latest layer
   render, and retry with a different ``options["layer_hint"]``, a
   different pair, or a via transition.  Do not silently repeat the
   same call.
5. Optionally add or delete vias with ``pcb_add_vias`` / ``pcb_delete_vias``
   after routing (e.g. ground stitching).

## Connectivity guards and retries

``pcb_route_pad_to_pad``, ``pcb_route_diff_pair`` and
``pcb_route_points`` run connectivity guards by default (also for
``dry_run=True``).

- ``reason="already_connected"``: the endpoint pads (or, for
  ``pcb_route_points``, the two snapped endpoint anchors) are already
  electrically connected on the net (direct track, through another pad,
  or through a filled zone/pour).  For ``pcb_route_diff_pair``, ``net``
  names the already-connected member.  Usually this means the net is
  already routed: confirm with ``get_ratsnest`` / ``list_tracks`` and do
  not blindly pass ``allow_redundant=True``.  Only use
  ``allow_redundant=True`` when an intentional parallel/redundant route
  is really wanted.  For a net that the pre-check found already
  connected, ``allow_redundant=True`` also exempts that net from the
  same-net contact guard for this call (so a direct existing track can
  be rerouted with ``allow_redundant=True`` alone).
- ``reason="same_net_contact"``: the new copper would touch existing
  same-net copper (track/arc/via/pad) away from the endpoint pads.
  ``collision`` gives the actual ``kind``, ``layer`` and ``location``
  (any via involvement is reported as ``kind="via"``, while the error
  text names the actual new and existing copper kinds; through vias are
  checked on all board copper layers).  Change the path, layer, or rip
  up the existing same-net copper with ``pcb_delete_tracks``; only pass
  ``allow_same_net_contact=True`` for an intentional branch or merge
  onto existing copper.  On a net that was *not* already connected,
  ``allow_redundant=True`` alone does not bypass this guard.
- ``reason="connectivity_regression"``: the post-write connectivity /
  endpoint-attachment check failed and the tool rolled the board back to
  its pre-write bytes (and restored the previous ``.bak`` state).  For
  ``pcb_route_points`` this includes the copper-island partition check
  and `points_connected` on the two endpoint anchors.  Read
  ``error`` and re-inspect the board before retrying; do not treat the
  call as written unless ``written`` is true.
- The opt-in flags are strict booleans: pass ``true``/``false``, never
  strings or numbers.

## Rip-up and reroute

When an existing route is blocked or wrong, use this closed loop —
**list_tracks → pcb_delete_tracks → reroute the net → run_drc_check** —
instead of guessing coordinates.

1. Call **list_tracks(pcb_path, net=?, layer=?)** to inspect the copper
   already on the board.  Segments and arcs sharing an endpoint (0.01 mm
   tolerance) on the same layer and net are grouped into connected traces;
   an exception is a shared point at a pad centre — items meet through the
   pad, so they are **not** joined into one trace.  The result carries
   `traces[]` and top-level `segment_count` (total segments + arcs) and
   `trace_count`.  Each trace has `width`, `layer`, `net`, `segment_count`,
   `segments` and `pads`; `layer`/`net` live on the trace itself, not on
   individual segment entries.  Each `segments` entry has `start`, `end`,
   `width`, `kind` (`segment` | `arc`), and `mid` for arcs.  Filtering by
   `net` or `layer` only considers matching items, so traces never cross
   nets or layers.
2. Pick the segments of the trace you want to rip up and build
   `segments=[{"x1": ..., "y1": ..., "x2": ..., "y2": ..., "layer"?}, ...]`
   from each segment's `start`/`end` (plus the trace's `layer`).  For arcs
   the match is on the start/end endpoints (no `mid` needed); `layer` is
   optional, the endpoint tolerance is 0.01 mm (both directions).
3. Call **pcb_delete_tracks(pcb_path, segments)**.  It writes a
   `.kicad_pcb.bak` backup and returns `deleted_count, matched_count,
   not_found, backup_path, pcb_path`.  An empty list is a no-op (no backup,
   no write).  If `not_found` is non-empty, re-read `list_tracks` and fix
   the descriptors before continuing.  Only tracks (segments/arcs) are
   removed — vias need **pcb_delete_vias**, and footprints/zones are never
   touched.
4. Reroute the affected net(s) with **pcb_route_pad_to_pad**,
   **pcb_route_points** (between dangling copper points), or plan and
   execute the batch with **pcb_route_plan** then **pcb_route_execute**.
5. Verify with **run_drc_check**; if violations remain, go back to step 1
   and iterate.

## Point-to-point copper repair (`pcb_route_points`)

This is **not automatic repair** — you decide which existing copper is
bad, which segments to delete, and which two breakpoints to reconnect.
`pcb_route_points` exposes the router's virtual endpoints for arbitrary
same-net copper points:

1. Locate the breakpoint with **list_tracks** (segment/arc endpoints) or
   **get_ratsnest**, and remove damaged copper with **pcb_delete_tracks**
   (or use **pcb_route_points** from an interior point to split a track;
   the new split endpoints are visible to **list_tracks** and can then be
   deleted with **pcb_delete_tracks**).
2. Call **pcb_route_points** with `net` and `start`/`end` each
   `{"x": mm, "y": mm, "layer": "F.Cu"}` (mm, +Y down, CCW-positive
   rotation on screen).  Both points must lie on the net's existing
   copper on the declared layer within 0.01 mm: pad copper (inside keeps
   the anchor; within 0.01 mm outside snaps to the pad boundary), via
   copper (snaps to the via centre), track/arc centreline (within
   0.01 mm) or an existing vertex within 0.01 mm.  A point on track/arc
   copper but off its centreline by more than 0.01 mm, on another
   layer/net, on no copper, an unknown net or a malformed endpoint is
   rejected with a structured error before routing; nothing is written
   and no `.bak` is created.  Endpoint-validation rejections carry
   `{"error", "reason", "net", "written": false, "backup_path": null}`
   where `reason` is one of: `invalid_endpoint` (malformed endpoint
   dict/coordinate/layer value or internal split geometry error),
   `unknown_net` (net not declared or present in geometry),
   `endpoint_layer_mismatch` (non-copper declared layer or copper only on
   another layer), `endpoint_not_on_copper` (nothing on the declared
   layer within 0.01 mm), `endpoint_off_centreline` (on track/arc copper
   but more than 0.01 mm from its centreline), or `unsplittable_arc`
   (point resolves inside a degenerate/unsplittable arc).
3. An endpoint in the interior of a same-net segment/arc is split
   internally at the projected point into two preserving pieces (same
   net/layer/width/geometry and total length; arc midpoints on the
   original circle) so the new route attaches at a real vertex; this is
   not a public split/trim tool.  `dry_run=True` previews the route and
   split (`split_count` / `splits`) without changing the board bytes or
   creating a `.bak`.
4. `waypoints` (pns only; `astar` with waypoints rejects) and `options`
   (`via_pairs`, `turn_penalty`, `layer_hint`) match
   `pcb_route_pad_to_pad`; cross-layer endpoints and via anchors work the
   same way.  Top-level ``clearance=`` has the same optional
   floor/fallback semantics as ``pcb_route_pad_to_pad`` (default ``None``
   uses design rules; with project rules effective clearance is
   ``max(project, explicit)``; missing rules use explicit directly;
   malformed project still fails loudly; pass ``width`` + ``clearance``
   on a board without ``.kicad_pro``).  Same connectivity guards apply:
   already-connected points
   are refused unless `allow_redundant=True` (which, for a net found
   already connected, also exempts it from the contact guard), and new
   copper touching same-net copper off the endpoint regions (pad copper,
   via disc, or track/arc endpoint cap) is refused unless
   `allow_same_net_contact=True`.
5. After writing, post-write checks verify copper islands did not split,
   both endpoint points remain attached to net copper, and they are
   connected; a failure rolls the board back with `connectivity_regression`.
6. Optionally validate with **run_drc_check** and iterate on any
   copper-class findings.

## Agent-guided batch routing: plan → preflight → adjust → execute → replan/review

For a whole batch rather than one pad pair, drive the loop explicitly
instead of relying on any automatic repair:

1. **pcb_route_plan(pcb_path, nets=None, options=...)** runs Stage A
   (congestion map) and Stage B (subnet decomposition + negotiated
   assignment) read-only.  It writes nothing and returns a `plan_id` bound
   to the board fingerprint, options and current state, plus a concise
   soft-intent report (`detail: "soft"`):
   - `summary`: `iterations`, `converged`, `stopped_reason`
     (`converged` / `max_iterations` / `stagnant`), `overflow_trend`
     (one total overflow per completed iteration), `iteration_history`,
     `max_iterations` / `stagnation_patience` plus effective `options`,
     `total_overflow`, assigned / unassigned counts, `routing_order`, and
     top congestion `hotspots` (capped at `max_hotspots`) with
     layer/region/mm/overflow/usage/capacity plus `affected_nets`, `pads`
     and `nearby_refs`;
   - `nets`: per-net coarse intent (`status`, `priority`, `difficulty`,
     `estimated_cost`, `allowed_layers` ordered board-stack union of
     planned corridor layers, `preferred_layers` corridor traversal order,
     `via_budget` planned corridor transition sum, `via_preference`,
     `subnets`, `pads`, `topology` with edges/Steiner branch points,
     `corridors`, net-scoped `hotspots` (all matching overflow edges, not
     capped by `max_hotspots`) and unrouted reasons);
   - `subnets`: per-subnet soft intent (`subnet_id`, `net`, `from`/`to`,
     `priority`, `difficulty`, `estimated_cost`, `steiner_branch`,
     `corridor` ordered coarse `{layer,col,row}` regions with grid and
     `soft_margin_mm`, `allowed_layers` ordered board-stack corridor layer
     subset, `preferred_layers`, `via_budget` planned corridor transitions,
     `via_preference`);
   - `unrouted`: unrouted subnets with structured `reason`,
     machine-readable `reason_code` (`no_region`, `pad_isolated`,
     `steiner_branch_incomplete`, `no_path`, `unrouted`), endpoint `pads`,
     `nearby_pads`, `nearby_refs`, linked `hotspots` (all matching overflow
     edges), `failure_category`, normalized `failure_group` (only when
     evidence supports a geometric/routing cause; operational
     `postcheck_failed`, `write_failed`, `external_conflict` and
     cancelled/rolled-back `cancelled` report `failure_group: null` with
     operational suggestions), `suggested_action` and `failure_context`
     (`nets`/`pads`/`refs`/`hotspots`); unrouted corridor/allowed/preferred
     layers are empty and via budget is 0.  Synthetic Steiner branch legs
     are planned all-or-nothing per connected branch group: if any sibling
     leg is unroutable, all legs are reported `unrouted` with
     `reason_code="steiner_branch_incomplete"` and withheld so execution
     never writes a dangling partial branch.  Large SMD and THT connector
     pads on grid lines gain access through every region cell their own
     copper overlaps when the centre cell is isolated by its clearance
     buffer; a genuinely sealed pad reports `pad_isolated`.  Clearance and
     obstacle PNS failures are classified before layer/via heuristics so
     `No obstacle-avoiding path ... on layer F.Cu` -> `obstacle_blocked`
     and final DRC/clearance messages -> `clearance_violation`; generic
     layer names never imply `layer_via_restriction`.
   Plan `subnet_id`s are unique: deduplication is scoped to one footprint
   and a logical `(footprint, pad_number)` pin collapses only to the first
   valid net-connected, center/copper-bearing pad instance.  A netless or
   malformed first same-number pad never shadows a later connected pad.
   Footprints declaring several pads with the same number (mounting-hole
   thermal pads, connector shields, edge-connector fingers) contribute one
   representative whose exact center/layers Stage B and net-aware Stage C
   center/size/rotation/net/raw-node and candidate lookups share (net
   preference precedes layer filtering; malformed pads without a resolvable
   center are skipped consistently), so Stage B never emits a degenerate
   self-pair (`net:X.Y->X.Y`) or duplicate `subnet_id`.  A net whose pads
   collapse to one logical pin is not planned; `summary.assigned`/
   `unassigned` and per-net `subnets`/`pads` count unique logical
   subnets/pins.  Same-number pads on different nets within one footprint
   (KiCad jumper pattern) are rejected with `success: false`,
   `reason: "conflicting_duplicate_pad_numbers"`, `conflicts`
   (`ref`/`pad`/`nets`) and `conflict_count` instead of silently dropping a
   net or reporting `all_routed: true`.  Reference tracking covers all
   footprints with non-empty references, including padless footprints:
   duplicate references are rejected when any group member has a
   net-connected pad (all-netless groups remain allowed), and missing/empty
   references fail for net-connected footprints, with `success: false`,
   `reason: "ambiguous_footprint_reference"`, `footprint_reference_errors`
   (`missing_reference`/`empty_reference`/`duplicate_reference`) and
   `footprint_reference_error_count`.  Duplicate
   `subnet_id` input is a structured validation error (`success: false`,
   `reason: "duplicate_subnet_id"`, `validation_errors`,
   `duplicate_subnet_ids`, `duplicate_subnet_id_counts`,
   `duplicate_entry_count`); malformed raw assignment entries return
   `reason: "invalid_plan_entry"` with structured `validation_errors`.
   These errors create no plan and leave the board untouched.
   Dense `anchors` / `layer_sequence` / `via_points` / legacy `cost` are
   NOT in the default report; pass `include_detailed_guide=True`
   (`detail: "full"`) to opt into that legacy/debug view.  Required
   `options`: `track_width_mm`, `clearance_mm` (also propagated to Stage-C
   `RouteRequest.width`/`clearance` for preflight/execute, overrides,
   selectors and replans: `max(project, explicit)` when project design
   rules resolve, explicit-only fallback when the board has no `.kicad_pro`
   or design-rules section, malformed/corrupt project (unreadable/non-UTF-8,
   invalid JSON, explicit `null`/non-object nested sections, non-numeric
   known design-rule values) still loud, and an actionable
   error when neither source exists; manual `pcb_route_pad_to_pad`/
   `pcb_route_points` also accept optional `clearance` with the same
   precedence/fallback, while `pcb_route_diff_pair` keeps its pair-gap
   contract); optional Stage A/B knobs:
   `pitch_mm`, `via_diameter_mm`, `via_penalty_mm`, `history_growth`,
   `max_iterations` (default 10), `stagnation_patience` (default 4),
   `pres_fac_init`, `pres_fac_mult`, `pres_fac_cap`, and optional Stage-C
   `edge_clearance_mm` (finite non-negative non-boolean; unknown keys and
   invalid values return `{"error": ...}`).  Effective board-edge clearance
   is reported as `edge_clearance_mm` at the plan top level/summary and on
   preflight/execute results: `max(project_copper_edge_clearance,
   edge_clearance_mm)` when project rules resolve, project value alone when
   only rules exist, explicit value when project rules are unavailable,
   otherwise default **0.5 mm**; malformed `.kicad_pro` still fails loudly.
   Stage-C tracks, arcs, waypoint/branch junctions and vias keep their
   copper edge (`width / 2 + edge_clearance`; via radius plus edge
   clearance) inside the Edge.Cuts outline and away from cutouts, preserving
   endpoint pad-zone exemptions for edge-mounted pads; `check_vias` uses
   `max(project_edge, edge_clearance_mm)`.  Unavoidable edge constraints
   fail with `failure_category: "board_edge"`,
   `failure_group: "clearance_violation"`, `failure_kind: "board-edge"`,
   `constraint: "board_edge"` (`blocking_class: "actionable_constraint"` in
   preflight) and no violating copper; no automatic retry/rework.  Small-budget
   iterative `plan -> review -> adjust -> plan` is deterministic and
   read-only.  Raw `congestion_map` is only included with
   `include_congestion_map=True`.  `include_congestion_map` and
   `include_detailed_guide` must be strict JSON booleans (`true`/`false`);
   strings like `"yes"`/`"true"`, ints `1`/`0`, floats, `null` and lists
   are rejected at the MCP schema boundary before planning.
2. **pcb_route_preflight(plan_id, pcb_path, selector=..., overrides=...)**
   is the read-only per-entry dry-run before writing copper.  It uses the
   same selector/override schema and per-entry soft-corridor request
   semantics/gates as `pcb_route_execute`, holds the per-board route lock
   and verifies the board hash before/after, but writes nothing (no board
   bytes/mtime change, no `.bak`, no checkpoint, no plan mutation).  It
   does not enforce execute's Steiner branch-group all-or-nothing rules
   (partial selection, group-leg `skip`, mixed executed/non-executed
   groups) or branch-level atomic commit/postcheck, so a partial group leg
   can preflight `feasible` while execute refuses/stages the whole group;
   execute enforces those rules.  Each result
   reports `feasible`, `status` (`feasible`/`blocked`/`skipped`),
   `blocking_class` (`planning_unrouted` / `not_realizable_by_pns` /
   `actionable_constraint` or `None`), `blocking_reason`, `reason_code`
   (for planning-unrouted entries), `edge_clearance_mm`,
   `failure_category`/`failure_group`
   (with #545 `reason_code` priority: `pad_isolated`/`no_region` ->
   `pad_escape_blocked`; `steiner_branch_incomplete` via branch root
   cause) and `suggested_action` matching the plan's #545
   `_unrouted_hint`, corridor fields, pads/refs/hotspots and route
   evidence.  Board-edge constraints report `failure_category: "board_edge"`,
   `failure_group: "clearance_violation"`, `failure_kind: "board-edge"` and
   `constraint: "board_edge"` without writing copper.  Invalid args, unknown
   plans, stale plans and cancellation (`reason: "cancelled"`, unchanged
   hashes, empty results, no writes) return `success: false` with a stable
   reason; the plan registry is never mutated or pruned (expired plans
   are unavailable without eviction).  Malformed/incomplete plan entries
   return a structured `blocked` result with `blocking_class:
   "planning_unrouted"`, `reason_code`/`failure_category:
   "invalid_plan_entry"`, `failure_group: null` and `suggested_action`;
   unexpected router exceptions become structured `blocked` results with
   `failure_kind: "internal-error"`.  Neither aborts sibling results or
   leaks a raw exception/traceback.
3. **LLM review / adjustment**: inspect the plan/preflight report (and
   `export_pcb_layer_image` when vision is available), choose a
   net/subnet subset/order, and prepare overrides only where the evidence
   requires them (`waypoints` with `pcb_route_pad_to_pad` syntax to
   replace the soft corridor, `via_pairs` to restrict transitions, or
   `skip`; `layer_hint` is accepted only together with explicit
   `waypoints` -- without them it returns `invalid_argument` because the
   soft corridor fixes layer sequence).  Do not re-plan blindly; use the
   corridor/hotspot/ref evidence and the specific `failure_group`
   (`pad_escape_blocked`, `planner_region_graph_gap`, `obstacle_blocked`,
   `clearance_violation`, `layer_via_restriction`, `corridor_exhausted`)
   to decide.
4. **pcb_route_execute(plan_id, pcb_path, selector=..., overrides=...)**
   executes Stage C only for the selected subnets: by default the plan's
   soft region corridor is handed to PNS as sparse waypoint gates (tolerant)
   plus one required via gate per corridor layer change.  PNS owns local
   path geometry, detours, waypoint-gate tolerance and via-site micro-shift
   within tolerance; the corridor fixes the layer sequence and via budget.
   Route copper must stay inside the corridor tube (`soft_margin_mm`), use
   only `allowed_layers` (the corridor layer set) and respect `via_budget`.
   Missed waypoint gates are informational, but a via gate with no
   DRC-clean site (or a transition excluded by `via_pairs`) returns
    `route-failure` with `failure_category` `via_site_unavailable` /
   `via_transition_not_allowed`, `failure_group`
   `layer_via_restriction` and `suggested_action`.  Board-edge failures
   return structured `failure_category: "board_edge"`,
   `failure_group: "clearance_violation"`, `failure_kind: "board-edge"` and
   `constraint: "board_edge"` without writing violating copper.  Supplying `waypoints`
   replaces the soft corridor with the explicit anchor-chain contract.
   Synthetic Steiner branch groups execute atomically: all legs of a
   connected `#steiner` group are routed sequentially on one working
   in-memory board snapshot (including earlier legs' staged copper and
   shove displacements, visible to later via placement/validation), staged
   together and committed in one save after a combined foreign-net
   clearance/same-net-overlap audit and a branch-level postcheck (staged
   leg coverage, copper island partition, all resolved plan pad/Steiner
   endpoints connected with layer-aware expected endpoints; no isolated
   new island/dangling group endpoint; wrong-layer free endpoints rejected
   precommit); intermediate `#steiner->#steiner` legs are never
   written alone.  Complete shared-root Steiner groups are valid branch
   topology: sibling legs sharing a synthetic root on the same net/layer
   (matching width for track copper) have shared initial trunk segments/
   arcs and identical same-net vias along the trimmed prefix (matching
   position, diameter, drill and layer set) trimmed/deduplicated from later
   legs and written once, preserving root-to-pad coverage, with later-leg
   `via_sites`/`layers_used` recomputed to retained copper; a leg emptied by
   dropping zero-length/sub-tolerance geometry is rejected atomically
   (`steiner_branch_aborted`/`steiner-branch-empty-leg`) even if existing
   same-net copper connects its endpoints; residual
   positive-length collinear same-net track/arc overlap (self-overlap,
   overlap after divergence, duplicate injected copper or base copper),
   duplicate identical same-net vias, and foreign-net clearance collisions
   still reject atomically; zero-length point contacts such as
   crossings/T-junctions are outside this overlap audit.  Groups
   are all-or-nothing: partial selection returns per-selected-leg
   `route-failure`/`steiner_branch_partial_selection`; a leg `skip: true`
   returns that leg `skipped`/`skipped_by_override` and siblings
   `steiner_branch_aborted`; a malformed leg keeps `invalid_plan_entry`
   with siblings `steiner_branch_aborted`; a mixed executed/non-executed
   group returns `skipped`/`already_executed` for executed legs and
   `route-failure`/`steiner_branch_mixed_executed` for the rest (create a
   fresh plan); withheld incomplete groups keep
   `unrouted`/`steiner_branch_incomplete`; a leg route/corridor/via failure
   keeps its real status/reason and marks siblings `steiner_branch_aborted`;
   group commit/postcheck failure restores pre-branch bytes and reports all
   selected legs `postcheck-failed` (or `write-failed`), never `written`
   (restore failure reports `partial_write: true` with backup warning);
   combined clearance/overlap failure reports `route-failure` with
   `reason_code`/`failure_category`/`failure_group: "clearance_violation"`
   before any commit.  These `steiner_branch_*` codes are operational
   (`failure_group: null`) with actionable `suggested_action`; results are
   one per selected entry in canonical selection/plan order.  No partial
   branch remains and no
   checkpoint is created when failure occurs before a commit; previously
   committed non-group entries stay written and later entries continue.
   A successful group commit records all legs in `written_ids` and
   `plan.executed` with one backup path.
   Execute lazily saves a byte-exact automatic checkpoint immediately
   before the first actual copper write (`checkpoint_id`,
   `checkpoint_sha256`, `board_sha256_before`, `board_sha256_after`,
   `restore_tool: "restore_pcb_checkpoint"` and `restore_guidance`); calls
   that write no copper create no checkpoint and report `checkpoint_id:
   null` with no-checkpoint guidance, and on checkpoint failure execute
   aborts before any write with `reason: "checkpoint_failed"`.  There is
   no automatic re-negotiation, corridor retry, DRC→rework loop or
   automatic restore.  Successful subnets are written atomically with a
   `.bak` backup, single-writer lock and post-write connectivity
   validation; malformed/incomplete plan entries return a structured
   `route-failure` with `failure_category: "invalid_plan_entry"`,
   `failure_group: null` and `suggested_action`, unexpected router
   exceptions return `failure_kind: "internal-error"`, and neither aborts
   the remaining selected subnets.  Failed subnets return structured
   evidence (`status`, `failure_category`,
   `failure_group` (or `null` for operational `postcheck_failed`/
   `write_failed`/`external_conflict`/`cancelled` outcomes),
   `suggested_action`, `failure_context`, `reason`,
   `violated_waypoints`, `outside_point`, `disallowed_layers`,
   `via_count`/`via_budget`, `via_violations`, `route`) and write no
   copper.  Malformed numeric fields (non-finite/huge path/via cells or
   endpoint coordinates) are rejected as `invalid_plan_entry` before any
   geometry is built; a foreign change before/during the lazy checkpoint
   read discards any orphan checkpoint and returns `external_conflict`
   with `checkpoint_id: null` and no-checkpoint guidance.  Responses
   include consistent `written_ids`/`written_subnets`,
   `failed_ids`/`failed_subnets`, `skipped_ids`/`skipped_subnets`,
   `remaining_ids`/`remaining_subnet_ids`.
   A plan becomes stale as soon as the board file changes externally;
   execute refuses with `reason: "stale_plan"`.  `selector` filters by
   `nets` / `subnet_ids`; overrides are keyed by `subnet_id`.
   Already-executed subnets are skipped (`reason: "already_executed"`),
   and remaining subnets can be executed later with the same `plan_id`
   until an external edit intervenes.  On partial failure or
   cancellation/error, use the returned checkpoint with
   `restore_pcb_checkpoint` only when you decide to roll back; for an
   external conflict review the external save first and never auto-restore
   over it.
5. **pcb_route_replan(plan_id, pcb_path, subnet_ids=..., options=...)**
   selectively replans only the requested non-executed subnet ids (`None`
   means all remaining/failed entries) on the current board, read-only:
   no copper, `.bak` or checkpoint writes and no plan mutation on invalid
   input.  Existing successful copper, `plan_id`, board binding,
   `created_at` and `executed` set are preserved; only selected entries
   are replaced.  The result reports `replanned_subnet_ids`,
   `superseded_subnet_ids`, `superseded_entries` (old/new status and
   category), updated `options`/`summary`/`subnets`/`unrouted`,
   `executed_subnet_ids`, `written_ids` (`[]`), `failed_ids`,
   `remaining_ids` and aliases.  Already-executed ids are rejected with
   `invalid_argument`; Steiner branch groups are all-or-nothing, so an
   explicit selection intersecting a group must include all non-executed
   sibling legs together and an executed/non-executed group mix is refused
   (create a fresh plan after review).  After a full group executes
   atomically, all its legs are recorded as executed, so replanning
   remaining non-group entries succeeds normally.  Partial `options` are
   merged over `plan.options` and validated, but only Stage-B negotiation
   knobs and `edge_clearance_mm` may change (`max_iterations`,
   `stagnation_patience`, `pres_fac_init`, `pres_fac_mult`, `pres_fac_cap`,
   `history_growth`, `via_penalty_mm`, `edge_clearance_mm`); replan reports
   the effective `edge_clearance_mm`.
   Structural Stage-A options (`pitch_mm`, `track_width_mm`,
   `clearance_mm`, `via_diameter_mm`) require a fresh `pcb_route_plan`
   and are rejected before mutation; the existing Stage-A grid/map stays
   authoritative and only Stage B is recomputed for selected remaining
   entries so unselected corridors cannot shift.  Replan normalizes any
   mixed Steiner group to all-withheld `steiner_branch_incomplete`; execute
   and preflight also refuse a planned Steiner leg whose plan-level group
   is incomplete, even with explicit waypoint overrides.  Existing plan
   entries and rebuilt entries are validated as a full list before
   selection/dict conversion; duplicate `subnet_id`s fail with
   `reason: "replan_failed"`, an actionable error naming the duplicate
   id/count, and structured `validation_errors`/`duplicate_subnet_ids`/
   `duplicate_subnet_id_counts`/`duplicate_entry_count` (never an empty
   `missing:` inconsistency), leaving plan/board/registry unchanged.  A
   malformed existing entry, incomplete/malformed rebuild or inconsistent
   entry set fails with `reason: "replan_failed"` and leaves the plan
   unchanged (create a fresh plan with `pcb_route_plan`).  Valid unique-ID
   solo non-Steiner subnets and complete Steiner branch groups (including
   shared-root trunks) replan normally while preserving executed copper
   and never auto-executing.
   Replan never prunes the plan registry.
6. **Review independently**: call **run_drc_check** (and `get_ratsnest` /
   `list_tracks`), then decide whether to replan, adjust selected
   nets/order or explicit overrides, delete bad copper with
   `pcb_delete_tracks` / `pcb_delete_vias`, or repair locally with
   `pcb_route_pad_to_pad` / `pcb_route_points`.  DRC review and rework
   decisions belong to the agent's outer loop.  Manual routing primitives
   (`pcb_route_pad_to_pad`, `pcb_route_points`, multi-layer PNS) remain
   available: pad-to-pad/points accept the optional explicit `clearance`
   floor/fallback (#561; default `None` keeps design-rule-only behavior)
   and resolve/enforce board-edge clearance (project rule or default
   0.5 mm).  `pcb_route_diff_pair` keeps its pair-gap contract and is
   currently outside #560 Stage-C edge enforcement: tracks use the pair
   envelope against the board outline and paired vias use project edge
   clearance only (no default 0.5 mm/explicit rule) — use pad-to-pad/points
   or Stage-C when strict edge clearance is required.  P2 placement-routing
   feedback/evaluation metrics remain out of scope; the merged baseline
   already includes THT/Steiner planning fixes, strict boolean option
   validation and version `0.2.17`, with no automatic DRC→rework loop or
   one-shot convergence requirement.

## Reference routing loop and failure handling

The deterministic reference flow in `tests/integration/test_sch_to_pcb_workflow.py`
uses `pcb_route_plan` with `track_width_mm=0.25` and `clearance_mm=0.2`.
The full 23-subnet multi-net plan executes cleanly in one batch with
`pcb_route_execute` (different nets are negotiated out of shared same-layer
region cells, with vias/B.Cu where needed), and the fixture also exercises a
reviewed single-net selection plus explicit `pcb_route_pad_to_pad` routing
of the remaining netlist/MST pad links (PNS first, A* fallback), finishing
with `run_drc_check` 0 errors/0 warnings plus `pcb_review_routing` clean and
zero unconnected pads.

- Failed subnets still return structured per-subnet evidence (`route-failure`
  / `waypoint-violation` / `unrouted` reasons).  Read and preserve that
  evidence; do not call a failed batch clean.  Repair explicit net/pad links
  with `pcb_route_pad_to_pad`, or rip up with `pcb_delete_tracks` /
  `pcb_route_points` and replan when the geometry demands it.  Use
  `allow_same_net_contact=True` only for an intentional same-net
  branch/merge (as needed when connecting a pin to existing same-net copper);
  never bypass DRC thresholds or route topology rules.
 - The agent owns link/net choices and repair decisions; routing tools never
   change the netlist automatically.  `pcb_route_execute` lazily creates an
   automatic pre-write checkpoint on the first actual copper write
   (`checkpoint_id`, hashes and `restore_guidance` in its result; no
   checkpoint when nothing is written); save additional round checkpoints
   with `save_pcb_checkpoint`, list with `list_pcb_checkpoints`, and
   restore explicitly with `restore_pcb_checkpoint` (never automatically).
   Stop only on clean DRC and clean routing review, with the real evidence
   recorded without local absolute paths.

## Differential pairs and length tuning

Workflow: measure first, then route the pair, then match lengths, then
close the skew.

1. **Measure** — call ``pcb_get_length_report`` (read-only; it never
   writes the board) with ``scope="pair"`` (use ``scope="net"`` or
   ``scope="group"`` when matching single nets or groups): it reports
   each side's copper length, the measured skew and coupled/uncoupled
   lengths, and compares measurements with the board's ``.kicad_dru``
   length/skew constraints.  Re-run it after every tuning step to
   verify the result.
2. **Route the pair** — ``pcb_route_diff_pair`` routes one corridor and
   expands it into two coupled traces.  The gap is edge-to-edge and
   resolves from the pair netclass's ``diff_pair_gap``, falling back to
   the clearance single-net routing would use when ``gap=None``; bends
   are cocircular; a layer change places both vias at one station.
   ``via_gap`` is a lower bound, never a cap: a station below the
   geometric minimum is widened until both rings clear the opposite
   trace.  ``gap``/``via_gap`` are coupled spacing, not board clearance:
   pair routing still resolves board clearance only from project design
   rules (no explicit clearance parameter), so boards without
   ``.kicad_pro`` remain unsupported for pair routing.  Edge-clearance
   limitation (#560): diff-pair routing is out of Stage-C scope; tracks
   use only the pair envelope against the board outline and paired vias
   use project edge clearance only (no default 0.5 mm or explicit rule).
   Use pad-to-pad/points or Stage-C when strict board-edge clearance is
   required.  The board gains the complete pair or stays byte-identical.
3. **Match lengths** — ``pcb_tune_length`` tunes nets to an absolute
   copper length (``target_mm``) or matches a group to the longest net
   in the submitted list (``target_mm="longest"``) with arc-based
   meanders.  ``tolerance_mm`` is required (> 0); there is no default.
   Tuning only adds length: an item that would need shortening is
   rejected, and no via is ever deleted.
4. **Close the skew** — ``pcb_tune_diff_pair_skew`` lengthens only the
   short side of a pair, fitting meanders into its uncoupled sub-runs
   until the measured skew is inside ``max_skew_mm`` (required per
   item, > 0).  The long side is never touched and coupled copper stays
   byte-identical.  ``max_uncoupled_mm``, when provided, is a hard
   limit: an item whose meander would exceed it is refused, never
   silently relaxed.

Both tuning tools are all-or-nothing and re-measure the board after
writing; an item that misses its band (or splits the net's copper
islands) restores the exact pre-call bytes and reports
``written: false``.

## Impedance (read-only)

Two read-only tools answer the stackup questions that decide the widths and
gaps this workflow writes.  Neither one writes the board, a netclass or a
rule: a solved dimension is a recommendation for the author.  The stackup
those readers use is corrected only by the separate ``set_stackup_layer``
write tool (below).

1. **Forward** — ``pcb_get_impedance(pcb_path, layer, net=...,
   differential=...)`` reports ``z0_ohm`` (one trace) and, for
   ``differential=True``, ``zdiff_ohm``, with ``eps_r_eff``,
   ``delay_ps_per_mm``, the model's ``validity`` range, ``in_range`` and
   ``warnings``.  Width and gap resolve from the written capture, then the
   netclass; an outer layer with a declared cover (solder mask) is embedded
   microstrip, an inner layer is stripline.  Read ``in_range``: a number
   outside the model's fit range is reported, never extrapolated silently.
2. **Inverse** — ``pcb_solve_impedance(pcb_path, layer, target_ohm)`` solves
   the width for ``Z0``; ``mode="zdiff"`` solves the gap at the resolved
   width (``solve_for="width"`` solves the width at a fixed gap instead).
   The bracket stays inside the model's fit range.  ``success: false`` with
   ``reason: "unreachable"`` means the target is outside what the allowed
   dimensions can produce; ``reachable_ohm`` shows the span that was
   reachable.  ``netclass_expressible`` compares the current class fields
   with the solved values — write the answer back through the netclass
   tools (below), never by expecting these two to write anything.

### Writing the answer back (impedance → netclass → reroute)

A solved width or gap reaches copper only through the project file's net
classes; these two impedance tools stay read-only.

1. **Read the current state** — ``pcb_get_impedance`` reports ``z0_ohm`` and
   ``zdiff_ohm``, the model's ``validity`` range, ``in_range`` and
   ``warnings``.  Check whether the board already matches the target before
   changing anything.
2. **Solve** — ``pcb_solve_impedance`` returns the width (``mode="z0"``) or,
   for ``mode="zdiff"``, the gap at the resolved width by default
   (``solve_for="width"`` holds the gap and solves the width).
3. **Gate on the result before writing** — the solver brackets the solved
   dimension (width or gap) inside the model's fit range, so the solved
   value itself is never an extrapolation; a fixed dimension held during the
   solve (e.g. a fixed ``gap_mm`` when solving width) may still be out of
   range.  Check ``success`` and ``reason``, and confirm
   ``pcb_get_impedance`` reports the full geometry in range (not
   ``in_range: false``):
   - ``reason="unreachable"`` (with ``reachable_ohm``) — the target is
     outside what in-range dimensions can produce.  Do **not** write any
     dimension; there is no solution inside the model's fit range.  Report
     the unreachable target with ``reachable_ohm`` (the scanned reachable
     span) as evidence, then adjust ``target_ohm`` or correct the stackup
     against the board house's real data and re-solve — see *Correcting the
     stackup (closed loop)* below.
   - ``reason="invalid_constraints"`` — the inputs are contradictory or
     physically impossible; do **not** write; fix the inputs first and
     re-solve.
   - ``reason="tolerance_not_met"`` — the answer carries the achieved
     dimension with ``achieved_ohm`` and ``residual_ohm`` (dimensions sit on
     a 1e-6 mm grid).  Do **not** write; report the achieved dimension with
     ``achieved_ohm`` and ``residual_ohm`` explicitly.
   - ``in_range: false`` — reported by ``pcb_get_impedance`` (the solve
     result has no ``in_range`` key) for an out-of-fit-range geometry with a
     named warning.  Do **not** write; fix the geometry or stackup first.
   - Only when the solve succeeded and the answer is in range
     (``success: true`` / ``solved: true``, equivalent to ``reason: null``;
     do **not** write for any other ``success: false`` reason — such as
     ``unreachable``, ``invalid_constraints`` or ``tolerance_not_met`` — and
     not when the geometry is ``in_range: false``) proceed to step 4.
4. **Write the netclass** — when the solve succeeded and the answer is in
   range (``success: true`` / ``solved: true`` and not
   ``in_range: false``), write the netclass directly with
   ``set_net_class_rules`` (or ``assign_nets_to_class``);
   do not wait for user confirmation before writing.  In the reply, report
   the solved dimension, the before/after values of the changed fields and
   the ``.bak`` path; the author owns the rule values and can roll back from
   the ``.bak``.  Both tools write the ``.kicad_pro`` (each change leaves a
   ``.bak``).  ``set_net_class_rules(project_path, class_name, updates)``
   writes ``track_width``, ``diff_pair_width`` and ``diff_pair_gap``
   (millimetres; the full legal field set is in its docstring).  Read
   ``get_effective_design_rules`` first to see the current values.
   A missing class is auto-created from Default (``created: true``) with the
   updates applied on top.  Both netclass tools are declared by the drc-rules
   skill.
5. **Assign the nets** — ``assign_nets_to_class(project_path, class_name,
   nets)`` moves each net into the class by exact-match pattern; a net
   previously in another class has its old pattern removed.
6. **Reroute or retune the affected nets** — ``pcb_route_pad_to_pad``,
   ``pcb_route_points``, ``pcb_route_diff_pair``, ``pcb_tune_length`` and
   ``pcb_tune_diff_pair_skew`` resolve width/gap from the netclass for new
   copper.  Tracks already written keep their stored width, so a netclass
   change does not reshape existing routing.
7. **Verify** — re-run ``pcb_get_length_report`` (and ``pcb_get_impedance``
   if the stackup or class changed) to confirm length, delay and the new
   dimensions.

Invariants of this chain:

- ``gap`` is **edge-to-edge**, never centre-to-centre.
- ``via_gap`` is a **lower bound, never a cap** — a station below the
  geometric minimum is widened, never squeezed.
- The impedance models are closed-form (Hammerstad-Jensen microstrip,
  embedded microstrip, IPC-2141A stripline), **not a field solver**; treat
  them as design guidance.
- Embedded differential pairs are **not modelled** and are refused — do not
  route a pair on a covered outer layer and expect a Zdiff answer.
- Out-of-range results are never extrapolated silently.
- The impedance tools never write rules (the response always carries the
  note "rules are author-controlled; this tool never writes rules"); every
  write goes through the netclass tools.

### Correcting the stackup (closed loop)

When measured board-house data differs from the design stackup, correct it
and let the same readers confirm the result:

1. **Read** — inspect ``stackup`` in ``pcb_get_length_report`` (or call
   ``read_stackup`` / ``parse_stackup``): thickness, per-copper-layer
   ``er``, and ``thickness_source``.
2. **Write** — ``set_stackup_layer(pcb_path, layer_name,
   thickness_mm=..., epsilon_r=...)``.  One existing layer per call, at
   least one field required.  Only that record's ``(thickness ...)`` /
   ``(epsilon_r ...)`` values change; every other byte is preserved and a
   real change is written atomically with a ``.bak`` backup.  To change the
   **copper layer count and layer roles** (2/4/6 presets, updating both the
   ``(layers ...)`` table and ``(setup (stackup ...))`` together), use the
   separate ``set_board_layer_count(pcb_path, layer_count, ...,
   dry_run=True)`` tool; it refuses to drop layers that still carry tracks,
   vias, pads or zones.  The two tools are complementary and non-overlapping.
   The no-op check
   is byte-level: only when the resulting file bytes are identical does the
   call report ``changed: false``, write nothing and leave the file and any
   existing ``.bak`` untouched; a numerically equal value in a different
   lexical form still rewrites and reports ``changed: true``.
   A missing sub-field is inserted inside that one record.  The layer must
   already exist exactly once: the tool never adds, removes or reorders
   layers, refuses a duplicate name as ambiguous, and refuses a board with
   no ``(stackup ...)`` block (define it in KiCad first).  ``thickness_mm >
   0`` is validated; ``epsilon_r >= 1`` is validated and accepted only on a
   dielectric record (core/prepreg), never on copper.  Any failure leaves the
   board byte-identical.
3. **Confirm** — re-call ``pcb_get_impedance`` (Z0/Zdiff change with
   ``er``/substrate thickness) and ``pcb_get_length_report`` (per-layer
   ``delay_ps = 3.3356 * length_mm * sqrt(eps_r_eff)``).  Both read
   ``parse_stackup`` fresh on each call.  Editing a dielectric thickness
   also changes the DERIVED board thickness (the sum of stackup copper and
   dielectric thicknesses); ``(general (thickness ...))`` is not touched and
   remains only the fallback when the stackup declares no thickness.

## How routing works (algorithm switch)
``pcb_route_pad_to_pad`` takes an ``algorithm`` argument; a single route
always uses exactly one algorithm.  The response echoes ``algorithm``.

Which one should you use?  The default follows the calling model:

- **Vision-capable callers** (a VLM that reads render images, or a human
  engineer looking at the render): the auto-default ``algorithm="pns"``
  drives the walkaround + shove engine with the visual loop below —
  read the board render, emit an anchor chain, iterate on the rendered
  evidence.
- **Non-vision callers** (scripts, text-only agents — no vision): the
  auto-default ``algorithm="astar"`` routes exact pad pairs with the
  grid A* planner and returns structured straight segments — no render
  loop required.
- Either caller may pass ``algorithm`` explicitly to override the
  model-based default.

- ``pns``: walkaround + shove engine (no A* grid).  The route
  walks around fixed obstacles (pads, vias, keepouts, other nets) and
  shoves movable tracks out of the way with chain propagation.  Corner
  shape is fixed: 45-degree miter corners on plain 0/45/90 segments
  (closest to KiCad's optimizer output); the engine emits no skeleton
  arcs under this mode, so a plain route reports ``arc_count`` 0.  The
  one exception is a cocircular waypoint chain (≥4 soft waypoints
  lying on one circle): the pns fast path emits the chain as a single
  covering ``(arc ...)`` node when the sweep is DRC-clear (reported in
  ``arc_count``/``arcs``).  A multi-layer ``pns`` route
  resolves the shortest start -> end layer path through ``via_pairs``
  and routes one walkaround + shove leg per layer, joined by
  through-vias DRC-validated along the direct pad-to-pad line.  Each
  leg stays straight segments — skeleton fillet arcs are linearized in
  multi-layer legs (see plan §3.3) — and via junctions stay
  straight-through connections.
- ``astar``: grid-based A* planner.  Single-layer routes run
  hierarchical grid A* (coarse pass + fine band); multi-layer routes run
  multi-layer A* with via edges.  This is the classic router behaviour and
  emits straight segments only — rounded-corner arcs are a PNS feature.
  The auto-default for text-only callers, which route pad-to-pad
  directly and read the structured result.

### Corner shape (fixed: mitered45)
Sharp 45-degree miter corners on plain 0/45/90 segments — the fewest
track nodes, closest to KiCad's optimizer output.  The pns engine emits
no skeleton arcs under mitered45: a plain route's ``arc_count`` is 0.
The single exception is a cocircular waypoint chain, which emits one
covering ``(arc ...)`` node (start/mid/end) when DRC-clear; a detour,
shove, or multi-layer leg linearizes everything back to segments
(``arc_count`` drops to 0).  The response echoes ``corner_mode``
(always ``"mitered45"``) and reports ``arc_count``/``arcs``
(start/mid/end/width/layer/net) and ``shoved`` (pushed tracks as
net/layer/width/points).

### options["via_pairs"] (layer transitions)
Each ``(from_layer, to_layer)`` pair is one allowed through-via jump,
traversable in both directions.  Default ``(("F.Cu", "B.Cu"),)``.  On a
4-layer board this default forbids landing on inner layers; pass
``(("F.Cu", "In1.Cu"), ("In1.Cu", "B.Cu"))`` to allow routing through
the inner stack instead of jumping straight F<->B.

## Visual-aided routing loop (vision-capable callers: VLM, human, or agent)
This loop is for vision-capable callers — a VLM, a human engineer, or any
agent that reads render images.  Non-vision callers (scripts, text-only
agents) already get the ``astar`` default automatically and should stick
with straight pad-to-pad calls (above); this loop buys nothing without
the render.
The vision caller reads the rendered board and makes the global
decisions (anchor chain, layers, order, accept or retry), while the
routing engine owns the precise geometry between the anchors — the same
split as interactive routing in KiCad, where the human clicks the
anchors and the engine fills in the track between them.  Do not hand
the router every track segment; hand it a route intent.

1. **See the whole board first** — call ``export_pcb_layer_image`` on the
   current board state (pad labels like ``R5.1`` are rendered) and pick
   which pads of the net to connect and in what order.
2. **Emit an anchor chain** — call ``pcb_route_pad_to_pad`` with
   ``waypoints=[pad_a, wp1, via1, pad_b]`` (the waypoint/via anchor chain),
   the working layer and width, and ``dry_run=True``.  The waypoints split
   the route into legs, and the vias land where you put them, not where
   the engine guessed.
3. **The engine routes leg by leg** — each leg is planned in order
   (skeleton → walkaround → shove), with every between-leg via checked
   against the design rules before the next leg starts.
4. **Read the rendered evidence** — the image returned is the verdict:
   green = the routed path, grey = the skeleton it attempted, red = the
   obstacles that blocked it, green dots = your anchors.  Treat the
   structured fields as caption text on the image and decide from the
   picture.
5. **Adjust, then commit** — failure feedback is image-first: see where
   the grey attempt collides with a red blocker, then change the plan at
   the decision level — move or insert waypoints, drop an anchor to
   change the via position or the leg split, switch layers or
   ``via_pairs``, reorder the chain — and re-run the loop.  Repeat until
   the render shows the route you want, then re-send the same call with
   ``dry_run=False`` to write it to the board.