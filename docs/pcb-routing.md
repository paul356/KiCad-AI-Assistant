# PCB Routing Guide

The KiCad MCP server provides a **PNS router** that connects two pads
with an obstacle-avoiding track; the default ``"shove"`` strategy
*pushes* blocking movable tracks out of the way (whole line, pad-
anchored endpoints pinned) when a detour alone cannot clear the
corridor.  It is exposed through the `pcb_route_pad_to_pad` MCP tool.

## Read-only routing review report (`pcb_review_routing`)

`pcb_review_routing(pcb_path, nets=None, include_image=False, output_dir=None, ctx=None)`
is the read-only evidence report an LLM reviews before deciding the next
step.  It aggregates DRC, ratsnest connectivity, copper-length/skew rule
findings and per-net state; it never writes the board, never creates a
`.bak`, never acquires the board/routing write lock and performs no
automatic rework.  Use the explicit editing/routing tools afterwards if the
review calls for a change.

### Parameters

| Parameter | Meaning |
| --- | --- |
| `pcb_path` | Path to the `.kicad_pcb` file.  Missing, unreadable or non-PCB input returns `{"success": False, "error": ...}`.  Pre-KiCad-10 boards are rejected with the structured `unsupported_board_format` error (`board_version`, `format_dialect`) and never reported as `clean`. |
| `nets` | Optional list of net names.  `None` or `[]` reports the whole board.  A non-empty list limits DRC entries/groups, connectivity, length/skew findings, `net_summary` and summary counts to the matched nets; unknown names are listed in `unmatched_nets` and known names still filter normally.  When the list matches no board net, `summary.filter_matched` is `false` and `clean` is `false` (empty sections, never a vacuous pass). |
| `include_image` | When `True`, a successful render returns `(json_text, Image)` (a PNG overlay).  Default `False` returns the report dict only. |
| `output_dir` | Only effective with `include_image=True`: also write the PNG as `review_routing_<board_stem>.png` in this directory and report its path in `render.output_path`.  With `include_image=False` no file is created. |
| `ctx` | MCP context (unused). |

### Data sources and attribution

* **DRC** — `kcaa.tools.drc_tools.run_drc_headless(pcb_path, severity="all",
  all_track_errors=True)` is called synchronously in a worker thread and its
  flattened violations are reused unchanged.  A DRC failure still returns a
  report: `drc.available` and `drc.success` are `false`, `drc.error` explains
  why, counts/groups are empty, the remaining blocks are still computed and
  `clean` is `false`.
* **Connectivity** — `compute_ratsnest(pcb_path)` reports unconnected pad
  pairs.  A connectivity error (for example `unsupported_board_format` from
  zero net coverage) makes `pcb_review_routing` return that error payload
  directly: top-level `success: false`, `reason`, `error`,
  `unconnected: []`, `unconnected_count: null`, `fully_routed: false` (no
  `clean`, `summary` or `connectivity` object), so it never becomes a vacuous
  `clean: true` / `fully_routed: true` result.  In a normal report
  `connectivity` carries `available` and `error`; an unavailable block has
  `available: false`, `error` explaining why, `fully_routed: null` and
  `unconnected_count: null`.  `connectivity.by_net` groups pairs per net as
  `{"count": int, "pairs": [{"from": {"ref","pad","x","y"}, "to": ...}]}`.
  DRC items in the `unconnected_items` category are tallied separately in
  `drc_unconnected_count` and `drc_unconnected_by_net` (never merged into the
  ratsnest counts).
* **Length / skew** — `compute_length_report` board scope with
  `options={"with_rules": True}` supplies per-net lengths, `length` checks and
  the `rules` summary.  When `detect_board_pairs` finds differential pairs,
  `compute_length_report(..., scope="pair")` measures pair skew and the
  board's `.kicad_dru` rules (read through `get_custom_rules_from_file`) are
  evaluated against the measured `skew_mm`.  Only checks whose verdict is
  `pass is False` become entries in `length.violations`; a board or net with
  no applicable rule produces no entry.  `kind="length"` entries identify the
  offending `net`, `kind="skew"` entries identify the `pair` (`[net_p,
  net_n]`); `detail` carries the evaluated check/pair metadata.  A length
  block has `available`, `error`, `violations`, `nets_over` (nets failing a
  length rule), `pairs_over` (pairs failing a skew rule), `evaluated_nets`
  (selected nets with at least one applicable `length` check) and
  `evaluated_pairs` (selected pairs with at least one applied skew check on a
  measured skew).

  The `rules` summary availability is checked for both board and pair scopes.
  If the `.kicad_dru` cannot be read/parsed (or a scope's `rules.available` is
  not `true`), or if `compute_length_report` / pair detection raises or
  returns a failed result, the report treats that as **unavailable**, never
  as "no rules": `length.available` is `false`, `length.error` explains the
  cause (for example `custom rules unavailable: Cannot read custom rules:
  ...`), `length.violations` is `[]`, every length/skew count is `0`, and
  `clean` / `summary.pass` are `false`.  A readable rule source with no
  applicable rule stays `length.available: true` with no violations.
* **Net summary** — `net_summary[net]` counts top-level `segment`/`arc`/
  `via` nodes on the board tree, the sorted set of layers used by those
  tracks/arcs/vias, DRC violation count and counts by type, ratsnest
  unconnected count, length/skew rule violation count and `length_mm` from
  the board length report (`null` when unrouted, pour-only, or when the
  length block is unavailable).  Net names come from the board tree's
  top-level `(net <code> "<name>")` / `(net "<name>")` declarations (empty
  names skipped) as well as pad, segment, arc, via and zone net references.
  Only non-excluded DRC findings are counted.

DRC grouping and attribution fields are stable:

* `nets` comes from `[net name]` tokens in DRC item descriptions, checked
  against the net names present in the board tree.
* `refs` comes from item `uuid` lookup in the board tree (footprint `uuid` →
  Reference; pad `uuid` → its footprint Reference); when that does not
  resolve, descriptions matching `of <ref>` or `Footprint <ref>` are used
  and checked against board references.  Unresolved nets/references stay
  empty arrays — nothing is invented.
* `position` is the violation-level `pos` when present, otherwise the first
  item coordinate, otherwise `null`.  `bbox` is the min/max box over all item
  coordinates (`null` when no item has coordinates; a single point is a
  degenerate box).
* `drc.groups` groups non-excluded violations by `(type, severity,
  category)`, sorted by that key, with each group's `violations` sorted
  deterministically by `(y, x, uuid/description)`.
* Excluded findings are not violations in this report: they appear only in
  `drc.exclusion_count` and are omitted from `drc.groups`, `by_type`,
  `by_category`, `non_copper_counts`, `total_count`, `error_count`,
  `warning_count`, all copper/non-copper counts, `net_summary`,
  `drc_unconnected_count` / `drc_unconnected_by_net`, `affected_nets` /
  `affected_refs` and `clean`.  `drc.total_count` is the number of included
  (non-excluded) findings and matches the sum of `by_category`.  Every
  reported violation carries `"excluded": false`.  Item-level `excluded`
  flags (if present on raw DRC items) are not interpreted and are not echoed
  as an item field.
* Copper classification is by DRC `type` only: `copper_violation_count`
  counts types in the module constant `COPPER_DRC_TYPES` (`clearance`,
  `copper_clearance`, `copper_edge_clearance`, `copper_sliver`,
  `hole_clearance`, `hole_to_hole`, `isolated_copper`, `pad_clearance`,
  `shorting_items`, `starved_thermal`, `track_dangling`, `track_in_pad`,
  `track_length`, `track_width`, `tracks_crossing`, `unconnected_items`,
  `via_dangling`, `via_diameter`, `via_hole_clearance`,
  `via_hole_larger_than_pad`, `via_hole_to_hole`).  Every other type
  (silkscreen, courtyard, edge, library/footprint, schematic parity, …)
  counts as non-copper and appears in `drc.non_copper_counts`.

### `clean` semantics

`clean` (also echoed as `summary.pass`) is `true` only when the filter
matched (or no filter was requested), DRC succeeded, the length/rule source
is available (`length.available is true`), and the filtered report contains
zero included DRC violations, zero ratsnest unconnected pads and zero
length/skew violations.  It is always `false` when DRC is unavailable,
`length.available` is `false` (for example a corrupt/unreadable `.kicad_dru`
or a failed length report), or a non-empty `nets` filter matched nothing
(`summary.filter_matched: false`).  On a clean board the problem collections
are empty while all keys remain present (`drc.groups: []`, `drc.by_type: {}`,
`drc.non_copper_counts: {}`, `connectivity.by_net: {}`,
`length.violations: []`, `summary.affected_nets: []`,
`summary.affected_refs: []`, ...).

### Returned schema (success)

| Field | Description |
| --- | --- |
| `success` | `true` on a reported board. |
| `pcb_path` | The requested board path. |
| `nets_filter` | `null` for whole-board reports (`nets=None` or `nets=[]`), else the matched requested nets (possibly `[]` when nothing matched). |
| `unmatched_nets` | Requested names not found on the board. |
| `clean` | See above. |
| `summary` | `clean`, `pass`, `filter_matched`, `drc_available`, `drc_violation_count`, `drc_error_count`, `drc_warning_count`, `copper_violation_count`, `non_copper_violation_count`, `unconnected_count`, `unconnected_net_count`, `length_violation_count`, `skew_violation_count`, `affected_nets`, `affected_refs`.  `filter_matched` is `true` for whole-board reports and when at least one requested net exists on the board, `false` when a non-empty filter matched nothing.  All counts exclude excluded findings; `affected_nets`/`affected_refs` are the sorted unions of filtered non-excluded DRC, ratsnest and length/skew involvement. |
| `drc` | `available`, `success`, `error`, `kicad_version`, `total_count`, `error_count`, `warning_count`, `exclusion_count`, `by_type`, `by_category` (`violations`, `unconnected_items`, `schematic_parity`), `non_copper_counts`, `groups` (`{type, severity, category, count, violations}`).  `total_count` and all buckets count included (non-excluded) findings only; `exclusion_count` counts excluded findings.  Each violation object includes `excluded` (always `false` for reported violations). |
| `connectivity` | `available`, `error`, `fully_routed`, `unconnected_count`, `by_net`, `drc_unconnected_count`, `drc_unconnected_by_net`.  `available: false` with an explanatory `error` and `fully_routed`/`unconnected_count` `null` when connectivity is unavailable. |
| `length` | `available`, `error`, `violations` (`{kind, net, pair, rule, actual, limit, detail}`), `nets_over`, `pairs_over`, `evaluated_nets`, `evaluated_pairs`.  `available: false` with an explanatory `error` when the board/pair length report fails or the `.kicad_dru`/rules summary is unavailable; violations/counts are then empty/0 and `clean` is `false`. |
| `net_summary` | Per net: `segments`, `arcs`, `vias`, `layers`, `drc_violation_count`, `drc_by_type`, `unconnected_count`, `length_violations`, `length_mm`. |
| `render` | `rendered`, `output_path`, `reason`.  With `include_image=False` this is always `{"rendered": False, "output_path": None, "reason": None}` and no file is written. |

### Optional overlay image

With `include_image=True` the renderer reuses the board renderer (same
palette and `render_locked` serialization, no board lock) and draws DRC
positions/boxes (red = error, amber = warning), unconnected ratsnest
endpoints/lines (green), and locatable length/skew net pad centroids
(magenta = length, purple = skew).  On success the tool returns
`(json.dumps(report), Image)`; `render.rendered` is `true`.  A render
exception returns the report dict with `render.rendered=False`,
`render.output_path=None` and `render.reason` set, without failing the
review.  The PNG is only written on disk when `output_dir` is supplied.

## Reference route-plan-to-DRC baseline (issue #499)

`tests/integration/test_sch_to_pcb_workflow.py` runs the real batch plan /
execute pair with `track_width_mm=0.25` and `clearance_mm=0.2` on a
deterministic 14-footprint reference board.  A reviewed single-net selection
(`EN`) plans assigned=1/unassigned=0 and executes written=1/failed=0.  The
full multi-net batch (`assigned=23`, `unrouted=0`) executes all 23 planned
subnets with real PNS/via-aware guided routing (`failed=0`, remaining=[]),
then `run_drc_check` reports 0 errors / 0 warnings and `pcb_review_routing`
is clean with zero unconnected pads.  The fixture also preserves the
explicit fallback path: after the reviewed single-net `EN` route it completes
the remaining 22 explicit netlist/MST links with real
`pcb_route_pad_to_pad` calls (PNS first, A* fallback; 21 PNS + 1 A*).
`allow_same_net_contact=True` is used only for intentional same-net
connections; no thresholds are relaxed.  The agent owns the link order and
repair decisions, saves a checkpoint after each reviewed round, and must not
call a failed batch clean.  See `docs/pcb-workflow.md` for the full sequence,
evidence table, negative control and gap links.

## Coarse route plan and agent-guided detail routing

Batch routing follows an explicit agent-owned loop:

> **coarse intent plan → feasibility preflight → LLM adjustment → detail execute → selective replan/rollback → independent DRC review**

The engine stays deterministic.  There is no automatic DRC→rework loop and
no internal automatic re-negotiation, corridor retry or rework in the
detail executor; the agent reviews the coarse route intent, chooses
nets/order or skips subnets, supplies explicit waypoint overrides where
needed, executes the selected subset, and reviews DRC separately with
`run_drc_check`.  Manual single-net primitives (`pcb_route_pad_to_pad`,
`pcb_route_points`) remain available: they accept an optional explicit
`clearance` floor/fallback (default `None` preserves design-rule-only
behavior; see below) and resolve and enforce effective board-edge clearance
(project rule or default 0.5 mm).  `pcb_route_diff_pair` keeps its pair-gap
contract unchanged: it remains outside #560's Stage-C edge enforcement
(envelope-only corridor and project edge clearance on paired vias only; see
the manual/diff-pair scope note below).

The default contract is **net/subnet-level soft intent**: the plan reports
ordered coarse region corridors, the corridor's layer sequence and a via
budget (one planned transition per corridor layer change).  Stage C lets
PNS own the actual path geometry, local detours around obstacles, tolerance
of waypoint gates and micro-shift of the via site within its tolerance.
The soft corridor keeps the planned layer transitions fixed; PNS choosing
additional layer transitions or extra vias beyond the planned budget remains
out of scope.
Dense per-node anchor chains are an explicit debug/opt-in view only.

**Board format policy (KiCad 10 only):** the routing entry points
(`pcb_route_plan`, `pcb_route_preflight`, `pcb_route_replan`,
`pcb_route_execute`) and the shared query/zone tools (`list_nets`,
`get_ratsnest`, `list_zones`, `add_zone`, `delete_zone`) reject pre-KiCad-10
boards early.  Detection is read-only and covers a board version below
`20251028`, numbered net references (`(net <id> ...)` in pads/footprints/nets),
and board/object-level `(tstamp ...)` ids outside footprints (zone tstamps use
`zone_tstamp_id`), even when the version header claims KiCad 10.  Legacy
`(tstamp ...)` tokens local to a footprint (for example from an allowed old
`.kicad_mod` seed) are not board-dialect markers and are ignored.
Rejected calls return `{"success": false, "reason": "unsupported_board_format",
"board_version", "format_dialect", "detected_dialects", "error", "suggestion"}`
and never parse the old dialect into an empty `all_routed`/`fully_routed`
success or write the board, `.bak` or a checkpoint.  A board with pads/nets
whose net extraction yields zero nets fails explicitly for the same reason.
`list_zones` omits zones lacking a valid stable `(uuid "...")` id (never
returns `uuid: ""`); `delete_zone` rejects empty/whitespace ids
(`invalid_argument`), duplicate/ambiguous ids (`ambiguous_zone_uuid`) and
unknown ids (`not_found`) without modifying the board or creating a backup.
`pcb_route_execute` on a zero-subnet plan writes nothing and creates no
checkpoint (`checkpoint_id: null`).

### Stage A/B: `pcb_route_plan`

`pcb_route_plan` is read-only: it builds the per-layer congestion map
(Stage A), decomposes each selected net into two-pin subnets and negotiates
a coarse region guide per subnet (Stage B).  It writes nothing — the board
bytes and mtime are unchanged and no `.bak` is created.

