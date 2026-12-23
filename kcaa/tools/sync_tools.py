"""Schematic-to-PCB synchronisation tools for KiCad MCP server.

``sync_pcb_from_schematic`` is the sole schematic-to-board sync entry.  It
rewrites the ``.kicad_pcb`` file directly from the schematic netlist with no
running KiCad instance, so the result is a deterministic, assertable board
state.  Single-page roots keep the legacy root-page path; hierarchical
multi-sheet roots sync every reachable page with per-component sheet links
and full hierarchical net names.
"""

import os
import re
from typing import Any
import uuid

from fastmcp import Context, FastMCP
import sexpdata

from kcaa.tools.pcb_library_tools import (
    _find_footprint_mod_path,
    _place_many_footprints,
)
from kcaa.utils.netlist_parser import (
    extract_hierarchy_netlist,
    extract_netlist,
    schematic_has_child_sheets,
)
from kcaa.utils.pcb_footprint_utils import (
    create_fp_property,
    find_footprint,
    get_fp_property,
    get_fp_reference,
    iter_footprint_nodes,
    set_fp_property,
)
from kcaa.utils.pcb_library_utils import parse_kicad_mod
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.project_resolution import project_name
from kcaa.utils.sexp_utils import sym_str as _sym

# Placement grid for freshly added footprints: a deterministic vertical
# column (10 mm spacing, +Y down).  Layout optimisation is not performed.
_PLACE_SPACING_MM = 10.0

# The sheet-association properties written for every synced footprint.
_SHEET_LINK_PROPERTIES = ("Sheetfile", "Sheetname", "path")


def _result(
    success: bool,
    dry_run: bool,
    *,
    added: list[dict[str, Any]] | None = None,
    updated: list[dict[str, Any]] | None = None,
    unchanged: list[str] | None = None,
    unmatched: list[dict[str, Any]] | None = None,
    missing_nets: list[dict[str, Any]] | None = None,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    """Build the canonical return payload with every bucket defaulted."""
    return {
        "success": success,
        "dry_run": dry_run,
        "added": added or [],
        "updated": updated or [],
        "unchanged": unchanged or [],
        "unmatched": unmatched or [],
        "missing_nets": missing_nets or [],
        "errors": errors or [],
    }


def _pad_sort_key(pad_no: str) -> tuple[Any, Any]:
    """Numeric-aware pad ordering: ``"2"`` before ``"10"``."""
    try:
        return (0, int(pad_no))
    except (TypeError, ValueError):
        return (1, pad_no)


def _pad_net_map_for(nets: dict[str, Any], ref: str) -> dict[str, str]:
    """Build ``{pad_number: net_name}`` for *ref* from the netlist nets.

    ``nets`` maps a net name to its ``{"component", "pin"}`` members; a pin
    is keyed by its pad number.  The result is ordered by pad number so the
    returned buckets are stable.
    """
    result: dict[str, str] = {}
    for net_name, members in nets.items():
        for member in members:
            if member.get("component") == ref and member.get("pin"):
                result[str(member["pin"])] = net_name
    return dict(sorted(result.items(), key=lambda kv: _pad_sort_key(kv[0])))


def _read_pad_net(pad: list[Any]) -> str:
    """Return a pad's net name, or ``""`` when it has no ``(net ...)`` node.

    Reads the KiCad 10 name-only ``(net "<name>")`` reference.  The numeric
    ``(net <id> "<name>")`` dialect (KiCad ≤9) is tolerated on read: the
    trailing string is the name.
    """
    for sub in pad:
        if isinstance(sub, list) and len(sub) >= 1 and _sym(sub[0]) == "net":
            for value in reversed(sub[1:]):
                if isinstance(value, str):
                    return value
            return ""
    return ""


def _read_pad_nets(fp_node: list[Any]) -> dict[str, str]:
    """Return ``{pad_number: net_name}`` for every pad of *fp_node*."""
    result: dict[str, str] = {}
    for child in fp_node:
        if isinstance(child, list) and len(child) > 1 and _sym(child[0]) == "pad":
            result[_sym(child[1])] = _read_pad_net(child)
    return result


def _set_pad_net(pad: list[Any], net_name: str) -> None:
    """Replace (or add) a pad's ``(net "<name>")`` node, name-only form."""
    net_node = [sexpdata.Symbol("net"), net_name]
    for i, sub in enumerate(pad):
        if isinstance(sub, list) and len(sub) >= 1 and _sym(sub[0]) == "net":
            pad[i] = net_node
            return
    pad.append(net_node)


def _set_pad_nets(fp_node: list[Any], pad_net_map: dict[str, str]) -> None:
    """Assign nets to the pads of *fp_node* whose number is in the map.

    Pads absent from *pad_net_map* are left untouched, so a footprint's
    unmapped pads (e.g. a thermal pad with no schematic pin) keep their
    current net instead of being silently cleared.
    """
    for child in fp_node:
        if isinstance(child, list) and len(child) > 1 and _sym(child[0]) == "pad":
            pad_no = _sym(child[1])
            if pad_no in pad_net_map:
                _set_pad_net(child, pad_net_map[pad_no])


def _footprint_pad_numbers(mod_path: str) -> list[str]:
    """Return the pad numbers declared by the ``.kicad_mod`` at *mod_path*."""
    info = parse_kicad_mod(mod_path)
    return [pad["number"] for pad in info.get("pads") or []]


def _sheet_link_values(schematic_path: str) -> dict[str, str]:
    """Return the legacy single-page sheet-link convention.

    This helper is used by ``sync_pcb_from_schematic`` only for single-page
    schematics (roots with no sheet symbols).  It is a historical
    single-page convention, **not** the KiCad exported sheet association:
    multi-page roots use each component's exported metadata instead (KiCad
    10.0.6 reports ``Sheetname="Root"`` on the root page).

    - ``Sheetname`` — the owning project's stem from the shared
      ``project_name`` helper (the same-directory ``.kicad_pro`` preferring
      a stem match, else the nearest enclosing ancestor project), or
      ``"Root"`` when no project is found.
    - ``Sheetfile`` — the schematic file name (``os.path.basename``).
    - ``path`` — ``"/"`` (the root sheet path).
    """
    project = project_name(schematic_path)
    return {
        "Sheetfile": os.path.basename(schematic_path),
        "Sheetname": project or "Root",
        "path": "/",
    }


def _is_relative_sheet_file(value: str) -> bool:
    """True when *value* is a safe POSIX-style relative path (no traversal)."""
    if not value or value.startswith("/") or "\\" in value:
        return False
    if os.path.isabs(value):
        return False
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    first = parts[0]
    return not (len(first) >= 2 and first[0].isalpha() and first[1] == ":")


def _component_sheet_fields(comp: dict[str, Any]) -> dict[str, str]:
    """Return sanitized per-component ``sheet_path``/``sheet_file``/``sheet_name``.

    ``sheet_file`` is blanked unless it is a safe relative path (component
    export values may be parent-page relative for nested sheets), so an
    unresolved absolute host path can never be echoed in the tool result.
    """
    sheet_file = str(comp.get("sheet_file") or "")
    if not _is_relative_sheet_file(sheet_file):
        sheet_file = ""
    return {
        "sheet_path": str(comp.get("sheet_path") or ""),
        "sheet_file": sheet_file,
        "sheet_name": str(comp.get("sheet_name") or ""),
    }


def _component_sheet_link(comp: dict[str, Any]) -> dict[str, str] | None:
    """Return the per-component sheet-link values, or ``None`` when invalid."""
    sheet_file = str(comp.get("sheet_file") or "")
    sheet_name = str(comp.get("sheet_name") or "")
    sheet_path = str(comp.get("sheet_path") or "")
    if not sheet_file or not sheet_name or not sheet_path:
        return None
    if not _is_relative_sheet_file(sheet_file):
        return None
    return {"Sheetfile": sheet_file, "Sheetname": sheet_name, "path": sheet_path}


_SYSTEM_ROOT_NAMES = (
    "home",
    "Users",
    "tmp",
    "var",
    "private",
    "mnt",
    "opt",
    "root",
    "srv",
    "etc",
    "usr",
    "dev",
    "proc",
    "workspace",
    "data",
)
_SYSTEM_ROOT_PREFIXES = tuple(f"/{name}/" for name in _SYSTEM_ROOT_NAMES)
_POSIX_ABS_PATH_TOKEN = re.compile(
    r"(?<![\w.])(?:"
    + "|".join(re.escape(prefix) for prefix in _SYSTEM_ROOT_PREFIXES)
    + r")[^\s;,:)='\"]*"
)
_DRIVE_PATH_TOKEN = re.compile(r"(?<![\w])[A-Za-z]:[\\/][^\s;,:)='\"]*")


def _redact_local_paths(message: str, schematic_path: str, pcb_path: str) -> str:
    """Redact host-specific paths in a multi-page diagnostic.

    Known schematic/PCB/home directories are replaced first; any remaining
    absolute-looking host paths are then redacted only for known POSIX root
    prefixes or Windows drive paths, so net names such as ``/Power/LOCAL``
    and ``/SIG`` stay intact.
    """
    directories: set[str] = set()
    for path in (schematic_path, pcb_path):
        directories.add(os.path.dirname(os.path.abspath(path)))
        try:
            directories.add(os.path.dirname(os.path.realpath(path)))
        except OSError:
            pass
    home = os.path.expanduser("~")
    directories.add(home)
    try:
        directories.add(os.path.realpath(home))
    except OSError:
        pass
    text = message
    for candidate in sorted(
        (directory for directory in directories if directory and directory != os.sep),
        key=len,
        reverse=True,
    ):
        text = text.replace(candidate, ".")
    text = _POSIX_ABS_PATH_TOKEN.sub("<path>", text)
    return _DRIVE_PATH_TOKEN.sub("<path>", text)


def _synthesize_fp_property(fp_node: list[Any], name: str, value: str) -> None:
    """Create a full KiCad-shaped hidden property for a footprint with no Value.

    ``add_footprints_to_pcb``-placed footprints carry an ``fp_text value``
    node but no ``(property "Value" ...)``, so ``create_fp_property`` has
    nothing to clone.  Build the same node shape KiCad 10 writes for a
    hidden property directly (``at``/``layer``/``uuid``/``effects`` plus
    ``(hide yes)``) and insert it after the last property child.
    """
    prop: list[Any] = [
        sexpdata.Symbol("property"),
        name,
        value,
        [sexpdata.Symbol("at"), 0, 0, 0],
        [sexpdata.Symbol("layer"), "F.Fab"],
        [sexpdata.Symbol("hide"), sexpdata.Symbol("yes")],
        [sexpdata.Symbol("uuid"), str(uuid.uuid4())],
        [
            sexpdata.Symbol("effects"),
            [sexpdata.Symbol("font"), [sexpdata.Symbol("size"), 1.27, 1.27]],
        ],
    ]
    insert_at = len(fp_node)
    for index in range(len(fp_node) - 1, -1, -1):
        sub = fp_node[index]
        if isinstance(sub, list) and len(sub) >= 3 and _sym(sub[0]) == "property":
            insert_at = index + 1
            break
    fp_node.insert(insert_at, prop)


def _apply_sheet_link(fp_node: list[Any], values: dict[str, str]) -> bool:
    """Write *values* onto *fp_node*; return True when anything changed.

    Mirrors ``set_footprint_property``: an absent property is created as a
    full KiCad-shaped node cloned from the footprint's ``Value`` property
    (keeping its ``at``/``layer``/``effects``, a fresh uuid, and marked
    hidden with ``(hide yes)`` — the shape KiCad itself writes for sheet
    association).  A footprint with no ``Value`` to clone (an
    ``add_footprints_to_pcb`` placement, which only carries ``fp_text
    value``) gets an equivalent full-shape node built directly.  An existing
    property is updated in place, and a value that already matches is left
    alone so a re-sync is byte-idempotent.
    """
    changed = False
    for name in _SHEET_LINK_PROPERTIES:
        value = values[name]
        old_value = get_fp_property(fp_node, name)
        if old_value == value:
            continue
        if old_value is None:
            if not create_fp_property(fp_node, name, value):
                _synthesize_fp_property(fp_node, name, value)
        else:
            set_fp_property(fp_node, name, value)
        changed = True
    return changed


def _placement_position(index: int) -> tuple[float, float]:
    """Deterministic column position for the *index*-th added footprint."""
    return (0.0, _PLACE_SPACING_MM * index)


def register_sync_tools(mcp: FastMCP) -> None:
    """Register the schematic→PCB synchronisation tools with the MCP server."""

    @mcp.tool()
    async def sync_pcb_from_schematic(
        schematic_path: str,
        pcb_path: str,
        *,
        dry_run: bool = True,
        place_missing: bool = True,
        update_nets: bool = True,
        write_sheet_link: bool = True,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Sync a schematic's components and nets into a board file (headless).

        Pure-file schematic→PCB synchronisation: extracts the schematic
        netlist (components + per-pin nets), reads the board's existing
        reference designators, then

        - **places** every reference missing on the board by resolving its
          ``Footprint`` property through the footprint libraries and calling
          ``add_footprints_to_pcb`` (name-only pad ``(net "<name>")``
          references, no top-level net table); new footprints are laid out
          in a single deterministic column at ``x = 0``, ``y = 0, 10, 20,
          ...`` mm (+Y down) in ascending global reference order — layout
          optimisation is not performed;
        - **updates** only the pad nets of references already on the board
          (never moves, deletes, or re-footprints them);
        - **writes** the ``Sheetfile`` / ``Sheetname`` / ``path`` sheet
          association properties so the footprint links back to its
          schematic sheet;
        - **skips** power/flag symbols (``#``-prefixed references such as
          ``#PWR01``) and hierarchical sheet symbols (``type == "sheet"``
          pseudo-components), which have no board footprint to place or
          update.

        **Single-page schematics** (roots with no sheet symbols) keep the
        original root-page path through ``extract_netlist`` and the legacy
        single-page sheet-link convention (not the KiCad exported
        association): ``Sheetfile`` = the schematic file name,
        ``Sheetname`` = the owning project's stem from the shared
        ``project_name`` resolver — the same-directory ``.kicad_pro``
        (preferring a stem match), else the nearest enclosing ancestor
        project, else ``"Root"`` — and ``path`` = ``"/"``.

        **Hierarchical multi-page schematics** are detected from the root's
        sheet symbols and read through the full-hierarchy extractor (root
        plus every recursively referenced page; no root-only fallback).
        Every real component on every page participates:
        ``Sheetfile`` is KiCad's exported ``Sheetfile`` value as written by
        sync (never an absolute host path; an absolute export value is
        converted relative to the root when inside its tree and otherwise
        reported in ``unmatched``).  For a nested child sheet that value is
        relative to its parent page's directory as KiCad exports it (e.g.
        ``nested.kicad_sch`` for ``sub/power.kicad_sch`` referencing
        ``sub/nested.kicad_sch``), while internal unit/``sheets`` fallback
        metadata uses root-relative paths.  ``Sheetname`` is the owning
        sheet's name (root components report ``"Root"`` as KiCad exports),
        and ``path`` is the exported ``sheetpath.tstamps`` value
        (``"/"``, ``"/<sheet-uuid>/"``, ``"/<parent-uuid>/<child-uuid>/"``).
        Pad nets come from the full hierarchical export, so same-named local
        labels on different sub-pages stay separate while globals, power
        nets and hierarchical sheet-pin links connect as KiCad exports them.
        A multi-unit symbol whose units are placed on different pages is
        merged into one reference: it is placed or updated once, its pad
        nets cover all units' pins from the export, and its single sheet
        link uses the export's component association (first-page fallback
        when export metadata is absent).  New footprints are still laid out
        in one column numbered from 0 in ascending global reference order
        across all pages.

        ``dry_run`` defaults to **True** and returns the plan without
        touching the board (bytes/mtime unchanged, no ``.bak``); only an
        explicit ``dry_run=False`` writes (atomic write plus a ``.bak``
        backup).  Per-item failures never abort the batch; ``success``
        reflects whether any hard error (missing schematic/board, hierarchy
        or netlist failure, unavailable kicad-cli, or a failed write)
        occurred.  A second sync with the same inputs is idempotent.

        Args:
            schematic_path: Path to the root ``.kicad_sch`` to sync from.
            pcb_path: Path to the ``.kicad_pcb`` board to sync into.
            dry_run: Return the plan only; do not write the board.
            place_missing: Place references missing from the board; when
                False, a missing reference is reported in ``unmatched`` and
                no placement is planned.
            update_nets: Rewrite pad nets of references already on the board.
            write_sheet_link: Write the sheet association properties.
            ctx: MCP context for progress reporting.

        Returns:
            dict with ``success``, ``dry_run``, ``added``
            (``[{"ref", "footprint", "position", "pads"}]`` — planned
            placements; written only when ``dry_run=False``), ``updated``
            (``[{"ref", "pads", "previous"}]``), ``unchanged`` (list of
            refs), ``unmatched`` (``[{"ref", "footprint", "reason"}]`` —
            references that cannot be placed, including missing/empty
            ``Footprint``, unresolved footprint, invalid sheet file paths,
            and references skipped because ``place_missing=False``),
            ``missing_nets`` (``[{"ref", "footprint", "pad"}]``) and
            ``errors`` — each list ordered by ref (missing nets by ref then
            pad).  For hierarchical multi-page schematics only, the payload
            also carries ``sheet_links`` mapping every synced reference
            (``added`` ∪ ``updated`` ∪ ``unchanged``) to its
            ``{"Sheetfile", "Sheetname", "path"}`` values, and multi-page
            ``added`` / ``updated`` / ``unmatched`` / ``missing_nets`` items
            carry ``sheet_path`` (the ``path`` value), ``sheet_file`` and
            ``sheet_name`` for that component.  Single-page output keeps
            exactly its original keys and item shapes.
        """
        if not os.path.exists(schematic_path):
            return _result(
                False,
                dry_run,
                errors=[f"Schematic file not found: {schematic_path}"],
            )
        if not os.path.exists(pcb_path):
            return _result(False, dry_run, errors=[f"Board file not found: {pcb_path}"])

        try:
            data = load_pcb(pcb_path)
        except (FileNotFoundError, ValueError, OSError) as exc:
            return _result(False, dry_run, errors=[f"cannot read board: {exc}"])
        if not data or not isinstance(data[0], sexpdata.Symbol) or _sym(data[0]) != "kicad_pcb":
            return _result(
                False, dry_run, errors=[f"{pcb_path} does not look like a .kicad_pcb file"]
            )

        hierarchical = schematic_has_child_sheets(schematic_path)
        if hierarchical:
            netlist = extract_hierarchy_netlist(schematic_path)
        else:
            netlist = extract_netlist(schematic_path)
        if netlist.get("error"):
            message = str(netlist["error"])
            if hierarchical:
                message = _redact_local_paths(message, schematic_path, pcb_path)
            return _result(False, dry_run, errors=[message])

        components: dict[str, Any] = netlist.get("components") or {}
        nets: dict[str, Any] = netlist.get("nets") or {}

        existing: dict[str, list[Any]] = {}
        for node in iter_footprint_nodes(data):
            ref = get_fp_reference(node)
            if ref:
                existing[ref] = node

        added: list[dict[str, Any]] = []
        updated: list[dict[str, Any]] = []
        unchanged: list[str] = []
        unmatched: list[dict[str, Any]] = []
        missing_nets: list[dict[str, Any]] = []
        sheet_links: dict[str, dict[str, str]] = {}

        for ref in sorted(components):
            comp = components[ref]
            # Power/flag symbols carry ``#PWRnn`` references and hierarchical
            # sheet symbols are ``type == "sheet"`` pseudo-components; neither
            # maps to a board footprint, so they are never placed, updated,
            # or reported as unmatched.
            if ref.startswith("#") or comp.get("type") == "sheet":
                continue
            sheet_fields = _component_sheet_fields(comp) if hierarchical else None
            link_values = _component_sheet_link(comp) if hierarchical else None
            if hierarchical and link_values is None:
                item: dict[str, Any] = {
                    "ref": ref,
                    "footprint": str(comp.get("footprint") or "").strip(),
                    "reason": (
                        "Sheet association is missing or Sheetfile is not a "
                        "relative path under the root schematic"
                    ),
                }
                item.update(sheet_fields or {})
                unmatched.append(item)
                continue
            pad_net = _pad_net_map_for(nets, ref)
            footprint = str(comp.get("footprint") or "").strip()

            if ref in existing:
                if not update_nets:
                    unchanged.append(ref)
                    if hierarchical and link_values is not None:
                        sheet_links[ref] = link_values
                    continue
                current = _read_pad_nets(existing[ref])
                changes = {pad: net for pad, net in pad_net.items() if current.get(pad, "") != net}
                if changes:
                    item = {
                        "ref": ref,
                        "pads": changes,
                        "previous": {
                            pad: current.get(pad, "") for pad in sorted(changes, key=_pad_sort_key)
                        },
                    }
                    if hierarchical:
                        item.update(sheet_fields or {})
                    updated.append(item)
                    if hierarchical and link_values is not None:
                        sheet_links[ref] = link_values
                else:
                    unchanged.append(ref)
                    if hierarchical and link_values is not None:
                        sheet_links[ref] = link_values
                continue

            # Reference missing from the board.
            if not place_missing:
                item = {
                    "ref": ref,
                    "footprint": footprint,
                    "reason": (
                        "place_missing=False: reference missing from board and placement disabled"
                    ),
                }
                if hierarchical:
                    item.update(sheet_fields or {})
                unmatched.append(item)
                continue
            if not footprint:
                item = {
                    "ref": ref,
                    "footprint": footprint,
                    "reason": "Footprint property is missing or empty on the schematic symbol",
                }
                if hierarchical:
                    item.update(sheet_fields or {})
                unmatched.append(item)
                continue
            try:
                header, mod_path, _scanned = _find_footprint_mod_path(footprint, None, pcb_path)
            except ValueError as exc:
                reason = str(exc)
                if hierarchical:
                    reason = _redact_local_paths(reason, schematic_path, pcb_path)
                item = {"ref": ref, "footprint": footprint, "reason": reason}
                if hierarchical:
                    item.update(sheet_fields or {})
                unmatched.append(item)
                continue
            missing = sorted(
                (pad for pad in _footprint_pad_numbers(mod_path) if pad not in pad_net),
                key=_pad_sort_key,
            )
            if missing:
                for pad in missing:
                    item = {"ref": ref, "footprint": footprint, "pad": pad}
                    if hierarchical:
                        item.update(sheet_fields or {})
                    missing_nets.append(item)
                continue
            position = _placement_position(len(added))
            item = {
                "ref": ref,
                "footprint": header,
                "position": list(position),
                "pads": pad_net,
            }
            if hierarchical:
                item.update(sheet_fields or {})
            added.append(item)
            if hierarchical and link_values is not None:
                sheet_links[ref] = link_values

        result = _result(
            True,
            dry_run,
            added=added,
            updated=updated,
            unchanged=unchanged,
            unmatched=unmatched,
            missing_nets=missing_nets,
        )
        if hierarchical:
            result["sheet_links"] = {ref: sheet_links[ref] for ref in sorted(sheet_links)}

        if dry_run:
            return result

        errors: list[str] = []

        if place_missing and added:
            specs = [
                {
                    "footprint": item["footprint"],
                    "reference": item["ref"],
                    "x": item["position"][0],
                    "y": item["position"][1],
                    "nets": item["pads"],
                }
                for item in added
            ]
            placed = await _place_many_footprints(pcb_path, specs, ctx)
            for failure in placed.get("failed") or []:
                errors.append(f"placement failed for {failure['reference']}: {failure['error']}")

        if update_nets or write_sheet_link:
            try:
                data = load_pcb(pcb_path)
            except (FileNotFoundError, ValueError, OSError) as exc:
                errors.append(f"cannot re-read board: {exc}")
                if hierarchical:
                    errors = [
                        _redact_local_paths(error, schematic_path, pcb_path) for error in errors
                    ]
                failure_result = _result(
                    False,
                    dry_run,
                    added=added,
                    updated=updated,
                    unchanged=unchanged,
                    unmatched=unmatched,
                    missing_nets=missing_nets,
                    errors=errors,
                )
                if hierarchical:
                    failure_result["sheet_links"] = result["sheet_links"]
                return failure_result

            changed = False
            if update_nets:
                for item in updated:
                    node = _find_fp(data, item["ref"])
                    if node is None:
                        continue
                    _set_pad_nets(node, item["pads"])
                    changed = True

            if write_sheet_link:
                link_refs = sorted(
                    {item["ref"] for item in added}
                    | {item["ref"] for item in updated}
                    | set(unchanged)
                )
                if hierarchical:
                    for ref in link_refs:
                        link = result["sheet_links"].get(ref)
                        if not link:
                            continue
                        node = _find_fp(data, ref)
                        if node is None:
                            continue
                        if _apply_sheet_link(node, link):
                            changed = True
                else:
                    link = _sheet_link_values(schematic_path)
                    for ref in link_refs:
                        node = _find_fp(data, ref)
                        if node is None:
                            continue
                        if _apply_sheet_link(node, link):
                            changed = True

            if changed:
                try:
                    save_pcb(pcb_path, data)
                except OSError as exc:
                    errors.append(f"failed to write board: {exc}")

        if errors:
            if hierarchical:
                errors = [_redact_local_paths(error, schematic_path, pcb_path) for error in errors]
            result["success"] = False
            result["errors"] = errors
        return result


def _find_fp(data: list[Any], reference: str) -> list[Any] | None:
    """Return the footprint node for *reference*, or ``None`` when absent."""
    try:
        return find_footprint(data, reference)
    except KeyError:
        return None