```python
plan = await pcb_route_plan(
    pcb_path="/path/to/board.kicad_pcb",
    nets=None,              # every net with >= 2 pads; or explicit names
    options={
        "track_width_mm": 0.25,   # required
        "clearance_mm": 0.2,      # required
        "edge_clearance_mm": 0.5, # optional; max with project rule
        "pitch_mm": 1.0,
        "max_iterations": 10,        # default 10 (was 30 in P0)
        "stagnation_patience": 4,    # stop after 4 non-improving iterations
    },
    include_congestion_map=False,   # opt-in raw Stage-A payload
    include_detailed_guide=False,   # opt-in dense legacy anchors/vias
    max_hotspots=5,
)
```

Required `options`: `track_width_mm` and `clearance_mm`.  Both are also
propagated into every Stage-C `RouteRequest` built by
`pcb_route_preflight` and `pcb_route_execute`
(`width=options["track_width_mm"]`, `clearance=options["clearance_mm"]`),
including default soft-corridor execution, explicit-waypoint overrides,
selectors and replanned plans.  Effective clearance precedence is strict:

* project design rules resolvable and explicit clearance given:
  `max(project_clearance, explicit_clearance)` — never smaller than either
  source;
* project design rules unavailable (no `.kicad_pro` or no design-rules
  section, e.g. a reference `.kicad_pcb` copied without its project) and
  explicit clearance given: use the explicit clearance directly;
* explicit clearance absent: preserve the design-rule lookup and fail
  loudly with an actionable error if rules are unavailable (the message
  names `clearance=` on the manual tools, `options.clearance_mm` when
  creating a plan with `pcb_route_plan`, and `RouteRequest.clearance`);
* malformed/corrupt `.kicad_pro` (unreadable/non-UTF-8, invalid JSON,
  explicit `null` or non-object `board`/`design_settings`/`rules`, or
  non-numeric values for known numeric design rules such as `min_clearance`
  or `min_copper_edge_clearance`): still fail loudly instead of falling
  back.  Sections that are simply absent remain the legitimate
  explicit-clearance fallback.

Manual routing primitives `pcb_route_pad_to_pad` and `pcb_route_points`
accept an optional top-level `clearance: float | None = None` propagated
to `RouteRequest.clearance`.  `None` (default) preserves the existing
design-rule-only lookup and the actionable `Cannot determine clearance`
error when rules are missing.  Precedence is strict: with resolvable
project design rules the effective clearance is
`max(project_clearance, explicit_clearance)` (never smaller than either);
when project rules are unavailable (no `.kicad_pro` or no design-rules
section, e.g. a reference board copied without its project) the explicit
value is used directly; a malformed/corrupt `.kicad_pro` still fails
loudly (never silently bypassed).  Clearance stays a floor/fallback, not
an unrestrained knob; via sizing, corner shape and shove behavior are
unchanged.  MCP schema validation rejects booleans and strings (for
example `true` or `"0.2"`) before the handler with an MCP validation error
(`ToolError`), not the structured error payload.  Admitted numeric values
such as `0` or negative numbers reach the handler and return the
structured `{"error": "clearance must be a positive finite number, got
..."}` before any board lock/lookup/write, leaving the board
byte-identical with no `.bak`/checkpoint.  Direct calls bypass MCP schema
validation and return that structured error for all invalid values
(booleans, `<= 0`, NaN/inf, non-number/string); standard JSON cannot
represent NaN/inf (the FastMCP client sends `null`).  The error message
names the MCP parameters: `clearance=` on `pcb_route_pad_to_pad`/
`pcb_route_points`, `options.clearance_mm` when creating a plan with
`pcb_route_plan` (`pcb_route_preflight`/`pcb_route_execute` use the plan's
stored options, and `pcb_route_replan` cannot change Stage-A options), and
`RouteRequest.clearance` for direct router use.  `pcb_route_diff_pair`
stays unchanged: its `gap`/`via_gap` are coupled pair spacing, not board
clearance, and board clearance still comes only from project design
rules, so no-project boards remain unsupported for pair routing (see the
differential-pair section).

The optional plan option `edge_clearance_mm` (finite non-negative
non-boolean; default absent) controls board-edge copper clearance.  Its
effective value is reported as `edge_clearance_mm` in the plan top level
and summary, in each `pcb_route_preflight`/`pcb_route_execute` result and
top level, and in each `RouteResult`.  Precedence is strictly monotonic:

* project `copper_edge_clearance` (`min_copper_edge_clearance`) and
  explicit `edge_clearance_mm` both available:
  `max(project_edge, explicit_edge)` — explicit can never weaken the
  project rule;
* project rule only: the project value;
* project rules unavailable (no `.kicad_pro` or no rules section): the
  explicit value when given, otherwise KiCad's default **0.5 mm**;
* malformed `.kicad_pro` still fails loudly.

Stage-C `RouteRequest.edge_clearance` carries the effective rule into PNS
and A*: segments, arcs and branch/waypoint junctions keep their copper
edge (`width / 2 + edge_clearance`) inside the Edge.Cuts outline (or bbox
when the outline is open/absent), and outline cutouts/opening loops are
subtracted with the same inset.  Endpoint pad rectangles that straddle the
edge keep their existing pad-zone exemption (expanded by the edge
clearance).  The final `_check_segments_in_board` / `_check_vias_in_board`
post-check independently enforces the rule, and `check_vias` uses
`max(project_edge, edge_clearance_mm)` for the via's copper edge
(`diameter / 2 + edge_clearance`) against the true outline and cutouts.
Board-edge failures return structured classification
(`failure_category: "board_edge"`, `failure_group: "clearance_violation"`,
`failure_kind: "board-edge"`, `constraint: "board_edge"`) and preflight/
execute write no violating copper or perform an automatic retry/rework.

Manual primitive scope (`pcb_route_pad_to_pad`, `pcb_route_points`):
these keep `RouteRequest.clearance=None` by default (copper clearance
stays design-rule-only unless the optional explicit `clearance` above is
supplied), and they route through `auto_route_pair`, so they resolve and
enforce effective board-edge copper clearance: project
`copper_edge_clearance` when rules resolve, otherwise KiCad's default
0.5 mm, with malformed `.kicad_pro` failing loudly.  `pcb_route_points`
uses the same rule as `pcb_route_pad_to_pad`.  **Out-of-scope
limitation:** `pcb_route_diff_pair` remains outside #560's Stage-C
enforcement — its corridor tracks are confined only by the pair envelope
against the board outline (no additional project/default edge clearance),
and paired-via validation uses project `copper_edge_clearance` only
(no 0.5 mm fallback or explicit edge rule).  Use
`pcb_route_pad_to_pad`/`pcb_route_points` or Stage-C plan/execute when
strict board-edge clearance is required; paired trace/via edge clearance
is a follow-up.

Optional board-stable Stage A/B
knobs: `pitch_mm`, `via_diameter_mm`,
`via_penalty_mm`, `history_growth`, `max_iterations`,
`stagnation_patience`, `pres_fac_init`, `pres_fac_mult` and
`pres_fac_cap`.  `max_iterations` defaults to **10** and
`stagnation_patience` to **4** (positive integers; bools/<=0 are
rejected).  The negotiation loop stops on convergence (overflow 0 and,
when region-conflict negotiation is active, zero region conflicts), on
`max_iterations`, or early after `stagnation_patience` consecutive
completed iterations with no strict decrease in `total_overflow` after
the first iteration; convergence takes precedence and the loop never
stops before the first iteration.  Unknown keys or invalid values return
`{"error": ...}`.  `include_congestion_map` and `include_detailed_guide`
are strict JSON booleans: only `true`/`false` are accepted; strings such
as `"yes"`/`"true"`/`"false"`/`"1"`, ints `1`/`0`, floats, `null` and
lists are rejected at the MCP schema boundary before planning (no plan is
stored and the board is untouched), and direct tool calls return
`{"error": "include_... must be a JSON boolean (true/false); ..."}`.
No new dependencies and no `kicad-cli` are required.

**Subnet identity, pad resolution and uniqueness (#553).**  A plan entry's
`subnet_id` is `<net>:<from_ref>.<from_pad>-><to_ref>.<to_pad>`.  A logical
pin is one `(footprint, pad_number)` pair.  Deduplication is scoped to one
footprint and consumes a candidate only after it has a net, a valid center
and copper on at least one board copper layer.  Empty/whitespace net names
(`(net "")`, e.g. netless NPTH mounting-hole pads) are parsed as netless
for plan scope, pad decomposition, reference connectivity and net
selection; they never produce plan entries.  Their physical pad/drill
obstacles remain in the world model but carry `net=None` and are not
matched or filtered by a net filter, so they still block foreign-net
routing.  An explicit `nets` filter must name a real non-empty net:
`nets=[""]` (or another unknown/blank name) is rejected with the existing
unknown-net error and no plan is created.  Footprints that declare
several pads with the same number (mounting-hole thermal pads, connector
shield pads, edge-connector fingers) collapse to the first valid same-net
pad *instance*: a netless or malformed first pad never shadows a later
connected pad, and the representative's center and layers come from that
exact instance.  Stage C's center/size/rotation/net/raw-node and candidate
lookups accept the requested net and apply net preference across all
same-name pads *before* layer filtering; malformed pads without a
resolvable center are skipped consistently, so Stage B and Stage C resolve
the same physical pad and Stage B never emits a degenerate self-pair
(`net:X.Y->X.Y`) or duplicate `subnet_id`.  A net whose pads collapse to
one logical pin (for example a shield net containing only repeated pad `6`
instances) is not a multi-pad net and is not planned; distinct pad numbers
and normal nets are unaffected.  `summary.assigned` /
`summary.unassigned` and per-net `subnets` / `pads` count these unique
logical subnets and pins honestly.

Same-number pads in one footprint assigned to different nets (KiCad's
duplicate-pad-number jumper pattern) are not disambiguated end-to-end:
the present `(ref, pad)` endpoint contract cannot identify two instances,
so planning fails explicitly instead of silently dropping a net or
reporting `all_routed: true` with missing pads.  Reference tracking covers
every footprint carrying a non-empty reference, including padless
footprints: a duplicate reference is rejected when any member of the
duplicate group has a net-connected pad, while all-netless duplicate groups
remain allowed.  Missing or empty references are rejected when a footprint
has net-connected pads.  `pcb_route_plan` returns
`success: false`, an actionable `error`, structured `validation_errors`,
and no plan (board untouched):

* `reason: "conflicting_duplicate_pad_numbers"` with `conflicts`
  (`[{"ref", "pad", "nets"}]`) and `conflict_count` when one footprint's
  same-number pads carry different nets.
* `reason: "ambiguous_footprint_reference"` with
  `footprint_reference_errors` (`code` `missing_reference`,
  `empty_reference` or `duplicate_reference`; `reference`; footprint
  index/indices) and `footprint_reference_error_count` when endpoint
  identity would be ambiguous.

Duplicate `subnet_id` entries are rejected by a shared validator before
any dict conversion: `pcb_route_plan` returns `success: false`,
`reason: "duplicate_subnet_id"`, an actionable `error`,
`validation_errors` (`code: "duplicate_subnet_id"`, `subnet_id`, `count`,
`message`), `duplicate_subnet_ids`, `duplicate_subnet_id_counts` and
`duplicate_entry_count`, and creates no plan (board untouched).  Malformed
raw assignment entries (and any unexpected structural rebuild failure)
return `success: false`, `reason: "invalid_plan_entry"`, structured
`validation_errors` with section/index/issues, and no plan instead of a
raw exception.

The result carries an opaque `plan_id` bound to the board file fingerprint,
the validated options and the current assignment state, plus a concise
self-contained LLM-readable report.  Default (`detail: "soft"`):

* Top level: `success`, `plan_id`, `pcb_path`, `net_selection`, `options`,
  `detail`, `summary`, `nets`, `subnets`, `unrouted`.  The raw Stage-A
  `congestion_map` is omitted unless `include_congestion_map=True`.
* `summary`: `iterations`, `converged`, `stopped_reason` (`converged` /
  `max_iterations` / `stagnant`), `overflow_trend` (one total overflow
  per completed iteration; empty when there are no subnets),
  `iteration_history` (`iteration`, `total_overflow`, `pres_fac`,
  `subnets_done`, `subnets_total`), `max_iterations`,
  `stagnation_patience`, effective `options`, `total_overflow`, `assigned` /
  `unassigned` counts, `all_routed`, selected `nets`, grid `pitch_mm` /
  `origin_mm` / `layers`, `routing_order` (subnet ids ordered by routing
  priority) and `hotspots`.  `summary.hotspots` is capped at
  `max_hotspots`; each hotspot is one overflow edge with `layer`, region
  grid coordinates `region.a` / `region.b`, millimetre midpoint `mm`,
  `overflow`, `usage`, `capacity`, `affected_nets` (nets whose corridor
  traverses that edge or whose pad sits in the cell), `pads` (nearby pads
  with `ref`/`pad`/`net`/`mm`/`layers`) and `nearby_refs`.  Per-net and
  per-unrouted `hotspots` include all matching overflow edges and are not
  truncated by `max_hotspots`.
* `nets`: one coarse intent per selected net with `status`, `priority`,
  `difficulty`, `estimated_cost`, `allowed_layers` (ordered board-stack
  union of planned corridor layers), `preferred_layers` (corridor
  traversal order), `via_budget` (sum of planned corridor layer
  transitions), `via_preference` (`"minimize"`), `subnets` ids, `pads`,
  `topology` (`edges` with endpoints and `steiner_points` for the coarse
  tree), per-subnet `corridors` and net-scoped `hotspots`; unrouted nets
  also carry their `unrouted` reasons/pads/actions.
* `subnets`: one soft intent per assigned subnet with `subnet_id`, `net`,
  `from` / `to` (`ref.pad`, or a synthetic Steiner branch point with
  `xy`), `status` (`"planned"`), `steiner_branch`, `priority`,
  `difficulty`, `estimated_cost`, `corridor` (ordered coarse regions
  `{"layer", "col", "row"}` on `pitch_mm`/`origin_mm`, plus
  `soft_margin_mm`), `allowed_layers` (ordered board-stack subset covered
  by the corridor; Stage C rejects routes using any other layer),
  `preferred_layers` (corridor traversal order), `via_budget` (number of
  planned corridor layer transitions; the soft corridor fixes the sequence)
  and `via_preference`.
* `unrouted`: one entry per unassigned subnet with `subnet_id`, `net`,
  `from` / `to`, the same soft intent fields (empty `corridor` /
  `allowed_layers` / `preferred_layers` and `via_budget: 0`), a structured
  `reason`, machine-readable `reason_code` (`no_region`, `pad_isolated`,
  `steiner_branch_incomplete`, `no_path` or `unrouted`), endpoint `pads`,
  `nearby_pads`, `nearby_refs`, linked `hotspots` (all matching overflow
  edges), a specific `failure_category`, normalized `failure_group`,
  `suggested_action` and `failure_context` (`nets`, `pads`, `refs`,
  `hotspots`).

The default report **does not contain** dense per-node anchor chains,
`layer_sequence`, `via_points` or legacy `cost`.  Pass
`include_detailed_guide=True` to opt into the legacy/debug view
(`detail: "full"`): every subnet/unrouted entry additionally carries
millimetre `anchors` (`waypoint` entries with `pos`, `layer`, `tol_mm =
pitch/4` and via entries with `pos`, `from_layer`/`to_layer`, `tol_mm =
pitch/4`), `layer_sequence`, `via_points` and `cost` alongside the soft
intent fields.  These legacy anchors remain accepted directly as
`pcb_route_execute` `waypoints` overrides.

The report is deterministic and read-only:

* `estimated_cost` is the Stage-B negotiated guide cost (demand/congestion
  weighted); `difficulty = round(estimated_cost / steps, 6)` where
  `steps = max(1, (len(path) - 1) + len(vias))`; `priority` is the 1-based
  rank ordered by `(-difficulty, -estimated_cost, subnet_id)` across
  planned subnets (`summary.routing_order` lists the same order).
  Unrouted entries use `null` for those three fields.
* Ordering of `nets`, `subnets`, `unrouted`, hotspots, pads and refs is
  stable and derived from sorted keys; the input order of `nets` does not
  affect the report.  No timestamps or random values appear in the report.
* Iteration control is deterministic and read-only: small-budget
  `plan -> review -> adjust -> plan` loops work by calling
  `pcb_route_plan` again with adjusted `max_iterations` /
  `stagnation_patience` (or other options), and `pcb_route_replan` can
  adjust Stage-B negotiation options
  for remaining subnets without writing the board.  Every plan entry has a
  unique `subnet_id`: duplicate logical pins are collapsed before
  decomposition (no self-pair subnets) and duplicate IDs are a structured
  validation error rather than silently collapsed.  Structural Stage-A
  options (`pitch_mm`, `track_width_mm`, `clearance_mm`, `via_diameter_mm`)
  require a fresh `pcb_route_plan` instead of a partial replan.
* Failure taxonomy: planning `unrouted` entries and execution/preflight
  failures carry both a specific `failure_category` and, when evidence
  supports a geometric/routing cause, a normalized `failure_group` in one
  of six classes: `pad_escape_blocked`, `planner_region_graph_gap`,
  `obstacle_blocked`, `clearance_violation`, `layer_via_restriction`,
  `corridor_exhausted`.  Board-edge constraints use
  `failure_category: "board_edge"` with group `clearance_violation` and
  `constraint: "board_edge"`; `board_edge` classifies Edge.Cuts/edge
  clearance/board-outline evidence before generic clearance or layer/via
  heuristics.  Existing specific execution categories are
  preserved (`outside_corridor` -> `corridor_exhausted`;
  `layer_not_allowed`, `via_budget_exceeded`, `via_site_unavailable`,
  `via_transition_not_allowed`, `via_violation` ->
  `layer_via_restriction`; `waypoint_violation` -> `corridor_exhausted`);
  unknown planning/route failures fall back to `planning_unrouted` /
  `route_failure`.  Operational/non-geometric outcomes (`postcheck_failed`,
  `write_failed`, `external_conflict`, `invalid_plan_entry`, the atomic
  Steiner-group refusals `steiner_branch_partial_selection`,
  `steiner_branch_mixed_executed` and `steiner_branch_aborted`, and
  cancelled/rolled-back entries reported as `cancelled`) keep
  `failure_group: null` with operational suggested actions instead of
  fabricating a geometry cause.  `invalid_plan_entry` is reported per
  affected subnet when a route plan entry is malformed or incomplete;
  preflight and execute never leak a raw `IndexError`/`KeyError`/traceback
  or abort selected sibling subnets.  Unexpected router exceptions are
  likewise converted to structured per-subnet `route-failure` records with
  `failure_kind: "internal-error"`.  Every actionable record links
  `hotspots` plus `failure_context` with affected `nets`/`pads`/`refs` and
  carries an actionable `suggested_action`.

Stage B also negotiates **region occupancy**: different nets are pushed out of
shared interior region cells on the same layer while same-net subnets may
still share a cell, because same-net copper is electrically common.  Endpoint
cells (the first and last region nodes of a subnet guide) do not create a
conflict when different nets only meet there, because pads of different nets
can legitimately share a region cell; endpoint cells still count as occupied
when another net tries to traverse them as an interior cell.  This keeps
corridors of different nets separated when Stage C commits subnets one at a
time without an internal renegotiation loop.  `summary.converged` is true
when the last iteration had `total_overflow == 0` and, when region-conflict
negotiation is enabled, no different-net shared cell has an interior
traversal (endpoint-only coexistence is allowed); `summary.stopped_reason`
is `converged` only in that case, otherwise `max_iterations` or `stagnant`
as reported by `assign_subnets`.  The edge-overflow report
fields are unchanged; the plan can still use vias/B.Cu when avoiding a
region conflict is cheaper.  The internal `run_pcb_route_batch` helper used
by evaluation glue enables the same region-conflict negotiation as
`pcb_route_plan`.

Multi-pin nets are decomposed into two-pin subnets by a capacity-aware
rectilinear Steiner tree before assignment: an exact Hanan-grid search for
nets of up to four pads, a bounded Hanan-grid Prim heuristic above that,
with a Kruskal-MST fallback whenever the Steiner tree is not cheaper (so the
decomposition never costs more than the old MST-only one).  Steiner branch
points are internal synthetic pads: a plan entry may therefore show a
subnet endpoint whose `ref` is the reserved `#steiner` name, with its
position in `xy` (and `pad` as `x,y`).  A branch point is a single-layer
object: the decomposition picks one copper layer for it, so every incident
leg lands on that layer and the junction needs no via (a leg from a real pad
on another layer may still take a via en route).  Stage C feeds the
coordinate to the PNS router as a virtual endpoint, so each leg starts or
ends exactly at the branch point and the written copper meets there as a
real junction; real-pad endpoints keep the normal pad lookup.

Synthetic Steiner legs are planned **all-or-nothing per connected branch
group**: if any leg incident to a synthetic branch point is unrouted, every
sibling leg in that connected synthetic group is withheld and reported as
unrouted with `reason_code="steiner_branch_incomplete"` and a reason naming
the branch coordinate, the failed leg(s) and the fact that siblings were
withheld.  The group's negotiated path usage is removed before overflow
reporting and no partial/dangling branch is writable by
`pcb_route_execute` (the entries have no guide and execute returns
`status: "unrouted"` without calling the router, even when explicit
waypoint overrides are supplied).  This matches the internal-branch
invariant: a synthetic junction is written only with all of its legs,
never as a dangling stub.

Complete shared-root Steiner branch groups are valid branch topology:
sibling legs that launch from the same synthetic `#steiner` root on the
same net/layer may share an initial trunk before diverging.  Execution
trims/deduplicates that shared-prefix copper from the later sibling legs
so the trunk is written exactly once while preserving coverage from the
root to every pad and the per-leg result contract; only overlap along the
shared initial prefix from a common root is allowed.  Trimming matches
straight segments and arcs on the same net/layer/width and identical
same-net vias (same position, diameter, drill and layer set) anywhere along
the trimmed prefix; later-leg `via_sites` and `layers_used` metadata are
recomputed to describe only the retained copper.  A group leg that has no
usable copper left after dropping zero-length/sub-tolerance geometry is
rejected atomically (`steiner_branch_aborted` /
`steiner-branch-empty-leg`), even if existing same-net copper already
connects its endpoints.  Residual positive-length collinear same-net track/arc
overlap (self-overlap or doubling-back within one leg, overlap between
legs after they diverge, duplicated full legs, injected duplicate copper,
or overlap with pre-existing base copper) and duplicate identical same-net
vias remain rejected, as do foreign-net clearance collisions.  Zero-length
point contacts such as perpendicular same-net crossings or T-junctions are
not rejected by this overlap audit, and there is no blanket same-net skip
(#567).

### Region-graph pad access (through-hole and large SMD pads)

Stage B looks up each pad's access nodes from its footprint copper, not
only from the single region cell containing the pad centre.  A pad whose
clearance-buffered obstacle covers every boundary of its centre cell
(common for large SMD pads and THT connector pads sitting on a 1 mm grid
line) leaves that cell node with zero capacity on every incident edge and
no legal via site; the pad's own copper still crosses into neighbouring
cells, so every existing region cell overlapped by the pad copper becomes
an access node for that pad on its copper layers.  Synthetic Steiner
points likewise fall back to the closed cell neighbourhood of their
coordinate when their floor cell is isolated.  A genuinely sealed pad or
disconnected source/target pair is still reported unrouted with a precise
reason instead of a generic path failure:

| `reason_code` | Meaning / agent action |
| --- | --- |
| `no_region` | Pad centre lies outside every region cell of the board grid; move it onto the board grid or clear the outline/hole around it. |
| `pad_isolated` | Every region cell touched by the pad is blocked from exiting by copper/keepout and no legal via site remains; clear copper/keepout around that pad or route manually. |
| `steiner_branch_incomplete` | At least one leg of a synthetic Steiner branch group is unroutable; all sibling legs are withheld to avoid a dangling partial branch. Clear the failed leg's blockage or route those pads manually, then replan. |
| `no_path` | Source and target region cells are in separate positive-capacity components (blocked by copper/keepout/board outline); clear/move blocking copper/footprints, adjust the corridor or route manually. |
| `unrouted` | Fallback for an assignment failure without a more specific classification. |

Deterministic THT/Steiner regression fixture (`tht_steiner`, derived from
the in-repository routing fixture):

| Net (subnets) | Before fix | After fix | Notes |
| --- | --- | --- | --- |
| `THT_A` (1) | 0/1 planned | 1/1 planned | THT connector pad on a grid-line corner; centre cell was isolated by its own clearance body. |
| `THT_B` (1) | 0/1 planned | 1/1 planned | Same THT pad-isolation pattern. |
| `TREE` (3) | 2/3 planned (partial Steiner branch) | 3/3 planned | 3-pad T net with a THT leg; all sibling legs now planned together. |
| `SEALEDTREE` (3) | 2/3 planned (partial Steiner branch) | 0/3 planned, 3/3 `steiner_branch_incomplete` | One pad sealed by a four-layer keepout; group withheld all-or-nothing, zero dangling copper written on execute. |
| **Total** | **4/8 planned** | **5/8 planned** (5/5 routable subnets: `THT_A` 1/1, `THT_B` 1/1, `TREE` 3/3; `SEALEDTREE` 0/3 withheld) | No partial Steiner branch remains; r5-style J2 THT legs / TH1_SENSE Steiner pattern is covered by the same fixture geometry. |

### Stage C: `pcb_route_execute`

`pcb_route_execute` runs Stage C only for a selected subset of the plan:

```python
result = await pcb_route_execute(
    plan_id=plan["plan_id"],
    pcb_path="/path/to/board.kicad_pcb",
    selector={"nets": ["VCC"]},          # optional net/subnet subset
    overrides={                          # optional, keyed by subnet_id
        "<subnet_id>": {
            "waypoints": [               # optional explicit anchor chain
                {"kind": "waypoint", "pos": [30.5, 30.5], "tol_mm": 0.25},
                {"kind": "via", "pos": [40.5, 30.5], "to_layer": "B.Cu"},
            ],
            "layer_hint": "F.Cu",        # only with explicit waypoints
            "via_pairs": [["F.Cu", "B.Cu"]],  # restrict transitions
        },
        # {"skip": True} skips a subnet
    },
)
```

* `selector` restricts execution by `nets` and/or `subnet_ids`
  (intersection when both are given); unknown names/ids or an empty match
  is rejected.  With `None`, every plan subnet is selected in canonical
  order.
* **Default execution uses the soft corridor** from the plan registry
  (matched by `plan_id` + `pcb_path`, independent of whether the plan
  report was requested with detailed or soft detail).  The corridor's
  ordered regions are translated by the PNS router into sparse waypoint
  gates (corners and roughly every 3 mm along straight runs) plus one
  required via gate per corridor layer change.  PNS owns the actual path
  geometry, local detours around obstacles, waypoint-gate tolerance and
  micro-shift of the via site within the gate tolerance (default
  `max(1.5 * pitch, 0.75)` mm).  The corridor fixes the layer sequence and
  via count (`via_budget` = planned transitions); alternative layer
  transitions / extra vias beyond the corridor plan remain out of scope.
  Missed waypoint gates are informational and skipped, but via gates are
  mandatory layer transitions: if no DRC-clean site exists within tolerance
  (or `via_pairs` excludes a required transition), the subnet returns
  `route-failure` with an actionable `failure_category`
  (`via_site_unavailable` or `via_transition_not_allowed`) and
  `suggested_action`, and writes no copper.  PNS still gives the plan
  meaningful guidance: route copper must stay inside the corridor tube
  (corridor cells buffered by `soft_margin_mm`, one grid pitch by default),
  use only `allowed_layers` (the corridor layer set), and respect
  `via_budget`; local detours around obstacles inside the tube are
  accepted.  The route is executed once per subnet or complete synthetic
  Steiner branch group — there is no automatic re-negotiation, corridor
  retry or rework loop.
* `overrides` is keyed by `subnet_id` from the plan report.  `skip: true`
  skips the subnet.  Supplying `waypoints` (same anchor schema as
  `pcb_route_pad_to_pad`; via entries carry layer transitions) replaces
  the soft corridor for that subnet with the explicit anchor-chain
  contract: report `subnets[].anchors` entries from an
  `include_detailed_guide=True` plan can be passed back directly (their
  informational `layer` / `from_layer` keys are accepted and ignored),
  waypoint violations fail that subnet, and the soft corridor tube check
  is not applied.  `layer_hint` is honored only together with explicit
  `waypoints`; supplying it alone with the default soft corridor returns
  `invalid_argument` because the corridor fixes the layer sequence.
  `via_pairs` with the default soft corridor can only restrict which
  corridor transitions are allowed; it does not rewrite the corridor layer
  sequence, and omitting a required transition fails with
  `via_transition_not_allowed`.  Unknown override keys, unknown subnet ids,
  unknown anchor kinds and invalid values return
  `{"error", "reason": "invalid_argument", ...}` without writing.
* Under the soft corridor contract, route failures are reported per subnet
  with structured evidence and actionable direction (`failure_category`,
  `failure_group`, `suggested_action`, `failure_context` with linked
  `nets`/`pads`/`refs`/`hotspots`) alongside the existing `status` /
  `reason`:
  * `corridor-violation` with `outside_point` (centreline left the
    corridor tube; category `outside_corridor`, group
    `corridor_exhausted`), `disallowed_layers` (used a layer outside the
    corridor's `allowed_layers`; category `layer_not_allowed`, group
    `layer_via_restriction`), or `via_count` / `via_budget` (exceeded
    the planned via budget; category `via_budget_exceeded`, group
    `layer_via_restriction`), plus the `route` geometry;
  * every emitted via is checked with `kcaa/router/via_check.py` before it
    is written (`via-violation` with `via_violations`; category
    `via_violation`, group `layer_via_restriction`);
  * router `RouteFailure`s return `route-failure` with `failure_kind`,
    `violated_waypoints` / `route` evidence; via-gate failures use
    `failure_category` `via_site_unavailable` or
    `via_transition_not_allowed` (both group `layer_via_restriction`);
    board-edge failures use `failure_category: "board_edge"`,
    `failure_group: "clearance_violation"`,
    `failure_kind: "board-edge"` and `constraint: "board_edge"` with no
    violating copper written; other route failures are classified from
    their `reason`/`detail` evidence into `pad_escape_blocked`,
    `planner_region_graph_gap`, `obstacle_blocked`,
    `clearance_violation`, `layer_via_restriction` or
    `corridor_exhausted`, falling back to `route_failure`.  Board-edge
    evidence (`Edge.Cuts`, `edge clearance`, `outside the board outline`),
    clearance evidence (final DRC audit/clearance/spacing) and obstacle
    evidence (`No obstacle-avoiding path`, blockers/keepouts/board edge)
    are checked before any layer/via heuristic; generic layer names such
    as `on layer F.Cu` / `layer=F.Cu` never imply
    `layer_via_restriction`.
    Execute and preflight pass the same `RouteFailure.detail` evidence so
    they classify identical router failures consistently;
  * unrouted plan entries return `status: "unrouted"` with the plan's
    `reason` and `reason_code` (including `steiner_branch_incomplete` for
    withheld Steiner siblings) plus taxonomy `failure_category` /
    `failure_group` / `suggested_action` (falling back to
    `planning_unrouted` only without a classification signal);
  * explicit-waypoint overrides keep the historical `waypoint-violation`
    status (category `waypoint_violation`, group `corridor_exhausted`)
    with `violated_waypoints` and `route` evidence.
  * malformed/incomplete plan entries (missing/invalid `from`/`to`, path,
    status, via or cost fields, including non-finite/out-of-range numeric
    path/via cells or endpoint coordinates) return a structured
    `route-failure` with `reason_code`/`failure_category:
    "invalid_plan_entry"`, `failure_group: null` and `suggested_action`;
    unexpected router exceptions return `route-failure` with `failure_kind:
    "internal-error"`.  Neither aborts the selected sibling subnets.
  Failed subnets write no copper; other selected subnets still run
  (report-and-continue) so the agent decides whether to change the plan,
  adjust overrides, retry, or replan.  No automatic DRC→rework loop exists.
* **Synthetic Steiner branch groups execute atomically.**  All legs of a
  connected `#steiner` branch group (the same
  `_plan_steiner_groups` grouping used by plan/replan) are routed
  sequentially against one working in-memory board snapshot (the base
  board plus earlier legs' staged copper and shove displacements, visible
  to later-leg via placement and via-check validation as well), staged
  together (segments, arcs, vias and displaced tracks) and committed in
  **one** `_commit_board_with_postcheck` call: one save, one pre-write
  identity check and one branch-level postcheck.  Intermediate
  `#steiner->#steiner` legs are never written or connectivity-checked
  alone.  Complete shared-root branch topology is supported: when several
  legs launch from the same synthetic `#steiner` root on the same net and
  layer, the shared initial trunk copper (segments and arcs on matching
  net/layer/width, and identical same-net vias matching position, diameter,
  drill and layer set along the trimmed prefix) is trimmed/deduplicated from
  later sibling legs before staging and written once; later-leg result
  geometry lists carry only their remaining unique copper while their
  logical start/end points stay unchanged.  Only overlap along that common
  initial prefix from a shared root is allowed.  Before the commit, a
  defense-in-depth combined-board audit checks the final staged copper
  against final-board foreign-net obstacles (including displaced foreign
  tracks) using the plan clearance and rejects positive-length collinear
  same-net track/arc overlap (self-overlap, overlap after divergence,
  duplicate injected copper or overlap with base copper) and duplicate
  identical same-net vias; zero-length point contacts such as perpendicular
  crossings or T-junctions are outside this overlap audit.  A combined
  clearance failure returns
  `route-failure` with
  `reason_code`/`failure_category`/`failure_group: "clearance_violation"`
  and writes nothing, while a staged-leg coverage mismatch returns
  `route-failure` with `steiner_branch_aborted`.  The branch-level
  postcheck verifies the staged leg ID set equals the expected complete
  group, each involved net's copper island partition with
  `copper_components`/`_connectivity_error` (no split, no island increase,
  no isolated new island; a net with zero initial copper may form one
  island), that every resolved real plan pad centre and synthetic
  `#steiner` point is connected to one common anchor per net, and that no
  newly staged track/arc endpoint is dangling, with expected plan points
  preserving allowed copper layers (through-hole/multilayer pads accept
  their copper layers; a via may join an endpoint layer it spans; a
  wrong-layer free endpoint at a planned point is rejected before any
  checkpoint/write); per-leg corridor/layer/via/waypoint checks still run
  before staging.  A group is
  all-or-nothing:
  * a selector that omits group legs returns `route-failure` with
    `reason_code`/`failure_category: "steiner_branch_partial_selection"`
    for each selected leg and writes nothing;
  * `skip: true` on any leg returns `status: "skipped"` with
    `reason: "skipped_by_override"` for that selected leg and
    `route-failure` with `reason_code: "steiner_branch_aborted"` for its
    selected siblings;
  * a malformed leg carries `invalid_plan_entry`, its siblings carry
    `steiner_branch_aborted`;
  * a mixed executed/non-executed group returns `skipped`/
    `already_executed` for selected executed legs and `route-failure`/
    `steiner_branch_mixed_executed` for selected non-executed legs (create
    a fresh plan; no partial branch is staged or written);
  * withheld/unrouted incomplete groups keep the existing
    `unrouted`/`steiner_branch_incomplete` results and write nothing;
  * a routing/corridor/via/waypoint failure on any leg keeps that leg's
    real failure status/reason while the other selected legs return
    `route-failure`/`steiner_branch_aborted`;
  * a group commit/postcheck failure restores the pre-branch board bytes
    and reports every selected group leg as `postcheck-failed` (or
    `write-failed`), never `written`; a postcheck restore failure reports
    `partial_write: true` honestly with the surviving backup path and
    warning.
  The `steiner_branch_*` reason codes are operational
  (`failure_group: null`) with actionable `suggested_action`.  No partial
  or dangling branch copper remains on failure and no checkpoint is created
  when failure occurs before a commit; a failed group leaves previously
  committed non-group entries intact and later selected entries continue
  (report-and-continue).  A successful group commit records all its legs
  in `written_ids`/`plan.executed`, shares one `backup_path` and advances
  the board identity once.  Results are returned in canonical
  selection/plan order with exactly one record per selected entry.
* **Lazy automatic checkpoint before the first batch write.**
  `pcb_route_execute` captures `board_sha256_before` from the actual
  pre-call board bytes after validation and the stale-plan check, then
  saves the byte-exact automatic checkpoint through the checkpoint
  manager (`label: "pcb_route_execute"`, note naming the plan id, default
  storage outside the project via `KCAA_PCB_CHECKPOINT_DIR`/XDG) under the
  per-board route lock **immediately before the first actual copper
  write**.  Calls that write no copper (all selected subnets skipped,
  unrouted, malformed, partial/skipped/mixed Steiner group refusals, or
  failing route/corridor/via gates before any commit; empty/no-write
  batches including a zero-subnet plan) create no
  checkpoint and report
  `checkpoint_id: null` with `restore_guidance` explaining that no
  checkpoint was created because no copper write occurred.  The board
  identity is re-checked immediately before checkpoint creation; if a
  foreign save modifies the board before or during the checkpoint read
  (the checkpoint's recorded SHA-256 no longer equals
  `board_sha256_before`), any just-created checkpoint file is discarded
  and the call returns `reason: "external_conflict"` with
  `checkpoint_id: null` and no-checkpoint/external-save guidance.  If the
  checkpoint save fails, the call aborts before writing with
  `success: false`, `reason: "checkpoint_failed"`, no board/`.bak` change
  and no checkpoint file.  Every completed/partial/cancelled/error/
  external-conflict response with a write carries `checkpoint_id`,
  `checkpoint_sha256`, `board_sha256_before`/`board_sha256_after` (and
  `board_hash_*` aliases), `restore_tool: "restore_pcb_checkpoint"` and
  actionable `restore_guidance` naming the checkpoint id and tool.  For
  external conflicts the guidance says to review the external save first
  and never auto-restore over it; cancellation/error/partial failures
  include rollback/remaining guidance.  Rollback is always explicit via
  the existing `restore_pcb_checkpoint` tool; nothing restores
  automatically and the existing `.bak`/internal rollback semantics are
  unchanged.
* Each successful non-Steiner subnet is committed atomically in order and
  each complete Steiner branch group is committed once as a unit (see
  above): per-board single-writer route lock, pre-write board identity
  check, `.bak` backup, and post-write copper-island / endpoint
  connectivity validation (a failure restores the pre-write bytes and
  `.bak` state through the same `_commit_board_with_postcheck` interface
  used by the manual routing tools).  Unselected subnets and existing
  copper (apart from tracks the PNS shove explicitly displaces) stay
  untouched.  The response carries per-subnet `status` (`written`,
  `rolled-back`, `skipped`, `unrouted`, `route-failure`,
  `waypoint-violation`, `corridor-violation`, `via-violation`,
  `postcheck-failed`, `write-failed`, `external-conflict`,
  `not-attempted`), written segments/vias and failure evidence.  Responses
  also include consistent aliases `written_ids` (`= written_subnets`),
  `failed_ids` (`= failed_subnets`), `skipped_ids` (`= skipped_subnets`),
  `remaining_ids` (`= remaining_subnet_ids`) alongside the existing keys
  on all return paths; failed subnets stay retryable.

Plan lifecycle and re-entrancy:

* The plan records the board fingerprint at planning time.  Any external
  modification (or a write outside this plan) makes it stale; execute
  refuses with `reason: "stale_plan"` and writes nothing.
* After a completed execute, the plan fingerprint advances to the new
  board identity and written subnets are marked executed; a committed
  Steiner branch group marks all of its legs executed together.  Remaining
  subnets (including non-group entries after a full group execution) can
  later be executed or replanned with the same `plan_id` against the
  evolving board as long as no external edit intervenes.  Selecting an
  already-executed subnet returns `status: "skipped"` with
  `reason: "already_executed"` (no duplicate copper); failed subnets stay
  retryable, possibly with new overrides.  Plans expire after one hour.
* Cancellation rolls back the whole execute call to its pre-call board
  bytes and `.bak` state (the worker stops at its next checkpoint and
  returns `cancelled: True`).  If an external writer changed the board,
  that save and its backup are never overwritten or rolled back; execution
  stops with `reason: "external_conflict"` and reports the per-subnet
  results obtained so far.

### Feasibility preflight (dry-run): `pcb_route_preflight`

`pcb_route_preflight(plan_id, pcb_path, selector=None, overrides=None)` is
the read-only per-entry dry-run added in P1.  It accepts the same
plan/board binding, selector and override schema as `pcb_route_execute`,
holds the per-board route lock and verifies the board fingerprint before
and after.  It writes nothing: no board bytes/mtime change, no `.bak`, no
checkpoint and no plan registry mutation (identity, options and executed
ids are untouched).  Preflight is a per-entry dry run, not a full execute
simulation: it does not enforce execute's Steiner branch-group
all-or-nothing rules (partial selection, group-leg `skip`, mixed
executed/non-executed groups) and does not run the branch-level atomic
commit/postcheck, so a single leg of a complete branch may preflight
`feasible` while `pcb_route_execute` refuses the partial selection or
stages the whole group atomically.  Execute enforces those group rules.

```python
preflight = await pcb_route_preflight(
    plan_id=plan["plan_id"],
    pcb_path="/path/to/board.kicad_pcb",
    selector={"nets": ["VCC"]},
    overrides={},          # same schema as pcb_route_execute
)
```

For each selected subnet it evaluates that plan entry with the same
per-entry PNS dry-run request, soft-corridor/override semantics and gates
as `pcb_route_execute` (waypoint, allowed-layer, via-budget,
soft-corridor tube and via-check gates), without writing copper.  Per
result:
`subnet_id`, `net`, `feasible`, `status` (`feasible` / `blocked` /
`skipped`), `blocking_class`, `blocking_reason`, `reason_code` (for
planning-unrouted entries), `failure_category`, `failure_group` (with
`#545` reason-code priority: `pad_isolated`/`no_region` ->
`pad_escape_blocked`, `steiner_branch_incomplete` via branch root cause),
`suggested_action` (matching the plan's `_unrouted_hint` for the same
entry), `edge_clearance_mm` (effective board-edge clearance),
`corridor`, `allowed_layers`,
`preferred_layers`, `via_budget`, `pads`, `refs` / `nearby_refs`,
`hotspots`, `failure_context` and route evidence (`route`,
`violated_waypoints`, `outside_point`, `disallowed_layers`,
`via_violations`, etc.) where available.  `blocking_class` is exactly one
of `planning_unrouted` (the plan could not assign the subnet),
`not_realizable_by_pns` (the PNS dry-run cannot route it) or
`actionable_constraint` (a route was produced but fails a corridor/layer/
via/waypoint/via-check/board-edge constraint), and `null` when feasible.
Board-edge constraints report `failure_category: "board_edge"`,
`failure_group: "clearance_violation"`,
`failure_kind: "board-edge"` and `constraint: "board_edge"` without
writing copper.  Top-level:
`success: true`, `plan_id`, `pcb_path`, `dry_run: true`, `written: false`,
`edge_clearance_mm`, `board_sha256_before`, `board_sha256_after`,
`board_unchanged: true`,
`summary` counts (`total`, `feasible`, `blocked`, `skipped`,
`planning_unrouted`, `not_realizable_by_pns`, `actionable_constraint`) and
`results`.  Malformed/incomplete plan entries return a structured
`blocked` result with `blocking_class: "planning_unrouted"`,
`reason_code`/`failure_category: "invalid_plan_entry"`,
`failure_group: null` and `suggested_action`; unexpected router
exceptions return a structured `blocked` result with `failure_kind:
"internal-error"`.  Neither aborts sibling results or leaks a raw
exception/traceback.  Invalid arguments/unknown plan/selector/stale plan
return `success: false` with a stable reason (`invalid_argument`,
`plan_not_found`, `stale_plan`, `board_changed`) and write nothing.
Route cancellation during the PNS dry-run or a gate returns the same
structured `success: false`, `reason: "cancelled"`, `dry_run: true`,
empty results, unchanged board hashes and no writes/plan mutation (protocol
`asyncio.CancelledError` still propagates).  Preflight never prunes or
mutates the plan registry: lookup of an expired plan is treated as
unavailable (`plan_not_found`) without evicting any entry.  Preflight
catches known unrealizable guides (planning-unrouted or PNS failures)
before any execute call writes partial copper.

### Selective replan: `pcb_route_replan`

`pcb_route_replan(plan_id, pcb_path, subnet_ids=None, options=None)` is a
read-only Stage B selective replan for remaining/failed entries:

```python
replanned = await pcb_route_replan(
    plan_id=plan["plan_id"],
    pcb_path="/path/to/board.kicad_pcb",
    subnet_ids=None,                      # None = all non-executed entries
    options={"max_iterations": 10, "stagnation_patience": 4},
)
```

* Same plan/board binding and stale-plan checks as execute.  The board is
  read-only: no copper writes, no `.bak` and no checkpoint; existing
  successful copper and the plan identity (`plan_id`, board binding,
  `created_at`, `executed` set, unselected/executed entries) are
  preserved.  Only the selected entries are replaced; duplicate requested
  ids are deduped in plan order.
* Existing plan entries and rebuilt entries are validated as a full list
  before selection/dict conversion.  A duplicate `subnet_id` is reported
  explicitly with `reason: "replan_failed"`, actionable `error` naming the
  duplicate id/count, `validation_errors` (`code: "duplicate_subnet_id"`,
  `subnet_id`, `count`), `duplicate_subnet_ids`,
  `duplicate_subnet_id_counts` and `duplicate_entry_count`; it is never
  collapsed by dict conversion or reported as an empty `missing:` list.
  Plan/board/registry stay unchanged (create a new plan with
  `pcb_route_plan`).  Valid unique-ID solo non-Steiner subnets and
  complete Steiner branch groups (including shared-root branches) replan
  normally while preserving executed copper and never auto-executing; a
  replanned shared-root group executes with the same trunk trimming and
  clearance rules.
* `subnet_ids=None` selects all remaining (non-executed) entries including
  previously failed/unrouted ones.  An explicit list must be non-empty,
  contain only strings known to the plan and may not include already
  executed ids (rejected with `invalid_argument` and no mutation).
  Steiner branch groups are all-or-nothing: an explicit selection that
  intersects a group must include every non-executed sibling leg together,
  and a group with executed legs mixed with non-executed siblings is refused
  with `invalid_argument` (no partial Steiner group can be replanned;
  create a fresh plan after review), leaving the plan and board unchanged.
* `options` is an optional partial dict merged over `plan.options` and
  validated before use.  Only Stage-B negotiation knobs and the Stage-C
  edge-clearance option may change during replan: `max_iterations`,
  `stagnation_patience`,
  `pres_fac_init`, `pres_fac_mult`, `pres_fac_cap`, `history_growth`,
  `via_penalty_mm` and `edge_clearance_mm`.
  Structural Stage-A options (`pitch_mm`, `track_width_mm`,
  `clearance_mm`, `via_diameter_mm`) and unknown keys are rejected with
  `invalid_argument` (actionable message to create a fresh plan with
  `pcb_route_plan`) and leave the plan unchanged.  The existing plan grid
  map is kept authoritative so unselected entries' corridors cannot shift.
  Selective replan reuses the existing Stage-A grid/map and recomputes
  Stage B only for selected remaining entries on the current board using
  `subnet_filter` (including Steiner endpoints); existing plan entries are
  validated before selection/filter building, and if any existing entry is
  malformed, the new decomposition no longer matches a selected old
  subnet, rebuilt entries are incomplete/malformed, or the merged entry
  set is inconsistent, the call fails with `reason: "replan_failed"` and
  leaves the plan unchanged (entries, options, executed set, assignment,
  map payload, `created_at` and identity are preserved) — it never
  silently drops or corrupts an entry.  Every returned plan entry
  carries complete endpoint/status/path/via/cost fields.  The merged
  assignment is normalized so every
  Steiner branch is either completely planned or completely withheld with
  `reason_code: "steiner_branch_incomplete"`.  Execute and preflight also
  refuse to route or dry-run a Steiner leg whose plan-level branch group is
  incomplete (returning `reason_code: "steiner_branch_incomplete"` and the
  #545 sibling-legs hint), even with explicit waypoint overrides.
* Response: `success`, `plan_id`, `pcb_path`, `replanned_subnet_ids`,
  `superseded_subnet_ids` (all selected old entries replaced),
  `superseded_entries` (`subnet_id`, `old_status`/`new_status`,
  `old_failure_category`/`new_failure_category`), updated `options`,
  `edge_clearance_mm`, `summary`, `nets` and selected `subnets` /
  `unrouted` reports,
  `executed_subnet_ids`, `written_ids` (`[]`, no copper written),
  `failed_ids` (selected entries still unrouted/failed after replan),
  `remaining_ids` and matching aliases `written_subnets` /
  `failed_subnets` / `remaining_subnet_ids`.  There is no automatic
  execute and no automatic DRC→rework/re-negotiation loop; the agent
  chooses whether/when to replan or execute.  Replan never prunes the plan
  registry: error paths leave all plans unchanged (an expired plan is
  reported `plan_not_found` without eviction) and a successful replan
  mutates only the target plan after validation.

### Independent review

After execution, review independently with `run_drc_check` (plus
`get_ratsnest` / `list_tracks` / `pcb_get_length_report` as needed).  DRC
classification and any rework decisions belong to the agent's outer loop:
preflight or replan with `pcb_route_preflight` / `pcb_route_replan`,
adjust the selected nets/order or supply explicit `pcb_route_execute`
`waypoints` overrides, restore the automatic/explicit checkpoint
explicitly with `restore_pcb_checkpoint`, or delete/repair copper with
`pcb_delete_tracks`, `pcb_delete_vias`, `pcb_route_pad_to_pad` or
`pcb_route_points`.

### Scope notes (P1/P2)

P1 (#543) delivers preflight/dry-run, selective replan, automatic
pre-execute checkpoints with restore guidance, iteration
budget/`stopped_reason`/trend control (default 10 iterations, stagnation
patience 4), small-budget deterministic planning and the refined failure
taxonomy.  Non-goals and remaining follow-ups:

* No automatic DRC→rework/re-negotiation loop and no one-shot convergence
  requirement; the agent chooses review/replan/rollback actions.
* Manual routing primitives (`pcb_route_pad_to_pad`, `pcb_route_points`,
  multi-layer PNS) remain available: pad-to-pad/points accept the optional
  explicit `clearance` floor/fallback (#561; default `None` preserves
  design-rule-only behavior) and apply the effective board-edge clearance
  above, while diff-pair edge clearance remains an explicit follow-up
  limitation.
* True Stage-C freedom to choose alternative layer transitions or extra
  vias within a larger budget remains out of scope (the soft corridor
  still fixes the planned layer sequence/count).
* **P2:** placement-routing feedback and routing metrics remain a
  separate follow-up.  The merged baseline already includes the THT/Steiner
  planning fixes, strict boolean option validation (`StrictBool`) and
  version `0.2.17`; no automatic DRC→rework loop, manual primitives with the
  optional explicit-clearance floor/fallback and pad-to-pad/points
  edge-clearance behavior above, and no one-shot convergence requirement
  remain the scope boundaries listed here.

## Measuring copper length

`pcb_get_length_report` measures what the board file actually contains —
never a routing search-grid metric — and is strictly read-only:

```python
await pcb_get_length_report(
    pcb_path="/path/to/board.kicad_pcb",
    scope="pair",                # "net" | "pair" | "group" | "board"
    names=["USB_P"],             # pair identifiers, or None for scope="board"
    options={
        "pad_to_pad": True,      # minimum copper tree joining pad centres
        "per_layer": True,       # per-copper-layer breakdown
        "with_rules": True,      # compare with .kicad_dru length/skew rules
        "render": True,          # board render as an image content block
        "max_uncoupled_mm": 5,   # pair scope: audit limit for uncoupled length
    },
)
```

* Segments contribute their Euclidean length; **arcs contribute
  `r * dtheta`**, never the chord; each via contributes one board
  thickness.  Thickness comes from the board stackup, else
  `(general (thickness ...))`, else a documented 1.6 mm default — the
  response reports `thickness_source`.  A blind/buried via's actual
  barrel depth is not derived from the stackup; the result flags
  `vias_assumed_through` when a via's span is narrower than the copper
  stack.
* `delay_ps = 3.3356 * length_mm * sqrt(eps_r_eff)` per layer, with
  `eps_r` read from the stackup when present and the FR-4 default 4.5
  otherwise (marked as an assumption in the response).  This is a
  transmission-line approximation, not a field solver.
* A net whose pads are not all in one copper island is
  `unrouted: true` with `length_mm: null`; `unrouted_reason`
  distinguishes `no_copper` from `incomplete_connection`.  The raw
  written copper length remains available as `copper_length_mm`.
* **Filled zone pours count for connectivity, never for length.**  A
  zone's `filled_polygon` records are copper: a pad whose real copper
  outline the fill overlaps, or a track endpoint on or inside it, is joined
  to that pour on the fill's own layer (boundary included — copper touching
  copper is connected).  A net whose pads are joined only by a ground or
  power plane is therefore `unrouted: false` with `unconnected_pads: []`,
  but its `length_mm` stays `null` and `length_unavailable_reason` is
  `"pour_only_connection"` — no distance is ever invented across a plane.
  A net with a real track path measures exactly what it measures without
  pours: pours extend connectivity and never enter the measured tree.
* An **unfilled** zone contributes nothing.  Copper is read from real
  `filled_polygon` vertices, not from a `(fill yes)` flag or the zone
  outline, and a `keepout` zone is not copper, so the same board with the
  zone unfilled measures `unrouted: true` as before.  `pcb_get_ratsnest`
  uses the same rule (via `kcaa.router.length.pour_connected_pads`), so the
  two tools cannot disagree about which pads a zone connects.
* `scope="group"` reports the named nets as one group: each member's
  length, the `longest` net and the `spread_mm` (max - min); `names` is
  required.
* `scope="pair"` reports per-pair `skew_mm` (from the written geometry),
  `coupled_mm`, `uncoupled_mm`, `coupled_ratio` and `measured_gap_mm`.
  Pair identifiers are either a net name that participates in a pair (the
  partner is resolved exactly as `list_nets(pairs=True)` reports it) or
  `"<net_a>/<net_b>"` for two nets that are each other's pair.
* `per_layer` rows describe the **measured** length (so their `delay_ps`
  sums to the net's `delay_ps`, with a `vias` row for barrel delay);
  `track_mm`, `arc_mm` and `copper_delay_ps` describe all written copper
  on that layer.
* `render=True` returns `(json_text, Image)`; each measured net is drawn
  as its own polyline (never one line joining two nets).  A net whose
  trace cannot be measured for the render is recorded under
  `render.errors` and the rest of the report still succeeds.

`list_nets(..., pairs=True)` reports differential-pair membership:
`pair`, `role` (`"P"`/`"N"`), and the netclass `diff_pair_gap` /
`diff_pair_width`.  Pairs are recognised from the `_P`/`_N` net-name
suffix **and** from explicit netclass marking (a `_P`/`_N` netclass pair,
or one `DIFF`/`PAIR` netclass holding exactly two nets); a suffix with no
partner is not a pair.

Custom rules support explicit bounds through `add_custom_rule`:

```python
await add_custom_rule(
    project_path="/path/to/project.kicad_pro",
    name="Match CLK",
    condition="A.Net == 'CLK'",
    constraint_type="length",
    min=40.0,
    max=42.0,
)
```

`value` (single `(min ...)` form) and `min`/`max` (explicit bounds) are
mutually exclusive; passing both, or neither, is a hard error and writes
nothing.  Existing positional callers that pass `value` after
`constraint_type` keep working: `min`/`max` are appended at the end of the
signature so `severity` stays in place.

## Length tuning

`pcb_tune_length` tunes single nets to an absolute copper length, or
matches a group to its longest member, by inserting arc-based meanders:

```python
await pcb_tune_length(
    pcb_path="/path/to/board.kicad_pcb",
    nets=[
        {"net": "CLK", "target_mm": 55.0, "tolerance_mm": 0.05},
        {"net": "DATA", "target_mm": "longest", "tolerance_mm": 0.05,
         "region": [10.0, 20.0, 40.0, 30.0]},
    ],
    options={"style": "trombone"},
)
```

Every item uses the same schema; `target_mm` is either a number or
`"longest"`, which targets the longest net **in the submitted list**.
`current_mm`, `target_mm` and `achieved_mm` are **pad-to-pad** lengths
(the same basis as `pcb_get_length_report`'s default); each item also
reports `copper_length_mm` (all written copper).  Meanders are placed only
on pad-to-pad tree segments; an item that could only be tuned on off-tree
copper is refused with `reason: "segment_not_on_pad_to_pad_path"`.  A pad
pair can reach the same file record along more than one branch, so
`pad_to_pad_segments` may return several pieces of one record.  A record
hosts **at most one meander window**: the longest piece is used and the
rest of the record is re-emitted as a straight prefix/suffix from the
source endpoints.  Copying the units onto every piece (or onto a window
merged from them) would move the units to the pieces' shared boundary and
leave a same-net branch that touches there as an island, so the tuner
uses one window per record; a refusal whose cause is this rule carries
`hint: "record hosts at most one meander window; other on-tree pieces of
the same record are not used"`.
`region` is per item (`[x_min, y_min, x_max, y_max]`, board mm) because
two nets rarely share a legal tuning window. `tolerance_mm` is required.

Each meander is a G1-rounded half-ring trombone (tangent entry quarter,
half-ring reversal, exit quarter) emitted as the router's existing
3-point arcs; `added_mm` is recomputed from the generated copper minus the
track it replaces, so it is the exact geometric delta. The tuner measures
the amplitude that fits against the board clearance before generating
anything and runs a local clearance audit before the write. A net already
inside its tolerance is a no-op, so repeating a call leaves the board
byte-identical.

The call is all-or-nothing: if any item cannot reach its target
(unroutable, asked to shorten, or insufficient amplitude) nothing is
written and every item's status is reported. An impossible target refuses
with `{"success": false, "reason": "insufficient amplitude",
"max_amplitude_mm": ..., "shortfall_mm": ...}` plus the render (a ps item
reports `shortfall_ps`).
Styles: `trombone` (default), `accordion` (alternating sides) and `round`
(largest rounded loops). Shortening a net by deleting vias is out of
scope for the whole issue.

### Delay (ps) tuning

A ps item replaces the length family with a delay family:

```python
await pcb_tune_length(
    pcb_path="/path/to/board.kicad_pcb",
    nets=[
        {"net": "CLK", "target_ps": 390.0, "tolerance_ps": 0.5},
        {"net": "DATA", "target_ps": "longest", "tolerance_ps": 0.5},
    ],
)
```

The two families are **mutually exclusive**: supply exactly one of
`target_mm`+`tolerance_mm` or `target_ps`+`tolerance_ps`.  Supplying both,
crossing them (`target_mm` with `tolerance_ps`), or supplying neither is a
structured per-item error that names the conflicting keys and writes
nothing — there is no silent precedence.  `target_ps` is absolute or
`"longest"`; a ps `"longest"` resolves against the submitted ps items'
measured delays, so mm and ps items may be mixed in one call and are
resolved within their own family.

Delay uses the length report's model, `3.3356 ps/mm × length_mm ×
sqrt(eps_r_eff)`: each copper layer takes the stackup dielectric `er`
below it (above it for the bottom copper layer), and a via barrel uses the
mean dielectric `er`.  A meander's **added** delay uses the er of the
layer the meander actually lands on, not the trunk's, and a ps item's
`current_ps` is the measured pad-to-pad delay (via barrels included).
**Equal mm is not equal ps** on a board whose layers differ in er, or
between nets with different via counts — use `target_ps` when the
electrical length is what must match.  On a single-layer, equal-via board
mm and ps targets coincide.

A ps item reports `current_ps`, the resolved `target_ps`,
`tolerance_ps`, `achieved_ps` and `added_ps` alongside the geometric
`achieved_mm`/`added_mm`; mm items keep exactly their previous keys.  An
insufficient-amplitude refusal for a ps item carries `shortfall_ps`
(the mm family keeps `shortfall_mm`; a mixed call may carry both).  When
the call contains at least one ps item the envelope adds
`total_added_ps`.

## Impedance (Z0 / Zdiff) and width/gap solving

`pcb_get_impedance` answers "what impedance is this trace?", and
`pcb_solve_impedance` answers "what width (or gap) hits this target?".  Both
are **read-only** with respect to the board, its net classes and its design
rules: they read the board's declared stackup and never write it.  The
stackup itself is changed only by the separate `set_board_layer_count` (layer
count and roles) and `set_stackup_layer` (existing layer thickness / `er`)
write tools (see [Correcting the stackup](#correcting-the-stackup-closed-loop)),
and these read tools immediately reflect that correction on their next call.
A solved dimension is a recommendation for the author.

```python
await pcb_get_impedance(pcb_path="/path/to/board.kicad_pcb",
                        layer="F.Cu", net="USB_P", differential=True)
await pcb_solve_impedance(pcb_path="/path/to/board.kicad_pcb",
                          layer="F.Cu", target_ohm=50.0)          # -> width
await pcb_solve_impedance(pcb_path="/path/to/board.kicad_pcb",
                          layer="F.Cu", target_ohm=90.0,
                          mode="zdiff", netclass="USB")           # -> gap
```

### Models

The closed forms live in `kcaa/router/impedance.py` (pure arithmetic over
the stackup records of `kcaa/router/length.py`): Hammerstad-Jensen
microstrip (Qucs transcription, finite copper via the same thickness
correction), IPC-2141A symmetric stripline, IPC-2141A 4.2.3 embedded
microstrip, and the IPC-2141A edge-coupled `Zdiff` factor
(`2 Z0 (1 - 0.48 exp(-0.96 s/h))` microstrip, `2 Z0 (1 - 0.374 exp(-2.9
s/b))` stripline).  A pair's `eps_r_eff` is the single trace's: a
quasi-static approximation that ignores the odd/even mode difference.
`delay_ps_per_mm` follows the length report:
`3.3356 * sqrt(eps_r_eff)`.

Every result carries the model's fit range in `validity`, an `in_range`
flag and `warnings`: microstrip `0.1 <= w/h <= 100`, `1 <= er <= 128`
(`t/h > 0.1` only warns `thickness_correction_accuracy_degraded`);
embedded `0.1 <= w/h <= 2`, `1 <= er <= 15`, `cover >= 0` (`cover == 0`
warns `no_cover_use_bare_microstrip`); stripline `w/(b-t) < 0.35`,
`t/b < 0.25`, `1 <= er <= 15`; pairs `0.1 <= s/h <= 3` (or `s/b`).  A
fit-range violation still returns the number but sets `in_range: false`
and names the warning — nothing is extrapolated silently.  A physical
violation (`w <= 0`, `b <= t`, `er < 1`, negative copper/cover, a missing
dimension) is a structured failure (`success: false`), never a number.  So
is a stripline or embedded-microstrip trace so wide that the closed form's
`ln` argument reaches 1 — that geometry has no positive impedance in the
model.

The embedded-microstrip form shipped with an errata and vendors transcribe
it differently.  This implementation locks the physically consistent
reading: the `ln` term keeps the fixed substrate height `h`, the cover
only raises `eps_r_eff` toward the bulk `er` (so thicker cover means lower
`Z0`, and `eps_r_eff -> er` as the cover grows).  The variant with `hp` in
the `ln` numerator is non-monotonic in the cover thickness and is not used.

### Geometry from the stackup

`pcb_get_impedance` takes the target copper record's thickness as `t`
(0.035 mm and a `copper_thickness_defaulted` warning when the stackup
declares none), the consecutive dielectric records below it as the
substrate (height and thickness-weighted `er`) and treats an inner copper
layer as a symmetric stripline with `b = h_above + t + h_below`.  The
bottom copper layer mirrors the delay model: its substrate is the
dielectric **above** it.  A declared cover above the top copper (solder
mask, prepreg skin) makes that layer embedded microstrip; embedded
differential pairs are not modelled and are refused.  The nearest copper
above and below is assumed to be a reference plane — a KiCad stackup does
not mark planes — so every stackup-derived result warns
`reference_plane_assumed`.

An inner layer whose dielectric thicknesses differ by more than 5 % of
their sum (2.5 % per side) is refused (`asymmetric_stripline_unsupported`,
asymmetric stripline is out of scope); differing `er` values are
thickness-weighted and warn
`asymmetric_er_averaged`.  Without a stackup, a two-copper board splits
its thickness into `thickness - 2 * t` with `er = 4.5` and flags
`no_stackup_default_geometry` plus the thickness/eps sources; a board with
more copper layers needs a stackup or an explicit geometry.

Sources, in order: geometry from explicit
`h_mm`/`er`/`b_mm`/`cover_mm`/`t_mm`, else the stackup.  Width from
`width_mm`, else the net's dominant written width on the layer
(length-weighted; mixed widths warn `multiple_widths`), else the netclass
`track_width`/`diff_pair_width`.  Gap (differential) from `gap_mm`, else
the netclass `diff_pair_gap`; without one the call fails with
`gap_required_for_differential`.

### Solving

`pcb_solve_impedance` bisects the monotonic model.  `mode="z0"` solves the
width; `mode="zdiff"` holds the width and solves the gap by default
(`solve_for="gap"`), or holds the gap and solves the width
(`solve_for="width"`).  The search bracket is the intersection of the
caller's bounds and the model's fit range, so a solved geometry is always
in range.  The result reports `solved_width_mm` / `solved_gap_mm`,
`achieved_ohm`, the signed `residual_ohm` (recomputed at the rounded
dimension, default tolerance `tol_ohm = 1e-4`) and the iteration count.

An unreachable target returns `success: false`, `reason: "unreachable"`
and `reachable_ohm` (the impedance span the allowed dimensions can
produce); contradictory bounds, a non-positive substrate height/spacing
and other physical-domain violations return
`reason: "invalid_constraints"`.

Dimensions are reported on a 1e-6 mm grid, so on a thin substrate or a
narrow trace, where the impedance moves faster than the grid, the closest
expressible width can still miss `tol_ohm`.  That is reported as
`success: false, reason: "tolerance_not_met"` **together with** the
achieved dimension, `achieved_ohm` and `residual_ohm`: the dimension is
the achievable answer and the residual is its accuracy.  Every unsolved
result therefore carries a reason (`solved: false` never means "no idea
why").

When a net or netclass is named, `netclass_expressible` compares the
class's current fields with the reported values (`matches_current`) so the
author can see whether the class already encodes the answer.  A
`tolerance_not_met` answer participates with its achieved dimension; an
unreachable or invalid solve has no dimension and reports empty
`solved_values`.  The response always carries the note `rules are
author-controlled; this tool never writes rules`.

### Writing solved dimensions back

A solved dimension reaches copper only through the project file's net
classes: `set_net_class_rules(project_path, class_name, updates)` writes
`track_width` / `diff_pair_width` / `diff_pair_gap`, and
`assign_nets_to_class(project_path, class_name, nets)` puts the nets in that
class (both are declared by the drc-rules skill).  The solver brackets the
solved dimension (width or gap) inside the model's fit range, so the solved
value itself is never an extrapolation; a fixed dimension held during the
solve (e.g. a fixed `gap_mm` when solving width) may still be out of range.
Gate the write on the solve: only when the solve succeeded and the answer
is in range (`success: true` / `solved: true`, equivalent to `reason: null`;
do not write for any other `success: false` reason such as `unreachable`,
`invalid_constraints` or `tolerance_not_met`, and `pcb_get_impedance` is
not reporting `in_range: false`) write the netclass directly — do not wait
for user confirmation before writing.  In the reply,
report the solved dimension, the before/after values of the changed fields
and the `.bak` path; the author owns the rule values and can roll back from
the `.bak` (each `.kicad_pro` write leaves a `.bak`).  Do not write any
dimension when:

- `reason: "unreachable"` (with `reachable_ohm`) — no in-range answer
  exists; report `reachable_ohm` and suggest a different target or a
  corrected stackup (see "Correcting the stackup" below);
- `reason: "invalid_constraints"` — fix the inputs first and re-solve;
- `reason: "tolerance_not_met"` — report the achieved dimension with
  `achieved_ohm` and `residual_ohm` explicitly;
- `pcb_get_impedance` reports `in_range: false` (out-of-fit-range geometry
  with a named warning; the solve result has no `in_range` key).

`gap` is edge-to-edge, and `via_gap` stays a lower bound, never a cap.
Existing tracks keep their stored width; only new copper picks up the
netclass values.  The full workflow lives in the `pcb-routing` skill's
"Writing the answer back" section.

## Correcting the stackup (closed loop)

Two write tools cover the stackup and are complementary, not overlapping:
`set_board_layer_count` changes the **copper layer count and layer roles**
(2/4/6 presets) and keeps both the `(layers ...)` table and the
`(setup (stackup ...))` block in sync, while `set_stackup_layer` changes the
**thickness / `er` of an existing layer**.  `set_board_layer_count` defaults
to `dry_run=True`, creates a standard FR4 stackup when the board has none,
is a no-op when the target count equals the current count, and refuses to
remove a layer that still has tracks, arcs, vias, pads or zones referencing
it (returning the conflicts and leaving the board untouched).

When the board house returns measured dielectric thickness or `er` that
differ from the design stackup, `set_stackup_layer` edits an existing layer
so the read-only models use the corrected numbers:

```python
await set_stackup_layer(pcb_path="/path/to/board.kicad_pcb",
                        layer_name="dielectric 1",
                        thickness_mm=1.42, epsilon_r=4.35)
```

One layer per call; at least one of `thickness_mm` / `epsilon_r` is required.
Those two fields are the whole editable surface this round: `loss_tangent`,
`material`, layer type, layer count and stack order are out of scope, and
the tool never adds, removes or reorders layers.  The layer must already
exist in the board's `(setup (stackup ...))` block; a board without one is
refused with an error telling the user to define the stackup in KiCad first,
and no stackup block is fabricated.

The write is format-preserving and atomic: only the target record's
`(thickness ...)` and/or `(epsilon_r ...)` value is rewritten (a missing
sub-field is inserted inside that one record), every other byte of the file
is preserved, and a real change is replaced through the shared atomic-write
path with a `.bak` backup.  The no-op check is byte-level: an edit is a
no-op only when the resulting file bytes are identical (`new_text == text`),
in which case `changed: false`, nothing is written, and the file and any
existing `.bak` are left untouched.  A numerically equal value in a different
lexical form (for example existing `(epsilon_r 4.20)` versus a requested
`4.2`) still rewrites the value and reports `changed: true`.  Validation
finishes before anything is written: `thickness_mm` must be > 0, `epsilon_r`
must be >= 1 and is accepted only on a dielectric record (core/prepreg), the
layer must exist exactly once (a duplicate name is refused as ambiguous),
and at least one field must be supplied.  Any failure returns
`{"error": "..."}` and leaves the board byte-identical.  On success the
result carries `pcb_path`, `backup_path` (`None` on a no-op), `layer_name`,
`changed`, the resulting `thickness_mm` / `epsilon_r`, and the derived
`board_thickness_mm` with its `thickness_source`.

**Board-thickness semantics.**  The tool edits ONLY the target
`(layer ...)` record's `(thickness ...)` and/or `(epsilon_r ...)`
sub-values.  It does NOT modify `(general (thickness ...))`.  The reported
board thickness stays DERIVED by `parse_stackup` as the sum of the
copper+dielectric layer thicknesses (`thickness_source="stackup"`);
`(general (thickness))` is only the fallback when the stackup declares no
thickness.  Editing a dielectric thickness therefore changes the derived
board thickness and the impedance/length results automatically.

Closed-loop workflow:

1. **Read** — inspect the `stackup` block of `pcb_get_length_report` (or
   call `read_stackup` / `parse_stackup`) to see the declared thickness and
   per-copper-layer `er`.
2. **Correct** — call `set_stackup_layer` with the board house's measured
   values.
3. **Confirm** — re-read `pcb_get_impedance` (`Z0`/`Zdiff` after the
   `er`/thickness change) and `pcb_get_length_report` (per-layer
   `delay_ps = 3.3356 * length_mm * sqrt(eps_r_eff)`).  Both readers call
   `parse_stackup` on the next invocation, so no separate "apply" step
   exists.

## Differential-pair routing

`pcb_route_diff_pair` routes a pair as **one corridor**, then expands it
into two coupled traces:

```python
await pcb_route_diff_pair(
    pcb_path="/path/to/board.kicad_pcb",
    ref_p="J1", pad_p="1",       # P pad on the start footprint
    ref_n="J2", pad_n="2",       # N pad on the end footprint
    net_p="USB_P", net_n="USB_N",
    options={"max_uncoupled_mm": 3.0, "via_gap": 0.2},
)
```

The partner pad at each station is the pad on that footprint carrying the
other net, closest to the named pad; a station without both nets fails
(the two nets do not need to use a `_P`/`_N` naming convention).
Board-edge scope limitation: diff-pair routing is not part of #560's
Stage-C edge-clearance enforcement; corridor copper is fenced only by the
pair envelope against the board outline, and paired vias check only the
project `copper_edge_clearance` (no default 0.5 mm/explicit rule).  The
centreline is routed through the existing PNS search with the pair
envelope (`2 * width + gap`); the pair's own copper is not an obstacle —
the pair is one object.  Two traces sit at `(width + gap) / 2` from the
axis, so the edge-to-edge gap is exactly the netclass `diff_pair_gap`;
bends use cocircular corners (both traces turn about the same fillet
centre) and straight fanouts neck the traces down to the pad centres.  A
layer change places both vias at one station, at least `via_gap` apart
edge-to-edge.  `via_gap` is a **lower bound, never a cap**: any station
whose requested separation is below the geometric minimum — a straight
run as much as a bend — is widened until both rings clear the opposite
trace.  The response echoes the request in `via_gap` and reports the
achieved ring-to-ring separation per station in
`via_sites[].edge_gap_mm`; the vias are validated together (hole-to-hole
included).

`width=None` resolves `diff_pair_width`, falling back to the same track
width single-net routing would use; `gap=None` resolves `diff_pair_gap`,
falling back to the clearance single-net routing would use; `via_gap=None`
resolves `diff_pair_via_gap`, else the resolved gap.  Explicit values
always win, and the response reports each source.  `pcb_route_diff_pair`
does not take an explicit clearance: `gap`/`via_gap` are coupled pair
spacing, not board clearance, and the clearance used for obstacles and
the final DRC audit still resolves only from project design rules.
Boards copied without `.kicad_pro` therefore still fail loudly for pair
routing; `pcb_route_pad_to_pad`/`pcb_route_points` are the manual
fallback primitives with an explicit clearance (#561).  `max_uncoupled_mm`
is an audit limit measured on the worse of the two traces
(`uncoupled_side` says which): exceeding it fails the call and returns
the render — never relaxes the geometry.  The board gains the complete
pair or stays byte-identical (including on cancellation and DRC
rejection).

### Pair skew tuning

`pcb_tune_diff_pair_skew` lengthens **only the short side** of a pair to
bring `|skew|` inside a per-item band:

```python
await pcb_tune_diff_pair_skew(
    pcb_path="/path/to/board.kicad_pcb",
    pairs=[{"pair": "USB_P", "max_skew_mm": 0.05,
            "region": [10.0, 20.0, 40.0, 30.0]}],
    options={"max_uncoupled_mm": 5.0, "style": "trombone"},
)
```

`pair` accepts the same identifier form as `list_nets(pairs=True)` and
`pcb_get_length_report(scope="pair")`: a net name that participates in a
pair, or `"<net_a>/<net_b>"`.  Meanders are fitted only into the short
side's **uncoupled sub-runs**: a record counts as coupled when at least
80% of its length sits at the target centreline distance
(`width + gap`) within 10 µm, so a partly coupled record contributes only
its uncoupled part as the placement window.  The coupled **copper
geometry** is preserved — records may be split at the meander window
boundary into prefix + units + suffix — and the long side is never
touched.  `max_uncoupled_mm`
is a hard limit: if the needed meander would push the short side's
uncoupled length over it the item is refused.  No legal uncoupled window
refuses with the same insufficient-amplitude shape as
`pcb_tune_length`, and the call is all-or-nothing (any refusal or error
means nothing is written).  A pair already inside `max_skew_mm` is a
no-op, so repeated calls leave the board byte-identical.

#### Delay (ps) skew bands

`max_skew_ps` replaces `max_skew_mm` for the delay-aware variant:

```python
await pcb_tune_diff_pair_skew(
    pcb_path="/path/to/board.kicad_pcb",
    pairs=[{"pair": "USB_P", "max_skew_ps": 0.5}],
)
```

The two bands are mutually exclusive: supply exactly one, otherwise the
item is a structured error naming both keys and the board stays
unchanged.  In ps mode the **short side is chosen by measured delay**, not
by mm, and the target is the long side's delay; the meander's added delay
is converted with the er of the layer it lands on, so a side whose copper
is geometrically shorter but electrically longer is never lengthened.
Delays use the same model as `pcb_tune_length` (`3.3356 ps/mm ×
sqrt(eps_r_eff)`, per-layer er, via barrel at the mean dielectric er);
the test fixture case where the mm-short side is already the ps-long side
therefore *is* the reason this variant exists.
`max_uncoupled_mm` remains a hard geometric cap, the coupled span and the
long side stay byte-identical, and all-or-nothing behaviour is unchanged.
A ps item reports `max_skew_ps`, `skew_before_ps`/`skew_after_ps`,
`delay_p_ps`/`delay_n_ps` and `added_ps` alongside the mm fields;
insufficient-amplitude refusals carry `shortfall_ps`, and a ps-containing
call adds `total_added_ps` to the envelope.

Both tuning tools re-measure the board after writing.  A
`pcb_tune_length` item whose pad-to-pad length did not grow by `added_mm`
within its tolerance or whose net's copper islands split, and a skew item
whose measured skew exceeds its band or whose net's copper islands split,
restore the exact pre-call bytes and report `written: false`; a pre-existing
`.bak` is left byte-identical (and its path reported), while a `.bak` the
call created is removed.  The island check compares the net's connected
copper components before and after the write: pad-to-pad length cannot
see a pad-less same-net branch that the write cut from the rest of the
net, and neither can `unconnected_pads`.  The comparison is a partition,
not a count: every surviving node of one pre-write island must map into
one post-write island, so a cut is caught even when another merge keeps
the number of islands the same.  Copper connects where the records touch
(their half-widths overlap), so a branch 0.15 mm off a 0.2 mm track is
part of the net and a branch that a write moves away from its track is a
new island.

The number describing the board that remains keeps its usual name —
`achieved_mm` for tune, `skew_after_mm` for skew — and the discarded
write's measurement is kept separately as `written_length_mm` /
`written_skew_mm`.  A call that writes nothing — a failed save, or a
validation failure that was rolled back — does not leave an item `tuned`:
every item that had a plan becomes `status: "error"` with `added_mm: 0.0`,
the discarded plan's copper is kept in `planned_added_mm`, and
`total_added_mm` is 0.
`written_length_mm` is `null` when no write happened.  The payload
`error` carries the reason the write was undone, including the per-item
measurement failure.

For a ps item the re-measure also covers delay: the ps check is
`current_ps + added_ps` within `tolerance_ps` (tune) or
`skew_after_ps <= max_skew_ps` (skew), and a miss takes the same rollback
path.  `written_delay_ps` mirrors `written_length_mm` and
`written_skew_ps` mirrors `written_skew_mm` (both keep the discarded
write's measurement); `achieved_ps`/`skew_after_ps` describe the board
that remains, and a call that wrote nothing zeroes `added_ps` too while
keeping the discarded plan's `planned_added_ps`.

A rollback can itself fail.  When the board cannot be restored, the
written board stays on disk (`written: true`) and the items keep the
status their validation gave them — they are **not** relabelled as
rolled back, because the tuned copper is what the caller now has.  The
pre-call bytes survive in the `.bak` `save_pcb` wrote, the payload
`warning` always says so (naming that file, whether or not a `.bak`
existed before the call), and a pre-existing `.bak` is not restored,
because its bytes are then the only copy of the pre-call board.  The
caller's own backup bytes are not dropped: a pre-existing `.bak` is
copied to `<backup>.recovered` (or `<backup>.recovered.1`, `.2`, … when
that name is taken — an existing recovery file is never overwritten) and
`warning` names the file that holds them, saying when an older recovery
file was left in place.

A `.bak` restore that fails never silently loses the caller's bytes
either: the same non-colliding `<backup>.recovered[.N]` step is used, and
`warning` names that path and says when an existing recovery file was
left in place.  A failed backup removal or an unreadable pre-existing
backup is reported the same way.  When the board itself is restored,
`written` is `false`; `warning` is absent unless a backup operation had to
be reported.

## Point-to-point copper repair (`pcb_route_points`)

`pcb_route_points` connects two arbitrary points on a net's existing
copper (pads, tracks/arcs, vias) for localized copper repair.  This is
**not an automatic repair tool — the agent decides which segment to
delete and which route to take**; the tool only validates the endpoints,
splits a containing track internally when needed, and routes between the
two points under the same guards and write semantics as pad-to-pad
routing.

```python
await pcb_route_points(
    pcb_path="/path/to/board.kicad_pcb",
    net="VCC",
    start={"x": 30.0, "y": 30.0, "layer": "F.Cu"},
    end={"x": 45.0, "y": 30.0, "layer": "F.Cu"},
    ctx=None,
    width=0.2,            # None -> netclass/DRC track width
    clearance=0.2,        # optional explicit floor/fallback; None -> design rules
    algorithm="pns",      # None -> vision: pns, text-only: astar
    waypoints=None,       # pns-only anchor chain, same schema as pad-to-pad
    dry_run=False,        # True -> preview route + split, write nothing
    options={"via_pairs": (("F.Cu", "B.Cu"),), "turn_penalty": 0.3, "layer_hint": "F.Cu"},
    allow_redundant=False,
    allow_same_net_contact=False,
)
```

Signature and inputs:

* `start` and `end` are `{"x": float, "y": float, "layer": "F.Cu"}` in
  millimetres, **+Y down**, with **CCW-positive on-screen rotation**
  (KiCad PCB convention; no rotation math is added by this tool).
* `net` must exist on the board (declared `(net ...)` table or geometry
  nets).  Each `layer` must be a copper layer the board actually has.
* `width=None` resolves from the netclass exactly as pad-to-pad
  routing; an explicit value is passed through.  Via sizing resolves
  from the board's design rules/netclasses.  `clearance` is the same
  optional explicit minimum/fallback as `pcb_route_pad_to_pad`: default
  `None` leaves `RouteRequest.clearance=None` and uses design rules only;
  with resolvable project rules the effective clearance is
  `max(project_clearance, clearance)`; missing or unavailable rules use the
  explicit value directly; a malformed or corrupt `.kicad_pro` still fails
  loudly; invalid values are rejected before any board lock/lookup/write
  using the same MCP-schema/direct-call validation split as above
  (booleans/strings fail MCP schema validation before the handler; admitted
  non-positive numbers return the structured error).  Stage-C plan requests
  populate `RouteRequest.clearance` from `options.clearance_mm`.
  Board-edge clearance resolves like pad-to-pad: project
  `copper_edge_clearance`, otherwise KiCad default 0.5 mm.
* `algorithm=None` defaults to `"pns"` for vision-capable models and
  `"astar"` for text-only models.  `waypoints` uses the same schema and
  rules as `pcb_route_pad_to_pad` (soft `waypoint` and `via` anchors);
  `astar` with waypoints is rejected with the existing
  `waypoints are only supported with algorithm='pns'` error.
* `options` accepts the same keys and defaults (`via_pairs`,
  `turn_penalty`, `layer_hint`); `layer_hint` is accepted for interface
  parity and has no effect because both endpoint layers are explicit.
* `allow_redundant` and `allow_same_net_contact` must be strict booleans
  (same error messages as `pcb_route_pad_to_pad`).

Endpoint hard validation runs before routing, under the per-board lock,
using the loaded board data (also under `dry_run=True`).  A rejection
never modifies the board, never creates a `.bak`, and returns
`{"error": ..., "reason": ..., "net": ..., "written": false,
"backup_path": null}`.  For each endpoint:

* **Tolerance is 0.01 mm** (`ENDPOINT_TOL_MM`).
* **Pad copper:** any same-net pad on that layer whose real copper
  outline (`_pad_copper`) buffered by 0.01 mm covers the point.  A point
  inside the pad shape keeps the requested anchor; a point within
  0.01 mm *outside* the shape snaps to the nearest point of the pad
  copper boundary.  The real `(ref, pad)` is passed to the router.
* **Via copper:** any same-net via whose barrel touches that layer
  (through vias span every copper layer; blind/buried vias only their
  declared layers) and whose copper disk reaches within
  `diameter / 2 + 0.01 mm`.  The route anchor snaps to the **via centre**.
* **Track/arc copper:** a same-net segment or arc on that layer whose
  copper covers the point within `width / 2 + 0.01 mm`, measured to the
  segment or the **true circular arc curve (never the chord)**.  If the
  point is within 0.01 mm of an existing same-net vertex (segment
  endpoint or arc start/end on that layer), the anchor snaps to that
  exact vertex and **no split** happens.  Otherwise the point must also
  be within 0.01 mm of the segment/arc **centreline**: it snaps to the
  projection and plans an internal split there.  A point on track/arc
  copper but more than 0.01 mm from the centreline (for example on the
  flank of a wide track) is rejected with a clear error naming the
  endpoint, kind, net, layer and distance from the centreline.
 * **Precedence:** pad > via > existing same-net vertex (nearest, with
   lexicographic `(x, y)` tie-break) > segment/arc interior.  A point on
   no same-net copper of the declared layer is rejected (`reason:
   "endpoint_not_on_copper"`); unknown net, wrong/non-copper layer and
   malformed endpoint dicts are rejected before any routing/writing.

Endpoint-validation rejections return `{"error": ..., "reason": ...,
"net": ..., "written": false, "backup_path": null}` (plus
`"endpoint": "start" | "end"` when one endpoint failed).  The emitted
`reason` tokens are:

* `"invalid_endpoint"` — malformed endpoint dict, coordinate or layer
  value, or an internal split geometry error.
* `"unknown_net"` — `net` is neither declared nor present in board
  geometry.
* `"endpoint_layer_mismatch"` — declared `layer` is not a copper layer of
  the board, or the point lies on `net` copper only on a different layer.
* `"endpoint_not_on_copper"` — no same-net copper on the declared layer
  within 0.01 mm.
* `"endpoint_off_centreline"` — the point is on same-net track/arc copper
  but more than 0.01 mm from its centreline.
* `"unsplittable_arc"` — the point resolves inside a degenerate or
  geometrically unsplittable arc.

Internal split behavior (not a public split tool; no
`pcb_split_track`/trim/interval-delete tool is added and
`pcb_delete_tracks` is unchanged):

* When an endpoint resolves to the interior of a same-net
  `(segment ...)` or `(arc ...)`, that exact record (matched by
  net/layer/width/endpoints, first in document order) is replaced in
  memory by two records split at the snapped point.
* **Segment:** original-start -> P and P -> original-end, same net,
  layer and width; total length is unchanged and connectivity is
  preserved.  P becomes a real vertex.
* **Arc:** `(arc (start) (mid1) (P))` and `(arc (P) (mid2) (end))` on
  the same net/layer/width and original circle/sweep direction, with
  each midpoint at half the sub-arc sweep.  Total arc length is
  preserved (verified within 1e-6 mm) and both sub-arcs lie on the
  original circle.  A degenerate or geometrically unsplittable arc is
  rejected with a clear error naming the arc/net/layer/point and
  "cannot split arc"; broken geometry is never silently written.
* Splits apply sequentially, start endpoint first then end endpoint; if
  both endpoints split the same original record, the second record's
  `original` is the then-current half, and its generated endpoints are
  real vertices visible to `list_tracks` and removable with
  `pcb_delete_tracks`.
* For a real write, the split plan is applied to the freshly loaded
  board before route copper is appended, so split and route commit in
  one atomic write/`.bak`.  If the matching original node cannot be
  found in the fresh data, the call returns a clear error and writes
  nothing.
* `dry_run=True` applies the same split computation to in-memory data
  for the preview and same-net contact check, and reports
  `split_count`/`splits`; the board file stays byte-identical and no
  `.bak` is created.

Connectivity guards and opt-ins (same `#482` semantics as pad-to-pad):

* **Pre-check (`already_connected`):** under the lock before routing
  (also `dry_run=True`), `points_connected` checks whether the two
  snapped endpoint anchors already share a copper island on `net`
  (tracks, arcs, vias, pads, or a filled pour).  If so the call is
  refused with `reason: "already_connected"`, `net`, `written: false`,
  `backup_path: null` unless `allow_redundant=True`.
* **Same-net contact:** after routing and before writing (also
  `dry_run=True`), new route copper (segments/arcs/vias) touching
  existing same-net copper away from the endpoint regions is refused
  with `reason: "same_net_contact"` and
  `collision: {"kind": "track" | "via" | "pad", "layer": "...",
  "location": [x, y]}` unless `allow_same_net_contact=True`.  The check
  runs against the board data with the planned splits applied in
  memory, so the split halves are existing copper.  Exemptions: a pad
  endpoint subtracts the containing pad's copper shape; a via endpoint
  exempts the via's copper disc; a track/arc endpoint exempts a small
  cap around the snapped anchor of radius
  `max(new route segment width, endpoint copper width) + 0.01 mm`.
  Arcs are included as same-net obstacles (`kind: "track"` unless a via
  is involved).
* **Composition:** `allow_same_net_contact=True` always allows the
  branch/merge.  For a net that the pre-check found already connected,
  `allow_redundant=True` also exempts that net from the same-net contact
  guard for this call (so the old force-reroute behavior works with
  `allow_redundant=True` alone).  For a net that was *not* already
  connected, `allow_redundant=True` alone still rejects contact with
  `same_net_contact`.
* **Post-write validation:** for real writes, `_commit_board_with_postcheck`
  re-reads the written board and checks (1) the pre-write copper-island
  partition was not split and the island count did not increase
  (`_connectivity_error(before_islands, copper_components(pcb_path, net),
  net)` captured from the pre-write board before split/route), and
  (2) `points_connected(pcb_path, net, start_anchor, end_anchor,
  start_layer=..., end_layer=...)` is true (the point-specific
  endpoint-attachment check, even with `allow_redundant=True`).  Failure
  restores the exact pre-call board bytes and pre-existing `.bak`
  state and returns the #482 rollback envelope with `reason:
  "connectivity_regression"`, `written`, `restored`, `backup_path` and
  `warning`.

Success response shape is the `pcb_route_pad_to_pad` response (`segment_count`,
`segments`, `arc_count`, `arcs`, `shoved`, `corner_mode`, `algorithm`,
`via_count`, `vias`, `layers_used`, `start`, `end`, `via_sites`,
`waypoint_violated`, `violated_waypoints`, `strategy`, `backup_path`,
`pcb_path`, `dry_run`) **plus** `split_count` and `splits`.  `start`/`end`
are the actual route endpoints used (snapped points when snapping
happened) as `[x, y]`.  `splits` holds one record per internal split in
application order (start endpoint first, then end endpoint):

```json
{
  "kind": "segment",
  "point": [x, y],
  "net": "VCC",
  "layer": "F.Cu",
  "width": 0.2,
  "original": {"x1": ..., "y1": ..., "x2": ..., "y2": ..., "width": 0.2, "layer": "F.Cu", "net": "VCC"},
  "parts": [
    {"x1": ..., "y1": ..., "x2": ..., "y2": ..., "width": 0.2, "layer": "F.Cu", "net": "VCC"},
    {"x1": ..., "y1": ..., "x2": ..., "y2": ..., "width": 0.2, "layer": "F.Cu", "net": "VCC"}
  ]
}
```

For `kind == "arc"`, `original` and each `parts` entry use the response
`arcs` shape (`start`, `mid`, `end`, `width`, `layer`, `net`).  `parts[0]`
is original-start -> point and `parts[1]` is point -> original-end.

Locking, atomic write, `.bak` backup, identity/external-change conflict
(`board changed during routing; nothing written`), cancellation and PNS
shove semantics reuse the exact `pcb_route_pad_to_pad` machinery; a
failure shape is `{"error": ...}` (with optional `failed_path`), never
written and never creating a `.bak`.

### Repair workflow (agent-driven)

`pcb_route_points` is **not an automatic repair** — the agent decides
which segment to delete and which route to take:

1. Locate the break or bad copper with `list_tracks` / `get_ratsnest`.
2. Remove the bad copper with `pcb_delete_tracks` and/or use
   `pcb_route_points` from an interior point to split a track; the split
   creates real endpoints that are visible to `list_tracks` and can be
   removed with `pcb_delete_tracks`.
3. Call `pcb_route_points` between the dangling break endpoints, pads,
   vias or arbitrary points on existing same-net copper.  Endpoint
   validation and the connectivity/contact guards run automatically.
4. Review independently with `run_drc_check` and iterate on any findings.

## Connectivity guards

`pcb_route_pad_to_pad`, `pcb_route_diff_pair` and `pcb_route_points` run
three connectivity guards by default.  They also run for `dry_run=True`:
a rejected preview never writes the board or creates a `.bak`.

Before routing, under the per-board route lock, the tool checks whether
the requested endpoint pads are already electrically connected on the
net — by a direct track, by multi-hop copper through a third pad, or
through a filled zone/pour (`pads_connected`, the same graph/pour rule
as length measurement).  If they are, the call is refused with
`reason: "already_connected"`, the offending `net`, `written: false`
and `backup_path: null`.  For `pcb_route_diff_pair`, either member net
(`net_p` or `net_n`) being already connected refuses the whole pair and
the message/`net` names which one.  For `pcb_route_points`, the same
pre-check runs on the two snapped endpoint anchors through
`points_connected` (including filled pours); pass `allow_redundant=True`
to skip this pre-check and force a redundant reroute.

After the route is computed and before writing, the tool rejects new
copper (`segments` / `arcs` / `vias` from this route) that touches
existing copper of the **same net** (track, arc, via or pad) anywhere
outside the route's endpoint pads.  For `pcb_route_points`, the
endpoint regions exempt the containing pad copper shape, a via endpoint's
copper disc, or a small track/arc endpoint cap (radius `max(new route
segment width, endpoint copper width) + 0.01 mm`) around the snapped
anchor; the check runs against the board data with planned splits
applied.  This catches accidental same-net loops/parallel copper that
DRC normally does not flag.  New track
rectangles use the world model's flat-ended track geometry, and through
vias are checked on every copper layer of the board (blind/buried vias
on their explicit layers).  A hit returns `reason: "same_net_contact"`,
the `net`, and `collision: {"kind": "track" | "via" | "pad", "layer": "...",
"location": [x, y]}`; the layer and point come from the actual
intersection.  `collision.kind` is `"via"` whenever either side is a
via, while the error text still names the actual new and existing
kinds (for example, `new via touches existing same-net track` or `new
track touches existing same-net via`).  For a differential pair the two
nets are checked against their own same-net copper.

The two opt-ins compose as follows: when `allow_redundant=True` is
passed and a net is found already connected by the pre-check, that net
is also exempt from the same-net contact check for this call, so the
old force-reroute behavior works with `allow_redundant=True` alone
(including a direct existing track).  For a net that was *not* already
connected, `allow_redundant=True` does not exempt it: same-net contact
still rejects with `same_net_contact` unless
`allow_same_net_contact=True` is also passed.  Use
`allow_same_net_contact=True` only for an intentional branch or merge
onto existing copper.

After a real write, the board is re-read and validated before success
is reported: each affected net's copper islands must not increase and no
pre-write island may split (the same partition rule as length tuning),
and the two endpoint pads must now be connected on each net (also with
`allow_redundant=True`, a route that still fails to attach its endpoints
is rejected).  For `pcb_route_points` the same post-write check verifies
the copper-island partition and that `points_connected` is true for the
two snapped endpoint anchors (its point-specific endpoint-attachment
check).  A failed post-write check restores the exact pre-call
board bytes and the pre-existing `.bak` state (a `.bak` the call created
is removed; an existing `.bak` is left byte-identical).  The failure
returns `reason: "connectivity_regression"` with `written`, `restored`,
`backup_path` and `warning`, and `error` carries the underlying
connectivity message.  Successful writes keep their original response
shape with no `reason` key.

Both opt-in parameters are top-level keyword arguments, default `false`,
and must be JSON booleans; a non-boolean value (for example `"yes"` or
`1`) is rejected with `allow_redundant must be a bool` /
`allow_same_net_contact must be a bool` before anything runs.

## Single-layer routing

```python
await pcb_route_pad_to_pad(
    pcb_path="/path/to/board.kicad_pcb",
    ref_a="R1", pad_a="2",
    ref_b="C1", pad_b="2",
    net="VCC",
    width=0.5,                      # optional; uses netclass track width if omitted
    clearance=0.1,                  # optional floor/fallback; None uses design rules
    options={"layer_hint": "F.Cu"}, # optional; preferred layer for thru-hole pads
)
```

Interface v3: the VLM control knobs — ``waypoints``, ``dry_run`` — are
top-level parameters (defaults ``None`` / ``False``); board-stable
config and rare tweaks (``layer_hint``, ``via_pairs``,
``turn_penalty``) bundle into ``options``.  The strategy is fixed:
``"shove"`` (the walkaround-only variant and the ``strategy`` /
``corner_mode`` / via-size / ``grid_resolution`` parameters were removed
2026-10-10 — corner shape is fixed mitered45 and via sizes resolve from
the board's design rules and netclasses).  `clearance` is an optional
explicit floor/fallback (default `None` resolves from design rules;
`max(project_clearance, explicit)` when project rules resolve; explicit
only when rules are unavailable; malformed `.kicad_pro` still fails
loudly), not an unrestricted knob; `pcb_route_diff_pair` is unchanged.

The router walks the pad-exit points of `R1.2` and `C1.2` and A*'s a
visibility graph over the obstacle-free regions.  The track is added
to the board on the same layer as the source pad.  Obstacles include:

* Same-net tracks are *not* obstacles (you are extending them).
* Footprint courtyards for components other than the two endpoints.
* Existing tracks of *other* nets.
* Keepout zones on the active layer.

A track *displaced* by the shove stage is foreign to the route's own
net: it must keep full DRC clearance from every piece of route-net
copper (pads — including the route's endpoint pads — tracks, and vias),
so a shove can never land it on the route it is clearing a path for.
Such a displacement is re-audited before the route is returned; if no
clean displacement exists the route detours or fails loudly.

Only copper on the requested routing layer blocks a single-layer route;
copper on other layers is a parallel plane and is ignored.  The board
bounds check exempts the two endpoint pads' rectangles: a pad whose
copper straddles the board edge (edge-mounted connectors) is a legal
terminus, even though the track must otherwise stay inside the
Edge.Cuts outline with its copper edge at least the effective board-edge
clearance (`width / 2 + edge_clearance`) from the outline and cutouts.
The outline includes Edge.Cuts profiles drawn *inside* footprints — an
edge-mounted connector (e.g. a card bay)
describes the notch it sits in with its own Edge.Cuts items, and that
region is real board area, so tracks may run into it.

## Multi-layer routing (via insertion)

If the source and destination pads are on different copper layers (e.g.
an SMD pad on F.Cu and an SMD pad on In1.Cu), the router inserts vias to
reach the destination.  Specify the via layer pairs the router is
allowed to use:

```python
await pcb_route_pad_to_pad(
    pcb_path="/path/to/board.kicad_pcb",
    ref_a="R1", pad_a="2",
    ref_b="U1", pad_b="5",
    net="VCC",
    options={"via_pairs": (("F.Cu", "B.Cu"), ("B.Cu", "In1.Cu"))},
)
```

Layer selection is automatic: SMD/connect pads use their fixed layer;
thru-hole pads (`*.Cu`) pick a shared copper layer, preferring the
`options["layer_hint"]` value when it is valid.  When both pads are
thru-hole and share a layer, the route stays on a single layer (no
vias).

### Response shape

The tool returns a dict with these keys (in addition to the keys for
the single-layer case):

| Key | Type | Description |
| --- | --- | --- |
| `via_count` | `int` | Number of vias written to the board. |
| `vias` | `list[dict]` | Each dict has `x`, `y`, `diameter`, `drill`, `layers` (`[from, to]`), and `net`. |
| `layers_used` | `list[str]` | Ordered, deduplicated list of layers the path traversed. |

### Via cost

The default via cost is `2.0 + 0.5 * n` millimetres, where `n` is the
number of vias the route has already taken.  A two-via path costs
`2.0 + 2.5 = 4.5 mm` of via overhead.  This biases the router toward
fewer-layer solutions when both are viable.

### Adding vias

Use ``pcb_add_vias`` to drop one or more through-hole vias.  Pass a
single-element list for a one-off via, or many for ground-plane
stitching / fan-out.  All vias are written in a single PCB rewrite
with one ``.bak`` covering the whole batch.

```python
# Single via
await pcb_add_vias(
    pcb_path="/path/to/board.kicad_pcb",
    vias=[{"x": 40.0, "y": 25.0, "net": "GND"}],
)

# Many vias (ground stitching / fan-out)
await pcb_add_vias(
    pcb_path="/path/to/board.kicad_pcb",
    vias=[
        {"x": 30.0, "y": 35.0, "net": "VCC"},
        {"x": 40.0, "y": 35.0, "net": "GND", "diameter": 1.0, "drill": 0.5},
        {"x": 50.0, "y": 35.0, "net": "GND", "layers": ("F.Cu", "In1.Cu")},
    ],
)
```

Each descriptor accepts optional ``diameter`` (default 0.8), ``drill``
(default 0.4), ``layers`` (default ``("F.Cu", "B.Cu")``); only
``x``, ``y`` and ``net`` are required.  An empty list is a no-op (no
write, no backup).  An invalid descriptor (missing ``net``,
non-numeric coordinate, etc.) rejects the *whole* batch and leaves
the file untouched.

#### Pre-flight checks

Before any write, every via is checked against:

* the matching ``.kicad_pro`` — the via's ``net`` must resolve to a
  netclass (or fall back to ``Default``), and the requested
  ``diameter`` / ``drill`` must not exceed that class.  Missing
  ``.kicad_pro`` is a hard error: there is no silent skip.
* the project-level DRC rules in ``board.design_settings.rules`` —
  ``min_via_size`` and ``min_through_drill`` are lower bounds on the
  via dimensions; ``min_via_annular_width`` is the lower bound on
  ``(diameter - drill) / 2``; ``min_clearance`` is the minimum
  copper-to-copper distance (the via pad ring is buffered by this
  before the collision check);   ``hole_to_hole_min`` is the minimum
  centre-to-centre distance between this via's hole and every
  existing via's hole (and every other via in the same batch);
  ``copper_edge_clearance`` keeps the via's copper edge
  (``diameter / 2 + copper_edge_clearance``) inside the board outline
  and away from Edge.Cuts cutouts.
* the board geometry — the via's pad ring must not overlap any
  footprint courtyard, other-net track/via, or zone keepout, and
  must stay inside the board outline and cutouts with the effective
  ``copper_edge_clearance``.  Stage-C via checks also receive the plan's
  effective edge clearance and use
  ``max(project_copper_edge_clearance, edge_clearance_mm)`` so an
  explicit option can never weaken project rules; coverage is checked
  against the true outline polygon / connected footprint bays and
  cutouts, not just the bounding box.

Any violation rejects the whole batch and leaves the file
untouched.  The error response includes a `violations` array with
`index` (the position in the input list), `kind`, and `message`
fields per violation, plus a single concatenated `error` string
for the human-readable summary.

## Concurrency, cancellation, and per-board serialization

Routing is CPU-bound: a hard route can take tens of seconds.  The
streamable-http server therefore runs the router on a worker thread
(`asyncio.to_thread`), not on the event loop.  While a route computes,
the same session (and other sessions) can keep calling fast tools —
`get_ratsnest`, board queries, renders — and they answer normally.
Failure-evidence rendering also runs in that worker, serialized with
all other matplotlib renders (see below).

The write path: reload the board (`load_pcb`), append
segments/arcs/vias, apply shoves, and save with the usual `.bak`.
`load_pcb` and the load-time fingerprint run together in the dedicated
**board-I/O pool** (`board-io`, `max_workers=4`; `_load_with_identity`:
load first, then hash the file).  This pool is separate from the routing
default executor: a finished route must not queue its typical
(sub-second to a few seconds) board load behind other sessions' long
routes.  The per-board lock is held
across the whole write path.

The pre-load fingerprint awaits are **early-exit checks only**: another
coroutine on the same loop may write the board while they wait.  The
correctness guarantee is the **synchronous final check** on the event-loop
thread, executed after the new copper is assembled and immediately before
`save_pcb`, with no `await` between them.  A same-loop coroutine writer
therefore has no insertion point after that hash; a marker written during
the load await makes the final digest differ and the route returns
`{"error": "board changed during routing; nothing written"}` with no
`.bak`.

Costs (ranges across repeated runs, measured on a ZFS scratch directory;
node counts are top-level S-expression nodes):

| board | nodes | `load_pcb` | `save_pcb` | final hash |
|---|---:|---|---|---|
| test fixture (5 KB, in-repo) | 13 | 1.8-7.4 ms | 10.5-150.7 ms | 0.05-0.10 ms |
| real board (474 KB / 463 KiB, external) | 421 | 171-266 ms | 234-266 ms (ZFS) | 1.06-1.25 ms |
| synthetic (6.1 MB, generated) | 70,013 | 3.33-3.48 s | 4.08-4.40 s | 14.7-15.3 ms |

The fixture row is reproducible from this repo.  The 474 KB row is an
external real board and the 6.1 MB row is a generated 70k-segment board;
they are not in the test fixtures.  `save_pcb` is filesystem- and
fsync-jitter-sensitive: the fixture ranged 10.5-150.7 ms, and the 474 KB
board measured 234-266 ms on ZFS vs 322-342 ms on ext4.  Treat these as
observed ranges, not fixed promises.  `load_pcb` runs in the board-I/O pool; `save_pcb` still runs on
the event loop (pre-existing behaviour), and the final hash shares that
synchronous segment, so the loop stall at the write is the final-hash time
plus the save time — e.g. roughly 4.1-4.4 s for the 6.1 MB synthetic
board.  The loop can also see GIL time from the parse while the load
worker runs.

Remaining TOCTOU window: another OS thread or process can write during
the final hash itself or after it and before `save_pcb` finishes (a few
milliseconds to seconds depending on board size), and board-writing tools
other than routing do not take the per-board lock.  In particular, an
atomic `os.replace` can land after the final check's `open()` but before
its read completes, so the check can still return the old digest; the
window starts *during* the final read, not only after it returns.  This
is an upper bound, not a complete multi-writer elimination.

**Per-board serialization.** Two routes on the *same* board are
serialized: the second waits until the first has finished computing
*and* written its copper, so it always routes against the file that
contains the first route's tracks.  This is per process: two MCP server
processes routing the same board still race with each other.  Two
routes on *different* boards run concurrently on separate worker
threads, bounded by the asyncio default executor (`min(32, CPU+4)`
threads).  The lock is keyed by the canonical real path of the
`.kicad_pcb`.  If a route is cancelled, ownership of the lock passes to
the scheduled worker.  The worker future is shielded from the request
cancellation, so even a route cancelled while its thread is still
*queued* starts eventually, sees the already-set token at its first
checkpoint, exits, and releases the lock from its `finally`.  The lock
therefore stays held until that worker actually stops (never released
under a still-running route), and a later same-board route cannot start
underneath it.  If the executor is saturated the queued worker releases
as soon as it gets a thread.

**Cancellation.** A client disconnect or an MCP
`CancelledNotification` cancels the request; the handler raises the
cancel token, and the worker stops at its next checkpoint.  Checkpoints
cover candidate/via-pair retries, `build_world_model` (every 64
processed items) and the same-net pad scan (per item), obstacle
inflation, A* expansion (time-gated every ~10 ms), grid-map
rasterisation (including the gx inner loop), its board fence, walkaround
iterations, lane probing, shove rounds, shove track-chain merging
(measured max gap 15.7 ms over a 3.4 s 1500-segment merge), Dijkstra
heap pops, visibility-graph chunks, via checks, and every
post-processing pass.

Checkpoint budget by path (same 4-core machine, under load):

* Normal routes (coarse 0.5 mm hierarchy grids, fixture/postprocess
  work): the board-sized budget route measured **53 ms** (pre-fix:
  407 ms); the 100 ms headline applies here.
* 0.1 mm grid build (800×600 mm, 48 M cells, bytearray): first
  checkpoint 0 ms, adjacent max **11 ms**, cancellation delay
  **11-12 ms** at 0.2 s / 1.0 s; total build 6.6 s.
* Board-sized 0.1 mm `shortcut_path` / `snap_to_45_path_safe`: first
  checkpoint 0 ms, adjacent max **19.4-20.4 ms** (measured with a
  780 mm-long obstacle on the board-sized fixture; still <50 ms).
* These are measured values and regression guards, not universal SLOs:
  `test_route_cancel_budget.py` enforces `max_gap < 150 ms` only for an
  adjacent-pad route across a board-sized bbox, and
  `test_cancel_pns_returns_within_budget` enforces cancel-to-return
  `< 150 ms` for a small PNS route.  A* is not covered by either budget;
  large A* keeps the ~0.2 s resize stalls / up to ~0.65-0.70 s delay
  described below.
* A* search larger than ~1 M expanded states: a CPython dict/set resize
  inside one expansion stalls a single iteration for **~0.2 s
  (measured 188-197 ms)**; with several resizes the worst observed
  cancellation delay is **~0.65-0.70 s** (2040×1340, g_score/parent
  reaching 5.59 M entries, ~22-24 s total).  This is an uncancellable
  container operation; it is deliberately **not** fixed with
  preallocated arrays (hundreds of MB) in this change.

A cancelled route never writes the board and never creates a `.bak`;
the client observes the request as cancelled (no tool payload
arrives).  A cancellation that arrives while the handler waits for the
per-board lock propagates immediately without leaking the lock.  A
cancellation delivered while the handler awaits the route discards even
a just-finished result and writes nothing.

**Matplotlib renders are serialized process-wide.** pyplot's figure
manager and rcParams are global, so `render_board`, `render_route_attempt`
(including failure evidence from a routing worker) share one process-wide
`RLock` for the whole figure lifetime.  `render_board` is itself called
through `asyncio.to_thread` from `export_pcb_layer_image`, so waiting for
that lock happens in a worker: a failure render blocks other renders,
never the event loop.

**Known limitation.** Only the routing tool takes the per-board lock;
the other board-writing tools do not.  Editing the same board while a
route is computing is therefore not serialized against it.  The stale
snapshot check above refuses the write in that case.  A shove
displacement whose original track is no longer present in the freshly
loaded board is skipped, so a concurrent deletion cannot be resurrected.
The route geometry itself is based on the board snapshot taken when the
request started — a pad moved mid-route is not seen until the next
routing call.

**Transport coverage.** Cancellation is exercised end-to-end through a
FastMCP in-memory session close (the analogue of a streamable-HTTP
disconnect).  fastmcp's client does *not* send `notifications/cancelled`
when a caller merely cancels its own task, so a client that keeps the
connection open and walks away is not covered by any server-side signal.

## Failure modes

| Failure | Meaning |
| --- | --- |
| `RouteFailure: Pad <ref>/<pad> not found` | No pad with that name exists on the footprint.  A pad that exists but has no copper on the requested layer fails with the layer-naming error below instead. |
| `RouteFailure: Pad <ref>/<pad> has no copper shape on layer '<layer>'` | The pad exists, but no same-named pad has a copper shape on the requested layer. |
| `RouteFailure: No obstacle-avoiding path from <a> to <b> across layers [...]` | No combination of exit points / via transitions yields a clear path.  Check obstacles and via pairs. |
| `RouteFailure: Via at (x, y) would extend outside the board` | At least one via pad does not fit inside the Edge.Cuts board outline.  Move the route or shrink the board. |
| `RouteFailure: Final DRC check failed ... comes within <d> mm of pad <ref>.<pad> (net <net>)` | The final audit found route copper closer than the required clearance.  Pad identities (`ref.number`) make the offender locatable; the route's own terminal pads are exempt by identity (regardless of their net metadata), and only the instance touching the route endpoint. |

The tool returns `{"error": "..."}` on any of the above; the board
file is **not** modified on failure.  When the router has the failed
polyline, the response also carries `failed_path` (a list of
`{"x": ..., "y": ...}` points) for inspection — it is never written to
the board or backed up.

A footprint may declare several pads with the same name — edge-connector
fingers sharing a net, e.g. a micro:bit edge connector exposing several
`3v3` pads (SMD fingers plus one thru-hole pad).  The router resolves
the pad by the requested layer: routing to `U11/3v3` on `B.Cu` targets
the same-named pad whose copper is actually on `B.Cu` (typically the
thru-hole pad), not merely the first occurrence in the footprint.  A
thru-hole pad's center is a valid track terminus — the plated barrel
carries the connection.

### Same-net pad copper and drill holes

The world model drops same-net pad copper entirely (the route must be
able to land on its own endpoint pads).  The router re-adds every
same-net pad as a transit obstacle on the copper layers it covers so
the track never overlaps other same-net pad copper — it terminates on
the endpoint pad only and connects to other same-net pads by separate
tracks later.  Buffer is ``width/2 + clearance``: the track edge must
keep a full clearance gap from the pad copper, same as for any other
obstacle.  If this makes the route impossible at the requested width,
that is the correct answer — try a narrower track.  The two endpoint
pads are exempt on their own terminal layers so the track can
start/end at their centres; a same-net thru-hole pad's drill hole is
covered by its pad-copper obstacle (non-endpoint pads), so a track
never crosses a hole the drill physically severs.

Vias must never land on any same-net pad face (a DFM defect: solder
wicking, annular-ring breakout).  Via-forbidden zones cover **every**
same-net pad, not just the two endpoint pads — a multi-layer route's
vias are kept off all same-net fingers and annuli.
